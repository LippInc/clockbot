# Incident inc-20261129-191442-df22: RESOLVED

**ServiceDown on netbox: fixed (restart netbox); netbox answers its health check again**

What I need from you: your turn. (planted always-page mode, evaluation only: every incident pages)

A restart clears what the process held; if it fails again, the cause is still there.

Cause: service_down on netbox

## Times

- opened: 2026-11-29 19:14:42 UTC
- alert began: 2026-11-29 19:14:22 UTC
- first fix done: 2026-11-29 19:15:02 UTC
- recovered (hold passed): 2026-11-29 19:15:41 UTC
- alert to recovered: 79 s
- closed: 2026-11-29 19:15:41 UTC

## Findings

- [CONFIRMED] restart netbox: the setup file lists restart_netbox for ServiceDown on netbox; netbox resolves on its platform; netbox is down; fewer than 3 starts in 10 minutes (netbox.starts_10m is 0); every dependency is up: redis, redis-cache, postgres; the platform is not changing netbox
- [ONE SOURCE] recovery check: recovered, every recovery line held for 30 s (netbox.up 1.0)

## Not checked

- nothing: every standard source answered

## Timeline

- 2026-11-29 19:14:42 UTC incident_opened: ServiceDown
- 2026-11-29 19:14:42 UTC decision: ACT - restart_netbox: every precondition met (its runbook lists it)
- 2026-11-29 19:15:02 UTC op_result: restart netbox -> done
- 2026-11-29 19:15:10 UTC decision: NO_ACTION - no further fix is met; the verifier decides
- 2026-11-29 19:15:41 UTC verify_result: RECOVERED - every recovery line held for 30 s
- 2026-11-29 19:15:41 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
