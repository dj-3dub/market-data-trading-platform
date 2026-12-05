# SRE scenario: Kafka dependency failure

## Objective

Show how the trading data lab **detects, contains, and recovers from a Kafka
dependency failure**, with evidence rather than assumptions. This is not a
high-availability Kafka cluster: Compose runs one broker and one ZooKeeper.
By default the drill **crashes the broker** (`SIGKILL`, no clean shutdown)
and cold-starts it; `FAULT=pause` keeps the earlier `SIGSTOP`/`SIGCONT`
variant, and `FAULT=partition` cuts the clients off from a broker that keeps
running (see [Network partition](#network-partition)). It tests client
reconnection and data integrity; it does not prove broker auto-failover.

## Safety and prerequisites

Use a **disposable local development stack only**. The experiment pauses the
Kafka service and disrupts processing. Do not use this against real trading
systems, shared environments, or valuable data. Keep all Compose volumes
intact; do not use `make clean`.

Start the project and wait for fresh data:

```bash
PROMETHEUS_PORT=9091 make up
PROMETHEUS_PORT=9091 python3 scripts/verify-pipeline.py
```

Set `PROMETHEUS_PORT` consistently with the running stack (9090 otherwise).

## Run the end-to-end drill

```bash
SRE_DRILL_ACK=local-lab PROMETHEUS_PORT=9091 make sre-kafka-drill            # broker crash
SRE_DRILL_ACK=local-lab PROMETHEUS_PORT=9091 make sre-kafka-drill FAULT=pause
SRE_DRILL_ACK=local-lab PROMETHEUS_PORT=9091 make sre-kafka-drill FAULT=partition
```

The runner performs the following gates in order:

1. Verify a healthy live pipeline, then snapshot the strategy's integrity
   state (`/integrity`: totals, offsets and last sequence per stream).
2. Run `failure-suite.py broker-crash` (or `broker`, or `broker-partition`). It kills or pauses
   Kafka, waits for a degraded readiness response **and** a firing alert,
   restores the broker, then requires clear alerts and three advancing,
   fresh samples.
3. Verify the live pipeline again.
4. Wait for consumer lag to drain, snapshot integrity again and compare
   (see below).
5. Run the existing persistence verification (Kafka record, consumer offsets,
   Grafana dashboard, and Prometheus history).

A failing gate stops the run.

### Integrity across the fault

Between the two snapshots the drill requires:

| Check | Meaning |
|-------|---------|
| `each_sequence_accepted_once` | Δaccepted equals the summed per-stream sequence advance: every source sequence was accepted, none twice. Redelivered ticks were therefore rejected as duplicates and could not BUY twice |
| `no_new_gaps`, `no_new_quarantine` | The fault did not break ordering or poison any event |
| `out_of_order_only_redeliveries` | Δout-of-order ≤ Δduplicates. The engine counts any event behind the stream head as out-of-order before its duplicate check, so a redelivered old tick raises both; with no gaps and each sequence accepted once, nothing else can arrive behind the head |
| `sequences_never_regress` | No stream moved backwards |
| `no_buy_on_stale_ticks` | Δtrades ≤ Δaccepted − Δstale; ticks that aged during the outage are accepted with signals suppressed |
| `no_blocked_symbols` | No symbol needs manual sequence recovery afterwards |

Suppressed redeliveries are reported as `duplicates_suppressed`.

### Restoration safety

Restoration has two layers. The fault suite restores the broker in a
`finally` block, and before injecting it arms a **detached dead-man watchdog**
in its own session that unpauses and starts the service after
`FAULT_WATCHDOG_SECONDS` (default 300) unless the run cancels it. The watchdog
survives the drill being killed, including `kill -9`; if the in-process
restore fails it is left armed and its state is recorded as
`watchdog_left_armed`. Only a host crash still needs a manual
`docker compose start kafka`.

### Network partition

`FAULT=partition` leaves the broker running, still connected to ZooKeeper
and the lag exporter, and silently drops all traffic between it and the
producer (`market-data`) and consumer (`strategy-engine`). The
[`tools/netfault`](../../tools/netfault) helper image does this with
iptables `DROP` rules inside the broker's network namespace, so the broker's
process, IP address and DNS name are untouched. `DROP` rather than `REJECT`
matters: clients get no reset or refusal, so open connections hang until
their own timeouts fire, unlike a crash, where connections are refused.

The fault suite additionally requires:

- `kafka_brokers` still reports the broker during the partition; otherwise
  the run fails as an outage rather than a partition.
- The partition is held for `PARTITION_SECONDS` (default 60), past the
  consumer's 45 s group session timeout, so recovery includes the broker
  evicting the consumer and the consumer rejoining.
- No partition rules remain after the heal.

The watchdog removes the partition before its usual unpause and start, and
restarting the broker also clears the rules, since its network namespace is
recreated. The helper image is built with `--network host` before any fault
is injected.

## Artifacts and interpretation

- `artifacts/sre-kafka-drill.json`: ordered gates and pass/fail outcome.
- Existing `artifacts/fault-broker*.json`: fault timing and observations
  as generated by `scripts/failure-suite.py`
  (`fault-broker-partition.json` for the partition).
- Existing pipeline and persistence evidence: generated by the respective
  validation scripts.

**Success** means the current harness observed an outage signal, restored the
paused dependency, recovered fresh data flow, and passed the follow-up
integrity checks. It does **not** prove zero lost ticks, multi-broker high
availability, a particular SLO, or automatic infrastructure repair.

## Validated results (2026-11-29)

Two live `make sre-kafka-drill` runs (broker `SIGKILL` and cold start) on the
lab host, plus a dead-man test:

| | Run 1 | Run 2 |
|---|---|---|
| Detection (readiness 503 and `StaleStrategyData` firing) | 25.5 s | 23.5 s |
| Recovery (alert clear, three fresh advancing samples) | 80.1 s | 82.2 s |
| Sequences accepted / sequence advance | 70 / 70 | 69 / 69 |
| Redelivered ticks suppressed (all behind the stream head) | 1 | 1 |
| New gaps, quarantines, blocked symbols | 0 | 0 |
| Stale ticks accepted with signals suppressed / BUYs | 36 / 13 | 33 / 9 |
| Integrity gate | failed (check too strict, see below) | passed, all 5 gates |

Recovery from a crash takes about 80 s, against seconds for a pause, because
the broker cold-starts and recovers its log. Each crash redelivered exactly
one tick that the strategy had already accepted; deduplication rejected it.

Run 1 failed the original `no_new_out_of_order` check. The engine counts an
event behind the stream head as out-of-order before its duplicate check, so
the single redelivery raised both counters. The check became
`out_of_order_only_redeliveries`; run 2 passed with the corrected check and
unchanged application code.

**Dead-man test.** With `FAULT_WATCHDOG_SECONDS=45`, the fault suite was
`SIGKILL`ed 4 s into a broker crash, so its own restore could not run. Kafka
was still down 10 s later; the watchdog started it at 49 s and
`verify-pipeline.py` then passed.

## Validated results: network partition (2026-12-05)

One live `make sre-kafka-drill FAULT=partition` run on the lab host passed
all five gates:

| | Partition run |
|---|---|
| Detection (readiness 503 and `StaleStrategyData` firing) | 25.7 s |
| Broker reported up by `kafka_brokers` during the partition | yes |
| Partition held | 60.0 s |
| Recovery after heal (alert clear, three fresh advancing samples) | 31.4 s |
| Sequences accepted / sequence advance | 32 / 32 |
| Duplicates suppressed / behind the stream head | 1 / 0 |
| New gaps, quarantines, blocked symbols | 0 |
| Stale ticks accepted with signals suppressed / BUYs | 1 / 7 |

What the partition showed that the crash runs could not:

- **The consumer was evicted.** librdkafka logged `SESSTMOUT` after 45 s
  without a coordinator response, so the consumer rejoined the group after
  the heal. Recovery still took about 31 s, against about 80 s for a crash,
  because the broker never had to cold-start.
- **The producer wrote a tick twice.** Three publications timed out and were
  retried. For one, the broker had written the record but the
  acknowledgement was dropped, so the retry wrote it again: `FAKE3` sequence
  444877 sits at offsets 1334644 and 1334645. The strategy rejected the
  second copy as a duplicate at the stream head (not a redelivery from
  behind it, as in the crash runs), and it could not BUY twice.

The broker restart at the end of the run is the persistence gate
recreating Kafka, after the heal.

## Interview discussion

> When Kafka stops accepting traffic, producers retain unacknowledged events in
> a local SQLite outbox for retry. The strategy uses a local transactional
> checkpoint and event deduplication; stale data does not generate BUY signals.
> In this single-broker lab, we restore Kafka and verify fresh processing,
> alert clearance, and post-recovery persistence. Broker failover remains a
> separate engineering milestone.

Ground that answer in the generated reports, not merely the design. Investigate
failures using `docker compose logs kafka market-data strategy-engine`,
`/ready`, Prometheus alerts, and Kafka consumer lag.

## Next steps

- Test DNS errors and prolonged broker unavailability.
- Add OpenTelemetry traces correlating API requests with downstream work.
- Introduce multi-broker Kafka and replication only after this single-broker
  recovery baseline is repeatable.
