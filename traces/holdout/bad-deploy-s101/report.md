# Incident inc-20261127-225338-8a19: RESOLVED

**ShopErrorRateHigh: fixed (switch traffic back to the previous version); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-27 22:53:38 UTC
- alert began: 2026-11-27 22:53:34 UTC
- first fix done: 2026-11-27 22:54:07 UTC
- recovered (hold passed): 2026-11-27 22:54:54 UTC
- alert to recovered: 80 s
- closed: 2026-11-27 22:54:54 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 19 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 35.9%; shop-blue health probe passed (200)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The new green version (v2), deployed blue->green shortly before the alert, is returning 5xx errors on checkout and is the cause of the customer failures. (E8, E5, E22)
- [ONE SOURCE] The previous version (blue) is healthy with no 5xx errors and answers its health probe, so it is a safe switch target. (E8, E4)

## Ruled out

- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- Payments is not the cause: it answers its probe and shows no errors.: ruled out, "payments_up: all=1" (E19)
- Memory exhaustion and log volume are not the cause: memory is flat and the log volume is nearly empty.: ruled out, "0.003052 used of 33554432 bytes" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0038 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 22:53:38 UTC incident_opened: ShopErrorRateHigh
- 2026-11-27 22:53:59 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-27 22:54:03 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 22:54:03 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-27 22:54:07 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-27 22:54:19 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 22:54:19 UTC decision: NO_ACTION - the model: Traffic is now on blue (v1), the previous healthy version, and no other fix's condition holds: payments is up, memory is flat and the log volume is nearly empty. Customer success will be verified over the next 30 seconds, since the rolling rates still count pre-switch requests.
- 2026-11-27 22:54:38 UTC resolved_alert
- 2026-11-27 22:54:54 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 22:54:54 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
