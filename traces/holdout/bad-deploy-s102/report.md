# Incident inc-20261127-231308-8dd8: RESOLVED

**ShopErrorRateHigh: fixed (switch traffic back to the previous version); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-27 23:13:08 UTC
- alert began: 2026-11-27 23:13:04 UTC
- first fix done: 2026-11-27 23:13:25 UTC
- recovered (hold passed): 2026-11-27 23:14:14 UTC
- alert to recovered: 71 s
- closed: 2026-11-27 23:14:14 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 18 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 22.6%; shop-blue health probe passed (200)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The green deploy (v2) made checkout fail with 5xx, and that is the cause of the error alert. (E8, E5, E22, E3)
- [CONFIRMED] The previous blue version is healthy: it answers its probe and serves no 5xx errors. (E4, E8)
- [ONE SOURCE] Customers are affected: the client success ratio is 0.72, below the 0.99 threshold, so this is not a loose alert. (E17)

## Ruled out

- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- Payments is not the cause: it is up and its error rate is zero.: ruled out, "payments_up: all=1" (E19)
- Memory growth and log volume are not the cause: green memory is falling and the log volume is far below full.: ruled out, "green=-4164" (E13)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0030 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:13:08 UTC incident_opened: ShopErrorRateHigh
- 2026-11-27 23:13:19 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-27 23:13:20 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:13:20 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-27 23:13:25 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-27 23:13:36 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:13:36 UTC decision: NO_ACTION - the model: The router now serves the previous blue v1 color, and no other fix's condition holds: payments is up, memory is not growing and the log volume is low. Code will confirm customer recovery over the next 30 seconds.
- 2026-11-27 23:13:58 UTC resolved_alert
- 2026-11-27 23:14:14 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 23:14:14 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
