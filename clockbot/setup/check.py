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
DOCKER_FILE = "deploy/docker/clockbot.yaml"          # where the Docker install's compose.yml reads it
NEEDS_HEALTH = ("ServiceDown", "SlowResponses")      # the probe rules: a service with no `health` has neither


FALLBACK_NOTE = f"(no ./{DEFAULT_FILE} here: using {DOCKER_FILE})"


def default_file() -> str:
    """The file `check` and `allow` take when none is named: ./clockbot.yaml, else the Docker install's own copy when only
    that one exists (the ops API's `allow` command line names no file)."""
    from pathlib import Path
    if not Path(DEFAULT_FILE).is_file() and Path(DOCKER_FILE).is_file():
        return DOCKER_FILE
    return DEFAULT_FILE


def usage() -> str:
    return (f"usage: python tools/setup.py check [file]   (default ./{DEFAULT_FILE}; run it in Clockbot's Python "
            "environment)")


def impact_warnings(p) -> list:
    """Warnings (never refusals) about app-wide impact lines that wait less than the longest `start_s` of the file.

    An app-wide line is one no service owns; its group is paged on after the line's own `for_s` (when 0, the
    CustomerCheckFailing rule's). A restart Clockbot runs makes the service boot for up to its `start_s`, and a line
    that fails during it would page customers for a normal boot (the P5-6 review, MED-3). The place that decides what
    is app-wide is `clockbot.watch.settings.targets`, so this asks it."""
    from clockbot.watch.settings import APP, targets
    longest = max((s.start_s for s in p.services.values()), default=0)
    if longest <= 0:
        return []
    slow = [sid for sid, s in p.services.items() if s.start_s == longest]
    who = f"service {slow[0]}" + (f" (and {len(slow) - 1} more with the same start_s)" if len(slow) > 1 else "")
    out = []
    for t in targets(p):
        if t.rule != "CustomerCheckFailing" or t.target != APP:
            continue
        for line in t.lines:
            own = line.for_s > 0
            waits = line.for_s if own else t.settings["for_s"]
            if waits >= longest:
                continue
            value = f"{line.value:g}" if isinstance(line.value, float) else str(line.value)
            out.append(f"warning: the app-wide impact line `{line.reading} {line.op} {value}` waits for_s {waits} "
                       f"({'set on the line' if own else 'the CustomerCheckFailing rule, since the line sets none'}), "
                       f"but {who} may take start_s {longest} to start. When Clockbot restarts it, customers could be "
                       f"paged during a normal boot. Set for_s on that line to {longest} or more, or lower start_s "
                       "if the boot is shorter.")
    return out


def render_robots_warnings(p) -> list:
    """Warnings (never refusals) when a Render service's `health:` path is `/robots.txt`.

    Render answers `GET /robots.txt` itself while a free service sleeps without reaching or waking
    the service, so while the app is spun down a sleeping or broken app reads `up` there."""
    from urllib.parse import urlsplit
    out = []
    for sid, s in p.services.items():
        if getattr(s.platform, "kind", None) != "render" or not s.health:
            continue
        if urlsplit(s.health).path == "/robots.txt":
            out.append(f"warning: service {sid} is on Render with health path `/robots.txt`; Render answers "
                       "GET /robots.txt itself while a free service sleeps without reaching the service, so use a "
                       "real app endpoint instead.")
    return out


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


def action_why(p, a) -> str:
    """What stands between this action and `auto`, in words ('' when the verb is unknown)."""
    from clockbot.profile.verbs import CEILING_ACTION_WORDS, CEILING_ASK, CEILING_AUTO, CEILING_SERVICE_WORD, VERBS
    verb = VERBS.get(a.verb)
    if verb is None:
        return ""
    if verb.ceiling == CEILING_SERVICE_WORD:
        word = verb.service_word
        missing = [t for t in a.targets if t in p.services and not getattr(p.services[t], word, False)]
        if missing:
            return f"{'would stop' if a.mode == 'watch' else 'stops'} at ask until {', '.join(missing)} says {word}: true"
        return f"{', '.join(a.targets)} says {word}: true, so it can go up to auto"
    if verb.ceiling == CEILING_ASK:
        return "this verb never goes past ask"
    if verb.ceiling == CEILING_ACTION_WORDS:
        return ("it can go up to auto" if getattr(a, "reversible", False) and a.undo else
                "it needs reversible: true and an undo action to go past ask")
    if verb.ceiling == CEILING_AUTO:
        return "it can go up to auto"
    return ""


def action_lines(p) -> list:
    if not p.actions:
        return ["actions: none (Clockbot looks and pages only)"]
    out = ["action modes, and what each is waiting for:"]
    for aid, a in p.actions.items():
        why = action_why(p, a)
        meaning = {"watch": "watch", "ask": "ask (held for your approval)", "auto": "auto (runs on its own)"}[a.mode]
        out.append(f"  {aid}: {meaning}" + (f"; {why}" if why else ""))
    return out


def main(argv: list, say: Callable[[str], None] = print) -> int:
    if len(argv) > 1 or (argv and argv[0] in ("-h", "--help")):
        say(usage())
        return 0 if argv and argv[0] in ("-h", "--help") else 2
    path = argv[0] if argv else default_file()
    if not argv and path == DOCKER_FILE:
        say(FALLBACK_NOTE)                      # the output below must say which file it is about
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
    warnings = impact_warnings(profile) + render_robots_warnings(profile)
    for w in warnings:
        say(w)
    if warnings:
        say("")
    for line in rule_lines(profile):
        say(line)
    say("")
    for line in action_lines(profile):
        say(line)
    return 0
