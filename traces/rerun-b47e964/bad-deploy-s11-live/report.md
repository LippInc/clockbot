# Incident inc-20261129-115234-da17: RESOLVED

**ShopErrorRateHigh on shop: fixed (roll shop back to its previous release (switch_back)); every recovery line held**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-29 11:52:34 UTC
- alert began: 2026-11-29 11:52:29 UTC
- first fix done: 2026-11-29 11:52:56 UTC
- recovered (hold passed): 2026-11-29 11:53:49 UTC
- alert to recovered: 80 s
- closed: 2026-11-29 11:53:49 UTC

## Findings

- [CONFIRMED] roll shop back to its previous release (switch_back): the setup file lists switch_back for ShopErrorRateHigh on shop; shop resolves on its platform; the current release of shop went live 41 s ago; the previous release still runs and its health passes now (previous_release_warm 1), which waives the 600 s floor; the previous release is an immutable version; the platform can still go back to it on this plan; shop.error_ratio_5xx is 0.306284; the previous release is blue:v1
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] Customers are failing: shop's 5xx error ratio is far above 0.02 and checkout success has dropped, and the errors come from shop-green, the member shop serves through. (E5, E4, E20)
- [ONE SOURCE] The fault is a bad release: shop-green was changed seconds before the alert fired, and the previous release is available and warm for rollback. (E12, E3)
- [UNVERIFIED] After the switch_back, shop's 5xx ratio and checkout success still read as failing, but the rolling rate still counts pre-fix requests; no other fix's condition holds (payments is up, memory is not high, the log flag is already at info), so nothing else on the list applies now. (E27, E14, E5)

## Ruled out

- switch shop to flag_degraded_on: ruled out, payments.probe_1s is 1 (probe)
- Payments is not the cause: its probe answers and its error rate is zero, so flag_degraded_on does not apply.: ruled out, "payments.probe_1s 1" (E14)
- Memory pressure and log volume are not the cause: shop-green memory is not high and the log volume is far below 85 percent.: ruled out, "shop-green.memory_high 0" (E10)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0051 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-29 11:52:34 UTC incident_opened: ShopErrorRateHigh
- 2026-11-29 11:52:49 UTC proposal: roll shop back to its previous release (switch_back) (agrees with the rules table)
- 2026-11-29 11:52:51 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-29 11:52:51 UTC decision: ACT - switch_back: proposed by the model, every precondition met (shop.error_ratio_5xx > 0.02)
- 2026-11-29 11:52:56 UTC op_result: roll shop back to its previous release (switch_back) -> done
- 2026-11-29 11:53:12 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-29 11:53:12 UTC decision: NO_ACTION - the model: The switch_back has run and shop now serves through shop-blue, whose probe answers. No other fix's condition holds: payments is up, memory is not high, and the log level is already at info. The 5xx and success readings still include pre-fix requests in their rolling window, so code should verify recovery on customer impact.
- 2026-11-29 11:53:34 UTC resolved_alert
- 2026-11-29 11:53:49 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-29 11:53:49 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
