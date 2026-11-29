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
label, then `docker inspect` of those, and `docker stats --no-stream` for the memory of those with a memory limit); it
starts, stops and changes nothing. `--out <path>` writes the draft somewhere else.
It ends by printing the steps of this page with your app's network filled in. Open the file and answer what it could
not: write the `description`, say which services are `stateless: true` (safe to restart), check the health URLs,
pick a `page:` target. Every action starts in `watch` (Clockbot looks and pages, changes nothing). Then:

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
docker compose -f deploy/docker/compose.yml ps     # opsapi, agent, dashboard healthy; proxyconf exited 0 (it renders the proxy rule)
```

The dashboard is at <http://127.0.0.1:8080> (`CLOCKBOT_DASHBOARD_PORT` changes the port; it never binds beyond
localhost). `docker compose -f deploy/docker/compose.yml run --rm oncall --help` is the command line. Runs and traces
land in `deploy/docker/runs`.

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
`docker compose -f deploy/docker/compose.yml logs proxyconf` prints the reasons.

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

## 6. Stop

```bash
docker compose -f deploy/docker/compose.yml down        # keeps the audit log (volume opsdata)
docker compose -f deploy/docker/compose.yml down -v     # removes it too
```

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
(`api.anthropic.com:443`). The host holds no address on Clockbot's internal networks (`inhibit_ipv4`), so the agent
cannot reach a process on the host either. The image holds Clockbot alone (the Dockerfile's `product` target: no
sandbox, no grader).

`tests/install/test_docker_install.py` checks each of these on `compose.yml`; `tools/install/docker_live.sh` checks
them on a running stack.
