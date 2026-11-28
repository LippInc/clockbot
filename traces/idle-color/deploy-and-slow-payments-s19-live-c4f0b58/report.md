# Incident inc-20261128-064209-a50c: WAITING

**ShopLatencyHigh + ShopErrorRateHigh: still down, a fix is waiting for your approval (done so far: switch traffic back to the previous version)**

What I need from you: a decision. May Clockbot set degraded_mode to on? Its pick is yes: every precondition is met (payments is slow or fails its health probe (a timeout counts as failing)). Readings disagree: the rules table would set degraded_mode to on; the model (claude-sonnet-5-5) reads it as: Traffic is back on blue (v1), which had no errors and a checkout p95 of 0.048 s even with payments slow. No other fix condition holds, and code will verify recovery on customer numbers.. Yes runs it; no or no answer by the deadline leaves it undone and hands the incident to you.

Cause: bad_deploy on shop

## Times

- opened: 2026-11-28 06:42:09 UTC
- alert began: 2026-11-28 06:42:04 UTC
- first fix done: 2026-11-28 06:42:37 UTC
- closed: 2026-11-28 06:42:52 UTC

## Findings

- [CONFIRMED] switch traffic back to the previous version: listed in the runbook of ShopErrorRateHigh; deploy 1 (v1 to v2) 20 s before the alert began; active color is green, the deploy went to green; 5xx share on green is 32.4%; shop-blue health probe passed (200)
- [CONFIRMED] The green (v2) deploy is faulty: it returns 5xx on checkout, and this is what drives the latency and the errors. (E8, E5, E11)
- [UNVERIFIED] Green's errors are a KeyError in pricing.apply_discount on /checkout, which fits a code defect in the new version; the log line is untrusted text, so this is supporting only. (E23)

## Ruled out

- Payments is slow and its probe fails, but it is not what makes checkout slow: blue sees the same payments latency and its checkout p95 is fine.: ruled out, "payments_p95_s: blue=1.95, green=1.95" (E14)
- Memory and log volume are not the cause: memory is flat and the log volume is nearly empty on both colors.: ruled out, "memory_growth_bytes_per_s: blue=-4042, green=-5516" (E13)

## Other reading

- the rules table's answer was to set degraded_mode to on
- rules table: set degraded_mode to on: set_flag:degraded_mode=on: every precondition met (payments is slow or fails its health probe (a timeout counts as failing))
- model (claude-sonnet-5-5): NO_ACTION: Traffic is back on blue (v1), which had no errors and a checkout p95 of 0.048 s even with payments slow. No other fix condition holds, and code will verify recovery on customer numbers.

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0368 for 5 calls, answered by claude-haiku-5-5, claude-sonnet-5-5 (escalated once)

## Timeline

- 2026-11-28 06:42:09 UTC incident_opened: ShopLatencyHigh
- 2026-11-28 06:42:09 UTC alert_attached: ShopErrorRateHigh
- 2026-11-28 06:42:26 UTC proposal: switch traffic back to the previous version (differs from the rules table)
- 2026-11-28 06:42:26 UTC escalation: to claude-sonnet-5-5 on the proposed fix differs from the rules table's concrete answer
- 2026-11-28 06:42:31 UTC proposal: switch traffic back to the previous version (differs from the rules table)
- 2026-11-28 06:42:33 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-28 06:42:33 UTC decision: ACT - switch_back: proposed by the model, every precondition met (a deploy shortly before the alert, 5xx errors on the new version, the previous version healthy)
- 2026-11-28 06:42:37 UTC op_result: switch traffic back to the previous version -> done
- 2026-11-28 06:42:52 UTC proposal: NO_ACTION (differs from the rules table)
- 2026-11-28 06:42:52 UTC approval_requested: set degraded_mode to on (ap-8ef282ae)
- 2026-11-28 06:42:52 UTC outcome: WAITING

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
