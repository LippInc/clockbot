"""The setup file's models (schema v1). Strict: an unknown key anywhere fails, and no value is coerced, with two
exceptions: the `demo` platform (sandbox files only) takes free keys, and a builtin source's `rules` reads a YAML
bare on/off (a boolean) as the words on/off.

Rules that need the whole file (an action naming a service, a ceiling word on a service) live in
`load.py`; rules that need one value only (a budget, an argv, a URL) live here.
"""
from __future__ import annotations

import contextvars
import functools
import math
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from collections.abc import Callable
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Any, Literal, TypeVar, Union
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator, BaseModel, BeforeValidator, ConfigDict, Discriminator, Field, StringConstraints, field_validator, model_validator, field_serializer, model_serializer)
import yaml
from pydantic_core import SchemaError, SchemaValidator, core_schema
from pydantic_core import ValidationError as PydanticValidationError

from ..secretshape import (  # the secret-shape rule has one home (standard library only); every name stays importable here
    ECHO_RE, SLACK_HOOK, _CAMEL_WORD, _HEX_BLOB, _KEY_PREFIX, _MAX_RUN, _RUN, _SECRET_VALUES, _camel_name, _long_token,
    _name_in_words, _name_word, _names_only, _pieces, echo, path_part, secret_rule)
from .ownertext import owner_text_problem, plain_text_problem, script_of
from .verbs import VERB_ORDER

ID_RE = r"^[A-Za-z][A-Za-z0-9_-]{0,63}$"          # service, action and source ids; no dot, so a reading splits cleanly
ENV_RE = r"^[A-Z][A-Z0-9_]{1,63}$"                # an environment variable name, never its value
NAME_RE = r"^[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}$"  # a platform's own name for a thing (unit, project, app ...)
READING_ID_RE = r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$"

# Readings that exist for every declared service (`<service>.<name>`); with the host disk reading, the built-ins
# (contract section 8).
SERVICE_READINGS: tuple[str, ...] = (
    "up", "latency_s", "running", "starts_10m", "oom", "memory_ratio", "last_change_at",
    "clockbot_restarts_1h",  # restarts Clockbot's own jobs made in the last hour: the ops API's own record, TRUSTED
    # newest ReplicaSet of any kind, incl. a restartedAt-only one (k8s); the track's rollout hold-off reads it; never used
    # by the rollback template. The platform's own record, TRUSTED like every built-in.
    "rollout_at",
    # days (fractional, e.g. 13.4) until the health URL's TLS certificate expires, from the probe's own handshake; no TLS or a
    # failed handshake reads not_checked, never 0. TRUSTED like every built-in.
    "tls_days",
)
BUILTIN_READINGS: tuple[str, ...] = SERVICE_READINGS + ("disk.<path>.used_ratio",)
DISK_READING_RE = re.compile(r"disk\.((?:[A-Za-z]:[/\\]|/)\S*)\.used_ratio")  # use fullmatch; the path is absolute (`/..` or `C:/..`)

TRUSTED = "TRUSTED"
UNTRUSTED = "UNTRUSTED"
# Declared reading kinds and their fixed trust. A built-in reading (probe, runtime or host source) is TRUSTED.
READING_TRUST: dict[str, str] = {
    "promql": TRUSTED, "probe": TRUSTED, "log_count": TRUSTED, "writable": TRUSTED,
    "log_text": UNTRUSTED, "http_body": UNTRUSTED,
}
# A `writable` reading's `user`: the account the app's service runs as (a name or a number), as systemd's `User=` writes it.
WRITABLE_USER_RE = r"^[A-Za-z0-9_][A-Za-z0-9_.@-]{0,63}$"

# Platform kinds whose API key Clockbot cannot always narrow: only these may carry `accept_wide_key`.
CREDENTIAL_KINDS = ("k8s", "vercel", "render", "railway", "netlify", "cloudflare", "fly", "heroku")
ALERT_KINDS = ("builtin", "alertmanager", "grafana", "generic", "uptime_kuma", "sentry", "checkly", "sns")
LOG_SOURCES = ("docker", "systemd", "none")

# Every ranged number in the file, in one place: the field's constraint and the words of its refusal both read it.
RANGES: dict[str, tuple[int, int]] = {
    "hold_s": (0, 600), "for_s": (0, 3600), "port": (1, 65535), "ratio": (0, 1),
    "min_replicas": (0, 10000), "max_replicas": (1, 10000), "max_len": (1, 200),
    "resolve_after_s": (60, 86400), "max_skew_s": (1, 3600), "timeout_s": (1, 600),
    "within_s": (1, 600), "min_previous_live_s": (60, 3600), "start_s": (0, 600),
}

# A probe reading's sampling, and the words of each refusal (a probe's `timeout_s` is in seconds, not the action's).
PROBE_WORDS: dict[str, str] = {
    "samples": "`samples` must be a whole number from 1 to 5",
    "gap_s": "`gap_s` must be a number of seconds from 0.1 to 5",
    "fail_min": "`fail_min` must be a whole number from 1 to `samples` (at most 5)",
    "timeout_s": "`timeout_s` must be a number of seconds from 0.2 to 10",
    "follow": "`follow` must be true or false, written bare: a quoted \"true\" or the number 1 is not a yes (no quotes)",
}

PROBE_BUDGET_S = 8.0  # (z32) a declared probe reading, all its samples and gaps in the worst case, must fit one tick's probe budget

# Names the code's own checks use: a `when` line's `name:` is only a label, and may not pass for one of these.
# `already_in_place` is the new name of the `already:` check (G11); `flag_differs` stays reserved until the registry side has
# dropped it and the sealed p2 test (lane/p2-tests, test_z14) that still lists it is updated.
RESERVED_CHECK_NAMES: tuple[str, ...] = (
    "approved", "budget", "day_cap", "runbook_allows", "deploy_in_window", "deploy_still_active",
    "errors_on_new_version", "previous_version_healthy", "previous_release_available", "previous_release_warm",
    "healthy_before", "memory_high", "log_volume_full", "rotated_files_present", "dependency_failing",
    "dependency_healthy_window", "already_in_place", "flag_differs", "leak_recurred", "forbidden_call_refused",
    "dependencies_healthy", "docker_target", "failing_now", "name_unique", "page_action", "platform_idle",
    "previous_live_long_enough", "previous_release_id", "room_to_scale", "target_resolves", "trigger",
)
IDEMPOTENCY_TOKEN = "{idempotency_key}"  # reserved: the request's own key, for an http header or body value only
SERVICE_TOKEN = "{service}"              # in a restart or rollback `when`: the target this run acts on


def _ge_le(name: str) -> dict[str, int]:
    lo, hi = RANGES[name]
    return {"ge": lo, "le": hi}


def range_message(name: str) -> str:
    lo, hi = RANGES[name]
    if name == "ratio":
        return "`ratio` must be a number from 0 to 1 (0 itself is not allowed)"
    return f"`{name}` must be a whole number from {lo} to {hi}"


@dataclass(frozen=True)
class Reason:
    path: str          # dotted: actions.restart_web.mode
    line: int | None   # 1-based line in the file, from the YAML node marks
    message: str

    def __str__(self) -> str:
        where = self.path or "file"
        return f"{where} line {self.line}: {self.message}" if self.line else f"{where}: {self.message}"


class ProfileError(Exception):
    """The file was refused. `.reasons` holds every reason found, not only the first."""

    def __init__(self, reasons: list[Reason]):
        self.reasons = list(reasons)
        super().__init__("\n".join(str(r) for r in self.reasons) or "setup file refused")


def is_abs_path(p: str) -> bool:
    return PurePosixPath(p).is_absolute() or (PureWindowsPath(p).is_absolute() and bool(PureWindowsPath(p).drive))


def has_dot_dot(p: str) -> bool:
    """A `..` part in a path (either slash style): it would step out of the folder the owner named."""
    return ".." in re.split(r"[\\/]", p)


def _posix_host() -> bool:
    return os.name != "nt"


def _abs_path_without_dot_dot(p: str, what: str) -> str:
    if not is_abs_path(p):
        raise ValueError(f"{what} must be an absolute path")
    if has_dot_dot(p):
        raise ValueError(f"{what} must not hold a `..` part (it would step out of the folder you name)")
    return p


def _check_url(v: str, schemes: tuple[str, ...]) -> str:
    if re.search(r"\s", v):
        raise ValueError("a URL holds no spaces")
    try:
        u = urlsplit(v)
        port = u.port
    except ValueError:
        raise ValueError("not a valid URL") from None
    if u.scheme not in schemes:
        raise ValueError("URL scheme must be one of " + ", ".join(s + "://" for s in schemes))
    if not u.hostname:
        raise ValueError("URL has no host")
    if "@" in u.netloc:
        raise ValueError("a URL must not carry credentials (user:password@); use a key ending _env")
    if u.scheme == "tcp" and port is None:
        raise ValueError("a tcp:// URL needs a port")
    return v


_CFG = ConfigDict(extra="forbid", strict=True, frozen=True)
_T = TypeVar("_T")


def _as_tuple(v):
    """A YAML list becomes a tuple, so a loaded profile's lists cannot be changed in place."""
    if isinstance(v, (list, tuple)):
        return tuple(v)
    raise ValueError("Input should be a valid list")


Seq = Annotated[tuple[_T, ...], BeforeValidator(_as_tuple)]  # a list in the file, a tuple in the profile
Id = Annotated[str, StringConstraints(pattern=ID_RE)]
Name = Annotated[str, StringConstraints(pattern=NAME_RE)]


# ---- platforms -------------------------------------------------------------------------------------
class _Platform(BaseModel):
    model_config = _CFG
    accept_wide_key: bool = False  # the owner accepts the one `forbidden_call_refused` check that a wide key cannot meet


class Docker(_Platform):
    kind: Literal["docker"]
    project: Name
    service: Name


class Systemd(_Platform):
    kind: Literal["systemd"]
    unit: Name


class Process(_Platform):
    kind: Literal["process"]
    port: int = Field(**_ge_le("port"))


class K8s(_Platform):
    kind: Literal["k8s"]
    namespace: Name
    deployment: Name


class Vercel(_Platform):
    kind: Literal["vercel"]
    project: Name


class Render(_Platform):
    kind: Literal["render"]
    service: Name


class Railway(_Platform):
    kind: Literal["railway"]
    service: Name
    environment: Name


class Netlify(_Platform):
    kind: Literal["netlify"]
    site: Name


class Cloudflare(_Platform):
    kind: Literal["cloudflare"]
    worker: Name


class Fly(_Platform):
    kind: Literal["fly"]
    app: Name


class Heroku(_Platform):
    kind: Literal["heroku"]
    app: Name


class External(_Platform):
    """A service Clockbot only watches (a managed database, an outside API): no verb runs on it."""
    kind: Literal["external"]
    provider: str | None = Field(None, pattern=r"^[A-Za-z0-9_.-]{1,64}$")


class Demo(BaseModel):
    """The sandbox's own kind: free keys, and only legal in a file under sandbox/ (checked in load.py)."""
    model_config = ConfigDict(extra="allow", strict=True, frozen=True)
    kind: Literal["demo"]
    accept_wide_key: bool = False


Platform = Annotated[
    Union[Docker, Systemd, Process, K8s, Vercel, Render, Railway, Netlify, Cloudflare, Fly, Heroku, External, Demo],
    Discriminator("kind"),
]


# ---- the pieces ------------------------------------------------------------------------------------
class App(BaseModel):
    model_config = _CFG
    name: str = Field(min_length=1, max_length=64)
    description: str = Field("", max_length=300)  # owner-written, shown to the model
    hold_s: int = Field(30, **_ge_le("hold_s"))

    @field_validator("name", "description")
    @classmethod
    def _owner_words(cls, v, info):
        return _owner_text(v, info.field_name)  # the name is shown to the model beside the description


def _owner_text(v: str, what: str) -> str:
    """Owner text a prompt will show the model (G16): one line, no mark of untrusted text, nothing that reads like an order."""
    problem = owner_text_problem(v)
    if problem:
        raise ValueError(f"`{what}` is text a model reads, and {problem}")
    return v


def rule_words(v):
    """YAML 1.1 reads a bare on/off as a boolean: a rule's `on` or `off` is turned back into the word."""
    if isinstance(v, bool):
        return "on" if v else "off"
    if isinstance(v, dict):
        return {k: ("on" if x is True else "off" if x is False else x) for k, x in v.items()}
    return v


def _joins_non_latin(word: str, k: int) -> bool:
    """A ZWNJ or ZWJ at word[k] sits between two letters of a script other than Latin, Cyrillic and Greek (Persian
    `می\u200cخواهم` needs it); next to those scripts it could hide a word, and the owner-text rule refuses it there."""
    near = word[k - 1:k] + word[k + 1:k + 2] if k > 0 else ""
    return (0 < k < len(word) - 1 and len(near) == 2
            and all(unicodedata.category(c)[0] in "LM" and script_of(c) not in ("LATIN", "CYRILLIC", "GREEK") for c in near))


class Service(BaseModel):
    model_config = _CFG
    platform: Platform
    health: str | None = None
    depends_on: Seq[Id] = Field(default=(), max_length=64)
    members: Seq[Id] = Field(default=(), max_length=64)  # one level: the services this one stands for (checked in load.py)
    stateless: bool = False
    stateful: bool = False
    rollback_safe: bool = False
    logs: str | None = None
    start_s: int = Field(120, **_ge_le("start_s"))  # seconds a start may take before the service counts as down
    aka: Seq[str] = Field(default=(), max_length=8)  # other names people use for this service (intake claim matching only)
    rules: Any = Field(default_factory=dict)  # rule name -> off | on | {settings}; the service-level rules (load.py checks them)

    @field_validator("rules", mode="before")
    @classmethod
    def _rule_words(cls, v):
        return rule_words(v)

    @field_validator("rules")
    @classmethod
    def _rules_map(cls, v):
        if not isinstance(v, dict):
            raise ValueError("`rules` must be a map of rule name to off, on or settings")
        return v

    @field_validator("aka")
    @classmethod
    def _aka(cls, v):
        for i, word in enumerate(v):
            plain = all(unicodedata.category(ch)[0] in "LM" or unicodedata.category(ch) == "Nd" or ch in " -"
                        or (ch in "\u200c\u200d" and _joins_non_latin(word, k)) for k, ch in enumerate(word))
            named = any(unicodedata.category(ch)[0] == "L" or unicodedata.category(ch) == "Nd" for ch in word)
            if not (2 <= len(word) <= 40 and plain and named):
                raise ValueError(f"`aka` entry {i + 1} must be 2 to 40 characters of letters (any language), digits, space and `-`, "
                                 "with at least one letter or digit (at most 8 entries)")
            _owner_text(word, "aka")
        return v

    @field_validator("health")
    @classmethod
    def _health(cls, v):
        return v if v is None else _check_url(v, ("http", "https", "tcp"))

    @field_validator("logs")
    @classmethod
    def _logs(cls, v):
        if v is not None and v.startswith("file:") and is_abs_path(v[5:]):
            return _abs_path_without_dot_dot(v[5:], "a `file:` log path") and v
        if v is None or v in LOG_SOURCES:
            return v
        raise ValueError("logs must be one of " + ", ".join(LOG_SOURCES) + ", or file:<absolute path>")


class _Cond(BaseModel):
    """A reading, an operator and a number."""
    model_config = _CFG
    reading: str = Field(min_length=1, max_length=200)
    op: Literal["==", "!=", "<", "<=", ">", ">="]
    value: Any

    @field_validator("value")
    @classmethod
    def _value(cls, v):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not math.isfinite(v)) or abs(v) > 1.7e308:
            raise ValueError("value must be a finite number")
        return v


class Condition(_Cond):
    """One check on a named reading: used by `impact` and by an action's `when`."""
    for_s: int = Field(0, **_ge_le("for_s"))


class Check(Condition):
    """A `when` line: `name` is a label shown with the line, never the name of one of the code's own checks."""
    name: Id | None = None

    @field_validator("name")
    @classmethod
    def _label(cls, v):
        if v in RESERVED_CHECK_NAMES:
            raise ValueError(f"the check name {echo(v)} is reserved: the code's own checks use it; `name` is only a "
                             "label for this line, so pick another")
        return v


class Already(_Cond):
    """`already`: when this reads true, the switch is already in the state the action would set."""


class Confirm(_Cond):
    """`confirm`: polled after the call; the job fails if it never reads true within `within_s` seconds."""
    within_s: int = Field(..., **_ge_le("within_s"))


class Reading(BaseModel):
    """A declared reading: exactly one source key; its trust is fixed by that key."""
    model_config = _CFG
    promql: str | None = Field(None, min_length=1, max_length=2000)
    probe: str | None = None
    log_count: str | None = Field(None, min_length=1, max_length=500)
    log_text: str | None = Field(None, min_length=1, max_length=500)
    http_body: str | None = None
    writable: str | None = Field(None, min_length=1, max_length=1024)  # a folder: 1 while `user` can still write in it (host only)
    user: str | None = None  # writable only: the account the app's service runs as
    group: str | None = None  # writable only: the unit's Group=, when it sets one
    service: str | None = None  # whose logs, for log_count and log_text; load.py fills it in from the id prefix
    samples: int = Field(1, ge=1, le=5)  # probe only: how many times the URL is asked per reading
    gap_s: float = Field(1.0, ge=0.1, le=5, allow_inf_nan=False)  # probe only: seconds between samples
    fail_min: int = Field(1, ge=1)  # probe only: failed samples (of `samples`) that make the reading 0
    timeout_s: float = Field(3.0, ge=0.2, le=10, allow_inf_nan=False)  # probe only: seconds per sample
    follow: bool = False  # probe only (z33): follow up to 5 redirects to the same host name; up only when the last answer is 2xx
    label: str | None = Field(None, min_length=1, max_length=60)  # owner text a person (and the model) reads
    unit: Literal["ratio", "seconds", "count", "bytes", "flag", "per_second"] | None = None  # load.py fills the default from the id suffix

    @field_validator("label")
    @classmethod
    def _label_text(cls, v):
        return v if v is None else _owner_text(v, "label")

    @field_validator("fail_min")
    @classmethod
    def _fail_min(cls, v, info):
        samples = info.data.get("samples")
        if samples is not None and v > samples:
            raise ValueError(f"`fail_min` {v} is above `samples` {samples}; it is the number of failed samples "
                             "that make the reading fail, from 1 to `samples`")
        return v

    @field_validator("log_count", "log_text")
    @classmethod
    def _log_pattern(cls, v):
        """A log pattern is searched, not matched whole, so it needs no anchors; the engine rules are the same."""
        problem = engine_problem(v, whole=False) if v is not None else None
        if problem:
            raise ValueError("the log pattern " + problem)
        return v

    @field_validator("probe", "http_body")
    @classmethod
    def _url(cls, v):
        return v if v is None else _check_url(v, ("http", "https"))

    @field_validator("writable")
    @classmethod
    def _writable_path(cls, v):
        if v is None:
            return v
        if not v.startswith("/"):
            raise ValueError("a `writable` folder must be an absolute path starting with `/` (it is read on the host "
                             "Clockbot's ops API runs on)")
        if has_dot_dot(v):
            raise ValueError("a `writable` folder must not hold a `..` part (it would step out of the folder you name)")
        if norm_disk_path(v) != v:
            raise ValueError("a `writable` folder must be in its normal form (no trailing or repeated `/`, no `.` part)")
        if v == "/":
            raise ValueError("a `writable` folder is the app's own data folder, not `/`")
        return v

    @field_validator("user", "group")
    @classmethod
    def _writable_user(cls, v, info):
        if v is not None and not re.fullmatch(WRITABLE_USER_RE, v):
            raise ValueError(f"`{info.field_name}` is the account (or group) name or number the app's service runs as: "
                             "letters, digits, `_`, `.`, `@` and `-`, up to 64 characters")
        return v

    @model_validator(mode="after")
    def _one_kind(self):
        kinds = [k for k in READING_TRUST if getattr(self, k) is not None]
        if len(kinds) != 1:
            raise ValueError("a reading sets exactly one of " + ", ".join(READING_TRUST))
        if kinds[0] not in ("log_count", "log_text") and self.service is not None:
            raise ValueError("`service` belongs to log_count and log_text readings only")
        if kinds[0] == "writable" and self.user is None:
            raise ValueError("a writable reading needs `user`: the account the app's service runs as (`user: \"root\"` "
                             "when the unit sets no User=)")
        if kinds[0] != "writable" and (self.user is not None or self.group is not None):
            raise ValueError("`user` and `group` belong to a writable reading only")
        sampling = [f for f in PROBE_WORDS if f in self.model_fields_set]
        if kinds[0] != "probe" and sampling:
            raise ValueError(", ".join(f"`{f}`" for f in sampling) + (" belongs" if len(sampling) == 1 else " belong")
                             + f" to a probe reading only, not a {kinds[0]} reading")
        if kinds[0] == "probe":
            worst = self.samples * self.timeout_s + (self.samples - 1) * self.gap_s
            if round(worst, 9) > PROBE_BUDGET_S:
                gaps = self.samples - 1
                raise ValueError(
                    f"samples {self.samples} x timeout_s {self.timeout_s:g} + {gaps} {'gap' if gaps == 1 else 'gaps'} x "
                    f"{self.gap_s:g} s = {worst:g} s; a probe reading must finish within {PROBE_BUDGET_S:g} s, the "
                    "tick's probe budget (use fewer samples, a shorter timeout_s or a shorter gap_s)")
        return self

    @model_serializer(mode="wrap")
    def _dump(self, handler):
        out = handler(self)
        if self.kind != "probe":  # the sampling fields are a probe's alone: a dump leaves them out, so it reads back
            for f in PROBE_WORDS:
                out.pop(f, None)
        if self.kind != "writable":  # `user` and `group` are a writable reading's alone: an old reading dumps as it always did
            for f in ("writable", "user", "group"):
                out.pop(f, None)
        return out

    @property
    def kind(self) -> str:
        return next(k for k in READING_TRUST if getattr(self, k) is not None)

    @property
    def trust(self) -> str:
        return READING_TRUST[self.kind]


class Http(BaseModel):
    """A fixed HTTP call. The URL is a literal or the name of an environment variable."""
    model_config = _CFG
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    url: str | None = None
    url_env: str | None = None
    body: dict[str, Any] | None = None
    headers_env: dict[str, str] = Field(default_factory=dict)  # header name -> NAME of the env var holding its value
    headers: dict[str, str] = Field(default_factory=dict)  # header name -> `{idempotency_key}`, the only literal allowed

    @field_validator("headers")
    @classmethod
    def _literal_headers(cls, v):
        for name, value in v.items():
            _header_name(name)
            if value != IDEMPOTENCY_TOKEN:
                raise ValueError("a header value in `headers` can only be the reserved token `{idempotency_key}`; "
                                 "a value that comes from an environment variable goes in `headers_env`")
        return v

    @model_validator(mode="after")
    def _header_count(self):
        names = [n.lower() for n in list(self.headers_env) + list(self.headers)]
        if len(names) > 8:
            raise ValueError("an http call takes at most 8 headers in all (`headers_env` and `headers`)")
        if len(set(names)) != len(names):
            raise ValueError("a header is named once, in `headers_env` or in `headers`")
        return self

    @field_validator("headers_env")
    @classmethod
    def _headers(cls, v):
        if len(v) > 8:
            raise ValueError("`headers_env` takes at most 8 headers")
        for name in v:
            _header_name(name)
        return v

    @field_validator("url")
    @classmethod
    def _url(cls, v):
        return v if v is None else _check_url(v, ("http", "https"))

    @model_validator(mode="after")
    def _one_url(self):
        if (self.url is None) == (self.url_env is None):
            raise ValueError("an http call sets exactly one of `url` and `url_env`")
        return self


# A `{name}` that could be a param: the one whole-token rule (the action runner uses it too). Other braces are text.
PARAM_TOKEN_RE = re.compile(r"\{([A-Za-z][A-Za-z0-9_-]{0,63})\}")

SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "mksh", "ash", "fish", "csh", "tcsh", "busybox", "rbash",
                    "rsh", "cmd", "powershell", "pwsh", "yash"})
INTERPRETERS = frozenset({"python", "perl", "ruby", "node", "nodejs", "php", "lua", "deno", "bun", "rscript",
                          "osascript", "awk", "gawk", "mawk", "nawk", "sed", "pypy", "gdb", "vi", "vim", "nvim", "ex",
                          "tclsh", "java"})
RUNNERS = frozenset({"ssh", "su", "sudo", "doas", "runuser", "env", "xargs", "nohup", "setsid", "timeout", "nice",
                     "ionice", "chroot", "stdbuf", "flock", "systemd-run", "docker", "podman", "kubectl", "nsenter",
                     "watch", "tmux", "screen", "parallel", "find", "wsl", "script", "expect", "unbuffer",
                     "capsh", "dbus-run-session", "time", "strace", "ltrace", "setpriv", "unshare", "taskset", "chrt",
                     "numactl", "firejail", "bwrap", "git"})
# Programs that run text only through certain options: a regex param that is the value of one of these is refused.
COMMAND_OPTIONS: dict[str, tuple[str, ...]] = {
    "tar": ("--to-command", "--use-compress-program", "-I", "--checkpoint-action", "--info-script", "--new-volume-script"),
    "rsync": ("-e", "--rsh"),
}
# A short-option cluster that ends in one of these takes the next element as a command (`rsync -ae CMD`, `tar -xI CMD`).
_COMMAND_SHORT = {"tar": "I", "rsync": "e"}
RUNS_TEXT = SHELLS | INTERPRETERS | RUNNERS  # a regex param after one of these would be run as a command
_POWERSHELLS = ("powershell", "pwsh")
_PS_PLAIN_OPTIONS = ("-noprofile", "-noninteractive", "-nologo")


def program_text(element: str) -> str:
    """An argv element as Windows would name the file: an alternate data stream (`x.cmd::$DATA`, `x.cmd:stream`)
    cut off the last path part, and trailing dots and spaces dropped (Windows ignores them, so `x.cmd.` is `x.cmd`).
    A drive letter in front of the last part (`C:x.cmd`) is not a stream."""
    parts = re.split(r"([\\/])", element)
    name = re.sub(r"^[A-Za-z]:", "", parts[-1]) if len(parts) == 1 else parts[-1]
    drive = parts[-1][: len(parts[-1]) - len(name)]
    parts[-1] = drive + name.split(":", 1)[0].rstrip(". ")
    return "".join(parts)


def argv_base(element: str) -> str:
    """The program name of an argv element: lowercase, folder, `.exe` and a version suffix (`python3.12`,
    `python3.12m`) dropped, after the Windows spelling is undone (`program_text`)."""
    base = re.split(r"[\\/]", program_text(element))[-1].lower().removesuffix(".exe")
    return re.sub(r"[0-9]+(\.[0-9]+)*m?$", "", base)


def text_runner_before(argv: list[str], i: int) -> str | None:
    """What before argv[i] would run that element as text: a shell, interpreter or runner among the earlier
    elements, or the command option of tar or rsync just before it. None when nothing does."""
    for x in argv[:i]:
        if argv_base(x) in RUNS_TEXT:
            return f"`{argv_base(x)}`"
    if i > 0:
        prev = argv[i - 1]
        for j, x in enumerate(argv[:i - 1]):
            options = COMMAND_OPTIONS.get(argv_base(x))
            if options is None:
                continue
            short = _COMMAND_SHORT[argv_base(x)]
            if prev in options or (re.fullmatch(r"-[A-Za-z]+", prev) and prev.endswith(short)):
                return f"`{argv_base(x)} {prev}`"
    return None


_OPTION_VALUES = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-r", "-t", "-U", "--user", "--group", "--host", "--prompt",
             "--chdir", "--chroot", "--role", "--type", "--other-user", "--close-from"},
    "doas": {"-u", "-C", "--user"}, "env": {"-u", "-C", "-S", "--unset", "--chdir", "--split-string"},
    "nice": {"-n", "--adjustment"}, "ionice": {"-c", "-n", "-p", "--class", "--classdata", "--pid"},
    "timeout": {"-k", "-s", "--kill-after", "--signal"}, "runuser": {"-u", "-g", "-G", "-l", "--user", "--group", "--chdir"},
    "chroot": {"--userspec", "--groups"}, "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
}


def program_positions(argv: list[str]) -> set[int]:
    """Where a program name stands in argv: element 0, and the first program after each runner (options, their
    values, `VAR=value` words and a bare number such as `timeout 5` skipped)."""
    pos = {0}
    for j, e in enumerate(argv):
        base = argv_base(e)
        if base not in RUNNERS:
            continue
        k = j + 1
        unknown = False  # an option this table does not know may take the next element as its value
        while k < len(argv):
            x = argv[k]
            if x.startswith("-"):
                if x in _OPTION_VALUES.get(base, ()):
                    k += 2
                else:
                    unknown = unknown or "=" not in x
                    k += 1
            elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", x) or re.fullmatch(r"[0-9]+(\.[0-9]+)?[smhd]?", x):
                k += 1
            else:
                pos.add(k)
                if unknown and k + 1 < len(argv) and not argv[k + 1].startswith("-"):
                    pos.add(k + 1)  # that element may have been a value, so the next one may be the program
                break
    return pos


def _powershell_problem(rest: list[str]) -> str | None:
    """PowerShell takes only `[-NoProfile|-NonInteractive|-NoLogo|-ExecutionPolicy <word>]... -File <absolute path>
    [args]`; anything else (`-Command`, `-enc`, `/Command`, an en dash, a bare argument) can be a shell string."""
    j = 0
    while j < len(rest):
        low = rest[j].lower()
        if low in _PS_PLAIN_OPTIONS:
            j += 1
        elif low == "-executionpolicy" and j + 1 < len(rest) and re.fullmatch(r"[A-Za-z]+", rest[j + 1]):
            j += 2
        elif low == "-file" and j + 1 < len(rest) and is_abs_path(rest[j + 1]) and not has_dot_dot(rest[j + 1]):
            return None
        else:
            break
    return ("PowerShell is run only as `[-NoProfile|-NonInteractive|-NoLogo|-ExecutionPolicy <word>]... "
            "-File <absolute path> [args]`")


def shell_problem(argv: list[str]) -> str | None:
    """Why argv would hand a string to a shell, or None. `cmd` and batch files never; PowerShell only with -File;
    any other shell never with a command flag (a short-option cluster holding `c`: `-c`, `-ec`, `-lc`)."""
    here = program_positions(argv)
    for i, e in enumerate(argv):
        base = argv_base(e)
        batch = program_text(e).lower().endswith((".bat", ".cmd"))
        if i not in here and (base in ("cmd", *_POWERSHELLS) or batch):
            continue  # an argument that merely names cmd, pwsh or a batch file (`apt-get install pwsh`) is text
        if base == "cmd":
            return "argv names `cmd`, a shell; there is no safe use of it in a setup file"
        if batch:
            return "argv names a batch file (.bat or .cmd), which is a shell script"
        if base in _POWERSHELLS:
            problem = _powershell_problem(argv[i + 1:])
            if problem:
                return f"argv runs the shell `{base}` in a way that can take a shell string: {problem}"
        elif base in SHELLS:
            for x in argv[i + 1:]:
                if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", x):
                    return f"argv runs a shell with a command flag (`{base} {x}`); a shell string is refused"
    return None


_SHELL_META = (";", "$(", "${", "`", "&&", "||", "|", "\n", "\r")
BUDGET_RE = re.compile(r"([0-9]{1,3})/(h|day)")


def _engine(pattern: str) -> SchemaValidator:
    return SchemaValidator(core_schema.str_schema(pattern=pattern, regex_engine="rust-regex"))


@functools.lru_cache(maxsize=1024)
def rust_rx(pattern: str) -> SchemaValidator:
    r"""A whole-value matcher for an owner's regex, run by the Rust regex engine (linear time: no pattern can make
    a request value stall the gate). `\A(?:...)\z` is the meaning of `re.fullmatch`: the pattern is one unit, so
    `^a|b$` does not match `xb`, and `\z` lets no trailing newline through. Compiled once, then cached."""
    return _engine(r"\A(?:" + pattern + r")\z")


def _possessive(pattern: str) -> bool:
    """An unescaped possessive quantifier (`++`, `*+`, `?+`, `}+`): the Rust engine reads it more loosely than
    Python does, so the two engines would disagree."""
    i, in_class = 0, False
    while i < len(pattern):
        c = pattern[i]
        if c == "\\":
            i += 2
            continue
        if in_class:
            in_class = c != "]"
        elif c == "[":
            in_class = True
            if pattern[i + 1:i + 2] == "^":
                i += 1
            if pattern[i + 1:i + 2] == "]":
                i += 1
        elif c in "+*?}" and pattern[i + 1:i + 2] == "+":
            return True
        i += 1
    return False


MAX_PATTERN = 512            # characters in an owner's pattern
COMPILE_BUDGET_S = 1.0       # seconds one load may spend compiling patterns, all together
_budget: contextvars.ContextVar[list[float] | None] = contextvars.ContextVar("compile_budget", default=None)
_WAY_OUT = ("write the allowed characters as a class, like `^[a-z0-9-]{1,63}$`; to rule out values, list the allowed "
            "ones in an `enum`")


def engine_problem(pattern: str, whole: bool) -> str | None:
    """Why the linear-time engine cannot run an owner's pattern the way Python would, or None. `whole` also builds
    the whole-value matcher a request param uses (`rust_rx`). Over 512 characters is refused before any compile,
    and inside `load()` the compiles together may take 1 s: a file cannot make the loader slow."""
    if len(pattern) > MAX_PATTERN:
        return f"is {len(pattern)} characters long; a pattern is at most {MAX_PATTERN}"
    if _possessive(pattern):
        return ("holds a possessive quantifier (`++`, `*+`, `?+`, `}+`); the linear-time engine and Python read it "
                "differently, so write it without")
    budget = _budget.get()
    if budget is not None and budget[0] <= 0:
        return (f"cannot be checked: the patterns in this file take too long to compile together (over "
                f"{COMPILE_BUDGET_S:g} s); use fewer, or shorter repeats (`{{n,m}}`)")
    started = time.perf_counter()
    try:
        _engine(pattern)  # on its own first: an unbalanced `)` must not hide inside the whole-value wrapper
        if whole:
            rust_rx(pattern)
    except SchemaError as e:
        text = str(e)
        why = text.strip().splitlines()[-1].removeprefix("error: ")[:160]
        if "size limit" in text:
            return ("is too large for the linear-time engine to compile; shorten its repeats (`{n,m}`) or use a "
                    "narrower class")
        feature = None
        if "look-around" in why:
            feature = "lookaround is not supported"
        elif "backreference" in why:
            feature = "backreferences are not supported"
        elif "(?>" in text or "unrecognized flag" in why:
            feature = "atomic groups are not supported"
        if feature:
            return (f"does not compile with the linear-time engine ({feature}); lookaround, backreferences and atomic "
                    f"groups are not available: {_WAY_OUT}")
        return f"does not compile with the linear-time engine ({why})"
    finally:
        if budget is not None:
            budget[0] -= time.perf_counter() - started
    return None


@functools.lru_cache(maxsize=1024)
def log_matcher(pattern: str) -> Callable[[str], bool]:
    """A function that says whether a log line holds the pattern (a search, not a whole-line match), run by the same
    linear-time engine and under the same rules as every owner pattern: no input line can make it stall, and a
    pattern the loader refuses raises ValueError here. Cached per pattern. A line that is not text is no match."""
    problem = engine_problem(pattern, whole=False)
    if problem:
        raise ValueError("the log pattern " + problem)
    validator = _engine(pattern)

    def matches(line: str) -> bool:
        if not isinstance(line, str):
            return False
        try:
            validator.validate_python(line)
        except PydanticValidationError:
            return False
        return True

    return matches


def _anchored(pattern: str) -> bool:
    """`^...$` with the final `$` not escaped (`\\$` is a literal dollar; `\\\\$` is a backslash, then the anchor)."""
    if not (pattern.startswith("^") and pattern.endswith("$")):
        return False
    slashes, i = 0, len(pattern) - 2
    while i >= 0 and pattern[i] == "\\":
        slashes, i = slashes + 1, i - 1
    return slashes % 2 == 0


class Param(BaseModel):
    """One request param of an action: text only, from an enum or a regex (contract section 8)."""
    model_config = _CFG
    enum: Seq[str] | None = None
    regex: str | None = Field(None, min_length=1)
    max_len: int | None = Field(None, **_ge_le("max_len"))

    @field_validator("enum")
    @classmethod
    def _enum(cls, v):
        if v is not None and not v:
            raise ValueError("`enum` needs at least one value")
        for i, value in enumerate(v or ()):
            problem = plain_text_problem(value)
            if problem:
                raise ValueError(f"`enum` value {i + 1} is text the agent is shown, and {problem}")
        return v

    @field_validator("regex")
    @classmethod
    def _regex(cls, v):
        if v is None:
            return v
        if not _anchored(v):
            raise ValueError("`regex` must be anchored: it starts with ^ and ends with $ (an escaped \\$ does not count)")
        problem = engine_problem(v, whole=True)
        if problem:
            raise ValueError("`regex` " + problem)
        return v

    @model_validator(mode="after")
    def _shape(self):
        if (self.enum is None) == (self.regex is None):
            raise ValueError("a param sets exactly one of `enum` and `regex`")
        if self.regex is not None and self.max_len is None:
            raise ValueError("a `regex` param needs `max_len` (the longest value it accepts, from 1 to 200)")
        if self.regex is None and self.max_len is not None:
            raise ValueError("`max_len` belongs to a `regex` param only")
        return self


CAUSES = ("bad_deploy", "disk_fill", "memory_leak", "dependency_down", "dependency_slow", "service_down", "overload", "unknown")


class Action(BaseModel):
    """One action: a closed verb, bound to services by `targets`, with a mode. Per-verb field rules and
    ceilings are checked in load.py against the verb table."""
    model_config = _CFG
    verb: str = Field(min_length=1, max_length=64)
    targets: Seq[Id] = Field(default=(), max_length=64)
    mode: Literal["watch", "ask", "auto"] = "watch"
    budget: str | None = None
    budget_scope: Literal["target", "action"] = "action"  # one budget for the action, or one per target service
    when: Seq[Check] = Field(default=(), max_length=32)
    min_previous_live_s: int = Field(600, **_ge_le("min_previous_live_s"))  # rollback: the previous release's live time
    already: Already | None = None
    confirm: Confirm | None = None
    # The A1 alias (the sandbox's bridge to the built-in table's op names) is gone with that table: the loader refuses
    # an `alias` line in any file (load.py, ALIAS_GONE). The field stays, always None, only because the sealed
    # tests/sandbox/test_p7_sandbox_file.py reads `a.alias is None`; it can go when that test is re-sealed.
    alias: None = None
    undo: Id | None = None
    reversible: bool = False
    irreversible: bool = False
    argv: Seq[str] | None = Field(None, max_length=64)
    http: Http | None = None
    folder: Any = None  # one absolute path, or a map {target: absolute path} (compress_logs)
    ratio: float | None = Field(None, gt=0, le=1)
    min_replicas: int | None = Field(None, **_ge_le("min_replicas"))
    max_replicas: int | None = Field(None, **_ge_le("max_replicas"))
    timeout_s: int = Field(60, **_ge_le("timeout_s"))  # the action runner's limit for a set_switch or run_action
    params: dict[Id, Param] = Field(default_factory=dict)
    params_one_of: Seq[dict[str, str]] = Field(default=())  # () = any combination of the declared params
    description: str = Field("", max_length=200)  # owner text the model reads; stored, never parsed
    cause: Literal[CAUSES] | None = None  # a report label only; the default by verb is the agent's, not the loader's
    degrades: bool = False  # the app runs reduced while this switch is on (set_switch and run_action only)

    @field_validator("description")
    @classmethod
    def _description(cls, v):
        return _owner_text(v, "description")

    @property
    def offered(self) -> bool:
        """False when a declared param is a `regex`: its value has no source the agent may use (contract 6c)."""
        return not any(p.regex is not None for p in self.params.values())

    @field_validator("budget", mode="before")
    @classmethod
    def _budget(cls, v):
        if v is None:
            return v
        m = BUDGET_RE.fullmatch(v) if isinstance(v, str) else None
        if not (m and 1 <= int(m.group(1)) <= 100):
            raise ValueError('budget must be a string like "<n>/h" or "<n>/day", n from 1 to 100')
        return v

    @field_validator("params_one_of", mode="before")
    @classmethod
    def _one_of(cls, v):
        if v is None:  # a dumped profile writes "no combinations given" as null
            return ()
        if isinstance(v, (list, tuple)) and not v:
            raise ValueError("`params_one_of` lists the allowed combinations; an empty list allows none "
                             "(leave the key out to allow any combination)")
        return v

    @field_serializer("params_one_of")
    def _dump_one_of(self, v):
        return list(v) if v else None  # so that model_validate(model_dump()) reads it as not given

    def all_params(self) -> dict[str, Param]:
        """The declared params, plus the implicit `service` (an enum of the targets, in order) when the action
        has more than one target, plus `replicas` (digits) on a `scale` action."""
        out: dict[str, Param] = dict(self.params)
        if len(self.targets) > 1:
            out["service"] = Param(enum=list(self.targets))
        if self.verb == "scale":  # the request names the count; check_request holds it to [min, max]
            out["replicas"] = Param(regex="^[0-9]+$", max_len=5)
        return out

    @field_validator("folder", mode="before")
    @classmethod
    def _folder(cls, v):
        if v is None:
            return v
        if isinstance(v, str):
            if len(v) > 1024:
                raise ValueError("folder is at most 1024 characters")
            return norm_disk_path(_abs_path_without_dot_dot(v, "folder"))  # the disk normal form (X1)
        if isinstance(v, dict):
            for key, path in v.items():
                if not (isinstance(key, str) and re.fullmatch(ID_RE, key)):
                    raise ValueError(f"a folder map is keyed by service id; {echo(key)} is not one")
                if not isinstance(path, str) or len(path) > 1024:
                    raise ValueError(f"folder for {echo(key)} must be an absolute path (text, at most 1024 characters)")
                _abs_path_without_dot_dot(path, f"folder for {echo(key)}")
            return {key: norm_disk_path(path) for key, path in v.items()}
        raise ValueError("folder is one absolute path, or a map of target service id to absolute path")

    def folder_for(self, target: str) -> str | None:
        """The folder this action uses on one target: the single path, or that target's entry in the map."""
        if isinstance(self.folder, dict):
            return self.folder.get(target)
        return self.folder

    @field_validator("argv", mode="before")
    @classmethod
    def _argv_not_a_string(cls, v):
        if isinstance(v, str):
            raise ValueError("argv must be a list (the command, then one element per argument); "
                             "a shell string is refused")
        return v

    @field_validator("argv")
    @classmethod
    def _argv(cls, v):
        if v is None:
            return v
        if not v:
            raise ValueError("argv is a list: the command, then one element per argument")
        if not v[0] or not is_abs_path(v[0]) or (_posix_host() and not v[0].startswith("/")):
            raise ValueError("argv[0] must be an absolute path to the command (not a name looked up on PATH)"
                             + (": on this host it must start with `/`" if _posix_host() else ""))
        if has_dot_dot(v[0]):
            raise ValueError("argv[0] must not hold a `..` part (it would step out of the folder you name)")
        for i, e in enumerate(v):
            bad = next((m for m in _SHELL_META if m in e), None)
            if bad is not None:
                raise ValueError(
                    f"argv[{i}] holds the shell character `{bad.strip() or 'newline'}`; argv is run without a "
                    "shell, so a shell string is refused (one list element per argument)")
        problem = shell_problem(v)
        if problem is not None:
            raise ValueError(problem)
        return v

    @model_validator(mode="after")
    def _replicas(self):
        if self.min_replicas is not None and self.max_replicas is not None and self.min_replicas > self.max_replicas:
            raise ValueError("min_replicas is above max_replicas")
        return self


_DOTTED_RE = re.compile(r"[A-Za-z0-9_-]{1,64}(\.[A-Za-z0-9_-]{1,64})*")
_HEADER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")


def _header_name(v: str | None) -> str | None:
    if v is not None and not _HEADER_RE.fullmatch(v):
        raise ValueError("a header name is letters, digits and `-` (like X-Grafana-Alerting-Signature)")
    return v


class _Source(BaseModel):
    """Every alert source: an id, and how long a sender that never resolves may stay firing."""
    model_config = _CFG
    id: Id
    resolve_after_s: int = Field(900, **_ge_le("resolve_after_s"))


class _Secured(_Source):
    secret_env: str  # the NAME of the env var holding the secret; the name's shape is checked in load.py


def norm_disk_path(p: str) -> str:
    """A disk path in its one normal form: no trailing slash (the root and a drive root keep one), no repeated slash,
    no `.` segment. `/var/log/`, `/var//log` and `/var/./log` are one disk, so they are one reading."""
    if p.startswith("/"):  # a POSIX path: repeated slashes and `.` segments collapse too
        return "/" + "/".join(part for part in p.split("/") if part not in ("", "."))
    drive = re.match(r"[A-Za-z]:[/\\]", p)
    if drive:  # a drive-letter path is written with `/` (`C:\x` is `C:/x`), collapsed the same way; the root `C:/` is kept
        return drive.group()[:2] + "/" + "/".join(part for part in re.split(r"[/\\]", p[2:]) if part not in ("", "."))
    stripped = p.rstrip("/")
    if not stripped:
        return "/"
    return stripped if is_abs_path(stripped) else stripped + "/"


class Disk(BaseModel):
    """A disk the DiskFilling rules watch: a path on the host Clockbot runs on, or `from: kit` (read from the kit's
    node_exporter through the file's `prometheus` block)."""
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, populate_by_name=True)
    path: str = Field(max_length=1024)
    from_: Literal["kit"] | None = Field(None, alias="from")

    @field_validator("path")
    @classmethod
    def _path(cls, v):
        return norm_disk_path(_abs_path_without_dot_dot(v, "a disk path"))


def _disk_item(v):
    return {"path": v} if isinstance(v, str) else v


class Builtin(_Source):
    kind: Literal["builtin"]
    # on | off | {<rule or WatcherBlind>: off | on | {settings}}; the map is checked against the table in load.py
    rules: Any = "on"
    disks: Seq[Annotated[Disk, BeforeValidator(_disk_item)]] = Field(default=(), max_length=16)
    free_hours: Literal["accept"] | None = None  # the owner accepts that Clockbot may use up a free plan's hours

    @field_validator("rules", mode="before")
    @classmethod
    def _rules(cls, v):
        return rule_words(v)

    @field_validator("rules")
    @classmethod
    def _rules_form(cls, v):
        if v in ("on", "off") or isinstance(v, dict):
            return v
        raise ValueError("`rules` must be `on`, `off`, or a map of rule name to off, on or settings")


class Alertmanager(_Secured):
    kind: Literal["alertmanager"]
    # above Alertmanager's default repeat_interval (4 h) plus 15 min: it sends `resolved` itself, expiry covers a lost one
    resolve_after_s: int = Field(15300, **_ge_le("resolve_after_s"))
    service_label: str = Field("service", min_length=1, max_length=64)


class Grafana(_Secured):
    kind: Literal["grafana"]
    resolve_after_s: int = Field(15300, **_ge_le("resolve_after_s"))  # as alertmanager: it sends `resolved` itself
    auth: Literal["signature", "bearer"]
    service_label: str = Field("service", min_length=1, max_length=64)
    signature_header: str = "X-Grafana-Alerting-Signature"
    timestamp_header: str | None = None
    max_skew_s: int = Field(300, **_ge_le("max_skew_s"))

    @field_validator("signature_header", "timestamp_header")
    @classmethod
    def _header(cls, v):
        return _header_name(v)


class Sentry(_Secured):
    kind: Literal["sentry"]


class UptimeKuma(_Secured):
    """A generic source whose field map is built in; it authenticates with a bearer secret."""
    kind: Literal["uptime_kuma"]


class Checkly(_Secured):
    kind: Literal["checkly"]
    max_skew_s: int = Field(900, **_ge_le("max_skew_s"))


class Sns(BaseModel):
    """Deferred: it needs an outbound certificate fetch that the ops API's egress does not yet allow."""
    model_config = ConfigDict(extra="allow", strict=True, frozen=True)
    kind: Literal["sns"]

    @model_validator(mode="after")
    def _deferred(self):
        raise ValueError("the sns source kind is deferred (it needs an outbound certificate fetch that is not built "
                         "yet); use alertmanager, grafana, sentry, checkly or generic")


class Fields(BaseModel):
    """Where a generic sender keeps each part of an alert: a dotted path into its JSON (`a.b.0.c`)."""
    model_config = _CFG
    items: str | None = None
    name: str
    status: str
    service: str
    fingerprint: str
    starts_at: str | None = None
    severity: str | None = None
    summary: str | None = None

    @field_validator("*")
    @classmethod
    def _dotted(cls, v):
        if v is not None and not _DOTTED_RE.fullmatch(v):
            raise ValueError("a field is a dotted path of words, like `data.events.0.name` "
                             "(letters, digits, `_` and `-`; each part up to 64 characters)")
        return v


class Generic(_Secured):
    kind: Literal["generic"]
    auth: Literal["bearer", "hmac"]
    max_skew_s: int = Field(300, **_ge_le("max_skew_s"))
    fields: Fields
    firing_values: Seq[str]
    resolved_values: Seq[str]
    ignored_values: Seq[str] = Field(default=())

    @field_validator("firing_values", "resolved_values")
    @classmethod
    def _not_empty(cls, v, info):
        if not v:
            raise ValueError(f"`{info.field_name}` needs at least one value")
        return v

    @model_validator(mode="after")
    def _no_overlap(self):
        lists = (("firing_values", self.firing_values), ("resolved_values", self.resolved_values),
                 ("ignored_values", self.ignored_values))
        out = []
        for i, (an, av) in enumerate(lists):
            for bn, bv in lists[i + 1:]:
                for v in dict.fromkeys(x for x in av if x in bv):
                    out.append(f"{echo(v)} is in both {an} and {bn}; a status means one thing")
        if out:
            raise ValueError("; ".join(out))
        return self


AlertSource = Annotated[
    Union[Builtin, Alertmanager, Grafana, Generic, UptimeKuma, Sentry, Checkly, Sns],
    Discriminator("kind"),
]


def _default_sources() -> list[Builtin]:
    return [Builtin(id="builtin", kind="builtin")]


class Alerts(BaseModel):
    model_config = _CFG
    sources: Seq[AlertSource] = Field(default_factory=lambda: tuple(_default_sources()), min_length=1, max_length=16)


class Page(BaseModel):
    model_config = _CFG
    kind: Literal["file", "ntfy", "slack", "webhook"]
    url_env: str | None = None
    path: str | None = Field(None, max_length=1024)
    secret_env: str | None = None  # the NAME of the env var holding a webhook's signing secret (webhook pages only)

    @model_validator(mode="after")
    def _kind_fields(self):
        if self.secret_env is not None and self.kind != "webhook":
            raise ValueError(f"`secret_env` belongs to a webhook page only, not a {self.kind} page")
        if self.kind == "file":
            if self.path is None or not is_abs_path(self.path):
                raise ValueError("a file page needs `path`, an absolute path")
            if self.url_env is not None:
                raise ValueError("a file page takes `path`, not `url_env`")
        else:
            if self.url_env is None:
                raise ValueError(f"a {self.kind} page needs `url_env` (the name of the env var holding the URL)")
            if self.path is not None:
                raise ValueError(f"a {self.kind} page takes `url_env`, not `path`")
        return self


class Prometheus(BaseModel):
    """Where every `promql` reading is asked: a URL, or the name of the env var that holds it."""
    model_config = _CFG
    url: str | None = None
    url_env: str | None = None

    @field_validator("url")
    @classmethod
    def _url(cls, v):
        return v if v is None else _check_url(v, ("http", "https"))

    @model_validator(mode="after")
    def _one_url(self):
        if (self.url is None) == (self.url_env is None):
            raise ValueError("`prometheus` sets exactly one of `url` and `url_env`")
        return self


class FrozenList(list):
    """A list that refuses every change: a loaded profile's runbook lists (plain lists, because the contract tests
    compare them to lists) cannot be edited in place."""

    def __init__(self, items=()):
        if getattr(self, "_built", False):
            raise TypeError("a loaded profile is read-only")
        super().__init__(items)
        self._built = True

    def _refuse(self, *args, **kwargs):
        raise TypeError("a loaded profile is read-only")

    __setitem__ = __delitem__ = __iadd__ = __imul__ = _refuse
    append = extend = insert = pop = remove = clear = sort = reverse = _refuse

    # Nothing can change it, so a copy may be the list itself; a pickle rebuilds it through __init__.
    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self

    def __reduce__(self):
        return (FrozenList, (list(self),))


def _represent_frozen(dumper, data):
    return dumper.represent_list(list(data))


for _dumper in (yaml.SafeDumper, yaml.Dumper, getattr(yaml, "CSafeDumper", None), getattr(yaml, "CDumper", None)):
    if _dumper is None:  # PyYAML without libyaml has no C dumpers
        continue
    _dumper.add_representer(FrozenList, _represent_frozen)


OFFERED_KEY_CAP = 200  # the most keys (an action, or an action and one of its targets) a file may offer the agent


def default_unit(reading_id: str) -> str:
    """The unit a declared reading has when it names none, from the last suffix of its id: `_per_s`, `_per_sec` or
    `_per_second` is a rate (`per_second`, checked before `_s`, so `memory_growth_bytes_per_s` is no latency),
    `_s`, `_sec` or `_seconds` (Prometheus' own base-unit name) is seconds, `_ratio` is a ratio, `_bytes` is bytes,
    anything else a count. The agent view uses this function, so the rule has one home."""
    if reading_id.endswith("_ratio"):
        return "ratio"
    if reading_id.endswith("_bytes"):
        return "bytes"
    if reading_id.endswith(("_per_s", "_per_sec", "_per_second")):
        return "per_second"
    if reading_id.endswith(("_s", "_sec", "_seconds")):
        return "seconds"
    return "count"


def offered_keys_of(actions: dict[str, Action], runbooks: dict[str, list[str]], runbook_fallback: str = "generated") -> list[str]:
    """The keys the agent may name to fix something, in file order: `<action id>` for an action with one target (or none),
    `<action id>:<target>` for each target of an action with two or more. An action is offered when an alert's runbook lists
    it, or (with `runbook_fallback: generated`) when a generated runbook can hold it (it has a target and a verb in
    VERB_ORDER); a `page` action and an action with a `regex` param (G12) are never offered."""
    listed = {a for ids in runbooks.values() for a in ids}
    out: list[str] = []
    for aid, a in actions.items():
        if a.verb == "page" or not a.offered:
            continue
        generated = runbook_fallback == "generated" and bool(a.targets) and a.verb in VERB_ORDER
        if aid not in listed and not generated:
            continue
        targets = list(dict.fromkeys(a.targets))
        out.extend(f"{aid}:{t}" for t in targets) if len(targets) >= 2 else out.append(aid)
    return out


def offered_keys(profile: "Profile") -> list[str]:
    """`offered_keys_of` for a loaded profile: the one place the agent side counts the keys it will offer."""
    return offered_keys_of(profile.actions, profile.runbooks, profile.runbook_fallback)


class Profile(BaseModel):
    """A loaded, cross-checked setup file. The profile is read-only: its list fields are tuples (the runbook lists
    are read-only lists), and callers never change its dicts (`services`, `actions`, `readings`, `runbooks`) or
    anything inside them."""
    model_config = _CFG
    version: Literal[1]
    app: App
    services: dict[str, Service]
    impact: Seq[Condition] = Field(default=())
    readings: dict[str, Reading] = Field(default_factory=dict)
    alerts: Alerts = Field(default_factory=Alerts)
    actions: dict[str, Action] = Field(default_factory=dict)
    runbooks: dict[str, Annotated[list[str], AfterValidator(FrozenList)]] = Field(default_factory=dict)
    page: Page | None = None
    prometheus: Prometheus | None = None
    runbook_fallback: Literal["generated", "none"] = "generated"  # an alert with no runbook of its own: generated, or nothing
    runbook_phases: dict[str, tuple[str, ...]] = Field(default_factory=dict)  # per runbook: any | firing | resolved, entry by entry
    recovery: dict[str, Seq[Condition]] = Field(default_factory=dict)  # alert name -> readings that must hold before it counts as recovered
    sha256: str

    def offered_keys(self) -> list[str]:
        """The keys the agent may offer, in file order (see `offered_keys_of`)."""
        return offered_keys(self)

    def mode_table(self) -> dict[str, str]:
        """Action id -> watch | ask | auto."""
        return {name: a.mode for name, a in self.actions.items()}

    def rule_settings(self, rule: str, service: str | None = None) -> dict | None:
        """What a built-in alert rule runs with for a service (or app-wide): the table's defaults, then the builtin
        source's `rules`, then the service's `rules`. None when the rule is off. It does not say whether the rule can
        apply to this service: the watch side (`settings.targets`) decides that. An unknown id raises KeyError."""
        from .rules import effective_settings
        return effective_settings(self, rule, service)

    def runbook_entries(self, alert_name: str, service: str | None) -> list[tuple[str, str]]:
        """`runbook_for` with each entry's phase: (action id, `any` | `firing` | `resolved`). A plain id is `any`
        (released by a firing or a recently resolved alert); a generated runbook is all `any`."""
        if service is None and len(self.services) == 1:
            service = next(iter(self.services))
        if service is None or service not in self.services:
            return []
        if alert_name in self.runbooks:
            ids = self.runbooks[alert_name]
            phases = self.runbook_phases.get(alert_name) or ("any",) * len(ids)
            return list(zip(ids, phases))
        if self.runbook_fallback == "none":
            return []
        rank = {v: i for i, v in enumerate(VERB_ORDER)}
        mine = [(rank[a.verb], i, name) for i, (name, a) in enumerate(self.actions.items())
                if service in a.targets and a.verb in rank]
        return [(name, "any") for _, _, name in sorted(mine)]

    def runbook_for(self, alert_name: str, service: str | None, phase: str | None = None) -> list[str]:
        """The actions to try for an alert on a service, in order: the alert's own runbook as listed, else the
        service's generated runbook (every action targeting it, in VERB_ORDER, file order within a verb), else [].
        No service is page only (`[]`); an app with one service defaults to it. An undeclared service is page only.
        With `runbook_fallback: none` an alert that has no runbook of its own gets `[]`. `phase` (`firing` or
        `resolved`) keeps the entries for that phase and the plain ones. `page` actions are not part of a generated
        runbook: page is what happens when none of these is met."""
        return [a for a, on in self.runbook_entries(alert_name, service) if phase is None or on in ("any", phase)]
