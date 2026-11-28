# Incident inc-20261128-044321-bf7f: HANDOVER

**ShopLatencyHigh + ShopErrorRateHigh: still down, handed over: no fix is met while customers are affected: a human must look**

What I need from you: your turn. no fix is met while customers are affected: a human must look

Cause: unknown on unknown

## Times

- opened: 2026-11-28 04:43:21 UTC
- alert began: 2026-11-28 04:43:14 UTC
- closed: 2026-11-28 04:43:41 UTC

## Findings

- [ONE SOURCE] customers are affected: success ratio 0.786, checkout p95 1.95 s (client metrics)
- [ONE SOURCE] customers are affected: success ratio 0.786, checkout p95 1.95 s (client metrics)

## Ruled out

- set degraded_mode to on: ruled out, payments probe failed 0 of 3 (timeout 1 s counts as failing) (probe)
- switch traffic back to the previous version: ruled out, no deploy in the ledger (platform ledger)

## Not checked

- nothing: every standard source answered

## Timeline

- 2026-11-28 04:43:21 UTC incident_opened: ShopLatencyHigh
- 2026-11-28 04:43:22 UTC decision: HANDOVER - no fix is met while customers are affected: a human must look
- 2026-11-28 04:43:24 UTC alert_attached: ShopErrorRateHigh
- 2026-11-28 04:43:25 UTC handover_settle_end: waited 3.0 s, an alert joined (ShopErrorRateHigh)
- 2026-11-28 04:43:26 UTC decision: HANDOVER - no fix is met while customers are affected: a human must look
- 2026-11-28 04:43:41 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-28 04:43:41 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
