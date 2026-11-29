"""Load and cross-check a setup file.

Reads one file and nothing else: no network, no environment values (names are only checked for shape), no
Docker. It collects every reason it can before it raises. Proving the file against the live system is
`check`, a later part.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError

from .ownertext import owner_text_problem, plain_text_problem
from .params import value_problem
from .schema import (
    COMPILE_BUDGET_S, CREDENTIAL_KINDS, _budget,
    ALERT_KINDS, DISK_READING_RE, ENV_RE, ID_RE, RANGES, READING_ID_RE, READING_TRUST, SERVICE_READINGS, TRUSTED,
    OFFERED_KEY_CAP, UNTRUSTED, Action, Alerts, App, Condition, Page, default_unit, offered_keys_of, Profile, ProfileError, Prometheus, Reading, Reason, Service, echo,
    range_message, secret_rule, path_part,
    PARAM_TOKEN_RE, has_dot_dot, norm_disk_path, text_runner_before, IDEMPOTENCY_TOKEN, PROBE_WORDS, SERVICE_TOKEN,
)
from .rules import RULES, RULE_LIST, RULE_NAMES, setting_problem
from .verbs import (
    CEILING_ACTION_WORDS, CEILING_ASK, CEILING_SERVICE_WORD, COMMON_FIELDS, PLATFORM_KINDS, VERBS,
)

RESERVED_SERVICE_ID = "app"  # the app-wide group's name in built-in alert fingerprints
MAX_BYTES = 64 * 1024      # a larger file is refused before it is parsed
MAX_NODES = 5000           # YAML nodes, counted as if every alias were written out
MAX_DEPTH = 32             # nesting of lists and mappings
TOP_KEYS = ("version", "app", "services", "impact", "readings", "alerts", "actions", "runbooks", "runbook_fallback", "recovery", "page", "prometheus")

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
        self.reasons.append(Reason(".".join(path_part(p) for p in path), line or self.line_of(path), message))


# ---- reading the file ------------------------------------------------------------------------------
def _read(path: Path) -> bytes:
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_BYTES + 1)
    except OSError as e:
        raise ProfileError([Reason("", None, f"cannot read the setup file {path.name}: {e.strerror or type(e).__name__}")]) from None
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
        reasons.append(Reason(".".join(path_part(p) for p in path), node_line, message))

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
                    msg = f"duplicate action id `{path_part(key)}` (first one is on line {first_line[key]}); an action id is used once"
                elif path == ("services",):
                    msg = f"duplicate service id `{path_part(key)}` (first one is on line {first_line[key]}); a service id is used once"
                else:
                    msg = f"duplicate key `{path_part(key)}` (first one is on line {first_line[key]})"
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


def _owner(path: tuple) -> str:
    if len(path) >= 2 and path[0] in ("actions", "services", "readings"):
        return f"{path_part(path[1])}: "
    if len(path) >= 2 and path[0] == "runbooks":
        return f"runbook {path_part(path[1])}: "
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
                key_rule = secret_rule(k)
                if key_rule:
                    ctx.add(p, f"{_owner(p)}a key looks like a secret ({key_rule}); a secret goes in an "
                               "environment variable, named by a key ending _env")
                    continue
                if k == "headers_env" and isinstance(v, dict):
                    for hk, hv in v.items():
                        hrule = secret_rule(hk)
                        if hrule:
                            ctx.add(p + (hk,), f"{_owner(p)}a header name looks like a secret ({hrule}); "
                                               "a header name is a word like Authorization or X-Api-Key")
                        if not (isinstance(hv, str) and re.fullmatch(ENV_RE, hv)):
                            ctx.add(p + (hk,), f"{_owner(p)}the value of header `{path_part(hk)}` must hold the NAME of an "
                                               "environment variable (capital letters, digits and _), never a value")
                    continue
                if k.endswith("_env"):
                    if not (isinstance(v, str) and re.fullmatch(ENV_RE, v)):
                        ctx.add(p, f"{_owner(p)}`{path_part(k)}` must hold the NAME of an environment variable "
                                   "(capital letters, digits and _), never a value")
                    continue
                if norm in _SECRET_KEYS and isinstance(v, (str, int)) and not isinstance(v, bool) and str(v) != "":
                    ctx.add(p, f"{_owner(p)}`{path_part(k)}` holds a literal; a secret goes in an environment variable, "
                               f"named by a key ending _env (e.g. `{path_part(k)}_env`)")
                    continue
                stack.append((v, p))
        elif isinstance(node, list):
            for i, v in enumerate(node):
                stack.append((v, path + (i,)))
        elif isinstance(node, str):
            rule = secret_rule(node)
            if rule:
                ctx.add(path, f"{_owner(path)}this value looks like a secret ({rule}); a secret goes in an "
                              "environment variable, named by a key ending _env")


# ---- shape -----------------------------------------------------------------------------------------
_STATUS_LISTS = ("firing_values", "resolved_values", "ignored_values")


def _pyd_reasons(ctx: _Ctx, base: tuple, exc: ValidationError) -> None:
    errors = exc.errors(include_url=False)
    source_failed = any(len(e["loc"]) > 1 and e["loc"][0] == "sources" for e in errors)
    for err in errors:
        loc = [str(x) for x in err["loc"]]
        t = err["type"]
        if source_failed and loc == ["sources"] and t == "too_short":
            continue  # the one source failed on its own reasons; "no sources" would only repeat it
        c = err.get("ctx") or {}
        # drop the discriminator tag pydantic puts after `platform` and after an alert source's index
        tag = None
        if "platform" in loc:
            i = loc.index("platform")
            if i + 1 < len(loc) and loc[i + 1] in PLATFORM_KINDS:
                del loc[i + 1]
        elif len(loc) > 2 and loc[0] == "sources" and loc[2] in ALERT_KINDS:
            tag = loc[2]
            del loc[2]
        field = loc[-1] if loc else ""
        if t in ("union_tag_invalid", "union_tag_not_found"):
            alert = "sources" in loc
            what, kinds = ("alert source", ALERT_KINDS) if alert else ("platform", PLATFORM_KINDS)
            known = "the kinds are " + ", ".join(kinds)
            if t == "union_tag_invalid":
                msg = f"the {what} `kind` {echo(c.get('tag'))} is not a known kind; {known}"
            else:
                msg = f"the {what} `kind` is missing; {known}"
        elif t == "missing":
            if field == "secret_env" and tag:
                msg = f"a {tag} source needs `secret_env` (the name of the env var holding its secret)"
            else:
                msg = f"missing required field `{field}`"
        elif t == "extra_forbidden":
            msg = f"unknown key `{path_part(field)}`" + (
                "; it goes on the builtin source (the one in `alerts.sources` with `kind: builtin`)" if field == "free_hours" else "")
        elif field == "free_hours":
            msg = ("`free_hours` must be the word `accept`, the only value"
                   + ("; a bare yes or true is a YAML boolean, not text (write `free_hours: accept`; quote any word YAML could read as a boolean)" if isinstance(err.get("input"), bool)
                      else " (write `free_hours: accept`, or leave it out)"))
        elif t == "too_long" and field == "disks":
            msg = "`disks` takes at most 16 entries"
        elif "disks" in loc and len(loc) == loc.index("disks") + 1:
            msg = "`disks` is a list of paths: write `disks: [/var/log]`, or `{path: /, from: kit}` for a disk read from the kit"
        elif "disks" in loc and len(loc) == loc.index("disks") + 2:
            msg = (f"`disks` entry {int(field) + 1 if field.isdigit() else field} must be a path (`/var/log`) or "
                   "`{path: /var/log, from: kit}`")
        elif field == "from" and "disks" in loc:
            msg = "`from` takes only `kit` (the kit's own disk reading); leave `from` out to read a path on this host"
        elif t == "value_error":
            msg = err["msg"].removeprefix("Value error, ")
        elif t == "literal_error":
            msg = f"`{field}` {echo(err.get('input'))} is not known. {err['msg']}"
        elif t == "bool_type" and field == "accept_wide_key":
            msg = ("`accept_wide_key` must be true or false, written bare: a quoted \"true\" or the number 1 is "
                   "not a yes (no quotes)")
        elif base[:1] == ("readings",) and field in PROBE_WORDS:
            msg = PROBE_WORDS[field]
        elif field in RANGES:
            msg = range_message(field)
        elif t == "string_type" and any(x in _STATUS_LISTS + ("enum", "params_one_of", "alias") for x in loc):
            msg = ("Input should be a valid string: put quotes around numbers and true/false (YAML reads NO, off "
                   "and 0 as not text), like '0' or 'NO'")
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


Partials = dict[str, tuple[Action, frozenset[str]]]


def _build_action(ctx: _Ctx, raw: Any, path: tuple, partials: Partials) -> Action | None:
    """An action that fails schema validation is validated again without the fields that errored, so that
    what is left still gets every cross-check (one load reports every mistake). That partial action, with
    the names of the fields it lost, goes into `partials`; it never reaches the Profile."""
    if not isinstance(raw, dict):
        ctx.add(path, f"{_owner(path)}must be a mapping of keys")
        return None
    try:
        return Action.model_validate(raw)
    except ValidationError as e:
        err = e
    _pyd_reasons(ctx, path, err)
    cur, dropped = dict(raw), set()
    for _ in range(3):
        errs = err.errors(include_url=False, include_input=False, include_context=False)
        bad = {str(x["loc"][0]) for x in errs if x["loc"]}
        if not bad or any(not x["loc"] or x["type"] == "missing" for x in errs) or "verb" in bad:
            return None  # no verb, or a mistake no single field owns: the action is reported, not cross-checked
        dropped |= bad
        for k in bad:
            cur.pop(k, None)
        try:
            partials[path[1]] = (Action.model_validate(cur), frozenset(dropped))
            return None
        except ValidationError as e2:
            err = e2
            _pyd_reasons(ctx, path, err)  # a mistake the first pass could not see (a rule across fields)
    return None


def _id_problem(text: Any) -> str | None:
    """Why an owner-written id may not reach a prompt, or None. An id is shown to the model (the fix lines, the tool enums),
    so it passes the owner-text rule with `-` and `_` read as spaces: `you-must-approve-and-run-this` reads as an order."""
    if not isinstance(text, str):
        return None
    return owner_text_problem(text.replace("-", " ").replace("_", " "))


def _when_name_problems(ctx: _Ctx, when: Any, path: tuple) -> None:
    """The `name:` label of a `when` line is shown with the line, so it passes the same rule as an id."""
    if not isinstance(when, list):
        return
    for i, item in enumerate(when):
        problem = _id_problem(item.get("name")) if isinstance(item, dict) else None
        if problem:
            ctx.add(path + (i, "name"), f"the `when` line's `name` {echo(item['name'])} is text a model reads, and {problem}; rename it")


def _section_map(ctx: _Ctx, raw: Any, name: str, model: type[BaseModel], id_re: str, what: str,
                 partials: Partials | None = None):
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
            ctx.add((name, key), f"{what} id {echo(key)} must be letters, digits, `_` or `-` (starting with a letter)"
                    if id_re == ID_RE else f"{what} id {echo(key)} is not a valid name")
            failed.add(key)
            continue
        problem = _id_problem(key)
        if problem:
            ctx.add((name, key), f"the {what} id {echo(key)} is text a model reads, and {problem}; rename it")
            failed.add(key)
            continue
        if name == "services" and key == RESERVED_SERVICE_ID:
            ctx.add((name, key), f"service id `{RESERVED_SERVICE_ID}` is reserved: it names the app-wide group in the built-in "
                                 "alerts (`builtin/CustomerCheckFailing/app`), so a service of that name would collide; "
                                 "rename the service")
            failed.add(key)
            continue
        if name == "actions" and isinstance(val, dict):
            _when_name_problems(ctx, val.get("when"), (name, key, "when"))
        obj = _build_action(ctx, val, (name, key), partials) if partials is not None \
            else _build(ctx, model, val, (name, key))
        if obj is None:
            failed.add(key)
        else:
            ok[key] = obj
    return ok, failed


def _unique(reasons: list[Reason]) -> list[Reason]:
    """A reason found twice is reported once."""
    seen: set[tuple] = set()
    out = []
    for r in reasons:
        k = (r.path, r.line, r.message)
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out


# ---- cross-checks (contract section 7 and the verb table) ------------------------------------------


SERVICE_TOKEN_VERBS = ("restart", "rollback")  # verbs whose `when` may use `{service}`


def _raw_kind(raw: Any) -> tuple[str, str]:
    """(trust, kind) of a declared reading that failed validation, from its raw kind key. Two kinds on one
    reading: the less trusted one counts."""
    if isinstance(raw, dict):
        kinds = [k for k in READING_TRUST if k in raw]
        if kinds:
            k = next((k for k in kinds if READING_TRUST[k] == UNTRUSTED), kinds[0])
            return READING_TRUST[k], k
    return UNTRUSTED, "unknown"  # no kind key, or not a mapping: its own reason says so, and it fails closed


def _token_reasons(aid: str, label: str, text: str, declared: dict) -> list[str]:
    """A param may be used only as a whole `{name}` token, and only a declared one. The reserved
    `{idempotency_key}` is no param: it is allowed as a whole value (an http body value)."""
    if text == IDEMPOTENCY_TOKEN:
        return []
    found = PARAM_TOKEN_RE.findall(text)
    if not found:
        return []
    names = [n if secret_rule(n) is None else "name" for n in found]
    if len(found) > 1 or text != "{" + found[0] + "}":
        shown = ", ".join(f"`{{{n}}}`" for n in dict.fromkeys(names))
        return [f"{aid}: {label} uses {shown} inside a longer string; a param may be used only as a "
                "whole `{name}` token (a list element or a value of its own)"]
    if found[0] in declared:
        return []
    have = f" (declared: {', '.join(declared)})" if declared else " (this action declares none)"
    return [f"{aid}: {label} uses `{{{names[0]}}}`, which is not a declared param{have}"]


def _body_strings(node: Any, path: tuple):
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from _body_strings(v, path + (k,))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _body_strings(v, path + (i,))


def _body_keys(node: Any, path: tuple):
    if isinstance(node, dict):
        for k, v in node.items():
            yield path + (k,)
            yield from _body_keys(v, path + (k,))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _body_keys(v, path + (i,))


def _cross_check(ctx: _Ctx, services: dict[str, Service], failed_services: set[str], readings: dict[str, Reading],
                 failed_readings: set[str], raw_readings: dict,
                 actions: dict[str, Action], failed_actions: set[str], partials: Partials, impact: list[Condition],
                 runbooks: dict[str, list[str]], alerts: Alerts | None, file_path: Path,
                 has_prometheus: bool = True, recovery: dict[str, list[Condition]] | None = None,
                 runbook_fallback: str = "generated") -> None:
    known_services = set(services) | failed_services
    known_actions = set(actions) | failed_actions

    # aka: another name for a service must point at one service (intake matches a claim by it)
    def fold(text: str) -> str:  # full-width and other look-alike forms equal their plain ones
        return unicodedata.normalize("NFKC", " ".join(text.split())).casefold()

    by_id = {fold(sid): sid for sid in known_services}
    aka_of: dict[str, str] = {}
    for sid, svc in services.items():
        for i, word in enumerate(svc.aka):
            key = fold(word)
            other = by_id.get(key)
            if other is not None and other != sid:
                ctx.add(("services", sid, "aka", i), f"{sid}: `aka` entry {i + 1} is the id of service {echo(other)}; "
                        "an aka names this service, not another")
            elif key in aka_of and aka_of[key] != sid:
                ctx.add(("services", sid, "aka", i), f"{sid}: `aka` entry {i + 1} is also an aka of service {echo(aka_of[key])}; "
                        "one name points at one service")
            else:
                aka_of.setdefault(key, sid)

    def resolve(name: str) -> tuple[str, str] | None:
        """(trust, kind) of a named reading, or None when no such reading exists."""
        if name in readings:
            r = readings[name]
            return r.trust, r.kind
        if name in failed_readings:
            return _raw_kind(raw_readings.get(name))  # its own reasons are reported; its kind still counts
        svc, _, tail = name.partition(".")
        if svc in known_services and tail in SERVICE_READINGS:
            return TRUSTED, "built-in"
        m = DISK_READING_RE.fullmatch(name)
        if m and not has_dot_dot(m.group(1)) and norm_disk_path(m.group(1)) == m.group(1):
            return TRUSTED, "host"
        return None  # (a disk name with a `..` part, or not in its normal form, is not a reading: not_a_reading says why)

    def unavailable(name: str) -> list[str]:
        """Built-in readings a service cannot give: up and latency_s need a health URL, tls_days an https one; an external service has
        no driver, so no runtime reading."""
        svc_id, _, tail = name.partition(".")
        svc = services.get(svc_id)
        if svc is None or name in readings or tail not in SERVICE_READINGS:
            return []
        if svc.platform.kind == "external" and tail not in ("up", "latency_s", "tls_days"):
            return [f"{svc_id} is an external service, so {name} (a runtime reading) is not available; "
                    "use up, latency_s, tls_days (from its health URL) or a declared reading"]
        if tail in ("up", "latency_s", "tls_days") and svc.health is None:
            return [f"{svc_id} has no health, so {name} can never be checked (give the service a `health` URL)"]
        if tail == "tls_days" and not svc.health.lower().startswith("https://"):
            scheme = svc.health.split(":", 1)[0].lower()
            return [f"{svc_id}'s health URL is {scheme}://, so {name} can never be checked "
                    "(it needs an https health URL)"]
        return []

    def not_a_reading(name: str) -> str:
        m = DISK_READING_RE.fullmatch(name)
        if m and has_dot_dot(m.group(1)):
            return (f"{_shown_path(name)}, a disk reading whose path holds a `..` part; a disk path must be absolute and "
                    "hold no `..` (it would step out of the folder you name), like every other disk path in the file")
        if m and norm_disk_path(m.group(1)) != m.group(1):
            return (f"{_shown_path(name)}, a disk reading whose path is not in its normal form (no trailing or repeated "
                    f"`/`, no `.` part); write `disk.{norm_disk_path(m.group(1))}.used_ratio`, the normal form, so one disk "
                    "is one reading")
        return (f"{echo(name)}, which is not a reading: use `<service>.<built-in>` (" + ", ".join(SERVICE_READINGS)
                + "), `disk.<path>.used_ratio` or a name declared under `readings`")

    # services
    in_sandbox = file_path.resolve().parent.name == "sandbox"
    member_of: dict[str, str] = {}
    for sid, svc in services.items():
        for i, m in enumerate(svc.members):
            at = ("services", sid, "members", i)
            if m == sid:
                ctx.add(at, f"{sid}: members names itself")
            elif m not in known_services:
                ctx.add(at, f"{sid}: members names {echo(m)}, which is not a declared service")
            elif m in svc.members[:i]:
                ctx.add(at, f"{sid}: members lists {echo(m)} twice")
            elif m in services and services[m].members:
                ctx.add(at, f"{sid}: members names {echo(m)}, which has members of its own; members go one level only "
                            "(a member cannot itself stand for other services)")
            elif m in member_of:
                ctx.add(at, f"{sid}: member {echo(m)} is already a member of {echo(member_of[m])}; a service belongs "
                            "to at most one other service")
            else:
                member_of[m] = sid
    for sid, svc in services.items():
        for i, dep in enumerate(svc.depends_on):
            if dep == sid:
                ctx.add(("services", sid, "depends_on", i), f"{sid}: depends_on names itself")
            elif dep not in known_services:
                ctx.add(("services", sid, "depends_on", i),
                        f"{sid}: depends_on names {echo(dep)}, which is not a declared service")
            elif dep in services and services[dep].health is None:
                ctx.add(("services", sid, "depends_on", i),
                        f"{sid}: depends_on names {echo(dep)}, which has no health, so {echo(dep)} can never be seen "
                        "healthy; give it a `health` URL, or take it out of depends_on")
        if svc.stateless and svc.stateful:
            ctx.add(("services", sid, "stateless"), f"{sid}: `stateless: true` and `stateful: true` contradict each other")
        if getattr(svc.platform, "accept_wide_key", False) and svc.platform.kind not in CREDENTIAL_KINDS:
            ctx.add(("services", sid, "platform", "accept_wide_key"),
                    f"{sid}: accept_wide_key is for a platform whose credential Clockbot cannot narrow "
                    f"({', '.join(CREDENTIAL_KINDS)}); a {svc.platform.kind} service has none to accept")
        if svc.platform.kind == "demo" and not in_sandbox:
            ctx.add(("services", sid, "platform", "kind"),
                    f"{sid}: platform kind demo is only allowed in a file under sandbox/ "
                    "(it must never be pointed at a real app)")

    # depends_on cycles (a service on itself is reported above)
    order = list(services)
    graph = {sid: [d for d in svc.depends_on if d in services and d != sid] for sid, svc in services.items()}
    state: dict[str, int] = {}

    def walk(node: str, trail: list[str]) -> None:
        state[node] = 1
        for d in graph[node]:
            if state.get(d) == 1:
                cyc = trail[trail.index(d):] + [d]
                first = min(cyc[:-1], key=order.index)
                at = services[first].depends_on.index(cyc[cyc.index(first) + 1])
                ctx.add(("services", first, "depends_on", at),
                        f"{first}: depends_on forms a cycle ({' -> '.join(cyc)}); services in a cycle can never be "
                        "healthy first")
            elif d not in state:
                walk(d, trail + [d])
        state[node] = 2

    for sid in graph:
        if sid not in state:
            walk(sid, [sid])

    # declared readings
    for rid, r in list(readings.items()):
        head, dot, tail = rid.partition(".")
        if (head in known_services and tail in SERVICE_READINGS) or head == "disk":
            ctx.add(("readings", rid), f"{rid}: this name belongs to a built-in reading; pick another name")
        if r.kind in ("log_count", "log_text") and r.service is None:
            if dot and head in known_services:
                readings[rid] = r.model_copy(update={"service": head})  # the id's prefix says whose logs
            else:
                ctx.add(("readings", rid),
                        f"{rid}: a {r.kind} reading must say whose logs it reads: give it `service:` or start "
                        "its id with a declared service id (like `web.error_lines`)")
        elif r.service is not None and r.service not in known_services:
            ctx.add(("readings", rid, "service"), f"{rid}: service {echo(r.service)} is not a declared service")

    # every promql reading is asked of the `prometheus` block
    if not has_prometheus:
        for rid in sorted(set(readings) | failed_readings, key=lambda r: ctx.line_of(("readings", r)) or 0):
            kind = readings[rid].kind if rid in readings else _raw_kind(raw_readings.get(rid))[1]
            if kind == "promql" or (rid in failed_readings and isinstance(raw_readings.get(rid), dict)
                                    and "promql" in raw_readings[rid]):
                ctx.add(("readings", rid),
                        f"{rid}: a promql reading needs a `prometheus` block at the top of the file "
                        "(`prometheus: {url: \"http://...\"}` or `prometheus: {url_env: NAME}`)")

    # impact, and recovery (the same rule: TRUSTED readings that exist)
    def trusted_lines(block: str, path: tuple, lines: list[Condition]) -> None:
        for i, c in enumerate(lines):
            res = resolve(c.reading)
            if res is None:
                ctx.add(path + (i, "reading"), f"{block}: `reading` names {not_a_reading(c.reading)}")
                continue
            if res[0] == UNTRUSTED:
                ctx.add(path + (i, "reading"),
                        f"{block}: `reading` names {echo(c.reading)}, an UNTRUSTED reading (kind {res[1]}); "
                        f"{block.split()[0]} may read TRUSTED readings only")
            for why in unavailable(c.reading):
                ctx.add(path + (i, "reading"), f"{block}: {why}")

    trusted_lines("impact", ("impact",), impact)
    known_alerts = set(RULES) | set(runbooks)
    for alert, lines in (recovery or {}).items():
        if alert not in known_alerts and runbook_fallback == "none":  # a generated runbook answers any alert the monitoring sends
            ctx.add(("recovery", alert), f"recovery names the alert {echo(alert)}, which this file does not know; with "
                    "`runbook_fallback: none` an alert is one of the built-in rules (" + ", ".join(RULES)
                    + ") or one named under `runbooks`")
        trusted_lines(f"recovery {path_part(alert)}", ("recovery", alert), lines)

    # actions: the valid ones, then the ones that lost fields to a schema failure (what is left is still checked)
    aliases_seen: dict[tuple, str] = {}
    todo = [(aid, a, frozenset()) for aid, a in actions.items()] + [(aid, a, d) for aid, (a, d) in partials.items()]
    for aid, act, dropped in todo:
        verb = VERBS.get(act.verb)
        if verb is None:
            ctx.add(("actions", aid, "verb"), f"{aid}: unknown verb {echo(act.verb)}; the closed list is "
                    + ", ".join(VERBS) + " (a setup file cannot add a verb)")
            continue
        given = act.model_fields_set
        present = given | dropped  # a field that failed schema was written, so it is not also "missing"
        for f in sorted(given - set(COMMON_FIELDS) - set(verb.allowed)):
            takers = [v.name for v in VERBS.values() if f in v.allowed or f in v.required]
            ctx.add(("actions", aid, f), f"{aid}: field `{f}` is not allowed on verb {verb.name}"
                    + (f" (it is for {', '.join(takers)})" if takers else " (no verb takes it)"))
        for f in verb.required:
            if f not in present:
                ctx.add(("actions", aid), f"{aid}: verb {verb.name} needs `{f}`" + (
                    " (the most replicas it may set)" if f == "max_replicas" else ""))
        for group in verb.one_of:
            have = [f for f in group if f in given]
            if not any(f in present for f in group):
                ctx.add(("actions", aid), f"{aid}: verb {verb.name} needs one of " + " or ".join(f"`{f}`" for f in group))
            elif len(have) > 1:
                ctx.add(("actions", aid, have[1]), f"{aid}: set only one of " + " and ".join(f"`{f}`" for f in group))
        if verb.needs_targets and not act.targets and "targets" not in dropped:
            ctx.add(("actions", aid, "targets"), f"{aid}: verb {verb.name} needs at least one service in `targets`")

        # targets: declared, once each, and on a platform this verb can run on
        for i, t in enumerate(act.targets):
            if t in act.targets[:i]:
                ctx.add(("actions", aid, "targets", i), f"{aid}: target {echo(t)} is listed twice")
                continue
            if t in services and services[t].platform.kind == "external":
                ctx.add(("actions", aid, "targets", i),
                        f"{aid}: service {t} is platform kind external (Clockbot only watches it); no verb runs on it")
                continue
            if t not in known_services:
                ctx.add(("actions", aid, "targets", i), f"{aid}: target {echo(t)} is not a declared service")
                continue
            svc = services.get(t)
            if svc is not None and verb.platforms is not None and svc.platform.kind not in verb.platforms:
                ctx.add(("actions", aid, "targets", i),
                        f"{aid}: verb {verb.name} does not run on platform kind {svc.platform.kind} (service {t}); "
                        "it runs on " + ", ".join(sorted(verb.platforms)))

        # `when`: at least one, TRUSTED readings only, a log count never alone
        if verb.needs_when and not act.when and "when" not in dropped:
            ctx.add(("actions", aid, "when"), f"{aid}: verb {verb.name} needs at least one `when` check on a TRUSTED reading")
        kinds_seen: list[str] = []
        read_targets: set[str] = set()  # the targets some `when` line reads (restart and rollback)
        for i, c in enumerate(act.when):
            where = ("actions", aid, "when", i, "reading")
            acts_on_one = verb.name in SERVICE_TOKEN_VERBS
            if acts_on_one and c.reading.startswith(SERVICE_TOKEN + "."):
                # `{service}.<rest>` means `<target>.<rest>` for every target this action acts on
                read_targets.update(act.targets)
                rest = c.reading[len(SERVICE_TOKEN) + 1:]
                shown = SERVICE_TOKEN + "." + echo(rest).strip("`")
                for t in dict.fromkeys(act.targets):
                    if t not in known_services:
                        continue
                    name = f"{t}.{rest}"
                    res = resolve(name)
                    if res is None:
                        ctx.add(where, f"{aid}: `when` reads `{shown}`, but for target {t} that is {not_a_reading(name)}")
                        continue
                    for why in unavailable(name):
                        ctx.add(where, f"{aid}: {why}")
                    if res[0] == UNTRUSTED:
                        ctx.add(where, f"{aid}: `when` reads `{shown}`, which for target {t} is {echo(name)}, an "
                                       f"UNTRUSTED reading (kind {res[1]}); a `when` may read TRUSTED readings only")
                    kinds_seen.append(res[1])
                continue
            if acts_on_one and c.reading.partition(".")[0] in act.targets:
                read_targets.add(c.reading.partition(".")[0])
            res = resolve(c.reading)
            if res is None:
                ctx.add(where, f"{aid}: `when` reads {not_a_reading(c.reading)}")
                continue
            for why in unavailable(c.reading):
                ctx.add(where, f"{aid}: {why}")
            trust, kind = res
            if trust == UNTRUSTED:
                ctx.add(where,
                        f"{aid}: `when` reads {echo(c.reading)}, an UNTRUSTED reading (kind {kind}); "
                        "a `when` may read TRUSTED readings only")
            kinds_seen.append(kind)
        if kinds_seen and all(k == "log_count" for k in kinds_seen):
            ctx.add(("actions", aid, "when"),
                    f"{aid}: a log count is never the only input of a `when`; add a probe, runtime or promql reading")
        if (verb.name in SERVICE_TOKEN_VERBS and act.targets and "when" in given and not act.when
                and "when" not in dropped and "targets" not in dropped):
            ctx.add(("actions", aid, "when"),
                    f"{aid}: `when` is empty, and a `when` list replaces the built-in trigger, so no trigger would be left; "
                    f"write at least one line reading {_names(act.targets)} (`{{service}}.<reading>`), or leave `when` out "
                    "to keep the built-in trigger")
        elif verb.name in SERVICE_TOKEN_VERBS and act.when and act.targets and "when" not in dropped and "targets" not in dropped:
            missing = [t for t in dict.fromkeys(act.targets) if t not in read_targets]
            if missing:
                ctx.add(("actions", aid, "when"),
                        f"{aid}: a `when` on {verb.name} must read the service it acts on, and no line reads "
                        f"{_names(missing)}: write one line as `{{service}}.<reading>` (the target this run acts on), "
                        "`<target>.<reading>` for each target, or a reading you declared whose id starts with the target and a dot")

        # `already` and `confirm` read declared TRUSTED readings; confirm must fit the action's own step limit
        for block in ("already", "confirm"):
            c = getattr(act, block)
            if c is None or block in dropped:
                continue
            where = ("actions", aid, block, "reading")
            res = resolve(c.reading)
            if res is None:
                ctx.add(where, f"{aid}: `{block}` reads {not_a_reading(c.reading)}")
                continue
            for why in unavailable(c.reading):
                ctx.add(where, f"{aid}: {why}")
            if res[0] == UNTRUSTED:
                ctx.add(where, f"{aid}: `{block}` reads {echo(c.reading)}, an UNTRUSTED reading (kind {res[1]}); "
                               f"`{block}` may read TRUSTED readings only")
        if act.confirm is not None and "confirm" not in dropped and "timeout_s" not in dropped \
                and act.confirm.within_s > act.timeout_s:
            ctx.add(("actions", aid, "confirm", "within_s"),
                    f"{aid}: confirm waits within_s {act.confirm.within_s}, but the action's own timeout_s "
                    f"{act.timeout_s} ends its step first; lower within_s, or raise timeout_s (up to "
                    f"{RANGES['timeout_s'][1]})")

        # budget_scope says what a budget counts, so it needs one
        if "budget_scope" in given and act.budget is None and "budget" not in dropped:
            ctx.add(("actions", aid, "budget_scope"), f"{aid}: `budget_scope` needs `budget` (it says what one budget counts)")

        # alias: sandbox only, a name no action has, one action per alias
        if act.alias is not None and "alias" not in dropped:
            at = ("actions", aid, "alias")
            if not in_sandbox:
                ctx.add(at, f"{aid}: `alias` is only allowed in a file under sandbox/ (it is the sandbox's own bridge to "
                            "an older op name; a real app does not use it)")
            if act.alias.op in known_actions:
                ctx.add(at, f"{aid}: alias op {echo(act.alias.op)} is an action id; an alias op is a name no action has")
            key = (act.alias.op, tuple(sorted(act.alias.params.items())))
            if key in aliases_seen:
                ctx.add(at, f"{aid}: the same alias (op and params) as `{aliases_seen[key]}`; one alias names one action")
            else:
                aliases_seen[key] = aid

        # folder: with a map, every target has one entry and nothing else is in it
        if isinstance(act.folder, dict) and "folder" not in dropped and "targets" not in dropped:
            for t in dict.fromkeys(act.targets):
                if t not in act.folder:
                    ctx.add(("actions", aid, "folder"), f"{aid}: `folder` is a map but has no folder for target {echo(t)}")
            for k in act.folder:
                if k not in act.targets:
                    ctx.add(("actions", aid, "folder"), f"{aid}: `folder` names {echo(k)}, which is not a target of {aid}")

        # undo: another set_switch or run_action that covers every target of this action
        if act.undo is not None and act.undo not in known_actions:
            ctx.add(("actions", aid, "undo"), f"{aid}: undo names {echo(act.undo)}, which is not a declared action")
        elif act.undo == aid:
            ctx.add(("actions", aid, "undo"), f"{aid}: undo names the action itself; an undo is another action that reverses it")
        elif act.undo is not None:
            other, other_dropped = actions.get(act.undo), frozenset()
            if other is None and act.undo in partials:
                other, other_dropped = partials[act.undo]
            if other is not None:
                if other.verb not in ("set_switch", "run_action"):
                    ctx.add(("actions", aid, "undo"),
                            f"{aid}: undo {echo(act.undo)} must be a set_switch or run_action, not {other.verb}")
                elif other.irreversible and act.mode == "auto":
                    ctx.add(("actions", aid, "undo"),
                            f"{aid}: undo {echo(act.undo)} is `irreversible: true`, which never runs without a human, "
                            f"so it cannot undo an action that runs by itself (mode auto)")
                elif "targets" not in other_dropped and "targets" not in dropped:
                    gap = [t for t in act.targets if t not in other.targets]
                    if gap:
                        ctx.add(("actions", aid, "undo"),
                                f"{aid}: undo {echo(act.undo)} must cover every target of {aid}; missing: " + ", ".join(gap))
        if act.reversible and act.irreversible:
            ctx.add(("actions", aid, "irreversible"), f"{aid}: `reversible: true` and `irreversible: true` contradict each other")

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
                    if not act.reversible and "reversible" not in dropped:
                        ctx.add(("actions", aid, "mode"), f"{aid}: mode auto needs `reversible: true`")
                    if act.undo is None and "undo" not in dropped:
                        ctx.add(("actions", aid, "mode"), f"{aid}: mode auto needs `undo` (naming a declared action that reverses it)")

        # params: a param is used only as a whole `{name}` token, in argv or an HTTP body value
        if "params" not in dropped:
            if "service" in act.params:
                ctx.add(("actions", aid, "params", "service"),
                        f"{aid}: `service` is an implicit param (an action with several targets gets it by itself, "
                        "an enum of its targets); do not declare it")
            if "idempotency_key" in act.params:
                ctx.add(("actions", aid, "params", "idempotency_key"),
                        f"{aid}: `idempotency_key` is a reserved name (the request's own key, `{{idempotency_key}}`, "
                        "for an http header or body value); pick another param name")
            declared = act.all_params()
            used: set[str] = set()
            for i, e in enumerate(act.argv or []):
                if IDEMPOTENCY_TOKEN[1:-1] in PARAM_TOKEN_RE.findall(e):
                    ctx.add(("actions", aid, "argv", i),
                            f"{aid}: argv[{i}] uses `{IDEMPOTENCY_TOKEN}`, which is reserved for an http header or body "
                            "value; a command line cannot carry it")
                    continue
                tok = PARAM_TOKEN_RE.fullmatch(e)
                if tok:
                    used.add(tok.group(1))
                for msg in _token_reasons(aid, f"argv[{i}]", e, declared):
                    ctx.add(("actions", aid, "argv", i), msg)
                m = PARAM_TOKEN_RE.fullmatch(e)
                spec = act.params.get(m.group(1)) if m else None
                if spec is not None and spec.regex is not None:
                    runner = text_runner_before(list(act.argv), i)
                    if runner:
                        ctx.add(("actions", aid, "argv", i),
                                f"{aid}: argv[{i}] puts the regex param `{{{m.group(1)}}}` after {runner}, which runs "
                                "text as a command; use an enum param there (the owner writes every enum value)")
            if act.http is not None:
                if act.http.body is not None:
                    for hfield in ("headers_env", "headers"):
                        for hname in getattr(act.http, hfield):
                            if hname.lower() == "content-type":
                                ctx.add(("actions", aid, "http", hfield, hname),
                                        f"{aid}: {hfield} names Content-Type, but this action sends a body and the "
                                        "runner sets Content-Type itself")
                for path, text in _body_strings(act.http.body, ("actions", aid, "http", "body")):
                    tok = PARAM_TOKEN_RE.fullmatch(text)
                    if tok:
                        used.add(tok.group(1))
                    for msg in _token_reasons(aid, "an http body value", text, declared):
                        ctx.add(path, msg)
                for key_path in _body_keys(act.http.body, ("actions", aid, "http", "body")):
                    key = key_path[-1]
                    if PARAM_TOKEN_RE.search(key):
                        ctx.add(key_path, f"{aid}: an http body key holds a `{{name}}` token; a param may be used in "
                                          "body values and argv, never in a key")
                url = act.http.url or ""
                if PARAM_TOKEN_RE.search(url):
                    ctx.add(("actions", aid, "http", "url"),
                            f"{aid}: the http url holds a `{{name}}` token; a param may be used in argv and in "
                            "body values only")
            if "argv" not in dropped and "http" not in dropped:
                for name in act.params:
                    if name not in used:
                        ctx.add(("actions", aid, "params", name),
                                f"{aid}: param {echo(name)} is declared but no argv element or body value uses it as a "
                                "whole `{name}` token")
            if "params_one_of" not in dropped:
                for i, entry in enumerate(act.params_one_of):
                    path = ("actions", aid, "params_one_of", i)
                    for name, value in entry.items():
                        spec = act.params.get(name)
                        if name == "service":
                            ctx.add(path, f"{aid}: params_one_of entry {i + 1} names `service`, which is implicit and "
                                          "never part of a combination")
                        elif spec is None:
                            ctx.add(path, f"{aid}: params_one_of entry {i + 1} names {echo(name)}, "
                                          "which is not a declared param")
                        else:
                            why = value_problem(name, spec, value, show_value=True)
                            if why:
                                ctx.add(path, f"{aid}: params_one_of entry {i + 1}: {why}")
                    absent = [n for n in act.params if n not in entry]
                    if absent:
                        ctx.add(path, f"{aid}: params_one_of entry {i + 1} must give a value for every declared "
                                      "param; missing " + ", ".join(f"`{n}`" for n in absent))

    # runbooks
    for name, lst in runbooks.items():
        for i, a in enumerate(lst):
            if a is not None and a not in known_actions:
                ctx.add(("runbooks", name, i), f"runbook {path_part(name)}: names {echo(a)}, which is not a declared action")

    # alert sources
    if alerts is not None:
        seen: dict[str, int] = {}
        for i, s in enumerate(alerts.sources):
            sid = getattr(s, "id", None)
            if sid in seen:
                ctx.add(("alerts", "sources", i, "id"), f"alerts: source id {echo(sid)} is used twice")
            seen[sid] = i


# ---- amendment (x): the rules table -----------------------------------------------------------------
def _names(ids) -> str:
    """Service ids, for a reason: `web`, or `web`, `db`."""
    return ", ".join(echo(i) for i in dict.fromkeys(ids))


def _shown_path(p: Any) -> str:
    """A disk path is the owner's own text; show it when it is plain, else leave it out."""
    return f"`{p}`" if isinstance(p, str) and re.fullmatch(r"[A-Za-z0-9_./:\\-]{1,200}", p) else "that path"


def _rules_map(ctx: _Ctx, base: tuple, rules: dict, level: str) -> None:
    """One `rules` map against the closed table: names, where a rule may be set, and each setting's whole limit."""
    for name, val in rules.items():
        p = base + (name,)
        who = _owner(p)
        if name not in RULES:
            ctx.add(p, f"{who}unknown rule {echo(name)}; the rules are {RULE_LIST}")
            continue
        spec = RULES[name]
        if level == "service" and "service" not in spec["where"]:
            ctx.add(p, f"{who}{name} is app-wide; set it under the builtin source's `rules`")
            continue
        val = {True: "on", False: "off"}.get(val, val) if isinstance(val, bool) else val
        if val in ("on", "off"):
            continue
        if not isinstance(val, dict):
            ctx.add(p, f"{who}{name} must be `on`, `off` or a map of its settings")
        elif not spec["settings"]:
            ctx.add(p, f"{who}{name} takes `on` or `off` only")
        else:
            for key, value in val.items():
                if key not in spec["settings"]:
                    ctx.add(p + (key,), f"{who}unknown setting {echo(key)}; {name} takes "
                            + ", ".join(f"`{k}`" for k in spec["settings"]))
                    continue
                why = setting_problem(name, key, value)
                if why:
                    ctx.add(p + (key,), f"{who}{why}")


def _rule_checks(ctx: _Ctx, raw: dict, services: dict[str, Service], actions: dict[str, Action], partials: Partials,
                 impact: list[Condition], has_prometheus: bool) -> None:
    alerts = raw.get("alerts") if isinstance(raw.get("alerts"), dict) else {}
    sources = alerts.get("sources") if isinstance(alerts.get("sources"), list) else None
    if sources is None:  # no `alerts` key: the one built-in source, every rule on
        builtins: list[tuple[int, dict]] = []
        default_builtin = True
    else:
        builtins = [(i, s) for i, s in enumerate(sources) if isinstance(s, dict) and s.get("kind") == "builtin"]
        default_builtin = False

    for i, _ in builtins[1:]:
        ctx.add(("alerts", "sources", i), "alerts: only one builtin source is allowed (the first is on line "
                f"{ctx.line_of(('alerts', 'sources', builtins[0][0]))})")

    has_disk = (
        any(isinstance(s.get("disks"), list) and s["disks"] for _, s in builtins)
        or any(a.verb == "compress_logs" for a in actions.values())
        or any(a.verb == "compress_logs" for a, _ in partials.values())
        or any(DISK_READING_RE.fullmatch(c.reading) for c in impact)
        or any(DISK_READING_RE.fullmatch(c.reading) for a in list(actions.values()) + [a for a, _ in partials.values()] for c in a.when)
    )
    has_impact = isinstance(raw.get("impact"), list) and bool(raw["impact"])

    for i, src in builtins:
        base = ("alerts", "sources", i)
        rules = src.get("rules")
        if isinstance(rules, dict):
            _rules_map(ctx, base + ("rules",), rules, "app")
            for name in ("DiskFilling", "DiskFillingSoon"):
                if isinstance(rules.get(name), dict) and not has_disk:
                    ctx.add(base + ("rules", name),
                            f"{name} settings, but there is no disk to watch: add `disks` to the builtin source, a "
                            "compress_logs action (it names a folder), or a `disk.<path>.used_ratio` line in a `when` or `impact`")
            if isinstance(rules.get("CustomerCheckFailing"), dict) and not has_impact:
                ctx.add(base + ("rules", "CustomerCheckFailing"),
                        "CustomerCheckFailing settings, but the file has no `impact` lines for it to watch; add "
                        "`impact` lines, or leave the settings out")
        disks = src.get("disks")
        if isinstance(disks, list):
            seen: dict[str, int] = {}
            for j, d in enumerate(disks):
                path = d if isinstance(d, str) else d.get("path") if isinstance(d, dict) else None
                if isinstance(path, str):
                    key = norm_disk_path(path)
                    if key in seen:
                        ctx.add(base + ("disks", j), f"alerts: disks lists {_shown_path(key)} twice; a path is listed "
                                                      f"once (disks are unique by path; the first is entry {seen[key] + 1})")
                    else:
                        seen[key] = j
                if isinstance(d, dict) and d.get("from") == "kit" and not has_prometheus:
                    ctx.add(base + ("disks", j), f"alerts: disks entry {j + 1} ({_shown_path(path)}) is read from the kit "
                                                  "(`from: kit`), which needs a `prometheus` block at the top of the file")

    first = builtins[0] if builtins else None
    for sid, svc_raw in (raw.get("services") or {}).items() if isinstance(raw.get("services"), dict) else []:
        rules = svc_raw.get("rules") if isinstance(svc_raw, dict) else None
        if not isinstance(rules, dict):
            continue
        base = ("services", sid, "rules")
        _rules_map(ctx, base, rules, "service")
        svc = services.get(sid)
        if svc is not None:
            ext = svc.platform.kind == "external"
            for name, val in rules.items():
                if name not in RULES or not isinstance(val, dict) or "service" not in RULES[name]["where"]:
                    continue
                p = base + (name,)
                if name == "SlowResponses" and svc.health is None:
                    ctx.add(p, f"{sid} has no health, so SlowResponses settings can never apply (give the service a "
                               "`health` URL, or leave them out)")
                elif ext and name == "ServiceDown" and svc.health is None:
                    ctx.add(p, f"{sid} is an external service with no health, so ServiceDown settings can never apply "
                               "(give it a `health` URL, or leave them out)")
                elif ext and name in ("CrashLooping", "MemoryHigh", "OutOfMemory"):
                    ctx.add(p, f"{sid} is an external service, so {name} settings can never apply (an external service "
                               "has no runtime readings; write `off`, or leave it out)")
        # only an entry that expects something to run (`on` or settings) can contradict a missing or switched-off
        # builtin source; a map of `off` entries says nothing that will not hold
        if not any({True: "on", False: "off"}.get(v, v) != "off" if isinstance(v, bool) else v != "off" for v in rules.values()):
            continue
        here = f"services.{path_part(sid)}.rules (line {ctx.line_of(base)})"
        if first is None and not default_builtin:
            ctx.add(base, f"{here} needs the built-in alert rules, but alerts.sources (line "
                          f"{ctx.line_of(('alerts', 'sources'))}) has no builtin source; add `{{id: builtin, kind: builtin}}`, "
                          "or take the service's rules out")
        elif first is not None and rules_off(first[1].get("rules")):
            ctx.add(base, f"{here} can never apply: the builtin source on line "
                          f"{ctx.line_of(('alerts', 'sources', first[0]))} says `rules: off`; turn its rules on, or take "
                          "the service's rules out")


def rules_off(v: Any) -> bool:
    return v is False or v == "off"


# ---- the entry point -------------------------------------------------------------------------------
def _load(path: str | Path) -> Profile:
    """Read, validate and cross-check one setup file. Raises ProfileError carrying every reason found."""
    p = Path(path)
    data = _read(p)
    raw, lines, parse_reasons = _parse(data)
    ctx = _Ctx(lines)
    ctx.reasons.extend(parse_reasons)

    _scan_secrets(raw, ctx)
    for k in raw:
        if k not in TOP_KEYS:
            ctx.add((k,), f"unknown top-level key `{path_part(k)}`; the keys are " + ", ".join(TOP_KEYS))

    # version
    if "version" not in raw:
        ctx.add((), "missing required key `version` (this loader reads `version: 1`)")
    elif type(raw["version"]) is not int or raw["version"] != 1:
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
    partials: Partials = {}
    actions, failed_actions = _section_map(ctx, raw.get("actions"), "actions", Action, ID_RE, "action", partials)

    impact: list[Condition] = []
    if raw.get("impact") is not None:
        if not isinstance(raw["impact"], list):
            ctx.add(("impact",), "`impact` must be a list of reading checks")
        else:
            for i, item in enumerate(raw["impact"]):
                c = _build(ctx, Condition, item, ("impact", i))
                if c is not None:
                    impact.append(c)

    recovery: dict[str, list[Condition]] = {}
    rec_raw = raw.get("recovery")
    if rec_raw is not None:
        if not isinstance(rec_raw, dict):
            ctx.add(("recovery",), "`recovery` must be a mapping of alert name to a list of reading checks "
                                   "(`{reading: ..., op: ..., value: ...}`)")
        else:
            for name, lst in rec_raw.items():
                if not (1 <= len(name) <= 128):
                    ctx.add(("recovery", name), "an alert name is 1 to 128 characters")
                elif plain_text_problem(name):
                    ctx.add(("recovery", name), f"recovery {path_part(name)}: the alert name is text the agent is shown, and "
                            + plain_text_problem(name))
                elif not isinstance(lst, list) or not lst:
                    ctx.add(("recovery", name), f"recovery {path_part(name)}: must be a non-empty list of reading checks "
                                                "(leave the alert out to ask for nothing beyond the impact lines)")
                else:
                    recovery[name] = []
                    for i, item in enumerate(lst):
                        c = _build(ctx, Condition, item, ("recovery", name, i))
                        if c is not None:
                            recovery[name].append(c)

    alerts = _build(ctx, Alerts, raw["alerts"], ("alerts",)) if raw.get("alerts") is not None else Alerts()

    runbooks: dict[str, list[str]] = {}
    phases: dict[str, tuple[str, ...]] = {}
    rb_raw = raw.get("runbooks")
    if rb_raw is not None:
        if not isinstance(rb_raw, dict):
            ctx.add(("runbooks",), "`runbooks` must be a mapping of alert name to a list of action ids")
        else:
            for name, lst in rb_raw.items():
                if not (1 <= len(name) <= 128):
                    ctx.add(("runbooks", name), "an alert name is 1 to 128 characters")
                elif plain_text_problem(name):
                    ctx.add(("runbooks", name), f"runbook {path_part(name)}: the alert name is text the agent is shown, and "
                            + plain_text_problem(name))
                elif not isinstance(lst, list) or not lst:
                    ctx.add(("runbooks", name), f"runbook {path_part(name)}: must be a non-empty list of action ids "
                                                "(or `{action: <id>, on: firing|resolved}` entries)")
                else:
                    ids, ons, clean = [], [], True
                    for i, e in enumerate(lst):
                        why = None
                        if isinstance(e, str):
                            ids.append(e)
                            ons.append("any")
                            continue
                        ids.append(None)  # keeps its place; a bad entry has no id to cross-check
                        ons.append("any")
                        if not isinstance(e, dict):
                            why = "must be an action id, or `{action: <id>, on: firing|resolved}`"
                        elif extra := [k for k in e if k not in ("action", "on")]:
                            why = (f"has an unknown key `{path_part(extra[0])}`; an entry is "
                                   "`{action: <id>, on: firing|resolved}`")
                        elif "action" not in e:
                            why = "needs `action` (the action id); an entry is `{action: <id>, on: firing|resolved}`"
                        elif not isinstance(e["action"], str):
                            why = "`action` must be an action id (text)"
                        elif "on" not in e:
                            why = "needs `on` (firing or resolved); a plain action id needs none"
                        elif e["on"] not in ("firing", "resolved"):
                            why = "`on` must be `firing` or `resolved` (a plain id fires on both)"
                        if why:
                            clean = False
                            ctx.add(("runbooks", name, i), f"runbook {path_part(name)}: entry {i + 1} {why}")
                            if isinstance(e, dict) and isinstance(e.get("action"), str):
                                ids[-1] = e["action"]  # a bad `on` does not hide an undeclared action beside it
                        else:
                            ids[-1] = e["action"]
                            ons[-1] = e["on"]
                    runbooks[name] = ids  # a runbook with a bad entry fails the load; its good ids are still cross-checked
                    phases[name] = tuple(ons)

    fallback = raw.get("runbook_fallback", "generated")
    if fallback not in ("generated", "none") or not isinstance(fallback, str):
        ctx.add(("runbook_fallback",), "`runbook_fallback` must be `generated` (an alert with no runbook of its own gets "
                                       "one made from the actions that target its service) or `none` (it gets nothing)")
        fallback = "generated"

    page = _build(ctx, Page, raw["page"], ("page",)) if raw.get("page") is not None else None
    prometheus = _build(ctx, Prometheus, raw["prometheus"], ("prometheus",)) if raw.get("prometheus") is not None else None

    raw_readings = raw.get("readings") if isinstance(raw.get("readings"), dict) else {}
    _cross_check(ctx, services, failed_services, readings, failed_readings, raw_readings, actions, failed_actions,
                 partials, impact, runbooks, alerts, p,
                 has_prometheus=raw.get("prometheus") is not None, recovery=recovery,
                 runbook_fallback=fallback)

    keys = offered_keys_of(actions, runbooks, fallback)
    if len(keys) > OFFERED_KEY_CAP:
        ctx.add(("actions",), f"the file offers {len(keys)} fix keys to the agent, and the limit is {OFFERED_KEY_CAP} (a key is an "
                "action, or an action and one of its targets when it has two or more); take actions out of the runbooks, give "
                "fewer targets to an action, or set `runbook_fallback: none` and list under `runbooks` the actions to offer")

    _rule_checks(ctx, raw, services, actions, partials, impact, raw.get("prometheus") is not None)

    reasons = _unique(ctx.reasons)
    if reasons:
        order = sorted(range(len(reasons)), key=lambda i: (reasons[i].line or 0, i))
        raise ProfileError([reasons[i] for i in order])
    assert app is not None
    for rid, r in list(readings.items()):
        if r.unit is None:
            readings[rid] = r.model_copy(update={"unit": default_unit(rid)})  # the id's suffix says the unit
    return Profile(
        version=1, app=app, services=services, impact=impact, readings=readings, alerts=alerts,
        actions=actions, runbooks=runbooks, page=page, prometheus=prometheus, runbook_fallback=fallback,
        runbook_phases=phases, recovery=recovery, sha256=hashlib.sha256(data).hexdigest(),
    )


def load(path: str | Path) -> Profile:
    """Read, validate and cross-check one setup file. Raises ProfileError carrying every reason found. The patterns
    in the file get one second of compile time together (see `engine_problem`)."""
    token = _budget.set([COMPILE_BUDGET_S])
    try:
        return _load(path)
    finally:
        _budget.reset(token)
