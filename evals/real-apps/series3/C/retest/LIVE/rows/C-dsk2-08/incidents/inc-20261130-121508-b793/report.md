# Incident inc-20261130-121508-b793: HANDOVER

**CustomerCheckFailing on ghost_localhost: still firing, handed over: the model handed over: The failing customer check is the images directory not being writable (writable_ghost_content_images 0), while the service is running and up. Neither restart nor start addresses a filesystem permission fault, and a restart already failed earlier in this incident, so a person needs to check the images directory permissions and disk.**

What I need from you: your turn. the model handed over: The failing customer check is the images directory not being writable (writable_ghost_content_images 0), while the service is running and up. Neither restart nor start addresses a filesystem permission fault, and a restart already failed earlier in this incident, so a person needs to check the images directory permissions and disk.

Related: incident [inc-20261130-115356-31f3](../inc-20261130-115356-31f3/report.md) handed over 19 min ago for ghost_localhost: restart ghost_localhost did not complete (ghost_localhost.service does not serve 60 s after the restart (health answered 503))

Cause: not proven; the top finding: [ONE SOURCE] Customer impact is the images content directory not being writable; every other writable check passes and the service is up. (E5) (ghost_localhost)

## Times

- opened: 2026-11-30 12:15:08 UTC
- alert began: 2026-11-30 12:14:08 UTC
- closed: 2026-11-30 12:15:34 UTC

## Findings

- [ONE SOURCE] an impact line is outside its limit: ghost_localhost.writable_ghost_content_images is 0, needs == 1
- [ONE SOURCE] Customer impact is the images content directory not being writable; every other writable check passes and the service is up. (E5)
- [ONE SOURCE] A restart was already tried in this incident and it failed, so a further restart is not a valid next step. (E10)
- [UNVERIFIED] The error lines about favicon image size URLs are untrusted log text; they show image-processing errors but do not show why the images directory is not writable, and I could not check the filesystem cause. (E9)

## Ruled out

- start ghost_localhost if it crashed (start_ghost_localhost): ruled out, ghost_localhost is running, so there is nothing to start (runtime); systemd Result is success, which is no crash (a clean stop pages) (driver)
- restart ghost_localhost: ruled out, ghost_localhost is up; no out-of-memory kill; memory under the ceiling 0.97 of the host's memory (the service has no memory limit); memory of the host's memory (the service has no memory limit) not over 0.9 and rising; not slower than 2 s for 60 s (probe)
- The service is not crashed or down: it is running and answering its health probe, so start_ghost_localhost does not apply.: ruled out, "ghost_localhost.up 1" (E4)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0023 for 1 calls, answered by claude-haiku-5-5

## Seen before

- job_finished restart_ghost_localhost {} 19 min ago (11:55:46 UTC) status failed for incident inc-20261130-115356-31f3 (ops log; a pointer, never a precondition)

## Timeline

- 2026-11-30 12:15:08 UTC incident_opened: CustomerCheckFailing
- 2026-11-30 12:15:19 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-30 12:15:19 UTC decision: HANDOVER - the model: The failing customer check is the images directory not being writable (writable_ghost_content_images 0), while the service is running and up. Neither restart nor start addresses a filesystem permission fault, and a restart already failed earlier in this incident, so a person needs to check the images directory permissions and disk.
- 2026-11-30 12:15:34 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 12:15:34 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
