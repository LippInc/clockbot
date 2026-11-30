# Incident inc-20261130-125049-87eb: HOLDING

**PaymentsUnreachable on payments + ShopErrorRateHigh on shop: holding with flag_degraded_on on (switch shop to flag_degraded_on); flag_degraded_off switches it back**

What I need from you: nothing, this is for your information.

Cause: dependency_down on payments

## Times

- opened: 2026-11-30 12:50:49 UTC
- alert began: 2026-11-30 12:50:44 UTC
- first fix done: 2026-11-30 12:51:05 UTC
- recovered (hold passed): 2026-11-30 12:52:06 UTC
- alert to recovered: 82 s
- closed: 2026-11-30 12:52:06 UTC

## Findings

- [CONFIRMED] switch shop to flag_degraded_on: the setup file lists flag_degraded_on for PaymentsUnreachable, ShopErrorRateHigh on shop; shop is a declared target of flag_degraded_on; the action runner carries it out; shop.flag_degraded_mode_on is 0; payments.probe_1s is 0; not yet in that state (shop.flag_degraded_mode_on is 0)
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] The external payments service is unreachable from the shop network: its probe fails and up is 0, and customer success ratio is below the 0.99 impact line. (E6, E5, E4)
- [INFERRED] Degraded mode is not yet on, and payments is down, so the runbook fix flag_degraded_on applies. (E12, E13)

## Ruled out

- Shop containers are not the cause: both shop-blue and shop-green are running with no OOM and the payments fault is external.: ruled out, "shop-blue: running 1, oom 0" (E3)

## Not checked

- roll shop back to its previous release (switch_back): could not check (not checked: the driver did not report previous_release_live_s; not checked: the driver did not report previous_release_pinned)

## Model

- model cost $0.0022 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 12:50:49 UTC incident_opened: PaymentsUnreachable
- 2026-11-30 12:50:54 UTC alert_attached: ShopErrorRateHigh
- 2026-11-30 12:51:02 UTC proposal: switch shop to flag_degraded_on (agrees with the rules table)
- 2026-11-30 12:51:04 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 12:51:04 UTC decision: ACT - flag_degraded_on: proposed by the model, every precondition met (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0)
- 2026-11-30 12:51:05 UTC op_result: switch shop to flag_degraded_on -> done
- 2026-11-30 12:51:18 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 12:51:18 UTC decision: NO_ACTION - the model: flag_degraded_on ran and degraded mode is now on. No other fix on the list addresses an unreachable payments service, and flag_degraded_off needs payments up, which it is not. The success ratio is a rolling rate that still counts pre-fix requests, so code should wait and verify; payments itself remains down and needs its owner.
- 2026-11-30 12:51:44 UTC resolved_alert
- 2026-11-30 12:52:06 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 12:52:06 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
