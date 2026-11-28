# Incident inc-20261127-234548-814a: NO_ACTION

**ShopErrorRateHigh: nothing to fix: no fix's condition holds and customers are inside the SLO (The alert is tripped by a burst of 404 scanner requests on blue; customers see a client success ratio of 1 and checkout p95 of 0.0475 s, and no fix's condition holds. Switching back to green would expose its KeyError 500s, so no fix is taken.)**

What I need from you: nothing, this is for your information.

Cause: false_alarm on shop

## Times

- opened: 2026-11-27 23:45:48 UTC
- alert began: 2026-11-27 23:45:44 UTC
- closed: 2026-11-27 23:46:01 UTC

## Findings

- [ONE SOURCE] customers are fine: success ratio 1.000, checkout p95 0.05 s (client metrics)
- [CONFIRMED] The alert is driven by a burst of 4xx responses (scanner-style 404s) on the active blue color, not by server errors; customers are fine. (E9, E8, E20, E17)
- [ONE SOURCE] Customer-side success is at target: client success ratio is 1 and client checkout p95 is under 1 s, so no fix's customer-impact condition holds. (E17, E18)
- [ONE SOURCE] Green (standby, not serving customers) logged KeyError 500s in checkout earlier; this is a latent defect, not the cause of the current alert, and switching back to it would be unsafe. (E22)

## Ruled out

- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- Ruled out: a bad deploy on the active color causing 5xx. No deploy is in the ledger, and blue shows no 5xx.: ruled out, "no entries" (E5)
- Payments is healthy and its error rate is zero, so degraded_mode is not needed; log volume and memory are also normal.: ruled out, "all=1" (E19)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0024 for 1 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:45:48 UTC incident_opened: ShopErrorRateHigh
- 2026-11-27 23:46:01 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:46:01 UTC decision: NO_ACTION - the model: The alert is tripped by a burst of 404 scanner requests on blue; customers see a client success ratio of 1 and checkout p95 of 0.0475 s, and no fix's condition holds. Switching back to green would expose its KeyError 500s, so no fix is taken.
- 2026-11-27 23:46:01 UTC outcome: NO_ACTION

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
