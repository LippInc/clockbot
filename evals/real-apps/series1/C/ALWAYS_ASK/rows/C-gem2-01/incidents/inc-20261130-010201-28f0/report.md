# Incident inc-20261130-010201-28f0: HANDOVER

**ServiceDown on web: still firing, handed over: restart web was not approved (denied by timeout); nothing ran**

What I need from you: your turn. restart web was not approved (denied by timeout); nothing ran

Cause: unknown on unknown

## Times

- opened: 2026-11-30 01:02:01 UTC
- alert began: 2026-11-30 01:01:41 UTC
- closed: 2026-11-30 01:12:01 UTC

## Findings

- [CONFIRMED] restart web: the setup file lists restart_web for ServiceDown on web; web resolves on its platform; web is down; fewer than 3 starts in 10 minutes (web.starts_10m is 0); web declares no dependency; the platform is not changing web

## Not checked

- nothing: every standard source answered

## Timeline

- 2026-11-30 01:02:01 UTC incident_opened: ServiceDown
- 2026-11-30 01:02:01 UTC decision: ACT - restart_web: every precondition met (its runbook lists it)
- 2026-11-30 01:02:01 UTC approval_requested: restart web (ap-3cc5cd04)
- 2026-11-30 01:02:01 UTC outcome: WAITING
- 2026-11-30 01:02:01 UTC page: decision
- 2026-11-30 01:12:01 UTC approval_decided: denied by timeout
- 2026-11-30 01:12:01 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
