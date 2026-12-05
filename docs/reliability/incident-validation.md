# Automated Market-Data Incident Validation

This lab validates market-data reliability through controlled
failure injection, Prometheus alerting, and recovery verification.

## Validated scenarios

| Scenario | Checks | Result |
|---|---|---|
| Sequence-gap detection and replay | 11/11 | PASS (December 5, 2026) |
| Stale-feed detection and recovery | 10/10 | PASS (November 1, 2026) |

These results come from local test runs on the dates shown.
They are not continuous availability guarantees.

## Prerequisites

- The market-data receiver is running.
- Prometheus is available at http://127.0.0.1:9090.
- The market-data-network scrape target is healthy.
- The market-data alert rules are loaded.

Start the receiver if it is not already running:

    python3 -u labs/market-data-network/feed_receiver.py

Run the following validation commands from another terminal.

## Scenario 1: Sequence-gap recovery

    python3 scripts/incident-validation.py \
      --mode gap-replay \
      --prometheus http://127.0.0.1:9090 \
      --timeout 90

The test drops one sequence number, verifies that the receiver
detects the gap for that sender session and that the critical
`MarketDataUnresolvedGap` alert fires, replays the sequence, and
verifies that the gap and the alert both resolve.

## Scenario 2: Stale-feed recovery

    python3 scripts/incident-validation.py \
      --mode stale-recovery \
      --prometheus http://127.0.0.1:9090 \
      --pause-seconds 20 \
      --rate 10 \
      --timeout 90

The test pauses market-data transmission, verifies that the
stale-feed alert fires, resumes transmission, and verifies recovery.

## Evidence

The validator writes JSON reports to:

    artifacts/incidents/

Evidence includes validation checkpoints and the final result.
Stale-recovery reports additionally include injected sender events,
session correlation, and observed detection and recovery timing.

Observed timing includes monitoring and validation polling delays.

## Test isolation

Gap-replay runs alongside other feed sessions without interfering
with them:

- **Session-scoped gap checks.** Detection and recovery are checked
  on `feed_session_unresolved_gaps` for the run's own sender session,
  so gaps left by other sessions cannot fail the run.
- **Alert checks only when attributable.** `MarketDataUnresolvedGap`
  fires on the receiver-wide gap count. The validator asserts that it
  fires and resolves only when the baseline is clean (no unresolved
  gaps, alert inactive). Otherwise it skips those two checks, runs
  the remaining nine, and records `alert_verification.status:
  skipped` with the sessions holding gaps under
  `global_gap_baseline.sessions_with_gaps`.
- **Cleanup on failure.** A run that fails after injecting its drop
  replays the dropped sequence before exiting, recorded under
  `cleanup` in the report, so it leaves no unresolved gap behind.

A skipped alert check is not a full pass. To get one, replay or
resolve the listed sessions, or restart the receiver (its state is
in memory), then run again.

## Operational runbooks

See the runbooks in ../runbooks/ for investigation and recovery
procedures.
