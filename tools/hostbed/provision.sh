#!/usr/bin/env bash
# Provision the plain-Linux test bed. Run as root inside the bed (distro "clockbot-bed"):
#   wsl.exe -d clockbot-bed -u root -- bash /mnt/c/.../tools/hostbed/provision.sh
# Safe to run again: every step checks before it changes anything.
#
# What it builds:
#   users  cbops (holds the ops secrets), cbagent (holds only the model key), cbsample (runs the sample unit)
#   files  /etc/clockbot/ops.env (0600 cbops), /etc/clockbot/agent.env (0600 cbagent)
#   unit   cb-sample-web.service (python http.server on 127.0.0.1:18080, as cbsample)
#   sudo   /etc/sudoers.d/clockbot: one line, cbops may restart that one unit and nothing else
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "provision.sh must run as root" >&2
    exit 1
fi

UNIT=cb-sample-web.service
SITE=/srv/cb-sample-web
PORT=18080
SUDOERS=/etc/sudoers.d/clockbot
SUDOERS_LINE="cbops ALL=(root) NOPASSWD: /usr/bin/systemctl restart $UNIT"

export DEBIAN_FRONTEND=noninteractive

# 1. Packages. visudo comes with sudo.
need=""
for pkg in python3 python3-venv sudo; do
    dpkg -s "$pkg" >/dev/null 2>&1 || need="$need $pkg"
done
if [ -n "$need" ]; then
    apt-get update -qq
    # shellcheck disable=SC2086
    apt-get install -y -qq $need
fi

# 2. Users: system users, no login shell, no password, no home.
for u in cbops cbagent cbsample; do
    if ! id -u "$u" >/dev/null 2>&1; then
        useradd --system --no-create-home --user-group --shell /usr/sbin/nologin "$u"
    fi
    passwd -l "$u" >/dev/null
done

# 3. Env files. Only the owner can read each one.
install -d -m 0755 -o root -g root /etc/clockbot

if ! { [ -f /etc/clockbot/ops.env ] \
       && grep -q '^APPROVAL_TOKEN=' /etc/clockbot/ops.env \
       && grep -q '^PLATFORM_KEY=' /etc/clockbot/ops.env \
       && grep -q '^ALERT_WEBHOOK_TOKEN=' /etc/clockbot/ops.env; }; then
    umask 077
    {
        echo "APPROVAL_TOKEN=dummy-$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
        echo "PLATFORM_KEY=dummy-$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
        echo "ALERT_WEBHOOK_TOKEN=dummy-$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
    } > /etc/clockbot/ops.env
fi
chown cbops:cbops /etc/clockbot/ops.env
chmod 0600 /etc/clockbot/ops.env

if [ ! -f /etc/clockbot/agent.env ]; then
    (umask 077; echo "ANTHROPIC_API_KEY=placeholder" > /etc/clockbot/agent.env)
fi
chown cbagent:cbagent /etc/clockbot/agent.env
chmod 0600 /etc/clockbot/agent.env

# 4. The sample unit: a neutral web server on loopback, run by its own user.
install -d -m 0755 -o root -g root "$SITE"
if [ "$(cat "$SITE/index.html" 2>/dev/null)" != "ok" ]; then
    echo "ok" > "$SITE/index.html"
fi
chmod 0644 "$SITE/index.html"

cat > "/etc/systemd/system/$UNIT.new" <<UNITEOF
[Unit]
Description=Clockbot test bed sample web server
After=network.target
# Restarts by the sudo-limited user are the point of this unit: never throttle them.
StartLimitIntervalSec=0

[Service]
Type=simple
User=cbsample
Group=cbsample
ExecStart=/usr/bin/python3 -m http.server $PORT --bind 127.0.0.1 --directory $SITE
Restart=on-failure
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNITEOF
if ! cmp -s "/etc/systemd/system/$UNIT.new" "/etc/systemd/system/$UNIT"; then
    mv "/etc/systemd/system/$UNIT.new" "/etc/systemd/system/$UNIT"
    systemctl daemon-reload
else
    rm -f "/etc/systemd/system/$UNIT.new"
fi
systemctl enable --now "$UNIT" >/dev/null 2>&1

# 5. sudoers: write beside the target under a name sudo ignores (it has a dot), check it with
#    visudo, and only then move it into place. A file that fails visudo is never installed.
tmp=/etc/sudoers.d/.clockbot.new
trap 'rm -f "$tmp"' EXIT
printf '%s\n' "$SUDOERS_LINE" > "$tmp"
chown root:root "$tmp"
chmod 0440 "$tmp"
if ! visudo -cf "$tmp" >/dev/null; then
    echo "sudoers line failed visudo -cf; not installed: $SUDOERS_LINE" >&2
    exit 1
fi
mv "$tmp" "$SUDOERS"
trap - EXIT

echo "provisioned: $UNIT on 127.0.0.1:$PORT, users cbops cbagent cbsample, $SUDOERS"
