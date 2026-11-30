# Incident inc-20261130-125649-8835: HANDOVER

**ShopLatencyHigh on shop: still firing, handed over: switch shop to flag_degraded_off did not complete (a precondition is not met) (tried: switch shop to flag_degraded_on)**

What I need from you: your turn. switch shop to flag_degraded_off did not complete (a precondition is not met)

Cause: dependency_slow on payments

## Times

- opened: 2026-11-30 12:56:49 UTC
- alert began: 2026-11-30 12:56:44 UTC
- first fix done: 2026-11-30 12:57:10 UTC
- recovered (hold passed): 2026-11-30 12:58:08 UTC
- alert to recovered: 85 s
- closed: 2026-11-30 12:59:42 UTC

## Findings

- [CONFIRMED] switch shop to flag_degraded_on: the setup file lists flag_degraded_on for ShopLatencyHigh on shop; shop is a declared target of flag_degraded_on; the action runner carries it out; shop.flag_degraded_mode_on is 0; payments.probe_1s is 0; not yet in that state (shop.flag_degraded_mode_on is 0)
- [CONFIRMED] switch shop to flag_degraded_off: the setup file lists flag_degraded_off for ShopLatencyHigh on shop; shop is a declared target of flag_degraded_off; the action runner carries it out; shop.flag_degraded_mode_on is 1; payments.up_min_1m is 1; payments.probe_1s is 1; not yet in that state (shop.flag_degraded_mode_on is 1)
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [ONE SOURCE] Customer impact is real: checkout p95 is above 1 s and success ratio is below 0.99. (E4)
- [ONE SOURCE] The slowness comes from the payments dependency: the payments health probe is failing while shop itself answers, and payments latency is about 1.7 s. (E14)
- [ONE SOURCE] Degraded mode is not yet on, so the shop is still calling payments directly. (E5)
- [ONE SOURCE] After flag_degraded_on, client success is back to 1 while checkout p95 is still about 1.95 s; the p95 is a rolling rate and no other fix's condition holds. (E26, E36)

## Ruled out

- A bad release is ruled out: no 5xx errors on shop, so switch_back is not indicated.: ruled out, "shop.error_ratio_5xx 0" (E5)
- Memory is ruled out as the cause: memory_high is 0 on both colors and the shop's memory use is low.: ruled out, "shop.memory_high 0" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0034 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 12:56:49 UTC incident_opened: ShopLatencyHigh
- 2026-11-30 12:57:02 UTC proposal: switch shop to flag_degraded_on (agrees with the rules table)
- 2026-11-30 12:57:08 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 12:57:08 UTC decision: ACT - flag_degraded_on: proposed by the model, every precondition met (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0)
- 2026-11-30 12:57:10 UTC op_result: switch shop to flag_degraded_on -> done
- 2026-11-30 12:57:24 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 12:57:24 UTC decision: NO_ACTION - the model: Degraded mode is on and client success is back to 1. Checkout p95 is still about 1.95 s, which is a rolling figure from before the fix; flag_degraded_off cannot run because the payments probe is still failing, and no other fix's condition holds.
- 2026-11-30 12:57:49 UTC resolved_alert
- 2026-11-30 12:58:08 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 12:58:08 UTC outcome: HOLDING
- 2026-11-30 12:58:08 UTC page: fyi
- 2026-11-30 12:58:09 UTC holding
- 2026-11-30 12:59:42 UTC decision: ACT - flag_degraded_off: every precondition met (shop.flag_degraded_mode_on == 1; payments.up_min_1m >= 1; payments.probe_1s == 1)
- 2026-11-30 12:59:42 UTC op_result: switch shop to flag_degraded_off -> refused
- 2026-11-30 12:59:42 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
