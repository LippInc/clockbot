# Incident inc-20261128-051254-dcb6: HANDOVER

**ShopLogVolumeFull: still down, handed over: the model handed over: The log volume is 90 percent full because of a 30 MB memprofile-7.bin file in shop-blue, not rotated logs. compress_logs has no rotated files to compress and the log level is already info, so no allowed fix frees space; a person needs to decide what to do with that file. Separately, shop-green is returning 500s on checkout from a currency KeyError, which needs a code fix by **

What I need from you: your turn. the model handed over: The log volume is 90 percent full because of a 30 MB memprofile-7.bin file in shop-blue, not rotated logs. compress_logs has no rotated files to compress and the log level is already info, so no allowed fix frees space; a person needs to decide what to do with that file. Separately, shop-green is returning 500s on checkout from a currency KeyError, which needs a code fix by 

Cause: unknown on unknown

## Times

- opened: 2026-11-28 05:12:54 UTC
- alert began: 2026-11-28 05:12:49 UTC
- closed: 2026-11-28 05:13:23 UTC

## Findings

- [ONE SOURCE] customers are fine: success ratio 1.000, checkout p95 0.05 s (client metrics)
- [CONFIRMED] The shop log volume is about 90 percent full, so the ShopLogVolumeFull alert is real. (E16, E6)
- [ONE SOURCE] Almost all of the used space is one 30 MB file, memprofile-7.bin in shop-blue, which is not a rotated log and is outside what compress_logs can touch. (E6)
- [ONE SOURCE] There are no rotated log files in either color folder, so compress_logs has nothing to compress and cannot free space. (E6)
- [ONE SOURCE] Customers are currently fine: client success ratio is 1 and client checkout p95 is well under 1 s. (E17, E18)
- [ONE SOURCE] Separate from this alert: shop-green (not the active color) is returning HTTP 500 on /checkout with a KeyError on 'currency' in pricing; this is not a log-volume fault and no fix on the list addresses it. (E22)

## Ruled out

- set log_level to info: ruled out, log_level is info (platform)
- compress the rotated logs of shop-blue: ruled out, 0 rotated files in the blue folder (disk)
- Verbose logging is not the cause: the log level is already at its default, so set_flag log_level=info has nothing to change.: ruled out, ""log_level": "info"" (E3)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0023 for 1 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 05:12:54 UTC incident_opened: ShopLogVolumeFull
- 2026-11-28 05:13:08 UTC proposal: HANDOVER (differs from the rules table)
- 2026-11-28 05:13:08 UTC decision: HANDOVER - the model: The log volume is 90 percent full because of a 30 MB memprofile-7.bin file in shop-blue, not rotated logs. compress_logs has no rotated files to compress and the log level is already info, so no allowed fix frees space; a person needs to decide what to do with that file. Separately, shop-green is returning 500s on checkout from a currency KeyError, which needs a code fix by a person.
- 2026-11-28 05:13:23 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-28 05:13:23 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
