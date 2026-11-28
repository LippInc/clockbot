# Incident inc-20261127-234758-2edc: RESOLVED

**ShopLatencyHigh: fixed but running with a safety switch on (set degraded_mode to on)**

What I need from you: nothing, this is for your information.

Cause: dependency_slow on payments

## Times

- opened: 2026-11-27 23:47:58 UTC
- alert began: 2026-11-27 23:47:54 UTC
- first fix done: 2026-11-27 23:48:25 UTC
- recovered (hold passed): 2026-11-27 23:49:13 UTC
- alert to recovered: 80 s
- closed: 2026-11-27 23:50:49 UTC

## Findings

- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_checkout_p95_s 0.0475, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] Checkout latency is high because the payments service is slow and fails its health probe, while the active blue color serves the customers. (E4, E14, E11)
- [ONE SOURCE] Customers are affected now: client success ratio is below 0.99 and client checkout p95 is above 1 s. (E17, E18)
- [ONE SOURCE] Green has 500 errors in its logs, but green is not the active color and carries almost no traffic, so it is not the source of the checkout latency. Not verified further. (E22, E10)

## Ruled out

- set degraded_mode to off: ruled out, degraded_mode is off (platform)
- A bad deploy is not the cause: the deploy ledger shows no recent deploys, so switch_back does not fit.: ruled out, "no entries" (E5)
- Memory pressure in the active blue container is not the cause: memory ratio is low and growth is small, so no restart is indicated.: ruled out, "memory_ratio: blue=0.2114" (E12)
- Log volume is not the cause: the log volume is far below full and there are no rotated files to compress.: ruled out, "0.002563 used of 33554432 bytes" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0032 for 3 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:47:58 UTC incident_opened: ShopLatencyHigh
- 2026-11-27 23:48:14 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-27 23:48:21 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:48:21 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments is slow or fails its health probe (a timeout counts as failing))
- 2026-11-27 23:48:25 UTC op_result: set degraded_mode to on -> done
- 2026-11-27 23:48:41 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:48:41 UTC decision: NO_ACTION - the model: Degraded mode is now on, as the runbook allows for slow payments. No other fix's condition holds: the log volume is far from full, memory is low, and there was no deploy. Customer numbers from before the fix may still show in the 30-second window, so code should check recovery.
- 2026-11-27 23:49:08 UTC resolved_alert
- 2026-11-27 23:49:13 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 23:49:13 UTC outcome: HOLDING
- 2026-11-27 23:49:13 UTC page: fyi
- 2026-11-27 23:49:13 UTC holding
- 2026-11-27 23:50:49 UTC decision: NO_ACTION - set_flag:degraded_mode=off: already in place
- 2026-11-27 23:50:49 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
