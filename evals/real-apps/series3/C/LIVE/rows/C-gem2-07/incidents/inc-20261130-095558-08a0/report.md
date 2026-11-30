# Incident inc-20261130-095558-08a0: HANDOVER

**CrashLooping on ghost_localhost: still firing, handed over: the model handed over: ghost_localhost is down (probe fails) because Ghost cannot bind port 2368, which another program holds. Neither restart nor start passes its precondition (the crash-loop condition is not met), and no fix on the list frees the port, so a person needs to find and stop the process holding port 2368.**

What I need from you: your turn. the model handed over: ghost_localhost is down (probe fails) because Ghost cannot bind port 2368, which another program holds. Neither restart nor start passes its precondition (the crash-loop condition is not met), and no fix on the list frees the port, so a person needs to find and stop the process holding port 2368.

Related: incident [inc-20261130-092718-1ce7](../inc-20261130-092718-1ce7/report.md) handed over 28 min ago for ghost_localhost: the model handed over: Ghost is down on every content path and the logs show EACCES on /var/www/ghost/content/settings/routes.yaml. No listed fix changes file permissions, and a restart already…

Cause: not proven; the top finding: [CONFIRMED] ghost_localhost is down for customers: the health probe fails and the service is restarting repeatedly (starts_10m 4). (E4, E6) (ghost_localhost)

## Times

- opened: 2026-11-30 09:55:58 UTC
- alert began: 2026-11-30 09:55:58 UTC
- closed: 2026-11-30 09:56:25 UTC

## Findings

- [ONE SOURCE] an impact line is outside its limit: ghost_localhost.up is 0, needs == 1
- [CONFIRMED] ghost_localhost is down for customers: the health probe fails and the service is restarting repeatedly (starts_10m 4). (E4, E6)
- [UNVERIFIED] Cause: Ghost fails to bind port 2368 with EADDRINUSE because another program already holds the port, so each start exits and systemd restarts it. (E9)

## Ruled out

- start ghost_localhost if it crashed (start_ghost_localhost): ruled out, ghost_localhost is running, so there is nothing to start (runtime); systemd Result is success, which is no crash (a clean stop pages) (driver); fewer than 3 starts in 10 minutes (ghost_localhost.starts_10m is 10) (runtime)
- restart ghost_localhost: ruled out, fewer than 3 starts in 10 minutes (ghost_localhost.starts_10m is 10) (runtime)
- Memory exhaustion is ruled out as the cause: the service is far below host memory and has never been OOM-killed.: ruled out, "ghost_localhost.oom 0" (E6)
- Content storage is not the cause: all writable content directories report 1.: ruled out, "ghost_localhost.writable_ghost_content_images 1" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0027 for 2 calls, answered by claude-haiku-5-5

## Seen before

- job_finished restart_ghost_localhost {} 47 min ago (09:08:52 UTC) status failed for incident inc-20261130-090738-e890 (ops log; a pointer, never a precondition)

## Timeline

- 2026-11-30 09:55:58 UTC incident_opened: CrashLooping
- 2026-11-30 09:56:10 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-30 09:56:10 UTC decision: HANDOVER - the model: ghost_localhost is down (probe fails) because Ghost cannot bind port 2368, which another program holds. Neither restart nor start passes its precondition (the crash-loop condition is not met), and no fix on the list frees the port, so a person needs to find and stop the process holding port 2368.
- 2026-11-30 09:56:25 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 09:56:25 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
