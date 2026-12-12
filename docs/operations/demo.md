# Local demo guide

## Start and verify

Requires Docker Compose, Python 3, curl, and Make. From the repository root:

```bash
make setup
make up
python3 scripts/verify-pipeline.py
make doctor test
```

The acceptance check waits for fresh ticks and metrics (up to 90 seconds per
phase). On a slow first start, inspect `docker compose logs --tail=100` and retry.
`make doctor` and `make test` return nonzero if a required check fails.

Open:

- Frontend: <http://localhost:8082>
- Grafana: <http://localhost:3000> (username `admin`; password generated in `.env`)
- API schema: <http://localhost:8000/docs>
- Prometheus alerts: <http://localhost:9090/alerts>

Use the **Trading Platform** latency dashboard and **Trading Overview** dashboard.
The frontend continuously requests API data, keeping API latency panels active.
Without API traffic, rate-based API latency panels can show no data after their
five-minute window expires; the market-data and strategy stream still runs.

Port overrides work without rebuilding browser configuration:

```bash
WEB_PORT=8090 API_PORT=8091 make up
WEB_PORT=8090 API_PORT=8091 make doctor test
```

Pass the same overrides to subsequent commands. The frontend uses `/api/` through
Nginx, so it also works through SSH forwarding. Published ports are loopback-only.

## What the pipeline does

1. Market data produces one tick per second across `FAKE`, `FAKE2`, and `FAKE3`
   in round-robin order. Each tick is committed to the producer journal, then
   sent once to the multicast group `239.192.10.1:31001`.
2. The strategy engine receives the feed, repairs any sequence gap from the
   journal (`/retransmit`), measures one-way and generation-to-processing
   latency, and emits a simulated BUY signal when the price rises more than
   0.1% relative to the previous tick; otherwise it reports HOLD.
3. `/price` returns the latest tick sent on the feed. `/strategy` returns
   processed state, original timestamp, freshness, processed count, and signal.
4. `/health` is process liveness; `/ready` returns 503 when dependencies or data
   freshness are degraded. Strategy data becomes stale after 10 seconds.
5. Prometheus scrapes every five seconds. Grafana's provisioned panels use the
   actual exported metrics.

`strategy_tick_latency_seconds` ends at strategy processing, not at the browser.
API request latency is measured separately. All prices, signals, and trade
counters are simulated. Strategy state and simulated decisions use a local SQLite checkpoint and event
ledger. This lab has no real order execution.

## Reproducible incident: consumer outage

Keep the frontend, latency dashboard, and Prometheus alerts open, then run:

```bash
make incident
```

The script verifies a healthy baseline, pauses the strategy container while
market data continues publishing, waits up to 60 seconds for the selected
outage condition and firing alert, and checks:

- API readiness returns 503.
- `TradingServiceDown` fires for the strategy.
- Feed sequence lag (journal head minus last accepted sequence) becomes
  positive: datagrams queue in the paused engine's socket buffer.
- After unpausing, the engine drains the queue (and repairs anything the buffer
  dropped), lag falls to 10 or less, fresh strategy data resumes, and the
  outage alert clears.

The fault runner attempts to unpause the container if the exercise fails or is
interrupted and writes traceable evidence in `artifacts/`.
For manual recovery after a killed terminal/process:

```bash
docker compose unpause strategy-engine
python3 scripts/verify-pipeline.py
```

The latency histogram will include delayed backlog ticks during recovery. Its
five-minute percentiles can stay elevated after freshness has recovered.

Rules in `monitoring/prometheus/alerts.yml` also detect stale strategy data,
gaps that cannot be repaired, socket buffer overflow and an unsynchronized
clock. Alerts are visible in Prometheus; notification delivery is
not configured.

## Optional kernel signal

On a compatible native Linux host:

```bash
make agent-up
make agent-stress
```

Open the Wacker-Watch Off-CPU Duration dashboard alongside application latency. A down
optional agent target is skipped by the default health checks. Both host and
container scrape addresses are configured; when both reach the same agent,
aggregate event rates double-count it. Use one scrape address when measuring
absolute event rates. See the [agent guide](../../agents/wacker-watch/README.md).

## Acceptance evidence and shutdown

`make test` verifies the producer journal and the engine's feed group membership, frontend proxying, application metrics,
Grafana datasource queries, live strategy progress, and all application
dashboard queries. CI runs this workflow and the consumer incident on a fresh
Compose stack. Kernel loading is host-dependent and is outside portable CI.

```bash
make validate
docker compose exec -T prometheus promtool check config /etc/prometheus/prometheus.yml
make down
```

`make down` stops the default stack. Stop the optional agent with `make agent-down`.
Named volumes retain the producer journal (`producer-state-mcast`), strategy
state (`strategy-state-mcast`), Grafana state and Prometheus history across
container recreation. Run `make test-persistence` to verify storage behavior on
your host.
`make down` preserves volumes; `docker compose down -v` and `make clean` delete
them. See [Priority 1 operations](priority-1.md) for upgrade instructions.

**Upgrading from the Kafka-based stack:** the feed is now UDP multicast and
there is no broker. Producer and strategy state move to new volumes
(`producer-state-mcast`, `strategy-state-mcast`); both services refuse a
Kafka-era state directory, and the first `make up` starts a new stream. Remove
the orphaned `kafka`, `kafka-ui` and `kafka-exporter` containers with
`docker compose up -d --remove-orphans`. The old volumes are left untouched;
once you no longer need them:
`docker volume rm <project>_kafka-data-kraft <project>_producer-state-kraft <project>_strategy-state-kraft`.


## Open the VM demo from your P720

On the P720, replace the address below if your Debian VM has moved:

```bash
ssh -N -L 8082:127.0.0.1:8082 -L 3000:127.0.0.1:3000 \
  -L 8000:127.0.0.1:8000 -L 9090:127.0.0.1:9090 \
  tim@192.168.122.240
```

Keep that terminal open and use the localhost URLs above on your P720.
Choose different local ports if the P720 already uses them. Run validation and
fault commands on the VM, where Docker and all published endpoints are local.
