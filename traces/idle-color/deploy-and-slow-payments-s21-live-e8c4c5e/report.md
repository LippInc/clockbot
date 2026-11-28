# Incident inc-20261128-071314-22a7: HOLDING

**ShopErrorRateHigh + ShopLatencyHigh: holding in degraded mode (switch traffic back to the previous version, set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 07:13:14 UTC
- alert began: 2026-11-28 07:13:09 UTC
- first fix done: 2026-11-28 07:13:35 UTC
- recovered (hold passed): 2026-11-28 07:14:40 UTC
- alert to recovered: 92 s
- closed: 2026-11-28 07:14:40 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 20 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 26.1%; shop-blue health probe passed (200)
- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The new version green (deployed blue->green) is failing checkout with 500s from a KeyError in pricing.apply_discount, and customers are seeing it. (E8, E22, E5, E17)
- [ONE SOURCE] The previous version blue is healthy: its probe answers 200 and it has no errors in its recent log summary. (E4, E20)
- [INFERRED, part untrusted: E23] The fault started about 20 s after the blue->green deploy, and the 500s on green began right after it, so the deploy is the likely cause; a switch back to blue is the fix that matches the runbook. (E5, E23)
- [CONFIRMED] Payments fails its health probe with a timeout and its p95 is about 1.95 s, so checkout latency stays high on blue after the switch back; degraded mode fits. (E29, E30, E28)

## Ruled out

- Payments is not the cause: its error rate is zero and payments_up is 1, so degraded mode does not fit. Its container probe reports FAIL, which conflicts with payments_up and is noted as unresolved.: ruled out, "payments_error_rate: blue=0, green=0" (E15)
- Log volume and memory are not the cause: log volume is far below 85 % and memory is flat on both colors.: ruled out, "log_volume_ratio: blue=0.003296, green=0.00293" (E16)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0491 for 9 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-28 07:13:14 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 07:13:14 UTC alert_attached: ShopLatencyHigh
- 2026-11-28 07:13:29 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-28 07:13:31 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 07:13:31 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 07:13:35 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 07:13:51 UTC proposal: NO_ACTION (differs from the rules table)
- 2026-11-28 07:13:51 UTC escalation: to claude-sonnet-5-5 on the model proposes NO_ACTION; the rules table's concrete answer is a fix with every precondition met; the evidence contradicts nothing to fix: customer impact is impact
- 2026-11-28 07:14:00 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 07:14:04 UTC resolved_alert
- 2026-11-28 07:14:05 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 07:14:05 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments fails its health probe)
- 2026-11-28 07:14:09 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 07:14:20 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 07:14:20 UTC decision: NO_ACTION - the model: Both fixes are done: traffic is back on blue and degraded mode is on. No other fix's condition holds, because log volume is tiny and memory is flat. Code will verify customer recovery.
- 2026-11-28 07:14:40 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 07:14:40 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
