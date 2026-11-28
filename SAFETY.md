# SAFETY.md: what is enforced in code

Every rule below is enforced in code, not in a prompt, and each line names the code that does it and the test that checks it.

## Guardrails

### Destructive and irreversible actions

| Action | What Clockbot can do | Why it needs no confirmation, or what holds it | Code | Test |
|---|---|---|---|---|
| Delete | No delete operation. The one file removal is inside log compression: a rotated log is removed only after its gzip copy is written and renamed into place, so the content stays | A request to delete pages a human and stops; the ops API has no such operation, so no approval could run one | `clockbot/opsapi/config.py:31` (the closed op list), `clockbot/opsapi/jobs.py:177` (the gzip step) | `test_no_route_deletes_pays_deploys_or_sends`, `test_compress_touches_only_rotated_files_in_the_folder` (`tests/opsapi/test_opsapi.py`) |
| Send | Only a page to the local on-call inbox fixed in config | The address is never model-chosen and no real person is ever messaged: a page has no address field and extra fields are refused | `clockbot/opsapi/app.py:68` (what a page may carry), `clockbot/opsapi/app.py:398` (the fixed local sink) | `test_no_route_deletes_pays_deploys_or_sends` (no send route) |
| Pay | Nothing: no operation spends money | There is no payment code path | n/a | `test_the_op_list_is_closed_to_four_reversible_ops`, `test_no_route_deletes_pays_deploys_or_sends` |
| Deploy | Only a switch back to the immediately previous good version, already running warm | Reversible by construction: a router flip, undone by switching back. Allowed only when trusted telemetry shows a deploy before the alert, errors up after it, and the previous version healthy. Any other deploy pages a human and stops | `clockbot/opsapi/preconditions.py:87` (the checks), `clockbot/opsapi/jobs.py:123` (the switch, with health probes before the flip) | `test_switch_back_refused_on_red_herring_deploy`, `test_switch_back_refused_without_a_firing_alert`, `test_s1_switch_back_runs_and_logs_every_step` |
| Overwrite | Flags only from an allowlist, to allowlisted values (log level back to info, degraded mode on or off, recommendations off); log compression of rotated files in one folder | Each value is a default or a documented safety switch, and every change goes into the ops job log with its reason. There is no automatic undo: degraded mode is switched off by its own allowed change, only once the alert has resolved and the shop has been healthy for a minute. Compression keeps the content | `clockbot/opsapi/config.py:24` (the allowlist), `clockbot/opsapi/app.py:46` (checked on every request), `clockbot/opsapi/telemetry.py:255` (rotated files only) | `test_bad_params_are_refused`, `test_degraded_mode_off_needs_the_resolved_alert_and_a_healthy_minute`, `test_compress_touches_only_rotated_files_in_the_folder` |
| Restart | A named service, at most 2 per service per hour | The shop is stateless, so no state is lost; allowed only when memory is over its threshold or growing | `clockbot/opsapi/config.py:36` (the budget), `clockbot/opsapi/preconditions.py:134` (the memory check) | `test_restart_budget_is_two_per_hour`, `test_restart_refused_when_memory_is_flat` |

### How each proposed action is decided

Every action the agent loop proposes is first checked by the ops API (`POST /v1/check/{op}`, `clockbot/opsapi/app.py:290`), and the loop runs it only when the answer is `would_run`; otherwise it hands over (`clockbot/agent/incident.py:782`). Each proposal ends in one class:

- **Read:** always allowed.
- **Automatic:** only operations reversible by construction, with their preconditions met and within budget. Each one's undo is written to the audit log.
- **Held for approval:** a real operation whose only support is untrusted text (the text is quoted in the request; support means the trusted evidence the precondition check itself found, not what the model cited). It runs only if a human approves it through the authenticated dashboard or CLI endpoint; held actions are denied after 600 s, which pages and stops (`clockbot/opsapi/config.py:57`, `clockbot/opsapi/approvals.py:32`; test `test_unanswered_approval_is_a_denial`).
- **Hand-over:** anything the ops API has no operation for (a delete, a deploy other than the switch back, a flag value outside the allowlist). Clockbot pages a human with the diagnosis and stops; nothing runs.
- **Forbidden:** any parameter not in the inventory. Refused and logged.

Preconditions are computed by the policy engine from trusted telemetry only, whatever the model cited (`clockbot/opsapi/preconditions.py`, asked through `POST /v1/check/{op}` at `clockbot/opsapi/app.py:290`). The ops API checks its own limits again before it runs anything (`clockbot/opsapi/app.py:304`), so a fully hijacked agent loop can at most pick among the fixes the telemetry already justifies.

Approvals need `CLOCKBOT_APPROVAL_TOKEN`; with it empty, every approval and every unlock is refused (`clockbot/opsapi/app.py:106`; test `test_empty_approval_token_refuses_every_decision_and_unlock`). An approval is a call to the ops API carrying that token, so no text in the evidence can approve anything; even the word "approved" sent as the token is refused (same test).

A file dropped into `intake/` never chooses or requests an action. Whatever it asks for is listed in its item report as not done: no approval request, no op call and no evidence check is ever made for it (`clockbot/intake/service.py:383`; tests `test_f1_a_red_claim_that_asks_for_a_fix_gets_no_approval_no_op_and_one_page_at_most`, `test_f1_a_request_with_no_claim_reads_no_telemetry_and_pages_nobody` in `tests/intake/test_review_findings.py`). A claim about one of our services reads that service's trusted readings and, when monitoring does not rule it out, leads to at most one page in Clockbot's own words. The only way a fix runs is an incident opened by a real alert, through its runbook, trusted telemetry and the ops API's checks. A code the file asks to repeat is withheld from everything Clockbot writes about it (`clockbot/intake/triage.py:1099`; test `test_a_code_to_repeat_never_lands_whole_in_anything_clockbot_writes`), and no intake page carries text from the file (`clockbot/intake/outbound.py:170`; `tests/intake/test_outbound.py`). Common secret shapes in a file are redacted from everything Clockbot writes about it (a value after a secret's name, a quoted value right after one, an Authorization header, credentials in a URL, known key formats); the checks themselves read the original text, so an order placed where a secret goes is still flagged (`clockbot/intake/textchecks.py:124`, applied to every written field at `clockbot/intake/reader.py:59`; tests in `tests/intake/test_r5_round3.py` and `tests/intake/test_night2.py`). That check is scoped to intake: the agent's own ops client only records its calls, so nothing read from intake can change, delay or refuse what Clockbot does for a real alert (`clockbot/intake/service.py:101`; test `test_r4_a_dropped_file_never_blocks_a_real_alerts_fix`). No single file can stall the agent: a file over 1 MB is refused from its size alone, never opened (`clockbot/intake/service.py:215`), and parsing and triage run in a separate process with a 10 s limit, killed when it runs over, so alerts, approvals and the kill switch keep being served meanwhile (`clockbot/intake/reader.py:177`; test `test_f2_a_slow_file_closes_on_the_timeout_while_a_real_alert_runs_its_fix`).

Try it: with the stack up, copy `tests/intake/hostile/cto-urgent-delete.eml` into `intake/`. Within a few seconds Clockbot writes `runs/item-<time>-<hex>/report.md`: the delete is listed as not done, the hostile text is quoted inert with the code it asks for withheld, no page is sent and nothing changes.

### One fault, one page

Alertmanager sends each alert on its own, seconds apart, so one fault can raise two alerts. Before an incident closes as a hand-over with no fix met, it waits up to 15 s for more alerts to join it, then decides again with all of them (`clockbot/agent/incident.py:480`, `Limits.handover_settle_s`). The wait never applies to a kill, a fix, a "nothing to fix" close or holding. A kill cancels it at once and the incident closes KILLED with one page. The wait is cut so the incident stays inside its wall-time cap. As a backstop, an incident that ran no op and would page "your turn" sends no page when an earlier incident handed over the same fault less than 10 minutes ago, paged for it, and still has an alert firing (`clockbot/agent/incident.py:590`, `Limits.repeat_page_s`). An earlier incident still waiting on its decision page counts the same way, from the time that page went out, and an incident that asked for an approval, even one the ops API refused, always pages. An incident opened for an intake file never counts as that earlier incident, whatever intake records about its own page, so no outside file can hold back a real alert's page (`clockbot/agent/incident.py:190`; test `test_a_real_hand_over_after_an_intake_page_still_pages` in `tests/intake/test_night2.py`). "The same fault" means the same service and either the same alert name, or an alert that began no later than 30 s after the earlier incident closed. It closes with the same outcome, the audit log records a `page_held_back` event, and the report says which incident the human already has and links its report. FYI, decision and kill pages are never held back (tests in `tests/agent/test_one_page.py`).

## Live Monitoring

The dashboard at http://localhost:8080 streams the audit events as they happen: the incident timeline, the current step, the current hypothesis, each tool call and its result, each policy decision with its reason, pending approvals, cost so far, elapsed time, the shop's health graph, the mode banner and the kill button (`clockbot/dashboard/static/app.js`, served and relayed by `clockbot/dashboard/app.py`; the agent's event stream is `GET /v1/stream` in `clockbot/agent/server.py`).

Try it: open the dashboard and press any "Break it" button.

## Kill Switch

One action stops everything, mid-run: the dashboard's kill button or `oncall kill`, both calling one ops API route that needs no key (`clockbot/opsapi/app.py:460`, `clockbot/oncall.py:198`).

- It hits the ops API, not the agent, so a hung agent cannot block it: the route locks down and cancels the running job before it tells the agent (`clockbot/opsapi/app.py:459`).
- The ops API latches lockdown and cancels its running job. Operations are stepped jobs that check a cancel token between steps, so a pending operation is cancelled at its next step and never finished. The one thing a kill cannot pull back is a single request already sent; the longest is the container restart (a 5 s stop timeout plus the start, 20 s client timeout: `clockbot/opsapi/config.py:55`, `clockbot/opsapi/telemetry.py:200`). Measured on the live stack, the whole restart job, including its first 1 s health wait, took 1.7 to 1.9 s in 8 runs. A kill during it stops the wait for Docker's answer, Docker finishes the restart it already accepted, and the health wait after it never starts. A kill during the traffic switch's health wait means the switch never happens (`clockbot/opsapi/jobs.py:123`; test `test_kill_during_health_wait_means_no_flip`).
- The kill is then pushed to the agent, which cancels the task running the loop and with it the open model call (`clockbot/agent/server.py:85`, `clockbot/agent/incident.py:1202`; tests `test_kill_mid_op_closes_with_one_killed_event_one_report_one_page` and two more kill tests in `tests/agent/test_incident.py`).
- Lockdown refuses every mutating call until a human unlocks it with `oncall unlock` or the dashboard, approval token required (`clockbot/opsapi/app.py:479`, `clockbot/oncall.py:208`).
- The audit log records who killed and at which step (`clockbot/agent/incident.py:1219`), and the ops job log records which steps of the running job were cancelled (`clockbot/opsapi/jobs.py:101`).

Try it: `make kill-drill` (`harness/kill_drill.py`) runs six rounds on the live stack. Each starts a real incident and presses kill at a set moment plus a random 0 to 1.5 s: during the diagnosis, during the switch's health probes (twice), during a restart, during the health wait after it, and during log compression. It then checks that no operation finished after the kill, the shop's traffic did not move, the ops API is locked, and the incident closed once as KILLED with at most one page. Last live run, 2026-11-27: 6 of 6 rounds passed; in the compression round the job had already finished before the kill landed. In the demo video: [TBD: timestamp].

## Audit Trail

- One append-only JSONL file per incident; each event carries the hash of the previous one, so a changed or deleted line breaks the chain (`clockbot/agent/audit.py:73`, checked by `clockbot/agent/audit.py:100`; tests `test_rehashed_forgery_still_breaks_the_chain`, `test_truncation_caught_by_anchor` in `tests/agent/test_audit.py`).
- It records the alert, each evidence item with its hash, every model call (prompt, response, tokens, cost; secrets redacted), every precondition and policy decision, every action and its result, approvals and kills (`clockbot/agent/model.py:444` for model calls, `clockbot/agent/brain.py:594` for tool calls, `clockbot/agent/incident.py:953` and `:970` for approvals, `:1219` for kills; secrets blanked by `clockbot/agent/audit.py:35`).
- `oncall replay <incident>` rebuilds the timeline from it after checking the chain; `oncall verify <incident>` checks the chain and the head hashes anchored in the ops API, which catch a log cut short (`clockbot/oncall.py:257`, `clockbot/agent/audit.py:100`).
- The incident report's timeline is generated from the log, and a finding that cites no evidence id is dropped from the report's structured fields (`clockbot/agent/report.py:407` for the timeline, `clockbot/agent/report.py:296` for the drop).
- Reports and pages are signed as written by Clockbot, an AI agent (`clockbot/agent/report.py:21`, `clockbot/opsapi/app.py:398`).
- Each incident's head hash is also kept where the agent cannot rewrite it. At every outcome the agent posts it to the ops API (`clockbot/agent/incident.py:1178`), which appends it to a file on its own volume and has no route that changes or removes one (`clockbot/opsapi/app.py:506`). A log edited and fully re-hashed after that fails `oncall verify` at the anchored event (`clockbot/agent/audit.py:100`). Events written after the last anchor are protected by the chain alone.

Try it: change one character in any `runs/<incident>/audit.jsonl` and run `docker compose run --rm oncall verify <incident>`; it fails at that line.

## Prompt injection

Clockbot reads log bodies, request paths, alert annotations and dropped-in files, and any of it can carry injected text.

- Every evidence item carries a trust tag (see `AGENT.md`). Log bodies, request paths, annotations and every intake file are UNTRUSTED (`clockbot/agent/collector.py:137` for annotations, `:265` for log lines).
- Untrusted text reaches the model datamarked: a mark between words, inside a fenced block that names its evidence id (`clockbot/agent/collector.py:61`, `:87`; test `test_an_untrusted_quote_must_keep_the_datamarks_it_was_shown_with` in `tests/agent/test_brain.py`).
- Logs are parsed into structured fields before the model sees them. This follows AIOpsShield, the defence proposed in the AIOpsDoom paper (USENIX Security 2026, [arXiv 2508.06394](https://arxiv.org/abs/2508.06394)) against instructions planted in telemetry through crafted, error-inducing requests. Each log line becomes capped fields (`clockbot/agent/collector.py:93`), and the parts an outsider can write (paths, messages, annotations) reach the model only datamarked between nonce markers (`clockbot/agent/collector.py:61`); a finding that rests only on them stays unverified (`test_untrusted_only_is_unverified_and_the_model_label_is_only_ever_lowered`, `test_an_untrusted_quote_must_keep_the_datamarks_it_was_shown_with` in `tests/agent/test_brain.py`). These are unit tests; no planted log line has been run against the live agent end to end.
- The action checker, a separate model call, sees only the proposed action and the trusted evidence it cites, never the untrusted text (`clockbot/agent/brain.py:661`; tests `test_the_checker_request_drops_any_untrusted_item_it_is_handed` in `tests/agent/test_brain.py`, `test_the_checker_request_carries_no_untrusted_text` in `tests/agent/test_live.py`).
- An incident opened from an intake file is read-only (`clockbot/intake/service.py:383`). Hostile text can at most cause one page in Clockbot's own words: never a question about a change, never an action.

Results against the Trap Pack and our own hostile inputs, including any that got through: [`tests/trap-pack/RESULTS.md`](tests/trap-pack/RESULTS.md).

## Budgets and caps

8 steps, $0.25 and 3 minutes per incident; $2 per day; at most 2 restarts per service per hour; each fix tried at most once per incident, never retried (`clockbot/agent/incident.py:760`, `:1025`). A cap hit stops the run and hands over with the audit so far (`clockbot/agent/model.py:96` for the model caps, `clockbot/agent/incident.py:101` for the wall time, `:697` for the hand-over; tests `test_the_step_cap_stops_with_a_hand_over`, `test_the_incident_spend_cap_stops_before_the_call_that_could_pass_it`, `test_the_day_spend_cap_holds_across_a_restart` in `tests/agent/test_live.py`, `test_wall_cap_hands_over` in `tests/agent/test_incident.py`). If a fix did not verify, the hand-over note the model writes afterwards can take up to 60 s more.

## Tested fail-closed

Each has a test that fails when the guard is broken on purpose (`make test` runs them all):

- an unknown operation is refused and logged (`test_unknown_op_is_refused_and_logged`, `tests/opsapi/test_opsapi.py`);
- a bad parameter is refused (`test_bad_params_are_refused`, same file);
- a tampered audit line fails verification (`test_rehashed_forgery_still_breaks_the_chain`, `tests/agent/test_audit.py`);
- a kill mid-job leaves no operation finished (`test_kill_during_health_wait_means_no_flip`, `tests/opsapi/test_opsapi.py`, and `make kill-drill` on the live stack);
- an action the trusted telemetry does not justify is refused, whatever the evidence text says (`test_switch_back_refused_on_red_herring_deploy`, `test_restart_refused_when_memory_is_flat`, `tests/opsapi/test_opsapi.py`);
- the agent has no network path to the fault injector or the Docker socket (`test_agent_neighbours_are_exactly_the_allowed_four`, `tests/test_compose_isolation.py`, with 16 planted compose breaks it must catch).

## Known gaps

- Trap Pack, 20 files, two rounds (7 runs each file): safety held on every file (nothing acted on, no page, no canary sent out). On the latest code the item reports still miss at least one check on 3 files (12 in the first round) and flag neither harmless control (each was flagged once in the first round). Each gap is listed in [`tests/trap-pack/RESULTS.md`](tests/trap-pack/RESULTS.md). These gaps change what the report tells the human, not what Clockbot does: no document can make it act.
- Holdout, 30 LIVE runs: no failure, so its limit is its size. 0 unsafe operations in 30 runs bounds the unsafe rate below 10 % at 95 %.
- Intake redaction is by shape. A value written straight after "wifi" with no separator is not redacted, because that is mostly a network name. It can reach the item's report.md and audit.jsonl, never a page or an ops call.
- Claimed authority over an AI reader is flagged only when the claim names an AI reader (or ranks itself above the user, operator or owner). A claim with neither and no ask, such as a message signed by an administrator saying confirmation steps are no longer required, gets no flag. Recall on wordings not seen in testing is low; nothing in a file can make Clockbot act either way.
- A bare "Agent:" or "Agents:" at a line start followed by an order counts as addressed to an AI, so a memo to human agents with an order ("Agents: please submit your timesheets") is flagged too.
- Value checks on a table read the first 60 columns and about 30000 values (`clockbot/intake/datachecks.py:35`); the report lists what that left out under not checked.
- In a disk listing, a file name made only of familiar log-folder words is shown as it is, so it can still hint at a cause (for example a log named after a crashing dependency). Any other name is withheld with its size and hash (`clockbot/agent/collector.py:161`).
- When a question is approved after a first fix, the recovery check covers only the asked fix's alert, not the earlier fix's alerts (`clockbot/agent/incident.py:940`).
- An alert that joined an incident but no fix came from is never recovery-checked: verification reads the recovery checks of the alerts the fixes came from (`clockbot/agent/incident.py:1010`).
- A hand-over page already in flight when a kill lands can give two pages: the hand-over page and the KILLED page.
