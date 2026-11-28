# Incident inc-20261128-000352-412d: NO_ACTION

**ShopErrorRateHigh: nothing to fix: no fix's condition holds and customers are inside the SLO (Customers are fine (client success ratio 1, checkout p95 about 0.05 s). The alert comes from a burst of 404 scanner requests on blue, and no fix on the list applies: no recent deploy, no 5xx on blue, payments healthy, memory and logs normal. Green's earlier checkout 500s are idle-color history worth a person's look.)**

What I need from you: nothing, this is for your information.

Cause: false_alarm on shop

## Times

- opened: 2026-11-28 00:03:52 UTC
- alert began: 2026-11-28 00:03:49 UTC
- closed: 2026-11-28 00:04:04 UTC

## Findings

- [ONE SOURCE] customers are fine: success ratio 1.000, checkout p95 0.05 s (client metrics)
- [CONFIRMED] The alert is driven by a burst of 404 scanner requests on the active blue color, not by a server fault; customers are not affected. (E9, E20, E17, E18)
- [ONE SOURCE] The idle green color logged 500 errors from a KeyError in checkout earlier, but it serves almost no traffic now (request rate 0.27) and is not the active color; this is a separate issue to note for a person, not a current fix. (E22, E10)

## Ruled out

- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- A bad deploy is ruled out: no deploy in the last 30 minutes and no 5xx on the active blue color.: ruled out, "no entries" (E5)
- Payments is healthy, so degraded mode is not needed; memory, log volume and container state are also fine.: ruled out, "payments_up: all=1" (E19)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0022 for 1 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 00:03:52 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 00:04:04 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 00:04:04 UTC decision: NO_ACTION - the model: Customers are fine (client success ratio 1, checkout p95 about 0.05 s). The alert comes from a burst of 404 scanner requests on blue, and no fix on the list applies: no recent deploy, no 5xx on blue, payments healthy, memory and logs normal. Green's earlier checkout 500s are idle-color history worth a person's look.
- 2026-11-28 00:04:04 UTC outcome: NO_ACTION

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
