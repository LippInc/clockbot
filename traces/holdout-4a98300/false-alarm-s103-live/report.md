# Incident inc-20261130-094448-1828: HANDOVER

**ShopErrorRateHigh on shop: still firing, handed over: the model handed over: Customers are impacted (client.success_ratio 0.94, below 0.99), but no fix on the list has its condition met: the 5xx ratio is 0 so switch_back does not apply, and payments answers its probe so flag_degraded_on does not apply. The visible 4xx surge looks like 404 scanner traffic on shop-blue, which no fix addresses, so a person needs to find what is failing client requests.**

What I need from you: your turn. the model handed over: Customers are impacted (client.success_ratio 0.94, below 0.99), but no fix on the list has its condition met: the 5xx ratio is 0 so switch_back does not apply, and payments answers its probe so flag_degraded_on does not apply. The visible 4xx surge looks like 404 scanner traffic on shop-blue, which no fix addresses, so a person needs to find what is failing client requests.

Cause: not proven; the top finding: [ONE SOURCE, part untrusted: E19] The shop's 4xx responses are a flood of 404 probes for common scanner paths (phpmyadmin, .git/config, .env, wp-login) on the… (shop)

## Times

- opened: 2026-11-30 09:44:49 UTC
- alert began: 2026-11-30 09:44:44 UTC
- closed: 2026-11-30 09:45:24 UTC

## Findings

- [ONE SOURCE] every impact line holds: client.success_ratio 1, client.checkout_p95_s 0.0475
- [ONE SOURCE, part untrusted: E19] The shop's 4xx responses are a flood of 404 probes for common scanner paths (phpmyadmin, .git/config, .env, wp-login) on the serving color shop-blue. (E5, E18, E19)
- [ONE SOURCE] The checkout KeyError 'currency' 500s on shop-green are real but not customer-facing now, since green is not the serving color; they are not the cause of the current alert. (E20, E10)
- [ONE SOURCE] Customer impact is present (client success ratio 0.94, below 0.99), but no fix on the list has its condition met and the cause of the failing client requests is not identified, so this needs a person. (E4)

## Ruled out

- switch shop to flag_degraded_on: ruled out, payments.probe_1s is 1 (probe)
- A 5xx error spike from a bad deploy is not the current cause: shop 5xx ratio is zero now, so switch_back's condition does not hold.: ruled out, "shop.error_ratio_5xx 0" (E5)
- Payments-failure cause is not established: the payments probe is up now, so flag_degraded_on's condition (payments.probe_1s == 0) does not hold; but payments.up_min_1m reads 0 and the monitoring figures disagree, so this is not fully settled.: ruled out, "payments.probe_1s 1" (E14)

## Not checked

- roll shop back to its previous release (switch_back): could not check (not checked: the driver did not report previous_release_live_s; not checked: the driver did not report previous_release_pinned)

## Model

- model cost $0.0029 for 2 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 09:44:49 UTC incident_opened: ShopErrorRateHigh
- 2026-11-30 09:45:09 UTC proposal: HANDOVER (differs from the rules table)
- 2026-11-30 09:45:09 UTC decision: HANDOVER - the model: Customers are impacted (client.success_ratio 0.94, below 0.99), but no fix on the list has its condition met: the 5xx ratio is 0 so switch_back does not apply, and payments answers its probe so flag_degraded_on does not apply. The visible 4xx surge looks like 404 scanner traffic on shop-blue, which no fix addresses, so a person needs to find what is failing client requests.
- 2026-11-30 09:45:24 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 09:45:24 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
