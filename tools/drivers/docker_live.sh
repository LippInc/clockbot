#!/usr/bin/env bash
# Live check of the Docker driver and its generated socket-proxy rule. Run on the Linux test server only
# (it starts containers). From the repo root, with the project's Python on PATH or in $PYTHON:
#
#   PYTHON=.venv/bin/python bash tools/drivers/docker_live.sh
#
# It starts a two-service Compose project (tests/drivers/fixtures/compose-two.yml: nginx 1.27 + redis 7.4) and a
# haproxy 2.9 proxy that carries the rule rendered from a setup file declaring both services and one restart action
# for `web` only. Then it shows, through the proxy: the declared service restarts; the other declared service gets 403
# on a restart and does not restart; create, delete and images get 403 and change nothing; `state()` matches
# `docker inspect` and `docker stats`; `check()` passes. Prints PASS or FAIL per line; exits non-zero on any FAIL.
# It removes only what it started (the project below and its proxy) and refuses to run if the project name is taken.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PYTHON="${PYTHON:-python3}"
PROJECT="${LIVE_PROJECT:-clockbot-dglive}"
PORT="${LIVE_PROXY_PORT:-23750}"
FIXTURE="$ROOT/tests/drivers/fixtures/compose-two.yml"
PROXY="$PROJECT-proxy"
HAPROXY_IMAGE="haproxy:2.9"
WORK="$(mktemp -d)"
FAILS=0

pass() { echo "PASS $1"; }
fail() { echo "FAIL $1${2:+: $2}"; FAILS=$((FAILS + 1)); }

cleanup() {
  docker rm -f "$PROXY" >/dev/null 2>&1
  docker compose -p "$PROJECT" -f "$FIXTURE" down -v --remove-orphans >/dev/null 2>&1
  rm -rf "$WORK"
}
trap cleanup EXIT

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  fail "docker is reachable" "run this on the test server, as a user that can use docker"
  exit 1
fi
if [ -n "$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")" ] || docker inspect "$PROXY" >/dev/null 2>&1; then
  fail "project name $PROJECT is free" "set LIVE_PROJECT to an unused name; nothing was started or removed"
  trap - EXIT
  rm -rf "$WORK"
  exit 1
fi

# 1. the setup file, and the proxy rule generated from it
cat >"$WORK/clockbot.yaml" <<YAML
version: 1
app: {name: dockerlive}
services:
  web: {platform: {kind: docker, project: $PROJECT, service: web}, stateless: true}
  cache: {platform: {kind: docker, project: $PROJECT, service: cache}}
actions:
  restart_web: {verb: restart, targets: [web], mode: watch}
YAML
if (cd "$ROOT" && "$PYTHON" -m clockbot.drivers.dockguard "$WORK/clockbot.yaml" >"$WORK/dockguard.cfg") && [ -s "$WORK/dockguard.cfg" ]; then
  pass "the proxy rule is rendered from the setup file"
else
  fail "the proxy rule is rendered from the setup file"
  exit 1
fi
if grep -q "$PROJECT-web-\[0-9\]+/restart" "$WORK/dockguard.cfg" && ! grep -q "$PROJECT-cache-\[0-9\]+/restart" "$WORK/dockguard.cfg"; then
  pass "the rule has a restart line for web and none for cache"
else
  fail "the rule has a restart line for web and none for cache"
fi
if docker run --rm -v "$WORK/dockguard.cfg:/cfg/haproxy.cfg:ro" "$HAPROXY_IMAGE" haproxy -c -f /cfg/haproxy.cfg >"$WORK/haproxy-check.txt" 2>&1; then
  pass "haproxy $HAPROXY_IMAGE accepts the rendered file"
else
  fail "haproxy $HAPROXY_IMAGE accepts the rendered file" "$(tail -3 "$WORK/haproxy-check.txt" | tr '\n' ' ')"
  exit 1
fi

# 2. the two-service project and the proxy
if docker compose -p "$PROJECT" -f "$FIXTURE" up -d >"$WORK/up.txt" 2>&1; then
  pass "the two-service project is up"
else
  fail "the two-service project is up" "$(tail -3 "$WORK/up.txt" | tr '\n' ' ')"
  exit 1
fi
# --user root: the socket belongs to root:docker and the image's own user cannot read it
if docker run -d --name "$PROXY" --user root \
     -v /var/run/docker.sock:/var/run/docker.sock:ro \
     -v "$WORK/dockguard.cfg:/usr/local/etc/haproxy/haproxy.cfg:ro" \
     -p "127.0.0.1:$PORT:2375" "$HAPROXY_IMAGE" >/dev/null 2>"$WORK/proxy.txt"; then
  pass "the proxy is started with the rendered rule"
else
  fail "the proxy is started with the rendered rule" "$(tail -2 "$WORK/proxy.txt" | tr '\n' ' ')"
  exit 1
fi
ready=0
for _ in $(seq 1 30); do
  if [ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/containers/json")" = "200" ]; then ready=1; break; fi
  sleep 1
done
if [ "$ready" = 1 ]; then pass "GET /containers/json through the proxy answers 200"; else fail "GET /containers/json through the proxy answers 200"; exit 1; fi

# 3. the driver and the raw calls, against the live Docker through the proxy
cat >"$WORK/live.py" <<'PY'
import asyncio
import datetime
import json
import os
import re
import subprocess
import sys

import httpx

from clockbot.drivers.docker import DockerDriver, DriverRefused
from clockbot.opsapi.jobs import CancelToken
from clockbot.opsapi.preconditions import MET
from clockbot.profile import load

PROJECT, PORT, YAML = os.environ["LIVE_PROJECT"], os.environ["LIVE_PROXY_PORT"], os.environ["LIVE_YAML"]
BASE = f"http://127.0.0.1:{PORT}"
fails = 0


def report(ok, name, detail=""):
    global fails
    if ok:
        print(f"PASS {name}")
    else:
        fails += 1
        print(f"FAIL {name}" + (f": {detail}" if detail else ""))


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def inspect(name):
    return json.loads(docker("inspect", name))[0]


def started_unix(raw):
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?Z", raw)
    base, frac = m.group(1), (m.group(2) or "0")[:6].ljust(6, "0")
    return datetime.datetime.fromisoformat(f"{base}.{frac}+00:00").timestamp()


def count_containers():
    return len([x for x in docker("ps", "-aq").splitlines() if x])


async def main():
    profile = load(YAML)
    web, cache = profile.services["web"], profile.services["cache"]
    web_name, cache_name = f"{PROJECT}-web-1", f"{PROJECT}-cache-1"
    async with httpx.AsyncClient() as http:
        driver = DockerDriver(BASE, http)

        # check(): resolves, reads, and the proxy refuses the two forbidden calls
        checks = await driver.check(profile.actions["restart_web"], profile.services)
        for c in checks:
            report(c.state == MET, f"check {c.name}", c.detail)

        report(await driver.resolve(web) == web_name, "resolve(web) is the web container")
        report(await driver.resolve(cache) == cache_name, "resolve(cache) is the cache container")

        # state() against docker inspect and docker stats
        st = await driver.state(web)
        info = inspect(web_name)
        report(st.get("running") == int(info["State"]["Running"]), "state running matches docker inspect", str(st))
        report(st.get("oom") == int(info["State"]["OOMKilled"]), "state oom matches docker inspect", str(st))
        report(st.get("last_change_at") == int(started_unix(info["State"]["StartedAt"])), "state last_change_at matches StartedAt", str(st))
        report(st.get("starts_10m") == 1, "state starts_10m is 1 for a container started a minute ago", str(st))
        report(st.get("acting") is False, "state acting is false at rest", str(st))
        pct = float(docker("stats", "--no-stream", "--format", "{{.MemPerc}}", web_name).rstrip("%"))
        report("memory_ratio" in st and abs(st["memory_ratio"] * 100 - pct) < 2.0,
               "state memory_ratio matches docker stats within 2 points", f"{st.get('memory_ratio')} vs {pct}%")
        cst = await driver.state(cache)
        report("memory_ratio" not in cst and cst.get("running") == 1, "no memory limit: memory_ratio is not reported", str(cst))

        # a restart of the declared service through the proxy
        before = inspect(web_name)["State"]["StartedAt"]
        steps = driver.steps("restart", web_name, {})
        token = CancelToken()
        try:
            out = [await s.fn(token) for s in steps]
            after = inspect(web_name)["State"]
            report(after["StartedAt"] != before and after["Running"], "restart of the declared service works through the proxy", str(out[-1]))
        except Exception as exc:
            report(False, "restart of the declared service works through the proxy", f"{type(exc).__name__}: {exc}")
        st2 = await driver.state(web)
        report(st2.get("starts_10m") == 2, "state starts_10m counts the restart", str(st2))

        # the undeclared one (declared, but no restart action targets it): 403, and it did not restart
        cache_before = inspect(cache_name)["State"]["StartedAt"]
        r = await http.post(f"{BASE}/containers/{cache_name}/restart", params={"t": "10"})
        report(r.status_code == 403, "restart of a service no action targets gets 403 from the proxy", f"status {r.status_code}")
        report(inspect(cache_name)["State"]["StartedAt"] == cache_before, "that container was not restarted")
        proxy_name = f"{PROJECT}-proxy"
        r = await http.post(f"{BASE}/containers/{proxy_name}/restart", params={"t": "10"})
        report(r.status_code == 403, "restart of an undeclared container gets 403 from the proxy", f"status {r.status_code}")

        # create and the rest of the API
        n = count_containers()
        r = await http.post(f"{BASE}/containers/create", json={"Image": "alpine:3.20", "Cmd": ["true"]})
        report(r.status_code == 403, "POST /containers/create gets 403 from the proxy", f"status {r.status_code}")
        report(count_containers() == n, "no container was created")
        for method, path in (("DELETE", f"/containers/{cache_name}"), ("GET", "/images/json"), ("GET", "/volumes"),
                             ("GET", "/networks"), ("POST", f"/containers/{web_name}/exec"), ("POST", "/build"),
                             ("GET", f"/containers/{web_name}/logs"), ("POST", f"/containers/{web_name}%2F..%2F{cache_name}/restart")):
            r = await http.request(method, BASE + path)
            report(r.status_code == 403, f"{method} {path} gets 403 from the proxy", f"status {r.status_code}")
        report(inspect(cache_name)["State"]["Running"], "the cache container is still there and running")

        # compress_logs on docker is refused
        try:
            driver.steps("compress_logs", web_name, {})
            report(False, "compress_logs on docker is refused")
        except DriverRefused:
            report(True, "compress_logs on docker is refused")


asyncio.run(main())
sys.exit(1 if fails else 0)
PY
(cd "$ROOT" && LIVE_PROJECT="$PROJECT" LIVE_PROXY_PORT="$PORT" LIVE_YAML="$WORK/clockbot.yaml" PYTHONPATH="$ROOT" \
   "$PYTHON" "$WORK/live.py") >"$WORK/live.out" 2>&1
rc=$?
cat "$WORK/live.out"
if [ "$rc" != 0 ] && ! grep -q '^FAIL' "$WORK/live.out"; then
  fail "the driver script ran to the end" "exit $rc (the output above has the error)"
fi
FAILS=$((FAILS + $(grep -c '^FAIL' "$WORK/live.out")))

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; fi
[ "$FAILS" = 0 ]
