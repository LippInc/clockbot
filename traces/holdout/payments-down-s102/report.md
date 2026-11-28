# Incident inc-20261127-232348-af12: HOLDING

**PaymentsUnreachable + ShopErrorRateHigh: holding in degraded mode (set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: dependency_down on payments

## Times

- opened: 2026-11-27 23:23:48 UTC
- alert began: 2026-11-27 23:23:44 UTC
- first fix done: 2026-11-27 23:24:06 UTC
- recovered (hold passed): 2026-11-27 23:24:53 UTC
- alert to recovered: 69 s
- closed: 2026-11-27 23:24:53 UTC

## Findings

- [CONFIRMED] set degraded_mode to on: listed in the runbook of PaymentsUnreachable, ShopErrorRateHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The payments service is down: its health probe fails and monitoring reports it down, so shop-blue's checkout calls to payments fail with 502s. (E4, E19, E20)
- [ONE SOURCE] Customers are harmed now: checkout success is well under target and checkout latency is fine, so this is a payments outage hitting checkout, not a slowdown. (E17, E18)
- [UNVERIFIED] Green's old KeyError 500s are not current: green carries almost no traffic now and those errors are from earlier, so they do not justify a fix; this is not verified by a live probe. (E10)

## Ruled out

- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- A bad deploy is not the cause: the deploy ledger shows no recent deploys, so switch_back does not apply.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- Memory and log volume are not the cause: memory is flat and the log volume is nearly empty, so restart and compress fixes do not apply.: ruled out, "memory_growth_bytes_per_s: blue=-6031, green=-4896" (E13)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0033 for 3 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:23:48 UTC incident_opened: PaymentsUnreachable
- 2026-11-27 23:23:58 UTC alert_attached: ShopErrorRateHigh
- 2026-11-27 23:24:03 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-27 23:24:05 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:24:05 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments fails its health probe)
- 2026-11-27 23:24:06 UTC op_result: set degraded_mode to on -> done
- 2026-11-27 23:24:17 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:24:17 UTC decision: NO_ACTION - the model: degraded_mode is now on, which is the runbook fix for payments failing its probe. No other fix on the list has its condition met: no recent deploy, memory is flat, and the log volume is nearly empty. Code should verify customer recovery over the next 30 seconds; payments itself is still down and needs a person.
- 2026-11-27 23:24:38 UTC resolved_alert
- 2026-11-27 23:24:53 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 23:24:53 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
