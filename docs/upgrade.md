# Upgrade or go back

How to move an existing Clockbot install to a new version, and back to an earlier one, while keeping your setup file, keys and incident history. Run every command from your Clockbot checkout root.

## Docker install

Configured by [`deploy/docker/compose.yml`](../deploy/docker/compose.yml) (see [`deploy/docker/README.md`](../deploy/docker/README.md)).

### What you run

Which `docker compose` flags to use (keep the same flags for every `build`, `run`, `up` and `logs` command below, and in "How to go back"):

- **Default install:** `docker compose -f deploy/docker/compose.yml ...`
- **Install under its own Compose project name** (a second install on the same host, with its own `CLOCKBOT_IMAGE_TAG` and `CLOCKBOT_DASHBOARD_PORT`): `docker compose -f deploy/docker/compose.yml -p <name> ...` (without `-p <name>`, Compose acts on the default `clockbot-install` project).
- **With the monitoring kit on** (after `python tools/setup.py kit --write`): `docker compose -f deploy/docker/compose.yml -f deploy/docker/kit/clockbot-join.yml ...` (add `-p <name>` too if that install has its own project name; without the join file, `opsapi` leaves the kit's network and kit readings go `not_checked`).

1. Fetch the new version in your Clockbot checkout (for example `git pull`, or check out the release commit/tag).
2. Build the new image, then check your setup file with it **before** restarting anything:

```bash
docker compose -f deploy/docker/compose.yml build
docker compose -f deploy/docker/compose.yml run --rm --no-deps opsapi python -m clockbot.profile /etc/clockbot/clockbot.yaml
```

`build` replaces nothing that runs. The `run` starts one throw-away container on the new image with the setup file the ops API mounts (`CLOCKBOT_FILE` if you set it), loads it with the new code's loader (`python -m clockbot.profile`, the loader the ops API starts with) and removes itself. It prints a one-screen summary and exits `0`, or prints each reason and exits `1`. Do not run `proxyconf` by hand to check: its command deletes the rendered proxy rule first.

3. Only when that check passes, restart the stack on the new image:

```bash
docker compose -f deploy/docker/compose.yml up -d --build
```

### What is kept

- **Setup file:** `deploy/docker/clockbot.yaml` (or `CLOCKBOT_FILE`) is mounted `read_only: true` into `proxyconf`, `opsegressconf` and `opsapi` only; an upgrade never writes to it.
- **Keys and ports:** `deploy/docker/.env` (`AGENT_KEY`, `CLOCKBOT_APPROVAL_TOKEN`, `ALERT_WEBHOOK_TOKEN`, `ANTHROPIC_API_KEY`, `CLOCKBOT_MODE`, `APP_NETWORK`, `CLOCKBOT_DASHBOARD_PORT`) and optional `deploy/docker/ops.env` (your platform tokens and extra variables) are read by Compose and `opsapi` only, and `ops.env` also by `opsegressconf`, which renders the ops egress proxy's host list from it; no service mounts `.env` writable. (Running `python tools/setup.py deploy/docker/.env` again keeps existing keys.)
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

- The step 2 check prints each reason as `<dotted.path> line <n>: <message>` (for example `actions.restart_web.mode line 12: ...`) and exits `1`, leaving the running containers untouched.
- **If you skip the check and run `up -d --build` with a file the new code refuses, Clockbot stays stopped.** By then Compose has replaced the containers that run the rebuilt image, and `proxyconf` (`python -m clockbot.drivers.dockguard /etc/clockbot/clockbot.yaml`) exits non-zero, so `sockproxy`, `opsapi` and what depends on them do not start (`docker compose -f deploy/docker/compose.yml logs proxyconf` shows why). Nothing puts the old containers back. Fix the file and run the same `up -d --build` again, or check out the old version and run it (see "How to go back").

## systemd host install

Configured by [`deploy/host/install.sh`](../deploy/host/install.sh) and the unit files under `deploy/host/` (see [`deploy/host/README.md`](../deploy/host/README.md)).

### What you run

1. Fetch the new version in your Clockbot checkout (outside `/opt/clockbot` and `/etc/clockbot`, for example `/srv/clockbot`).
2. Run the host installer:

```bash
sudo bash deploy/host/install.sh /path/to/clockbot.yaml
```

`install.sh` is also the check. Before it touches anything that runs, it stages the new code, builds the new packages into `/opt/clockbot/venv.new` from the new `requirements.txt` (it reuses the installed venv only when that venv was built from the same `requirements.txt`; building needs the network), and loads your setup file with the new code on those packages. A file the new code refuses stops the run there. You do not need `python` on the host or any other check beforehand. Run one install or upgrade at a time: `install.sh` does not lock against two runs at once.

### What is kept

- **Setup file:** the setup file you pass to `install.sh` is never modified; `install.sh` copies it to `/etc/clockbot/clockbot.yaml` (`0640 root:clockbot-ops`).
- **Keys and ports:** `/etc/clockbot/ops.env` (keys and your own lines such as platform tokens), `/etc/clockbot/agent.env` (`AGENT_KEY`, your `ANTHROPIC_API_KEY`, `HTTPS_PROXY`) and `/etc/clockbot/ports.env` (`CLOCKBOT_*_PORT` settings) are preserved across runs.
- **Incident history in the `StateDirectory=` folders:**
  - `/var/lib/clockbot-ops` (`StateDirectory=clockbot-ops` in [`deploy/host/clockbot-opsapi.service`](../deploy/host/clockbot-opsapi.service), `DATA_DIR=/var/lib/clockbot-ops`) holds the ops API's audit log.
  - `/var/lib/clockbot-agent` and `/var/lib/clockbot-agent/runs` (`StateDirectory=clockbot-agent clockbot-agent/runs` in [`deploy/host/clockbot-agent.service`](../deploy/host/clockbot-agent.service), `RUNS_DIR=/var/lib/clockbot-agent/runs`) hold incident runs and traces.
  - `clockbot-egress.service`, `clockbot-opsegress.service`, `clockbot-dashboard.service`, `clockbot-firewall.service` and `clockbot-firewall-watch.service` have no `StateDirectory=`.

### How to go back

- **Automatic rollback.** Before it changes anything that runs, `install.sh` keeps what the old install runs on:
  - `/opt/clockbot/app.old` (the code), `/opt/clockbot/venv.old` (the packages, when the new version needs new ones) and `/opt/clockbot/bin.old`;
  - `/opt/clockbot/etc.old`: copies, with their modes and owners, of `/etc/clockbot/clockbot.yaml`, `ports.env`, `agent.env`, `firewall.nft`, `/etc/sudoers.d/clockbot-ops` and the unit files in `/etc/systemd/system`.

  If anything fails after that (the sudoers check, a unit that does not start, step 7's checks, or a signal such as your ssh session dropping), `install.sh` puts all of it back, runs `systemctl daemon-reload`, restarts every Clockbot unit only if the upgrade had already restarted them, runs step 7's checks again (file modes, `agent.env`, `sudo -n -l`, `/health` on ops API, agent and dashboard, `systemctl is-active`) and prints which step failed and exactly one of `rolled back and healthy` or `rolled back but NOT healthy: <reasons>`. It exits `1` (or `130`, `143`, or `129` after Ctrl-C, `TERM`, or `HUP`). Once step 7 passes, the kept copies are deleted.
- **Not rolled back:** `/etc/clockbot/ops.env` (an upgrade only adds keys that are missing), `/etc/clockbot/ops-egress.allow` (the ops egress proxy's host list, which step 6 renders from the new setup file), the system users and the journal group membership, apt packages, and the state folders (`/var/lib/clockbot-ops`, `/var/lib/clockbot-agent`), which install.sh never touches.
- **A run that was killed outright** (`kill -9`, power loss) leaves the kept copies. The next run puts `app.old` back as `app` if `app` is missing (and says so), keeps any `.old` copy next to a live folder as the copy to go back to, and never deletes one before step 7 passes.
- **Manual downgrade:** check out the old version (`git checkout <old-ref>`) and run the same command:

```bash
sudo bash deploy/host/install.sh /path/to/clockbot.yaml
```

### What a refusal looks like

- If the file is refused, `install.sh` prints each reason (`<dotted.path> line <n>: <message>`) and `install: the setup file <path> does not load with the new code (reasons above); fix it and run this again. Nothing in /opt/clockbot/app, /opt/clockbot/venv, /opt/clockbot/bin or /etc/clockbot was changed.`, and exits `1`. The running services are not touched. The only thing it made is `/opt/clockbot/venv.new` (and `/opt/clockbot` itself on a first install), and it removes them before it exits; the line says so.
- If a step fails after that, you get `install: CHECK FAILED: ...` or the failing command's message, then the rollback lines above, and exit `1`.
