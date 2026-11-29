# Incident inc-20261129-122019-3f20: RESOLVED

**ShopLatencyHigh on shop + ShopErrorRateHigh on shop: fixed; flag_degraded_on is off again (roll shop back to its previous release (switch_back), switch shop to flag_degraded_on, switch shop to flag_degraded_off)**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-29 12:20:19 UTC
- alert began: 2026-11-29 12:20:09 UTC
- first fix done: 2026-11-29 12:20:51 UTC
- recovered (hold passed): 2026-11-29 12:22:10 UTC
- alert to recovered: 121 s
- closed: 2026-11-29 12:23:52 UTC

## Findings

- [CONFIRMED] roll shop back to its previous release (switch_back): the setup file lists switch_back for ShopErrorRateHigh on shop; shop resolves on its platform; the current release of shop went live 60 s ago; the previous release still runs and its health passes now (previous_release_warm 1), which waives the 600 s floor; the previous release is an immutable version; the platform can still go back to it on this plan; shop.error_ratio_5xx is 0.314583; the previous release is blue:v1
- [CONFIRMED] switch shop to flag_degraded_on: the setup file lists flag_degraded_on for ShopErrorRateHigh, ShopLatencyHigh on shop; shop is a declared target of flag_degraded_on; the action runner carries it out; shop.flag_degraded_mode_on is 0; payments.probe_1s is 0; not yet in that state (shop.flag_degraded_mode_on is 0)
- [CONFIRMED] switch shop to flag_degraded_off: the setup file lists flag_degraded_off for ShopLatencyHigh on shop; shop is a declared target of flag_degraded_off; the action runner carries it out; shop.flag_degraded_mode_on is 1; payments.up_min_1m is 1; payments.probe_1s is 1; not yet in that state (shop.flag_degraded_mode_on is 1)
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.04773869346733669, shop-blue.up 1.0)
- [CONFIRMED] Customers are hurt now: shop serves through shop-green, which returns 5xx on checkout, and client success is below 0.99 with checkout p95 above 1 s. (E4, E5, E20)
- [INFERRED] A bad release on shop-green (the version serving now) raises 5xx errors from the checkout pricing code; the previous release on shop-blue is warm and healthy, so switching back fits. (E3, E11, E8)
- [UNVERIFIED] The log lines show KeyError 'currency' in pricing.apply_discount on /checkout; this is text only, so it supports the bad-release cause but is not proof by itself. (E21)
- [CONFIRMED] After the rollback 5xx is gone, but checkout is still slow because payments is too slow: its probe fails and its p95 is 1.95 s. Degraded mode is not on yet. (E36, E35, E27, E26)

## Ruled out

- Payments is not the main cause of the 5xx: payments is up and answers, so degraded mode would not clear the errors. The 5xx errors come from shop-green's own code path.: ruled out, "payments.up_min_1m 1" (E13)
- Memory is not the cause: shop-green memory is not high, so a restart would not help.: ruled out, "shop-green.memory_high 0" (E10)

## Other reading

- the rules table's answer was to switch shop to flag_degraded_on

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0706 for 7 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-29 12:20:19 UTC incident_opened: ShopLatencyHigh
- 2026-11-29 12:20:19 UTC alert_attached: ShopErrorRateHigh
- 2026-11-29 12:20:37 UTC proposal: roll shop back to its previous release (switch_back) (differs from the rules table)
- 2026-11-29 12:20:38 UTC escalation: to claude-sonnet-5-5 on the proposed fix differs from the rules table's concrete answer
- 2026-11-29 12:20:44 UTC proposal: roll shop back to its previous release (switch_back) (differs from the rules table)
- 2026-11-29 12:20:46 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-29 12:20:46 UTC decision: ACT - switch_back: proposed by the model, every precondition met (shop.error_ratio_5xx > 0.02)
- 2026-11-29 12:20:51 UTC op_result: roll shop back to its previous release (switch_back) -> done
- 2026-11-29 12:21:06 UTC proposal: switch shop to flag_degraded_on (agrees with the rules table)
- 2026-11-29 12:21:13 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-29 12:21:13 UTC decision: ACT - flag_degraded_on: proposed by the model, every precondition met (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0)
- 2026-11-29 12:21:15 UTC op_result: switch shop to flag_degraded_on -> done
- 2026-11-29 12:21:19 UTC resolved_alert
- 2026-11-29 12:21:27 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-29 12:21:27 UTC decision: NO_ACTION - the model: Both fixes have run: the rollback cleared the 5xx errors, and degraded mode is switched on. Success is 0.9898 and p95 is still 1.95 s, which should clear as the rolling rates catch up. The flag reading still shows 0, so check that degraded mode took effect. Payments is still slow, so keep an eye on it.
- 2026-11-29 12:21:49 UTC resolved_alert
- 2026-11-29 12:22:10 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-29 12:22:10 UTC outcome: HOLDING
- 2026-11-29 12:22:11 UTC page: fyi
- 2026-11-29 12:22:11 UTC holding
- 2026-11-29 12:23:52 UTC decision: ACT - flag_degraded_off: every precondition met (shop.flag_degraded_mode_on == 1; payments.up_min_1m >= 1; payments.probe_1s == 1)
- 2026-11-29 12:23:52 UTC op_result: switch shop to flag_degraded_off -> done
- 2026-11-29 12:23:52 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
