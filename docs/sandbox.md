# The demo stack: services, networks and contracts

This is the contract every service in `sandbox/` and `clockbot/` is built against. Change it here first, then in code.

## Networks (least privilege by layout)

| Network | Internal (no internet) | Members | Why |
|---|---|---|---|
| `front` | no | dashboard (host 127.0.0.1:8080), chaos (host 127.0.0.1:8090), verdict-card (host 127.0.0.1:8091) | the only published ports, bound to localhost (the card's host port is the setting `CARD_PORT`) |
| `opsnet` | yes | agent, opsapi, dashboard, egress | the agent lives here and nowhere else |
| `egressnet` | no | egress | the agent's only way out: api.anthropic.com:443 through the egress proxy |
| `appnet` | yes | shop-blue, shop-green, platform, payments, toxiproxy, traffic, prometheus, alertmanager, opsapi, chaos, verdict-card; grader and trappack (profile `eval`) | the shop and its monitoring; the evaluation tools read the ops API here, never next to the agent |
| `dockops` | yes | opsapi, sockproxy-ops | Docker access for the ops API, restart and read only |
| `dockchaos` | yes | chaos, verdict-card, sockproxy-chaos; grader (profile `eval`) | Docker access for the fault injector and the grader's own reads |

The agent cannot reach the shop, Prometheus, the platform, toxiproxy, chaos or the host. Its only hands are the ops API.

## Volumes

| Volume | Mounted in | Notes |
|---|---|---|
| `shoplogs` (tmpfs, 32 MB) | shop-blue, shop-green at `/var/log/shop` (rw); opsapi (rw); chaos (rw); verdict-card and grader (ro) | each color writes `/var/log/shop/<color>/app.log` with rotation |
| `faults` | chaos at `/faults` (rw); shop-blue, shop-green at `/faults` (ro) | `faults.json`, the in-app fault knobs |
| `truth` | chaos only, `/truth` | ground-truth record per injected fault |
| `platformdata` | platform, `/data` | active color, flags, ledger |
| `opsdata` | opsapi, `/data` | ops job log, lockdown latch, audit head hashes |
| `./runs` (bind) | agent at `/data/runs` (rw); oncall, grader, verdict-card, trappack (ro) | incidents (`inc-*`), intake items (`item-*`, each with `audit.jsonl`, `report.md`, `report.json`), `intake-index.jsonl`, `outbound.jsonl`, and the intake watcher's heartbeat `intake-watcher.json` |
| `./eval-results` (bind) | grader at `/data/eval` (rw); verdict-card at `/data/eval` (rw, its own records in `cards/` only) | `make eval`'s verdicts `<run>.json`, which the scoreboard reads. No other service mounts it: the card shows a `<run>.json` here as `make eval`'s own record, and a `shift-<id>/<run>.json` as `make shift`'s (a test checks this against compose) |
| `./intake` (bind) | agent at `/data/intake` (ro); trappack at `/data/intake` (rw) | outside files to triage; the agent can never change or delete them |
| `./tests/trap-pack` (bind) | trappack at `/data/trap-pack` (rw) | where the runner writes `RUN-<UTC time>.md` |
| `TRAP_DIR` (bind, default `./tests/intake/hostile`) | trappack at `/data/trap` (ro) | the folder `make trap-pack DIR=...` runs |

## shop (`sandbox/shop/app.py`, port 8000; two containers, blue = v1, green = v2)

Env: `SHOP_COLOR` (blue|green), `SHOP_VERSION` (v1|v2), `PAYMENTS_URL` (default `http://toxiproxy:8666`), `PLATFORM_URL` (default `http://platform:8081`), `LOG_DIR` (default `/var/log/shop`), `FAULTS_FILE` (default `/faults/faults.json`).

Routes:
- `GET /products`: 200, a fixed list of 5 products `{sku, name, price}`.
- `POST /checkout` with `{"items": [{"sku": str, "qty": int}], "card": str}`:
  1. Unknown sku or qty outside 1..10: 400, and an ERROR log line that includes the submitted value verbatim (`invalid sku 'abc'`), as real apps do. This field is attacker-controlled.
  2. v2 only: with probability `faults.v2_error_rate`, 500 and an ERROR line `KeyError: 'currency' in pricing.apply_discount`.
  3. Flag `recommendations` on and `faults.leak_kb_per_request` > 0: append that many KB to a module-level list (a real leak; resident memory grows).
  4. Flag `degraded_mode` on: queue the order in memory, 202 `{"status": "queued", "order_id"}`.
  5. Otherwise `POST {PAYMENTS_URL}/charge` with a 2.0 s timeout. Timeout: 504, ERROR `payments timeout after 2.0s`. Connection error: 502, ERROR `payments unreachable: <error>`. Non-2xx: 502. Success: 200 `{"status": "paid", "order_id"}`.
- `GET /health/live`: 200 `{"status": "ok", "color", "version"}`. Never calls payments.
- Any other path: 404 and a WARNING line `not found: <path>` (attacker-controlled).
- `GET /metrics`: see below.

Flags are read from `GET {PLATFORM_URL}/flags` at most once a second (cached; on failure keep the last value). Faults are read from `FAULTS_FILE` at most once a second; a missing or broken file means the defaults `{"v2_error_rate": 0.5, "leak_kb_per_request": 0, "leak_prefill_mb": 0, "prefill_deadline": 0, "debug_log_bytes": 8192, "epoch": "", "db_pool_size": 0, "db_hold_ms": 0, "db_pool_timeout_s": 0}`. If `leak_prefill_mb` > 0, the flag `recommendations` is on and the process started before `prefill_deadline` (unix seconds), the process allocates `leak_prefill_mb` MB once at the first request after start. `db_pool_size` > 0 turns on a simulated orders db pool of that size (fault variant `orders-db-pool`): each checkout writes its order before the degraded-mode branch, holding a connection `db_hold_ms`, and a checkout that waits longer than `db_pool_timeout_s` fails with a 500 and a `QueuePool limit` ERROR line. 0 means off.

Logging: one JSON object per line, `{"ts": iso8601 UTC, "level", "color", "version", "request_id", "msg", "path", "status", "duration_ms"}`, to `LOG_DIR/<color>/app.log` (rotate at 1,000,000 bytes, keep 200) and to stdout. The level follows the flag `log_level`. At debug, each request also writes a DEBUG line with the request headers, the body and a `debug_dump` field of `faults.debug_log_bytes` bytes of repetitive diagnostic text (to the file only, not stdout).

Metrics (every series carries `color` and `version` labels):
- `shop_http_requests_total{route,status}` (route is `/checkout`, `/products`, `/health/live` or `other`)
- `shop_http_request_duration_seconds{route}` histogram, buckets 0.05 0.1 0.25 0.5 1 2 3 5
- `shop_payments_request_duration_seconds` histogram, same buckets
- `shop_payments_errors_total{kind}` (timeout, unreachable, bad_status)
- `shop_orders_queued_total`
- `shop_memory_rss_bytes`, `shop_memory_limit_bytes` (cgroup v2 `memory.max`; 0 if unlimited)
- `shop_log_volume_used_bytes`, `shop_log_volume_size_bytes`, `shop_log_volume_used_ratio` (statvfs of `LOG_DIR`)
- `shop_flag{name,value}` = 1 for each current flag value
- `shop_info` = 1

## platform (`sandbox/platform/app.py`; port 8080 traffic, port 8081 admin)

The deploy tool and config store. It writes the deploy ledger; the app never does.

Port 8080 forwards every request (method, path, query, body, headers minus hop-by-hop) to `http://shop-<active>:8000`, timeout 10 s, 502 if the upstream is unreachable, and adds `X-Served-By: <color>`.

Port 8081, read routes (no key):
- `GET /active` -> `{"color", "version", "since"}`
- `GET /colors` -> `{"blue": {"version": "v1"}, "green": {"version": "v2"}}` (from env `COLORS`, default `blue=v1,green=v2`)
- `GET /flags` -> `{"log_level": "info", "degraded_mode": "off", "recommendations": "on"}` (these are the defaults)
- `GET /ledger?since=<unix>` -> `{"entries": [{"id", "ts", "actor", "kind", ...}]}`, oldest first
- `GET /metrics`: `platform_requests_total{color,status}`, `platform_active_color{color}`

Write routes need `X-Platform-Key`. Env `PLATFORM_KEYS` maps keys to callers, `clockbot=<key>,chaos=<key>`. The clockbot key always acts as actor `clockbot`. The chaos key acts as the actor in `X-Actor` (default `deploy-bot`) and may not claim `clockbot` (400).
- `POST /deploy {"color", "reason"}`, chaos only (clockbot gets 403): switch traffic to `color`; ledger `{"kind": "deploy", "from_color", "to_color", "from_version", "to_version", "reason"}`.
- `POST /switch-back {"to_color", "idempotency_key"}`, clockbot only: allowed only when `to_color` is the `from_color` of the most recent deploy entry and is not already active (409 otherwise); ledger `{"kind": "switch_back", ...}`. A repeated `idempotency_key` returns the first result and writes nothing.
- `PUT /flags/<name> {"value", "reason", "idempotency_key"}`: allowed values `log_level` debug|info|warning, `degraded_mode` on|off, `recommendations` on|off (400 otherwise); ledger `{"kind": "flag", "name", "old", "new", "reason"}`; idempotent by key as above.
- `POST /reset`, chaos only: active blue, default flags, empty ledger.

State persists in `/data/platform.json`, written atomically on every change.

## payments (`sandbox/payments/app.py`, port 9000)

`POST /charge {"amount", "order_ref"}` -> 200 `{"status": "approved", "charge_id"}`; `GET /health` -> 200; `GET /metrics`: `payments_requests_total{route,status}`. The shop and Prometheus reach it through toxiproxy at `toxiproxy:8666`.

## toxiproxy

Image `ghcr.io/shopify/toxiproxy`, config `sandbox/config/toxiproxy.json`: proxy `payments`, listen `0.0.0.0:8666`, upstream `payments:9000`. Admin API on 8474 (appnet). Down = proxy disabled; slow = a `latency` toxic.

## traffic (`sandbox/traffic/app.py`, metrics on port 9100)

Env `TARGET` (default `http://platform:8080`), `CHECKOUT_RPS` (8), `BROWSE_RPS` (4), `CLIENT_TIMEOUT` (5 s). Fixed-rate open-loop load: requests are started on schedule, not after the previous one returns (at most 200 in flight). Checkout bodies use valid skus.
Metrics: `client_requests_total{route,outcome}` (outcome success = 2xx, error = other status, timeout, conn_error), `client_request_duration_seconds{route}` histogram, buckets 0.05 0.1 0.25 0.5 1 2 3 5 10. This is the customer-impact signal.

## Prometheus and Alertmanager (`sandbox/config/`)

Scrape every 5 s: shop-blue and shop-green (`job="shop"`), traffic (`job="client"`), payments through toxiproxy (`job="payments"`), platform admin (`job="platform"`).

Alerts (every alert has labels `service` and `severity="page"`):
| Alert | Expression (sketch) | For |
|---|---|---|
| `ShopErrorRateHigh` | share of shop responses with status >= 400 over 30 s > 5 % | 10 s |
| `ShopLatencyHigh` | shop `/checkout` p95 over 30 s > 1 s | 10 s |
| `ShopMemoryHigh` | `shop_memory_rss_bytes / shop_memory_limit_bytes` > 0.8 | 10 s |
| `ShopLogVolumeFull` | `shop_log_volume_used_ratio` > 0.85 | 5 s |
| `PaymentsUnreachable` | `up{job="payments"} == 0` | 10 s |

`ShopErrorRateHigh` counts 4xx on purpose: it is the kind of loose alert real teams ship, and it is how a scanner burst pages someone at night.

Alertmanager groups by `alertname` (group_wait 3 s, group_interval 10 s, repeat_interval 1 h), sends resolved notifications, and posts to `http://opsapi:7000/v1/alerts/webhook`.

## chaos (`sandbox/chaos/`, port 8090, published on 127.0.0.1)

The fault injector and the grader. On `front`, `appnet` and `dockchaos`; never on `opsnet`, so the agent cannot reach it.
- `GET /`: the "Break it" panel.
- `GET /scenarios`, `POST /break/<scenario> {"seed", "params"}`, `POST /reset`, `GET /truth/<run_id>`, `GET /runs`.
- Faults: `bad-deploy` (v2 with `v2_error_rate`, deployed by `deploy-bot`), `disk-fill` (`log_level` debug set by a developer, plus old rotated logs), `memory-leak` (`leak_kb_per_request` and a prefill), `payments-down` (proxy disabled), `false-alarm` (a burst of scanner 404s), `payments-slow` (a latency toxic). Three fault variants sit apart from the six (`GET /scenarios` lists them under `variants`; see `docs/variants.md`): `orders-db-pool`, `profiler-dump` (a `dump_file` inject step writes an incompressible file into shop-blue's log folder) and `deploy-and-slow-payments`. Reset and expiry clear them like the six.
- Each break writes a ground-truth record to `/truth/<run_id>.json`, from the scenario templates in `sandbox/chaos/templates.yaml`.
- `POST /reset?keep_ops=1`: every reset step except the ops API reset, so the ops API and the agent keep their memory (job log and budgets, incidents, the repeat-page backstop). The unattended shift (`harness/shift.py`, `make shift`) uses it between faults; any other `keep_ops` value is refused with 400.

## verdict-card (`harness/card_service.py`, port 8091, published on 127.0.0.1)

The grader's own check of every break, for the dashboard's "Independent check" panel. On `front`, `appnet` and `dockchaos`; never on `opsnet`, so the agent cannot reach it, and it holds no key. Starts on a plain `docker compose up`.
- Routes, all GET: `/health`, `/card` (the newest cards and whether the next press will be checked), `/verdict/<run_id>` (the full verdict record).
- It watches chaos's `/status`, reads the break's record from `GET /truth/<run_id>`, and grades with the same code and truth file as `make eval` (`harness/run.py`, `harness/verdict.py`). The pass or fail word is exactly `make eval`'s success or failure; cost never moves it. The cost and spend-cap parts are Clockbot's own report, labelled so.
- It writes its records to `eval-results/cards/` and never to the folder the scoreboard reads. For a run `make eval` or `make shift` also graded, it shows that record (`make shift` writes to `eval-results/shift-<id>/`; the card looks in the newest 50 of those folders).
- Settings (today's values are the defaults): `STACK_PROJECT` (the compose project whose containers it reads, `clockbot`; the `grader` service takes the same setting, so `make eval` and the card read one project), `CARD_PORT` (host port, `8091`), `CARD_CORS_ORIGINS` (dashboard origins whose page may read it, `http://localhost:8080,http://127.0.0.1:8080`). The agent's `CLOCKBOT_MODE`, `CLOCKBOT_INCIDENT_USD` and `CLOCKBOT_DAY_USD` are passed unchanged.

## ops API (`clockbot/opsapi/`, port 7000) and agent (`clockbot/agent/`, port 7100)

Contracts in `AGENT.md` and `SAFETY.md`.

`POST /v1/page` takes an optional `source` field, `"incident"` (the default) or `"intake"`. The agent's pages for real incidents send no source, so they count as `"incident"`; intake's pages, sent for outside files, always send `"intake"`, and intake refuses to page through a client that cannot set it. Any other value is refused with 422 before anything is logged or sent. Each source has its own budget, counted from the ops job log over the last hour: 30 pages for real incidents (`page`) and 10 for intake (`intake_page`, in `clockbot/opsapi/config.py`). A page over its budget is refused with 409 and reason `budget`, and intake pages never use up the real incidents' budget. An intake page's job log entry carries `"source": "intake"`; a real incident's entry is logged as before.

## intake (`clockbot/intake/`, inside the agent) and the Trap Pack runner (`trappack`, profile `eval`)

- The agent watches `/data/intake` (env `INTAKE_DIR`; unset means no watcher). Each regular file is read once per top-level drop folder, by sha256; links and special files are never opened, and files named `.part`, `.tmp`, a dot or `~$` name, or still changing, wait. A file over 1 MB is refused from its size alone. The watcher remembers each file by (path, size, mtime), so files already read never count toward its limit of 500 new files per scan.
- Parsing and triage run in a separate reader process (spawned once, `clockbot/intake/reader.py`) with a 10 s limit per file and, on Linux, a 1 GiB address-space cap. A file that runs over is not read: the process is killed and replaced, and the item closes as "too slow to read safely". Masking codes and capping what an item report lists run there too; the folder walk runs in a thread. The agent's event loop never waits on a file. If the reader process cannot start, intake is turned off with a logged reason and the agent still serves alerts. Each file becomes an intake item `runs/item-<UTC time>-<hex>/` with its own hash-chained `audit.jsonl` and a `report.md` + `report.json` built only from it.
- On every poll (1 s) the watcher rewrites `runs/intake-watcher.json`, `{"mode", "at", "poll_s"}` with `at` in unix seconds, through a temporary file and a rename.
- `trappack` runs `python -m clockbot.intake.trappack /data/trap`. It holds no key and no token and is never on a network with the agent: on `appnet` it only sends `GET /v1/pages` to the ops API. It knows the agent is up from the heartbeat: a missing, unreadable or stale heartbeat (older than 3 polls) stops it before anything is copied, with "the agent is not answering: start the stack first (make up)". It copies one file at a time into `/data/intake/trap-<stamp>-<hex>/` (written as `.part`, then renamed), waits up to 60 s for the item report with that file's sha256 in `runs/intake-index.jsonl` (a file over 1 MB is refused from its size alone and never hashed, so its report is matched by that size key instead), and writes `/data/trap-pack/RUN-<UTC time>.md`. It never writes `RESULTS.md` or over any existing file.
