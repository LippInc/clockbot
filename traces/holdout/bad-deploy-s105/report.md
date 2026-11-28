# Incident inc-20261128-000942-cf1a: RESOLVED

**ShopErrorRateHigh: fixed (switch traffic back to the previous version); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 00:09:42 UTC
- alert began: 2026-11-28 00:09:39 UTC
- first fix done: 2026-11-28 00:09:58 UTC
- recovered (hold passed): 2026-11-28 00:10:43 UTC
- alert to recovered: 65 s
- closed: 2026-11-28 00:10:43 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 19 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 43.4%; shop-blue health probe passed (200)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [ONE SOURCE] Customers are failing: green serves 5xx errors on checkout while blue serves none, and client success is about 0.55. (E8, E9, E17)
- [INFERRED] A bad deploy caused it: blue was switched to green at the deploy time, and green's errors began right after, consistent with the deploy's new version failing. (E5, E3, E22)
- [UNVERIFIED] Green's 500 errors come from a KeyError in pricing.apply_discount on /checkout, a code fault in the new version (log text is untrusted; the cause is only supported by it). (E23)

## Ruled out

- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- Payments is not the cause: payments answers its probe and shows no errors or slowness, so degraded_mode is not the fix.: ruled out, "payments_up: all=1" (E19)
- Log volume and memory are not the cause: the log volume is far below full and memory is flat or falling on both colors.: ruled out, "log_volume_ratio: blue=0.00293, green=0.003174" (E16)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0028 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 00:09:42 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 00:09:52 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-28 00:09:54 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 00:09:54 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 00:09:58 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 00:10:09 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 00:10:09 UTC decision: NO_ACTION - the model: The switch back ran and the active color is now blue (v1). No other fix's condition holds: payments is healthy, and log volume and memory are not elevated. Code will verify customer recovery over the next 30 seconds.
- 2026-11-28 00:10:32 UTC resolved_alert
- 2026-11-28 00:10:43 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 00:10:43 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
