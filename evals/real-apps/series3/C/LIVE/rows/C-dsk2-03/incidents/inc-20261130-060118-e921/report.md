# Incident inc-20261130-060118-e921: HANDOVER

**ServiceDown on ghost_localhost + CrashLooping on ghost_localhost: still firing, handed over: restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health probe failed (ConnectError)))**

What I need from you: your turn. restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health probe failed (ConnectError)))

The model's reason for the fix: The service is running but the probe fails with HTTP 500, and every restart precondition is met.
The model's own fallback: If it doesn't, the database needs a person.

Cause: service_down on ghost_localhost (not proven: the fix did not complete)

## Times

- opened: 2026-11-30 06:01:18 UTC
- alert began: 2026-11-30 06:00:58 UTC
- closed: 2026-11-30 06:02:58 UTC

## Findings

- [CONFIRMED] restart ghost_localhost: the setup file lists restart_ghost_localhost for ServiceDown on ghost_localhost; ghost_localhost resolves on its platform; ghost_localhost is down; fewer than 3 starts in 10 minutes (ghost_localhost.starts_10m is 0); ghost_localhost declares no dependency; the platform is not changing ghost_localhost
- restart ghost_localhost was still running after 45 s; Clockbot waited for it and then checked the result.
- [UNVERIFIED] recovery check: not recovered, restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health probe failed (ConnectError))) ()
- [CONFIRMED] ghost_localhost is up as a process but customers are down: the health probe fails with HTTP 500. (E3, E4)
- [UNVERIFIED] The 500 errors come from failed database connections (ECONNREFUSED on acquiring a connection), which points to a backing dependency refusing connections rather than the Ghost process itself. Only log text supports this, so it is unverified. (E9)
- [ONE SOURCE] The restart did not help: ghost_localhost now crash-loops, and its boot fails because the database connection on port 3306 is refused. The database is unreachable and needs a person. (E19, E23)

## Ruled out

- start ghost_localhost if it crashed (start_ghost_localhost): ruled out, ghost_localhost is running, so there is nothing to start (runtime); systemd Result is success, which is no crash (a clean stop pages) (driver)
- The service did not crash, so start_ghost_localhost does not apply: it is running with no recent starts and no OOM.: ruled out, "ghost_localhost.running 1" (E6)
- Content storage is not the fault: all writable checks for the content directories pass.: ruled out, "writable_ghost_content_images 1" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0580 for 6 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-30 06:01:18 UTC incident_opened: ServiceDown
- 2026-11-30 06:01:38 UTC proposal: HANDOVER (differs from the rules table)
- 2026-11-30 06:01:38 UTC escalation: to claude-sonnet-5-5 on the model proposes HANDOVER; the rules table's concrete answer is a fix with every precondition met
- 2026-11-30 06:01:51 UTC proposal: restart ghost_localhost (agrees with the rules table)
- 2026-11-30 06:01:53 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 06:01:53 UTC decision: ACT - restart_ghost_localhost: proposed by the model, every precondition met (its runbook lists it)
- 2026-11-30 06:02:08 UTC alert_attached: CrashLooping
- 2026-11-30 06:02:38 UTC op_result: restart ghost_localhost -> running
- 2026-11-30 06:02:54 UTC job_result: restart ghost_localhost -> failed
- 2026-11-30 06:02:54 UTC verify_result: NOT_RECOVERED - restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health probe failed (ConnectError)))
- 2026-11-30 06:02:58 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
