# Trading Observability Platform

[![CI](https://github.com/dj-3dub/market-data-trading-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/dj-3dub/market-data-trading-platform/actions/workflows/ci.yml)

A **trading systems reliability lab**: simulated market data flows over a
**UDP multicast feed** into a C# strategy engine, instrumented from both the
**application** and the **Linux kernel** (eBPF). The lab focuses on running live
trading systems: detecting lost, stale or delayed data, repairing gaps,
surviving partial failure, recovering without duplicate trades, and proving
each of those with evidence.

<p align="center">
  <img src="docs/images/incident-timelapse.gif" width="900"
       alt="Time-lapse of the latency dashboard while the strategy engine is paused and resumed: consumer lag climbs to 28 messages, the outage alert fires, then the backlog drains and the alert clears">
  <br>
  <sub><b>Injected incident, real time-lapse</b> (recorded on the earlier Kafka pipeline; <code>make readme-media</code>
  regenerates it). <code>make incident</code> pauses the strategy engine: lag climbs, <code>TradingServiceDown</code>
  fires, the engine resumes and drains the backlog. On the multicast feed: detected in 29 s, recovered in 25 s,
  sequence lag 32 ticks at detection.</sub>
</p>

## Highlights

| | What was shown | Evidence |
|---|---|---|
| **Lossy feed, exact state** | Black out the multicast feed for 30 s: stale detected in 27 s, 35 missed ticks repaired from the producer journal, every source sequence accepted exactly once, no quarantine, no BUY on the 21 ticks that arrived stale | [Feed drill](docs/reliability/feed-dependency-drill.md) |
| **Fail closed** | Cut gap repair while dropping half the datagrams: data keeps arriving, but blocked symbols refuse to trade until every gap is repaired | [Repair outage](docs/reliability/feed-dependency-drill.md#repair-outage) |
| **Latency with error bars** | Kernel receive timestamps (`SO_TIMESTAMPNS`) give 175 µs one-way p50 on one host; chrony's 0.8 ms error estimate shows why the same number across hosts would need PTP | [Time sync](docs/operations/time-sync.md) |
| **Kernel vs. application signal** | Run-queue contention and CPU-limit throttling look alike in app p99; eBPF off-CPU bands tell them apart (1–10 ms waits +25% vs. waits over 50 ms appearing) | [CPU experiment](docs/performance/cpu-experiment.md) |
| **Reproducible hosts** | One Ansible playbook takes a fresh Debian/Ubuntu host to eBPF-ready: headers and BCC, sysctl tuning, chrony or PTP, isolated CPUs; tested end to end on a Debian 13 VM, idempotent | [Host prep](infra/ansible/README.md) |
| **SLOs and alerting** | 30-day SLOs, error budgets, burn-rate alerts and promtool-tested rules | [Reliability](docs/reliability/README.md) |
| **Silent-failure detection** | Found and fixed an eBPF map leak that silenced the kernel signal after ~4 days while still reporting `up=1`; now alerted on | [Wacker-Watch](agents/wacker-watch/README.md#silent-agent-alert) |

## Architecture

![Architecture](docs/architecture/trading-architecture.png)

```text
Market data (Python) ─► UDP multicast 239.192.10.1 ─► Strategy engine (C#/.NET) ─► API gateway (FastAPI) ─► Web frontend
   │ SQLite journal  ◄──── HTTP /retransmit (gaps) ─────┘ SQLite checkpoint + dedup
   └──────────── metrics + traces ─► Prometheus / Tempo ─► Grafana
Wacker-Watch (eBPF sched_switch) ─► off-CPU histograms ──┘
node-exporter (adjtimex: chrony / PTP) ─► clock error ───┘
```

- **Market data** journals each versioned tick in SQLite, assigning its
  sequence, then sends it once to the multicast group. A lost datagram is never
  regenerated: the journal serves it back through `/retransmit`.
- **Strategy engine** reads datagrams with `recvmsg`, so it also gets the
  kernel's receive timestamp and drop count. It detects loss as a sequence gap,
  blocks that symbol, and repairs the gap from the journal. It then commits
  state and accepted event IDs in one SQLite transaction. Duplicates never
  trade twice, gaps block signals until repaired, and stale ticks never
  produce a BUY. No orders are placed.
- **Observability**: Prometheus metrics and alerts, distributed traces across
  the multicast hop (trace context in the datagram envelope; Alloy + Tempo),
  provisioned Grafana dashboards, clock sync state, and an optional eBPF agent
  for kernel scheduling behaviour.

## Dashboards

All dashboards are provisioned from code in
[`monitoring/grafana/dashboards/`](monitoring/grafana/dashboards/).

**Latency & reliability**: end-to-end latency percentiles, feed gaps and
repair, sequence lag, throughput, data freshness, error and restart rates,
per-stage producer timing, one-way feed latency, and clock sync error.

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
additionally needs a native Linux host with kernel headers (not WSL2). On a
fresh Debian or Ubuntu host, [`make host-prep`](infra/ansible/README.md)
installs all of it.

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
| `MARKET_DATA_PORT` | 7001 | market-data |

The feed itself publishes no port: it is the multicast group
`FEED_GROUP:FEED_PORT` (default `239.192.10.1:31001`, TTL 1) on the Compose
bridge.

The producer journal, strategy state, Grafana and Prometheus history (35
days) live in named volumes and survive container recreation;
`make test-persistence` verifies this. `make down`
stops the stack and keeps volumes. To reach the lab from another machine, use
the SSH tunnel in the [demo guide](docs/operations/demo.md).
</details>

## Running experiments

Every exercise restores what it changes and writes JSON evidence under
`artifacts/`.

| Command | What it does |
|---------|--------------|
| `make incident` | Pause the strategy engine; verify readiness 503, firing alert, lag, then recovery |
| `make test-failures` | Consumer and producer pause, producer and engine `SIGKILL`, restart, malformed-datagram and scrape-loss faults |
| `SRE_DRILL_ACK=local-lab make sre-feed-drill` | Black out the feed to the engine, then prove integrity across the fault (`FAULT=loss` for random datagram loss, `FAULT=repair` for loss with gap repair cut off, `FAULT=producer-crash` / `strategy-crash` for `SIGKILL` and cold start) |
| `make priority2-acceptance` | Deterministic replay plus isolated checkpoint-crash experiments |
| `make baseline` | Scrape-aware 300 s latency baseline from Prometheus |
| `make cpu-experiment` | CPU contention or CPU-limit phases against app and kernel signals (`CPU_MODE`, `CPU_LIMIT`) |
| `make test-tracing` | Validate live distributed traces across the multicast hop |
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

## Time sync

One-way feed latency compares the sender's clock with the receiver's. On one
host that is one clock; across hosts the measurement error equals the clock
offset. The stack exports the kernel's clock discipline state (chrony or PTP)
through node-exporter, alerts when the clock is unsynchronized or a datagram
arrives "before" it was sent, and plots latency against the clock's error
estimate. [Time sync and one-way latency](docs/operations/time-sync.md)
explains how to read the numbers and when PTP is required.

## Host preparation (Ansible)

[`infra/ansible`](infra/ansible/README.md) takes a fresh Debian or Ubuntu host
to one that can run the eBPF agent and the feed. It installs kernel headers,
BCC and bpftool, raises socket buffers and sets multicast-safe reverse-path
filtering, configures chrony or PTP, installs Docker, and isolates CPUs
(`isolcpus`, `nohz_full`, IRQ affinity) for `make up-pinned`:

```bash
cp infra/ansible/inventory.example.ini infra/ansible/inventory.ini   # add hosts
make host-prep-check                                                  # dry run
make host-prep HOST_PREP_ARGS="-e cpu_isolation_reboot=true"
```

The final step compiles and attaches a real `sched_switch` probe, so a
successful run means the agent will load.

## Documentation

| Area | Start here |
|------|-----------|
| Reliability | [SLOs and error budgets](docs/reliability/README.md) · [incident validation](docs/reliability/incident-validation.md) · [feed drill](docs/reliability/feed-dependency-drill.md) · [Kafka drill (historical)](docs/reliability/kafka-dependency-drill.md) |
| Performance | [Baseline](docs/performance/baseline.md) · [CPU experiment](docs/performance/cpu-experiment.md) |
| Operations | [Demo guide](docs/operations/demo.md) · [Priority 2 contract](docs/operations/priority-2.md) · [time sync](docs/operations/time-sync.md) · [troubleshooting](docs/operations/troubleshooting-guide.md) · [recovery runbooks](docs/operations/recovery-runbooks.md) |
| Incidents | [Feed runbooks](docs/runbooks/README.md) · [gap repair failing](docs/runbooks/feed-gap-repair-failing.md) · [service crash](docs/incidents/service-crash.md) · [latency spike](docs/incidents/latency-spike.md) |
| Architecture | [System overview](docs/architecture/system-overview.md) · [data flow](docs/architecture/data-flow.md) · [service dependencies](docs/architecture/service-dependencies.md) |
| Tracing | [Alloy + Tempo setup](docs/observability/alloy-tempo-setup.md) |
| Hosts | [Ansible host preparation](infra/ansible/README.md) |
| Cloud | [Archived AWS environment](infra/terraform/archive/aws-managed-msk/README.md) (Fargate, MSK; predates the multicast feed) |

## Project structure

```text
agents/wacker-watch/   eBPF off-CPU agent (C probe + BCC userland)
services/              market data, strategy engine, API gateway, frontend, reliability probe
monitoring/            Prometheus rules and tests, Grafana dashboards, Alloy/Tempo
scripts/               validation, fault injection, drills, performance and README media
contracts/             tick-v1 and feed-v1 (datagram envelope) schemas
labs/                  standalone multicast feed-integrity lab
infra/ansible/         host preparation: eBPF toolchain, sysctl, time sync, CPU isolation
infra/terraform/       archived AWS environments
docs/                  reliability, performance, operations, incidents, architecture
```

## Scope and limits

This is a single-host lab with **one multicast group on a Docker bridge**: it
demonstrates loss detection, gap repair and data integrity, not A/B feed
arbitration, multicast routing or producer failover. Gap repair depends on
the single producer's journal. Prices and signals are
simulated, and no orders are executed. Measurements come from one 8 vCPU VM
and are observations, not benchmarks; each results page lists its own
limitations.

## Author

Tim Heverin · Infrastructure / Platform Engineering · Chicago, IL
