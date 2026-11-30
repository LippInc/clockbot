# Incident inc-20261130-092359-895a: NO_ACTION

**ShopErrorRateHigh on shop: nothing to fix: no fix's condition holds and every impact line holds (Customers are fine: client success ratio is 1 and checkout p95 is 0.0475 s. The alert comes from 4xx probes of missing paths (error_ratio_4xx 0.2783), while 5xx is 0, and no runbook fix's condition holds.)**

What I need from you: nothing, this is for your information.

Cause: false_alarm on shop

## Times

- opened: 2026-11-30 09:23:59 UTC
- alert began: 2026-11-30 09:23:54 UTC
- closed: 2026-11-30 09:24:14 UTC

## Findings

- [ONE SOURCE] every impact line holds: client.success_ratio 1, client.checkout_p95_s 0.0475
- [CONFIRMED] Customers are not affected: client success ratio is 1 and checkout p95 is under 1 s, so the alert's error ratio comes from 4xx responses (mostly 404 probes of paths like /.env and /wp-login.php), not from failed orders. (E4, E5, E18)

## Ruled out

- switch shop to flag_degraded_on: ruled out, payments.probe_1s is 1 (probe)
- A bad deploy is not causing 5xx on the serving color: shop 5xx ratio is 0, so switch_back's condition fails. The KeyError 'currency' 500s are on shop-green, which serves no customer traffic, and the logged errors date from before the alert.: ruled out, "shop.error_ratio_5xx 0" (E5)
- Payments is not failing now: its probe is up, so flag_degraded_on's condition (payments.probe_1s == 0) fails. The payments.up_min_1m 0 reading shows a brief drop within the last minute, which is not enough to call for degraded mode while customer success stays at 1.: ruled out, "payments.probe_1s 1" (E14)

## Not checked

- roll shop back to its previous release (switch_back): could not check (not checked: the driver did not report previous_release_live_s; not checked: the driver did not report previous_release_pinned)

## Model

- model cost $0.0027 for 2 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 09:23:59 UTC incident_opened: ShopErrorRateHigh
- 2026-11-30 09:24:14 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 09:24:14 UTC decision: NO_ACTION - the model: Customers are fine: client success ratio is 1 and checkout p95 is 0.0475 s. The alert comes from 4xx probes of missing paths (error_ratio_4xx 0.2783), while 5xx is 0, and no runbook fix's condition holds.
- 2026-11-30 09:24:14 UTC outcome: NO_ACTION

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
