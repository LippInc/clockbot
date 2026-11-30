# Incident inc-20261130-024012-9217: HANDOVER

**ServiceDown on netbox + CustomerCheckFailing on netbox: still firing, handed over: the model handed over: PostgreSQL is down (probe fails, not running), and netbox is failing because it cannot reach its database. Restarting netbox or netbox-worker would not fix the database, and no fix on the list addresses PostgreSQL, so a person needs to bring postgres back.**

What I need from you: nothing new, you already have incident inc-20261130-023832-8583 for netbox; this one was not paged again. the model handed over: PostgreSQL is down (probe fails, not running), and netbox is failing because it cannot reach its database. Restarting netbox or netbox-worker would not fix the database, and no fix on the list addresses PostgreSQL, so a person needs to bring postgres back.

Related: incident [inc-20261130-023832-8583](../inc-20261130-023832-8583/report.md) handed over 1 min ago for postgres: the model handed over: PostgreSQL is down (running 0, probe fails), and NetBox is failing because its database is gone. Neither restart_netbox nor restart_netbox-worker addresses a stopped database,…

Not paged again: you already have incident [inc-20261130-023832-8583](../inc-20261130-023832-8583/report.md) for netbox.

Cause: not proven; the top finding: [CONFIRMED] PostgreSQL is down: its health probe fails and its runtime shows it not running. (E10, E11) (netbox)

## Times

- opened: 2026-11-30 02:40:12 UTC
- alert began: 2026-11-30 02:39:52 UTC
- closed: 2026-11-30 02:40:39 UTC

## Findings

- [ONE SOURCE] an impact line is outside its limit: netbox.up is 0, needs == 1
- [CONFIRMED] PostgreSQL is down: its health probe fails and its runtime shows it not running. (E10, E11)
- [INFERRED, part untrusted: E17] NetBox is failing because it cannot get a database connection; its probe is down while its process runs. (E4, E17)
- [UNVERIFIED] The PostgreSQL stop was an administrator-style fast shutdown, not an out-of-memory kill, so the cause is not a memory fault in netbox or postgres. (E23, E11)
- [INFERRED] A restart of netbox would not fix the outage, because the database it needs is down; no listed fix addresses PostgreSQL. (E26)

## Ruled out

- restart netbox: ruled out, not healthy: postgres.up (probe)
- A netbox memory or OOM fault is ruled out: netbox shows no OOM and low memory use.: ruled out, "netbox.oom 0" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0044 for 2 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 02:40:12 UTC incident_opened: ServiceDown
- 2026-11-30 02:40:12 UTC alert_attached: CustomerCheckFailing
- 2026-11-30 02:40:24 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-30 02:40:24 UTC decision: HANDOVER - the model: PostgreSQL is down (probe fails, not running), and netbox is failing because it cannot reach its database. Restarting netbox or netbox-worker would not fix the database, and no fix on the list addresses PostgreSQL, so a person needs to bring postgres back.
- 2026-11-30 02:40:39 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 02:40:39 UTC outcome: HANDOVER
- 2026-11-30 02:40:39 UTC page_held_back: no second your_turn page, you already have inc-20261130-023832-8583

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
