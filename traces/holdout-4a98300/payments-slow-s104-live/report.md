# Incident inc-20261130-100758-3c5c: HOLDING

**ShopLatencyHigh on shop: holding with flag_degraded_on on (switch shop to flag_degraded_on); flag_degraded_off switches it back**

What I need from you: nothing, this is for your information.

Cause: dependency_slow on payments

## Times

- opened: 2026-11-30 10:07:58 UTC
- alert began: 2026-11-30 10:07:54 UTC
- first fix done: 2026-11-30 10:08:25 UTC
- recovered (hold passed): 2026-11-30 10:09:26 UTC
- alert to recovered: 92 s
- closed: 2026-11-30 10:09:26 UTC

## Findings

- [CONFIRMED] switch shop to flag_degraded_on: the setup file lists flag_degraded_on for ShopLatencyHigh on shop; shop is a declared target of flag_degraded_on; the action runner carries it out; shop.flag_degraded_mode_on is 0; payments.probe_1s is 0; not yet in that state (shop.flag_degraded_mode_on is 0)
- [CONFIRMED] recovery check: recovered, every recovery line held for 22 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] Checkout is slow and failing customers because payments is failing its health probe, and the shop is not in degraded mode. (E14, E4, E5)

## Ruled out

- A bad shop release is not the cause: there are no 5xx errors on the current version.: ruled out, "shop.error_ratio_5xx 0" (E5)
- Memory pressure is not the cause: the serving container is not flagged for high memory.: ruled out, "shop-blue.memory_high 0" (E7)
- Log volume is not the cause: the log volume is nearly empty.: ruled out, "log volume 0.002563 used of 33554432 bytes" (E22)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0030 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 10:07:58 UTC incident_opened: ShopLatencyHigh
- 2026-11-30 10:08:15 UTC proposal: switch shop to flag_degraded_on (agrees with the rules table)
- 2026-11-30 10:08:23 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 10:08:23 UTC decision: ACT - flag_degraded_on: proposed by the model, every precondition met (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0)
- 2026-11-30 10:08:25 UTC op_result: switch shop to flag_degraded_on -> done
- 2026-11-30 10:08:38 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 10:08:38 UTC decision: NO_ACTION - the model: Degraded mode is on and client success is back to 1. Checkout p95 is still 1.94 s, which is a rolling rate that still counts requests from before the switch. No other fix's condition holds: no 5xx, no memory flag, and log level is already info.
- 2026-11-30 10:09:08 UTC resolved_alert
- 2026-11-30 10:09:26 UTC verify_result: RECOVERED - every recovery line held for 22 s
- 2026-11-30 10:09:26 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
