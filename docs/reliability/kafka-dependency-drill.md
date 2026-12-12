# SRE scenario: Kafka dependency failure

> **Historical record.** This page documents the Kafka pipeline, which the UDP multicast feed has since replaced. The measurements and reasoning are kept as recorded. The current drill is [the feed dependency drill](feed-dependency-drill.md).

## Objective

Show how the trading data lab **detects, contains, and recovers from a Kafka
dependency failure**, with evidence rather than assumptions. This is not a
high-availability Kafka cluster: Compose runs one broker in KRaft mode, acting as its own controller.
By default the drill **crashes the broker** (`SIGKILL`, no clean shutdown)
and cold-starts it; `FAULT=pause` keeps the earlier `SIGSTOP`/`SIGCONT`
variant, `FAULT=partition` cuts the clients off from a broker that keeps
running (see [Network partition](#network-partition)), and `FAULT=dns` takes
DNS away from the clients before forcing them to reconnect (see
[DNS failure](#dns-failure)). It tests client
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
SRE_DRILL_ACK=local-lab PROMETHEUS_PORT=9091 make sre-kafka-drill FAULT=dns
```

The runner performs the following gates in order:

1. Verify a healthy live pipeline, then snapshot the strategy's integrity
   state (`/integrity`: totals, offsets and last sequence per stream).
2. Run `failure-suite.py broker-crash` (or `broker`, `broker-partition` or `broker-dns`). It kills or pauses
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

`FAULT=partition` leaves the broker running, still serving its own KRaft controller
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

### DNS failure

The broker advertises itself as `kafka:9092`, so clients need DNS for every
new connection, but not for connections that are already open. `FAULT=dns`
therefore runs in three phases:

1. **Block DNS only.** The netfault `dns-block` tool drops each client's
   queries to Docker's embedded DNS server (`127.0.0.11`) inside the
   client's network namespace. Data must stay fresh for
   `DNS_QUIET_SECONDS` (default 20): DNS is not on the data path.
2. **Force reconnects.** Restart the broker and wait until it accepts
   requests (checked directly with `kafka-broker-api-versions`, because the
   exporter's `kafka_brokers` lags a restart). The stale-data alert must
   fire, and the clients must stay cut off for `DNS_OUTAGE_SECONDS`
   (default 30) while the broker is accepting requests, so the failure is
   DNS and not the broker.
3. **Restore DNS.** The clients must recover without being restarted.

The fault report records a UTC timeline of the phases. The watchdog restores
DNS for both clients before restoring the broker.

## Artifacts and interpretation

- `artifacts/sre-kafka-drill.json`: ordered gates and pass/fail outcome.
- Existing `artifacts/fault-broker*.json`: fault timing and observations
  as generated by `scripts/failure-suite.py`
  (`fault-broker-partition.json` and `fault-broker-dns.json` for the
  network faults).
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

## Validated results: DNS failure (2026-12-05)

Two live `make sre-kafka-drill FAULT=dns` runs, both passing all five gates.
The first found a producer bug; the second ran with the fix.

| | Run 1 | Run 2 (producer fixed) |
|---|---|---|
| Data fresh with only DNS blocked | 20 s | 20 s |
| Broker accepting requests after restart | not measured directly | 19.9 s |
| Detection (from restart) | 31.0 s | 28.1 s |
| Producer retry spacing while DNS blocked | ~32 s | ~4 s |
| First fresh tick after DNS restored | not recorded | 8.5 s |
| Recovery (alert clear, three fresh advancing samples) | 33.0 s | 26.8 s |
| Sequences accepted / sequence advance | 59 / 59 | 70 / 70 |
| New gaps, quarantines, blocked symbols | 0 | 0 |

Both clients failed on name resolution and recovered on their own once DNS
returned: librdkafka logged `Failed to resolve 'kafka:9092'`, kafka-python
`Unable to bootstrap from kafka:9092`.

**Producer bug found.** In run 1 the producer failed only every ~32 s. A
lookup with DNS blocked fails instantly, so the time was kafka-python 3.x's
`bootstrap_timeout_ms` (default 30 s), which `max_block_ms=3000` does not
bound: each client rebuild while the broker was unreachable blocked the
publish loop for 30 s, and could hold recovery back by up to 30 s after the
broker became reachable again. The producer now sets
`bootstrap_timeout_ms=3000`. In run 2 it retried every ~4 s (3 s bootstrap
plus the 1 s tick interval), and its last failure came 2 s before DNS was
restored.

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

- Test prolonged broker unavailability.
- Add OpenTelemetry traces correlating API requests with downstream work.
- Introduce multi-broker Kafka and replication only after this single-broker
  recovery baseline is repeatable.
