# Trading Observability Platform

[![CI](https://github.com/dj-3dub/market-data-trading-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/dj-3dub/market-data-trading-platform/actions/workflows/ci.yml)

A **trading systems reliability lab**: simulated market data flows through
Kafka into a C# strategy engine, instrumented from both the **application** and
the **Linux kernel** (eBPF). The lab focuses on running live trading systems:
detecting stale or delayed data, surviving partial failure, recovering
without duplicate trades, and proving each of those with evidence.

<p align="center">
  <img src="docs/images/incident-timelapse.gif" width="900"
       alt="Time-lapse of the latency dashboard while the strategy engine is paused and resumed: consumer lag climbs to 28 messages, the outage alert fires, then the backlog drains and the alert clears">
  <br>
  <sub><b>Injected incident, real time-lapse.</b> <code>make incident</code> pauses the strategy
  engine: Kafka lag climbs, <code>TradingServiceDown</code> fires, the engine resumes and drains
  the backlog. Detected in 29 s, recovered in 23 s.</sub>
</p>

## Highlights

| | What was shown | Evidence |
|---|---|---|
| **Crash-safe pipeline** | `SIGKILL` the Kafka broker mid-stream: detected in ~24 s, recovered in ~82 s, every source sequence accepted exactly once, redelivered ticks suppressed, no BUY on stale data | [Kafka drill](docs/reliability/kafka-dependency-drill.md) |
| **Self-restoring faults** | A detached dead-man watchdog restores the broker even if the experiment itself is `kill -9`ed | [Restoration safety](docs/reliability/kafka-dependency-drill.md#restoration-safety) |
| **Kernel vs. application signal** | Run-queue contention and CPU-limit throttling look alike in app p99; eBPF off-CPU bands tell them apart (1–10 ms waits +25% vs. waits over 50 ms appearing) | [CPU experiment](docs/performance/cpu-experiment.md) |
| **Where latency goes** | Per-stage producer timing at 1 and 48 ticks/s: Kafka publish is ~60% of each cycle; the tail under load comes from outbox commits | [Performance baseline](docs/performance/baseline.md) |
| **SLOs and alerting** | 30-day SLOs, error budgets, burn-rate alerts and promtool-tested rules | [Reliability](docs/reliability/README.md) |
| **Silent-failure detection** | Found and fixed an eBPF map leak that silenced the kernel signal after ~4 days while still reporting `up=1`; now alerted on | [Wacker-Watch](agents/wacker-watch/README.md#silent-agent-alert) |

## Architecture

![Architecture](docs/architecture/trading-architecture.png)

```text
Market data (Python) ─► Kafka ─► Strategy engine (C#/.NET 10) ─► API gateway (FastAPI) ─► Web frontend
         │ SQLite outbox             │ SQLite checkpoint + dedup
         └──────────── metrics + traces ─► Prometheus / Tempo ─► Grafana
Wacker-Watch (eBPF sched_switch) ───────► off-CPU histograms ──┘
```

- **Market data** publishes versioned ticks for three simulated symbols
  through a durable SQLite outbox, so an unacknowledged tick is retried
  exactly, never regenerated.
- **Strategy engine** commits state, accepted event IDs and offsets in one
  SQLite transaction before committing to Kafka. Duplicates never trade
  twice; sequence gaps block signals until replay repairs them; stale ticks
  never produce a BUY. No orders are placed.
- **Observability**: Prometheus metrics and alerts, distributed traces across
  the Kafka hop (Alloy + Tempo), provisioned Grafana dashboards, and an
  optional eBPF agent for kernel scheduling behaviour.

## Dashboards

All dashboards are provisioned from code in
[`monitoring/grafana/dashboards/`](monitoring/grafana/dashboards/).

**Latency & reliability**: end-to-end latency percentiles, consumer lag,
throughput, data freshness, error and restart rates, and per-stage producer
timing.

![Latency and reliability dashboard](docs/images/dashboard-latency.png)

<table>
  <tr>
    <td width="50%"><b>Trading overview</b>: prices, trade rate, API traffic and duplicate suppression<br><br>
      <img src="docs/images/dashboard-trading-overview.png" alt="Trading overview dashboard"></td>
    <td width="50%"><b>SLOs and error budgets</b>: remaining 30-day budget and burn rates, spent here by the fault experiments<br><br>
      <img src="docs/images/dashboard-reliability.png" alt="Reliability SLO dashboard"></td>
  </tr>
</table>

**Kernel signal (Wacker-Watch eBPF)**: off-CPU intervals counted by duration
band for a selectable thread, agent health, and the threads waiting most for
CPU. The bands are what separated run-queue contention from CPU throttling in
the [CPU experiment](docs/performance/cpu-experiment.md).

![Wacker-Watch off-CPU dashboard](docs/images/dashboard-off-cpu.png)

<details>
<summary><b>Web frontend</b>: live published tick and processed strategy state</summary>
<br>
<img src="docs/images/frontend.png" width="700" alt="Web frontend showing published market data and processed strategy state">
</details>

Regenerate every image on this page against a running stack with
`make readme-media`, which briefly pauses the strategy engine to record the
incident.

## Quick start

Requires Docker with Compose, `make`, Python 3 and `curl`. The eBPF agent
additionally needs a native Linux host with kernel headers (not WSL2).

```bash
git clone https://github.com/dj-3dub/market-data-trading-platform.git
cd market-data-trading-platform

make up                              # generates a Grafana password, builds and starts the stack
python3 scripts/verify-pipeline.py   # waits for fresh data and populated dashboards
make incident                        # inject a consumer outage, verify alert and recovery
```

Then open Grafana at <http://localhost:3000> (user `admin`, password in
`.env`). The [demo guide](docs/operations/demo.md) walks through a
presentation run, expected behaviour and recovery commands.

| Service | URL |
|---------|-----|
| Web frontend | <http://localhost:8082> |
| API gateway / docs | <http://localhost:8000> · <http://localhost:8000/docs> |
| Grafana | <http://localhost:3000> |
| Prometheus / alerts | <http://localhost:9090> · <http://localhost:9090/alerts> |
| Kafka UI | <http://localhost:8081> |
| Wacker-Watch metrics (optional) | <http://localhost:8001/metrics> |

<details>
<summary>Ports, persistence and remote access</summary>

All ports bind to `127.0.0.1` and can be overridden, e.g. `WEB_PORT=8090 make up`:

| Variable | Default | Service |
|----------|---------|---------|
| `WEB_PORT` | 8082 | web-frontend |
| `API_PORT` | 8000 | api-gateway |
| `AGENT_PORT` | 8001 | Wacker-Watch metrics |
| `PROMETHEUS_PORT` | 9090 | Prometheus |
| `GRAFANA_PORT` | 3000 | Grafana |
| `KAFKA_PORT` | 9092 | Kafka broker |
| `KAFKA_UI_PORT` | 8081 | Kafka UI |
| `KAFKA_EXPORTER_PORT` | 9308 | kafka-exporter |
| `MARKET_DATA_PORT` | 7001 | market-data |

Kafka records and offsets (KRaft metadata included), Grafana, Prometheus history (35 days)
and the producer and strategy SQLite state live in named volumes and survive
container recreation; `make test-persistence` verifies this. `make down`
stops the stack and keeps volumes. To reach the lab from another machine, use
the SSH tunnel in the [demo guide](docs/operations/demo.md).
</details>

## Running experiments

Every exercise restores what it changes and writes JSON evidence under
`artifacts/`.

| Command | What it does |
|---------|--------------|
| `make incident` | Pause the strategy engine; verify readiness 503, firing alert, lag, then recovery |
| `make test-failures` | Consumer, producer, broker pause and crash, restart, malformed-message and scrape-loss faults |
| `SRE_DRILL_ACK=local-lab make sre-kafka-drill` | `SIGKILL` the broker, cold-start it, prove integrity across the fault (`FAULT=pause` for SIGSTOP, `FAULT=partition` to cut clients off from a running broker, `FAULT=dns` for a client DNS outage) |
| `make priority2-acceptance` | Deterministic replay plus isolated checkpoint-crash experiments |
| `make baseline` | Scrape-aware 300 s latency baseline from Prometheus |
| `make cpu-experiment` | CPU contention or CPU-limit phases against app and kernel signals (`CPU_MODE`, `CPU_LIMIT`) |
| `make test-tracing` | Validate live distributed traces across the Kafka hop |
| `make test-unit` · `make test-rules` | Python and .NET unit tests; promtool tests for rules and off-CPU dashboard queries |

## Kernel signal: Wacker-Watch

An eBPF probe on `sched_switch` measures how long each thread is off the CPU
and exports it as a Prometheus histogram grouped by thread name. The
producer's thread is named `md-producer`, so its kernel view is separate from
every other process. The agent is opt-in because it needs a compatible host
kernel:

```bash
make agent-up      # container mode (preferred)
make agent-run     # or natively, after make agent-deps
```

Off-CPU time includes sleep, I/O and run-queue waits, so it explains a latency
spike only when compared by duration band, as in the
[CPU experiment](docs/performance/cpu-experiment.md). Kernel requirements, BCC
compatibility and troubleshooting are in
[`agents/wacker-watch/README.md`](agents/wacker-watch/README.md).

## Documentation

| Area | Start here |
|------|-----------|
| Reliability | [SLOs and error budgets](docs/reliability/README.md) · [incident validation](docs/reliability/incident-validation.md) · [Kafka drill](docs/reliability/kafka-dependency-drill.md) |
| Performance | [Baseline](docs/performance/baseline.md) · [CPU experiment](docs/performance/cpu-experiment.md) |
| Operations | [Demo guide](docs/operations/demo.md) · [Priority 2 contract](docs/operations/priority-2.md) · [troubleshooting](docs/operations/troubleshooting-guide.md) · [recovery runbooks](docs/operations/recovery-runbooks.md) |
| Incidents | [Consumer lag](docs/incidents/kafka-lag.md) · [broker outage](docs/incidents/kafka-broker-outage.md) · [service crash](docs/incidents/service-crash.md) · [latency spike](docs/incidents/latency-spike.md) · [feed runbooks](docs/runbooks/README.md) |
| Architecture | [System overview](docs/architecture/system-overview.md) · [data flow](docs/architecture/data-flow.md) · [service dependencies](docs/architecture/service-dependencies.md) |
| Tracing | [Alloy + Tempo setup](docs/observability/alloy-tempo-setup.md) |
| Cloud | [Managed AWS environment](infra/terraform/envs/aws-managed/README.md) (Fargate, MSK, AMP, Managed Grafana) |

## Project structure

```text
agents/wacker-watch/   eBPF off-CPU agent (C probe + BCC userland)
services/              market data, strategy engine, API gateway, frontend, reliability probe
monitoring/            Prometheus rules and tests, Grafana dashboards, Alloy/Tempo
scripts/               validation, fault injection, drills, performance and README media
labs/                  UDP multicast feed lab with sequence-gap detection
infra/terraform/       AWS managed environment
docs/                  reliability, performance, operations, incidents, architecture
```

## Scope and limits

This is a single-host lab with **one Kafka broker**: it demonstrates detection,
restoration and data integrity, not broker failover. Prices and signals are
simulated, and no orders are executed. Measurements come from one 8 vCPU VM
and are observations, not benchmarks; each results page lists its own
limitations.

## Author

Tim Heverin · Infrastructure / Platform Engineering · Chicago, IL
