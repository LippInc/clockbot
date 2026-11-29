# Incident inc-20261129-121357-9055: HANDOVER

**ShopLatencyHigh on shop + ShopErrorRateHigh on shop: still firing, handed over: the model handed over: Both ShopLatencyHigh and ShopErrorRateHigh are firing with customers impacted (checkout success 0.87, 5xx ratio 0.14 on the serving shop-blue). The matching fix is switch_back, a rollback to the previous release, but the platform reports no previous release available, and degraded mode does not apply because payments is healthy. A person needs to restore a working release.**

What I need from you: your turn. the model handed over: Both ShopLatencyHigh and ShopErrorRateHigh are firing with customers impacted (checkout success 0.87, 5xx ratio 0.14 on the serving shop-blue). The matching fix is switch_back, a rollback to the previous release, but the platform reports no previous release available, and degraded mode does not apply because payments is healthy. A person needs to restore a working release.

Cause: unknown on unknown

## Times

- opened: 2026-11-29 12:13:57 UTC
- alert began: 2026-11-29 12:13:54 UTC
- closed: 2026-11-29 12:14:37 UTC

## Findings

- [ONE SOURCE] an impact line is outside its limit: client.success_ratio is 0.786667, needs >= 0.99; client.checkout_p95_s is 1.95, needs < 1
- [ONE SOURCE] an impact line is outside its limit: client.success_ratio is 0.789298, needs >= 0.99; client.checkout_p95_s is 1.95, needs < 1
- [ONE SOURCE] Customers are impacted: checkout success is 0.8671 (below 0.99) and checkout p95 is 1.93 s (above 1.0 s). (E4, E5)
- [ONE SOURCE] The 5xx errors on the serving color shop-blue come from database connection pool exhaustion on /checkout, and shop-blue was changed about 13 s before the alert. (E18, E9)
- [ONE SOURCE] A rollback (switch_back) is the matching fix for the recent bad release, but the platform cannot go back to the previous release, so it cannot run. (E26)

## Ruled out

- switch shop to flag_degraded_on: ruled out, payments.probe_1s is 1 (probe)
- Payments is the cause and degraded mode would help, but payments is healthy, so flag_degraded_on does not apply.: ruled out, "payments.probe_1s 1" (E14)
- Memory is not the cause: shop-blue is not memory-high, so no restart is justified.: ruled out, "shop-blue.memory_high 0" (E7)
- Log volume is not the cause: the log volume is far below 85% full and there are no rotated files to compress.: ruled out, "log volume 0.006592 used of 33554432 bytes" (E22)

## Not checked

- roll shop back to its previous release (switch_back): could not check (not checked: the driver did not report previous_release_live_s; not checked: the driver did not report previous_release_pinned)
- roll shop back to its previous release (switch_back): could not check (not checked: the driver did not report previous_release_live_s; not checked: the driver did not report previous_release_pinned)

## Model

- model cost $0.0046 for 5 calls, answered by claude-haiku-5-5

## Timeline

- 2026-11-29 12:13:57 UTC incident_opened: ShopLatencyHigh
- 2026-11-29 12:14:04 UTC alert_attached: ShopErrorRateHigh
- 2026-11-29 12:14:16 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-29 12:14:16 UTC decision: HANDOVER - the model: Customers are impacted (checkout success 0.87, p95 1.93 s) by 5xx errors from database pool exhaustion on shop-blue, which changed about 13 s before the alert. The only fix that matches is switch_back, but the platform has no previous release to roll back to; degraded mode does not apply because payments is healthy, and no other listed fix matches.
- 2026-11-29 12:14:16 UTC handover_settle_end: waited 0.0 s, an alert joined (ShopErrorRateHigh)
- 2026-11-29 12:14:21 UTC proposal: HANDOVER (agrees with the rules table)
- 2026-11-29 12:14:22 UTC decision: HANDOVER - the model: Both ShopLatencyHigh and ShopErrorRateHigh are firing with customers impacted (checkout success 0.87, 5xx ratio 0.14 on the serving shop-blue). The matching fix is switch_back, a rollback to the previous release, but the platform reports no previous release available, and degraded mode does not apply because payments is healthy. A person needs to restore a working release.
- 2026-11-29 12:14:37 UTC handover_settle_end: waited 15.0 s, the window passed with no new alert
- 2026-11-29 12:14:37 UTC outcome: HANDOVER

_Written by Clockbot, an AI agent. Every time above comes from its audit log._
