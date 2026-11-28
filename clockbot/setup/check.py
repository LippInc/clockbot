"""`python tools/setup.py check [file]`: prove a setup file loads, then say what it switches on.

It runs the same check as `python -m clockbot.profile` (the loader's own summary, the loader's own reasons) and adds
two lists the summary leaves out: which of Clockbot's built-in alert rules cover each service, and each action's mode
and why it is there. Unlike `init`, this runs in Clockbot's own Python environment (it needs the loader, which needs
pydantic and PyYAML). It reads one file and writes nothing.
"""
from __future__ import annotations

import sys
from typing import Callable

DEFAULT_FILE = "clockbot.yaml"
NEEDS_HEALTH = ("ServiceDown", "SlowResponses")      # the probe rules: a service with no `health` has neither


def usage() -> str:
    return (f"usage: python tools/setup.py check [file]   (default ./{DEFAULT_FILE}; run it in Clockbot's Python "
            "environment)")


def rule_lines(p) -> list:
    from clockbot.profile.rules import RULES, effective_settings
    builtin = next((s for s in p.alerts.sources if s.kind == "builtin"), None)
    if builtin is None or builtin.rules == "off":
        return ["built-in alert rules: off" + ("" if builtin else " (the file has no builtin alert source)")]
    out = ["built-in alert rules, per service (from Clockbot's own table; a rule can only fire when the platform or the "
           "probe gives it something to watch):"]
    for sid, s in p.services.items():
        on, missing = [], []
        for rule, spec in RULES.items():
            if "service" not in spec["where"]:
                continue
            settings = effective_settings(p, rule, sid)
            if settings is None:
                continue
            if rule in NEEDS_HEALTH and not s.health:
                missing.append(rule)
                continue
            on.append(rule + (" (" + ", ".join(f"{k} {v}" for k, v in settings.items()) + ")" if settings else ""))
        line = f"  {sid}: " + (", ".join(on) if on else "none")
        if missing:
            line += (f"; {' and '.join(missing)} {'needs' if len(missing) == 1 else 'need'} a health URL "
                     "(this service has none)")
        out.append(line)
    app_wide = [rule for rule, spec in RULES.items()
                if "service" not in spec["where"] and effective_settings(p, rule) is not None]
    if app_wide:
        out.append("  app-wide: " + ", ".join(app_wide) + " (whether each can fire depends on the impact lines, "
                   "disks and probes in the file)")
    return out


def action_lines(p) -> list:
    from clockbot.profile.verbs import CEILING_ACTION_WORDS, CEILING_ASK, CEILING_AUTO, CEILING_SERVICE_WORD, VERBS
    if not p.actions:
        return ["actions: none (Clockbot looks and pages only)"]
    out = ["action modes, and what each is waiting for:"]
    for aid, a in p.actions.items():
        verb = VERBS.get(a.verb)
        why = ""
        if verb is not None:
            if verb.ceiling == CEILING_SERVICE_WORD:
                word = verb.service_word
                missing = [t for t in a.targets if t in p.services and not getattr(p.services[t], word, False)]
                if missing:
                    why = f"{'would stop' if a.mode == 'watch' else 'stops'} at ask until {', '.join(missing)} says {word}: true"
                else:
                    why = f"{', '.join(a.targets)} says {word}: true, so it can go up to auto"
            elif verb.ceiling == CEILING_ASK:
                why = "this verb never goes past ask"
            elif verb.ceiling == CEILING_ACTION_WORDS:
                why = ("it can go up to auto" if getattr(a, "reversible", False) and a.undo else
                       "it needs reversible: true and an undo action to go past ask")
            elif verb.ceiling == CEILING_AUTO:
                why = "it can go up to auto"
        meaning = {"watch": "watch", "ask": "ask (held for your approval)", "auto": "auto (runs on its own)"}[a.mode]
        out.append(f"  {aid}: {meaning}" + (f"; {why}" if why else ""))
    return out


def main(argv: list, say: Callable[[str], None] = print) -> int:
    if len(argv) > 1 or (argv and argv[0] in ("-h", "--help")):
        say(usage())
        return 0 if argv and argv[0] in ("-h", "--help") else 2
    path = argv[0] if argv else DEFAULT_FILE
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    from clockbot.profile import ProfileError, load
    from clockbot.profile.__main__ import summary
    try:
        profile = load(path)
    except ProfileError as e:
        for r in e.reasons:
            say(str(r))
        return 1
    say(summary(profile, path))
    say("")
    for line in rule_lines(profile):
        say(line)
    say("")
    for line in action_lines(profile):
        say(line)
    return 0
