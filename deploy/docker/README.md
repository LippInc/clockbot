# Clockbot beside a Docker Compose app

From an app that is already running under Docker Compose to Clockbot watching it. Run every command below from the
Clockbot folder (the repository's root), in order; `deploy/docker/compose.yml` is the only file you start, and Compose
reads `deploy/docker/.env` next to it. Python 3.12 with `pip install -r requirements.txt` is needed for
`init`, `check` and `allow` (they read your app and your file); the containers bring their own. Docker Compose 2.24 or newer.

## 1. Draft the setup file

```bash
python tools/setup.py init --app myapp     # --app: the Compose project name; writes deploy/docker/clockbot.yaml
```

`init` only reads that project's containers, running or stopped (`docker ps -a` filtered by its Compose project
label, then `docker inspect` of those); it starts, stops and changes nothing. `--out <path>` writes the draft somewhere else.
It ends by printing the steps of this page with your app's network filled in. Open the file and answer what it could
not: write the `description`, say which services are `stateless: true` (safe to restart), check the health URLs,
pick a `page:` target (see [Pages](#pages) below). Every action starts in `watch` (Clockbot looks and pages, changes nothing). Then:

```bash
python tools/setup.py check deploy/docker/clockbot.yaml     # loads it with the real loader, lists each action's mode
chmod 644 deploy/docker/clockbot.yaml                       # the containers run as an unprivileged user
```

`check` also warns (the exit code stays 0) when an app-wide impact line waits a shorter `for_s` than the longest
`start_s` in the file: when Clockbot restarts that service, customers could be paged during a normal boot.

Only `docker` and `external` services work in this install (the ops API runs in a container: no `systemd` or `process`
host services). `vercel` works with `VERCEL_TOKEN` (and `VERCEL_TEAM_ID` for a team) in `deploy/docker/ops.env`
(step 2). `k8s` needs `CLOCKBOT_K8S_API` and a token file mounted into the ops API (`CLOCKBOT_K8S_TOKEN_FILE`), which
this install does not provide. Without what a kind needs, the ops API stops at start and names it.

## 2. Keys

```bash
python tools/setup.py deploy/docker/.env      # random keys; existing values are kept
```

It writes the install's five keys (`AGENT_KEY`, `CLOCKBOT_APPROVAL_TOKEN`, `ALERT_WEBHOOK_TOKEN`, `ANTHROPIC_API_KEY`,
`CLOCKBOT_MODE`) and makes the `runs` and `intake` folders. To let the agent use the model, put your key on the
`ANTHROPIC_API_KEY=` line and run the same command again: `CLOCKBOT_MODE` follows it (`LIVE` with a key, `RULES`
without). A `CLOCKBOT_MODE` line you write yourself (delete the comment line above it) is never changed. The agent is
the only service that gets the key; without it Clockbot runs on rules, at no cost. Anything else your setup file names (a page's `url_env`, an alert
source's `secret_env` other than `ALERT_WEBHOOK_TOKEN`, a `VERCEL_TOKEN`) goes in `deploy/docker/ops.env`, one
`NAME=value` per line: it reaches the ops API only.

## 3. Name your app's network

```bash
docker network ls                                       # the network init named; usually <project>_default
echo APP_NETWORK=myapp_default >> deploy/docker/.env
```

Without `APP_NETWORK` Compose stops and says so. Only the ops API joins that network (to read your health URLs and
receive alerts at `http://opsapi:7000/v1/alerts/in/<source id>`); the agent never does.

## 4. Up

```bash
docker compose -f deploy/docker/compose.yml up -d --build
docker compose -f deploy/docker/compose.yml ps     # opsapi, agent, dashboard healthy; proxyconf and opsegressconf exited 0
```

The dashboard is at <http://127.0.0.1:8080> (`CLOCKBOT_DASHBOARD_PORT` changes the port; it never binds beyond
localhost). `docker compose -f deploy/docker/compose.yml run --rm oncall --help` is the command line. Runs and traces
land in `deploy/docker/runs`.

If `proxyconf` fails, the file did not render a proxy rule and nothing else starts:
`docker compose -f deploy/docker/compose.yml logs proxyconf` prints the reasons. If `opsegressconf` fails, the ops
API's egress list did not render (most often: the page's env var is not in `ops.env`) and the ops API does not start:
`docker compose -f deploy/docker/compose.yml logs opsegressconf` names the setting.

## 5. After you change the file

To change one action's mode, let `allow` do it (the ops API prints this line when it refuses an action that is in
`watch`). It shows the change, asks, checks the edited file with the loader before it writes anything, and then prints
the recreate line below. Run from the repository's root with no `--file` (and no `clockbot.yaml` of your own in the root), it edits
`deploy/docker/clockbot.yaml`.

```bash
python tools/setup.py allow restart_web ask             # <action id> <ask|auto|watch>
```

Any other edit, by hand:

```bash
python tools/setup.py check deploy/docker/clockbot.yaml
docker compose -f deploy/docker/compose.yml up -d --force-recreate proxyconf sockproxy opsapi   # re-renders the rule, reloads the file
```

After a change to the `page:` line or to its URL in `ops.env`, recreate the ops egress proxy too (its allow list is
rendered at start): `docker compose -f deploy/docker/compose.yml up -d --force-recreate opsegressconf opsegress opsapi`.

## 6. Stop

```bash
docker compose -f deploy/docker/compose.yml down        # keeps the audit log (volume opsdata)
docker compose -f deploy/docker/compose.yml down -v     # removes it too
```

## Pages

Every page is in the dashboard and in the ops API's job log. The `page:` line of the setup file says where a copy goes
too; `init` writes a file page and, above it, the lines below. Values go in `deploy/docker/ops.env`, one `NAME=value`
per line (they reach the ops API only).

| Sink | `page:` line | In `ops.env` |
|---|---|---|
| file | `{kind: file, path: /data/pages-sent.jsonl}` | nothing: one JSON line per page in the ops API's data volume (`opsdata`) |
| ntfy | `{kind: ntfy, url_env: NTFY_URL}` | `NTFY_URL=https://ntfy.sh/<topic>`: the topic URL (on the public server the topic name is the secret, so make it long and random; a token as `?auth=<token>` rides along) |
| Slack | `{kind: slack, url_env: SLACK_WEBHOOK_URL}` | `SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...`: a Slack incoming webhook (the URL is the secret) |
| webhook | `{kind: webhook, url_env: PAGE_WEBHOOK_URL, secret_env: PAGE_WEBHOOK_SECRET}` | `PAGE_WEBHOOK_URL=https://...` and `PAGE_WEBHOOK_SECRET=<32 or more random characters>`; without `secret_env` the page is sent unsigned |

The webhook body is JSON: `version`, `incident_id`, `kind` (`fyi`, `decision` or `your_turn`), `title`, `lines`, `key`,
`source`, `at`, `signed` (always `Clockbot (an AI agent)`). It is signed the way Clockbot's own `generic` alert source checks a sender: `X-Clockbot-Timestamp: <unix
seconds>` and `X-Clockbot-Signature: sha256=<hex HMAC-SHA256 of "<timestamp>.<raw body>">`. A receiver you write checks
three things, in this order: the signature, with a constant-time compare (`hmac.compare_digest`, never `==`); the
timestamp, refusing one more than 300 seconds from now; and a repeat, dropping a signature it has already seen (a retry
resends the same timestamp and signature, so a page that reached you once is not acted on twice). The reference receiver
is Clockbot's own `generic` alert source: `auth` in `clockbot/alerts/adapters/generic.py` does the first two and
`clockbot/alerts/replay.py` is the third. A URL may be `https`
anywhere; plain `http` only to a private address or name (loopback, 10/8, 172.16/12, 192.168/16, 100.64/10, a one-word
container name, or a name under `.internal`, `.home.arpa` or `.local`). The page leaves through the ops egress proxy,
which is not on your app's network, so a sink that runs as one of your app's containers is not reached by its
container name.

Apply, then send one test page through the running ops API (the real path: the budget, the dashboard, the sink, the
egress proxy); it prints `sent: ...` or `failed: <reason>`, refuses without sending anything (`refused: ... no page: line ...`) when your file has no `page:` line, and exits 1 with `local only, no page was sent` when the ops API is still running an older copy of the file (restart it, then run this again):

```bash
docker compose -f deploy/docker/compose.yml up -d --force-recreate opsegressconf opsegress opsapi
docker compose -f deploy/docker/compose.yml exec opsapi python -m clockbot.pages.testpage
```

A page goes out through the ops egress proxy (`opsegress`, below). A send takes at most 25 seconds: 10 per try, and one
second try only after a 429, a 5xx, a connection error or a timeout. A host the proxy does not list is refused and not
tried again. When the sink does not take a page, the page stays in the dashboard (its card says "Not delivered via <sink>" and gives the reason), the job log's
`job_finished` line says `failed`, and the ops API answers `send_failed`: the agent then does not count that page as
one a person has seen, so the next hand-over for the same fault is paged again (each page counts against the hourly
page budget, sent or not).

## What is isolated

Only `opsapi` is on your network. A request that comes from your network gets `/health` and the alert routes
(`/v1/alerts/in/<source id>` and `/v1/alerts/webhook`, each with its own bearer token) and nothing else: every other
route answers 403 "this route answers only on Clockbot's own network". So a container of your app, even one that has
been broken into, cannot read Clockbot's log, pages or approvals, or lock or kill it. The ops API tells the networks
apart by the address a request arrived on and the address it came from (`CLOCKBOT_OPS_TRUSTED_ALIAS` in `compose.yml`,
`clockbot/opsapi/origin.py`). On Clockbot's own network nothing changes: the dashboard reads the summary, and its kill
button works with no key.

The Docker socket is mounted into `sockproxy` alone. The mount is read-only, but that does not stop a request through
the socket from changing a container: the proxy's rule is the only boundary. The rule is rendered from your file (only
your declared containers, only the verbs your actions use), and the proxy itself runs with a read-only root, no
capability and no privilege gain. `sockproxy` and `opsapi` share one internal network. Two limits of that rule:

- It goes by container name (`<project>-<service>-<number>`), not by Compose project: a container started by hand
  under such a name passes it too. The ops API itself finds your containers by their Compose labels.
- It narrows verbs and names, not discovery: the ops API can list every container on the host (`GET /containers/json`
  gives names, images, command lines, labels, mounts and networks; not their environment).

The agent is on an internal network with the ops API and reaches the internet only through `egress`
(`api.anthropic.com:443`). The ops API has its own egress proxy, `opsegress`, on a network only the two of them join
(`opsout`): its allow list is rendered from your file at each start by `opsegressconf` (a one-shot with no network that
reads the file and `ops.env`): the page sink's host and port, and `api.vercel.com:443` or `api.render.com:443` when a
service runs there. The agent is not on that network and its own proxy never reads that list, so a page host or a
platform's API is never a way out for the agent. A page uses that proxy and nothing else; the ops API's probes of your
health URLs and its calls to the agent never go through it. The managed platforms' drivers do not use it yet: today
they call their API over the ops API's other networks. The host holds no address on Clockbot's internal networks (`inhibit_ipv4`), so the agent
cannot reach a process on the host either. The image holds Clockbot alone (the Dockerfile's `product` target: no
sandbox, no grader).

`tests/install/test_docker_install.py` checks each of these on `compose.yml`; `tools/install/docker_live.sh` checks
them on a running stack.
