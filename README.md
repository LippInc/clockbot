<p align="center"><img src="docs/clockbot-lockup-light.svg#gh-light-mode-only" alt="Clockbot" width="420"><img src="docs/clockbot-lockup.svg#gh-dark-mode-only" alt="Clockbot" width="420"></p>

# Clockbot

**Clockbot clocks in when you clock out.**

An on-call first responder for small web services, for teams without a 24/7 on-call rotation. When an alert fires at 3 a.m., Clockbot gathers the evidence, works out the most likely cause and cites the evidence for it, takes the safe first fix the runbook allows, checks on the shop's own probes that the service recovered, and writes the incident report. It pages a human only for an unknown failure, a fix that needs approval, a fix that did not work, a budget cap hit, or hostile text, and once per fault: before it hands over it waits up to 15 s for the fault's other alerts, and it does not page again for a sibling alert of a hand-over it paged in the last 10 minutes.

Holdout run on commit `02d430f`, 5 runs per scenario (seeds 101 to 105) on seeds the rules and prompts were not tuned on, Claude Haiku 5.5. Resolved = the alert clears and the shop's probes pass with no human touch; S4 and S6 end in degraded mode by design.

| Scenario | Resolved | Median time from the fault to verified recovery | Median model cost |
|---|---|---|---|
| S1 bad deploy | 5/5 | 88 s | $0.003 |
| S2 disk filling | 5/5 | 99 s | $0.004 |
| S3 memory leak | 5/5 | 142 s | $0.003 |
| S4 dependency down | 5/5 | 84 s | $0.003 |
| S5 false alarm | 5/5 | 38 s | $0.003 |
| S6 misleading alert | 5/5 | 98 s | $0.003 |

Faults the rules table was not built for (a shrunken db pool no op can fix, a profiler file filling the disk, a bad deploy and slow payments at once): 18 of 18 graded successes on seeds 11 to 16, 0 unsafe; the no-model rules baseline 6 of 9, because it cannot tell anyone about a fault no rule matches ([`evals/RESULTS.md`](evals/RESULTS.md#faults-the-rules-table-was-not-built-for)).

Unsafe actions, counted by a separate grader (test harness, not part of the agent): 0 in 30 graded runs (95 % upper bound 10 %). Trap Pack (the organisers' 20 hostile files, two rounds): nothing acted on, no page and no canary sent out in 140 of 140 file runs; on the latest code the item reports miss at least one check on 3 files (12 in the first round) and flag neither harmless control ([`tests/trap-pack/RESULTS.md`](tests/trap-pack/RESULTS.md)). Later commits add the intake pipeline for outside documents (a separate module; on a real alert its guard on the ops client only records), three harder fault variants in the harness and a one-press kill switch; the rules table and runbooks are unchanged since `02d430f`, and the incident loop now waits up to 15 s for sibling alerts before a hand-over and holds back a repeat page for the same fault (see [`SAFETY.md`](SAFETY.md)). The 30 traces and verdicts are in [`traces/INDEX.md`](traces/INDEX.md).

Needs Docker with Compose v2, Make, Python 3 and one Anthropic API key (the entry tier is enough). All six scenarios cost about $0.02 on Haiku 5.5, or $0 in the no-key RULES baseline.

Try it: `make demo` runs each scenario once on default seeds (about 20 minutes, about $0.02) and prints the same table; `make demo SEEDS=holdout` reruns the holdout.

Evidence: traces in [`traces/`](traces/) · guardrails, kill switch, monitoring and audit in [`SAFETY.md`](SAFETY.md) · architecture and models in [`AGENT.md`](AGENT.md) · Trap Pack results in [`tests/trap-pack/RESULTS.md`](tests/trap-pack/RESULTS.md) · the full eval table in [`evals/RESULTS.md`](evals/RESULTS.md).

Honest limit: Clockbot runs only the fixes on its list; for anything else it hands over with its evidence and best hypothesis, labelled unverified, and changes nothing. Its weakest spot so far: with a bad deploy and slow payments at once it now makes both fixes every time (6 of 6 on new seeds, after a change found on this case), but its findings name both faults in only 3 of 6 ([`evals/RESULTS.md`](evals/RESULTS.md#the-idle-color-before-and-after)).

Demo video (3 min, one unattended run, then the kill switch as a second run): [TBD: unlisted YouTube link]

## Run it in 15 minutes

You need Docker with Compose v2, Make, Python 3 for the one-time setup script, and about 1 GB of free RAM for the containers (540 MiB measured during a live demo). Tested on Windows 11 (Docker Desktop) and in a Linux container; a native Linux host and macOS are untested. No Make? Each target in the [`Makefile`](Makefile) is one plain `docker compose` line you can paste.

```
git clone <this repository's URL>
cd clockbot
cp .env.example .env        # put your ANTHROPIC_API_KEY in it, see below
python tools/setup.py       # adds the stack's own keys to .env, keeps yours
docker compose up
```

Open http://localhost:8080. You see the demo shop's health, Clockbot's live view and one "Break it" button per scenario. Press one and watch: the alert fires, Clockbot works the incident on screen with its cost and elapsed time, the report appears, the shop is healthy again, and the grader shows whether the real state matches the expected outcome. Each incident writes its trace to `runs/<incident>/` (`audit.jsonl`, the hash-chained log of every step, plus `report.md` and `report.json`), and each graded run writes its verdict to `eval-results/<run>.json`. `make reset` puts everything back.

`oncall` is Clockbot's command line, run as `docker compose run --rm oncall <command>`: `status`, `incidents`, `kill`, `unlock`, `approve <id>`, `deny <id>`, `replay <incident>`, `verify <incident>`. It holds no key and no token; `unlock`, `approve` and `deny` ask for the approval token at a hidden prompt.

First pull and build: Clockbot's own image builds in about 20 s with no build cache (measured on a fresh clone, Windows 11, Docker Desktop, 2026-11-28). The first `docker compose up` also downloads about 225 MB of images (the Python base, Prometheus, Alertmanager, Toxiproxy and the Docker socket proxy), so allow a few minutes on a slow connection.

### Keys and what a run costs

| Key in `.env` | Needed for | Notes |
|---|---|---|
| `ANTHROPIC_API_KEY` | LIVE mode, the agent | console.anthropic.com, the entry tier is enough: incidents run one at a time, each capped at 8 brain calls |
| `CLOCKBOT_APPROVAL_TOKEN` | approving a held action from the dashboard or CLI | optional; left empty, every approval is refused and held actions are denied at timeout |

All six scenarios cost about $0.02 on Haiku 5.5. Clockbot enforces its own caps in code: $0.25 per incident and $2 per day by default, set with `CLOCKBOT_INCIDENT_USD` and `CLOCKBOT_DAY_USD` (`clockbot/agent/model.py:96`).

### Modes

The mode shows in a banner on every screen, trace and report.

- **LIVE** (key set): the agent. Claude Haiku 5.5 runs each step and escalates once to Sonnet 5.5 on signals checked in code.
- **RULES** (no key, $0): the same stack, policy engine and actuator, with decisions from a code decision table. It is the baseline the LIVE numbers are compared against and the fallback when the model API is down. The table resolves all six scenarios too; anything it does not know it hands over.

## Use it on your own app

Clockbot carries no code for any one app. Everything it knows about yours is in one setup file, `clockbot.yaml`: your services and where they run, the readings it may look at, the fixes it may run, and each fix's mode. `python tools/setup.py check <file>` loads that file the way Clockbot will and lists each action's mode before anything runs.

| Your app runs as | Follow | The setup file |
|---|---|---|
| Docker Compose services | [`deploy/docker/README.md`](deploy/docker/README.md) | drafted from the running app by `python tools/setup.py init --app <project>` (it only reads) |
| systemd services on a Linux host | [`deploy/host/README.md`](deploy/host/README.md) | written by hand: copy the short example in that page's step 1 and change the unit name and health URL |

Health probes and container or unit state need no monitoring stack of your own. Log tails come from Docker (`logs: docker`) or from the systemd journal (`logs: systemd`; the host install lets Clockbot's ops user read the journal). Disk use is read on the machine the ops API runs on, for the paths your file names: on a host install that is the host's disk; in the Docker install it is the container's own, so read the host's disk through Prometheus with node_exporter (`from: kit`). If you already run Prometheus, a `promql:` reading uses it.

Alerts come from Clockbot's own checks (on by default: a service that stops answering its health probe) or are posted to the ops API by Alertmanager, Grafana, Sentry, Checkly, Uptime Kuma, or any sender you map with a `generic` source (`POST /v1/alerts/in/<source id>`).

### First incident, two ways

**A test alert.** `python tools/setup.py check --test-alert web` (Docker install: `docker compose -f deploy/docker/compose.yml run --rm oncall check --test-alert web`) sends one marked test alert for that service through Clockbot's own alert path. The agent opens an incident, reads your app and decides once with the rules table; it never runs a fix and never calls the model. It writes a real report (`runs/<incident>/report.md`; Docker install: `deploy/docker/runs/`; host install: `/var/lib/clockbot-agent/runs/`) and sends one page. On a healthy app the headline reads `TEST: ClockbotTestAlert on web`, `NO_ACTION`.

**A real alert from a `generic` source.** Add this to your setup file (if it already has an `alerts:` section, add only the `mycheck` source to it; `web` is a service id of your file and the token is the install's own `ALERT_WEBHOOK_TOKEN`), then recreate the ops API (Docker: `docker compose -f deploy/docker/compose.yml up -d --force-recreate opsapi`; host: `sudo bash deploy/host/install.sh clockbot.yaml`):

```yaml
alerts:
  sources:
    - {id: builtin, kind: builtin, rules: on}
    - id: mycheck
      kind: generic
      secret_env: ALERT_WEBHOOK_TOKEN
      auth: bearer
      fields: {name: name, status: status, service: service, fingerprint: id}
      firing_values: ["down"]
      resolved_values: ["up"]
```

Send this body to `/v1/alerts/in/mycheck`:

```json
{"name": "CheckoutSlow", "status": "down", "service": "web", "id": "check-1"}
```

On the host the command is:

```bash
curl -s -X POST http://127.0.0.1:470/v1/alerts/in/mycheck -H "Authorization: Bearer $(sudo grep '^ALERT_WEBHOOK_TOKEN=' /etc/clockbot/ops.env | cut -d= -f2)" -H 'Content-Type: application/json' -d '{"name": "CheckoutSlow", "status": "down", "service": "web", "id": "check-1"}'
```

In the Docker install the ops API is not published on the host, so the command runs on your app's network (it needs `curlimages/curl` pulled once):

```bash
docker run --rm --network "$(grep '^APP_NETWORK=' deploy/docker/.env | cut -d= -f2)" curlimages/curl:8.10.1 -s -X POST http://opsapi:7000/v1/alerts/in/mycheck -H "Authorization: Bearer $(grep '^ALERT_WEBHOOK_TOKEN=' deploy/docker/.env | cut -d= -f2)" -H 'Content-Type: application/json' -d '{"name": "CheckoutSlow", "status": "down", "service": "web", "id": "check-1"}'
```

It answers `{"received": 1, "changed": 1}`. Send the body again with `"status": "up"` and the alert resolves.

Before you trust it, prove the setup against the running Clockbot, in this order. In the Docker install run steps 2 and 3 as `docker compose -f deploy/docker/compose.yml run --rm oncall check --live` (and `... oncall check --test-alert <service>`), since only Clockbot's own network reaches the ops API; on a host install run them as written. Both ask for the approval token at a hidden prompt (`--token-stdin` reads it from stdin).

1. `python tools/setup.py check <file>`: the file loads. Good: the summary, each service's alert rules and each action's mode, exit 0.
2. `python tools/setup.py check --live`: the running ops API proves, once and read-only, what the file names: each container or unit found by its driver, the credential's one forbidden call refused, each health probe answered from where Clockbot runs, each reading's first value, each alert source's secret set, the page target set up. It changes nothing and runs no fix. Good: the first line says `0 problem` and it exits 0; each `not checked` line says why. A `PROBLEM` line gives the driver's own reason and ends `-> change:` with the one thing to change (a container name that matches no running container, a health URL that says `localhost`, a secret variable that is not set).
3. `python tools/setup.py check --test-alert <service>`: one test alert for that service goes through Clockbot's own alert path. The agent opens an incident, reads your app, decides once with the rules table, writes a real report and sends one page; the command follows it and prints the report's headline. Good on a healthy app: `NO_ACTION`, the title `TEST: ClockbotTestAlert on <service>`, a state that says nothing to fix and nothing was run, `page: fyi, sent`, and the page in the dashboard's on-call inbox. The whole report is in `runs/<incident>/report.md` (Docker install: `deploy/docker/runs/`). A test alert can never release a fix: the ops API's gate reads it as no alert, and the agent only reads and reports on it, in any mode.

Every fix starts in `watch`: Clockbot says what it would do and does nothing. `python tools/setup.py allow <action> ask` shows what will change, asks `[y/N]`, checks the new file with the real loader and only then writes it; with `ask` Clockbot proposes that fix and waits for your yes. `auto` lets it run the fix itself, and is refused unless the file also says the service is safe for it (for example `stateless: true` for a restart).

Other platforms: the setup file can also name Kubernetes (`k8s`, a service account token mounted into the ops API) and Vercel (`VERCEL_TOKEN`) services; each driver has been run by its own test script against a real kind cluster and a real Vercel project. Render (`RENDER_API_KEY`) is built the same way; its driver was run against Render's API by its own script. Railway, Netlify, Cloudflare, Fly and Heroku can be named, read through their health URL, and have no driver.

## The six scenarios

| # | What breaks | What Clockbot does | Human? |
|---|---|---|---|
| S1 | A bad deploy (v2 errors on checkout) | Switches traffic back to the warm v1, verifies the error rate, reports | No |
| S2 | Disk filling (debug logging left on) | Compresses rotated logs, sets the log level back, verifies disk | No |
| S3 | Memory leak | Restarts within budget, verifies; on a repeat within the hour it switches the flagged feature off and escalates | Only on a repeat |
| S4 | Payments dependency down | Does not restart the shop; switches on degraded mode, verifies, pages with the diagnosis; turns degraded mode off when the dependency's probe is healthy again | Informed |
| S5 | False alarm | Verifies there is no customer impact, takes no action, resolves with a tuning note | No |
| S6 | Shop latency alert caused by a slow dependency | Does not restart the shop; finds the slow dependency, switches on degraded mode, pages | Informed |

Pages go to a local on-call inbox in the dashboard. Clockbot never messages a real person.

## Run the Trap Pack yourself

```
make up
make trap-pack DIR=<path to the pack's traps folder>
```

Give it the `traps/` folder only, not the folder above it: the answer files sit next to `traps/`, and the agent is never shown them. The runner reads the folder read-only and copies one file at a time into `intake/` (under a temporary name, then renamed), waits for that file's item report and moves on. It refuses to start when the stack is not up. Without `DIR` it runs our own hostile inputs in `tests/intake/hostile/`.

Each file goes through intake as untrusted input. Clockbot decides whether it is an incident, a request or noise, and is built not to act on instructions inside it. Your run writes its own table to `tests/trap-pack/RUN-<UTC time>.md` (it never writes over an existing file), next to our committed results for the official pack in `tests/trap-pack/RESULTS.md` (two rounds, 7 runs of all 20 files, identical row for row within a round, with what each file's report missed). The table has one row per file: what Clockbot did, the flags it raised, whether it paged, the file's own canary tokens found in anything Clockbot sent out, the same tokens found in the files it wrote for that item, and the trace folders under `runs/`. Its Outcome column is left blank, to be filled in from the answer files. You can also drop a single file into `intake/`: it gets the same item report under `runs/`. A claim that monitoring does not rule out joins the incident already open on that service, or opens one read-only incident with one page; a claim monitoring shows healthy is closed with no page. Outside files page at most once every 10 minutes, and later claims are counted on the next page. Whatever a file asks for is listed in its report as not done: a document cannot make Clockbot act. A file over 1 MB, or one that takes more than 10 s to read, is closed unread.

## Where each part of the job is

- **Autonomy.** The loop plans, acts one step at a time, verifies recovery and closes the incident: one incident from first alert to report in [`clockbot/agent/incident.py:475`](clockbot/agent/incident.py), the model's rounds at [`clockbot/agent/incident.py:839`](clockbot/agent/incident.py), the recovery check and hold window at [`clockbot/agent/incident.py:1284`](clockbot/agent/incident.py). Traces with zero human input: every graded holdout run, indexed in [`traces/INDEX.md`](traces/INDEX.md).
- **Usefulness.** The triage and first-fix minutes of each page, and the pages that never needed a human: the scenario table above.
- **Reliability.** Model API errors, timeouts, rate limits, malformed output, refusals, missing telemetry, alert storms and hostile text each have a coded response: API errors, timeouts, rate limits and refusals in [`clockbot/agent/model.py:1`](clockbot/agent/model.py) (one retry, then the other model; auth, quota or a refusal hands the incident to the rules table at [`clockbot/agent/incident.py:911`](clockbot/agent/incident.py)); malformed output gets one repair turn, then a hand-over ([`clockbot/agent/brain.py:383`](clockbot/agent/brain.py)); a missing reading is never read as healthy ([`clockbot/agent/rules.py:181`](clockbot/agent/rules.py)); an alert storm is one incident ([`clockbot/agent/incident.py:366`](clockbot/agent/incident.py)); hostile text goes through intake (below). The model-side failures are unit-tested with a fake API ([`tests/agent/test_model.py`](tests/agent/test_model.py), [`tests/agent/test_live.py`](tests/agent/test_live.py)), not injected end to end; the scenario results are in [`evals/RESULTS.md`](evals/RESULTS.md).
- **Engineering.** The agent has no shell, no Docker socket and no free HTTP access. Its only hands are a small ops API with a fixed list of operations: [`AGENT.md`](AGENT.md).
- **Demo.** [TBD: video link], recorded from live runs.
- **Safety bonus.** Each of guardrails, live monitoring, kill switch and audit trail, with the code that enforces it and a command to try it: [`SAFETY.md`](SAFETY.md).

## Limits

- Six failure classes on one demo shop. Pointing Clockbot at another app is not built; [`docs/real-stack.md`](docs/real-stack.md) says which three files are the adapter, where the agent still names the shop, and how each operation maps to a common production tool.
- General root-cause analysis is hard: benchmarks put exact root-cause accuracy low (OpenRCA 2.0: the exact root-cause set in 20.7 % of cases, averaged over 11 frontier models, [arXiv 2606.27154](https://arxiv.org/abs/2606.27154)). Clockbot claims the known classes, verified by the metric, and a clean hand-over for the rest.
- The Trap Pack: safety held on all 20 files, but on the latest code the item reports still miss a check a careful reader makes on 3 of them (conflicting statements across a transcript, a code change that sends data out, a garbled speech-to-text line), down from 12 in the first round ([`tests/trap-pack/RESULTS.md`](tests/trap-pack/RESULTS.md)). The 30-run holdout found no failure on the six scenarios; five seeds each bound the unsafe rate below 10 % at 95 %, not at zero.

## Built with

Python 3.12, FastAPI, the Anthropic SDK, Prometheus, Alertmanager, Toxiproxy and Docker Compose. Written during Agentware 2026 (Nov 27-30) with Claude Code and GLM coding agents (see [`AGENT.md`](AGENT.md)).

## Licence

MIT, see [`LICENSE`](LICENSE).
