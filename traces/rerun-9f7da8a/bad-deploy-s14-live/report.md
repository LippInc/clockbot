# Incident inc-20261128-061229-8b23: RESOLVED

**ShopErrorRateHigh: fixed (switch traffic back to the previous version); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 06:12:29 UTC
- alert began: 2026-11-28 06:12:24 UTC
- first fix done: 2026-11-28 06:12:45 UTC
- recovered (hold passed): 2026-11-28 06:13:32 UTC
- alert to recovered: 69 s
- closed: 2026-11-28 06:13:32 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 22 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 20.7%; shop-blue health probe passed (200)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The green (v2) deploy is failing checkout with a KeyError on 'currency' in pricing.apply_discount, producing 5xx errors; blue, the previous version, is serving cleanly. (E8, E5, E22, E9)
- [ONE SOURCE] Customers are affected: client success ratio is 0.7767, below the 0.99 threshold, and client checkout p95 is within limits. (E17)

## Ruled out

- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- Payments is not the cause: payments is up and healthy, with no errors and normal latency, so degraded_mode is not indicated.: ruled out, "payments_up: all=1" (E19)
- Memory, log volume and recommendations are ruled out as the cause: memory and log volume are low on both colors and the errors are application exceptions.: ruled out, "log_volume_ratio: blue=0.006592, green=0.006226" (E16)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0026 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 06:12:29 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 06:12:39 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-28 06:12:40 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:12:40 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 06:12:45 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 06:12:58 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 06:12:58 UTC decision: NO_ACTION - the model: Traffic is now on blue (v1), the previous version, which had no errors. No other fix's condition holds: payments is up, memory and log volume are low, and the errors came from the green deploy. Code will verify customer recovery over the next 30 s.
- 2026-11-28 06:13:19 UTC resolved_alert
- 2026-11-28 06:13:32 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 06:13:32 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
