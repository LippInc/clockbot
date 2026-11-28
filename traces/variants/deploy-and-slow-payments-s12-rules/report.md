# Incident inc-20261128-044809-18be: HOLDING

**ShopLatencyHigh + ShopErrorRateHigh: holding in degraded mode (set degraded_mode to on, switch traffic back to the previous version); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: dependency_slow on payments

## Times

- opened: 2026-11-28 04:48:09 UTC
- alert began: 2026-11-28 04:48:04 UTC
- first fix done: 2026-11-28 04:48:18 UTC
- recovered (hold passed): 2026-11-28 04:49:17 UTC
- alert to recovered: 73 s
- closed: 2026-11-28 04:49:17 UTC

## Findings

- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopErrorRateHigh, ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 22 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 33.9%; shop-blue health probe passed (200)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_checkout_p95_s 0.0475, client_success_ratio 1.0, active_liveness 1.0)

## Not checked

- nothing: every standard source answered

## Timeline

- 2026-11-28 04:48:09 UTC incident_opened: ShopLatencyHigh
- 2026-11-28 04:48:09 UTC alert_attached: ShopErrorRateHigh
- 2026-11-28 04:48:14 UTC decision: ACT - set_flag:degraded_mode=on: every precondition met (payments is slow or fails its health probe (a timeout counts as failing))
- 2026-11-28 04:48:18 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 04:48:26 UTC decision: ACT - switch_back: every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 04:48:30 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 04:48:38 UTC decision: NO_ACTION - no further fix is met; the verifier decides
- 2026-11-28 04:48:59 UTC resolved_alert
- 2026-11-28 04:49:09 UTC resolved_alert
- 2026-11-28 04:49:17 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 04:49:17 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
