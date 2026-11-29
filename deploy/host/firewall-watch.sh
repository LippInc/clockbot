#!/usr/bin/env bash
# Run by clockbot-firewall-watch.service every 15 seconds, as root. If the agent's nftables rule is not in force (the
# owner's firewall flushed it, or someone deleted it), re-apply it by restarting clockbot-firewall.service; if that cannot
# be done, stop the agent. Fail closed: the agent runs only with its rule.
# CB_NFT and CB_SYSTEMCTL let the tests and tools/install/host_live.sh point it at fakes or a network namespace.
NFT="${CB_NFT:-/usr/sbin/nft}"
SYSTEMCTL="${CB_SYSTEMCTL:-/usr/bin/systemctl}"

# nothing to watch while the firewall unit itself is not up (the agent cannot be running then: it requires that unit)
"$SYSTEMCTL" is-active --quiet clockbot-firewall.service || exit 0

in_force() {   # the table is there and still ends in the agent's reject rule (nft lists the user as its number)
    local uid pat='skuid "?clockbot-agent"? reject'
    uid="$(id -u clockbot-agent 2>/dev/null)" && pat="skuid (\"?clockbot-agent\"?|$uid) reject"
    "$NFT" list chain inet clockbot agent_out 2>/dev/null | grep -Eq "$pat"
}
in_force && exit 0

echo "clockbot-firewall-watch: the agent's rule is not in force; re-applying" >&2
if "$SYSTEMCTL" restart clockbot-firewall.service && in_force; then
    exit 0
fi
echo "clockbot-firewall-watch: the rule could not be applied; stopping the agent" >&2
"$SYSTEMCTL" stop clockbot-agent.service
exit 1
