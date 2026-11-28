# Incident inc-20261128-072039-5caa: RESOLVED

**ShopErrorRateHigh: fixed (switch traffic back to the previous version); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 07:20:39 UTC
- alert began: 2026-11-28 07:20:34 UTC
- first fix done: 2026-11-28 07:21:01 UTC
- recovered (hold passed): 2026-11-28 07:21:48 UTC
- alert to recovered: 74 s
- closed: 2026-11-28 07:21:48 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 22 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 33.6%; shop-blue health probe passed (200)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] A deploy moved traffic from blue to green (the new version) about 20 seconds before the alert fired. (E5, E3)
- [CONFIRMED] The new green version returns 5xx on checkout at a rate of about 34%, which breaks the client success ratio (0.6567). (E8, E22, E17)
- [ONE SOURCE] The previous version (blue) is healthy: its health probe answers 200 and its recent logs show only 200 responses. It is idle, so this is a health check, not customer traffic. (E4, E20)
- [INFERRED] The green 5xx errors are a KeyError on 'currency' in pricing.apply_discount, raised on /checkout since the deploy, which points to a bad new version.

## Ruled out

- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- The errors are a payments outage: payments is up, and the shop's calls to it are fast and error-free, so degraded mode does not apply.: ruled out, "payments_up: all=1" (E19)
- Log volume and memory are not the cause: the log volume is nearly empty and memory is flat or falling.: ruled out, "log volume 0.006104 used of 33554432 bytes" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0036 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 07:20:39 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 07:20:54 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-28 07:20:57 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 07:20:57 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 07:21:01 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 07:21:14 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 07:21:14 UTC decision: NO_ACTION - the model: The switch back to blue ran and the flags now show blue (v1) as active. The log volume is still far below the 85 % limit, and no other fix's condition holds, so nothing more is needed; code will verify customer recovery.
- 2026-11-28 07:21:39 UTC resolved_alert
- 2026-11-28 07:21:48 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 07:21:48 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
