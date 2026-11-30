# Incident inc-20261129-141301-200b: HANDOVER

**CrashLooping on web: still firing, handed over: the model handed over: web is down and crash-looping (probe fails, 7 to 10 starts in 10 minutes, no OOM). The only fix on the list, restart_web, is blocked by its not_crash_looping precondition (fewer than 3 starts in 10 minutes is not met), so a person needs to find why web keeps failing on start, since a restart is not allowed here.**

What I need from you: your turn. the model handed over: web is down and crash-looping (probe fails, 7 to 10 starts in 10 minutes, no OOM). The only fix on the list, restart_web, is blocked by its not_crash_looping precondition (fewer than 3 starts in 10 minutes is not met), so a person needs to find why web keeps failing on start, since a restart is not allowed here.

Cause: unknown on unknown

## Times

- opened: 2026-11-29 14:13:01 UTC
- alert began: 2026-11-29 14:13:01 UTC
- closed: 2026-11-29 14:13:27 UTC

## Findings

- [CONFIRMED] web is crash-looping: it is running but starts repeatedly and the health probe fails. (E3, E4)
- [UNVERIFIED] The alert annotation claims a test hold of 0 s; it is untrusted and does not establish the fault. (E2)

## Ruled out

- restart web: ruled out, fewer than 3 starts in 10 minutes (web.starts_10m is 12) (runtime)
- Out-of-memory is not the cause of the restarts: the OOM counter is zero.: ruled out, "web.oom 0" (E5)

## Not checked

- impact: this app declares no impact lines

## Model

- model cost $0.0017 for 2 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-29 14:13:01 UTC incident_opened: CrashLooping
- 2026-11-29 14:13:12 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-29 14:13:12 UTC decision: HANDOVER - the model: web is down and crash-looping (probe fails, 7 to 10 starts in 10 minutes, no OOM). The only fix on the list, restart_web, is blocked by its not_crash_looping precondition (fewer than 3 starts in 10 minutes is not met), so a person needs to find why web keeps failing on start, since a restart is not allowed here.
- 2026-11-29 14:13:27 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-29 14:13:27 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
