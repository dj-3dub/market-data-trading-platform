#!/usr/bin/env python3
"""CPU contention experiment: application latency against the kernel signal.

Runs three equal phases and degrades the producer's CPU only in the middle:

    baseline  ->  contention  ->  recovery

Two modes:

* ``contention``: pin the producer to one CPU for all phases and load that CPU
  with stress-ng in the middle one (run-queue competition).
* ``quota``: apply a container CPU limit (``docker update --cpus``) in the
  middle phase, so the kernel throttles the cgroup once it spends its quota in
  each 100 ms period, the classic container CPU-limit latency problem.

For each phase it reads, from Prometheus, the producer's timer overshoot and
cycle latency, end-to-end tick latency, and Wacker-Watch's off-CPU intervals
of 1-10 ms for the producer threads (comm "md-producer"). Run-queue waits
land in that band, while brief I/O blocks fall below 1 ms and the sleeps
between ticks above 10 ms, as long as TICK_INTERVAL_SECONDS exceeds 10 ms.
CFS throttling parks the cgroup until the next 100 ms period, so it shows as
off-CPU intervals over 50 ms, which only stand out when ticks are faster than
that (e.g. TICK_INTERVAL_SECONDS=0.015).

The producer's CPU affinity and limit are always restored, even on failure.
The container's cgroup throttling counters are recorded for every phase.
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
# Wacker-Watch bucket bounds (ns) for the run-queue wait band.
WAIT_BAND_LOW_LE = "1e+06"   # 1 ms
WAIT_BAND_HIGH_LE = "1e+07"  # 10 ms
LONG_OFF_CPU_LE = "5e+07"    # 50 ms, the largest finite bucket
SCRAPE_SETTLE_SECONDS = 12  # two 5 s scrapes plus margin
# A p99 needs enough samples to mean anything: 1000 per phase puts ten
# observations above it. At 1 tick/s a 180 s phase has only ~180.
MIN_PHASE_SAMPLES = 1000
# A change counts when it is this many times larger than the run's own
# baseline-to-recovery difference (with a floor of 1% of baseline), so the
# rule adapts to each signal's noise instead of using one fixed ratio.
SIGNAL_TO_NOISE = 5.0
NOISE_FLOOR = 0.01


def quantile(metric, q, window, selector=""):
    return (
        f"histogram_quantile({q}, sum by (le) "
        f"(increase({metric}_bucket{selector}[{window}s])))"
    )


def phase_queries(window):
    w = window
    md = f'{{process_name="{PRODUCER_COMM}"}}'
    def bucket(le):
        return (f'sum(rate(wacker_watch_off_cpu_duration_ns_bucket'
                f'{{process_name="{PRODUCER_COMM}",le="{le}"}}[{w}s]))')
    return {
        "overshoot_p50_ms": quantile("market_data_producer_wait_overshoot_seconds", 0.5, w),
        "overshoot_p99_ms": quantile("market_data_producer_wait_overshoot_seconds", 0.99, w),
        "producer_cycle_p99_ms": quantile("market_data_producer_cycle_seconds", 0.99, w),
        "end_to_end_p99_ms": quantile("strategy_tick_latency_seconds", 0.99, w),
        "ticks_per_second": f"sum(rate(market_data_messages_published_total[{w}s]))",
        "overshoot_samples":
            f"sum(increase(market_data_producer_wait_overshoot_seconds_count[{w}s]))",
        "producer_wait_band_per_second":
            f"{bucket(WAIT_BAND_HIGH_LE)} - {bucket(WAIT_BAND_LOW_LE)}",
        "producer_sub_ms_off_cpu_per_second": bucket(WAIT_BAND_LOW_LE),
        "producer_long_off_cpu_per_second": f'{bucket("+Inf")} - {bucket(LONG_OFF_CPU_LE)}',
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


def cgroup_cpu_stat(container):
    """Read the container's cgroup v2 cpu.stat, or None where unavailable."""
    full_id = docker("inspect", "-f", "{{.Id}}", container)
    for path in (Path(f"/sys/fs/cgroup/system.slice/docker-{full_id}.scope/cpu.stat"),
                 Path(f"/sys/fs/cgroup/docker/{full_id}/cpu.stat")):
        try:
            return dict(
                (key, int(value)) for key, value in
                (line.split() for line in path.read_text().splitlines())
            )
        except OSError:
            continue
    return None


def throttling_delta(before, after, seconds):
    if before is None or after is None:
        return None
    periods = after["nr_periods"] - before["nr_periods"]
    throttled = after["nr_throttled"] - before["nr_throttled"]
    return {
        "periods": periods,
        "throttled_periods": throttled,
        "throttled_ratio": round(throttled / periods, 3) if periods else 0.0,
        "throttled_ms_per_second": round(
            (after["throttled_usec"] - before["throttled_usec"]) / 1000 / seconds, 2),
        "cpu_ms_per_second": round((after["usage_usec"] - before["usage_usec"]) / 1000 / seconds, 2),
    }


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


def signal_observation(values, samples):
    """Classify one signal from its (baseline, contention, recovery) values.

    Returns 'rose_and_recovered', 'fell_and_recovered', 'no_clear_effect' or
    'insufficient_samples'.
    """
    if any(count is None or count < MIN_PHASE_SAMPLES for count in samples):
        return "insufficient_samples"
    base, load, rec = values
    if base is None or load is None or rec is None:
        return "insufficient_samples"
    noise = max(abs(rec - base), NOISE_FLOOR * abs(base))
    change = load - base
    if noise and abs(change) >= SIGNAL_TO_NOISE * noise:
        return "rose_and_recovered" if change > 0 else "fell_and_recovered"
    if not noise and change:
        return "rose_and_recovered" if change > 0 else "fell_and_recovered"
    return "no_clear_effect"


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--prometheus", default="http://localhost:9090")
    parser.add_argument("--mode", choices=("contention", "quota"), default="contention")
    parser.add_argument("--cpu", type=int, default=os.cpu_count() - 1,
                        help="contention: CPU to pin the producer to and load (default: last CPU)")
    parser.add_argument("--workers", type=int, default=4,
                        help="contention: stress-ng CPU workers on that CPU")
    parser.add_argument("--cpus", type=float, default=0.1,
                        help="quota: container CPU limit during the middle phase")
    parser.add_argument("--phase", type=int, default=180, help="seconds per phase")
    parser.add_argument("--output-dir", default=str(ROOT / "artifacts/performance"))
    args = parser.parse_args()

    if args.phase < 60:
        parser.error("--phase must be at least 60 seconds")
    if args.cpus <= 0:
        parser.error("--cpus must be positive")

    preflight(args.prometheus, args.cpu)

    container = compose_container("market-data")
    original_cpuset = docker("inspect", "-f", "{{.HostConfig.CpusetCpus}}", container)
    original_nano_cpus = int(docker("inspect", "-f", "{{.HostConfig.NanoCpus}}", container))
    restore_cpuset = original_cpuset or f"0-{os.cpu_count() - 1}"
    # `docker update --cpus 0` silently keeps the limit; the host's CPU count
    # is the closest live equivalent to "unlimited".
    restore_cpus = original_nano_cpus / 1e9 if original_nano_cpus else os.cpu_count()
    phases = {}
    stress = None
    limited = False

    try:
        if args.mode == "contention":
            docker("update", "--cpuset-cpus", str(args.cpu), container)
            print(f"Pinned market-data to CPU {args.cpu}; settling for {args.phase}s")
            time.sleep(args.phase)  # windows below then contain pinned samples only

        for name in ("baseline", "contention", "recovery"):
            started = time.time()
            cpu_before = cgroup_cpu_stat(container)
            print(f"Phase {name}: {args.phase}s")
            if name == "contention" and args.mode == "contention":
                stress = subprocess.Popen(
                    ["stress-ng", "--cpu", str(args.workers), "--taskset", str(args.cpu),
                     "--timeout", f"{args.phase}s", "--quiet"],
                )
            if name == "contention" and args.mode == "quota":
                limited = True
                docker("update", "--cpus", str(args.cpus), container)
            time.sleep(args.phase)
            if stress is not None:
                stress.wait(timeout=30)
                stress = None
            if limited:
                docker("update", "--cpus", str(restore_cpus), container)
                limited = False
            finished = time.time()
            cpu_after = cgroup_cpu_stat(container)
            time.sleep(SCRAPE_SETTLE_SECONDS)
            phases[name] = {
                "started_at_utc": datetime.fromtimestamp(started, timezone.utc).isoformat(),
                "finished_at_utc": datetime.fromtimestamp(finished, timezone.utc).isoformat(),
                "metrics": measure(args.prometheus, args.phase, finished),
                "cgroup_cpu": throttling_delta(cpu_before, cpu_after, finished - started),
            }
            print(json.dumps({k: phases[name][k] for k in ("metrics", "cgroup_cpu")}, indent=2))
    finally:
        if stress is not None:
            stress.kill()
        if limited:
            docker("update", "--cpus", str(restore_cpus), container)
        if args.mode == "contention":
            docker("update", "--cpuset-cpus", restore_cpuset, container)
            print(f"Restored market-data cpuset to {restore_cpuset}")
        else:
            print(f"Restored market-data CPU limit to {restore_cpus:g} CPUs")

    base, load, rec = (phases[p]["metrics"] for p in ("baseline", "contention", "recovery"))
    keys = ("overshoot_p99_ms", "producer_cycle_p99_ms", "end_to_end_p99_ms",
            "producer_wait_band_per_second", "producer_long_off_cpu_per_second")
    comparison = {
        key: {
            "contention_vs_baseline": ratio(load[key], base[key]),
            "recovery_vs_baseline": ratio(rec[key], base[key]),
        }
        for key in keys
    }

    samples = [phases[p]["metrics"]["overshoot_samples"] for p in phases]

    report = {
        "schema_version": 1,
        "experiment": "cpu-contention",
        "config": {
            "mode": args.mode,
            "cpu": args.cpu if args.mode == "contention" else None,
            "stress_workers": args.workers if args.mode == "contention" else None,
            "cpu_limit": args.cpus if args.mode == "quota" else None,
            "phase_seconds": args.phase,
            "producer_comm": PRODUCER_COMM,
            "off_cpu_wait_band_ns": [float(WAIT_BAND_LOW_LE), float(WAIT_BAND_HIGH_LE)],
        },
        "git_commit": git_commit(),
        "host": {"hostname": platform.node(), "kernel": platform.release(), "cpu_count": os.cpu_count()},
        "phases": phases,
        "comparison": comparison,
        "observations": {
            "rule": (f">= {MIN_PHASE_SAMPLES} samples per phase; a change counts when it is "
                     f">= {SIGNAL_TO_NOISE:g}x the baseline-to-recovery difference "
                     f"(floor {NOISE_FLOOR:.0%} of baseline)"),
            **{key: signal_observation(
                [phases[p]["metrics"][key] for p in ("baseline", "contention", "recovery")],
                samples) for key in keys},
        },
        "limitations": [
            "One host and one run; ratios are not a benchmark.",
            "Histogram quantiles are bucket-interpolated estimates.",
            "The 1-10 ms band can include slow blocking I/O as well as run-queue waits.",
            "md-producer covers the producer thread, which journals each tick and sends its datagram itself.",
            "Contention mode pins the producer to one CPU, itself a change from the default deployment.",
            "docker update leaves an explicit cpuset or CPU limit; recreate the container to clear it.",
        ],
    }

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    output = output_dir / f"cpu-{args.mode}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({"comparison": comparison, "observations": report["observations"]}, indent=2))
    print(f"\nEvidence saved: {output}")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
