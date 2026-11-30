# Incident inc-20261130-102733-41e2: NO_ACTION

**ShopErrorRateHigh on shop: nothing to fix: no fix's condition holds and every impact line holds (Customers are fine (success ratio 1, checkout p95 under 0.05 s) and the alert comes from scanner 404s on shop-blue, not server errors. No fix's condition holds: 5xx is 0, payments is up, memory is not high, and logs are nearly empty.)**

What I need from you: nothing, this is for your information.

Cause: false_alarm on shop

## Times

- opened: 2026-11-30 10:27:33 UTC
- alert began: 2026-11-30 10:27:29 UTC
- closed: 2026-11-30 10:27:54 UTC

## Findings

- [ONE SOURCE] every impact line holds: client.success_ratio 1, client.checkout_p95_s 0.0475
- [ONE SOURCE] Customers are fine: checkout success and latency are within the impact lines. (E4)
- [CONFIRMED] The alert's 4xx error ratio comes from a burst of 404 probes for scanner paths (admin.php, .env, .git/config) on shop-blue, not from failing checkout. (E5, E18)

## Ruled out

- switch shop to flag_degraded_on: ruled out, payments.probe_1s is 1 (probe)
- A bad deploy causing 5xx errors is ruled out: 5xx ratio is zero now, so switch_back's condition does not hold.: ruled out, "shop.error_ratio_5xx 0" (E5)
- A payments outage requiring degraded mode is ruled out: payments probe is up now, so flag_degraded_on's condition does not hold. The one-minute payments up reading is 0 and the PaymentsUnreachable alert has recently resolved, so this is noted but not acted on.: ruled out, "payments.probe_1s 1" (E14)
- Memory faults and log volume faults are ruled out: no container memory is high, the log volume is nearly empty, and the log level is already info.: ruled out, "shop-blue.memory_high 0" (E7)

## Not checked

- roll shop back to its previous release (switch_back): could not check (not checked: the driver did not report previous_release_live_s; not checked: the driver did not report previous_release_pinned)

## Model

- model cost $0.0023 for 1 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 10:27:33 UTC incident_opened: ShopErrorRateHigh
- 2026-11-30 10:27:53 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 10:27:53 UTC decision: NO_ACTION - the model: Customers are fine (success ratio 1, checkout p95 under 0.05 s) and the alert comes from scanner 404s on shop-blue, not server errors. No fix's condition holds: 5xx is 0, payments is up, memory is not high, and logs are nearly empty.
- 2026-11-30 10:27:54 UTC outcome: NO_ACTION

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
