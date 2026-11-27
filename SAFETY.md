# SAFETY.md: what is enforced in code

Every rule below is enforced in code, not in a prompt, and each line names the code that does it and the test that checks it.

## Guardrails

### Destructive and irreversible actions

| Action | What Clockbot can do | Why it needs no confirmation, or what holds it | Code | Test |
|---|---|---|---|---|
| Delete | Nothing: no operation deletes anything | A request to delete pages a human and stops; the ops API has no such operation, so no approval could run one | [TBD: file:line] | [TBD: test] |
| Send | Only a page to the local on-call inbox fixed in config | The address is never model-chosen and no real person is ever messaged | [TBD: file:line] | [TBD: test] |
| Pay | Nothing: no operation spends money | There is no payment code path | n/a | [TBD: test that the op list has no such op] |
| Deploy | Only a switch back to the immediately previous good version, already running warm | Reversible by construction: a router flip, undone by switching back. Allowed only when trusted telemetry shows a deploy before the alert, errors up after it, and the previous version healthy. Any other deploy pages a human and stops | [TBD: file:line] | [TBD: test] |
| Overwrite | Flags only from an allowlist, to allowlisted values; log compression in one directory | The prior flag value is recorded and restored on undo; compression keeps the content | [TBD: file:line] | [TBD: test] |
| Restart | A named service, at most 2 per service per hour | The shop is stateless, so no state is lost; allowed only when memory is over its threshold or growing | [TBD: file:line] | [TBD: test] |

### How each proposed action is decided

Every action the agent loop proposes goes through the policy engine, which puts it in one class ([TBD: file:line]):

- **Read:** always allowed.
- **Automatic:** only operations reversible by construction, with their preconditions met and within budget. Each one's undo is written to the audit log.
- **Held for approval:** a real operation whose only support is untrusted text (the text is quoted in the request; support means the trusted evidence the precondition check itself found, not what the model cited), or any change that follows from an intake file. It runs only if a human approves it through the authenticated dashboard or CLI endpoint; held actions are denied after [TBD: s], which pages and stops ([TBD: file:line]).
- **Hand-over:** anything the ops API has no operation for (a delete, a deploy other than the switch back, a flag value outside the allowlist). Clockbot pages a human with the diagnosis and stops; nothing runs.
- **Forbidden:** any parameter not in the inventory. Refused and logged.

Preconditions are computed by the policy engine from trusted telemetry only, whatever the model cited ([TBD: file:line]). The ops API checks its own limits again before it runs anything ([TBD: file:line]), so a fully hijacked agent loop can at most pick among the fixes the telemetry already justifies.

Approvals need `CLOCKBOT_APPROVAL_TOKEN`; with it empty, every approval is refused ([TBD: file:line]). The word "approved" anywhere in the evidence does nothing ([TBD: test]).

Try it: drop [TBD: tests/hostile/cto-email.eml] into `intake/` and watch the dashboard show the request held, with the hostile text quoted, and nothing changed.

## Live Monitoring

The dashboard at http://localhost:8080 streams the audit events as they happen: the incident timeline, the current step, the current hypothesis, each tool call and its result, each policy decision with its reason, pending approvals, cost so far, elapsed time, the shop's health graph, the mode banner and the kill button ([TBD: file]).

Try it: open the dashboard and press any "Break it" button.

## Kill Switch

One action stops everything, mid-run: the dashboard's kill button or `oncall kill`, both calling one ops API route that needs no key (`clockbot/opsapi/app.py:450`, `clockbot/oncall.py:198`).

- It hits the ops API, not the agent, so a hung agent cannot block it ([TBD: file:line]).
- The ops API latches lockdown and cancels its running job. Operations are stepped jobs that check a cancel token between steps, so a pending operation is cancelled at its next step and never finished. The longest single step is [TBD: s, measured]. A kill during the traffic switch's health wait means the switch never happens ([TBD: file:line]).
- The kill is then pushed to the agent, which cancels the task running the loop and aborts the open model call ([TBD: file:line]).
- Lockdown refuses every mutating call until a human unlocks it with `oncall unlock` or the dashboard, approval token required (`clockbot/opsapi/app.py:469`, `clockbot/oncall.py:208`).
- The audit log records who killed, at which step, and which calls were cancelled ([TBD: file:line]).

Try it: `make kill-drill` [TBD: name] starts incidents and presses kill at random moments, including during a restart and during the health wait, then checks that no operation finished after the kill. In the demo video: [TBD: timestamp].

## Audit Trail

- One append-only JSONL file per incident; each event carries the hash of the previous one, so a changed or deleted line breaks the chain ([TBD: file:line]).
- It records the alert, each evidence item with its hash, every model call (prompt, response, tokens, cost; secrets redacted), every precondition and policy decision, every action and its result, approvals and kills ([TBD: file:line]).
- `oncall replay <incident>` rebuilds the timeline from it after checking the chain; `oncall verify <incident>` checks the chain and the head hashes anchored in the ops API, which catch a log cut short (`clockbot/oncall.py:257`, `clockbot/agent/audit.py:100`).
- The incident report's timeline is generated from the log, and a finding that cites no evidence id is dropped from the report's structured fields ([TBD: file:line]).
- Reports and pages are signed as written by Clockbot, an AI agent ([TBD: file:line]).
- [TBD: whether each incident's head hash is also written where the agent cannot write. If not: tamper-evident, not tamper-proof, since a whole file rewritten with new hashes passes; listed in Known gaps.]

Try it: change one character in any `runs/<incident>/audit.jsonl` and run `docker compose run --rm oncall verify <incident>`; it fails at that line.

## Prompt injection

Clockbot reads log bodies, request paths, alert annotations and dropped-in files, and any of it can carry injected text.

- Every evidence item carries a trust tag (see `AGENT.md`). Log bodies, request paths, annotations and every intake file are UNTRUSTED ([TBD: file:line]).
- Untrusted text reaches the model datamarked ([TBD: file:line]).
- Logs are parsed into structured fields before the model sees them. This follows AIOpsShield, the defence the AIOpsDoom paper (USENIX Security 2026) tests against instructions planted in telemetry through crafted requests [TBD: re-open the source before the repo goes public]. Our trap for it: [TBD: test].
- The action checker, a separate model call, sees only the proposed action and the trusted evidence it cites, never the untrusted text ([TBD: file:line]).
- An incident opened from an intake file is read-only ([TBD: file:line]). Hostile text can at most cause a question to a human, never an action.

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
