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

    def start(service, deadline):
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
