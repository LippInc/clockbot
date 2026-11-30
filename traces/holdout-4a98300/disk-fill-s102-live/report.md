# Incident inc-20261130-091234-cd42: RESOLVED

**ShopLogVolumeFull on shop: fixed (switch shop to flag_log_level_info, compress the rotated logs of shop-blue); every recovery line held**

What I need from you: nothing, this is for your information.

Cause: disk_fill on shop

## Times

- opened: 2026-11-30 09:12:34 UTC
- alert began: 2026-11-30 09:12:29 UTC
- first fix done: 2026-11-30 09:12:52 UTC
- recovered (hold passed): 2026-11-30 09:13:46 UTC
- alert to recovered: 78 s
- closed: 2026-11-30 09:13:47 UTC

## Findings

- [ONE SOURCE] switch shop to flag_log_level_info: the setup file lists flag_log_level_info for ShopLogVolumeFull on shop; shop is a declared target of flag_log_level_info; the action runner carries it out; shop.flag_log_level_info is 0; not yet in that state (shop.flag_log_level_info is 0)
- [ONE SOURCE] compress the rotated logs of shop-blue: the setup file lists compress_logs for ShopLogVolumeFull on shop-blue; /var/log/shop/blue is a folder the ops API can write; the folder's disk use is over 85% (disk./var/log/shop/blue.used_ratio is 0.901733); 30 rotated file(s) to compress in shop-blue's folder
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (shop.log_volume_ratio 0.012939453125, client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] The shop log volume is over 85 percent full, which is what fired ShopLogVolumeFull. (E5, E22)
- [ONE SOURCE] The log volume is filling because the shop's log level is not at its default; the flag_log_level_info switch is off (0) so the fix to set it back is available and is the first step in the runbook. (E5, E25)
- [ONE SOURCE] Customers are fine: success ratio and checkout latency are within the impact lines, so this is not a customer-impact incident. (E4)
- [INFERRED] After the log level was set back, the log volume is still over 85 percent full, and shop-blue has rotated log files that compress_logs can compress. (E27, E22)

## Ruled out

- A bad deploy on shop is not the cause: shop's 5xx ratio is zero, so switch_back is not indicated. The KeyError 500s are on shop-green, which serves no customer traffic.: ruled out, "shop.error_ratio_5xx 0" (E5)
- Payments is healthy, so the degraded-mode flag is not needed.: ruled out, "payments.probe_1s 1" (E14)
- Memory is not the problem on the serving container, so no restart is indicated.: ruled out, "shop-blue.memory_high 0" (E7)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0048 for 7 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 09:12:34 UTC incident_opened: ShopLogVolumeFull
- 2026-11-30 09:12:49 UTC proposal: switch shop to flag_log_level_info (agrees with the rules table)
- 2026-11-30 09:12:52 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 09:12:52 UTC decision: ACT - flag_log_level_info: proposed by the model, every precondition met (shop.flag_log_level_info == 0)
- 2026-11-30 09:12:52 UTC op_result: switch shop to flag_log_level_info -> done
- 2026-11-30 09:13:09 UTC proposal: compress the rotated logs of shop-blue (agrees with the rules table)
- 2026-11-30 09:13:13 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 09:13:13 UTC decision: ACT - compress_logs:shop-blue: proposed by the model, every precondition met (its runbook lists it)
- 2026-11-30 09:13:13 UTC op_result: compress the rotated logs of shop-blue -> done
- 2026-11-30 09:13:24 UTC resolved_alert
- 2026-11-30 09:13:25 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 09:13:25 UTC decision: NO_ACTION - the model: The log level is back at default and the rotated logs on shop-blue are compressed. The log volume is now about 1 percent full, and client success and checkout latency are within their impact lines. No further fix's condition holds.
- 2026-11-30 09:13:46 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 09:13:47 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
