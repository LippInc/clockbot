# Incident inc-20261130-084234-ab02: HOLDING

**PaymentsUnreachable on payments + ShopErrorRateHigh on shop: holding with flag_degraded_on on (switch shop to flag_degraded_on); flag_degraded_off switches it back**

What I need from you: nothing, this is for your information.

Cause: dependency_down on payments

## Times

- opened: 2026-11-30 08:42:34 UTC
- alert began: 2026-11-30 08:42:29 UTC
- first fix done: 2026-11-30 08:42:49 UTC
- recovered (hold passed): 2026-11-30 08:43:47 UTC
- alert to recovered: 78 s
- closed: 2026-11-30 08:43:47 UTC

## Findings

- [CONFIRMED] switch shop to flag_degraded_on: the setup file lists flag_degraded_on for PaymentsUnreachable, ShopErrorRateHigh on shop; shop is a declared target of flag_degraded_on; the action runner carries it out; shop.flag_degraded_mode_on is 0; payments.probe_1s is 0; not yet in that state (shop.flag_degraded_mode_on is 0)
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] Payments is unreachable: its health probe fails and payments up is 0, while shop checkout success has dropped below the 0.99 impact line. (E6, E5, E4)
- [CONFIRMED] The degraded-mode flag is off and the payments probe is failing, so the shop should queue orders instead of failing checkout. (E11, E6)
- [INFERRED] After flag_degraded_on, payments is still down (probe fails, up 0) and client success is still below the impact line. No other fix on the list addresses an external payments outage. (E15, E13)

## Ruled out

- Shop's own containers are not the cause: both shop-blue and shop-green are running and probe ok, so restarts are not indicated.: ruled out, "shop-blue: running 1" (E3)

## Not checked

- roll shop back to its previous release (switch_back): could not check (not checked: the driver did not report previous_release_live_s; not checked: the driver did not report previous_release_pinned)

## Model

- model cost $0.0021 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 08:42:34 UTC incident_opened: PaymentsUnreachable
- 2026-11-30 08:42:39 UTC alert_attached: ShopErrorRateHigh
- 2026-11-30 08:42:45 UTC proposal: switch shop to flag_degraded_on (agrees with the rules table)
- 2026-11-30 08:42:48 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 08:42:48 UTC decision: ACT - flag_degraded_on: proposed by the model, every precondition met (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0)
- 2026-11-30 08:42:49 UTC op_result: switch shop to flag_degraded_on -> done
- 2026-11-30 08:43:03 UTC proposal: HANDOVER (differs from the rules table)
- 2026-11-30 08:43:03 UTC decision: HANDOVER - the model: Payments is down outside this app and still failing its probe after flag_degraded_on ran; client success is 0.3533. No remaining fix on the list addresses an external payments outage, so a person needs to check payments.
- 2026-11-30 08:43:29 UTC resolved_alert
- 2026-11-30 08:43:47 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 08:43:47 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
