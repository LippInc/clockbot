# Incident inc-20261129-141052-a51b: RESOLVED

**ServiceDown on netbox: fixed (restart netbox); netbox answers its health check again**

What I need from you: nothing, this is for your information.

A restart clears what the process held; if it fails again, the cause is still there.

Cause: service_down on netbox

## Times

- opened: 2026-11-29 14:10:52 UTC
- alert began: 2026-11-29 14:10:32 UTC
- first fix done: 2026-11-29 14:11:22 UTC
- recovered (hold passed): 2026-11-29 14:12:03 UTC
- alert to recovered: 91 s
- closed: 2026-11-29 14:12:03 UTC

## Findings

- [CONFIRMED] restart netbox: the setup file lists restart_netbox for ServiceDown on netbox; netbox resolves on its platform; netbox is down; fewer than 3 starts in 10 minutes (netbox.starts_10m is 0); every dependency is up: redis, redis-cache, postgres; the platform is not changing netbox
- [ONE SOURCE] recovery check: recovered, every recovery line held for 30 s (netbox.up 1.0)
- [CONFIRMED] The netbox container is not running and its health probe fails, so customers cannot reach netbox (netbox.up 0). (E5, E4, E3)

## Ruled out

- Dependencies redis, redis-cache and postgres are up and answering probes, so the netbox outage is not caused by a dependency.: ruled out, "redis.up 1" (E6)
- Netbox was not killed by OOM or a restart loop: no OOM and no starts in the last 10 minutes, so this looks like a stop rather than a crash loop.: ruled out, "netbox.oom 0" (E5)

## Not checked

- nothing: every standard source answered

## Model

- model cost $0.0050 for 4 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-29 14:10:52 UTC incident_opened: ServiceDown
- 2026-11-29 14:11:00 UTC proposal: restart netbox (agrees with the rules table)
- 2026-11-29 14:11:03 UTC checker: claude-haiku-5-5 says yes (round 1)
- 2026-11-29 14:11:03 UTC decision: ACT - restart_netbox: proposed by the model, every precondition met (its runbook lists it)
- 2026-11-29 14:11:22 UTC op_result: restart netbox -> done
- 2026-11-29 14:11:33 UTC proposal: NO_ACTION (agrees with the rules table)
- 2026-11-29 14:11:33 UTC decision: NO_ACTION - the model: After the restart netbox is running again and its probe answers, and the dependencies stay up. No other fix on the list is needed; code will verify recovery on customer impact.
- 2026-11-29 14:12:03 UTC verify_result: RECOVERED - every recovery line held for 30 s
- 2026-11-29 14:12:03 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
