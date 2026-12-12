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
# Hold a partition past the consumer's 45 s session timeout (the librdkafka
# default) so the broker evicts the consumer and recovery includes a rejoin.
PARTITION_SECONDS = int(os.getenv("PARTITION_SECONDS", "60"))
NETFAULT_IMAGE = "mdp-netfault"
PARTITION_CLIENTS = ("market-data", "strategy-engine")
# DNS drill phases: how long the clients must stay fresh with DNS blocked
# before the broker restarts, and how long they must stay cut off after the
# broker is back, to show the failure is DNS and not the broker.
DNS_QUIET_SECONDS = int(os.getenv("DNS_QUIET_SECONDS", "20"))
DNS_OUTAGE_SECONDS = int(os.getenv("DNS_OUTAGE_SECONDS", "30"))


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

    The image's entrypoint is the partition tool; pass tool="dns-block" for DNS.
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
    if scenario == "malformed-tick":
        return malformed_tick()
    if scenario == "broker-partition":
        return broker_partition()
    if scenario == "broker-dns":
        return broker_dns()
    service = {"consumer": "strategy-engine", "producer": "market-data", "broker": "kafka",
               "broker-crash": "kafka", "strategy-restart": "strategy-engine",
               "scrape-loss": "reliability-probe"}[scenario]
    alert = ('ALERTS{alertname="StaleStrategyData",alertstate="firing"}' if scenario != "consumer"
             else 'ALERTS{alertname="TradingServiceDown",job="strategy-engine",alertstate="firing"}')
    if scenario == "strategy-restart":
        alert = 'ALERTS{alertname="TradingServiceDown",job="strategy-engine",alertstate="firing"}'
    if scenario == "scrape-loss":
        alert = 'ALERTS{alertname="ReliabilityProbeMissing",alertstate="firing"}'
    inject, restore_action = {
        "strategy-restart": (("stop", service), "start"),
        # SIGKILL is a real broker process crash: no clean shutdown, a cold
        # start and log recovery, unlike pause (SIGSTOP), which keeps state.
        "broker-crash": (("kill", "-s", "SIGKILL", service), "start"),
    }.get(scenario, (("pause", service), "unpause"))
    recovery_timeout = 180 if scenario == "broker-crash" else 120
    report = new_report(ROOT, scenario, {
        "injection": {"strategy-restart": "stop/start", "broker-crash": "SIGKILL/start"}.get(
            scenario, "pause/unpause"),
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
            eventually(lambda: any(float(row["value"][1]) > 0 for row in query(
                'sum(kafka_consumergroup_lag{consumergroup="strategy-engine-v2"})')), 30)
            report["observed_lag_at_detection"] = float(query(
                'sum(kafka_consumergroup_lag{consumergroup="strategy-engine-v2"})')[0]["value"][1])
        compose(restore_action, service)
        changed = False
        report["watchdog_cancelled"] = cancel_watchdog(watchdog)
        started = time.monotonic()
        eventually(lambda: request(API + "/ready")[0] == 200 and not query(alert), recovery_timeout)
        if scenario == "consumer":
            eventually(lambda: any(float(row["value"][1]) <= 10 for row in query(
                'sum(kafka_consumergroup_lag{consumergroup="strategy-engine-v2"})')), 30)
        require_fresh_progress()
        report["recovery_seconds"] = round(time.monotonic() - started, 2)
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


def broker_partition():
    """Cut the producer and consumer off from a running broker.

    Unlike pause or crash, the broker keeps running and stays connected to
    its own KRaft controller and the lag exporter. Packets between it and the clients are
    dropped, so client connections hang until their own timeouts fire.
    """
    alert = 'ALERTS{alertname="StaleStrategyData",alertstate="firing"}'
    recovery_timeout = 180
    report = new_report(ROOT, "broker-partition", {
        "injection": "iptables DROP in the broker's network namespace",
        "service": "kafka",
        "partitioned_clients": list(PARTITION_CLIENTS),
        "partition_seconds": PARTITION_SECONDS,
        "baseline_timeout_seconds": 120,
        "detection_timeout_seconds": 60,
        "recovery_timeout_seconds": recovery_timeout,
        "watchdog_deadline_seconds": WATCHDOG_DEADLINE_SECONDS,
        "poll_interval_seconds": 2,
        "sustained_recovery_samples": 3,
        "timing_semantics": "Detection includes HTTP degradation and firing alert while the broker stays up; "
                            "recovery runs from heal to alert clearance and sustained fresh progress",
    })
    report["workload"] = compose_workload(ROOT)
    broker = None
    changed = False
    watchdog = None
    try:
        build_netfault()
        eventually(lambda: request(API + "/ready")[0] == 200, 120)
        broker = container_id("kafka")
        peers = [ip for client in PARTITION_CLIENTS for ip in container_ips(client)]
        report["partitioned_ips"] = peers
        watchdog = start_watchdog("kafka", WATCHDOG_DEADLINE_SECONDS,
                                  heal=[netfault_command(broker, "off")])
        started = time.monotonic()
        changed = True
        netfault(broker, "on", *peers)
        eventually(lambda: request(API + "/ready")[0] == 503 and bool(query(alert)), 60)
        report["detection_seconds"] = round(time.monotonic() - started, 2)
        # The point of a partition: the dependency is unreachable, not down.
        report["broker_up_during_partition"] = any(
            float(row["value"][1]) >= 1 for row in query("kafka_brokers"))
        if not report["broker_up_during_partition"]:
            raise RuntimeError("Broker left the cluster; this was an outage, not a partition")
        time.sleep(max(0.0, PARTITION_SECONDS - (time.monotonic() - started)))
        report["partition_held_seconds"] = round(time.monotonic() - started, 2)
        netfault(broker, "off")
        changed = False
        report["watchdog_cancelled"] = cancel_watchdog(watchdog)
        report["rules_after_heal"] = netfault(broker, "status")
        if report["rules_after_heal"] != "NO_PARTITION":
            raise RuntimeError("Partition rules remain after heal")
        started = time.monotonic()
        eventually(lambda: request(API + "/ready")[0] == 200 and not query(alert), recovery_timeout)
        require_fresh_progress()
        report["recovery_seconds"] = round(time.monotonic() - started, 2)
        report["passed"] = True
    except BaseException as error:
        report["error"] = str(error)
        raise
    finally:
        try:
            if changed:
                try:
                    netfault(broker, "off")
                except BaseException as restore_error:
                    report["passed"] = False
                    report["restoration_error"] = str(restore_error)
                    report["watchdog_left_armed"] = watchdog is not None and watchdog.poll() is None
                    raise
            cancel_watchdog(watchdog)
        finally:
            save_report(ROOT, report, "fault-broker-partition")
            print(json.dumps(report))


def broker_accepting():
    """Ask the broker directly; the exporter's kafka_brokers can lag a restart."""
    result = subprocess.run(
        ["docker", "compose", "exec", "-T", "kafka", "kafka-broker-api-versions",
         "--bootstrap-server", "kafka:9092"],
        cwd=ROOT, capture_output=True, text=True, timeout=45)
    return result.returncode == 0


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


def broker_dns():
    """Take DNS away from the clients, then make them reconnect.

    Open connections do not use DNS, so the clients must first stay fresh
    with DNS blocked. A broker restart then forces them to reconnect, which
    needs the advertised name kafka:9092; they must stay cut off while the
    broker reports healthy. Restoring DNS must recover them without
    restarting either client.
    """
    alert = 'ALERTS{alertname="StaleStrategyData",alertstate="firing"}'
    recovery_timeout = 180
    report = new_report(ROOT, "broker-dns", {
        "injection": "drop queries to Docker's embedded DNS in each client's network namespace, "
                     "then restart the broker",
        "service": "kafka",
        "dns_blocked_clients": list(PARTITION_CLIENTS),
        "dns_quiet_seconds": DNS_QUIET_SECONDS,
        "dns_outage_seconds": DNS_OUTAGE_SECONDS,
        "baseline_timeout_seconds": 120,
        "detection_timeout_seconds": 120,
        "recovery_timeout_seconds": recovery_timeout,
        "watchdog_deadline_seconds": WATCHDOG_DEADLINE_SECONDS,
        "poll_interval_seconds": 2,
        "sustained_recovery_samples": 3,
        "timing_semantics": "Detection runs from the broker restart to HTTP degradation and a firing alert "
                            "with the broker back up; recovery runs from DNS restore to alert clearance "
                            "and sustained fresh progress",
    })
    report["workload"] = compose_workload(ROOT)
    report["timeline_utc"] = timeline = {}
    clients = []
    blocked = False
    watchdog = None

    def restore_dns():
        for client in clients:
            netfault(client, "off", tool="dns-block")

    try:
        build_netfault()
        eventually(lambda: request(API + "/ready")[0] == 200, 120)
        clients = [container_id(client) for client in PARTITION_CLIENTS]
        watchdog = start_watchdog("kafka", WATCHDOG_DEADLINE_SECONDS,
                                  heal=[netfault_command(c, "off", tool="dns-block") for c in clients])
        blocked = True
        for client in clients:
            netfault(client, "on", tool="dns-block")
        timeline["dns_blocked"] = utc_now()

        # Phase 1: DNS is not on the data path of open connections.
        hold(DNS_QUIET_SECONDS, fresh, "Clients lost fresh data with only DNS blocked")
        report["fresh_with_dns_blocked_seconds"] = DNS_QUIET_SECONDS

        # Phase 2: force reconnects; with the broker back, only DNS stands in the way.
        started = time.monotonic()
        timeline["broker_restart"] = utc_now()
        compose("restart", "kafka")
        eventually(broker_accepting, 120)
        timeline["broker_accepting"] = utc_now()
        report["broker_back_seconds"] = round(time.monotonic() - started, 2)
        eventually(lambda: request(API + "/ready")[0] == 503 and bool(query(alert)), 120)
        timeline["detected"] = utc_now()
        report["detection_seconds"] = round(time.monotonic() - started, 2)
        hold(DNS_OUTAGE_SECONDS, lambda: broker_accepting() and not fresh(),
             "Clients recovered while DNS was still blocked")
        report["cut_off_with_broker_up_seconds"] = DNS_OUTAGE_SECONDS

        # Phase 3: restore DNS; clients must re-resolve on their own.
        restore_dns()
        blocked = False
        timeline["dns_restored"] = utc_now()
        report["watchdog_cancelled"] = cancel_watchdog(watchdog)
        report["rules_after_restore"] = [netfault(c, "status", tool="dns-block") for c in clients]
        if any(rules != "NO_DNS_BLOCK" for rules in report["rules_after_restore"]):
            raise RuntimeError("DNS block rules remain after restore")
        started = time.monotonic()
        eventually(lambda: request(API + "/ready")[0] == 200 and not query(alert), recovery_timeout)
        timeline["recovered"] = utc_now()
        require_fresh_progress()
        report["recovery_seconds"] = round(time.monotonic() - started, 2)
        report["passed"] = True
    except BaseException as error:
        report["error"] = str(error)
        raise
    finally:
        try:
            if blocked:
                try:
                    restore_dns()
                    compose("start", "kafka")
                except BaseException as restore_error:
                    report["passed"] = False
                    report["restoration_error"] = str(restore_error)
                    report["watchdog_left_armed"] = watchdog is not None and watchdog.poll() is None
                    raise
            cancel_watchdog(watchdog)
        finally:
            save_report(ROOT, report, "fault-broker-dns")
            print(json.dumps(report))


def malformed_tick():
    report = new_report(ROOT, "malformed-tick", {
        "injection": "publish-invalid-payloads", "topic": "ticks-v2",
        "payloads": ["not-json", "null"], "expected_new_errors": 2,
        "baseline_timeout_seconds": 120, "detection_timeout_seconds": 30,
        "poll_interval_seconds": 2,
    })
    report["workload"] = compose_workload(ROOT)
    try:
        eventually(lambda: request(API + "/ready")[0] == 200, 120)
        before_errors = float(query("sum(strategy_errors_total)")[0]["value"][1])
        _, state = request(API + "/strategy")
        before_timestamp = state["timestamp"]
        subprocess.run(["docker", "compose", "exec", "-T", "kafka", "kafka-console-producer",
                        "--bootstrap-server", "kafka:9092", "--topic", "ticks-v2"],
                       input="not-json\nnull\n", text=True, cwd=ROOT, check=True, timeout=30)
        eventually(lambda: float(query("sum(strategy_errors_total)")[0]["value"][1]) >= before_errors + 2, 30)
        eventually(lambda: request(API + "/strategy")[1]["timestamp"] > before_timestamp, 30)
        report["passed"] = True
    except BaseException as error:
        report["error"] = str(error)
        raise
    finally:
        save_report(ROOT, report, "fault-malformed-tick")
        print(json.dumps(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    # broker-partition and broker-dns need the netfault helper image, so they
    # run on their own (make sre-kafka-drill FAULT=partition or FAULT=dns),
    # not with "all".
    scenarios = ["consumer", "producer", "broker", "broker-crash", "strategy-restart", "malformed-tick", "scrape-loss"]
    parser.add_argument("scenario", choices=[*scenarios, "broker-partition", "broker-dns", "all"])
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    for name in (scenarios if args.scenario == "all" else [args.scenario]):
        run(name)
