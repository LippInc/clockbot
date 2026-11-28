# Incident inc-20261128-045639-09e3: HOLDING

**ShopErrorRateHigh + ShopLatencyHigh: holding in degraded mode (switch traffic back to the previous version, set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 04:56:39 UTC
- alert began: 2026-11-28 04:56:34 UTC
- first fix done: 2026-11-28 04:56:45 UTC
- recovered (hold passed): 2026-11-28 04:57:33 UTC
- alert to recovered: 59 s
- closed: 2026-11-28 04:57:33 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 22 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 23.1%; shop-blue health probe passed (200)
- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopErrorRateHigh, ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)

## Not checked

- nothing: every standard source answered

## Timeline

- 2026-11-28 04:56:39 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 04:56:39 UTC alert_attached: ShopLatencyHigh
- 2026-11-28 04:56:41 UTC decision: ACT - switch_back: every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 04:56:45 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 04:56:57 UTC decision: ACT - set_flag:degraded_mode=on: every precondition met (payments fails its health probe)
- 2026-11-28 04:57:00 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 04:57:08 UTC decision: NO_ACTION - no further fix is met; the verifier decides
- 2026-11-28 04:57:19 UTC resolved_alert
- 2026-11-28 04:57:33 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 04:57:33 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
