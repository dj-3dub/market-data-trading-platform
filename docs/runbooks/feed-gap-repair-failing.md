# Runbook: Feed Gap Repair Failing

**Severity:** Warning (critical once `StrategySequenceBlocked` fires)

**Alerts:** FeedGapRepairFailing, FeedSocketBufferOverflow, StrategySequenceBlocked

**Owner:** Market-data / trading-systems on-call

The platform feed is UDP multicast: market data journals each tick in SQLite,
then sends it once to the feed group. The strategy engine detects a lost
datagram as a sequence gap and fetches the missing ticks over HTTP from
market data's `/retransmit` endpoint. Gaps are normal; this runbook covers gaps
that do not close, and datagrams the engine's own kernel drops.

While any gap is open, the engine marks that symbol `BLOCKED`. It computes no
signal on an incomplete history, and `/ready` returns 503.

## Detection

| Alert | Expression | Meaning |
|---|---|---|
| FeedGapRepairFailing | `increase(strategy_retransmit_requests_total{outcome!="ok"}[1m]) > 0` for 30s | Repairs are being attempted and failing; the label says why |
| FeedSocketBufferOverflow | `increase(strategy_feed_socket_drops_total[5m]) > 0` | The engine's socket buffer overflowed (`SO_RXQ_OVFL`); repair recovers the ticks, but the buffer is too small or the receiver is starved |
| StrategySequenceBlocked | `strategy_symbol_sequence_blocked == 1` for 5s | A symbol has stayed blocked |

Inspect the engine:

```bash
docker compose exec -T strategy-engine curl -fsS localhost:7002/metrics \
  | grep -E '^strategy_(retransmit|sequence_gaps|feed_socket|feed_gap_repair_seconds_(sum|count))'
docker compose exec -T strategy-engine curl -fsS localhost:7002/integrity \
  | python3 -c 'import json,sys; s=json.load(sys.stdin)["streams"]; [print(k, v["lastSequence"], v["maxSeen"]) for k, v in s.items() if v["lastSequence"] < v["maxSeen"]]'
docker compose logs --tail 50 strategy-engine | grep '"component":"retransmit"'
```

The last command lists each failed repair as stream, `first`, `last` and
`outcome`.

## Investigation by outcome

| `outcome` | Cause | Action |
|---|---|---|
| `error` | Market data unreachable or slow (3 s timeout): container down, network partition, DNS | `docker compose ps market-data`; `curl -fsS localhost:7001/feed`. Repairs retry every second and close the gap once it answers |
| `gone` (HTTP 410) | The gap is older than the journal window (`JOURNAL_RETENTION_TICKS`, 100,000 ticks per symbol) | Not repairable. The engine stays blocked by design; see *Unrepairable gap* |
| `unknown-stream` (HTTP 409) | The engine is waiting on a stream the producer no longer serves: producer state was reset (new `stream_id`) | Not repairable; see *Unrepairable gap* |
| `not-yet-sequenced` (HTTP 416) | The engine asked beyond the journal head | Should not happen; capture `/feed` and `/integrity` and report it |

For `FeedSocketBufferOverflow`, check the buffer the kernel granted:

```bash
curl -s localhost:9090/api/v1/query --data-urlencode 'query=strategy_feed_socket_rcvbuf_bytes'
sysctl net.core.rmem_max
```

A granted size near 425,984 bytes means `net.core.rmem_max` is still the
208 KiB default. The kernel caps (and doubles) the 4 MiB the engine requests.
Raise it with the Ansible host playbook (`make host-prep HOST_PREP_ARGS="--tags sysctl"`)
and restart the engine. If the buffer is large and drops continue, check the
engine's off-CPU bands on the Wacker-Watch dashboard: a receiver that waits
for CPU cannot drain its socket. Pin it with `make up-pinned`.

## Reproduce in the lab

```bash
python3 scripts/failure-suite.py feed-loss        # 30% loss: gaps open and close, nothing fires
python3 scripts/failure-suite.py repair-outage    # loss plus repair cut off: both alerts fire
```

## Recovery

For `error`, restore market data or the network path. Repairs resume within
a second, and `/ready` returns 200 once every gap closes.

### Unrepairable gap

The ticks are gone, so the engine cannot rebuild an exact history. Restart it
from a clean state, which repairs from sequence 1 of the current stream:

```bash
docker compose stop strategy-engine
docker volume rm market-data-trading-platform_strategy-state-mcast   # check the name: docker volume ls
docker compose up -d strategy-engine
```

The volume name above assumes the default Compose project name. If the current
stream has outlived its journal window too, the restarted engine will also get
`gone`. In that case, reset both producer and engine state, which starts a new
stream.

## Verification

```bash
python3 scripts/check_feed_lag.py        # exits 0 when the engine is level with the journal
python3 scripts/verify-pipeline.py
```

## Related

- [Time sync and one-way latency](../operations/time-sync.md)
- [Feed recovery evidence](../reliability/feed-dependency-drill.md)
