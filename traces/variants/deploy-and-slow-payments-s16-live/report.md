# Incident inc-20261128-060834-af8e: RESOLVED

**ShopErrorRateHigh + ShopLatencyHigh: fixed but running with a safety switch on (switch traffic back to the previous version, set degraded_mode to on)**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 06:08:34 UTC
- alert began: 2026-11-28 06:08:29 UTC
- first fix done: 2026-11-28 06:08:51 UTC
- recovered (hold passed): 2026-11-28 06:09:56 UTC
- alert to recovered: 87 s
- closed: 2026-11-28 06:11:30 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 22 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 28.0%; shop-blue health probe passed (200)
- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopErrorRateHigh, ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The green deploy (v2) is failing checkout with 5xx errors (KeyError in pricing.apply_discount), while the previous blue version serves none. (E8, E5, E9, E22)
- [UNVERIFIED] The 500s are a KeyError in the shop's own pricing code on the green deploy, the log text is untrusted but matches the 5xx metric. (E23)
- [ONE SOURCE] After the switch back, customer checkout p95 is still about 1.9 s and the payments health probe times out, so payments is failing or too slow. (E29, E28)

## Ruled out

- set degraded_mode to off: ruled out, degraded_mode is off (platform)
- Payments outage is not the cause: payments error rate is zero and payments is up, so degraded_mode is not the fix even though the payments probe failed.: ruled out, "payments_error_rate: blue=0, green=0" (E15)
- Memory growth and log volume are not the cause: green memory growth is small and the log volume is far below full.: ruled out, "green=478.7" (E13)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0527 for 7 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-28 06:08:34 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 06:08:34 UTC alert_attached: ShopLatencyHigh
- 2026-11-28 06:08:45 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-28 06:08:47 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:08:47 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 06:08:51 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 06:09:05 UTC proposal: NO_ACTION (differs from the rules table)
- 2026-11-28 06:09:05 UTC escalation: to claude-sonnet-5-5 on the model proposes NO_ACTION; the rules table's concrete answer is a fix with every precondition met; the evidence contradicts nothing to fix: customer impact is impact
- 2026-11-28 06:09:13 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 06:09:21 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:09:21 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments fails its health probe)
- 2026-11-28 06:09:24 UTC resolved_alert
- 2026-11-28 06:09:25 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 06:09:35 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 06:09:35 UTC decision: NO_ACTION - the model: Both fixes have run: traffic is back on blue and degraded mode is on. No other fix's condition holds, so code should now check that customers recover.
- 2026-11-28 06:09:56 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 06:09:56 UTC outcome: HOLDING
- 2026-11-28 06:09:56 UTC page: fyi
- 2026-11-28 06:09:56 UTC holding
- 2026-11-28 06:10:04 UTC resolved_alert
- 2026-11-28 06:11:30 UTC decision: NO_ACTION - set_flag:degraded_mode=off: already in place
- 2026-11-28 06:11:30 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
