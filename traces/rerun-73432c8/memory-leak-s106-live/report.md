# Incident inc-20261130-124739-ae47: RESOLVED

**ShopMemoryHigh on shop: fixed (restart shop-blue); every recovery line held**

What I need from you: nothing, this is for your information.

A restart clears what the process held; if it fails again, the cause is still there.

Cause: memory_leak on shop

## Times

- opened: 2026-11-30 12:47:39 UTC
- alert began: 2026-11-30 12:47:34 UTC
- first fix done: 2026-11-30 12:48:00 UTC
- recovered (hold passed): 2026-11-30 12:48:54 UTC
- alert to recovered: 81 s
- closed: 2026-11-30 12:48:54 UTC

## Findings

- [CONFIRMED] restart shop-blue: the setup file lists restart_service for ShopMemoryHigh on shop-blue; shop-blue resolves on its platform; shop-blue.memory_high is 1; fewer than 3 starts in 10 minutes (shop-blue.starts_10m is 0); shop-blue declares no dependency; the platform is not changing shop-blue
- [CONFIRMED] recovery check: recovered, every recovery line held for 20 s (shop.memory_used_ratio 0.2865142822265625, client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [ONE SOURCE] shop-blue is over its memory threshold (memory_high set), the cause of the ShopMemoryHigh alert. (E7, E5)
- [ONE SOURCE] Customers are not impacted right now: success ratio is 1 and checkout p95 is well under 1 s. (E4)

## Ruled out

- switch shop to flag_recommendations_off: ruled out, shop.clockbot_restarts_1h is 0 (job_log)
- The KeyError 500s on shop-green do not reach customers: green serves no traffic and the shop 5xx ratio is zero, so switch_back is not warranted.: ruled out, "shop.error_ratio_5xx 0" (E5)
- Log volume and payments are not the cause here: logs are far below full and payments reports no errors.: ruled out, "shop.log_volume_ratio 0.005981" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0035 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 12:47:39 UTC incident_opened: ShopMemoryHigh
- 2026-11-30 12:47:54 UTC proposal: restart shop-blue (agrees with the rules table)
- 2026-11-30 12:47:58 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 12:47:58 UTC decision: ACT - restart_service:shop-blue: proposed by the model, every precondition met (shop-blue.memory_high == 1)
- 2026-11-30 12:48:00 UTC op_result: restart shop-blue -> done
- 2026-11-30 12:48:09 UTC resolved_alert
- 2026-11-30 12:48:12 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 12:48:12 UTC decision: NO_ACTION - the model: The restart cleared shop-blue's memory_high (now 0) and shop-blue answers its probe. The client success ratio dip to 0.98 is a rolling rate that still counts requests from before the restart, so code should confirm recovery. No other fix's condition holds: the shop 5xx ratio is 0, payments is healthy, and log volume is far below full.
- 2026-11-30 12:48:54 UTC verify_result: RECOVERED - every recovery line held for 20 s
- 2026-11-30 12:48:54 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
