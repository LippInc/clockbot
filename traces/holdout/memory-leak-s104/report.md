# Incident inc-20261127-235747-fc65: RESOLVED

**ShopMemoryHigh: fixed (restart shop-blue); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: memory_leak on shop

## Times

- opened: 2026-11-27 23:57:47 UTC
- alert began: 2026-11-27 23:57:44 UTC
- first fix done: 2026-11-27 23:58:04 UTC
- recovered (hold passed): 2026-11-27 23:58:54 UTC
- alert to recovered: 71 s
- closed: 2026-11-27 23:58:54 UTC

## Findings

- [ONE SOURCE] restart shop-blue: listed in the runbook of ShopMemoryHigh; shop-blue memory at 85% of its limit
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (active_memory_ratio 0.2898406982421875, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] shop-blue (the active color) is using about 83% of its memory limit and growing, so the container needs a restart. (E12, E13, E1)
- [ONE SOURCE] shop-green has a checkout bug (KeyError 'currency' in pricing, 500s), but green is not the active color and customers are fine, so it is not the cause of this page. (E22, E3, E17)
- [INFERRED] After the restart shop-blue memory fell to about 22% of its limit, so the memory alert condition is cleared; growth is still positive, so the container should be watched. (E27, E28)

## Ruled out

- set recommendations to off: ruled out, no restart of shop-blue in the last hour (ops job log)
- Log volume is not the problem; the log volume is nearly empty, so the log fixes do not apply.: ruled out, "0.006348 used of 33554432 bytes" (E6)
- Payments is not the cause: payments is up and shows no errors, and the blue checkout latency is low.: ruled out, "payments_up: all=1" (E19)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0036 for 6 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:57:47 UTC incident_opened: ShopMemoryHigh
- 2026-11-27 23:58:00 UTC proposal: restart shop-blue (agrees with the rules table)
- 2026-11-27 23:58:02 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:58:02 UTC decision: ACT - restart_service:shop-blue: proposed by the model, every precondition met (memory over 80 % of the limit, or over 60 % and growing)
- 2026-11-27 23:58:04 UTC op_result: restart shop-blue -> done
- 2026-11-27 23:58:17 UTC resolved_alert
- 2026-11-27 23:58:18 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:58:18 UTC decision: NO_ACTION - the model: The restart brought shop-blue memory down to about 22% of its limit, so no fix condition holds now; the recommendations flag only applies if memory is high again within an hour of a restart. Memory is still growing slightly, so the container should be watched for a return.
- 2026-11-27 23:58:54 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 23:58:54 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
