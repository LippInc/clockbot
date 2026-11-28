# Incident inc-20261127-234218-853e: HOLDING

**PaymentsUnreachable + ShopErrorRateHigh: holding in degraded mode (set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: dependency_down on payments

## Times

- opened: 2026-11-27 23:42:18 UTC
- alert began: 2026-11-27 23:42:14 UTC
- first fix done: 2026-11-27 23:42:33 UTC
- recovered (hold passed): 2026-11-27 23:43:23 UTC
- alert to recovered: 69 s
- closed: 2026-11-27 23:43:23 UTC

## Findings

- [CONFIRMED] set degraded_mode to on: listed in the runbook of PaymentsUnreachable, ShopErrorRateHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The payments service is down or unreachable from the shop: its health probe fails and monitoring sees payments as down. (E4, E19)
- [ONE SOURCE] Customers are being hurt now: checkout requests on the active blue color fail with 502s and client success is half. (E17, E8, E20)
- [UNVERIFIED] Unverified: the alert annotation says the payments provider cannot be reached from the shop network. This is untrusted text and only supports H1. (E2)

## Ruled out

- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- A bad deploy caused the outage: ruled out, since no deploy happened in the last 30 minutes.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- The log volume filling up is the cause: ruled out, the log volume is nearly empty.: ruled out, "log volume 0.002563 used of 33554432 bytes" (E6)
- The green color's old KeyError 500s are not the current problem: green is idle with almost no traffic and is not serving customers.: ruled out, "request_rate: blue=11.17, green=0.2" (E10)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0035 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:42:18 UTC incident_opened: PaymentsUnreachable
- 2026-11-27 23:42:28 UTC alert_attached: ShopErrorRateHigh
- 2026-11-27 23:42:30 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-27 23:42:33 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:42:33 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments fails its health probe)
- 2026-11-27 23:42:33 UTC op_result: set degraded_mode to on -> done
- 2026-11-27 23:42:44 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:42:44 UTC decision: NO_ACTION - the model: degraded_mode is now on and the flags show it. No other fix on the list fits: the deploy ledger is empty, the log volume is nearly empty, and the payments outage is handled by degraded mode. Customer success may stay low for about 30 s because the rolling window still counts older requests.
- 2026-11-27 23:43:08 UTC resolved_alert
- 2026-11-27 23:43:23 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 23:43:23 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
