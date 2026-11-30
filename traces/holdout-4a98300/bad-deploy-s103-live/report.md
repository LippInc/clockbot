# Incident inc-20261130-093009-baa2: RESOLVED

**ShopErrorRateHigh on shop: fixed (roll shop back to its previous release (switch_back)); every recovery line held**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-30 09:30:09 UTC
- alert began: 2026-11-30 09:30:04 UTC
- first fix done: 2026-11-30 09:30:28 UTC
- recovered (hold passed): 2026-11-30 09:31:24 UTC
- alert to recovered: 80 s
- closed: 2026-11-30 09:31:24 UTC

## Findings

- [CONFIRMED] roll shop back to its previous release (switch_back): the setup file lists switch_back for ShopErrorRateHigh on shop; shop resolves on its platform; the current release of shop went live 37 s ago; the previous release still runs and its health passes now (previous_release_warm 1), which waives the 600 s floor; the previous release is an immutable version; the platform can still go back to it on this plan; shop.error_ratio_5xx is 0.451213; the previous release is blue:v1
- [CONFIRMED] recovery check: recovered, every recovery line held for 22 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [ONE SOURCE, part untrusted: E21] The shop's 5xx errors come from the new release on shop-green, which serves customer traffic, failing in pricing.apply_discount on /checkout. (E5, E20, E3, E21)
- [ONE SOURCE] A deploy shortly before the alert: shop's last release change is seconds from shop-green's change, and the previous release is available and warm for rollback. (E3, E12)

## Ruled out

- switch shop to flag_degraded_on: ruled out, payments.probe_1s is 1 (probe)
- Memory exhaustion in the serving container is ruled out: memory_high is 0 on both colors and shop memory use is low.: ruled out, "shop.memory_high 0" (E5)
- Payments is ruled out as the cause: payments answers its probe and reports no errors.: ruled out, "payments.probe_1s 1" (E14)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0032 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 09:30:09 UTC incident_opened: ShopErrorRateHigh
- 2026-11-30 09:30:20 UTC proposal: roll shop back to its previous release (switch_back) (agrees with the rules table)
- 2026-11-30 09:30:23 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 09:30:23 UTC decision: ACT - switch_back: proposed by the model, every precondition met (shop.error_ratio_5xx > 0.02)
- 2026-11-30 09:30:28 UTC op_result: roll shop back to its previous release (switch_back) -> done
- 2026-11-30 09:30:39 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 09:30:39 UTC decision: NO_ACTION - the model: The rollback ran and shop.error_ratio_5xx is now 0, with payments and the probes healthy. The low client.success_ratio is a rolling rate that still counts pre-rollback requests, and no other fix's condition holds, so I am waiting for code to verify recovery.
- 2026-11-30 09:30:59 UTC resolved_alert
- 2026-11-30 09:31:24 UTC verify_result: RECOVERED - every recovery line held for 22 s
- 2026-11-30 09:31:24 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
