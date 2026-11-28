"""k8s driver unit tests: no network. A fake API server (httpx.MockTransport) and a fake clock.

The refusals come first (undeclared target, a token in a reason, a rollback whose previous release changed);
the lane's return note shows each red once with the code broken.
"""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from clockbot.drivers.base import DriverError, DriverRefused, DriverStep
from clockbot.drivers.k8s import K8sDriver, image_pinned, parse_quantity
from clockbot.opsapi.jobs import CancelToken, Cancelled, StepFailed
from clockbot.profile import load

FIXTURES = Path(__file__).parent / "fixtures"
TOKEN = "eyJ" + "".join(chr(65 + (i * 7) % 26) for i in range(40)) + "." + "".join(chr(97 + (i * 5) % 26) for i in range(44))   # built at run time: a token-shaped string
T0 = 1_800_000_000.0
NS, DEP = "shop", "api"


def iso(t: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeClock:
    def __init__(self):
        self.t = T0
        self.sleeps: list[float] = []
        self.on_sleep = None

    def now(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s
        if self.on_sleep:
            self.on_sleep(self)


def svc(ns=NS, dep=DEP):
    return SimpleNamespace(platform=SimpleNamespace(kind="k8s", namespace=ns, deployment=dep))


def dep_obj(name=DEP, ns=NS, replicas=2, gen=3, uid="dep-uid", image="nginx:1.25", mem_limit="256Mi"):
    res = {"limits": {"memory": mem_limit}} if mem_limit else {}
    return {"kind": "Deployment", "metadata": {"name": name, "namespace": ns, "uid": uid, "generation": gen},
            "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": name}},
                     "template": {"metadata": {"labels": {"app": name}},
                                  "spec": {"containers": [{"name": "c", "image": image, "resources": res}]}}},
            "status": {"observedGeneration": gen, "replicas": replicas, "updatedReplicas": replicas,
                       "readyReplicas": replicas, "availableReplicas": replicas,
                       "conditions": [{"type": "Available", "lastTransitionTime": iso(T0 - 5000)}]}}


def rs_obj(name, rev, created, image, owner="dep-uid", uid=None, extra=None, ns=NS, restarted=None):
    ann = {"deployment.kubernetes.io/revision": str(rev), **(extra or {})}
    tmeta = {"labels": {"app": DEP, "pod-template-hash": name.split("-")[-1]}}
    if restarted:
        tmeta["annotations"] = {"kubectl.kubernetes.io/restartedAt": restarted}
    return {"metadata": {"name": name, "namespace": ns, "uid": uid or "uid-" + name, "annotations": ann,
                         "creationTimestamp": iso(created),
                         "ownerReferences": [{"kind": "Deployment", "uid": owner, "name": DEP, "controller": True}]},
            "spec": {"template": {"metadata": tmeta,
                                  "spec": {"containers": [{"name": "c", "image": image}]}}}}


def pod_obj(name, rs_uid, start, restarts=0, term=None, uid=None, started=None, init=None, sidecar=None, waiting=False, last_started=None):
    cs = {"name": "c", "restartCount": restarts}
    if restarts is None:                                          # a partial answer: no restartCount at all
        del cs["restartCount"]
    if started is not None:
        cs["state"] = {"running": {"startedAt": iso(started)}}
    if term:
        cs["lastState"] = {"terminated": {"reason": term[0], "finishedAt": iso(term[1])}}
        if last_started is not None:
            cs["lastState"]["terminated"]["startedAt"] = iso(last_started)
    if waiting:                                                    # CrashLoopBackOff: no running container, only the last run
        cs["state"] = {"waiting": {"reason": "CrashLoopBackOff"}}
    status = {"startTime": iso(start), "containerStatuses": [cs]}
    inits = []
    for nm, n in (("init", init), ("sidecar", sidecar)):         # init containers and native sidecars
        if n is not None:
            inits.append({"name": nm, "restartCount": n, "lastState": {"terminated": {"reason": "Error", "finishedAt": iso(start + 1)}}})
    if inits:
        status["initContainerStatuses"] = inits
    return {"metadata": {"name": name, "uid": uid or "puid-" + name,
                         "ownerReferences": [{"kind": "ReplicaSet", "uid": rs_uid}]},
            "status": status}


class Cluster:
    """A tiny API server: one deployment, its ReplicaSets and pods, and a record of every request."""

    def __init__(self, polls=2):
        self.dep = dep_obj()
        self.rs = [rs_obj("api-aaa111", 1, T0 - 7200, "nginx:1.24"), rs_obj("api-bbb222", 2, T0 - 3600, "nginx:1.25"),
                   rs_obj("other-ccc333", 9, T0 - 10, "x:1", owner="someone-else")]
        self.pods = [pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, started=T0 - 3000),
                     pod_obj("api-bbb222-2", "uid-api-bbb222", T0 - 3000, started=T0 - 3000),
                     pod_obj("other-1", "uid-other-ccc333", T0 - 5, started=T0 - 5)]
        self.metrics: list | None = None
        self.calls: list[tuple[str, str, dict, object, str]] = []
        self.inject: dict[tuple[str, str], list[httpx.Response]] = {}
        self.polls = polls
        self.polls_left = 0
        self.converging = False
        self.delete_status = 403
        self.undeclared_status = 403
        self.leak = None   # a body text to return in every error
        self.expected = TOKEN
        self.hook = None   # hook(method, path) -> Response | None, asked before the routes
        self.metrics_version = "v1beta1"

    @property
    def seen(self):
        return [(m, p) for m, p, *_ in self.calls]

    def patched(self):
        return [c for c in self.calls if c[0] == "PATCH"]

    def _bump(self):
        self.dep["metadata"]["generation"] += 1
        self.polls_left = self.polls
        self.converging = True

    def _status(self):
        d = copy.deepcopy(self.dep)
        if self.polls_left > 0:
            self.polls_left -= 1
            st = d["status"]
            st["observedGeneration"] = d["metadata"]["generation"] - 1
            st["updatedReplicas"], st["availableReplicas"] = 0, d["spec"]["replicas"] - 1
        elif self.converging:
            self.converging = False
            r = d["spec"]["replicas"]
            d["status"].update(observedGeneration=d["metadata"]["generation"], replicas=r, updatedReplicas=r,
                               readyReplicas=r, availableReplicas=r)
            self.dep["status"] = copy.deepcopy(d["status"])
        return d

    def _err(self, code, reason="Forbidden"):
        msg = self.leak or "nope"
        return httpx.Response(code, json={"kind": "Status", "status": "Failure", "reason": reason,
                                          "message": msg, "code": code})

    def handle(self, req: httpx.Request) -> httpx.Response:
        path, m = req.url.path, req.method
        body = json.loads(req.content) if req.content else None
        params = dict(req.url.params)
        self.calls.append((m, path, params, body, req.headers.get("content-type", "")))
        assert req.headers["authorization"] == "Bearer " + self.expected
        if self.hook:
            forced = self.hook(m, path)
            if forced is not None:
                return forced
        q = self.inject.get((m, path))
        if q:
            return q.pop(0)
        base = f"/apis/apps/v1/namespaces/{NS}"
        if path == f"{base}/deployments/{DEP}":
            if m == "GET":
                return httpx.Response(200, json=self._status())
            if m == "PATCH":
                if req.headers["content-type"] == "application/json-patch+json":
                    for op in body:
                        assert op["op"] == "replace" and op["path"] == "/spec/template"
                        self.dep["spec"]["template"] = op["value"]
                elif body:
                    ann = body["spec"]["template"]["metadata"]["annotations"]
                    self.dep["spec"]["template"].setdefault("metadata", {}).setdefault("annotations", {}).update(ann)
                if params.get("dryRun") != "All":
                    self._bump()
                return httpx.Response(200, json=copy.deepcopy(self.dep))
        if path == f"{base}/deployments/{DEP}/scale" and m == "PATCH":
            if params.get("dryRun") != "All":
                self.dep["spec"]["replicas"] = body["spec"]["replicas"]
                self._bump()
            return httpx.Response(200, json={"kind": "Scale", "spec": body.get("spec", {})})
        if path == f"{base}/replicasets" and m == "GET":
            return httpx.Response(200, json={"items": self.rs})
        if path == f"/api/v1/namespaces/{NS}/pods" and m == "GET":
            return httpx.Response(200, json={"items": self.pods})
        if path.startswith("/apis/metrics.k8s.io/") and m == "GET":
            if self.metrics is None or "/" + self.metrics_version + "/" not in path:
                return self._err(404, "NotFound")
            return httpx.Response(200, json={"items": self.metrics})
        if path.startswith(f"/api/v1/namespaces/{NS}/pods/") and m == "DELETE":
            return self._err(self.delete_status) if self.delete_status != 200 else httpx.Response(200, json={})
        if path.startswith(f"{base}/deployments/") and m == "PATCH":
            return self._err(self.undeclared_status) if self.undeclared_status != 200 else httpx.Response(200, json={})
        if path == f"{base}/deployments/missing":
            return self._err(404, "NotFound")
        return self._err(404, "NotFound")


@pytest.fixture
def token_file(tmp_path):
    p = tmp_path / "token"
    p.write_text(TOKEN + "\n")
    return str(p)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def cluster():
    return Cluster()


@pytest.fixture
def drv(cluster, clock, token_file):
    http = httpx.AsyncClient(transport=httpx.MockTransport(cluster.handle))
    return K8sDriver(api_url="https://kube.test", token_file=token_file, ca_file="/nonexistent/ca.crt", http=http, clock=clock)


async def run(steps, token=None):
    token = token or CancelToken()
    out = []
    for s in steps:
        assert isinstance(s, DriverStep) and s.longest_wait_s > 0
        token.check()
        out.append(await s.fn(token))
    return out


def no_secret(*things):
    text = json.dumps(things, default=str)
    assert TOKEN not in text and TOKEN[:20] not in text


# ---- known-bad 1: acting on a target the file does not declare ------------------------------------------------

async def test_a_target_the_driver_did_not_resolve_is_refused_before_any_call(drv, cluster):
    for verb, params in (("restart", {}), ("rollback", {"previous_release_id": "api-aaa111"}),
                         ("scale", {"replicas": "2", "max_replicas": 3})):
        with pytest.raises(DriverRefused):
            drv.steps(verb, "shop/undeclared", params)
        with pytest.raises(DriverRefused):
            drv.steps(verb, "shop/api", params)          # declared in the file, but never resolved by this driver
    assert cluster.calls == []


async def test_a_resolved_target_is_the_only_one_steps_will_act_on(drv, cluster):
    target = await drv.resolve(svc())
    assert target == "shop/api"
    assert len(drv.steps("restart", target)) == 2
    with pytest.raises(DriverRefused):
        drv.steps("restart", "shop/worker")
    with pytest.raises(DriverRefused):
        drv.steps("restart", "other/api")
    with pytest.raises(DriverRefused):
        drv.steps("restart", None)


# ---- known-bad 2: a token never shows in a result, reason or message -----------------------------------------------

async def test_a_token_shaped_response_body_is_never_echoed(drv, cluster):
    cluster.leak = f"your token {TOKEN} is bad; the other one is " + "hunter" + "2" * 3
    cluster.inject[("GET", f"/apis/apps/v1/namespaces/{NS}/deployments/{DEP}")] = [cluster._err(403)]
    with pytest.raises(DriverError) as e:
        await drv.resolve(svc())
    assert "403" in str(e.value)
    no_secret(str(e.value))
    assert "hunter2" not in str(e.value)

    await drv.resolve(svc())                                   # now fine
    cluster.inject[("PATCH", f"/apis/apps/v1/namespaces/{NS}/deployments/{DEP}")] = [cluster._err(422, "Invalid")]
    with pytest.raises(StepFailed) as e2:
        await run(drv.steps("restart", "shop/api"))
    assert "422" in str(e2.value)
    no_secret(str(e2.value))
    assert "hunter2" not in str(e2.value)


async def test_the_token_is_sent_but_never_in_results_state_or_checks(drv, cluster):
    target = await drv.resolve(svc())
    results = await run(drv.steps("restart", target))
    st = await drv.state(svc())
    prof = load(FIXTURES / "k8s-shop.yaml")
    chk = await drv.check(prof.actions["restart_api"], prof.services)
    no_secret(results, st, [c.__dict__ for c in chk])


async def test_a_response_that_names_the_token_in_a_check_detail_is_not_echoed(drv, cluster):
    cluster.leak = TOKEN
    cluster.delete_status = 500
    cluster.inject[("DELETE", f"/api/v1/namespaces/{NS}/pods/api-bbb222-1")] = [cluster._err(500, "Boom"), cluster._err(500, "Boom")]
    prof = load(FIXTURES / "k8s-shop.yaml")
    chk = await drv.check(prof.actions["rollback_api"], prof.services)
    no_secret([c.__dict__ for c in chk])
    assert next(c for c in chk if c.name.endswith("refuses_pod_delete")).state == "not_checked"


# ---- known-bad 3: a rollback to a previous release that changed after the check ----------------------------------

async def test_rollback_refuses_when_the_previous_release_changed_since_the_check(drv, cluster):
    target = await drv.resolve(svc())
    steps = drv.steps("rollback", target, {"previous_release_id": "api-aaa111"})
    # a newer rollout lands between the check and the job: the previous one is now api-bbb222
    cluster.rs.append(rs_obj("api-ddd444", 3, T0 - 60, "nginx:1.26"))
    with pytest.raises(StepFailed) as e:
        await run(steps)
    assert "previous release changed" in str(e.value)
    assert cluster.patched() == []


async def test_rollback_without_the_release_the_check_saw_is_refused(drv, cluster):
    target = await drv.resolve(svc())
    for params in ({}, {"previous_release_id": 5}, {"previous_release_id": "Not An Id"}):
        with pytest.raises(DriverRefused):
            drv.steps("rollback", target, params)


# ---- resolve --------------------------------------------------------------------------------------------------------

async def test_resolve_none_one_several(drv, cluster):
    with pytest.raises(DriverError, match="does not exist"):
        await drv.resolve(svc(dep="missing"))
    assert await drv.resolve(svc()) == "shop/api"
    # several: a list body, or a different object, is never accepted as "the one named"
    cluster.inject[("GET", f"/apis/apps/v1/namespaces/{NS}/deployments/{DEP}")] = [
        httpx.Response(200, json={"kind": "DeploymentList", "items": [dep_obj(), dep_obj("api2")]})]
    with pytest.raises(DriverError, match="not return the one deployment"):
        await drv.resolve(svc())
    cluster.inject[("GET", f"/apis/apps/v1/namespaces/{NS}/deployments/{DEP}")] = [
        httpx.Response(200, json=dep_obj(name="api-other"))]
    with pytest.raises(DriverError, match="not return the one deployment"):
        await drv.resolve(svc())


async def test_resolve_refuses_a_service_of_another_platform(drv, cluster):
    with pytest.raises(DriverRefused):
        await drv.resolve(SimpleNamespace(platform=SimpleNamespace(kind="docker", project="p", service="s")))
    assert cluster.calls == []


async def test_resolve_never_does_a_label_search(drv, cluster):
    await drv.resolve(svc())
    assert cluster.seen == [("GET", f"/apis/apps/v1/namespaces/{NS}/deployments/{DEP}")]
    assert cluster.calls[0][2] == {}


# ---- state: every key -------------------------------------------------------------------------------------------------

SEVEN = {"running", "starts_10m", "oom", "memory_ratio", "last_change_at", "acting", "asleep", "ready_ratio"}
RELEASE = {"release_id", "release_at", "rollout_at", "previous_release_id", "previous_release_live_s",
           "previous_release_pinned", "previous_release_available"}


async def test_state_reports_every_key(drv, cluster):
    cluster.metrics = [{"metadata": {"name": "api-bbb222-1"}, "containers": [{"name": "c", "usage": {"memory": "64Mi"}}]},
                       {"metadata": {"name": "api-bbb222-2"}, "containers": [{"name": "c", "usage": {"memory": "128Mi"}}]},
                       {"metadata": {"name": "other-1"}, "containers": [{"name": "c", "usage": {"memory": "999Gi"}}]}]
    st = await drv.state(svc())
    assert set(st) == SEVEN | RELEASE
    assert st["running"] == 1 and st["acting"] == 0 and st["oom"] == 0 and st["starts_10m"] == 0
    assert st["memory_ratio"] == pytest.approx(0.5)          # the worst container of this deployment's own pods
    assert st["release_id"] == "api-bbb222" and st["previous_release_id"] == "api-aaa111"
    assert st["release_at"] == T0 - 3600 and st["previous_release_live_s"] == 3600
    assert st["previous_release_pinned"] == 1 and st["previous_release_available"] == 1
    assert st["last_change_at"] == T0 - 3000                  # the newest container start of this deployment's own pods
    # only this deployment's ReplicaSets and pods count: the foreign ones (a new pod, a new ReplicaSet) did not
    assert st["last_change_at"] < T0 - 100


async def test_state_selects_by_the_deployments_own_selector_and_owner(drv, cluster):
    await drv.state(svc())
    lists = [c for c in cluster.calls if c[1].endswith("/replicasets") or c[1].endswith("/api/v1/namespaces/shop/pods")]
    assert lists and all(c[2] == {"labelSelector": "app=api"} for c in lists)


async def test_a_key_the_platform_does_not_report_is_left_out(drv, cluster):
    # no metrics-server (404): memory_ratio absent; one ReplicaSet only: no previous_* keys at all
    cluster.rs = [rs_obj("api-bbb222", 2, T0 - 3600, "nginx:1.25")]
    st = await drv.state(svc())
    assert "memory_ratio" not in st
    assert not {k for k in st if k.startswith("previous_release")}          # no different release: previous_* left out


async def test_memory_ratio_is_left_out_when_a_limit_is_missing(drv, cluster):
    cluster.dep = dep_obj(mem_limit=None)
    cluster.metrics = [{"metadata": {"name": "api-bbb222-1"}, "containers": [{"name": "c", "usage": {"memory": "64Mi"}}]}]
    assert "memory_ratio" not in await drv.state(svc())


async def test_lists_that_fail_leave_their_keys_out_but_a_failed_deployment_get_raises(drv, cluster):
    cluster.inject[("GET", f"/apis/apps/v1/namespaces/{NS}/replicasets")] = [cluster._err(403)]
    st = await drv.state(svc())
    assert set(st) == {"running", "ready_ratio", "acting", "asleep"}          # no pods listed: no container start to read
    cluster.inject[("GET", f"/apis/apps/v1/namespaces/{NS}/deployments/{DEP}")] = [cluster._err(403)]
    with pytest.raises(DriverError, match="403"):
        await drv.state(svc())


async def test_running_is_any_ready_replica_and_ready_ratio_is_ready_over_wanted(drv, cluster):
    cluster.dep["spec"]["replicas"] = 3
    cluster.dep["status"].update(replicas=3, updatedReplicas=3, availableReplicas=1, readyReplicas=1)
    st = await drv.state(svc())
    assert st["running"] == 1 and st["ready_ratio"] == pytest.approx(1 / 3)          # one of three ready is not "down"
    cluster.dep["status"].update(availableReplicas=0, readyReplicas=0)
    st = await drv.state(svc())
    assert st["running"] == 0 and st["ready_ratio"] == 0
    cluster.dep["status"].update(availableReplicas=3, readyReplicas=3)
    st = await drv.state(svc())
    assert st["running"] == 1 and st["ready_ratio"] == 1
    cluster.dep["status"].update(availableReplicas=4, readyReplicas=4)               # a surge: more ready than wanted
    assert (await drv.state(svc()))["ready_ratio"] == pytest.approx(4 / 3)


async def test_ready_ratio_and_running_are_left_out_when_asleep(drv, cluster):
    cluster.dep["spec"]["replicas"] = 0
    cluster.dep["status"].update(readyReplicas=0, replicas=0, updatedReplicas=0, availableReplicas=0)
    st = await drv.state(svc())
    assert st["asleep"] == 1 and "running" not in st and "ready_ratio" not in st


async def test_acting_while_a_rollout_is_in_progress(drv, cluster):
    cluster.dep["status"]["observedGeneration"] = 2
    assert (await drv.state(svc()))["acting"] == 1
    cluster.dep["status"].update(observedGeneration=3, updatedReplicas=1)
    assert (await drv.state(svc()))["acting"] == 1
    cluster.dep["status"].update(updatedReplicas=2, availableReplicas=1)
    assert (await drv.state(svc()))["acting"] == 1
    cluster.dep["status"].update(availableReplicas=2, replicas=3)
    assert (await drv.state(svc()))["acting"] == 1           # old replicas still pending termination
    cluster.dep["status"].update(replicas=2)
    assert (await drv.state(svc()))["acting"] == 0


async def test_oom_only_when_killed_for_memory_inside_ten_minutes(drv, cluster, clock):
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=1, term=("OOMKilled", T0 - 120))
    assert (await drv.state(svc()))["oom"] == 1
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=1, term=("OOMKilled", T0 - 900))
    assert (await drv.state(svc()))["oom"] == 0
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=1, term=("Error", T0 - 60))
    assert (await drv.state(svc()))["oom"] == 0


async def test_starts_10m_counts_restart_count_increases_the_ring_saw(drv, cluster, clock):
    assert (await drv.state(svc()))["starts_10m"] == 0                 # first sight, count 0 = 0
    clock.t += 120
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=2, term=("Error", clock.t - 30))
    assert (await drv.state(svc()))["starts_10m"] == 2                 # 0 -> 2 since the first sample
    clock.t += 700                                                     # the ring slides past every old sample
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=3, term=("Error", clock.t - 10))
    st = await drv.state(svc())
    assert "starts_10m" not in st                                      # no sample in the window, last start inside it: unknown


async def test_first_sight_with_restarts_and_a_recent_last_start_is_left_out(drv, cluster):
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=5, term=("Error", T0 - 30))
    assert "starts_10m" not in await drv.state(svc())
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=5, started=T0 - 20)
    drv._rings.clear()
    assert "starts_10m" not in await drv.state(svc())                  # a running container started 20 s ago: same


async def test_first_sight_with_restarts_and_an_old_last_start_reads_zero(drv, cluster):
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=5, term=("Error", T0 - 3000))
    assert (await drv.state(svc()))["starts_10m"] == 0
    drv._rings.clear()
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=5, started=T0 - 2000)
    assert (await drv.state(svc()))["starts_10m"] == 0


async def test_a_left_out_first_sight_becomes_known_once_its_last_start_leaves_the_window(drv, cluster, clock):
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=5, term=("Error", T0 - 30))
    assert "starts_10m" not in await drv.state(svc())
    clock.t += 300
    assert "starts_10m" not in await drv.state(svc())                  # 330 s after that start: still inside the window
    clock.t += 400                                                     # 730 s after it
    assert (await drv.state(svc()))["starts_10m"] == 0
    clock.t += 30
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=6, term=("Error", clock.t - 5))
    assert (await drv.state(svc()))["starts_10m"] == 1                 # a restart the platform made after we knew the base


async def test_deliberate_restarts_never_count(drv, cluster, clock):
    """A rollout restart, a deploy or a Clockbot restart replace pods: new pods start with restartCount 0."""
    assert (await drv.state(svc()))["starts_10m"] == 0
    clock.t += 30
    cluster.pods = [pod_obj(f"api-ccc333-{i}", "uid-api-bbb222", clock.t - 10) for i in range(3)]
    assert (await drv.state(svc()))["starts_10m"] == 0
    clock.t += 30
    cluster.pods = [pod_obj(f"api-ddd444-{i}", "uid-api-bbb222", clock.t - 5) for i in range(3)]
    assert (await drv.state(svc()))["starts_10m"] == 0


async def test_a_crash_looping_pod_reads_its_restarts_and_the_busiest_pod_wins(drv, cluster, clock):
    assert (await drv.state(svc()))["starts_10m"] == 0
    clock.t += 60
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=4, term=("Error", clock.t - 5))
    cluster.pods[1] = pod_obj("api-bbb222-2", "uid-api-bbb222", T0 - 3000, restarts=1, term=("Error", clock.t - 5))
    assert (await drv.state(svc()))["starts_10m"] == 4


async def test_a_new_pod_crash_looping_from_its_first_seconds_is_counted_at_once(drv, cluster, clock):
    """z28: a pod that started inside the window counts all its restarts at once; no first-sight guess."""
    assert (await drv.state(svc()))["starts_10m"] == 0
    clock.t += 12
    cluster.pods.append(pod_obj("api-ccc333-0", "uid-api-bbb222", clock.t - 10, restarts=1, term=("Error", clock.t - 5)))
    assert (await drv.state(svc()))["starts_10m"] == 1                  # not left out for 590 s
    clock.t += 30
    cluster.pods[-1] = pod_obj("api-ccc333-0", "uid-api-bbb222", clock.t - 40, restarts=3, term=("Error", clock.t - 5))
    assert (await drv.state(svc()))["starts_10m"] == 3


async def test_a_new_pod_already_restarting_the_first_time_we_look_is_counted_at_once(drv, cluster, clock):
    cluster.pods.append(pod_obj("api-ccc333-0", "uid-api-bbb222", T0 - 90, restarts=4, term=("Error", T0 - 5)))
    assert (await drv.state(svc()))["starts_10m"] == 4


async def test_a_pod_that_started_before_the_window_keeps_the_first_sight_rule(drv, cluster, clock):
    cluster.pods.append(pod_obj("api-ccc333-0", "uid-api-bbb222", T0 - 700, restarts=4, term=("Error", T0 - 5)))
    assert "starts_10m" not in await drv.state(svc())


# ---- asleep: a deployment scaled to zero ---------------------------------------------------------------------------

async def test_a_deployment_scaled_to_zero_is_asleep_and_has_no_running_reading(drv, cluster):
    cluster.dep["spec"]["replicas"] = 0
    cluster.dep["status"].update(readyReplicas=0, replicas=0, updatedReplicas=0, availableReplicas=0)
    cluster.pods = []
    st = await drv.state(svc())
    assert st["asleep"] == 1 and "running" not in st


async def test_a_deployment_with_replicas_is_not_asleep(drv, cluster):
    st = await drv.state(svc())
    assert st["asleep"] == 0 and st["running"] == 1


@pytest.mark.parametrize("image,pinned", [("nginx:1.24", True), ("nginx@sha256:" + "a" * 64, True), ("nginx:latest", False),
                                          ("nginx", False), ("localhost:5000/app", False), ("localhost:5000/app:v3", True),
                                          ("reg.io/a/b:latest", False), (None, False)])
def test_image_pinned(image, pinned):
    assert image_pinned(image) is pinned


async def test_release_readings_for_an_unpinned_previous_and_a_readopted_current(drv, cluster):
    cluster.rs[0] = rs_obj("api-aaa111", 1, T0 - 7200, "nginx:latest")
    assert (await drv.state(svc()))["previous_release_pinned"] == 0
    cluster.rs[1] = rs_obj("api-bbb222", 4, T0 - 3600, "nginx:1.25", extra={"deployment.kubernetes.io/revision-history": "2"})
    st = await drv.state(svc())
    assert "release_at" not in st and "previous_release_live_s" not in st    # a re-adopted ReplicaSet's age says nothing
    assert st["release_id"] == "api-bbb222"


def test_parse_quantity():
    assert parse_quantity("64Mi") == 64 * 2**20 and parse_quantity("129M") == 129e6 and parse_quantity("1.5Gi") == 1.5 * 2**30
    assert parse_quantity("100e6") == 100e6 and parse_quantity("512") == 512 and parse_quantity("500m") == 0.5
    assert parse_quantity("lots") is None and parse_quantity(None) is None and parse_quantity("-1") is None


# ---- steps: restart ---------------------------------------------------------------------------------------------

async def test_restart_patches_restarted_at_then_waits_for_the_rollout(drv, cluster, clock):
    target = await drv.resolve(svc())
    cluster.calls.clear()
    out = await run(drv.steps("restart", target))
    patch = cluster.patched()
    assert len(patch) == 1
    _, path, params, body, ctype = patch[0]
    assert path == f"/apis/apps/v1/namespaces/{NS}/deployments/{DEP}" and ctype == "application/strategic-merge-patch+json"
    assert list(body["spec"]["template"]["metadata"]["annotations"]) == ["kubectl.kubernetes.io/restartedAt"]
    assert body["spec"]["template"]["metadata"]["annotations"]["kubectl.kubernetes.io/restartedAt"] == iso(T0)
    assert out[0]["calls"][-1] == {"method": "PATCH", "path": path}
    assert all(set(c) == {"method", "path"} for r in out for c in r["calls"])          # never the query or headers
    assert out[1]["waited_s"] == 2.0 and sum(clock.sleeps) == 2.0 and max(clock.sleeps) == 0.25                      # two polls of the fake rollout
    assert cluster.dep["status"]["updatedReplicas"] == 2


async def test_restart_refuses_a_paused_deployment(drv, cluster):
    target = await drv.resolve(svc())
    cluster.dep["spec"]["paused"] = True
    with pytest.raises(StepFailed, match="paused"):
        await run(drv.steps("restart", target))
    assert cluster.patched() == []


async def test_the_rollout_wait_gives_up_after_300_seconds(drv, cluster, clock):
    target = await drv.resolve(svc())
    cluster.polls = 10_000
    with pytest.raises(StepFailed, match="did not finish in 300 s"):
        await run(drv.steps("restart", target))
    assert 299 <= sum(clock.sleeps) <= 301 and max(clock.sleeps) == 0.25


async def test_a_kill_between_steps_stops_before_the_wait(drv, cluster):
    target = await drv.resolve(svc())
    steps = drv.steps("restart", target)
    token = CancelToken()
    await steps[0].fn(token)
    token.cancel()
    cluster.calls.clear()
    with pytest.raises(Cancelled):
        await steps[1].fn(token)
    assert cluster.calls == []


async def test_a_kill_during_the_rollout_wait_stops_within_one_second_of_fake_time(drv, cluster, clock):
    target = await drv.resolve(svc())
    cluster.polls = 10_000
    steps = drv.steps("restart", target)
    token = CancelToken()
    await steps[0].fn(token)
    start = clock.t
    clock.on_sleep = lambda c: token.cancel() if c.t - start >= 3 else None
    with pytest.raises(Cancelled):
        await steps[1].fn(token)
    assert clock.t - start <= 3.0 + 0.25
    assert max(clock.sleeps) <= 0.25


# ---- steps: rollback ----------------------------------------------------------------------------------------------

async def test_rollback_patches_the_template_without_the_hash_and_waits(drv, cluster):
    target = await drv.resolve(svc())
    out = await run(drv.steps("rollback", target, {"previous_release_id": "api-aaa111"}))
    _, path, _, body, ctype = cluster.patched()[0]
    assert ctype == "application/json-patch+json" and path == f"/apis/apps/v1/namespaces/{NS}/deployments/{DEP}"
    assert body == [{"op": "replace", "path": "/spec/template", "value": {
        "metadata": {"labels": {"app": "api"}}, "spec": {"containers": [{"name": "c", "image": "nginx:1.24"}]}}}]
    assert out[0]["rolled_back_to"] == "api-aaa111"
    assert {"method": "PATCH", "path": path} in out[0]["calls"]
    assert out[1]["waited_s"] > 0


# ---- steps: scale ---------------------------------------------------------------------------------------------------

async def test_scale_patches_the_scale_subresource_and_waits_until_ready(drv, cluster):
    target = await drv.resolve(svc())
    out = await run(drv.steps("scale", target, {"replicas": "3", "min_replicas": 1, "max_replicas": 4}))
    _, path, _, body, ctype = cluster.patched()[0]
    assert path == f"/apis/apps/v1/namespaces/{NS}/deployments/{DEP}/scale" and body == {"spec": {"replicas": 3}}
    assert ctype == "application/merge-patch+json"
    assert out[0]["calls"] == [{"method": "PATCH", "path": path}]
    assert cluster.dep["status"]["readyReplicas"] == 3


@pytest.mark.parametrize("params", [{"replicas": "5", "max_replicas": 4}, {"replicas": "0", "max_replicas": 4},
                                    {"replicas": "1", "min_replicas": 2, "max_replicas": 4}, {"replicas": "-1", "max_replicas": 4},
                                    {"replicas": "2"}, {"replicas": "two", "max_replicas": 4}, {"replicas": True, "max_replicas": 4},
                                    {"replicas": "2", "max_replicas": "four"}, {}])
async def test_scale_outside_the_declared_range_is_refused_before_any_call(drv, cluster, params):
    target = await drv.resolve(svc())
    cluster.calls.clear()
    with pytest.raises(DriverRefused):
        drv.steps("scale", target, params)
    assert cluster.calls == []


async def test_compress_logs_is_refused_with_the_way_out(drv, cluster):
    target = await drv.resolve(svc())
    with pytest.raises(DriverRefused, match="run_action on the node"):
        drv.steps("compress_logs", target, {})
    with pytest.raises(DriverRefused):
        drv.steps("delete", target, {})


# ---- 429 and 5xx -----------------------------------------------------------------------------------------------------

DPATH = f"/apis/apps/v1/namespaces/{NS}/deployments/{DEP}"


async def test_429_then_success_waits_what_it_asks_and_goes_on(drv, cluster, clock):
    cluster.inject[("GET", DPATH)] = [httpx.Response(429, headers={"retry-after": "3"}, json={})]
    assert await drv.resolve(svc()) == "shop/api"
    assert sum(clock.sleeps) == 3.0 and max(clock.sleeps) <= 0.25
    assert len(cluster.calls) == 2


async def test_429_twice_fails_with_the_status_and_no_third_try(drv, cluster):
    cluster.inject[("GET", DPATH)] = [httpx.Response(429, headers={"retry-after": "1"}, json={}),
                                      httpx.Response(429, headers={"retry-after": "1"}, json={})]
    with pytest.raises(DriverError, match="429"):
        await drv.resolve(svc())
    assert len(cluster.calls) == 2


async def test_the_retry_wait_is_capped_at_thirty_seconds(drv, cluster, clock):
    cluster.inject[("GET", DPATH)] = [httpx.Response(429, headers={"retry-after": "9999"}, json={})]
    await drv.resolve(svc())
    assert sum(clock.sleeps) == 30.0 and max(clock.sleeps) <= 0.25


async def test_5xx_is_retried_once_then_fails_with_the_status(drv, cluster):
    cluster.inject[("GET", DPATH)] = [httpx.Response(503, json={}), httpx.Response(502, json={})]
    with pytest.raises(DriverError, match="502"):
        await drv.resolve(svc())
    assert len(cluster.calls) == 2


async def test_5xx_then_success(drv, cluster):
    cluster.inject[("GET", DPATH)] = [httpx.Response(500, json={})]
    assert await drv.resolve(svc()) == "shop/api"


async def test_a_kill_during_the_retry_wait_of_a_step_stops_it(drv, cluster, clock):
    target = await drv.resolve(svc())
    cluster.inject[("GET", DPATH)] = [httpx.Response(503, headers={"retry-after": "20"}, json={}),
                                      httpx.Response(503, json={})]
    steps = drv.steps("restart", target)
    token = CancelToken()
    clock.on_sleep = lambda c: token.cancel()
    with pytest.raises(Cancelled):
        await steps[0].fn(token)
    assert clock.sleeps == [0.25]


async def test_a_transport_error_names_the_class_only(drv, cluster, token_file, clock):
    def boom(req):
        raise httpx.ConnectError(f"cannot connect with {TOKEN}")
    d = K8sDriver(api_url="https://kube.test", token_file=token_file, http=httpx.AsyncClient(transport=httpx.MockTransport(boom)), clock=clock)
    with pytest.raises(DriverError) as e:
        await d.resolve(svc())
    assert "ConnectError" in str(e.value)
    no_secret(str(e.value))


# ---- check ----------------------------------------------------------------------------------------------------------

def profile():
    return load(FIXTURES / "k8s-shop.yaml")


async def test_check_met_when_the_api_server_refuses_both_forbidden_calls(drv, cluster):
    p = profile()
    chk = await drv.check(p.actions["scale_api"], p.services)
    by = {c.name.split(".", 2)[2]: c for c in chk}
    assert {c.state for c in chk} == {"met"}, [(c.name, c.state, c.detail) for c in chk]
    assert set(by) == {"deployment", "can_scale", "refuses_pod_delete", "refuses_undeclared_patch"}
    dels = [c for c in cluster.calls if c[0] == "DELETE"]
    assert len(dels) == 1 and dels[0][2] == {"dryRun": "All"} and dels[0][1].endswith("/pods/api-bbb222-1")
    other = [c for c in cluster.calls if c[0] == "PATCH" and not c[1].endswith(("/api", "/api/scale"))]
    assert len(other) == 1 and other[0][2] == {"dryRun": "All"} and other[0][1].endswith("/deployments/clockbot-check-undeclared")
    # every write-shaped call of a check is a dry run
    assert all(c[2].get("dryRun") == "All" for c in cluster.calls if c[0] in ("PATCH", "DELETE"))


async def test_check_reports_a_platform_that_wrongly_allows_a_pod_delete(drv, cluster):
    cluster.delete_status = 200
    p = profile()
    chk = await drv.check(p.actions["restart_api"], p.services)
    bad = next(c for c in chk if c.name.endswith("refuses_pod_delete"))
    assert bad.state == "not_met" and "NOT refused" in bad.detail
    assert next(c for c in chk if c.name.endswith("refuses_undeclared_patch")).state == "met"


async def test_check_reports_a_platform_that_wrongly_allows_an_undeclared_patch(drv, cluster):
    for status in (200, 404):                                  # allowed (404: authorized, the object is just absent)
        cluster.undeclared_status = status
        p = profile()
        chk = await drv.check(p.actions["restart_api"], p.services)
        bad = next(c for c in chk if c.name.endswith("refuses_undeclared_patch"))
        assert bad.state == "not_met", status


async def test_check_says_not_met_when_the_credential_lacks_the_verb_permission(drv, cluster):
    cluster.inject[("PATCH", DPATH)] = [cluster._err(403)]
    p = profile()
    chk = await drv.check(p.actions["restart_api"], p.services)
    assert next(c for c in chk if c.name.endswith("can_patch")).state == "not_met"


async def test_check_of_rollback_also_proves_the_replicaset_list(drv, cluster):
    p = profile()
    chk = await drv.check(p.actions["rollback_api"], p.services)
    assert any(c.name.endswith("can_list_replicasets") and c.state == "met" for c in chk)


async def test_check_names_a_missing_deployment_and_covers_every_target(drv, cluster):
    p = profile()
    chk = await drv.check(p.actions["restart_api"], p.services)         # targets api and worker
    names = {c.name.split(".")[1] for c in chk}
    assert names == {"api", "worker"}
    assert next(c for c in chk if c.name == "k8s.worker.deployment").state == "not_met"   # the fake knows api only


async def test_check_with_no_k8s_target_is_not_met_and_compress_logs_is_refused(drv, cluster):
    p = load(FIXTURES / "k8s-none.yaml")
    chk = await drv.check(SimpleNamespace(verb="restart", targets=["web"]), p.services)
    assert [c.state for c in chk] == ["not_met"] and cluster.calls == []
    chk = await drv.check(SimpleNamespace(verb="compress_logs", targets=["web"]), p.services)
    assert chk[0].state == "not_met" and "run_action" in chk[0].detail


async def test_check_with_no_live_pod_uses_a_name_that_does_not_exist(drv, cluster):
    cluster.pods = []
    p = profile()
    chk = await drv.check(p.actions["restart_api"], p.services)
    c = next(c for c in chk if c.name == "k8s.api.refuses_pod_delete")
    assert c.state == "met" and "does not exist" in c.detail


# ---- construction ---------------------------------------------------------------------------------------------------

def test_defaults_are_the_in_cluster_ones_and_env_overrides_them(monkeypatch, tmp_path):
    for k in ("CLOCKBOT_K8S_API", "CLOCKBOT_K8S_TOKEN_FILE", "CLOCKBOT_K8S_CA_FILE"):
        monkeypatch.delenv(k, raising=False)
    d = K8sDriver(http=object())
    assert d._api == "https://kubernetes.default.svc"
    assert d._token_file == "/var/run/secrets/kubernetes.io/serviceaccount/token"
    f = tmp_path / "t"
    f.write_text("abc\n")
    monkeypatch.setenv("CLOCKBOT_K8S_API", "https://api.example:6443/")
    monkeypatch.setenv("CLOCKBOT_K8S_TOKEN_FILE", str(f))
    d = K8sDriver(http=object())
    assert d._api == "https://api.example:6443" and d._token == "abc"
    assert K8sDriver(api_url="https://other.example", token_file=str(f), http=object())._api == "https://other.example"


def test_plain_http_is_refused_except_to_loopback(token_file):
    with pytest.raises(DriverError):
        K8sDriver(api_url="http://kube.example", token_file=token_file, http=object())
    K8sDriver(api_url="http://127.0.0.1:8001", token_file=token_file, http=object())


async def test_a_missing_token_file_fails_the_call_not_the_construction(clock, cluster, tmp_path):
    d = K8sDriver(api_url="https://kube.test", token_file=str(tmp_path / "nope"),
                  http=httpx.AsyncClient(transport=httpx.MockTransport(cluster.handle)), clock=clock)
    with pytest.raises(DriverError, match="no service account token"):
        await d.resolve(svc())
    assert cluster.calls == []


async def test_a_rotated_token_file_is_picked_up(drv, cluster, token_file):
    import os
    await drv.resolve(svc())
    st = os.stat(token_file)
    Path(token_file).write_text("rotated-token-value\n")
    os.utime(token_file, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    with pytest.raises(AssertionError):                          # the fake server insists on the old token
        await drv.resolve(svc())


# ==== fix round 1 ====================================================================================================

# ---- MED3: a DriverError inside a step is a StepFailed with a plain reason ----------------------------------------

@pytest.mark.parametrize("verb,params", [("restart", {}), ("rollback", {"previous_release_id": "api-aaa111"}),
                                         ("scale", {"replicas": "2", "max_replicas": 3})])
async def test_a_driver_error_inside_any_step_is_a_step_failed_never_an_escaping_error(drv, cluster, verb, params):
    target = await drv.resolve(svc())
    steps = drv.steps(verb, target, params)
    cluster.hook = lambda m, p: httpx.Response(500, json={}) if p == DPATH and m == "GET" else None
    cluster.inject[("PATCH", DPATH + "/scale")] = [httpx.Response(500, json={}), httpx.Response(500, json={})]
    token = CancelToken()
    failed = 0
    for st in steps:
        try:
            await st.fn(token)
        except StepFailed as exc:
            failed += 1
            assert "500" in str(exc)
            no_secret(str(exc))
            break
        except DriverError:
            pytest.fail("a DriverError escaped a step")
    assert failed == 1


async def test_a_missing_token_inside_a_step_is_a_step_failed(clock, cluster, tmp_path):
    d = K8sDriver(api_url="https://kube.test", token_file=str(tmp_path / "nope"),
                  http=httpx.AsyncClient(transport=httpx.MockTransport(cluster.handle)), clock=clock)
    d._declared["shop/api"] = (NS, DEP)
    with pytest.raises(StepFailed, match="no service account token"):
        await d.steps("restart", "shop/api")[0].fn(CancelToken())


# ---- MED5: every step names its limit; a wait stops at it -----------------------------------------------------------

async def test_every_step_result_names_its_limit_successes_too(drv, cluster):
    target = await drv.resolve(svc())
    for verb, params in (("restart", {}), ("rollback", {"previous_release_id": "api-aaa111"}),
                         ("scale", {"replicas": "3", "max_replicas": 4})):
        steps = drv.steps(verb, target, params)
        for st, res in zip(steps, await run(steps)):
            assert res["limit_s"] > 0, (verb, st.name)
            if st.name.startswith("wait"):
                assert res["limit_s"] == 300.0


async def test_a_wait_with_slow_retry_waits_still_stops_at_its_limit(drv, cluster, clock):
    target = await drv.resolve(svc())
    cluster.polls = 10_000
    steps = drv.steps("restart", target)
    await steps[0].fn(CancelToken())
    start = clock.t
    n = {"i": 0}

    def hook(m, p):
        if m == "GET" and p == DPATH:
            n["i"] += 1
            if n["i"] % 2:
                return httpx.Response(429, headers={"retry-after": "30"}, json={})
        return None
    cluster.hook = hook
    with pytest.raises(StepFailed, match="did not finish in 300 s"):
        await steps[1].fn(CancelToken())
    assert clock.t - start <= 300.0 + 1e-6, clock.t - start


# ---- LOW1: a cancel drops the request in flight ----------------------------------------------------------------------

def dripping_driver(token_file, drips=6, gap=2.0):
    async def drip():
        for _ in range(drips):
            await asyncio.sleep(gap)
            yield b" "

    async def handler(req):
        return httpx.Response(200, content=drip(), headers={"content-type": "application/json"})
    return K8sDriver(api_url="https://kube.test", token_file=token_file,
                     http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), clock=FakeClock())


async def test_a_cancel_drops_a_request_that_a_dripping_server_keeps_alive(token_file):
    import time
    d = dripping_driver(token_file)
    token = CancelToken()
    asyncio.get_running_loop().call_later(1.0, token.cancel)
    t0 = time.monotonic()
    with pytest.raises(Cancelled):
        await d._call("GET", "/apis/apps/v1/namespaces/shop/deployments/api", token=token)
    assert time.monotonic() - t0 < 1.6


async def test_a_request_with_no_token_still_ends_at_the_request_deadline(token_file, monkeypatch):
    import time
    import clockbot.drivers.k8s as mod
    monkeypatch.setattr(mod, "REQUEST_TIMEOUT_S", 1.0)
    d = dripping_driver(token_file)
    t0 = time.monotonic()
    with pytest.raises(DriverError, match="timed out"):
        await d._call("GET", "/apis/apps/v1/namespaces/shop/deployments/api")
    assert time.monotonic() - t0 < 2.0


async def test_the_declared_longest_wait_is_the_token_only_worst_case_not_the_request_timeout(drv, cluster):
    target = await drv.resolve(svc())
    for verb, params in (("restart", {}), ("rollback", {"previous_release_id": "api-aaa111"}),
                         ("scale", {"replicas": "3", "max_replicas": 4})):
        assert all(0 < s.longest_wait_s <= 0.5 for s in drv.steps(verb, target, params))


# ---- small ones -----------------------------------------------------------------------------------------------------

async def test_a_surge_above_the_wanted_replicas_is_still_running(drv, cluster):
    cluster.dep["status"].update(readyReplicas=3, replicas=3, updatedReplicas=2, availableReplicas=3)
    st = await drv.state(svc())
    assert st["running"] == 1 and st["acting"] == 1


async def test_an_unset_min_replicas_means_the_default_of_one(drv, cluster):
    target = await drv.resolve(svc())
    assert len(drv.steps("scale", target, {"replicas": "2", "max_replicas": 3, "min_replicas": None})) == 2
    with pytest.raises(DriverRefused):
        drv.steps("scale", target, {"replicas": "0", "max_replicas": 3, "min_replicas": None})
    with pytest.raises(DriverRefused):
        drv.steps("scale", target, {"replicas": "2", "max_replicas": None})


async def test_a_changed_token_is_used_even_when_the_mtime_was_put_back(drv, cluster, token_file):
    import os
    await drv.resolve(svc())
    st = os.stat(token_file)
    Path(token_file).write_text("another-service-account-token\n")
    os.utime(token_file, ns=(st.st_atime_ns, st.st_mtime_ns))        # same mtime, new content
    cluster.expected = "another-service-account-token"
    assert await drv.resolve(svc()) == "shop/api"


async def test_the_metrics_version_that_answered_is_remembered(drv, cluster):
    cluster.metrics = [{"metadata": {"name": "api-bbb222-1"}, "containers": [{"name": "c", "usage": {"memory": "64Mi"}}]}]
    assert "memory_ratio" in await drv.state(svc())
    cluster.calls.clear()
    assert "memory_ratio" in await drv.state(svc())
    metric_calls = [p for _, p in cluster.seen if "metrics.k8s.io" in p]
    assert metric_calls == ["/apis/metrics.k8s.io/v1beta1/namespaces/shop/pods"]


# ---- MED4: a restart is not a release ---------------------------------------------------------------------------------

def after_restart(cluster, at=T0 - 100):
    cluster.rs = [rs_obj("api-aaa111", 1, T0 - 7200, "nginx:1.24"), rs_obj("api-bbb222", 2, T0 - 3600, "nginx:1.25"),
                  rs_obj("api-ccc333", 3, at, "nginx:1.25", restarted=iso(at))]


async def test_a_restart_is_not_a_release_the_previous_release_is_the_older_image(drv, cluster):
    after_restart(cluster)
    st = await drv.state(svc())
    assert st["release_id"] == "api-ccc333"                  # the newest ReplicaSet of the current release
    assert st["previous_release_id"] == "api-aaa111"         # never the pre-restart ReplicaSet of the same image
    assert st["release_at"] == T0 - 3600                     # the release began when its first ReplicaSet did
    assert st["previous_release_live_s"] == 3600 and st["previous_release_pinned"] == 1


async def test_several_restarts_are_still_one_release(drv, cluster):
    after_restart(cluster)
    cluster.rs.append(rs_obj("api-ddd444", 4, T0 - 50, "nginx:1.25", restarted=iso(T0 - 50)))
    st = await drv.state(svc())
    assert st["release_id"] == "api-ddd444" and st["previous_release_id"] == "api-aaa111"


async def test_with_only_restarts_there_is_no_previous_release_at_all(drv, cluster):
    cluster.rs = [rs_obj("api-bbb222", 1, T0 - 3600, "nginx:1.25"),
                  rs_obj("api-ccc333", 2, T0 - 100, "nginx:1.25", restarted=iso(T0 - 100))]
    st = await drv.state(svc())
    assert st["release_id"] == "api-ccc333" and st["release_at"] == T0 - 3600
    assert not {k for k in st if k.startswith("previous_release")}


async def test_rollback_after_a_restart_goes_to_the_older_image_and_refuses_the_same_image_one(drv, cluster):
    after_restart(cluster)
    target = await drv.resolve(svc())
    with pytest.raises(StepFailed, match="previous release changed"):
        await run(drv.steps("rollback", target, {"previous_release_id": "api-bbb222"}))
    assert cluster.patched() == []
    await run(drv.steps("rollback", target, {"previous_release_id": "api-aaa111"}))
    assert cluster.patched()[0][3][0]["value"]["spec"]["containers"][0]["image"] == "nginx:1.24"


# ---- LOW4: starts_10m is the busiest pod -----------------------------------------------------------------------------

# ---- LOW2, LOW3, LOW7: what a step and a check say about side effects and grants ---------------------------------------

async def test_rollback_and_scale_results_state_their_platform_side_effects(drv, cluster):
    target = await drv.resolve(svc())
    rb = await run(drv.steps("rollback", target, {"previous_release_id": "api-aaa111"}))
    assert "GitOps" in rb[0]["side_effects"] and "next apply" in rb[0]["side_effects"]
    sc = await run(drv.steps("scale", target, {"replicas": "3", "max_replicas": 4}))
    assert "HorizontalPodAutoscaler" in sc[0]["side_effects"]


async def test_check_names_the_least_grant_and_the_way_out_of_a_wide_key(drv, cluster):
    p = profile()
    chk = await drv.check(p.actions["scale_api"], p.services)
    dep = next(c for c in chk if c.name == "k8s.api.deployment")
    assert "read" in dep.detail and "scale subresource" in dep.detail and "patch deployment" not in dep.detail
    chk = await drv.check(p.actions["restart_api"], p.services)
    assert "patch deployment api" in next(c for c in chk if c.name == "k8s.api.deployment").detail
    assert "namespace" in next(c for c in chk if c.name == "k8s.api.can_patch").detail
    cluster.delete_status = 200
    bad = next(c for c in await drv.check(p.actions["restart_api"], p.services) if c.name.endswith("refuses_pod_delete"))
    assert "k8s_rbac" in bad.detail


# ==== fix round 2 ====================================================================================================

# ---- N1: a release is a run of neighbouring revisions -----------------------------------------------------------------

async def test_the_same_template_again_after_another_release_starts_a_new_release(drv, cluster):
    """a rev1, b rev2, restart of b rev3, then `set image` back to a (a plus restartedAt) as rev4."""
    cluster.rs = [rs_obj("api-aaa111", 1, T0 - 7200, "nginx:1.24"),
                  rs_obj("api-bbb222", 2, T0 - 3600, "nginx:1.25"),
                  rs_obj("api-ccc333", 3, T0 - 1800, "nginx:1.25", restarted=iso(T0 - 1800)),
                  rs_obj("api-ddd444", 4, T0 - 60, "nginx:1.24", restarted=iso(T0 - 1800))]
    st = await drv.state(svc())
    assert st["release_id"] == "api-ddd444"
    assert st["release_at"] == T0 - 60                       # not rev1's creation time
    assert st["previous_release_id"] == "api-ccc333"
    assert st["previous_release_live_s"] == (T0 - 60) - (T0 - 3600)    # the previous release (b) began at T0-3600


# ---- N2: the request in flight at the rollout limit ---------------------------------------------------------------------

async def test_the_request_in_flight_at_the_rollout_limit_gets_the_time_left_and_the_reason_names_the_limit(token_file, monkeypatch):
    import time
    import clockbot.drivers.k8s as mod
    from clockbot.drivers.base import SystemClock
    monkeypatch.setattr(mod, "ROLLOUT_WAIT_S", 1.0)
    monkeypatch.setattr(mod, "POLL_S", 0.2)
    cluster = Cluster(polls=10_000)
    state = {"n": 0}

    async def drip():
        for _ in range(100):
            await asyncio.sleep(0.5)
            yield b" "

    async def handler(req):
        if req.method == "GET" and req.url.path == DPATH:
            state["n"] += 1
            if state["n"] >= 3:                                  # the polls near the limit hang
                return httpx.Response(200, content=drip(), headers={"content-type": "application/json"})
        return cluster.handle(req)
    d = K8sDriver(api_url="https://kube.test", token_file=token_file, clock=SystemClock(),
                  http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    target = await d.resolve(svc())
    steps = d.steps("restart", target)
    await steps[0].fn(CancelToken())
    t0 = time.monotonic()
    with pytest.raises(StepFailed) as e:
        await steps[1].fn(CancelToken())
    assert time.monotonic() - t0 < 1.0 + 0.6                     # not 1.0 + a 10 s request deadline
    assert "did not finish in 1 s" in str(e.value) and "timed out" not in str(e.value)


# ---- N3: the patch step limit covers its calls and is enforced -------------------------------------------------------------

async def test_a_patch_step_ends_at_its_limit_when_the_server_drips(token_file, monkeypatch):
    import time
    import clockbot.drivers.k8s as mod
    monkeypatch.setattr(mod, "PATCH_STEP_LIMIT_S", 1.0)
    cluster = Cluster()

    async def drip():
        for _ in range(100):
            await asyncio.sleep(0.5)
            yield b" "

    async def handler(req):
        if req.method == "PATCH":
            return httpx.Response(200, content=drip(), headers={"content-type": "application/json"})
        return cluster.handle(req)
    d = K8sDriver(api_url="https://kube.test", token_file=token_file, clock=FakeClock(),
                  http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    target = await d.resolve(svc())
    for verb, params in (("restart", {}), ("rollback", {"previous_release_id": "api-aaa111"}),
                         ("scale", {"replicas": "2", "max_replicas": 3})):
        t0 = time.monotonic()
        with pytest.raises(StepFailed, match="did not finish in 1 s"):
            await d.steps(verb, target, params)[0].fn(CancelToken())
        assert time.monotonic() - t0 < 2.5, verb


def test_the_patch_step_limit_covers_three_slow_calls():
    import clockbot.drivers.k8s as mod
    # GET deployment, GET replicasets, PATCH: each up to a 10 s request, a 30 s retry nap and a second 10 s request
    assert mod.PATCH_STEP_LIMIT_S >= 3 * (mod.REQUEST_TIMEOUT_S * 2 + mod.RETRY_CAP_S)


# ---- N4: side-effect texts ---------------------------------------------------------------------------------------------

def test_side_effect_texts_name_the_next_apply_and_the_release_rolled_back_from():
    import clockbot.drivers.k8s as mod
    assert "next apply" in mod.SIDE_EFFECT_SCALE and "GitOps sync" in mod.SIDE_EFFECT_SCALE
    assert "sets replicas" in mod.SIDE_EFFECT_SCALE
    assert "the next apply puts the manifest's template" in mod.SIDE_EFFECT_ROLLBACK
    assert "release rolled back from" in mod.SIDE_EFFECT_ROLLBACK


# ==== fix round 3 ====================================================================================================

async def old_pod_sequence(drv, cluster, clock, counts, **kw):
    """Poll a pod that started long ago, setting its restartCount to each value in turn, 30 s apart."""
    out = []
    for n in counts:
        cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=n, term=("Error", T0 - 3000) if n else None, **kw)
        out.append((await drv.state(svc())).get("starts_10m"))
        clock.t += 30
    return out


# ---- R2-M1 / z28: a known busier pod is not hidden by one unknown container -------------------------------------------

async def test_one_unknown_container_that_cannot_beat_the_known_busiest_pod_does_not_blank_the_reading(drv, cluster, clock):
    assert (await drv.state(svc()))["starts_10m"] == 0
    clock.t += 60
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=5, term=("Error", clock.t - 5))
    cluster.pods[1] = pod_obj("api-bbb222-9", "uid-api-bbb222", T0 - 3000, restarts=2, term=("Error", clock.t - 300))   # first seen now
    assert (await drv.state(svc()))["starts_10m"] == 5


async def test_an_unknown_container_that_could_beat_the_known_busiest_pod_blanks_the_reading(drv, cluster, clock):
    assert (await drv.state(svc()))["starts_10m"] == 0
    clock.t += 60
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=5, term=("Error", clock.t - 5))
    cluster.pods[1] = pod_obj("api-bbb222-9", "uid-api-bbb222", T0 - 3000, restarts=9, term=("Error", clock.t - 300))
    assert "starts_10m" not in await drv.state(svc())


# ---- R2-L1 / z28: init containers and native sidecars count ------------------------------------------------------------------

async def test_init_container_and_sidecar_restarts_count(drv, cluster, clock):
    for kind in ("init", "sidecar"):
        drv._rings.clear()
        got = []
        for n in (0, 2, 4, 8):
            cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, **{kind: n})
            got.append((await drv.state(svc()))["starts_10m"])
            clock.t += 30
        assert got == [0, 2, 4, 8], (kind, got)


async def test_a_young_pod_whose_init_container_crash_loops_is_counted_at_once(drv, cluster, clock):
    cluster.pods[0] = pod_obj("api-ccc333-0", "uid-api-bbb222", T0 - 20, init=3)
    assert (await drv.state(svc()))["starts_10m"] == 3


# ---- R2-L2 / z28 + z24: a restartCount that goes down for the same pod uid ------------------------------------------------

async def test_a_lower_restart_count_for_the_same_pod_adds_the_new_count(drv, cluster, clock):
    assert await old_pod_sequence(drv, cluster, clock, [0, 5]) == [0, 5]
    clock.t += 30
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=1, term=("Error", clock.t - 5))
    assert (await drv.state(svc()))["starts_10m"] == 6                 # 5 seen, then reset to 1: 1 fresh restart added
    clock.t += 30
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=3, term=("Error", clock.t - 5))
    assert (await drv.state(svc()))["starts_10m"] == 8


async def test_a_reset_count_is_never_subtracted(drv, cluster, clock):
    got = await old_pod_sequence(drv, cluster, clock, [0, 5, 0, 1, 2])
    assert got == [0, 5, 5, 6, 7]                                       # the five hidden restarts of the probe stay counted


# ---- R2-L3: a driver error at the end of the wait keeps its own reason -------------------------------------------------------

async def test_a_403_in_the_last_moments_of_the_rollout_wait_is_not_read_as_a_timeout(drv, cluster, clock):
    target = await drv.resolve(svc())
    cluster.polls = 10_000
    steps = drv.steps("restart", target)
    await steps[0].fn(CancelToken())
    start = clock.t
    cluster.hook = lambda m, p: cluster._err(403) if (m == "GET" and p == DPATH and clock.t >= start + 300) else None
    with pytest.raises(StepFailed) as e:
        await steps[1].fn(CancelToken())
    assert "403" in str(e.value) and "did not finish" not in str(e.value)


# ---- R2-L4: the driver's own fullmatch on target names ------------------------------------------------------------------------

@pytest.mark.parametrize("ns,dep", [("shop\n", "api"), ("shop", "api\n"), ("sh op", "api"), ("shop", "")])
async def test_a_name_with_a_trailing_newline_or_a_space_is_refused_before_any_call(drv, cluster, ns, dep):
    with pytest.raises(DriverRefused):
        await drv.resolve(SimpleNamespace(platform=SimpleNamespace(kind="k8s", namespace=ns, deployment=dep)))
    assert cluster.calls == []


# ---- R2-L5: the HPA is named once --------------------------------------------------------------------------------------------

def test_the_scale_side_effect_names_the_hpa_once_and_the_apply_that_puts_the_number_back():
    import clockbot.drivers.k8s as mod
    t = mod.SIDE_EFFECT_SCALE
    assert t.count("HorizontalPodAutoscaler") == 1 and "HPA" not in t
    assert "every 15 s" in t and "next apply or GitOps sync" in t and "sets replicas" in t and "puts that number back" in t


# ---- z21: asleep leaves running and ready_ratio out (not 0), even when pods or a stale status remain ----------------------------

async def test_asleep_leaves_running_and_ready_ratio_out_even_with_stale_ready_counts(drv, cluster):
    cluster.dep["spec"]["replicas"] = 0
    cluster.dep["status"].update(readyReplicas=2, replicas=2, updatedReplicas=0, availableReplicas=2)   # pods still terminating
    st = await drv.state(svc())
    assert st["asleep"] == 1 and "running" not in st and "ready_ratio" not in st


# ==== fix round 4 ====================================================================================================

# ---- R3-L2: a pod answer with no restartCount is not a reset -------------------------------------------------------------

async def test_a_missing_restart_count_keeps_the_last_count_and_is_not_a_reset(drv, cluster, clock):
    """The reviewer's probe: counts 5, 5, absent, 5, 5 with no real restart read 5 for ten minutes (a phantom crash loop)."""
    got = []
    for n in (5, 5, None, 5, 5):
        cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 5000, restarts=n, term=("Error", T0 - 5000) if n else None)
        got.append((await drv.state(svc())).get("starts_10m"))
        clock.t += 10
    assert got == [0, 0, 0, 0, 0]


async def test_a_missing_restart_count_in_the_middle_of_a_real_climb_does_not_hide_it(drv, cluster, clock):
    got = []
    for n in (0, 2, None, 3):
        cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 5000, restarts=n, term=("Error", clock.t - 5) if n else None)
        got.append((await drv.state(svc())).get("starts_10m"))
        clock.t += 10
    assert got == [0, 2, 2, 3]


async def test_a_container_never_seen_with_a_count_leaves_the_reading_out(drv, cluster, clock):
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 5000, restarts=None)
    assert "starts_10m" not in await drv.state(svc())


# ---- R3-L1: a young pod first seen late loses nothing silently when it turns ten minutes old ---------------------------------

async def crash_loop_polls(drv, cluster, clock, first_age, last_age):
    """A pod that crashes once a minute, polled every 10 s from `first_age` to `last_age` seconds of age."""
    start = clock.t - first_age
    rows = []
    while clock.t - start <= last_age:
        age = clock.t - start
        n = int(age // 60)
        cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", start, restarts=n, term=("Error", start + n * 60) if n else None)
        v = (await drv.state(svc())).get("starts_10m")
        true = sum(1 for k in range(1, n + 1) if clock.t - (start + k * 60) <= 600)
        rows.append((int(age), v, true))
        clock.t += 10
    return rows


async def test_a_young_pod_first_seen_late_is_left_out_not_undercounted_when_it_turns_ten_minutes_old(drv, cluster, clock):
    rows = await crash_loop_polls(drv, cluster, clock, first_age=300, last_age=950)
    for age, v, true in rows:
        if age <= 600:
            assert v == true, (age, v, true)                 # young: every restart counted
        elif age < 900:
            assert v is None, (age, v, true)                 # its first look was inside the window: the early restarts are unknown
        else:
            assert v is not None and true - 1 <= v <= true, (age, v, true)     # the first look is 10 min old: exact (one poll of slack)


async def test_a_young_pod_first_seen_with_no_restarts_is_never_left_out_at_the_age_boundary(drv, cluster, clock):
    rows = await crash_loop_polls(drv, cluster, clock, first_age=10, last_age=900)
    assert all(v is not None for _, v, _ in rows)
    assert all(true - 1 <= v <= true for age, v, true in rows if age > 600)


async def test_a_young_pod_first_seen_late_that_cannot_win_does_not_blank_the_reading(drv, cluster, clock):
    """Another pod is known to be busier than any restart the late pod could have hidden."""
    start = clock.t - 300
    cluster.pods = [pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 5000),
                    pod_obj("api-bbb222-9", "uid-api-bbb222", start, restarts=2, term=("Error", start + 200))]
    await drv.state(svc())
    clock.t += 400                                           # the late pod is now 700 s old; its two early restarts are unknown
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 5000, restarts=7, term=("Error", clock.t - 5))
    cluster.pods[1] = pod_obj("api-bbb222-9", "uid-api-bbb222", start, restarts=2, term=("Error", start + 200))
    assert (await drv.state(svc()))["starts_10m"] == 7


# ==== fix round 5 ====================================================================================================
# last_change_at = when the newest container of the deployment's pods started (never a condition flip, a ReplicaSet or a pod creation)

async def test_a_condition_flip_with_no_container_start_does_not_move_last_change_at(drv, cluster, clock):
    before = (await drv.state(svc()))["last_change_at"]
    assert before == T0 - 3000
    cluster.dep["status"]["conditions"] = [{"type": "Available", "status": "False", "lastTransitionTime": iso(T0 - 5)}]   # a probe failure
    assert (await drv.state(svc()))["last_change_at"] == before


async def test_a_new_replicaset_and_a_replacement_pod_whose_container_has_not_started_do_not_move_it(drv, cluster):
    cluster.rs.append(rs_obj("api-ddd444", 3, T0 - 20, "nginx:1.25", restarted=iso(T0 - 20)))
    cluster.pods.append(pod_obj("api-ddd444-1", "uid-api-ddd444", T0 - 15))          # created, still waiting: no container start
    assert (await drv.state(svc()))["last_change_at"] == T0 - 3000


async def test_a_replacement_pod_whose_container_starts_moves_it_to_that_start(drv, cluster):
    cluster.rs.append(rs_obj("api-ddd444", 3, T0 - 20, "nginx:1.25", restarted=iso(T0 - 20)))
    cluster.pods.append(pod_obj("api-ddd444-1", "uid-api-ddd444", T0 - 15, started=T0 - 9))
    assert (await drv.state(svc()))["last_change_at"] == T0 - 9


async def test_a_container_restart_moves_it_to_the_new_start(drv, cluster, clock):
    assert (await drv.state(svc()))["last_change_at"] == T0 - 3000
    clock.t += 60
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=1, term=("Error", clock.t - 3), started=clock.t - 2)
    assert (await drv.state(svc()))["last_change_at"] == clock.t - 2


async def test_a_crash_looping_container_waiting_in_backoff_reports_its_last_start_not_its_exit(drv, cluster, clock):
    clock.t += 60
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, restarts=2, term=("Error", T0 + 40), waiting=True, last_started=T0 + 30)
    cluster.pods[1] = pod_obj("api-bbb222-2", "uid-api-bbb222", T0 - 3000, started=T0 - 3000)
    assert (await drv.state(svc()))["last_change_at"] == T0 + 30             # the start, not the exit at T0 + 40


async def test_last_change_at_is_left_out_when_no_container_has_started(drv, cluster):
    cluster.pods = [pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 15)]
    assert "last_change_at" not in await drv.state(svc())


async def test_an_init_containers_exit_time_is_not_a_start(drv, cluster):
    cluster.pods[0] = pod_obj("api-bbb222-1", "uid-api-bbb222", T0 - 3000, started=T0 - 3000, init=1)     # init: lastState finished at start + 1
    st = await drv.state(svc())
    assert st["last_change_at"] == T0 - 3000


# ==== fix round 6 ====================================================================================================
# last_change_at: a pod's first run is ONE start; rollout_at: the newest ReplicaSet of any kind (for the track to hold off on)

def cstat(name, *, running=None, waiting=False, term_start=None, term_fin=None, last_start=None, last_fin=None, restarts=0):
    cs = {"name": name, "restartCount": restarts}
    if running is not None:
        cs["state"] = {"running": {"startedAt": iso(running)}}
    elif term_start is not None:
        cs["state"] = {"terminated": {"startedAt": iso(term_start), "finishedAt": iso(term_fin), "reason": "Error"}}
    elif waiting:
        cs["state"] = {"waiting": {"reason": "PodInitializing"}}
    if last_start is not None:
        cs["lastState"] = {"terminated": {"startedAt": iso(last_start), "finishedAt": iso(last_fin), "reason": "Error"}}
    return cs


def pod_with(name, rs_uid, start, main, init=None):
    status = {"startTime": iso(start), "containerStatuses": [main]}
    if init is not None:
        status["initContainerStatuses"] = [init]
    return {"metadata": {"name": name, "uid": "puid-" + name, "ownerReferences": [{"kind": "ReplicaSet", "uid": rs_uid}]},
            "status": status}


async def test_a_replacement_pod_with_a_slow_init_container_moves_last_change_at_once(drv, cluster, clock):
    """The reviewer's probe S1b: a node failure, then a replacement pod whose 30 s init runs 16..46 and whose main starts at 47."""
    cluster.rs = [rs_obj("api-bbb222", 2, T0 - 3600, "nginx:1.25")]
    old = T0 - 3000
    seen = []
    for rel in range(0, 90, 10):
        clock.t = T0 + rel
        if rel < 15:
            cluster.pods = [pod_with("api-bbb222-1", "uid-api-bbb222", old, cstat("c", running=old),
                                     init=cstat("init", term_start=old - 20, term_fin=old - 1))]
        elif rel < 47:
            cluster.pods = [pod_with("api-bbb222-2", "uid-api-bbb222", T0 + 15, cstat("c", waiting=True), init=cstat("init", running=T0 + 16))]
        else:
            cluster.pods = [pod_with("api-bbb222-2", "uid-api-bbb222", T0 + 15, cstat("c", running=T0 + 47),
                                     init=cstat("init", term_start=T0 + 16, term_fin=T0 + 46))]
        seen.append((await drv.state(svc()))["last_change_at"])
    moves = [b for a, b in zip(seen, seen[1:]) if b != a]
    assert moves == [T0 + 16], seen                          # one move for one replacement pod (the main start at 47 is the same run)


async def test_a_crash_looping_main_container_still_moves_it_after_the_pods_first_run(drv, cluster, clock):
    cluster.rs = [rs_obj("api-bbb222", 2, T0 - 3600, "nginx:1.25")]
    got = []
    for rel, (cur, prev, n) in ((0, (T0 - 90, None, 0)), (10, (T0 + 5, T0 - 90, 1)), (30, (T0 + 25, T0 + 5, 2)), (70, (T0 + 65, T0 + 25, 3))):
        clock.t = T0 + rel
        main = cstat("c", running=cur, restarts=n, last_start=prev, last_fin=(cur - 1) if prev else None)
        cluster.pods = [pod_with("api-bbb222-1", "uid-api-bbb222", T0 - 101, main, init=cstat("init", term_start=T0 - 100, term_fin=T0 - 91))]
        got.append((await drv.state(svc()))["last_change_at"])
    assert got == [T0 - 100, T0 + 5, T0 + 25, T0 + 65]       # the first run at the init's start, then each restart


async def test_an_app_containers_current_exit_time_is_not_a_start(drv, cluster):
    cluster.pods = [pod_with("api-bbb222-1", "uid-api-bbb222", T0 - 3000,
                             cstat("c", term_start=T0 - 3000, term_fin=T0 - 20))]                   # exited 20 s ago
    assert (await drv.state(svc()))["last_change_at"] == T0 - 3000
    cluster.pods = [pod_with("api-bbb222-1", "uid-api-bbb222", T0 - 3000,
                             {"name": "c", "restartCount": 0, "state": {"terminated": {"finishedAt": iso(T0 - 20), "reason": "Error"}}})]   # no start time at all
    assert "last_change_at" not in await drv.state(svc())


# ---- the rollout seam: a `kubectl rollout restart` is not a release, but the track can hold off on rollout_at ---------------------

async def test_rollout_at_is_the_newest_replicaset_of_any_kind_and_release_at_ignores_a_restart(drv, cluster):
    cluster.rs = [rs_obj("api-aaa111", 1, T0 - 7200, "nginx:1.24"), rs_obj("api-bbb222", 2, T0 - 3600, "nginx:1.25"),
                  rs_obj("api-ccc333", 3, T0 - 40, "nginx:1.25", restarted=iso(T0 - 40))]
    st = await drv.state(svc())
    assert st["rollout_at"] == T0 - 40                       # the restart's ReplicaSet
    assert st["release_at"] == T0 - 3600 and st["release_id"] == "api-ccc333"        # a restart is still not a release


async def test_a_rollout_restart_of_three_replicas_is_explained_by_rollout_at_and_acting_at_every_move(drv, cluster, clock):
    """Every tick at which last_change_at moves must be one the track can hold off: rollout_at set and <= the start,
    acting 1, release_at unchanged. (The track must not count these toward CrashLooping.)"""
    cluster.dep["spec"]["replicas"] = 3
    old = T0 - 3000
    rs_old = rs_obj("api-bbb222", 2, T0 - 3600, "nginx:1.25")
    rs_new = rs_obj("api-ccc333", 3, T0 + 100, "nginx:1.25", restarted=iso(T0 + 100))
    rows = []
    for tick in range(-3, 22):
        clock.t = T0 + 100 + tick * 10
        rolling = tick >= 0
        new_ticks = [1 + 4 * i for i in range(3)]                          # new pod i is created and its container starts here
        n_new = sum(1 for t in new_ticks if rolling and tick >= t)
        old_left = 3 - sum(1 for t in new_ticks if rolling and tick >= t + 3)  # old pod i goes once new pod i is ready
        pods = [pod_with(f"api-bbb222-{i}", "uid-api-bbb222", old, cstat("c", running=old)) for i in range(old_left)]
        for i in range(n_new):
            started = T0 + 100 + new_ticks[i] * 10 - 4
            pods.append(pod_with(f"api-ccc333-{i}", "uid-api-ccc333", started - 1, cstat("c", running=started)))
        cluster.rs = [rs_old] + ([rs_new] if rolling else [])
        cluster.pods = pods
        total = len(pods)
        cluster.dep["metadata"]["generation"] = 4 if rolling else 3
        cluster.dep["status"].update(observedGeneration=cluster.dep["metadata"]["generation"], replicas=total, updatedReplicas=n_new if rolling else 3,
                                     readyReplicas=min(3, total), availableReplicas=min(3, total))
        if not rolling:
            cluster.dep["status"].update(updatedReplicas=3)
        st = await drv.state(svc())
        rows.append((tick, st["last_change_at"], st.get("rollout_at"), st["acting"], st.get("release_at"), st.get("release_id")))
    moved = [(a, b) for a, b in zip(rows, rows[1:]) if b[1] != a[1]]
    assert len(moved) >= 3                                     # one move per replaced pod
    for _, row in moved:
        tick, lca, rollout_at, acting, release_at, _ = row
        assert rollout_at == T0 + 100 and rollout_at <= lca and acting == 1, row
    assert {r[4] for r in rows} == {T0 - 3600}                 # release_at never moved: the restart is not a release
    assert rows[-1][3] == 0                                    # and the rollout ends (acting 0)
