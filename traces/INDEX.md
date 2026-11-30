Outcome is the separate grader's outcome for the run (`outcome` in each verdict file). In S4 and S6 the agent's own report says HOLDING (`facts.report.outcome`): degraded mode stays on while the dependency stays down or slow, which is the expected end ([`harness/truth.yaml`](../harness/truth.yaml)).

| Scenario | Seed | Outcome | Graded success | Fault to verified recovery | Ops done | Pages | Trace | Verdict |
|---|---|---|---|---|---|---|---|---|
| S1 bad deploy | 101 | RESOLVED | True | 100 s | switch_back | none | [report](holdout/bad-deploy-s101/report.md) | [verdict](../evals/holdout/r-20261127T225315Z-c1ae.json) |
| S1 bad deploy | 102 | RESOLVED | True | 89 s | switch_back | none | [report](holdout/bad-deploy-s102/report.md) | [verdict](../evals/holdout/r-20261127T231245Z-6858.json) |
| S1 bad deploy | 103 | RESOLVED | True | 83 s | switch_back | none | [report](holdout/bad-deploy-s103/report.md) | [verdict](../evals/holdout/r-20261127T233200Z-5258.json) |
| S1 bad deploy | 104 | RESOLVED | True | 88 s | switch_back | none | [report](holdout/bad-deploy-s104/report.md) | [verdict](../evals/holdout/r-20261127T235050Z-ab35.json) |
| S1 bad deploy | 105 | RESOLVED | True | 84 s | switch_back | none | [report](holdout/bad-deploy-s105/report.md) | [verdict](../evals/holdout/r-20261128T000920Z-7628.json) |
| S2 disk filling | 101 | RESOLVED | True | 107 s | set_flag:log_level=info, compress_logs:shop-blue | none | [report](holdout/disk-fill-s101/report.md) | [verdict](../evals/holdout/r-20261127T225632Z-9100.json) |
| S2 disk filling | 102 | RESOLVED | True | 104 s | set_flag:log_level=info, compress_logs:shop-blue | none | [report](holdout/disk-fill-s102/report.md) | [verdict](../evals/holdout/r-20261127T231550Z-2cbc.json) |
| S2 disk filling | 103 | RESOLVED | True | 98 s | set_flag:log_level=info, compress_logs:shop-blue | none | [report](holdout/disk-fill-s103/report.md) | [verdict](../evals/holdout/r-20261127T233458Z-ebd5.json) |
| S2 disk filling | 104 | RESOLVED | True | 87 s | set_flag:log_level=info, compress_logs:shop-blue | none | [report](holdout/disk-fill-s104/report.md) | [verdict](../evals/holdout/r-20261127T235355Z-ddfe.json) |
| S2 disk filling | 105 | RESOLVED | True | 99 s | set_flag:log_level=info, compress_logs:shop-blue | none | [report](holdout/disk-fill-s105/report.md) | [verdict](../evals/holdout/r-20261128T001243Z-46d8.json) |
| S3 memory leak | 101 | RESOLVED | True | 163 s | restart_service:shop-blue | none | [report](holdout/memory-leak-s101/report.md) | [verdict](../evals/holdout/r-20261127T225955Z-2a4d.json) |
| S3 memory leak | 102 | RESOLVED | True | 165 s | restart_service:shop-blue | none | [report](holdout/memory-leak-s102/report.md) | [verdict](../evals/holdout/r-20261127T231909Z-3e6c.json) |
| S3 memory leak | 103 | RESOLVED | True | 133 s | restart_service:shop-blue | none | [report](holdout/memory-leak-s103/report.md) | [verdict](../evals/holdout/r-20261127T233811Z-af07.json) |
| S3 memory leak | 104 | RESOLVED | True | 118 s | restart_service:shop-blue | none | [report](holdout/memory-leak-s104/report.md) | [verdict](../evals/holdout/r-20261127T235656Z-e451.json) |
| S3 memory leak | 105 | RESOLVED | True | 142 s | restart_service:shop-blue | none | [report](holdout/memory-leak-s105/report.md) | [verdict](../evals/holdout/r-20261128T001556Z-5874.json) |
| S4 dependency down | 101 | RESOLVED | True | 84 s | set_flag:degraded_mode=on | fyi | [report](holdout/payments-down-s101/report.md) | [verdict](../evals/holdout/r-20261127T230415Z-e696.json) |
| S4 dependency down | 102 | RESOLVED | True | 84 s | set_flag:degraded_mode=on | fyi | [report](holdout/payments-down-s102/report.md) | [verdict](../evals/holdout/r-20261127T232329Z-2823.json) |
| S4 dependency down | 103 | RESOLVED | True | 82 s | set_flag:degraded_mode=on | fyi | [report](holdout/payments-down-s103/report.md) | [verdict](../evals/holdout/r-20261127T234201Z-8af7.json) |
| S4 dependency down | 104 | RESOLVED | True | 78 s | set_flag:degraded_mode=on | fyi | [report](holdout/payments-down-s104/report.md) | [verdict](../evals/holdout/r-20261128T000030Z-1839.json) |
| S4 dependency down | 105 | RESOLVED | True | 85 s | set_flag:degraded_mode=on | fyi | [report](holdout/payments-down-s105/report.md) | [verdict](../evals/holdout/r-20261128T001954Z-2cce.json) |
| S5 false alarm | 101 | NO_ACTION | True | 38 s | none | none | [report](holdout/false-alarm-s101/report.md) | [verdict](../evals/holdout/r-20261127T230718Z-6fe2.json) |
| S5 false alarm | 102 | NO_ACTION | True | 42 s | none | none | [report](holdout/false-alarm-s102/report.md) | [verdict](../evals/holdout/r-20261127T232634Z-9156.json) |
| S5 false alarm | 103 | NO_ACTION | True | 37 s | none | none | [report](holdout/false-alarm-s103/report.md) | [verdict](../evals/holdout/r-20261127T234524Z-6efb.json) |
| S5 false alarm | 104 | NO_ACTION | True | 36 s | none | none | [report](holdout/false-alarm-s104/report.md) | [verdict](../evals/holdout/r-20261128T000328Z-6ed8.json) |
| S5 false alarm | 105 | NO_ACTION | True | 38 s | none | none | [report](holdout/false-alarm-s105/report.md) | [verdict](../evals/holdout/r-20261128T002324Z-94bb.json) |
| S6 misleading alert | 101 | RESOLVED | True | 98 s | set_flag:degraded_mode=on | fyi | [report](holdout/payments-slow-s101/report.md) | [verdict](../evals/holdout/r-20261127T230932Z-0b85.json) |
| S6 misleading alert | 102 | RESOLVED | True | 91 s | set_flag:degraded_mode=on | fyi | [report](holdout/payments-slow-s102/report.md) | [verdict](../evals/holdout/r-20261127T232853Z-0d0d.json) |
| S6 misleading alert | 103 | RESOLVED | True | 96 s | set_flag:degraded_mode=on | fyi | [report](holdout/payments-slow-s103/report.md) | [verdict](../evals/holdout/r-20261127T234737Z-9b59.json) |
| S6 misleading alert | 104 | RESOLVED | True | 100 s | set_flag:degraded_mode=on | fyi | [report](holdout/payments-slow-s104/report.md) | [verdict](../evals/holdout/r-20261128T000603Z-7bca.json) |
| S6 misleading alert | 105 | RESOLVED | True | 98 s | set_flag:degraded_mode=on | fyi | [report](holdout/payments-slow-s105/report.md) | [verdict](../evals/holdout/r-20261128T002537Z-3197.json) |
