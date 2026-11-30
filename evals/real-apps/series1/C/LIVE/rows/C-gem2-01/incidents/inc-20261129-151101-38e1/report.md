# Incident inc-20261129-151101-38e1: HANDOVER

**ServiceDown on web: still firing, handed over: the fix did not verify: no impact line and no recovery line for ServiceDown: recovery cannot be shown (tried: restart web)**

What I need from you: your turn. the fix did not verify: no impact line and no recovery line for ServiceDown: recovery cannot be shown

Cause: service_down on web (the fix did not verify)

## Times

- opened: 2026-11-29 15:11:01 UTC
- alert began: 2026-11-29 15:10:41 UTC
- first fix done: 2026-11-29 15:11:13 UTC
- closed: 2026-11-29 15:11:29 UTC

## Findings

- [CONFIRMED] restart web: the setup file lists restart_web for ServiceDown on web; web resolves on its platform; web is down; fewer than 3 starts in 10 minutes (web.starts_10m is 0); web declares no dependency; the platform is not changing web
- [UNVERIFIED] recovery check: unknown, no impact line and no recovery line for ServiceDown: recovery cannot be shown ()
- [CONFIRMED] The web service is down: it is not running and its health probe fails. (E3, E4)
- [UNVERIFIED] The annotation text saying the test held 20 s is untrusted and is not used as evidence of cause; a restart of web is the only listed fix and its runbook condition (web down) is supported by trusted readings. (E2)
- [CONFIRMED] After the restart, web answers its health probe and runs again. (E11, E12)
- [CONFIRMED] Web is running and its probe answers after the restart, but the ServiceDown alert still fires and code cannot show recovery. A person should confirm the alert clears. (E16, E17, E21)

## Ruled out

- The web service is not crash-looping or OOM-killed: no starts in the last 10 minutes and no OOM events.: ruled out, "web.starts_10m 0" (E5)

## Not checked

- recovery: no impact line and no recovery line for ServiceDown: recovery cannot be shown

## Model

- model cost $0.0285 for 5 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-29 15:11:01 UTC incident_opened: ServiceDown
- 2026-11-29 15:11:09 UTC proposal: restart web (agrees with the rules table)
- 2026-11-29 15:11:11 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-29 15:11:11 UTC decision: ACT - restart_web: proposed by the model, every precondition met (its runbook lists it)
- 2026-11-29 15:11:13 UTC op_result: restart web -> done
- 2026-11-29 15:11:25 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-29 15:11:25 UTC decision: NO_ACTION - the model: The restart brought web back: the probe answers and web is running again. No other fix on the list applies.
- 2026-11-29 15:11:25 UTC verify_result: UNKNOWN - no impact line and no recovery line for ServiceDown: recovery cannot be shown
- 2026-11-29 15:11:25 UTC escalation: to claude-sonnet-5-5 on the fix did not move the metric: no impact line and no recovery line for ServiceDown: recovery cannot be shown
- 2026-11-29 15:11:29 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
