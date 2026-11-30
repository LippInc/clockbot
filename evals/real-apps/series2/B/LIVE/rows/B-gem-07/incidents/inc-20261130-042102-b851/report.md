# Incident inc-20261130-042102-b851: HANDOVER

**ServiceDown on postgres: still firing, handed over: the model handed over: The postgres probe cannot resolve the database host (gaierror) while postgres itself runs with no restarts, and no fix on the list addresses name resolution or postgres; the runbook binds no action to ServiceDown on postgres. A person needs to check the postgres hostname and DNS from the probe side.**

What I need from you: your turn. the model handed over: The postgres probe cannot resolve the database host (gaierror) while postgres itself runs with no restarts, and no fix on the list addresses name resolution or postgres; the runbook binds no action to ServiceDown on postgres. A person needs to check the postgres hostname and DNS from the probe side.

Cause: not proven; the top finding: [CONFIRMED] The postgres health probe fails on name resolution (gaierror) while the postgres process is running, so the ServiceDown alert is a probe-side… (postgres)

## Times

- opened: 2026-11-30 04:21:02 UTC
- alert began: 2026-11-30 04:20:42 UTC
- closed: 2026-11-30 04:21:29 UTC

## Findings

- [CONFIRMED] The postgres health probe fails on name resolution (gaierror) while the postgres process is running, so the ServiceDown alert is a probe-side reachability fault, not a crashed database. (E5, E6)
- [ONE SOURCE] Customers are currently served: the netbox probe answers, so the fault is not yet an outage of the NetBox app. (E4)

## Ruled out

- Postgres crash or restart loop is ruled out: no starts in the last 10 minutes, no OOM, and memory is far below the host limit.: ruled out, "postgres.starts_10m 0" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0032 for 2 calls, answered by claude-haiku-5-5

## Seen before

- job_finished restart_netbox {} 49 min ago (03:31:21 UTC) status done for incident inc-20261130-033052-d196 (ops log; a pointer, never a precondition)

## Timeline

- 2026-11-30 04:21:02 UTC incident_opened: ServiceDown
- 2026-11-30 04:21:14 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-30 04:21:14 UTC decision: HANDOVER - the model: The postgres probe cannot resolve the database host (gaierror) while postgres itself runs with no restarts, and no fix on the list addresses name resolution or postgres; the runbook binds no action to ServiceDown on postgres. A person needs to check the postgres hostname and DNS from the probe side.
- 2026-11-30 04:21:29 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 04:21:29 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
