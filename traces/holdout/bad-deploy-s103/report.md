# Incident inc-20261127-233223-86dd: RESOLVED

**ShopErrorRateHigh: fixed (switch traffic back to the previous version); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-27 23:32:23 UTC
- alert began: 2026-11-27 23:32:19 UTC
- first fix done: 2026-11-27 23:32:36 UTC
- recovered (hold passed): 2026-11-27 23:33:23 UTC
- alert to recovered: 64 s
- closed: 2026-11-27 23:33:23 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 18 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 44.8%; shop-blue health probe passed (200)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The new green version, deployed by deploy-bot shortly before the alert, is returning 5xx errors while the previous blue version is healthy. (E8, E5, E4)
- [ONE SOURCE] Customers are hurt: client success ratio is 0.5367, far below 0.99, so the alert reflects real impact. (E17)
- [UNVERIFIED] After the switch back, the router is on blue (v1) and no further fix's condition holds: payments is up, memory and logs are fine, and green is no longer receiving traffic. (E25, E26)

## Ruled out

- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- Payments is not the cause: payments is up and shows no errors.: ruled out, "payments_up: all=1" (E19)
- Memory pressure and log volume are not the cause: memory is flat and the log volume is nearly empty.: ruled out, "memory_ratio: blue=0.2085, green=0.208" (E12)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0031 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:32:23 UTC incident_opened: ShopErrorRateHigh
- 2026-11-27 23:32:31 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-27 23:32:32 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:32:32 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-27 23:32:36 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-27 23:32:53 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:32:53 UTC decision: NO_ACTION - the model: The switch back to blue has already run and the router now points at blue (v1). No other fix's condition holds, and code will verify customer recovery once the 30-second window clears.
- 2026-11-27 23:33:13 UTC resolved_alert
- 2026-11-27 23:33:23 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 23:33:23 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
