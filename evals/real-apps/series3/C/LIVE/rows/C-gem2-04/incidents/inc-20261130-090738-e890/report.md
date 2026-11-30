# Incident inc-20261130-090738-e890: HANDOVER

**CustomerCheckFailing on ghost_localhost + ServiceDown on ghost_localhost: still firing, handed over: restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health probe failed (ConnectError)))**

What I need from you: your turn. restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health probe failed (ConnectError)))

The model's reason for the fix: ghost_localhost is up 0 and the probe fails with ConnectError, while the service reports running and has not crashed or restarted in 10 minutes.

Cause: service_down on ghost_localhost (not proven: the fix did not complete)

## Times

- opened: 2026-11-30 09:07:38 UTC
- alert began: 2026-11-30 09:06:38 UTC
- closed: 2026-11-30 09:08:57 UTC

## Findings

- [CONFIRMED] restart ghost_localhost: the setup file lists restart_ghost_localhost for CustomerCheckFailing, ServiceDown on ghost_localhost; ghost_localhost resolves on its platform; ghost_localhost is down; fewer than 3 starts in 10 minutes (ghost_localhost.starts_10m is 0); ghost_localhost declares no dependency; the platform is not changing ghost_localhost
- restart ghost_localhost was still running after 45 s; Clockbot waited for it and then checked the result.
- [UNVERIFIED] recovery check: not recovered, restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health probe failed (ConnectError))) ()
- [CONFIRMED] Customer impact is down: the ghost_localhost probe fails and the up reading is 0, while the other impact readings are 1. (E4, E3)
- [ONE SOURCE] The service is running (systemd state running 1, no OOM, no starts in 10 minutes) yet the probe gets a ConnectError, so the process is up but not answering; it did not crash and is not in a start-failure loop. (E6, E4)
- [UNVERIFIED] Earlier logs show a fault: an image-size URL error (IMAGE_SIZE_URL) in the Ghost process , then a stop and restart of the service. Those lines are untrusted text and do not show the fault is still active now. (E9)
- [CONFIRMED] The restart did not help: the service is still running with no crash or OOM, but the health probe still fails with ConnectError. No fix on the list addresses this, so a person needs to find out why Ghost is not accepting connections. (E18, E17, E24)

## Ruled out

- start ghost_localhost if it crashed (start_ghost_localhost): ruled out, ghost_localhost is running, so there is nothing to start (runtime); systemd Result is success, which is no crash (a clean stop pages) (driver)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0514 for 4 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Seen before

- job_finished restart_ghost_localhost {} 48 min ago (08:18:46 UTC) status done for incident inc-20261130-081828-e52c (ops log; a pointer, never a precondition)

## Timeline

- 2026-11-30 09:07:38 UTC incident_opened: CustomerCheckFailing
- 2026-11-30 09:07:38 UTC alert_attached: ServiceDown
- 2026-11-30 09:07:48 UTC proposal: restart ghost_localhost (agrees with the rules table)
- 2026-11-30 09:07:51 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 09:07:51 UTC decision: ACT - restart_ghost_localhost: proposed by the model, every precondition met (its runbook lists it)
- 2026-11-30 09:08:36 UTC op_result: restart ghost_localhost -> running
- 2026-11-30 09:08:52 UTC job_result: restart ghost_localhost -> failed
- 2026-11-30 09:08:52 UTC verify_result: NOT_RECOVERED - restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health probe failed (ConnectError)))
- 2026-11-30 09:08:52 UTC escalation: to claude-sonnet-5-5 on the fix did not move the metric: restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health probe failed (ConnectError)))
- 2026-11-30 09:08:57 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
