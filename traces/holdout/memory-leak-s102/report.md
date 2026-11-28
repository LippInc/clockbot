# Incident inc-20261127-232053-1dd0: RESOLVED

**ShopMemoryHigh: fixed (restart shop-blue); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: memory_leak on shop

## Times

- opened: 2026-11-27 23:20:53 UTC
- alert began: 2026-11-27 23:20:49 UTC
- first fix done: 2026-11-27 23:21:07 UTC
- recovered (hold passed): 2026-11-27 23:21:54 UTC
- alert to recovered: 65 s
- closed: 2026-11-27 23:21:54 UTC

## Findings

- [ONE SOURCE] restart shop-blue: listed in the runbook of ShopMemoryHigh; shop-blue memory at 82% of its limit
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (active_memory_ratio 0.2442779541015625, client_success_ratio 1.0, active_liveness 1.0)
- [ONE SOURCE] shop-blue (the active color) is using more than 80% of its memory limit and still growing, which is the ShopMemoryHigh condition. (E12, E13)
- [ONE SOURCE] Customers are not affected right now: blue has no 5xx errors, the client success ratio is 1 and client checkout p95 is under 1 s. The KeyError 500s are on the idle green color (0.18 req/s), not the active one. (E8, E17, E18, E22)
- [ONE SOURCE] After the restart, shop-blue memory fell to about 21% of its limit and its health probe passes, so the memory condition no longer holds. (E27, E28)

## Ruled out

- set recommendations to off: ruled out, no restart of shop-blue in the last hour (ops job log)
- A bad deploy caused the blue memory growth: no deploy in the ledger, so this is ruled out.: ruled out, "no entries" (E5)
- The log volume is not the problem, so compress_logs and log level changes do not apply.: ruled out, "0.01245 used of 33554432 bytes" (E6)
- The recommendations-off fix does not apply, because blue has not been restarted in the last hour, so this is not memory returning within an hour of a restart.: ruled out, "ops in the last hour: none" (E7)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0032 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:20:53 UTC incident_opened: ShopMemoryHigh
- 2026-11-27 23:21:04 UTC proposal: restart shop-blue (agrees with the rules table)
- 2026-11-27 23:21:05 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:21:05 UTC decision: ACT - restart_service:shop-blue: proposed by the model, every precondition met (memory over 80 % of the limit, or over 60 % and growing)
- 2026-11-27 23:21:07 UTC op_result: restart shop-blue -> done
- 2026-11-27 23:21:13 UTC resolved_alert
- 2026-11-27 23:21:19 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:21:19 UTC decision: NO_ACTION - the model: The shop-blue restart brought memory down to about 21% of its limit and its probe passes. No other fix's condition holds: the 5xx errors are on idle green, and the log volume is low.
- 2026-11-27 23:21:54 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 23:21:54 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
