# Incident inc-20261127-232658-cddf: NO_ACTION

**ShopErrorRateHigh: nothing to fix: no fix's condition holds and customers are inside the SLO (Customers are fine (client success ratio 1, client checkout p95 about 0.05 s). The alert comes from 404 scanner traffic on the active blue color, and no fix's condition holds: no deploy, no 5xx on blue, payments healthy, and logs not full. The green color returns 500s from a KeyError in pricing, but it is inactive, so a person should look **

What I need from you: nothing, this is for your information.

Cause: false_alarm on shop

## Times

- opened: 2026-11-27 23:26:58 UTC
- alert began: 2026-11-27 23:26:54 UTC
- closed: 2026-11-27 23:27:16 UTC

## Findings

- [ONE SOURCE] customers are fine: success ratio 1.000, checkout p95 0.05 s (client metrics)
- [ONE SOURCE] Customers are fine: client success ratio is 1 and client checkout p95 is under 1 s. (E17, E18)
- [INFERRED, part untrusted: E21] The alert is driven by 4xx responses on the active blue color (scanner-style 404s on paths like /.env), not by server failures. (E9, E20, E21)
- [ONE SOURCE, part untrusted: E23] The inactive green color returns 500 errors on /checkout from a KeyError in pricing; customers are not on green, so this is not hurting customers now but needs a human fix. (E22, E23)

## Ruled out

- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- switch_back is not indicated: no deploy in the ledger and no 5xx on the active blue color.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- Payments is not failing, so degraded_mode is not indicated: payments is up, probe ok, and payments error rate is zero.: ruled out, "payments_up: all=1" (E19)
- Log volume is not full, so the log fixes do not apply.: ruled out, "log volume 0.006226 used of 33554432 bytes" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0034 for 2 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:26:58 UTC incident_opened: ShopErrorRateHigh
- 2026-11-27 23:27:16 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:27:16 UTC decision: NO_ACTION - the model: Customers are fine (client success ratio 1, client checkout p95 about 0.05 s). The alert comes from 404 scanner traffic on the active blue color, and no fix's condition holds: no deploy, no 5xx on blue, payments healthy, and logs not full. The green color returns 500s from a KeyError in pricing, but it is inactive, so a person should look at that bug before any switch to green.
- 2026-11-27 23:27:16 UTC outcome: NO_ACTION

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
