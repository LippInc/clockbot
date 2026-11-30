# Incident inc-20261130-100204-214a: HOLDING

**PaymentsUnreachable on payments + ShopErrorRateHigh on shop: holding with flag_degraded_on on (switch shop to flag_degraded_on); flag_degraded_off switches it back**

What I need from you: nothing, this is for your information.

Cause: dependency_down on payments

## Times

- opened: 2026-11-30 10:02:04 UTC
- alert began: 2026-11-30 10:01:59 UTC
- first fix done: 2026-11-30 10:02:19 UTC
- recovered (hold passed): 2026-11-30 10:03:12 UTC
- alert to recovered: 73 s
- closed: 2026-11-30 10:03:12 UTC

## Findings

- [CONFIRMED] switch shop to flag_degraded_on: the setup file lists flag_degraded_on for PaymentsUnreachable, ShopErrorRateHigh on shop; shop is a declared target of flag_degraded_on; the action runner carries it out; shop.flag_degraded_mode_on is 0; payments.probe_1s is 0; not yet in that state (shop.flag_degraded_mode_on is 0)
- [CONFIRMED] recovery check: recovered, every recovery line held for 20 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] Payments is unreachable from the shop network (probe fails), and customers are impacted (client success ratio below 0.99). (E6, E4)
- [CONFIRMED] Degraded mode is off and payments is down, so turning degraded mode on lets the shop queue orders while payments is unreachable. (E11, E6)

## Ruled out

- Shop's own containers are not the cause: both colors run and answer their probes, so a bad deploy or memory fault is not the issue.: ruled out, "shop-blue: running 1, oom 0" (E3)

## Not checked

- roll shop back to its previous release (switch_back): could not check (not checked: the driver did not report previous_release_live_s; not checked: the driver did not report previous_release_pinned)

## Model

- model cost $0.0020 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 10:02:04 UTC incident_opened: PaymentsUnreachable
- 2026-11-30 10:02:08 UTC alert_attached: ShopErrorRateHigh
- 2026-11-30 10:02:15 UTC proposal: switch shop to flag_degraded_on (agrees with the rules table)
- 2026-11-30 10:02:19 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 10:02:19 UTC decision: ACT - flag_degraded_on: proposed by the model, every precondition met (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0)
- 2026-11-30 10:02:19 UTC op_result: switch shop to flag_degraded_on -> done
- 2026-11-30 10:02:33 UTC proposal: HANDOVER (differs from the rules table)
- 2026-11-30 10:02:33 UTC decision: HANDOVER - the model: flag_degraded_on is on, but payments still fails its probe (up 0) and client success is 0.33 on the readings taken right after the switch, so the shop is still impacted. No fix on the list restores payments itself; a person needs to check the payments service and its network path from the shop.
- 2026-11-30 10:02:58 UTC resolved_alert
- 2026-11-30 10:03:12 UTC verify_result: RECOVERED - every recovery line held for 20 s
- 2026-11-30 10:03:12 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
