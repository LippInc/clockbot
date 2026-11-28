# Incident inc-20261128-055849-ad73: HOLDING

**ShopLatencyHigh + ShopErrorRateHigh: holding in degraded mode (switch traffic back to the previous version, set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 05:58:49 UTC
- alert began: 2026-11-28 05:58:44 UTC
- first fix done: 2026-11-28 05:59:17 UTC
- recovered (hold passed): 2026-11-28 06:00:32 UTC
- alert to recovered: 108 s
- closed: 2026-11-28 06:00:32 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 22 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 44.9%; shop-blue health probe passed (200)
- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopErrorRateHigh, ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0, client_checkout_p95_s 0.0475)
- [CONFIRMED] Green, the version deployed blue->green just before the alert, is failing checkouts with 500s and high latency; blue is healthy. (E8, E5, E11)
- [INFERRED, part untrusted: E23] The green 500s are a KeyError on 'currency' in pricing.apply_discount, a code fault in the new version's checkout path. (E23, E22)

## Ruled out

- Payments is not the cause: it answers, and blue's calls to it are fast and error-free, though its health probe failed.: ruled out, "payments_p95_s: blue=0.0475" (E14)
- Memory growth and log volume are not the cause: memory ratios are equal and low, and the log volume is far below full.: ruled out, "memory_ratio: blue=0.2087, green=0.2088" (E12)

## Other reading

- the rules table's answer was to set degraded_mode to on

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0574 for 7 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-28 05:58:49 UTC incident_opened: ShopLatencyHigh
- 2026-11-28 05:58:49 UTC alert_attached: ShopErrorRateHigh
- 2026-11-28 05:59:06 UTC proposal: switch traffic back to the previous version (differs from the rules table)
- 2026-11-28 05:59:06 UTC escalation: to claude-sonnet-5-5 on the proposed fix differs from the rules table's concrete answer
- 2026-11-28 05:59:11 UTC proposal: switch traffic back to the previous version (differs from the rules table)
- 2026-11-28 05:59:13 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 05:59:13 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 05:59:17 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 05:59:35 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 05:59:41 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 05:59:41 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments is slow or fails its health probe (a timeout counts as failing))
- 2026-11-28 05:59:44 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 05:59:49 UTC resolved_alert
- 2026-11-28 05:59:56 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 05:59:56 UTC decision: NO_ACTION - the model: I switched traffic back to blue and turned degraded mode on. No other fix condition holds, so code should now verify recovery on customer numbers. The payments probe was still timing out, so someone should look at payments and turn degraded mode off once it is healthy. Green's KeyError in pricing.apply_discount needs a code fix before it is deployed again.
- 2026-11-28 06:00:29 UTC resolved_alert
- 2026-11-28 06:00:32 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 06:00:32 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
