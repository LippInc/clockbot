# Incident inc-20261129-120017-0d5d: RESOLVED

**ShopMemoryHigh on shop: fixed (restart shop-blue); every recovery line held**

What I need from you: nothing, this is for your information.

A restart clears what the process held; if it fails again, the cause is still there.

Cause: memory_leak on shop

## Times

- opened: 2026-11-29 12:00:17 UTC
- alert began: 2026-11-29 12:00:14 UTC
- first fix done: 2026-11-29 12:00:42 UTC
- recovered (hold passed): 2026-11-29 12:01:37 UTC
- alert to recovered: 84 s
- closed: 2026-11-29 12:01:38 UTC

## Findings

- [CONFIRMED] restart shop-blue: the setup file lists restart_service for ShopMemoryHigh on shop-blue; shop-blue resolves on its platform; shop-blue.memory_high is 1; fewer than 3 starts in 10 minutes (shop-blue.starts_10m is 0); shop-blue declares no dependency; the platform is not changing shop-blue
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (shop.memory_used_ratio 0.2718963623046875, client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [ONE SOURCE] shop-blue memory is high, and it is the serving member, so the ShopMemoryHigh alert reflects a real memory condition on shop-blue. (E7, E5)
- [ONE SOURCE] Customers are not affected right now: success ratio is full and checkout latency is well under the 1 s limit. (E4)
- [ONE SOURCE] The 500 errors on shop-green (KeyError in checkout pricing) are not on the customer path; shop-green is not serving, so they are a separate issue and not the cause of this memory alert. (E11, E20)
- [UNVERIFIED] The flag_recommendations_off fix is not available yet: no clockbot restarts are recorded in the last hour, so the restart-first path applies. (E16)

## Ruled out

- switch shop to flag_recommendations_off: ruled out, shop.clockbot_restarts_1h is 0 (job_log)
- A bad deploy causing 5xx on shop is ruled out: the 5xx ratio is zero, so switch_back does not apply.: ruled out, "shop.error_ratio_5xx 0" (E5)
- The log volume is not the problem: it is about 1% full, so log compression is not needed.: ruled out, "log volume 0.01025 used of 33554432 bytes" (E22)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0038 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-29 12:00:17 UTC incident_opened: ShopMemoryHigh
- 2026-11-29 12:00:36 UTC proposal: restart shop-blue (agrees with the rules table)
- 2026-11-29 12:00:39 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-29 12:00:39 UTC decision: ACT - restart_service:shop-blue: proposed by the model, every precondition met (shop-blue.memory_high == 1)
- 2026-11-29 12:00:42 UTC op_result: restart shop-blue -> done
- 2026-11-29 12:00:47 UTC resolved_alert
- 2026-11-29 12:00:56 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-29 12:00:56 UTC decision: NO_ACTION - the model: The restart cleared the memory condition: shop-blue.memory_high is now 0 and memory used is 0.2094. No other fix's condition holds (5xx is 0, the log volume is about 1%, payments is up, and no degraded-mode condition applies). The 0.91 success ratio is a rolling rate that still counts requests from before the restart, so code should verify recovery on impact.
- 2026-11-29 12:01:37 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-29 12:01:38 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
