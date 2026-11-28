# Incident inc-20261128-064524-f308: HOLDING

**ShopErrorRateHigh + ShopLatencyHigh: holding in degraded mode (switch traffic back to the previous version, set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 06:45:24 UTC
- alert began: 2026-11-28 06:45:19 UTC
- first fix done: 2026-11-28 06:45:46 UTC
- recovered (hold passed): 2026-11-28 06:46:51 UTC
- alert to recovered: 92 s
- closed: 2026-11-28 06:46:51 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 22 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 40.4%; shop-blue health probe passed (200)
- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopErrorRateHigh, ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The 5xx errors come from the new green (v2) version, which was deployed blue->green just before the alert; the previous blue version shows no 5xx. (E8, E5, E3)
- [UNVERIFIED] Green's failing checkouts show a KeyError on 'currency' in the pricing discount code, which fits a bad code change in v2; this is untrusted log text, so it is only supporting. (E23)

## Ruled out

- The 500s are not caused by payments: the shop's own calls to payments show no errors, although the payments health probe fails.: ruled out, "blue=0, green=0" (E15)
- Memory exhaustion and log volume are not the cause: memory ratios are flat and the log volume is far below 85 %.: ruled out, "memory_ratio: blue=0.2056, green=0.2064" (E12)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0403 for 8 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-28 06:45:24 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 06:45:29 UTC alert_attached: ShopLatencyHigh
- 2026-11-28 06:45:40 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-28 06:45:42 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:45:42 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 06:45:46 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 06:46:01 UTC proposal: NO_ACTION (differs from the rules table)
- 2026-11-28 06:46:02 UTC escalation: to claude-sonnet-5-5 on the model proposes NO_ACTION; the rules table's concrete answer is a fix with every precondition met; the evidence contradicts nothing to fix: customer impact is impact
- 2026-11-28 06:46:09 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 06:46:16 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:46:16 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments fails its health probe)
- 2026-11-28 06:46:20 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 06:46:24 UTC resolved_alert
- 2026-11-28 06:46:30 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 06:46:30 UTC decision: NO_ACTION - the model: Both fixes have run: traffic is back on blue and degraded mode is on. No other fix applies, since log volume is about 1.5 % and memory is flat. Code will verify customer recovery. Payments itself is still failing its probe and needs a person to look at it.
- 2026-11-28 06:46:51 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 06:46:51 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
