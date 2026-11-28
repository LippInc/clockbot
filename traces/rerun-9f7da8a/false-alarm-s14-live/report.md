# Incident inc-20261128-062654-3b8e: NO_ACTION

**ShopErrorRateHigh: nothing to fix: no fix's condition holds and customers are inside the SLO (Customers are fine: client success ratio is 1 and client checkout p95 is 0.0475 s. The alert comes from a burst of 404 scanner requests on blue, and no fix's condition holds (no recent deploy, no 5xx on blue, payments up, memory and logs normal). Standby green's /checkout 500s (KeyError 'currency') should go to the team as a separate bug.)**

What I need from you: nothing, this is for your information.

Cause: false_alarm on shop

## Times

- opened: 2026-11-28 06:26:54 UTC
- alert began: 2026-11-28 06:26:49 UTC
- closed: 2026-11-28 06:27:10 UTC

## Findings

- [ONE SOURCE] customers are fine: success ratio 1.000, checkout p95 0.05 s (client metrics)
- [CONFIRMED] The alert is driven by a burst of 404 scanner requests on the active blue color (wp-login, .env, phpmyadmin paths), not by customer-facing failures. (E9, E20, E17)
- [ONE SOURCE] Standby green returns 500s on /checkout (KeyError 'currency' in pricing.apply_discount), but it serves almost no traffic and customers are not affected; this is a latent bug to hand to the team, not a fix on the list. (E22, E10)

## Ruled out

- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- A bad deploy with 5xx errors on the active version is ruled out: no deploy in the ledger and no 5xx on blue.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- Payments failure is ruled out: payments is up and its error rate is zero, so degraded_mode is not needed.: ruled out, "payments_up: all=1" (E19)
- Memory pressure and log volume are ruled out as causes: memory ratio is about 0.2 and the log volume is under 1 % full on both colors.: ruled out, "memory_ratio: blue=0.2061" (E12)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0030 for 2 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 06:26:54 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 06:27:10 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 06:27:10 UTC decision: NO_ACTION - the model: Customers are fine: client success ratio is 1 and client checkout p95 is 0.0475 s. The alert comes from a burst of 404 scanner requests on blue, and no fix's condition holds (no recent deploy, no 5xx on blue, payments up, memory and logs normal). Standby green's /checkout 500s (KeyError 'currency') should go to the team as a separate bug.
- 2026-11-28 06:27:10 UTC outcome: NO_ACTION

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
