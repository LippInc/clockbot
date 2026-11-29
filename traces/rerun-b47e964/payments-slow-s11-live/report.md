# Incident inc-20261129-121002-6b3c: RESOLVED

**ShopLatencyHigh on shop: fixed; flag_degraded_on is off again (switch shop to flag_degraded_on, switch shop to flag_degraded_off)**

What I need from you: nothing, this is for your information.

Cause: dependency_slow on payments

## Times

- opened: 2026-11-29 12:10:02 UTC
- alert began: 2026-11-29 12:09:59 UTC
- first fix done: 2026-11-29 12:10:27 UTC
- recovered (hold passed): 2026-11-29 12:11:20 UTC
- alert to recovered: 81 s
- closed: 2026-11-29 12:12:54 UTC

## Findings

- [CONFIRMED] switch shop to flag_degraded_on: the setup file lists flag_degraded_on for ShopLatencyHigh on shop; shop is a declared target of flag_degraded_on; the action runner carries it out; shop.flag_degraded_mode_on is 0; payments.probe_1s is 0; not yet in that state (shop.flag_degraded_mode_on is 0)
- [CONFIRMED] switch shop to flag_degraded_off: the setup file lists flag_degraded_off for ShopLatencyHigh on shop; shop is a declared target of flag_degraded_off; the action runner carries it out; shop.flag_degraded_mode_on is 1; payments.up_min_1m is 1; payments.probe_1s is 1; not yet in that state (shop.flag_degraded_mode_on is 1)
- [CONFIRMED] recovery check: recovered, every recovery line held for 21 s (client.success_ratio 1.0, client.checkout_p95_s 0.0475, shop-blue.up 1.0)
- [ONE SOURCE] Customers are impacted: checkout success ratio is below 0.99 and checkout p95 is above 1 s. (E4)
- [INFERRED] The payments dependency is failing its health probe and responding slowly, so checkout is hurt by payments rather than by shop itself. (E14)
- [INFERRED] After flag_degraded_on, checkout success is back to 1, but checkout p95 is still above 1 s and shop.flag_degraded_mode_on reads 0 although the switch reported completed, so the recovery is not confirmed. (E26, E27)

## Ruled out

- A bad shop release is not the cause: no 5xx errors on the current version, so switch_back does not apply.: ruled out, "shop.error_ratio_5xx 0" (E5)
- Memory is not the cause: no container reports high memory, so restarts do not apply.: ruled out, "shop.memory_high 0" (E5)
- Log volume is not the cause: the log volume is nearly empty and there are no rotated files to compress.: ruled out, "shop.log_volume_ratio 0.001587" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0037 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-29 12:10:02 UTC incident_opened: ShopLatencyHigh
- 2026-11-29 12:10:17 UTC proposal: switch shop to flag_degraded_on (agrees with the rules table)
- 2026-11-29 12:10:24 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-29 12:10:25 UTC decision: ACT - flag_degraded_on: proposed by the model, every precondition met (shop.flag_degraded_mode_on == 0; payments.probe_1s == 0)
- 2026-11-29 12:10:27 UTC op_result: switch shop to flag_degraded_on -> done
- 2026-11-29 12:10:45 UTC proposal: HANDOVER (differs from the rules table)
- 2026-11-29 12:10:45 UTC decision: HANDOVER - the model: I applied flag_degraded_on and checkout success is back to 1, but checkout p95 is still 1.95 s and the degraded-mode reading still shows 0 after a completed switch. No other fix's condition holds, and I cannot retry the same switch, so a person needs to confirm the degraded mode took effect and whether checkout latency is recovering.
- 2026-11-29 12:11:02 UTC resolved_alert
- 2026-11-29 12:11:20 UTC verify_result: RECOVERED - every recovery line held for 21 s
- 2026-11-29 12:11:20 UTC outcome: HOLDING
- 2026-11-29 12:11:20 UTC page: fyi
- 2026-11-29 12:11:20 UTC holding
- 2026-11-29 12:12:53 UTC decision: ACT - flag_degraded_off: every precondition met (shop.flag_degraded_mode_on == 1; payments.up_min_1m >= 1; payments.probe_1s == 1)
- 2026-11-29 12:12:54 UTC op_result: switch shop to flag_degraded_off -> done
- 2026-11-29 12:12:54 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
