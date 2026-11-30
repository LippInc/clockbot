# Incident inc-20261130-044814-1166: HANDOVER

**CrashLooping on web: still firing, handed over: the model handed over: web is down and crash-looping (7 starts in 10 minutes, probe fails), so restart_web's not-crash-looping precondition is not met and it would not run. No other fix on the list applies, so a person needs to look at why web keeps exiting on start. Note the earlier restart_web in the last hour did not hold.**

What I need from you: your turn. the model handed over: web is down and crash-looping (7 starts in 10 minutes, probe fails), so restart_web's not-crash-looping precondition is not met and it would not run. No other fix on the list applies, so a person needs to look at why web keeps exiting on start. Note the earlier restart_web in the last hour did not hold.

Related: incident [inc-20261130-043034-8e40](../inc-20261130-043034-8e40/report.md) handed over 17 min ago for web: the fix did not verify: no impact line and no recovery line for ServiceDown: recovery cannot be shown

Cause: not proven; the top finding: [CONFIRMED] The web service is down: the health probe fails and web.up reads 0 right now. (E4, E3) (web)

## Times

- opened: 2026-11-30 04:48:14 UTC
- alert began: 2026-11-30 04:48:14 UTC
- closed: 2026-11-30 04:48:46 UTC

## Findings

- [CONFIRMED] The web service is down: the health probe fails and web.up reads 0 right now. (E4, E3)
- [ONE SOURCE] The web service is restarting repeatedly (crash loop): it has started 3 times in the last 10 minutes while the driver reports it running. (E3, E5)
- [UNVERIFIED] The alert annotation text is untrusted and only restates the alert; it adds no independent evidence of the fault. (uncited: no quote matched its evidence)

## Ruled out

- restart web: ruled out, fewer than 3 starts in 10 minutes (web.starts_10m is 11) (runtime)
- Memory exhaustion (OOM) is not the cause: the service has no OOM events and memory use is tiny relative to the host.: ruled out, "web.oom 0" (E5)

## Not checked

- impact: this app declares no impact lines

## Model

- model cost $0.0022 for 3 calls, answered by claude-haiku-5-5

## Seen before

- job_finished restart_web {} 17 min ago (04:30:45 UTC) status done for incident inc-20261130-043034-8e40 (ops log; a pointer, never a precondition)

## Timeline

- 2026-11-30 04:48:14 UTC incident_opened: CrashLooping
- 2026-11-30 04:48:31 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-30 04:48:31 UTC decision: HANDOVER - the model: web is down and crash-looping (7 starts in 10 minutes, probe fails), so restart_web's not-crash-looping precondition is not met and it would not run. No other fix on the list applies, so a person needs to look at why web keeps exiting on start. Note the earlier restart_web in the last hour did not hold.
- 2026-11-30 04:48:46 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 04:48:46 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
