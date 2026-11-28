# Incident inc-20261127-231628-3e26: RESOLVED

**ShopLogVolumeFull: fixed (set log_level to info, compress the rotated logs of shop-blue); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: disk_fill on shop

## Times

- opened: 2026-11-27 23:16:28 UTC
- alert began: 2026-11-27 23:16:24 UTC
- first fix done: 2026-11-27 23:16:44 UTC
- recovered (hold passed): 2026-11-27 23:17:33 UTC
- alert to recovered: 70 s
- closed: 2026-11-27 23:17:33 UTC

## Findings

- [ONE SOURCE] set log_level to info: listed in the runbook of ShopLogVolumeFull; log_level is debug
- [ONE SOURCE] compress the rotated logs of shop-blue: listed in the runbook of ShopLogVolumeFull; log volume 90% full; 29 rotated files in the blue folder
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (log_volume_ratio 0.0386962890625, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The shop log volume is above 85 percent full (0.8685 of capacity), which is what the alert reports. (E6, E16)
- [CONFIRMED] The log level was switched to debug shortly before the alert, which is the likely driver of the log growth; the default is info. (E3, E5, E24)
- [ONE SOURCE] Rotated log files exist for shop-blue (29 files), so compressing them is possible once the log level stops growing the volume. (E6)
- [ONE SOURCE] Customers are fine: client success ratio is 1 and client checkout p95 is under 1 s, so the page is about log space, not an outage. (E17, E18)
- [ONE SOURCE] Green is throwing KeyError 500s on /checkout, but green is not the active color and carries about 0.2 requests per second, so this is not customer-facing now. Not a fix for this alert; it was not checked further. (E22, E10)
- [CONFIRMED] After the log level went back to info, the log volume is still above 85 percent full, so the rotated shop-blue files need compressing. (E26, E25)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0040 for 6 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:16:28 UTC incident_opened: ShopLogVolumeFull
- 2026-11-27 23:16:42 UTC proposal: set log_level to info (agrees with the rules table)
- 2026-11-27 23:16:44 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:16:44 UTC decision: ACT - set_flag:log_level=info: proposed by the model, every precondition met (the log level is not the default)
- 2026-11-27 23:16:44 UTC op_result: set log_level to info -> done
- 2026-11-27 23:16:58 UTC proposal: compress the rotated logs of shop-blue (agrees with the rules table)
- 2026-11-27 23:17:01 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:17:01 UTC decision: ACT - compress_logs:shop-blue: proposed by the model, every precondition met (the log volume is more than 85 % full and rotated files exist)
- 2026-11-27 23:17:01 UTC op_result: compress the rotated logs of shop-blue -> done
- 2026-11-27 23:17:13 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:17:13 UTC decision: NO_ACTION - the model: The log volume is back to about 3.6 percent after setting the log level to info and compressing shop-blue's rotated logs, and customers are unaffected. Green still throws KeyError 500s on /checkout, but it is not the active color and gets about 0.2 requests per second, so a person should look at it separately.
- 2026-11-27 23:17:18 UTC resolved_alert
- 2026-11-27 23:17:33 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 23:17:33 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
