# Incident inc-20261128-065839-7844: HANDOVER

**ShopErrorRateHigh + ShopLatencyHigh: still down, handed over: switching degraded mode off did not complete (a precondition is not met) (tried: switch traffic back to the previous version, set degraded_mode to on)**

What I need from you: your turn. switching degraded mode off did not complete (a precondition is not met)

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 06:58:39 UTC
- alert began: 2026-11-28 06:58:34 UTC
- first fix done: 2026-11-28 06:59:04 UTC
- recovered (hold passed): 2026-11-28 07:00:14 UTC
- alert to recovered: 100 s
- closed: 2026-11-28 07:01:48 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 23 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 34.3%; shop-blue health probe passed (200)
- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopErrorRateHigh, ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] set degraded_mode to off: listed in the runbook of ShopLatencyHigh; degraded_mode is on; payments up for the last minute: yes, probe now: ok
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The 5xx errors come from the new green version (v2), which was deployed shortly before the alert, while the previous blue version is healthy. (E8, E5, E11)
- [UNVERIFIED] Green's failing checkout requests are 500 errors raised by a KeyError on 'currency' in the pricing code, which points to a code defect in the new version. (E22, E23)
- [ONE SOURCE] Payments is failing its health probe, which is a live dependency fault, so the shop should run in degraded mode to queue orders. (E30, E31, E4)

## Ruled out

- Payments failure is not the cause of the 5xx errors: payments reports no errors and is up, although its health probe failed and its latency is high on green.: ruled out, "payments_error_rate: blue=0, green=0" (E15)
- Log volume and memory are not the cause: the log volume and memory on green are both low.: ruled out, "log_volume_ratio: blue=0.003662, green=0.003296" (E16)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0061 for 10 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 06:58:39 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 06:58:39 UTC alert_attached: ShopLatencyHigh
- 2026-11-28 06:58:57 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-28 06:59:00 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:59:00 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 06:59:04 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 06:59:33 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 06:59:39 UTC resolved_alert
- 2026-11-28 06:59:39 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:59:39 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments fails its health probe)
- 2026-11-28 06:59:43 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 06:59:54 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 06:59:54 UTC decision: NO_ACTION - the model: Traffic is back on blue (v1), which passes its health probe, and degraded mode is now on for the failing payments service. No other fix's condition holds: logs and memory are low.
- 2026-11-28 07:00:14 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 07:00:14 UTC outcome: HOLDING
- 2026-11-28 07:00:14 UTC page: fyi
- 2026-11-28 07:00:14 UTC holding
- 2026-11-28 07:00:29 UTC resolved_alert
- 2026-11-28 07:01:48 UTC decision: ACT - set_flag:degraded_mode=off: every precondition met (payments healthy for a full minute after this alert resolved)
- 2026-11-28 07:01:48 UTC op_result: set degraded_mode to off -> refused
- 2026-11-28 07:01:48 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
