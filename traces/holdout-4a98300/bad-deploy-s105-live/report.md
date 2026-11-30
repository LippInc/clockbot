# Incident inc-20261130-101153-f741: RESOLVED

**ShopErrorRateHigh on shop: fixed (roll shop back to its previous release (switch_back)); every recovery line held**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-30 10:11:53 UTC
- alert began: 2026-11-30 10:11:49 UTC
- first fix done: 2026-11-30 10:12:16 UTC
- recovered (hold passed): 2026-11-30 10:13:13 UTC
- alert to recovered: 85 s
- closed: 2026-11-30 10:13:14 UTC

## Findings

- [CONFIRMED] roll shop back to its previous release (switch_back): the setup file lists switch_back for ShopErrorRateHigh on shop; shop resolves on its platform; the current release of shop went live 38 s ago; the previous release still runs and its health passes now (previous_release_warm 1), which waives the 600 s floor; the previous release is an immutable version; the platform can still go back to it on this plan; shop.error_ratio_5xx is 0.418317; the previous release is blue:v1
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] The shop's customer-facing 5xx errors come from the current release on shop-green (the member shop serves now): checkout fails with KeyError 'currency' in pricing.apply_discount. (E5, E20, E4)
- [INFERRED] A recent bad deploy is the trigger: the previous release is available and warm, so rolling shop back to it is possible. (E3, E12)

## Ruled out

- switch shop to flag_degraded_on: ruled out, payments.probe_1s is 1 (probe)
- Payments failure is ruled out as the cause: payments is up and its error rate is zero.: ruled out, "payments.error_rate 0" (E13)
- Memory exhaustion is ruled out as the cause of the errors on the serving member: shop memory is not high.: ruled out, "shop.memory_high 0" (E5)
- Log volume is not the problem: the log volume is far below 85 percent full, so compress_logs does not apply.: ruled out, "log volume 0.006226 used" (E22)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0036 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 10:11:53 UTC incident_opened: ShopErrorRateHigh
- 2026-11-30 10:12:09 UTC proposal: roll shop back to its previous release (switch_back) (agrees with the rules table)
- 2026-11-30 10:12:12 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 10:12:12 UTC decision: ACT - switch_back: proposed by the model, every precondition met (shop.error_ratio_5xx > 0.02)
- 2026-11-30 10:12:16 UTC op_result: roll shop back to its previous release (switch_back) -> done
- 2026-11-30 10:12:27 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 10:12:27 UTC decision: NO_ACTION - the model: The rollback ran and shop.error_ratio_5xx is now 0, with payments and the previous release healthy. The client success ratio still reads low because it is a rolling rate that includes pre-rollback requests; no other fix's condition holds, so I am waiting for recovery to be verified.
- 2026-11-30 10:12:53 UTC resolved_alert
- 2026-11-30 10:13:13 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 10:13:14 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
