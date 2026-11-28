# Incident inc-20261127-233923-e179: RESOLVED

**ShopMemoryHigh: fixed (restart shop-blue); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: memory_leak on shop

## Times

- opened: 2026-11-27 23:39:23 UTC
- alert began: 2026-11-27 23:39:19 UTC
- first fix done: 2026-11-27 23:39:37 UTC
- recovered (hold passed): 2026-11-27 23:40:25 UTC
- alert to recovered: 66 s
- closed: 2026-11-27 23:40:25 UTC

## Findings

- [ONE SOURCE] restart shop-blue: listed in the runbook of ShopMemoryHigh; shop-blue memory at 85% of its limit
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (active_memory_ratio 0.2827606201171875, client_success_ratio 1.0, active_liveness 1.0)
- [ONE SOURCE] shop-blue, the active color, is over the 80 % memory limit and still growing, which matches ShopMemoryHigh. (E12, E13)
- [ONE SOURCE] Customers are fine: client success ratio is 1 and client checkout p95 is under 1 s, so the memory problem is not yet hurting customers. (E17, E18)
- [INFERRED] No restart of shop-blue has happened recently, so the recommendations-off step does not apply yet; a restart is the first allowed fix for memory over 80 %. (E7, E4)
- [ONE SOURCE] After the restart, shop-blue memory is back at about 22 % of its limit, so the memory alert condition no longer holds and recommendations-off is not needed. (E27)

## Ruled out

- set recommendations to off: ruled out, no restart of shop-blue in the last hour (ops job log)
- The green 500 KeyError on checkout is not customer-facing, because green receives almost no traffic and blue is the active color; it is not the cause of the blue memory alert.: ruled out, "green=0.1818" (E10)
- A recent bad deploy is ruled out as the cause: no deploys in the ledger and no 5xx on blue.: ruled out, "no entries" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0033 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:39:23 UTC incident_opened: ShopMemoryHigh
- 2026-11-27 23:39:34 UTC proposal: restart shop-blue (agrees with the rules table)
- 2026-11-27 23:39:36 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:39:36 UTC decision: ACT - restart_service:shop-blue: proposed by the model, every precondition met (memory over 80 % of the limit, or over 60 % and growing)
- 2026-11-27 23:39:37 UTC op_result: restart shop-blue -> done
- 2026-11-27 23:39:52 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:39:52 UTC decision: NO_ACTION - the model: The restart brought shop-blue memory down to about 22 % of its limit, so the alert condition is cleared. No other fix's condition holds, and customers were unaffected throughout.
- 2026-11-27 23:39:53 UTC resolved_alert
- 2026-11-27 23:40:25 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 23:40:25 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
