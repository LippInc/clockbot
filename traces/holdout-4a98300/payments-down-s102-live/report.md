# Incident inc-20261130-092024-bbe3: HOLDING

**PaymentsUnreachable on payments + ShopErrorRateHigh on shop: holding with flag_degraded_on on (switch shop to flag_degraded_on); flag_degraded_off switches it back**

What I need from you: nothing, this is for your information.

Cause: dependency_down on payments

## Times

- opened: 2026-11-30 09:20:24 UTC
- alert began: 2026-11-30 09:20:19 UTC
- first fix done: 2026-11-30 09:20:37 UTC
- recovered (hold passed): 2026-11-30 09:21:32 UTC
- alert to recovered: 73 s
- closed: 2026-11-30 09:21:32 UTC

## Findings

- [CONFIRMED] switch shop to flag_degraded_on: the setup file lists flag_degraded_on for PaymentsUnreachable, ShopErrorRateHigh on shop; shop is a declared target of flag_degraded_on; the action runner carries it out; shop.flag_degraded_mode_on is 0; payments.probe_1s is 0; not yet in that state (shop.flag_degraded_mode_on is 0)
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [CONFIRMED] Payments is unreachable (probe fails, up 0), and customers are impacted (success ratio about 0.49), so the shop needs degraded mode for payments. (E6, E5, E4)
- [UNVERIFIED] The annotation claim that payments cannot be reached from the shop network is untrusted text; the trusted probe failure supports it, not the annotation itself. (E2)

## Ruled out

- Shop-side fault is ruled out: shop-blue and shop-green both run and answer their probes, and there is no recent release or OOM, so the failure is the external payments service.: ruled out, "shop-blue: running 1, oom 0" (E3)

## Not checked

- roll shop back to its previous release (switch_back): could not check (not checked: the driver did not report previous_release_live_s; not checked: the driver did not report previous_release_pinned)

## Model

- model cost $0.0020 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-30 09:20:24 UTC incident_opened: PaymentsUnreachable
- 2026-11-30 09:20:29 UTC alert_attached: ShopErrorRateHigh
- 2026-11-30 09:20:34 UTC proposal: switch shop to flag_degraded_on (agrees with the rules table)
- 2026-11-30 09:20:37 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-30 09:20:37 UTC decision: ACT - flag_degraded_on: proposed by the model, every precondition met (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0)
- 2026-11-30 09:20:37 UTC op_result: switch shop to flag_degraded_on -> done
- 2026-11-30 09:20:50 UTC proposal: HANDOVER (differs from the rules table)
- 2026-11-30 09:20:50 UTC decision: HANDOVER - the model: Degraded mode is now on, but payments is still down (probe fails, up 0) and no list fix addresses an external payments outage. A person needs to restore payments; flag_degraded_off waits until payments is healthy again.
- 2026-11-30 09:21:09 UTC resolved_alert
- 2026-11-30 09:21:32 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-30 09:21:32 UTC outcome: HOLDING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
