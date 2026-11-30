# Incident inc-20261129-132002-9cc0: HANDOVER

**ServiceDown on netbox + CustomerCheckFailing on netbox: still firing, handed over: the model handed over: netbox is down because PostgreSQL is down (probe fails, not running), and no fix on the list addresses postgres. Restarting netbox would not restore its database connection, so a person needs to bring postgres back up and check why it stopped.**

What I need from you: your turn. the model handed over: netbox is down because PostgreSQL is down (probe fails, not running), and no fix on the list addresses postgres. Restarting netbox would not restore its database connection, so a person needs to bring postgres back up and check why it stopped.

Cause: unknown on unknown

## Times

- opened: 2026-11-29 13:20:02 UTC
- alert began: 2026-11-29 13:19:42 UTC
- closed: 2026-11-29 13:20:28 UTC

## Findings

- [ONE SOURCE] an impact line is outside its limit: netbox.up is 0, needs == 1
- [ONE SOURCE] Netbox is down (probe fails) while its process is running, because it cannot get a database connection. (E4, E5)
- [CONFIRMED] PostgreSQL is down: its probe fails and the driver reports it not running, so the database netbox depends on is unavailable. (E10, E11, E3)
- [UNVERIFIED] Postgres log text indicates a fast shutdown request at the time netbox started failing to get DB connections; this is untrusted log text and not yet confirmed by trusted state. (E23, E17)

## Ruled out

- restart netbox: ruled out, not healthy: postgres.up (probe)
- Restarting netbox cannot fix this: the fault is in postgres, which has no fix on the list, and redis and redis-cache are healthy.: ruled out, "redis.up 1" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0042 for 2 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-29 13:20:02 UTC incident_opened: ServiceDown
- 2026-11-29 13:20:02 UTC alert_attached: CustomerCheckFailing
- 2026-11-29 13:20:13 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-29 13:20:13 UTC decision: HANDOVER - the model: netbox is down because PostgreSQL is down (probe fails, not running), and no fix on the list addresses postgres. Restarting netbox would not restore its database connection, so a person needs to bring postgres back up and check why it stopped.
- 2026-11-29 13:20:28 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-29 13:20:28 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
