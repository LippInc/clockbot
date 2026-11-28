# Incident inc-20261127-230133-7ada: RESOLVED

**ShopMemoryHigh: fixed (restart shop-blue); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: memory_leak on shop

## Times

- opened: 2026-11-27 23:01:33 UTC
- alert began: 2026-11-27 23:01:29 UTC
- first fix done: 2026-11-27 23:01:51 UTC
- recovered (hold passed): 2026-11-27 23:02:38 UTC
- alert to recovered: 70 s
- closed: 2026-11-27 23:02:39 UTC

## Findings

- [ONE SOURCE] restart shop-blue: listed in the runbook of ShopMemoryHigh; shop-blue memory at 84% of its limit
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (active_memory_ratio 0.2655792236328125, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] shop-blue (the active color) is using about 82% of its memory limit and it is still growing, which is the cause of the ShopMemoryHigh alert. (E1, E12)
- [ONE SOURCE] Blue memory is growing at about 1.4 MB per second, so it will keep climbing. (E13)
- [INFERRED] Blue has not been restarted within the last hour (no ops ran), so the restart fix is allowed and the recommendations flag is not yet the step to take. (E7, E24)
- [INFERRED] After the restart, shop-blue memory is down to about 22% of its limit and falling, so the memory problem is resolved and no further fix is needed. (E27, E28)

## Ruled out

- set recommendations to off: ruled out, no restart of shop-blue in the last hour (ops job log)
- The bad deploy cause is ruled out: no deploy in the last 30 minutes and blue has no 5xx errors. The 500 errors are on inactive shop-green, not on the customer-facing blue color.: ruled out, "no entries" (E5)
- Customers are fine: client success ratio is 1 and client checkout p95 is under 1 s, and payments is up. Payments is not the cause.: ruled out, "all=1" (E17)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0034 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:01:33 UTC incident_opened: ShopMemoryHigh
- 2026-11-27 23:01:46 UTC proposal: restart shop-blue (agrees with the rules table)
- 2026-11-27 23:01:49 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:01:49 UTC decision: ACT - restart_service:shop-blue: proposed by the model, every precondition met (memory over 80 % of the limit, or over 60 % and growing)
- 2026-11-27 23:01:51 UTC op_result: restart shop-blue -> done
- 2026-11-27 23:02:03 UTC resolved_alert
- 2026-11-27 23:02:06 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:02:06 UTC decision: NO_ACTION - the model: The restart of shop-blue brought its memory down to about 22% of the limit and it is now falling, so no further fix is needed. Customers were unaffected throughout.
- 2026-11-27 23:02:38 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 23:02:39 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
