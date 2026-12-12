#!/usr/bin/env python3
"""Bounded Compose fault exercises with restoration and JSON evidence."""
import argparse
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from evidence import compose_workload, new_report, save_report, utc_now

ROOT = Path(__file__).resolve().parents[1]
API = f"http://localhost:{os.getenv('API_PORT', '8000')}"
PROM = f"http://localhost:{os.getenv('PROMETHEUS_PORT', '9090')}"


WATCHDOG_DEADLINE_SECONDS = int(os.getenv("FAULT_WATCHDOG_SECONDS", "300"))
NETFAULT_IMAGE = "mdp-netfault"
FEED_GROUP = os.getenv("FEED_GROUP", "239.192.10.1")
FEED_PORT = os.getenv("FEED_PORT", "31001")
RETRANSMIT_PORT = "7001"  # market-data's HTTP port inside the Compose network
# Long enough that every symbol produces several ticks into the fault.
BLACKOUT_SECONDS = int(os.getenv("FEED_BLACKOUT_SECONDS", "30"))
LOSS_SECONDS = int(os.getenv("FEED_LOSS_SECONDS", "60"))
LOSS_PROBABILITY = os.getenv("FEED_LOSS_PROBABILITY", "0.3")
REPAIR_OUTAGE_SECONDS = int(os.getenv("REPAIR_OUTAGE_SECONDS", "30"))
STALE_ALERT = 'ALERTS{alertname="StaleStrategyData",alertstate="firing"}'
BLOCKED_ALERT = 'ALERTS{alertname="StrategySequenceBlocked",alertstate="firing"}'
REPAIR_ALERT = 'ALERTS{alertname="FeedGapRepairFailing",alertstate="firing"}'


def compose(*args):
    subprocess.run(["docker", "compose", *args], cwd=ROOT, check=True, timeout=45)


def container_id(service):
    result = subprocess.run(["docker", "compose", "ps", "-q", service], cwd=ROOT, check=True,
                            capture_output=True, text=True, timeout=30)
    if not result.stdout.strip():
        raise RuntimeError(f"No running container for {service}")
    return result.stdout.split()[0]


def container_ips(service):
    result = subprocess.run(
        ["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
         container_id(service)], cwd=ROOT, check=True, capture_output=True, text=True, timeout=30)
    ips = result.stdout.split()
    if not ips:
        raise RuntimeError(f"No IP address for {service}")
    return ips


def netfault_command(target, *args, tool=None):
    """Run a netfault tool inside the target container's network namespace.

    The image's entrypoint is the partition tool; pass tool="feedfault" for
    feed loss and repair faults, or tool="dns-block" for DNS.
    """
    entrypoint = ["--entrypoint", tool] if tool else []
    return ["docker", "run", "--rm", "--network", f"container:{target}", "--cap-add", "NET_ADMIN",
            *entrypoint, NETFAULT_IMAGE, *args]


def netfault(target, *args, tool=None):
    result = subprocess.run(netfault_command(target, *args, tool=tool), cwd=ROOT, check=True,
                            capture_output=True, text=True, timeout=45)
    return result.stdout.strip()


def build_netfault():
    # Host network: the lab's firewall may block the default bridge from the
    # package mirror, and the build happens before any fault is injected.
    subprocess.run(["docker", "build", "--network", "host", "-q", "-t", NETFAULT_IMAGE,
                    str(ROOT / "tools/netfault")], cwd=ROOT, check=True, capture_output=True,
                   timeout=300)


def start_watchdog(service, deadline, heal=()):
    """Dead-man switch: restore the service by the deadline unless cancelled.

    The watchdog runs in its own session, so it survives this process being
    killed (including SIGKILL), which the in-process finally block cannot.
    It runs the heal commands (network faults), then unpauses and starts,
    covering every injection type.
    """
    heal_step = "".join(f"{shlex.join(command)} >/dev/null 2>&1; " for command in heal)
    script = (f"sleep {int(deadline)}; {heal_step}"
              f"docker compose unpause {service} >/dev/null 2>&1; "
              f"docker compose start {service} >/dev/null 2>&1")
    return subprocess.Popen(["sh", "-c", script], cwd=ROOT, start_new_session=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def cancel_watchdog(watchdog):
    if watchdog is None or watchdog.poll() is not None:
        return False
    os.killpg(watchdog.pid, signal.SIGTERM)
    watchdog.wait(timeout=5)
    return True


def request(url):
    try:
        with urllib.request.urlopen(url, timeout=8) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, None


def query(expression):
    status, body = request(PROM + "/api/v1/query?" + urllib.parse.urlencode({"query": expression}))
    if status != 200 or body.get("status") != "success":
        raise RuntimeError("Prometheus query failed")
    return body["data"]["result"]


def eventually(check, timeout):
    deadline = time.monotonic() + timeout
    last = "condition not met"
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
            last = str(error)
        time.sleep(2)
    raise TimeoutError(last)


def interrupted(signum, frame):
    raise KeyboardInterrupt(f"signal {signum}")


def run(scenario):
    special = {"malformed-datagram": malformed_datagram, "feed-blackout": feed_blackout,
               "feed-loss": feed_loss, "repair-outage": repair_outage}
    if scenario in special:
        return special[scenario]()
    service = {"consumer": "strategy-engine", "producer": "market-data",
               "producer-crash": "market-data", "strategy-restart": "strategy-engine",
               "strategy-crash": "strategy-engine", "scrape-loss": "reliability-probe"}[scenario]
    alert = STALE_ALERT
    if scenario in ("consumer", "strategy-restart", "strategy-crash"):
        alert = 'ALERTS{alertname="TradingServiceDown",job="strategy-engine",alertstate="firing"}'
    if scenario == "scrape-loss":
        alert = 'ALERTS{alertname="ReliabilityProbeMissing",alertstate="firing"}'
    inject, restore_action = {
        "strategy-restart": (("stop", service), "start"),
        # SIGKILL is a real process crash: no clean shutdown, so a journaled
        # tick may never be sent, and the receiver loses whatever was in its
        # socket buffer. Both come back through gap repair.
        "producer-crash": (("kill", "-s", "SIGKILL", service), "start"),
        "strategy-crash": (("kill", "-s", "SIGKILL", service), "start"),
    }.get(scenario, (("pause", service), "unpause"))
    crash = scenario.endswith("-crash")
    recovery_timeout = 180 if crash else 120
    report = new_report(ROOT, scenario, {
        "injection": {"strategy-restart": "stop/start"}.get(
            scenario, "SIGKILL/start" if crash else "pause/unpause"),
        "service": service,
        "baseline_timeout_seconds": 120,
        "detection_timeout_seconds": 180 if scenario == "scrape-loss" else 60,
        "recovery_timeout_seconds": recovery_timeout,
        "watchdog_deadline_seconds": WATCHDOG_DEADLINE_SECONDS,
        "poll_interval_seconds": 2,
        "lag_threshold": 10,
        "sustained_recovery_samples": 3,
        "timing_semantics": "Detection includes HTTP degradation and firing alert; recovery includes alert clearance and sustained fresh progress",
    })
    report["workload"] = compose_workload(ROOT)
    changed = False
    watchdog = None
    try:
        eventually(lambda: request(API + "/ready")[0] == 200, 120)
        repaired_before = repair_totals()
        watchdog = start_watchdog(service, WATCHDOG_DEADLINE_SECONDS)
        started = time.monotonic()
        # Mark before issuing the command so an interrupted command is restored too.
        changed = True
        compose(*inject)
        expected_status = 200 if scenario == "scrape-loss" else 503
        eventually(lambda: request(API + "/ready")[0] == expected_status and bool(query(alert)),
                   180 if scenario == "scrape-loss" else 60)
        report["detection_seconds"] = round(time.monotonic() - started, 2)
        if scenario == "consumer":
            request_started = time.monotonic()
            if request(API + "/strategy")[0] != 503:
                raise RuntimeError("Paused upstream must return a controlled failure")
            report["upstream_timeout_seconds"] = time.monotonic() - request_started
            if report["upstream_timeout_seconds"] > 5:
                raise RuntimeError("Upstream timeout exceeded the five-second request bound")
            # Ticks queue in the paused engine's socket buffer; the journal
            # head keeps moving, so the sequence lag must grow.
            eventually(lambda: scalar("sum(feed:sequence_lag:by_symbol)") > 0, 30)
            report["observed_lag_at_detection"] = scalar("sum(feed:sequence_lag:by_symbol)")
        compose(restore_action, service)
        changed = False
        report["watchdog_cancelled"] = cancel_watchdog(watchdog)
        started = time.monotonic()
        eventually(lambda: request(API + "/ready")[0] == 200 and not query(alert), recovery_timeout)
        if scenario == "consumer":
            eventually(lambda: scalar("sum(feed:sequence_lag:by_symbol)") <= 10, 30)
        require_fresh_progress()
        report["recovery_seconds"] = round(time.monotonic() - started, 2)
        report["gap_repair"] = repair_delta(repaired_before)
        report["passed"] = True
    except BaseException as error:
        report["error"] = str(error)
        raise
    finally:
        try:
            if changed:
                try:
                    compose(restore_action, service)
                except BaseException as restore_error:
                    report["passed"] = False
                    report["restoration_error"] = str(restore_error)
                    # Leave the watchdog armed: it is now the only restorer.
                    report["watchdog_left_armed"] = watchdog is not None and watchdog.poll() is None
                    raise
            cancel_watchdog(watchdog)
        finally:
            save_report(ROOT, report, f"fault-{scenario}")
            print(json.dumps(report))


def scalar(expression):
    rows = query(expression)
    return float(rows[0]["value"][1]) if rows else 0.0


def repair_totals():
    """Mark the start of a window for repair_delta."""
    return time.time()


def repair_delta(started):
    """Gaps opened and ticks repaired since `started`.

    increase() tolerates the counter reset of a restarted engine, which a
    plain before/after difference does not. Prometheus extrapolates to the
    window edges, so values are rounded; the window adds two scrape
    intervals so the last repairs are included.
    """
    window = f"{int(time.time() - started) + 10}s"
    return {"gaps": round(scalar(f"sum(increase(strategy_sequence_gaps_total[{window}]))")),
            "repaired_ticks": round(scalar(f"sum(increase(strategy_retransmitted_ticks_total[{window}]))"))}


def require_fresh_progress():
    """Require advancing source timestamps, not just a healthy HTTP process."""
    _, state = request(API + "/strategy")
    previous = state["timestamp"]
    for _ in range(3):
        eventually(lambda: request(API + "/strategy")[1]["timestamp"] > previous, 30)
        time.sleep(2)
        status, state = request(API + "/strategy")
        if status != 200 or state["ageSeconds"] >= 10:
            raise RuntimeError("Recovery did not remain fresh")
        previous = state["timestamp"]


def fresh():
    status, state = request(API + "/strategy")
    return status == 200 and state["ageSeconds"] < 10


def hold(seconds, condition, failure):
    """Require a condition to stay true for the whole period."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not condition():
            raise RuntimeError(failure)
        time.sleep(2)


def feed_fault_report(scenario, parameters):
    report = new_report(ROOT, scenario, {
        "service": "strategy-engine",
        "feed": f"{FEED_GROUP}:{FEED_PORT}",
        "baseline_timeout_seconds": 120,
        "watchdog_deadline_seconds": WATCHDOG_DEADLINE_SECONDS,
        "poll_interval_seconds": 2,
        "sustained_recovery_samples": 3,
        **parameters,
    })
    report["workload"] = compose_workload(ROOT)
    return report


def run_feed_fault(scenario, report, inject, observe, recovery_timeout=120, recovered_alerts=(STALE_ALERT,)):
    """Apply feedfault rules in the engine's namespace, observe, heal, verify recovery.

    The watchdog heals the rules (and restarts the engine) even if this
    process is killed. Recovery must include fresh progress and at least
    one repaired tick, proving the missed datagrams came back.
    """
    target = None
    changed = False
    watchdog = None
    try:
        build_netfault()
        eventually(lambda: request(API + "/ready")[0] == 200, 120)
        target = container_id("strategy-engine")
        before = repair_totals()
        watchdog = start_watchdog("strategy-engine", WATCHDOG_DEADLINE_SECONDS,
                                  heal=[netfault_command(target, "off", tool="feedfault")])
        started = time.monotonic()
        changed = True
        for rule in inject:
            netfault(target, *rule, tool="feedfault")
        observe(started)
        netfault(target, "off", tool="feedfault")
        changed = False
        report["watchdog_cancelled"] = cancel_watchdog(watchdog)
        report["rules_after_heal"] = netfault(target, "status", tool="feedfault")
        if report["rules_after_heal"] != "NO_FEEDFAULT":
            raise RuntimeError("Feed fault rules remain after heal")
        started = time.monotonic()
        eventually(lambda: request(API + "/ready")[0] == 200
                   and not any(query(alert) for alert in recovered_alerts), recovery_timeout)
        require_fresh_progress()
        report["recovery_seconds"] = round(time.monotonic() - started, 2)
        time.sleep(10)  # let the last repairs reach Prometheus
        report["gap_repair"] = repair_delta(before)
        if report["gap_repair"]["repaired_ticks"] <= 0:
            raise RuntimeError("No ticks were repaired; the fault did not exercise gap repair")
        report["passed"] = True
    except BaseException as error:
        report["error"] = str(error)
        raise
    finally:
        try:
            if changed:
                try:
                    netfault(target, "off", tool="feedfault")
                except BaseException as restore_error:
                    report["passed"] = False
                    report["restoration_error"] = str(restore_error)
                    report["watchdog_left_armed"] = watchdog is not None and watchdog.poll() is None
                    raise
            cancel_watchdog(watchdog)
        finally:
            save_report(ROOT, report, f"fault-{scenario}")
            print(json.dumps(report))


def feed_blackout():
    """Drop every datagram to the engine: stale is detected, the gap is repaired on heal."""
    report = feed_fault_report("feed-blackout", {
        "injection": "iptables DROP of all feed datagrams in the engine's network namespace",
        "blackout_seconds": BLACKOUT_SECONDS, "detection_timeout_seconds": 60, "recovery_timeout_seconds": 120,
        "timing_semantics": "Detection includes HTTP degradation and the stale alert; recovery runs from heal "
                            "to alert clearance, sustained fresh progress and repaired ticks",
    })

    def observe(started):
        eventually(lambda: request(API + "/ready")[0] == 503 and bool(query(STALE_ALERT)), 60)
        report["detection_seconds"] = round(time.monotonic() - started, 2)
        time.sleep(max(0.0, BLACKOUT_SECONDS - (time.monotonic() - started)))
        report["blackout_held_seconds"] = round(time.monotonic() - started, 2)

    run_feed_fault("feed-blackout", report, [("blackout", FEED_GROUP, FEED_PORT)], observe)


def feed_loss():
    """Random datagram loss: gaps open and close continuously; trading never runs on a hole."""
    report = feed_fault_report("feed-loss", {
        "injection": "iptables statistic DROP of feed datagrams in the engine's network namespace",
        "loss_probability": float(LOSS_PROBABILITY), "loss_seconds": LOSS_SECONDS,
        "recovery_timeout_seconds": 60,
        "timing_semantics": "During loss, every gap must be repaired before StrategySequenceBlocked (5 s) fires",
    })

    def observe(started):
        samples = blocked = 0
        while time.monotonic() - started < LOSS_SECONDS:
            if query(BLOCKED_ALERT):
                raise RuntimeError("A gap stayed open long enough to fire StrategySequenceBlocked")
            samples += 1
            blocked += request(API + "/ready")[0] != 200
            time.sleep(2)
        report["readiness_samples"] = samples
        report["readiness_samples_not_ready"] = blocked
        report["gap_repair_p99_seconds"] = scalar(
            "histogram_quantile(0.99, sum by (le) (rate(strategy_feed_gap_repair_seconds_bucket[2m])))")

    run_feed_fault("feed-loss", report, [("loss", FEED_GROUP, FEED_PORT, LOSS_PROBABILITY)], observe,
                   recovery_timeout=60, recovered_alerts=(BLOCKED_ALERT, STALE_ALERT))


def repair_outage():
    """Loss while the repair path is down: the engine must block, not trade on a hole."""
    report = feed_fault_report("repair-outage", {
        "injection": "random feed loss plus iptables DROP of TCP to market-data's retransmission port",
        "loss_probability": 0.5, "outage_seconds": REPAIR_OUTAGE_SECONDS,
        "detection_timeout_seconds": 120, "recovery_timeout_seconds": 120,
        "timing_semantics": "Detection includes readiness 503 with StrategySequenceBlocked and FeedGapRepairFailing "
                            "firing while datagrams still arrive; recovery runs from heal to alert clearance, "
                            "sustained fresh progress and repaired ticks",
    })
    report["repair_server_ips"] = container_ips("market-data")

    def observe(started):
        eventually(lambda: request(API + "/ready")[0] == 503 and bool(query(BLOCKED_ALERT))
                   and bool(query(REPAIR_ALERT)), 120)
        report["detection_seconds"] = round(time.monotonic() - started, 2)
        hold(REPAIR_OUTAGE_SECONDS, lambda: request(API + "/ready")[0] == 503,
             "Engine became ready while gaps could not be repaired")
        report["blocked_held_seconds"] = REPAIR_OUTAGE_SECONDS

    rules = [("loss", FEED_GROUP, FEED_PORT, "0.5")]
    rules += [("block-retransmit", ip, RETRANSMIT_PORT) for ip in report["repair_server_ips"]]
    # FeedGapRepairFailing looks back over one minute by design, so it is
    # not part of the recovery criterion; its firing is part of detection.
    run_feed_fault("repair-outage", report, rules, observe,
                   recovered_alerts=(BLOCKED_ALERT, STALE_ALERT))


def malformed_datagram():
    report = new_report(ROOT, "malformed-datagram", {
        "injection": "send-invalid-datagrams", "feed": f"{FEED_GROUP}:{FEED_PORT}",
        "payloads": ["not-json", "null"], "expected_new_errors": 2,
        "baseline_timeout_seconds": 120, "detection_timeout_seconds": 30,
        "poll_interval_seconds": 2,
    })
    report["workload"] = compose_workload(ROOT)
    sender = ("import socket, sys\n"
              "s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
              "s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)\n"
              "for payload in (b'not-json', b'null'):\n"
              "    s.sendto(payload, (sys.argv[1], int(sys.argv[2])))\n")
    try:
        eventually(lambda: request(API + "/ready")[0] == 200, 120)
        before_errors = scalar("sum(strategy_errors_total)")
        _, state = request(API + "/strategy")
        before_timestamp = state["timestamp"]
        subprocess.run(["docker", "compose", "exec", "-T", "market-data", "python", "-c", sender,
                        FEED_GROUP, FEED_PORT], cwd=ROOT, check=True, timeout=30)
        eventually(lambda: scalar("sum(strategy_errors_total)") >= before_errors + 2, 30)
        eventually(lambda: request(API + "/strategy")[1]["timestamp"] > before_timestamp, 30)
        report["passed"] = True
    except BaseException as error:
        report["error"] = str(error)
        raise
    finally:
        save_report(ROOT, report, "fault-malformed-datagram")
        print(json.dumps(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    # Feed faults need the netfault helper image, so they run on their own
    # (make sre-feed-drill FAULT=...), not with "all".
    scenarios = ["consumer", "producer", "producer-crash", "strategy-restart", "strategy-crash",
                 "malformed-datagram", "scrape-loss"]
    feed_faults = ["feed-blackout", "feed-loss", "repair-outage"]
    parser.add_argument("scenario", choices=[*scenarios, *feed_faults, "all"])
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    for name in (scenarios if args.scenario == "all" else [args.scenario]):
        run(name)
