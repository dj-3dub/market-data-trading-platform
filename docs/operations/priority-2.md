# Priority 2: data integrity and repeatable recovery

## Run on the P720

Leave the validated Priority 1 Debian deployment running. Download the new
`market-data-trading-platform-priority-2.zip` onto the workstation, then:

```bash
docker version
docker compose version
python3 --version
mkdir -p ~/projects/trading-priority-2
unzip ~/Downloads/market-data-trading-platform-priority-2.zip -d ~/projects/trading-priority-2
cd ~/projects/trading-priority-2/market-data-trading-platform
make priority2-acceptance
```

Docker must be running and accessible to your user. The workflow creates a fresh
`.env`, builds services, validates the pipeline and dashboards, checks persistence,
replays the fixture, and tests both strategy checkpoint crash boundaries. Do not copy
credentials from the VM. If another local project uses the same ports, configure
port overrides before starting; see the Compose port variables. Access Grafana at
http://localhost:3000 with username admin and the password in `.env`.

Reports appear in `artifacts/`: pipeline, persistence, replay, and unique
correctness reports. Check `passed` and every `checks` entry. `make test-failures`
runs the broader fault suite separately. `make down` retains state; `make clean`
deletes volumes and is destructive. Native unit tests require Python test
requirements and .NET 10; Docker acceptance does not require a host .NET SDK.

## Contract and delivery

`contracts/tick-v1.schema.json` defines versioned ticks. Default symbols are FAKE,
FAKE2 and FAKE3. Each tick has a durable producer stream ID, per-symbol sequence,
matching event ID, timestamp, price and symbol. On the wire each tick travels in
a feed-v1 envelope (`contracts/feed-v1.schema.json`) that adds the send
timestamp and optional trace context without changing the tick.

The producer commits each tick to its SQLite journal, assigning its sequence,
and then sends it once to the multicast group. The journal keeps the last
`JOURNAL_RETENTION_TICKS` (100,000) ticks per symbol and serves them from
`/retransmit`. A datagram that is lost, or never sent because the producer
died after its commit, is recovered from there.

The strategy detects loss as a sequence gap, fetches the missing range from
the journal and applies it in order. It saves analytical state, accepted
identities and quarantine records in one SQLite transaction. Redelivered
ticks (late datagrams, overlapping repairs, replays) match an accepted event ID
and have no repeated trading effect. This provides durable local effect
deduplication with one active writer; it does not execute real orders or
provide distributed exactly-once processing. The SQLite writer lock prevents
two processes sharing this state from running concurrently.

History that cannot be repaired fails closed. If a gap is older than the
journal window, or belongs to a stream the producer no longer serves (its
state was reset), the symbol stays blocked and `FeedGapRepairFailing` fires;
see the [runbook](../runbooks/feed-gap-repair-failing.md). The local Compose
volumes are `producer-state-mcast` and `strategy-state-mcast`. The Kafka-era
`-kraft` volumes are not read, and both services refuse a state directory
written by the Kafka-era code. Back up producer and strategy state together, and
stop their writers before copying SQLite files, including WAL and shared-memory
files.

## Invalid, duplicate, late and stale data

Malformed datagrams, invalid ticks and conflicting event IDs enter a durable
quarantine with transport, payload and reason. A sequence gap is not
quarantined: it blocks signals for that symbol while the engine fetches the
missing range, including the tick that revealed the gap, from the journal. A
later higher sequence alone does not establish the missing history. Late identical events count as duplicates and
out-of-order input without changing accepted state. A source timestamp regression
is rejected. Stale valid ticks advance analytical history but cannot produce BUY.

```bash
curl -s http://localhost:8000/integrity
curl -s 'http://localhost:8000/quarantine?limit=20'
curl -s 'http://localhost:8000/strategy?symbol=FAKE2'
```

Readiness requires fresh data for every configured symbol. Blocked state prevents
successful strategy responses and exposes `strategy_symbol_sequence_blocked`; an alert
fires after five seconds. Grafana includes duplicate rate and blocked symbols.
The accepted-event ledger and quarantine grow without retention in this lab;
storage retention and multi-writer availability remain future work.

## Evidence scope

`make test-replay` executes the C# processor against committed fixtures, compares
expected results, repeats against the same database and an independent database,
and terminates real processes before and after checkpoints. Native alternative:

```bash
python3 scripts/replay-check.py --dotnet dotnet
```

`make test-replay` also resumes a completed replay from its durable cursor
(state unchanged) and redelivers the whole fixture (only redelivery counters
move).

`make test-correctness` starts a one-off engine on a private multicast group
with its own state volume and gap repair disabled, then sends the fixture to
it as datagrams. It forces real process exits before and after the checkpoint
commit, and checks that only a delivery lost before the commit is resent. Test clocks and crash hooks require
explicit test mode; normal services use wall time. Isolated fixture checks prove
state correctness, while pipeline checks verify live freshness separately.
The experiment cleans up only its own objects. These Docker checks must be run
on the workstation; native validation results are documented in
[Priority 2 validation](../testing/priority-2-validation.md).
