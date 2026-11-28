# Incident inc-20261128-070244-9735: HANDOVER

**ShopErrorRateHigh + ShopLatencyHigh: still down, handed over: switching degraded mode off did not complete (a precondition is not met) (tried: switch traffic back to the previous version, set degraded_mode to on)**

What I need from you: your turn. switching degraded mode off did not complete (a precondition is not met)

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 07:02:44 UTC
- alert began: 2026-11-28 07:02:39 UTC
- first fix done: 2026-11-28 07:03:02 UTC
- recovered (hold passed): 2026-11-28 07:04:11 UTC
- alert to recovered: 93 s
- closed: 2026-11-28 07:05:45 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 22 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 26.6%; shop-blue health probe passed (200)
- [CONFIRMED] set degraded_mode to on: listed in the runbook of ShopLatencyHigh; degraded_mode is off; payments probe failed 3 of 3 (timeout 1 s counts as failing)
- [CONFIRMED] set degraded_mode to off: listed in the runbook of ShopLatencyHigh; degraded_mode is on; payments up for the last minute: yes, probe now: ok
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (client_success_ratio 1.0, active_liveness 1.0)
- [CONFIRMED] The green (v2) deploy is faulty: its checkout returns 500s with KeyError 'currency' in pricing.apply_discount, and 5xx on green is 0.26. (E8, E5, E22)
- [ONE SOURCE] The previous version (blue) is healthy: probe answers 200 and its recent logs are all 200s with no 5xx. (E4, E20)
- [CONFIRMED] Payments is failing its health probe (timeouts) and its p95 is about 1.95 s on blue, which is now active. That is a second fault separate from the bad deploy, and it slows checkout. (E28, E30, E4)

## Ruled out

- Payments is not the cause: payments error rate is 0 and payments_up is 1, so degraded mode is not the fix even though the payments probe failed once.: ruled out, "payments_error_rate: blue=0, green=0" (E15)
- Log volume and memory are not the cause: log volume is about 0.7 % full and memory is flat.: ruled out, "log_volume_ratio: blue=0.006592, green=0.006226" (E16)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0559 for 8 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-28 07:02:44 UTC incident_opened: ShopErrorRateHigh
- 2026-11-28 07:02:44 UTC alert_attached: ShopLatencyHigh
- 2026-11-28 07:02:55 UTC proposal: switch traffic back to the previous version (agrees with the rules table)
- 2026-11-28 07:02:58 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 07:02:58 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 07:03:02 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 07:03:18 UTC proposal: NO_ACTION (differs from the rules table)
- 2026-11-28 07:03:18 UTC escalation: to claude-sonnet-5-5 on the model proposes NO_ACTION; the rules table's concrete answer is a fix with every precondition met; the evidence contradicts nothing to fix: customer impact is impact
- 2026-11-28 07:03:31 UTC proposal: set degraded_mode to on (agrees with the rules table)
- 2026-11-28 07:03:34 UTC resolved_alert
- 2026-11-28 07:03:36 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 07:03:36 UTC decision: ACT - set_flag:degraded_mode=on: proposed by the model, every precondition met (payments fails its health probe)
- 2026-11-28 07:03:40 UTC op_result: set degraded_mode to on -> done
- 2026-11-28 07:03:51 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-28 07:03:51 UTC decision: NO_ACTION - the model: Both fixes have run: traffic is back on blue (v1), and degraded mode is on while payments is failing. Logs and memory are fine and no other fix applies. Code should verify customer recovery. Once payments is healthy again, someone should turn degraded mode off.
- 2026-11-28 07:04:11 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 07:04:11 UTC outcome: HOLDING
- 2026-11-28 07:04:11 UTC page: fyi
- 2026-11-28 07:04:11 UTC holding
- 2026-11-28 07:04:24 UTC resolved_alert
- 2026-11-28 07:05:45 UTC decision: ACT - set_flag:degraded_mode=off: every precondition met (payments healthy for a full minute after this alert resolved)
- 2026-11-28 07:05:45 UTC op_result: set degraded_mode to off -> refused
- 2026-11-28 07:05:45 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
