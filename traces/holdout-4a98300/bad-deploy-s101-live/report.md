# Incident inc-20261130-083049-766e: RESOLVED

**ShopErrorRateHigh on shop: fixed (roll shop back to its previous release (switch_back)); every recovery line held**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-30 08:30:49 UTC
- alert began: 2026-11-30 08:30:44 UTC
- first fix done: 2026-11-30 08:31:09 UTC
- recovered (hold passed): 2026-11-30 08:32:08 UTC
- alert to recovered: 84 s
- closed: 2026-11-30 08:32:08 UTC

## Findings

- [CONFIRMED] roll shop back to its previous release (switch_back): the setup file lists switch_back for ShopErrorRateHigh on shop; shop resolves on its platform; the current release of shop went live 39 s ago; the previous release still runs and its health passes now (previous_release_warm 1), which waives the 600 s floor; the previous release is an immutable version; the platform can still go back to it on this plan; shop.error_ratio_5xx is 0.32259; the previous release is blue:v1
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.04773869346733668, shop-blue.up 1.0)
- [CONFIRMED] A bad release on shop-green (the color shop serves through) is returning 500 errors on /checkout, so customers see failed requests. (E5, E20, E4, E3)

## Ruled out

- switch shop to flag_degraded_on: ruled out, payments.probe_1s is 1 (probe)
- Payments is the cause: ruled out, payments answers its probe and reports no errors.: ruled out, "payments.probe_1s 1" (E14)
- Memory exhaustion or log volume is the cause: ruled out, memory is not high and the log volume is nearly empty.: ruled out, "shop-green.memory_high 0" (E10)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0041 for 3 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 08:30:49 UTC incident_opened: ShopErrorRateHigh
- 2026-11-30 08:31:02 UTC proposal: roll shop back to its previous release (switch_back) (agrees with the rules table)
- 2026-11-30 08:31:05 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 08:31:05 UTC decision: ACT - switch_back: proposed by the model, every precondition met (shop.error_ratio_5xx > 0.02)
- 2026-11-30 08:31:09 UTC op_result: roll shop back to its previous release (switch_back) -> done
- 2026-11-30 08:31:22 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 08:31:22 UTC decision: NO_ACTION - the model: The switch_back ran and shop.error_ratio_5xx is now 0. The client success ratio (0.6567) is a rolling rate that still counts requests from before the rollback, so it should recover on its own. No other fix's condition holds: payments is up, degraded mode is off, and the log volume is nearly empty.
- 2026-11-30 08:31:39 UTC resolved_alert
- 2026-11-30 08:32:08 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 08:32:08 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
