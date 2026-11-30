# Incident inc-20261130-093823-a170: RESOLVED

**ShopMemoryHigh on shop: fixed (restart shop-blue); every recovery line held**

What I need from you: nothing, this is for your information.

A restart clears what the process held; if it fails again, the cause is still there.

Cause: memory_leak on shop

## Times

- opened: 2026-11-30 09:38:23 UTC
- alert began: 2026-11-30 09:38:19 UTC
- first fix done: 2026-11-30 09:38:43 UTC
- recovered (hold passed): 2026-11-30 09:39:34 UTC
- alert to recovered: 75 s
- closed: 2026-11-30 09:39:34 UTC

## Findings

- [CONFIRMED] restart shop-blue: the setup file lists restart_service for ShopMemoryHigh on shop-blue; shop-blue resolves on its platform; shop-blue.memory_high is 1; fewer than 3 starts in 10 minutes (shop-blue.starts_10m is 0); shop-blue declares no dependency; the platform is not changing shop-blue
- [CONFIRMED] recovery check: recovered, every recovery line held for 22 s (shop.memory_used_ratio 0.284393310546875, client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] shop-blue is over its memory limit and the memory condition for a restart holds. (E7, E5, E1)
- [ONE SOURCE] Customers are fine: success ratio and checkout latency are within the impact lines, so the memory alert is not a customer outage. (E4)
- [ONE SOURCE, part untrusted: E16] flag_recommendations_off is not the first step: no clockbot restart of shop is recorded in the last hour, so its restart-count condition is not shown to hold; the runbook's restart path applies first. (E9, E16)

## Ruled out

- switch shop to flag_recommendations_off: ruled out, shop.clockbot_restarts_1h is 0 (job_log)
- A bad release on shop is not the cause: no 5xx errors on the serving version, so switch_back does not apply.: ruled out, "shop.error_ratio_5xx 0" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0034 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 09:38:23 UTC incident_opened: ShopMemoryHigh
- 2026-11-30 09:38:37 UTC proposal: restart shop-blue (agrees with the rules table)
- 2026-11-30 09:38:40 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 09:38:40 UTC decision: ACT - restart_service:shop-blue: proposed by the model, every precondition met (shop-blue.memory_high == 1)
- 2026-11-30 09:38:43 UTC op_result: restart shop-blue -> done
- 2026-11-30 09:38:53 UTC resolved_alert
- 2026-11-30 09:38:55 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 09:38:55 UTC decision: NO_ACTION - the model: The restart cleared shop-blue's memory_high (now 0, memory ratio 0.21), and no other fix's condition holds. The success ratio of 0.88 right after the restart is a rolling figure that still counts pre-restart requests, so code should verify recovery on customer impact.
- 2026-11-30 09:39:34 UTC verify_result: RECOVERED - every recovery line held for 22 s
- 2026-11-30 09:39:34 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
