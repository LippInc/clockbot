# Incident inc-20261128-052159-1cea: HANDOVER

**ShopLogVolumeFull: still down, handed over: the model handed over: The log volume is about 90% full because of a 29 MB memprofile-7.bin in shop-blue, which is not a rotated log. None of the allowed fixes can remove it: compress_logs finds no rotated files, and the log level is already info. A person needs to decide whether that profile file can be removed.**

What I need from you: your turn. the model handed over: The log volume is about 90% full because of a 29 MB memprofile-7.bin in shop-blue, which is not a rotated log. None of the allowed fixes can remove it: compress_logs finds no rotated files, and the log level is already info. A person needs to decide whether that profile file can be removed.

Cause: unknown on unknown

## Times

- opened: 2026-11-28 05:21:59 UTC
- alert began: 2026-11-28 05:21:54 UTC
- closed: 2026-11-28 05:22:28 UTC

## Findings

- [ONE SOURCE] customers are fine: success ratio 1.000, checkout p95 0.05 s (client metrics)
- [CONFIRMED] The log volume is about 90% full because a 29 MB memory profile file, memprofile-7.bin, sits in shop-blue's folder. (E6, E16)
- [ONE SOURCE] Customers look fine right now: client success is 1 and client checkout p95 is 0.0475 s, though blue shows a 5xx ratio of 0.04 that the client numbers do not reflect. (E17, E18, E8)

## Ruled out

- set log_level to info: ruled out, log_level is info (platform)
- compress the rotated logs of shop-blue: ruled out, 0 rotated files in the blue folder (disk)
- compress_logs cannot help: there are no rotated log files in either color folder, so there is nothing for it to compress.: ruled out, "rotated files (app.log.<n>, what compress_logs can compress) {"shop-blue": 0, "shop-green": 0}" (E6)
- Verbose logging is not the cause: the log level is already at its default, so set_flag log_level=info has nothing to change.: ruled out, ""log_level": "info"" (E3)
- A recent bad deploy is not the trigger: no deploy happened in the last 30 minutes, so switch_back has no deploy to undo. Separately, shop-green (not active) logs KeyError 500s on /checkout from before the alert, which is unexplained and not verified by a deploy.: ruled out, "deploy ledger, last 30 min: no entries" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0026 for 2 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 05:21:59 UTC incident_opened: ShopLogVolumeFull
- 2026-11-28 05:22:13 UTC proposal: HANDOVER (differs from the rules table)
- 2026-11-28 05:22:13 UTC decision: HANDOVER - the model: The log volume is about 90% full because of a 29 MB memprofile-7.bin in shop-blue, which is not a rotated log. None of the allowed fixes can remove it: compress_logs finds no rotated files, and the log level is already info. A person needs to decide whether that profile file can be removed.
- 2026-11-28 05:22:28 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-28 05:22:28 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
