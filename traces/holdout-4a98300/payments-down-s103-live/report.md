# Incident inc-20261130-094134-fe0e: HOLDING

**PaymentsUnreachable on payments + ShopErrorRateHigh on shop: holding with flag_degraded_on on (switch shop to flag_degraded_on); flag_degraded_off switches it back**

What I need from you: nothing, this is for your information.

Cause: dependency_down on payments

## Times

- opened: 2026-11-30 09:41:34 UTC
- alert began: 2026-11-30 09:41:29 UTC
- first fix done: 2026-11-30 09:41:52 UTC
- recovered (hold passed): 2026-11-30 09:42:42 UTC
- alert to recovered: 73 s
- closed: 2026-11-30 09:42:42 UTC

## Findings

- [CONFIRMED] switch shop to flag_degraded_on: the setup file lists flag_degraded_on for PaymentsUnreachable, ShopErrorRateHigh on shop; shop is a declared target of flag_degraded_on; the action runner carries it out; shop.flag_degraded_mode_on is 0; payments.probe_1s is 0; not yet in that state (shop.flag_degraded_mode_on is 0)
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] The payments service is unreachable from the shop: its health probe fails and it reports up 0, which is hurting checkout (client success ratio 0.51). (E6, E5, E4)
- [ONE SOURCE] The shop itself is not the fault: the shop-blue and shop-green containers are running and their probes answer, and degraded mode is not yet on. (E3, E12)
- [INFERRED] Payments is down and the shop has no degraded-mode fallback on, so the fix is to turn on degraded mode so orders are queued instead of failing. (E13, E12)
- [INFERRED] After degraded mode was turned on, payments is still down (probe fails, up 0); the checkout success ratio is still low, which is expected from the rolling rate right after the change. No other fix on the list applies to payments. (E16, E14)

## Ruled out

- Disk and recent deploys are ruled out as the cause: the log volume is nearly empty and no ops ran in the last hour.: ruled out, "log volume 0.003052 used" (E7)

## Not checked

- roll shop back to its previous release (switch_back): could not check (not checked: the driver did not report previous_release_live_s; not checked: the driver did not report previous_release_pinned)

## Model

- model cost $0.0026 for 6 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 09:41:34 UTC incident_opened: PaymentsUnreachable
- 2026-11-30 09:41:38 UTC alert_attached: ShopErrorRateHigh
- 2026-11-30 09:41:48 UTC proposal: switch shop to flag_degraded_on (agrees with the rules table)
- 2026-11-30 09:41:51 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 09:41:51 UTC decision: ACT - flag_degraded_on: proposed by the model, every precondition met (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0)
- 2026-11-30 09:41:52 UTC op_result: switch shop to flag_degraded_on -> done
- 2026-11-30 09:42:07 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-30 09:42:07 UTC decision: NO_ACTION - the model: Degraded mode is now on, so the shop queues orders while payments stays down; the fault is external to the shop and no other fix on the list applies. Recovery is for the verifier to confirm on the rolling impact readings.
- 2026-11-30 09:42:28 UTC resolved_alert
- 2026-11-30 09:42:42 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 09:42:42 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
