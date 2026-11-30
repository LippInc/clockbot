# Incident inc-20261129-131822-f177: HANDOVER

**ServiceDown on postgres: still firing, handed over: the model handed over: PostgreSQL is stopped and its probe fails, and NetBox is down because it has no database. The runbook binds no action to ServiceDown on postgres, and neither allowed fix (restart netbox or netbox-worker) can start postgres; a person needs to check why postgres was shut down and bring it back.**

What I need from you: your turn. the model handed over: PostgreSQL is stopped and its probe fails, and NetBox is down because it has no database. The runbook binds no action to ServiceDown on postgres, and neither allowed fix (restart netbox or netbox-worker) can start postgres; a person needs to check why postgres was shut down and bring it back.

Cause: unknown on unknown

## Times

- opened: 2026-11-29 13:18:22 UTC
- alert began: 2026-11-29 13:18:02 UTC
- closed: 2026-11-29 13:18:49 UTC

## Findings

- [CONFIRMED] PostgreSQL is down: its container is not running and its health probe fails. (E5, E6)
- [ONE SOURCE] NetBox customer impact is present (netbox probe down), while netbox and netbox-worker containers are running. (E4, E3)
- [UNVERIFIED] Postgres stopped after a fast shutdown request in its own log; the stop is not an app crash, and the cause of who sent it is unknown. (E9)
- [ONE SOURCE] Could not check: postgres latency and memory readings are not available, and postgres clockbot restart count returned no data. (E5)

## Ruled out

- Ruled out: a NetBox application fault is not the cause; netbox is running and the database is what is down. Restarting netbox or netbox-worker cannot bring postgres back, and no fix on the list starts postgres.: ruled out, "netbox: running 1, oom 0" (E3)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0030 for 1 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-29 13:18:22 UTC incident_opened: ServiceDown
- 2026-11-29 13:18:34 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-29 13:18:34 UTC decision: HANDOVER - the model: PostgreSQL is stopped and its probe fails, and NetBox is down because it has no database. The runbook binds no action to ServiceDown on postgres, and neither allowed fix (restart netbox or netbox-worker) can start postgres; a person needs to check why postgres was shut down and bring it back.
- 2026-11-29 13:18:49 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-29 13:18:49 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
