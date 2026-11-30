# Incident inc-20261130-095443-e4f7: RESOLVED

**ShopLogVolumeFull on shop: fixed (switch shop to flag_log_level_info, compress the rotated logs of shop-blue); every recovery line held**

What I need from you: nothing, this is for your information.

Cause: disk_fill on shop

## Times

- opened: 2026-11-30 09:54:44 UTC
- alert began: 2026-11-30 09:54:39 UTC
- first fix done: 2026-11-30 09:55:05 UTC
- recovered (hold passed): 2026-11-30 09:55:59 UTC
- alert to recovered: 80 s
- closed: 2026-11-30 09:55:59 UTC

## Findings

- [ONE SOURCE] switch shop to flag_log_level_info: the setup file lists flag_log_level_info for ShopLogVolumeFull on shop; shop is a declared target of flag_log_level_info; the action runner carries it out; shop.flag_log_level_info is 0; not yet in that state (shop.flag_log_level_info is 0)
- [ONE SOURCE] compress the rotated logs of shop-blue: the setup file lists compress_logs for ShopLogVolumeFull on shop-blue; /var/log/shop/blue is a folder the ops API can write; the folder's disk use is over 85% (disk./var/log/shop/blue.used_ratio is 0.94458); 31 rotated file(s) to compress in shop-blue's folder
- [CONFIRMED] recovery check: recovered, every recovery line held for 22 s (shop.log_volume_ratio 0.026123046875, client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] The shop log volume is about 87 to 89 percent full, above the 85 percent alert line, so ShopLogVolumeFull is a real condition. (E5, E22)
- [ONE SOURCE] The shop's logging level is not the default (info) flag-wise: the log-level switch is at its default value of 0, so it can still be switched to stop the volume growth. (E5)
- [ONE SOURCE] The 500 errors in shop-green's logs (KeyError in checkout pricing) are not customer-facing because shop-green is not the member serving traffic; they are not the reason to act now. (E10, E20)
- [CONFIRMED] The log volume is still above 85 percent after the log level was set back to info, and shop-blue holds 10 rotated log files that compressing would free, so compressing shop-blue's rotated logs is the next step. (E27, E22)
- [ONE SOURCE] The log volume is back well under the 85 percent line, the log level is at info, and customers are unaffected, so nothing more needs fixing. (E41, E40)

## Ruled out

- A bad release or 5xx errors on the served shop path are ruled out as the cause: the served error ratio is zero and customers are unaffected.: ruled out, "shop.error_ratio_5xx 0" (E5)
- Payments failure is ruled out as the driver of this alert: the payments probe is up and the shop's customer checkout latency is fine.: ruled out, "payments.probe_1s 1" (E14)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0052 for 8 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 09:54:44 UTC incident_opened: ShopLogVolumeFull
- 2026-11-30 09:55:00 UTC proposal: switch shop to flag_log_level_info (agrees with the rules table)
- 2026-11-30 09:55:04 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 09:55:04 UTC decision: ACT - flag_log_level_info: proposed by the model, every precondition met (shop.flag_log_level_info == 0)
- 2026-11-30 09:55:05 UTC op_result: switch shop to flag_log_level_info -> done
- 2026-11-30 09:55:20 UTC proposal: compress the rotated logs of shop-blue (agrees with the rules table)
- 2026-11-30 09:55:23 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 09:55:23 UTC decision: ACT - compress_logs:shop-blue: proposed by the model, every precondition met (its runbook lists it)
- 2026-11-30 09:55:24 UTC op_result: compress the rotated logs of shop-blue -> done
- 2026-11-30 09:55:33 UTC resolved_alert
- 2026-11-30 09:55:37 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 09:55:37 UTC decision: NO_ACTION - the model: The log volume has dropped to about 2 percent after setting the log level to info and compressing shop-blue's rotated logs, and customers are unaffected (success ratio 1, checkout p95 about 0.05 s). No further fix's condition holds.
- 2026-11-30 09:55:59 UTC verify_result: RECOVERED - every recovery line held for 22 s
- 2026-11-30 09:55:59 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
