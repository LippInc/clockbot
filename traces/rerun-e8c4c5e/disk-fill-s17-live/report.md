# Incident inc-20261128-072354-5c3f: RESOLVED

**ShopLogVolumeFull: fixed (set log_level to info, compress the rotated logs of shop-blue); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: disk_fill on shop

## Times

- opened: 2026-11-28 07:23:54 UTC
- alert began: 2026-11-28 07:23:49 UTC
- first fix done: 2026-11-28 07:24:08 UTC
- recovered (hold passed): 2026-11-28 07:24:55 UTC
- alert to recovered: 66 s
- closed: 2026-11-28 07:24:55 UTC

## Findings

- [ONE SOURCE] set log_level to info: listed in the runbook of ShopLogVolumeFull; log_level is debug
- [ONE SOURCE] compress the rotated logs of shop-blue: listed in the runbook of ShopLogVolumeFull; log volume 90% full; 30 rotated files in the blue folder
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (log_volume_ratio 0.0137939453125, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The log volume is about 87 percent full because the log level was set to debug, and the shop log volume is what triggered the alert. (E3, E5, E16, E6)
- [CONFIRMED] The log level is not the default, so the set_flag log_level=info fix applies. (E3, E5, E24)
- [ONE SOURCE] Rotated log files exist on shop-blue (29 files, about 24 MB), so compress_logs for shop-blue is available once the log level is back to info. (E6)
- [ONE SOURCE] Customers are not affected right now: client success ratio is 1 and client checkout p95 is 0.0475 s. The 500 KeyError lines are on shop-green, the idle color, which takes no customer traffic. (E17, E18, E22)
- [INFERRED] The log level is now info, but the log volume is still about 90 percent full with 30 rotated files on shop-blue, so compress_logs for shop-blue is the next fix. (E26, E25)

## Ruled out

- A bad deploy on the active color is ruled out as the cause of the log growth: the only recent change is a flag change, not a deploy, and active-color 5xx is zero.: ruled out, "#1 flag by dev:sam log_level->debug" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0044 for 7 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 07:23:54 UTC incident_opened: ShopLogVolumeFull
- 2026-11-28 07:24:05 UTC proposal: set log_level to info (agrees with the rules table)
- 2026-11-28 07:24:08 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 07:24:08 UTC decision: ACT - set_flag:log_level=info: proposed by the model, every precondition met (the log level is not the default)
- 2026-11-28 07:24:08 UTC op_result: set log_level to info -> done
- 2026-11-28 07:24:20 UTC proposal: compress the rotated logs of shop-blue (agrees with the rules table)
- 2026-11-28 07:24:24 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 07:24:24 UTC decision: ACT - compress_logs:shop-blue: proposed by the model, every precondition met (the log volume is more than 85 % full and rotated files exist)
- 2026-11-28 07:24:24 UTC op_result: compress the rotated logs of shop-blue -> done
- 2026-11-28 07:24:34 UTC resolved_alert
- 2026-11-28 07:24:35 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 07:24:35 UTC decision: NO_ACTION - the model: The log level is back to info and the shop-blue rotated logs are compressed; the log volume is now about 1 percent full. No further fix's condition holds, and customers were unaffected throughout.
- 2026-11-28 07:24:55 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 07:24:55 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
