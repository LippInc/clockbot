# Incident inc-20261127-230953-dd9b: HOLDING

**ShopLatencyHigh: holding in degraded mode (set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: dependency_slow on payments

## Times

- opened: 2026-11-27 23:09:53 UTC
- alert began: 2026-11-27 23:09:49 UTC
- first fix done: 2026-11-27 23:10:18 UTC
- recovered (hold passed): 2026-11-27 23:11:10 UTC
- alert to recovered: 81 s
- closed: 2026-11-27 23:11:10 UTC

## Findings

- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_checkout_p95_s 0.0475, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The payments service is failing its health probe and is slow, and that is what pushes checkout latency up. (E4, E14)
- [ONE SOURCE] Customers are affected: client success ratio is below 0.99 and client checkout p95 is above 1 s. (E17, E18)
- [UNVERIFIED] Green's 500 errors in its logs are on an idle standby color that receives almost no traffic, so they do not explain customer impact on blue. (E22, E10)
- [INFERRED] The runbook condition for degraded mode holds: payments is slow and fails its health probe, and a timeout counts as failing. (E24)

## Ruled out

- A bad deploy is ruled out: no deploy in the ledger and no 5xx on the active blue color.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- Log volume and memory are not the cause: the log volume is nearly empty and memory is flat at about 0.21.: ruled out, "log volume 0.002686 used of 33554432 bytes" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0031 for 3 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:09:53 UTC incident_opened: ShopLatencyHigh
- 2026-11-27 23:10:09 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-27 23:10:14 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:10:14 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments is slow or fails its health probe (a timeout counts as failing))
- 2026-11-27 23:10:18 UTC op_result: set degraded_mode to on -> done
- 2026-11-27 23:10:29 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:10:29 UTC decision: NO_ACTION - the model: Degraded mode is now on, and no other fix's condition holds: no deploy, memory is flat, and the log volume is nearly empty. Code will check customer recovery, since payments still fails its probe and degraded mode needs watching.
- 2026-11-27 23:10:53 UTC resolved_alert
- 2026-11-27 23:11:10 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 23:11:10 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
