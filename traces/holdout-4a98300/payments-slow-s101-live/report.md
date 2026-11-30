# Incident inc-20261130-084834-5936: RESOLVED

**ShopLatencyHigh on shop: fixed; flag_degraded_on is off again (switch shop to flag_degraded_on, switch shop to flag_degraded_off)**

What I need from you: nothing, this is for your information.

Cause: dependency_slow on payments

## Times

- opened: 2026-11-30 08:48:34 UTC
- alert began: 2026-11-30 08:48:29 UTC
- first fix done: 2026-11-30 08:48:59 UTC
- recovered (hold passed): 2026-11-30 08:49:59 UTC
- alert to recovered: 91 s
- closed: 2026-11-30 08:51:35 UTC

## Findings

- [CONFIRMED] switch shop to flag_degraded_on: the setup file lists flag_degraded_on for ShopLatencyHigh on shop; shop is a declared target of flag_degraded_on; the action runner carries it out; shop.flag_degraded_mode_on is 0; payments.probe_1s is 0; not yet in that state (shop.flag_degraded_mode_on is 0)
- [CONFIRMED] switch shop to flag_degraded_off: the setup file lists flag_degraded_off for ShopLatencyHigh on shop; shop is a declared target of flag_degraded_off; the action runner carries it out; shop.flag_degraded_mode_on is 1; payments.up_min_1m is 1; payments.probe_1s is 1; not yet in that state (shop.flag_degraded_mode_on is 1)
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [ONE SOURCE] Customers are hurt: checkout is slow and orders are failing to complete, and the shop's own checkout latency is above 1 s. (E4)
- [ONE SOURCE] The payments service is failing its health probe and responding slowly, which is the cause of the checkout slowness; degraded mode is not yet on. (E14, E5)

## Ruled out

- A bad deploy is not the cause: no 5xx errors are seen on shop.: ruled out, "shop.error_ratio_5xx 0" (E5)
- Memory exhaustion is not the cause: shop-blue and shop-green are not reporting high memory.: ruled out, "shop-blue.memory_high 0" (E7)
- A log-volume fault is not the cause: the log volume is far below its 85 percent limit.: ruled out, "shop.log_volume_ratio 0.001709" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0029 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 08:48:34 UTC incident_opened: ShopLatencyHigh
- 2026-11-30 08:48:47 UTC proposal: switch shop to flag_degraded_on (agrees with the rules table)
- 2026-11-30 08:48:56 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 08:48:56 UTC decision: ACT - flag_degraded_on: proposed by the model, every precondition met (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0)
- 2026-11-30 08:48:59 UTC op_result: switch shop to flag_degraded_on -> done
- 2026-11-30 08:49:10 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 08:49:10 UTC decision: NO_ACTION - the model: Degraded mode is now on and client success is back to 1. Checkout p95 is still reading about 1.9 s, which is a rolling figure that still counts requests from before the switch. No other fix's condition holds: degraded mode is already on, and flag_degraded_off needs the payments probe to be healthy, which it is not yet.
- 2026-11-30 08:49:34 UTC resolved_alert
- 2026-11-30 08:49:59 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 08:49:59 UTC outcome: HOLDING
- 2026-11-30 08:49:59 UTC page: fyi
- 2026-11-30 08:50:00 UTC holding
- 2026-11-30 08:51:34 UTC decision: ACT - flag_degraded_off: every precondition met (shop.flag_degraded_mode_on == 1; payments.up_min_1m >= 1; payments.probe_1s == 1)
- 2026-11-30 08:51:35 UTC op_result: switch shop to flag_degraded_off -> done
- 2026-11-30 08:51:35 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
