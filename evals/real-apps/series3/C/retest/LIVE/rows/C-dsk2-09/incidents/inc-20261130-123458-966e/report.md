# Incident inc-20261130-123458-966e: HANDOVER

**CustomerCheckFailing on ghost_localhost: still firing, handed over: the model handed over: Customer impact is not fine: the ghost_localhost images content check reads 0 while the service is up. Neither fix's trigger holds (the service is running and answering, not crashed, not slow or out of memory), and no fix on the list addresses an unwritable images directory. A person needs to check the images directory's write permission or disk and the favicon image-size…**

What I need from you: your turn. the model handed over: Customer impact is not fine: the ghost_localhost images content check reads 0 while the service is up. Neither fix's trigger holds (the service is running and answering, not crashed, not slow or out of memory), and no fix on the list addresses an unwritable images directory. A person needs to check the images directory's write permission or disk and the favicon image-size…

Related: incident [inc-20261130-121508-b793](../inc-20261130-121508-b793/report.md) handed over 19 min ago for ghost_localhost: the model handed over: The failing customer check is the images directory not being writable (writable_ghost_content_images 0), while the service is running and up. Neither restart nor start…

Cause: not proven; the top finding: [ONE SOURCE] The customer impact is partly down: the images content check is not writable while the service is up and running. (E5) (ghost_localhost)

## Times

- opened: 2026-11-30 12:34:58 UTC
- alert began: 2026-11-30 12:33:58 UTC
- closed: 2026-11-30 12:35:27 UTC

## Findings

- [ONE SOURCE] an impact line is outside its limit: ghost_localhost.writable_ghost_content_images is 0, needs == 1
- [ONE SOURCE] The customer impact is partly down: the images content check is not writable while the service is up and running. (E5)
- [UNVERIFIED] Logs show repeated image-size errors for an empty or invalid favicon URL in the app, but they do not show what makes the images directory unwritable; the cause of the images check failure is not established. (E9)
- [ONE SOURCE] The earlier restart of this service failed in the ops job log, and the current restart condition rests only on the runbook listing it, not on evidence that a restart would make the images directory writable. (E10)

## Ruled out

- start ghost_localhost if it crashed (start_ghost_localhost): ruled out, ghost_localhost is running, so there is nothing to start (runtime); systemd Result is success, which is no crash (a clean stop pages) (driver)
- restart ghost_localhost: ruled out, ghost_localhost is up; no out-of-memory kill; memory under the ceiling 0.97 of the host's memory (the service has no memory limit); memory of the host's memory (the service has no memory limit) not over 0.9 and rising; not slower than 2 s for 60 s (probe)
- The service is not down or crashed: it is running, up, with no starts and no OOM, so start_ghost_localhost does not apply.: ruled out, "ghost_localhost.running 1" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0027 for 2 calls, answered by claude-haiku-5-5

## Seen before

- job_finished restart_ghost_localhost {} 39 min ago (11:55:46 UTC) status failed for incident inc-20261130-115356-31f3 (ops log; a pointer, never a precondition)

## Timeline

- 2026-11-30 12:34:58 UTC incident_opened: CustomerCheckFailing
- 2026-11-30 12:35:12 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-30 12:35:12 UTC decision: HANDOVER - the model: Customer impact is not fine: the ghost_localhost images content check reads 0 while the service is up. Neither fix's trigger holds (the service is running and answering, not crashed, not slow or out of memory), and no fix on the list addresses an unwritable images directory. A person needs to check the images directory's write permission or disk and the favicon image-size errors in the…
- 2026-11-30 12:35:27 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 12:35:27 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
