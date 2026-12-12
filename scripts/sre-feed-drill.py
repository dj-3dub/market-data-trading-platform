#!/usr/bin/env python3
"""Run a bounded SRE market-data feed drill and persist consolidated evidence.

Run only against a disposable local Compose lab. Requires a healthy live stack.
The underlying failure-suite heals the fault in a finally block and arms a
detached dead-man watchdog that heals it even if the drill is killed.

Around the fault, the drill snapshots the strategy's integrity state and proves
that every source sequence between the snapshots was accepted exactly once:
every gap the fault opened was repaired, nothing was quarantined, no event was
accepted twice (so a redelivered tick could not BUY twice), no BUY happened on
a stale tick, and the engine caught up with the producer's journal.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
FAULTS = {"blackout": "feed-blackout", "loss": "feed-loss", "repair": "repair-outage",
          "producer-crash": "producer-crash", "strategy-crash": "strategy-crash"}
CATCH_UP_TIMEOUT_SECONDS = 120
# Ticks the producer may have journaled but the engine not yet received.
IN_FLIGHT_TOLERANCE = 2
TOTALS = ("received", "accepted", "trades", "duplicates", "outOfOrder", "gaps", "quarantined", "stale")


def service_json(service, port, path):
    raw = subprocess.run(
        ["docker", "compose", "exec", "-T", service, "curl", "-fsS", "--max-time", "5",
         f"http://localhost:{port}{path}"] if service == "strategy-engine" else
        ["docker", "compose", "exec", "-T", service, "python", "-c",
         f"import urllib.request; print(urllib.request.urlopen('http://localhost:{port}{path}', timeout=5).read().decode())"],
        cwd=ROOT, check=True, capture_output=True, text=True, timeout=30,
    ).stdout
    return json.loads(raw)


def integrity_snapshot():
    state = service_json("strategy-engine", 7002, "/integrity")
    return {
        "captured_at_utc": datetime.now(timezone.utc).isoformat(),
        "totals": {key: state[key] for key in TOTALS},
        "streams": {key: value["lastSequence"] for key, value in state["streams"].items()},
        "open_gaps": sorted(key for key, value in state["streams"].items()
                            if value["lastSequence"] < value["maxSeen"]),
        "blocked_symbols": sorted(s for s, v in state["symbols"].items() if v.get("blocked")),
    }


def journal_head():
    feed = service_json("market-data", 7001, "/feed")
    return {f"market-data-python:{feed['stream_id']}:{symbol}": sequence for symbol, sequence in feed["head"].items()}


def behind_journal(snapshot, head):
    """Sequences the engine has not accepted yet, per stream the producer is writing."""
    return {key: head[key] - snapshot["streams"].get(key, 0) for key in head}


def wait_for_catch_up(before):
    """Wait until every gap is repaired and the engine is level with the journal."""
    deadline = time.monotonic() + CATCH_UP_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        after = integrity_snapshot()
        lag = behind_journal(after, journal_head())
        if (not after["open_gaps"] and after["totals"]["accepted"] > before["totals"]["accepted"]
                and all(0 <= behind <= IN_FLIGHT_TOLERANCE for behind in lag.values())):
            return after, lag
        time.sleep(3)
    raise TimeoutError("Engine did not repair its gaps and catch up with the producer journal")


def integrity_checks(before, after, lag):
    """Compare snapshots taken before the fault and after recovery."""
    delta = {key: after["totals"][key] - before["totals"][key] for key in TOTALS}
    continuing = {key for key in before["streams"] if key in after["streams"]}
    new_streams = {key: after["streams"][key] for key in after["streams"] if key not in before["streams"]}
    sequence_advance = sum(after["streams"][key] - before["streams"][key] for key in continuing)
    sequence_advance += sum(new_streams.values())  # a new stream starts at sequence 1

    checks = {
        # Gaps are expected: they are how loss is detected. Each must close.
        "all_gaps_repaired": not after["open_gaps"],
        # The engine counts any event behind the stream head as out-of-order
        # before checking for duplicates, so a redelivered old tick increments
        # both counters. With every sequence accepted once, an event behind
        # the head can only be a redelivery.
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
        "caught_up_with_journal": all(0 <= behind <= IN_FLIGHT_TOLERANCE for behind in lag.values()),
    }
    return {
        "passed": all(checks.values()),
        "checks": checks,
        "delta": delta,
        "sequence_advance": sequence_advance,
        "new_streams": sorted(new_streams),
        "gaps_opened": delta["gaps"],
        "duplicates_suppressed": delta["duplicates"],
        "redeliveries_behind_head": delta["outOfOrder"],
        "behind_journal": lag,
    }


def run_step(steps, name, command):
    print(f"\n=== {name}: {' '.join(command)} ===", flush=True)
    completed = subprocess.run(command, cwd=ROOT, check=False)
    steps.append({"name": name, "exit_code": completed.returncode, "passed": completed.returncode == 0})
    return completed.returncode == 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--fault", choices=sorted(FAULTS), default="blackout",
                        help="blackout: drop every datagram to the engine (default); loss: random datagram loss; "
                             "repair: loss while the retransmission path is cut; producer-crash / strategy-crash: "
                             "SIGKILL and cold start")
    args = parser.parse_args(argv)
    if os.environ.get("SRE_DRILL_ACK") != "local-lab":
        print("Refusing fault injection. Set SRE_DRILL_ACK=local-lab on a disposable local lab.", file=sys.stderr)
        return 2
    scenario = FAULTS[args.fault]
    steps = []
    result = {"schema_version": 3, "scenario": "feed-dependency-recovery", "fault": scenario,
              "started_at_utc": datetime.now(timezone.utc).isoformat(), "passed": False, "steps": steps,
              "notes": "Single-host Compose lab; one multicast group on a Docker bridge. "
                       f"See the fault-{scenario} artifact for alert and recovery timings."}
    output = ROOT / "artifacts" / "sre-feed-drill.json"
    output.parent.mkdir(exist_ok=True)
    try:
        if not run_step(steps, "baseline", [sys.executable, "scripts/verify-pipeline.py"]):
            return 1
        before = integrity_snapshot()
        if not run_step(steps, "feed_fault", [sys.executable, "scripts/failure-suite.py", scenario]):
            return 1
        if not run_step(steps, "post_recovery_pipeline", [sys.executable, "scripts/verify-pipeline.py"]):
            return 1

        print("\n=== integrity_across_fault ===", flush=True)
        after, lag = wait_for_catch_up(before)
        integrity = integrity_checks(before, after, lag)
        result["integrity"] = {"before": before, "after": after, **integrity}
        steps.append({"name": "integrity_across_fault", "passed": integrity["passed"]})
        print(json.dumps({k: integrity[k] for k in ("checks", "delta", "sequence_advance", "behind_journal")}, indent=2))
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
