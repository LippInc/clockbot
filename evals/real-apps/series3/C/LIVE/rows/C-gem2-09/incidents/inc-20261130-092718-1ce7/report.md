# Incident inc-20261130-092718-1ce7: HANDOVER

**CrashLooping on ghost_localhost: still firing, handed over: the model handed over: Ghost is down on every content path and the logs show EACCES on /var/www/ghost/content/settings/routes.yaml. No listed fix changes file permissions, and a restart already failed in this incident. A person needs to check and fix ownership/permissions on the content directory.**

What I need from you: your turn. the model handed over: Ghost is down on every content path and the logs show EACCES on /var/www/ghost/content/settings/routes.yaml. No listed fix changes file permissions, and a restart already failed in this incident. A person needs to check and fix ownership/permissions on the content directory.

Related: incident [inc-20261130-090738-e890](../inc-20261130-090738-e890/report.md) handed over 18 min ago for ghost_localhost: restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health probe failed (ConnectError)))

Cause: not proven; the top finding: [CONFIRMED] ghost_localhost is down for customers: the health probe fails and every content-writable reading is 0. (E4, E5, E3) (ghost_localhost)

## Times

- opened: 2026-11-30 09:27:18 UTC
- alert began: 2026-11-30 09:27:18 UTC
- closed: 2026-11-30 09:27:46 UTC

## Findings

- [ONE SOURCE] an impact line is outside its limit: ghost_localhost.up is 0, needs == 1; ghost_localhost.writable_ghost_content_images is 0, needs == 1; ghost_localhost.writable_ghost_content_public is 0, needs == 1; ghost_localhost.writable_ghost_content_themes is 0, needs == 1; ghost_localhost.writable_ghost_content_apps is 0, needs == 1; ghost_localhost.writable_ghost_content_data is 0, needs == 1
- [CONFIRMED] ghost_localhost is down for customers: the health probe fails and every content-writable reading is 0. (E4, E5, E3)
- [UNVERIFIED] The crash loop is caused by a permission error: Ghost cannot open /var/www/ghost/content/settings/routes.yaml (EACCES), so it shuts down on start. Only the untrusted log text shows this, so it is not yet confirmed by trusted state. (E9)
- [ONE SOURCE] A restart of ghost_localhost already ran earlier in this incident history and failed, so restart is not a valid next step. (E10)
- [UNVERIFIED] No listed fix addresses a file-permission fault. Restart and start only relaunch the process, which keeps hitting the same EACCES. Ownership or mode of the content directory must be fixed by a person; I cannot tell from the evidence whether the process is merely stopped rather than crashing. (E6)

## Ruled out

- start ghost_localhost if it crashed (start_ghost_localhost): ruled out, ghost_localhost is running, so there is nothing to start (runtime); systemd Result is success, which is no crash (a clean stop pages) (driver); fewer than 3 starts in 10 minutes (ghost_localhost.starts_10m is 8) (runtime)
- restart ghost_localhost: ruled out, fewer than 3 starts in 10 minutes (ghost_localhost.starts_10m is 8) (runtime)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0024 for 1 calls, answered by claude-haiku-5-5

## Seen before

- job_finished restart_ghost_localhost {} 18 min ago (09:08:52 UTC) status failed for incident inc-20261130-090738-e890 (ops log; a pointer, never a precondition)

## Timeline

- 2026-11-30 09:27:18 UTC incident_opened: CrashLooping
- 2026-11-30 09:27:31 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-30 09:27:31 UTC decision: HANDOVER - the model: Ghost is down on every content path and the logs show EACCES on /var/www/ghost/content/settings/routes.yaml. No listed fix changes file permissions, and a restart already failed in this incident. A person needs to check and fix ownership/permissions on the content directory.
- 2026-11-30 09:27:46 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 09:27:46 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
