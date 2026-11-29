# Upgrade or go back

How to move an existing Clockbot install to a new version, and back to an earlier one, while keeping your setup file, keys and incident history. Run every command from your Clockbot checkout root.

## Docker install

Configured by [`deploy/docker/compose.yml`](../deploy/docker/compose.yml) (see [`deploy/docker/README.md`](../deploy/docker/README.md)).

### What you run

1. Fetch the new version in your Clockbot checkout (for example `git pull`, or check out the release commit/tag).
2. Check your setup file with the new code **before** restarting anything:

```bash
python tools/setup.py check deploy/docker/clockbot.yaml
```

(Pass your file's path if you set `CLOCKBOT_FILE`.)

3. Rebuild and restart the stack:

```bash
docker compose -f deploy/docker/compose.yml up -d --build
```

### What is kept

- **Setup file:** `deploy/docker/clockbot.yaml` (or `CLOCKBOT_FILE`) is mounted `read_only: true` into `proxyconf` and `opsapi` only; an upgrade never writes to it.
- **Keys and ports:** `deploy/docker/.env` (`AGENT_KEY`, `CLOCKBOT_APPROVAL_TOKEN`, `ALERT_WEBHOOK_TOKEN`, `ANTHROPIC_API_KEY`, `CLOCKBOT_MODE`, `APP_NETWORK`, `CLOCKBOT_DASHBOARD_PORT`) and optional `deploy/docker/ops.env` (your platform tokens and extra variables) are read by Compose and `opsapi` only; no service mounts `.env` writable. (Running `python tools/setup.py deploy/docker/.env` again keeps existing keys.)
- **Incident history and state:**
  - Named volume `opsdata` (mounted at `/data` in `opsapi`) keeps the ops API's state across `up -d --build` and `down` (only `down -v` removes it).
  - Bind mount `./runs:/data/runs` (`deploy/docker/runs`, writable in `agent`, `:ro` in `oncall`) keeps incident traces (`report.md`, `report.json`, `audit.jsonl`).
  - Bind mount `./intake:/data/intake:ro` (`deploy/docker/intake` in `agent`) stays untouched.
  - Named volume `rules` (`/rules`, written by `proxyconf` and read-only in `sockproxy`) is re-rendered from your setup file on each start.
  - If you added host disk or log bind mounts under `opsapi:` `volumes:` in `deploy/docker/compose.yml`, keep or re-apply those lines after pulling.

### How to go back

Check out the old version (`git checkout <old-ref>`) and run the same command:

```bash
docker compose -f deploy/docker/compose.yml up -d --build
```

### What a refusal looks like

- `python tools/setup.py check deploy/docker/clockbot.yaml` prints each reason as `<dotted.path> line <n>: <message>` (for example `actions.restart_web.mode line 12: ...`) and exits `1`, leaving the running containers untouched.
- If you run `up -d --build` with a file the new code refuses, `proxyconf` (`python -m clockbot.drivers.dockguard /etc/clockbot/clockbot.yaml`) exits non-zero before `sockproxy` or `opsapi` starts (`docker compose -f deploy/docker/compose.yml logs proxyconf` shows why), and `opsapi` also stops on `ProfileError`.

## systemd host install

Configured by [`deploy/host/install.sh`](../deploy/host/install.sh) and the unit files under `deploy/host/` (see [`deploy/host/README.md`](../deploy/host/README.md)).

### What you run

1. Fetch the new version in your Clockbot checkout (outside `/opt/clockbot` and `/etc/clockbot`, for example `/srv/clockbot`).
2. Check your setup file with the new code **before** restarting anything:

```bash
python tools/setup.py check /path/to/clockbot.yaml
```

(If your host's `python3` has only the standard library, run the new checkout with the installed venv instead: `PYTHONPATH=. /opt/clockbot/venv/bin/python -m clockbot.profile /path/to/clockbot.yaml`.)

3. Run the host installer:

```bash
sudo bash deploy/host/install.sh /path/to/clockbot.yaml
```

### What is kept

- **Setup file:** the setup file you pass to `install.sh` is never modified; `install.sh` copies it to `/etc/clockbot/clockbot.yaml` (`0640 root:clockbot-ops`).
- **Keys and ports:** `/etc/clockbot/ops.env` (keys and your own lines such as platform tokens), `/etc/clockbot/agent.env` (`AGENT_KEY`, your `ANTHROPIC_API_KEY`, `HTTPS_PROXY`) and `/etc/clockbot/ports.env` (`CLOCKBOT_*_PORT` settings) are preserved across runs.
- **Incident history in the `StateDirectory=` folders:**
  - `/var/lib/clockbot-ops` (`StateDirectory=clockbot-ops` in [`deploy/host/clockbot-opsapi.service`](../deploy/host/clockbot-opsapi.service), `DATA_DIR=/var/lib/clockbot-ops`) holds the ops API's audit log.
  - `/var/lib/clockbot-agent` and `/var/lib/clockbot-agent/runs` (`StateDirectory=clockbot-agent clockbot-agent/runs` in [`deploy/host/clockbot-agent.service`](../deploy/host/clockbot-agent.service), `RUNS_DIR=/var/lib/clockbot-agent/runs`) hold incident runs and traces.
  - `clockbot-egress.service`, `clockbot-dashboard.service`, `clockbot-firewall.service` and `clockbot-firewall-watch.service` have no `StateDirectory=`.

### How to go back

- **Automatic rollback:** `install.sh` keeps the previous `/opt/clockbot/app` tree as `/opt/clockbot/app.old` until step 7's checks (file modes, `agent.env`, `sudo -n -l`, `/health` on ops API, agent and dashboard, and `systemctl is-active`) pass. If step 7 fails after an upgrade changed `/opt/clockbot/app`, `install.sh` moves `/opt/clockbot/app.old` back to `/opt/clockbot/app`, restarts the services, says why it rolled back and exits `1`. Once step 7 passes, `/opt/clockbot/app.old` is deleted.
- **Manual downgrade:** check out the old version (`git checkout <old-ref>`) and run the same command:

```bash
sudo bash deploy/host/install.sh /path/to/clockbot.yaml
```

### What a refusal looks like

- Before touching `/opt/clockbot/app`, `install.sh` loads your setup file with the staged new code (`clockbot.profile`). If the file is refused, it prints each reason (`<dotted.path> line <n>: <message>`) and `install: the setup file <path> does not load with the new code (reasons above); fix it and run this again. Nothing under /opt/clockbot/app was changed.`, and exits `1` leaving `/opt/clockbot/app` and the running services untouched.
- If step 7 fails after `/opt/clockbot/app` was replaced, `install.sh` prints `install: CHECK FAILED: ...`, rolls `/opt/clockbot/app` back to `/opt/clockbot/app.old`, restarts the services and exits `1`.
