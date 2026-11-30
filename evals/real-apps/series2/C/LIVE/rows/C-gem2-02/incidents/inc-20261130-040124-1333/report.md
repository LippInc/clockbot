# Incident inc-20261130-040124-1333: HANDOVER

**CrashLooping on web: still firing, handed over: the model handed over: web is crash-looping and its probe is down, but restart_web is refused because its not-crash-looping precondition is not met (starts_10m is 5 to 6 and rising). No other fix on the list applies, so a person needs to look at why web keeps failing to start.**

What I need from you: your turn. the model handed over: web is crash-looping and its probe is down, but restart_web is refused because its not-crash-looping precondition is not met (starts_10m is 5 to 6 and rising). No other fix on the list applies, so a person needs to look at why web keeps failing to start.

Related: incident [inc-20261130-033304-237c](../inc-20261130-033304-237c/report.md) handed over 28 min ago for web: the model handed over: web is crash-looping (starts_10m 4 in the bundle, 6 on the precondition check) and its probe fails, but the restart_web precondition not_crash_looping is not met, so the only…

Cause: not proven; the top finding: [ONE SOURCE] The web service is failing its health probe and restarting repeatedly: starts_10m is 3 while the probe reports down. (E3, E4) (web)

## Times

- opened: 2026-11-30 04:01:24 UTC
- alert began: 2026-11-30 04:01:24 UTC
- closed: 2026-11-30 04:01:51 UTC

## Findings

- [ONE SOURCE] The web service is failing its health probe and restarting repeatedly: starts_10m is 3 while the probe reports down. (E3, E4)
- [UNVERIFIED] The alert's own annotation text ('fire test held 0 s') is untrusted and does not establish any fault; the restart count reading returned no data, so restart history is unverified. (E6)
- [INFERRED] web is in an active crash loop: its start count keeps rising (3, then 5, then 6 in 10 minutes) while the probe is down, so the restart fix is blocked by its not-crash-looping precondition. (E11, E12, E10)

## Ruled out

- restart web: ruled out, fewer than 3 starts in 10 minutes (web.starts_10m is 8) (runtime)
- Memory exhaustion is ruled out as the cause: the service is far below any memory limit and has no OOM kills.: ruled out, "web.oom 0" (E5)

## Not checked

- impact: this app declares no impact lines

## Model

- model cost $0.0023 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 04:01:24 UTC incident_opened: CrashLooping
- 2026-11-30 04:01:36 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-30 04:01:36 UTC decision: HANDOVER - the model: web is crash-looping and its probe is down, but restart_web is refused because its not-crash-looping precondition is not met (starts_10m is 5 to 6 and rising). No other fix on the list applies, so a person needs to look at why web keeps failing to start.
- 2026-11-30 04:01:51 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 04:01:51 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
