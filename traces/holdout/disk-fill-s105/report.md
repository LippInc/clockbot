# Incident inc-20261128-001322-c257: RESOLVED

**ShopLogVolumeFull: fixed (set log_level to info, compress the rotated logs of shop-blue); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: disk_fill on shop

## Times

- opened: 2026-11-28 00:13:22 UTC
- alert began: 2026-11-28 00:13:19 UTC
- first fix done: 2026-11-28 00:13:37 UTC
- recovered (hold passed): 2026-11-28 00:14:22 UTC
- alert to recovered: 63 s
- closed: 2026-11-28 00:14:22 UTC

## Findings

- [ONE SOURCE] set log_level to info: listed in the runbook of ShopLogVolumeFull; log_level is debug
- [ONE SOURCE] compress the rotated logs of shop-blue: listed in the runbook of ShopLogVolumeFull; log volume 91% full; 30 rotated files in the blue folder
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (log_volume_ratio 0.0257568359375, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The log level is set to debug, not the default info, which is the flag change made in the deploy ledger. (E3, E5)
- [ONE SOURCE] The shop log volume is over 85 percent full and shop-blue has 29 rotated files to compress. (E16, E6)
- [ONE SOURCE] Customers are fine: client success ratio is 1 and client checkout p95 is under 1 second, so the alert is about logs, not customer impact. (E17, E18)

## Ruled out

- The green checkout KeyError 500s are not the cause of this alert: green serves almost no traffic and blue, the active color, shows no errors. No fix on the list addresses them.: ruled out, ""500": 148" (E22)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0036 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 00:13:22 UTC incident_opened: ShopLogVolumeFull
- 2026-11-28 00:13:34 UTC proposal: set log_level to info (agrees with the rules table)
- 2026-11-28 00:13:37 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 00:13:37 UTC decision: ACT - set_flag:log_level=info: proposed by the model, every precondition met (the log level is not the default)
- 2026-11-28 00:13:37 UTC op_result: set log_level to info -> done
- 2026-11-28 00:13:48 UTC proposal: compress the rotated logs of shop-blue (agrees with the rules table)
- 2026-11-28 00:13:51 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 00:13:51 UTC decision: ACT - compress_logs:shop-blue: proposed by the model, every precondition met (the log volume is more than 85 % full and rotated files exist)
- 2026-11-28 00:13:51 UTC op_result: compress the rotated logs of shop-blue -> done
- 2026-11-28 00:14:01 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 00:14:01 UTC decision: NO_ACTION - the model: The log level is back to info and the shop-blue rotated logs are compressed, so the log volume is at 0.023 of capacity, well under 85 percent. Customers were fine throughout and no further fix's condition holds.
- 2026-11-28 00:14:02 UTC resolved_alert
- 2026-11-28 00:14:22 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 00:14:22 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
