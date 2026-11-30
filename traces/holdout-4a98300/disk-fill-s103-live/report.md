# Incident inc-20261130-093404-40f7: RESOLVED

**ShopLogVolumeFull on shop: fixed (switch shop to flag_log_level_info, compress the rotated logs of shop-blue); every recovery line held**

What I need from you: nothing, this is for your information.

Cause: disk_fill on shop

## Times

- opened: 2026-11-30 09:34:04 UTC
- alert began: 2026-11-30 09:33:59 UTC
- first fix done: 2026-11-30 09:34:18 UTC
- recovered (hold passed): 2026-11-30 09:35:08 UTC
- alert to recovered: 69 s
- closed: 2026-11-30 09:35:08 UTC

## Findings

- [ONE SOURCE] switch shop to flag_log_level_info: the setup file lists flag_log_level_info for ShopLogVolumeFull on shop; shop is a declared target of flag_log_level_info; the action runner carries it out; shop.flag_log_level_info is 0; not yet in that state (shop.flag_log_level_info is 0)
- [ONE SOURCE] compress the rotated logs of shop-blue: the setup file lists compress_logs for ShopLogVolumeFull on shop-blue; /var/log/shop/blue is a folder the ops API can write; the folder's disk use is over 85% (disk./var/log/shop/blue.used_ratio is 0.917236); 30 rotated file(s) to compress in shop-blue's folder
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (shop.log_volume_ratio 0.0283203125, client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] The shop log volume is over 85 % full (about 88 % used), which is what fired ShopLogVolumeFull. (E5, E22)
- [ONE SOURCE] Customers are not hurt: checkout success is 1 and checkout p95 is well under 1 s. (E4)
- [INFERRED] The verbose logging level is the cause of the log growth; the shop log level is not at its default (info) yet, so the first runbook fix applies. (E5, E25)
- [INFERRED] The log volume is still about 92 % full after the log level was set back to info, and shop-blue holds 10 rotated log files that compress_logs can compress. (E27, E22)

## Ruled out

- A bad deploy (switch_back) is not the cause of the customer-facing problem: shop's 5xx ratio is 0, and the 500s appear only on shop-green, which serves no customer traffic.: ruled out, "shop.error_ratio_5xx 0" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0045 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 09:34:04 UTC incident_opened: ShopLogVolumeFull
- 2026-11-30 09:34:15 UTC proposal: switch shop to flag_log_level_info (agrees with the rules table)
- 2026-11-30 09:34:18 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 09:34:18 UTC decision: ACT - flag_log_level_info: proposed by the model, every precondition met (shop.flag_log_level_info == 0)
- 2026-11-30 09:34:18 UTC op_result: switch shop to flag_log_level_info -> done
- 2026-11-30 09:34:31 UTC proposal: compress the rotated logs of shop-blue (agrees with the rules table)
- 2026-11-30 09:34:35 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 09:34:35 UTC decision: ACT - compress_logs:shop-blue: proposed by the model, every precondition met (its runbook lists it)
- 2026-11-30 09:34:36 UTC op_result: compress the rotated logs of shop-blue -> done
- 2026-11-30 09:34:44 UTC resolved_alert
- 2026-11-30 09:34:47 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 09:34:47 UTC decision: NO_ACTION - the model: The log volume is back down to about 3 % full after the log level was set to info and shop-blue's rotated logs were compressed. Checkout success is still 1 and p95 is under 1 s, so no further fix is needed.
- 2026-11-30 09:35:08 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 09:35:08 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
