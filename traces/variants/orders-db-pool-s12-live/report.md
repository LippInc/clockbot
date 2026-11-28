# Incident inc-20261128-050954-9951: HANDOVER

**ShopLatencyHigh + ShopErrorRateHigh: still down, handed over: the model handed over: The new ShopErrorRateHigh alert is the same fault: the active blue color returns 500s (about 8%) while customers see 0.84 success. The re-read ledger still shows no deploy, so switch_back has no basis. Payments is healthy, so degraded_mode does not apply, and memory and logs are fine. A person needs to look at blue's database connection pool.**

What I need from you: your turn. the model handed over: The new ShopErrorRateHigh alert is the same fault: the active blue color returns 500s (about 8%) while customers see 0.84 success. The re-read ledger still shows no deploy, so switch_back has no basis. Payments is healthy, so degraded_mode does not apply, and memory and logs are fine. A person needs to look at blue's database connection pool.

Cause: unknown on unknown

## Times

- opened: 2026-11-28 05:09:54 UTC
- alert began: 2026-11-28 05:09:49 UTC
- closed: 2026-11-28 05:10:31 UTC

## Findings

- [ONE SOURCE] customers are affected: success ratio 0.787, checkout p95 1.95 s (client metrics)
- [ONE SOURCE] customers are affected: success ratio 0.783, checkout p95 1.95 s (client metrics)
- [ONE SOURCE] Customers are hurt: checkout success is well below target and checkout p95 is above 1 s. (E17, E18)
- [ONE SOURCE] The active blue color is returning 500 errors at about 8%, while green has none. (E8, E20)
- [UNVERIFIED] Blue's 500 errors look like database connection pool exhaustion (QueuePool limit reached, connections timing out). Only untrusted log text says this, so it is not confirmed; no fix on the list addresses a database. (E21)

## Ruled out

- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- Payments is not the cause: it is up, has no errors, and answers fast, so degraded_mode is not justified by the runbook condition.: ruled out, "payments_up: all=1" (E19)
- A bad deploy is not the cause: the deploy ledger has no entries in the last 30 minutes, so switch_back has no basis.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- Memory and log volume are not the cause: memory is flat or falling and the log volume is nearly empty, so no restart or compress fix applies.: ruled out, "memory_ratio: blue=0.2089" (E12)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0046 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 05:09:54 UTC incident_opened: ShopLatencyHigh
- 2026-11-28 05:09:59 UTC alert_attached: ShopErrorRateHigh
- 2026-11-28 05:10:10 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-28 05:10:10 UTC decision: HANDOVER - the model: Customers are failing (checkout success 0.84, p95 1.9 s) because the active blue color returns 500s, apparently from database pool exhaustion. No fix on the list addresses that: payments is healthy, so degraded_mode does not apply, there is no recent deploy, and memory and logs are fine. A person needs to check blue's database connection pool.
- 2026-11-28 05:10:10 UTC handover_settle_end: waited 0.0 s, an alert joined (ShopErrorRateHigh)
- 2026-11-28 05:10:16 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-28 05:10:16 UTC decision: HANDOVER - the model: The new ShopErrorRateHigh alert is the same fault: the active blue color returns 500s (about 8%) while customers see 0.84 success. The re-read ledger still shows no deploy, so switch_back has no basis. Payments is healthy, so degraded_mode does not apply, and memory and logs are fine. A person needs to look at blue's database connection pool.
- 2026-11-28 05:10:31 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-28 05:10:31 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
