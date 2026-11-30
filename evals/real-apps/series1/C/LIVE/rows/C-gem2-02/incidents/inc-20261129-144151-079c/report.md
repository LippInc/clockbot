# Incident inc-20261129-144151-079c: HANDOVER

**CrashLooping on web: still firing, handed over: the model handed over: web is crash-looping (10 starts in 10 minutes, probe failing, no OOM). The only allowed fix, restart_web, is blocked because its precondition requires fewer than 3 starts in 10 minutes, so a person needs to find why web fails on start.**

What I need from you: your turn. the model handed over: web is crash-looping (10 starts in 10 minutes, probe failing, no OOM). The only allowed fix, restart_web, is blocked because its precondition requires fewer than 3 starts in 10 minutes, so a person needs to find why web fails on start.

Cause: unknown on unknown

## Times

- opened: 2026-11-29 14:41:51 UTC
- alert began: 2026-11-29 14:41:51 UTC
- closed: 2026-11-29 14:42:19 UTC

## Findings

- [CONFIRMED] The web service is failing its health probe and is restarting repeatedly (7 starts in 10 minutes) while the driver reports it running. (E3, E4)
- [UNVERIFIED] The alert annotation claims the test was held for 0 s; this is untrusted text and does not establish anything about the fault. (E2)
- [INFERRED] web is crash-looping: it started 10 times in the last 10 minutes and its health probe is failing, so the one allowed fix (restart_web) is blocked by its own not-crash-looping precondition. (E11, E10)

## Ruled out

- restart web: ruled out, fewer than 3 starts in 10 minutes (web.starts_10m is 13) (runtime)
- The web crash loop is not caused by memory exhaustion: no OOM events were recorded.: ruled out, "web.oom 0" (E5)

## Not checked

- impact: this app declares no impact lines

## Model

- model cost $0.0020 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-29 14:41:51 UTC incident_opened: CrashLooping
- 2026-11-29 14:42:04 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-29 14:42:04 UTC decision: HANDOVER - the model: web is crash-looping (10 starts in 10 minutes, probe failing, no OOM). The only allowed fix, restart_web, is blocked because its precondition requires fewer than 3 starts in 10 minutes, so a person needs to find why web fails on start.
- 2026-11-29 14:42:19 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-29 14:42:19 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
