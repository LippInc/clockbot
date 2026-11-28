"""The setup file's models (schema v1). Strict: an unknown key anywhere fails, and no value is coerced.

Rules that need the whole file (an action naming a service, a ceiling word on a service) live in
`load.py`; rules that need one value only (a budget, an argv, a URL) live here.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Any, Literal, Union
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Discriminator, Field, StringConstraints, field_validator, model_validator

from .verbs import VERB_ORDER

ID_RE = r"^[A-Za-z][A-Za-z0-9_-]{0,63}$"          # service, action and source ids; no dot, so a reading splits cleanly
ENV_RE = r"^[A-Z][A-Z0-9_]{1,63}$"                # an environment variable name, never its value
NAME_RE = r"^[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}$"  # a platform's own name for a thing (unit, project, app ...)
READING_ID_RE = r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$"

# Built-in readings that exist for every declared service (`<service>.<name>`), and the host disk reading.
BUILTIN_READINGS: tuple[str, ...] = (
    "up", "latency_s", "running", "starts_10m", "oom", "memory_ratio", "last_change_at",
)
DISK_READING_RE = re.compile(r"^disk\.(\S+)\.used_ratio$")

TRUSTED = "TRUSTED"
UNTRUSTED = "UNTRUSTED"
# Declared reading kinds and their fixed trust. A built-in reading (probe, runtime or host source) is TRUSTED.
READING_TRUST: dict[str, str] = {
    "promql": TRUSTED, "probe": TRUSTED, "log_count": TRUSTED,
    "log_text": UNTRUSTED, "http_body": UNTRUSTED,
}

# Kinds whose sender must prove itself with a secret held in an environment variable.
ALERT_KINDS_WITH_SECRET = ("alertmanager", "grafana", "sentry", "checkly", "generic")
LOG_SOURCES = ("docker", "systemd", "none")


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
Id = Annotated[str, StringConstraints(pattern=ID_RE)]
Name = Annotated[str, StringConstraints(pattern=NAME_RE)]


# ---- platforms -------------------------------------------------------------------------------------
class _Platform(BaseModel):
    model_config = _CFG


class Docker(_Platform):
    kind: Literal["docker"]
    project: Name
    service: Name


class Systemd(_Platform):
    kind: Literal["systemd"]
    unit: Name


class Process(_Platform):
    kind: Literal["process"]
    port: int = Field(ge=1, le=65535)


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


class Demo(BaseModel):
    """The sandbox's own kind: free keys, and only legal in a file under sandbox/ (checked in load.py)."""
    model_config = ConfigDict(extra="allow", strict=True, frozen=True)
    kind: Literal["demo"]


Platform = Annotated[
    Union[Docker, Systemd, Process, K8s, Vercel, Render, Railway, Netlify, Cloudflare, Fly, Heroku, Demo],
    Discriminator("kind"),
]


# ---- the pieces ------------------------------------------------------------------------------------
class App(BaseModel):
    model_config = _CFG
    name: str = Field(min_length=1, max_length=64)
    description: str = Field("", max_length=300)  # owner-written, shown to the model
    hold_s: int = Field(30, ge=0, le=600)


class Service(BaseModel):
    model_config = _CFG
    platform: Platform
    health: str | None = None
    depends_on: list[Id] = Field(default_factory=list, max_length=64)
    stateless: bool = False
    stateful: bool = False
    rollback_safe: bool = False
    logs: str | None = None

    @field_validator("health")
    @classmethod
    def _health(cls, v):
        return v if v is None else _check_url(v, ("http", "https", "tcp"))

    @field_validator("logs")
    @classmethod
    def _logs(cls, v):
        if v is None or v in LOG_SOURCES or (v.startswith("file:") and is_abs_path(v[5:])):
            return v
        raise ValueError("logs must be one of " + ", ".join(LOG_SOURCES) + ", or file:<absolute path>")


class Condition(BaseModel):
    """One check on a named reading: used by `impact` and by an action's `when`."""
    model_config = _CFG
    reading: str = Field(min_length=1, max_length=200)
    op: Literal["==", "!=", "<", "<=", ">", ">="]
    value: Any
    for_s: int = Field(0, ge=0, le=3600)

    @field_validator("value")
    @classmethod
    def _value(cls, v):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise ValueError("value must be a finite number")
        return v


class Reading(BaseModel):
    """A declared reading: exactly one source key; its trust is fixed by that key."""
    model_config = _CFG
    promql: str | None = Field(None, min_length=1, max_length=2000)
    probe: str | None = None
    log_count: str | None = Field(None, min_length=1, max_length=500)
    log_text: str | None = Field(None, min_length=1, max_length=500)
    http_body: str | None = None
    service: str | None = None  # whose logs, for log_count and log_text

    @field_validator("probe", "http_body")
    @classmethod
    def _url(cls, v):
        return v if v is None else _check_url(v, ("http", "https"))

    @model_validator(mode="after")
    def _one_kind(self):
        kinds = [k for k in READING_TRUST if getattr(self, k) is not None]
        if len(kinds) != 1:
            raise ValueError("a reading sets exactly one of " + ", ".join(READING_TRUST))
        if kinds[0] in ("log_count", "log_text") and self.service is None:
            raise ValueError(f"a {kinds[0]} reading needs `service` (whose logs)")
        if kinds[0] not in ("log_count", "log_text") and self.service is not None:
            raise ValueError("`service` belongs to log_count and log_text readings only")
        return self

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

    @field_validator("url")
    @classmethod
    def _url(cls, v):
        return v if v is None else _check_url(v, ("http", "https"))

    @model_validator(mode="after")
    def _one_url(self):
        if (self.url is None) == (self.url_env is None):
            raise ValueError("an http call sets exactly one of `url` and `url_env`")
        return self


_SHELLS = {"sh", "bash", "dash", "zsh", "ash", "fish", "ksh", "csh", "tcsh", "cmd", "powershell", "pwsh"}
_SHELL_FLAGS = {"-c", "-lc", "-ic", "/c", "/k", "-command", "-encodedcommand"}
_SHELL_META = (";", "$(", "${", "`", "&&", "||", "|", "\n", "\r")
BUDGET_RE = re.compile(r"^([0-9]{1,3})/(h|day)$")


class Action(BaseModel):
    """One action: a closed verb, bound to services by `targets`, with a mode. Per-verb field rules and
    ceilings are checked in load.py against the verb table."""
    model_config = _CFG
    verb: str = Field(min_length=1, max_length=64)
    targets: list[Id] = Field(default_factory=list, max_length=64)
    mode: Literal["watch", "ask", "auto"] = "watch"
    budget: str | None = None
    when: list[Condition] = Field(default_factory=list, max_length=32)
    undo: Id | None = None
    reversible: bool = False
    irreversible: bool = False
    argv: list[str] | None = Field(None, max_length=64)
    http: Http | None = None
    folder: str | None = Field(None, max_length=1024)
    ratio: float | None = Field(None, gt=0, le=1)
    min_replicas: int | None = Field(None, ge=0, le=10000)
    max_replicas: int | None = Field(None, ge=1, le=10000)

    @field_validator("budget")
    @classmethod
    def _budget(cls, v):
        m = BUDGET_RE.match(v) if v is not None else None
        if v is not None and not (m and 1 <= int(m.group(1)) <= 100):
            raise ValueError("budget must be `<n>/h` or `<n>/day` with n from 1 to 100")
        return v

    @field_validator("folder")
    @classmethod
    def _folder(cls, v):
        if v is not None and not is_abs_path(v):
            raise ValueError("folder must be an absolute path")
        return v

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
        if not v[0] or not is_abs_path(v[0]):
            raise ValueError("argv[0] must be an absolute path to the command (not a name looked up on PATH)")
        for i, e in enumerate(v):
            bad = next((m for m in _SHELL_META if m in e), None)
            if bad is not None:
                raise ValueError(
                    f"argv[{i}] holds the shell character `{bad.strip() or 'newline'}`; argv is run without a "
                    "shell, so a shell string is refused (one list element per argument)")
        for i, e in enumerate(v):
            base = re.split(r"[\\/]", e)[-1].lower()
            base = base[:-4] if base.endswith(".exe") else base
            if base in _SHELLS and any(x.lower() in _SHELL_FLAGS for x in v[i + 1:]):
                raise ValueError(f"argv runs a shell with a command flag (`{base} -c`); a shell string is refused")
        return v

    @model_validator(mode="after")
    def _replicas(self):
        if self.min_replicas is not None and self.max_replicas is not None and self.min_replicas > self.max_replicas:
            raise ValueError("min_replicas is above max_replicas")
        return self


class AlertSource(BaseModel):
    model_config = _CFG
    id: Id
    kind: Literal["builtin", "alertmanager", "grafana", "sentry", "checkly", "sns", "generic"]
    rules: Literal["on", "off"] = "on"  # built-in alert rules for this source
    secret_env: str | None = None
    service_label: str | None = Field(None, min_length=1, max_length=64)  # label (or field) naming the service
    field_map: dict[str, str] | None = None  # generic JSON: our field -> their path
    resolve_after_s: int = Field(900, ge=1, le=86400)

    @field_validator("rules", mode="before")
    @classmethod
    def _rules(cls, v):
        # YAML 1.1 reads a bare on/off as a boolean.
        return ("on" if v else "off") if isinstance(v, bool) else v

    @model_validator(mode="after")
    def _kind_fields(self):
        if self.kind in ALERT_KINDS_WITH_SECRET and self.secret_env is None:
            raise ValueError(f"a {self.kind} source needs `secret_env` (the name of the env var holding its secret)")
        if self.kind == "builtin" and (self.secret_env or self.service_label or self.field_map):
            raise ValueError("the builtin source takes only `rules`")
        if self.field_map is not None and self.kind != "generic":
            raise ValueError("`field_map` belongs to a generic source only")
        return self


def _default_sources() -> list[AlertSource]:
    return [AlertSource(id="builtin", kind="builtin")]


class Alerts(BaseModel):
    model_config = _CFG
    sources: list[AlertSource] = Field(default_factory=_default_sources, min_length=1, max_length=16)


class Page(BaseModel):
    model_config = _CFG
    kind: Literal["file", "ntfy", "slack", "webhook"]
    url_env: str | None = None
    path: str | None = Field(None, max_length=1024)

    @model_validator(mode="after")
    def _kind_fields(self):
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


class Profile(BaseModel):
    """A loaded, cross-checked setup file."""
    model_config = _CFG
    version: Literal[1]
    app: App
    services: dict[str, Service]
    impact: list[Condition] = Field(default_factory=list)
    readings: dict[str, Reading] = Field(default_factory=dict)
    alerts: Alerts = Field(default_factory=Alerts)
    actions: dict[str, Action] = Field(default_factory=dict)
    runbooks: dict[str, list[str]] = Field(default_factory=dict)
    page: Page | None = None
    sha256: str

    def mode_table(self) -> dict[str, str]:
        """Action id -> watch | ask | auto."""
        return {name: a.mode for name, a in self.actions.items()}

    def runbook_for(self, alert_name: str, service: str | None) -> list[str]:
        """The actions to try for an alert, in order: the alert's own runbook as listed, else the service's
        generated runbook (every action targeting it, in VERB_ORDER, file order within a verb), else []."""
        if alert_name in self.runbooks:
            return list(self.runbooks[alert_name])
        if service is None or service not in self.services:
            return []
        rank = {v: i for i, v in enumerate(VERB_ORDER)}
        mine = [(rank[a.verb], i, name) for i, (name, a) in enumerate(self.actions.items())
                if service in a.targets and a.verb in rank]
        return [name for _, _, name in sorted(mine)]
