"""Load and cross-check a setup file.

Reads one file and nothing else: no network, no environment values (names are only checked for shape), no
Docker. It collects every reason it can before it raises. Proving the file against the live system is
`check`, a later part.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError

from .schema import (
    BUILTIN_READINGS, DISK_READING_RE, ENV_RE, ID_RE, READING_ID_RE, TRUSTED, UNTRUSTED,
    Action, Alerts, App, Condition, Page, Profile, ProfileError, Reading, Reason, Service,
)
from .verbs import (
    CEILING_ACTION_WORDS, CEILING_ASK, CEILING_SERVICE_WORD, COMMON_FIELDS, PLATFORM_KINDS, VERBS,
)

MAX_BYTES = 64 * 1024      # a larger file is refused before it is parsed
MAX_NODES = 5000           # YAML nodes, counted as if every alias were written out
MAX_DEPTH = 32             # nesting of lists and mappings
TOP_KEYS = ("version", "app", "services", "impact", "readings", "alerts", "actions", "runbooks", "page")

_TAG_PREFIX = "tag:yaml.org,2002:"
_MAP_TAG, _SEQ_TAG, _MERGE_TAG = _TAG_PREFIX + "map", _TAG_PREFIX + "seq", _TAG_PREFIX + "merge"


class _Ctx:
    """Collects reasons, looking each one's line up from the YAML node marks."""

    def __init__(self, lines: dict[tuple, int]):
        self.lines = lines
        self.reasons: list[Reason] = []

    def line_of(self, path: tuple) -> int | None:
        for n in range(len(path), -1, -1):
            if path[:n] in self.lines:
                return self.lines[path[:n]]
        return None

    def add(self, path: tuple, message: str, line: int | None = None) -> None:
        self.reasons.append(Reason(".".join(str(p) for p in path), line or self.line_of(path), message))


# ---- reading the file ------------------------------------------------------------------------------
def _read(path: Path) -> bytes:
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_BYTES + 1)
    except OSError as e:
        raise ProfileError([Reason("", None, f"cannot read the setup file: {e.strerror or type(e).__name__}")]) from None
    if len(data) > MAX_BYTES:
        raise ProfileError([Reason("", None, f"the setup file is larger than {MAX_BYTES // 1024} KB; "
                                              "that is the limit for a setup file")])
    return data


def _count_nodes(root: yaml.Node) -> Reason | None:
    """Walk the node graph as a tree (an alias counts every time it is used) and stop at the caps, so an
    alias bomb is refused before anything is expanded."""
    stack: list[tuple[yaml.Node, int]] = [(root, 1)]
    n = 0
    while stack:
        node, depth = stack.pop()
        n += 1
        line = node.start_mark.line + 1
        if n > MAX_NODES:
            return Reason("", line, f"the file has more than {MAX_NODES} YAML nodes (aliases count every time "
                                    "they are used); that is the limit for a setup file")
        if depth > MAX_DEPTH:
            return Reason("", line, f"lists and mappings are nested deeper than {MAX_DEPTH} levels; "
                                    "that is the limit for a setup file")
        if isinstance(node, yaml.MappingNode):
            for k, v in node.value:
                stack.append((k, depth + 1))
                stack.append((v, depth + 1))
        elif isinstance(node, yaml.SequenceNode):
            for item in node.value:
                stack.append((item, depth + 1))
    return None


def _parse(data: bytes) -> tuple[Any, dict[tuple, int], list[Reason]]:
    """YAML -> plain data plus a path -> line map. Safe-loader semantics: no tags beyond the standard
    scalar ones, no merge keys, no duplicate keys; the file is a single document."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        line = data[:e.start].count(b"\n") + 1
        raise ProfileError([Reason("", line, "the file is not valid UTF-8")]) from None
    # The YAML scanner slows down sharply on thousands of nested brackets, so count them first (quotes ignored,
    # which only over-counts) and refuse a file that is far past the nesting limit before it is parsed.
    depth = 0
    for m in re.finditer(r"[\[{\]}]", text):
        depth += 1 if m.group() in "[{" else -1
        if depth > 2 * MAX_DEPTH:
            line = text.count("\n", 0, m.start()) + 1
            raise ProfileError([Reason("", line, f"lists and mappings are nested deeper than {MAX_DEPTH} levels; "
                                                 "that is the limit for a setup file")])
    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.reader.ReaderError as e:
        line = text[:e.position].count("\n") + 1 if isinstance(e.position, int) else None
        raise ProfileError([Reason("", line, "the file holds a character YAML does not allow "
                                             f"(U+{ord(e.character):04X})" if isinstance(e.character, str)
                                             else "the file holds a character YAML does not allow")]) from None
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None) or getattr(e, "context_mark", None)
        what = getattr(e, "problem", None) or "not valid YAML"
        raise ProfileError([Reason("", mark.line + 1 if mark else None, f"not valid YAML: {what}")]) from None
    except RecursionError:
        raise ProfileError([Reason("", None, f"lists and mappings are nested deeper than {MAX_DEPTH} levels; "
                                             "that is the limit for a setup file")]) from None
    if root is None:
        raise ProfileError([Reason("", None, "the file is empty")])
    over = _count_nodes(root)
    if over is not None:
        raise ProfileError([over])
    if not isinstance(root, yaml.MappingNode) or root.tag != _MAP_TAG:
        raise ProfileError([Reason("", root.start_mark.line + 1, "the top level of the file must be a mapping of keys")])

    lines: dict[tuple, int] = {(): 1}
    reasons: list[Reason] = []
    loader = yaml.SafeLoader("")

    def line_of(node: yaml.Node) -> int:
        return node.start_mark.line + 1

    def bad(path: tuple, node_line: int, message: str) -> None:
        reasons.append(Reason(".".join(str(p) for p in path), node_line, message))

    def conv(node: yaml.Node, path: tuple) -> Any:
        if isinstance(node, yaml.ScalarNode):
            if not node.tag.startswith(_TAG_PREFIX):
                bad(path, line_of(node), "YAML tags are not allowed in a setup file")
                return None
            try:
                v = loader.construct_object(node, deep=True)
            except yaml.YAMLError:
                bad(path, line_of(node), "a YAML tag this loader does not read")
                return None
            if v is not None and type(v) not in (str, int, float, bool):
                bad(path, line_of(node), "only text, numbers, true/false and empty values are allowed here")
                return None
            return v
        if isinstance(node, yaml.SequenceNode):
            if node.tag != _SEQ_TAG:
                bad(path, line_of(node), "YAML tags are not allowed in a setup file")
                return None
            out = []
            for i, item in enumerate(node.value):
                lines[path + (i,)] = line_of(item)
                out.append(conv(item, path + (i,)))
            return out
        if node.tag != _MAP_TAG:
            bad(path, line_of(node), "YAML tags are not allowed in a setup file")
            return None
        out_map: dict[str, Any] = {}
        first_line: dict[str, int] = {}
        for k_node, v_node in node.value:
            if not isinstance(k_node, yaml.ScalarNode):
                bad(path, line_of(k_node), "a key must be a plain word")
                continue
            if k_node.tag == _MERGE_TAG:
                bad(path, line_of(k_node), "YAML merge keys (<<) are not allowed in a setup file")
                continue
            key = k_node.value  # the text as written, so a key `on` or `no` stays a word
            if key in first_line:
                if path == ("actions",):
                    msg = f"duplicate action id `{key}` (first one is on line {first_line[key]}); an action id is used once"
                elif path == ("services",):
                    msg = f"duplicate service id `{key}` (first one is on line {first_line[key]}); a service id is used once"
                else:
                    msg = f"duplicate key `{key}` (first one is on line {first_line[key]})"
                bad(path + (key,), line_of(k_node), msg)
                continue
            first_line[key] = line_of(k_node)
            lines[path + (key,)] = line_of(k_node)
            out_map[key] = conv(v_node, path + (key,))
        return out_map

    data_out = conv(root, ())
    return data_out, lines, reasons


# ---- secrets ---------------------------------------------------------------------------------------
_SECRET_KEYS = {"token", "secret", "password", "api_key", "authorization"}
_SECRET_VALUES = [
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{4,}"), "sk-"),
    (re.compile(r"(?<![A-Za-z0-9])ghp_[A-Za-z0-9]{4,}"), "ghp_"),
    (re.compile(r"(?<![A-Za-z0-9])gho_[A-Za-z0-9]{4,}"), "gho_"),
    (re.compile(r"(?<![A-Za-z0-9])xox[bap]-[A-Za-z0-9-]{4,}"), "xox"),
    (re.compile(r"(?<![A-Z0-9])AKIA[0-9A-Z]{16}"), "AKIA"),
    (re.compile(r"-----BEGIN"), "-----BEGIN"),
]
_LONG_TOKEN = re.compile(r"[A-Za-z0-9+/=_-]{32,}")


def _secret_rule(value: str) -> str | None:
    for rx, label in _SECRET_VALUES:
        if rx.search(value):
            return f"it starts like a `{label}` credential"
    if (_LONG_TOKEN.fullmatch(value) and not value.startswith("/") and re.search(r"[0-9]", value)
            and re.search(r"[A-Za-z]", value)):
        return "it is 32 or more characters of base64 or hex"
    return None


def _owner(path: tuple) -> str:
    if len(path) >= 2 and path[0] in ("actions", "services", "readings"):
        return f"{path[1]}: "
    if len(path) >= 2 and path[0] == "runbooks":
        return f"runbook {path[1]}: "
    return ""


def _scan_secrets(data: Any, ctx: _Ctx) -> None:
    """A literal secret anywhere fails the load. The reason names the place and the rule, never the value."""
    stack: list[tuple[Any, tuple]] = [(data, ())]
    while stack:
        node, path = stack.pop()
        if isinstance(node, dict):
            for k, v in node.items():
                p = path + (k,)
                norm = k.lower().replace("-", "_")
                if k.endswith("_env"):
                    if not (isinstance(v, str) and re.fullmatch(ENV_RE, v)):
                        ctx.add(p, f"{_owner(p)}`{k}` must hold the NAME of an environment variable "
                                   "(capital letters, digits and _), never a value")
                    continue
                if norm in _SECRET_KEYS and isinstance(v, (str, int)) and not isinstance(v, bool) and str(v) != "":
                    ctx.add(p, f"{_owner(p)}`{k}` holds a literal; a secret goes in an environment variable, "
                               f"named by a key ending _env (e.g. `{k}_env`)")
                    continue
                stack.append((v, p))
        elif isinstance(node, list):
            for i, v in enumerate(node):
                stack.append((v, path + (i,)))
        elif isinstance(node, str):
            rule = _secret_rule(node)
            if rule:
                ctx.add(path, f"{_owner(path)}this value looks like a secret ({rule}); a secret goes in an "
                              "environment variable, named by a key ending _env")


# ---- shape -----------------------------------------------------------------------------------------
def _pyd_reasons(ctx: _Ctx, base: tuple, exc: ValidationError) -> None:
    for err in exc.errors(include_url=False, include_input=False, include_context=False):
        loc = [str(x) for x in err["loc"]]
        t = err["type"]
        if t in ("union_tag_invalid", "union_tag_not_found"):
            msg = "the platform `kind` is missing or not one of the known kinds"
        else:
            # drop the discriminator tag pydantic puts after `platform`
            if "platform" in loc:
                i = loc.index("platform")
                if i + 1 < len(loc) and loc[i + 1] in PLATFORM_KINDS:
                    del loc[i + 1]
            if t == "missing":
                msg = f"missing required field `{loc[-1]}`"
            elif t == "extra_forbidden":
                msg = f"unknown key `{loc[-1]}`"
            elif t == "value_error":
                msg = err["msg"].removeprefix("Value error, ")
            else:
                msg = err["msg"]
        p = base + tuple(int(x) if x.isdigit() else x for x in loc)
        ctx.add(p, _owner(p) + msg)


def _build(ctx: _Ctx, model: type[BaseModel], raw: Any, path: tuple):
    if not isinstance(raw, dict):
        ctx.add(path, f"{_owner(path)}must be a mapping of keys")
        return None
    try:
        return model.model_validate(raw)
    except ValidationError as e:
        _pyd_reasons(ctx, path, e)
        return None


def _section_map(ctx: _Ctx, raw: Any, name: str, model: type[BaseModel], id_re: str, what: str):
    """Validate a mapping of id -> model. Returns (valid objects, ids that were declared but failed)."""
    ok: dict[str, Any] = {}
    failed: set[str] = set()
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        ctx.add((name,), f"`{name}` must be a mapping of {what} id to its settings")
        return ok, failed
    for key, val in raw.items():
        if not re.fullmatch(id_re, key):
            ctx.add((name, key), f"{what} id `{key}` must be letters, digits, `_` or `-` (starting with a letter)"
                    if id_re == ID_RE else f"{what} id `{key}` is not a valid name")
            failed.add(key)
            continue
        obj = _build(ctx, model, val, (name, key))
        if obj is None:
            failed.add(key)
        else:
            ok[key] = obj
    return ok, failed


# ---- cross-checks (contract section 7 and the verb table) ------------------------------------------
def _cross_check(ctx: _Ctx, services: dict[str, Service], failed_services: set[str], readings: dict[str, Reading],
                 failed_readings: set[str],
                 actions: dict[str, Action], failed_actions: set[str], impact: list[Condition],
                 runbooks: dict[str, list[str]], alerts: Alerts | None, file_path: Path) -> None:
    known_services = set(services) | failed_services
    known_actions = set(actions) | failed_actions

    def resolve(name: str) -> tuple[str, str] | None:
        """(trust, kind) of a named reading, or None when no such reading exists."""
        if name in readings:
            r = readings[name]
            return r.trust, r.kind
        if name in failed_readings:
            return TRUSTED, "declared"  # its own reasons are reported; do not pile on
        svc, _, tail = name.partition(".")
        if svc in known_services and tail in BUILTIN_READINGS:
            return TRUSTED, "built-in"
        if DISK_READING_RE.match(name):
            return TRUSTED, "host"
        return None

    def not_a_reading(name: str) -> str:
        return (f"`{name}`, which is not a reading: use `<service>.<built-in>` (" + ", ".join(BUILTIN_READINGS)
                + "), `disk.<path>.used_ratio` or a name declared under `readings`")

    # services
    in_sandbox = file_path.resolve().parent.name == "sandbox"
    for sid, svc in services.items():
        for i, dep in enumerate(svc.depends_on):
            if dep == sid:
                ctx.add(("services", sid, "depends_on", i), f"{sid}: depends_on names itself")
            elif dep not in known_services:
                ctx.add(("services", sid, "depends_on", i), f"{sid}: depends_on names `{dep}`, which is not a declared service")
        if svc.stateless and svc.stateful:
            ctx.add(("services", sid, "stateless"), f"{sid}: `stateless: true` and `stateful: true` contradict each other")
        if svc.platform.kind == "demo" and not in_sandbox:
            ctx.add(("services", sid, "platform", "kind"),
                    f"{sid}: platform kind demo is only allowed in a file under sandbox/ "
                    "(it must never be pointed at a real app)")

    # declared readings
    for rid, r in readings.items():
        head, _, tail = rid.partition(".")
        if (head in known_services and tail in BUILTIN_READINGS) or head == "disk":
            ctx.add(("readings", rid), f"{rid}: this name belongs to a built-in reading; pick another name")
        if r.service is not None and r.service not in known_services:
            ctx.add(("readings", rid, "service"), f"{rid}: service `{r.service}` is not a declared service")

    # impact
    for i, c in enumerate(impact):
        if resolve(c.reading) is None:
            ctx.add(("impact", i, "reading"), f"impact: `reading` names {not_a_reading(c.reading)}")

    # actions
    for aid, act in actions.items():
        verb = VERBS.get(act.verb)
        if verb is None:
            ctx.add(("actions", aid, "verb"), f"{aid}: unknown verb `{act.verb}`; the closed list is "
                    + ", ".join(VERBS) + " (a setup file cannot add a verb)")
            continue
        given = act.model_fields_set
        for f in sorted(given - set(COMMON_FIELDS) - set(verb.allowed)):
            ctx.add(("actions", aid, f), f"{aid}: field `{f}` is not allowed on verb {verb.name}")
        for f in verb.required:
            if f not in given:
                ctx.add(("actions", aid), f"{aid}: verb {verb.name} needs `{f}`" + (
                    " (the most replicas it may set)" if f == "max_replicas" else ""))
        for group in verb.one_of:
            have = [f for f in group if f in given]
            if not have:
                ctx.add(("actions", aid), f"{aid}: verb {verb.name} needs one of " + " or ".join(f"`{f}`" for f in group))
            elif len(have) > 1:
                ctx.add(("actions", aid, have[1]), f"{aid}: set only one of " + " and ".join(f"`{f}`" for f in group))
        if verb.needs_targets and not act.targets:
            ctx.add(("actions", aid, "targets"), f"{aid}: verb {verb.name} needs at least one service in `targets`")

        # targets: declared, and on a platform this verb can run on
        for i, t in enumerate(act.targets):
            if t not in known_services:
                ctx.add(("actions", aid, "targets", i), f"{aid}: target `{t}` is not a declared service")
                continue
            svc = services.get(t)
            if svc is not None and verb.platforms is not None and svc.platform.kind not in verb.platforms:
                ctx.add(("actions", aid, "targets", i),
                        f"{aid}: verb {verb.name} does not run on platform kind {svc.platform.kind} (service {t}); "
                        "it runs on " + ", ".join(sorted(verb.platforms)))

        # `when`: at least one, TRUSTED readings only, a log count never alone
        if verb.needs_when and not act.when:
            ctx.add(("actions", aid, "when"), f"{aid}: verb {verb.name} needs at least one `when` check on a TRUSTED reading")
        kinds_seen: list[str] = []
        for i, c in enumerate(act.when):
            res = resolve(c.reading)
            if res is None:
                ctx.add(("actions", aid, "when", i, "reading"), f"{aid}: `when` reads {not_a_reading(c.reading)}")
                continue
            trust, kind = res
            if trust == UNTRUSTED:
                ctx.add(("actions", aid, "when", i, "reading"),
                        f"{aid}: `when` reads `{c.reading}`, an UNTRUSTED reading (kind {kind}); "
                        "a `when` may read TRUSTED readings only")
            kinds_seen.append(kind)
        if kinds_seen and all(k == "log_count" for k in kinds_seen):
            ctx.add(("actions", aid, "when"),
                    f"{aid}: a log count is never the only input of a `when`; add a probe, runtime or promql reading")

        # undo
        if act.undo is not None and act.undo not in known_actions:
            ctx.add(("actions", aid, "undo"), f"{aid}: undo names `{act.undo}`, which is not a declared action")
        if act.reversible and act.irreversible:
            ctx.add(("actions", aid, "irreversible"), f"{aid}: `reversible: true` and `irreversible: true` contradict each other")

        # the verb's own fields
        # ceiling: a mode above it fails the load and names the missing word
        if act.mode == "auto":
            if verb.ceiling == CEILING_ASK:
                ctx.add(("actions", aid, "mode"), f"{aid}: mode auto is refused: {verb.name} never passes `ask`")
            elif verb.ceiling == CEILING_SERVICE_WORD:
                for t in act.targets:
                    svc = services.get(t)
                    if svc is not None and not getattr(svc, verb.service_word):
                        ctx.add(("actions", aid, "mode"), f"{aid}: mode auto needs `{verb.service_word}: true` on service {t}")
            elif verb.ceiling == CEILING_ACTION_WORDS:
                if act.irreversible:
                    ctx.add(("actions", aid, "mode"),
                            f"{aid}: `irreversible: true` never runs without a human; mode auto is refused (use ask)")
                else:
                    if not act.reversible:
                        ctx.add(("actions", aid, "mode"), f"{aid}: mode auto needs `reversible: true`")
                    if act.undo is None:
                        ctx.add(("actions", aid, "mode"), f"{aid}: mode auto needs `undo` (naming a declared action that reverses it)")

    # runbooks
    for name, lst in runbooks.items():
        for i, a in enumerate(lst):
            if a not in known_actions:
                ctx.add(("runbooks", name, i), f"runbook {name}: names `{a}`, which is not a declared action")

    # alert sources
    if alerts is not None:
        seen: dict[str, int] = {}
        for i, s in enumerate(alerts.sources):
            if s.id in seen:
                ctx.add(("alerts", "sources", i, "id"), f"alerts: source id `{s.id}` is used twice")
            seen[s.id] = i


# ---- the entry point -------------------------------------------------------------------------------
def load(path: str | Path) -> Profile:
    """Read, validate and cross-check one setup file. Raises ProfileError carrying every reason found."""
    p = Path(path)
    data = _read(p)
    raw, lines, parse_reasons = _parse(data)
    ctx = _Ctx(lines)
    ctx.reasons.extend(parse_reasons)

    _scan_secrets(raw, ctx)
    for k in raw:
        if k not in TOP_KEYS:
            ctx.add((k,), f"unknown top-level key `{k}`; the keys are " + ", ".join(TOP_KEYS))

    # version
    if "version" not in raw:
        ctx.add((), "missing required key `version` (this loader reads `version: 1`)")
    elif raw["version"] != 1 or isinstance(raw["version"], bool):
        ctx.add(("version",), "version must be 1 (the only schema this loader reads)")

    app = _build(ctx, App, raw["app"], ("app",)) if "app" in raw else None
    if "app" not in raw:
        ctx.add((), "missing required key `app` (at least `app: {name: ...}`)")

    if "services" not in raw:
        ctx.add((), "missing required key `services`")
    services, failed_services = _section_map(ctx, raw.get("services"), "services", Service, ID_RE, "service")
    if "services" in raw and not services and not failed_services:
        ctx.add(("services",), "declare at least one service")

    readings, failed_readings = _section_map(ctx, raw.get("readings"), "readings", Reading, READING_ID_RE, "reading")
    actions, failed_actions = _section_map(ctx, raw.get("actions"), "actions", Action, ID_RE, "action")

    impact: list[Condition] = []
    if raw.get("impact") is not None:
        if not isinstance(raw["impact"], list):
            ctx.add(("impact",), "`impact` must be a list of reading checks")
        else:
            for i, item in enumerate(raw["impact"]):
                c = _build(ctx, Condition, item, ("impact", i))
                if c is not None:
                    impact.append(c)

    alerts = _build(ctx, Alerts, raw["alerts"], ("alerts",)) if raw.get("alerts") is not None else Alerts()

    runbooks: dict[str, list[str]] = {}
    rb_raw = raw.get("runbooks")
    if rb_raw is not None:
        if not isinstance(rb_raw, dict):
            ctx.add(("runbooks",), "`runbooks` must be a mapping of alert name to a list of action ids")
        else:
            for name, lst in rb_raw.items():
                if not (1 <= len(name) <= 128):
                    ctx.add(("runbooks", name), "an alert name is 1 to 128 characters")
                elif not isinstance(lst, list) or not lst or not all(isinstance(a, str) for a in lst):
                    ctx.add(("runbooks", name), f"runbook {name}: must be a non-empty list of action ids")
                else:
                    runbooks[name] = list(lst)

    page = _build(ctx, Page, raw["page"], ("page",)) if raw.get("page") is not None else None

    _cross_check(ctx, services, failed_services, readings, failed_readings, actions, failed_actions, impact, runbooks, alerts, p)

    if ctx.reasons:
        order = sorted(range(len(ctx.reasons)), key=lambda i: (ctx.reasons[i].line or 0, i))
        raise ProfileError([ctx.reasons[i] for i in order])
    assert app is not None
    return Profile(
        version=1, app=app, services=services, impact=impact, readings=readings, alerts=alerts,
        actions=actions, runbooks=runbooks, page=page, sha256=hashlib.sha256(data).hexdigest(),
    )
