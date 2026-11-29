"""`python tools/setup.py allow <action id> <ask|auto|watch>`: change one action's `mode:` in the setup file.

The ops API tells an owner to run exactly this when it refuses an action in watch mode. The command

* edits only that action's `mode:` (every other byte of the file stays: comments, key order, quoting, line endings);
* runs the loader's full check on the edited text before it writes, and writes nothing if the loader refuses;
* shows the owner what changes, and writes only after a yes (`--yes` is the yes);
* then prints the one step that makes the running ops API take the new file.

Like `check`, it needs Clockbot's own Python environment (the loader needs pydantic and PyYAML).
"""
from __future__ import annotations

import re
import sys
import tempfile
from pathlib import Path
from typing import Callable, NamedTuple, Optional

from clockbot.setup.shellword import QUOTE_NOTE, powershell_expands, shell_word

MODES = ("watch", "ask", "auto")

# What each verb does, in words an owner reads. The verb list is closed (clockbot/profile/verbs.py).
VERB_WORDS = {
    "restart": "restart the service (stop it, start it again)",
    "rollback": "roll the service back to its previous release",
    "scale": "change how many copies of the service run",
    "set_switch": "flip a switch your setup file defines (a call or a command you wrote)",
    "compress_logs": "compress old log files in a folder to free disk space",
    "run_action": "run a call or a command your setup file defines",
    "page": "send a page to a person",
}
MODE_WORDS = {
    "watch": "Clockbot looks and pages; it never runs this action.",
    "ask": "Clockbot may propose this action, and it runs only after you approve it.",
    "auto": "Clockbot runs this action on its own when the file's checks for it pass.",
}

USAGE = ("usage: python tools/setup.py allow <action id> <ask|auto|watch> [--file <path>] [--yes] [-p <project>]\n"
         "  changes that one action's `mode:` in the setup file (default ./clockbot.yaml, else "
         "deploy/docker/clockbot.yaml) after showing you the change and asking; --yes skips the question;\n"
         "  -p <project> (--project) is for a Docker install that runs under its own Compose project name: the recreate "
         "line it prints then carries `-p <project>`")

COMPOSE_STEP = "up -d --force-recreate proxyconf sockproxy opsapi"
PROJECT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")        # what Compose accepts as a project name (the same rule as tools/setup.py)
BAD_PROJECT = ("-p/--project needs one Compose project name (lowercase letters, digits, - and _, starting with a letter "
               "or digit)")


class CannotEdit(Exception):
    """The file is valid, but this action's `mode` is written in a way that cannot be changed without guessing."""


class Edit(NamedTuple):
    text: str          # the whole edited text
    old: str           # the text that was replaced ("" when a `mode:` line was added)
    new: str           # the text that went in


# ---- finding the one spot ----------------------------------------------------------------------------
def _pair(mapping, key: str):
    import yaml
    for k, v in mapping.value:
        if isinstance(k, yaml.ScalarNode) and k.value == key:
            return k, v
    return None


def _shared(root) -> set:
    """The ids of nodes the YAML graph reaches more than once (an alias points at them): an edit to one is an edit to all."""
    import yaml
    seen, shared, stack = set(), set(), [root]
    while stack:
        n = stack.pop()
        if id(n) in seen:
            shared.add(id(n))
            continue
        seen.add(id(n))
        if isinstance(n, yaml.MappingNode):
            for k, v in n.value:
                stack += [k, v]
        elif isinstance(n, yaml.SequenceNode):
            stack += list(n.value)
    return shared


def edit_mode(text: str, action_id: str, new_mode: str) -> Edit:
    """The text with `action_id`'s mode set to `new_mode`, and nothing else touched. Raises CannotEdit when the
    action's mode is written in a way this cannot change safely (an anchor, a tag, a block scalar)."""
    import yaml
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    actions = _pair(root, "actions")
    action = _pair(actions[1], action_id) if actions and isinstance(actions[1], yaml.MappingNode) else None
    if action is None or not isinstance(action[1], yaml.MappingNode):
        raise CannotEdit(f"`{action_id}` is not written as a mapping under `actions:` that this can edit")
    key_node, body = action
    line = key_node.start_mark.line + 1
    shared = _shared(root)
    if id(body) in shared:
        raise CannotEdit(f"line {line}: `{action_id}` is used through a YAML alias (*name), so an edit here would "
                         "change another place too; change its `mode:` by hand")
    found = _pair(body, "mode")
    if found is not None:
        _, value = found
        if not isinstance(value, yaml.ScalarNode) or id(value) in shared:
            raise CannotEdit(f"line {value.start_mark.line + 1}: the `mode:` of `{action_id}` is shared through a YAML "
                             "alias (*name); change it by hand")
        a, b = value.start_mark.index, value.end_mark.index
        old = text[a:b]
        m = re.fullmatch(r"(?P<q>[\"']?)(?P<w>watch|ask|auto)(?P=q)", old)
        if m is None:
            raise CannotEdit(f"line {value.start_mark.line + 1}: the `mode:` of `{action_id}` is written in a way "
                             "this cannot change safely; change it by hand")
        new = m.group("q") + new_mode + m.group("q")
        return Edit(text[:a] + new + text[b:], old, new)
    # no `mode:` line: the action is in the default, watch; add one
    nl = "\r\n" if "\r\n" in text else "\n"
    pairs = body.value
    # An alias is the anchored node itself, so its marks point into ANOTHER action's text: a `mode:` placed from them would
    # land in that action. Refuse, by name, before any position is taken from such a node.
    def no_alias(what: str) -> CannotEdit:
        return CannotEdit(f"line {line}: the last value of `{action_id}` {what} a YAML alias (*name), so the place for a "
                          f"new `mode:` line is not in this action's own text; add `mode: {new_mode}` by hand")

    if id(pairs[-1][1]) in shared:
        raise no_alias("is")
    if body.flow_style:
        at = pairs[-1][1].end_mark.index                 # just after the last value: a comment before the } stays after it
        add = f", mode: {new_mode}"
        return Edit(text[:at] + add + text[at:], "", add)
    indent = " " * pairs[0][0].start_mark.column
    # The line that ends the last value is the line of its last scalar (a flow list or mapping ends at its own bracket).
    # The end mark of a block list or mapping is the NEXT token, after any comments, so it is not used.
    node = pairs[-1][1]
    while not isinstance(node, yaml.ScalarNode) and not node.flow_style and node.value:
        last = node.value[-1]
        node = last[1] if isinstance(node, yaml.MappingNode) else last
        if id(node) in shared:
            raise no_alias("holds")
    at = node.end_mark.index
    if node.end_mark.column != 0:                        # inside a line: go to the line's end, comment and all
        nxt = text.find("\n", at)
        if nxt == -1:
            text = text + nl
            at = len(text)
        else:
            at = nxt + 1
    add = f"{indent}mode: {new_mode}{nl}"
    return Edit(text[:at] + add + text[at:], "", add)


# ---- the loader's check on a text --------------------------------------------------------------------
def load_text(data: bytes, name: str):
    """(profile, None) or (None, reasons): the loader reads a path, so the bytes go to a temp file of the same name
    inside a folder of the same name as the real one (the loader's sandbox rule looks at that folder's name)."""
    from clockbot.profile import ProfileError, load
    with tempfile.TemporaryDirectory(prefix="clockbot-allow-") as d:
        real = Path(name)
        p = Path(d) / real.parent.name / real.name
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(data)
        try:
            return load(p), None
        except ProfileError as e:
            return None, list(e.reasons)


def _same_but(old, new, aid: str, mode: str) -> Optional[str]:
    """Why the new profile is not the old one with only `aid`'s mode changed, or None."""
    a, b = old.model_dump(mode="json"), new.model_dump(mode="json")
    a.pop("sha256", None), b.pop("sha256", None)
    a["actions"][aid]["mode"] = mode
    if a != b:
        return "the edited file differs from the old one in more than the one mode"
    return None


# ---- what to tell the owner --------------------------------------------------------------------------
def _short(text: str) -> str:
    return text if len(text) <= 64 and text.isprintable() else "(that text)"


def describe(profile, aid: str, old_mode: str, new_mode: str, shown_path: str) -> list:
    from clockbot.setup.check import action_why
    a = profile.actions[aid]
    touches = []
    for t in a.targets:
        s = profile.services.get(t)
        where = ""
        if s is not None:
            project = getattr(s.platform, "project", None)
            where = f" ({s.platform.kind}" + (f", project {project}" if project else "") + ")"
        touches.append(t + where)
    why = action_why(profile, a)
    out = [f"In {shown_path}:",
           f"  action        {aid}",
           f"  what it does  {VERB_WORDS.get(a.verb, a.verb)}",
           f"  can touch     {', '.join(touches) if touches else 'no service of yours (it calls or runs what the file defines)'}",
           f"  mode          {old_mode} -> {new_mode}",
           f"  {new_mode:<5} means  {MODE_WORDS[new_mode]}"]
    if why and new_mode != "watch":
        if why.startswith("stops at ask until "):          # the mode is ask now: what is missing is what auto needs
            why = "it cannot go to auto until " + why[len("stops at ask until "):]
        out.append(f"  note          {why}")
    return out


def is_docker_install(path: Path) -> bool:
    """The setup file sits beside the Docker install's compose.yml (the one with the `proxyconf` service)."""
    compose = path.resolve().parent / "compose.yml"
    try:
        return compose.is_file() and "proxyconf" in compose.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def reload_step(path: Path, project: Optional[str] = None) -> list:
    """The one step that makes the running ops API read the file again; `-p <project>` is there when the install has its own."""
    if is_docker_install(path):
        shown = (path.parent / "compose.yml").as_posix()
        named = f" -p {project}" if project else ""
        lines = [f"To make the running ops API take it, run:   docker compose -f {shell_word(shown)}{named} {COMPOSE_STEP}"]
        if powershell_expands(shown):
            lines.append(QUOTE_NOTE)
        lines.append("(from the Clockbot folder; that re-renders the proxy rule from the file and reloads it, as step 5 of "
                     "deploy/docker/README.md says)")
        return lines
    return ["To make the running ops API take it, either POST /v1/reload with your approval token, for example",
            '    curl -X POST -H "X-Approval-Token: <your CLOCKBOT_APPROVAL_TOKEN>" http://<ops API host>:7000/v1/reload',
            "  (it answers busy while a job is running: run it again), or restart the ops API."]


# ---- the command -------------------------------------------------------------------------------------
def _parse(argv: list):
    pos, file, yes, project = [], None, False, None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--yes", "-y"):
            yes = True
        elif a in ("-p", "--project"):
            if project is not None:
                return None, f"{BAD_PROJECT}; it was given twice"
            i += 1
            project = argv[i] if i < len(argv) else ""
            if not PROJECT_NAME.fullmatch(project):
                return None, BAD_PROJECT
        elif a == "--file":
            if i + 1 >= len(argv):
                return None, "--file needs a path"
            i += 1
            file = argv[i]
        elif a.startswith("--file="):
            file = a[len("--file="):]
        elif a.startswith("-") and a != "-":
            return None, f"unknown option {_short(a)!r}"
        else:
            pos.append(a)
        i += 1
    if len(pos) != 2:
        return None, "an action id and a mode (ask, auto or watch) are needed" if len(pos) < 2 else \
            f"too many arguments (the extra one: {_short(pos[2])!r})"
    return (pos[0], pos[1], file, yes, project), None


def main(argv: list, say: Callable[[str], None] = print, ask: Callable[[str], str] = input) -> int:
    if argv and argv[0] in ("-h", "--help"):
        say(USAGE)
        return 0
    parsed, err = _parse(argv)
    if parsed is None:
        say(f"allow: {err}\n{USAGE}")
        return 2
    aid, mode, file, yes, project = parsed
    if mode not in MODES:
        say(f"allow: `{_short(mode)}` is not a mode; the modes are watch, ask and auto. Nothing was changed.\n{USAGE}")
        return 2
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    from clockbot.setup.check import DOCKER_FILE, FALLBACK_NOTE, default_file
    path = Path(file) if file else Path(default_file())
    if not file and path.as_posix() == DOCKER_FILE:
        say(FALLBACK_NOTE)                      # every message below must be about a file the owner can identify
    shown = str(path)
    if project and not is_docker_install(path):
        say(f"allow: -p/--project names the Docker install's Compose project, and {shown} does not sit beside that install's "
            "compose.yml. Nothing was changed.")
        return 2
    try:
        data = path.read_bytes()
    except OSError as e:
        say(f"allow: cannot read {shown}: {e.strerror or type(e).__name__}. Nothing was changed. "
            "(--file <path> names the setup file.)")
        return 2
    profile, reasons = load_text(data, str(path.resolve()))
    if profile is None:
        say(f"allow: {shown} does not load as it is, so nothing was changed. The loader says:")
        for r in reasons:
            say(f"  {r}")
        return 1
    if aid not in profile.actions:
        names = ", ".join(f"{k} ({v.verb}, {v.mode})" for k, v in profile.actions.items()) or "none"
        say(f"allow: `{_short(aid)}` is not an action in {shown}. The declared actions: {names}. Nothing was changed.")
        return 2
    old_mode = profile.actions[aid].mode
    if old_mode == mode:
        say(f"allow: {aid} is already {mode} in {shown}; nothing to change.")
        return 0
    try:
        bom = data.startswith(b"\xef\xbb\xbf")
        text = data[3:].decode("utf-8") if bom else data.decode("utf-8")
        edit = edit_mode(text, aid, mode)
    except CannotEdit as e:
        say(f"allow: {e}. Nothing was changed.")
        return 2
    added = edit.old == ""                               # a `mode:` line was added, not a word replaced
    cannot_add = (f"allow cannot add a mode: line to {_short(aid)} safely; add `mode: {mode}` by hand. "
                  "Nothing was changed.")
    if added:
        import yaml
        try:
            yaml.safe_load(edit.text)
        except yaml.YAMLError:
            say("allow: " + cannot_add)
            return 2
    new_data = (b"\xef\xbb\xbf" if bom else b"") + edit.text.encode("utf-8")
    new_profile, reasons = load_text(new_data, str(path.resolve()))
    if new_profile is None:
        say(f"allow: the loader refuses {aid} at {mode}, so nothing was written. Its reasons:")
        for r in reasons:
            say(f"  {r}")
        return 1
    problem = (None if new_profile.actions[aid].mode == mode else f"the edited file reads {aid} as "
               f"{new_profile.actions[aid].mode}") or _same_but(profile, new_profile, aid, mode)
    if problem and added:
        say("allow: " + cannot_add)
        return 2
    if problem:
        say(f"allow: {problem}, so nothing was written (this is a bug in allow; edit `mode:` by hand).")
        return 1
    for line in describe(new_profile, aid, old_mode, mode, shown):
        say(line)
    if not yes:
        try:
            answer = ask(f"Write this change to {shown}? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer not in ("y", "yes"):
            say("Nothing was written." + ("" if answer else " (No answer was given; --yes answers for you.)"))
            return 1
    try:
        if path.read_bytes() != data:
            say(f"allow: {shown} changed while it waited for your answer, so nothing was written. Run the command again.")
            return 1
        path.write_bytes(new_data)       # in place, so a Docker bind mount of this one file keeps seeing it
    except OSError as e:
        say(f"allow: could not write {shown}: {e.strerror or type(e).__name__}. Nothing was changed.")
        return 2
    say(f"Wrote {shown}: {aid} is now {mode}.")
    for line in reload_step(path, project):
        say(line)
    return 0
