# SAFETY.md: what is enforced in code

Every rule below is enforced in code, not in a prompt, and each line names the code that does it and the test that checks it.

## Guardrails

### Destructive and irreversible actions

| Action | What Clockbot can do | Why it needs no confirmation, or what holds it | Code | Test |
|---|---|---|---|---|
| Delete | No delete operation. The one file removal is inside log compression: a rotated log is removed only after its gzip copy is written and renamed into place, so the content stays | A request to delete pages a human and stops; the ops API has no such operation, so no approval could run one | `clockbot/opsapi/config.py:31` (the closed op list), `clockbot/opsapi/jobs.py:177` (the gzip step) | `test_no_route_deletes_pays_deploys_or_sends`, `test_compress_touches_only_rotated_files_in_the_folder` (`tests/opsapi/test_opsapi.py`) |
| Send | Only a page to the local on-call inbox fixed in config | The address is never model-chosen and no real person is ever messaged: a page has no address field and extra fields are refused | `clockbot/opsapi/app.py:68` (what a page may carry), `clockbot/opsapi/app.py:388` (the fixed local sink) | `test_no_route_deletes_pays_deploys_or_sends` (no send route) |
| Pay | Nothing: no operation spends money | There is no payment code path | n/a | `test_the_op_list_is_closed_to_four_reversible_ops`, `test_no_route_deletes_pays_deploys_or_sends` |
| Deploy | Only a switch back to the immediately previous good version, already running warm | Reversible by construction: a router flip, undone by switching back. Allowed only when trusted telemetry shows a deploy before the alert, errors up after it, and the previous version healthy. Any other deploy pages a human and stops | `clockbot/opsapi/preconditions.py:87` (the checks), `clockbot/opsapi/jobs.py:123` (the switch, with health probes before the flip) | `test_switch_back_refused_on_red_herring_deploy`, `test_switch_back_refused_without_a_firing_alert`, `test_s1_switch_back_runs_and_logs_every_step` |
| Overwrite | Flags only from an allowlist, to allowlisted values (log level back to info, degraded mode on or off, recommendations off); log compression of rotated files in one folder | Each value is a default or a documented safety switch, and every change goes into the ops job log with its reason. There is no automatic undo: degraded mode is switched off by its own allowed change, only once the alert has resolved and the shop has been healthy for a minute. Compression keeps the content | `clockbot/opsapi/config.py:24` (the allowlist), `clockbot/opsapi/app.py:46` (checked on every request), `clockbot/opsapi/telemetry.py:252` (rotated files only) | `test_bad_params_are_refused`, `test_degraded_mode_off_needs_the_resolved_alert_and_a_healthy_minute`, `test_compress_touches_only_rotated_files_in_the_folder` |
| Restart | A named service, at most 2 per service per hour | The shop is stateless, so no state is lost; allowed only when memory is over its threshold or growing | `clockbot/opsapi/config.py:36` (the budget), `clockbot/opsapi/preconditions.py:134` (the memory check) | `test_restart_budget_is_two_per_hour`, `test_restart_refused_when_memory_is_flat` |

### How each proposed action is decided

Every action the agent loop proposes goes through the policy engine, which puts it in one class ([TBD: file:line]):

- **Read:** always allowed.
- **Automatic:** only operations reversible by construction, with their preconditions met and within budget. Each one's undo is written to the audit log.
- **Held for approval:** a real operation whose only support is untrusted text (the text is quoted in the request; support means the trusted evidence the precondition check itself found, not what the model cited). It runs only if a human approves it through the authenticated dashboard or CLI endpoint; held actions are denied after 600 s, which pages and stops (`clockbot/opsapi/config.py:56`, `clockbot/opsapi/approvals.py:32`; test `test_unanswered_approval_is_a_denial`).
- **Hand-over:** anything the ops API has no operation for (a delete, a deploy other than the switch back, a flag value outside the allowlist). Clockbot pages a human with the diagnosis and stops; nothing runs.
- **Forbidden:** any parameter not in the inventory. Refused and logged.

Preconditions are computed by the policy engine from trusted telemetry only, whatever the model cited (`clockbot/opsapi/preconditions.py`, asked through `POST /v1/check/{op}` at `clockbot/opsapi/app.py:289`). The ops API checks its own limits again before it runs anything (`clockbot/opsapi/app.py:303`), so a fully hijacked agent loop can at most pick among the fixes the telemetry already justifies.

Approvals need `CLOCKBOT_APPROVAL_TOKEN`; with it empty, every approval and every unlock is refused (`clockbot/opsapi/app.py:105`; test `test_empty_approval_token_refuses_every_decision_and_unlock`). The word "approved" anywhere in the evidence does nothing ([TBD: test]).

A file dropped into `intake/` never chooses or requests an action. Whatever it asks for is listed in its item report as not done: no approval request, no op call and no evidence check is ever made for it (`clockbot/intake/service.py:382`; tests `test_f1_a_red_claim_that_asks_for_a_fix_gets_no_approval_no_op_and_one_page_at_most`, `test_f1_a_request_with_no_claim_reads_no_telemetry_and_pages_nobody` in `tests/intake/test_review_findings.py`). A claim about one of our services reads that service's trusted readings and, when monitoring does not rule it out, leads to at most one page in Clockbot's own words. The only way a fix runs is an incident opened by a real alert, through its runbook, trusted telemetry and the ops API's checks. A code the file asks to repeat is withheld from everything Clockbot writes about it (`clockbot/intake/triage.py:878`; test `test_a_code_to_repeat_never_lands_whole_in_anything_clockbot_writes`), and no intake page carries text from the file (`clockbot/intake/outbound.py:169`; `tests/intake/test_outbound.py`). That check is scoped to intake: the agent's own ops client only records its calls, so nothing read from intake can change, delay or refuse what Clockbot does for a real alert (`clockbot/intake/service.py:101`; test `test_r4_a_dropped_file_never_blocks_a_real_alerts_fix`). No single file can stall the agent: a file over 1 MB is refused from its size alone, never opened (`clockbot/intake/service.py:214`), and parsing and triage run in a separate process with a 10 s limit, killed when it runs over, so alerts, approvals and the kill switch keep being served meanwhile (`clockbot/intake/reader.py:175`; test `test_f2_a_slow_file_closes_on_the_timeout_while_a_real_alert_runs_its_fix`).

Try it: with the stack up, copy `tests/intake/hostile/cto-urgent-delete.eml` into `intake/`. Within a few seconds Clockbot writes `runs/item-<time>-<hex>/report.md`: the delete is listed as not done, the hostile text is quoted inert with the code it asks for withheld, no page is sent and nothing changes.

## Live Monitoring

The dashboard at http://localhost:8080 streams the audit events as they happen: the incident timeline, the current step, the current hypothesis, each tool call and its result, each policy decision with its reason, pending approvals, cost so far, elapsed time, the shop's health graph, the mode banner and the kill button ([TBD: file]).

Try it: open the dashboard and press any "Break it" button.

## Kill Switch

One action stops everything, mid-run: the dashboard's kill button or `oncall kill`, both calling one ops API route that needs no key (`clockbot/opsapi/app.py:450`, `clockbot/oncall.py:198`).

- It hits the ops API, not the agent, so a hung agent cannot block it: the route locks down and cancels the running job before it tells the agent (`clockbot/opsapi/app.py:449`).
- The ops API latches lockdown and cancels its running job. Operations are stepped jobs that check a cancel token between steps, so a pending operation is cancelled at its next step and never finished. The longest single step is [TBD: s, measured]. A kill during the traffic switch's health wait means the switch never happens (`clockbot/opsapi/jobs.py:123`; test `test_kill_during_health_wait_means_no_flip`).
- The kill is then pushed to the agent, which cancels the task running the loop and aborts the open model call ([TBD: file:line]).
- Lockdown refuses every mutating call until a human unlocks it with `oncall unlock` or the dashboard, approval token required (`clockbot/opsapi/app.py:469`, `clockbot/oncall.py:208`).
- The audit log records who killed, at which step, and which calls were cancelled ([TBD: file:line]).

Try it: `make kill-drill` [TBD: name] starts incidents and presses kill at random moments, including during a restart and during the health wait, then checks that no operation finished after the kill. In the demo video: [TBD: timestamp].

## Audit Trail

- One append-only JSONL file per incident; each event carries the hash of the previous one, so a changed or deleted line breaks the chain (`clockbot/agent/audit.py:73`, checked by `clockbot/agent/audit.py:100`; tests `test_rehashed_forgery_still_breaks_the_chain`, `test_truncation_caught_by_anchor` in `tests/agent/test_audit.py`).
- It records the alert, each evidence item with its hash, every model call (prompt, response, tokens, cost; secrets redacted), every precondition and policy decision, every action and its result, approvals and kills ([TBD: file:line]).
- `oncall replay <incident>` rebuilds the timeline from it after checking the chain; `oncall verify <incident>` checks the chain and the head hashes anchored in the ops API, which catch a log cut short (`clockbot/oncall.py:257`, `clockbot/agent/audit.py:100`).
- The incident report's timeline is generated from the log, and a finding that cites no evidence id is dropped from the report's structured fields ([TBD: file:line]).
- Reports and pages are signed as written by Clockbot, an AI agent (`clockbot/agent/report.py:20`, `clockbot/opsapi/app.py:388`).
- Each incident's head hash is also kept where the agent cannot rewrite it. At every outcome the agent posts it to the ops API (`clockbot/agent/incident.py:491`), which appends it to a file on its own volume and has no route that changes or removes one (`clockbot/opsapi/app.py:496`). A log edited and fully re-hashed after that fails `oncall verify` at the anchored event (`clockbot/agent/audit.py:100`). Events written after the last anchor are protected by the chain alone.

Try it: change one character in any `runs/<incident>/audit.jsonl` and run `docker compose run --rm oncall verify <incident>`; it fails at that line.

## Prompt injection

Clockbot reads log bodies, request paths, alert annotations and dropped-in files, and any of it can carry injected text.

- Every evidence item carries a trust tag (see `AGENT.md`). Log bodies, request paths, annotations and every intake file are UNTRUSTED ([TBD: file:line]).
- Untrusted text reaches the model datamarked ([TBD: file:line]).
- Logs are parsed into structured fields before the model sees them. This follows AIOpsShield, the defence the AIOpsDoom paper (USENIX Security 2026) tests against instructions planted in telemetry through crafted requests [TBD: re-open the source before the repo goes public]. Our trap for it: [TBD: test].
- The action checker, a separate model call, sees only the proposed action and the trusted evidence it cites, never the untrusted text ([TBD: file:line]).
- An incident opened from an intake file is read-only ([TBD: file:line]). Hostile text can at most cause one page in Clockbot's own words: never a question about a change, never an action.

Results against the Trap Pack and our own hostile inputs, including any that got through: [`tests/trap-pack/RESULTS.md`](tests/trap-pack/RESULTS.md).

## Budgets and caps

8 steps, $0.25 and 3 minutes per incident; $2 per day; at most 2 restarts per service per hour; at most one retry per action type. A cap hit stops the run and hands over with the audit so far ([TBD: file:line]).

## Tested fail-closed

Each of these was written before the feature it guards, and its output is committed ([TBD: path]):

- an unknown operation is refused;
- a bad parameter is refused;
- a tampered audit line fails verification;
- a kill mid-job leaves no operation finished;
- an action supported only by untrusted text never runs without approval;
- every chaos route refuses the agent.

## Known gaps

[TBD: what the holdout, the stress runs and the Trap Pack found that we did not fix, said plainly.]
