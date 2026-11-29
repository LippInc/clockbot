#!/usr/bin/env bash
# Remove Clockbot's host install. Run as root:
#
#   sudo bash deploy/host/uninstall.sh [--purge-data]
#
# Removes: the five units (stopped and disabled first), the nftables table, /etc/sudoers.d/clockbot-ops, the four users
# (only ones install.sh made: their account comment says so), /opt/clockbot and /etc/clockbot (the keys, the copy of your
# setup file and the firewall file go with it; the setup file you passed to install.sh is not touched). Then it looks for
# each of them and exits 1, naming what is still there, if it finds any.
# Kept unless you give --purge-data: /var/lib/clockbot-ops (the ops API's audit log) and /var/lib/clockbot-agent (runs).
# It never touches your app, its units or its sudoers lines.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "$HERE/lib.sh"

OPT=/opt/clockbot
ETC=/etc/clockbot
UNIT_DIR=/etc/systemd/system
SUDOERS_FILE=/etc/sudoers.d/clockbot-ops
PURGE=0

say() { echo "uninstall: $*"; }
[ "$(id -u)" -eq 0 ] || { echo "uninstall: run as root: sudo bash deploy/host/uninstall.sh" >&2; exit 1; }
case "${1:-}" in
    "") ;;
    --purge-data) PURGE=1 ;;
    *) echo "usage: sudo bash deploy/host/uninstall.sh [--purge-data]" >&2; exit 2 ;;
esac

# units: stop the services first (the firewall unit last: the agent requires it), then take the files away
for u in clockbot-dashboard.service clockbot-agent.service clockbot-opsapi.service clockbot-egress.service clockbot-firewall.service; do
    systemctl disable --now "$u" >/dev/null 2>&1
done
for u in $CB_UNITS; do
    systemctl reset-failed "$u" >/dev/null 2>&1
    rm -f "$UNIT_DIR/$u"
done
systemctl daemon-reload
# the table goes even if the firewall unit was never started or already stopped
if command -v nft >/dev/null 2>&1; then
    nft delete table inet clockbot >/dev/null 2>&1
fi

rm -f "$SUDOERS_FILE" /etc/sudoers.d/.clockbot-ops.new

# users: only the ones install.sh made
for u in "$CB_DASH_USER" "$CB_AGENT_USER" "$CB_EGRESS_USER" "$CB_OPS_USER"; do
    if id -u "$u" >/dev/null 2>&1; then
        case "$(getent passwd "$u" | cut -d: -f5)" in
            "Clockbot (made by install.sh)"*)
                pkill -u "$u" >/dev/null 2>&1
                userdel "$u" >/dev/null 2>&1 || say "could not remove user $u" ;;
            *) say "user $u was not made by install.sh: left alone" ;;
        esac
    fi
done

if [ "$PURGE" = 1 ]; then
    rm -rf /var/lib/clockbot-ops /var/lib/clockbot-agent
else
    for d in /var/lib/clockbot-ops /var/lib/clockbot-agent; do
        [ ! -e "$d" ] || say "kept $d (its files are owned by a user that no longer exists; --purge-data removes it)"
    done
fi
# the two folders, exactly these two names
[ ! -e "$OPT" ] || rm -rf "$OPT"
[ ! -e "$ETC" ] || rm -rf "$ETC"

left="$(cb_leftovers "$ETC" "$OPT" "$UNIT_DIR" "$SUDOERS_FILE")"
if ! cb_leftovers "$ETC" "$OPT" "$UNIT_DIR" "$SUDOERS_FILE" >/dev/null; then
    echo "uninstall: still there:" >&2
    echo "$left" >&2
    exit 1
fi
say "removed: units, firewall table, sudoers file, users, $OPT, $ETC; checked, none left"
