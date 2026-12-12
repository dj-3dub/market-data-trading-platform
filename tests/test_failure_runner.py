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
    monkeypatch.setattr(runner, "repair_totals", lambda: 0)
    stub_watchdog(monkeypatch, runner)
    with pytest.raises(TimeoutError):
        runner.run("consumer")
    assert actions == [("pause", "strategy-engine"), ("unpause", "strategy-engine")]
    evidence = json.loads((tmp_path / "artifacts/fault-consumer.json").read_text())
    assert evidence["passed"] is False
    assert evidence["error"]


@pytest.mark.parametrize("scenario,service", [("producer-crash", "market-data"),
                                              ("strategy-crash", "strategy-engine")])
def test_crash_kills_and_cold_starts_the_service(monkeypatch, tmp_path, scenario, service):
    runner = load("failure_runner_crash", "scripts/failure-suite.py")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "repair_totals", lambda: 0)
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
        runner.run(scenario)
    assert actions == [("kill", "-s", "SIGKILL", service), ("start", service)]
    assert watchdogs[0].cancelled
    evidence = json.loads((tmp_path / f"artifacts/fault-{scenario}.json").read_text())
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
    monkeypatch.setattr(runner, "repair_totals", lambda: 0)
    monkeypatch.setattr(runner, "compose", compose)
    monkeypatch.setattr(runner, "eventually", eventually)
    watchdogs = stub_watchdog(monkeypatch, runner)
    with pytest.raises(TimeoutError):
        runner.run("producer")
    assert not watchdogs[0].cancelled
    evidence = json.loads((tmp_path / "artifacts/fault-producer.json").read_text())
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

    watchdog = runner.start_watchdog("strategy-engine", 1)
    assert os.getsid(watchdog.pid) == watchdog.pid  # own session, survives parent
    watchdog.wait(timeout=10)
    assert calls.read_text().splitlines() == ["compose unpause strategy-engine", "compose start strategy-engine"]
    assert runner.cancel_watchdog(watchdog) is False


def stub_feed(monkeypatch, runner, tmp_path, fail_on=None, repaired=12):
    """Stub docker and Prometheus for feed faults; returns the feedfault calls made."""
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "BLACKOUT_SECONDS", 0)
    monkeypatch.setattr(runner, "LOSS_SECONDS", 0)
    monkeypatch.setattr(runner, "REPAIR_OUTAGE_SECONDS", 0)
    monkeypatch.setattr(runner, "build_netfault", lambda: None)
    monkeypatch.setattr(runner, "container_id", lambda service: f"{service}-id")
    monkeypatch.setattr(runner, "container_ips", lambda service: ["10.0.0.2"])
    monkeypatch.setattr(runner, "query", lambda expr: [])
    monkeypatch.setattr(runner, "require_fresh_progress", lambda: None)
    monkeypatch.setattr(runner, "eventually", lambda check, timeout: None)
    monkeypatch.setattr(runner, "hold", lambda *args: None)
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(runner, "repair_totals", lambda: 0)
    monkeypatch.setattr(runner, "repair_delta", lambda started: {"gaps": 3, "repaired_ticks": repaired})
    calls = []
    state = {"rules": 0}

    def netfault(target, *args, tool=None):
        calls.append((tool, target, *args))
        if args[0] == fail_on:
            raise TimeoutError(f"feedfault {fail_on} failed")
        if args[0] == "off":
            state["rules"] = 0
        elif args[0] != "status":
            state["rules"] += 1
        return "-N MDP_FEEDFAULT" if state["rules"] else "NO_FEEDFAULT"

    monkeypatch.setattr(runner, "netfault", netfault)
    return calls


@pytest.mark.parametrize("scenario,rules", [
    ("feed-blackout", [("blackout", "239.192.10.1", "31001")]),
    ("feed-loss", [("loss", "239.192.10.1", "31001", "0.3")]),
    ("repair-outage", [("loss", "239.192.10.1", "31001", "0.5"), ("block-retransmit", "10.0.0.2", "7001")]),
])
def test_feed_fault_injects_heals_and_requires_repair(monkeypatch, tmp_path, scenario, rules):
    runner = load("failure_runner_feed", "scripts/failure-suite.py")
    calls = stub_feed(monkeypatch, runner, tmp_path)
    heals = []

    def start(service, deadline, heal=()):
        heals.append((service, heal))
        return FakeWatchdog()

    monkeypatch.setattr(runner, "start_watchdog", start)
    monkeypatch.setattr(runner, "cancel_watchdog", lambda w: True)
    runner.run(scenario)

    target = "strategy-engine-id"
    assert calls == [("feedfault", target, *rule) for rule in rules] + [
        ("feedfault", target, "off"), ("feedfault", target, "status")]
    assert heals == [("strategy-engine", [runner.netfault_command(target, "off", tool="feedfault")])]
    evidence = json.loads((tmp_path / f"artifacts/fault-{scenario}.json").read_text())
    assert evidence["passed"] is True
    assert evidence["rules_after_heal"] == "NO_FEEDFAULT"
    assert evidence["gap_repair"]["repaired_ticks"] == 12


def test_feed_fault_without_repaired_ticks_fails(monkeypatch, tmp_path):
    runner = load("failure_runner_feed_norepair", "scripts/failure-suite.py")
    stub_feed(monkeypatch, runner, tmp_path, repaired=0)
    stub_watchdog(monkeypatch, runner)
    with pytest.raises(RuntimeError, match="No ticks were repaired"):
        runner.run("feed-blackout")
    assert json.loads((tmp_path / "artifacts/fault-feed-blackout.json").read_text())["passed"] is False


def test_feed_fault_heals_when_detection_fails(monkeypatch, tmp_path):
    runner = load("failure_runner_feed_fail", "scripts/failure-suite.py")
    calls = stub_feed(monkeypatch, runner, tmp_path)
    checks = []

    def eventually(check, timeout):
        checks.append(timeout)
        if len(checks) > 1:
            raise TimeoutError("stale alert never fired")

    monkeypatch.setattr(runner, "eventually", eventually)
    watchdogs = stub_watchdog(monkeypatch, runner)
    with pytest.raises(TimeoutError):
        runner.run("feed-blackout")
    assert calls[-1] == ("feedfault", "strategy-engine-id", "off")
    assert watchdogs[0].cancelled
    assert json.loads((tmp_path / "artifacts/fault-feed-blackout.json").read_text())["passed"] is False


def test_failed_heal_leaves_watchdog_armed(monkeypatch, tmp_path):
    runner = load("failure_runner_feed_armed", "scripts/failure-suite.py")
    stub_feed(monkeypatch, runner, tmp_path, fail_on="off")
    watchdogs = stub_watchdog(monkeypatch, runner)
    with pytest.raises(TimeoutError):
        runner.run("feed-blackout")
    assert not watchdogs[0].cancelled
    evidence = json.loads((tmp_path / "artifacts/fault-feed-blackout.json").read_text())
    assert evidence["watchdog_left_armed"] is True
    assert evidence["restoration_error"]


def test_feed_loss_fails_if_a_gap_stays_open(monkeypatch, tmp_path):
    runner = load("failure_runner_feed_blocked", "scripts/failure-suite.py")
    stub_feed(monkeypatch, runner, tmp_path)
    monkeypatch.setattr(runner, "LOSS_SECONDS", 60)
    monkeypatch.setattr(runner, "query", lambda expr: [{"value": [0, "1"]}] if "Blocked" in expr else [])
    stub_watchdog(monkeypatch, runner)
    with pytest.raises(RuntimeError, match="StrategySequenceBlocked"):
        runner.run("feed-loss")


def test_watchdog_runs_heal_command_before_restoring(monkeypatch, tmp_path):
    runner = load("failure_runner_watchdog_heal", "scripts/failure-suite.py")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    calls = tmp_path / "docker-calls"
    fake = tmp_path / "bin/docker"
    fake.parent.mkdir()
    fake.write_text(f'#!/bin/sh\necho "$*" >> {calls}\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")

    watchdog = runner.start_watchdog("strategy-engine", 1,
                                     heal=[runner.netfault_command("engine-id", "off", tool="feedfault")])
    watchdog.wait(timeout=10)
    assert calls.read_text().splitlines() == [
        "run --rm --network container:engine-id --cap-add NET_ADMIN --entrypoint feedfault mdp-netfault off",
        "compose unpause strategy-engine", "compose start strategy-engine"]


def test_hold_fails_as_soon_as_the_condition_breaks(monkeypatch):
    runner = load("failure_runner_hold", "scripts/failure-suite.py")
    monkeypatch.setattr(runner.time, "sleep", lambda seconds: None)
    results = iter([True, True, False])
    with pytest.raises(RuntimeError, match="broke"):
        runner.hold(60, lambda: next(results), "broke")


def test_netfault_command_selects_tool():
    runner = load("failure_runner_netfault_cmd", "scripts/failure-suite.py")
    assert runner.netfault_command("c1", "on", tool="dns-block") == [
        "docker", "run", "--rm", "--network", "container:c1", "--cap-add", "NET_ADMIN",
        "--entrypoint", "dns-block", "mdp-netfault", "on"]
    assert runner.netfault_command("c1", "status", tool="feedfault")[-3:] == ["feedfault", "mdp-netfault", "status"]
