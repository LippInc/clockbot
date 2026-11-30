# Incident inc-20261130-090854-6104: RESOLVED

**ShopErrorRateHigh on shop: fixed (roll shop back to its previous release (switch_back)); every recovery line held**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-30 09:08:54 UTC
- alert began: 2026-11-30 09:08:49 UTC
- first fix done: 2026-11-30 09:09:19 UTC
- recovered (hold passed): 2026-11-30 09:10:15 UTC
- alert to recovered: 86 s
- closed: 2026-11-30 09:10:15 UTC

## Findings

- [CONFIRMED] roll shop back to its previous release (switch_back): the setup file lists switch_back for ShopErrorRateHigh on shop; shop resolves on its platform; the current release of shop went live 41 s ago; the previous release still runs and its health passes now (previous_release_warm 1), which waives the 600 s floor; the previous release is an immutable version; the platform can still go back to it on this plan; shop.error_ratio_5xx is 0.244008; the previous release is blue:v1
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] The current shop release on shop-green is failing checkout with 5xx errors (KeyError 'currency' in pricing.apply_discount), and a warm previous release is available to roll back to. (E5, E3, E20, E4)
- [INFERRED] After the rollback, shop serves shop-blue, which logs only 200 responses; the remaining 5xx ratio is a rolling reading still counting pre-rollback requests, and no other fix's condition holds. (E40, E42, E27)

## Ruled out

- switch shop to flag_degraded_on: ruled out, payments.probe_1s is 1 (probe)
- The errors are not caused by memory pressure: no member reports memory high.: ruled out, "shop.memory_high 0" (E5)
- The errors are not caused by the payments dependency: payments is up and its probe answers.: ruled out, "payments.probe_1s 1" (E14)
- Log volume is not full and is not the cause of this alert; compressing logs would not help.: ruled out, "shop.log_volume_ratio 0.002563" (E5)
- The degraded-mode flag is not the right fix: its payments-down condition does not hold, since payments answers its probe.: ruled out, "payments.probe_1s 1" (E14)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0053 for 6 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 09:08:54 UTC incident_opened: ShopErrorRateHigh
- 2026-11-30 09:09:11 UTC proposal: roll shop back to its previous release (switch_back) (agrees with the rules table)
- 2026-11-30 09:09:15 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 09:09:15 UTC decision: ACT - switch_back: proposed by the model, every precondition met (shop.error_ratio_5xx > 0.02)
- 2026-11-30 09:09:19 UTC op_result: roll shop back to its previous release (switch_back) -> done
- 2026-11-30 09:09:39 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 09:09:39 UTC decision: NO_ACTION - the model: The rollback is done and shop now serves shop-blue, whose recent log lines are all 200s. The remaining error ratio is a rolling figure that still counts pre-rollback requests, and no other fix's condition holds.
- 2026-11-30 09:09:54 UTC resolved_alert
- 2026-11-30 09:10:15 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 09:10:15 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
