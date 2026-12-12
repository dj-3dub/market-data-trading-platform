# SRE scenario: multicast feed failure

## Objective

Show how the trading lab **detects, contains and recovers from feed loss**,
with evidence rather than assumptions. The feed is UDP multicast: nothing on
the wire acknowledges, retries or orders a datagram. Correctness rests on two
mechanisms:

- **The producer journal.** Every tick is committed (and its sequence
  assigned) before its datagram is sent, and stays available through
  `/retransmit`.
- **The engine's sequence check and event ledger.** A gap blocks the symbol
  until the missing range is repaired in order. A tick seen twice is a
  duplicate and never trades twice.

The drill injects a fault, heals it, and proves both held. Every source
sequence must be accepted exactly once, and the engine must catch up with the
journal.

```bash
SRE_DRILL_ACK=local-lab make sre-feed-drill                 # FAULT=blackout (default)
SRE_DRILL_ACK=local-lab make sre-feed-drill FAULT=repair    # loss with gap repair cut off
```

| `FAULT` | Injection (inside the engine's network namespace unless noted) |
|---|---|
| `blackout` | iptables DROP of every datagram to the feed group |
| `loss` | iptables `statistic` DROP of a random share (default 30%) |
| `repair` | 50% loss plus DROP of TCP to market data's retransmission port |
| `producer-crash` | `SIGKILL` market data, cold start (Compose) |
| `strategy-crash` | `SIGKILL` the engine, cold start (Compose) |

Network faults use `tools/netfault/feedfault.sh`. The datagrams are dropped
after they reach the engine's interface, as a lossy link or an overflowing
switch buffer would lose them, and the sender never notices.

## Integrity checks

The drill snapshots `/integrity` before the fault and after recovery. It
waits until no gap is open and the engine is within two ticks (in flight) of
the producer's journal head for every symbol, then checks:

| Check | Meaning |
|---|---|
| `all_gaps_repaired` | No stream has `lastSequence < maxSeen` |
| `each_sequence_accepted_once` | Accepted delta equals the sequence advance: nothing skipped, nothing accepted twice |
| `no_new_quarantine` | Gaps are repaired, not quarantined; nothing invalid arrived |
| `out_of_order_only_redeliveries` | Any tick behind the head was a suppressed duplicate |
| `sequences_never_regress` | No stream moved backwards |
| `no_buy_on_stale_ticks` | Trades ≤ accepted − stale |
| `no_blocked_symbols` | Nothing left blocked |
| `caught_up_with_journal` | Journal head − last accepted sequence is 0 to 2 per symbol |

Gaps opening is not a failure here. It is how loss is detected.

## Results

Recorded on 2026-12-12: the 8 vCPU lab VM, Docker 29.10.2, 1 tick per second
across three symbols. These are observations from one host.

### Blackout

| | Value |
|---|---|
| Blackout held | 30 s |
| Detection (`/ready` 503 + `StaleStrategyData` firing) | 27.4 s |
| Recovery (heal to alert clear and sustained fresh progress) | 22.7 s |
| Gaps opened / ticks repaired | 3 / 35 |
| Sequences advanced / accepted | 77 / 77 |
| Duplicates, quarantined | 0, 0 |
| Accepted as stale (signal suppressed) / trades | 21 / 14 |
| Behind journal after recovery | 1, 0, 0 |

Detection is bounded by design. Data is stale after 10 s, and the alert
needs another 10 s. The first datagram after the heal opens one gap per
symbol, and each repair fetches the whole missed range. The repaired ticks
from early in the blackout were already older than 10 s, so they were
accepted with `STALE` signals and could not trade.

### Repair outage

| | Value |
|---|---|
| Outage held after detection | 30 s |
| Detection (`/ready` 503 + `StrategySequenceBlocked` + `FeedGapRepairFailing`) | 53.0 s |
| Recovery (heal to blocked and stale alerts clear, sustained fresh progress) | 20.6 s |
| Gaps opened / ticks repaired | 15 / 69 |
| Sequences advanced / accepted | 127 / 127 |
| Duplicates, quarantined | 0, 0 |
| Accepted as stale / trades | 74 / 12 |

This is the fail-closed case: datagrams kept arriving, but every symbol with
an open gap stayed `BLOCKED` and readiness stayed 503 for the whole outage.
Detection is slower because `FeedGapRepairFailing` deliberately waits 30 s
on a one-minute increase window. `StrategySequenceBlocked` fires 5 s after
the first unrepaired gap.

### Other faults (failure suite, same session)

| Scenario | Detection | Recovery | Gaps / repaired | Notes |
|---|---|---|---|---|
| `feed-loss` (30%, 40 s) | Not applicable | 14.4 s | 10 / 25 | `StrategySequenceBlocked` never fired; gap repair p99 49 ms; 1 of 20 readiness samples caught mid-repair |
| `strategy-crash` | 19.6 s | 23.1 s | 3 / 25 | Datagrams sent while the engine was down came back through repair at startup |
| `producer-crash` | 19.7 s | 24.7 s | 0 / 0 | Killed between sends; the journal continued the same stream and sequences |
| `consumer` (pause) | 28.7 s | 24.7 s | 0 / 0 | Sequence lag reached 32; the socket buffer held every queued datagram |

The two crash-boundary experiments (`make test-correctness`) and the
deterministic replay (`make test-replay`) also passed. The crash before the
checkpoint caused exactly one resend and the crash after it none, and a full
redelivery of the fixture moved only redelivery counters.

## Restoration safety

Each fault arms a detached dead-man watchdog before injecting. It removes the
feedfault rules and restarts the engine even if the experiment is `kill -9`ed.
The in-process `finally` heals first, and a failed heal leaves the watchdog
armed and is recorded as `watchdog_left_armed`. After every heal the rules are
read back, and the run fails unless they report `NO_FEEDFAULT`.

## Limitations

- One host, one bridge, TTL 1: no multicast routing, IGMP snooping switches
  or A/B feed arbitration.
- Gap repair depends on the one producer's journal. If market data is down,
  gaps wait for it; there is no second repair source.
- One-way latency in this lab is same-clock. Across hosts it needs
  synchronized clocks; see [time sync](../operations/time-sync.md).
- The journal window is 100,000 ticks per symbol. A gap older than that is
  reported and stays blocked, by design.
