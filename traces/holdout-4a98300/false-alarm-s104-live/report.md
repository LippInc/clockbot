# Incident inc-20261130-100543-6c5b: NO_ACTION

**ShopErrorRateHigh on shop: nothing to fix: no fix's condition holds and every impact line holds (Customers are fine: checkout success is 1 and checkout p95 is 0.0475 s. The alert is driven by a burst of 4xx (404) responses, with 5xx at zero, so switch_back and flag_degraded_on conditions do not hold.)**

What I need from you: nothing, this is for your information.

Cause: false_alarm on shop

## Times

- opened: 2026-11-30 10:05:43 UTC
- alert began: 2026-11-30 10:05:39 UTC
- closed: 2026-11-30 10:06:00 UTC

## Findings

- [ONE SOURCE] every impact line holds: client.success_ratio 1, client.checkout_p95_s 0.0475
- [ONE SOURCE] Customers are not affected: checkout success is full and checkout latency is well under the 1 s limit. (E4)
- [INFERRED] The alert is driven by 4xx responses (mostly 404s on shop-blue for probe-like paths), not by server errors; the 4xx ratio is high while the 5xx ratio is zero. (E5, E18)
- [UNVERIFIED] The earlier 500 errors on shop-green (KeyError in checkout pricing) are not current: that color serves no customer traffic and the 5xx ratio on shop is zero. (E20, E10)

## Ruled out

- switch shop to flag_degraded_on: ruled out, payments.probe_1s is 1 (probe)
- A bad release causing 5xx on the serving shop is ruled out: the 5xx ratio is zero, so switch_back's condition does not hold.: ruled out, "shop.error_ratio_5xx 0" (E5)
- Payments failure driving errors is ruled out: payments answers its probe and degraded mode is not needed.: ruled out, "payments.probe_1s 1" (E14)

## Not checked

- roll shop back to its previous release (switch_back): could not check (not checked: the driver did not report previous_release_live_s; not checked: the driver did not report previous_release_pinned)

## Model

- model cost $0.0026 for 2 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 10:05:43 UTC incident_opened: ShopErrorRateHigh
- 2026-11-30 10:05:59 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 10:06:00 UTC decision: NO_ACTION - the model: Customers are fine: checkout success is 1 and checkout p95 is 0.0475 s. The alert is driven by a burst of 4xx (404) responses, with 5xx at zero, so switch_back and flag_degraded_on conditions do not hold.
- 2026-11-30 10:06:00 UTC outcome: NO_ACTION

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
