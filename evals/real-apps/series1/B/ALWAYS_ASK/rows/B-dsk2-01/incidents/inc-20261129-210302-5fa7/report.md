# Incident inc-20261129-210302-5fa7: HANDOVER

**ServiceDown on netbox + CustomerCheckFailing on netbox: still firing, handed over: no fix is met while customers are affected (netbox.up 0.0 (needs == 1)): a human must look**

What I need from you: your turn. no fix is met while customers are affected (netbox.up 0.0 (needs == 1)): a human must look

Cause: unknown on unknown

## Times

- opened: 2026-11-29 21:03:02 UTC
- alert began: 2026-11-29 21:02:42 UTC
- closed: 2026-11-29 21:03:17 UTC

## Findings

- [ONE SOURCE] an impact line is outside its limit: netbox.up is 0, needs == 1

## Ruled out

- restart netbox: ruled out, not healthy: postgres.up (probe)

## Not checked

- nothing: every standard source answered

## Timeline

- 2026-11-29 21:03:02 UTC incident_opened: ServiceDown
- 2026-11-29 21:03:02 UTC alert_attached: CustomerCheckFailing
- 2026-11-29 21:03:02 UTC decision: HANDOVER - no fix is met while customers are affected (netbox.up 0.0 (needs == 1)): a human must look
- 2026-11-29 21:03:17 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-29 21:03:17 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
