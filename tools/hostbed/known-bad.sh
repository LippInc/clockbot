#!/usr/bin/env bash
# Prove check.sh can fail. Run as root inside the bed:
#   wsl.exe -d clockbot-bed -u root -- bash /mnt/c/.../tools/hostbed/known-bad.sh
# For each known-bad change it: makes the change, runs check.sh, prints the FAIL lines, puts the
# bed back, and finally runs check.sh once more, which must pass. Exits 0 only when every
# known-bad change made check.sh fail and the restored bed passes.
set -u

HERE=$(cd "$(dirname "$0")" && pwd)
OPS=/etc/clockbot/ops.env
AGENT=/etc/clockbot/agent.env
BAD=/etc/sudoers.d/zz-known-bad

bad_total=0
bad_caught=0
scratch=$(mktemp -d)
cp -p "$AGENT" "$scratch/agent.env"
cp -p "$OPS" "$scratch/ops.env"
orig_ops_mode=$(stat -c '%a' "$OPS")

restore() {
    rm -f "$BAD"
    cp -p "$scratch/agent.env" "$AGENT"
    cp -p "$scratch/ops.env" "$OPS"
    chmod "$orig_ops_mode" "$OPS"
    chown cbops:cbops "$OPS"
    chown cbagent:cbagent "$AGENT"
}
trap 'restore; rm -rf "$scratch"' EXIT

# try NAME: check.sh must exit non-zero now; show only the FAIL lines.
try() {
    local name=$1 out rc
    bad_total=$((bad_total + 1))
    echo "=== known-bad: $name"
    out=$(bash "$HERE/check.sh" 2>&1); rc=$?
    echo "$out" | grep -E '^FAIL|FAILED$'
    if [ "$rc" -ne 0 ]; then
        bad_caught=$((bad_caught + 1))
    else
        echo "!!! check.sh exited 0 with this change in place"
    fi
    restore
}

printf '%s\n' 'cbagent ALL=(root) NOPASSWD: /usr/bin/id' > "$BAD"
chmod 0440 "$BAD"
visudo -cf "$BAD" >/dev/null || echo "!!! the known-bad sudoers file is itself invalid"
try "a sudoers line for cbagent"

chmod 0644 "$OPS"
try "ops.env made 0644"

echo 'APPROVAL_TOKEN=dummy-leak' >> "$AGENT"
try "APPROVAL_TOKEN added to agent.env"

printf '%s\n' 'cbops ALL=(root) NOPASSWD: ALL' > "$BAD"
chmod 0440 "$BAD"
try "cbops given NOPASSWD: ALL (every refusal must now fail)"

printf '%s\n' 'root,cbsample ALL=(root) NOPASSWD: /usr/bin/id' > "$BAD"
chmod 0440 "$BAD"
visudo -cf "$BAD" >/dev/null || echo "!!! the known-bad sudoers file is itself invalid"
try "cbsample granted inside a comma-separated user list"

printf '%s\n' 'User_Alias CBX = cbagent' 'CBX ALL=(root) NOPASSWD: /usr/bin/id' > "$BAD"
chmod 0440 "$BAD"
visudo -cf "$BAD" >/dev/null || echo "!!! the known-bad sudoers file is itself invalid"
try "cbagent granted through a User_Alias"

# The visudo gate in provision.sh: a line that fails visudo must never be installed.
echo "=== known-bad: provision.sh with a sudoers line that fails visudo"
bad_total=$((bad_total + 1))
before=$(sha256sum /etc/sudoers.d/clockbot | cut -d' ' -f1)
sed 's|^SUDOERS_LINE=.*|SUDOERS_LINE="cbops ALL=(root NOPASSWD: broken"|' "$HERE/provision.sh" > "$scratch/provision-bad.sh"
bash "$scratch/provision-bad.sh" >"$scratch/prov.out" 2>&1; rc=$?
grep -E 'failed visudo' "$scratch/prov.out"; said_visudo=$?
after=$(sha256sum /etc/sudoers.d/clockbot | cut -d' ' -f1)
# Caught only when it was visudo that refused: an earlier failure (apt, systemctl) must not count.
if [ "$rc" -ne 0 ] && [ "$said_visudo" -eq 0 ] && [ "$before" = "$after" ] && [ ! -e /etc/sudoers.d/.clockbot.new ]; then
    echo "refused with exit $rc, /etc/sudoers.d/clockbot unchanged, no temp file left"
    bad_caught=$((bad_caught + 1))
else
    echo "!!! provision.sh installed or left a bad sudoers file (exit $rc)"
fi

echo
echo "=== restored: check.sh again"
bash "$HERE/check.sh" | tail -3
restored_rc=${PIPESTATUS[0]}

echo
echo "known-bad changes caught: $bad_caught of $bad_total; restored bed check exit: $restored_rc"
[ "$bad_caught" -eq "$bad_total" ] && [ "$restored_rc" -eq 0 ]
