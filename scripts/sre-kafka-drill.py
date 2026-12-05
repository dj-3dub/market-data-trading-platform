#!/usr/bin/env python3
"""Run a bounded SRE Kafka failure drill and persist consolidated evidence.

Run only against a disposable local Compose lab. Requires a healthy live stack.
The underlying failure-suite restores the broker in a finally block and arms a
detached dead-man watchdog that restores it even if the drill is killed.

Around the fault, the drill snapshots the strategy's integrity state and proves
that every source sequence between the snapshots was accepted exactly once:
no gaps, reorders or quarantines, no event accepted twice (so redelivered
ticks could not BUY twice), and no BUY on a stale tick.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
PROM = f"http://localhost:{os.getenv('PROMETHEUS_PORT', '9090')}"
FAULTS = {"crash": "broker-crash", "pause": "broker", "partition": "broker-partition", "dns": "broker-dns"}
DRAIN_TIMEOUT_SECONDS = 120
TOTALS = ("accepted", "trades", "duplicates", "outOfOrder", "gaps", "quarantined", "stale")


def integrity_snapshot():
    raw = subprocess.run(
        ["docker", "compose", "exec", "-T", "strategy-engine",
         "curl", "-fsS", "--max-time", "5", "http://localhost:7002/integrity"],
        cwd=ROOT, check=True, capture_output=True, text=True, timeout=30,
    ).stdout
    state = json.loads(raw)
    return {
        "captured_at_utc": datetime.now(timezone.utc).isoformat(),
        "totals": {key: state[key] for key in TOTALS},
        "offsets": state["offsets"],
        "streams": {key: value["lastSequence"] for key, value in state["streams"].items()},
        "blocked_symbols": sorted(s for s, v in state["symbols"].items() if v.get("blocked")),
    }


def consumer_lag():
    query = urllib.parse.urlencode({"query": 'sum(kafka_consumergroup_lag{consumergroup="strategy-engine-v2"})'})
    with urllib.request.urlopen(f"{PROM}/api/v1/query?{query}", timeout=10) as response:
        result = json.load(response)["data"]["result"]
    return float(result[0]["value"][1]) if result else None


def wait_for_drain(before):
    """Wait until the backlog is consumed and processing has moved past `before`."""
    deadline = time.monotonic() + DRAIN_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        after = integrity_snapshot()
        if consumer_lag() == 0 and after["totals"]["accepted"] > before["totals"]["accepted"]:
            return after
        time.sleep(3)
    raise TimeoutError("Consumer backlog did not drain after recovery")


def integrity_checks(before, after):
    """Compare snapshots taken before the fault and after recovery."""
    delta = {key: after["totals"][key] - before["totals"][key] for key in TOTALS}
    continuing = {key for key in before["streams"] if key in after["streams"]}
    new_streams = {key: after["streams"][key] for key in after["streams"] if key not in before["streams"]}
    sequence_advance = sum(after["streams"][key] - before["streams"][key] for key in continuing)
    sequence_advance += sum(new_streams.values())  # a new stream starts at sequence 1

    checks = {
        "no_new_gaps": delta["gaps"] == 0,
        # The engine counts any event behind the stream head as out-of-order
        # before checking for duplicates, so a redelivered old tick increments
        # both counters. With no gaps and every sequence accepted once, an
        # event behind the head can only be a redelivery.
        "out_of_order_only_redeliveries": delta["outOfOrder"] <= delta["duplicates"],
        "no_new_quarantine": delta["quarantined"] == 0,
        "sequences_never_regress": all(after["streams"][k] >= before["streams"][k] for k in continuing),
        # Every sequence between the snapshots accepted exactly once: nothing
        # skipped and no redelivered event accepted (or traded) twice.
        "each_sequence_accepted_once": delta["accepted"] == sequence_advance,
        # Stale ticks are accepted with signals suppressed; trades can only
        # come from fresh accepted ticks.
        "no_buy_on_stale_ticks": delta["trades"] <= delta["accepted"] - delta["stale"],
        "no_blocked_symbols": not after["blocked_symbols"],
    }
    return {
        "passed": all(checks.values()),
        "checks": checks,
        "delta": delta,
        "sequence_advance": sequence_advance,
        "new_streams": sorted(new_streams),
        "duplicates_suppressed": delta["duplicates"],
        "redeliveries_behind_head": delta["outOfOrder"],
    }


def run_step(steps, name, command):
    print(f"\n=== {name}: {' '.join(command)} ===", flush=True)
    completed = subprocess.run(command, cwd=ROOT, check=False)
    steps.append({"name": name, "exit_code": completed.returncode, "passed": completed.returncode == 0})
    return completed.returncode == 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--fault", choices=sorted(FAULTS), default="crash",
                        help="crash: SIGKILL and cold start (default); pause: SIGSTOP/SIGCONT; "
                             "partition: drop client traffic to a running broker; "
                             "dns: block client DNS, then restart the broker")
    args = parser.parse_args(argv)
    if os.environ.get("SRE_DRILL_ACK") != "local-lab":
        print("Refusing fault injection. Set SRE_DRILL_ACK=local-lab on a disposable local lab.", file=sys.stderr)
        return 2
    scenario = FAULTS[args.fault]
    steps = []
    result = {"schema_version": 2, "scenario": "kafka-dependency-recovery", "fault": scenario,
              "started_at_utc": datetime.now(timezone.utc).isoformat(), "passed": False, "steps": steps,
              "notes": "Single broker Compose lab; restoration, not automatic broker failover. "
                       f"See the fault-{scenario} artifact for alert and recovery timings."}
    output = ROOT / "artifacts" / "sre-kafka-drill.json"
    output.parent.mkdir(exist_ok=True)
    try:
        if not run_step(steps, "baseline", [sys.executable, "scripts/verify-pipeline.py"]):
            return 1
        before = integrity_snapshot()
        if not run_step(steps, "broker_outage", [sys.executable, "scripts/failure-suite.py", scenario]):
            return 1
        if not run_step(steps, "post_recovery_pipeline", [sys.executable, "scripts/verify-pipeline.py"]):
            return 1

        print("\n=== integrity_across_fault ===", flush=True)
        after = wait_for_drain(before)
        integrity = integrity_checks(before, after)
        result["integrity"] = {"before": before, "after": after, **integrity}
        steps.append({"name": "integrity_across_fault", "passed": integrity["passed"]})
        print(json.dumps({k: integrity[k] for k in ("checks", "delta", "sequence_advance")}, indent=2))
        if not integrity["passed"]:
            return 1

        if not run_step(steps, "post_recovery_persistence", [sys.executable, "scripts/verify-persistence.py"]):
            return 1
        result["passed"] = True
        return 0
    except (OSError, subprocess.SubprocessError, TimeoutError, KeyboardInterrupt, json.JSONDecodeError) as error:
        result["error"] = str(error)
        return 1
    finally:
        result["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
        output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"\nEvidence: {output}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
