| Scenario | Seed | Agent | Commit | Outcome | Graded success | Cause right | Ops done | Pages | Trace | Verdict |
|---|---|---|---|---|---|---|---|---|---|---|
| bad-deploy | 14 | LIVE | `9f7da8a` | RESOLVED | True | True | switch_back | none | [report](bad-deploy-s14-live/report.md) | [verdict](../../evals/rerun-9f7da8a/r-20261128T061202Z-fb1c.json) |
| disk-fill | 14 | LIVE | `9f7da8a` | RESOLVED | True | True | set_flag:log_level=info, compress_logs:shop-blue | none | [report](disk-fill-s14-live/report.md) | [verdict](../../evals/rerun-9f7da8a/r-20261128T061509Z-c9f1.json) |
| memory-leak | 14 | LIVE | `9f7da8a` | RESOLVED | True | True | restart_service:shop-blue | none | [report](memory-leak-s14-live/report.md) | [verdict](../../evals/rerun-9f7da8a/r-20261128T061832Z-e99a.json) |
| payments-down | 14 | LIVE | `9f7da8a` | RESOLVED | True | True | set_flag:degraded_mode=on | fyi | [report](payments-down-s14-live/report.md) | [verdict](../../evals/rerun-9f7da8a/r-20261128T062257Z-f197.json) |
| false-alarm | 14 | LIVE | `9f7da8a` | NO_ACTION | True | True | none | none | [report](false-alarm-s14-live/report.md) | [verdict](../../evals/rerun-9f7da8a/r-20261128T062626Z-c55d.json) |
| payments-slow | 14 | LIVE | `9f7da8a` | RESOLVED | True | True | set_flag:degraded_mode=on | fyi | [report](payments-slow-s14-live/report.md) | [verdict](../../evals/rerun-9f7da8a/r-20261128T062845Z-8710.json) |
