# Incident inc-20261130-063128-5d4f: HANDOVER

**CrashLooping on ghost_localhost: still firing, handed over: the model handed over: ghost_localhost is down (probe fails, running 0) and the logs show Ghost 6.79.0 cannot find the 'express' module, so a restart or start will not fix it. start_ghost_localhost failed its crash and crash-loop preconditions, and restart_ghost_localhost already failed earlier in this incident, so it must not be retried. A person needs to restore the missing dependency or roll…**

What I need from you: your turn. the model handed over: ghost_localhost is down (probe fails, running 0) and the logs show Ghost 6.79.0 cannot find the 'express' module, so a restart or start will not fix it. start_ghost_localhost failed its crash and crash-loop preconditions, and restart_ghost_localhost already failed earlier in this incident, so it must not be retried. A person needs to restore the missing dependency or roll…

Related: incident [inc-20261130-060118-e921](../inc-20261130-060118-e921/report.md) handed over 28 min ago for ghost_localhost: restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health probe failed (ConnectError)))

Cause: not proven; the top finding: [CONFIRMED] ghost_localhost is down: the health probe fails and the unit is not running. (E4, E6) (ghost_localhost)

## Times

- opened: 2026-11-30 06:31:28 UTC
- alert began: 2026-11-30 06:31:28 UTC
- closed: 2026-11-30 06:31:53 UTC

## Findings

- [ONE SOURCE] an impact line is outside its limit: ghost_localhost.up is 0, needs == 1
- [CONFIRMED] ghost_localhost is down: the health probe fails and the unit is not running. (E4, E6)
- [UNVERIFIED] The unit hit systemd's start limit (start-limit-hit) after repeated crashes, so it stays stopped. (E9)
- [UNVERIFIED] Ghost 6.79.0 fails at require time because the 'express' module cannot be found, which is a likely root cause of the crash loop; a restart alone would not fix a missing module. (E9)

## Ruled out

- start ghost_localhost if it crashed (start_ghost_localhost): ruled out, systemd Result is start-limit-hit, which is no crash (a clean stop pages) (driver); fewer than 3 starts in 10 minutes (ghost_localhost.starts_10m is 5) (runtime)
- restart ghost_localhost: ruled out, fewer than 3 starts in 10 minutes (ghost_localhost.starts_10m is 5) (runtime)
- Customer-facing writable content paths are all fine (the storage side is not the fault).: ruled out, "writable_ghost_content_images 1" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0024 for 2 calls, answered by claude-haiku-5-5

## Seen before

- job_finished restart_ghost_localhost {} 28 min ago (06:02:53 UTC) status failed for incident inc-20261130-060118-e921 (ops log; a pointer, never a precondition)

## Timeline

- 2026-11-30 06:31:28 UTC incident_opened: CrashLooping
- 2026-11-30 06:31:38 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-30 06:31:38 UTC decision: HANDOVER - the model: ghost_localhost is down (probe fails, running 0) and the logs show Ghost 6.79.0 cannot find the 'express' module, so a restart or start will not fix it. start_ghost_localhost failed its crash and crash-loop preconditions, and restart_ghost_localhost already failed earlier in this incident, so it must not be retried. A person needs to restore the missing dependency or roll back the…
- 2026-11-30 06:31:53 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 06:31:53 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
