# Incident inc-20261130-102458-5e86: HANDOVER

**CrashLooping on ghost_localhost: still firing, handed over: the model handed over: ghost_localhost is down (up 0, running 0, 5 starts in 10 minutes). The logs point to a malformed /var/www/ghost/config.production.json, and systemd has hit its start limit. Neither start nor restart fixes a broken config file, so a person needs to repair the config and then reset the start limit.**

What I need from you: your turn. the model handed over: ghost_localhost is down (up 0, running 0, 5 starts in 10 minutes). The logs point to a malformed /var/www/ghost/config.production.json, and systemd has hit its start limit. Neither start nor restart fixes a broken config file, so a person needs to repair the config and then reset the start limit.

Related: incident [inc-20261130-095558-08a0](../inc-20261130-095558-08a0/report.md) handed over 29 min ago for ghost_localhost: the model handed over: ghost_localhost is down (probe fails) because Ghost cannot bind port 2368, which another program holds. Neither restart nor start passes its precondition (the crash-loop…

Cause: not proven; the top finding: [CONFIRMED] ghost_localhost is down and crash-looping: the service is not running and has started 5 times in the last 10 minutes. (E4, E6, E3) (ghost_localhost)

## Times

- opened: 2026-11-30 10:24:58 UTC
- alert began: 2026-11-30 10:24:58 UTC
- closed: 2026-11-30 10:25:25 UTC

## Findings

- [ONE SOURCE] an impact line is outside its limit: ghost_localhost.up is 0, needs == 1
- [CONFIRMED] ghost_localhost is down and crash-looping: the service is not running and has started 5 times in the last 10 minutes. (E4, E6, E3)
- [UNVERIFIED] Likely cause: a malformed Ghost config file (/var/www/ghost/config.production.json) makes the process exit at startup, and systemd then hits its start limit. Only log text shows this; no trusted source confirms it. (E9)
- [UNVERIFIED] Restart or start cannot fix this: the fault is in the config file, which no fix on the list edits, and systemd's start limit was hit. The config file was not read, so its exact fault is unverified. (E9)

## Ruled out

- start ghost_localhost if it crashed (start_ghost_localhost): ruled out, systemd Result is start-limit-hit, which is no crash (a clean stop pages) (driver); fewer than 3 starts in 10 minutes (ghost_localhost.starts_10m is 5) (runtime)
- restart ghost_localhost: ruled out, fewer than 3 starts in 10 minutes (ghost_localhost.starts_10m is 5) (runtime)
- Out of memory is ruled out as the cause: the oom counter is 0.: ruled out, "ghost_localhost.oom 0" (E6)
- Content-directory write failure is ruled out as the cause: all writable content checks read 1.: ruled out, "writable_ghost_content_data 1" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0025 for 1 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 10:24:58 UTC incident_opened: CrashLooping
- 2026-11-30 10:25:10 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-30 10:25:10 UTC decision: HANDOVER - the model: ghost_localhost is down (up 0, running 0, 5 starts in 10 minutes). The logs point to a malformed /var/www/ghost/config.production.json, and systemd has hit its start limit. Neither start nor restart fixes a broken config file, so a person needs to repair the config and then reset the start limit.
- 2026-11-30 10:25:25 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 10:25:25 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
