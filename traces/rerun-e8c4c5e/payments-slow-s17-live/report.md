# Incident inc-20261128-073614-2e18: HOLDING

**ShopLatencyHigh: holding in degraded mode (set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: dependency_slow on payments

## Times

- opened: 2026-11-28 07:36:14 UTC
- alert began: 2026-11-28 07:36:09 UTC
- first fix done: 2026-11-28 07:36:42 UTC
- recovered (hold passed): 2026-11-28 07:37:32 UTC
- alert to recovered: 84 s
- closed: 2026-11-28 07:37:32 UTC

## Findings

- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_checkout_p95_s 0.0475, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] Payments is failing its health probe and is slow, which pushes checkout latency and client success below target on the active blue color. (E4, E14, E17)
- [ONE SOURCE] Customers are not fine: client success ratio is below 0.99 and client checkout p95 is above 1 s. (E17, E18)
- [ONE SOURCE] Payments_up reads 1 while its health probe fails; this conflict is noted and the probe timeout counts as failing under the runbook. Green's 500s are on the idle color and do not reach customers. (E19, E4)

## Ruled out

- A bad deploy caused the latency: no deploy in the last 30 minutes, so switch_back is not supported.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- Memory exhaustion in the shop container is not the cause: memory ratio is about 0.21 on blue, so no restart is supported.: ruled out, "memory_ratio: blue=0.2095" (E12)
- Log volume is not the cause: the log volume is nearly empty, so no log fix is supported.: ruled out, "log volume 0.002441 used of 33554432 bytes" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0033 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 07:36:14 UTC incident_opened: ShopLatencyHigh
- 2026-11-28 07:36:32 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 07:36:38 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 07:36:38 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments is slow or fails its health probe (a timeout counts as failing))
- 2026-11-28 07:36:42 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 07:36:54 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 07:36:54 UTC decision: NO_ACTION - the model: Degraded mode is now on, as the runbook allows for a failing payments probe. No other fix's condition holds: no deploy in the ledger, memory is about 0.21, and the log volume is nearly empty. Customer success may stay below target for about 30 s while the rolling window clears.
- 2026-11-28 07:37:24 UTC resolved_alert
- 2026-11-28 07:37:32 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 07:37:32 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
