## Install on a host (systemd)

From an app that runs as plain processes under systemd (no Docker) to Clockbot watching it. Clockbot installs beside the
app, on the same Linux server, as five services of its own. Run every command from the Clockbot folder (the repository's
root), as a user that can `sudo`. Do not clone Clockbot into `/opt/clockbot` or `/etc/clockbot` (install refuses: those two
folders belong to the install, and uninstall empties what install made there); `/srv/clockbot` or your home folder is fine.
The host needs systemd, Python 3.12 or newer (`python3 --version`) and network access for the first install (pip and
apt); `install.sh` adds `python3-venv`, `sudo` and `nftables` with apt when they are missing, and says what to install by
hand on a host without apt.

### 1. Draft the setup file with init

```bash
sudo python3 tools/setup.py init --install host
```

`init` reads the services running on this machine and writes a first `clockbot.yaml` in the current folder (`--out <path>`
puts it elsewhere; a file that is already there is left alone, and the draft goes beside it as `clockbot.yaml.new`). It
needs only `python3` (no packages), so it runs before Clockbot is installed. Why `sudo`: to match each listening port to
the unit that owns it, `init` runs `ss -p`, and `ss` shows another user's sockets only to root. It only reads: it changes
nothing on the machine, and it never prints or writes a unit's description, working folder, user, environment or command
line (of `ExecStart` it keeps only the program's file name). Without `sudo` it still writes a draft, says so, and leaves
the health lines commented.

Which units it writes: a running unit whose unit file is not from an OS package is your app's. A packaged unit is written
only when it is a datastore (PostgreSQL, Redis and the like: watched only, no restart action) or a web front (nginx, Apache,
Caddy, HAProxy, Traefik, Envoy, Varnish) listening on TCP. Clockbot's own `clockbot-*` units, transient units and every
other packaged unit (`ssh`, `cron`, ...) are skipped, and the summary counts them by reason. To write exactly the units you
choose, name them (repeat the flag): `sudo python3 tools/setup.py init --install host --unit myapp-web.service --unit myapp-worker.service`.
A name that is not a loaded unit is refused and nothing is written. If no unit qualifies, `init` writes the skeleton and
says why.

For each unit it writes `platform: {kind: "systemd", unit: "<unit>"}`, `logs: "systemd"`, a restart action in `watch`, a
`start` action in `auto` (only after a crash), and a health URL when the port answered a 2xx on one of the usual paths (`/health`, `/healthz`, `/livez`, `/readyz`,
`/actuator/health`, `/status`, `/`). Everything it cannot read is a commented line for you: the app's description, which
services are `stateless`, a health URL it did not find, the page (to your phone or Slack). The file is yours to edit; it is
written by root, so `sudo chown "$USER" clockbot.yaml` first.

To write the file by hand instead (or to change what init drafted), this is the shape. Save it as `clockbot.yaml` (anywhere
outside `/opt/clockbot` and `/etc/clockbot`) and change the names and the health URL to yours:

```yaml
version: 1
app: {name: myapp, description: "what the app does, for the agent"}
services:
  web:
    platform: {kind: systemd, unit: myapp-web.service}
    health: "http://127.0.0.1:8080/health"
    stateless: true                  # say so only if a restart loses nothing
actions:
  restart_web: {verb: restart, targets: [web], mode: watch, budget: 2/h}
```

A full example, with every key shown once, is [`docs/examples/clockbot.yaml`](../../docs/examples/clockbot.yaml); the smallest
useful one is [`docs/examples/one-service.yaml`](../../docs/examples/one-service.yaml) (its services are Docker ones: for a unit
keep the `platform: {kind: systemd, unit: ...}` line above).

Two keys worth adding to that file:

- `impact:` (top level, beside `services:`) is what "customers are fine" means: lines like
  `- {reading: "web.up", op: "==", value: 1}`, each with an optional `for_s`. The built-in alert CustomerCheckFailing fires
  when a line stops holding, and the agent reads the lines to tell whether customers are affected; with none, or a reading
  it cannot take, impact is unknown, never fine. Write one line per service that has a health URL.
- `start_s` goes inside a service's block (`web:` above gets `start_s: 200`): the seconds it may take to boot (0 to 600,
  default 120). After a start Clockbot sees (its own restart, a deploy, its own start) the health-probe alert for that
  service waits for the first good probe or `start_s`, and slow-response and customer-check alerts wait `start_s`. Set it
  above the longest normal boot when that is over 2 minutes: left too low, an alert can fire while the service is still
  booting, and with its restart in `auto` Clockbot restarts a booting service.

Every restart starts in `watch` (Clockbot looks and pages, changes nothing). Each unit's `start` action is drafted `auto`: it
runs only after systemd's own record says the unit crashed or was OOM-killed, and a clean stop pages you. A log compression
line is drafted `auto` (it needs no word and keeps the content), but stays commented out until you allow writes to its folder. `platform: {kind: process, port: 9000}`
watches something that only listens on a local port. Only the units a `restart` or `start` action targets get a sudo line, and a `start` line can only start its unit.
If the app runs in Docker Compose instead, `python3 tools/setup.py init --app <project>` drafts a file from the running
containers (it needs Docker); the host install reads Compose first and reads systemd when it finds no Compose app.
To watch the address your customers use, write a `front_door` reading by hand, or let `init --install host --front-door
https://your.site/` write it (it works with no Docker too): a probe with `follow: true` that follows up to 5 redirects to the
same host name and is up only on a 2xx, plus the impact line `- {reading: front_door, op: "==", value: 1}` (with `for_s` at least the longest `start_s` when the file has two or more services; `init` writes it). A service's
own `health` URL does not follow redirects and is not a customer check.

Without `--front-door`, `init --install host` reads readable NGINX, Caddy and Apache site configs on this machine for up to
three sites that proxy to one of the app's ports, tests each candidate against that service's own page (2xx, not a default
web-server page, and same `<title>` or visible-word overlap), and writes the `front_door` reading and impact line on when it
matches (or keeps the block commented with a note saying what it saw). When the drafted file already has a real `impact:` list
(from a health URL or an accepted front door), `init` also switches a readable host log folder's `disk.<path>.used_ratio`
impact line on if its usage at setup is below 0.8; fuller folders stay commented with their measured reading.

You do not need to check the file by hand first: step 2 loads it with the real loader, prints every reason and stops
before it changes anything, and you can run step 2 again as often as you like. To check a file on its own, after a first
install, run the installed copy of the loader (no extra packages needed; `tools/setup.py check` and `tools/setup.py allow`
need Clockbot's packages in a venv, see the README's "Use it on your own app", and are not what a host install uses):

```bash
sudo env PYTHONPATH=/opt/clockbot/app /opt/clockbot/venv/bin/python -m clockbot.profile clockbot.yaml
```

### 2. Install

```bash
sudo bash deploy/host/install.sh clockbot.yaml
```

It checks first (nothing is changed until the checks pass), then stops at the first problem and says what it is. Run it
again after you edit the file: it changes only what changed. To move a port:
`sudo CLOCKBOT_DASHBOARD_PORT=8081 bash deploy/host/install.sh clockbot.yaml` (the variable goes after `sudo`; before it, sudo drops it. A taken port stops the install and the message prints this line with your file filled in and any other port variable you set kept. Defaults: ops API 470, agent 7100, egress
proxy 3128, ops egress proxy 3129 (`CLOCKBOT_OPS_EGRESS_PORT`), dashboard 8080; all on 127.0.0.1; the ops API port must
stay below 600, see below).

To upgrade Clockbot to a new version (or go back while keeping your setup file, keys and incident history), see [`docs/upgrade.md`](../../docs/upgrade.md#systemd-host-install).

### 3. First incident, two ways

**A test alert.** `python3 tools/setup.py check --test-alert web` sends one marked test alert for that service through Clockbot's own alert path (it asks for the approval token: `APPROVAL_TOKEN` in `/etc/clockbot/ops.env`). The agent opens an incident, reads your app and decides once with the rules table; it never runs a fix and never calls the model. It writes a real report (`/var/lib/clockbot-agent/runs/<incident>/report.md`) and sends one page. On a healthy app the headline reads `TEST: ClockbotTestAlert on web`, `NO_ACTION`.

**A real alert from a `generic` source.** Add this to your setup file (if it already has an `alerts:` section, add only the `mycheck` source to it; `web` is a service id of your file and the token is the install's own `ALERT_WEBHOOK_TOKEN`), then run `sudo bash deploy/host/install.sh clockbot.yaml` again:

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

On this machine the ops API is on 127.0.0.1:470, so one command reaches it:

```bash
curl -s -X POST http://127.0.0.1:470/v1/alerts/in/mycheck -H "Authorization: Bearer $(sudo grep '^ALERT_WEBHOOK_TOKEN=' /etc/clockbot/ops.env | cut -d= -f2)" -H 'Content-Type: application/json' -d '{"name": "CheckoutSlow", "status": "down", "service": "web", "id": "check-1"}'
```

It answers `{"received": 1, "changed": 1}`. Send the body again with `"status": "up"` and the alert resolves.

### 4. Look

```bash
systemctl status clockbot-opsapi clockbot-agent clockbot-egress clockbot-opsegress clockbot-dashboard clockbot-firewall
journalctl -u clockbot-opsapi -n 30            # also -u clockbot-agent, -u clockbot-egress
curl -s http://127.0.0.1:470/health             # {"ok":true}
```

The dashboard is at <http://127.0.0.1:8080>, on this machine only: from your own computer use
`ssh -L 8080:127.0.0.1:8080 you@server`. It shows status, the pages and pending approvals, and has the kill button.

Where an incident report is: `/var/lib/clockbot-agent/runs/<incident>/` (`report.md`, `report.json`, `audit.jsonl`), read as
root (`sudo ls /var/lib/clockbot-agent/runs`). The `oncall` command of the Docker install is not installed on a host. For
status, the kill switch and approvals use the dashboard. To list incidents, replay one or check its audit chain, run the
installed copy:

```bash
sudo env PYTHONPATH=/opt/clockbot/app RUNS_DIR=/var/lib/clockbot-agent/runs OPS_URL=http://127.0.0.1:470 \
  /opt/clockbot/venv/bin/python -m clockbot.oncall incidents      # or: replay <incident>, verify <incident>
```

`oncall`'s other commands (`status`, `kill`, `unlock`, `approve`, `deny`) have not been tried against a host install.

### 5. Give the agent a model (optional) and let an action run

Without a model key Clockbot runs on rules, at no cost. To use the model, put your key on the `ANTHROPIC_API_KEY=` line
of `/etc/clockbot/agent.env` (as root), then `sudo systemctl restart clockbot-agent`. To let an action run, change its
`mode:` in your file (`ask` needs a human's yes in the dashboard; `auto` runs on its own), then
`sudo bash deploy/host/install.sh clockbot.yaml` again. Anything else your file names (a page's `url_env`, an alert
source's `secret_env`, `VERCEL_TOKEN`, `RENDER_API_KEY`) goes in `/etc/clockbot/ops.env`, one `NAME=value` per line, edited as root: it
reaches the ops API only. Install keeps those lines.

### Pages

Every page is in the dashboard and the ops API's job log; the `page:` line says where a copy goes too. Add one of these
to your file, put the value in `/etc/clockbot/ops.env` (as root), then run `sudo bash deploy/host/install.sh clockbot.yaml`
again (it renders the ops egress proxy's list from the URL and restarts what changed):

| Sink | `page:` line | In `/etc/clockbot/ops.env` |
|---|---|---|
| file | `{kind: file, path: /var/lib/clockbot-ops/pages-sent.jsonl}` | nothing (the ops API's own data folder; another folder needs a `ReadWritePaths=` drop-in) |
| ntfy | `{kind: ntfy, url_env: NTFY_URL}` | `NTFY_URL=https://ntfy.sh/<a long random topic>` (a token as `?auth=<token>` rides along) |
| Slack | `{kind: slack, url_env: SLACK_WEBHOOK_URL}` | `SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...` (the URL is the secret) |
| webhook | `{kind: webhook, url_env: PAGE_WEBHOOK_URL, secret_env: PAGE_WEBHOOK_SECRET}` | `PAGE_WEBHOOK_URL=https://...` and `PAGE_WEBHOOK_SECRET=<32 or more random characters>` |

The webhook body, its signature, the http rule and what a failed send does are as in the Docker install's
[Pages](../docker/README.md#pages) section. Without a value for the env var, install stops and names it. Send one test page
through the running ops API (it prints `sent: ...` or `failed: <reason>`, refuses without sending anything when your file has no `page:` line, and exits 1 with `local only, no page was sent` when the ops API is still running an older copy of the file: restart it, then run this again):

```bash
sudo env PYTHONPATH=/opt/clockbot/app /opt/clockbot/venv/bin/python -m clockbot.pages.testpage --env-file /etc/clockbot/ports.env --env-file /etc/clockbot/ops.env
```

An alert source on this machine posts to `http://127.0.0.1:470/v1/alerts/in/<source id>` with
`Authorization: Bearer <ALERT_WEBHOOK_TOKEN>` (the token is in `/etc/clockbot/ops.env`; the ops API listens on
127.0.0.1 only).

### 6. Remove

```bash
sudo bash deploy/host/uninstall.sh              # keeps the audit log in /var/lib/clockbot-ops
sudo bash deploy/host/uninstall.sh --purge-data # removes that too
```

It removes the units, the firewall table, the sudoers file, the four users, and from `/opt/clockbot` and `/etc/clockbot`
the names install listed in the `.made-by-clockbot-install` marker it left in each (your keys and the installed copy of
your file go with them; the file you passed to `install.sh` is not touched). A file of yours in either folder stays, with
the folder, and uninstall says so and exits 1. It then looks for each piece and exits 1 naming anything left. It never
touches your app.

## What is isolated

| Piece | User | Holds | Reaches |
| --- | --- | --- | --- |
| ops API `clockbot-opsapi` | `clockbot-ops` | its keys come from `/etc/clockbot/ops.env` (root:root 0600, read by systemd): `AGENT_KEY`, `APPROVAL_TOKEN`, `ALERT_WEBHOOK_TOKEN`, your platform tokens; the setup file (`/etc/clockbot/clockbot.yaml`, root:clockbot-ops 0640) | your health URLs; `sudo` for the restart and start lines below |
| agent `clockbot-agent` | `clockbot-agent` | `/etc/clockbot/agent.env` (root:root 0600, read by systemd): `AGENT_KEY`, `ANTHROPIC_API_KEY`, `HTTPS_PROXY` and nothing else | TCP to the ops API port and the egress proxy port on 127.0.0.1, nothing else (no unix socket, no D-Bus) |
| egress proxy `clockbot-egress` | `clockbot-egress` | nothing | CONNECT to `api.anthropic.com:443` only |
| ops egress proxy `clockbot-opsegress` | `clockbot-egress` | nothing (its list, `/etc/clockbot/ops-egress.allow`, is host:port only) | CONNECT to the hosts install rendered from your file: the page sink's host and port, `api.vercel.com:443` or `api.render.com:443` for a service there |
| dashboard `clockbot-dashboard` | `clockbot-dash` | nothing | loopback only |

- **Pages leave through their own proxy.** The ops API sends a page through `clockbot-opsegress` (127.0.0.1:3129) and
  nothing else; its probes of your health URLs do not go through it. A firewall rule on the ops API's user cannot do
  this job: nftables matches addresses, not host names (a name in a rule is looked up once, when the rule loads, and a
  page sink's addresses change), and the ops API's user must still reach your health URLs. So the narrowest boundary
  here is the proxy's exact host:port list, rendered by install from your file and `ops.env`. The agent's rule does
  not name that port, so the agent cannot use it. The ops API's user itself is not network-limited.
- **The journal.** Install adds `clockbot-ops` (and only it) to the group `systemd-journal`, when the host has that group, so
  `logs: systemd` can read the journal of the services your file lists (lines are masked and capped before the agent sees
  them); `clockbot-agent` gets no journal access, and a host without the group prints a line saying `logs: systemd` will read nothing.
- **sudo.** `/etc/sudoers.d/clockbot-ops` holds exactly the lines `python -m clockbot.drivers.sudoers` renders from your
  file: one `clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart <unit>.service` per unit a `restart` action
  targets and one `... /usr/bin/systemctl start <unit>.service` per unit a `start` action targets, no wildcard. Install checks the shape of every line, then `visudo -cf`, before the file is moved into place,
  and stops if either fails. `sudo -n -l` as `clockbot-agent` lists nothing (install checks it).
- **The agent's network limit.** `clockbot-firewall.service` loads `/etc/clockbot/firewall.nft`: a rule on the agent's
  user that accepts TCP to `127.0.0.1` on the ops API's port and the egress proxy's port and rejects everything else.
  `clockbot-agent` requires that unit, so there is no agent without the rule. It is an nftables rule and not systemd's
  `IPAddressAllow=` alone because `IPAddressAllow=` knows addresses, not ports: an app of yours that listens on `0.0.0.0`
  answers on `127.0.0.1` too, so it could not be kept out. The rule names the port, so it can. The agent and dashboard
  units also set `IPAddressDeny=any` and `IPAddressAllow=127.0.0.1/32`, a second wall against the internet, and
  `RestrictAddressFamilies=AF_INET AF_INET6`, which keeps unix sockets (an app's socket, the D-Bus system bus) out of
  reach, where nftables cannot see. The agent reads your setup file only through the ops API, never from disk.
- **Your own firewall.** The rule lives in its own table (`inet clockbot`); your own tables are never touched. A restart of
  `nftables.service` (whose stock config starts with `flush ruleset`) restarts `clockbot-firewall` after it, so the table
  comes back; a stop of `nftables.service` stops the firewall unit and with it the agent. A flush that systemd does not see
  (`nft flush ruleset` by hand, `nft -f` of your own file) is caught within 15 seconds by `clockbot-firewall-watch.timer`,
  which re-applies the rule, or stops the agent when it cannot. If your firewall tool loads rules on its own schedule,
  `include "/etc/clockbot/firewall.nft"` in its config keeps the rule in the same load.
  **Once the agent has been stopped, nothing starts it again.** That happens when `nftables.service` is stopped, or when the
  watch could not put the rule back and stopped the agent (`journalctl -u clockbot-firewall-watch` says which). A restart of
  `nftables.service` brings the rule and the agent back by itself; a stop or a failed re-apply does not. Once the rule is
  back (`sudo systemctl is-active clockbot-firewall` says `active` and `sudo nft list table inet clockbot` shows the agent's
  `reject` rule), start the agent by hand: `sudo systemctl start clockbot-agent`.
- **Why the ops port is 470, below 600.** `clockbot-opsapi` is the only unit with `AmbientCapabilities=CAP_NET_BIND_SERVICE`, so
  while it is down or restarting no other local user can bind the port and receive the agent's key. That holds only while
  the kernel keeps ordinary users off the port: install reads `net.ipv4.ip_unprivileged_port_start` (1024 by default) and
  refuses to go on when it is at or below the ops port, and it refuses an ops port of 600 or more. 600 because Linux RPC and
  NFS daemons take reserved ports from 600 (libtirpc) and 665 (the kernel's `sunrpc` client) up to 1023 at boot, and one of
  them could hold the port before the ops API starts. 470 is not a named service in `/etc/services`. Install also stops
  when any of the five ports is already bound, and names the process when `ss` can. The egress proxy port (3128) is not
  protected the same way: a stand-in there would only see CONNECT lines (the model's TLS session is end to end), but it
  could refuse them. Nor is the ops egress proxy's port (3129): a stand-in there would see the page sink's host and port,
  could refuse the page, and would read the page itself when the sink is a plain `http` one (an `https` sink's TLS
  session is end to end).
- **Hardening.** The agent, egress and dashboard units set `NoNewPrivileges=yes`, `ProtectSystem=strict`, `ProtectHome=yes`
  and `PrivateTmp=yes`. The ops API unit does not set `NoNewPrivileges`: `sudo` is setuid, and the restart is a
  `sudo -n systemctl restart`. It keeps `ProtectSystem=strict`; a `compress_logs` folder needs a drop-in
  (`ReadWritePaths=`, see the comment in the unit).
- **Keys.** Both key files are `root:root 0600`: systemd reads an `EnvironmentFile=` as root and passes the values to the
  unit, so no service user can read, or rewrite, its own file.
- **Listening.** Everything binds `127.0.0.1` (`deploy/host/serve.py` fixes the address; no setting changes it).

Limits to know: a unit your file declares is restartable by the ops API user, which is the point; the agent cannot ask for
any other. The egress proxy's own user is not network-limited (it must reach the internet); both proxies run as it. The firewall rule matches the
agent's user, so anything else you run as that user is limited too.

`tests/install/test_host_units.py` checks each of these in the files; `tools/install/host_live.sh` checks them on a running
host (the WSL2 test bed of `tools/hostbed/`).

The draft `setup.py init` writes watches one health page per service and pages to a local file; what it does not see, and how to add each: [docs/watch-more.md](../../docs/watch-more.md).
