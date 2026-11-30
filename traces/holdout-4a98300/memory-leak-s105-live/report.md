# Incident inc-20261130-101953-9bd0: RESOLVED

**ShopMemoryHigh on shop: fixed (restart shop-blue); every recovery line held**

What I need from you: nothing, this is for your information.

A restart clears what the process held; if it fails again, the cause is still there.

Cause: memory_leak on shop

## Times

- opened: 2026-11-30 10:19:53 UTC
- alert began: 2026-11-30 10:19:49 UTC
- first fix done: 2026-11-30 10:20:11 UTC
- recovered (hold passed): 2026-11-30 10:21:02 UTC
- alert to recovered: 73 s
- closed: 2026-11-30 10:21:02 UTC

## Findings

- [CONFIRMED] restart shop-blue: the setup file lists restart_service for ShopMemoryHigh on shop-blue; shop-blue resolves on its platform; shop-blue.memory_high is 1; fewer than 3 starts in 10 minutes (shop-blue.starts_10m is 0); shop-blue declares no dependency; the platform is not changing shop-blue
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (shop.memory_used_ratio 0.2836151123046875, client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [ONE SOURCE] shop-blue is over its memory limit and growing, which is the cause of the ShopMemoryHigh alert. (E7, E5)
- [ONE SOURCE] Customers are fine: success ratio is 1 and checkout p95 is well under 1 s, so the impact lines hold. (E4)
- [ONE SOURCE] flag_recommendations_off is not yet the right step: no clockbot restart has happened in the last hour (restarts 0), so its runbook condition is not met. (E26)
- [INFERRED] After the shop-blue restart, shop memory is no longer high and customers are still fine, so no further fix is needed. (E28, E42)

## Ruled out

- switch shop to flag_recommendations_off: ruled out, shop.clockbot_restarts_1h is 0 (job_log)
- The 500 errors on shop-green (KeyError 'currency' in checkout) are not customer-facing and do not justify switch_back: shop serves through shop-blue and its 5xx ratio is 0.: ruled out, "shop.error_ratio_5xx 0" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0041 for 7 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 10:19:53 UTC incident_opened: ShopMemoryHigh
- 2026-11-30 10:20:07 UTC proposal: restart shop-blue (agrees with the rules table)
- 2026-11-30 10:20:09 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 10:20:09 UTC decision: ACT - restart_service:shop-blue: proposed by the model, every precondition met (shop-blue.memory_high == 1)
- 2026-11-30 10:20:11 UTC op_result: restart shop-blue -> done
- 2026-11-30 10:20:23 UTC resolved_alert
- 2026-11-30 10:20:27 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 10:20:27 UTC decision: NO_ACTION - the model: The shop-blue restart ran, shop memory is no longer high, and customers are unaffected (success ratio 1, checkout p95 about 0.05 s). flag_recommendations_off is no longer needed because its memory condition is now not met. The one-off probe failure on shop-blue right after the restart is not a reason to act again.
- 2026-11-30 10:21:02 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 10:21:02 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
