# Service Dependencies

This document outlines how services depend on each other within the platform and how failures propagate across the system.

Understanding these relationships is critical for effective troubleshooting and incident response.

## Dependency Graph

```text
Market Data Service ──multicast──► Strategy Engine ──► API Gateway ──► Clients
        ▲                               │
        └──── HTTP /retransmit (gaps) ──┘
```

Monitoring layer:

```text
All services, node-exporter, Wacker-Watch → Prometheus → Grafana
```

There is no broker between producer and engine. The engine depends on market
data twice: for the live feed, and for the journal that repairs it.

---

## Service-by-Service Dependencies

### Market Data Service
- Depends on:
  - Its SQLite journal (a failed commit stops the producer: `worker-failed`)
  - Nothing downstream: sending a datagram needs no receiver
- Failure impact:
  - No new data enters the system
  - Gap repair is unavailable while it is down

---

### Multicast feed (network)
- Depends on:
  - A shared layer-2 segment (the Compose bridge; TTL 1)
  - Receiver socket buffers (`net.core.rmem_max`)
- Failure impact:
  - Loss shows up as gaps, repaired automatically
  - A blackout looks like a stale feed until traffic resumes

---

### Strategy Engine
- Depends on:
  - The feed (input)
  - Market data's `/retransmit` (only when a gap is open)
- Provides:
  - Processed outputs and metrics
- Failure impact:
  - No new strategy decisions
  - API serves 503 rather than stale data
  - Datagrams sent while it is down are repaired after restart

---

### API Gateway
- Depends on:
  - Strategy Engine and Market Data
- Failure impact:
  - External visibility into system is degraded
  - May mask deeper system issues

---

### Prometheus
- Depends on:
  - Service metric endpoints
- Failure impact:
  - Loss of observability
  - Increased mean time to detect issues

---

### Grafana
- Depends on:
  - Prometheus
- Failure impact:
  - Visualization loss only (data may still exist)

---

## Failure Propagation Examples

### Market Data Failure
- No new ticks; the engine goes stale
- Gaps that were open stay open until it returns (symbols blocked)
- On restart the journal continues the same sequences; nothing is regenerated

---

### Feed Loss Without Repair
- Datagrams keep arriving but a gap cannot close
- The engine blocks the affected symbols and `/ready` returns 503
- This is the one failure where the system is "up", data is flowing, and
  trading is correctly refused

---

### Strategy Engine Failure
- Market data still flows
- Processing stops
- API becomes stale or inconsistent

---

### API Gateway Failure
- Internal system continues functioning
- External access is disrupted

---

## Key Takeaways

- Not all failures are immediately visible
- “Service up” does not mean “system healthy”
- Observability is required to detect partial failures
- Understanding dependencies reduces recovery time

---

## Future Enhancements

- Visual dependency diagrams
- Automated dependency health checks
- Service-level health scoring
