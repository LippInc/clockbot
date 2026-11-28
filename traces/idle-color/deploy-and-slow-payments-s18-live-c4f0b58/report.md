# Incident inc-20261128-063839-beaa: HOLDING

**ShopErrorRateHigh + ShopLatencyHigh: holding in degraded mode (switch traffic back to the previous version, set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 06:38:39 UTC
- alert began: 2026-11-28 06:38:34 UTC
- first fix done: 2026-11-28 06:38:58 UTC
- recovered (hold passed): 2026-11-28 06:40:09 UTC
- alert to recovered: 95 s
- closed: 2026-11-28 06:40:09 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 18 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 23.1%; shop-blue health probe passed (200)
- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The v2 deploy that moved traffic from blue to green is producing 5xx errors on green checkout, while blue (previous version) serves cleanly. (E5, E8, E22, E9)
- [CONFIRMED] Payments is slow and failing its health probe, which keeps checkout latency near 2 s after the switch back. (E29, E14, E28)

## Ruled out

- Payments failure is not the cause of the shop errors: payments error rate is zero on both colors, although the payments health probe fails.: ruled out, "payments_error_rate: blue=0, green=0" (E15)
- Log volume and memory are not the cause: the log volume is nearly empty and memory is flat on both colors.: ruled out, "log volume 0.003174 used of 33554432 bytes" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0509 for 9 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-28 06:38:39 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 06:38:39 UTC alert_attached: ShopLatencyHigh
- 2026-11-28 06:38:52 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-28 06:38:54 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:38:54 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 06:38:58 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 06:39:13 UTC proposal: NO_ACTION (differs from the rules table)
- 2026-11-28 06:39:13 UTC escalation: to claude-sonnet-5-5 on the model proposes NO_ACTION; the rules table's concrete answer is a fix with every precondition met; the evidence contradicts nothing to fix: customer impact is impact
- 2026-11-28 06:39:26 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 06:39:29 UTC resolved_alert
- 2026-11-28 06:39:31 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:39:32 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments fails its health probe)
- 2026-11-28 06:39:35 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 06:39:48 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 06:39:49 UTC decision: NO_ACTION - the model: Traffic is back on blue and degraded mode is on. The client success ratio is now 1, and the checkout p95 of about 1.9 s is likely still the 30 s rolling window counting requests from before the fix. No other fix's condition holds, so code should check recovery once the window clears.
- 2026-11-28 06:40:09 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 06:40:09 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
