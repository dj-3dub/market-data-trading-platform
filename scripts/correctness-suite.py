"""Isolated feed lab: duplicate/gap handling and a crash at the checkpoint boundary.

Starts a one-off strategy container on a private multicast group with its own
state volume and gap repair disabled, then sends the replay fixture to it as
feed datagrams. Does not touch the live feed group or remove its volumes.

The harness plays the feed and its retransmission service: it resends a
datagram only while the engine's durable `received` count shows it was never
committed, which is exactly what happens when the engine crashes before its
checkpoint. A crash after the checkpoint must not cause a resend, and a
resend of a committed tick could only show up as a duplicate.
"""
import json
import argparse
from pathlib import Path
import random
import signal
import subprocess
import time
from evidence import compose_workload, new_report, save_report

ROOT = Path(__file__).resolve().parents[1]
PORT = 31099
SENDER = ("import socket, sys\n"
          "s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
          "s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)\n"
          "s.sendto(sys.stdin.buffer.read(), (sys.argv[1], int(sys.argv[2])))\n")


def command(args, input=None):
    return subprocess.run(args, cwd=ROOT, input=input, capture_output=True, text=True,
                          check=True, timeout=90).stdout.strip()


def eventually(check, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = check()
            if result:
                return result
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            pass
        time.sleep(0.5)
    raise TimeoutError("Correctness experiment did not reach the expected state")


def datagrams():
    """Fixture rows as feed datagrams. Rows that are not a JSON object travel
    as raw malformed datagrams, so the engine must quarantine them itself."""
    for line in (ROOT / "fixtures/replay-v1.jsonl").read_text().splitlines():
        payload = json.loads(line)["payload"]
        try:
            tick = json.loads(payload)
        except ValueError:
            tick = None
        if isinstance(tick, dict):
            yield json.dumps({"feed_version": 1, "sent_at_ns": time.time_ns(), "tick": tick})
        else:
            yield payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--boundary", choices=["before", "after"], default="after")
    args = parser.parse_args()
    report = new_report(ROOT, "feed-correctness", {"crash_boundary": args.boundary, "fixed_test_clock": 1000})
    report["workload"] = compose_workload(ROOT)
    token = report["run_id"][:12]
    container = volume = "correctness-" + token
    # A private group: the live engine is bound to its own group address.
    group = f"239.192.10.{random.randint(100, 250)}"
    report["parameters"]["feed"] = f"{group}:{PORT}"
    created_container = created_volume = False
    expected = json.loads((ROOT / "fixtures/replay-v1.expected.json").read_text())
    stream = "00000000000000000000000000000001"
    # Fixture seq2 causes a BUY then an abrupt process exit at the checkpoint.
    crash_id = f"{stream}:FAKE:2"
    try:
        created_volume = True
        command(["docker", "volume", "create", volume])
        created_container = True
        command(["docker", "compose", "run", "-d", "--no-deps", "--name", container,
                 "-e", f"FEED_GROUP={group}", "-e", f"FEED_PORT={PORT}", "-e", "FEED_RETRANSMIT_URL=",
                 "-e", "STRATEGY_STATE_DIR=/experiment", "-e", f"STRATEGY_CRASH_EVENT_ID={crash_id}",
                 "-e", "STRATEGY_TEST_MODE=1", "-e", "STRATEGY_TEST_CLOCK_SECONDS=1000",
                 "-e", f"STRATEGY_CRASH_BOUNDARY={args.boundary}",
                 "-v", f"{volume}:/experiment", "strategy-engine"])
        command(["docker", "update", "--restart=unless-stopped", container])

        def state():
            raw = json.loads(command(["docker", "exec", container, "curl", "-fsS", "--max-time", "5",
                                       "http://localhost:7002/integrity"]))
            # ASP.NET HTTP JSON uses camelCase; native replay preserves C# names.
            return {key[:1].upper() + key[1:]: value for key, value in raw.items()}

        def restarts():
            return int(command(["docker", "inspect", "-f", "{{.RestartCount}}", container]))

        def send(datagram):
            command(["docker", "compose", "exec", "-T", "market-data", "python", "-c", SENDER, group, str(PORT)],
                    input=datagram)

        eventually(state)
        resent = 0
        # Fixed clock makes business outcomes independent of restart duration.
        for index, datagram in enumerate(datagrams()):
            for attempt in range(3):
                restarts_before = restarts()
                eventually(state)  # never send into a restarting engine
                send(datagram)

                def settled():
                    current = state()
                    if current["Received"] > index:
                        return "committed"
                    # Restarted without committing it: the delivery was lost.
                    return "lost" if restarts() > restarts_before else None
                if eventually(settled, timeout=60) == "committed":
                    break
                resent += 1
            else:
                raise RuntimeError(f"Fixture row {index} was never committed")
        final = eventually(lambda: (lambda current: current if current["Received"] == index + 1 else None)(state()))
        for key, value in expected.items():
            if final[key] != value:
                raise AssertionError(f"{key}: expected {value}, received {final[key]}")
        restart_count = restarts()
        if restart_count < 1:
            raise AssertionError("Checkpoint crash hook did not cause a process restart")
        if (args.boundary == "before") != (resent == 1):
            raise AssertionError(f"Expected exactly {'one resend' if args.boundary == 'before' else 'no resend'}, "
                                 f"made {resent}")
        report.update(passed=True, totals={key: final[key] for key in expected}, restart_count=restart_count,
                      resent_datagrams=resent,
                      checks={"fixture_outcomes": True, "checkpoint_crash_recovery": True, "no_duplicate_buy": True,
                              "resend_only_when_uncommitted": True})
    except BaseException as error:
        report["error"] = str(error)
        raise
    finally:
        cleanup_errors = []
        for needed, cleanup_args in (
            (created_container, ["docker", "rm", "-f", container]),
            (created_volume, ["docker", "volume", "rm", volume]),
        ):
            if needed:
                try:
                    command(cleanup_args)
                except Exception as error:
                    cleanup_errors.append(str(error))
        if cleanup_errors:
            report.update(passed=False, cleanup_errors=cleanup_errors)
        save_report(ROOT, report, f"correctness-{args.boundary}")
        print(json.dumps(report))
        if cleanup_errors:
            raise RuntimeError("Experiment cleanup needs attention; see correctness report")


if __name__ == "__main__":
    def interrupted(signum, frame):
        raise KeyboardInterrupt(f"signal {signum}")
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    main()
