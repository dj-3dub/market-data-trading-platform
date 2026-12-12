# System Overview

This project simulates a market data trading platform to demonstrate
reliability engineering, observability and production-style troubleshooting.

Containerized services share one Docker bridge network. Market data reaches
the strategy engine as a UDP multicast feed, the transport exchanges use for
market data, with sequence numbers and an HTTP retransmission path for
recovery.

## High-Level Components

- **Market Data Service (Python)**
  - Generates simulated ticks for three `FAKE` symbols
  - Journals each tick in SQLite (assigning its sequence) before sending it once to the feed group
  - Serves `/retransmit` from the journal so receivers can repair gaps

- **Multicast feed**
  - One IPv4 multicast group (`239.192.10.1:31001`, TTL 1) on the Compose bridge
  - Fire-and-forget: no broker, no acknowledgements, no backpressure
  - Each datagram carries a send timestamp for one-way latency (see [time sync](../operations/time-sync.md))

- **Strategy Engine (C# / .NET)**
  - Receives datagrams with kernel receive timestamps and drop counts (`recvmsg`)
  - Detects sequence gaps and repairs them from the producer's journal
  - Commits state, accepted event IDs and quarantine in one SQLite transaction; duplicates never trade twice
  - Exposes metrics for observability

- **API Gateway (FastAPI)**
  - Provides external access to system state
  - Acts as a read interface for the frontend and clients

- **Prometheus, Grafana, Alloy and Tempo**
  - Metrics, alerts, dashboards and traces (trace context travels in the datagram envelope)

- **node-exporter**
  - Exports the kernel's clock discipline state (chrony or PTP) so latency can be read against clock error

- **Wacker-Watch (eBPF)**
  - Off-CPU duration by thread, to separate scheduler effects from application latency

## Design Principles

- **Fail closed**
  A gap blocks a symbol's signals until it is repaired; an unrepairable gap stays blocked.

- **Observability First**
  Metrics, dashboards and alerts are first-class components of the system.

- **Failure Awareness**
  Every recovery path has a fault injection that exercises it and records evidence.

- **Reproducibility**
  The environment runs locally with Docker Compose; hosts are prepared with
  the Ansible playbook in [`infra/ansible`](../../infra/ansible/README.md).

## Deployment Modes

- **Local lab**: Docker Compose, single host. Multicast stays on the bridge.
- **Prepared Linux host**: the same stack on a host prepared by Ansible, with
  feed services pinned to isolated CPUs (`make up-pinned`).
- **AWS**: archived. The MSK and Fargate environment predates the multicast feed, and
  Fargate cannot join multicast; see
  [the archive note](../../infra/terraform/archive/aws-managed-msk/README.md).

## Purpose

This system does not execute real trades. It models the operational
challenges of trading systems:

- lossy feeds and gap recovery
- service dependency awareness
- latency measurement and its error bars
- observability and monitoring
- incident detection and recovery
