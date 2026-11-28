# Incident inc-20261127-232913-9e05: HOLDING

**ShopLatencyHigh: holding in degraded mode (set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: dependency_slow on payments

## Times

- opened: 2026-11-27 23:29:13 UTC
- alert began: 2026-11-27 23:29:09 UTC
- first fix done: 2026-11-27 23:29:37 UTC
- recovered (hold passed): 2026-11-27 23:30:24 UTC
- alert to recovered: 76 s
- closed: 2026-11-27 23:30:24 UTC

## Findings

- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_checkout_p95_s 0.0475, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] Customer checkout slowness comes from the payments service, which fails its health probe and is slow on checkout calls. (E4, E14, E18)

## Ruled out

- A bad deploy on the shop is ruled out: no deploy in the last 30 minutes and no 5xx on the active color.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- Shop memory pressure is ruled out: memory ratio is about 0.21 on the active color and the log volume is nearly empty.: ruled out, "memory_ratio: blue=0.2101" (E12)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0027 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:29:13 UTC incident_opened: ShopLatencyHigh
- 2026-11-27 23:29:27 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-27 23:29:33 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:29:33 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments is slow or fails its health probe (a timeout counts as failing))
- 2026-11-27 23:29:37 UTC op_result: set degraded_mode to on -> done
- 2026-11-27 23:29:48 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:29:48 UTC decision: NO_ACTION - the model: Degraded mode is now on, which was the only fix whose condition held. No other fix's condition holds: the deploy ledger is empty, 5xx and memory are fine, and the log volume is nearly empty. Customer numbers still include pre-fix requests, so code should wait for them to recover.
- 2026-11-27 23:30:13 UTC resolved_alert
- 2026-11-27 23:30:24 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 23:30:24 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
