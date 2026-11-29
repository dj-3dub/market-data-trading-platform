# Homelab Test Plan (completed)

This plan was written before homelab access was available. The project now
runs on a live lab host, and the planned work has been carried out:

| Planned | Where it lives now |
|---------|--------------------|
| Kafka outage and recovery | [Kafka dependency drill](../reliability/kafka-dependency-drill.md), `make test-failures` |
| Consumer lag scenarios | `make incident`, [incident validation](../reliability/incident-validation.md) |
| Endpoint and pipeline latency | [Performance baseline](../performance/baseline.md), `make baseline` |
| Command output, timelines, recovery notes | JSON evidence under `artifacts/`, [Priority 2 validation](priority-2-validation.md) |
| Grafana dashboards | Provisioned from `monitoring/grafana/dashboards/` |

Packet capture examples remain open; see the
[multicast feed lab](../../labs/market-data-network/) for the network-level work.
