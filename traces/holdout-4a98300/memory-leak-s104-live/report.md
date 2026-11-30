# Incident inc-20261130-095828-68b6: RESOLVED

**ShopMemoryHigh on shop: fixed (restart shop-blue); every recovery line held**

What I need from you: nothing, this is for your information.

A restart clears what the process held; if it fails again, the cause is still there.

Cause: memory_leak on shop

## Times

- opened: 2026-11-30 09:58:28 UTC
- alert began: 2026-11-30 09:58:24 UTC
- first fix done: 2026-11-30 09:58:50 UTC
- recovered (hold passed): 2026-11-30 09:59:42 UTC
- alert to recovered: 79 s
- closed: 2026-11-30 09:59:42 UTC

## Findings

- [CONFIRMED] restart shop-blue: the setup file lists restart_service for ShopMemoryHigh on shop-blue; shop-blue resolves on its platform; shop-blue.memory_high is 1; fewer than 3 starts in 10 minutes (shop-blue.starts_10m is 0); shop-blue declares no dependency; the platform is not changing shop-blue
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (shop.memory_used_ratio 0.2913970947265625, client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [ONE SOURCE] shop-blue (the member shop serves now) is above its memory threshold, which is the ShopMemoryHigh alert's cause. (E7, E5)
- [UNVERIFIED] The recommendations memory leak fix is not applicable now: no clockbot restarts in the last hour is recorded, so its restart-count condition is not met. (E16)
- [ONE SOURCE] Customers are fine: client success ratio is 1 and checkout p95 is under 1 s, so no customer impact is seen. (E4)
- [INFERRED] After the shop-blue restart the shop memory_high reading is back to 0 and the alert has resolved, so the flag_recommendations_off fix is not applicable now (its memory-high condition is not met). Memory growth continues and may re-alert. (E40)

## Ruled out

- switch shop to flag_recommendations_off: ruled out, shop.clockbot_restarts_1h is 0 (job_log)
- A bad deploy (switch_back) is ruled out: shop 5xx errors are zero and shop-blue serves only 200s.: ruled out, "shop.error_ratio_5xx 0" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0041 for 6 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 09:58:28 UTC incident_opened: ShopMemoryHigh
- 2026-11-30 09:58:45 UTC proposal: restart shop-blue (agrees with the rules table)
- 2026-11-30 09:58:48 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 09:58:48 UTC decision: ACT - restart_service:shop-blue: proposed by the model, every precondition met (shop-blue.memory_high == 1)
- 2026-11-30 09:58:50 UTC op_result: restart shop-blue -> done
- 2026-11-30 09:58:58 UTC resolved_alert
- 2026-11-30 09:59:09 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 09:59:09 UTC decision: NO_ACTION - the model: The restart of shop-blue ran; the shop memory-high check now reads 0 and the alert has resolved, so flag_recommendations_off does not apply now. Memory is still growing, so the alert may return; the next step then would be the recommendations flag, not another restart.
- 2026-11-30 09:59:42 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 09:59:42 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
