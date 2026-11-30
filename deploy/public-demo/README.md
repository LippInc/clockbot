# Clockbot Public Sandbox Demo

A read-mostly public deployment of the Clockbot sandbox stack (`shop-blue`, `shop-green`, `platform`, `payments`, `toxiproxy`, `traffic`, Prometheus, Alertmanager, `chaos`, `opsapi`, `agent`, `dashboard`), fronted by Caddy (automatic HTTPS) and a break gate + watchdog. Visitors open `https://<DEMO_HOST>/`, watch live telemetry, press **Break it** to inject a scenario, and watch Clockbot investigate, fix, verify, and write its audit trace in real time.

## Install and start (one command)

On a fresh Ubuntu 26.04 host as `root`:

```bash
sudo bash deploy/public-demo/install.sh <DEMO_HOST> <path-to-key-file>
```

`<path-to-key-file>` is a file holding your Anthropic API key: the bare key, or one `ANTHROPIC_API_KEY=...` line copied from a `.env` (an `export` in front and quotes around the key are fine). A file that is not one key (an empty value, another variable, two words, a quote or `=` left in the key) is refused before the stack starts; the key itself is checked by the API on the first incident, and the page says when it is refused.

For a bare server IP `a.b.c.d`, pass `a-b-c-d.sslip.io` as `<DEMO_HOST>` so Caddy can obtain a Let's Encrypt TLS certificate automatically. Use an IPv4-only hostname (`sslip.io` names are IPv4-only), because the Docker userland proxy makes IPv6 visitors share one rate limit. The script is idempotent: re-running keeps existing stack keys in `/opt/clockbot-demo/.env`, updates `ANTHROPIC_API_KEY` and `DEMO_HOST` (file mode `0600`, key never echoed or placed in command arguments), enforces UFW (`22`, `80`, `443` only), and brings the stack up with `compose.public.yml`.

## What is off in public mode and why

- **Dashboard write controls (`PUBLIC_DEMO=1` + Caddy `403` on `POST /api/*`)**: `POST /api/kill`, `POST /api/approvals/{id}/decide`, and `POST /api/unlock` return `403`, and the kill button, approval token inputs, approve/deny buttons, and unlock controls are hidden on the page. Visitors cannot lock down the demo or interfere with runs.
- **Direct chaos routes (`gate`)**: Only `GET /scenarios`, `GET /status`, and `POST /break/{name}` (for the 6 scenarios on the page, with an empty body) are exposed at `/chaos/*`. `/reset`, `/truth/*`, `/runs`, fault variants, safety variants, and request body fields (`seed`, `force`) are blocked (`404` or stripped) so visitors cannot reset mid-incident, read grader ground truth, or bypass concurrency limits.
- **Break gate limits**:
  - **One break at a time (`409`)**: Refuses breaks while an incident is open (`phase != "closed"`) or a break is in flight, and waits `60 s` after an incident closes. Resets the sandbox between breaks using chaos `POST /reset` (the `make reset` flow).
  - **Per-IP rate limit (`429`)**: `6` breaks per IP per hour (IP read only from Caddy's `X-Real-IP` header; only salted hashes are persisted under the gate volume, raw IPs are never written to disk).
  - **Daily cap (`429`)**: `150` breaks per UTC day across the whole site (resets at `00:00 UTC`).
- **Watchdog**: Checks every 10 minutes; if no incident has been open for 20 minutes and the stack reads unhealthy, runs `POST /reset`; also runs `POST /reset` once daily at `04:00 UTC` when idle.
- **Port exposure**: Only Caddy publishes `80` and `443` beyond `127.0.0.1` (`dashboard` `8080` and `chaos` `8090` stay bound to `127.0.0.1`).

## Worst-case model cost

- Daily gate cap: `150` breaks / UTC day.
- Measured median model cost per incident on Haiku 5.5 in the root README: `$0.003` for S1, S3, S4, S5, S6 and `$0.004` for S2 ([`README.md:13-18`](../../README.md#L13-L18); all six scenarios together cost about `$0.02` at [`README.md:24`](../../README.md#L24)).
- **Daily cost at the measured median**: `150 × $0.004 = $0.60 / day` (or `$0.45 / day` at `$0.003`; over an 11-day judging window, `$4.95–$6.60`).
- **Ceiling (code hard stop)**: `CLOCKBOT_DAY_USD` defaults to `$2.00 / UTC day` and `CLOCKBOT_INCIDENT_USD` defaults to `$0.25 / incident` (`clockbot/agent/model.py:99`, [README.md, "Keys and what a run costs"](../../README.md#keys-and-what-a-run-costs)).

## How to stop it

```bash
cd /opt/clockbot-demo
docker compose -f docker-compose.yml -f deploy/public-demo/compose.public.yml down
```
