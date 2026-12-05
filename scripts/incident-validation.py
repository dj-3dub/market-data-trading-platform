#!/usr/bin/env python3

import argparse
import datetime as dt
import json
import pathlib
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid

ALERTS = (
    "MarketDataFeedStale",
    "MarketDataUnresolvedGap",
    "MarketDataExporterDown",
)

METRICS = (
    "feed_sequence_gaps_total",
    "feed_gap_recoveries_total",
    "feed_unresolved_gaps",
    "feed_packets_received_total",
    "feed_sessions_total",
    "feed_stale",
)


def utcnow():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def get_json(url):
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.load(response)


def prom_query(base, query):
    url = base.rstrip("/") + "/api/v1/query?" + urllib.parse.urlencode(
        {"query": query}
    )
    payload = get_json(url)
    if payload.get("status") != "success":
        raise RuntimeError(f"Prometheus query failed: {payload}")
    result = payload["data"]["result"]
    return float(result[0]["value"][1]) if len(result) == 1 else None


def session_gap_query(base, session_id, symbol="FAKE"):
    """Query unresolved gaps for one sender session and symbol."""
    session_label = json.dumps(session_id)
    symbol_label = json.dumps(symbol)

    query = (
        'feed_session_unresolved_gaps{job="market-data-network",'
        f"session_id={session_label},symbol={symbol_label}"
        "}"
    )

    return prom_query(base, query)


def alert_states(base):
    payload = get_json(base.rstrip("/") + "/api/v1/rules")
    found = {}
    for group in payload["data"]["groups"]:
        for rule in group["rules"]:
            name = rule.get("name")
            if name in ALERTS:
                found[name] = {
                    "state": rule.get("state"),
                    "health": rule.get("health"),
                }
    return found


def snapshot(base):
    return {
        "at_utc": utcnow(),
        "up": prom_query(base, 'up{job="market-data-network"}'),
        "metrics": {
            key: prom_query(base, f'{key}{{job="market-data-network"}}')
            for key in METRICS
        },
        "alerts": alert_states(base),
    }


def wait_until(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except (OSError, ValueError, KeyError, RuntimeError):
            pass
        time.sleep(2)
    return False


def prom_vector(base, query):
    """Return an instant-query vector as (labels, value) pairs."""
    url = base.rstrip("/") + "/api/v1/query?" + urllib.parse.urlencode(
        {"query": query}
    )
    payload = get_json(url)
    if payload.get("status") != "success":
        raise RuntimeError(f"Prometheus query failed: {payload}")
    return [
        (item["metric"], float(item["value"][1]))
        for item in payload["data"]["result"]
    ]


def sessions_with_gaps(base):
    """List feed sessions that currently hold unresolved gaps."""
    return [
        {
            "session_id": labels.get("session_id"),
            "symbol": labels.get("symbol"),
            "unresolved_gaps": value,
        }
        for labels, value in prom_vector(
            base,
            'feed_session_unresolved_gaps{job="market-data-network"} > 0',
        )
    ]


def gap_alert_state(base):
    return alert_states(base).get("MarketDataUnresolvedGap", {}).get("state")


def gap_baseline(base, initial):
    """Decide whether the global gap alert can be attributed to this run.

    The alert fires on the receiver-wide unresolved gap count. Only when
    that count is zero and the alert is inactive before the run does a
    firing alert prove that this run's gap triggered it.
    """
    unresolved = initial["metrics"]["feed_unresolved_gaps"]
    state = initial["alerts"]["MarketDataUnresolvedGap"]["state"]
    baseline = {
        "unresolved_gaps": unresolved,
        "alert_state": state,
        "clean": unresolved == 0 and state == "inactive",
    }
    if not baseline["clean"]:
        baseline["sessions_with_gaps"] = sessions_with_gaps(base)
    return baseline


DROP_SEQUENCE = 5
SYMBOL = "FAKE"


def as_text(output):
    if isinstance(output, bytes):
        return output.decode("utf-8", errors="replace")
    return output or ""


def replay_command(sender, session_id):
    return [
        sys.executable, str(sender),
        "--replay",
        "--session-id", session_id,
        "--symbol", SYMBOL,
        "--sequence", str(DROP_SEQUENCE),
    ]


def run_gap_replay(args, initial, report, record):
    """Inject one dropped sequence, verify detection, replay, verify recovery.

    The run is isolated from other feed sessions: gap checks are scoped to
    this sender's session, the global alert is asserted only when the
    baseline is clean, and a run that fails after injecting its drop
    replays it before exiting so it leaves no unresolved gap behind.
    """
    baseline = gap_baseline(args.prometheus, initial)
    report["global_gap_baseline"] = baseline

    if baseline["clean"]:
        report["alert_verification"] = {"status": "verified"}
    else:
        report["alert_verification"] = {
            "status": "skipped",
            "reason": (
                "MarketDataUnresolvedGap is driven by the receiver-wide gap "
                "count, which was already non-zero; a firing alert would "
                "not prove that this run's gap triggered it"
            ),
        }
        print(
            "SKIP gap alert checks: baseline has "
            f"{baseline['unresolved_gaps']:g} unresolved gap(s) in "
            f"{len(baseline['sessions_with_gaps'])} other session(s)",
            flush=True,
        )

    sender = pathlib.Path(args.sender)
    record("sender_exists", sender.is_file(), str(sender))

    session_id = None
    recovered = False

    try:
        cmd = [
            sys.executable, str(sender),
            "--continuous", "--rate", "10",
            "--duration", "30",
            "--drop-sequence", str(DROP_SEQUENCE),
        ]

        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=50
            )
        except subprocess.TimeoutExpired as exc:
            # The sender may already have dropped its sequence; keep the
            # partial output so the session can still be cleaned up.
            proc = subprocess.CompletedProcess(
                cmd, None, as_text(exc.stdout), as_text(exc.stderr)
            )

        report["sender"] = {
            "command": cmd,
            "returncode": proc.returncode,
            "stdout": proc.stdout[-12000:],
            "stderr": proc.stderr[-4000:],
        }

        match = re.search(r"SESSION_ID=([\w-]+)", proc.stdout)
        if match and f"INJECTED_DROP seq={DROP_SEQUENCE}" in proc.stdout:
            # From here on this run owns a gap and must clean it up.
            session_id = match.group(1)

        record("sender_completed", proc.returncode == 0)
        record("sender_session_captured", match is not None)
        record("drop_injected", session_id is not None)

        gap_seen = wait_until(
            lambda: session_gap_query(
                args.prometheus, session_id, SYMBOL
            ) == 1,
            args.timeout,
        )

        report["gap_detected"] = {
            "snapshot": snapshot(args.prometheus),
            "session_id": session_id,
            "session_unresolved_gaps": session_gap_query(
                args.prometheus, session_id, SYMBOL
            ),
        }

        record(
            "session_gap_detected",
            gap_seen,
            report["gap_detected"],
        )

        if baseline["clean"]:
            firing = wait_until(
                lambda: gap_alert_state(args.prometheus) == "firing",
                args.timeout,
            )
            record(
                "critical_gap_alert_firing",
                firing,
                {"alert_state": gap_alert_state(args.prometheus)},
            )

        replay = replay_command(sender, session_id)

        result = subprocess.run(
            replay, capture_output=True, text=True, timeout=15
        )

        report["replay"] = {
            "command": replay,
            "returncode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }

        record(
            "replay_sent",
            result.returncode == 0
            and "REPLAY_SENT" in result.stdout,
        )

        base_recoveries = initial["metrics"]["feed_gap_recoveries_total"]

        recovered = wait_until(
            lambda: (
                session_gap_query(
                    args.prometheus, session_id, SYMBOL
                ) == 0
                and (
                    prom_query(
                        args.prometheus,
                        'feed_gap_recoveries_total{job="market-data-network"}',
                    ) or 0
                ) > (base_recoveries or 0)
            ),
            args.timeout,
        )

        report["recovered"] = {
            "snapshot": snapshot(args.prometheus),
            "session_id": session_id,
            "session_unresolved_gaps": session_gap_query(
                args.prometheus, session_id, SYMBOL
            ),
        }

        record(
            "session_gap_recovered",
            recovered,
            report["recovered"],
        )

        if baseline["clean"]:
            resolved = wait_until(
                lambda: gap_alert_state(args.prometheus) == "inactive",
                args.timeout,
            )
            record(
                "gap_alert_resolved",
                resolved,
                {"alert_state": gap_alert_state(args.prometheus)},
            )

    finally:
        if session_id is not None and not recovered:
            report["cleanup"] = cleanup_gap(sender, session_id)


def cleanup_gap(sender, session_id):
    """Replay this run's dropped sequence so a failed run leaves no gap."""
    cmd = replay_command(sender, session_id)
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=15
        )
    except (OSError, subprocess.SubprocessError) as exc:
        outcome = {"sent": False, "error": f"{type(exc).__name__}: {exc}"}
    else:
        outcome = {
            "sent": result.returncode == 0 and "REPLAY_SENT" in result.stdout,
            "returncode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
    outcome["command"] = cmd
    print(
        f"CLEANUP replayed seq={DROP_SEQUENCE} session_id={session_id} "
        f"sent={outcome['sent']}",
        flush=True,
    )
    return outcome


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument(
        "--mode",
        choices=("health", "gap-replay", "stale-recovery"),
        default="health",
    )

    parser.add_argument(
        "--prometheus",
        default="http://127.0.0.1:9090",
    )

    parser.add_argument(
        "--sender",
        default="labs/market-data-network/feed_sender.py",
    )

    parser.add_argument(
        "--output-dir",
        default="artifacts/incidents",
    )

    parser.add_argument(
        "--timeout",
        type=int,
        default=90,
    )

    parser.add_argument(
        "--pause-seconds",
        type=int,
        default=20,
    )

    parser.add_argument(
        "--rate",
        type=int,
        default=10,
    )

    args = parser.parse_args()

    report = {
        "schema_version": 1,
        "run_id": str(uuid.uuid4()),
        "mode": args.mode,
        "started_at_utc": utcnow(),
        "passed": False,
        "steps": [],
        "error": None,
    }

    def record(name, ok, details=None):
        report["steps"].append({
            "name": name,
            "passed": bool(ok),
            "at_utc": utcnow(),
            "details": details,
        })
        print(f'{"PASS" if ok else "FAIL"} {name}', flush=True)
        if not ok:
            raise RuntimeError(f"Validation failed: {name}")

    try:
        initial = snapshot(args.prometheus)
        report["initial"] = initial

        record(
            "prometheus_target_up",
            initial["up"] == 1,
            initial["up"],
        )

        record(
            "alert_rules_present_and_healthy",
            all(
                initial["alerts"].get(name, {}).get("health") == "ok"
                for name in ALERTS
            ),
            initial["alerts"],
        )

        if args.mode == "gap-replay":
            run_gap_replay(args, initial, report, record)

        if args.mode == "stale-recovery":
            sender = pathlib.Path(args.sender)
            record("sender_exists", sender.is_file(), str(sender))

            record(
                "valid_sender_parameters",
                args.rate > 0 and args.pause_seconds >= 20,
                {
                    "rate": args.rate,
                    "pause_seconds": args.pause_seconds,
                },
            )

            # Allow enough time for Prometheus to observe
            # the healthy baseline, interruption, and recovery.
            duration = args.pause_seconds + 60
            pause_after = args.rate * 15

            cmd = [
                sys.executable, "-u", str(sender),
                "--continuous",
                "--rate", str(args.rate),
                "--duration", str(duration),
                "--pause-after", str(pause_after),
                "--pause-seconds", str(args.pause_seconds),
            ]

            report["sender_command"] = cmd

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            try:
                baseline = initial["metrics"]["feed_packets_received_total"]

                healthy = wait_until(
                    lambda: (
                        prom_query(
                            args.prometheus,
                            'feed_packets_received_total{job="market-data-network"}',
                        ) > baseline
                        and prom_query(
                            args.prometheus,
                            'feed_stale{job="market-data-network"}',
                        ) == 0
                        and alert_states(args.prometheus)
                        .get("MarketDataFeedStale", {})
                        .get("state") == "inactive"
                    ),
                    args.timeout,
                )

                report["healthy"] = snapshot(args.prometheus)
                record(
                    "healthy_feed_established",
                    healthy,
                    report["healthy"],
                )

                stale_detected = wait_until(
                    lambda: (
                        prom_query(
                            args.prometheus,
                            'feed_stale{job="market-data-network"}',
                        ) == 1
                        and alert_states(args.prometheus)
                        .get("MarketDataFeedStale", {})
                        .get("state") == "firing"
                    ),
                    args.timeout,
                )

                report["stale_detected"] = snapshot(args.prometheus)
                record(
                    "stale_feed_alert_firing",
                    stale_detected,
                    report["stale_detected"],
                )

                recovery_baseline = report["stale_detected"][
                    "metrics"
                ]["feed_packets_received_total"]

                recovered = wait_until(
                    lambda: (
                        prom_query(
                            args.prometheus,
                            'feed_packets_received_total{job="market-data-network"}',
                        ) > recovery_baseline
                        and prom_query(
                            args.prometheus,
                            'feed_stale{job="market-data-network"}',
                        ) == 0
                        and alert_states(args.prometheus)
                        .get("MarketDataFeedStale", {})
                        .get("state") == "inactive"
                    ),
                    args.timeout,
                )

                report["recovered"] = snapshot(args.prometheus)
                record(
                    "stale_feed_recovered_and_alert_resolved",
                    recovered,
                    report["recovered"],
                )

            finally:
                if proc.poll() is None:
                    proc.terminate()

                try:
                    stdout, stderr = proc.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    stdout, stderr = proc.communicate()

                report["sender"] = {
                    "returncode": proc.returncode,
                    "stdout": stdout[-12000:],
                    "stderr": stderr[-4000:],
                }

                # Extract timestamped sender events.
                from datetime import datetime

                events = {}

                for line in stdout.splitlines():
                    if line.startswith(("INJECTED_PAUSE", "INJECTED_RESUME")):
                        match = re.search(
                            r"timestamp=([0-9.]+).*session_id=([^\s]+)",
                            line,
                        )

                        if match:
                            name = (
                                "pause"
                                if line.startswith("INJECTED_PAUSE")
                                else "resume"
                            )
                            events[name] = {
                                "timestamp": float(match.group(1)),
                                "session_id": match.group(2),
                            }

                report["injection_events"] = events

                if "pause" in events and "resume" in events:
                    report["session_correlated"] = (
                        events["pause"]["session_id"]
                        == events["resume"]["session_id"]
                    )

                    firing = next(
                        (
                            s for s in report["steps"]
                            if s["name"] == "stale_feed_alert_firing"
                        ),
                        None,
                    )

                    recovered = next(
                        (
                            s for s in report["steps"]
                            if s["name"]
                            == "stale_feed_recovered_and_alert_resolved"
                        ),
                        None,
                    )

                    if firing and recovered:
                        firing_ts = datetime.fromisoformat(
                            firing["at_utc"]
                        ).timestamp()

                        recovered_ts = datetime.fromisoformat(
                            recovered["at_utc"]
                        ).timestamp()

                        report["incident_timing"] = {
                            "observed_detection_latency_seconds": round(
                                firing_ts - events["pause"]["timestamp"], 3
                            ),
                            "observed_recovery_latency_seconds": round(
                                recovered_ts - events["resume"]["timestamp"], 3
                            ),
                            "injected_pause_duration_seconds": round(
                                events["resume"]["timestamp"]
                                - events["pause"]["timestamp"], 3
                            ),
                        }

        if args.mode == "stale-recovery":
            events = report.get("injection_events", {})
            timing = report.get("incident_timing", {})

            record(
                "injection_events_captured",
                "pause" in events and "resume" in events,
                events,
            )

            record(
                "sender_session_correlated",
                report.get("session_correlated") is True,
                events,
            )

            detection = timing.get("observed_detection_latency_seconds")
            recovery = timing.get("observed_recovery_latency_seconds")
            duration = timing.get("injected_pause_duration_seconds")

            record(
                "incident_timing_valid",
                all(
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and 0 <= value <= args.timeout
                    for value in (detection, recovery)
                )
                and isinstance(duration, (int, float))
                and not isinstance(duration, bool)
                and abs(duration - args.pause_seconds) <= 1.0,
                timing,
            )

        report["passed"] = True

    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        print("ERROR:", report["error"], file=sys.stderr)

    finally:
        report["finished_at_utc"] = utcnow()
        output = pathlib.Path(args.output_dir)
        output.mkdir(parents=True, exist_ok=True)

        filename = output / (
            f'{args.mode}-'
            f'{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%SZ}-'
            f'{report["run_id"][:8]}.json'
        )

        filename.write_text(json.dumps(report, indent=2) + "\n")
        print(f"EVIDENCE={filename}")
        print(f'RESULT={"PASS" if report["passed"] else "FAIL"}')

    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
