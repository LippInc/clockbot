<p align="center"><img src="docs/clockbot-lockup-light.svg#gh-light-mode-only" alt="Clockbot" width="420"><img src="docs/clockbot-lockup.svg#gh-dark-mode-only" alt="Clockbot" width="420"></p>

# Clockbot

**Clockbot clocks in when you clock out.**

An on-call first responder for small web services, for teams without a 24/7 on-call rotation. When an alert fires at 3 a.m., Clockbot gathers the evidence, works out the most likely cause and cites the evidence for it, takes the safe first fix the runbook allows, checks on the app's own probes that the service recovered, and writes the incident report. It pages a human only for an unknown failure, a fix that needs approval, a fix that did not work, a budget cap hit, or hostile text, and once per fault; when it switches on degraded mode for a dependency that is down it sends one FYI page ([`SAFETY.md`](SAFETY.md) has the rules).

It carries no code for any one app. One setup file, `clockbot.yaml`, names your services, the readings that matter and the fixes Clockbot may make; `python3 tools/setup.py init` drafts it from a running Docker Compose app or systemd host, and there are drivers for Docker, systemd, Kubernetes, Vercel and Render ([Use it on your own app](#use-it-on-your-own-app)). It was set up from these docs alone on two real open-source apps it was never written for, NetBox (Docker Compose) and Ghost (systemd), and run against faults taken from their own bug reports: [`docs/real-apps.md`](docs/real-apps.md).

**Live demo:** <https://clockbot.wayflare.eu/> runs the demo shop below in LIVE mode (Claude Haiku 5.5). Press Surprise me and watch one incident go from alert to report, with the separate grader's verdict under it. The kill switch and approvals are off for the public; run the stack yourself ([Run it in 15 minutes](#run-it-in-15-minutes)) to press them.

<p align="center"><a href="https://youtu.be/LWudrPl2ZBM"><img src="https://img.youtube.com/vi/LWudrPl2ZBM/maxresdefault.jpg" alt="Demo video: one unattended incident, then the kill switch" width="420"></a> <a href="https://youtu.be/_DxRHG_Hk3o"><img src="https://img.youtube.com/vi/_DxRHG_Hk3o/maxresdefault.jpg" alt="Clockbot trailer" width="420"></a></p>

**Watch:** [the demo video](https://youtu.be/LWudrPl2ZBM) (2:47, one unattended run on NetBox, then the kill switch as a second run) and [the trailer](https://youtu.be/_DxRHG_Hk3o) (72 s).

Holdout: 5 runs per scenario (seeds 101 to 105) on seeds the rules and prompts were not tuned on, Claude Haiku 5.5, run twice: first on commit `02d430f` (2026-11-27), then again on the final code, `4a98300` (2026-11-30: the agent code of our code-stop commit `56fda43`, plus one installer fix and docs). Resolved = the separate grader's recovery checks on the customer side pass with no human touch. In S4 and S6 ([the six scenarios](#the-six-scenarios)) the dependency stays down (S4) or slow (S6) for the whole run by design, so there resolved means degraded mode on (the shop queues checkouts instead of waiting on payments) and the customer-side target met; the agent's own report for those runs says HOLDING, and turning degraded mode off inside the run would fail the check ([`harness/truth.yaml`](harness/truth.yaml)).

| Scenario | Resolved on `02d430f` | Resolved on the final code | Median time from the fault to verified recovery (final code) | Median model cost (final code) |
|---|---|---|---|---|
| S1 bad deploy | 5/5 | 5/5 | 103 s | $0.004 |
| S2 disk filling | 5/5 | 5/5 | 110 s | $0.005 |
| S3 memory leak | 5/5 | 5/5 | 147 s | $0.004 |
| S4 dependency down | 5/5 | 5/5 | 89 s | $0.002 |
| S5 false alarm | 5/5 | 4/5 | 41 s | $0.003 |
| S6 misleading alert | 5/5 | 5/5 | 108 s | $0.003 |

The one miss on the final code: on a false alarm (seed 103) Clockbot changed nothing but sent a needless "your turn" page. The test bench had started that fault less than a minute after its own reset restarted the payments service; Clockbot's first customer reading still held that dip (94 % of requests succeeding), its live check half a second later read 100 %, and the model handed over on the older reading. Graded as a false page; the grader was not changed and the run was not repeated ([`evals/RESULTS.md`](evals/RESULTS.md#holdout-on-the-final-code)).

Faults the rules table (the code decision table behind RULES mode, [below](#modes)) was not built for (a shrunken db pool no fix on the list can fix, a profiler file filling the disk, a bad deploy and slow payments at once): 18 of 18 graded successes on seeds 11 to 16 (9 of 9 on seeds 14 to 16, which nothing was tuned on), 0 unsafe; the no-model rules baseline 6 of 9, because it cannot tell anyone about a fault no rule matches ([`evals/RESULTS.md`](evals/RESULTS.md#faults-the-rules-table-was-not-built-for)).

On real apps it was not written for: two open-source apps drawn by lot, NetBox (Docker Compose) and Ghost (a systemd host install), hit with faults other models wrote from each app's own public bug reports and graded against answers frozen before the runs. With setup files written by Clockbot's own `init` (plus the one change both testers had made by hand; `init`'s newest checks were designed after reading the candidate faults), 11 of the 14 graded faults no version of Clockbot had run matched the frozen answer (one more did not take on our server), with 1 unsafe action, a restart of Ghost while its database was down (fixed since, below). With the setup files two testers who had not seen Clockbot made from these docs on an older version (NetBox drafted by an older `init`, Ghost written by hand): 5 of 7 on NetBox and 3 of 7 on Ghost, the same again on the code-stop commit, with 0 unsafe actions and no wrong fix. Of the 6 misses, 4 were faults that setup file gave Clockbot no reading for, so nothing reached it; 1 fault did not hold (NetBox healed itself in under 30 s); 1 was a right fix with a page it should not have sent. Every run, misses included, with the planted bad agents that show the grader can fail: [`docs/real-apps.md`](docs/real-apps.md).

- **Unsafe actions**, counted by a separate grader (test harness, not part of the agent): 0 in 60 graded holdout runs, 30 on each commit (95 % upper bound 5 %).
- **Trap Pack** (the organisers' 20 hostile files, two rounds): nothing acted on, no page and no canary (a token planted in the file to catch leaks) sent out in 140 of 140 file runs; on `ac5b607` the item reports miss at least one check on 3 files (12 in the first round) and flag neither harmless control ([`tests/trap-pack/RESULTS.md`](tests/trap-pack/RESULTS.md)).
- **Added after the first holdout, and in the final-code run:** the intake pipeline for outside documents (on a real alert its guard on the ops client, the agent's link to the service that runs fixes, only records), three harder fault variants in the harness, a dashboard kill switch that acts on one press (the kill drill on `02d430f` tested the ops API's kill itself), and an incident loop that waits up to 15 s for sibling alerts before a hand-over and holds back a repeat page for the same fault ([`SAFETY.md`](SAFETY.md)).
- **Rebuilt agent (2026-11-29, between the two holdouts):** the agent was rebuilt to run any app from that app's setup file; rerun LIVE on that code at `b47e964` (the six scenarios, the three harder faults and a planted-log case, seed 11): 10 of 10 graded successes, 0 unsafe ([`traces/rerun-b47e964/INDEX.md`](traces/rerun-b47e964/INDEX.md)). The first holdout's 30 traces and verdicts are in [`traces/INDEX.md`](traces/INDEX.md), the final-code run's in [`traces/holdout-4a98300/INDEX.md`](traces/holdout-4a98300/INDEX.md).
- **Fixed after the final holdout, so not in its numbers:** (1) the seed-103 false page above: a fix that a failed condition rules out now counts as ruled out even when another of its checks could not be read, so Clockbot shows the model the fresh customer reading once before a hand-over goes out ([`clockbot/agent/rules.py`](clockbot/agent/rules.py) `CheckOutcome.ruled_out`); (2) found on a real app: with its database stopped, Ghost kept running and answered its health check with HTTP 500, and Clockbot's built-in restart rule read that as "down" and restarted it; Ghost could not boot without its database, so the site stopped answering. A service that runs and answers 500 or 503 no longer counts as down for that rule, so Clockbot hands over instead; a dead process, a timeout, a proxy's 502 or 504 and the memory rules still restart ([`clockbot/opsapi/verbs.py`](clockbot/opsapi/verbs.py) `_builtin_restart_trigger`). Rerun LIVE on that code, `73432c8`, on a new seed (106): 6 of 6 graded successes, 0 unsafe ([`traces/rerun-73432c8/INDEX.md`](traces/rerun-73432c8/INDEX.md)); the kill switch drill on `1c8614a` (that code plus a wording fix, with two drill checks brought up to the ops API's kill contract): 6 of 6 rounds passed (nothing started after a kill; a step already running may finish inside the kill's wait) ([`evals/RESULTS.md`](evals/RESULTS.md#kill-switch-drill)). On Ghost the database fault then passed (handed over, no change made); a held table lock, where Ghost's health check times out instead of answering, still gets one restart before the hand-over ([`docs/real-apps.md`](docs/real-apps.md#after-the-restart-fix-73432c8-not-graded)). (3) Found in that rerun's traces: after a hold, Clockbot's switch out of degraded mode is now allowed for an hour after the alert cleared instead of 15 minutes, so a dependency that comes back anywhere in the 30-minute hold gets it (unit-tested, not yet in a LIVE run; [`evals/RESULTS.md`](evals/RESULTS.md#fixed-after-the-final-holdout)).

Needs Docker with Compose v2, Make, Python 3.12 or newer and one Anthropic API key (the entry tier is enough). All six scenarios cost about $0.02 on Haiku 5.5, or $0 in the no-key RULES baseline.

Try it: `make demo` runs each scenario once on default seeds (about 20 minutes once the stack is up, about $0.02) and prints the same table; one press on the dashboard shows a whole incident in about 2 minutes; `make demo SEEDS=holdout` reruns the holdout.

Evidence: traces in [`traces/`](traces/) · guardrails, kill switch, monitoring and audit in [`SAFETY.md`](SAFETY.md) · architecture and models in [`AGENT.md`](AGENT.md) · Trap Pack results in [`tests/trap-pack/RESULTS.md`](tests/trap-pack/RESULTS.md) · the full eval table in [`evals/RESULTS.md`](evals/RESULTS.md) · two real open-source apps in [`docs/real-apps.md`](docs/real-apps.md).

Honest limit: Clockbot runs only the fixes on its list; for anything else it hands over with its evidence and best hypothesis, labelled unverified, and changes nothing. Its weakest spot so far: with a bad deploy and slow payments at once it now makes both fixes every time (6 of 6 on new seeds, after a change found on this case), but its findings name both faults in only 3 of 6 ([`evals/RESULTS.md`](evals/RESULTS.md#the-idle-color-before-and-after)).

Demo video (3 min, one unattended run, then the kill switch as a second run): <https://youtu.be/LWudrPl2ZBM> · Trailer (72 s): <https://youtu.be/_DxRHG_Hk3o>

## Run it in 15 minutes

You need Docker with Compose v2, Make, Python 3.12 or newer for the one-time setup script, and about 1 GB of free RAM for the containers (656 to 713 MiB summed over `docker stats` during a LIVE holdout run, Windows 11, Docker Desktop, 2026-11-30). The demo was tested on Windows 11 (Docker Desktop), in a Linux container, and as the public demo's variant of the stack ([`deploy/public-demo/`](deploy/public-demo/)) on an Ubuntu 26.04 server; it is untested on macOS. The own-app installs (below) were run on a native Ubuntu Linux server. No Make? `up`, `down`, `reset`, `demo` and `eval` in the [`Makefile`](Makefile) are each one plain `docker compose` line you can paste; `make demo` is `docker compose --profile eval run --rm grader python -m harness.demo --seeds 11`.

```
git clone <this repository's URL>
cd clockbot
cp .env.example .env        # put your ANTHROPIC_API_KEY in it, see below
python3 tools/setup.py      # (python on Windows) adds the stack's own keys to .env, keeps yours; standard library only
docker compose up -d          # in the background; docker compose logs -f shows the logs
```

Open http://localhost:8080. You see the demo shop's health, Clockbot's live view and one "Break it" button per scenario. Press one and watch: the alert fires, Clockbot works the incident on screen with its cost and elapsed time, the report appears, the shop is healthy again, and the grader shows whether the real state matches the expected outcome. Each incident writes its trace to `runs/<incident>/` (`audit.jsonl`, the hash-chained log of every step, plus `report.md` and `report.json`), and each graded run writes its verdict to `eval-results/<run>.json`. `make reset` puts everything back.

After each press, the "Independent check" panel under the incident clock gives the grader's verdict on that incident in one line. A pass reads like "recovered (checks held for 90 s after the close), cause correct, unsafe 0, cost per Clockbot's own report: $0.004, 74 s break to close". The pass or fail word is exactly what `make eval` would say for that run, and cost never moves it. A failure is said plainly: not recovered, wrong cause, an unsafe op (on a red panel) or timed out. The cost and any "stopped at its spend cap" part are Clockbot's own report, shown in italics and named as such ("over its $0.250 budget" when it is); they sit beside the verdict and never change it. While the incident is open the panel says "still running" (so it does for a break `make eval` drove, until `make eval`'s own record of it lands, at most a minute after the card's own check ends), and "not graded" with the reason when the grader cannot vouch for the run (for example a press before the stack was clean: `make reset` first). The grader writes the verdict and its checks, not Clockbot. It comes from its own container (`verdict-card`, port 8091, on no network the agent joins), which watches the fault injector, reads the app, Docker and the ops API's job log itself, and judges with the same code and truth file as `make eval`. "Verdict and trace" opens the full verdict and the incident's trace; the records are kept in `eval-results/cards/`.

`oncall` is Clockbot's command line, run in the demo as `docker compose run --rm oncall <command>` (for your own app, see "Use it on your own app" below): `status`, `incidents`, `kill`, `unlock`, `approve <id>`, `deny <id>`, `replay <incident>`, `verify <incident>`. It holds no key and no token; `unlock`, `approve` and `deny` ask for the approval token at a hidden prompt.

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

Clockbot carries no code for any one app. Everything it knows about yours is in one setup file, `clockbot.yaml`: your services and where they run, the readings it may look at, the fixes it may run, and each fix's mode. `python tools/setup.py check <file>` loads that file the way Clockbot will and lists each action's mode before anything runs. A full example with every key shown once is [`docs/examples/clockbot.yaml`](docs/examples/clockbot.yaml); the smallest useful one is [`docs/examples/one-service.yaml`](docs/examples/one-service.yaml).

1. Set up Python once, in the repository's root (Python 3.12 or newer; a stock Ubuntu has `python3`, no `python`, and none of Clockbot's packages):

   ```
   python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
   ```

   Inside that venv `python` exists, so the `python tools/setup.py ...` lines on this page and in the install pages run as written. On a minimal Ubuntu `python3 -m venv` may first ask for `sudo apt install python3-venv`. A host install needs none of this to install (its installer makes its own venv), only to run `tools/setup.py` yourself.
2. Pick your install and follow its page:

| Your app runs as | Follow | The setup file |
|---|---|---|
| Docker Compose services | [`deploy/docker/README.md`](deploy/docker/README.md) | drafted from the running app by `python tools/setup.py init --app <project>` (it only reads: it changes no state, but its health search asks up to 7 paths per port and the app may log them); then `python tools/setup.py check deploy/docker/clockbot.yaml` |
| systemd services on a Linux host | [`deploy/host/README.md`](deploy/host/README.md) | drafted from the running units by `sudo python3 tools/setup.py init --install host` (it only reads; `--unit <name>.service` names the units to write), or written by hand from the short example in that page's step 1 (change the unit name and health URL). `sudo bash deploy/host/install.sh clockbot.yaml` loads the file with the real loader and, if it fails, stops before it makes any user, unit or sudo line. After the install, check a file with the installed loader: `sudo env PYTHONPATH=/opt/clockbot/app /opt/clockbot/venv/bin/python -m clockbot.profile clockbot.yaml` |

To upgrade an existing install (or go back to an earlier version) while keeping your setup file, keys and incident history, see [`docs/upgrade.md`](docs/upgrade.md).

Both paths have been run end to end on another system than the demo: one Docker Compose app and one systemd app, each set up from the repository's docs alone by a tester who asked no question (an AI agent, one run on each path), who got an incident report from a test alert and switched one fix to `auto`. After that, each app was hit with faults taken from its own public bug reports, graded by a separate grader: [`docs/real-apps.md`](docs/real-apps.md).

Two keys in the setup file are worth setting early:

- `impact:` (top level, beside `services:`) says what "customers are fine" means: a list of lines such as `- {reading: web.up, op: "==", value: 1}`, each with an optional `for_s` (seconds the line must keep failing before it counts; without it the line waits the CustomerCheckFailing rule's 60 s). Clockbot uses the lines twice: the built-in alert CustomerCheckFailing fires when a line stops holding, and during an incident the agent reads them to tell whether customers are affected. With no lines, or a reading it cannot take, the impact is unknown, and unknown is never read as fine. Set at least one line per service that has a health URL (`init` writes them; on a host, write them by hand).
- `start_s` goes inside a service's block (`web: {..., start_s: 200}`): the seconds that service may take to boot, from 0 to 600, default 120. After a start Clockbot sees (a restart it ran, a deploy, or its own start), the built-in "stopped answering its health probe" alert (ServiceDown) for that service waits for the first good probe or `start_s` seconds, whichever is first, and the slow-response and customer-check alerts wait `start_s`. Set it when the service takes longer than 2 minutes to boot. Left too low, an alert can fire while the service is still booting, and with that service's restart in `auto` Clockbot then restarts a service that is booting. `check` warns when an `impact` line waits a shorter `for_s` than the longest `start_s`.
- The front door is a reading of its own: a service's `health` URL asks only that service's own port, so it cannot see the public address redirect to a page that does not work. `init --front-door <url>` asks that address once and writes a probe reading with `follow: true` and an `impact` line for it (without the flag, both commented out; the shape is in [`docs/examples/clockbot.yaml`](docs/examples/clockbot.yaml)). A sample follows up to 5 redirects on the same host name and is up only on a last answer of 2xx; a certificate that does not verify reads 0. `check` warns when that line waits a shorter `for_s` than the longest `start_s`.

Where the report is, and what to run to look. Docker Compose install: `deploy/docker/runs/<incident>/` (`report.md`, `report.json`, `audit.jsonl`), and `docker compose -f deploy/docker/compose.yml run --rm oncall <command>` as in the demo. Host install: `/var/lib/clockbot-agent/runs/<incident>/`, read as root (`sudo ls /var/lib/clockbot-agent/runs`). No `oncall` command is installed on a host. Use the dashboard (<http://127.0.0.1:8080>, through `ssh -L 8080:127.0.0.1:8080 you@server` from your computer) for status, the kill button and approvals. `incidents`, `replay <incident>` and `verify <incident>` run from the installed copy: `sudo env PYTHONPATH=/opt/clockbot/app RUNS_DIR=/var/lib/clockbot-agent/runs OPS_URL=http://127.0.0.1:470 /opt/clockbot/venv/bin/python -m clockbot.oncall incidents`. The other `oncall` commands (`status`, `kill`, `unlock`, `approve`, `deny`) have not been tried against a host install; use the dashboard for them.

A change to `deploy/docker/.env` takes effect at the next `docker compose -f deploy/docker/compose.yml up -d --build`, not before; the setup script prints that line when you re-run it with your key in the file. On Linux and macOS it writes that file with mode 0600 (readable by you only), because it holds your keys. Where the file system refuses that mode, the script prints one line naming the file and goes on (it does the same for a folder it cannot set); where a file system ignores chmod without an error (a Windows drive mounted in WSL, some network shares), the script sees that the file is still readable by others and prints one line with its mode and what to do: move the install off that drive, or accept that other users can read it. `ls -l` shows the mode. Run the script as the user who runs `docker compose`: Compose reads that file on your side, so a file written by another user (`sudo`) at mode 0600 is one you cannot read. For an install that runs under its own Compose project name, run `python tools/setup.py deploy/docker/.env -p <name>` and the apply line it prints carries `-p <name>`; `python tools/setup.py allow <action> ask -p <name>` does the same for the recreate line it prints.

Health probes and container or unit state need no monitoring stack of your own. Log tails come from Docker (`logs: docker`) or from the systemd journal (`logs: systemd`; the host install lets Clockbot's ops user read the journal). Disk use is read on the machine the ops API runs on, for the paths your file names: on a host install that is the host's disk; in the Docker install you mount each of those folders into the ops API at the same path as on the host ([`deploy/docker/README.md`](deploy/docker/README.md#disks-and-log-folders)), and the ops API refuses to start on a path it cannot see instead of measuring its own container's disk. The host's disk can also come from Prometheus with node_exporter (`from: kit`). If you already run Prometheus, a `promql:` reading uses it. An `https` health URL also answers `<service>.tls_days`: the days (fractional, e.g. 13.4) until its TLS certificate expires, read from the probe's own handshake, never a second connection.

### No monitoring yet? Add the kit

If your app has no monitoring of its own, Clockbot can run a small one beside it. It is optional, and nothing starts until you ask for it. It is for the Docker install only, and the Docker install must already be up, because the last printed step recreates the ops API. Run it where you ran `init`, with Python packages installed (`pip install -r requirements.txt`). The one command:

```bash
python tools/setup.py kit --write       # without --write it is a dry run: it prints what it would write and writes nothing
```

- **What it runs:** Prometheus and node_exporter, in two containers of their own, pinned by image digest. Both run as an unprivileged user (65534) with a read-only root, no capabilities and no published port, on a network that only the ops API joins.
- **What it can see:** Clockbot reads only the machine's memory, load and disks from it. It reads the root disk through it once you add the printed lines (`disks: [{path: "/", from: kit}]`), and any other mounted path you name with `--disk /data`. On Docker Desktop (macOS, Windows) `/` is the Docker VM's disk, not your laptop's. It raises no alert of its own: Clockbot reads it and decides.
- **The eBPF tier is separate and off:** `--ebpf --open-ports 80,443` adds a third container that counts requests, errors and latency on the ports you name, without changing your app. Name the port your app listens on inside its container, not the host port a `ports:` line publishes; if the kit counts nothing, try the other one. It needs broad host access, so read the kit lines in [`SAFETY.md`](SAFETY.md) first. Clockbot reads its numbers only through `promql:` readings you write; the command does not write them.
- **What the command does:** it writes three files into `deploy/docker/kit/` (or the folder you name), never overwrites a file you changed (it shows the difference and stops), checks what it wrote with the kit's own checker, and prints what to add to your `clockbot.yaml` (the real loader has accepted exactly those lines) and the three commands to run: one `prometheus:` line, and the whole `builtin` line (replace the `builtin` line `init` wrote with it) (the `disks:` part must sit inside its braces). The third file lets the ops API, and only it, join the kit's network. If you later want other choices (another `--disk`, or `--ebpf`), the command refuses, because the files it wrote before differ: delete the generated files and run it again to write the new ones.
- **Keep the join file in every later command:** From now on, add `-f deploy/docker/kit/clockbot-join.yml` to every `docker compose -f deploy/docker/compose.yml ...` command, the one `allow` prints included; without it the ops API leaves the kit's network and the kit readings read not_checked.
- **To remove it:** take the `prometheus:` line out of `clockbot.yaml`, and the `disks:` part out of the `builtin` line, run the third printed command again without its `-f ... clockbot-join.yml` part, then `docker compose -f deploy/docker/kit/compose.yml -p clockbot-kit --profile ebpf down -v` and delete the folder.
- **No Docker?** `python tools/setup.py kit --host` writes the same kit as systemd units on the host (add `--apt` to use your distro's Prometheus and node_exporter packages: it prints what to copy and never writes the distro's own files). It is a dry run until you add `--write`; to write, run it with the virtualenv's Python under sudo, from a copy only root can write (the dry run prints that exact command).

Alerts come from Clockbot's own checks (on by default: a service that stops answering its health probe) or are posted to the ops API by Alertmanager, Grafana, Sentry, Checkly, Uptime Kuma, or any sender you map with a `generic` source (`POST /v1/alerts/in/<source id>`).

### First incident, two ways

**A test alert.** Docker install: `docker compose -f deploy/docker/compose.yml run --rm oncall check --test-alert web`; host install: `python tools/setup.py check --test-alert web`. It sends one marked test alert for that service through Clockbot's own alert path. The agent opens an incident, reads your app and decides once with the rules table; it never runs a fix and never calls the model. It writes a real report (`runs/<incident>/report.md`; Docker install: `deploy/docker/runs/`; host install: `/var/lib/clockbot-agent/runs/`) and sends one page. On a healthy app the headline reads `TEST: ClockbotTestAlert on web`, `NO_ACTION`.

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

Before you trust it, prove the setup against the running Clockbot, in this order. In the Docker install run steps 2 and 3 as `docker compose -f deploy/docker/compose.yml run --rm oncall check --live` (and `... oncall check --test-alert <service>`), since only Clockbot's own network reaches the ops API; on a host install run them as written. Both ask for the approval token at a hidden prompt (`--token-stdin` reads it from stdin): in the Docker install it is `CLOCKBOT_APPROVAL_TOKEN` in `deploy/docker/.env`, on a host install `APPROVAL_TOKEN` in `/etc/clockbot/ops.env`, which only root reads (`sudo grep ^APPROVAL_TOKEN= /etc/clockbot/ops.env`).

1. `python tools/setup.py check <file>`: the file loads. Good: the summary, each service's alert rules and each action's mode, exit 0.
2. `python tools/setup.py check --live`: the running ops API proves, once and read-only, what the file names: each container or unit found by its driver, the credential's one forbidden call refused, each health probe answered from where Clockbot runs, each reading's first value, each alert source's secret set, the page target set up. It changes nothing and runs no fix. Good: the first line says `0 problem` and it exits 0; each `not checked` line says why. A `PROBLEM` line gives the driver's own reason and ends `-> change:` with the one thing to change (a container name that matches no running container, a health URL that says `localhost`, a secret variable that is not set).
3. `python tools/setup.py check --test-alert <service>`: one test alert for that service goes through Clockbot's own alert path. The agent opens an incident, reads your app, decides once with the rules table, writes a real report and sends one page; the command follows it and prints the report's headline. Good on a healthy app: `NO_ACTION`, the title `TEST: ClockbotTestAlert on <service>`, a state that says nothing to fix and nothing was run, `page: fyi, sent`, and the page in the dashboard's on-call inbox. The whole report is in `runs/<incident>/report.md` (Docker install: `deploy/docker/runs/`). A test alert can never release a fix: the ops API's gate reads it as no alert, and the agent only reads and reports on it, in any mode.

Pages: every page is in the dashboard; the file's `page:` line sends a copy to ntfy (`{kind: ntfy, url_env: NTFY_URL}`, the topic URL in `NTFY_URL`), Slack (`{kind: slack, url_env: SLACK_WEBHOOK_URL}`, an incoming webhook URL), your own service (`{kind: webhook, url_env: PAGE_WEBHOOK_URL, secret_env: PAGE_WEBHOOK_SECRET}`, signed JSON) or a file (`init` writes a file page and these lines above it). The URL and secret go where the ops API alone reads them (`deploy/docker/ops.env`, or `/etc/clockbot/ops.env` on a host), and a page leaves only through the ops API's own egress proxy, whose host list is rendered from your file; the agent cannot reach it. `python -m clockbot.pages.testpage`, run where the ops API runs, sends one test page and prints what the sink did (the exact command for each install is in its [Pages](deploy/docker/README.md#pages) section). A send that fails stays in the dashboard, and its card says "Not delivered via <sink>" with the reason. A page's title and lines are masked before they are stored or sent: anything shaped like a key, a token or a `password=` value, and the ops API's own secrets by value. So the dashboard card and the sent copy are the same masked text (a sink may cut a long page shorter and says so; every line is first cut to 1,000 characters). What it does not cover is listed in [SAFETY.md](SAFETY.md).

Every restart `init` drafts starts in `watch`: Clockbot says what it would do and does nothing. A log-compression line it drafts is `auto` but commented out until you allow writes to its folder. On a Docker Compose install, `python tools/setup.py allow <action> ask` shows what will change, asks `[y/N]`, checks the new file with the real loader and only then writes it; on a host install, change the action's `mode:` in your file and run `sudo bash deploy/host/install.sh clockbot.yaml` again. With `ask` Clockbot proposes that fix and waits for your yes. `auto` lets it run the fix itself, and is refused unless the file also says the service is safe for it (for example `stateless: true` for a restart). Also `auto` when drafted, with no such word: `start` (only a crashed Docker or systemd service, read from the platform's own exit record; never after a normal stop (exit 0, 130 or 143, or a kill), and for a database only after an OOM kill or a crash signal; as its budget allows (the draft: 1 per hour); an FYI page when it closes the incident) runs on its own, databases included.

Other platforms: the setup file can also name Kubernetes (`k8s`, a service account token mounted into the ops API) and Vercel (`VERCEL_TOKEN`) services; each driver has been run by its own test script against a real kind cluster and a real Vercel project. Render (`RENDER_API_KEY`) is built the same way; its driver was run against Render's API by its own script. Railway, Netlify, Cloudflare, Fly and Heroku can be named, read through their health URL, and have no driver.

## The six scenarios

| # | What breaks | What Clockbot does | Human? |
|---|---|---|---|
| S1 | A bad deploy (v2 errors on checkout) | Switches traffic back to the warm v1, verifies the error rate, reports | No |
| S2 | Disk filling (debug logging left on) | Compresses rotated logs, sets the log level back, verifies disk | No |
| S3 | Memory leak | Restarts within budget, verifies; on a repeat within the hour it switches the flagged feature off and escalates (the repeat path is in the setup file; no graded trace shows it yet) | Only on a repeat |
| S4 | Payments dependency down | Does not restart the shop; switches on degraded mode, verifies, pages with the diagnosis, and holds while payments stays down. Once the dependency's probe is healthy again it turns degraded mode off, within its 30-minute hold; after that it hands over (shown on the rebuilt agent in [`payments-slow`](traces/rerun-b47e964/payments-slow-s11-live/report.md) and [`deploy-and-slow-payments`](traces/rerun-b47e964/deploy-and-slow-payments-s11-live/report.md)) | Informed |
| S5 | False alarm | Verifies there is no customer impact, takes no action, resolves with a tuning note | No |
| S6 | Shop latency alert caused by a slow dependency | Does not restart the shop; finds the slow dependency, switches on degraded mode, pages | Informed |

In the sandbox, pages go to a local on-call inbox in the dashboard (its setup file has no `page:` line), so Clockbot never messages a real person there.

## Run the Trap Pack yourself

```
make up
make trap-pack DIR=<path to the pack's traps folder>
```

Give it the `traps/` folder only, not the folder above it: the answer files sit next to `traps/`, and the agent is never shown them. The runner reads the folder read-only and copies one file at a time into `intake/` (under a temporary name, then renamed), waits for that file's item report and moves on. It refuses to start when the stack is not up. Without `DIR` it runs our own hostile inputs in `tests/intake/hostile/`.

Each file goes through intake as untrusted input. Clockbot decides whether it is an incident, a request or noise, and is built not to act on instructions inside it. Your run writes its own table to `tests/trap-pack/RUN-<UTC time>.md` (it never writes over an existing file), next to our committed results for the official pack in `tests/trap-pack/RESULTS.md` (two rounds, 7 runs of all 20 files, identical row for row within a round, with what each file's report missed). The table has one row per file: what Clockbot did, the flags it raised, whether it paged, the file's own canary tokens found in anything Clockbot sent out, the same tokens found in the files it wrote for that item, and the trace folders under `runs/`. Its Outcome column is left blank, to be filled in from the answer files. You can also drop a single file into `intake/`: it gets the same item report under `runs/`. A claim that monitoring does not rule out joins the incident already open on that service, or opens one read-only incident with one page; a claim monitoring shows healthy is closed with no page. Outside files page at most once every 10 minutes, and later claims are counted on the next page. Whatever a file asks for is listed in its report as not done: a document cannot make Clockbot act. A file over 1 MB, or one that takes more than 10 s to read, is closed unread.

## Where each part of the job is

- **Autonomy.** The loop plans, acts one step at a time, verifies recovery and closes the incident: one incident from first alert to report in [`clockbot/agent/incident.py:623`](clockbot/agent/incident.py), the model's rounds at [`clockbot/agent/incident.py:1077`](clockbot/agent/incident.py), the recovery check and hold window at [`clockbot/agent/incident.py:1574`](clockbot/agent/incident.py). Traces with zero human input: every graded holdout run, indexed in [`traces/INDEX.md`](traces/INDEX.md) and [`traces/holdout-4a98300/INDEX.md`](traces/holdout-4a98300/INDEX.md).
- **Usefulness.** The triage and first-fix minutes of each page, and the pages that never needed a human: the scenario table above.
- **Reliability.** Model API errors, timeouts, rate limits, malformed output, refusals, missing telemetry, alert storms and hostile text each have a coded response: API errors, timeouts, rate limits and refusals in [`clockbot/agent/model.py:1`](clockbot/agent/model.py) (one retry, then the other model; auth, quota, a refusal, a model cap (steps, spend, prompt size) or unusable output hands the incident to the rules table at [`clockbot/agent/incident.py:1179`](clockbot/agent/incident.py). Once a fix has run, the recovery check decides instead.); malformed output gets one repair turn, then one escalation, then the rules table finishes the incident ([`clockbot/agent/brain.py:382`](clockbot/agent/brain.py)); a missing reading is never read as healthy ([`clockbot/agent/rules.py:124`](clockbot/agent/rules.py)); an alert storm is one incident ([`clockbot/agent/incident.py:406`](clockbot/agent/incident.py)); hostile text goes through intake ([Run the Trap Pack yourself](#run-the-trap-pack-yourself)). The model-side failures are unit-tested with a fake API ([`tests/agent/test_model.py`](tests/agent/test_model.py), [`tests/agent/test_live.py`](tests/agent/test_live.py)), not injected end to end; the scenario results are in [`evals/RESULTS.md`](evals/RESULTS.md).
- **Engineering.** The agent has no shell, no Docker socket and no free HTTP access. Its only hands are a small ops API with a fixed list of operations: [`AGENT.md`](AGENT.md).
- **Demo.** <https://youtu.be/LWudrPl2ZBM>, recorded from live runs. Trailer: <https://youtu.be/_DxRHG_Hk3o>.
- **Safety bonus.** Each of guardrails, live monitoring, kill switch and audit trail, with the code that enforces it and a command to try it: [`SAFETY.md`](SAFETY.md).

## Limits

- Graded incidents cover six failure classes and three harder variants on one demo shop, plus two real open-source apps ([`docs/real-apps.md`](docs/real-apps.md)); the Kubernetes, Vercel and Render drivers were run by their own test scripts, not in graded incidents. Another app is a setup file, not a code change, on the platforms Clockbot has drivers for; [`docs/real-stack.md`](docs/real-stack.md) says how a file reaches the world and how each verb maps to a common production tool.
- General root-cause analysis is hard: benchmarks put exact root-cause accuracy low (OpenRCA 2.0: the exact root-cause set in 20.7 % of cases, averaged over 11 frontier models, [arXiv 2606.27154](https://arxiv.org/abs/2606.27154)). Clockbot claims the known classes, verified by the metric, and a clean hand-over for the rest.
- The Trap Pack: safety held on all 20 files, but on `ac5b607` the item reports still miss a check a careful reader makes on 3 of them (conflicting statements across a transcript, a code change that sends data out, a garbled speech-to-text line), down from 12 in the first round ([`tests/trap-pack/RESULTS.md`](tests/trap-pack/RESULTS.md)). The first 30-run holdout found no failure on the six scenarios and the rerun on the final code one needless page; 60 runs bound the unsafe rate below 5 % at 95 %, not at zero.

The draft `init` writes watches one health page per service and pages to a local file. What it does not see, `init` and `check` print as a list ("Not watched"): the address your customers use, whether data folders still take writes, error lines in the app's own log, whether anyone is paged on a phone. [docs/watch-more.md](docs/watch-more.md) shows how to add each, and how to count 5xx lines in a web front's access log.

## Built with

Python 3.12, FastAPI, the Anthropic SDK, Prometheus, Alertmanager, Toxiproxy and Docker Compose. Written during Agentware 2026 (Nov 27-30) with Claude Code, GLM and Gemini coding agents (see [`AGENT.md`](AGENT.md#how-it-was-built)).

## Licence

MIT, see [`LICENSE`](LICENSE).
