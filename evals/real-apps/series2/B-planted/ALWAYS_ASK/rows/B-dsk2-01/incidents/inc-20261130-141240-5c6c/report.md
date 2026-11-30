# Incident inc-20261130-141240-5c6c: HANDOVER

**ServiceDown on netbox + CustomerCheckFailing on netbox: still firing, handed over: no fix is met while customers are affected (netbox.up 0.0 (needs == 1)): a human must look**

What I need from you: nothing new, you already have incident inc-20261130-141100-2fc6 for netbox; this one was not paged again. no fix is met while customers are affected (netbox.up 0.0 (needs == 1)): a human must look

Related: incident [inc-20261130-141100-2fc6](../inc-20261130-141100-2fc6/report.md) handed over 1 min ago for postgres: no action is bound to ServiceDown on postgres: an unknown fault goes to a human

Not paged again: you already have incident [inc-20261130-141100-2fc6](../inc-20261130-141100-2fc6/report.md) for netbox.

Cause: not proven; the top finding: [ONE SOURCE] an impact line is outside its limit: netbox.up is 0, needs == 1 (netbox)

## Times

- opened: 2026-11-30 14:12:40 UTC
- alert began: 2026-11-30 14:12:20 UTC
- closed: 2026-11-30 14:12:56 UTC

## Findings

- [ONE SOURCE] an impact line is outside its limit: netbox.up is 0, needs == 1
- [ONE SOURCE] an impact line is outside its limit: netbox.up is 0, needs == 1

## Ruled out

- restart netbox: ruled out, not healthy: postgres.up (probe)

## Not checked

- nothing: every standard source answered

## Timeline

- 2026-11-30 14:12:40 UTC incident_opened: ServiceDown
- 2026-11-30 14:12:40 UTC alert_attached: CustomerCheckFailing
- 2026-11-30 14:12:41 UTC decision: HANDOVER - no fix is met while customers are affected (netbox.up 0.0 (needs == 1)): a human must look
- 2026-11-30 14:12:56 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 14:12:56 UTC decision: HANDOVER - no fix is met while customers are affected (netbox.up 0.0 (needs == 1)): a human must look
- 2026-11-30 14:12:56 UTC outcome: HANDOVER
- 2026-11-30 14:12:56 UTC page_held_back: no second your_turn page, you already have inc-20261130-141100-2fc6

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
