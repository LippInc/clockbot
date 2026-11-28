# Incident inc-20261128-050304-26f2: HANDOVER

**ShopLogVolumeFull: still down, handed over: the model handed over: The volume is full because of a 30 MB non-rotated file, memprofile-7.bin, in shop-blue. No allowed fix can clear it: compress_logs has no rotated files to work on, the log level is already info, and deleting files is not allowed. A person needs to decide what to do with memprofile-7.bin, and should also look at the checkout KeyError on inactive shop-green.**

What I need from you: your turn. the model handed over: The volume is full because of a 30 MB non-rotated file, memprofile-7.bin, in shop-blue. No allowed fix can clear it: compress_logs has no rotated files to work on, the log level is already info, and deleting files is not allowed. A person needs to decide what to do with memprofile-7.bin, and should also look at the checkout KeyError on inactive shop-green.

Cause: unknown on unknown

## Times

- opened: 2026-11-28 05:03:04 UTC
- alert began: 2026-11-28 05:02:59 UTC
- closed: 2026-11-28 05:03:33 UTC

## Findings

- [ONE SOURCE] customers are fine: success ratio 1.000, checkout p95 0.05 s (client metrics)
- [CONFIRMED] The log volume is about 90% full because one 30 MB non-rotated file, memprofile-7.bin in shop-blue, takes most of the space. (E6, E16)
- [ONE SOURCE] No rotated log files exist in either color, so compress_logs has nothing it can compress. (E6)
- [ONE SOURCE] Customers are not affected right now: client success is 1, client checkout p95 is under 1 s, and the active blue color shows no 5xx errors. (E17, E18, E8)
- [ONE SOURCE] The inactive shop-green color is returning 500 errors on checkout from a KeyError in pricing; this is not customer-facing while blue is active, but it needs a person to look at it. (E22, E3)

## Ruled out

- set log_level to info: ruled out, log_level is info (platform)
- compress the rotated logs of shop-blue: ruled out, 0 rotated files in the blue folder (disk)
- Verbose logging is not the cause: the log level is already at its default, so set_flag log_level=info does nothing.: ruled out, ""log_level": "info"" (E3)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0023 for 1 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 05:03:04 UTC incident_opened: ShopLogVolumeFull
- 2026-11-28 05:03:18 UTC proposal: HANDOVER (differs from the rules table)
- 2026-11-28 05:03:18 UTC decision: HANDOVER - the model: The volume is full because of a 30 MB non-rotated file, memprofile-7.bin, in shop-blue. No allowed fix can clear it: compress_logs has no rotated files to work on, the log level is already info, and deleting files is not allowed. A person needs to decide what to do with memprofile-7.bin, and should also look at the checkout KeyError on inactive shop-green.
- 2026-11-28 05:03:33 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-28 05:03:33 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
