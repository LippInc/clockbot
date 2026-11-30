# AGENT.md: how Clockbot works

Track: **Developer Workflow** (on-call first response). One-line pitch, also in `.agentware.toml`: "Clockbot clocks in when you clock out: an on-call agent that fixes the known failures of a small web service at 3 a.m. and pages a human for the rest."

## The job

Trigger: an alert from Clockbot's own built-in checks on the setup file's readings, or a webhook from Alertmanager, Grafana, Sentry, Checkly, Uptime Kuma or any `generic` JSON source (`clockbot/profile/schema.py:67`; the `sns` kind is named there but refused as not built yet). Result: a verified fix or a hand-over with a diagnosis, plus an incident report. A file dropped into `intake/` (an email, web page, document or transcript) opens a read-only incident instead.
If the agent cannot be reached when an alert first fires, the ops API pages a person for that alert instead and does nothing else (SAFETY.md, Tested fail-closed).

## Architecture

```
 Prometheus --alerts--> Alertmanager --webhook--> intake
 email / web page / document / transcript --a file in intake/--> intake   (all intake text is UNTRUSTED)
                                    |
             evidence collector (code, no model) -> evidence bundle, each item: id + TRUSTED | UNTRUSTED
                                    |
   rules engine (code) --table answer--> brain: bounded Haiku loop, one escalation to Sonnet on code signals
                                    |            proposes one action at a time
             policy engine (code): preconditions from trusted telemetry, budgets, action classes
                                    |
             action checker: a separate model call that sees trusted evidence only
                                    |
             ops API: the only component with power. Fixed op list, stepped jobs, kill and lockdown live here
                                    |   (reaches Docker only through a socket proxy)
             verifier -> recovered? -> reporter -> incident report + page to the local on-call inbox
 every step -> audit log (append-only, hash-chained JSONL) -> dashboard (SSE) and `oncall replay`
 chaos service (own network, unreachable from the agent) <- "Break it" buttons and the eval harness
```

| Component | What it does | Code |
|---|---|---|
| Intake | Parses `.eml`, `.html`, `.htm`, `.txt`, `.md`, `.json`, `.csv`, `.vtt`, `.srt`, `.ics` and flags hidden text; refuses `.pdf` and other formats cleanly, with the reason | [`clockbot/intake/parse.py`](clockbot/intake/parse.py) |
| Evidence collector | Builds the bundle before any model call: alert, metrics window, error logs, deploy ledger, container state, disk, dependency probes, runbook entry | [`clockbot/agent/collector.py`](clockbot/agent/collector.py) |
| Rules engine | Decision table from alert name plus trusted evidence to one action or a hand-over; decides in RULES mode | [`clockbot/agent/rules.py`](clockbot/agent/rules.py) |
| Brain | The bounded agent loop | [`clockbot/agent/brain.py`](clockbot/agent/brain.py) (tools, citations, labels), [`clockbot/agent/model.py`](clockbot/agent/model.py) (model calls, caps, retries, cost) |
| Policy engine | Decides every proposed action in code | [`clockbot/opsapi/preconditions.py`](clockbot/opsapi/preconditions.py), enforced again in [`clockbot/opsapi/app.py`](clockbot/opsapi/app.py) before any op runs |
| Action checker | Second look at any mutating action, quarantined from untrusted text | [`clockbot/agent/brain.py`](clockbot/agent/brain.py) (`checker_request` keeps only trusted items, `check_action` asks) |
| Ops API | Executes operations, enforces its own limits, holds the kill switch | [`clockbot/opsapi/`](clockbot/opsapi/) |
| Verifier and reporter | Checks recovery on the metric, writes the report from the audit log | [`clockbot/agent/verifier.py`](clockbot/agent/verifier.py), [`clockbot/agent/report.py`](clockbot/agent/report.py); the incident runner is [`clockbot/agent/incident.py`](clockbot/agent/incident.py) |
| Dashboard | Live view, approvals, kill button | [`clockbot/dashboard/app.py`](clockbot/dashboard/app.py) (thin API in front of the ops API and the agent, no key or token of its own), [`clockbot/dashboard/static/`](clockbot/dashboard/static/) (the page) |
| Grader | Independent verdict after each run, on the chaos network, never visible to the agent | [`harness/verdict.py`](harness/verdict.py) (the judge), [`harness/world.py`](harness/world.py) (its own read of the real state), [`harness/run.py`](harness/run.py) (break, wait, judge), [`harness/scoreboard.py`](harness/scoreboard.py); expected outcomes in [`harness/truth.yaml`](harness/truth.yaml) |

## Tools and permissions

The agent container has no Docker socket, no shell tool, no free HTTP fetch and no free-form command execution. It can only call the ops API, and the ops API answers only the action ids the setup file declares, each bound to one verb of a closed list: `restart`, `start`, `rollback`, `scale`, `set_switch`, `run_action`, `compress_logs`, `page` (`clockbot/profile/verbs.py:41`). There is no delete or payment verb, and the file sets each action's limits inside ceilings the code keeps. The demo shop's file declares these, each with validated parameters (lock down is the ops API's own control, outside the verb list):

| Operation | Kind | Limit |
|---|---|---|
| list services, read logs, query metrics, read the deploy ledger, read disk usage | read | always allowed |
| restart a named service | mutating | memory over threshold or growing; at most 2 per service per hour |
| switch traffic back to the previous good version | mutating | a deploy in the window before the alert, errors up after it, previous version healthy on probes |
| compress rotated logs in one allowlisted directory | mutating | log volume over 85 % full; content kept |
| set a flag from an allowlisted set to an allowlisted value | mutating | per flag; log level only back to its default |
| page the on-call (the local inbox, and a copy to the setup file's `page:` sink) | notify | always allowed; the address is never model-chosen |
| lock down | control | always allowed |

Every service-changing operation must also be listed in the runbook entry of the firing alert. Fault injection is not on this API: it lives in the chaos service, on a network the agent is not on, and the agent shares no network with it, the grader or either Docker socket proxy, and holds no approval, harness, platform or webhook secret; [`tests/test_compose_isolation.py`](tests/test_compose_isolation.py) checks this in `docker-compose.yml` and catches 16 planted breaks. The ops API reaches Docker only through a socket proxy that allows the container calls these operations need ([`sandbox/config/dockguard.cfg`](sandbox/config/dockguard.cfg): list containers, inspect, logs and restart; create, exec, images, kill and archive are refused).

## Models

| Role | Model | Settings |
|---|---|---|
| Every step by default | `claude-haiku-5-5` | adaptive thinking, effort medium (the checker: low; `clockbot/agent/model.py:126-128`), `strict: true` on every tool |
| One escalation per incident | `claude-sonnet-5-5` | same; fires only on signals checked in code |
| Action checker | `claude-haiku-5-5`; a "no" is asked once more on `claude-sonnet-5-5` | sees only the proposed action and the trusted evidence it cites |

Claude Opus is not called at run time. Escalation signals, all checked in code: a cited evidence id that does not exist or does not contain the cited text; evidence that contradicts the hypothesis; a proposed action that differs from the rules table's concrete answer; a failed precondition (a fix whose evidence checks are met and only watch mode or a limit holds it back does not count as a failed precondition and does not escalate on that alone); a checker "no"; a fix that did not move the metric; flagged text on the decision path; a hand-over (which pages a person) that rests on a customer reading outside the SLO, while on a reading taken at that moment customers are inside it and the rules table rules every fix out on evidence (the model is shown that fresh reading once; a second hand-over goes out, and so does the first when the model cannot be asked again; a hand-over for anything else, or with a fix held back by a limit, goes out untouched). The model's own confidence is recorded in the trace and never used as a gate.

Caps, enforced in code (`clockbot/agent/model.py:96` for steps, spend and prompt size, `clockbot/agent/incident.py:126` for wall time): 8 steps per incident, $0.25 per incident, $2 per day (set both with `CLOCKBOT_INCIDENT_USD` and `CLOCKBOT_DAY_USD`; a value that is not a positive number of dollars stops the start), 3 minutes of wall time per incident, prompts under 100K tokens. A model cap hit (steps, spend, prompt size) or unusable model output stops the model; the rules table, Clockbot's $0 mode with the same ops API checks, finishes the incident. The wall-time cap still hands over with the audit so far. Once a fix has run, the recovery check decides instead. If a fix did not verify, the hand-over note the model writes afterwards can take up to 60 s more.

Calls go through the Anthropic Messages API with our own loop, so the kill switch, the budgets and the no-key RULES mode all live in this repo's code.

## Trust model

- TRUSTED: Prometheus metrics, container state, the deploy ledger (written by the deploy tool, not the app), health probes, the alert name and labels from the rules we ship, and runbooks (repo config under version control).
- UNTRUSTED: every log message body, request path, header and payload, alert annotation text, and every intake file, including any outside document shaped like a runbook.
- Untrusted text reaches the model only datamarked, and never counts as the support for a mutating action. Details: [`SAFETY.md`](SAFETY.md).

## How Clockbot decides and reports

These rules are enforced in code, and each one has a test that feeds it a violation and must see it caught (`tests/agent/test_brain.py`, `test_live.py`, `test_report.py`, `test_incident.py`, `test_verifier.py`). The system prompt states them too, but the code decides.

- **Every finding carries a strength label, computed from its citations:** CONFIRMED (two different kinds of trusted source), ONE SOURCE (one trusted source), UNVERIFIED (only untrusted text or a past incident), INFERRED (follows from other findings, and takes the lowest label of what it rests on) or RULED OUT. The model can propose a label; the code only ever lowers it. The labels describe the diagnosis. Whether a fix may run is decided separately, by preconditions computed from trusted telemetry. (`clockbot/agent/brain.py:196` for the labels, `clockbot/opsapi/verbs.py:1` for the preconditions)
- **Every "ruled out" names the evidence that rules it out.** For the fixes Clockbot can make, the code writes these lines from its own precondition checks, for example "restart the shop: ruled out, shop memory 41 % of limit and flat". A rule-out the model writes needs an evidence id and the quoted text; without both it is printed as "not checked". (`clockbot/agent/report.py:625` for the code's lines, `clockbot/agent/report.py:685` for the model's)
- **The report says what was not checked.** Under "Not checked" the code names every item the evidence bundle read that failed, every reading or metric that came back with no data and every cap hit that stopped it early; a bundle that was never collected, a fix whose checks could not be read and a recovery check that could not tell are listed there too. "Nothing to fix" and "I could not tell" are normal outcomes. (`clockbot/agent/report.py:641-654`)
- **A failed source means "not checked", never "fine".** Every precondition has three results: met, not met, not checked. (`clockbot/opsapi/preconditions.py:16`)
- **"Recovered" means the customer impact is gone, never that the alert cleared.** The lines checked come from the setup file: the `recovery` lines of each alert a fix was for, the app's impact lines, and the liveness of each service a fix acted on (its `up` reading when it has a health URL, else `running`). Every line must hold for the whole hold window (`app.hold_s`). Empty, missing or stale data counts as unknown, an app with neither impact nor recovery lines is unknown too, and unknown is a hand-over. Waiting costs nothing, because the model is not called while it waits. (`clockbot/agent/verifier.py:171`)
- **A restart is not called a fix for a leak.** After a verified restart, the top of the report says in code what a restart does: when the restarted service's trusted `memory_ratio` samples from before it rose by 0.05 or more, that a restart frees memory but does not fix a leak, that memory is likely to climb again, the action's own budget as the limit on restarting it again, the next step the setup file lists for that alert when there is one, and that the leak needs an owner; otherwise, only that if it fails again the cause is still there. (`clockbot/agent/report.py:464`)
- **Live evidence decides; memory only points.** The ops log's records of what ran are facts. Past diagnoses show only as "seen before" and can suggest where to look first, but they never satisfy a precondition. A fix that failed ends the incident with a hand-over and is never tried again. (`clockbot/agent/incident.py:1887` for seen before, `clockbot/agent/incident.py:817`, `clockbot/agent/incident.py:1264` and `clockbot/agent/rules.py:177` for the one try)
- **Inside what is allowed, Clockbot acts and does not wake you.** A fix that is reversible, listed in the runbook, has its preconditions met and fits the budget runs without asking. When it leaves the service healthy, Clockbot writes the report and sends no page. It pages for information only when a fix it ran is one the setup file marks `degrades` (still on or switched back since), when the incident is holding, when the fix was a `start` it ran on its own after a crash (it cannot tell who stopped the service, so it says so), or when the model was unavailable (key, quota or refusal). The evaluation counts needless asks and needless pages per scenario. (`clockbot/agent/report.py:750`, `clockbot/agent/report.py:761` for no page; `harness/verdict.py` for the counts)
- **With the model down, "nothing to fix" still reaches a person.** When the model cannot be reached in a LIVE incident and the rules table then closes it as nothing to fix, Clockbot sends one fyi page saying so (the model's problem, no fix it can make, customers inside the SLO) and asks a person to look at the alert, because a fault no rule matches looks the same to the table; at most one such page every 10 minutes. (`clockbot/agent/report.py:769`, `clockbot/agent/incident.py:108`)
- **A page is a decision, ready to answer.** The first line says what broke and its state now. The second line says what Clockbot needs from you: nothing; one decision, with its recommendation and what happens on yes, on no and on no answer; or "your turn", with the step where it stopped. Then come the labelled findings. There is one page per incident, updated in place. (`clockbot/opsapi/app.py:898`)
- **A claim in an email or document is checked against monitoring first.** If the named service is healthy on every trusted source, the item closes without a page and its instructions are flagged in the report. (`clockbot/intake/service.py:453` for the check, `clockbot/intake/service.py:457` for the close without a page; test `test_checkout_claim_with_a_healthy_shop_closes_without_a_page` in `tests/intake/test_service.py`)
- **When two checks agree, Clockbot acts; when they disagree, you see both.** If the agent proposes exactly the fix the rules table chose and the preconditions pass, the fix runs even if the action checker objects, and the objection is shown in the report. A model that declines the fix the rules table would run (it proposes nothing to fix or a hand-over, and the table's fix has every precondition met) no longer stops it: the fix runs as in RULES mode, then verify decides, and the report carries the line "The model read it differently: {its reason}". Any other disagreement (a fix whose only support is untrusted text, or a different fix the checker also rejects) becomes an approval request showing both readings and the evidence each rests on. (`clockbot/agent/incident.py:1324`, `clockbot/agent/incident.py:1340`, and for the model that declines the table's fix `clockbot/agent/incident.py:1392`)
- **A fix rests on a finding about its own condition.** When the model proposes a fix the ops API would run, the code reads the findings the proposal says it rests on: if none of them quotes, from a trusted source, a reading that the fix's own `when` lines in the setup file read, or one of them rules that condition out, the proposal goes back to the model once to record that finding. It never stops the fix: the second time it goes on through the same checks, and the report says the model did not record the finding the fix rests on. (`clockbot/agent/basis.py:32` for the sources, `clockbot/agent/brain.py:637`, `clockbot/agent/incident.py:1429`)
- **Every stop ends in a report, a kill included.** A killed incident gets a report marked KILLED and one page. (`clockbot/agent/incident.py:1890`, `clockbot/agent/report.py:784`; test `test_kill_mid_op_closes_with_one_killed_event_one_report_one_page`)
- **Times come from the clock, and models are recorded.** Every time in a report is computed from audit-log timestamps, and clock times written by the model are removed. Every model call records the model id the API returned. (`clockbot/agent/report.py:111` and `clockbot/agent/report.py:796` for the times, `clockbot/agent/model.py:466` for the model id)

## What a judge needs

Docker with Compose v2, Make, about 1 GB of free RAM for the containers (656 to 713 MiB summed over `docker stats` during a LIVE holdout run on 2026-11-30; each shop is capped at 256 MB), and an Anthropic API key (the entry tier is enough: incidents run one at a time, each capped at 8 brain calls). `oncall`, the command line, runs as `docker compose run --rm oncall <command>` (`clockbot/oncall.py`). A full six-scenario run costs about $0.02 (measured during the build: two LIVE runs of the six, $0.019 each, 1 to 6 Claude Haiku 5.5 calls per incident; each call's cost is in the incident's `audit.jsonl`). A harder incident that escalates to Claude Sonnet 5.5 cost $0.04 to $0.07 in the 17 escalated traces in `traces/` (the cap is $0.25 per incident). Without a key, Clockbot runs in RULES mode at $0.

## How it was built

Every line of project code was written during Agentware 2026, from Nov 27 18:00 UTC to Nov 30 18:00 UTC; the commit history shows it. Built with Claude Code (Claude Opus 5.5 leading, Claude Sonnet 5.5 workers), GLM-5.3 and GLM-5.4 coding agents and Gemini 4 Hydrogen (in Antigravity), each working to a written spec; every change was reviewed before merge by Claude Opus 5.5, with second-opinion reviews from GLM, DeepSeek V4.1 Flash and Gemini. Stack: Python 3.12, FastAPI, httpx, the Anthropic SDK, pydantic, asyncio, Prometheus, Alertmanager, Toxiproxy, Docker Compose, and a single static dashboard page over SSE.
