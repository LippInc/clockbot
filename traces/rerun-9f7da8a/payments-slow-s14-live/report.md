# Incident inc-20261128-062909-d817: HOLDING

**ShopLatencyHigh: holding in degraded mode (set degraded_mode to on); orders are queued and charged when payments is back**

What I need from you: nothing, this is for your information.

Cause: dependency_slow on payments

## Times

- opened: 2026-11-28 06:29:09 UTC
- alert began: 2026-11-28 06:29:04 UTC
- first fix done: 2026-11-28 06:29:31 UTC
- recovered (hold passed): 2026-11-28 06:30:22 UTC
- alert to recovered: 79 s
- closed: 2026-11-28 06:30:22 UTC

## Findings

- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_checkout_p95_s 0.0475, client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] Checkout latency is high because calls to payments are slow and its health probe fails, not because of the shop itself. (E4, E14, E11)
- [ONE SOURCE] Customers are affected: client success ratio is below 0.99 and client checkout p95 is above 1 s. (E17, E18)
- [INFERRED] After the degraded_mode fix, the flag is on and no other runbook condition holds: no rotated log files, log volume is far below 85 percent, log level is already info, and memory was not high. (E25, E26, E12)

## Ruled out

- A bad deploy is ruled out: no deploys in the last 30 minutes and no 5xx errors on the active blue color.: ruled out, "no entries" (E5)
- Memory exhaustion and log volume are ruled out on blue: memory ratio is about 0.21 and log volume is under 1 percent.: ruled out, "memory_ratio: blue=0.2104" (E12)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0032 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-28 06:29:09 UTC incident_opened: ShopLatencyHigh
- 2026-11-28 06:29:22 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 06:29:27 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:29:27 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments is slow or fails its health probe (a timeout counts as failing))
- 2026-11-28 06:29:31 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 06:29:46 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 06:29:46 UTC decision: NO_ACTION - the model: The degraded_mode=on fix is in place and no other runbook condition holds: memory is about 0.21, the log volume is under 1 percent with no rotated files, and the log level is already info. Code will verify recovery on customer numbers, which may take about 30 s to clear.
- 2026-11-28 06:30:09 UTC resolved_alert
- 2026-11-28 06:30:22 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 06:30:22 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
