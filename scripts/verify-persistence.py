"""Verify the producer journal, strategy checkpoint, Grafana state and Prometheus
history survive container recreation.

Run only in the local lab. This recreates every stateful container; volumes
are retained. Ticks produced while the engine is down open a gap, which must
be repaired from the journal before the run passes.
"""
import json
from pathlib import Path
import signal
import subprocess
import time
import urllib.parse
import urllib.request
import base64
import os

from evidence import compose_workload, new_report, save_report
from local_config import grafana_password

ROOT = Path(__file__).resolve().parents[1]
GRAFANA = f"http://localhost:{os.getenv('GRAFANA_PORT', '3000')}"
PROM = f"http://localhost:{os.getenv('PROMETHEUS_PORT', '9090')}"
API = f"http://localhost:{os.getenv('API_PORT', '8000')}"
MARKET_DATA = f"http://localhost:{os.getenv('MARKET_DATA_PORT', '7001')}"
STATEFUL = ["market-data", "strategy-engine", "grafana", "prometheus"]


def compose(*args, input=None):
    result = subprocess.run(["docker", "compose", *args], cwd=ROOT, input=input,
                            capture_output=True, text=True, check=True, timeout=90)
    return result.stdout.strip()


def http(url, data=None, grafana=False, method=None):
    headers = {}
    if grafana:
        credentials = f"{os.getenv('GRAFANA_USER', 'admin')}:{grafana_password(ROOT)}"
        headers["Authorization"] = "Basic " + base64.b64encode(credentials.encode()).decode()
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                     headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=8) as response:
        return json.load(response)


def eventually(check, timeout=120):
    deadline = time.monotonic() + timeout
    last = "condition not met"
    while time.monotonic() < deadline:
        try:
            value = check()
            if value:
                return value
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            last = str(error)
        time.sleep(2)
    raise TimeoutError(last)


def journal():
    """Producer stream identity and the last journaled sequence per symbol."""
    feed = http(MARKET_DATA + "/feed")
    return {"stream_id": feed["stream_id"], "head": feed["head"]}


def checkpoint():
    """Strategy totals and per-stream sequence heads from its durable state."""
    state = json.loads(compose("exec", "-T", "strategy-engine", "curl", "-fsS", "--max-time", "5",
                               "http://localhost:7002/integrity"))
    return {"accepted": state["accepted"],
            "streams": {key: value["lastSequence"] for key, value in state["streams"].items()},
            "open_gaps": sorted(key for key, value in state["streams"].items()
                                if value["lastSequence"] < value["maxSeen"])}


def survived(before, after):
    """Recreation may only move state forward, never reset it."""
    journal_ok = (after["journal"]["stream_id"] == before["journal"]["stream_id"]
                  and all(after["journal"]["head"][s] >= n for s, n in before["journal"]["head"].items()))
    checkpoint_ok = (after["checkpoint"]["accepted"] >= before["checkpoint"]["accepted"]
                     and all(after["checkpoint"]["streams"].get(k, 0) >= n
                             for k, n in before["checkpoint"]["streams"].items()))
    return {"producer_journal": journal_ok, "strategy_checkpoint": checkpoint_ok}


def historical_sample(timestamp):
    query = urllib.parse.urlencode({"query": 'up{job="api-gateway"}', "time": timestamp})
    return http(PROM + "/api/v1/query?" + query)["data"]["result"]


def interrupted(signum, frame):
    raise KeyboardInterrupt(f"signal {signum}")


def main():
    report = new_report(ROOT, "container-recreation", {
        "recreated_services": STATEFUL,
        "volumes_removed": False, "poll_interval_seconds": 2,
    })
    report["workload"] = compose_workload(ROOT)
    uid = "persistence-" + report["run_id"][:12]
    dashboard_created = False
    recreating = False
    try:
        eventually(lambda: http(API + "/ready").get("status") == "ready")
        eventually(lambda: http(GRAFANA + "/api/health").get("database") == "ok")
        eventually(lambda: historical_sample(time.time()))
        timestamp = time.time()
        sample_before = historical_sample(timestamp)
        dashboard_created = True
        http(GRAFANA + "/api/dashboards/db", {"dashboard": {
            "uid": uid, "title": "Temporary persistence verification", "schemaVersion": 39,
            "panels": []}, "overwrite": False}, grafana=True)

        before = {"journal": eventually(journal), "checkpoint": eventually(checkpoint)}
        report["before"] = before
        recreating = True
        compose("up", "-d", "--force-recreate", *STATEFUL)
        recreating = False
        after = {"journal": eventually(journal), "checkpoint": eventually(checkpoint)}
        report["after"] = after
        checks = survived(before, after)
        if not checks["producer_journal"]:
            raise RuntimeError("Producer journal was reset: stream identity or sequence went backwards")
        if not checks["strategy_checkpoint"]:
            raise RuntimeError("Strategy checkpoint was reset: accepted ticks or sequences went backwards")
        dashboard = eventually(lambda: http(GRAFANA + f"/api/dashboards/uid/{uid}", grafana=True))
        if dashboard["dashboard"]["uid"] != uid:
            raise RuntimeError("Grafana saved dashboard did not survive recreation")
        sample_after = eventually(lambda: historical_sample(timestamp))
        if sample_before != sample_after:
            raise RuntimeError("Prometheus historical sample did not survive recreation")
        # Ticks sent while the engine was down are back through gap repair.
        repaired = eventually(lambda: (lambda state: state if not state["open_gaps"]
                                       and state["accepted"] > before["checkpoint"]["accepted"] else None)(checkpoint()))
        report["repaired_checkpoint"] = repaired
        previous = eventually(lambda: http(API + "/strategy"))["timestamp"]
        eventually(lambda: http(API + "/strategy")["timestamp"] > previous)
        report["checks"] = {**checks, "gaps_repaired_after_restart": True,
                            "grafana_saved_dashboard": True, "prometheus_history": True}
        report["passed"] = True
    except BaseException as error:
        report["error"] = str(error)
        raise
    finally:
        cleanup_errors = []
        for needed, action in (
            (recreating, lambda: compose("up", "-d", *STATEFUL)),
            (dashboard_created, lambda: http(GRAFANA + f"/api/dashboards/uid/{uid}", grafana=True, method="DELETE")),
        ):
            if needed:
                try:
                    action()
                except Exception as error:
                    cleanup_errors.append(str(error))
        if cleanup_errors:
            report["cleanup_errors"] = cleanup_errors
            report["passed"] = False
        save_report(ROOT, report, "persistence")
        print(json.dumps(report))
        if cleanup_errors:
            raise RuntimeError("Persistence experiment cleanup needs attention; see report")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    main()
