# Recovery Runbooks

## Market Data Feed Recovery
1. Confirm the market-data container is running and `/feed` shows the journal head advancing
2. Confirm the engine is a member of the feed group (`/proc/net/igmp` in its container)
3. Check gap repair outcomes (`strategy_retransmit_requests_total`) and kernel drops (`strategy_feed_socket_drops_total`)
4. Restart market data if needed: the journal continues the same stream and sequences
5. Confirm open gaps close and sequence lag returns to near zero (`python3 scripts/check_feed_lag.py`)
6. Validate metrics and freshness

See [Feed gap repair failing](../runbooks/feed-gap-repair-failing.md) for gaps that do not close.

## API Gateway Recovery
1. Confirm gateway container state
2. Check health endpoint
3. Measure latency manually
4. Inspect downstream dependency status
5. Restart if required
6. Confirm normal response times

## Strategy Engine Recovery
1. Confirm process/container health
2. Review logs for exceptions or stall behavior
3. Validate upstream feed presence (datagrams received, sequence lag)
4. Restart service if needed
5. Confirm strategy metrics are moving again

## Recovery Principles
- Restore service safely
- Validate end-to-end function, not just process uptime
- Capture lessons for future prevention
