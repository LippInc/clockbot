# Incident inc-20261130-125410-8997: HANDOVER

**ServiceDown on ghost_localhost: still firing, handed over: the model handed over: ghost_localhost is running but serves HTTP 500 with connection-refused errors reaching a backend, so the site is down. Neither allowed fix applies: start needs a stopped service and restart's trigger is not met because the error is in what the service serves. Someone needs to check the database or upstream Ghost cannot reach.**

What I need from you: your turn. the model handed over: ghost_localhost is running but serves HTTP 500 with connection-refused errors reaching a backend, so the site is down. Neither allowed fix applies: start needs a stopped service and restart's trigger is not met because the error is in what the service serves. Someone needs to check the database or upstream Ghost cannot reach.

Cause: not proven; the top finding: [CONFIRMED] ghost_localhost is up and running but its health probe fails: it answers HTTP 500 and the customer site is down (up 0). (E4, E6) (ghost_localhost)

## Times

- opened: 2026-11-30 12:54:10 UTC
- alert began: 2026-11-30 12:53:50 UTC
- closed: 2026-11-30 12:54:40 UTC

## Findings

- [ONE SOURCE] an impact line is outside its limit: ghost_localhost.up is 0, needs == 1
- [CONFIRMED] ghost_localhost is up and running but its health probe fails: it answers HTTP 500 and the customer site is down (up 0). (E4, E6)
- [UNVERIFIED] The 500 errors come from the application failing to get database connections (connection refused), an error in what the service serves rather than a dead process; the database dependency is not declared or managed by any allowed fix. (E9)
- [ONE SOURCE] Not checked: the database or upstream that Ghost cannot reach; no read source reports its state, and the writable readings are all 1 so storage is not the fault. (E5)

## Ruled out

- start ghost_localhost if it crashed (start_ghost_localhost): ruled out, ghost_localhost is running, so there is nothing to start (runtime); systemd Result is success, which is no crash (a clean stop pages) (driver)
- restart ghost_localhost: ruled out, ghost_localhost answers its health check with HTTP 500 while it runs: the error is in what it serves, which a restart alone does not clear (an action's own when lines can say otherwise); no out-of-memory kill; memory under the ceiling 0.97 of the host's memory (the service has no memory limit); memory of the host's memory (the service has no memory limit) not over 0.9 and rising (probe)
- Start is not the fix: the service is running, so there is nothing to start.: ruled out, "not_running: not_met" (E14)
- Restart is not the fix: its trigger is not met because the error is in what the service serves, which a restart alone does not clear; no out-of-memory kill and no crash loop.: ruled out, "trigger: not_met" (E13)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0033 for 3 calls, answered by claude-haiku-5-5

## Seen before

- job_finished restart_ghost_localhost {} 58 min ago (11:55:46 UTC) status failed for incident inc-20261130-115356-31f3 (ops log; a pointer, never a precondition)

## Timeline

- 2026-11-30 12:54:10 UTC incident_opened: ServiceDown
- 2026-11-30 12:54:25 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-30 12:54:25 UTC decision: HANDOVER - the model: ghost_localhost is running but serves HTTP 500 with connection-refused errors reaching a backend, so the site is down. Neither allowed fix applies: start needs a stopped service and restart's trigger is not met because the error is in what the service serves. Someone needs to check the database or upstream Ghost cannot reach.
- 2026-11-30 12:54:40 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 12:54:40 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
