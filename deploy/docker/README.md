# Clockbot beside a Docker Compose app

From an app that is already running under Docker Compose to Clockbot watching it. Run every command below from the
Clockbot folder (the repository's root), in order; `deploy/docker/compose.yml` is the only file you start, and Compose
reads `deploy/docker/.env` next to it. Python 3.12 or newer with Clockbot's packages is needed for
`init`, `check` and `allow` (they read your app and your file); the containers bring their own. Docker Compose 2.24 or newer.
Do this once, first (a stock Ubuntu has `python3` and no `python`, and none of the packages; inside the venv `python` works,
and every `python tools/setup.py ...` line below runs as written):

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
```

A full example setup file, with every key shown once, is [`docs/examples/clockbot.yaml`](../../docs/examples/clockbot.yaml);
the smallest useful one is [`docs/examples/one-service.yaml`](../../docs/examples/one-service.yaml).

## 1. Draft the setup file

```bash
python tools/setup.py init --app myapp     # --app: the Compose project name; writes deploy/docker/clockbot.yaml
```

`init` only reads that project's containers, running or stopped (`docker ps -a` filtered by its Compose project
label, then `docker inspect` of those, and `docker stats --no-stream` for the memory of those with a memory
limit); it starts nothing, stops nothing and changes no state, though its health search asks up to 7 paths per port and the app may log them. `--out <path>` writes the draft somewhere else.
It ends by printing the steps of this page with your app's network filled in. Open the file and answer what it could
not: write the `description`, say which services are `stateless: true` (safe to restart), check the health URLs,
pick a `page:` target (see [Pages](#pages) below). Every restart starts in `watch` (Clockbot looks and pages, changes nothing). Each service's
`start` action is drafted `auto`: it runs only after Docker's own record says the container crashed or was OOM-killed, and a
clean stop pages you. A log compression line is drafted `auto` (it needs no word and keeps the content), but stays
commented out until you allow writes to its folder.

To find a service's health URL, `init` asks each published port (or, for a service that publishes none, its container port at its
address on the app's network, when `init` can reach that network from this host; the file still gets the service name) for the path
its own Docker healthcheck uses, if it has one, and `/health`, `/healthz`, `/livez`, `/readyz`,
`/actuator/health`, `/status` and `/`. The first that answers 2xx is taken; if none does, a path that redirected to the same
host (`/` answering 302 to `/login/`, which answers 200) is followed once and its target is taken. A 401 or 403 is never
taken as health (Clockbot reads it as down), and a redirect to another host is not followed; the notes `init` prints name
each such path. A service whose Docker healthcheck has a `start_period` over 120 s gets a `start_s` of that period (rounded
up to 10 s, 600 at most). `--front-door https://your.site/` asks your public address once, following its redirects, and writes
the `front_door` reading and its impact line (the address is yours to give, with no user name or token in it; without the flag
they are written commented out).

Without `--front-door`, `init` still looks for a candidate front door on a published web-front container (or the service
with a health URL) and tests that it answers 2xx, is not a default web-server page, and matches the app's own page; on a
Docker install the candidate is always a loopback address that the ops API container cannot reach, so `init` leaves the block
commented out with a note telling you to write the public URL there or pass `--front-door`.

Then:

```bash
python tools/setup.py check deploy/docker/clockbot.yaml     # loads it with the real loader, lists each action's mode
chmod 644 deploy/docker/clockbot.yaml                       # the containers run as an unprivileged user
```

Two keys `init` cannot answer for you:

- `impact:` (top level, beside `services:`) is what "customers are fine" means: lines like
  `- {reading: "web.up", op: "==", value: 1}`, each with an optional `for_s`. The built-in alert CustomerCheckFailing fires
  when a line stops holding, and the agent reads the lines to tell whether customers are affected; with none, or a reading
  it cannot take, impact is unknown, never fine. `init` writes one `<service>.up == 1` line for every service with a health URL, except a monitoring tool (Prometheus, Alertmanager, Grafana, Uptime Kuma): customers do not use it, so its line is written commented (delete the `#` if they do), unless the app is nothing but monitoring tools.
- `start_s` goes inside a service's block (`web: {..., start_s: 200}`): the seconds it may take to boot (0 to 600, default
  120). After a start Clockbot sees (its own restart, a deploy, its own start) the health-probe alert for that service waits
  for the first good probe or `start_s`, and slow-response and customer-check alerts wait `start_s`. Set it above the
  longest normal boot when that is over 2 minutes: left too low, an alert can fire while the service is still booting, and
  with its restart in `auto` Clockbot restarts a booting service.

`check` also warns (the exit code stays 0) when an app-wide impact line waits a shorter `for_s` than the longest
`start_s` in the file: when Clockbot restarts that service, customers could be paged during a normal boot.

`web.tls_days` (days left on the health URL's TLS certificate; it needs an `https` health URL) can be used in `when:`
conditions. Clockbot does not show it on the dashboard or page on it yet.

Only `docker` and `external` services work in this install (the ops API runs in a container: no `systemd` or `process`
host services). `vercel` works with `VERCEL_TOKEN` (and `VERCEL_TEAM_ID` for a team), and `render` with `RENDER_API_KEY` (made in the Render dashboard, Account Settings > API Keys), in `deploy/docker/ops.env`
(step 2).
Do not use `/robots.txt` as a `render` service's `health:` path: Render answers `GET /robots.txt` itself while a
free service sleeps without reaching or waking the service.
`k8s` needs `CLOCKBOT_K8S_API` and a token file mounted into the ops API (`CLOCKBOT_K8S_TOKEN_FILE`), which
this install does not provide. Without what a kind needs, the ops API stops at start and names it.

## 2. Keys

```bash
python tools/setup.py deploy/docker/.env      # random keys; existing values are kept
```

It writes the install's five keys (`AGENT_KEY`, `CLOCKBOT_APPROVAL_TOKEN`, `ALERT_WEBHOOK_TOKEN`, `ANTHROPIC_API_KEY`,
`CLOCKBOT_MODE`) and makes the `runs` and `intake` folders. To let the agent use the model, put your key on the
`ANTHROPIC_API_KEY=` line and run the same command again: `CLOCKBOT_MODE` follows it (`LIVE` with a key, `RULES`
without); the script then prints the line that applies it (step 4). On Linux and macOS the script writes `.env` with mode 0600 (readable by you only, because it holds your keys) and tightens an older file the next time it runs. Where the file system refuses that mode, the script prints one line naming the file and goes on (it does the same for a folder it cannot set); where a file system ignores chmod without an error (a Windows drive mounted in WSL, some network shares), the script sees that the file is still readable by others and prints one line with its mode and what to do: move the install off that drive, or accept that other users can read it. `ls -l` shows the mode. Run the script as the user who runs `docker compose`: Compose reads that file on your side, so a file written by another user (`sudo`) at mode 0600 is one you cannot read. A `CLOCKBOT_MODE` line you write yourself (delete the comment line above it) is never changed. The agent is
the only service that gets the key; without it Clockbot runs on rules, at no cost. Anything else your setup file names (a page's `url_env`, an alert
source's `secret_env` other than `ALERT_WEBHOOK_TOKEN`, a `VERCEL_TOKEN`, a `RENDER_API_KEY`) goes in `deploy/docker/ops.env`, one
`NAME=value` per line: it reaches the ops API only. With the key in place and the mode LIVE the command says
`ANTHROPIC_API_KEY is set and CLOCKBOT_MODE is LIVE.` (it never prints the key).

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
land in `deploy/docker/runs`. A change to `deploy/docker/.env` takes effect at the next `docker compose -f deploy/docker/compose.yml up -d --build`, not before (the second run of step 2 prints that line once your key is in the file). A second install on the same host sets its own `CLOCKBOT_IMAGE_TAG` in its `.env` (and runs under its own `-p <name>`), so its `--build` does not re-tag the first install's image; it also sets its own `CLOCKBOT_DASHBOARD_PORT` there (say `8081`), because the first install already holds port 8080. Give the script the same name (`python tools/setup.py deploy/docker/.env -p <name>`) and the apply line it prints carries `-p <name>`; `allow` (step 5) takes the same `-p <name>` for the recreate line it prints.

A container's memory reading (`<service>.memory_ratio`) is its usage over its memory limit. A container with no memory
limit is read over the host's total memory (what Docker puts in the stats `limit` then), and the restart check says "of the
host's memory (the service has no memory limit)": it stays small unless the container is eating the host, so set a
memory limit in your Compose file (for example `mem_limit`) if you want the memory trigger to fire sooner. When Docker's stats cannot be read there is
no number and the report says why. A health-probe "service down" alert needs no memory reading to allow a restart.

Then prove the setup against the running stack (both ask for the approval token, `CLOCKBOT_APPROVAL_TOKEN` in
`deploy/docker/.env`; what a good result looks like is in the main README, "Use it on your own app"):

```bash
docker compose -f deploy/docker/compose.yml run --rm oncall check --live              # every container, URL, reading, key
docker compose -f deploy/docker/compose.yml run --rm oncall check --test-alert web    # one marked test alert, its report
```

#### First incident, two ways

**A test alert.** `docker compose -f deploy/docker/compose.yml run --rm oncall check --test-alert web` sends one marked test alert for that service through Clockbot's own alert path (it asks for the approval token: `CLOCKBOT_APPROVAL_TOKEN` in `deploy/docker/.env`). The agent opens an incident, reads your app and decides once with the rules table; it never runs a fix and never calls the model. It writes a real report (`deploy/docker/runs/<incident>/report.md`) and sends one page. On a healthy app the headline reads `TEST: ClockbotTestAlert on web`, `NO_ACTION`.

**A real alert from a `generic` source.** Add this to your setup file (if it already has an `alerts:` section, add only the `mycheck` source to it; `web` is a service id of your file and the token is the install's own `ALERT_WEBHOOK_TOKEN`), then recreate the ops API (`docker compose -f deploy/docker/compose.yml up -d --force-recreate opsapi`):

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

The ops API is not published on the host, so the command runs on your app's network (it pulls `curlimages/curl` once):

```bash
docker run --rm --network "$(grep '^APP_NETWORK=' deploy/docker/.env | cut -d= -f2)" curlimages/curl:8.10.1 -s -X POST http://opsapi:7000/v1/alerts/in/mycheck -H "Authorization: Bearer $(grep '^ALERT_WEBHOOK_TOKEN=' deploy/docker/.env | cut -d= -f2)" -H 'Content-Type: application/json' -d '{"name": "CheckoutSlow", "status": "down", "service": "web", "id": "check-1"}'
```

It answers `{"received": 1, "changed": 1}`. Send the body again with `"status": "up"` and the alert resolves.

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
python tools/setup.py allow restart_web ask             # <action id> <ask|auto|watch>; `init` names them restart_<service>
```

Any other edit, by hand:

```bash
python tools/setup.py check deploy/docker/clockbot.yaml
docker compose -f deploy/docker/compose.yml up -d --force-recreate proxyconf sockproxy opsapi   # re-renders the rule, reloads the file
```

After a change to the `page:` line or to its URL in `ops.env`, recreate the ops egress proxy too (its allow list is
rendered at start): `docker compose -f deploy/docker/compose.yml up -d --force-recreate opsegressconf opsegress opsapi`.
To upgrade Clockbot to a new version (or go back while keeping your setup file, keys and incident history), see [`docs/upgrade.md`](../../docs/upgrade.md#docker-install).

## 6. Stop

```bash
docker compose -f deploy/docker/compose.yml down        # keeps the audit log (volume opsdata)
docker compose -f deploy/docker/compose.yml down -v     # removes it too
```

## Disks and log folders

The ops API is a container, so it sees only the folders you mount into it. A disk reading
(`disk./var/log/myapp.used_ratio`, or a `disks` entry) or a `compress_logs` folder works on a folder you mount **at the
same path as on the host**. The ops API refuses to start if such a path is not mounted (and `/v1/reload` refuses a file
that adds one), naming the path and the line to add, because without the mount it would measure its own container's
disk. `init` drafts the setup-file lines for each bind mount of your app whose path says `log` (a disk reading and a
`compress_logs` action in `auto`, commented out) and prints the compose line you need; it never writes a compose line.

Add the line under `opsapi:` `volumes:` in `deploy/docker/compose.yml`:

```yaml
      # to read a disk's use: read-only is enough
      - {type: bind, source: /var/log/myapp, target: /var/log/myapp, read_only: true, bind: {create_host_path: false}}
      # to run compress_logs on a folder: the same line without read_only
      - {type: bind, source: /srv/myapp/logs, target: /srv/myapp/logs, bind: {create_host_path: false}}
```

For `compress_logs` the folder must also be writable, and its rotated files readable, by the ops API's user (uid 10001).
Prefer an ACL or a group to opening the folder to everyone, for example:

```bash
setfacl -m u:10001:rwx /srv/myapp/logs            # the folder: list, create and delete
setfacl -d -m u:10001:r /srv/myapp/logs           # files created from now on
setfacl -m u:10001:r /srv/myapp/logs/app.log.*    # the rotated files that are already there
```

Then `docker compose -f deploy/docker/compose.yml up -d --force-recreate opsapi`. `compress_logs` gzips rotated files
(`app.log.1`, never the live one) in that folder only, keeps the content, and works even when the app's container is
stopped. The `compress_logs` line `init` drafts is `mode: auto`, commented out until you allow writes to the folder; delete
its `#` and it runs on its own. A folder on a memory filesystem (tmpfs, including a host tmpfs you bind) is not read as a
disk and the start refuses it. Only mount what you want Clockbot to read or compress: a folder you do not mount is
never touched.

## Pages

Every page is in the dashboard and in the ops API's job log. The `page:` line of the setup file says where a copy goes
too; `init` writes a file page and, above it, the other three as commented `#page:` lines: delete the file page line,
then the first character (the #) of one of them. Values go in `deploy/docker/ops.env`, one `NAME=value`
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

The draft `setup.py init` writes watches one health page per service and pages to a local file; what it does not see, and how to add each: [docs/watch-more.md](../../docs/watch-more.md).
