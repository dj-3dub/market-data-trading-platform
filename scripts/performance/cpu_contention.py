#!/usr/bin/env python3
"""CPU contention experiment: application latency against the kernel signal.

Pins the market-data producer to one CPU for three equal phases and loads
that CPU with stress-ng only in the middle one:

    baseline  ->  contention  ->  recovery

For each phase it reads, from Prometheus, the producer's timer overshoot and
cycle latency, end-to-end tick latency, and Wacker-Watch's short off-CPU
intervals (<= 50 ms) for the producer thread (comm "md-producer"). Sleep
intervals between ticks land in +Inf, so short intervals mean the thread was
taken off the CPU mid-work: the kernel view of the same contention.

The producer's CPU affinity is always restored, even on failure.
"""

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[2]
PRODUCER_COMM = "md-producer"
SHORT_OFF_CPU_LE = "5e+07"  # 50 ms, the largest finite Wacker-Watch bucket
SCRAPE_SETTLE_SECONDS = 12  # two 5 s scrapes plus margin


def quantile(metric, q, window, selector=""):
    return (
        f"histogram_quantile({q}, sum by (le) "
        f"(increase({metric}_bucket{selector}[{window}s])))"
    )


def phase_queries(window):
    w = window
    md = f'{{process_name="{PRODUCER_COMM}"}}'
    short = f'{{process_name="{PRODUCER_COMM}",le="{SHORT_OFF_CPU_LE}"}}'
    return {
        "overshoot_p50_ms": quantile("market_data_producer_wait_overshoot_seconds", 0.5, w),
        "overshoot_p99_ms": quantile("market_data_producer_wait_overshoot_seconds", 0.99, w),
        "producer_cycle_p99_ms": quantile("market_data_producer_cycle_seconds", 0.99, w),
        "end_to_end_p99_ms": quantile("strategy_tick_latency_seconds", 0.99, w),
        "ticks_per_second": f"sum(rate(market_data_messages_published_total[{w}s]))",
        "producer_short_off_cpu_per_second":
            f"sum(rate(wacker_watch_off_cpu_duration_ns_bucket{short}[{w}s]))",
        "producer_off_cpu_events_per_second":
            f"sum(rate(wacker_watch_off_cpu_duration_ns_count{md}[{w}s]))",
        "agent_events_per_second":
            f"sum(rate(wacker_watch_off_cpu_duration_ns_count[{w}s]))",
        "agent_lost_events":
            f"sum(increase(wacker_watch_lost_events_total[{w}s]))",
    }


MILLISECOND_KEYS = {"overshoot_p50_ms", "overshoot_p99_ms", "producer_cycle_p99_ms", "end_to_end_p99_ms"}


def query(base, expression, at=None):
    params = {"query": expression}
    if at is not None:
        params["time"] = f"{at:.3f}"
    with urlopen(f"{base.rstrip('/')}/api/v1/query?{urlencode(params)}", timeout=30) as response:
        payload = json.load(response)
    if payload.get("status") != "success":
        raise RuntimeError(f"Prometheus query failed: {expression}: {payload.get('error')}")
    result = payload["data"]["result"]
    if not result:
        return None
    value = float(result[0]["value"][1])
    return value if value == value else None  # NaN -> None


def measure(base, window, at):
    values = {}
    for name, expression in phase_queries(window).items():
        value = query(base, expression, at)
        if value is not None and name in MILLISECOND_KEYS:
            value *= 1000
        values[name] = value
    return values


def docker(*args):
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True).stdout.strip()


def compose_container(service):
    container = subprocess.run(
        ["docker", "compose", "ps", "-q", service],
        cwd=ROOT, check=True, capture_output=True, text=True,
    ).stdout.strip()
    if not container:
        raise RuntimeError(f"{service} container is not running")
    return container


def git_commit():
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, check=True, capture_output=True, text=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def preflight(base, cpu):
    if not shutil.which("stress-ng"):
        raise RuntimeError("stress-ng is required (apt install stress-ng)")
    if cpu < 0 or cpu >= os.cpu_count():
        raise RuntimeError(f"--cpu must be between 0 and {os.cpu_count() - 1}")
    if query(base, 'up{job="wacker-watch"}') != 1:
        raise RuntimeError("Wacker-Watch is not being scraped; start it with make agent-up")
    if not query(base, "sum(rate(wacker_watch_off_cpu_duration_ns_count[1m]))"):
        raise RuntimeError("Wacker-Watch is scraped but silent; restart or rebuild it first")
    if not query(base, f'sum(rate(wacker_watch_off_cpu_duration_ns_count{{process_name="{PRODUCER_COMM}"}}[1m]))'):
        raise RuntimeError(
            f'No off-CPU events for comm "{PRODUCER_COMM}"; rebuild market-data so the '
            "producer thread is named"
        )
    if query(base, "sum(rate(market_data_producer_wait_overshoot_seconds_count[1m]))") is None:
        raise RuntimeError("Producer overshoot histogram missing; rebuild market-data")


def ratio(after, before):
    if after is None or before in (None, 0):
        return None
    return round(after / before, 2)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--prometheus", default="http://localhost:9090")
    parser.add_argument("--cpu", type=int, default=os.cpu_count() - 1,
                        help="CPU to pin the producer to and load (default: last CPU)")
    parser.add_argument("--workers", type=int, default=4, help="stress-ng CPU workers on that CPU")
    parser.add_argument("--phase", type=int, default=180, help="seconds per phase")
    parser.add_argument("--output-dir", default=str(ROOT / "artifacts/performance"))
    args = parser.parse_args()

    if args.phase < 60:
        parser.error("--phase must be at least 60 seconds")

    preflight(args.prometheus, args.cpu)

    container = compose_container("market-data")
    original_cpuset = docker("inspect", "-f", "{{.HostConfig.CpusetCpus}}", container)
    restore_cpuset = original_cpuset or f"0-{os.cpu_count() - 1}"
    phases = {}
    stress = None

    try:
        docker("update", "--cpuset-cpus", str(args.cpu), container)
        print(f"Pinned market-data to CPU {args.cpu}; settling for {args.phase}s")
        time.sleep(args.phase)  # windows below then contain pinned samples only

        for name in ("baseline", "contention", "recovery"):
            started = time.time()
            print(f"Phase {name}: {args.phase}s")
            if name == "contention":
                stress = subprocess.Popen(
                    ["stress-ng", "--cpu", str(args.workers), "--taskset", str(args.cpu),
                     "--timeout", f"{args.phase}s", "--quiet"],
                )
            time.sleep(args.phase)
            if stress is not None:
                stress.wait(timeout=30)
                stress = None
            finished = time.time()
            time.sleep(SCRAPE_SETTLE_SECONDS)
            phases[name] = {
                "started_at_utc": datetime.fromtimestamp(started, timezone.utc).isoformat(),
                "finished_at_utc": datetime.fromtimestamp(finished, timezone.utc).isoformat(),
                "metrics": measure(args.prometheus, args.phase, finished),
            }
            print(json.dumps(phases[name]["metrics"], indent=2))
    finally:
        if stress is not None:
            stress.kill()
        docker("update", "--cpuset-cpus", restore_cpuset, container)
        print(f"Restored market-data cpuset to {restore_cpuset}")

    base, load, rec = (phases[p]["metrics"] for p in ("baseline", "contention", "recovery"))
    keys = ("overshoot_p99_ms", "producer_cycle_p99_ms", "end_to_end_p99_ms",
            "producer_short_off_cpu_per_second")
    comparison = {
        key: {
            "contention_vs_baseline": ratio(load[key], base[key]),
            "recovery_vs_baseline": ratio(rec[key], base[key]),
        }
        for key in keys
    }

    def rose_and_recovered(key):
        up, back = comparison[key]["contention_vs_baseline"], comparison[key]["recovery_vs_baseline"]
        return up is not None and back is not None and up > 1.5 and back < up

    report = {
        "schema_version": 1,
        "experiment": "cpu-contention",
        "config": {
            "cpu": args.cpu,
            "stress_workers": args.workers,
            "phase_seconds": args.phase,
            "producer_comm": PRODUCER_COMM,
            "short_off_cpu_threshold_ns": float(SHORT_OFF_CPU_LE),
        },
        "git_commit": git_commit(),
        "host": {"hostname": platform.node(), "kernel": platform.release(), "cpu_count": os.cpu_count()},
        "phases": phases,
        "comparison": comparison,
        "observations": {
            "application_signal_rose_and_recovered": rose_and_recovered("overshoot_p99_ms"),
            "kernel_signal_rose_and_recovered": rose_and_recovered("producer_short_off_cpu_per_second"),
        },
        "limitations": [
            "One host and one run; ratios are not a benchmark.",
            "Histogram quantiles are bucket-interpolated estimates.",
            "Short off-CPU intervals include brief blocking I/O as well as preemption.",
            "Pinning to one CPU is itself a change from the default deployment.",
            "docker update leaves an explicit cpuset; recreate the container to clear it.",
        ],
    }

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    output = output_dir / f"cpu-contention-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({"comparison": comparison, "observations": report["observations"]}, indent=2))
    print(f"\nEvidence saved: {output}")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
