# Incident inc-20261130-124024-4885: RESOLVED

**ShopErrorRateHigh on shop: fixed (roll shop back to its previous release (switch_back)); every recovery line held**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-30 12:40:24 UTC
- alert began: 2026-11-30 12:40:19 UTC
- first fix done: 2026-11-30 12:40:43 UTC
- recovered (hold passed): 2026-11-30 12:41:36 UTC
- alert to recovered: 77 s
- closed: 2026-11-30 12:41:36 UTC

## Findings

- [CONFIRMED] roll shop back to its previous release (switch_back): the setup file lists switch_back for ShopErrorRateHigh on shop; shop resolves on its platform; the current release of shop went live 42 s ago; the previous release still runs and its health passes now (previous_release_warm 1), which waives the 600 s floor; the previous release is an immutable version; the platform can still go back to it on this plan; shop.error_ratio_5xx is 0.404982; the previous release is blue:v1
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] The shop is failing customers with 5xx errors on the current release served through shop-green, so the 5xx ratio is far above the switch_back threshold. (E5, E20, E4)
- [ONE SOURCE] The release previous to the current one (shop-blue) is available and warm, so rolling back to it is possible. (E3)
- [UNVERIFIED] After the rollback, traffic is served by shop-blue, and no other fix's condition holds: payments is up, memory is not high, and the log-level flag is already at info. (E33, E36, E29)

## Ruled out

- switch shop to flag_degraded_on: ruled out, payments.probe_1s is 1 (probe)
- Payments is not the cause: its probe is up, so degraded mode is not the right fix.: ruled out, "payments.probe_1s 1" (E14)
- Memory pressure is not the cause, so a container restart is not indicated.: ruled out, "shop-green.memory_high 0" (E10)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0045 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 12:40:24 UTC incident_opened: ShopErrorRateHigh
- 2026-11-30 12:40:37 UTC proposal: roll shop back to its previous release (switch_back) (agrees with the rules table)
- 2026-11-30 12:40:39 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 12:40:39 UTC decision: ACT - switch_back: proposed by the model, every precondition met (shop.error_ratio_5xx > 0.02)
- 2026-11-30 12:40:43 UTC op_result: roll shop back to its previous release (switch_back) -> done
- 2026-11-30 12:40:59 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 12:40:59 UTC decision: NO_ACTION - the model: The rollback ran and traffic now goes to shop-blue, whose probe is up and whose logs show only 200s. No other fix's condition holds (payments probe is up, memory is not high, log level is already info), so I am waiting for the rolling impact readings to settle.
- 2026-11-30 12:41:24 UTC resolved_alert
- 2026-11-30 12:41:36 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 12:41:36 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
