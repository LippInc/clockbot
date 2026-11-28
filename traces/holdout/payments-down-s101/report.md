# Incident inc-20261127-230433-7ee0: HOLDING

**PaymentsUnreachable + ShopErrorRateHigh: holding in degraded mode (set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: dependency_down on payments

## Times

- opened: 2026-11-27 23:04:33 UTC
- alert began: 2026-11-27 23:04:29 UTC
- first fix done: 2026-11-27 23:04:50 UTC
- recovered (hold passed): 2026-11-27 23:05:39 UTC
- alert to recovered: 70 s
- closed: 2026-11-27 23:05:39 UTC

## Findings

- [CONFIRMED] set degraded_mode to on: listed in the runbook of PaymentsUnreachable, ShopErrorRateHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The payments service is down or unreachable from the shop, and shop-blue requests to /checkout fail with 502 as a result. (E4, E19, E20)
- [INFERRED] After the fix, degraded mode is on, and the log volume is still nearly empty, so no further fix's condition holds; payments itself remains down and needs a person to investigate. (E25, E26)

## Ruled out

- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)
- A bad deploy caused the current failure: no deploy happened in the last 30 minutes.: ruled out, "deploy ledger, last 30 min: no entries" (E5)
- The shop-green KeyError 500s are old and not the current fault: green carries almost no traffic and its current 5xx ratio is zero, so switching back to green is not indicated.: ruled out, "error_ratio_5xx: blue=0.2112, green=0" (E8)
- Memory pressure and a full log volume are not the cause: memory is flat and the log volume is nearly empty.: ruled out, "log volume 0.002563 used of 33554432 bytes" (E6)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0037 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-27 23:04:33 UTC incident_opened: PaymentsUnreachable
- 2026-11-27 23:04:38 UTC alert_attached: ShopErrorRateHigh
- 2026-11-27 23:04:47 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-27 23:04:49 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-27 23:04:49 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments fails its health probe)
- 2026-11-27 23:04:50 UTC op_result: set degraded_mode to on -> done
- 2026-11-27 23:05:06 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-27 23:05:06 UTC decision: NO_ACTION - the model: Degraded mode is already on after the fix, and no other fix on the list has its condition met: the log volume is nearly empty and memory is flat. Code will verify customer recovery; payments itself still needs a person to investigate.
- 2026-11-27 23:05:28 UTC resolved_alert
- 2026-11-27 23:05:39 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-27 23:05:39 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
