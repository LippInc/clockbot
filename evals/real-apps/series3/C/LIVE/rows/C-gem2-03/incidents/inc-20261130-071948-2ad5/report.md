# Incident inc-20261130-071948-2ad5: HANDOVER

**CrashLooping on ghost_localhost: still firing, handed over: the model handed over: ghost_localhost is down and crash-looping (running 0, 5 starts in 10 minutes), and the log text points to a syntax error in /var/www/ghost/config.production.json. Neither start nor restart repairs a broken config file, and systemd has already hit its start limit. A person needs to fix the config file and then bring the service back up.**

What I need from you: your turn. the model handed over: ghost_localhost is down and crash-looping (running 0, 5 starts in 10 minutes), and the log text points to a syntax error in /var/www/ghost/config.production.json. Neither start nor restart repairs a broken config file, and systemd has already hit its start limit. A person needs to fix the config file and then bring the service back up.

Cause: not proven; the top finding: [ONE SOURCE] ghost_localhost is down and crash-looping: it is not running and has been started 5 times in the last 10 minutes. (E6, E4) (ghost_localhost)

## Times

- opened: 2026-11-30 07:19:48 UTC
- alert began: 2026-11-30 07:19:48 UTC
- closed: 2026-11-30 07:20:15 UTC

## Findings

- [ONE SOURCE] an impact line is outside its limit: ghost_localhost.up is 0, needs == 1
- [ONE SOURCE] ghost_localhost is down and crash-looping: it is not running and has been started 5 times in the last 10 minutes. (E6, E4)
- [UNVERIFIED] The crash cause appears to be a syntax error in /var/www/ghost/config.production.json (an empty "url" value), and systemd has hit its start limit. This comes only from log text, so it is unverified by trusted state. (E9)
- [ONE SOURCE] Customer impact is confirmed: the site is down, while the writable content checks pass, so the outage is not a storage or permissions problem. (E4, E5)

## Ruled out

- start ghost_localhost if it crashed (start_ghost_localhost): ruled out, systemd Result is start-limit-hit, which is no crash (a clean stop pages) (driver); fewer than 3 starts in 10 minutes (ghost_localhost.starts_10m is 5) (runtime)
- restart ghost_localhost: ruled out, fewer than 3 starts in 10 minutes (ghost_localhost.starts_10m is 5) (runtime)
- Ruled out: out-of-memory kill as the cause of the crash loop.: ruled out, "ghost_localhost.oom 0" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0026 for 2 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 07:19:48 UTC incident_opened: CrashLooping
- 2026-11-30 07:20:00 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-30 07:20:00 UTC decision: HANDOVER - the model: ghost_localhost is down and crash-looping (running 0, 5 starts in 10 minutes), and the log text points to a syntax error in /var/www/ghost/config.production.json. Neither start nor restart repairs a broken config file, and systemd has already hit its start limit. A person needs to fix the config file and then bring the service back up.
- 2026-11-30 07:20:15 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 07:20:15 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
