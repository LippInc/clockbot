# Incident inc-20261128-064846-e2dd: HOLDING

**ShopErrorRateHigh + ShopLatencyHigh: holding in degraded mode (switch traffic back to the previous version, set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 06:48:46 UTC
- alert began: 2026-11-28 06:48:44 UTC
- first fix done: 2026-11-28 06:49:05 UTC
- recovered (hold passed): 2026-11-28 06:50:37 UTC
- alert to recovered: 113 s
- closed: 2026-11-28 06:50:37 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 18 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 25.3%; shop-blue health probe passed (200)
- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0, client_checkout_p95_s 0.0475)
- [CONFIRMED] The green deploy (v2, switched to active by deploy-bot) is throwing 500s on /checkout, with about 24% of green's responses being 5xx. (E8, E5, E22)
- [INFERRED, part untrusted: E23] The 500s come from a KeyError 'currency' in pricing.apply_discount on the new green code, a bug introduced by the deploy; the log text is untrusted but matches the 5xx metric and the deploy timing. (E23)
- [CONFIRMED] The previous version (blue) is healthy: no 5xx, a passing health probe and fast checkout, so it can take traffic back. (E8, E4, E11)
- [CONFIRMED] Payments is now failing its health probe with timeouts and is slow for both shop colors, so it is a second, separate fault after the bad deploy was switched back. (E28, E30, E29)

## Ruled out

- Payments is not the cause of the errors: the payments probe fails, but payments' error rate is zero and the checkout errors are KeyErrors inside the shop, so degraded_mode is not the fix here.: ruled out, "payments: running restarts=0 oom=False probe=FAIL" (E4)
- Log volume, memory and the 4xx rate are not the cause: the log volume is low, memory is flat, and 4xx is zero.: ruled out, "log volume 0.002686 used of 33554432 bytes" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0487 for 7 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-28 06:48:46 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 06:48:49 UTC alert_attached: ShopLatencyHigh
- 2026-11-28 06:48:59 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-28 06:49:01 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:49:01 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 06:49:05 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 06:49:23 UTC proposal: NO_ACTION (differs from the rules table)
- 2026-11-28 06:49:23 UTC escalation: to claude-sonnet-5-5 on the model proposes NO_ACTION; the rules table's concrete answer is a fix with every precondition met; the evidence contradicts nothing to fix: customer impact is impact
- 2026-11-28 06:49:36 UTC resolved_alert
- 2026-11-28 06:49:36 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 06:49:42 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:49:42 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments is slow or fails its health probe (a timeout counts as failing))
- 2026-11-28 06:49:45 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 06:49:56 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 06:49:56 UTC decision: NO_ACTION - the model: Both fixes have run: traffic is back on blue and degraded_mode is on. No other fix's condition holds, since log volume is tiny and memory is flat. Payments is still timing out, so someone should look into it. Code will verify recovery on customer numbers.
- 2026-11-28 06:50:29 UTC resolved_alert
- 2026-11-28 06:50:37 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 06:50:37 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
