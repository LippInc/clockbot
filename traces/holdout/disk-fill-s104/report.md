# Incident inc-20261127-235422-38ed: RESOLVED

**ShopLogVolumeFull: fixed (set log_level to info, compress the rotated logs of shop-blue); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: disk_fill on shop

## Times

- opened: 2026-11-27 23:54:22 UTC
- alert began: 2026-11-27 23:54:19 UTC
- first fix done: 2026-11-27 23:54:36 UTC
- recovered (hold passed): 2026-11-27 23:55:22 UTC
- alert to recovered: 63 s
- closed: 2026-11-27 23:55:22 UTC

## Findings

- [ONE SOURCE] set log_level to info: listed in the runbook of ShopLogVolumeFull; log_level is debug
- [ONE SOURCE] compress the rotated logs of shop-blue: listed in the runbook of ShopLogVolumeFull; log volume 92% full; 30 rotated files in the blue folder
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (log_volume_ratio 0.0269775390625, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The log volume is over 85 % full (0.8772 used on the disk source, and the log_volume_ratio metric agrees). (E16, E6)
- [CONFIRMED] The log level was set to debug by a flag change, which is the likely cause of the fast-growing log volume; it is not the default. (E3, E5)
- [ONE SOURCE] Customers are fine: client success ratio is 1 and client checkout p95 is under 1 s, so this is a log-capacity problem, not an outage. (E17, E18)
- [ONE SOURCE] The idle green color is logging 500 errors from a checkout KeyError; this is not customer-facing now because green takes almost no traffic, but it needs a human look. (E22, E10)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0035 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:54:22 UTC incident_opened: ShopLogVolumeFull
- 2026-11-27 23:54:33 UTC proposal: set log_level to info (agrees with the rules table)
- 2026-11-27 23:54:36 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:54:36 UTC decision: ACT - set_flag:log_level=info: proposed by the model, every precondition met (the log level is not the default)
- 2026-11-27 23:54:36 UTC op_result: set log_level to info -> done
- 2026-11-27 23:54:47 UTC proposal: compress the rotated logs of shop-blue (agrees with the rules table)
- 2026-11-27 23:54:50 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:54:50 UTC decision: ACT - compress_logs:shop-blue: proposed by the model, every precondition met (the log volume is more than 85 % full and rotated files exist)
- 2026-11-27 23:54:50 UTC op_result: compress the rotated logs of shop-blue -> done
- 2026-11-27 23:55:01 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:55:01 UTC decision: NO_ACTION - the model: The log volume is back to 2.4 % used with the log level at info, and customers are fine (success ratio 1). A person should still look at the checkout KeyError 500s on the idle shop-green color, since no fix on the list addresses them.
- 2026-11-27 23:55:03 UTC resolved_alert
- 2026-11-27 23:55:22 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 23:55:22 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
