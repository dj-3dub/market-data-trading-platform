# CPU pressure: application latency against the kernel signal

> **Historical record.** This page documents the Kafka pipeline. The producer thread `md-producer` and the off-CPU method are unchanged; the Kafka sender thread no longer exists.

The platform's central claim is that application metrics alone cannot explain
a latency spike. This experiment tests that claim directly: it degrades the
producer's CPU in two different ways and asks whether the eBPF off-CPU signal
from Wacker-Watch tells them apart where application metrics cannot.

## Method

`make cpu-experiment` runs `scripts/performance/cpu_contention.py`. There are
three 180 s phases, and only the middle one is degraded:

```text
baseline  ->  degraded  ->  recovery
```

| Mode | What changes in the middle phase |
|------|----------------------------------|
| `contention` | The producer is pinned to one CPU for all phases; 4 `stress-ng` workers load that CPU (run-queue competition) |
| `quota` | `docker update --cpus N` caps the container; CFS throttles it once it spends its quota in a 100 ms period |

Each phase records:
- **Application:** producer timer overshoot, cycle and end-to-end p99.
- **Kernel:** off-CPU intervals for the producer threads (`comm md-producer`), grouped by duration band.
- **Cgroup:** throttling counters from the container's `cpu.stat`.

The producer's cpuset and CPU limit are restored in a `finally` block.

```bash
make agent-up                                    # Wacker-Watch must be running
TICK_INTERVAL_SECONDS=0.015 docker compose up -d market-data   # ~48 ticks/s
make cpu-experiment CPU_MODE=contention
make cpu-experiment CPU_MODE=quota CPU_LIMIT=0.2
docker compose up -d market-data                 # back to defaults
```

## Results (48 ticks/s, 8 vCPU lab VM, 2026-11-29)

The producer container averaged **0.237 CPUs** at this rate.

| Signal (baseline → degraded → recovery) | Run-queue contention | CPU limit 0.3 | CPU limit 0.2 |
|---|---|---|---|
| Timer overshoot p99 (ms) | **0.93 → 4.67 → 0.80** | 0.97 → 0.97 → 1.22 | 0.89 → 2.44 → 0.94 |
| Producer cycle p99 (ms) | 13.1 → 16.7 → 12.5 | 16.2 → 19.4 → 16.3 | **13.8 → 60.1 → 14.3** |
| End-to-end p99 (ms) | 11.0 → 11.8 → 10.0 | 16.7 → 16.4 → 15.1 | **10.0 → 37.3 → 11.9** |
| Throughput (ticks/s) | 48 → 48 → 48 | 47 → 47 → 48 | **48 → 40.6 → 48** |
| Kernel: 1–10 ms off-CPU (/s) | **52.5 → 65.5 → 52.8** | 53.5 → 53.2 → 53.1 | 53.4 → 44.6 → 53.1 |
| Kernel: < 1 ms off-CPU (/s) | 171.6 → 128.6 → 171.9 | 296 → 293 → 298 | 302 → 248 → 298 |
| Kernel: > 50 ms off-CPU (/s) | 0 → 0 → 0 | 0 → 0.01 → 0.01 | **0.01 → 1.19 → 0** |
| Cgroup periods throttled | 0 | 0 → 7.3% → 0 | **0 → 94.8% → 0** |

Every phase had 7,300–8,800 overshoot samples, so each p99 rests on 70 or
more observations. A second contention run (`…T220810Z`) reproduced the
first: overshoot p99 0.50 → 4.73 → 0.62 ms and 1–10 ms off-CPU
52.7 → 65.4 → 52.7 per second.

## What it shows

**The two mechanisms leave different kernel fingerprints.**

- **Run-queue contention** moves off-CPU time from brief blocks (< 1 ms, −25%)
  into multi-millisecond waits (1–10 ms, +25%). Those are the waits behind
  stress workers for a turn on the CPU. The application sees it mainly as
  timer overshoot (5×); cycle and end-to-end p99 move less than 20%.
- **CPU throttling** does not raise the 1–10 ms band at all. Instead,
  off-CPU intervals **over 50 ms** appear, which nothing else produces at this
  tick rate: the producer sleeps 15 ms between ticks. That is the cgroup
  parked until its next quota period. The application sees large cycle and
  end-to-end tails and lost throughput, while overshoot rises only 2.7×.

With application metrics alone, a rising p99 looks the same in both cases.
The kernel band says which one it is, and therefore whether the fix is CPU
isolation or a larger CPU limit.

**A limit just above average use is cheap here.** At 0.3 CPUs, about 25% over
the average, the cgroup was throttled in 7% of periods and only cycle p99
moved (+19%). Below average use (0.2 CPUs) throttling was near-continuous, and
the producer could no longer keep its rate.

**At 1 tick/s the experiment shows nothing**
(`cpu-contention-20261129T213407Z`). Each phase has only ~180 samples, so a
p99 rests on about two observations, and baseline and recovery differed by
4.5× on their own. The script now refuses to call an effect with fewer than
1,000 samples per phase. The mostly-sleeping producer also gives the
scheduler little to delay at that rate.

## How effects are called

A signal changed if, with at least 1,000 samples per phase, the degraded value
differs from baseline by at least **5× the baseline-to-recovery difference**
(with a floor of 1% of baseline). Each signal is judged against its own
noise: the 1–10 ms band rose only 25%, but against under 1% noise. The
verdicts are in each report's `observations`.

## Limitations

- One host and a small number of runs; the ratios are not a benchmark.
- Quantiles are bucket-interpolated; Wacker-Watch buckets are coarse (1, 2.5,
  5, 10, 50 ms), so bands are counted between bucket bounds.
- The 1–10 ms band can include slow blocking I/O as well as run-queue waits.
- `md-producer` covers the producer thread and the Kafka sender thread it
  creates, which inherits the name.
- Contention mode pins the producer, itself a departure from the default
  deployment. `docker update` leaves an explicit cpuset or limit behind;
  recreate the container to clear it.

## Evidence

[`evidence/`](evidence/) holds each report as generated:

| Report | Mode | Script commit | Note |
|---|---|---|---|
| `cpu-contention-20261129T213407Z` | contention, 1 tick/s | `1e10ecd` | Too few samples per phase |
| `cpu-quota-20261129T215532Z` | quota 0.3 | `f43d941` | Kernel field is the older ≤ 50 ms cut |
| `cpu-contention-20261129T220810Z` | contention | `f43d941` | Kernel field is the older ≤ 50 ms cut |
| `cpu-contention-20261129T222157Z` | contention | `e87a1f3` | |
| `cpu-quota-20261129T223135Z` | quota 0.2 | `e87a1f3` | |

The older reports' `observations` use the earlier fixed-ratio rule, and the
band over 50 ms was added afterwards. For those, the band values in the table
were computed from the same Prometheus data over each report's phase windows.
