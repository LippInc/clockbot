# Incident inc-20261128-063509-7dd3: HANDOVER

**ShopErrorRateHigh + ShopLatencyHigh: still down, handed over: switching degraded mode off did not complete (a precondition is not met) (tried: switch traffic back to the previous version, set degraded_mode to on)**

What I need from you: your turn. switching degraded mode off did not complete (a precondition is not met)

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 06:35:09 UTC
- alert began: 2026-11-28 06:35:04 UTC
- first fix done: 2026-11-28 06:35:30 UTC
- recovered (hold passed): 2026-11-28 06:36:38 UTC
- alert to recovered: 95 s
- closed: 2026-11-28 06:38:13 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 20 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 35.2%; shop-blue health probe passed (200)
- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopErrorRateHigh, ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] set degraded_mode to off: listed in the runbook of ShopLatencyHigh; degraded_mode is on; payments up for the last minute: yes, probe now: ok
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] Green (the new version, active since the blue->green deploy) is returning 5xx on checkout; blue, the previous version, shows no errors. (E8, E5, E22)
- [INFERRED, part untrusted: E23] The 5xx errors on green are a code fault (KeyError 'currency' in pricing.apply_discount on /checkout) introduced by the new version; the log text itself is untrusted and only supports this when read with the metrics. (E23)
- [CONFIRMED] Payments is failing its health probe with timeouts and is slow for both shop colors, which keeps checkout latency high even on blue after the switch back. (E30, E32, E33)

## Ruled out

- Payments is not the cause of the errors: payments error rate on green is zero and payments reports up, so degraded_mode is not the right fix even though the payments probe fails.: ruled out, "payments_error_rate: blue=0, green=0" (E15)
- Memory, log volume and the 4xx path are ruled out: memory ratios are about 0.21 on both colors, the log volume is 0.3% full, and 4xx is zero.: ruled out, "memory_ratio: blue=0.2073, green=0.2086" (E12)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0613 for 9 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-28 06:35:09 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 06:35:09 UTC alert_attached: ShopLatencyHigh
- 2026-11-28 06:35:24 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-28 06:35:26 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:35:26 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 06:35:30 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 06:35:44 UTC proposal: NO_ACTION (differs from the rules table)
- 2026-11-28 06:35:44 UTC escalation: to claude-sonnet-5-5 on the model proposes NO_ACTION; the rules table's concrete answer is a fix with every precondition met; the evidence contradicts nothing to fix: customer impact is impact
- 2026-11-28 06:35:58 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 06:36:04 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:36:04 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments fails its health probe)
- 2026-11-28 06:36:08 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 06:36:09 UTC resolved_alert
- 2026-11-28 06:36:18 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 06:36:18 UTC decision: NO_ACTION - the model: Both fixes ran: traffic is back on blue and degraded mode is on while payments is failing. No other fix condition holds, so code should verify customer recovery. Payments itself still needs a person to look at it.
- 2026-11-28 06:36:38 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 06:36:38 UTC outcome: HOLDING
- 2026-11-28 06:36:39 UTC page: fyi
- 2026-11-28 06:36:39 UTC holding
- 2026-11-28 06:36:49 UTC resolved_alert
- 2026-11-28 06:38:12 UTC decision: ACT - set_flag:degraded_mode=off: every precondition met (payments healthy for a full minute after this alert resolved)
- 2026-11-28 06:38:12 UTC op_result: set degraded_mode to off -> refused
- 2026-11-28 06:38:13 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
