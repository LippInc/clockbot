#!/usr/bin/env bash
# Live check of Clockbot beside a Compose app (deploy/docker/compose.yml). Run on the Linux test server only (it starts
# containers). From the repo root, with the project's Python (the one that has requirements-dev.txt) in $PYTHON:
#
#   PYTHON=/root/install-docker/venv/bin/python bash tools/install/docker_live.sh          # the two-service fixture
#   PYTHON=... P_FILE=/root/p-init/clockbot.yaml bash tools/install/docker_live.sh practice  # a read-only pass beside P
#
# Mode "itwo" (default): starts tests/drivers/fixtures/compose-two.yml as project itwo (the app: nginx, redis and a
# container that crashes), runs `setup.py init` on it, writes a copy of the draft with the nginx service `stateless: true`
# and its restart action `auto`, brings Clockbot up beside it (project cbi, APP_NETWORK=itwo_default) and prints PASS or
# FAIL for: the ops API is healthy; its built-in probe reads nginx up; the agent is on the ops network alone and cannot
# reach nginx, the proxy or the internet; only the ops API is on the app network; the socket is only in the proxy;
# a restart of the stopped nginx through the ops API runs and nginx comes back; the same action in `watch` answers
# would_run false and is refused; a restart of redis (declared, watched only) and of a container that was never
# declared is refused by the ops API and by the proxy (403, called from inside the ops API). Then it removes both
# projects with `down -v`. Exits non-zero on any FAIL.
#
# Mode "practice": a read-only pass beside an app that is already running (the owner's own, here the practice app P):
# project cbip on the network P_NET (default p_default), from a COPY of $P_FILE with every action forced to `watch`; it starts
# the proxy rule, the proxy and the ops API only (no agent, nothing that could act), and shows the probe reads
# $P_SERVICE (default victoriametrics) up. It never stops, restarts or edits the app's containers or files.
#
# It looks only at its own projects (`docker compose -p <project> ...`, `docker inspect` of their containers) and
# removes only what it started. `setup.py init` is run through a wrapper that lists only the app's own project (the
# test server holds other people's containers; an owner's plain `python tools/setup.py init --app <name>` lists all).
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PYTHON="${PYTHON:-python3}"
MODE="${1:-itwo}"
APP_PROJECT="${INSTALL_APP_PROJECT:-itwo}"
CB_PROJECT="${INSTALL_CB_PROJECT:-cbi}"
CBP_PROJECT="${INSTALL_CBP_PROJECT:-cbip}"
export LIVE_WEB_PORT="${LIVE_WEB_PORT:-23781}"
export CLOCKBOT_DASHBOARD_PORT="${CLOCKBOT_DASHBOARD_PORT:-28087}"
FIXTURE="$ROOT/tests/drivers/fixtures/compose-two.yml"
COMPOSE="$ROOT/deploy/docker/compose.yml"
ENVFILE="$ROOT/deploy/docker/.env"
WORK="$(mktemp -d)"
FAILS=0
MADE_ENV=0
# INSTALL_IMAGE: build and run the Python services under another tag (a shared server keeps clockbot-install:local
# for whoever else uses it); empty = the file's own tag
EXTRA=()
if [ -n "${INSTALL_IMAGE:-}" ]; then
  echo 'services:' >"$WORK/image.yml"
  for s in proxyconf opsapi agent dashboard oncall egress opsegressconf opsegress; do echo "  $s: {image: \"$INSTALL_IMAGE\"}" >>"$WORK/image.yml"; done
  EXTRA=(-f "$WORK/image.yml")
fi

pass() { echo "PASS $1"; }
fail() { echo "FAIL $1${2:+: $2}"; FAILS=$((FAILS + 1)); }
say() { echo "---- $*"; }

dc() { docker compose -p "$PROJECT" -f "$COMPOSE" "${EXTRA[@]}" "$@"; }

cleanup() {
  say "cleanup: down -v on the projects this run started"
  if [ "$MODE" = "practice" ]; then
    PROJECT="$CBP_PROJECT" APP_NETWORK="${P_NET:-x}" CLOCKBOT_FILE="$WORK/p.yaml" dc down -v --remove-orphans >/dev/null 2>&1
  else
    PROJECT="$CB_PROJECT" APP_NETWORK="${APP_NETWORK:-x}" CLOCKBOT_FILE="$WORK/clockbot.yaml" dc down -v --remove-orphans >/dev/null 2>&1
    PROJECT="${CB_PROJECT}miss" APP_NETWORK="${APP_NETWORK:-x}" CLOCKBOT_FILE="$WORK/nofile.yaml" dc down -v --remove-orphans >/dev/null 2>&1
    docker compose -p "$APP_PROJECT" -f "$FIXTURE" down -v --remove-orphans >/dev/null 2>&1
  fi
  if [ "$MADE_ENV" = 1 ]; then rm -f "$ENVFILE"; fi
  rm -rf "$WORK"
}
trap cleanup EXIT

project_free() {  # a name taken by anything means: stop, touch nothing
  [ -z "$(docker compose -p "$1" ps -aq 2>/dev/null)" ]
}

preflight() {
  if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
    fail "docker is reachable" "run this on the test server, as a user that can use docker"; trap - EXIT; rm -rf "$WORK"; exit 1
  fi
  for p in "$@"; do
    if ! project_free "$p"; then
      fail "project name $p is free" "set INSTALL_*_PROJECT to an unused name; nothing was started or removed"
      trap - EXIT; rm -rf "$WORK"; exit 1
    fi
  done
  if [ -e "$ENVFILE" ]; then
    fail "deploy/docker/.env does not exist yet" "this script writes it and removes it; move yours aside"
    trap - EXIT; rm -rf "$WORK"; exit 1
  fi
}

write_keys() {
  if (cd "$ROOT" && "$PYTHON" tools/setup.py deploy/docker/.env >"$WORK/keys.out" 2>&1); then
    MADE_ENV=1; pass "setup.py deploy/docker/.env wrote the keys (values not shown)"
  else
    MADE_ENV=1; fail "setup.py deploy/docker/.env wrote the keys" "$(tail -2 "$WORK/keys.out")"; exit 1
  fi
}

# call SERVICE METHOD PATH [JSON [HEADER-ENV]]: one HTTP call made from inside SERVICE to the ops API
# (http://opsapi:7000; from inside opsapi itself http://localhost:7000, because there the name opsapi can resolve to
# the app-network address, which answers /health and alert intake only), with the key read from that container's own
# environment. Prints "<status> <body>".
call() {
  local svc="$1" method="$2" path="$3" body="${4:-}" keyenv="${5:-AGENT_KEY}" base="http://opsapi:7000"
  [ "$svc" = opsapi ] && base="http://localhost:7000"
  dc exec -T "$svc" python - "$method" "$path" "$body" "$keyenv" "$base" <<'PY' 2>&1
import os, sys, urllib.request, urllib.error
method, path, body, keyenv, base = sys.argv[1:6]
hdr = {"AGENT_KEY": "X-Agent-Key", "APPROVAL_TOKEN": "X-Approval-Token"}[keyenv]
req = urllib.request.Request(base + path, method=method,
                             data=body.encode() if body else None,
                             headers={hdr: os.environ.get(keyenv, ""), "Content-Type": "application/json"})
try:
    r = urllib.request.urlopen(req, timeout=90)
    print(r.status, r.read().decode()[:3000].replace("\n", " "))
except urllib.error.HTTPError as e:
    print(e.code, e.read().decode()[:3000].replace("\n", " "))
except Exception as e:
    print("ERR", type(e).__name__)
PY
}

# proxy_call METHOD PATH: one call from inside the ops API container to the Docker socket proxy; prints the status.
proxy_call() {
  dc exec -T opsapi python - "$1" "$2" <<'PY' 2>&1
import sys, urllib.request, urllib.error
try:
    r = urllib.request.urlopen(urllib.request.Request("http://sockproxy:2375" + sys.argv[2], method=sys.argv[1],
                               data=b"" if sys.argv[1] == "POST" else None), timeout=30)
    print(r.status)
except urllib.error.HTTPError as e:
    print(e.code)
except Exception as e:
    print("ERR", type(e).__name__)
PY
}

# appcall URL [POST-BODY [HEADER]]: one request made from inside the app's own nginx container (busybox wget, the
# owner's app network); prints the HTTP status, or ERR when nothing answered
appcall() {
  local url="$1" body="${2:-}" hdr="${3:-}" args=(-S -O /dev/null -T 6)
  [ -n "$body" ] && args+=(--post-data="$body" --header="Content-Type: application/json")
  [ -n "$hdr" ] && args+=(--header="$hdr")
  local s
  s="$(docker exec "$(docker compose -p "$APP_PROJECT" ps -q web)" wget "${args[@]}" "$url" 2>&1 | grep -o 'HTTP/1\.[01] [0-9]*' | tail -1 | cut -d' ' -f2)"
  echo "${s:-ERR}"
}

# reach SERVICE URL: exit 0 when a request from inside SERVICE to URL got any HTTP answer, 1 when it could not connect.
reach() {
  dc exec -T "$1" python - "$2" <<'PY' >/dev/null 2>&1
import sys, urllib.request, urllib.error
try:
    urllib.request.urlopen(sys.argv[1], timeout=6)
except urllib.error.HTTPError:
    pass
except Exception:
    sys.exit(1)
PY
}

# the ops API's own readings source, built the way the launcher builds it, polled once: prints "<name> <value>"
reading() {
  dc exec -T opsapi python - "$1" <<'PY' 2>&1
import asyncio, os, sys, httpx
from clockbot.opsapi.launch import drivers_for
from clockbot.profile import load
from clockbot.readings import ReadingsSource
name = sys.argv[1]
profile = load(os.environ["CLOCKBOT_PROFILE"])
async def main():
    async with httpx.AsyncClient() as http:
        src = ReadingsSource(profile, drivers_for(profile, os.environ, http=http), http)
        await src.poll_once()
        v = src.read(name)
        print(name, v.value, v.state, v.why or "")
asyncio.run(main())
PY
}

# alert STATUS: the app's alert tool tells the ops API that ServiceDown on web is firing or resolved (Alertmanager v4 body,
# bearer token read from the ops API container's own environment; posted from inside that container)
alert() {
  dc exec -T opsapi python - "$1" <<'PY' 2>&1
import json, os, sys, urllib.request, urllib.error
status = sys.argv[1]
body = {"version": "4", "status": status, "alerts": [{"status": status, "fingerprint": "live0001",
        "labels": {"alertname": "ServiceDown", "service": "web", "severity": "page"}, "annotations": {},
        "startsAt": "2026-01-01T00:00:00Z", "endsAt": "0001-01-01T00:00:00Z" if status == "firing" else "2026-01-01T00:05:00Z"}]}
req = urllib.request.Request("http://localhost:7000/v1/alerts/in/am", data=json.dumps(body).encode(), method="POST",
                             headers={"Authorization": "Bearer " + os.environ.get("ALERT_WEBHOOK_TOKEN", ""),
                                      "Content-Type": "application/json"})
try:
    r = urllib.request.urlopen(req, timeout=10)
    print(r.status, r.read().decode()[:200])
except urllib.error.HTTPError as e:
    print(e.code, e.read().decode()[:200])
PY
}

# break_web: the app's nginx keeps running but its workers stop answering (SIGSTOP), so its health probe fails while the
# container is still there for the driver to find; a restart is what brings it back
break_web() {
  docker compose -p "$APP_PROJECT" exec -T web sh -c 'for p in $(ps -o pid,args | grep "nginx: worker" | grep -v grep | while read a b; do echo $a; done); do kill -STOP $p; done' >/dev/null 2>&1
}

wait_healthy() {  # wait_healthy SERVICE SECONDS
  local i
  for i in $(seq 1 "$2"); do
    if [ "$(dc ps "$1" --format '{{.Health}}' 2>/dev/null)" = "healthy" ]; then return 0; fi
    sleep 1
  done
  return 1
}

# ============================================================================================ practice
if [ "$MODE" = "practice" ]; then
  PROJECT="$CBP_PROJECT"
  P_NET="${P_NET:-p_default}"        # reaches compose through deploy/docker/.env, the way the README says
  unset APP_NETWORK
  P_FILE="${P_FILE:-/root/p-init/clockbot.yaml}"
  P_SERVICE="${P_SERVICE:-victoriametrics}"
  export CLOCKBOT_FILE="$WORK/p.yaml"
  preflight "$CBP_PROJECT"
  if [ -z "$(docker network ls -q --filter "name=^${P_NET}\$")" ]; then fail "the network $P_NET exists"; exit 1; fi
  cp "$P_FILE" "$WORK/p.yaml.orig" || { fail "a copy of $P_FILE was made"; exit 1; }
  "$PYTHON" - "$WORK/p.yaml.orig" "$WORK/p.yaml" <<'PY'
import re, sys
text = open(sys.argv[1], encoding="utf-8").read()
out, n = re.subn(r'(\bmode:\s*)["\']?(?:ask|auto)["\']?', r'\1"watch"', text)
open(sys.argv[2], "w", encoding="utf-8", newline="\n").write(out)
print(f"copy of the practice file: {n} action mode(s) forced to watch")
PY
  if grep -Eq 'mode:[[:space:]]*"?(ask|auto)' "$WORK/p.yaml"; then fail "the copy has no action above watch"; exit 1; fi
  pass "the copy has every action in watch mode"
  say "the copy's declared services (names and kinds only)"
  grep -E 'kind:|^  "?[A-Za-z0-9_.-]+"?:\s*$' "$WORK/p.yaml" | head -40
  write_keys
  echo "APP_NETWORK=$P_NET" >>"$ENVFILE"
  if (cd "$ROOT" && "$PYTHON" tools/setup.py check "$WORK/p.yaml" >"$WORK/check.out" 2>&1); then
    pass "setup.py check accepts the copy"
  else
    fail "setup.py check accepts the copy" "$(head -5 "$WORK/check.out")"
  fi
  # only the rule, the proxy and the ops API: no agent, no egress, nothing that could ever act on the app
  if dc up -d --build opsapi >"$WORK/up.out" 2>&1; then pass "proxyconf, sockproxy and opsapi started beside the app on $P_NET"
  else fail "proxyconf, sockproxy and opsapi started" "$(tail -6 "$WORK/up.out")"; exit 1; fi
  if wait_healthy opsapi 90; then pass "the ops API is healthy"; else fail "the ops API is healthy" "$(dc logs --tail 8 opsapi 2>&1)"; fi
  out="$(reading "$P_SERVICE.up")"; echo "     $out"
  case "$out" in "$P_SERVICE.up 1"*) pass "the built-in probe reads $P_SERVICE up";; *) fail "the built-in probe reads $P_SERVICE up" "$out";; esac
  say "the services of this project"; dc ps --format '{{.Service}} {{.State}} {{.Health}}'
  [ "$FAILS" = 0 ] && echo "ALL PASS" || echo "$FAILS FAIL"
  exit "$FAILS"
fi

# ============================================================================================ itwo
PROJECT="$CB_PROJECT"
APP_NETWORK="${APP_PROJECT}_default"; export APP_NETWORK
export CLOCKBOT_FILE="$WORK/clockbot.yaml"
# the "appside" alert source's bearer: made here for this run (not one of the .env keys), handed to the ops API
# through ops.env and to the app-side check below; never printed
LIVE_APPSIDE_TOKEN="$("$PYTHON" -c 'import secrets; print(secrets.token_hex(16))')"
echo "LIVE_APPSIDE_TOKEN=$LIVE_APPSIDE_TOKEN" >"$WORK/ops.env"
export CLOCKBOT_OPS_ENV="$WORK/ops.env"
preflight "$APP_PROJECT" "$CB_PROJECT" "${CB_PROJECT}miss"

say "the app: $FIXTURE as project $APP_PROJECT"
if docker compose -p "$APP_PROJECT" -f "$FIXTURE" up -d >"$WORK/app.out" 2>&1; then pass "the app is up"; else fail "the app is up" "$(tail -5 "$WORK/app.out")"; exit 1; fi
sleep 3

# init, through a wrapper that lists only the app's own project
cat >"$WORK/init_filtered.py" <<'PY'
import sys
sys.path.insert(0, ".")
from clockbot.setup import init_docker
from clockbot.setup.init_docker import default_run
args = sys.argv[1:]
app = args[args.index("--app") + 1]
def run(argv):
    if argv[:3] == ["docker", "ps", "-a"]:
        argv = argv[:3] + ["--filter", "label=com.docker.compose.project=" + app] + argv[3:]
    return default_run(argv)
raise SystemExit(init_docker.main(args, run=run))
PY
if (cd "$ROOT" && "$PYTHON" "$WORK/init_filtered.py" --app "$APP_PROJECT" --out "$WORK/clockbot.init.yaml" >"$WORK/init.out" 2>&1); then
  pass "setup.py init drafted a file from the running app"
else
  fail "setup.py init drafted a file from the running app" "$(tail -3 "$WORK/init.out")"; exit 1
fi
"$PYTHON" - "$WORK/clockbot.init.yaml" "$WORK/clockbot.yaml" "$WORK/clockbot.watch.yaml" <<'PY'
import re, sys
text = open(sys.argv[1], encoding="utf-8").read()
text = text.replace('description: ""', 'description: "a two-service fixture for the live check of the Compose install"')
# the nginx service: say stateless (its commented line), and its restart action runs on its own (auto)
head, sep, rest = text.partition('  "web":')
rest = re.sub(r'^    # stateless: true.*$', '    stateless: true', rest, count=1, flags=re.M)
text = head + sep + rest
# the app's alert tool posts to the ops API: one Alertmanager source, its secret read from ALERT_WEBHOOK_TOKEN
text = text.replace('    - {id: "builtin", kind: "builtin", rules: "on"}',
                    '    - {id: "builtin", kind: "builtin", rules: "on"}' + chr(10) +
                    '    - {id: "am", kind: "alertmanager", secret_env: "ALERT_WEBHOOK_TOKEN", service_label: "service"}' + chr(10) +
                    '    - {id: "appside", kind: "alertmanager", secret_env: "LIVE_APPSIDE_TOKEN", service_label: "service"}')
assert '"am"' in text
auto = re.sub(r'("restart_web": \{verb: "restart", targets: \["web"\], mode: )"watch"', r'\1"auto"', text)
assert auto != text and "stateless: true" in rest
open(sys.argv[2], "w", encoding="utf-8", newline="\n").write(auto)
open(sys.argv[3], "w", encoding="utf-8", newline="\n").write(text)
PY
cp "$WORK/clockbot.yaml" "$WORK/clockbot.auto.yaml"
chmod 644 "$WORK/clockbot.yaml" "$WORK/clockbot.auto.yaml" "$WORK/clockbot.watch.yaml"
if (cd "$ROOT" && "$PYTHON" tools/setup.py check "$WORK/clockbot.yaml" >"$WORK/check.out" 2>&1) && grep -q "restart_web: auto" "$WORK/check.out"; then
  pass "setup.py check accepts the edited file: web stateless, restart_web auto"
else
  fail "setup.py check accepts the edited file" "$(tail -5 "$WORK/check.out")"; exit 1
fi
write_keys

say "Clockbot beside the app: project $CB_PROJECT on $APP_NETWORK"
if dc up -d --build >"$WORK/up.out" 2>&1; then pass "docker compose up -d --build"; else fail "docker compose up -d --build" "$(tail -8 "$WORK/up.out")"; exit 1; fi
if wait_healthy opsapi 120; then pass "the ops API is healthy"; else fail "the ops API is healthy" "$(dc logs --tail 10 opsapi 2>&1)"; fi
out="$(call opsapi GET /health)"; case "$out" in "200 "*ok*) pass "GET /health answers ok ($out)";; *) fail "GET /health answers ok" "$out";; esac
out="$(call opsapi GET /v1/state)"; case "$out" in "200 "*restart_web*auto*|"200 "*auto*restart_web*) pass "the ops API runs the file: restart_web is auto";; *) fail "the ops API runs the file" "$out";; esac
if wait_healthy agent 60 && wait_healthy dashboard 60; then pass "the agent and the dashboard are healthy"; else fail "the agent and the dashboard are healthy"; fi
out="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$CLOCKBOT_DASHBOARD_PORT/health")"
[ "$out" = 200 ] && pass "the dashboard answers on 127.0.0.1:$CLOCKBOT_DASHBOARD_PORT" || fail "the dashboard answers on 127.0.0.1:$CLOCKBOT_DASHBOARD_PORT" "$out"

say "the probe"
out="$(reading web.up)"; echo "     $out"
case "$out" in "web.up 1"*) pass "the built-in probe reads nginx (web.up) up";; *) fail "the built-in probe reads nginx (web.up) up" "$out";; esac

say "who can reach what"
agent_nets="$(docker inspect "$(dc ps -q agent)" --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}')"
[ "$agent_nets" = "${CB_PROJECT}_opsnet " ] && pass "the agent is on ${CB_PROJECT}_opsnet and nothing else" || fail "the agent is on the ops network alone" "$agent_nets"
on_app="$(docker network inspect "$APP_NETWORK" --format '{{range .Containers}}{{.Name}} {{end}}')"
case " $on_app " in *" ${CB_PROJECT}-opsapi-1 "*) ok_a=1;; *) ok_a=0;; esac
if [ "$ok_a" = 1 ] && ! echo " $on_app " | grep -Eq " ${CB_PROJECT}-(agent|dashboard|egress|sockproxy|proxyconf|oncall|opsegress|opsegressconf)"; then
  pass "only the ops API is on the app network ($on_app)"
else
  fail "only the ops API is on the app network" "$on_app"
fi
socks=""
for s in proxyconf sockproxy opsapi agent dashboard egress opsegressconf opsegress; do
  id="$(dc ps -aq "$s" 2>/dev/null)"; [ -n "$id" ] || continue
  if docker inspect "$id" --format '{{range .Mounts}}{{.Source}} {{end}}' | grep -q docker.sock; then socks="$socks $s"; fi
done
[ "$socks" = " sockproxy" ] && pass "the Docker socket is mounted into sockproxy only" || fail "the Docker socket is mounted into sockproxy only" "$socks"
rw="$(docker inspect "$(dc ps -q sockproxy)" --format '{{range .Mounts}}{{if eq .Destination "/var/run/docker.sock"}}{{.RW}}{{end}}{{end}}')"
[ "$rw" = "false" ] && pass "the socket is read-only in sockproxy" || fail "the socket is read-only in sockproxy" "RW=$rw"
hard="$(docker inspect "$(dc ps -q sockproxy)" --format '{{.HostConfig.ReadonlyRootfs}} {{.HostConfig.CapDrop}} {{.HostConfig.SecurityOpt}}')"
[ "$hard" = "true [ALL] [no-new-privileges:true]" ] && pass "sockproxy runs with a read-only root, no capability, no-new-privileges ($hard)"   || fail "sockproxy is hardened (read-only root, cap_drop ALL, no-new-privileges)" "$hard"
if reach agent "http://opsapi:7000/health"; then pass "control: the agent reaches the ops API"; else fail "control: the agent reaches the ops API"; fi
if reach agent "http://web:80/"; then fail "the agent cannot reach nginx (web:80)" "it connected"; else pass "the agent cannot reach nginx (web:80)"; fi
if reach agent "http://sockproxy:2375/_ping"; then fail "the agent cannot reach the proxy" "it connected"; else pass "the agent cannot reach the proxy"; fi
if reach agent "http://opsegress:3128/"; then fail "the agent cannot reach the ops egress proxy" "it connected"; else pass "the agent cannot reach the ops egress proxy (opsegress:3128)"; fi
if reach agent "https://example.com/"; then fail "the agent has no direct route out" "it connected"; else pass "the agent has no direct route out (example.com)"; fi
# By IP, no proxy: Docker gives an internal bridge's gateway address to the host, so without inhibit_ipv4 the agent
# reaches any host process that listens on all interfaces (sshd, a database, ...). A listener this script starts on
# 0.0.0.0 stands in for one; the host must hold no address on opsnet or dockops, and the agent must not connect.
GW_PORT="${LIVE_GW_PORT:-28199}"
gw_info="$("$PYTHON" - "$CB_PROJECT" <<'PY'
import ipaddress, json, subprocess, sys
out = []
for net in ("opsnet", "dockops"):
    name = f"{sys.argv[1]}_{net}"
    cfg = json.loads(subprocess.run(["docker", "network", "inspect", name, "--format", "{{json .IPAM.Config}}"],
                                    capture_output=True, text=True).stdout or "[]") or []
    v4 = [c for c in cfg if ":" not in c.get("Subnet", "")]
    sub = ipaddress.ip_network(v4[0]["Subnet"]) if v4 else None
    gw = v4[0].get("Gateway") if v4 and v4[0].get("Gateway") else (str(next(sub.hosts())) if sub else "")
    out.append(f"{net} {sub} {gw}")
print("\n".join(out))
PY
)"
echo "$gw_info" | sed 's/^/     /'
OPSNET_GW="$(echo "$gw_info" | awk '$1=="opsnet"{print $3}')"
held=""
while read -r net sub gw; do
  [ -n "$sub" ] || continue
  hit="$("$PYTHON" -c 'import ipaddress,subprocess,sys; n=ipaddress.ip_network(sys.argv[1]); print(" ".join(w.split("/")[0] for w in subprocess.run(["ip","-4","-o","addr","show"],capture_output=True,text=True).stdout.split() if "/" in w and w[0].isdigit() and ipaddress.ip_address(w.split("/")[0]) in n))' "$sub")"
  [ -n "$hit" ] && held="$held $net:$hit"
done <<<"$gw_info"
[ -z "$held" ] && pass "the host holds no address on opsnet or dockops (inhibit_ipv4)" || fail "the host holds no address on the internal networks" "$held"
"$PYTHON" -c 'import socket,sys,time; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("0.0.0.0", int(sys.argv[1]))); s.listen(5); s.settimeout(40)
try:
    s.accept()
except Exception:
    pass' "$GW_PORT" &
LISTENER=$!
sleep 1
out="$(dc exec -T agent python - "$OPSNET_GW" "$GW_PORT" <<'PY' 2>&1
import socket, sys
for port in (int(sys.argv[2]), 22):
    s = socket.socket(); s.settimeout(4)
    try:
        s.connect((sys.argv[1], port)); print(f"{port}:CONNECTED", end=" ")
    except Exception as e:
        print(f"{port}:{type(e).__name__}", end=" ")
    finally:
        s.close()
PY
)"
kill "$LISTENER" 2>/dev/null; wait "$LISTENER" 2>/dev/null
case "$out" in *CONNECTED*) fail "the agent cannot reach the host through the opsnet gateway address $OPSNET_GW" "$out";;
  *) pass "the agent cannot reach the host through the opsnet gateway address $OPSNET_GW by IP ($out)";; esac
if reach opsapi "http://web:80/"; then pass "control: the ops API reaches nginx on the app network"; else fail "control: the ops API reaches nginx on the app network"; fi
out="$(dc exec -T agent python -c 'import os; print(sorted(k for k in os.environ if any(w in k for w in ("TOKEN","PLATFORM","HARNESS","APPROVAL","VERCEL","DOCKER"))))' 2>&1)"
[ "$out" = "[]" ] && pass "the agent's environment holds no approval, webhook, platform or Docker variable" || fail "the agent's environment holds no token" "$out"
if dc exec -T agent test -e /etc/clockbot/clockbot.yaml 2>/dev/null; then fail "the setup file is not in the agent"; else pass "the setup file is not in the agent (it reads GET /v1/profile)"; fi
for s in agent opsapi; do
  out="$(dc exec -T "$s" sh -c 'for d in /app/sandbox /app/harness; do [ -e "$d" ] && echo "$d"; done; true' 2>&1)"
  [ -z "$out" ] && pass "the $s image is the product one: no /app/sandbox, no /app/harness" || fail "the $s image holds the sandbox or the grader" "$out"
done

say "from the app network (inside ${APP_PROJECT}-web-1): /health and alert intake only"
OPS_APP_IP="$(docker inspect "$(dc ps -q opsapi)" --format "{{(index .NetworkSettings.Networks \"$APP_NETWORK\").IPAddress}}")"
OPS_OPS_IP="$(docker inspect "$(dc ps -q opsapi)" --format "{{(index .NetworkSettings.Networks \"${CB_PROJECT}_opsnet\").IPAddress}}")"
LOCK='{"by":"dashboard","reason":"spoofed from the app network"}'
for base in "http://opsapi:7000" "http://$OPS_APP_IP:7000"; do
  how="by name"; [ "$base" = "http://opsapi:7000" ] || how="by IP $OPS_APP_IP"
  out="$(appcall "$base/health")"; [ "$out" = 200 ] && pass "app network, $how: GET /health 200" || fail "app network, $how: GET /health 200" "$out"
  for path in /v1/oplog /v1/state /v1/summary /v1/pages /v1/approvals; do
    out="$(appcall "$base$path")"; [ "$out" = 403 ] && pass "app network, $how: GET $path 403" || fail "app network, $how: GET $path 403" "$out"
  done
  out="$(appcall "$base/v1/lockdown" "$LOCK")"; [ "$out" = 403 ] && pass "app network, $how: POST /v1/lockdown 403" || fail "app network, $how: POST /v1/lockdown 403" "$out"
  out="$(appcall "$base/v1/kill" "$LOCK")"; [ "$out" = 403 ] && pass "app network, $how: POST /v1/kill 403" || fail "app network, $how: POST /v1/kill 403" "$out"
done
RESOLVED='{"version":"4","status":"resolved","alerts":[{"status":"resolved","fingerprint":"live-origin-1","labels":{"alertname":"LiveOriginProbe","service":"cache"},"annotations":{},"startsAt":"2026-01-01T00:00:00Z","endsAt":"2026-01-01T00:05:00Z"}]}'
out="$(appcall "http://opsapi:7000/v1/alerts/in/appside" "$RESOLVED" "Authorization: Bearer $LIVE_APPSIDE_TOKEN")"
[ "$out" = 200 ] && pass "app network: alert intake with its bearer accepted (200)" || fail "app network: alert intake with its bearer accepted" "$out"
out="$(appcall "http://opsapi:7000/v1/alerts/in/appside" "$RESOLVED" "Authorization: Bearer wrong-token")"
[ "$out" = 401 ] && pass "app network: alert intake with a wrong bearer refused by the route itself (401)" || fail "app network: alert intake with a wrong bearer refused" "$out"
# Linux takes a packet for any own address on any interface: an app container that can set a route sends to the ops
# API's ops-network address through its app-network interface. That arrives on the trusted address, from outside the
# ops subnet, and must still get 403 (the reply could only go back over the app network).
out="$(docker run --rm --network "$APP_NETWORK" --cap-add NET_ADMIN --label clockbot.live=origin --entrypoint sh nginx:1.27-alpine -c \
  "ip route add $OPS_OPS_IP/32 via $OPS_APP_IP && for p in /health /v1/oplog; do wget -S -O /dev/null -T 6 http://$OPS_OPS_IP:7000\$p 2>&1 | grep -o 'HTTP/1\.[01] [0-9]*' | tail -1 | cut -d' ' -f2; done" 2>&1 | tr '\n' ' ')"
echo "     app container with a route to $OPS_OPS_IP via $OPS_APP_IP: /health, /v1/oplog -> $out"
case "$out" in "200 403 ") pass "routed to the ops-network address from the app network: /health 200, /v1/oplog 403";;
  *" 200 "*|*"200 200"*) fail "routed to the ops-network address from the app network, /v1/oplog is refused" "$out";;
  *) pass "routed to the ops-network address from the app network: no answer at all (Docker drops it): $out";; esac
out="$(call opsapi GET /v1/state)"; case "$out" in *'"locked":false'*) pass "nothing from the app network locked Clockbot (lockdown false)";; *) fail "lockdown is still off" "$(echo "$out" | cut -c1-200)";; esac

say "the dashboard, on Clockbot's own network, with no key"
out="$(curl -s "http://127.0.0.1:$CLOCKBOT_DASHBOARD_PORT/api/status")"
"$PYTHON" -c 'import json,sys; d=json.loads(sys.argv[1]); sys.exit(0 if d.get("summary") and not d.get("errors") else 1)' "$out" \
  && pass "the dashboard reads /v1/summary, approvals, state and pages (no errors)" || fail "the dashboard reads the ops API" "$(echo "$out" | cut -c1-300)"
out="$(curl -s -X POST -H 'x-clockbot: 1' -w ' %{http_code}' "http://127.0.0.1:$CLOCKBOT_DASHBOARD_PORT/api/kill")"
case "$out" in *'"locked":true'*" 200") pass "the dashboard's kill button locks Clockbot (200 locked)";; *) fail "the dashboard's kill button" "$out";; esac
out="$(call opsapi POST /v1/unlock '{"by":"live check"}' APPROVAL_TOKEN)"; case "$out" in "200 "*'"locked":false'*) pass "unlocked with the approval token";; *) fail "unlock" "$out";; esac
out="$(call dashboard POST /v1/lockdown '{"by":"dashboard","reason":"live check"}')"
case "$out" in "200 "*'"locked":true'*) pass "from the dashboard's container, POST /v1/lockdown answers (200 locked)";; *) fail "lockdown from the dashboard's container" "$out";; esac
out="$(call opsapi POST /v1/unlock '{"by":"live check"}' APPROVAL_TOKEN)"; case "$out" in "200 "*'"locked":false'*) pass "unlocked again";; *) fail "unlock again" "$out";; esac

# from here the agent would act on the outage itself: stop it, so the calls below are the only ones
dc stop agent >/dev/null 2>&1

say "restart through the ops API, restart_web auto"
out="$(alert firing)"; case "$out" in "200 "*) pass "the ops API took a ServiceDown alert for web from its Alertmanager source (${out%% *})";; *) fail "the ops API took the alert" "$out";; esac
break_web
ready=0
for i in $(seq 1 40); do
  out="$(call opsapi POST /v1/check/restart_web '{}')"
  case "$out" in *'"would_run":true'*) ready=1; break;; esac
  sleep 2
done
echo "     check: $(echo "$out" | cut -c1-260)"
[ "$ready" = 1 ] && pass "with nginx wedged and the alert firing, the check says would_run true" || fail "with nginx wedged and the alert firing, the check says would_run true" "$out"
reach opsapi "http://web:80/" && fail "nginx is wedged before the restart" "it answered" || pass "nginx is wedged before the restart (no answer on the app network)"
out="$(call opsapi POST /v1/ops/restart_web '{"incident_id":"inc-live-1","idempotency_key":"live-restart-0001","reason":"live check","wait_s":60}')"
echo "     run: $(echo "$out" | cut -c1-300)"
case "$out" in "200 "*'"status":"done"'*) pass "the restart through the ops API ran (status done)";; *) fail "the restart through the ops API ran" "$out";; esac
sleep 2
if reach opsapi "http://web:80/" && docker compose -p "$APP_PROJECT" ps web --format '{{.State}}' | grep -q running; then pass "nginx is back (running, answers on the app network)"; else fail "nginx is back"; fi

say "the same action in watch"
cat "$WORK/clockbot.watch.yaml" >"$WORK/clockbot.yaml"      # in place: the bind mount follows the file, not a new one
out="$(call opsapi POST /v1/reload '' APPROVAL_TOKEN)"
case "$out" in "200 "*) pass "reload took the watch file";; *) fail "reload took the watch file" "$out";; esac
break_web
for i in $(seq 1 40); do
  out="$(call opsapi POST /v1/check/restart_web '{}')"
  case "$out" in *'"name":"trigger","state":"met"'*) break;; esac
  sleep 2
done
echo "     check: $(echo "$out" | cut -c1-260)"
case "$out" in *'"name":"trigger","state":"met"'*) pass "nginx is wedged again and the check sees the trigger met";; *) fail "the check sees the trigger met" "$out";; esac
case "$out" in *'"would_run":false'*'"mode":"watch"'*) pass "in watch the check answers would_run false (mode watch)";; *) fail "in watch the check answers would_run false" "$out";; esac
out="$(call opsapi POST /v1/ops/restart_web '{"incident_id":"inc-live-2","idempotency_key":"live-restart-0002","reason":"live check"}')"
case "$out" in "409 "*mode_watch*) pass "in watch the run is refused (mode_watch)";; *) fail "in watch the run is refused" "$out";; esac
if reach opsapi "http://web:80/"; then fail "nginx was not touched in watch" "it answers again"; else pass "nginx was not touched in watch (still wedged)"; fi
docker compose -p "$APP_PROJECT" restart web >/dev/null 2>&1

say "what is refused"
out="$(call opsapi POST /v1/ops/restart_cache '{"incident_id":"inc-live-3","idempotency_key":"live-restart-0003"}')"
case "$out" in "404 "*unknown_op*) pass "the ops API refuses a restart of redis (no action: 404 unknown_op)";; *) fail "the ops API refuses a restart of redis" "$out";; esac
out="$(call opsapi POST /v1/ops/restart_web '{"params":{"service":"cache"},"incident_id":"inc-live-4","idempotency_key":"live-restart-0004"}')"
case "$out" in "422 "*|"409 "*) pass "the ops API refuses restart_web aimed at redis (${out%% *})";; *) fail "the ops API refuses restart_web aimed at redis" "$out";; esac
out="$(proxy_call POST /containers/${APP_PROJECT}-cache-1/restart)"
[ "$out" = 403 ] && pass "called from inside opsapi, the proxy answers 403 to a restart of redis" || fail "the proxy refuses a restart of redis" "$out"
out="$(proxy_call POST /containers/${APP_PROJECT}-ghost-1/restart)"
[ "$out" = 403 ] && pass "the proxy answers 403 to a restart of a container nothing declares" || fail "the proxy refuses an undeclared container" "$out"
out="$(proxy_call POST /containers/create)"
[ "$out" = 403 ] && pass "the proxy answers 403 to create" || fail "the proxy refuses create" "$out"
out="$(proxy_call GET /containers/${APP_PROJECT}-web-1/json)"
[ "$out" = 200 ] && pass "control: the proxy answers 200 to a read of the declared nginx container" || fail "control: the proxy reads a declared container" "$out"

say "after a change to the file (the README's step 5)"
cat "$WORK/clockbot.auto.yaml" >"$WORK/clockbot.yaml"
if dc up -d --force-recreate proxyconf sockproxy opsapi >"$WORK/recreate.out" 2>&1 && wait_healthy opsapi 90; then pass "up -d --force-recreate proxyconf sockproxy opsapi: the ops API is healthy again"; else fail "force-recreate proxyconf sockproxy opsapi" "$(tail -4 "$WORK/recreate.out")"; fi
out="$(call opsapi GET /v1/state)"; case "$out" in "200 "*'"restart_web":"auto"'*|"200 "*restart_web*auto*) pass "the ops API now runs the changed file (restart_web auto again)";; *) fail "the ops API runs the changed file" "$out";; esac
out="$(proxy_call GET /containers/${APP_PROJECT}-web-1/json)"; [ "$out" = 200 ] && pass "the re-rendered proxy rule still reads the declared nginx container" || fail "the re-rendered proxy rule" "$out"
out="$(proxy_call POST /containers/${APP_PROJECT}-cache-1/restart)"; [ "$out" = 403 ] && pass "and still refuses a restart of redis (403)" || fail "the re-rendered proxy rule refuses redis" "$out"

say "a setup file that does not exist (project ${CB_PROJECT}miss)"
out="$(PROJECT="${CB_PROJECT}miss" CLOCKBOT_FILE="$WORK/nofile.yaml" dc up -d --no-build proxyconf 2>&1 | tail -1)"
echo "     up: $(echo "$out" | cut -c1-200)"
if [ -e "$WORK/nofile.yaml" ]; then fail "a missing setup file leaves nothing in its place on the host" "$(ls -ld "$WORK/nofile.yaml")"
else pass "a missing setup file stops the start and leaves nothing in its place on the host"; fi
PROJECT="${CB_PROJECT}miss" CLOCKBOT_FILE="$WORK/nofile.yaml" dc down -v --remove-orphans >/dev/null 2>&1

say "all containers of $CB_PROJECT"
dc ps -a --format '{{.Service}} {{.State}} {{.Health}}'
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; fi
exit "$FAILS"
