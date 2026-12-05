import json
import os

import pytest

from conftest import load


class FakeWatchdog:
    pid = 0

    def __init__(self):
        self.cancelled = False

    def poll(self):
        return 0 if self.cancelled else None


def stub_watchdog(monkeypatch, runner):
    started = []

    def start(service, deadline, heal=()):
        started.append(FakeWatchdog())
        return started[-1]

    def cancel(watchdog):
        if watchdog is None or watchdog.cancelled:
            return False
        watchdog.cancelled = True
        return True

    monkeypatch.setattr(runner, "start_watchdog", start)
    monkeypatch.setattr(runner, "cancel_watchdog", cancel)
    return started


@pytest.mark.parametrize("fail_during_pause", [False, True])
def test_fault_restores_service_and_keeps_evidence(monkeypatch, tmp_path, fail_during_pause):
    runner = load("failure_runner", "scripts/failure-suite.py")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    actions = []
    checks = 0

    def compose(*args):
        actions.append(args)
        if fail_during_pause and args[0] == "pause":
            raise TimeoutError("injection interrupted")

    def eventually(check, timeout):
        nonlocal checks
        checks += 1
        if checks > 1:
            raise TimeoutError("expected alert never fired")

    monkeypatch.setattr(runner, "compose", compose)
    monkeypatch.setattr(runner, "eventually", eventually)
    stub_watchdog(monkeypatch, runner)
    with pytest.raises(TimeoutError):
        runner.run("consumer")
    assert actions == [("pause", "strategy-engine"), ("unpause", "strategy-engine")]
    evidence = json.loads((tmp_path / "artifacts/fault-consumer.json").read_text())
    assert evidence["passed"] is False
    assert evidence["error"]


def test_broker_crash_kills_and_cold_starts_the_broker(monkeypatch, tmp_path):
    runner = load("failure_runner_crash", "scripts/failure-suite.py")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    actions = []
    monkeypatch.setattr(runner, "compose", lambda *args: actions.append(args))
    checks = 0

    def eventually(check, timeout):
        nonlocal checks
        checks += 1
        if checks > 2:
            raise TimeoutError("recovery not observed")

    monkeypatch.setattr(runner, "eventually", eventually)
    watchdogs = stub_watchdog(monkeypatch, runner)
    with pytest.raises(TimeoutError):
        runner.run("broker-crash")
    assert actions == [("kill", "-s", "SIGKILL", "kafka"), ("start", "kafka")]
    assert watchdogs[0].cancelled
    evidence = json.loads((tmp_path / "artifacts/fault-broker-crash.json").read_text())
    assert evidence["parameters"]["injection"] == "SIGKILL/start"
    assert evidence["watchdog_cancelled"] is True


def test_failed_restore_leaves_watchdog_armed(monkeypatch, tmp_path):
    runner = load("failure_runner_armed", "scripts/failure-suite.py")
    monkeypatch.setattr(runner, "ROOT", tmp_path)

    def compose(*args):
        if args[0] == "unpause":
            raise TimeoutError("docker unavailable")

    def eventually(check, timeout):
        if eventually.calls:
            raise TimeoutError("alert never fired")
        eventually.calls += 1

    eventually.calls = 0
    monkeypatch.setattr(runner, "compose", compose)
    monkeypatch.setattr(runner, "eventually", eventually)
    watchdogs = stub_watchdog(monkeypatch, runner)
    with pytest.raises(TimeoutError):
        runner.run("broker")
    assert not watchdogs[0].cancelled
    evidence = json.loads((tmp_path / "artifacts/fault-broker.json").read_text())
    assert evidence["watchdog_left_armed"] is True
    assert evidence["restoration_error"]


def test_watchdog_restores_after_deadline_without_its_parent(monkeypatch, tmp_path):
    runner = load("failure_runner_watchdog", "scripts/failure-suite.py")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    calls = tmp_path / "docker-calls"
    fake = tmp_path / "bin/docker"
    fake.parent.mkdir()
    fake.write_text(f'#!/bin/sh\necho "$*" >> {calls}\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")

    watchdog = runner.start_watchdog("kafka", 1)
    assert os.getsid(watchdog.pid) == watchdog.pid  # own session, survives parent
    watchdog.wait(timeout=10)
    assert calls.read_text().splitlines() == ["compose unpause kafka", "compose start kafka"]
    assert runner.cancel_watchdog(watchdog) is False


def stub_partition(monkeypatch, runner, tmp_path, fail_on=None, brokers=1):
    """Stub docker for broker-partition; returns the netfault calls made."""
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "PARTITION_SECONDS", 0)
    monkeypatch.setattr(runner, "build_netfault", lambda: None)
    monkeypatch.setattr(runner, "container_id", lambda service: f"{service}-id")
    monkeypatch.setattr(runner, "container_ips",
                        lambda service: {"market-data": ["10.0.0.2"], "strategy-engine": ["10.0.0.3"]}[service])
    monkeypatch.setattr(runner, "query", lambda expr: [{"value": [0, str(brokers)]}]
                        if expr == "kafka_brokers" else [])
    monkeypatch.setattr(runner, "require_fresh_progress", lambda: None)
    monkeypatch.setattr(runner, "eventually", lambda check, timeout: None)
    calls = []
    state = {"on": False}

    def netfault(target, *args):
        calls.append((target, *args))
        if args[0] == fail_on:
            raise TimeoutError(f"netfault {fail_on} failed")
        if args[0] == "on":
            state["on"] = True
        elif args[0] == "off":
            state["on"] = False
        return "-N MDP_PARTITION" if state["on"] else "NO_PARTITION"

    monkeypatch.setattr(runner, "netfault", netfault)
    return calls


def test_partition_drops_both_clients_then_heals(monkeypatch, tmp_path):
    runner = load("failure_runner_partition", "scripts/failure-suite.py")
    calls = stub_partition(monkeypatch, runner, tmp_path)
    heals = []

    def start(service, deadline, heal=()):
        heals.append(heal)
        return FakeWatchdog()

    monkeypatch.setattr(runner, "start_watchdog", start)
    monkeypatch.setattr(runner, "cancel_watchdog", lambda w: True)
    runner.run("broker-partition")

    assert calls == [("kafka-id", "on", "10.0.0.2", "10.0.0.3"),
                     ("kafka-id", "off"), ("kafka-id", "status")]
    assert heals == [[runner.netfault_command("kafka-id", "off")]]
    evidence = json.loads((tmp_path / "artifacts/fault-broker-partition.json").read_text())
    assert evidence["passed"] is True
    assert evidence["broker_up_during_partition"] is True
    assert evidence["rules_after_heal"] == "NO_PARTITION"


def test_partition_heals_when_detection_fails(monkeypatch, tmp_path):
    runner = load("failure_runner_partition_fail", "scripts/failure-suite.py")
    calls = stub_partition(monkeypatch, runner, tmp_path)
    checks = []

    def eventually(check, timeout):
        checks.append(timeout)
        if len(checks) > 1:
            raise TimeoutError("stale alert never fired")

    monkeypatch.setattr(runner, "eventually", eventually)
    watchdogs = stub_watchdog(monkeypatch, runner)
    with pytest.raises(TimeoutError):
        runner.run("broker-partition")
    assert calls[-1] == ("kafka-id", "off")
    assert watchdogs[0].cancelled
    evidence = json.loads((tmp_path / "artifacts/fault-broker-partition.json").read_text())
    assert evidence["passed"] is False


def test_partition_with_broker_down_is_not_a_partition(monkeypatch, tmp_path):
    runner = load("failure_runner_partition_down", "scripts/failure-suite.py")
    calls = stub_partition(monkeypatch, runner, tmp_path, brokers=0)
    stub_watchdog(monkeypatch, runner)
    with pytest.raises(RuntimeError, match="not a partition"):
        runner.run("broker-partition")
    assert calls[-1] == ("kafka-id", "off")


def test_failed_heal_leaves_watchdog_armed(monkeypatch, tmp_path):
    runner = load("failure_runner_partition_armed", "scripts/failure-suite.py")
    stub_partition(monkeypatch, runner, tmp_path, fail_on="off")
    watchdogs = stub_watchdog(monkeypatch, runner)
    with pytest.raises(TimeoutError):
        runner.run("broker-partition")
    assert not watchdogs[0].cancelled
    evidence = json.loads((tmp_path / "artifacts/fault-broker-partition.json").read_text())
    assert evidence["watchdog_left_armed"] is True
    assert evidence["restoration_error"]


def test_watchdog_runs_heal_command_before_restoring(monkeypatch, tmp_path):
    runner = load("failure_runner_watchdog_heal", "scripts/failure-suite.py")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    calls = tmp_path / "docker-calls"
    fake = tmp_path / "bin/docker"
    fake.parent.mkdir()
    fake.write_text(f'#!/bin/sh\necho "$*" >> {calls}\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")

    watchdog = runner.start_watchdog("kafka", 1, heal=[runner.netfault_command("kafka-id", "off")])
    watchdog.wait(timeout=10)
    assert calls.read_text().splitlines() == [
        "run --rm --network container:kafka-id --cap-add NET_ADMIN mdp-netfault off",
        "compose unpause kafka", "compose start kafka"]


def stub_dns(monkeypatch, runner, tmp_path, fail_hold=None):
    """Stub docker for broker-dns; returns the ordered actions taken."""
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "build_netfault", lambda: None)
    monkeypatch.setattr(runner, "container_id", lambda service: f"{service}-id")
    monkeypatch.setattr(runner, "query", lambda expr: [])
    monkeypatch.setattr(runner, "broker_accepting", lambda: True)
    monkeypatch.setattr(runner, "require_fresh_progress", lambda: None)
    monkeypatch.setattr(runner, "eventually", lambda check, timeout: None)
    actions = []
    blocked = set()

    def netfault(target, *args, tool=None):
        actions.append(("netfault", tool, target, *args))
        if args[0] == "on":
            blocked.add(target)
        elif args[0] == "off":
            blocked.discard(target)
        return "-N MDP_DNS_BLOCK" if target in blocked else "NO_DNS_BLOCK"

    def hold(seconds, condition, failure):
        actions.append(("hold", failure))
        if failure == fail_hold:
            raise RuntimeError(failure)

    monkeypatch.setattr(runner, "netfault", netfault)
    monkeypatch.setattr(runner, "hold", hold)
    monkeypatch.setattr(runner, "compose", lambda *args: actions.append(("compose", *args)))
    return actions


def test_dns_fault_blocks_restarts_then_restores(monkeypatch, tmp_path):
    runner = load("failure_runner_dns", "scripts/failure-suite.py")
    actions = stub_dns(monkeypatch, runner, tmp_path)
    heals = []

    def start(service, deadline, heal=()):
        heals.append(heal)
        return FakeWatchdog()

    monkeypatch.setattr(runner, "start_watchdog", start)
    monkeypatch.setattr(runner, "cancel_watchdog", lambda w: True)
    runner.run("broker-dns")

    assert actions == [
        ("netfault", "dns-block", "market-data-id", "on"),
        ("netfault", "dns-block", "strategy-engine-id", "on"),
        ("hold", "Clients lost fresh data with only DNS blocked"),
        ("compose", "restart", "kafka"),
        ("hold", "Clients recovered while DNS was still blocked"),
        ("netfault", "dns-block", "market-data-id", "off"),
        ("netfault", "dns-block", "strategy-engine-id", "off"),
        ("netfault", "dns-block", "market-data-id", "status"),
        ("netfault", "dns-block", "strategy-engine-id", "status"),
    ]
    assert heals == [[runner.netfault_command(c, "off", tool="dns-block")
                      for c in ("market-data-id", "strategy-engine-id")]]
    evidence = json.loads((tmp_path / "artifacts/fault-broker-dns.json").read_text())
    assert evidence["passed"] is True
    assert evidence["rules_after_restore"] == ["NO_DNS_BLOCK", "NO_DNS_BLOCK"]


@pytest.mark.parametrize("failure", ["Clients lost fresh data with only DNS blocked",
                                     "Clients recovered while DNS was still blocked"])
def test_dns_fault_restores_dns_and_broker_on_failure(monkeypatch, tmp_path, failure):
    runner = load("failure_runner_dns_fail", "scripts/failure-suite.py")
    actions = stub_dns(monkeypatch, runner, tmp_path, fail_hold=failure)
    watchdogs = stub_watchdog(monkeypatch, runner)
    with pytest.raises(RuntimeError, match=failure):
        runner.run("broker-dns")
    assert actions[-3:] == [("netfault", "dns-block", "market-data-id", "off"),
                            ("netfault", "dns-block", "strategy-engine-id", "off"),
                            ("compose", "start", "kafka")]
    assert watchdogs[0].cancelled
    evidence = json.loads((tmp_path / "artifacts/fault-broker-dns.json").read_text())
    assert evidence["passed"] is False


def test_hold_fails_as_soon_as_the_condition_breaks(monkeypatch):
    runner = load("failure_runner_hold", "scripts/failure-suite.py")
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: None)
    results = iter([True, True, False])
    with pytest.raises(RuntimeError, match="broke"):
        runner.hold(60, lambda: next(results), "broke")


def test_netfault_command_selects_dns_tool():
    runner = load("failure_runner_netfault_cmd", "scripts/failure-suite.py")
    assert runner.netfault_command("c1", "on", tool="dns-block") == [
        "docker", "run", "--rm", "--network", "container:c1", "--cap-add", "NET_ADMIN",
        "--entrypoint", "dns-block", "mdp-netfault", "on"]
