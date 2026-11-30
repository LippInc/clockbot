# Incident inc-20261130-102334-1ed6: HOLDING

**PaymentsUnreachable on payments + ShopErrorRateHigh on shop: holding with flag_degraded_on on (switch shop to flag_degraded_on); flag_degraded_off switches it back**

What I need from you: nothing, this is for your information.

Cause: dependency_down on payments

## Times

- opened: 2026-11-30 10:23:34 UTC
- alert began: 2026-11-30 10:23:29 UTC
- first fix done: 2026-11-30 10:24:05 UTC
- recovered (hold passed): 2026-11-30 10:25:02 UTC
- alert to recovered: 93 s
- closed: 2026-11-30 10:25:03 UTC

## Findings

- [CONFIRMED] switch shop to flag_degraded_on: the setup file lists flag_degraded_on for PaymentsUnreachable, ShopErrorRateHigh on shop; shop is a declared target of flag_degraded_on; the action runner carries it out; shop.flag_degraded_mode_on is 0; payments.probe_1s is 0; not yet in that state (shop.flag_degraded_mode_on is 0)
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] The payments service is unreachable from the shop: its health probe fails and its up metric is 0, and client success is 0.60, so customers are impacted. (E6, E5, E4)
- [INFERRED] Degraded mode should be switched on so the shop queues orders while payments is unreachable; the runbook condition holds (flag off, payments probe failing). (E12, E13)
- [INFERRED] After degraded mode was switched on, payments is still down (probe fails, up 0), and client success is still below target (0.41); no fix on the list repairs payments, which the shop does not run. (E16, E14)

## Ruled out

- The fault is not a bad shop release or a log or memory problem: shop-blue and shop-green are running and their probes pass, and the log volume is nearly empty.: ruled out, "probe ok" (E3)

## Not checked

- roll shop back to its previous release (switch_back): could not check (not checked: the driver did not report previous_release_live_s; not checked: the driver did not report previous_release_pinned)

## Model

- model cost $0.0023 for 6 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 10:23:34 UTC incident_opened: PaymentsUnreachable
- 2026-11-30 10:23:38 UTC alert_attached: ShopErrorRateHigh
- 2026-11-30 10:23:59 UTC proposal: switch shop to flag_degraded_on (agrees with the rules table)
- 2026-11-30 10:24:05 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 10:24:05 UTC decision: ACT - flag_degraded_on: proposed by the model, every precondition met (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0)
- 2026-11-30 10:24:05 UTC op_result: switch shop to flag_degraded_on -> done
- 2026-11-30 10:24:21 UTC proposal: HANDOVER (differs from the rules table)
- 2026-11-30 10:24:21 UTC decision: HANDOVER - the model: Degraded mode is now on, but payments is still unreachable (probe fails, up 0) and client success is 0.41. The payments service is external and no fix on the list repairs it, so a person needs to restore payments connectivity from the shop network.
- 2026-11-30 10:24:38 UTC resolved_alert
- 2026-11-30 10:25:02 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 10:25:03 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
