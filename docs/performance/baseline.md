# Performance baseline

> **Historical record.** This page documents the Kafka pipeline (`market_data_kafka_publish_seconds`, consumer lag). The multicast producer exports `market_data_journal_append_seconds` and `market_data_feed_send_seconds` instead, and `make baseline` now reports feed sequence lag, one-way latency and clock sync; rerun it before comparing against these figures.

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
broker in KRaft mode (Confluent Platform 8.4.1, broker and controller in one
process), three symbols. 300 s per run, 2026-12-12, code from `main` at
`d781f6a` with images built from it.

| p50 / p95 / p99 (ms) | 1 tick/s (n = 293) | 49 ticks/s (n = 14,535) |
|---|---|---|
| Journal prepare | 0.79 / 1.97 / 2.56 | 0.76 / 1.09 / 2.27 |
| **Kafka publish** | **6.05 / 7.92 / 10.17** | **3.77 / 4.92 / 6.23** |
| Journal ack | 0.91 / 2.33 / 2.49 | 0.80 / 2.19 / **9.78** |
| Producer cycle | 7.10 / 10.13 / 14.64 | 4.32 / 7.29 / 13.15 |
| Strategy processing | 2.53 / 4.80 / 5.13 | 2.52 / 4.79 / 5.00 |
| End to end | 7.89 / 19.38 / 23.88 | 4.00 / 9.40 / 9.94 |
| Timer overshoot | 0.26 / 0.48 / 1.53 | 0.25 / 0.48 / 0.68 |

Throughput was 0.99 and 49.27 ticks/s; consumer lag peaked at 1 message in
both runs.

## Reading the results

- **Kafka publish is still the largest stage.** At 1 tick/s it is about 85%
  of the producer cycle at the median; under load, about 87%. The two SQLite
  outbox steps together cost about 1.6 ms at the median, as before.
- **Under load the tail is in the outbox.** At 49 ticks/s the journal
  acknowledgment p99 (9.8 ms) is four times its p95 while its median does not
  move, the same pattern of occasional slow SQLite commits as before.
- **End-to-end tails at 1 tick/s are weak estimates.** The p95 and p99 rest on
  about 15 and 3 observations; 39 of 292 ticks fell in the 10-25 ms bucket.
  The 49/s run's 9.9 ms p99 comes from 14,500 samples.
- **The producer timer is accurate.** Waits overshoot the interval by a
  quarter of a millisecond at the median and stay under 1 ms at p99 under load,
  which makes overshoot a sensitive indicator of scheduling delay.
  The [CPU pressure experiment](cpu-experiment.md) puts that to the test.

## Change from the ZooKeeper baseline

The previous baseline (2026-11-29, Confluent Platform 7.6.0 with ZooKeeper,
Python 3.12 images, code at `dcbd0ed`) measured:

| p50 / p95 / p99 (ms) | 1 tick/s (n = 293) | 48 ticks/s (n = 14,203) |
|---|---|---|
| Journal prepare | 0.78 / 1.87 / 2.45 | 0.75 / 0.98 / 1.75 |
| Kafka publish | 4.06 / 7.17 / 9.08 | 3.79 / 4.95 / 6.99 |
| Journal ack | 0.83 / 2.22 / 2.46 | 0.86 / 2.34 / 11.41 |
| Producer cycle | 6.39 / 9.03 / 12.07 | 6.10 / 7.45 / 16.52 |
| Strategy processing | 2.55 / 4.85 / 8.07 | 2.53 / 4.81 / 6.18 |
| End to end | 7.63 / 10.37 / 22.93 | 5.89 / 9.64 / 9.97 |
| Timer overshoot | 0.26 / 0.49 / 2.33 | 0.25 / 0.48 / 0.93 |

- **At 1 tick/s, publish is about 2 ms slower at the median.** The bucket
  counts show a real shift rather than interpolation: 235 of 293 publishes
  completed within 5 ms before, 53 of 293 now.
- **At ~48 ticks/s, publish is unchanged** (97% within 5 ms in both runs), so
  the broker's sustained produce path did not regress. A rate-dependent
  difference like this points at idle-connection or wake-up cost rather than
  broker throughput, but these runs cannot say which.
- **Under load the producer cycle and end to end got faster**: cycle p50
  6.1 to 4.3 ms, end-to-end p50 5.9 to 4.0 ms, with 63% of ticks under 5 ms
  end to end against 39% before. Publish did not change, so this comes from
  the rest of the cycle, where the main difference is Python 3.12 to 3.15.

The upgrade changed the broker, the Python runtime and the observability
images at once, so none of these differences can be assigned to KRaft alone.

## Limitations

- One host, one run per rate, on a VM that also runs the rest of the stack.
- Quantiles are interpolated within histogram buckets. The stage histograms
  use fine buckets (0.5 ms to 5 s); the older `price_tick_latency_seconds`
  uses the client's default buckets and is too coarse to compare with them.
- Synchronous publish means one in-flight tick: this measures latency, not the
  producer's maximum throughput.
- The default stack runs with no CPU or memory limits.

## Evidence

[`evidence/`](evidence/) holds the reports as generated. The KRaft runs are
`baseline-v3-20261212T010952Z.json` (1 tick/s) and
`baseline-v3-20261212T012101Z.json` (49 ticks/s), collected on a clean
checkout of `main` at `d781f6a` with images built from that commit.

The ZooKeeper runs (`baseline-v3-20261129T*.json`) used producer code from
`main` at `dcbd0ed`. Their `git.branch` field records the branch checked out
when collection finished, not the code inside the running images, which were
not rebuilt during that sweep.
