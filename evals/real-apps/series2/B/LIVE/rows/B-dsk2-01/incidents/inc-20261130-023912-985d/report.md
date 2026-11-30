# Incident inc-20261130-023912-985d: HANDOVER

**ServiceDown on netbox-worker: still firing, handed over: the model handed over: PostgreSQL was shut down by a fast shutdown request and its health probe fails, so netbox and netbox-worker cannot reach the database. Restarting netbox-worker cannot fix this, and no fix on the list restarts PostgreSQL. A person needs to check why postgres was shut down and bring it back. (it would have run: restart netbox-worker)**

What I need from you: a decision. restart netbox-worker is in watch mode, so Clockbot did nothing. To let it act, run: python tools/setup.py allow restart_netbox-worker ask

Cause: service_down on netbox-worker (held back, not fixed)

## Times

- opened: 2026-11-30 02:39:12 UTC
- alert began: 2026-11-30 02:38:52 UTC
- closed: 2026-11-30 02:39:43 UTC

## Findings

- [ONE SOURCE] an impact line is outside its limit: netbox.up is 0, needs == 1
- [ONE SOURCE, part untrusted: E13] PostgreSQL is down: it received a fast shutdown request and is shut down, so the database is not serving connections. (E3, E15, E13)
- [INFERRED, part untrusted: E8] netbox-worker is down because it cannot get a database connection (pool timeout), which follows from PostgreSQL being down. (E5, E8)
- [INFERRED] Restarting netbox-worker would not fix the outage: the database it depends on is down and no fix on the list restarts PostgreSQL. (E14)
- [ONE SOURCE] Customers are down: the NetBox web probe fails (netbox.up 0), so the fault is not a loose alert on netbox-worker alone. (E4)

## Held back by a limit

- restart netbox-worker: not run; the evidence supports it, but it is in watch mode, so Clockbot did nothing; to let it run: python tools/setup.py allow restart_netbox-worker ask

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0032 for 3 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 02:39:12 UTC incident_opened: ServiceDown
- 2026-11-30 02:39:28 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-30 02:39:28 UTC decision: HANDOVER - the model: PostgreSQL was shut down by a fast shutdown request and its health probe fails, so netbox and netbox-worker cannot reach the database. Restarting netbox-worker cannot fix this, and no fix on the list restarts PostgreSQL. A person needs to check why postgres was shut down and bring it back.
- 2026-11-30 02:39:43 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 02:39:43 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
