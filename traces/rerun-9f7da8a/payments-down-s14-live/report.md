# Incident inc-20261128-062319-ea0f: HOLDING

**PaymentsUnreachable + ShopErrorRateHigh: holding in degraded mode (set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: dependency_down on payments

## Times

- opened: 2026-11-28 06:23:19 UTC
- alert began: 2026-11-28 06:23:14 UTC
- first fix done: 2026-11-28 06:23:33 UTC
- recovered (hold passed): 2026-11-28 06:24:22 UTC
- alert to recovered: 68 s
- closed: 2026-11-28 06:24:22 UTC

## Findings

- [CONFIRMED] set degraded_mode to on: listed in the runbook of PaymentsUnreachable, ShopErrorRateHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The payments service is down or unreachable from the shop network, so checkout fails on the active blue color with 502s. (E4, E19)
- [ONE SOURCE, part untrusted: E21] Blue's checkout errors are payments-unreachable 502s on /checkout, and blue is taking the traffic (11.43 req/s) while green is nearly idle. (E21, E10)

## Ruled out

- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- Switching back to green is not the fix: green's 500s are a KeyError in pricing code on /checkout, not a payments fault, and no deploy is in the ledger to roll back.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- Memory and log volume are not the cause: memory is flat and the log volume is nearly empty on both colors.: ruled out, "log_volume_ratio: blue=0.003052" (E16)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0031 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 06:23:19 UTC incident_opened: PaymentsUnreachable
- 2026-11-28 06:23:26 UTC alert_attached: ShopErrorRateHigh
- 2026-11-28 06:23:30 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 06:23:32 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:23:32 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments fails its health probe)
- 2026-11-28 06:23:33 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 06:23:44 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 06:23:44 UTC decision: NO_ACTION - the model: degraded_mode is now on, as the runbook allows for a failing payments probe. No other fix's condition holds: memory is flat, the log volume is nearly empty, and green's errors are a separate pricing bug that a switch_back would not clear. Code should verify recovery on customer impact.
- 2026-11-28 06:24:06 UTC resolved_alert
- 2026-11-28 06:24:22 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 06:24:22 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
