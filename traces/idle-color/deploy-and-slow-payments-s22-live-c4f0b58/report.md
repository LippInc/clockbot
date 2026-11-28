# Incident inc-20261128-065304-c77e: RESOLVED

**ShopErrorRateHigh + ShopLatencyHigh: fixed but running with a safety switch on (switch traffic back to the previous version, set degraded_mode to on)**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 06:53:04 UTC
- alert began: 2026-11-28 06:52:59 UTC
- first fix done: 2026-11-28 06:53:24 UTC
- recovered (hold passed): 2026-11-28 06:54:52 UTC
- alert to recovered: 114 s
- closed: 2026-11-28 06:56:28 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 22 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 44.5%; shop-blue health probe passed (200)
- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0, client_checkout_p95_s 0.0475)
- [CONFIRMED] The new green version, deployed shortly before the alert, is returning 5xx errors on /checkout while the previous blue version is healthy. (E5, E8, E22)
- [UNVERIFIED] The 500 errors are KeyError 'currency' in pricing.apply_discount on the new green version's checkout path (untrusted log text, consistent with H1). (E23)
- [CONFIRMED] Payments is failing its health probe with timeouts and is slow (p95 about 1.95 s on both colors), which keeps checkout latency high after the switch back. (E30, E31)

## Ruled out

- set degraded_mode to off: ruled out, degraded_mode is off (platform)
- Payments is not the cause of the 5xx errors: payments error rate is zero on both colors, though the payments health probe fails.: ruled out, "payments_error_rate: blue=0, green=0" (E15)
- Memory and log volume are not the cause: memory ratio is flat and log volume is far below full on both colors.: ruled out, "log_volume_ratio: blue=0.006592, green=0.006226" (E16)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0451 for 8 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-28 06:53:04 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 06:53:04 UTC alert_attached: ShopLatencyHigh
- 2026-11-28 06:53:15 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-28 06:53:18 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:53:19 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 06:53:24 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 06:53:44 UTC proposal: NO_ACTION (differs from the rules table)
- 2026-11-28 06:53:44 UTC escalation: to claude-sonnet-5-5 on the model proposes NO_ACTION; the rules table's concrete answer is a fix with every precondition met; the evidence contradicts nothing to fix: customer impact is impact
- 2026-11-28 06:53:54 UTC resolved_alert
- 2026-11-28 06:53:56 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 06:54:01 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:54:01 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments is slow or fails its health probe (a timeout counts as failing))
- 2026-11-28 06:54:05 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 06:54:16 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 06:54:16 UTC decision: NO_ACTION - the model: Both fixes have run: traffic is back on blue and degraded mode is on while payments is failing. No other fix applies, since memory and log volume are normal. Code should now verify recovery once the 30-second customer window has cleared. Someone still needs to look at why payments is timing out.
- 2026-11-28 06:54:44 UTC resolved_alert
- 2026-11-28 06:54:52 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 06:54:52 UTC outcome: HOLDING
- 2026-11-28 06:54:53 UTC page: fyi
- 2026-11-28 06:54:53 UTC holding
- 2026-11-28 06:56:28 UTC decision: NO_ACTION - set_flag:degraded_mode=off: already in place
- 2026-11-28 06:56:28 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
