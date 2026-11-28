# Incident inc-20261128-002557-a787: HOLDING

**ShopLatencyHigh: holding in degraded mode (set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: dependency_slow on payments

## Times

- opened: 2026-11-28 00:25:57 UTC
- alert began: 2026-11-28 00:25:54 UTC
- first fix done: 2026-11-28 00:26:23 UTC
- recovered (hold passed): 2026-11-28 00:27:14 UTC
- alert to recovered: 81 s
- closed: 2026-11-28 00:27:14 UTC

## Findings

- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_checkout_p95_s 0.0475, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] Payments is failing its health probe (timeout) and is slow on checkout, which is the cause of the checkout latency. (E4, E14)
- [ONE SOURCE] Customers are affected now: client success ratio is below 0.99 and client checkout p95 is above 1 s. (E17, E18)
- [UNVERIFIED] Green shows 500s and restarts in its logs, but green is not the active color and carries almost no traffic, so it is not the customer-facing cause. The log text is untrusted and was not used as proof. (E22, E10)

## Ruled out

- A bad deploy is ruled out: no deploys in the ledger and no 5xx on the active blue color.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- Memory pressure and log volume are ruled out as causes: memory is flat and the log volume is nearly empty.: ruled out, "memory_ratio: blue=0.2073" (E12)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0031 for 3 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 00:25:57 UTC incident_opened: ShopLatencyHigh
- 2026-11-28 00:26:14 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 00:26:19 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 00:26:19 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments is slow or fails its health probe (a timeout counts as failing))
- 2026-11-28 00:26:23 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 00:26:34 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 00:26:34 UTC decision: NO_ACTION - the model: Degraded mode is now on and the flags show it. No other fix's condition holds: memory is flat, the log volume is nearly empty, and there was no deploy. Customer recovery is still to be verified, since the 30-second rates still include pre-fix requests.
- 2026-11-28 00:26:57 UTC resolved_alert
- 2026-11-28 00:27:14 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 00:27:14 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
