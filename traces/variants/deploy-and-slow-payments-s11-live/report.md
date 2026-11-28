# Incident inc-20261128-050604-59fa: HOLDING

**ShopErrorRateHigh + ShopLatencyHigh: holding in degraded mode (switch traffic back to the previous version, set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 05:06:04 UTC
- alert began: 2026-11-28 05:05:59 UTC
- first fix done: 2026-11-28 05:06:22 UTC
- recovered (hold passed): 2026-11-28 05:07:28 UTC
- alert to recovered: 89 s
- closed: 2026-11-28 05:07:28 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 22 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 29.5%; shop-blue health probe passed (200)
- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopErrorRateHigh, ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [ONE SOURCE, part untrusted: E23] The 5xx errors come from the new green version after the blue-to-green deploy: /checkout fails with a KeyError in pricing.apply_discount, and blue serves the same traffic with no errors. (E5, E8, E22, E23, E20)
- [ONE SOURCE] The previous blue version is healthy and warm, so switching traffic back to it is available. (E4, E8)
- [CONFIRMED] After the switch back, customers are still affected because payments is timing out on its health probe and checkout p95 stays near 1.9 s. (E28, E4, E29)

## Ruled out

- Payments is not the cause of the errors: its error rate is zero and it is up, though its health probe fails, so degraded_mode would not fix the KeyError.: ruled out, "payments_error_rate: blue=0, green=0" (E15)
- Memory growth and log volume are not the cause: memory is flat and the log volume is far below full.: ruled out, "memory_ratio: blue=0.2084, green=0.2078" (E12)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0544 for 7 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-28 05:06:04 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 05:06:04 UTC alert_attached: ShopLatencyHigh
- 2026-11-28 05:06:16 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-28 05:06:17 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 05:06:17 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 05:06:22 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 05:06:36 UTC proposal: NO_ACTION (differs from the rules table)
- 2026-11-28 05:06:36 UTC escalation: to claude-sonnet-5-5 on the model proposes NO_ACTION; the rules table's concrete answer is a fix with every precondition met; the evidence contradicts nothing to fix: customer impact is impact
- 2026-11-28 05:06:48 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 05:06:53 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 05:06:53 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments fails its health probe)
- 2026-11-28 05:06:54 UTC resolved_alert
- 2026-11-28 05:06:57 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 05:07:08 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 05:07:08 UTC decision: NO_ACTION - the model: Both fixes have run: traffic is back on blue and degraded_mode is on. No other fix's condition holds, so I'm waiting for code to verify recovery on customer numbers. Payments is still failing its probe and needs a person to look at it.
- 2026-11-28 05:07:28 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 05:07:28 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
