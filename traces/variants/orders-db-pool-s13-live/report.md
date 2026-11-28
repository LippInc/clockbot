# Incident inc-20261128-051904-f334: HANDOVER

**ShopLatencyHigh + ShopErrorRateHigh: still down, handed over: the model handed over: The new ShopErrorRateHigh alert has the same cause: shop-blue's database connection pool is exhausted, which no fix on the list addresses. Payments is healthy, there was no deploy to roll back, and memory and logs are fine, so a person needs to look at the blue database pool.**

What I need from you: your turn. the model handed over: The new ShopErrorRateHigh alert has the same cause: shop-blue's database connection pool is exhausted, which no fix on the list addresses. Payments is healthy, there was no deploy to roll back, and memory and logs are fine, so a person needs to look at the blue database pool.

Cause: unknown on unknown

## Times

- opened: 2026-11-28 05:19:04 UTC
- alert began: 2026-11-28 05:18:59 UTC
- closed: 2026-11-28 05:19:39 UTC

## Findings

- [ONE SOURCE] customers are affected: success ratio 0.813, checkout p95 1.95 s (client metrics)
- [ONE SOURCE] customers are affected: success ratio 0.813, checkout p95 1.95 s (client metrics)
- [ONE SOURCE, part untrusted: E21] Checkout failures on the active color shop-blue come from its database connection pool being exhausted (QueuePool limit reached, connections timing out), not from payments. (E8, E20, E21)
- [ONE SOURCE] The green KeyError (currency in apply_discount) is not the live fault: green takes almost no traffic and its errors are from before its restart. Customers are hurt now: client success is below 0.99 and client checkout p95 is above 1 s. (E10, E17, E18)

## Ruled out

- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- Payments is not the cause: it is up and fast with no errors, so degraded mode does not apply.: ruled out, "payments_up: all=1" (E19)
- A bad deploy is not the cause: no deploy entries in the last 30 minutes, so switch_back does not apply.: ruled out, "no entries" (E5)
- Memory growth and full logs are not the cause: blue memory is flat and the log volume is nearly empty.: ruled out, "blue=0.2083" (E12)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0039 for 3 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 05:19:04 UTC incident_opened: ShopLatencyHigh
- 2026-11-28 05:19:09 UTC alert_attached: ShopErrorRateHigh
- 2026-11-28 05:19:20 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-28 05:19:21 UTC decision: HANDOVER - the model: Customers are hurt (client success 0.8443, client checkout p95 1.946 s) by shop-blue's database connection pool running out, and no fix on the list addresses that. Payments is healthy, there was no deploy to roll back, memory and logs are fine, so degraded mode and the other fixes do not fit.
- 2026-11-28 05:19:21 UTC handover_settle_end: waited 0.1 s, an alert joined (ShopErrorRateHigh)
- 2026-11-28 05:19:24 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-28 05:19:24 UTC decision: HANDOVER - the model: The new ShopErrorRateHigh alert has the same cause: shop-blue's database connection pool is exhausted, which no fix on the list addresses. Payments is healthy, there was no deploy to roll back, and memory and logs are fine, so a person needs to look at the blue database pool.
- 2026-11-28 05:19:39 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-28 05:19:39 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
