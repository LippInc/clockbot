# Incident inc-20261127-235113-d6fb: RESOLVED

**ShopErrorRateHigh: fixed (switch traffic back to the previous version); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-27 23:51:13 UTC
- alert began: 2026-11-27 23:51:09 UTC
- first fix done: 2026-11-27 23:51:30 UTC
- recovered (hold passed): 2026-11-27 23:52:19 UTC
- alert to recovered: 70 s
- closed: 2026-11-27 23:52:19 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 19 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 40.1%; shop-blue health probe passed (200)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The green (v2) deploy made the checkout path fail: 5xx errors are on green only, and the deploy by deploy-bot blue->green came right before the alert. (E8, E5, E22)
- [ONE SOURCE] The previous version (blue) is healthy: no 5xx errors and its probe answers, so switching back is safe. (E8, E4)

## Ruled out

- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- Payments is not the cause: it answers its probe and shows no errors, so degraded mode is not the right fix.: ruled out, "payments_up: all=1" (E19)
- Log volume and memory are not the cause: the log volume is nearly empty and memory is flat.: ruled out, "log_volume_ratio: blue=0.002808, green=0.003052" (E16)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0029 for 3 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:51:13 UTC incident_opened: ShopErrorRateHigh
- 2026-11-27 23:51:24 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-27 23:51:26 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:51:26 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-27 23:51:30 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-27 23:51:42 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:51:42 UTC decision: NO_ACTION - the model: The switch back to blue (v1) ran and the flags now show blue active. No other fix's condition holds: payments is up, log volume is low and memory is flat. Customer success ratio may still reflect pre-switch requests for about 30 s, so code should verify recovery.
- 2026-11-27 23:52:02 UTC resolved_alert
- 2026-11-27 23:52:19 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 23:52:19 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
