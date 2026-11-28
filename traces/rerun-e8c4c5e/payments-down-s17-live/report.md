# Incident inc-20261128-073039-6080: HOLDING

**ShopErrorRateHigh + PaymentsUnreachable: holding in degraded mode (set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: dependency_down on payments

## Times

- opened: 2026-11-28 07:30:39 UTC
- alert began: 2026-11-28 07:30:34 UTC
- first fix done: 2026-11-28 07:30:54 UTC
- recovered (hold passed): 2026-11-28 07:31:42 UTC
- alert to recovered: 68 s
- closed: 2026-11-28 07:31:42 UTC

## Findings

- [CONFIRMED] set degraded_mode to on: listed in the runbook of PaymentsUnreachable, ShopErrorRateHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The payments service is down: its health probe fails and payments_up is 0, and shop-blue's checkout requests fail with 502 from payments being unreachable. (E4, E19, E20, E15)
- [ONE SOURCE] Customers are failing: client success ratio is 0.43, well under 0.99, and client checkout p95 is under 1 s, so a fix is warranted. Green's 500 KeyError lines are on the idle color and do not serve customers. (E17)

## Ruled out

- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- A bad deploy caused the errors: no deploy happened in the last 30 minutes, so switch_back does not match.: ruled out, "no entries" (E5)
- Log volume is not the cause: the log volume is nearly empty, so compress_logs and log_level changes do not match.: ruled out, "log volume 0.003174 used of 33554432 bytes" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0034 for 3 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 07:30:39 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 07:30:39 UTC alert_attached: PaymentsUnreachable
- 2026-11-28 07:30:51 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 07:30:54 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 07:30:54 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments fails its health probe)
- 2026-11-28 07:30:54 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 07:31:06 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 07:31:06 UTC decision: NO_ACTION - the model: Degraded mode is now on, which is the only fix on the list whose condition held (payments failing its probe). No other condition holds: there was no recent deploy, log volume is nearly empty and memory is flat. Payments is still down, so the team should follow up on payments and turn degraded mode off once it is healthy.
- 2026-11-28 07:31:29 UTC resolved_alert
- 2026-11-28 07:31:42 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 07:31:42 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
