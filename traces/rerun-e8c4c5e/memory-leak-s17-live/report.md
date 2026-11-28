# Incident inc-20261128-072739-27b4: RESOLVED

**ShopMemoryHigh: fixed (restart shop-blue); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: memory_leak on shop

## Times

- opened: 2026-11-28 07:27:39 UTC
- alert began: 2026-11-28 07:27:34 UTC
- first fix done: 2026-11-28 07:27:54 UTC
- recovered (hold passed): 2026-11-28 07:28:41 UTC
- alert to recovered: 67 s
- closed: 2026-11-28 07:28:41 UTC

## Findings

- [ONE SOURCE] restart shop-blue: listed in the runbook of ShopMemoryHigh; shop-blue memory at 84% of its limit
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (active_memory_ratio 0.2660064697265625, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] shop-blue (the active color, v1) is using over 80% of its memory and still growing, so the ShopMemoryHigh alert is real. (E12, E13, E1)
- [ONE SOURCE] Customers are fine: client success ratio is 1 and client checkout p95 is 0.0475 s, so the memory problem has not yet hurt users. (E17, E18)
- [ONE SOURCE] The 500 KeyError 'currency' errors are on idle shop-green, not on the active color, so they do not explain blue's memory growth and are not customer impact now. (E22, E8)
- [INFERRED] After the restart, shop-blue memory fell back to about 22% of its limit, so the memory condition no longer holds and no further fix is needed. (E27)

## Ruled out

- set recommendations to off: ruled out, no restart of shop-blue in the last hour (ops job log)
- No deploy caused this: the deploy ledger is empty for the last 30 minutes, so a bad-deploy switch_back does not apply.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- Recommendations flag is not the fix now: no ops ran in the last hour, so there was no restart of blue within the hour that memory could have grown back after.: ruled out, "ops in the last hour: none" (E7)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0034 for 6 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 07:27:39 UTC incident_opened: ShopMemoryHigh
- 2026-11-28 07:27:51 UTC proposal: restart shop-blue (agrees with the rules table)
- 2026-11-28 07:27:53 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 07:27:53 UTC decision: ACT - restart_service:shop-blue: proposed by the model, every precondition met (memory over 80 % of the limit, or over 60 % and growing)
- 2026-11-28 07:27:54 UTC op_result: restart shop-blue -> done
- 2026-11-28 07:27:59 UTC resolved_alert
- 2026-11-28 07:28:10 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 07:28:11 UTC decision: NO_ACTION - the model: The restart brought shop-blue memory down to about 22% of its limit, and customers were fine throughout. No other fix's condition holds.
- 2026-11-28 07:28:41 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 07:28:41 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
