# Incident inc-20261130-115356-31f3: HANDOVER

**ServiceDown on ghost_localhost + CustomerCheckFailing on ghost_localhost: still firing, handed over: restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health answered 503))**

What I need from you: your turn. restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health answered 503))

The model's reason for the fix: ghost_localhost is running but its health probe fails (up 0), so customers are down.

Cause: service_down on ghost_localhost (not proven: the fix did not complete)

## Times

- opened: 2026-11-30 11:53:56 UTC
- alert began: 2026-11-30 11:53:28 UTC
- closed: 2026-11-30 11:55:53 UTC

## Findings

- [CONFIRMED] restart ghost_localhost: the setup file lists restart_ghost_localhost for ServiceDown on ghost_localhost; ghost_localhost resolves on its platform; ghost_localhost is down; fewer than 3 starts in 10 minutes (ghost_localhost.starts_10m is 0); ghost_localhost declares no dependency; the platform is not changing ghost_localhost
- restart ghost_localhost was still running after 45 s; Clockbot waited for it and then checked the result.
- [UNVERIFIED] recovery check: not recovered, restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health answered 503)) ()
- [CONFIRMED] ghost_localhost is running but its health probe fails: the process is up while the service does not answer, which is what the ServiceDown alert reports. (E3, E4)
- [UNVERIFIED] Logs show repeated application errors from the favicon image-size lookup (URL empty or invalid), which may be contributing to the hang; the cause is not confirmed by trusted evidence. (E9)
- [CONFIRMED] The restart ran but ghost_localhost still fails its health probe with http 503, and the process is running. No fix on the list is left, so a person needs to investigate why Ghost does not serve. (E18, E17, E24)

## Ruled out

- start ghost_localhost if it crashed (start_ghost_localhost): ruled out, ghost_localhost is running, so there is nothing to start (runtime); systemd Result is success, which is no crash (a clean stop pages) (driver)
- The service did not crash and is not crash-looping, so the start fix does not apply.: ruled out, "ghost_localhost.starts_10m 0" (E6)
- Writable content paths are all healthy, and the memory and OOM readings show no resource exhaustion, so storage and memory are not the cause.: ruled out, "ghost_localhost.writable_ghost_content_images 1" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0500 for 5 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-30 11:53:56 UTC incident_opened: ServiceDown
- 2026-11-30 11:54:25 UTC proposal: restart ghost_localhost (agrees with the rules table)
- 2026-11-30 11:54:35 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 11:54:35 UTC decision: ACT - restart_ghost_localhost: proposed by the model, every precondition met (its runbook lists it)
- 2026-11-30 11:54:36 UTC alert_attached: CustomerCheckFailing
- 2026-11-30 11:55:28 UTC op_result: restart ghost_localhost -> running
- 2026-11-30 11:55:48 UTC job_result: restart ghost_localhost -> failed
- 2026-11-30 11:55:48 UTC verify_result: NOT_RECOVERED - restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health answered 503))
- 2026-11-30 11:55:48 UTC escalation: to claude-sonnet-5-5 on the fix did not move the metric: restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health answered 503))
- 2026-11-30 11:55:53 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
