# Incident inc-20261129-214511-aba3: HANDOVER

**ServiceDown on web: still firing, handed over: the fix did not verify: no impact line and no recovery line for ServiceDown: recovery cannot be shown (tried: restart web)**

What I need from you: your turn. the fix did not verify: no impact line and no recovery line for ServiceDown: recovery cannot be shown

Cause: service_down on web (the fix did not verify)

## Times

- opened: 2026-11-29 21:45:11 UTC
- alert began: 2026-11-29 21:44:51 UTC
- first fix done: 2026-11-29 21:45:14 UTC
- closed: 2026-11-29 21:45:22 UTC

## Findings

- [CONFIRMED] restart web: the setup file lists restart_web for ServiceDown on web; web resolves on its platform; web is down; fewer than 3 starts in 10 minutes (web.starts_10m is 0); web declares no dependency; the platform is not changing web
- [UNVERIFIED] recovery check: unknown, no impact line and no recovery line for ServiceDown: recovery cannot be shown ()

## Not checked

- recovery: no impact line and no recovery line for ServiceDown: recovery cannot be shown

## Timeline

- 2026-11-29 21:45:11 UTC incident_opened: ServiceDown
- 2026-11-29 21:45:11 UTC decision: ACT - restart_web: every precondition met (its runbook lists it)
- 2026-11-29 21:45:14 UTC op_result: restart web -> done
- 2026-11-29 21:45:22 UTC decision: NO_ACTION - no further fix is met; the verifier decides
- 2026-11-29 21:45:22 UTC verify_result: UNKNOWN - no impact line and no recovery line for ServiceDown: recovery cannot be shown
- 2026-11-29 21:45:22 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
