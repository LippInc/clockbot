# Incident inc-20261130-092644-3149: RESOLVED

**ShopLatencyHigh on shop: fixed; flag_degraded_on is off again (switch shop to flag_degraded_on, switch shop to flag_degraded_off)**

What I need from you: nothing, this is for your information.

Cause: dependency_slow on payments

## Times

- opened: 2026-11-30 09:26:44 UTC
- alert began: 2026-11-30 09:26:39 UTC
- first fix done: 2026-11-30 09:27:07 UTC
- recovered (hold passed): 2026-11-30 09:28:05 UTC
- alert to recovered: 86 s
- closed: 2026-11-30 09:29:40 UTC

## Findings

- [CONFIRMED] switch shop to flag_degraded_on: the setup file lists flag_degraded_on for ShopLatencyHigh on shop; shop is a declared target of flag_degraded_on; the action runner carries it out; shop.flag_degraded_mode_on is 0; payments.probe_1s is 0; not yet in that state (shop.flag_degraded_mode_on is 0)
- [CONFIRMED] switch shop to flag_degraded_off: the setup file lists flag_degraded_off for ShopLatencyHigh on shop; shop is a declared target of flag_degraded_off; the action runner carries it out; shop.flag_degraded_mode_on is 1; payments.up_min_1m is 1; payments.probe_1s is 1; not yet in that state (shop.flag_degraded_mode_on is 1)
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] Checkout latency is high because payments is slow and its health probe is failing, so the shop is waiting on payments. (E4, E13, E14)
- [ONE SOURCE] Payments' up_min_1m reads 1 while its probe reads 0, a mixed signal; the degraded-mode precondition on payments.probe_1s is met, but this is only the last-second probe. (E13, E14)

## Ruled out

- The shop's own errors are not the cause: the 5xx ratio is zero and there is no earlier release to roll back to.: ruled out, "shop.error_ratio_5xx 0" (E5)
- Memory pressure is not the cause: no container reports high memory, so a restart is not indicated.: ruled out, "shop-blue.memory_high 0" (E7)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0029 for 3 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 09:26:44 UTC incident_opened: ShopLatencyHigh
- 2026-11-30 09:26:58 UTC proposal: switch shop to flag_degraded_on (agrees with the rules table)
- 2026-11-30 09:27:04 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 09:27:04 UTC decision: ACT - flag_degraded_on: proposed by the model, every precondition met (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0)
- 2026-11-30 09:27:07 UTC op_result: switch shop to flag_degraded_on -> done
- 2026-11-30 09:27:18 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 09:27:18 UTC decision: NO_ACTION - the model: Degraded mode is now on, as the runbook prescribes. The other fixes do not apply: no 5xx errors, no memory pressure, and the log level is already info with negligible log volume. Checkout p95 is still near 1.9 s, but the reading is a rolling rate that still includes requests from before the fix, so code should verify recovery.
- 2026-11-30 09:27:44 UTC resolved_alert
- 2026-11-30 09:28:05 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 09:28:05 UTC outcome: HOLDING
- 2026-11-30 09:28:05 UTC page: fyi
- 2026-11-30 09:28:05 UTC holding
- 2026-11-30 09:29:40 UTC decision: ACT - flag_degraded_off: every precondition met (shop.flag_degraded_mode_on == 1; payments.up_min_1m >= 1; payments.probe_1s == 1)
- 2026-11-30 09:29:40 UTC op_result: switch shop to flag_degraded_off -> done
- 2026-11-30 09:29:40 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
