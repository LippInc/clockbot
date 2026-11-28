# Incident inc-20261127-225718-fe56: RESOLVED

**ShopLogVolumeFull: fixed (set log_level to info, compress the rotated logs of shop-blue); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: disk_fill on shop

## Times

- opened: 2026-11-27 22:57:18 UTC
- alert began: 2026-11-27 22:57:14 UTC
- first fix done: 2026-11-27 22:57:31 UTC
- recovered (hold passed): 2026-11-27 22:58:19 UTC
- alert to recovered: 65 s
- closed: 2026-11-27 22:58:19 UTC

## Findings

- [ONE SOURCE] set log_level to info: listed in the runbook of ShopLogVolumeFull; log_level is debug
- [ONE SOURCE] compress the rotated logs of shop-blue: listed in the runbook of ShopLogVolumeFull; log volume 90% full; 30 rotated files in the blue folder
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (log_volume_ratio 0.0167236328125, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The log volume is above 85 % full, and the log level was raised to debug by a flag change, which is the likely driver of the growth. (E16, E3, E5)
- [ONE SOURCE] Rotated log files exist in the shop-blue folder (29), so compressing them is an available cleanup once the log level is back at info. (E6)
- [ONE SOURCE] Customers are fine: client success ratio is 1 and client checkout p95 is under 1 s, so this is a log-volume problem, not a customer outage. (E17, E18)
- [ONE SOURCE] The shop-green KeyError 500s on checkout are in the inactive color and do not reach customers; they are not the cause of this alert and no fix on the list addresses them. (E22, E10)
- [UNVERIFIED] The alert annotation text saying the volume is more than 85 % full is untrusted and only restates the alert; it is not used as evidence on its own. (E2)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0036 for 6 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 22:57:18 UTC incident_opened: ShopLogVolumeFull
- 2026-11-27 22:57:28 UTC proposal: set log_level to info (agrees with the rules table)
- 2026-11-27 22:57:31 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 22:57:31 UTC decision: ACT - set_flag:log_level=info: proposed by the model, every precondition met (the log level is not the default)
- 2026-11-27 22:57:31 UTC op_result: set log_level to info -> done
- 2026-11-27 22:57:42 UTC proposal: compress the rotated logs of shop-blue (agrees with the rules table)
- 2026-11-27 22:57:47 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 22:57:47 UTC decision: ACT - compress_logs:shop-blue: proposed by the model, every precondition met (the log volume is more than 85 % full and rotated files exist)
- 2026-11-27 22:57:47 UTC op_result: compress the rotated logs of shop-blue -> done
- 2026-11-27 22:57:58 UTC resolved_alert
- 2026-11-27 22:57:58 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 22:57:59 UTC decision: NO_ACTION - the model: The log volume is back to 0.01428 of capacity, well under 85 %, and the log level is info. Customers were unaffected throughout (client success ratio 1). The shop-green KeyError 500s on the inactive color are a separate code issue for the team to look at, not something on the fix list.
- 2026-11-27 22:58:19 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 22:58:19 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
