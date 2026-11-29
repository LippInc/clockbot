"""Tests for lane detect-front: automatic front-door discovery, same-app check, web-front config parsing,
Docker loopback handling, and host disk-line auto-ON (with H1, M1, L3/L4 critic fixes).
"""
from __future__ import annotations

import os
import shutil
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from clockbot.profile import load
from clockbot.setup import init_docker as I
from clockbot.setup import init_host as H
from tests.setup import test_init_disks as DK
from tests.setup import test_init_docker as TD
from tests.setup import test_init_host_discover as HD
from tests.setup import test_init_host_fix1 as HF

REPO = Path(__file__).resolve().parents[2]


# ---- HTTP fixture server ----------------------------------------------------------------------------------
class PageServer:
    def __init__(self, route):
        self.seen: list[str] = []
        srv_ref = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                srv_ref.seen.append(self.path)
                res = route(self.path)
                status, headers, body = res
                raw = body.encode("utf-8") if isinstance(body, str) else body
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                if "Content-Length" not in headers:
                    self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if raw:
                    self.wfile.write(raw)

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def url(self, path: str = "/", host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}{path}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def page_server():
    servers: list[PageServer] = []

    def make(route):
        s = PageServer(route)
        servers.append(s)
        return s

    yield make
    for s in servers:
        s.close()


# ---- 1. Constants & WEB_FRONT_WORDS location (L3/L4) -----------------------------------------------------
def test_web_front_words_lives_in_init_docker_and_init_host_reuses_it():
    assert "nginx" in I.WEB_FRONT_WORDS and "caddy" in I.WEB_FRONT_WORDS
    assert H.WEB_FRONT_WORDS is I.WEB_FRONT_WORDS
    assert I.SAME_APP_JACCARD_MIN == 0.5
    assert "Welcome to nginx" in I.DEFAULT_PAGE_MARKERS
    assert "IIS Windows Server" in I.DEFAULT_PAGE_MARKERS


# ---- 2. Same-app HTTP tests (known-bad first) ------------------------------------------------------------
APP_HTML = (
    "<!doctype html><html><head><title>Notes Workspace</title></head>"
    "<body><h1>Notes Workspace</h1><p>Create edit search and share team notes quickly.</p></body></html>"
)
NGINX_WELCOME_HTML = (
    "<!doctype html><html><head><title>Welcome to nginx!</title></head>"
    "<body><h1>Welcome to nginx!</h1><p>If you see this page, the nginx web server is successfully installed.</p></body></html>"
)
OTHER_APP_HTML = (
    "<!doctype html><html><head><title>Billing Portal</title></head>"
    "<body><h1>Billing Portal</h1><p>Invoices payments subscriptions taxes ledger.</p></body></html>"
)
SAME_TITLE_DIFF_BODY_HTML = (
    "<!doctype html><html><head><title>Notes Workspace</title></head>"
    "<body><p>Completely different wrapper chrome footer banner create edit share notes workspace.</p></body></html>"
)


def test_known_bad_nginx_welcome_page_passes_old_2xx_rule_but_is_rejected_by_same_app_test(page_server):
    app_srv = page_server(lambda _p: (200, {"Content-Type": "text/html"}, APP_HTML))
    cand_srv = page_server(lambda _p: (200, {"Content-Type": "text/html"}, NGINX_WELCOME_HTML))

    # Old rule ("any 2xx") accepted the NGINX welcome page!
    old_ok, _ = I._ask_front(cand_srv.url(), I.time.monotonic() + 3.0)
    assert old_ok is True

    # New body-reading asker + same-app test must REJECT it
    cand_res = I.ask_page(cand_srv.url(), 3.0)
    app_res = I.ask_page(app_srv.url(), 3.0)
    ok, why = I.same_app_pages(cand_res, app_res, "notes-web", app_srv.url())
    assert ok is False
    assert "default web-server page" in why


@pytest.mark.parametrize("marker", [
    "Welcome to nginx",
    "Apache2 Ubuntu Default Page",
    "Apache2 Debian Default Page",
    "It works!",
    "Test Page for the Apache",
    "Caddy works",
    "Congratulations! Your new site is live",
    "IIS Windows Server",
])
def test_all_default_page_markers_are_rejected_case_insensitively(page_server, marker):
    app_srv = page_server(lambda _p: (200, {}, APP_HTML))
    cand_srv = page_server(lambda _p: (200, {}, f"<html><body><h1>{marker.lower()}</h1></body></html>"))
    ok, why = I.same_app_pages(I.ask_page(cand_srv.url(), 3.0), I.ask_page(app_srv.url(), 3.0), "notes-web", app_srv.url())
    assert ok is False and "default web-server page" in why


def test_same_app_page_and_same_title_page_are_accepted(page_server):
    app_srv = page_server(lambda _p: (200, {}, APP_HTML))
    same_srv = page_server(lambda _p: (200, {}, APP_HTML))
    title_srv = page_server(lambda _p: (200, {}, SAME_TITLE_DIFF_BODY_HTML))

    app_res = I.ask_page(app_srv.url(), 3.0)
    ok_same, _ = I.same_app_pages(I.ask_page(same_srv.url(), 3.0), app_res, "notes-web", app_srv.url())
    ok_title, _ = I.same_app_pages(I.ask_page(title_srv.url(), 3.0), app_res, "notes-web", app_srv.url())
    assert ok_same is True
    assert ok_title is True


def test_different_app_page_and_empty_pages_are_rejected(page_server):
    app_srv = page_server(lambda _p: (200, {}, APP_HTML))
    other_srv = page_server(lambda _p: (200, {}, OTHER_APP_HTML))
    empty1 = page_server(lambda _p: (200, {}, ""))
    empty2 = page_server(lambda _p: (200, {}, ""))

    ok_diff, why_diff = I.same_app_pages(I.ask_page(other_srv.url(), 3.0), I.ask_page(app_srv.url(), 3.0), "notes-web", app_srv.url())
    assert ok_diff is False and "different app" in why_diff

    ok_empty, _ = I.same_app_pages(I.ask_page(empty1.url(), 3.0), I.ask_page(empty2.url(), 3.0), "notes-web", empty2.url())
    assert ok_empty is False


def test_redirect_301_to_dead_https_url_is_rejected_with_cause(page_server):
    app_srv = page_server(lambda _p: (200, {}, APP_HTML))
    with socket.socket() as dead:
        dead.bind(("127.0.0.1", 0))
        dead_port = dead.getsockname()[1]
    redir_srv = page_server(lambda _p: (301, {"Location": f"https://127.0.0.1:{dead_port}/"}, ""))

    cand_res = I.ask_page(redir_srv.url(), 3.0)
    ok, why = I.same_app_pages(cand_res, I.ask_page(app_srv.url(), 3.0), "notes-web", app_srv.url())
    assert ok is False
    assert "no 2xx" in why and ("redirect" in why or "refused" in why or "TLS" in why or "port" in why)


def test_m1_app_own_page_not_2xx_or_redirect_away_rejects_candidate_with_cause(page_server):
    cand_srv = page_server(lambda _p: (200, {}, APP_HTML))
    down_app = page_server(lambda _p: (503, {}, "unavailable"))
    redir_away = page_server(lambda _p: (302, {"Location": "https://other.example/login"}, ""))

    ok1, why1 = I.same_app_pages(I.ask_page(cand_srv.url(), 3.0), I.ask_page(down_app.url(), 3.0), "notes-web", down_app.url())
    assert ok1 is False and "503" in why1 and "notes-web" in why1

    ok2, why2 = I.same_app_pages(I.ask_page(cand_srv.url(), 3.0), I.ask_page(redir_away.url(), 3.0), "notes-web", redir_away.url())
    assert ok2 is False and "another host name" in why2


# ---- 3. Host web-front config parsing ---------------------------------------------------------------------
def test_nginx_config_parsing_matches_app_port_and_ignores_other_port():
    app_ports = {3000: "notes-web"}
    good = """
    server {
        listen 80;
        server_name notes.example.com;
        location / {
            proxy_pass http://127.0.0.1:3000;
        }
    }
    """
    other = """
    server {
        listen 80;
        server_name admin.example.com;
        location / {
            proxy_pass http://127.0.0.1:9999;
        }
    }
    """
    no_name = """
    server {
        listen 8080;
        server_name _;
        location / {
            proxy_pass http://127.0.0.1:3000/;
        }
    }
    """
    tls_site = """
    server {
        listen 443 ssl;
        server_name notes.example.com;
        location / {
            proxy_pass http://127.0.0.1:3000;
        }
    }
    """
    assert H.parse_nginx_config(good, app_ports) == [("http://notes.example.com/", 3000)]
    assert H.parse_nginx_config(other, app_ports) == []
    assert H.parse_nginx_config(no_name, app_ports) == [("http://127.0.0.1:8080/", 3000)]
    assert H.parse_nginx_config(tls_site, app_ports) == [("https://notes.example.com/", 3000)]

    upstream_cfg = """
    upstream notes_backend {
        server 127.0.0.1:3000;
    }
    server {
        listen 80;
        server_name notes.example.com;
        location / {
            proxy_pass http://notes_backend;
        }
    }
    """
    assert H.parse_nginx_config(upstream_cfg, app_ports) == [("http://notes.example.com/", 3000)]


def test_jaccard_boundary_and_docker_service_fallback_candidate(tmp_path, page_server):
    # Exactly 0.5 Jaccard (20 shared of a 40-word union) is accepted; 0.2 (8 of a 40-word union) is rejected.
    # The word rule needs SAME_APP_MIN_WORDS (20) words in the two pages together, so tiny pages cannot use it.
    shared = [f"w{i}" for i in range(20)]
    app_html = "<p>" + " ".join(shared + [f"a{i}" for i in range(10)]) + "</p>"
    half_html = "<p>" + " ".join(shared + [f"c{i}" for i in range(10)]) + "</p>"
    app_low_html = "<p>" + " ".join(shared[:8] + [f"b{i}" for i in range(12)]) + "</p>"
    low_html = "<p>" + " ".join(shared[:8] + [f"d{i}" for i in range(20)]) + "</p>"
    app_srv = page_server(lambda _p: (200, {}, app_html))
    half_srv = page_server(lambda _p: (200, {}, half_html))
    low_srv = page_server(lambda _p: (200, {}, low_html))
    app_low_srv = page_server(lambda _p: (200, {}, app_low_html))

    app_res = I.ask_page(app_srv.url(), 3.0)
    assert I.same_app_pages(I.ask_page(half_srv.url(), 3.0), app_res, "web", app_srv.url())[0] is True
    app_low_res = I.ask_page(app_low_srv.url(), 3.0)
    assert I.same_app_pages(I.ask_page(low_srv.url(), 3.0), app_low_res, "web", app_low_srv.url())[0] is False

    # Docker with no web-front container falls back to the health service's published port (still commented on Docker)
    cs = [TD.mk("demo-web-1", "web", image="acme/notes:1", exposed=[8000], published={8000: app_srv.port})]
    out = tmp_path / "fallback.yaml"
    code = I.main(
        ["--out", str(out)],
        run=TD.Docker(cs),
        fetch=I.default_fetch,
        read_file=lambda _p: None,
        say=lambda _m: None,
    )
    assert code == 0
    text = out.read_text(encoding="utf-8")
    assert "front_door" not in load(out).readings
    assert "Clockbot runs in its own container and cannot reach that address" in text


def test_broken_nginx_caddy_apache_configs_raise_parse_error_and_host_skips_with_one_note(tmp_path):
    app_ports = {3000: "notes-web"}
    with pytest.raises(H.ConfigParseError):
        H.parse_nginx_config("server {\n  listen 80;\n  proxy_pass http://127.0.0.1:3000;\n", app_ports)
    with pytest.raises(H.ConfigParseError):
        H.parse_caddy_config("notes.example.com {\n  reverse_proxy 127.0.0.1:3000\n", app_ports)
    with pytest.raises(H.ConfigParseError):
        H.parse_apache_config("<VirtualHost *:80>\n  ServerName notes.example.com\n", app_ports)


def test_caddy_and_apache_config_parsing():
    app_ports = {3000: "notes-web"}
    caddy = """
    notes.example.com {
        reverse_proxy localhost:3000
    }
    """
    apache = """
    <VirtualHost *:443>
        ServerName shop.example.com
        ProxyPass / http://127.0.0.1:3000/
    </VirtualHost>
    """
    assert H.parse_caddy_config(caddy, app_ports) == [("https://notes.example.com/", 3000)]
    assert H.parse_apache_config(apache, app_ports) == [("https://shop.example.com/", 3000)]


def test_host_init_reads_config_accepts_same_app_and_skips_broken_file_with_note(tmp_path, page_server):
    app_srv = page_server(lambda _p: (200, {}, APP_HTML))
    front_srv = page_server(lambda _p: (200, {}, APP_HTML))
    app_port = app_srv.port
    front_port = front_srv.port

    host = HD.FakeHost(
        units=[],
        extra=[
            HF.unit("notes-web.service", app_port, 9101, logs=""),
            HF.unit("nginx.service", front_port, 9102, fragment="/usr/lib/systemd/system/nginx.service",
                    owner="/lib/systemd/system/nginx.service", exe="/usr/sbin/nginx"),
        ],
    )
    files = {
        "/etc/nginx/sites-enabled/00-broken.conf": "server {\n  listen 80;\n",
        "/etc/nginx/sites-enabled/10-notes.conf": (
            f"server {{\n  listen {front_port};\n  server_name _;\n"
            f"  location / {{ proxy_pass http://127.0.0.1:{app_port}; }}\n}}\n"
        ),
    }

    def read_file(path):
        if path in files:
            return files[path]
        return host.read_file(path)

    def list_dir(d):
        if d == "/etc/nginx/sites-enabled":
            return ["00-broken.conf", "10-notes.conf"]
        return []

    out = tmp_path / "clockbot.yaml"
    said: list[str] = []
    keep = H._euid
    H._euid = lambda: 0
    try:
        code = I.main(
            ["--install", "host", "--out", str(out)],
            run=HD.Both(host, ()),
            fetch=I.default_fetch,
            read_file=read_file,
            say=said.append,
            list_dir=list_dir,
        )
    finally:
        H._euid = keep

    assert code == 0, said
    text = out.read_text(encoding="utf-8")
    p = load(out)
    assert "front_door" in p.readings
    assert p.readings["front_door"].probe == f"http://127.0.0.1:{front_port}/"
    assert any(c.reading == "front_door" for c in p.impact)
    assert (
        f"# found http://127.0.0.1:{front_port}/ in /etc/nginx/sites-enabled/10-notes.conf; "
        f"it answered 200 and shows the same app as notes-web's own page"
    ) in text
    assert any("could not parse /etc/nginx/sites-enabled/00-broken.conf" in ln for ln in said)
    assert any(ln.startswith("Front door:") and f"http://127.0.0.1:{front_port}/" in ln for ln in said)


def test_host_init_rejects_default_nginx_page_keeps_commented_with_note(tmp_path, page_server):
    app_srv = page_server(lambda _p: (200, {}, APP_HTML))
    bad_front = page_server(lambda _p: (200, {}, NGINX_WELCOME_HTML))

    host = HD.FakeHost(
        units=[],
        extra=[
            HF.unit("notes-web.service", app_srv.port, 9101, logs=""),
            HF.unit("nginx.service", bad_front.port, 9102, fragment="/usr/lib/systemd/system/nginx.service",
                    owner="/lib/systemd/system/nginx.service", exe="/usr/sbin/nginx"),
        ],
    )
    conf = (
        f"server {{\n  listen {bad_front.port};\n  server_name _;\n"
        f"  location / {{ proxy_pass http://127.0.0.1:{app_srv.port}; }}\n}}\n"
    )
    out = tmp_path / "clockbot.yaml"
    said: list[str] = []
    keep = H._euid
    H._euid = lambda: 0
    try:
        code = I.main(
            ["--install", "host", "--out", str(out)],
            run=HD.Both(host, ()),
            fetch=I.default_fetch,
            read_file=lambda p: conf if p == "/etc/nginx/sites-enabled/site.conf" else host.read_file(p),
            say=said.append,
            list_dir=lambda d: ["site.conf"] if d == "/etc/nginx/sites-enabled" else [],
        )
    finally:
        H._euid = keep

    assert code == 0, said
    text = out.read_text(encoding="utf-8")
    p = load(out)
    assert "front_door" not in p.readings
    assert "#readings:" in text
    assert f"http://127.0.0.1:{bad_front.port}/" in text and "default web-server page" in text


def test_host_config_candidates_are_capped_at_three(tmp_path):
    app_ports = {3000: "notes-web"}
    conf = "\n".join(
        f"server {{ listen 80; server_name s{i}.example.com; location / {{ proxy_pass http://127.0.0.1:3000; }} }}"
        for i in range(6)
    )
    cands = H.find_front_candidates(
        app_ports,
        read_file=lambda p: conf if p == "/etc/nginx/sites-enabled/all.conf" else None,
        list_dir=lambda d: ["all.conf"] if d == "/etc/nginx/sites-enabled" else [],
    )
    assert len(cands) == 3


def test_find_front_candidates_scans_confd_caddyfile_apache_and_ignores_unreadable():
    app_ports = {3000: "notes-web"}
    files = {
        "/etc/nginx/sites-enabled/secret.conf": None,    # unreadable by setup user -> skipped silently
        "/etc/nginx/conf.d/ignored.bak": "server { listen 80; server_name bad.example.com; location / { proxy_pass http://127.0.0.1:3000; } }",
        "/etc/nginx/conf.d/notes.conf": "server { listen 80; server_name ng.example.com; location / { proxy_pass http://127.0.0.1:3000; } }",
        "/etc/caddy/Caddyfile": "caddy.example.com {\n  reverse_proxy 127.0.0.1:3000\n}\n",
        "/etc/apache2/sites-enabled/000-shop.conf": "<VirtualHost *:80>\n  ServerName ap.example.com\n  ProxyPass / http://127.0.0.1:3000/\n</VirtualHost>\n",
    }

    def list_dir(d):
        if d == "/etc/nginx/sites-enabled":
            return ["secret.conf"]
        if d == "/etc/nginx/conf.d":
            return ["ignored.bak", "notes.conf"]
        if d == "/etc/apache2/sites-enabled":
            return ["000-shop.conf"]
        return []

    cands = H.find_front_candidates(app_ports, read_file=lambda p: files.get(p), list_dir=list_dir)
    assert cands == [
        ("http://ng.example.com/", "/etc/nginx/conf.d/notes.conf", 3000),
        ("https://caddy.example.com/", "/etc/caddy/Caddyfile", 3000),
        ("http://ap.example.com/", "/etc/apache2/sites-enabled/000-shop.conf", 3000),
    ]


# ---- 4. Docker front-door candidate (L3/L4) --------------------------------------------------------------
def test_docker_loopback_accepted_candidate_is_written_commented_with_note(tmp_path, page_server):
    app_srv = page_server(lambda p: (200, {}, APP_HTML))
    front_srv = page_server(lambda p: (200, {}, APP_HTML))

    cs = [
        TD.mk("demo-nginx-1", "proxy", image="nginx:1.27", exposed=[80], published={80: front_srv.port}),
        TD.mk("demo-web-1", "web", image="acme/notes:1", exposed=[8000], published={8000: app_srv.port}),
    ]
    out = tmp_path / "clockbot.yaml"
    said: list[str] = []
    code = I.main(
        ["--out", str(out)],
        run=TD.Docker(cs),
        fetch=I.default_fetch,
        read_file=lambda _p: None,
        say=said.append,
    )
    assert code == 0, said
    text = out.read_text(encoding="utf-8")
    p = load(out)
    assert "front_door" not in p.readings
    assert "#readings:" in text
    assert "Clockbot runs in its own container and cannot reach that address" in text
    assert "--front-door <public url>" in text
    assert f"http://127.0.0.1:{front_srv.port}/" in text


# ---- 5. --front-door unchanged when passes; summary line when fails ---------------------------------------
def test_front_door_flag_output_unchanged_when_same_app_passes_and_adds_summary_when_fails(tmp_path, page_server):
    app_srv = page_server(lambda _p: (200, {}, APP_HTML))
    good_srv = page_server(lambda _p: (200, {}, APP_HTML))
    bad_srv = page_server(lambda _p: (200, {}, NGINX_WELCOME_HTML))

    cs = [TD.mk("demo-web-1", "web", image="acme/notes:1", exposed=[8000], published={8000: app_srv.port})]

    out_good = tmp_path / "good.yaml"
    said_good: list[str] = []
    code_g = I.main(
        ["--out", str(out_good), "--front-door", good_srv.url()],
        run=TD.Docker(cs),
        fetch=I.default_fetch,
        read_file=lambda _p: None,
        say=said_good.append,
    )
    assert code_g == 0
    text_good = out_good.read_text(encoding="utf-8")
    assert f'front_door: {{probe: "{good_srv.url()}", follow: true, samples: 2, fail_min: 2' in text_good
    assert "# the front door, from --front-door. init asked it once from this machine: answered 200" in text_good
    assert not any("failed the same-app test" in ln for ln in said_good)

    out_bad = tmp_path / "bad.yaml"
    said_bad: list[str] = []
    code_b = I.main(
        ["--out", str(out_bad), "--front-door", bad_srv.url()],
        run=TD.Docker(cs),
        fetch=I.default_fetch,
        read_file=lambda _p: None,
        say=said_bad.append,
    )
    assert code_b == 0
    p_bad = load(out_bad)
    assert p_bad.readings["front_door"].probe == bad_srv.url()   # owner's URL still wins
    assert any("default web-server page" in ln for ln in said_bad)


# ---- 6. Host disk lines ON when < 0.8 and readable, else commented; H1 respected -------------------------
def test_host_disk_below_0_8_is_on_and_0_85_is_commented_with_reading(tmp_path, request):
    # MED-2 seam: the reachability check is patched ON so this test pins the ratio rule alone.
    keep_ok = I.disk_path_ok
    request.addfinalizer(lambda: setattr(I, "disk_path_ok", keep_ok))
    I.disk_path_ok = lambda _p: True
    host = HD.FakeHost(
        units=[],
        extra=[
            HF.unit("notes-web.service", 3000, 9101, logs="notes-web"),
            HF.unit("shop-api.service", 3001, 9102, logs="shop-api"),
        ],
    )

    def fake_disk(path):
        if path == "/var/log/notes-web":
            return (1000, 500, 500)      # 0.50 used -> ON
        if path == "/var/log/shop-api":
            return (1000, 850, 150)      # 0.85 used -> commented with reading
        return None

    out = tmp_path / "clockbot.yaml"
    said: list[str] = []
    keep = H._euid
    H._euid = lambda: 0
    try:
        code = I.main(
            ["--install", "host", "--out", str(out)],
            run=HD.Both(host, ()),
            fetch=TD.Fetch({"http://127.0.0.1:3000/health": 200, "http://127.0.0.1:3001/health": 200}),
            read_file=host.read_file,
            say=said.append,
            disk_usage=fake_disk,
        )
    finally:
        H._euid = keep

    assert code == 0, said
    text = out.read_text(encoding="utf-8")
    p = load(out)
    readings = [c.reading for c in p.impact]
    assert "disk./var/log/notes-web.used_ratio" in readings
    assert "disk./var/log/shop-api.used_ratio" not in readings
    assert "already 0.85 used at setup: switch it on once there is room" in text
    assert any("disk./var/log/notes-web.used_ratio" in ln and "0.50" in ln for ln in said)

    # Uncommenting the 0.85 commented line loads with the loader
    lines = text.splitlines()
    idx = next(i for i, ln in enumerate(lines) if "disk./var/log/shop-api.used_ratio" in ln)
    assert lines[idx].startswith("#  - ")
    lines[idx] = lines[idx][1:]
    edited = tmp_path / "uncommented_disk.yaml"
    edited.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert "disk./var/log/shop-api.used_ratio" in [c.reading for c in load(edited).impact]

    # Compose --install host also switches safe disk lines ON
    c_host = tmp_path / "compose_host.yaml"
    code_ch = I.main(
        ["--install", "host", "--out", str(c_host)],
        run=TD.Docker(DK.app([DK.bind("/srv/demo/logs", "/app/logs")])),
        fetch=TD.Fetch({"http://127.0.0.1:8080/": 200}),
        read_file=lambda _p: None,
        say=lambda _m: None,
        disk_usage=lambda p: (1000, 500, 500) if p == "/srv/demo/logs" else None,
    )
    assert code_ch == 0
    assert "disk./srv/demo/logs.used_ratio" in [c.reading for c in load(c_host).impact]

    I.disk_path_ok = keep_ok                # the Docker-install check below runs unpatched
    # Known-bad check: Docker install NEVER turns disk lines ON even when disk_usage < 0.8
    d_out = tmp_path / "docker.yaml"
    code_d = I.main(
        ["--out", str(d_out)],
        run=TD.Docker(DK.app([DK.bind("/srv/demo/logs", "/app/logs")])),
        fetch=TD.Fetch({"http://127.0.0.1:8080/": 200}),
        read_file=lambda _p: None,
        say=lambda _m: None,
        disk_usage=lambda _p: (1000, 200, 800),
    )
    assert code_d == 0
    p_d = load(d_out)
    assert not any(c.reading.startswith("disk.") for c in p_d.impact)


def test_h1_known_bad_no_health_and_no_front_door_never_creates_disk_only_impact_list(tmp_path):
    # Even when disk usage is 0.20 (well below 0.8), with NO health URL and NO front door,
    # H1 forbids creating a real `impact:` list whose only entry is a disk line!
    # The reachability seam is patched ON so only H1 can keep the list empty.
    keep_ok = I.disk_path_ok
    I.disk_path_ok = lambda _p: True
    host = HD.FakeHost(
        units=[],
        extra=[HF.unit("mariadb.service", None, 9201, fragment="/usr/lib/systemd/system/mariadb.service",
                       owner="/lib/systemd/system/mariadb.service", exe="/usr/sbin/mariadbd",
                       listen=["127.0.0.1:3306"], logs="mariadb")],
    )
    out = tmp_path / "clockbot.yaml"
    keep = H._euid
    H._euid = lambda: 0
    try:
        code = I.main(
            ["--install", "host", "--out", str(out)],
            run=HD.Both(host, ()),
            fetch=TD.Fetch({}),
            read_file=host.read_file,
            say=lambda _m: None,
            disk_usage=lambda _p: (1000, 200, 800),
        )
    finally:
        H._euid = keep
        I.disk_path_ok = keep_ok

    assert code == 0
    text = out.read_text(encoding="utf-8")
    p = load(out)
    assert list(p.impact) == []
    assert "#impact:" in text
    assert not any(ln.startswith("impact:") for ln in text.splitlines())


def test_accepted_front_door_with_no_health_url_allows_safe_disk_line_under_impact(tmp_path, page_server):
    app_srv = page_server(lambda _p: (200, {}, APP_HTML))
    front_srv = page_server(lambda _p: (200, {}, APP_HTML))
    # Service listens on app_srv.port, has no /health* endpoint in fetch (only root / works for same-app, or suppose
    # health probe timed out/skipped -> no health_url), while front door is accepted from nginx config:
    host = HD.FakeHost(
        units=[],
        extra=[
            HF.unit("notes-web.service", app_srv.port, 9101, logs="notes-web"),
            HF.unit("nginx.service", front_srv.port, 9102, fragment="/usr/lib/systemd/system/nginx.service",
                    owner="/lib/systemd/system/nginx.service", exe="/usr/sbin/nginx"),
        ],
    )
    conf = (
        f"server {{\n  listen {front_srv.port};\n  server_name _;\n"
        f"  location / {{ proxy_pass http://127.0.0.1:{app_srv.port}; }}\n}}\n"
    )
    out = tmp_path / "clockbot.yaml"
    keep = H._euid
    H._euid = lambda: 0
    keep_ok = I.disk_path_ok
    I.disk_path_ok = lambda _p: True
    try:
        code = I.main(
            ["--install", "host", "--out", str(out)],
            run=HD.Both(host, ()),
            fetch=TD.Fetch({}),
            read_file=lambda p: conf if p == "/etc/nginx/sites-enabled/s.conf" else host.read_file(p),
            say=lambda _m: None,
            list_dir=lambda d: ["s.conf"] if d == "/etc/nginx/sites-enabled" else [],
            page_ask=I.ask_page,
            disk_usage=lambda p: (1000, 400, 600) if p == "/var/log/notes-web" else None,
        )
    finally:
        H._euid = keep
        I.disk_path_ok = keep_ok

    assert code == 0
    p = load(out)
    assert [c.reading for c in p.impact] == ["front_door", "disk./var/log/notes-web.used_ratio"]


def test_real_unreadable_directory_stays_commented(tmp_path):
    # Real filesystem check: a non-existent folder cannot be read -> stays commented
    assert I.default_disk_usage(str(tmp_path / "missing-dir")) is None
    if os.name != "nt":
        d = tmp_path / "locked"
        d.mkdir()
        d.chmod(0o000)
        try:
            if os.geteuid() != 0:
                assert I.default_disk_usage(str(d)) is None
        finally:
            d.chmod(0o755)


# ---- 7. Existing sandbox file loads unchanged --------------------------------------------------------------
def test_sandbox_file_still_loads():
    prof = load(REPO / "sandbox" / "clockbot.yaml")
    assert prof.services
