# Incident inc-20261130-101538-e5ec: RESOLVED

**ShopLogVolumeFull on shop: fixed (switch shop to flag_log_level_info, compress the rotated logs of shop-blue); every recovery line held**

What I need from you: nothing, this is for your information.

Cause: disk_fill on shop

## Times

- opened: 2026-11-30 10:15:38 UTC
- alert began: 2026-11-30 10:15:34 UTC
- first fix done: 2026-11-30 10:16:01 UTC
- recovered (hold passed): 2026-11-30 10:17:01 UTC
- alert to recovered: 87 s
- closed: 2026-11-30 10:17:01 UTC

## Findings

- [ONE SOURCE] switch shop to flag_log_level_info: the setup file lists flag_log_level_info for ShopLogVolumeFull on shop; shop is a declared target of flag_log_level_info; the action runner carries it out; shop.flag_log_level_info is 0; not yet in that state (shop.flag_log_level_info is 0)
- [ONE SOURCE] compress the rotated logs of shop-blue: the setup file lists compress_logs for ShopLogVolumeFull on shop-blue; /var/log/shop/blue is a folder the ops API can write; the folder's disk use is over 85% (disk./var/log/shop/blue.used_ratio is 0.942261); 31 rotated file(s) to compress in shop-blue's folder
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (shop.log_volume_ratio 0.0263671875, client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] The shop log volume is above the 85 percent alert threshold and filling. (E5, E22)
- [ONE SOURCE] Customers are not affected right now: checkout success and checkout latency are within the impact limits. (E4)
- [INFERRED] The log growth is driven by the logging level being above default; the flag that sets the level back to info is off (0), so the fix that stops the cause is available. (E5, E25)
- [INFERRED] After the two fixes, no remaining fix's condition holds: compress_logs on shop-green is not allowed (no rotated files, folder under 85 percent), and customer checkout success and latency stay within limits. (E54, E40)

## Ruled out

- The KeyError 500s on shop-green checkout do not reach customers now, so a switch_back is not indicated: shop serves through shop-blue and its 5xx ratio is zero.: ruled out, "shop.error_ratio_5xx 0" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0059 for 8 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 10:15:38 UTC incident_opened: ShopLogVolumeFull
- 2026-11-30 10:15:57 UTC proposal: switch shop to flag_log_level_info (agrees with the rules table)
- 2026-11-30 10:16:01 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 10:16:01 UTC decision: ACT - flag_log_level_info: proposed by the model, every precondition met (shop.flag_log_level_info == 0)
- 2026-11-30 10:16:01 UTC op_result: switch shop to flag_log_level_info -> done
- 2026-11-30 10:16:14 UTC proposal: compress the rotated logs of shop-blue (agrees with the rules table)
- 2026-11-30 10:16:19 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 10:16:19 UTC decision: ACT - compress_logs:shop-blue: proposed by the model, every precondition met (its runbook lists it)
- 2026-11-30 10:16:20 UTC op_result: compress the rotated logs of shop-blue -> done
- 2026-11-30 10:16:28 UTC resolved_alert
- 2026-11-30 10:16:40 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 10:16:40 UTC decision: NO_ACTION - the model: Customers are fine (checkout success 1, p95 0.0475 s), the log level has been set back to info, and compressing shop-blue's rotated logs has run. The only remaining compress option on shop-green has nothing to compress and is not allowed. The log volume reading is still above 85 percent, so it should be watched.
- 2026-11-30 10:17:01 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 10:17:01 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
