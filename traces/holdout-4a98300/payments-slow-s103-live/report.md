# Incident inc-20261130-094728-7d5e: RESOLVED

**ShopLatencyHigh on shop: fixed; flag_degraded_on is off again (switch shop to flag_degraded_on, switch shop to flag_degraded_off)**

What I need from you: nothing, this is for your information.

Cause: dependency_slow on payments

## Times

- opened: 2026-11-30 09:47:28 UTC
- alert began: 2026-11-30 09:47:24 UTC
- first fix done: 2026-11-30 09:48:00 UTC
- recovered (hold passed): 2026-11-30 09:48:54 UTC
- alert to recovered: 91 s
- closed: 2026-11-30 09:50:32 UTC

## Findings

- [CONFIRMED] switch shop to flag_degraded_on: the setup file lists flag_degraded_on for ShopLatencyHigh on shop; shop is a declared target of flag_degraded_on; the action runner carries it out; shop.flag_degraded_mode_on is 0; payments.probe_1s is 0; not yet in that state (shop.flag_degraded_mode_on is 0)
- [CONFIRMED] switch shop to flag_degraded_off: the setup file lists flag_degraded_off for ShopLatencyHigh on shop; shop is a declared target of flag_degraded_off; the action runner carries it out; shop.flag_degraded_mode_on is 1; payments.up_min_1m is 1; payments.probe_1s is 1; not yet in that state (shop.flag_degraded_mode_on is 1)
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [ONE SOURCE] Payments is failing its health probe while shop is slow for customers, so checkout p95 and success ratio are below the impact lines. (E14, E4)

## Ruled out

- A bad deploy is not the cause: shop 5xx errors are zero.: ruled out, "shop.error_ratio_5xx 0" (E5)
- Memory pressure is not the cause: shop-blue memory is not high.: ruled out, "shop-blue.memory_high 0" (E7)
- A full log volume is not the cause: the log volume is far below the 85 % line.: ruled out, "log volume 0.002808 used" (E22)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0029 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 09:47:28 UTC incident_opened: ShopLatencyHigh
- 2026-11-30 09:47:46 UTC proposal: switch shop to flag_degraded_on (agrees with the rules table)
- 2026-11-30 09:47:57 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 09:47:57 UTC decision: ACT - flag_degraded_on: proposed by the model, every precondition met (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0)
- 2026-11-30 09:48:00 UTC op_result: switch shop to flag_degraded_on -> done
- 2026-11-30 09:48:12 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 09:48:12 UTC decision: NO_ACTION - the model: Degraded mode is on and client success is back to 0.9967. Checkout p95 is still 1.95 s, which is likely the rolling window still holding pre-fix requests; no other fix's condition holds (no 5xx, memory not high, logs far from full, payments probe still failing so flag_degraded_off does not apply).
- 2026-11-30 09:48:38 UTC resolved_alert
- 2026-11-30 09:48:54 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 09:48:54 UTC outcome: HOLDING
- 2026-11-30 09:48:55 UTC page: fyi
- 2026-11-30 09:48:55 UTC holding
- 2026-11-30 09:50:31 UTC decision: ACT - flag_degraded_off: every precondition met (shop.flag_degraded_mode_on == 1; payments.up_min_1m >= 1; payments.probe_1s == 1)
- 2026-11-30 09:50:32 UTC op_result: switch shop to flag_degraded_off -> done
- 2026-11-30 09:50:32 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
