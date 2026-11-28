# Incident inc-20261128-054259-beb0: HANDOVER

**ShopLatencyHigh + ShopErrorRateHigh: still down, handed over: the model handed over: The new ShopErrorRateHigh alert shares the cause: shop-blue is returning 5xx on checkout, with customer success at 0.85. switch_back is blocked because the ledger shows no deploy, payments is healthy, and memory and logs are fine, so no allowed fix applies. A person needs to check blue's database connection pool.**

What I need from you: your turn. the model handed over: The new ShopErrorRateHigh alert shares the cause: shop-blue is returning 5xx on checkout, with customer success at 0.85. switch_back is blocked because the ledger shows no deploy, payments is healthy, and memory and logs are fine, so no allowed fix applies. A person needs to check blue's database connection pool.

Cause: unknown on unknown

## Times

- opened: 2026-11-28 05:42:59 UTC
- alert began: 2026-11-28 05:42:54 UTC
- closed: 2026-11-28 05:43:39 UTC

## Findings

- [ONE SOURCE] customers are affected: success ratio 0.833, checkout p95 1.95 s (client metrics)
- [ONE SOURCE] customers are affected: success ratio 0.833, checkout p95 1.95 s (client metrics)
- [CONFIRMED] shop-blue, the active color, is returning 5xx errors on checkout and is the source of the customer impact. (E8, E20, E17)
- [UNVERIFIED] The cause in shop-blue appears to be a database connection pool being exhausted on /checkout; this is only stated in untrusted log text and no trusted source confirms it. (E21)
- [UNVERIFIED] No fix on the list addresses the blue database connection-pool fault. Customers are affected (success ratio 0.85), so this needs a person. (E17)
- [CONFIRMED] The new ShopErrorRateHigh alert has the same cause as the latency alert: 5xx errors from shop-blue. switch_back is blocked because no deploy is in the ledger, so no fix on the list applies. (E8, E28, E27)

## Ruled out

- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- Payments is not the cause: it answers its probe and its latency and error rate are normal.: ruled out, "payments_up: all=1" (E19)
- A bad recent deploy is not the cause: the deploy ledger has no entries in the last 30 minutes.: ruled out, "no entries" (E5)
- Memory exhaustion is not the cause: blue memory is flat at about 20 percent and not growing.: ruled out, "blue=0.2061" (E12)
- The log volume is not the cause: it is well under capacity and no rotated files exist to compress.: ruled out, "log_volume_ratio: blue=0.003296" (E16)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0048 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 05:42:59 UTC incident_opened: ShopLatencyHigh
- 2026-11-28 05:43:09 UTC alert_attached: ShopErrorRateHigh
- 2026-11-28 05:43:15 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-28 05:43:15 UTC decision: HANDOVER - the model: Blue, the active color, is returning 5xx errors on checkout and customer success is 0.85. Payments is healthy and no deploy, memory or log-volume condition holds, so no allowed fix addresses this. The blue logs point to a database connection pool being exhausted, which needs a person to look at the database and pool settings.
- 2026-11-28 05:43:15 UTC handover_settle_end: waited 0.0 s, an alert joined (ShopErrorRateHigh)
- 2026-11-28 05:43:24 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-28 05:43:24 UTC decision: HANDOVER - the model: The new ShopErrorRateHigh alert shares the cause: shop-blue is returning 5xx on checkout, with customer success at 0.85. switch_back is blocked because the ledger shows no deploy, payments is healthy, and memory and logs are fine, so no allowed fix applies. A person needs to check blue's database connection pool.
- 2026-11-28 05:43:39 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-28 05:43:39 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
