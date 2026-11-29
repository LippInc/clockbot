## Install on a host (systemd)

From an app that runs as plain processes under systemd (no Docker) to Clockbot watching it. Clockbot installs beside the
app, on the same Linux server, as four services of its own. Run every command from the Clockbot folder (the repository's
root) as a user that can `sudo`. The host needs systemd, Python 3.12 or newer (`python3 --version`) and network access
for the first install (pip and apt); `install.sh` adds `python3-venv`, `sudo` and `nftables` with apt when they are
missing, and says what to install by hand on a host without apt.

### 1. Draft the setup file

```bash
python tools/setup.py init --install host --out clockbot.yaml     # drafts a file; or write it by hand
python tools/setup.py check clockbot.yaml                          # loads it with the real loader, lists each action's mode
```

The file names your app's units. For a unit Clockbot may restart:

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

Every action starts in `watch` (Clockbot looks and pages, changes nothing). `platform: {kind: process, port: 9000}`
watches something that only listens on a local port. Only the units a `restart` action targets get a sudo line.

### 2. Install

```bash
sudo bash deploy/host/install.sh clockbot.yaml
```

It stops at the first problem and says what it is. Run it again after you edit the file: it changes only what changed.
To move a port: `sudo CLOCKBOT_DASHBOARD_PORT=8081 bash deploy/host/install.sh clockbot.yaml` (defaults: ops API
7000, agent 7100, egress proxy 3128, dashboard 8080; all on 127.0.0.1).

### 3. Look

```bash
systemctl status clockbot-opsapi clockbot-agent clockbot-egress clockbot-dashboard clockbot-firewall
journalctl -u clockbot-opsapi -n 30            # also -u clockbot-agent, -u clockbot-egress
curl -s http://127.0.0.1:7000/health            # ok
```

The dashboard is at <http://127.0.0.1:8080>, on this machine only: from your own computer use
`ssh -L 8080:127.0.0.1:8080 you@server`.

### 4. Give the agent a model (optional) and let an action run

Without a model key Clockbot runs on rules, at no cost. To use the model, put your key on the `ANTHROPIC_API_KEY=` line
of `/etc/clockbot/agent.env` (as root), then `sudo systemctl restart clockbot-agent`. To let an action run, change its
`mode:` in your file (`ask` needs a human's yes in the dashboard; `auto` runs on its own), run
`python tools/setup.py check clockbot.yaml`, then `sudo bash deploy/host/install.sh clockbot.yaml` again. Anything else
your file names (a page's `url_env`, an alert source's `secret_env`, `VERCEL_TOKEN`) goes in
`/etc/clockbot/ops.env`, one `NAME=value` per line: it reaches the ops API only. Install keeps those lines.

An alert source on this machine posts to `http://127.0.0.1:7000/v1/alerts/in/<source id>` with
`Authorization: Bearer <ALERT_WEBHOOK_TOKEN>` (the token is in `/etc/clockbot/ops.env`; the ops API listens on
127.0.0.1 only).

### 5. Remove

```bash
sudo bash deploy/host/uninstall.sh              # keeps the audit log in /var/lib/clockbot-ops
sudo bash deploy/host/uninstall.sh --purge-data # removes that too
```

It removes the units, the firewall table, the sudoers file, the four users, `/opt/clockbot` and `/etc/clockbot` (your
keys and the installed copy of your file go with them; the file you passed to `install.sh` is not touched), then looks for
each and exits 1 naming anything left. It never touches your app.

## What is isolated

| Piece | User | Holds | Reaches |
| --- | --- | --- | --- |
| ops API `clockbot-opsapi` | `clockbot-ops` | `/etc/clockbot/ops.env` (0600): `AGENT_KEY`, `APPROVAL_TOKEN`, `ALERT_WEBHOOK_TOKEN`, your platform tokens; the setup file (`/etc/clockbot/clockbot.yaml`, root:clockbot-ops 0640) | your health URLs; `sudo` for the restart lines below |
| agent `clockbot-agent` | `clockbot-agent` | `/etc/clockbot/agent.env` (0600): `AGENT_KEY`, `ANTHROPIC_API_KEY`, `HTTPS_PROXY` and nothing else | the ops API port and the egress proxy port on 127.0.0.1, nothing else |
| egress proxy `clockbot-egress` | `clockbot-egress` | nothing | CONNECT to `api.anthropic.com:443` only |
| dashboard `clockbot-dashboard` | `clockbot-dash` | nothing | loopback only |

- **sudo.** `/etc/sudoers.d/clockbot-ops` holds exactly the lines `python -m clockbot.drivers.sudoers` renders from your
  file: one `clockbot-ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart <unit>.service` per unit a `restart` action
  targets, no wildcard. Install checks the shape of every line, then `visudo -cf`, before the file is moved into place,
  and stops if either fails. `sudo -n -l` as `clockbot-agent` lists nothing (install checks it).
- **The agent's network limit.** `clockbot-firewall.service` loads `/etc/clockbot/firewall.nft`: a rule on the agent's
  user that accepts TCP to `127.0.0.1` on the ops API's port and the egress proxy's port and rejects everything else.
  `clockbot-agent` requires that unit, so there is no agent without the rule. It is an nftables rule and not systemd's
  `IPAddressAllow=` alone because `IPAddressAllow=` knows addresses, not ports: an app of yours that listens on `0.0.0.0`
  answers on `127.0.0.1` too, so it could not be kept out. The rule names the port, so it can. The agent and dashboard
  units also set `IPAddressDeny=any` and `IPAddressAllow=127.0.0.1/32`, a second wall against the internet. The agent
  reads your setup file only through the ops API, never from disk.
- **Hardening.** The agent, egress and dashboard units set `NoNewPrivileges=yes`, `ProtectSystem=strict`, `ProtectHome=yes`
  and `PrivateTmp=yes`. The ops API unit does not set `NoNewPrivileges`: `sudo` is setuid, and the restart is a
  `sudo -n systemctl restart`. It keeps `ProtectSystem=strict`; a `compress_logs` folder needs a drop-in
  (`ReadWritePaths=`, see the comment in the unit).
- **Listening.** Everything binds `127.0.0.1` (`deploy/host/serve.py` fixes the address; no setting changes it).

Limits to know: a unit your file declares is restartable by the ops API user, which is the point; the agent cannot ask for
any other. The egress proxy's own user is not network-limited (it must reach the internet). The firewall rule matches the
agent's user, so anything else you run as that user is limited too.

`tests/install/test_host_units.py` checks each of these in the files; `tools/install/host_live.sh` checks them on a running
host (the WSL2 test bed of `tools/hostbed/`).
