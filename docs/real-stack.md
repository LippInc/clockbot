# Pointing Clockbot at a real stack

Not built. Clockbot runs against the demo shop in this repo, and nothing here has been tried on another system. This page says where the shop-specific parts are, so the size of the job is clear.

The agent never touches infrastructure itself. Everything it can change goes through the ops API, and the ops API reaches the world only through `clockbot/opsapi/telemetry.py` (reads and the container restart) and the job steps in `clockbot/opsapi/jobs.py` (one function per operation). The checks that must hold before an operation runs are in `clockbot/opsapi/preconditions.py`. Those three files are the adapter.

The agent side also carries the shop's names today, so it would change too, though not its logic. The closed action list and the metric and log names the model may ask for are constants in `clockbot/agent/brain.py:36`, and the diagnosis prompt opens with a description of the shop (`clockbot/agent/brain.py:92`). The collector reads each metric for the two colors blue and green (`clockbot/agent/collector.py:30`). The rules table maps the shop's alerts and fixes to causes (`clockbot/agent/rules.py:45`), and the recovery check probes the active shop color (`clockbot/agent/verifier.py:107`). The parts that keep their code are the incident loop (collect, diagnose, check, act, verify, report), the ops API's safety core (closed op list, three-state preconditions, budgets, kill switch and lockdown, the alert path), the hash-chained audit log, and the grader's code. The dashboard's readings and the graded scenarios in `harness/truth.yaml` are the shop's. The deploy model is blue/green: a system that rolls back another way needs its own switch-back step behind the same operation name.

| Operation here | What it does in the demo | A common production equivalent |
|---|---|---|
| switch back | flips the router from the green color to the warm blue one, after health probes on blue | blue/green or canary abort: a load balancer target swap, or a rollout undo in the deploy tool |
| restart a named service | restarts one container through a Docker socket proxy that allows only list, inspect, logs and restart | a rolling restart of one deployment or one systemd unit |
| compress rotated logs | gzips rotated files in one allowlisted directory, content kept | a forced logrotate run on one host |
| set a flag | sets an allowlisted flag to an allowlisted value on the platform service | a feature flag service, with the same allowlist |
| page the on-call | writes to a local inbox fixed in config | a paging service; the address stays in config, never model-chosen |
| read logs, metrics, the deploy ledger, disk usage | the shop's log volume, Prometheus, the platform's ledger | the same kinds of source: a log store, a metrics store, the deploy tool's history |

Two things would need real care on a real system. The preconditions are written against this shop's signals and thresholds (for example a deploy in the window before the alert and errors up after it), so each one has to be rewritten for the new signals. And each runbook entry in `runbooks/` lists the operations an alert allows, so the runbooks have to be written for the new alerts.
