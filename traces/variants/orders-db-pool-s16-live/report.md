# Incident inc-20261128-060234-c772: HANDOVER

**ShopLatencyHigh + ShopErrorRateHigh: still down, handed over: the model handed over: The new ShopErrorRateHigh alert is the same fault: active blue returns 5xx errors from database pool exhaustion. Payments is healthy, no deploy happened, and memory and logs are fine, so no fix on the list matches. A person needs to check blue's database connection pool.**

What I need from you: your turn. the model handed over: The new ShopErrorRateHigh alert is the same fault: active blue returns 5xx errors from database pool exhaustion. Payments is healthy, no deploy happened, and memory and logs are fine, so no fix on the list matches. A person needs to check blue's database connection pool.

Cause: unknown on unknown

## Times

- opened: 2026-11-28 06:02:34 UTC
- alert began: 2026-11-28 06:02:29 UTC
- closed: 2026-11-28 06:03:09 UTC

## Findings

- [ONE SOURCE] customers are affected: success ratio 0.800, checkout p95 1.95 s (client metrics)
- [ONE SOURCE] customers are affected: success ratio 0.800, checkout p95 1.95 s (client metrics)
- [ONE SOURCE] Customers are hurt now: the active blue color fails checkout with 5xx and checkout p95 is above 1 s, and client success is below 0.99. (E17, E8, E11)
- [UNVERIFIED] The blue failures look like database connection pool exhaustion inside shop-blue, not a payments fault. (E21)
- [UNVERIFIED] shop-green has a separate KeyError 'currency' bug in pricing that returns 500s, but it is idle (not active) and is not the source of current customer impact. (E22, E10)

## Ruled out

- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- Payments is not the cause: it answers its probe, is fast and has no errors, so degraded_mode does not apply.: ruled out, "payments_up: all=1" (E19)
- A bad deploy caused this, so switch_back does not apply: the deploy ledger shows no recent deploy.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- Memory and logs are not the cause: blue memory is flat and the log volume is nearly empty, so restart and compress fixes do not apply.: ruled out, "memory_ratio: blue=0.2074" (E12)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0041 for 2 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 06:02:34 UTC incident_opened: ShopLatencyHigh
- 2026-11-28 06:02:39 UTC alert_attached: ShopErrorRateHigh
- 2026-11-28 06:02:50 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-28 06:02:50 UTC decision: HANDOVER - the model: Active blue is failing checkouts from database connection pool exhaustion, and payments is healthy, so degraded_mode does not fit. No fix on the list addresses the database pool, and no deploy or memory issue explains it, so a person needs to look at the shop's database pool on blue.
- 2026-11-28 06:02:50 UTC handover_settle_end: waited 0.0 s, an alert joined (ShopErrorRateHigh)
- 2026-11-28 06:02:54 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-28 06:02:54 UTC decision: HANDOVER - the model: The new ShopErrorRateHigh alert is the same fault: active blue returns 5xx errors from database pool exhaustion. Payments is healthy, no deploy happened, and memory and logs are fine, so no fix on the list matches. A person needs to check blue's database connection pool.
- 2026-11-28 06:03:09 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-28 06:03:09 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
