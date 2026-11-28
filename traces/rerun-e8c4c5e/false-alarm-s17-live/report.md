# Incident inc-20261128-073404-ff13: NO_ACTION

**ShopErrorRateHigh: nothing to fix: no fix's condition holds and customers are inside the SLO (Customers are fine: client success ratio is 1 and checkout p95 is 0.0475 s. The alert comes from a burst of 404 scanner requests on blue, with no 5xx, no recent deploy, and payments healthy, so no fix on the list applies.)**

What I need from you: nothing, this is for your information.

Cause: false_alarm on shop

## Times

- opened: 2026-11-28 07:34:04 UTC
- alert began: 2026-11-28 07:33:59 UTC
- closed: 2026-11-28 07:34:17 UTC

## Findings

- [ONE SOURCE] customers are fine: success ratio 1.000, checkout p95 0.05 s (client metrics)
- [CONFIRMED] The alert is driven by a burst of 4xx responses on the active blue color (404s on scanner-style paths), not by server errors. (E9, E20, E8)

## Ruled out

- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- A bad deploy on blue is ruled out: no deploy in the ledger and no 5xx on blue.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- A payments failure is ruled out: payments is up with zero payment errors and healthy latency, so degraded mode is not needed.: ruled out, "payments_up: all=1" (E19)
- The KeyError 500s on green are on the idle color with no customer traffic, so they do not explain the customer-facing alert; customers are fine.: ruled out, "client_success_ratio: all=1" (E17)
- Memory growth and log volume are ruled out as causes: memory is flat and the log volume is far below 85 percent.: ruled out, "memory_growth_bytes_per_s: blue=-3391" (E13)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0026 for 1 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 07:34:04 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 07:34:17 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 07:34:17 UTC decision: NO_ACTION - the model: Customers are fine: client success ratio is 1 and checkout p95 is 0.0475 s. The alert comes from a burst of 404 scanner requests on blue, with no 5xx, no recent deploy, and payments healthy, so no fix on the list applies.
- 2026-11-28 07:34:17 UTC outcome: NO_ACTION

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
