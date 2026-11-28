# Incident inc-20261128-001712-269d: RESOLVED

**ShopMemoryHigh: fixed (restart shop-blue); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: memory_leak on shop

## Times

- opened: 2026-11-28 00:17:12 UTC
- alert began: 2026-11-28 00:17:09 UTC
- first fix done: 2026-11-28 00:17:30 UTC
- recovered (hold passed): 2026-11-28 00:18:18 UTC
- alert to recovered: 69 s
- closed: 2026-11-28 00:18:18 UTC

## Findings

- [ONE SOURCE] restart shop-blue: listed in the runbook of ShopMemoryHigh; shop-blue memory at 85% of its limit
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (active_memory_ratio 0.28277587890625, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] shop-blue memory is above 80% of its limit and still growing, a memory fault in the blue container. (E1, E12, E13)
- [ONE SOURCE] Customers are fine: client success ratio is 1 and client checkout p95 is under 1 s. Green's KeyError 500s are on the inactive color and carry almost no traffic. (E17, E18, E22)

## Ruled out

- set recommendations to off: ruled out, no restart of shop-blue in the last hour (ops job log)
- A bad deploy is not the cause: no deploy in the last 30 minutes.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- Payments is not the cause: it is up and shows no errors.: ruled out, "payments_up: all=1" (E19)
- Log volume is not the cause: the log volume is under 1% full and nothing is rotated.: ruled out, "log volume 0.009277 used of 33554432 bytes" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0034 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 00:17:12 UTC incident_opened: ShopMemoryHigh
- 2026-11-28 00:17:26 UTC proposal: restart shop-blue (agrees with the rules table)
- 2026-11-28 00:17:28 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 00:17:28 UTC decision: ACT - restart_service:shop-blue: proposed by the model, every precondition met (memory over 80 % of the limit, or over 60 % and growing)
- 2026-11-28 00:17:30 UTC op_result: restart shop-blue -> done
- 2026-11-28 00:17:42 UTC resolved_alert
- 2026-11-28 00:17:46 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 00:17:46 UTC decision: NO_ACTION - the model: After the restart, shop-blue memory fell to 22% of its limit. The client success ratio at 0.94 is within the 30-second window that still counts pre-restart requests, so code should verify recovery; no further fix's condition holds.
- 2026-11-28 00:18:18 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 00:18:18 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
