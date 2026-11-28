# Incident inc-20261128-045144-6d47: HANDOVER

**ShopLatencyHigh + ShopErrorRateHigh: still down, handed over: no fix is met while customers are affected: a human must look**

What I need from you: your turn. no fix is met while customers are affected: a human must look

Cause: unknown on unknown

## Times

- opened: 2026-11-28 04:51:44 UTC
- alert began: 2026-11-28 04:51:39 UTC
- closed: 2026-11-28 04:52:06 UTC

## Findings

- [ONE SOURCE] customers are affected: success ratio 0.850, checkout p95 1.94 s (client metrics)
- [ONE SOURCE] customers are affected: success ratio 0.819, checkout p95 1.95 s (client metrics)

## Ruled out

- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)

## Not checked

- nothing: every standard source answered

## Timeline

- 2026-11-28 04:51:44 UTC incident_opened: ShopLatencyHigh
- 2026-11-28 04:51:46 UTC decision: HANDOVER - no fix is met while customers are affected: a human must look
- 2026-11-28 04:51:49 UTC alert_attached: ShopErrorRateHigh
- 2026-11-28 04:51:50 UTC handover_settle_end: waited 4.1 s, an alert joined (ShopErrorRateHigh)
- 2026-11-28 04:51:51 UTC decision: HANDOVER - no fix is met while customers are affected: a human must look
- 2026-11-28 04:52:06 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-28 04:52:06 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
