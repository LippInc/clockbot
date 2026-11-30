"""Everything a setup file's generated output is made of, as text: the one helper behind the G12 byte-identity test of the
`start` verb (`test_start_g12.py`).

`render_all(path)` loads a setup file and returns, by name, the agent's prompt (system text and tool list), the generated
runbook of every built-in alert on every service, the sudoers lines and the socket-proxy config. The baseline file
`tests/fixtures/start_g12/baseline_26221cc.json` was made by running this same function on commit 26221cc (main before the
start verb); the test compares what the code renders now against it, byte for byte. It uses only calls that exist at 26221cc.
"""
from __future__ import annotations

import json
from pathlib import Path


def render_all(path: Path) -> dict[str, str]:
    from clockbot.agent import prompt
    from clockbot.agent.appview import AppView
    from clockbot.drivers.dockguard import render_proxy_config
    from clockbot.drivers.sudoers import render_sudoers
    from clockbot.opsapi.agentview import profile_view
    from clockbot.profile import load
    from clockbot.profile.rules import RULES

    profile = load(path)
    out: dict[str, str] = {}
    view = AppView(json.loads(json.dumps(profile_view(profile))))
    out["prompt.system"] = prompt.render_system(view)
    out["prompt.tools"] = json.dumps(prompt.render_tools(view), sort_keys=True, indent=1)
    out["verb_order"] = json.dumps(view.verb_order)
    out["offered_keys"] = json.dumps(profile.offered_keys())
    runbooks = {}
    for alert in sorted(RULES):
        for sid in profile.services:
            runbooks[f"{alert}/{sid}"] = profile.runbook_entries(alert, sid)
            runbooks[f"{alert}/{sid}/view"] = view.runbook_for(alert, sid) if hasattr(view, "runbook_for") else None
    out["runbooks"] = json.dumps(runbooks, sort_keys=True, indent=1)
    out["sudoers"] = render_sudoers(profile, "clockbot")
    out["dockguard"] = render_proxy_config(profile)
    return out


if __name__ == "__main__":
    import sys
    print(json.dumps({Path(p).stem: render_all(Path(p)) for p in sys.argv[1:]}, sort_keys=True, indent=1))
