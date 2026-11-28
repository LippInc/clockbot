| Scenario | Seed | Agent | Commit | Outcome | Graded success | Cause right | Ops done | Pages | Trace | Verdict |
|---|---|---|---|---|---|---|---|---|---|---|
| bad-deploy | 17 | LIVE | `e8c4c5e` | RESOLVED | True | True | switch_back | none | [report](bad-deploy-s17-live/report.md) | [verdict](../../evals/rerun-e8c4c5e/r-20261128T072011Z-4cce.json) |
| disk-fill | 17 | LIVE | `e8c4c5e` | RESOLVED | True | True | set_flag:log_level=info, compress_logs:shop-blue | none | [report](disk-fill-s17-live/report.md) | [verdict](../../evals/rerun-e8c4c5e/r-20261128T072322Z-03ef.json) |
| memory-leak | 17 | LIVE | `e8c4c5e` | RESOLVED | True | True | restart_service:shop-blue | none | [report](memory-leak-s17-live/report.md) | [verdict](../../evals/rerun-e8c4c5e/r-20261128T072630Z-d895.json) |
| payments-down | 17 | LIVE | `e8c4c5e` | RESOLVED | True | True | set_flag:degraded_mode=on | fyi | [report](payments-down-s17-live/report.md) | [verdict](../../evals/rerun-e8c4c5e/r-20261128T073017Z-0be1.json) |
| false-alarm | 17 | LIVE | `e8c4c5e` | NO_ACTION | True | True | none | none | [report](false-alarm-s17-live/report.md) | [verdict](../../evals/rerun-e8c4c5e/r-20261128T073341Z-d21c.json) |
| payments-slow | 17 | LIVE | `e8c4c5e` | RESOLVED | True | True | set_flag:degraded_mode=on | fyi | [report](payments-slow-s17-live/report.md) | [verdict](../../evals/rerun-e8c4c5e/r-20261128T073554Z-a91b.json) |
