# Incident inc-20261130-131418-8e68: HANDOVER

**ServiceDown on ghost_localhost + CustomerCheckFailing on ghost_localhost: still firing, handed over: restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health answered 503))**

What I need from you: your turn. restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health answered 503))

The model's reason for the fix: ghost_localhost is running but its health probe fails (up 0), with no crash loop, no OOM and writable storage.

Related: incident [inc-20261130-125410-8997](../inc-20261130-125410-8997/report.md) handed over 20 min ago for ghost_localhost: the model handed over: ghost_localhost is running but serves HTTP 500 with connection-refused errors reaching a backend, so the site is down. Neither allowed fix applies: start needs a stopped…

Cause: service_down on ghost_localhost (not proven: the fix did not complete)

## Times

- opened: 2026-11-30 13:14:18 UTC
- alert began: 2026-11-30 13:13:50 UTC
- closed: 2026-11-30 13:16:14 UTC

## Findings

- [CONFIRMED] restart ghost_localhost: the setup file lists restart_ghost_localhost for ServiceDown on ghost_localhost; ghost_localhost resolves on its platform; ghost_localhost is down; fewer than 3 starts in 10 minutes (ghost_localhost.starts_10m is 0); ghost_localhost declares no dependency; the platform is not changing ghost_localhost
- restart ghost_localhost was still running after 45 s; Clockbot waited for it and then checked the result.
- [UNVERIFIED] recovery check: not recovered, restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health answered 503)) ()
- [CONFIRMED] ghost_localhost is down for customers: the health probe fails while the service is running. (E4, E6)
- [UNVERIFIED] Logs show a recurring Ghost image-size error (empty or invalid URL for favicon) and a large volume of unparsed stack-trace lines; the cause of the probe timeout is not established by the logs. (E9)
- [CONFIRMED] The restart did not fix it: ghost_localhost is running again but the probe still fails with HTTP 503, and no remaining fix on the list applies. (E18, E20)

## Ruled out

- start ghost_localhost if it crashed (start_ghost_localhost): ruled out, ghost_localhost is running, so there is nothing to start (runtime); systemd Result is success, which is no crash (a clean stop pages) (driver)
- The service did not crash: it is running and has not restarted in the last 10 minutes, so a start fix does not apply.: ruled out, "ghost_localhost.starts_10m 0" (E6)
- Memory exhaustion or OOM is ruled out: no OOM and memory is about 1% of host memory.: ruled out, "ghost_localhost.oom 0" (E6)
- Storage not writable is ruled out: all writable content checks read 1.: ruled out, "ghost_localhost.writable_ghost_content_images 1" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0511 for 4 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-30 13:14:18 UTC incident_opened: ServiceDown
- 2026-11-30 13:14:45 UTC proposal: restart ghost_localhost (agrees with the rules table)
- 2026-11-30 13:14:56 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 13:14:56 UTC decision: ACT - restart_ghost_localhost: proposed by the model, every precondition met (its runbook lists it)
- 2026-11-30 13:14:58 UTC alert_attached: CustomerCheckFailing
- 2026-11-30 13:15:49 UTC op_result: restart ghost_localhost -> running
- 2026-11-30 13:16:09 UTC job_result: restart ghost_localhost -> failed
- 2026-11-30 13:16:09 UTC verify_result: NOT_RECOVERED - restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health answered 503))
- 2026-11-30 13:16:09 UTC escalation: to claude-sonnet-5-5 on the fix did not move the metric: restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health answered 503))
- 2026-11-30 13:16:14 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
