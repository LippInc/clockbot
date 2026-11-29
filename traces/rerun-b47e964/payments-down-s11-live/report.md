# Incident inc-20261129-120402-adad: HOLDING

**PaymentsUnreachable on payments + ShopErrorRateHigh on shop: holding with flag_degraded_on on (switch shop to flag_degraded_on); flag_degraded_off switches it back**

What I need from you: nothing, this is for your information.

Cause: dependency_down on payments

## Times

- opened: 2026-11-29 12:04:03 UTC
- alert began: 2026-11-29 12:03:59 UTC
- first fix done: 2026-11-29 12:04:22 UTC
- recovered (hold passed): 2026-11-29 12:05:18 UTC
- alert to recovered: 79 s
- closed: 2026-11-29 12:05:19 UTC

## Findings

- [CONFIRMED] switch shop to flag_degraded_on: the setup file lists flag_degraded_on for PaymentsUnreachable, ShopErrorRateHigh on shop; shop is a declared target of flag_degraded_on; the action runner carries it out; shop.flag_degraded_mode_on is 0; payments.probe_1s is 0; not yet in that state (shop.flag_degraded_mode_on is 0)
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.04773869346733669, shop-blue.up 1.0)
- [CONFIRMED] The payments service is unreachable from the shop network, so client success is degraded (0.78) while checkout latency is still fine. (E6, E5, E4)

## Ruled out

- The shop itself is not the fault: shop-blue and shop-green are both running with no OOM and no recent starts, so restarts or a bad release do not explain it.: ruled out, "shop-blue: running 1, oom 0" (E3)
- Log volume is not the cause: the log volume is 0.005615 used, far below the 85 percent threshold.: ruled out, "log volume 0.005615 used" (E7)

## Not checked

- roll shop back to its previous release (switch_back): could not check (not checked: the driver did not report previous_release_live_s; not checked: the driver did not report previous_release_pinned)

## Model

- model cost $0.0021 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-29 12:04:03 UTC incident_opened: PaymentsUnreachable
- 2026-11-29 12:04:07 UTC alert_attached: ShopErrorRateHigh
- 2026-11-29 12:04:17 UTC proposal: switch shop to flag_degraded_on (agrees with the rules table)
- 2026-11-29 12:04:21 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-29 12:04:21 UTC decision: ACT - flag_degraded_on: proposed by the model, every precondition met (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0)
- 2026-11-29 12:04:22 UTC op_result: switch shop to flag_degraded_on -> done
- 2026-11-29 12:04:36 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-29 12:04:36 UTC decision: NO_ACTION - the model: flag_degraded_on is in place and no other fix on the list has its condition met. Payments is still down (probe fails, up 0), so the outage itself belongs to the external payments owner; the client success ratio is still low right after the switch, which the rolling rate should show on recovery.
- 2026-11-29 12:04:57 UTC resolved_alert
- 2026-11-29 12:05:18 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-29 12:05:19 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
