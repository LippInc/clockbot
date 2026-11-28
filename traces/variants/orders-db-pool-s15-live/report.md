# Incident inc-20261128-055249-7d15: HANDOVER

**ShopLatencyHigh + ShopErrorRateHigh: still down, handed over: the model handed over: The new ShopErrorRateHigh alert is the same fault: blue returns 5xx on checkout (5xx ratio 0.09837) while green is idle. No allowed fix matches: payments is healthy, there was no recent deploy, and memory and logs are fine. The likely cause is blue's database connection pool, which no fix on the list addresses, so a person needs to look at it.**

What I need from you: your turn. the model handed over: The new ShopErrorRateHigh alert is the same fault: blue returns 5xx on checkout (5xx ratio 0.09837) while green is idle. No allowed fix matches: payments is healthy, there was no recent deploy, and memory and logs are fine. The likely cause is blue's database connection pool, which no fix on the list addresses, so a person needs to look at it.

Cause: unknown on unknown

## Times

- opened: 2026-11-28 05:52:49 UTC
- alert began: 2026-11-28 05:52:44 UTC
- closed: 2026-11-28 05:53:26 UTC

## Findings

- [ONE SOURCE] customers are affected: success ratio 0.730, checkout p95 1.95 s (client metrics)
- [ONE SOURCE] customers are affected: success ratio 0.733, checkout p95 1.95 s (client metrics)
- [ONE SOURCE] Customers are hurt: the active color blue returns 5xx on checkout while client success is below target and client checkout p95 is above 1 s. (E8, E17, E18, E3)
- [UNVERIFIED] Blue's checkout 500s look like its database connection pool is exhausted (QueuePool limit reached, connections timing out). This comes only from application log text, so the cause is unconfirmed, and no fix on the list addresses a database pool. (E21)
- [ONE SOURCE] Green is idle (almost no traffic) and its earlier KeyError 500s are not what customers see now, so green is not the current cause and switching to it is not supported by a matching condition. (E10, E8)

## Ruled out

- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- Blue's errors are not caused by payments being slow or failing, so the degraded_mode fix does not match its runbook condition.: ruled out, "payments_up: all=1" (E19)
- A bad deploy is not the cause: no deploy in the ledger in the last 30 minutes, so switch_back does not match its condition.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- Memory is not the cause: blue memory is low and barely growing, so a restart does not match its condition.: ruled out, "memory_ratio: blue=0.2086" (E12)
- Log volume is not the cause: the log volume is nearly empty, so compress_logs and set_flag log_level do not match their conditions.: ruled out, "log volume 0.003296 used of 33554432 bytes" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0045 for 3 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 05:52:49 UTC incident_opened: ShopLatencyHigh
- 2026-11-28 05:52:56 UTC alert_attached: ShopErrorRateHigh
- 2026-11-28 05:53:07 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-28 05:53:07 UTC decision: HANDOVER - the model: Customers are failing (client success 0.7378, checkout p95 1.939 s) because blue returns 5xx on checkout, but no allowed fix matches the evidence: payments is healthy, there was no recent deploy, memory and logs are fine. The blue errors look like a database connection pool problem, which no fix on the list addresses, so a person needs to look at blue's database pool.
- 2026-11-28 05:53:07 UTC handover_settle_end: waited 0.0 s, an alert joined (ShopErrorRateHigh)
- 2026-11-28 05:53:11 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-28 05:53:11 UTC decision: HANDOVER - the model: The new ShopErrorRateHigh alert is the same fault: blue returns 5xx on checkout (5xx ratio 0.09837) while green is idle. No allowed fix matches: payments is healthy, there was no recent deploy, and memory and logs are fine. The likely cause is blue's database connection pool, which no fix on the list addresses, so a person needs to look at it.
- 2026-11-28 05:53:26 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-28 05:53:26 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
