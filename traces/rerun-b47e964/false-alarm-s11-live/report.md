# Incident inc-20261129-120747-7542: NO_ACTION

**ShopErrorRateHigh on shop: nothing to fix: no fix's condition holds and every impact line holds (Customers are fine (client success ratio 1, checkout p95 about 0.05 s). The alert is driven by a burst of 404 scanner requests on shop-blue, and no fix's condition holds: 5xx is 0, payments answers its probe, and the log volume is low.)**

What I need from you: nothing, this is for your information.

Cause: false_alarm on shop

## Times

- opened: 2026-11-29 12:07:47 UTC
- alert began: 2026-11-29 12:07:44 UTC
- closed: 2026-11-29 12:08:02 UTC

## Findings

- [ONE SOURCE] every impact line holds: client.success_ratio 1, client.checkout_p95_s 0.0475
- [ONE SOURCE] Customers are fine: client success ratio is 1 and checkout p95 is well under 1 s. (E4)
- [CONFIRMED] The alert's error ratio is almost all 4xx from scanner-style 404 requests on shop-blue (paths like /.env, /wp-login.php); no 5xx errors are being served. (E5, E18)
- [ONE SOURCE] The 500 errors in shop-green's logs are from an earlier checkout bug, and shop-green serves no customer traffic now, so they do not affect customers. (E10, E20)

## Ruled out

- switch shop to flag_degraded_on: ruled out, payments.probe_1s is 1 (probe)
- A bad release (switch_back) is ruled out: the 5xx ratio is zero, so the switch_back condition does not hold.: ruled out, "shop.error_ratio_5xx 0" (E5)
- A payments outage is ruled out: payments answers its probe, so flag_degraded_on's condition (payments.probe_1s == 0) does not hold.: ruled out, "payments.probe_1s 1" (E14)

## Not checked

- roll shop back to its previous release (switch_back): could not check (not checked: the driver did not report previous_release_live_s; not checked: the driver did not report previous_release_pinned)

## Model

- model cost $0.0025 for 2 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-29 12:07:47 UTC incident_opened: ShopErrorRateHigh
- 2026-11-29 12:08:02 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-29 12:08:02 UTC decision: NO_ACTION - the model: Customers are fine (client success ratio 1, checkout p95 about 0.05 s). The alert is driven by a burst of 404 scanner requests on shop-blue, and no fix's condition holds: 5xx is 0, payments answers its probe, and the log volume is low.
- 2026-11-29 12:08:02 UTC outcome: NO_ACTION

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
