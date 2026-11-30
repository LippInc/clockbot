# Incident inc-20261130-033304-237c: HANDOVER

**CrashLooping on web: still firing, handed over: the model handed over: web is crash-looping (starts_10m 4 in the bundle, 6 on the precondition check) and its probe fails, but the restart_web precondition not_crash_looping is not met, so the only fix on the list will not run. A person needs to look at why web keeps restarting before anything else is tried.**

What I need from you: your turn. the model handed over: web is crash-looping (starts_10m 4 in the bundle, 6 on the precondition check) and its probe fails, but the restart_web precondition not_crash_looping is not met, so the only fix on the list will not run. A person needs to look at why web keeps restarting before anything else is tried.

Cause: not proven; the top finding: [CONFIRMED] web is restarting repeatedly (4 starts in 10 minutes) while its health probe fails, so the service is crash-looping. (E3, E4, E5) (web)

## Times

- opened: 2026-11-30 03:33:04 UTC
- alert began: 2026-11-30 03:33:04 UTC
- closed: 2026-11-30 03:33:28 UTC

## Findings

- [CONFIRMED] web is restarting repeatedly (4 starts in 10 minutes) while its health probe fails, so the service is crash-looping. (E3, E4, E5)
- [UNVERIFIED] The alert annotation claims a fire test held 0 s; this is untrusted text and is not used as evidence. (E2)

## Ruled out

- restart web: ruled out, fewer than 3 starts in 10 minutes (web.starts_10m is 8) (runtime)
- Memory exhaustion (OOM kill) is not the cause: the host memory ratio is tiny and no OOM events are recorded.: ruled out, "web.oom 0" (E5)

## Not checked

- impact: this app declares no impact lines

## Model

- model cost $0.0018 for 2 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 03:33:04 UTC incident_opened: CrashLooping
- 2026-11-30 03:33:13 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-30 03:33:13 UTC decision: HANDOVER - the model: web is crash-looping (starts_10m 4 in the bundle, 6 on the precondition check) and its probe fails, but the restart_web precondition not_crash_looping is not met, so the only fix on the list will not run. A person needs to look at why web keeps restarting before anything else is tried.
- 2026-11-30 03:33:28 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 03:33:28 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
