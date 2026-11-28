# Incident inc-20261127-233538-ad42: RESOLVED

**ShopLogVolumeFull: fixed (set log_level to info, compress the rotated logs of shop-blue); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: disk_fill on shop

## Times

- opened: 2026-11-27 23:35:38 UTC
- alert began: 2026-11-27 23:35:34 UTC
- first fix done: 2026-11-27 23:35:50 UTC
- recovered (hold passed): 2026-11-27 23:36:36 UTC
- alert to recovered: 62 s
- closed: 2026-11-27 23:36:36 UTC

## Findings

- [ONE SOURCE] set log_level to info: listed in the runbook of ShopLogVolumeFull; log_level is debug
- [ONE SOURCE] compress the rotated logs of shop-blue: listed in the runbook of ShopLogVolumeFull; log volume 91% full; 30 rotated files in the blue folder
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (log_volume_ratio 0.0240478515625, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The log volume is above 85 % full, and the log level was switched to debug shortly before the alert, which is the likely cause of the fast fill. (E6, E16, E3, E5)
- [ONE SOURCE] Rotated log files exist in shop-blue's folder (29), so compressing them is possible to free space once the log level is back to info. (E6)
- [ONE SOURCE] shop-green is throwing 500 errors on /checkout from a KeyError in pricing, but green is not the active color and carries no customer traffic; this is a separate issue that no log-volume fix addresses. (E22, E3)

## Ruled out

- Customers are fine: client success ratio is 1 and client checkout p95 is under 1 s, so no customer-facing outage is in progress.: ruled out, "client_success_ratio: all=1" (E17)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0033 for 6 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:35:38 UTC incident_opened: ShopLogVolumeFull
- 2026-11-27 23:35:47 UTC proposal: set log_level to info (agrees with the rules table)
- 2026-11-27 23:35:50 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:35:50 UTC decision: ACT - set_flag:log_level=info: proposed by the model, every precondition met (the log level is not the default)
- 2026-11-27 23:35:50 UTC op_result: set log_level to info -> done
- 2026-11-27 23:36:01 UTC proposal: compress the rotated logs of shop-blue (agrees with the rules table)
- 2026-11-27 23:36:04 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:36:04 UTC decision: ACT - compress_logs:shop-blue: proposed by the model, every precondition met (the log volume is more than 85 % full and rotated files exist)
- 2026-11-27 23:36:04 UTC op_result: compress the rotated logs of shop-blue -> done
- 2026-11-27 23:36:16 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:36:16 UTC decision: NO_ACTION - the model: The log volume is down to about 2 % and the log level is back to info, so no fix's condition holds and customers are unaffected. The shop-green KeyError on /checkout (pricing.apply_discount) is still there on the standby color and needs a human to look at it.
- 2026-11-27 23:36:18 UTC resolved_alert
- 2026-11-27 23:36:36 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 23:36:36 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
