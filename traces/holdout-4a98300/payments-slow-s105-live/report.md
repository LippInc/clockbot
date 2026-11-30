# Incident inc-20261130-103023-d4a9: HOLDING

**ShopLatencyHigh on shop: holding with flag_degraded_on on (switch shop to flag_degraded_on); flag_degraded_off switches it back**

What I need from you: nothing, this is for your information.

Cause: dependency_slow on payments

## Times

- opened: 2026-11-30 10:30:23 UTC
- alert began: 2026-11-30 10:30:19 UTC
- first fix done: 2026-11-30 10:30:43 UTC
- recovered (hold passed): 2026-11-30 10:31:46 UTC
- alert to recovered: 87 s
- closed: 2026-11-30 10:31:47 UTC

## Findings

- [CONFIRMED] switch shop to flag_degraded_on: the setup file lists flag_degraded_on for ShopLatencyHigh on shop; shop is a declared target of flag_degraded_on; the action runner carries it out; shop.flag_degraded_mode_on is 0; payments.probe_1s is 0; not yet in that state (shop.flag_degraded_mode_on is 0)
- [CONFIRMED] recovery check: recovered, every recovery line held for 22 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] Checkout latency is above the 1 s impact line because payments is slow (p95 about 1.8 s) and its health probe is failing, not because of a bad deploy, memory, or logs. (E4, E13, E14)
- [CONFIRMED] After flag_degraded_on ran, the shop's degraded flag still reads off and checkout p95 is still above 1 s, so the fix did not visibly take effect. No other fix on the list has its condition met, and the fix cannot be retried. (E27, E26, E36)

## Ruled out

- Bad deploy ruled out: no 5xx errors on shop, so switch_back is not indicated.: ruled out, "shop.error_ratio_5xx 0" (E5)
- Memory leak and log volume ruled out: no shop memory_high and log volume is far under 85 percent, and the log level is already info.: ruled out, "shop-blue.memory_high 0" (E7)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0029 for 3 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 10:30:23 UTC incident_opened: ShopLatencyHigh
- 2026-11-30 10:30:35 UTC proposal: switch shop to flag_degraded_on (agrees with the rules table)
- 2026-11-30 10:30:41 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 10:30:41 UTC decision: ACT - flag_degraded_on: proposed by the model, every precondition met (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0)
- 2026-11-30 10:30:43 UTC op_result: switch shop to flag_degraded_on -> done
- 2026-11-30 10:30:58 UTC proposal: HANDOVER (differs from the rules table)
- 2026-11-30 10:30:58 UTC decision: HANDOVER - the model: Payments is slow and failing its probe, which pushes checkout p95 to about 1.95 s. I ran flag_degraded_on, but the shop's degraded flag still reads off and latency is unchanged, so a person needs to check whether the switch took effect. No other fix on the list applies and the flag cannot be retried.
- 2026-11-30 10:31:23 UTC resolved_alert
- 2026-11-30 10:31:46 UTC verify_result: RECOVERED - every recovery line held for 22 s
- 2026-11-30 10:31:47 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
