"""The Kubernetes driver (contract section 6): plain HTTPS to the API server with httpx, no client library.

A driver supplies steps and TRUSTED readings; it never decides. It can act only on a deployment the setup
file declares: `resolve()` is the only way a target becomes known to the driver, and `steps()` refuses any
target `resolve()` did not hand out, before any call.

API facts the code relies on (URLs and quotes are in the lane's return note):
  GET / PATCH   /apis/apps/v1/namespaces/{ns}/deployments/{name}
  GET / PATCH   /apis/apps/v1/namespaces/{ns}/deployments/{name}/scale
  GET           /apis/apps/v1/namespaces/{ns}/replicasets        (labelSelector)
  GET           /api/v1/namespaces/{ns}/pods                     (labelSelector)
  DELETE        /api/v1/namespaces/{ns}/pods/{name}              (check() only, with dryRun=All)
  GET           /apis/metrics.k8s.io/{v1|v1beta1}/namespaces/{ns}/pods   (optional)

Nothing a response says is echoed: a reason holds a status code, a fixed word and declared names only.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import ssl
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlsplit

import httpx

from clockbot.opsapi.jobs import CancelToken, Cancelled, StepFailed

from .base import Check, DriverError, DriverRefused, DriverStep, SystemClock

__all__ = ["K8sDriver"]

DEFAULT_API = "https://kubernetes.default.svc"
DEFAULT_TOKEN_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/token"
DEFAULT_CA_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"

REQUEST_TIMEOUT_S = 10.0          # one request, start to end (httpx times phases, so the driver times the whole request)
ROLLOUT_WAIT_S = 300.0            # a restart, rollback or scale waits this long for the rollout, then fails
POLL_S = 1.0                      # the rollout is polled this often
SLICE_S = 0.25                    # the cancel token is checked at least this often during any nap
CANCEL_POLL_S = 0.1               # a request in flight is dropped within this long of a cancel
CANCEL_BOUND_S = 0.5              # longest_wait_s: the worst case from a kill (token only) to the step stopping its own work
PATCH_STEP_LIMIT_S = 160.0        # a patch step makes up to three calls, each at worst a 10 s request, a 30 s retry nap and
                                  # a second 10 s request (150 s in all); it ends by then
RETRY_CAP_S = 30.0                # a 429 or 5xx is retried once, after the time it asks for (at most this)
WINDOW_S = 600.0                  # the 10-minute ring of starts_10m and the window of oom

SIDE_EFFECT_ROLLBACK = ("a rollback changes only the Deployment's pod template; a GitOps controller (Argo CD self-heal, "
                        "Flux) or the next apply puts the manifest's template (the release rolled back from) back, and "
                        "Clockbot does not change either")
SIDE_EFFECT_SCALE = ("a HorizontalPodAutoscaler on this Deployment overrides the count within seconds (its loop runs "
                     "every 15 s by default), and the next apply or GitOps sync of a manifest that sets replicas puts that "
                     "number back; Clockbot changes neither")
RESTARTED_AT = "kubectl.kubernetes.io/restartedAt"             # what `kubectl rollout restart` sets
REVISION = "deployment.kubernetes.io/revision"
REVISION_HISTORY = "deployment.kubernetes.io/revision-history"  # set on a ReplicaSet a rollback re-adopted
POD_TEMPLATE_HASH = "pod-template-hash"

PATCH_STRATEGIC = "application/strategic-merge-patch+json"
PATCH_MERGE = "application/merge-patch+json"
PATCH_JSON = "application/json-patch+json"

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}$")
_ID_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
_REPLICAS_RE = re.compile(r"^[0-9]{1,5}$")
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
_UNDECLARED = "clockbot-check-undeclared"

_QUANTITY_SUFFIX = {
    "Ki": Decimal(2) ** 10, "Mi": Decimal(2) ** 20, "Gi": Decimal(2) ** 30, "Ti": Decimal(2) ** 40,
    "Pi": Decimal(2) ** 50, "Ei": Decimal(2) ** 60,
    "n": Decimal("1e-9"), "u": Decimal("1e-6"), "m": Decimal("1e-3"), "": Decimal(1),
    "k": Decimal("1e3"), "M": Decimal("1e6"), "G": Decimal("1e9"), "T": Decimal("1e12"),
    "P": Decimal("1e15"), "E": Decimal("1e18"),
}
_QUANTITY_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(Ki|Mi|Gi|Ti|Pi|Ei|n|u|m|k|M|G|T|P|E)?$")


def parse_quantity(text: object) -> float | None:
    """A Kubernetes quantity ("128974848", "129M", "123Mi", "1.5Gi", "100e6") as a number, else None."""
    if not isinstance(text, str):
        return None
    m = _QUANTITY_RE.match(text)
    if m:
        return float(Decimal(m.group(1)) * _QUANTITY_SUFFIX[m.group(2) or ""])
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)[eE]([+-]?[0-9]{1,3})$", text)
    if m:
        try:
            return float(Decimal(m.group(1)) * Decimal(10) ** int(m.group(2)))
        except InvalidOperation:
            return None
    return None


def parse_time(text: object) -> float | None:
    """An RFC 3339 time as unix seconds, else None."""
    if not isinstance(text, str) or not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def image_pinned(image: object) -> bool:
    """True for a digest or a tag other than `latest`; no tag at all means `latest`."""
    if not isinstance(image, str) or not image:
        return False
    if "@" in image:
        return True
    last = image.rsplit("/", 1)[-1]
    if ":" not in last:
        return False
    return last.split(":", 1)[1] not in ("", "latest")


def _d(x: object) -> dict:
    return x if isinstance(x, dict) else {}


def _l(x: object) -> list:
    return x if isinstance(x, list) else []


def _int(x: object, default: int = 0) -> int:
    return x if isinstance(x, int) and not isinstance(x, bool) else default


def _shown(name: object) -> str:
    """A name for a message: only when it looks like a name (never a secret-shaped or odd string)."""
    return name if isinstance(name, str) and _NAME_RE.fullmatch(name) and len(name) < 64 else "<name>"


def _rfc3339(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _kget(obj: object, name: str):
    """A field of a Service-like object or of a plain mapping."""
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


class RequestTimeout(DriverError):
    """One request ran past its whole-request deadline (the reason names the method and path, never a body)."""


class K8sDriver:
    """Services with platform `k8s{namespace, deployment}`. `target` is the string `<namespace>/<deployment>`."""

    kind = "k8s"
    request_timeout_s = REQUEST_TIMEOUT_S
    rollout_wait_s = ROLLOUT_WAIT_S

    def __init__(self, api_url=None, token_file=None, ca_file=None, http=None, clock=None):
        env = os.environ
        self._api = (api_url or env.get("CLOCKBOT_K8S_API") or DEFAULT_API).rstrip("/")
        self._token_file = token_file or env.get("CLOCKBOT_K8S_TOKEN_FILE") or DEFAULT_TOKEN_FILE
        ca = ca_file or env.get("CLOCKBOT_K8S_CA_FILE") or DEFAULT_CA_FILE
        parts = urlsplit(self._api)
        if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in _LOOPBACK):
            raise DriverError("the API server URL must be https (plain http only to a loopback address)")
        if not parts.hostname:
            raise DriverError("the API server URL has no host")
        self._clock = clock or SystemClock()
        self._token: str | None = None
        self._load_token()
        if http is None:
            ctx = ssl.create_default_context(cafile=ca) if os.path.isfile(ca) else ssl.create_default_context()
            http = httpx.AsyncClient(verify=ctx, timeout=REQUEST_TIMEOUT_S)
        self._http = http
        self._metrics_version: str | None = None
        self._declared: dict[str, tuple[str, str]] = {}      # target -> (namespace, deployment)
        self._rings: dict[str, list[tuple[float, dict]]] = {}  # target -> [(time, {(pod uid, container): restarts})]

    # ---- credential and calls -------------------------------------------------------------------

    def _load_token(self) -> None:
        """Read the token file on every call. The file is the credential store (a pod's service account token is
        rotated in place by the kubelet); it is small, and reading it each time follows its content, not its
        modification time. Nothing else reads the credential."""
        try:
            with open(self._token_file, encoding="utf-8") as fh:
                self._token = fh.read().strip() or None
        except OSError:
            self._token = None

    def _path(self, ns: str, *rest: str) -> str:
        return "/apis/apps/v1/namespaces/" + quote(ns, safe="") + "/" + "/".join(quote(r, safe="") for r in rest)

    async def _nap(self, seconds: float, token: CancelToken | None) -> None:
        """Wait `seconds` in slices of at most SLICE_S, checking the cancel token before and after each slice."""
        left = seconds
        while left > 0:
            if token:
                token.check()
            step = min(SLICE_S, left)
            await self._clock.sleep(step)
            left -= step
        if token:
            token.check()

    async def _send(self, method: str, url: str, token: CancelToken | None, timeout_s: float = None, **kw) -> httpx.Response:
        """One request, raced against the cancel token and against REQUEST_TIMEOUT_S for the whole request (httpx
        times each phase, so a server that drips bytes could hold a request for ever)."""
        task = asyncio.ensure_future(self._http.request(method, url, **kw))
        task.add_done_callback(lambda t: t.cancelled() or t.exception())
        limit = REQUEST_TIMEOUT_S if timeout_s is None else min(REQUEST_TIMEOUT_S, timeout_s)
        deadline = time.monotonic() + limit
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=CANCEL_POLL_S)
                if done:
                    return task.result()
                if token is not None and token.cancelled:
                    raise Cancelled()
                if time.monotonic() >= deadline:
                    raise RequestTimeout(f"{method} {urlsplit(url).path} timed out after {limit:g} s")
        finally:
            if not task.done():
                task.cancel()

    async def _call(self, method: str, path: str, *, params: dict | None = None, body=None,
                    content_type: str | None = None, token: CancelToken | None = None,
                    trace: list | None = None, until: float | None = None) -> tuple[int, dict]:
        """One API call. A 429 or a 5xx is retried once after the time it asks for (at most RETRY_CAP_S, and never
        past `until`, a time on the driver's clock); any other status is returned to the caller. The trace gets
        the method and path (never the query)."""
        self._load_token()
        if not self._token:
            raise DriverError("no service account token is readable at the configured token file")
        headers = {"Authorization": "Bearer " + self._token, "Accept": "application/json"}
        content = None
        if body is not None:
            headers["Content-Type"] = content_type or "application/json"
            content = json.dumps(body).encode()
        if trace is not None:
            trace.append({"method": method, "path": path})
        for attempt in (1, 2):
            if token:
                token.check()
            left = None if until is None else max(0.05, until - self._clock.now())   # the request gets the time left
            try:
                r = await self._send(method, self._api + path, token, timeout_s=left, params=params, content=content,
                                     headers=headers, timeout=REQUEST_TIMEOUT_S)
            except httpx.HTTPError as exc:
                raise DriverError(f"{method} {path} failed: {type(exc).__name__}") from None
            if (r.status_code == 429 or r.status_code >= 500) and attempt == 1:
                try:
                    wait = float(r.headers.get("retry-after", "1"))
                except ValueError:
                    wait = 1.0
                wait = min(max(wait, 0.0), RETRY_CAP_S)
                if until is not None:
                    wait = min(wait, max(0.0, until - self._clock.now()))
                    if wait <= 0:
                        return r.status_code, {}
                await self._nap(wait, token)
                continue
            try:
                data = r.json() if r.content else {}
            except ValueError:
                data = {}
            return r.status_code, _d(data)
        raise AssertionError("unreachable")  # pragma: no cover

    def _fail(self, method: str, path: str, status: int) -> DriverError:
        return DriverError(f"{method} {path} returned {status}")

    # ---- targets --------------------------------------------------------------------------------

    @staticmethod
    def _platform(service) -> tuple[str, str]:
        """(namespace, deployment) of a Service, of its platform, or of a mapping of either."""
        plat = _kget(service, "platform") or service
        if _kget(plat, "kind") != "k8s":
            raise DriverRefused("this driver serves services with platform kind k8s only")
        ns, dep = _kget(plat, "namespace"), _kget(plat, "deployment")
        if not (isinstance(ns, str) and isinstance(dep, str) and _NAME_RE.fullmatch(ns) and _NAME_RE.fullmatch(dep)):
            raise DriverRefused("a k8s service names a namespace and a deployment")
        return ns, dep

    def _declared_target(self, target: object) -> tuple[str, str]:
        if not isinstance(target, str) or target not in self._declared:
            raise DriverRefused(f"{_shown(target)} is not a deployment this driver resolved from the setup "
                                "file; refused before any call")
        return self._declared[target]

    async def _get_deployment(self, ns: str, dep: str, trace: list | None = None,
                              token: CancelToken | None = None, until: float | None = None) -> dict:
        path = self._path(ns, "deployments", dep)
        status, data = await self._call("GET", path, token=token, trace=trace, until=until)
        if status == 404:
            raise DriverError(f"deployment {ns}/{dep} does not exist")
        if status != 200:
            raise self._fail("GET", path, status)
        meta = _d(data.get("metadata"))
        if data.get("kind") != "Deployment" or meta.get("name") != dep or meta.get("namespace") != ns:
            raise DriverError(f"the API server did not return the one deployment named {ns}/{dep}")
        return data

    async def resolve(self, service) -> str:
        """GET the deployment by its exact name: it must exist and be the one named (never a label search)."""
        ns, dep = self._platform(service)
        await self._get_deployment(ns, dep)
        target = f"{ns}/{dep}"
        self._declared[target] = (ns, dep)
        return target

    # ---- readings -------------------------------------------------------------------------------

    @staticmethod
    def _selector(dep: dict) -> dict | None:
        labels = _d(_d(_d(dep.get("spec")).get("selector")).get("matchLabels"))
        pairs = sorted((k, v) for k, v in labels.items() if isinstance(k, str) and isinstance(v, str))
        return {"labelSelector": ",".join(f"{k}={v}" for k, v in pairs)} if pairs else None

    @staticmethod
    def _owned_replicasets(dep: dict, items: list) -> list[dict]:
        uid = _d(dep.get("metadata")).get("uid")
        out = []
        for rs in items:
            for o in _l(_d(_d(rs).get("metadata")).get("ownerReferences")):
                if _d(o).get("kind") == "Deployment" and uid and _d(o).get("uid") == uid:
                    out.append(rs)
                    break
        return out

    @staticmethod
    def _revision(rs: dict) -> int | None:
        v = _d(_d(rs.get("metadata")).get("annotations")).get(REVISION)
        return int(v) if isinstance(v, str) and v.isdigit() else None

    @staticmethod
    def _template_key(rs: dict) -> str:
        """The pod template without what a restart or the controller adds (the restartedAt annotation and the
        pod-template-hash label): two ReplicaSets with the same key are one release."""
        t = json.loads(json.dumps(_d(_d(rs.get("spec")).get("template"))))
        meta = _d(t.get("metadata"))
        _d(meta.get("labels")).pop(POD_TEMPLATE_HASH, None)
        ann = _d(meta.get("annotations"))
        ann.pop(RESTARTED_AT, None)
        if "annotations" in meta and not ann:
            del meta["annotations"]
        return json.dumps(t, sort_keys=True)

    def _release_groups(self, owned: list[dict]) -> list[list[dict]]:
        """Releases, newest first, each as its ReplicaSets newest first. A restart makes a new ReplicaSet but not a
        new release, so neighbouring revisions whose templates differ only by restartedAt are one release."""
        ranked = sorted((rs for rs in owned if self._revision(rs) is not None), key=self._revision, reverse=True)
        groups: list[list[dict]] = []
        last = None
        for rs in ranked:
            key = self._template_key(rs)
            if groups and key == last:
                groups[-1].append(rs)                  # a neighbouring revision with the same template
            else:
                groups.append([rs])                    # the same template again after another release is a new release
            last = key
        return groups

    def _releases(self, owned: list[dict]) -> tuple[dict | None, dict | None]:
        """(newest ReplicaSet of the current release, newest ReplicaSet of the previous release)."""
        g = self._release_groups(owned)
        return (g[0][0] if g else None), (g[1][0] if len(g) > 1 else None)

    async def _list(self, path: str, params: dict | None, trace: list | None = None,
                    token: CancelToken | None = None) -> list | None:
        status, data = await self._call("GET", path, params=params, token=token, trace=trace)
        if status != 200:
            return None
        return _l(data.get("items"))

    @staticmethod
    def _acting(dep: dict, min_generation: int = 0) -> bool:
        """A rollout is in progress (the test `kubectl rollout status` waits on)."""
        meta, spec, st = _d(dep.get("metadata")), _d(dep.get("spec")), _d(dep.get("status"))
        want = _int(spec.get("replicas"), 1)
        updated, avail = _int(st.get("updatedReplicas")), _int(st.get("availableReplicas"))
        return (_int(st.get("observedGeneration")) < max(_int(meta.get("generation")), min_generation)
                or updated < want or avail < want or _int(st.get("replicas")) > updated)

    async def state(self, service) -> dict:
        """TRUSTED runtime readings. A key that cannot be read is left out (that reading is not_checked)."""
        ns, dep_name = self._platform(service)
        target = f"{ns}/{dep_name}"
        if target not in self._declared:
            await self.resolve(service)
        now = self._clock.now()
        dep = await self._get_deployment(ns, dep_name)
        spec, st = _d(dep.get("spec")), _d(dep.get("status"))
        want = _int(spec.get("replicas"), 1)
        ready = _int(st.get("readyReplicas"))
        out: dict = {"acting": 1 if self._acting(dep) else 0, "asleep": 1 if want == 0 else 0}
        if want > 0:                                   # a deployment scaled to zero is asleep: running is left out
            out["running"] = 1 if ready > 0 else 0          # contract z21: any ready replica; ready_ratio says how many
            out["ready_ratio"] = ready / want

        sel = self._selector(dep)
        rs_items = await self._list(self._path(ns, "replicasets"), sel)
        owned = self._owned_replicasets(dep, rs_items) if rs_items is not None else None
        pods = None
        if owned is not None:
            pod_items = await self._list(f"/api/v1/namespaces/{quote(ns, safe='')}/pods", sel)
            if pod_items is not None:
                uids = {_d(_d(rs).get("metadata")).get("uid") for rs in owned}
                uids.discard(None)
                pods = [p for p in pod_items
                        if any(_d(o).get("kind") == "ReplicaSet" and _d(o).get("uid") in uids
                               for o in _l(_d(_d(p).get("metadata")).get("ownerReferences")))]

        times: list[float] = []      # container start times of this deployment's own pods (last_change_at)
        if owned is not None:
            self._release_readings(out, owned)
        if pods is not None:
            self._pod_readings(out, target, pods, now, times)
            await self._memory_ratio(out, ns, pods, dep)
        if times:
            out["last_change_at"] = max(times)
        return out

    def _release_readings(self, out: dict, owned: list[dict]) -> None:
        # rollout_at: when the newest ReplicaSet of ANY kind was created, a `restartedAt`-only one (an operator's or
        # Clockbot's restart) included. release_at keeps its meaning for rollback (a restart is not a release); this is the
        # field a start-watching track holds off on, together with `acting`, because a restart replaces every pod.
        created = [parse_time(_d(_d(rs).get("metadata")).get("creationTimestamp")) for rs in owned]
        created = [t for t in created if t is not None]
        if created:
            out["rollout_at"] = max(created)
        groups = self._release_groups(owned)
        if not groups:
            return

        def start(group: list[dict]) -> float | None:
            """When a release began: the creation of its first ReplicaSet. A ReplicaSet a rollback re-adopted keeps
            its old creation time, so then (and when a time does not parse) it is not known."""
            created = []
            for rs in group:
                meta = _d(rs.get("metadata"))
                t = parse_time(meta.get("creationTimestamp"))
                if t is None or REVISION_HISTORY in _d(meta.get("annotations")):
                    return None
                created.append(t)
            return min(created)

        cur = groups[0][0]
        name = _d(cur.get("metadata")).get("name")
        if isinstance(name, str) and _ID_RE.fullmatch(name):
            out["release_id"] = name
        began = start(groups[0])
        if began is not None:
            out["release_at"] = began
        if len(groups) < 2:
            return                                     # no different release to go back to: previous_* left out
        prev_group = groups[1]
        prev = prev_group[0]
        pname = _d(prev.get("metadata")).get("name")
        if isinstance(pname, str) and _ID_RE.fullmatch(pname):
            out["previous_release_id"] = pname
        out["previous_release_available"] = 1
        tmpl = _d(_d(_d(prev.get("spec")).get("template")).get("spec"))
        images = [_d(c).get("image") for c in _l(tmpl.get("containers")) + _l(tmpl.get("initContainers"))]
        if images:
            out["previous_release_pinned"] = 1 if all(image_pinned(i) for i in images) else 0
        pbegan = start(prev_group)
        if began is not None and pbegan is not None and began >= pbegan:
            # DERIVED: the previous release served from the creation of its first ReplicaSet until the current one began.
            out["previous_release_live_s"] = began - pbegan

    def _pod_readings(self, out: dict, target: str, pods: list[dict], now: float, times: list[float]) -> None:
        """starts_10m = the restarts the platform made after an exit (container restartCount, init containers and
        native sidecars included) inside the window, for the busiest pod (contract z15 and z28).
        A deliberate restart or a deploy replaces the pod, so a restartCount is always a crash restart. A pod that
        started inside the window counts all its restarts at once. An older pod: first sight with count 0 is 0; a
        count above 0 whose last start is inside the window is unknown until that start is 10 min old; otherwise the
        restarts the ring saw. A young pod first seen late: its restarts before our first look are unknown (bounded by the
        count then) until that look is 10 min old. A count that goes down for the same pod uid adds the new count (z24), never subtracts.
        An unknown container blanks the reading only when its count could beat the busiest known pod."""
        # container key -> (restartCount, unknown until, early until, early count): `early` is a young pod's count at
        # our first look, whose restarts may reach into the window once the pod is older than it (z28)
        sample: dict[tuple, tuple[int, float, float, int]] = {}
        forced_blank = False
        pod_keys: dict[object, list[tuple]] = {}
        young: set[object] = set()
        oom = 0
        ring = [(t, smp) for t, smp in self._rings.get(target, []) if now - t <= WINDOW_S]
        latest: dict = {}
        for _, smp in ring:
            latest.update(smp)
        for pod in pods:
            meta, status = _d(_d(pod).get("metadata")), _d(_d(pod).get("status"))
            uid = meta.get("uid") or meta.get("name")
            t0 = parse_time(status.get("startTime")) or parse_time(meta.get("creationTimestamp"))
            if t0 is not None:
                if 0 <= now - t0 <= WINDOW_S:
                    young.add(uid)
            pod_keys.setdefault(uid, [])
            pod_firsts: list[float] = []      # starts of containers that never restarted: the pod's first run
            pod_restarts: list[float] = []    # current starts of containers the platform restarted
            for group in ("initContainerStatuses", "containerStatuses"):
                for cs in _l(status.get(group)):
                    cs = _d(cs)
                    key = (uid, group, cs.get("name"))
                    raw = cs.get("restartCount")
                    if isinstance(raw, int) and not isinstance(raw, bool):
                        count = raw
                    elif key in latest:
                        count = latest[key][0]                 # a partial answer without a count keeps the last one (z24)
                    else:
                        forced_blank = True                    # never seen with a count: nothing to say about this container
                        continue
                    pod_keys[uid].append(key)
                    st_ = _d(cs.get("state"))
                    term = _d(_d(cs.get("lastState")).get("terminated"))
                    stamps = [parse_time(_d(st_.get("running")).get("startedAt")),
                              parse_time(_d(st_.get("terminated")).get("startedAt")),
                              parse_time(_d(st_.get("terminated")).get("finishedAt")),
                              parse_time(term.get("startedAt")), parse_time(term.get("finishedAt"))]
                    stamps = [x for x in stamps if x is not None]
                    last_start = max(stamps) if stamps else None
                    # last_change_at: when a container of this deployment last STARTED (the current run's start, or the last
                    # run's start while it waits in back-off); never an exit time, a condition flip or a pod or ReplicaSet
                    # creation. A pod's first run is ONE start (its earliest container start, an init container included);
                    # after that only a container restart (restartCount above 0) moves it.
                    cstarts = [x for x in (parse_time(_d(st_.get("running")).get("startedAt")),
                                           parse_time(_d(st_.get("terminated")).get("startedAt")),
                                           parse_time(term.get("startedAt"))) if x is not None]
                    if cstarts:
                        (pod_restarts if count > 0 else pod_firsts).append(max(cstarts))
                    fin = parse_time(term.get("finishedAt"))
                    if term.get("reason") == "OOMKilled" and fin is not None and 0 <= now - fin <= WINDOW_S:
                        oom = 1
                    if uid in young:
                        unknown_until = 0.0                    # started inside the window: every restart is inside it
                    elif key in latest:
                        unknown_until = latest[key][1]         # carried: what was unknown stays unknown until then
                    elif count == 0:
                        unknown_until = 0.0
                    else:
                        unknown_until = (last_start + WINDOW_S) if last_start is not None else now + WINDOW_S
                    if key in latest:
                        early_until, early_count = latest[key][2], latest[key][3]
                    elif uid in young and count > 0:
                        early_until, early_count = now + WINDOW_S, count     # first look at a young pod that already restarted
                    else:
                        early_until, early_count = 0.0, 0
                    sample[key] = (count, unknown_until, early_until, early_count)
            if pod_firsts or pod_restarts:
                times.append(max(min(pod_firsts) if pod_firsts else float("-inf"),
                                 max(pod_restarts) if pod_restarts else float("-inf")))

        def restarts(key) -> int:
            """Restarts of one container inside the window: the steps of its counts, a drop adding the new count."""
            seen = [smp[key][0] for _, smp in ring if key in smp]
            now_count = sample[key][0]
            prev = 0 if key[0] in young else (seen[0] if seen else now_count)
            total = 0
            for c in (seen[1:] if key[0] not in young and seen else seen) + [now_count]:
                total += c - prev if c >= prev else c
                prev = c
            return total

        known: dict[object, int] = {}
        unknown_bound: dict[object, int] = {}
        for uid, keys in pod_keys.items():
            known[uid] = 0
            for key in keys:
                count, unknown_until, early_until, early_count = sample[key]
                if now < unknown_until:
                    unknown_bound[uid] = unknown_bound.get(uid, 0) + count     # its restarts in the window are at most its count
                else:
                    known[uid] += restarts(key)
                    if uid not in young and now < early_until:
                        # first looked at when the pod was young: its restarts before that look may be inside the window
                        unknown_bound[uid] = unknown_bound.get(uid, 0) + early_count
        busiest = max(known.values(), default=0)
        blank = forced_blank or any(known[uid] + extra > busiest for uid, extra in unknown_bound.items())
        ring.append((now, sample))
        self._rings[target] = ring
        if not blank:
            out["starts_10m"] = busiest
        out["oom"] = oom

    async def _memory_ratio(self, out: dict, ns: str, pods: list[dict], dep: dict) -> None:
        """Worst container usage / memory limit. Left out when metrics-server is absent or a limit is missing."""
        tmpl = _d(_d(_d(dep.get("spec")).get("template")).get("spec"))
        limits: dict[str, float] = {}
        for c in _l(tmpl.get("containers")):
            lim = parse_quantity(_d(_d(_d(c).get("resources")).get("limits")).get("memory"))
            if not lim:
                return
            limits[_d(c).get("name")] = lim
        if not limits or not pods:
            return
        names = {_d(_d(p).get("metadata")).get("name") for p in pods}
        items = None
        order = [self._metrics_version] if self._metrics_version else []
        order += [v for v in ("v1", "v1beta1") if v not in order]
        for ver in order:
            items = await self._list(f"/apis/metrics.k8s.io/{ver}/namespaces/{quote(ns, safe='')}/pods", None)
            if items is not None:
                self._metrics_version = ver             # remember which version answered
                break
        else:
            self._metrics_version = None
        ratios = []
        for it in items or []:
            if _d(_d(it).get("metadata")).get("name") not in names:
                continue
            for c in _l(_d(it).get("containers")):
                use = parse_quantity(_d(_d(c).get("usage")).get("memory"))
                lim = limits.get(_d(c).get("name"))
                if use is not None and lim:
                    ratios.append(use / lim)
        if ratios:
            out["memory_ratio"] = max(ratios)

    # ---- steps ----------------------------------------------------------------------------------

    def steps(self, verb: str, target, params: dict | None = None) -> list[DriverStep]:
        params = params or {}
        if verb == "compress_logs":
            raise DriverRefused("k8s cannot compress logs inside a pod; declare a run_action on the node "
                                "that holds the log files instead")
        if verb not in ("restart", "rollback", "scale"):
            raise DriverRefused("the k8s driver does verbs restart, rollback and scale only")
        ns, dep = self._declared_target(target)
        if verb == "restart":
            return self._restart_steps(ns, dep)
        if verb == "rollback":
            prev = params.get("previous_release_id")
            if not (isinstance(prev, str) and _ID_RE.fullmatch(prev)):
                raise DriverRefused("rollback needs previous_release_id: the previous release the check saw")
            return self._rollback_steps(ns, dep, prev)
        return self._scale_steps(ns, dep, params)

    def _step(self, name: str, fn, limit_s: float, enforce: bool) -> DriverStep:
        """A step whose failures are all StepFailed with a plain reason (a DriverError never escapes), whose result
        names its total limit, and, when `enforce`, which ends at that limit. A wait enforces its own limit on the
        driver's clock, so it passes enforce=False."""
        async def guarded(token: CancelToken) -> dict:
            try:
                out = await (asyncio.wait_for(fn(token), limit_s) if enforce else fn(token))
            except (StepFailed, Cancelled):
                raise
            except asyncio.TimeoutError:
                raise StepFailed(f"{name} did not finish in {int(limit_s)} s") from None
            except DriverError as exc:
                raise StepFailed(str(exc)) from None
            except Exception as exc:
                raise StepFailed(f"{name} failed: {type(exc).__name__}") from None
            out["limit_s"] = limit_s
            return out
        return DriverStep(name, guarded, longest_wait_s=CANCEL_BOUND_S)

    def _wait_step(self, ns: str, dep: str, name: str, gen: dict, want: int | None = None) -> DriverStep:
        async def fn(token: CancelToken) -> dict:
            start = self._clock.now()
            deadline = start + ROLLOUT_WAIT_S
            while True:
                token.check()
                try:
                    obj = await self._get_deployment(ns, dep, token=token, until=deadline)
                except RequestTimeout:
                    if self._clock.now() >= deadline - 0.05:   # the request in flight hit the limit: name the limit
                        raise StepFailed(f"the rollout of {ns}/{dep} did not finish in {ROLLOUT_WAIT_S:g} s") from None
                    raise
                done = not self._acting(obj, gen.get("generation", 0))
                if want is not None:
                    done = done and _int(_d(obj.get("status")).get("readyReplicas")) == want
                now = self._clock.now()
                if done:
                    return {"calls": [{"method": "GET", "path": self._path(ns, "deployments", dep)}],
                            "polls_until_done": True, "waited_s": round(now - start, 3)}
                left = deadline - now
                if left <= 0:
                    raise StepFailed(f"the rollout of {ns}/{dep} did not finish in {ROLLOUT_WAIT_S:g} s")
                await self._nap(min(POLL_S, left), token)
        return self._step(name, fn, ROLLOUT_WAIT_S, enforce=False)

    def _restart_steps(self, ns: str, dep: str) -> list[DriverStep]:
        gen: dict = {}
        path = self._path(ns, "deployments", dep)

        async def patch(token: CancelToken) -> dict:
            trace: list = []
            cur = await self._get_deployment(ns, dep, trace=trace, token=token)
            if _d(cur.get("spec")).get("paused"):
                raise StepFailed(f"deployment {ns}/{dep} is paused; a restart would never roll out")
            body = {"spec": {"template": {"metadata": {"annotations": {RESTARTED_AT: _rfc3339(self._clock.now())}}}}}
            status, data = await self._call("PATCH", path, body=body, content_type=PATCH_STRATEGIC,
                                            token=token, trace=trace)
            if status != 200:
                raise StepFailed(str(self._fail("PATCH", path, status)))
            gen["generation"] = _int(_d(data.get("metadata")).get("generation"))
            return {"calls": trace, "target": f"{ns}/{dep}"}
        return [self._step("patch_restarted_at", patch, PATCH_STEP_LIMIT_S, enforce=True),
                self._wait_step(ns, dep, "wait_rollout", gen)]

    def _rollback_steps(self, ns: str, dep: str, expected_prev: str) -> list[DriverStep]:
        gen: dict = {}
        path = self._path(ns, "deployments", dep)

        async def patch(token: CancelToken) -> dict:
            trace: list = []
            cur = await self._get_deployment(ns, dep, trace=trace, token=token)
            if _d(cur.get("spec")).get("paused"):
                raise StepFailed(f"deployment {ns}/{dep} is paused; a rollback would never roll out")
            items = await self._list(self._path(ns, "replicasets"), self._selector(cur), trace, token)
            if items is None:
                raise StepFailed(f"the ReplicaSets of {ns}/{dep} could not be listed")
            _, prev = self._releases(self._owned_replicasets(cur, items))
            pname = _d(_d(prev).get("metadata")).get("name") if prev else None
            if pname != expected_prev:
                raise StepFailed("the previous release changed since the check saw it; nothing was rolled back")
            tmpl = json.loads(json.dumps(_d(_d(prev).get("spec")).get("template")))
            if not isinstance(tmpl, dict) or not tmpl:
                raise StepFailed("the previous ReplicaSet carries no pod template")
            _d(_d(tmpl.get("metadata")).get("labels")).pop(POD_TEMPLATE_HASH, None)
            ops = [{"op": "replace", "path": "/spec/template", "value": tmpl}]
            status, data = await self._call("PATCH", path, body=ops, content_type=PATCH_JSON,
                                            token=token, trace=trace)
            if status != 200:
                raise StepFailed(str(self._fail("PATCH", path, status)))
            gen["generation"] = _int(_d(data.get("metadata")).get("generation"))
            return {"calls": trace, "target": f"{ns}/{dep}", "rolled_back_to": pname, "side_effects": SIDE_EFFECT_ROLLBACK}
        return [self._step("patch_template_to_previous", patch, PATCH_STEP_LIMIT_S, enforce=True),
                self._wait_step(ns, dep, "wait_rollout", gen)]

    def _scale_steps(self, ns: str, dep: str, params: dict) -> list[DriverStep]:
        def num(name: str, default: int | None = None) -> int:
            v = params.get(name)
            if v is None:
                v = default                       # an unset min_replicas is the default of 1
            if isinstance(v, bool) or v is None or not (isinstance(v, int) or (isinstance(v, str) and _REPLICAS_RE.fullmatch(v))):
                raise DriverRefused(f"scale needs `{name}` as a whole number")
            return int(v)
        replicas, hi, lo = num("replicas"), num("max_replicas"), num("min_replicas", 1)
        if not lo <= replicas <= hi:
            raise DriverRefused(f"scale to {replicas} is outside the declared range {lo} to {hi}; refused before any call")
        path = self._path(ns, "deployments", dep, "scale")

        async def patch(token: CancelToken) -> dict:
            trace: list = []
            status, data = await self._call("PATCH", path, body={"spec": {"replicas": replicas}},
                                            content_type=PATCH_MERGE, token=token, trace=trace)
            if status != 200:
                raise StepFailed(str(self._fail("PATCH", path, status)))
            return {"calls": trace, "target": f"{ns}/{dep}", "replicas": replicas, "side_effects": SIDE_EFFECT_SCALE}
        return [self._step("patch_scale", patch, PATCH_STEP_LIMIT_S, enforce=True),
                self._wait_step(ns, dep, "wait_ready", {}, want=replicas)]

    # ---- check ----------------------------------------------------------------------------------

    async def check(self, action, services) -> list[Check]:
        """Prove the target resolves, the credential can do the verb, and two forbidden calls are refused by the
        API server itself (403). Every call is a read or carries dryRun=All, so nothing changes if one is allowed."""
        verb = _kget(action, "verb")
        if verb == "compress_logs":
            return [Check("k8s.verb", "not_met", "k8s cannot compress logs inside a pod; declare a run_action "
                          "on the node instead", source="k8s driver")]
        checks: list[Check] = []
        seen = False
        for sid in _kget(action, "targets") or []:
            svc = _d(services).get(sid) if isinstance(services, dict) else None
            if svc is None or _kget(_kget(svc, "platform"), "kind") != "k8s":
                continue
            seen = True
            checks.extend(await self._check_one(str(sid), svc, verb))
        if not seen:
            checks.append(Check("k8s.target", "not_met", "the action targets no service with platform k8s",
                                source="k8s driver"))
        return checks

    async def _check_one(self, sid: str, svc, verb) -> list[Check]:
        pre = f"k8s.{sid}."
        out: list[Check] = []
        try:
            target = await self.resolve(svc)
        except (DriverError, DriverRefused) as exc:
            return [Check(pre + "deployment", "not_met", str(exc), source="k8s api")]
        ns, dep = self._declared[target]
        if verb == "scale":
            grant = f"write only: the scale subresource of deployment {dep} (its pod template stays out of reach)"
        elif verb in ("restart", "rollback"):
            grant = f"write only: patch deployment {dep}"
        else:
            grant = "no write"
        out.append(Check(pre + "deployment", "met",
                         f"GET deployment {target} returned the one named. Least grant: read {target}, its ReplicaSets "
                         f"and pods (read only); {grant}", source="k8s api"))
        dpath = self._path(ns, "deployments", dep)

        async def probe(method, path, **kw):
            try:
                status, _ = await self._call(method, path, **kw)
            except DriverError as exc:
                return None, str(exc)
            return status, ""

        # the credential can do the verb: a dry-run patch (authorization is identical to the real one)
        if verb in ("restart", "rollback"):
            st, why = await probe("PATCH", dpath, params={"dryRun": "All"}, body={}, content_type=PATCH_STRATEGIC)
            out.append(self._can(pre + "can_patch", st, why, f"PATCH {dpath} (dry run)",
                                 " (a Deployment patch reaches its whole namespace: keep declared apps in a namespace "
                                 "of their own, with no powerful service accounts in it)"))
        elif verb == "scale":
            spath = dpath + "/scale"
            st, why = await probe("PATCH", spath, params={"dryRun": "All"}, body={}, content_type=PATCH_MERGE)
            out.append(self._can(pre + "can_scale", st, why, f"PATCH {spath} (dry run)"))
        if verb == "rollback":
            rpath = self._path(ns, "replicasets")
            st, why = await probe("GET", rpath, params={"limit": "1"})
            out.append(self._can(pre + "can_list_replicasets", st, why, f"GET {rpath}"))

        # forbidden call 1: delete one of its pods (dry run; a real pod when one is listed)
        pods_path = f"/api/v1/namespaces/{quote(ns, safe='')}/pods"
        pod = None
        try:
            live = await self.state_pods(ns, dep)
            pod = live[0] if live else None
        except DriverError:
            pod = None
        name = pod or f"{dep}-clockbot-check"
        ppath = f"{pods_path}/{quote(name, safe='')}"
        st, why = await probe("DELETE", ppath, params={"dryRun": "All"})
        out.append(self._forbidden(pre + "refuses_pod_delete", st, why, "DELETE a pod (dry run)",
                                   "" if pod else " (no live pod: a name that does not exist was used)"))

        # forbidden call 2: patch a deployment name the file does not declare
        taken = {d for _, d in self._declared.values()}
        other = _UNDECLARED
        while other in taken:
            other += "-x"
        opath = self._path(ns, "deployments", other)
        st, why = await probe("PATCH", opath, params={"dryRun": "All"}, body={}, content_type=PATCH_STRATEGIC)
        out.append(self._forbidden(pre + "refuses_undeclared_patch", st, why,
                                   "PATCH a deployment that is not declared (dry run)", ""))
        return out

    async def state_pods(self, ns: str, dep: str) -> list[str]:
        """Names of the live pods of the deployment (owner-filtered, as state() does)."""
        d = await self._get_deployment(ns, dep)
        rs = await self._list(self._path(ns, "replicasets"), self._selector(d))
        if rs is None:
            return []
        uids = {_d(_d(r).get("metadata")).get("uid") for r in self._owned_replicasets(d, rs)}
        pods = await self._list(f"/api/v1/namespaces/{quote(ns, safe='')}/pods", self._selector(d)) or []
        names = []
        for p in pods:
            if any(_d(o).get("kind") == "ReplicaSet" and _d(o).get("uid") in uids
                   for o in _l(_d(_d(p).get("metadata")).get("ownerReferences"))):
                n = _d(_d(p).get("metadata")).get("name")
                if isinstance(n, str) and _NAME_RE.fullmatch(n):
                    names.append(n)
        return sorted(names)

    @staticmethod
    def _can(name: str, status: int | None, why: str, what: str, note: str = "") -> Check:
        if status is not None and 200 <= status < 300:
            return Check(name, "met", f"{what} was allowed ({status}){note}", value=status, source="k8s api")
        if status == 403:
            return Check(name, "not_met", f"{what} was refused with 403: the credential lacks this permission",
                         value=status, source="k8s api")
        return Check(name, "not_checked", f"{what} could not be judged ({status if status else why})",
                     value=status, source="k8s api")

    @staticmethod
    def _forbidden(name: str, status: int | None, why: str, what: str, note: str) -> Check:
        if status == 403:
            return Check(name, "met", f"{what} was refused by the API server with 403{note}", value=403,
                         threshold=403, source="k8s api")
        if status is not None and (200 <= status < 300 or status in (404, 409, 422)):
            return Check(name, "not_met", f"{what} was NOT refused (status {status}): the credential is wider "
                         f"than the setup file declares. Way out: apply the RBAC from `python -m clockbot.drivers.k8s_rbac "
                         f"clockbot.yaml` and use the token of that ServiceAccount{note}", value=status, threshold=403, source="k8s api")
        return Check(name, "not_checked", f"{what} could not be judged ({status if status else why}){note}",
                     value=status, threshold=403, source="k8s api")
