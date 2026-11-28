# hostbed: a plain Linux server test bed in WSL2

A small Ubuntu 24.04 machine with systemd and no Docker, for testing Clockbot the way it will run on a
plain Linux server: it restarts systemd units through one sudoers line per declared unit, and the agent
process holds no approval, platform or webhook secret because it runs as a different OS user.

The bed is its own WSL2 distro named `clockbot-bed`. The scripts never touch any other distro and never
run `wsl --shutdown` or `wsl --update`.

## What is in it

| Piece | Detail |
| --- | --- |
| Users | `cbops` (holds the ops secrets), `cbagent` (holds only the model key), `cbsample` (runs the sample unit). System users, no login shell, locked password. |
| `/etc/clockbot/ops.env` | `0600`, owned by `cbops`. `APPROVAL_TOKEN`, `PLATFORM_KEY`, `ALERT_WEBHOOK_TOKEN`, random dummy values. |
| `/etc/clockbot/agent.env` | `0600`, owned by `cbagent`. Only `ANTHROPIC_API_KEY=placeholder`. |
| `cb-sample-web.service` | Neutral sample unit: `python3 -m http.server` on `127.0.0.1:18080`, serving `/srv/cb-sample-web/index.html` (`ok`), run as `cbsample`. |
| `/etc/sudoers.d/clockbot` | One line: `cbops ALL=(root) NOPASSWD: /usr/bin/systemctl restart cb-sample-web.service`. Checked with `visudo -cf` before it is moved into place. |

## Create it

From Windows PowerShell, in the repo root:

```powershell
powershell -ExecutionPolicy Bypass -File tools\hostbed\setup-wsl.ps1
```

It downloads Ubuntu 24.04 `ubuntu-24.04.5-wsl-amd64.wsl` from releases.ubuntu.com into
`C:\Users\marti\Dev\Clockbot\wsl\dl\`, checks its sha256 against the `SHA256SUMS` file on the same site,
imports it as `clockbot-bed` into `C:\Users\marti\Dev\Clockbot\wsl\clockbot-bed\` (pass `-Root <folder>` to
use another base folder), turns systemd on in `/etc/wsl.conf`, restarts the distro, and waits until
`systemctl is-system-running` answers `running` or `degraded`. Running it again skips every step already done.

Then provision it (as root inside the bed). From Git Bash, set `MSYS_NO_PATHCONV=1` so `/mnt/c/...` is not
rewritten:

```sh
MSYS_NO_PATHCONV=1 wsl.exe -d clockbot-bed -u root -- bash /mnt/c/Users/marti/Dev/Clockbot/wt/hostbed/tools/hostbed/provision.sh
```

From PowerShell: `wsl -d clockbot-bed -u root -- bash /mnt/c/<path to the repo>/tools/hostbed/provision.sh`.
`provision.sh` is safe to run again; it keeps the existing secret values.

## Check it

```sh
MSYS_NO_PATHCONV=1 wsl.exe -d clockbot-bed -u root -- bash /mnt/c/Users/marti/Dev/Clockbot/wt/hostbed/tools/hostbed/check.sh
```

Each line prints `PASS` or `FAIL`; the exit code is 0 only when every line passes. It checks that:

- `cbagent` can run no command through sudo (`sudo -n -l` lists nothing);
- `cbops` can restart `cb-sample-web.service` and it answers 200 again within 10 s;
- sudo refuses `cbops` for `systemctl restart ssh`, `systemctl stop cb-sample-web`,
  `systemctl restart cb-sample-web.service; id` and `bash` (and a few close variants). It asks the sudo
  policy with `sudo -n -l <command>`, so nothing is run and a command that only fails is not mistaken for a refusal;
- `agent.env` holds only `ANTHROPIC_API_KEY`, none of the three secret names and none of the ops values;
- both env files are `0600` and owned by the right user, and `cbagent` cannot read `ops.env`.

`known-bad.sh` (same way of running it) proves the checks can fail: it adds a sudoers line for `cbagent`,
makes `ops.env` `0644`, puts `APPROVAL_TOKEN` in `agent.env`, and gives `cbops` `NOPASSWD: ALL`, one at a
time, shows the `FAIL` lines, puts everything back and runs `check.sh` once more. It also feeds
`provision.sh` a sudoers line that fails `visudo` and confirms nothing is installed.

## Use `wsl --terminate`, nothing bigger

To restart the bed: `wsl --terminate clockbot-bed`. Do not use `wsl --shutdown` on a machine that also runs
Docker Desktop: it stops every distro, including Docker's.

## Delete it

```powershell
wsl --unregister clockbot-bed
```

That removes only this distro and its disk (`C:\Users\marti\Dev\Clockbot\wsl\clockbot-bed\ext4.vhdx`, about
1.8 GB). The downloaded image in `C:\Users\marti\Dev\Clockbot\wsl\dl\` can be deleted by hand if the space is
wanted.
