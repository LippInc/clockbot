# Series 2 upgrade log (operator, 2026-11-30 UTC)

FINAL = 56fda439a04c21b5caa5542ba5192ca9c73c5d96. Every command ran through /root/graded/s2/logrun.sh <dir> <cmd>, which cds to <dir>, prints pwd, runs the command and appends "<start> <end> rc=<rc> dir=<pwd> cmd=<cmd>" to /root/graded/s2/upgrade.cmds.log (the raw log; tested with `false`: rc 1 logged). Result: both installs upgraded to FINAL, both healthy, all setup-file hashes equal before and after. The GATE then found runner reads that changed (see the operator return): series 2 NOT started.

## Transport (local, then scp)
- 01:41 `git -C <local checkout> bundle create final.bundle main` rc 0; `git bundle list-heads` = `56fda439a04c21b5caa5542ba5192ca9c73c5d96 refs/heads/main`; sha256 bd2f3a00c26f5f178950045614200ec026517aad737bc2bc92ad568b216a0a34, the same at /root/graded/s2/final.bundle.
- 01:42 `git archive 56fda43...` -> /root/graded/s2/final-archive.tar (sha256 39ff0b1a1b036ca88961b295a638b3399b0ebb2067657d4ed0bb972f7d33c2c0 both ends) -> `mkdir -p /root/graded/s3/src && tar -x -C /root/graded/s3/src`; /root/graded/s3/src.sha = 56fda439a04c21b5caa5542ba5192ca9c73c5d96.

## Both checkouts
- 01:42:25 untracked files (`git status --short -unormal | grep '^??'`): none in either. Ignored in B (not touched): deploy/docker/.env, deploy/docker/clockbot.yaml (ignored by deploy/docker/.gitignore:5, untracked), deploy/docker/runs/, four clockbot/**/__pycache__/.
- 2026-11-30T01:42:41Z rc=0 /root/stranger/clockbot   git status --short -uno   (empty)
- 2026-11-30T01:42:42Z rc=0 /root/stranger/clockbot   git fetch /root/graded/s2/final.bundle main:refs/remotes/final/main
- 2026-11-30T01:42:42Z rc=0 /root/stranger/clockbot   git rev-parse refs/remotes/final/main = 56fda439...
- 2026-11-30T01:42:42Z rc=0 /root/stranger-c/clockbot the same three, the same results (status empty)

## B (Docker, /root/stranger/clockbot, Compose project clockbot-install)
- 01:43 docker inspect labels of opsapi: config_files `/root/stranger/clockbot/deploy/docker/compose.yml`, working_dir `/root/stranger/clockbot/deploy/docker` (the same on all 5 containers). Operator stopped (brief expected /root/stranger/clockbot); LEAD RULING: "the working folder /root/stranger/clockbot/deploy/docker is FINE. Compose's project directory defaults to the folder of the first -f file ... Resume step 1". So: `-f deploy/docker/compose.yml` only.
- 01:43 before: sha256 /root/stranger/clockbot/deploy/docker/clockbot.yaml = 791047b533bb912abf4824a21c0a6f88361668257b3f8d19bd50c771da7d8ff7
- 2026-11-30T01:45:16Z rc=0 sha256sum (again) = 791047b533bb...
- 2026-11-30T01:45:16Z rc=0 git status --short -uno (empty)
- 2026-11-30T01:45:16Z rc=0 git checkout --detach 56fda439a04c21b5caa5542ba5192ca9c73c5d96
- 2026-11-30T01:45:16Z rc=0 git rev-parse HEAD = 56fda439a04c21b5caa5542ba5192ca9c73c5d96; git status --short -uno (empty)
- 2026-11-30T01:45:28Z-01:45:38Z rc=0 `nohup ... docker compose -f deploy/docker/compose.yml build` (log /root/graded/s2/B-build.log; pip layer re-ran: requirements.txt adds httpcore==1.0.9; image clockbot-install:local created 01:45:35Z)
- 2026-11-30T01:46:10Z rc=0 `docker compose -f deploy/docker/compose.yml run --rm --no-deps opsapi python -m clockbot.profile /etc/clockbot/clockbot.yaml` (output /root/graded/s2/B-loader.out: `/etc/clockbot/clockbot.yaml: OK  (sha256 791047b533bb)`, app b, 5 services, 2 actions restart_netbox auto 2/h, restart_netbox-worker watch 2/h, alert sources builtin + am, page: file). Side effect of this documented `run`: Compose created network clockbot-install_opsegressnet, network clockbot-install_opsout and volume clockbot-install_opsallow (the new compose.yml's).
- 2026-11-30T01:46:17Z-01:46:31Z rc=0 `nohup ... docker compose -f deploy/docker/compose.yml up -d --build` (log /root/graded/s2/B-up.log; every build layer CACHED; opsapi, egress, agent, dashboard recreated; new one-shot opsegressconf exited 0, new opsegress started; proxyconf exited 0; sockproxy untouched)
- 01:46:55 ps: agent, dashboard, opsapi Up (healthy); egress, opsegress, sockproxy Up; opsegressconf, proxyconf Exited (0). Agent CLOCKBOT_MODE=LIVE. 01:52:00 the same (Up 5 minutes).
- Code check: `docker cp <opsapi>:/app/clockbot` and `/app/requirements.txt` to /root/graded/s2/B-image/; `diff -r -x __pycache__ /root/graded/s3/src/clockbot /root/graded/s2/B-image/clockbot` empty rc 0; `cmp` requirements.txt rc 0. Running image sha256:04c88e7f3232... on all 5 Python containers (was 271485fc9e2f...).
- After: 01:46:55 and 2026-11-30T01:52:08Z rc=0 sha256 = 791047b533bb912abf4824a21c0a6f88361668257b3f8d19bd50c771da7d8ff7 (equal). HEAD 56fda439... (01:52:08Z).
- Mounts the runner reads, after: agent /data/runs <- /root/stranger/clockbot/deploy/docker/runs; opsapi /data <- /var/lib/docker/volumes/clockbot-install_opsdata/_data, /etc/clockbot/clockbot.yaml <- /root/stranger/clockbot/deploy/docker/clockbot.yaml (as in series 1).

## C (systemd host, /root/stranger-c/clockbot)
- 2026-11-30T01:47:14Z rc=0 sha256: /etc/clockbot/clockbot.yaml and /root/stranger-c/clockbot.yaml both 28652d079aae21ff2e488434cdd204bd591e2e88ae94cb6ecc33313c5d946ce9 (equal to each other and to the frozen file)
- 2026-11-30T01:47:14Z rc=0 `cut -d= -f1 /etc/clockbot/ops.env | sort` = AGENT_KEY, ALERT_WEBHOOK_TOKEN, APPROVAL_TOKEN (names only; /root/graded/s2/C-opsenv-names.before)
- 01:47 ports.env names: AGENT_URL, CLOCKBOT_AGENT_PORT, CLOCKBOT_DASHBOARD_PORT, CLOCKBOT_EGRESS_PORT, CLOCKBOT_OPS_PORT, OPS_URL; `grep -c '^CLOCKBOT_DASHBOARD_PORT=8090$'` = 1. agent.env names: AGENT_KEY, ANTHROPIC_API_KEY, HTTPS_PROXY. Ports in use: 3128, 470, 7100, 8090 (Clockbot C), 8080 (B dashboard docker-proxy); 3129 free.
- 2026-11-30T01:47:21Z rc=0 git status --short -uno (empty); git checkout --detach 56fda439...; git rev-parse HEAD = 56fda439...; git status --short -uno (empty)
- 2026-11-30T01:47:34Z-01:47:45Z rc=0 `nohup sudo bash deploy/host/install.sh /root/stranger-c/clockbot.yaml > /root/graded/s2/C-upgrade.log 2>&1 &` (no new settings passed). Its lines: building the new venv in /opt/clockbot/venv.new; loading /root/stranger-c/clockbot.yaml with the new loader; copying Clockbot to /opt/clockbot/app; moving the new venv in; Created symlink .../multi-user.target.wants/clockbot-opsegress.service; starting (restarting what changed); `install: done. ops API http://127.0.0.1:470, dashboard http://127.0.0.1:8090 (this machine only).`
- 2026-11-30T01:48:00Z rc=0 after sha256: both 28652d079aae21ff2e488434cdd204bd591e2e88ae94cb6ecc33313c5d946ce9 (equal)
- 2026-11-30T01:48:00Z rc=0 `systemctl list-units 'clockbot*' --all`: agent, dashboard, egress, opsapi active running; NEW clockbot-opsegress.service active running; clockbot-firewall active exited; clockbot-firewall-watch.timer active waiting; clockbot-firewall-watch.service inactive dead (the timer's oneshot, as in series 1). 01:52:00 `systemctl is-active` of agent, opsapi, dashboard, egress, opsegress: all active.
- 2026-11-30T01:48:00Z rc=0 ops.env names after: AGENT_KEY, ALERT_WEBHOOK_TOKEN, APPROVAL_TOKEN (no name added). ports.env names after: one added, CLOCKBOT_OPS_EGRESS_PORT; dashboard 8090 line still 1. agent.env names unchanged. New file /etc/clockbot/ops-egress.allow (1 byte: no page host).
- 2026-11-30T01:48:00Z rc=0 `diff -r -x __pycache__ /root/graded/s3/src/clockbot /opt/clockbot/app/clockbot` empty; rc=0 `cmp /root/graded/s3/src/requirements.txt /opt/clockbot/app/requirements.txt` empty. Installed code = FINAL.
- 01:48 agent /health `{"ok":true,"mode":"LIVE"}`; ops /health 200; dashboard :8090 200; 127.0.0.1:3129 = the new ops egress proxy.
- Runner-read unit settings after: agent Environment RUNS_DIR=/var/lib/clockbot-agent/runs, EnvironmentFiles ports.env + agent.env, StateDirectory clockbot-agent clockbot-agent/runs, NeedDaemonReload=no; opsapi CLOCKBOT_PROFILE=/etc/clockbot/clockbot.yaml, DATA_DIR=/var/lib/clockbot-ops, StateDirectory clockbot-ops, NeedDaemonReload=no.
- HEAD 56fda439... (2026-11-30T01:52:08Z).

## How to go back
Not used: no step failed.
