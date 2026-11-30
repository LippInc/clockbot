# Incident inc-20261129-150102-c394: HANDOVER

**ServiceDown on postgres: still firing, handed over: the model handed over: The postgres container is running with no restarts or OOM, but its health probe fails with a name-resolution error, and no fix on the list touches postgres or DNS. NetBox itself answers its probe, so customers look fine, but a person needs to check postgres reachability from the probe side.**

What I need from you: your turn. the model handed over: The postgres container is running with no restarts or OOM, but its health probe fails with a name-resolution error, and no fix on the list touches postgres or DNS. NetBox itself answers its probe, so customers look fine, but a person needs to check postgres reachability from the probe side.

Cause: unknown on unknown

## Times

- opened: 2026-11-29 15:01:02 UTC
- alert began: 2026-11-29 15:00:42 UTC
- closed: 2026-11-29 15:01:29 UTC

## Findings

- [CONFIRMED] The postgres health probe is failing while the postgres container is running with no restarts, OOM or recent state change. (E5, E6)
- [ONE SOURCE] The probe failure is a name-resolution error (gaierror) on the probe side, not a crashed or restarting database; the cause is not identified. (E5)
- [ONE SOURCE] Customer-facing NetBox is up (probe ok), so the impact line holds. (E4)
- [INFERRED] No fix on the list addresses a postgres probe failure; restarting netbox or netbox-worker does not touch postgres, and the runbook binds no action to ServiceDown on postgres. (E12)

## Ruled out

- Postgres crash or restart loop is ruled out: no starts in the last 10 minutes and no OOM.: ruled out, "postgres.starts_10m 0" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0035 for 2 calls, answered by claude-haiku-5-5

## Seen before

- restart_netbox {} finished done at 2026-11-29 14:11:22 UTC (ops log; a pointer, never a precondition)

## Timeline

- 2026-11-29 15:01:02 UTC incident_opened: ServiceDown
- 2026-11-29 15:01:14 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-29 15:01:14 UTC decision: HANDOVER - the model: The postgres container is running with no restarts or OOM, but its health probe fails with a name-resolution error, and no fix on the list touches postgres or DNS. NetBox itself answers its probe, so customers look fine, but a person needs to check postgres reachability from the probe side.
- 2026-11-29 15:01:29 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-29 15:01:29 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
