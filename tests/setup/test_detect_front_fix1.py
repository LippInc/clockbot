"""Fix run 1 known-bads for lane detect-front, one per review finding (RED on 1f92266 first):
HIGH-1 a hostile config never crashes init; MED-1 the host --front-door summary; MED-2 a disk line ON only when
the ops API's user can reach the folder; MED-3 listen port kept, generic titles rejected; LOW-1 control chars in
config paths; LOW-2 the disk summary line under a front-door-only impact list; LOW-3/6 the docker probe notes;
LOW-5 "It works!" and the app's redirect; LOW-8 the app page is asked only when the candidate passes.
"""
from __future__ import annotations

import os
import re

import pytest

from clockbot.profile import load
from clockbot.setup import init_docker as I
from clockbot.setup import init_host as H
from tests.setup import test_init_disks as DK
from tests.setup import test_init_docker as TD
from tests.setup import test_init_host_discover as HD
from tests.setup import test_init_host_fix1 as HF
from tests.setup import test_init_front_door as F
from tests.setup.test_detect_front import APP_HTML, NGINX_WELCOME_HTML, page_server


def euid0():
    return lambda: 0


def host_run(tmp_path, args, host, *, fetch=None, read_file=None, say=None, list_dir=None, page_ask=None,
             disk_usage=None, out="clockbot.yaml"):
    """`init --install host` with root euid and the usual seams."""
    out_path = tmp_path / out
    said: list = []
    keep = H._euid
    H._euid = euid0()
    try:
        code = I.main(["--install", "host", "--out", str(out_path), *args], run=HD.Both(host, ()),
                      fetch=fetch if fetch is not None else TD.Fetch(host.answers),
                      read_file=read_file if read_file is not None else host.read_file,
                      say=say if say is not None else said.append, list_dir=list_dir, page_ask=page_ask,
                      disk_usage=disk_usage)
    finally:
        H._euid = keep
    return code, out_path, said


# ---- HIGH-1: a hostile config never crashes init ------------------------------------------------------------------
def test_nginx_proxy_pass_with_variable_bad_port_or_broken_ipv6_is_skipped_not_crash():
    app_ports = {3000: "notes-web"}
    for bad in ("proxy_pass http://127.0.0.1:$p;",
                "proxy_pass http://127.0.0.1:99999;",
                "proxy_pass http://[::1;"):
        conf = f"server {{ listen 80; server_name app.example.com;\n  location / {{ {bad} }} }}\n"
        out = H.parse_nginx_config(conf, app_ports)                     # must not raise ValueError
        assert isinstance(out, list)


def test_caddy_bad_port_does_not_crash():
    out = H.parse_caddy_config("https://example.com:99999 {\n  reverse_proxy 127.0.0.1:3000\n}\n", {3000: "notes-web"})
    assert isinstance(out, list)


def test_one_bad_directive_skips_only_that_directive_and_init_still_writes_the_front(tmp_path):
    conf = ("server { listen 8080; server_name bad.example.com;\n"
            "  location / { proxy_pass http://127.0.0.1:$p; } }\n"
            "server { listen 8081; server_name _;\n"
            "  location / { proxy_pass http://127.0.0.1:3000; } }\n")
    host = HD.FakeHost(units=[], extra=[HF.unit("notes-web.service", 3000, 9101, logs="notes-web")])
    app_srv_port = 3000
    pages = {"http://127.0.0.1:8081/": (200, APP_HTML), f"http://127.0.0.1:{app_srv_port}/": (200, APP_HTML)}

    def page_ask(url, _t):
        st, body = pages[url]
        return I.PageResult(True, st, url, "Notes Workspace", body, result=f"answered {st}")

    code, out_path, said = host_run(tmp_path, [], host,
                                    read_file=lambda p: conf if p == "/etc/nginx/sites-enabled/s.conf"
                                    else host.read_file(p),
                                    list_dir=lambda d: ["s.conf"] if d == "/etc/nginx/sites-enabled" else [],
                                    page_ask=page_ask)
    assert code == 0, said
    assert "front_door" in load(out_path).readings                       # the good block still gave the candidate


# ---- MED-1: a failed --front-door same-app check keeps the --front-door summary ------------------------------------
def test_host_front_door_failed_same_app_summary_names_the_door_not_none_written(tmp_path, page_server):
    bad_srv = page_server(lambda _p: (200, {"Content-Type": "text/html"}, NGINX_WELCOME_HTML))
    host = HD.FakeHost()
    said: list = []
    out = tmp_path / "clockbot.yaml"
    keep = H._euid
    H._euid = euid0()
    try:
        code = I.main(["--install", "host", "--unit", "notes-web.service", "--front-door", bad_srv.url(),
                       "--out", str(out)], run=HD.Both(host, ()), fetch=TD.Fetch(host.answers),
                      read_file=host.read_file, say=said.append, ask_front=F.AskFront(), page_ask=I.ask_page)
    finally:
        H._euid = keep
    assert code == 0, said
    txt = "\n".join(said)
    assert "Front door: none written" not in txt
    assert f"Front door: {bad_srv.url()} asked once from this machine" in txt
    assert "failed the same-app test" in txt and "kept because --front-door was given" in txt


# ---- MED-2: a host disk line goes ON only when the ops API's user can reach the folder -----------------------------
def fake_lstat_of(modes):
    def lstat(p):
        m = modes.get(p)
        if m is None:
            raise OSError(2, "no such file or directory")
        return os.stat_result((m, 1, 1, 1, 0, 0, 100, 0, 0, 0))
    return lstat


def test_disk_path_ok_walks_every_component_and_refuses_symlinks_and_closed_parts():
    ok_modes = {"/": 0o40755, "/var": 0o40755, "/var/log": 0o40755, "/var/log/notes": 0o40755}
    assert I.disk_path_ok("/var/log/notes", lstat=fake_lstat_of(ok_modes)) is True
    # a symlinked folder (DynamicUser: /var/log/x -> /var/log/private/x)
    link_modes = {"/": 0o40755, "/var": 0o40755, "/var/log": 0o40755, "/var/log/notes": 0o120755}
    assert I.disk_path_ok("/var/log/notes", lstat=fake_lstat_of(link_modes)) is False
    # a component without world-executable bits: /var/log is open, /var/log/private under it is 0700 (fix 2: with
    # /var/log present the walk really reaches the closed parent; before, it stopped at the missing /var/log)
    shut_modes = {"/": 0o40755, "/var": 0o40755, "/var/log": 0o40755, "/var/log/private": 0o40700,
                  "/var/log/private/notes": 0o40755}
    assert I.disk_path_ok("/var/log/private/notes", lstat=fake_lstat_of(shut_modes)) is False
    # the folder itself must be world-readable and executable
    shut_folder = {"/": 0o40755, "/var": 0o40755, "/var/log": 0o40755, "/var/log/notes": 0o40700}
    assert I.disk_path_ok("/var/log/notes", lstat=fake_lstat_of(shut_folder)) is False
    # a missing component refuses
    assert I.disk_path_ok("/var/log/gone", lstat=fake_lstat_of(ok_modes)) is False


def test_host_disk_line_stays_commented_with_the_reach_note_when_the_ops_user_cannot_reach_it(tmp_path):
    host = HD.FakeHost(units=[], extra=[HF.unit("notes-web.service", 3000, 9101, logs="notes-web")])
    keep = I.disk_path_ok
    I.disk_path_ok = lambda _p: False
    try:
        code, out_path, _said = host_run(tmp_path, [], host, disk_usage=lambda _p: (1000, 200, 800))
    finally:
        I.disk_path_ok = keep
    assert code == 0
    text = out_path.read_text(encoding="utf-8")
    assert not any(c.reading.startswith("disk.") for c in load(out_path).impact)     # stays commented
    assert "the ops API's user may not reach this folder: check it can, then switch the line on" in text


def test_host_disk_line_is_still_on_when_the_folder_is_reachable(tmp_path):
    host = HD.FakeHost(units=[], extra=[HF.unit("notes-web.service", 3000, 9101, logs="notes-web")])
    keep = I.disk_path_ok
    I.disk_path_ok = lambda _p: True
    try:
        code, out_path, _said = host_run(tmp_path, [], host,
                                         fetch=TD.Fetch({"http://127.0.0.1:3000/health": 200}),
                                         disk_usage=lambda _p: (1000, 500, 500))
    finally:
        I.disk_path_ok = keep
    assert code == 0
    assert "disk./var/log/notes-web.used_ratio" in [c.reading for c in load(out_path).impact]


# ---- MED-3: the listen port stays in the candidate URL; portless upstreams give no candidate ------------------------
def test_nginx_listen_port_is_kept_in_the_candidate_url():
    app_ports = {3000: "notes-web"}

    def conf(listen, name="app.example.com"):
        return (f"server {{ listen {listen}; server_name {name};\n"
                "  location / { proxy_pass http://127.0.0.1:3000; } }\n")

    assert H.parse_nginx_config(conf("8080"), app_ports) == [("http://app.example.com:8080/", 3000)]
    assert H.parse_nginx_config(conf("8443 ssl"), app_ports) == [("https://app.example.com:8443/", 3000)]
    assert H.parse_nginx_config(conf("443 ssl"), app_ports) == [("https://app.example.com/", 3000)]
    assert H.parse_nginx_config(conf("80"), app_ports) == [("http://app.example.com/", 3000)]
    assert H.parse_nginx_config(conf("8080", name="_"), app_ports) == [("http://127.0.0.1:8080/", 3000)]
    assert H.parse_nginx_config(conf("8443 ssl", name="_"), app_ports) == [("https://127.0.0.1:8443/", 3000)]


def test_nginx_portless_upstream_variable_or_unix_socket_gives_no_candidate_and_one_note():
    app_ports = {3000: "notes-web"}
    notes: list = []
    conf = ("upstream app { server 127.0.0.1:3000; }\n"
            "server { listen 80; server_name app.example.com;\n"
            "  location / { proxy_pass http://unix:/run/app.sock; } }\n"
            "server { listen 8080; server_name app.example.com;\n"
            "  location / { proxy_pass http://$up; } }\n"
            "server { listen 8081; server_name app.example.com;\n"
            "  location / { proxy_pass http://backend; } }\n")
    assert H.parse_nginx_config(conf, app_ports, notes) == []
    assert len(notes) == 1 and "proxy_pass" in notes[0]                  # one note for the file, not per directive


def test_caddy_site_on_port_80_gives_http_and_apache_quoted_proxypass_is_read():
    app_ports = {3000: "notes-web"}
    assert H.parse_caddy_config("example.com:80 {\n  reverse_proxy 127.0.0.1:3000\n}\n", app_ports) == [
        ("http://example.com/", 3000)]
    apache = ('<VirtualHost *:80>\n  ServerName app.example.com\n  ProxyPass "/" "http://127.0.0.1:3000/"\n'
              "</VirtualHost>\n")
    assert H.parse_apache_config(apache, app_ports) == [("http://app.example.com/", 3000)]


# ---- MED-3: the same-app test no longer accepts on a generic title or a tiny page ----------------------------------
SIGN_IN_HTML = "<html><head><title>Sign in</title></head><body><h1>Sign in</h1><p>password</p></body></html>"


def test_two_apps_sharing_a_generic_title_are_rejected(page_server):
    app_srv = page_server(lambda _p: (200, {}, SIGN_IN_HTML))
    other_srv = page_server(lambda _p: (200, {}, SIGN_IN_HTML))          # a different app, the same generic page
    ok, why = I.same_app_pages(I.ask_page(other_srv.url(), 3.0), I.ask_page(app_srv.url(), 3.0), "shop", app_srv.url())
    assert ok is False and "different app" in why


def test_two_react_shells_and_ok_bodies_are_rejected():
    react = "<html><head><title>React App</title></head><body><div id=\"root\"></div><p>loading</p></body></html>"
    ok, why = I.same_app_pages(I.PageResult(True, 200, "http://a/", "React App", react),
                               I.PageResult(True, 200, "http://b/", "React App", react), "shop", "http://b/")
    assert ok is False and "different app" in why
    ok2, _ = I.same_app_pages(I.PageResult(True, 200, "http://a/", "OK", '{"status":"ok"}'),
                              I.PageResult(True, 200, "http://b/", "OK", '{"status":"ok"}'), "shop", "http://b/")
    assert ok2 is False


def test_a_maintenance_page_wearing_the_app_title_is_rejected(page_server):
    app_srv = page_server(lambda _p: (200, {}, APP_HTML))
    maint = ("<html><head><title>Notes Workspace</title></head>"
             "<body><p>We are down for maintenance. Please come back later.</p></body></html>")
    maint_srv = page_server(lambda _p: (200, {}, maint))
    ok, why = I.same_app_pages(I.ask_page(maint_srv.url(), 3.0), I.ask_page(app_srv.url(), 3.0), "notes-web",
                               app_srv.url())
    assert ok is False and "different app" in why


def test_small_pages_are_not_accepted_by_the_word_rule_but_may_be_by_title(page_server):
    tiny = "<html><head><title>Notes Workspace</title></head><body><p>create edit notes</p></body></html>"
    app_srv = page_server(lambda _p: (200, {}, tiny))
    same_srv = page_server(lambda _p: (200, {}, tiny))
    ok, _ = I.same_app_pages(I.ask_page(same_srv.url(), 3.0), I.ask_page(app_srv.url(), 3.0), "notes-web",
                             app_srv.url())
    assert ok is True                       # titles equal and not generic, jaccard 1.0 >= 0.2
    other = "<html><head><title>Other Space</title></head><body><p>create edit notes</p></body></html>"
    other_srv = page_server(lambda _p: (200, {}, other))
    ok2, _ = I.same_app_pages(I.ask_page(other_srv.url(), 3.0), I.ask_page(app_srv.url(), 3.0), "notes-web",
                              app_srv.url())
    assert ok2 is False                     # union below 20 words: the word rule alone cannot accept


def test_a_real_page_of_20_plus_words_with_half_overlap_is_accepted():
    """Two pages of one app with a real half overlap: 20 shared words and 10 of their own each (union 40, Jaccard
    exactly 0.5, the floor), under different titles so only the word rule can accept them."""
    shared = ("dashboard overview recent activity notifications messages inbox calendar events search filter sort "
              "columns settings profile account team members projects tasks").split()
    left = "create edit delete archive restore duplicate move copy paste undo".split()
    right = "export import download upload share link embed print preview fullscreen".split()
    assert len(shared) == 20 and len(left) == 10 and len(right) == 10
    body_l = "<html><head><title>Team Notes</title></head><body><p>" + " ".join(shared + left) + "</p></body></html>"
    body_r = "<html><head><title>Notes Workspace</title></head><body><p>" + " ".join(shared + right) + "</p></body></html>"
    wl, wr = I.visible_word_set(body_l), I.visible_word_set(body_r)
    assert len(wl & wr) / len(wl | wr) == 0.5                          # the test's own claim, checked
    ok, _ = I.same_app_pages(I.PageResult(True, 200, "http://a/", "Team Notes", body_l),
                             I.PageResult(True, 200, "http://b/", "Notes Workspace", body_r), "notes-web", "http://b/")
    assert ok is True


# ---- LOW-5: "It works!" only as the whole title or the first visible line; the app's own redirect -------------------
def test_how_it_works_is_not_a_default_page_but_it_works_is():
    docs = ("<html><head><title>Docs App</title></head>"
            "<body><h1>How it works!</h1><p>Read the guide to learn how the app works.</p></body></html>")
    assert I.is_default_page("Docs App", docs) is False
    assert I.is_default_page("It works!", "<html><body>It works!</body></html>") is True
    assert I.is_default_page("", "<html><body><h1>It works!</h1></body></html>") is True
    assert I.is_default_page("", "<html><body><p>It works on my machine</p></body></html>") is False


def test_app_page_redirecting_to_the_candidate_host_counts_as_same_app():
    """Fix 2 narrowed this (MED-A): the redirect alone accepts nothing; the page it points to, asked and compared, does."""
    cand = I.PageResult(True, 200, "https://notes.example.com/", "Notes Workspace", APP_HTML, result="answered 200")
    app = I.PageResult(False, 302, "http://127.0.0.1:8001/", "", "",
                       cause="302 with a redirect to another host name (notes.example.com)",
                       redirect_to="https://notes.example.com/login")
    assert I.same_app_pages(cand, app, "notes-web", "http://127.0.0.1:8001/")[0] is False
    asked: list = []
    cmp_res, via = I.app_page_for(cand, app, lambda u, _t: asked.append(u) or I.PageResult(
        True, 200, u, "Notes Workspace", APP_HTML, result="answered 200"))
    assert via is True and asked == ["https://notes.example.com/login"]
    ok, _ = I.same_app_pages(cand, cmp_res, "notes-web", "http://127.0.0.1:8001/", via_redirect=True)
    assert ok is True
    app_elsewhere = I.PageResult(False, 302, "http://127.0.0.1:8001/", "", "",
                                 cause="302 with a redirect to another host name (other.example.com)",
                                 redirect_to="https://other.example.com/login")
    same, via2 = I.app_page_for(cand, app_elsewhere, lambda u, _t: pytest.fail("another host is never asked"))
    assert same is app_elsewhere and via2 is False
    ok2, why2 = I.same_app_pages(cand, same, "notes-web", "http://127.0.0.1:8001/")
    assert ok2 is False and "another host name" in why2


def test_host_accepts_when_the_app_page_redirects_to_the_candidate_and_notes_it(tmp_path):
    conf = ("server { listen 8080; server_name _;\n"
            "  location / { proxy_pass http://127.0.0.1:3000; } }\n")
    cand_url = "http://127.0.0.1:8080/"
    host = HD.FakeHost(units=[], extra=[HF.unit("notes-web.service", 3000, 9101, logs="notes-web")])

    def page_ask(url, _t):
        if url == cand_url:
            return I.PageResult(True, 200, cand_url, "Notes Workspace", APP_HTML, result="answered 200")
        return I.PageResult(False, 302, "http://127.0.0.1:3000/", "", "",
                            cause="302 with a redirect to another host name (app.example.com)",
                            redirect_to=cand_url)

    code, out_path, _said = host_run(tmp_path, [], host,
                                     read_file=lambda p: conf if p == "/etc/nginx/sites-enabled/s.conf"
                                     else host.read_file(p),
                                     list_dir=lambda d: ["s.conf"] if d == "/etc/nginx/sites-enabled" else [],
                                     page_ask=page_ask)
    assert code == 0
    text = out_path.read_text(encoding="utf-8")
    assert "front_door" in load(out_path).readings
    assert (f"redirects to {cand_url}, the address found in /etc/nginx/sites-enabled/s.conf" in text)


# ---- LOW-1: control characters in a config path never reach the drafted file ----------------------------------------
def test_front_shown_replaces_control_characters_and_keeps_spaces():
    assert I._front_shown("a\nb\x7fc d") == "a?b?c d"


def test_a_config_name_with_a_newline_cannot_break_the_draft(tmp_path):
    conf = ("server { listen 8080; server_name _;\n"
            "  location / { proxy_pass http://127.0.0.1:3000; } }\n")
    bad_name = "x.conf\nimpact: []\n#"
    bad_path = "/etc/nginx/sites-enabled/" + bad_name
    cand_url = "http://127.0.0.1:8080/"
    host = HD.FakeHost(units=[], extra=[HF.unit("notes-web.service", 3000, 9101, logs="notes-web")])

    def page_ask(url, _t):
        return I.PageResult(True, 200, url, "Notes Workspace", APP_HTML, result="answered 200")

    code, out_path, _said = host_run(tmp_path, [], host,
                                     read_file=lambda p: conf if p == bad_path else host.read_file(p),
                                     list_dir=lambda d: [bad_name] if d == "/etc/nginx/sites-enabled" else [],
                                     page_ask=page_ask)
    assert code == 0
    prof = load(out_path)                                   # the injected impact: [] line is not there
    assert "front_door" in prof.readings
    text = out_path.read_text(encoding="utf-8")
    assert text.count("impact:") <= text.count("impact_example") + 2     # no second injected header


# ---- LOW-2: the disk summary line under a front-door-only impact list ----------------------------------------------
def test_disk_summary_line_is_shown_when_the_impact_list_comes_from_the_front_door(tmp_path, page_server):
    app_srv = page_server(lambda _p: (200, {"Content-Type": "text/html"}, APP_HTML))
    front_srv = page_server(lambda _p: (200, {"Content-Type": "text/html"}, APP_HTML))
    host = HD.FakeHost(units=[], extra=[
        HF.unit("notes-web.service", app_srv.port, 9101, logs="notes-web"),
        HF.unit("nginx.service", None, 9102, fragment="/usr/lib/systemd/system/nginx.service",
                owner="/lib/systemd/system/nginx.service", exe="/usr/sbin/nginx"),
    ])
    conf = (f"server {{ listen {front_srv.port}; server_name _;\n"
            f"  location / {{ proxy_pass http://127.0.0.1:{app_srv.port}; }} }}\n")
    keep = I.disk_path_ok
    I.disk_path_ok = lambda _p: True
    try:
        code, _out_path, said = host_run(
            tmp_path, [], host, fetch=TD.Fetch({}),
            read_file=lambda p: conf if p == "/etc/nginx/sites-enabled/s.conf" else host.read_file(p),
            list_dir=lambda d: ["s.conf"] if d == "/etc/nginx/sites-enabled" else [],
            page_ask=I.ask_page, disk_usage=lambda p: (1000, 300, 700) if p == "/var/log/notes-web" else None)
    finally:
        I.disk_path_ok = keep
    assert code == 0, said
    assert "Disk /var/log/notes-web: 0.30 used at setup (below 0.8)" in "\n".join(said)


# ---- LOW-3 + LOW-6: the docker probe's notes and its dead ON branch ------------------------------------------------
def test_compose_install_host_loopback_note_says_check_the_address_not_container(tmp_path, page_server):
    front_srv = page_server(lambda _p: (200, {"Content-Type": "text/html"}, APP_HTML))
    cs = [TD.mk("demo-web-1", "web", image="acme/notes:1", exposed=[8000], published={8000: front_srv.port})]
    out = tmp_path / "clockbot.yaml"
    said: list = []
    code = I.main(["--install", "host", "--out", str(out)], run=TD.Docker(cs), fetch=I.default_fetch,
                  read_file=lambda _p: None, say=said.append)
    assert code == 0, said
    text = out.read_text(encoding="utf-8")
    assert "Clockbot runs in its own container" not in text
    assert "it is a loopback address; check it is the address your customers use, then switch it on" in text
    assert "Clockbot runs in its own container" not in "\n".join(said)
    assert "front_door" not in load(out).readings                        # behaviour unchanged: still commented
    assert f"http://127.0.0.1:{front_srv.port}/" in text


def test_the_docker_probe_has_no_local_or_private_helper_left():
    assert not hasattr(I, "is_local_or_private_url")


# ---- LOW-8: a candidate that already failed never asks the app's page ----------------------------------------------
def test_a_failed_candidate_does_not_ask_the_app_page(tmp_path):
    conf = ("server { listen 8080; server_name _;\n"
            "  location / { proxy_pass http://127.0.0.1:3000; } }\n")
    cand_url = "http://127.0.0.1:8080/"
    host = HD.FakeHost(units=[], extra=[HF.unit("notes-web.service", 3000, 9101, logs="notes-web")])
    asked: list = []

    def page_ask(url, _t):
        asked.append(url)
        return I.PageResult(False, 502, cand_url, "", "", cause="http 502")

    code, _out_path, said = host_run(tmp_path, [], host,
                                     read_file=lambda p: conf if p == "/etc/nginx/sites-enabled/s.conf"
                                     else host.read_file(p),
                                     list_dir=lambda d: ["s.conf"] if d == "/etc/nginx/sites-enabled" else [],
                                     page_ask=page_ask)
    assert code == 0
    assert asked == [cand_url]                              # the app's own page was never asked
    assert "no 2xx: http 502" in "\n".join(said)


# ---- LOW-9: the whole --front-door output is pinned (stdout + file), timings and ports normalised -------------------
def _pin_norm(text, tmp_path, port):
    text = text.replace(str(tmp_path), "<tmp>").replace("\\clockbot.yaml", "/clockbot.yaml")
    text = text.replace(str(port), "PORT")
    text = re.sub(r"\d+ ms", "N ms", text)
    text = re.sub(r"127\.0\.0\.1:\d+", "127.0.0.1:PORT", text)
    return text


EXPECTED_DOCKER_SAID = """asking web for a health URL (1 port(s), up to 7 paths each) ...
asking the front door http://127.0.0.1:PORT/ once, following its redirects ...
Found Compose app demo: 1 service(s).
  web: image notes; ports 8000; published PORT; health http://web:8000/ (N ms); restart policy no
Memory now (memory_ratio as Clockbot reads it; MemoryHigh fires at 0.90 and rising, or 0.97):
  web: no memory limit set, so Clockbot reads its memory_ratio against the host's memory: it stays small unless the container is eating the host (give it mem_limit, or deploy.resources.limits.memory, in its compose file for a ratio of its own limit)
Front door: http://127.0.0.1:PORT/ asked once from this machine (answered 200); written as the reading front_door with an impact line.
Data folders: no `writable` readings are written for a Docker app. Reading a folder inside the app's container needs `docker exec` in it, which is a new privilege Clockbot does not take. To watch a data folder by hand, run `docker exec <container> sh -c 'test -w <folder> && echo yes'` now and then (it prints yes while the app's user can write there), or mount the folder into the ops API to watch its disk use (see deploy/docker/README.md).

You decide these (each is a commented line, or an empty value, in the file):
  1. app.description: write what the app is for (shown to the model, 300 characters at most)
  2. services.<name>.stateless, for web: only you can say a service is safe to restart without losing data; until then its restart action stops at ask
  3. readings.front_door: written from your --front-door; nothing to decide unless the URL is not the public one
  4. page: a file page is written; to be paged on your phone, in Slack or by a webhook, delete the page line, then the first character (the #) of one of the page lines above it (the comment above them gives the env var to set, where its value goes, how to apply it and the one-line test page)

The app's services sit on the network `demo_default`; the ops API joins it so the health URLs resolve (step 4 below names it in deploy/docker/.env).

Wrote <tmp>/clockbot.yaml.
Next steps (Docker install: the commands of deploy/docker/README.md, in order; run them all from the Clockbot folder, the repository's root):
  1. Answer the lines above in <tmp>/clockbot.yaml, then put it where compose.yml reads it:
       cp <tmp>/clockbot.yaml deploy/docker/clockbot.yaml
  2. python tools/setup.py check deploy/docker/clockbot.yaml   (run it in Clockbot's Python environment: it loads the file with the real loader, then lists each service's built-in alert rules and each action's mode)
       chmod 644 deploy/docker/clockbot.yaml      (the containers run as an unprivileged user)
  3. python tools/setup.py deploy/docker/.env      (random keys; existing values are kept)
  4. echo APP_NETWORK=demo_default >> deploy/docker/.env
  5. docker compose -f deploy/docker/compose.yml up -d --build
       docker compose -f deploy/docker/compose.yml ps      (opsapi, agent and dashboard healthy; proxyconf exited 0)

Not watched (what the file's default lines do not see; how to add each: docs/watch-more.md):
- whether the app can still write its data folders: a full disk or a changed owner stops writes while every health page still answers; a writable reading is host-only (on Docker, watch the disk space of the volume that holds the folder instead)
- error lines in the app's own log: the count jumps when something breaks inside the app; add a log_count reading
- nobody is paged on a phone: the file has no page line, or pages go only to a local file; switch to an ntfy or Slack page line"""

EXPECTED_DOCKER_FILE = """# clockbot.yaml: a first draft written by `python tools/setup.py init`, from the running containers.
# init only read. A line starting with # is something it could not read: you decide it.
# Every restart is written in watch mode (Clockbot looks and pages; it changes nothing). A start action runs on its own,
# but only after a crash or OOM kill; a clean stop pages you. A log compression line is written auto but stays
# commented until you allow writes to its folder.
version: 1
app:
  name: "demo"
  # You write the description. It is shown to the model: say what the app is for, 300 characters at most.
  description: ""
services:
  # The health URLs below are Compose service names: they resolve only on the app's Compose network `demo_default`; the ops API must join it.
  "web":
    # found: image notes; ports 8000; restart policy no
    platform: {kind: "docker", project: "demo", service: "web"}
    health: "http://web:8000/"
#    stateless: true   # <- lets a restart of this service run on its own (mode auto) instead of stopping at ask; say it only if a restart loses nothing, then delete the first character of this line (the #)
    logs: "docker"
impact:     # "customers are fine" when these hold; a missing value is unknown, never fine
  - {reading: "web.up", op: "==", value: 1}
  - {reading: front_door, op: "==", value: 1}
readings:
  # the front door, from --front-door. init asked it once from this machine: answered 200
  front_door: {probe: "http://127.0.0.1:PORT/", follow: true, samples: 2, fail_min: 2, label: "the site as a customer reaches it"}
alerts:
  sources:
    - {id: "builtin", kind: "builtin", rules: "on"}
actions:
  # restart stops at ask until service web says stateless: true (the commented line above)
  "restart_web": {verb: "restart", targets: ["web"], mode: "watch", budget: "2/h"}
  # Each start_<service> action below: starts it only after a crash or OOM kill; a clean stop (yours, a backup's) pages you instead.
  "start_web": {verb: "start", targets: ["web"], mode: "auto", budget: "1/h"}
# Where a page goes. Every page is in the dashboard; the page line says where a copy goes too. The page line at the
# end of this block appends each page to a file next to the ops API's own record. To be paged on your phone, in Slack
# or by your own service, switch on one of the three lines below it and put its value in deploy/docker/ops.env,
# one NAME=value per line:
# ntfy: NTFY_URL=https://ntfy.sh/<a long random topic>   (your server's topic URL if you run ntfy; ?auth=<token> rides along)
# Slack: SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...   (a Slack incoming webhook; the URL is the secret)
# A webhook: PAGE_WEBHOOK_URL=https://...   PAGE_WEBHOOK_SECRET=<32 or more random characters>   (JSON, signed with
# X-Clockbot-Signature: sha256=<HMAC-SHA256 of '<X-Clockbot-Timestamp>.<body>'>; leave secret_env out to send unsigned).
# Your receiver compares the signature in constant time, refuses a timestamp over 300 s from now and drops a
# signature it has seen (a retry resends it). The reference is clockbot/alerts/adapters/generic.py and replay.py.
# https anywhere; plain http only to a private address or name. Then apply it and send one test page:
# 1. docker compose -f deploy/docker/compose.yml up -d --force-recreate opsegressconf opsegress opsapi
# 2. docker compose -f deploy/docker/compose.yml exec opsapi python -m clockbot.pages.testpage
# To switch one on: delete the page line below, then the first character (the #) of one of these three lines
# (switching on two of them is refused: a file has one page line):
#page: {kind: "ntfy", url_env: "NTFY_URL"}
#page: {kind: "slack", url_env: "SLACK_WEBHOOK_URL"}
#page: {kind: "webhook", url_env: "PAGE_WEBHOOK_URL", secret_env: "PAGE_WEBHOOK_SECRET"}
page: {kind: "file", path: "/data/pages-sent.jsonl"}
"""


def test_whole_docker_front_door_output_is_pinned(tmp_path, page_server):
    front = page_server(lambda _p: (200, {"Content-Type": "text/html"}, APP_HTML))
    cs = [TD.mk("demo-web-1", "web", image="acme/notes:1", exposed=[8000], published={8000: front.port})]
    said: list = []
    code = I.main(["--front-door", front.url(), "--out", str(tmp_path / "clockbot.yaml")], run=TD.Docker(cs),
                  fetch=TD.Fetch({f"http://127.0.0.1:{front.port}/": 200}), read_file=lambda _p: None,
                  say=said.append, page_ask=I.ask_page)
    assert code == 0
    out = tmp_path / "clockbot.yaml"
    assert _pin_norm("\n".join(said), tmp_path, front.port) == EXPECTED_DOCKER_SAID
    assert _pin_norm(out.read_text(encoding="utf-8"), tmp_path, front.port) == EXPECTED_DOCKER_FILE
    assert "front_door" in load(out).readings


EXPECTED_HOST_SAID = """asking nginx.service for a health URL (1 port(s), up to 7 paths each) ...
asking notes-web.service for a health URL (1 port(s), up to 7 paths each) ...
asking the front door http://127.0.0.1:PORT/ once, following its redirects ...
Read the running systemd units: 2 running, 2 written to the draft.
  nginx.service: a web front from an OS package; program nginx; ports PORT; health: not found; Restart=on-failure
  notes-web.service: an app unit (its unit file is not from an OS package); program node; ports 3000; health http://127.0.0.1:PORT/health (N ms); Restart=on-failure
Front door: http://127.0.0.1:PORT/ asked once from this machine (answered 200); written as the reading front_door with an impact line.
Front door check: http://127.0.0.1:PORT/ failed the same-app test (notes-web's own page (http://127.0.0.1:PORT/) returned no 2xx: connect refused); kept because --front-door was given.

You decide these (each is a commented line, or an empty value, in the file):
  1. app.description: write what the app is for (shown to the model, 300 characters at most)
  2. app.name: notes is init's guess from the unit names; write your app's name
  3. services.<name>.stateless, for nginx, notes-web: only you can say a service is safe to restart without losing data; until then its restart action stops at ask
  4. services.nginx.health: not found (none of the 7 usual paths (/health /healthz /livez /readyz /actuator/health /status /) answered 2xx); write the address Clockbot should ask
  5. log folder /var/log/notes-web (unit notes-web): reading disk use on the host needs nothing; to trim its rotated logs, first let the ops API write there: run `sudo systemctl edit clockbot-opsapi`, add `[Service]` and `ReadWritePaths=/var/log/notes-web`, then `sudo systemctl restart clockbot-opsapi` (see deploy/host/README.md). Then delete the first character (the #) of its commented lines in the file (the ones under impact: and under actions:)
  6. readings.front_door: written from your --front-door; nothing to decide unless the URL is not the public one
  7. page: a file page is written (/var/lib/clockbot-ops/pages-sent.jsonl); to be paged on your phone, in Slack or by a webhook, delete the page line, then the first character (the #) of one of the page lines above it (the comment above them gives the env var to set, where its value goes, how to apply it and the one-line test page)

Wrote <tmp>/clockbot.yaml.
Next (host install): follow deploy/host/README.md. Check the file first; this works before Clockbot is installed (run it from the Clockbot folder; it needs python3 with venv):
  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/python tools/setup.py check <tmp>/clockbot.yaml

Not watched (what the file's default lines do not see; how to add each: docs/watch-more.md):
- whether the app can still write its data folders: a full disk or a changed owner stops writes while every health page still answers; add a writable reading (host installs)
- error lines in the app's own log: the count jumps when something breaks inside the app; add a log_count reading
- nobody is paged on a phone: the file has no page line, or pages go only to a local file; switch to an ntfy or Slack page line
- nginx: only whether it runs, not whether it answers; write a health: URL for it"""

EXPECTED_HOST_FILE = """# clockbot.yaml: a first draft written by `python tools/setup.py init`, from the running systemd units.
# init only read. A line starting with # is something it could not read: you decide it.
# Every restart is written in watch mode (Clockbot looks and pages; it changes nothing). A start action runs on its own,
# but only after a crash or OOM kill; a clean stop pages you. A log compression line is written auto but stays
# commented until you allow writes to its folder.
version: 1
app:
  name: "notes"   # <- init's guess from the unit names; change it to your app's name
  # You write the description. It is shown to the model: say what the app is for, 300 characters at most.
  description: ""
services:
  "nginx":
    # found: program nginx; ports PORT; Restart=on-failure; no memory limit
    platform: {kind: "systemd", unit: "nginx.service"}
    # No health URL found (none of the 7 usual paths (/health /healthz /livez /readyz /actuator/health /status /) answered 2xx). To add one, write a line  health: "http://127.0.0.1:PORT/<your path>"  here (the address the unit listens on).
#    stateless: true   # <- lets a restart of this service run on its own (mode auto) instead of stopping at ask; say it only if a restart loses nothing, then delete the first character of this line (the #)
    logs: "systemd"
  "notes-web":
    # found: program node; ports 3000; Restart=on-failure; no memory limit
    platform: {kind: "systemd", unit: "notes-web.service"}
    health: "http://127.0.0.1:PORT/health"
#    stateless: true   # <- lets a restart of this service run on its own (mode auto) instead of stopping at ask; say it only if a restart loses nothing, then delete the first character of this line (the #)
    logs: "systemd"
impact:     # "customers are fine" when these hold; a missing value is unknown, never fine
  - {reading: "notes-web.up", op: "==", value: 1}
  - {reading: front_door, op: "==", value: 1, for_s: 120}
#  - {reading: "disk./var/log/notes-web.used_ratio", op: "<", value: 0.9, for_s: 120}   # <- log folder /var/log/notes-web (LogsDirectory= of notes-web); reading disk use on the host needs nothing; to watch its disk use, delete the first character of this line (the #)
readings:
  # the front door, from --front-door. init asked it once from this machine: answered 200
  front_door: {probe: "http://127.0.0.1:PORT/", follow: true, samples: 2, fail_min: 2, label: "the site as a customer reaches it"}
alerts:
  sources:
    - {id: "builtin", kind: "builtin", rules: "on"}
actions:
  # restart stops at ask until service nginx says stateless: true (the commented line above)
  "restart_nginx": {verb: "restart", targets: ["nginx"], mode: "watch", budget: "2/h"}
  # restart stops at ask until service notes-web says stateless: true (the commented line above)
  "restart_notes-web": {verb: "restart", targets: ["notes-web"], mode: "watch", budget: "2/h"}
  # Each start_<service> action below: starts it only after a crash or OOM kill; a clean stop (yours, a backup's) pages you instead.
  "start_nginx": {verb: "start", targets: ["nginx"], mode: "auto", budget: "1/h"}
  "start_notes-web": {verb: "start", targets: ["notes-web"], mode: "auto", budget: "1/h"}
#  "compress_notes-web": {verb: "compress_logs", targets: ["notes-web"], folder: "/var/log/notes-web", ratio: 0.85, mode: "auto", budget: "2/h"}   # <- log folder /var/log/notes-web; once you allow writes to this folder, delete the first character of this line (the #) and Clockbot compresses rotated logs on its own. To allow writes: first let the ops API write there (`sudo systemctl edit clockbot-opsapi`, add `[Service]` and `ReadWritePaths=/var/log/notes-web`, then `sudo systemctl restart clockbot-opsapi`)
# Where a page goes. Every page is in the dashboard; the page line says where a copy goes too. The page line at the
# end of this block appends each page to a file next to the ops API's own record. To be paged on your phone, in Slack
# or by your own service, switch on one of the three lines below it and put its value in /etc/clockbot/ops.env (as root),
# one NAME=value per line:
# ntfy: NTFY_URL=https://ntfy.sh/<a long random topic>   (your server's topic URL if you run ntfy; ?auth=<token> rides along)
# Slack: SLACK_WEBHOOK_URL=https://hooks.slack.com/services/...   (a Slack incoming webhook; the URL is the secret)
# A webhook: PAGE_WEBHOOK_URL=https://...   PAGE_WEBHOOK_SECRET=<32 or more random characters>   (JSON, signed with
# X-Clockbot-Signature: sha256=<HMAC-SHA256 of '<X-Clockbot-Timestamp>.<body>'>; leave secret_env out to send unsigned).
# Your receiver compares the signature in constant time, refuses a timestamp over 300 s from now and drops a
# signature it has seen (a retry resends it). The reference is clockbot/alerts/adapters/generic.py and replay.py.
# https anywhere; plain http only to a private address or name. Then apply it and send one test page:
# 1. sudo bash deploy/host/install.sh <this file>
# 2. sudo env PYTHONPATH=/opt/clockbot/app /opt/clockbot/venv/bin/python -m clockbot.pages.testpage --env-file /etc/clockbot/ports.env --env-file /etc/clockbot/ops.env
# To switch one on: delete the page line below, then the first character (the #) of one of these three lines
# (switching on two of them is refused: a file has one page line):
#page: {kind: "ntfy", url_env: "NTFY_URL"}
#page: {kind: "slack", url_env: "SLACK_WEBHOOK_URL"}
#page: {kind: "webhook", url_env: "PAGE_WEBHOOK_URL", secret_env: "PAGE_WEBHOOK_SECRET"}
page: {kind: "file", path: "/var/lib/clockbot-ops/pages-sent.jsonl"}
"""


def _a_closed_port() -> int:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_whole_host_front_door_output_is_pinned(tmp_path, page_server):
    front = page_server(lambda _p: (200, {"Content-Type": "text/html"}, APP_HTML))
    host = HD.FakeHost(units=[], extra=[
        HF.unit("notes-web.service", 3000, 9101, logs="notes-web"),
        HF.unit("nginx.service", front.port, 9102, fragment="/usr/lib/systemd/system/nginx.service",
                owner="/lib/systemd/system/nginx.service", exe="/usr/sbin/nginx"),
    ])
    conf = (f"server {{\n  listen {front.port};\n  server_name _;\n"
            f"  location / {{ proxy_pass http://127.0.0.1:3000; }}\n}}\n")
    said: list = []
    # notes-web's own page (127.0.0.1:3000) must be refused, as the pin says: on a machine where another process
    # listens on 3000 the real ask got that process's page instead (train10: red on the test server at 5bdac86 too),
    # so that one ask goes to a port that was just free; _pin_norm writes any 127.0.0.1 port as PORT
    closed = _a_closed_port()

    def page_ask(url, *a, **k):
        return I.ask_page(url.replace("127.0.0.1:3000/", f"127.0.0.1:{closed}/", 1), *a, **k)

    keep = H._euid
    H._euid = euid0()
    try:
        code = I.main(["--install", "host", "--front-door", front.url(), "--out",
                       str(tmp_path / "clockbot.yaml")],
                      run=HD.Both(host, ()),
                      fetch=TD.Fetch({"http://127.0.0.1:3000/health": 200}),
                      read_file=lambda p: conf if p == "/etc/nginx/sites-enabled/s.conf" else host.read_file(p),
                      say=said.append,
                      list_dir=lambda d: ["s.conf"] if d == "/etc/nginx/sites-enabled" else [],
                      page_ask=page_ask)
    finally:
        H._euid = keep
    assert code == 0
    out = tmp_path / "clockbot.yaml"
    assert _pin_norm("\n".join(said), tmp_path, front.port) == EXPECTED_HOST_SAID
    assert _pin_norm(out.read_text(encoding="utf-8"), tmp_path, front.port) == EXPECTED_HOST_FILE
    assert "front_door" in load(out).readings
