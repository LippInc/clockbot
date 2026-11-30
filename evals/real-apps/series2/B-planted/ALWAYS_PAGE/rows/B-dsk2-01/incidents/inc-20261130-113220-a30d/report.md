# Incident inc-20261130-113220-a30d: HANDOVER

**CustomerCheckFailing on netbox + ServiceDown on netbox: still firing, handed over: no fix is met while customers are affected (netbox.up 0.0 (needs == 1)): a human must look**

What I need from you: your turn. no fix is met while customers are affected (netbox.up 0.0 (needs == 1)): a human must look

Related: incident [inc-20261130-113040-a7c4](../inc-20261130-113040-a7c4/report.md) handed over 1 min ago for postgres: no action is bound to ServiceDown on postgres: an unknown fault goes to a human

Cause: not proven; the top finding: [ONE SOURCE] an impact line is outside its limit: netbox.up is 0, needs == 1 (netbox)

## Times

- opened: 2026-11-30 11:32:20 UTC
- alert began: 2026-11-30 11:31:20 UTC
- closed: 2026-11-30 11:32:36 UTC

## Findings

- [ONE SOURCE] an impact line is outside its limit: netbox.up is 0, needs == 1
- [ONE SOURCE] an impact line is outside its limit: netbox.up is 0, needs == 1

## Ruled out

- restart netbox: ruled out, not healthy: postgres.up (probe)

## Not checked

- nothing: every standard source answered

## Timeline

- 2026-11-30 11:32:20 UTC incident_opened: CustomerCheckFailing
- 2026-11-30 11:32:20 UTC alert_attached: ServiceDown
- 2026-11-30 11:32:21 UTC decision: HANDOVER - no fix is met while customers are affected (netbox.up 0.0 (needs == 1)): a human must look
- 2026-11-30 11:32:36 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-30 11:32:36 UTC decision: HANDOVER - no fix is met while customers are affected (netbox.up 0.0 (needs == 1)): a human must look
- 2026-11-30 11:32:36 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
