# Data Flow

This document describes how a tick moves through the system, and how each hop
can fail and be recovered.

---

## End-to-End Flow

```text
[ Market Data Service ]
   │ 1. journal tick (SQLite, sequence assigned)
   │ 2. sendto() one datagram, feed-v1 envelope
   ▼
( UDP multicast group 239.192.10.1:31001 )
   │ datagrams may be lost, duplicated or delayed
   ▼
[ Strategy Engine receiver ] ── gap? ── HTTP GET /retransmit ──► [ Market Data journal ]
   │ 3. kernel timestamp + drop count (recvmsg)
   │ 4. validate, dedupe by event ID, commit (SQLite)
   ▼
[ API Gateway ] ──► [ Frontend / clients ]

Monitoring: all services, node-exporter, Wacker-Watch ──► Prometheus ──► Grafana
Tracing:    traceparent in the datagram envelope ──► Alloy ──► Tempo
```

---

## Step-by-Step Flow

### 1. Generation and journaling

The producer thread (`md-producer`) creates the next tick for a symbol and
commits it to the journal in one transaction that also advances the
symbol's sequence. From this point the tick is recoverable, whether or not
its datagram ever leaves the host.

### 2. Send

The tick goes out once, wrapped in a feed-v1 envelope
([`contracts/feed-v1.schema.json`](../../contracts/feed-v1.schema.json)):

```json
{"feed_version": 1, "sent_at_ns": 1797089560652242000, "traceparent": "00-...", "tick": {"schema_version": 1, "...": "..."}}
```

`sent_at_ns` is `CLOCK_REALTIME` taken just before `sendto()`. The tick inside
is unchanged tick-v1, so transport metadata never affects event identity.
A failed send is counted (`market_data_publish_errors_total`) and not
retried: receivers repair it.

### 3. Receive

The engine reads with `recvmsg(2)`. Along with the datagram the kernel
returns its receive timestamp (`SO_TIMESTAMPNS`) and the socket's cumulative
drop count (`SO_RXQ_OVFL`). These produce:

- `strategy_feed_one_way_latency_seconds`: `sent_at_ns` to kernel receive
- `strategy_feed_rx_dispatch_seconds`: kernel receive to userspace
- `strategy_feed_socket_drops_total`: datagrams lost to a full buffer

### 4. Process

Each tick is validated and checked against the event ledger. Then:

| Case | Outcome | Effect |
|---|---|---|
| Next sequence for its stream | `accepted` | State, signal and event committed together |
| Event ID already accepted, same content | `duplicate` | Counted, never traded again |
| Event ID already accepted, different content | `event-id-conflict` | Quarantined |
| Beyond the next sequence | `sequence-gap` | Symbol `BLOCKED`; the missing range is fetched from `/retransmit` and applied in order |
| Invalid tick or datagram | `invalid-tick` / `invalid-datagram` | Quarantined |

Gap repair runs inline in the receive loop: on a gap, on every idle poll
(250 ms), and at startup for gaps persisted before a restart. A repair either
returns the whole requested range in order, or an error, never part of it.
When it fails, the symbol stays blocked and the attempt is retried.

### 5. API exposure

The API gateway reads `/state` from the engine. It reports `503` for a stale
or sequence-blocked symbol rather than serving a price the engine does not
trust.

---

## Data Flow Characteristics

### No backpressure

Multicast has no flow control. A receiver that falls behind first queues in
its socket buffer (capped by `net.core.rmem_max`), then loses datagrams. Loss
turns into gaps, and gaps into repair requests. Lag is measured as the journal
head minus the engine's last accepted sequence (`feed:sequence_lag:by_symbol`).

### At-most-once on the wire, exactly-once in state

Datagrams can be lost or duplicated. The journal makes every tick
recoverable, and the event ledger makes every redelivery idempotent.

---

## Failure Scenarios

| Failure | Effect | Detection | Recovery |
|---|---|---|---|
| Datagram loss | Gap on the next datagram | `strategy_sequence_gaps_total` | Automatic repair (milliseconds) |
| Feed blackout | No data reaches the engine | `StaleStrategyData` | First datagram after heal opens a gap; repaired |
| Repair path down | Gaps cannot close; symbols blocked | `FeedGapRepairFailing`, `StrategySequenceBlocked` | Repairs resume when market data is reachable |
| Producer crash | No new ticks; a journaled tick may be unsent | `StaleStrategyData` | Restart; the unsent tick is repaired |
| Engine crash or pause | Datagrams queue or are lost | `TradingServiceDown`, sequence lag | Restart; persisted gaps repaired at startup |
| Socket buffer overflow | Kernel drops | `FeedSocketBufferOverflow` | Repair, plus a larger `rmem_max` |
| Clock unsynchronized | One-way latency meaningless across hosts | `ClockUnsynchronized` | Fix chrony or PTP |

Each row is exercised by `scripts/failure-suite.py`; see
[the feed drill](../reliability/feed-dependency-drill.md).

---

## Key Metrics to Monitor

- datagrams received vs ticks accepted
- gaps opened, ticks repaired, failed repairs
- sequence lag
- one-way latency against the clock error bound
- processing latency and data freshness
- API response time and error rate
