# Incident inc-20261128-000627-94ea: RESOLVED

**ShopLatencyHigh: fixed but running with a safety switch on (set degraded_mode to on)**

What I need from you: nothing, this is for your information.

Cause: dependency_slow on payments

## Times

- opened: 2026-11-28 00:06:27 UTC
- alert began: 2026-11-28 00:06:24 UTC
- first fix done: 2026-11-28 00:06:53 UTC
- recovered (hold passed): 2026-11-28 00:07:43 UTC
- alert to recovered: 79 s
- closed: 2026-11-28 00:09:18 UTC

## Findings

- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_checkout_p95_s 0.0475, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The payments service is failing its health probe and is slow (p95 above 1 s), which is what drives checkout latency on the active blue color. (E4, E14)
- [ONE SOURCE] Customers see slow checkout: the client-side checkout p95 is above 1 s, although the client success ratio is still at 1. (E18, E17)
- [ONE SOURCE] The 500 errors in shop-green's logs are on the inactive color and do not reach customers; they are not the cause of the blue latency alert. (E22, E3)
- [ONE SOURCE] After degraded_mode was turned on, customer checkout p95 is still just above 1 s and payments still fails its probe; no other fix's condition holds, so the remaining latency is most likely the 30-second window of pre-fix requests. (E27, E29, E25)

## Ruled out

- set degraded_mode to off: ruled out, degraded_mode is off (platform)
- A bad deploy caused the latency: no deploy was recorded in the last 30 minutes and blue has no 5xx errors.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- Memory pressure or a full log volume is not the cause: blue memory is at 0.21 and the log volume is at 0.005737 of capacity.: ruled out, "memory_ratio: blue=0.21" (E12)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0037 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 00:06:27 UTC incident_opened: ShopLatencyHigh
- 2026-11-28 00:06:43 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 00:06:49 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 00:06:49 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments is slow or fails its health probe (a timeout counts as failing))
- 2026-11-28 00:06:53 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 00:07:10 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 00:07:10 UTC decision: NO_ACTION - the model: degraded_mode is already on, which is the runbook fix for the failing payments probe, and no other fix's condition holds (no deploy, memory and log volume are fine). Client success stays at 1, and the remaining slow checkout reading is likely requests from before the fix; code should verify recovery on customer numbers.
- 2026-11-28 00:07:27 UTC resolved_alert
- 2026-11-28 00:07:43 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 00:07:43 UTC outcome: HOLDING
- 2026-11-28 00:07:43 UTC page: fyi
- 2026-11-28 00:07:43 UTC holding
- 2026-11-28 00:09:18 UTC decision: NO_ACTION - set_flag:degraded_mode=off: already in place
- 2026-11-28 00:09:18 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
