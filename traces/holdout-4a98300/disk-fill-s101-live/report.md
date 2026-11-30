# Incident inc-20261130-083459-80e4: RESOLVED

**ShopLogVolumeFull on shop: fixed (switch shop to flag_log_level_info, compress the rotated logs of shop-blue); every recovery line held**

What I need from you: nothing, this is for your information.

Cause: disk_fill on shop

## Times

- opened: 2026-11-30 08:34:59 UTC
- alert began: 2026-11-30 08:34:54 UTC
- first fix done: 2026-11-30 08:35:14 UTC
- recovered (hold passed): 2026-11-30 08:36:11 UTC
- alert to recovered: 77 s
- closed: 2026-11-30 08:36:11 UTC

## Findings

- [ONE SOURCE] switch shop to flag_log_level_info: the setup file lists flag_log_level_info for ShopLogVolumeFull on shop; shop is a declared target of flag_log_level_info; the action runner carries it out; shop.flag_log_level_info is 0; not yet in that state (shop.flag_log_level_info is 0)
- [ONE SOURCE] compress the rotated logs of shop-blue: the setup file lists compress_logs for ShopLogVolumeFull on shop-blue; /var/log/shop/blue is a folder the ops API can write; the folder's disk use is over 85% (disk./var/log/shop/blue.used_ratio is 0.917847); 30 rotated file(s) to compress in shop-blue's folder
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (shop.log_volume_ratio 0.0299072265625, client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] The shop log volume is about 88% full and filling, and the shop's log level is not at its default, so the logs are filling the volume. (E5, E22)
- [ONE SOURCE] The shop-blue log folder is still over 85% full after the log level was set back, and it holds rotated files that can be compressed, so compressing shop-blue's rotated logs is the next step. (E41, E28)

## Ruled out

- Customers are not affected: success ratio is 1, checkout p95 is under 1 s, and the 5xx error ratio is 0, so switch_back is not indicated.: ruled out, "client.success_ratio 1" (E4)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0051 for 9 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 08:34:59 UTC incident_opened: ShopLogVolumeFull
- 2026-11-30 08:35:09 UTC proposal: switch shop to flag_log_level_info (agrees with the rules table)
- 2026-11-30 08:35:14 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 08:35:14 UTC decision: ACT - flag_log_level_info: proposed by the model, every precondition met (shop.flag_log_level_info == 0)
- 2026-11-30 08:35:14 UTC op_result: switch shop to flag_log_level_info -> done
- 2026-11-30 08:35:30 UTC proposal: compress the rotated logs of shop-blue (agrees with the rules table)
- 2026-11-30 08:35:33 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 08:35:33 UTC decision: ACT - compress_logs:shop-blue: proposed by the model, every precondition met (its runbook lists it)
- 2026-11-30 08:35:34 UTC op_result: compress the rotated logs of shop-blue -> done
- 2026-11-30 08:35:49 UTC resolved_alert
- 2026-11-30 08:35:50 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 08:35:50 UTC decision: NO_ACTION - the model: Customers are fine (success ratio 1, checkout p95 about 0.05 s, 5xx 0). The log level is at its default and shop-blue's rotated logs are compressed; compressing shop-green is not allowed because it has no rotated files. The log volume is still about 92% full, so someone should watch it.
- 2026-11-30 08:36:11 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 08:36:11 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
