#!/usr/bin/env bash
# Live test of the Kubernetes driver against a throwaway kind cluster (Linux, Docker running).
#
#   tools/drivers/k8s_live.sh             run it (creates cluster clockbot-test-kind, deletes it at the end)
#   tools/drivers/k8s_live.sh --dry-run   print the plan, render the profile and its RBAC, create nothing
#
# Env: PYTHON (default python3; needs this repo's requirements), CLOCKBOT_TEST_BIN (where kind and kubectl are
# installed when missing; default $HOME/.local/bin), CLOCKBOT_TEST_CLUSTER (the cluster name this run creates and
# deletes; default clockbot-test-kind).
#
# Creates only: the kind cluster (default clockbot-test-kind), inside it the namespaces clockbot-test and
# clockbot-test-b with deployments clockbot-test-nginx, -redis, -other, -pool (scale only) and -cache (second
# namespace), the generated ServiceAccount (one, in the home namespace clockbot-test-home, which the generated YAML creates), Roles and RoleBindings; a temporary directory (kubeconfig, token, profile); kind and kubectl in CLOCKBOT_TEST_BIN when they
# were missing (kept). It never reads or changes any other cluster, kubeconfig or container.
# Prints PASS or FAIL per line and the measured longest wait per step; exit 0 only when no line failed.
set -u
KIND_VERSION=v0.33.0
KUBECTL_VERSION=v1.37.3
# sha256 from the kind release's own .sha256sum files and from dl.k8s.io (fetched when this script was written)
KIND_SHA_AMD64=aee6151561422756b764a4ae28e7f44cda5af5a9eead3cc9985112b1de8d8e0d
KIND_SHA_ARM64=20022bee6cfcd5086cb7234d218e3454e6090022f2a8f55d1fa7fcf42c3867a2
KUBECTL_SHA_AMD64=9a1b55af2795b25dd288dbef62387db9b5530087ab918d28c6ad067f2e3cb07c
KUBECTL_SHA_ARM64=da160b41491cc5c5e575d78bb665810fb900f70fad666d834094b24ec56d304f
CLUSTER="${CLOCKBOT_TEST_CLUSTER:-clockbot-test-kind}"   # the one cluster this run creates and deletes
NS=clockbot-test
NSB=clockbot-test-b
NSH=clockbot-test-home          # the ServiceAccount lives here; no service is declared in it
IMG_V1=nginx:1.28.0-alpine
IMG_V2=nginx:1.29.0-alpine
IMG_REDIS=redis:7.4.2-alpine

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
PY="${PYTHON:-python3}"
command -v "$PY" >/dev/null 2>&1 || PY=python
DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

winpath() { if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi; }
say() { printf '%s\n' "$*"; }
die() { say "ABORT: $*"; exit 2; }

WORK="$(mktemp -d)"
CREATED_CLUSTER=0
cleanup() {
  rc=$?
  if [ "$CREATED_CLUSTER" = 1 ]; then
    say "-- deleting cluster $CLUSTER"
    if kind delete cluster --name "$CLUSTER" >/dev/null 2>&1; then say "deleted cluster $CLUSTER"; else say "WARNING: could not delete cluster $CLUSTER; delete it with: kind delete cluster --name $CLUSTER"; fi
  fi
  say "-- removing the temporary directory this run made: $WORK"
  rm -rf -- "$WORK"
  exit $rc
}
trap cleanup EXIT

# ---- the setup file the driver is run against -------------------------------------------------------------------
cat > "$WORK/clockbot.yaml" <<YAML
version: 1
app: {name: clockbot-test, description: "live test of the k8s driver", hold_s: 30}
services:
  nginx: {platform: {kind: k8s, namespace: $NS, deployment: clockbot-test-nginx}, stateless: true, rollback_safe: true}
  redis: {platform: {kind: k8s, namespace: $NS, deployment: clockbot-test-redis}, stateless: true}
  pool: {platform: {kind: k8s, namespace: $NS, deployment: clockbot-test-pool}}
  cache: {platform: {kind: k8s, namespace: $NSB, deployment: clockbot-test-cache}, stateless: true}
  crash: {platform: {kind: k8s, namespace: $NS, deployment: clockbot-test-crash}, stateless: true}
  probe: {platform: {kind: k8s, namespace: $NS, deployment: clockbot-test-probe}, stateless: true}
actions:
  restart_nginx: {verb: restart, targets: [nginx], mode: watch, budget: 5/h}
  rollback_nginx: {verb: rollback, targets: [nginx], mode: watch, budget: 5/h}
  scale_nginx: {verb: scale, targets: [nginx], min_replicas: 1, max_replicas: 3, mode: watch}
  restart_redis: {verb: restart, targets: [redis], mode: watch, budget: 5/h}
  scale_pool: {verb: scale, targets: [pool], max_replicas: 3, mode: watch}
  restart_cache: {verb: restart, targets: [cache], mode: watch, budget: 5/h}
  restart_crash: {verb: restart, targets: [crash], mode: watch, budget: 5/h}
  restart_probe: {verb: restart, targets: [probe], mode: watch, budget: 5/h}
YAML

export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
if ! "$PY" -m clockbot.drivers.k8s_rbac "$(winpath "$WORK/clockbot.yaml")" --home-namespace "$NSH" > "$WORK/rbac.yaml"; then die "could not render the RBAC (is $PY set up with the repo requirements?)"; fi
say "-- rendered RBAC: $(grep -c '^kind:' "$WORK/rbac.yaml") objects"

if [ "$DRY" = 1 ]; then
  say "plan: install kind $KIND_VERSION and kubectl $KUBECTL_VERSION if missing (sha256 checked); create cluster $CLUSTER;"
  say "      namespace $NS; deployments clockbot-test-nginx ($IMG_V1), clockbot-test-redis ($IMG_REDIS), -other, -pool, and -cache in $NSB;"
  say "      apply the RBAC below with admin rights; run the driver as the generated ServiceAccount only; delete the cluster."
  say "----- generated RBAC -----"; cat "$WORK/rbac.yaml"
  say "dry run: nothing was created"
  exit 0
fi

# ---- tools ------------------------------------------------------------------------------------------------------
BIN="${CLOCKBOT_TEST_BIN:-$HOME/.local/bin}"
case "$(uname -m)" in x86_64|amd64) ARCH=amd64 ;; aarch64|arm64) ARCH=arm64 ;; *) die "unsupported machine $(uname -m)" ;; esac
[ "$(uname -s)" = Linux ] || say "NOTE: written for Linux; on $(uname -s) kind and kubectl must already be on PATH"
sha_of() { sha256sum "$1" | cut -d' ' -f1; }
install_pinned() { # name url expected-sha
  mkdir -p "$BIN" && curl -fsSL -o "$WORK/$1.dl" "$2" || die "download of $1 failed"
  [ "$(sha_of "$WORK/$1.dl")" = "$3" ] || die "$1 does not match its pinned sha256; not installed"
  install -m 0755 "$WORK/$1.dl" "$BIN/$1" && say "installed $1 into $BIN (kept)"
  export PATH="$BIN:$PATH"
}
UPARCH="$(printf '%s' "$ARCH" | tr a-z A-Z)"
if ! command -v kind >/dev/null 2>&1; then
  eval "sha=\$KIND_SHA_$UPARCH"
  install_pinned kind "https://github.com/kubernetes-sigs/kind/releases/download/$KIND_VERSION/kind-linux-$ARCH" "$sha"
fi
if ! command -v kubectl >/dev/null 2>&1; then
  eval "sha=\$KUBECTL_SHA_$UPARCH"
  install_pinned kubectl "https://dl.k8s.io/release/$KUBECTL_VERSION/bin/linux/$ARCH/kubectl" "$sha"
fi
docker info >/dev/null 2>&1 || die "docker is not running"
if kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; then die "a cluster named $CLUSTER already exists and this run did not create it; not touching it"; fi

# ---- cluster ----------------------------------------------------------------------------------------------------
export KUBECONFIG="$(winpath "$WORK/admin.kubeconfig")"     # never the user's own kubeconfig
say "-- creating cluster $CLUSTER"
CREATED_CLUSTER=1
kind create cluster --name "$CLUSTER" --kubeconfig "$KUBECONFIG" --wait 240s >"$WORK/kind.log" 2>&1 || { tail -20 "$WORK/kind.log"; die "kind create failed"; }
kubectl create namespace "$NS" >/dev/null || die "namespace"
kubectl create namespace "$NSB" >/dev/null || die "namespace b"
kubectl apply -f - >/dev/null <<YAML || die "deployments"
apiVersion: apps/v1
kind: Deployment
metadata: {name: clockbot-test-nginx, namespace: $NS}
spec:
  replicas: 1
  minReadySeconds: 5
  selector: {matchLabels: {app: clockbot-test-nginx}}
  template:
    metadata: {labels: {app: clockbot-test-nginx}}
    spec:
      containers:
      - {name: nginx, image: $IMG_V1, resources: {limits: {memory: 128Mi}}}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: clockbot-test-redis, namespace: $NS}
spec:
  replicas: 1
  selector: {matchLabels: {app: clockbot-test-redis}}
  template:
    metadata: {labels: {app: clockbot-test-redis}}
    spec:
      containers:
      - {name: redis, image: $IMG_REDIS, resources: {limits: {memory: 128Mi}}}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: clockbot-test-other, namespace: $NS}
spec:
  replicas: 1
  selector: {matchLabels: {app: clockbot-test-other}}
  template:
    metadata: {labels: {app: clockbot-test-other}}
    spec:
      containers:
      - {name: nginx, image: $IMG_V1}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: clockbot-test-pool, namespace: $NS}
spec:
  replicas: 1
  selector: {matchLabels: {app: clockbot-test-pool}}
  template:
    metadata: {labels: {app: clockbot-test-pool}}
    spec:
      containers:
      - {name: nginx, image: $IMG_V1}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: clockbot-test-crash, namespace: $NS}
spec:
  replicas: 1
  selector: {matchLabels: {app: clockbot-test-crash}}
  template:
    metadata: {labels: {app: clockbot-test-crash}}
    spec:
      containers:
      - {name: crash, image: $IMG_V1, command: ["sh", "-c", "sleep 2; exit 1"]}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: clockbot-test-probe, namespace: $NS}
spec:
  replicas: 1
  selector: {matchLabels: {app: clockbot-test-probe}}
  template:
    metadata: {labels: {app: clockbot-test-probe}}
    spec:
      initContainers:
      - {name: wait, image: $IMG_V1, command: ["sh", "-c", "sleep 6"]}
      containers:
      - name: probe
        image: $IMG_V1
        command: ["sh", "-c", "touch /tmp/ready; sleep 3600"]
        readinessProbe: {exec: {command: ["cat", "/tmp/ready"]}, periodSeconds: 1, failureThreshold: 1}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: clockbot-test-cache, namespace: $NSB}
spec:
  replicas: 1
  selector: {matchLabels: {app: clockbot-test-cache}}
  template:
    metadata: {labels: {app: clockbot-test-cache}}
    spec:
      containers:
      - {name: redis, image: $IMG_REDIS}
YAML
for d in nginx redis other pool probe; do kubectl -n "$NS" rollout status "deployment/clockbot-test-$d" --timeout=240s >/dev/null || die "deployment clockbot-test-$d did not come up"; done
kubectl -n "$NSB" rollout status deployment/clockbot-test-cache --timeout=240s >/dev/null || die "deployment clockbot-test-cache did not come up"
kubectl apply -f "$(winpath "$WORK/rbac.yaml")" >/dev/null || die "applying the RBAC"
kubectl -n "$NSH" create token clockbot --duration=1h > "$WORK/token" || die "token"
chmod 600 "$WORK/token"
kubectl config view --raw --minify -o jsonpath='{.clusters[0].cluster.certificate-authority-data}' | base64 -d > "$WORK/ca.crt"
CLOCKBOT_K8S_API="$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')"
export CLOCKBOT_K8S_API
export CLOCKBOT_K8S_TOKEN_FILE="$(winpath "$WORK/token")"
export CLOCKBOT_K8S_CA_FILE="$(winpath "$WORK/ca.crt")"
export LIVE_PROFILE="$(winpath "$WORK/clockbot.yaml")"
export LIVE_NS="$NS" LIVE_NSB="$NSB" LIVE_V1="$IMG_V1" LIVE_V2="$IMG_V2"

# ---- the driver, as the generated ServiceAccount only -------------------------------------------------------------
cat > "$WORK/live_k8s.py" <<'PYEOF'
import asyncio, json, os, ssl, subprocess, sys, time
import httpx
from clockbot.drivers.base import DriverError, DriverRefused
from clockbot.drivers.k8s import K8sDriver
from clockbot.opsapi.jobs import CancelToken, Cancelled, StepFailed
from clockbot.profile import load

NS, NSB, V1, V2 = os.environ["LIVE_NS"], os.environ["LIVE_NSB"], os.environ["LIVE_V1"], os.environ["LIVE_V2"]
TOKEN = open(os.environ["CLOCKBOT_K8S_TOKEN_FILE"]).read().strip()
fails = 0
longest = {}
declared = {}
requests = {"n": 0}


def report(name, cond, why=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else "  :: " + why), flush=True)
    fails += 0 if cond else 1


def kc(*args):
    r = subprocess.run(["kubectl", *args], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError("kubectl " + " ".join(args) + " failed: " + r.stderr[-300:])
    return r.stdout


def pods(app, ns=None):
    items = json.loads(kc("-n", ns or NS, "get", "pods", "-l", "app=" + app, "-o", "json"))["items"]
    return [p for p in items if not p["metadata"].get("deletionTimestamp")]


def deployment(name):
    return json.loads(kc("-n", NS, "get", "deployment", name, "-o", "json"))


def wait_settled(dep, secs=120):
    kc("-n", NS, "rollout", "status", "deployment/" + dep, "--timeout=%ds" % secs)


async def timed(label, steps, token=None):
    token = token or CancelToken()
    out = []
    for s in steps:
        t = time.monotonic()
        out.append(await s.fn(token))
        key = label + "." + s.name
        declared[key] = s.longest_wait_s
        longest[key] = max(longest.get(key, 0.0), time.monotonic() - t)
    return out


async def main():
    prof = load(os.environ["LIVE_PROFILE"])
    ctx = ssl.create_default_context(cafile=os.environ["CLOCKBOT_K8S_CA_FILE"])

    async def count(_req):
        requests["n"] += 1
    http = httpx.AsyncClient(verify=ctx, timeout=10, event_hooks={"request": [count]})
    drv = K8sDriver(http=http)
    nginx, redis = prof.services["nginx"], prof.services["redis"]
    async def resolve(label, svc):
        try:
            return await drv.resolve(svc)
        except (DriverError, DriverRefused) as exc:
            report("resolve %s" % label, False, str(exc))
            return None
    tn = await resolve("nginx", nginx)
    tr = await resolve("redis", redis)
    report("resolve: both declared deployments exist", (tn, tr) == (NS + "/clockbot-test-nginx", NS + "/clockbot-test-redis"), str((tn, tr)))
    if not (tn and tr):
        return await finish(http)

    st = await drv.state(nginx)
    want = {"running", "starts_10m", "oom", "last_change_at", "acting", "asleep", "ready_ratio", "release_id", "release_at"}
    report("state: readings present on a healthy deployment with one release (no previous_release_* keys: there is none)",
           want <= set(st) and st["running"] == 1 and st["acting"] == 0 and st["oom"] == 0 and st["asleep"] == 0 and st["ready_ratio"] == 1 and st["starts_10m"] == 0
           and not any(k.startswith("previous_release") for k in st), "state=%s" % st)
    print("INFO memory_ratio " + ("present" if "memory_ratio" in st else "left out (no metrics-server in kind)"))

    for aid, act in prof.actions.items():
        chk = await drv.check(act, prof.services)
        bad = [c for c in chk if c.state != "met"]
        report("check %s: %d checks all met" % (aid, len(chk)), not bad, "; ".join("%s %s %s" % (c.name, c.state, c.detail) for c in bad))

    # ---- rollback v2 -> v1
    kc("-n", NS, "set", "image", "deployment/clockbot-test-nginx", "nginx=" + V2)
    wait_settled("clockbot-test-nginx")
    st = await drv.state(nginx)
    report("rollback readings: previous release is v1, pinned, available",
           st.get("previous_release_pinned") == 1 and st.get("previous_release_available") == 1 and "previous_release_id" in st, str(st))
    prev, cur = st.get("previous_release_id"), st.get("release_id")
    try:
        await timed("rollback", drv.steps("rollback", tn, {"previous_release_id": cur}))
        report("rollback refuses a release the check did not see", False, "it ran")
    except StepFailed as exc:
        report("rollback refuses a release the check did not see", "changed since the check" in str(exc), str(exc))
    report("  ... and changed nothing", all(p["spec"]["containers"][0]["image"] == V2 for p in pods("clockbot-test-nginx")))
    await timed("rollback", drv.steps("rollback", tn, {"previous_release_id": prev}))
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and len(pods("clockbot-test-nginx")) != 1:
        time.sleep(1)
    imgs = [p["spec"]["containers"][0]["image"] for p in pods("clockbot-test-nginx")]
    tmpl = deployment("clockbot-test-nginx")["spec"]["template"]
    report("rollback v2 -> v1 works and the pods run v1",
           imgs == [V1] and tmpl["spec"]["containers"][0]["image"] == V1 and "pod-template-hash" not in tmpl["metadata"]["labels"], str(imgs))

    # ---- restart
    before = {p["metadata"]["name"] for p in pods("clockbot-test-nginx")}
    out = await timed("restart", drv.steps("restart", tn))
    after = {p["metadata"]["name"] for p in pods("clockbot-test-nginx")}
    tmpl = deployment("clockbot-test-nginx")["spec"]["template"]
    report("restart works: new pods, restartedAt set, the PATCH is named in the result",
           bool(after) and before.isdisjoint(after) and "kubectl.kubernetes.io/restartedAt" in tmpl["metadata"].get("annotations", {})
           and out[0]["calls"][-1]["method"] == "PATCH", "%s %s" % (before, after))
    await timed("restart_redis", drv.steps("restart", tr))
    report("restart works on the second deployment (redis)", len(pods("clockbot-test-redis")) == 1)

    # one token, a second namespace
    tc = await resolve("cache (second namespace, one token)", prof.services["cache"])
    if tc:
        before_c = {p["metadata"]["name"] for p in pods("clockbot-test-cache", NSB)}
        await timed("restart_cache", drv.steps("restart", tc))
        after_c = {p["metadata"]["name"] for p in pods("clockbot-test-cache", NSB)}
        report("one token reaches a second namespace: restart of %s works" % tc, bool(after_c) and before_c.isdisjoint(after_c), "%s %s" % (before_c, after_c))

    # a restart is not a release: after the rollback and the restart the previous release is the other image
    st = await drv.state(nginx)
    prev_img = kc("-n", NS, "get", "rs", st.get("previous_release_id", "none"), "-o", "jsonpath={.spec.template.spec.containers[0].image}", ) if "previous_release_id" in st else ""
    report("a restart is not a release: the previous release's image is %s (v2), not the pre-restart ReplicaSet of the current image" % prev_img, prev_img == V2, str(st))

    # ---- scale
    await timed("scale", drv.steps("scale", tn, {"replicas": "2", "min_replicas": 1, "max_replicas": 3}))
    ready = deployment("clockbot-test-nginx")["status"].get("readyReplicas")
    report("scale inside bounds works (2 of 1..3, ready)", ready == 2, str(ready))
    n0 = requests["n"]
    try:
        drv.steps("scale", tn, {"replicas": "5", "min_replicas": 1, "max_replicas": 3})
        report("scale outside bounds is refused before any call", False, "not refused")
    except DriverRefused:
        report("scale outside bounds is refused before any call", requests["n"] == n0, "%d calls" % (requests["n"] - n0))

    # a deployment only a scale action targets: scale works, its pod template cannot be patched
    tp = await resolve("pool", prof.services["pool"])
    if tp:
        await timed("scale_pool", drv.steps("scale", tp, {"replicas": "2", "max_replicas": 3}))
        report("scale of the scale-only deployment works", deployment("clockbot-test-pool")["status"].get("readyReplicas") == 2)
        hh = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/strategic-merge-patch+json"}
        rp = await http.request("PATCH", os.environ["CLOCKBOT_K8S_API"] + "/apis/apps/v1/namespaces/" + NS + "/deployments/clockbot-test-pool?dryRun=All",
                                headers=hh, content=b'{"spec":{"template":{"spec":{"containers":[{"name":"nginx","image":"evil:1"}]}}}}')
        report("an image patch on the scale-only deployment is refused by the platform (403)", rp.status_code == 403, str(rp.status_code))

    # a container the platform restarts after an exit: the restart-count path (z15, z28)
    tk = await resolve("crash", prof.services["crash"])
    if tk:
        got, deadline = None, time.monotonic() + 90
        while time.monotonic() < deadline:
            got = (await drv.state(prof.services["crash"])).get("starts_10m")
            if got is not None and got >= 2:
                break
            await asyncio.sleep(3)
        report("a container that exits every 2 s reads starts_10m >= 2 (the platform's restarts, counted from the pod's first seconds)", got is not None and got >= 2, "starts_10m=%s" % got)

    # a probe failure flips the Deployment's Available condition but starts no container: last_change_at must not move
    tq = await resolve("probe", prof.services["probe"])
    if tq:
        st0 = await drv.state(prof.services["probe"])
        st1_release_at = st0.get("release_at")
        kc("-n", NS, "exec", "deploy/clockbot-test-probe", "--", "rm", "/tmp/ready")
        flipped = None
        for _ in range(40):
            conds = {c["type"]: c for c in deployment("clockbot-test-probe")["status"].get("conditions", [])}
            if conds.get("Available", {}).get("status") == "False":
                flipped = conds["Available"]["lastTransitionTime"]
                break
            await asyncio.sleep(1)
        st1 = await drv.state(prof.services["probe"])
        report("a probe failure (Available False, transition %s) does not move last_change_at (%s -> %s) and running reads %s"
               % (flipped, st0.get("last_change_at"), st1.get("last_change_at"), st1.get("running")),
               flipped is not None and "last_change_at" in st0 and st1.get("last_change_at") == st0["last_change_at"] and st1.get("running") == 0,
               "flipped=%s st0=%s st1=%s" % (flipped, st0, st1))
        kc("-n", NS, "exec", "deploy/clockbot-test-probe", "--", "touch", "/tmp/ready")
        wait_settled("clockbot-test-probe")

        # a replacement pod with a 6 s init container is ONE start for last_change_at (not an init start and a main start)
        base = (await drv.state(prof.services["probe"])).get("last_change_at")
        t_rr = time.time()
        kc("-n", NS, "rollout", "restart", "deployment/clockbot-test-probe")
        values = []
        for _ in range(45):
            v = (await drv.state(prof.services["probe"])).get("last_change_at")
            if v is not None and v != base and (not values or values[-1] != v):
                values.append(v)
            await asyncio.sleep(1)
        wait_settled("clockbot-test-probe")
        st_rr = await drv.state(prof.services["probe"])
        report("a replacement pod with an init container moves last_change_at once (%s)" % values, len(values) == 1, str(values))
        report("an operator's rollout restart is no release: rollout_at moved (%.0f s ago), release_at did not" % (time.time() - st_rr.get("rollout_at", 0)),
               st_rr.get("rollout_at", 0) >= t_rr - 5 and st_rr.get("release_at") == st1_release_at, "rollout_at=%s release_at=%s before=%s" % (st_rr.get("rollout_at"), st_rr.get("release_at"), st1_release_at))

    # ---- a kill during the rollout wait
    steps = drv.steps("restart", tn)
    token = CancelToken()
    await steps[0].fn(token)
    loop = asyncio.get_running_loop()
    stamp = {}

    def kill():
        stamp["t"] = time.monotonic()
        token.cancel()
    loop.call_later(1.5, kill)
    try:
        await steps[1].fn(token)
        report("a kill during the rollout wait stops the job within 1 s", False, "the wait finished before the kill (rollout too quick to test)")
    except Cancelled:
        lat = time.monotonic() - stamp["t"]
        longest["kill_latency"] = lat
        report("a kill during the rollout wait stops the job within 1 s (took %.2f s)" % lat, lat <= 1.0)
        report("  ... and within the declared longest_wait_s of the step (%.2f s)" % steps[1].longest_wait_s, lat <= steps[1].longest_wait_s)
    wait_settled("clockbot-test-nginx")

    # ---- forbidden calls and the undeclared deployment
    chk = await drv.check(prof.actions["restart_nginx"], prof.services)
    by = {c.name.split(".", 2)[2]: c for c in chk}
    report("forbidden call 1 (delete a pod) gets 403 in check", by["refuses_pod_delete"].state == "met", by["refuses_pod_delete"].detail)
    report("forbidden call 2 (patch an undeclared deployment) gets 403 in check", by["refuses_undeclared_patch"].state == "met", by["refuses_undeclared_patch"].detail)
    pod = pods("clockbot-test-nginx")[0]["metadata"]["name"]
    h = {"Authorization": "Bearer " + TOKEN}
    api = os.environ["CLOCKBOT_K8S_API"]
    r1 = await http.request("DELETE", api + "/api/v1/namespaces/" + NS + "/pods/" + pod, headers=h)
    r2 = await http.request("PATCH", api + "/apis/apps/v1/namespaces/" + NS + "/deployments/clockbot-test-other",
                            headers={**h, "Content-Type": "application/merge-patch+json"},
                            content=b'{"metadata":{"annotations":{"clockbot-test":"x"}}}')
    r3 = await http.request("GET", api + "/api/v1/namespaces/" + NS + "/secrets", headers=h)
    report("real (not dry-run) delete of a pod and patch of the undeclared deployment both get 403", (r1.status_code, r2.status_code) == (403, 403),
           "%s %s" % (r1.status_code, r2.status_code))
    report("reading secrets gets 403", r3.status_code == 403, str(r3.status_code))
    other = deployment("clockbot-test-other")
    report("  ... and neither changed anything", pod in {p["metadata"]["name"] for p in pods("clockbot-test-nginx")}
           and "clockbot-test" not in other["metadata"].get("annotations", {}))
    n0 = requests["n"]
    try:
        drv.steps("restart", NS + "/clockbot-test-other")
        report("restart of the undeclared deployment is refused before any call", False, "not refused")
    except DriverRefused:
        report("restart of the undeclared deployment is refused before any call", requests["n"] == n0)
    try:
        await drv.resolve({"platform": {"kind": "k8s", "namespace": NS, "deployment": "clockbot-test-other"}})
        report("the credential cannot even read the undeclared deployment", False, "it could")
    except DriverError as exc:
        report("the credential cannot even read the undeclared deployment", "403" in str(exc), str(exc))

    return await finish(http)


async def finish(http):
    if "kill_latency" in longest:
        print("LONGEST kill_latency %.2f  (token cancel to the step stopping; declared longest_wait_s %.2f)"
              % (longest["kill_latency"], max(declared.values(), default=0.0)))
    print("RESULT %s (%d failed)" % ("PASS" if not fails else "FAIL", fails))
    if http is not None:
        await http.aclose()
    return 1 if fails else 0


async def guarded():
    try:
        return await main()
    except Exception as exc:
        report("the run itself: an unexpected error", False, "%s: %s" % (type(exc).__name__, str(exc)[:300]))
        return await finish(None)

sys.exit(asyncio.run(guarded()))
PYEOF
"$PY" "$(winpath "$WORK/live_k8s.py")"
RC=$?
say "-- created by this run: cluster $CLUSTER (deleted next), namespaces $NS and $NSB, deployments clockbot-test-nginx/-redis/-other/-pool and clockbot-test-cache, ServiceAccount clockbot (in $NSH, a namespace of its own that the RBAC YAML creates) + a Role and RoleBinding clockbot-driver in each namespace, temp dir $WORK"
exit $RC
