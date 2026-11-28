# Incident inc-20261128-051534-9a5d: RESOLVED

**ShopErrorRateHigh + ShopLatencyHigh: fixed but running with a safety switch on (switch traffic back to the previous version, set degraded_mode to on)**

What I need from you: nothing, this is for your information.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 05:15:34 UTC
- alert began: 2026-11-28 05:15:29 UTC
- first fix done: 2026-11-28 05:15:53 UTC
- recovered (hold passed): 2026-11-28 05:17:01 UTC
- alert to recovered: 92 s
- closed: 2026-11-28 05:18:34 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 22 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 32.1%; shop-blue health probe passed (200)
- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The green (v2) deploy is returning 5xx on checkout, and the previous version blue is serving with no 5xx. (E5, E8, E4)
- [ONE SOURCE, part untrusted: E23] Green's 500 errors on /checkout come from a KeyError in pricing.apply_discount, a code fault in the new version. (E22, E23)
- [ONE SOURCE] Customers are hurt: client success ratio is 0.6724 and client checkout p95 is above 1 s, so this is a real incident and not a loose alert. (E17, E18)
- [INFERRED] The deploy of green happened shortly before the alert fired, and its 5xx began at the same time, which points to the deploy as the cause.

## Ruled out

- set degraded_mode to off: ruled out, degraded_mode is off (platform)
- Payments is not the cause: its error rate is zero on both colors, although its health probe fails and degraded mode is not the fix for this fault.: ruled out, "payments_error_rate: blue=0, green=0" (E15)
- Log volume, memory and the 4xx rate are not the cause: log volume is far below full, memory is flat, and 4xx is zero.: ruled out, "log_volume_ratio: blue=0.004639, green=0.004272" (E16)

## Not checked

- metrics payments_p95_s: failed (metrics:payments_p95_s: status 400: {"detail":"color must be blue or green"})

## Model

- model cost $0.0578 for 7 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-28 05:15:34 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 05:15:34 UTC alert_attached: ShopLatencyHigh
- 2026-11-28 05:15:47 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-28 05:15:49 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 05:15:49 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 05:15:53 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 05:16:08 UTC proposal: NO_ACTION (differs from the rules table)
- 2026-11-28 05:16:08 UTC escalation: to claude-sonnet-5-5 on the model proposes NO_ACTION; the rules table's concrete answer is a fix with every precondition met; the evidence contradicts nothing to fix: customer impact is impact
- 2026-11-28 05:16:21 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 05:16:24 UTC resolved_alert
- 2026-11-28 05:16:26 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 05:16:26 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments fails its health probe)
- 2026-11-28 05:16:30 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 05:16:41 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 05:16:41 UTC decision: NO_ACTION - the model: Both fixes have run: traffic is back on blue and degraded_mode is on. No other fix applies, since log volume is about 1 % and memory is flat. Code should now verify recovery on customer impact. Payments is still failing its probe, so someone needs to look at it, and degraded_mode should go back off once it recovers.
- 2026-11-28 05:17:01 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 05:17:01 UTC outcome: HOLDING
- 2026-11-28 05:17:01 UTC page: fyi
- 2026-11-28 05:17:01 UTC holding
- 2026-11-28 05:17:14 UTC resolved_alert
- 2026-11-28 05:18:34 UTC decision: NO_ACTION - set_flag:degraded_mode=off: already in place
- 2026-11-28 05:18:34 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
