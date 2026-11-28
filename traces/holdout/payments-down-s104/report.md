# Incident inc-20261128-000048-4796: HOLDING

**PaymentsUnreachable + ShopErrorRateHigh: holding in degraded mode (set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: dependency_down on payments

## Times

- opened: 2026-11-28 00:00:48 UTC
- alert began: 2026-11-28 00:00:44 UTC
- first fix done: 2026-11-28 00:01:00 UTC
- recovered (hold passed): 2026-11-28 00:01:48 UTC
- alert to recovered: 64 s
- closed: 2026-11-28 00:01:48 UTC

## Findings

- [CONFIRMED] set degraded_mode to on: listed in the runbook of PaymentsUnreachable, ShopErrorRateHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The payments service is down or unreachable from the shop network, so checkout calls to payments fail with 502. (E4, E19, E20)
- [ONE SOURCE] Customers are hurt now: checkout success is about half and payments errors are high on the active blue color. (E17, E15)
- [UNVERIFIED] Green's 500 KeyError errors are an old fault on the idle color and do not explain the current customer impact on blue. (E23)

## Ruled out

- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- A bad deploy caused the failure; ruled out because no deploy happened in the last 30 minutes.: ruled out, "no entries" (E5)
- Log volume exhaustion or memory pressure is the cause; ruled out because the log volume and memory are low.: ruled out, "log volume 0.002563 used" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0031 for 3 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 00:00:48 UTC incident_opened: PaymentsUnreachable
- 2026-11-28 00:00:52 UTC alert_attached: ShopErrorRateHigh
- 2026-11-28 00:00:57 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 00:01:00 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 00:01:00 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments fails its health probe)
- 2026-11-28 00:01:00 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 00:01:12 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 00:01:12 UTC decision: NO_ACTION - the model: degraded_mode is now on, as the runbook allows, and no other fix's condition holds: logs and memory are fine and there was no deploy. Payments is still down, so checkout will keep queuing orders until it returns; code will verify customer recovery over the next 30 seconds.
- 2026-11-28 00:01:32 UTC resolved_alert
- 2026-11-28 00:01:48 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 00:01:48 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
