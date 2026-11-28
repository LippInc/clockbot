# Incident inc-20261128-062014-0892: RESOLVED

**ShopMemoryHigh: fixed (restart shop-blue); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: memory_leak on shop

## Times

- opened: 2026-11-28 06:20:14 UTC
- alert began: 2026-11-28 06:20:09 UTC
- first fix done: 2026-11-28 06:20:33 UTC
- recovered (hold passed): 2026-11-28 06:21:22 UTC
- alert to recovered: 74 s
- closed: 2026-11-28 06:21:22 UTC

## Findings

- [ONE SOURCE] restart shop-blue: listed in the runbook of ShopMemoryHigh; shop-blue memory at 83% of its limit
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (active_memory_ratio 0.2450103759765625, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] shop-blue memory is above 80 % of its limit and still growing, which is a memory leak in the blue container. (E12, E13, E1)
- [ONE SOURCE] The shop-green 500 errors (KeyError 'currency' in checkout) are real but green is not serving customers, so they are not the cause of this alert; no fix on the list addresses them and they are not blocking this fix. (E22, E10, E8)
- [ONE SOURCE] After the blue restart, shop-blue memory fell back to about 21 % of its limit, so the memory condition is cleared and no further fix is needed. (E27)

## Ruled out

- set recommendations to off: ruled out, no restart of shop-blue in the last hour (ops job log)
- A recent bad deploy is the cause: no deploy entries in the last 30 minutes.: ruled out, "no entries" (E5)
- The log volume is not the problem: it is about 1 % full, so compress_logs and set_flag:log_level=info do not apply.: ruled out, "log_volume_ratio: blue=0.01233" (E16)
- Customers are fine and payments is not failing: success ratio is 1, checkout p95 is under 1 s, payments is up with zero errors, so degraded_mode does not apply.: ruled out, "all=1" (E17)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0034 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 06:20:14 UTC incident_opened: ShopMemoryHigh
- 2026-11-28 06:20:29 UTC proposal: restart shop-blue (agrees with the rules table)
- 2026-11-28 06:20:31 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:20:31 UTC decision: ACT - restart_service:shop-blue: proposed by the model, every precondition met (memory over 80 % of the limit, or over 60 % and growing)
- 2026-11-28 06:20:33 UTC op_result: restart shop-blue -> done
- 2026-11-28 06:20:44 UTC resolved_alert
- 2026-11-28 06:20:48 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 06:20:48 UTC decision: NO_ACTION - the model: After the blue restart, memory is at about 21 % of its limit. The client success ratio dipped to 0.94, which is the 30-second window still counting pre-restart requests; code will verify recovery on customer impact.
- 2026-11-28 06:21:22 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 06:21:22 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
