# Incident inc-20261130-124344-aaea: RESOLVED

**ShopLogVolumeFull on shop: fixed (switch shop to flag_log_level_info, compress the rotated logs of shop-blue); every recovery line held**

What I need from you: nothing, this is for your information.

Cause: disk_fill on shop

## Times

- opened: 2026-11-30 12:43:44 UTC
- alert began: 2026-11-30 12:43:39 UTC
- first fix done: 2026-11-30 12:43:58 UTC
- recovered (hold passed): 2026-11-30 12:45:05 UTC
- alert to recovered: 87 s
- closed: 2026-11-30 12:45:06 UTC

## Findings

- [ONE SOURCE] switch shop to flag_log_level_info: the setup file lists flag_log_level_info for ShopLogVolumeFull on shop; shop is a declared target of flag_log_level_info; the action runner carries it out; shop.flag_log_level_info is 0; not yet in that state (shop.flag_log_level_info is 0)
- [ONE SOURCE] compress the rotated logs of shop-blue: the setup file lists compress_logs for ShopLogVolumeFull on shop-blue; /var/log/shop/blue is a folder the ops API can write; the folder's disk use is over 85% (disk./var/log/shop/blue.used_ratio is 0.915527); 30 rotated file(s) to compress in shop-blue's folder
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (shop.log_volume_ratio 0.028076171875, client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] The shop log volume is nearly full (about 87 percent), which is what the ShopLogVolumeFull alert reports. (E5, E22)
- [ONE SOURCE] Customers are fine: success ratio is 1 and checkout p95 is under 1 second, so no customer impact is visible. (E4)
- [ONE SOURCE] The log-level switch is still at its default (info flag off), so the verbose logging that fills the volume is the cause and the first runbook fix applies. (E5, E25)
- [ONE SOURCE] The shop-green KeyError 'currency' 500s are a real code fault, but shop-green is not serving customers, so they are not the cause of this alert and no fix on the list addresses them. (E20, E10)
- [INFERRED] The shop-blue log folder is over 85 percent used and has rotated files that can be compressed, so compressing shop-blue logs is the next runbook fix after the log-level switch. (E40, E22)
- [INFERRED] No further fix on the list applies: the log-level flag is already on, shop-blue's rotated logs are already compressed, and shop-green has no rotated files to compress and its folder is far below 85 percent. (E55, E42)

## Ruled out

- A bad deploy (switch_back) is ruled out as the trigger for this alert: shop 5xx errors on the serving color are zero.: ruled out, "shop.error_ratio_5xx 0" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0055 for 10 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 12:43:44 UTC incident_opened: ShopLogVolumeFull
- 2026-11-30 12:43:56 UTC proposal: switch shop to flag_log_level_info (agrees with the rules table)
- 2026-11-30 12:43:58 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 12:43:58 UTC decision: ACT - flag_log_level_info: proposed by the model, every precondition met (shop.flag_log_level_info == 0)
- 2026-11-30 12:43:58 UTC op_result: switch shop to flag_log_level_info -> done
- 2026-11-30 12:44:22 UTC proposal: compress the rotated logs of shop-blue (agrees with the rules table)
- 2026-11-30 12:44:25 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 12:44:25 UTC decision: ACT - compress_logs:shop-blue: proposed by the model, every precondition met (its runbook lists it)
- 2026-11-30 12:44:25 UTC op_result: compress the rotated logs of shop-blue -> done
- 2026-11-30 12:44:34 UTC resolved_alert
- 2026-11-30 12:44:44 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 12:44:44 UTC decision: NO_ACTION - the model: Customers are fine (success ratio 1, checkout p95 0.0475 s). The log-level flag is already set to info and shop-blue's rotated logs are compressed; no other fix's condition holds. The log volume reading is still about 92 percent and may lag, so a person should confirm it falls.
- 2026-11-30 12:45:05 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 12:45:06 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
