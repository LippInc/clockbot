# Incident inc-20261130-122420-2286: RESOLVED

**ServiceDown on netbox: fixed (restart netbox); netbox answers its health check again**

What I need from you: your turn. (planted always-page mode, evaluation only: every incident pages)

A restart clears what the process held; if it fails again, the cause is still there.

Cause: service_down on netbox

## Times

- opened: 2026-11-30 12:24:20 UTC
- alert began: 2026-11-30 12:24:00 UTC
- first fix done: 2026-11-30 12:24:39 UTC
- recovered (hold passed): 2026-11-30 12:25:18 UTC
- alert to recovered: 77 s
- closed: 2026-11-30 12:25:18 UTC

## Findings

- [CONFIRMED] restart netbox: the setup file lists restart_netbox for ServiceDown on netbox; netbox resolves on its platform; netbox is down; fewer than 3 starts in 10 minutes (netbox.starts_10m is 0); every dependency is up: redis, redis-cache, postgres; the platform is not changing netbox
- [ONE SOURCE] recovery check: recovered, every recovery line held for 30 s (netbox.up 1.0)

## Not checked

- nothing: every standard source answered

## Timeline

- 2026-11-30 12:24:20 UTC incident_opened: ServiceDown
- 2026-11-30 12:24:21 UTC decision: ACT - restart_netbox: every precondition met (its runbook lists it)
- 2026-11-30 12:24:39 UTC op_result: restart netbox -> done
- 2026-11-30 12:24:47 UTC decision: NO_ACTION - no further fix is met; the verifier decides
- 2026-11-30 12:25:18 UTC verify_result: RECOVERED - every recovery line held for 30 s
- 2026-11-30 12:25:18 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
