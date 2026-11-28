# Incident inc-20261128-061554-cc2d: RESOLVED

**ShopLogVolumeFull: fixed (set log_level to info, compress the rotated logs of shop-blue); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: disk_fill on shop

## Times

- opened: 2026-11-28 06:15:54 UTC
- alert began: 2026-11-28 06:15:49 UTC
- first fix done: 2026-11-28 06:16:07 UTC
- recovered (hold passed): 2026-11-28 06:16:58 UTC
- alert to recovered: 69 s
- closed: 2026-11-28 06:16:58 UTC

## Findings

- [ONE SOURCE] set log_level to info: listed in the runbook of ShopLogVolumeFull; log_level is debug
- [ONE SOURCE] compress the rotated logs of shop-blue: listed in the runbook of ShopLogVolumeFull; log volume 90% full; 30 rotated files in the blue folder
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (log_volume_ratio 0.011962890625, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The log volume is nearly full (about 88 %) and the shop-blue log level was set to debug by a flag change, which is the cause of the fill. (E16, E3, E5)
- [ONE SOURCE] Rotated log files exist in shop-blue (29 files, about 24 MB), so compressing them is possible once the log level is back to info. (E6)
- [UNVERIFIED] Shop-green logs show KeyError 'currency' 500s on /checkout, but green gets almost no traffic and customers are served by blue, so this is a separate issue to flag, not the cause of the log alert. (E23, E10)
- [INFERRED] The log volume is back to under 1 % used after the log level was set to info and the rotated shop-blue logs were compressed; the alert's cause is cleared. (E30, E29)

## Ruled out

- Customers are fine: client success ratio is 1 and client checkout p95 is under 1 s, so the bad-deploy and memory causes do not hold for the active blue color.: ruled out, "client_success_ratio: all=1" (E17)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0042 for 7 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 06:15:54 UTC incident_opened: ShopLogVolumeFull
- 2026-11-28 06:16:04 UTC proposal: set log_level to info (agrees with the rules table)
- 2026-11-28 06:16:07 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:16:07 UTC decision: ACT - set_flag:log_level=info: proposed by the model, every precondition met (the log level is not the default)
- 2026-11-28 06:16:07 UTC op_result: set log_level to info -> done
- 2026-11-28 06:16:19 UTC proposal: compress the rotated logs of shop-blue (agrees with the rules table)
- 2026-11-28 06:16:24 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:16:24 UTC decision: ACT - compress_logs:shop-blue: proposed by the model, every precondition met (the log volume is more than 85 % full and rotated files exist)
- 2026-11-28 06:16:24 UTC op_result: compress the rotated logs of shop-blue -> done
- 2026-11-28 06:16:37 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 06:16:37 UTC decision: NO_ACTION - the model: The log volume is back under 1 % full, and customers are fine (client success 1, checkout p95 about 0.05 s). Shop-green still logs KeyError 'currency' 500s on /checkout, but it is idle and no deploy happened, so a person should look at that bug separately.
- 2026-11-28 06:16:44 UTC resolved_alert
- 2026-11-28 06:16:58 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 06:16:58 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
