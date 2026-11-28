# Incident inc-20261128-002013-714a: HOLDING

**PaymentsUnreachable + ShopErrorRateHigh: holding in degraded mode (set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: dependency_down on payments

## Times

- opened: 2026-11-28 00:20:13 UTC
- alert began: 2026-11-28 00:20:09 UTC
- first fix done: 2026-11-28 00:20:28 UTC
- recovered (hold passed): 2026-11-28 00:21:19 UTC
- alert to recovered: 70 s
- closed: 2026-11-28 00:21:19 UTC

## Findings

- [CONFIRMED] set degraded_mode to on: listed in the runbook of PaymentsUnreachable, ShopErrorRateHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The payments service is down or unreachable: its health probe fails and payments_up is 0, while shop-blue returns 502 on checkout. (E4, E19, E17)

## Ruled out

- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- A bad deploy caused the outage: no deploys were recorded in the last 30 minutes, so the deploy cause is ruled out.: ruled out, "no entries" (E5)
- The KeyError 500s on shop-green do not affect customers, since green serves no traffic and its 5xx ratio is zero; switching colors is not the fix.: ruled out, "green=0" (E8)
- Log volume and memory are not the cause: the log volume is far below full and memory is flat.: ruled out, "0.002686 used of 33554432 bytes" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0032 for 3 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 00:20:13 UTC incident_opened: PaymentsUnreachable
- 2026-11-28 00:20:17 UTC alert_attached: ShopErrorRateHigh
- 2026-11-28 00:20:24 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 00:20:27 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 00:20:27 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments fails its health probe)
- 2026-11-28 00:20:28 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 00:20:39 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 00:20:39 UTC decision: NO_ACTION - the model: degraded_mode is now on, which is the mitigation for payments being down. No other fix's condition holds: there is no bad deploy, the log volume is far below full and memory is flat. Payments itself remains down, so degraded_mode should be set back to off once payments is healthy again.
- 2026-11-28 00:21:07 UTC resolved_alert
- 2026-11-28 00:21:19 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 00:21:19 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
