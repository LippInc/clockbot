# Incident inc-20261130-125450-0f12: HANDOVER

**CustomerCheckFailing on ghost_localhost: still firing, handed over: the model handed over: ghost_localhost is running but answers HTTP 500 (up 0), and its logs show connection refusals to a dependency, which a restart will not clear. Neither restart (trigger not met) nor start (not_running not met) applies, so a person needs to check the database or upstream connection.**

What I need from you: nothing new, you already have incident inc-20261130-125410-8997 for ghost_localhost; this one was not paged again. the model handed over: ghost_localhost is running but answers HTTP 500 (up 0), and its logs show connection refusals to a dependency, which a restart will not clear. Neither restart (trigger not met) nor start (not_running not met) applies, so a person needs to check the database or upstream connection.

Related: incident [inc-20261130-125410-8997](../inc-20261130-125410-8997/report.md) handed over 1 min ago for ghost_localhost: the model handed over: ghost_localhost is running but serves HTTP 500 with connection-refused errors reaching a backend, so the site is down. Neither allowed fix applies: start needs a stopped…

Not paged again: you already have incident [inc-20261130-125410-8997](../inc-20261130-125410-8997/report.md) for ghost_localhost.

Cause: not proven; the top finding: [CONFIRMED] ghost_localhost is up as a process but its health probe fails: the service answers HTTP 500 and up is 0. (E4, E3) (ghost_localhost)

## Times

- opened: 2026-11-30 12:54:50 UTC
- alert began: 2026-11-30 12:53:50 UTC
- closed: 2026-11-30 12:55:16 UTC

## Findings

- [ONE SOURCE] an impact line is outside its limit: ghost_localhost.up is 0, needs == 1
- [CONFIRMED] ghost_localhost is up as a process but its health probe fails: the service answers HTTP 500 and up is 0. (E4, E3)
- [ONE SOURCE] Customer impact is the probe failure only: the writable content checks all pass, so storage is not the cause. (E5)
- [UNVERIFIED] The 500 errors come from the app failing to reach its database (ECONNREFUSED on connection acquire), a dependency outside the service's own process; the logs are untrusted and the cause is not confirmed by a trusted source. (E9)

## Ruled out

- start ghost_localhost if it crashed (start_ghost_localhost): ruled out, ghost_localhost is running, so there is nothing to start (runtime); systemd Result is success, which is no crash (a clean stop pages) (driver)
- restart ghost_localhost: ruled out, ghost_localhost answers its health check with HTTP 500 while it runs: the error is in what it serves, which a restart alone does not clear (an action's own when lines can say otherwise); no out-of-memory kill; memory under the ceiling 0.97 of the host's memory (the service has no memory limit); memory of the host's memory (the service has no memory limit) not over 0.9 and rising (probe)
- The service is not crashed or restarting: it has been running with no starts in the last 10 minutes and no OOM, so the start fix's crash condition does not appear to hold.: ruled out, "ghost_localhost.running 1" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0020 for 2 calls, answered by claude-haiku-5-5

## Seen before

- job_finished restart_ghost_localhost {} 59 min ago (11:55:46 UTC) status failed (ops log; a pointer, never a precondition)

## Timeline

- 2026-11-30 12:54:50 UTC incident_opened: CustomerCheckFailing
- 2026-11-30 12:55:01 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-30 12:55:01 UTC decision: HANDOVER - the model: ghost_localhost is running but answers HTTP 500 (up 0), and its logs show connection refusals to a dependency, which a restart will not clear. Neither restart (trigger not met) nor start (not_running not met) applies, so a person needs to check the database or upstream connection.
- 2026-11-30 12:55:16 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 12:55:16 UTC outcome: HANDOVER
- 2026-11-30 12:55:16 UTC page_held_back: no second your_turn page, you already have inc-20261130-125410-8997

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
