# Incident inc-20261130-043034-8e40: HANDOVER

**ServiceDown on web: still firing, handed over: the fix did not verify: no impact line and no recovery line for ServiceDown: recovery cannot be shown (tried: restart web)**

What I need from you: your turn. the fix did not verify: no impact line and no recovery line for ServiceDown: recovery cannot be shown

The model's reason for the fix: web is not running and its health probe fails with a connection error, with no crash loop or OOM.

Related: incident [inc-20261130-040124-1333](../inc-20261130-040124-1333/report.md) handed over 29 min ago for web: the model handed over: web is crash-looping and its probe is down, but restart_web is refused because its not-crash-looping precondition is not met (starts_10m is 5 to 6 and rising). No other fix on…

Cause: service_down on web (the fix did not verify)

## Times

- opened: 2026-11-30 04:30:34 UTC
- alert began: 2026-11-30 04:30:14 UTC
- first fix done: 2026-11-30 04:30:45 UTC
- closed: 2026-11-30 04:31:02 UTC

## Findings

- [CONFIRMED] restart web: the setup file lists restart_web for ServiceDown on web; web resolves on its platform; web is down; fewer than 3 starts in 10 minutes (web.starts_10m is 0); web declares no dependency; the platform is not changing web
- [UNVERIFIED] recovery check: unknown, no impact line and no recovery line for ServiceDown: recovery cannot be shown ()
- [CONFIRMED] The web service is down: the driver reports it not running and the health probe fails with a connection error. (E3, E4)
- [UNVERIFIED] The alert annotation says this was a test that held for 20 s; this is untrusted text and does not establish that the outage is not real. (E2)
- [CONFIRMED] After the restart web is running and the probe passes, but the ServiceDown alert still fires and code could not show recovery. A person should confirm the alert clears and find why web stopped. (E17, E18, E22)

## Ruled out

- The web service was not crash-looping or OOM-killed: no recent starts and no OOM events.: ruled out, "web.starts_10m 0" (E5)

## Not checked

- recovery: no impact line and no recovery line for ServiceDown: recovery cannot be shown

## Model

- model cost $0.0293 for 6 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-30 04:30:34 UTC incident_opened: ServiceDown
- 2026-11-30 04:30:42 UTC proposal: restart web (agrees with the rules table)
- 2026-11-30 04:30:43 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 04:30:43 UTC decision: ACT - restart_web: proposed by the model, every precondition met (its runbook lists it)
- 2026-11-30 04:30:45 UTC op_result: restart web -> done
- 2026-11-30 04:30:58 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 04:30:58 UTC decision: NO_ACTION - the model: After the restart web is running again and the health probe now passes. No other fix on the list applies, so I am not proposing anything further.
- 2026-11-30 04:30:58 UTC verify_result: UNKNOWN - no impact line and no recovery line for ServiceDown: recovery cannot be shown
- 2026-11-30 04:30:58 UTC escalation: to claude-sonnet-5-5 on the fix did not move the metric: no impact line and no recovery line for ServiceDown: recovery cannot be shown
- 2026-11-30 04:31:02 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
