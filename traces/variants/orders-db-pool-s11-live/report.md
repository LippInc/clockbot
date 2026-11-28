# Incident inc-20261128-045959-a9c0: HANDOVER

**ShopLatencyHigh + ShopErrorRateHigh: still down, handed over: the model handed over: Both alerts come from the active blue color returning 500s, apparently from database pool exhaustion, which no fix on the list can address. Payments is healthy so degraded mode does not apply, there was no deploy so switch_back does not apply, and memory and logs are fine. A person needs to check blue's database connection pool.**

What I need from you: your turn. the model handed over: Both alerts come from the active blue color returning 500s, apparently from database pool exhaustion, which no fix on the list can address. Payments is healthy so degraded mode does not apply, there was no deploy so switch_back does not apply, and memory and logs are fine. A person needs to check blue's database connection pool.

Cause: unknown on unknown

## Times

- opened: 2026-11-28 04:59:59 UTC
- alert began: 2026-11-28 04:59:54 UTC
- closed: 2026-11-28 05:00:39 UTC

## Findings

- [ONE SOURCE] customers are affected: success ratio 0.787, checkout p95 1.95 s (client metrics)
- [ONE SOURCE] customers are affected: success ratio 0.787, checkout p95 1.95 s (client metrics)
- [UNVERIFIED] Checkout failures on the active blue color are 500s with a database connection-pool exhaustion message, which would explain the high checkout latency. (E21)
- [ONE SOURCE] Blue is serving the customer errors: its 5xx ratio is high while green's is zero, and blue is the active color. (E8, E3)
- [ONE SOURCE] Customers are hurt now: client success is below 0.99 and client checkout p95 is above 1 s, so this is not a loose alert. (E17, E18)
- [INFERRED] The ShopErrorRateHigh alert is the same incident as the latency alert: the error ratio on the active blue color is the 5xx ratio, and no fix on the list addresses it. (E8, E9)

## Ruled out

- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- Payments is healthy, so the degraded_mode condition (payments slow or failing its probe) does not hold; payments is not the cause.: ruled out, "payments_p95_s: blue=0.0475" (E14)
- A recent bad deploy is ruled out as the trigger for switch_back: the deploy ledger shows no deploys in the last 30 minutes and no ops ran in the last hour.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- Memory and log volume are not the problem: memory is flat or falling and the log volume is nearly empty, so restart and compress fixes do not apply.: ruled out, "memory_growth_bytes_per_s: blue=-1515" (E13)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0053 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 04:59:59 UTC incident_opened: ShopLatencyHigh
- 2026-11-28 05:00:09 UTC alert_attached: ShopErrorRateHigh
- 2026-11-28 05:00:17 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-28 05:00:17 UTC decision: HANDOVER - the model: Customers are failing (client success 0.79, checkout p95 about 1.9 s) because the active blue color returns 500s, apparently from database pool exhaustion. No fix on the list addresses that: payments is healthy so degraded mode does not apply, there was no deploy so switch_back does not apply, and memory and logs are fine. A person needs to look at blue's database connection pool.
- 2026-11-28 05:00:17 UTC handover_settle_end: waited 0.0 s, an alert joined (ShopErrorRateHigh)
- 2026-11-28 05:00:24 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-28 05:00:24 UTC decision: HANDOVER - the model: Both alerts come from the active blue color returning 500s, apparently from database pool exhaustion, which no fix on the list can address. Payments is healthy so degraded mode does not apply, there was no deploy so switch_back does not apply, and memory and logs are fine. A person needs to check blue's database connection pool.
- 2026-11-28 05:00:39 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-28 05:00:39 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
