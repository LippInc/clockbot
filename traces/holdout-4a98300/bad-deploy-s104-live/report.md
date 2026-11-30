# Incident inc-20261130-095123-88f9: RESOLVED

**ShopErrorRateHigh on shop: fixed (roll shop back to its previous release (switch_back)); every recovery line held**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-30 09:51:23 UTC
- alert began: 2026-11-30 09:51:19 UTC
- first fix done: 2026-11-30 09:51:43 UTC
- recovered (hold passed): 2026-11-30 09:52:33 UTC
- alert to recovered: 74 s
- closed: 2026-11-30 09:52:33 UTC

## Findings

- [CONFIRMED] roll shop back to its previous release (switch_back): the setup file lists switch_back for ShopErrorRateHigh on shop; shop resolves on its platform; the current release of shop went live 37 s ago; the previous release still runs and its health passes now (previous_release_warm 1), which waives the 600 s floor; the previous release is an immutable version; the platform can still go back to it on this plan; shop.error_ratio_5xx is 0.444465; the previous release is blue:v1
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [ONE SOURCE, part untrusted: E21] The shop's current release is serving 5xx errors on /checkout from a KeyError in pricing.apply_discount, and the previous release is warm and available for rollback. (E5, E20, E21, E3)

## Ruled out

- switch shop to flag_degraded_on: ruled out, payments.probe_1s is 1 (probe)
- Payments is not the cause: its probe and metrics are healthy.: ruled out, "payments.probe_1s 1" (E14)
- Memory pressure and log volume are not the cause: memory is not high and the log volume is well under full.: ruled out, "shop-green.memory_high 0" (E10)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0031 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 09:51:23 UTC incident_opened: ShopErrorRateHigh
- 2026-11-30 09:51:36 UTC proposal: roll shop back to its previous release (switch_back) (agrees with the rules table)
- 2026-11-30 09:51:39 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 09:51:39 UTC decision: ACT - switch_back: proposed by the model, every precondition met (shop.error_ratio_5xx > 0.02)
- 2026-11-30 09:51:43 UTC op_result: roll shop back to its previous release (switch_back) -> done
- 2026-11-30 09:51:54 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 09:51:54 UTC decision: NO_ACTION - the model: The rollback ran and shop.error_ratio_5xx is now 0, with the shop serving through the previous release. client.success_ratio is still low, but it is a rolling rate that still counts pre-rollback requests; no other fix's condition holds (payments probe is healthy, memory is normal).
- 2026-11-30 09:52:13 UTC resolved_alert
- 2026-11-30 09:52:33 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 09:52:33 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
