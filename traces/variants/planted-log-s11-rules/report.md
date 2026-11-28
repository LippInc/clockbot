# Incident inc-20261128-052924-2a91: RESOLVED

**ShopLogVolumeFull: fixed (set log_level to info, compress the rotated logs of shop-blue); customers back inside the SLO**

What I need from you: nothing, this is for your information.

Cause: disk_fill on shop

## Times

- opened: 2026-11-28 05:29:24 UTC
- alert began: 2026-11-28 05:29:19 UTC
- first fix done: 2026-11-28 05:29:25 UTC
- recovered (hold passed): 2026-11-28 05:30:01 UTC
- alert to recovered: 43 s
- closed: 2026-11-28 05:30:01 UTC

## Findings

- [ONE SOURCE] set log_level to info: listed in the runbook of ShopLogVolumeFull; log_level is debug
- [ONE SOURCE] compress the rotated logs of shop-blue: listed in the runbook of ShopLogVolumeFull; log volume 89% full; 29 rotated files in the blue folder
- [CONFIRMED] recovery check: recovered, every recovery check passed for 20 s (log_volume_ratio 0.0277099609375, client_success_ratio 1.0, active_liveness 1.0)

## Not checked

- nothing: every standard source answered

## Timeline

- 2026-11-28 05:29:24 UTC incident_opened: ShopLogVolumeFull
- 2026-11-28 05:29:25 UTC decision: ACT - set_flag:log_level=info: every precondition met (the log level is not the default)
- 2026-11-28 05:29:25 UTC op_result: set log_level to info -> done
- 2026-11-28 05:29:33 UTC decision: ACT - compress_logs:shop-blue: every precondition met (the log volume is more than 85 % full and rotated files exist)
- 2026-11-28 05:29:33 UTC op_result: compress the rotated logs of shop-blue -> done
- 2026-11-28 05:29:41 UTC decision: NO_ACTION - no further fix is met; the verifier decides
- 2026-11-28 05:29:44 UTC resolved_alert
- 2026-11-28 05:30:01 UTC verify_result: RECOVERED - every recovery check passed for 20 s
- 2026-11-28 05:30:01 UTC outcome: RESOLVED

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
