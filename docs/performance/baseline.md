# Performance baseline

Where the time goes between a tick being generated and the strategy acting on
it, measured on the local Compose lab at two producer rates. These are
observations from one host, not a benchmark to compare against other systems.

## What is measured

| Metric | Stage |
|--------|-------|
| `market_data_journal_prepare_seconds` | Write the next tick to the SQLite outbox |
| `market_data_kafka_publish_seconds` | Synchronous Kafka send until the broker acknowledges |
| `market_data_journal_ack_seconds` | Mark the tick acknowledged in the outbox |
| `market_data_producer_cycle_seconds` | One full producer iteration, excluding the wait |
| `market_data_producer_wait_seconds` | Actual wait between iterations |
| `market_data_producer_wait_overshoot_seconds` | How late the wait ends beyond `TICK_INTERVAL_SECONDS` |
| `strategy_tick_latency_seconds` | End to end: tick generation to strategy processing |
| `strategy_processing_time_seconds` | Strategy work per tick, including its checkpoint |

`scripts/performance/baseline_v3.py` reads counter and bucket **deltas between
Prometheus scrapes** inside the window. It refuses the run if a counter resets,
buckets disagree on scrape times, or the producer container restarts.

## Reproduce

```bash
make up
make baseline                          # 300 s at the default 1 tick/s
TICK_INTERVAL_SECONDS=0.015 docker compose up -d market-data
sleep 360                              # let rate windows hold only the new rate
make baseline
TICK_INTERVAL_SECONDS=1 docker compose up -d market-data
```

Reports are written to `artifacts/performance/baseline-v3-<UTC>.json`.

## Results

Host: 8 vCPU VM (Xeon E5-2699 v3), Debian 13, kernel 6.12. Single Kafka
broker and ZooKeeper in Compose, three symbols. 300 s per run, 2026-11-29.

| p50 / p95 / p99 (ms) | 1 tick/s (n = 293) | 48 ticks/s (n = 14,203) |
|---|---|---|
| Journal prepare | 0.78 / 1.87 / 2.45 | 0.75 / 0.98 / 1.75 |
| **Kafka publish** | **4.06 / 7.17 / 9.08** | **3.79 / 4.95 / 6.99** |
| Journal ack | 0.83 / 2.22 / 2.46 | 0.86 / 2.34 / **11.41** |
| Producer cycle | 6.39 / 9.03 / 12.07 | 6.10 / 7.45 / 16.52 |
| Strategy processing | 2.55 / 4.85 / 8.07 | 2.53 / 4.81 / 6.18 |
| End to end | 7.63 / 10.37 / 22.93 | 5.89 / 9.64 / 9.97 |
| Timer overshoot | 0.26 / 0.49 / 2.33 | 0.25 / 0.48 / 0.93 |

Throughput was 0.99 and 48.15 ticks/s; consumer lag peaked at 0 and 1 message.

## Reading the results

- **Kafka publish is the largest stage**, about 60% of each producer cycle at
  either rate. The two SQLite outbox steps together cost about 1.6 ms at the
  median.
- **Under load the tail moves to the outbox.** At 48 ticks/s the journal
  acknowledgment p99 rises from 2.5 ms to 11.4 ms while its median does not
  move, and it drives the cycle p99 from 12 ms to 16.5 ms. That pattern fits
  occasional slow SQLite commits rather than steady saturation.
- **End-to-end p99 is not worse at the higher rate.** At 1 tick/s the p99
  rests on about three observations, so 22.9 ms is a weak estimate; the 48/s
  run's 10 ms p99 comes from 14,000 samples.
- **The producer timer is accurate.** Waits overshoot the interval by a
  quarter of a millisecond at the median and stay under 1 ms at p99 under load,
  which makes overshoot a sensitive indicator of scheduling delay.
  The [CPU pressure experiment](cpu-experiment.md) puts that to the test.

## Limitations

- One host, one run per rate, on a VM that also runs the rest of the stack.
- Quantiles are interpolated within histogram buckets. The stage histograms
  use fine buckets (0.5 ms to 5 s); the older `price_tick_latency_seconds`
  uses the client's default buckets and is too coarse to compare with them.
- Synchronous publish means one in-flight tick: this measures latency, not the
  producer's maximum throughput.
- The default stack runs with no CPU or memory limits.

## Evidence

[`evidence/`](evidence/) holds the two reports as generated. Both runs used
producer code from `main` at `dcbd0ed`. The `git.branch` field records the
branch checked out when collection finished, not the code inside the running
images, which were not rebuilt during the sweep.
