"""`python -m clockbot.profile <file>`: check a setup file.

Prints each reason as `<path> line <n>: <message>` and exits 1, or prints a one-screen summary and exits 0.
"""
from __future__ import annotations

import sys

from .load import load
from .schema import Profile, ProfileError


def summary(p: Profile, name: str) -> str:
    out = [f"{name}: OK  (sha256 {p.sha256[:12]})", f"app: {p.app.name}  hold_s {p.app.hold_s}"]
    out.append(f"services ({len(p.services)}):")
    for sid, s in p.services.items():
        words = [w for w, on in (("stateless", s.stateless), ("stateful", s.stateful), ("rollback_safe", s.rollback_safe)) if on]
        bits = [s.platform.kind, f"health {s.health}" if s.health else "no health url"]
        if s.depends_on:
            bits.append("depends_on " + ",".join(s.depends_on))
        out.append(f"  {sid}: " + "  ".join(bits + words))
    out.append(f"actions ({len(p.actions)}):")
    for aid, a in p.actions.items():
        budget = f"  budget {a.budget}" if a.budget else ""
        out.append(f"  {aid}: {a.verb} -> {','.join(a.targets) or '-'}  mode {a.mode}{budget}")
    if p.runbooks:
        out.append(f"runbooks ({len(p.runbooks)}):")
        for alert, lst in p.runbooks.items():
            out.append(f"  {alert}: " + ", ".join(lst))
    else:
        out.append("runbooks: none (each service's own runbook is generated from its actions)")
    out.append("alert sources: " + ", ".join(
        f"{s.id} ({s.kind}" + (f", rules {s.rules}" if s.kind == "builtin" else "") + ")" for s in p.alerts.sources))
    out.append("page: " + (p.page.kind if p.page else "not declared"))
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] in ("-h", "--help"):
        print("usage: python -m clockbot.profile <setup-file>")
        return 2
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    try:
        profile = load(args[0])
    except ProfileError as e:
        for r in e.reasons:
            print(r)
        return 1
    print(summary(profile, args[0]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
