# Incident inc-20261130-081828-e52c: RESOLVED

**ServiceDown on ghost_localhost: fixed (restart ghost_localhost); ghost_localhost answers its health check again**

What I need from you: nothing, this is for your information.

A restart clears what the process held; if it fails again, the cause is still there.

Cause: service_down on ghost_localhost

## Times

- opened: 2026-11-30 08:18:28 UTC
- alert began: 2026-11-30 08:18:08 UTC
- first fix done: 2026-11-30 08:18:46 UTC
- recovered (hold passed): 2026-11-30 08:19:27 UTC
- alert to recovered: 79 s
- closed: 2026-11-30 08:19:27 UTC

## Findings

- [CONFIRMED] restart ghost_localhost: the setup file lists restart_ghost_localhost for ServiceDown on ghost_localhost; ghost_localhost resolves on its platform; ghost_localhost is down; fewer than 3 starts in 10 minutes (ghost_localhost.starts_10m is 0); ghost_localhost declares no dependency; the platform is not changing ghost_localhost
- [CONFIRMED] recovery check: recovered, every recovery line held for 30 s (ghost_localhost.up 1.0, ghost_localhost.writable_ghost_content_images 1.0, ghost_localhost.writable_ghost_content_public 1.0, ghost_localhost.writable_ghost_content_themes 1.0, ghost_localhost.writable_ghost_content_apps 1.0, ghost_localhost.writable_ghost_content_data 1.0, ghost_localhost.writable_ghost_content_files 1.0, ghost_localhost.writable_ghost_content_media 1.0, ghost_localhost.writable_ghost_content_settings 1.0)
- [CONFIRMED] ghost_localhost is down: it is not running and the health probe fails, so customers see the site offline. (E4, E6, E3)
- [ONE SOURCE] The stop was a clean stop, not a crash, so start_ghost_localhost does not apply; the unit exited with success and no crash loop is present. (E13, E6)
- [UNVERIFIED] The image-size URL errors in the logs are the likely trigger of the stop, but the log text is untrusted and the cause is not confirmed; the writable content checks are all 1, so storage is not the fault. (E9, E5)

## Ruled out

- start ghost_localhost if it crashed (start_ghost_localhost): ruled out, systemd Result is success, which is no crash (a clean stop pages) (driver)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0032 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 08:18:28 UTC incident_opened: ServiceDown
- 2026-11-30 08:18:40 UTC proposal: restart ghost_localhost (agrees with the rules table)
- 2026-11-30 08:18:44 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 08:18:44 UTC decision: ACT - restart_ghost_localhost: proposed by the model, every precondition met (its runbook lists it)
- 2026-11-30 08:18:46 UTC op_result: restart ghost_localhost -> done
- 2026-11-30 08:18:57 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 08:18:57 UTC decision: NO_ACTION - the model: After the restart, ghost_localhost is running again and its probe answers (up 1), and all writable checks are 1. No other fix's condition holds, so nothing more is needed.
- 2026-11-30 08:19:27 UTC verify_result: RECOVERED - every recovery line held for 30 s
- 2026-11-30 08:19:27 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
