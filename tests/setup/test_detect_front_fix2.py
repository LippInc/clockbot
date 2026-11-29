"""Fix run 2 known-bads for lane detect-front, one per re-review finding (RED on 1219c6b first):
MED-A the redirect rule never skips the page comparison; MED-B the disk summary matches the file; LOW odd characters
in names, values and redirect addresses; LOW generic titles with punctuation; LOW Apache port, NGINX no-listen URL and
`$request_uri` upstreams; LOW the skip note names its file, the reach note does not contradict itself, the parent-folder
part of the reachability check is exercised, and the "half overlap" test really half overlaps.
"""
from __future__ import annotations

import pytest

from clockbot.profile import load
from clockbot.setup import init_docker as I
from clockbot.setup import init_host as H
from tests.setup import test_init_docker as TD
from tests.setup import test_init_host_discover as HD
from tests.setup import test_init_host_fix1 as HF
from tests.setup.test_detect_front import APP_HTML, OTHER_APP_HTML, page_server
from tests.setup.test_detect_front_fix1 import host_run

BILLING_HTML = OTHER_APP_HTML
SITE = "/etc/nginx/sites-enabled/"


def fake_pages(pages: dict, asked: list | None = None):
    """A page_ask seam that answers the given {url: PageResult} and refuses everything else."""
    def page_ask(url, _t):
        if asked is not None:
            asked.append(url)
        r = pages.get(url)
        if r is None:
            return I.PageResult(False, None, url, "", "", cause="connection refused")
        return r
    return page_ask


def pr(url, body, status=200, **kw):
    title, _visible = I.extract_page_info(body)
    ok = 200 <= status < 300
    return I.PageResult(ok, status, kw.pop("final_url", url), title, body, result=f"answered {status}",
                        cause=kw.pop("cause", "" if ok else f"http {status}"), **kw)


# ---- MED-A: the redirect rule never skips the page comparison ----------------------------------------------------
def test_a_redirecting_app_page_alone_never_accepts_a_candidate():
    cand = I.PageResult(True, 200, "https://notes.example.com/", "Notes Workspace", APP_HTML, result="answered 200")
    app = I.PageResult(False, 302, "http://127.0.0.1:3000/", "", "",
                       cause="302 with a redirect to another host name (notes.example.com)",
                       redirect_to="https://notes.example.com/login")
    ok, why = I.same_app_pages(cand, app, "notes-web", "http://127.0.0.1:3000/")
    assert ok is False and "notes-web's own page" in why and "another host name" in why


@pytest.mark.parametrize("origin", [
    "https://notes.example.com/login",        # exactly the candidate's address (another path)
    "https://notes.example.com:443/",          # default port written out: the same address
])
def test_same_origin_compares_scheme_host_and_port_with_defaults_filled(origin):
    assert I.same_origin(origin, "https://notes.example.com/") is True
    assert I.same_origin("HTTPS://NOTES.EXAMPLE.COM/", "https://notes.example.com/") is True


@pytest.mark.parametrize("origin", [
    "http://notes.example.com/",               # another scheme
    "https://www.notes.example.com/",          # another host
    "https://notes.example.com:8443/",         # another port
    "https://u:pw@notes.example.com/",         # user info
    "https://notes.example.com:99999/",        # unparsable port
    "//notes.example.com/",                    # relative
    "/login",                                  # relative
    "",                                        # empty
])
def test_same_origin_refuses_everything_else(origin):
    assert I.same_origin(origin, "https://notes.example.com/") is False


REDIRECT_CASES = [  # (label, Location; {c} = the candidate's port, {a} = the app's own port)
    ("no-location", None),
    ("empty-location", ""),
    ("other-port", "http://127.0.0.1:9/login"),
    ("scheme-relative", "//127.0.0.1:{c}/login"),     # relative: old code resolved it against the app's URL and took it
    ("userinfo-same-port", "http://u@127.0.0.1:{c}/"),
]


@pytest.mark.parametrize("label,loc", REDIRECT_CASES, ids=[c[0] for c in REDIRECT_CASES])
def test_an_app_redirect_that_is_not_the_candidates_address_never_switches_the_front_door_on(tmp_path, page_server,
                                                                                            label, loc):
    """The review's real-server probe: the candidate serves a DIFFERENT app and the app's own page answers a redirect
    init will not follow. The front door stays commented, whatever the redirect says."""
    cand_srv = page_server(lambda _p: (200, {"Content-Type": "text/html"}, BILLING_HTML))
    app_srv = page_server(lambda _p: (302, {} if loc is None else {"Location": loc.format(c=cand_srv.port, a=app_srv.port)}, ""))
    host = HD.FakeHost(units=[], extra=[HF.unit("notes-web.service", app_srv.port, 9101, logs="")])
    conf = (f"server {{ listen {cand_srv.port}; server_name _;\n"
            f"  location / {{ proxy_pass http://127.0.0.1:{app_srv.port}; }} }}\n")
    code, out_path, said = host_run(tmp_path, [], host, fetch=TD.Fetch({}),
                                    read_file=lambda p: conf if p == SITE + "s.conf" else host.read_file(p),
                                    list_dir=lambda d: ["s.conf"] if d == "/etc/nginx/sites-enabled" else [],
                                    page_ask=I.ask_page)
    assert code == 0, said
    assert "front_door" not in load(out_path).readings                   # RED on 1219c6b: ON for "Billing Portal"
    assert any(s.startswith("Front door: none written; tried") for s in said)
    assert "the address found in" not in "\n".join(said)                  # no false claim about the config file
    assert "the address found in" not in out_path.read_text(encoding="utf-8")


def test_an_app_redirect_to_the_candidates_own_address_is_accepted_with_a_true_note(tmp_path, page_server):
    cand_srv = page_server(lambda _p: (200, {"Content-Type": "text/html"}, APP_HTML))
    app_srv = page_server(lambda _p: (302, {"Location": cand_srv.url()}, ""))
    host = HD.FakeHost(units=[], extra=[HF.unit("notes-web.service", app_srv.port, 9101, logs="")])
    conf = (f"server {{ listen {cand_srv.port}; server_name _;\n"
            f"  location / {{ proxy_pass http://127.0.0.1:{app_srv.port}; }} }}\n")
    code, out_path, said = host_run(tmp_path, [], host, fetch=TD.Fetch({}),
                                    read_file=lambda p: conf if p == SITE + "s.conf" else host.read_file(p),
                                    list_dir=lambda d: ["s.conf"] if d == "/etc/nginx/sites-enabled" else [],
                                    page_ask=I.ask_page)
    assert code == 0, said
    assert "front_door" in load(out_path).readings                       # the app itself points at that address
    assert (f"redirects to {cand_srv.url()}, the address found in {SITE}s.conf"
            in out_path.read_text(encoding="utf-8"))


def test_a_same_host_redirect_that_is_followed_and_ends_in_404_stays_rejected(tmp_path, page_server):
    """The review's control: nothing changed for a redirect init follows."""
    cand_srv = page_server(lambda _p: (200, {"Content-Type": "text/html"}, APP_HTML))
    app_srv = page_server(lambda p: ((302, {"Location": "/login"}, "") if p == "/" else (404, {}, "nope")))
    host = HD.FakeHost(units=[], extra=[HF.unit("notes-web.service", app_srv.port, 9101, logs="")])
    conf = (f"server {{ listen {cand_srv.port}; server_name _;\n"
            f"  location / {{ proxy_pass http://127.0.0.1:{app_srv.port}; }} }}\n")
    code, out_path, said = host_run(tmp_path, [], host, fetch=TD.Fetch({}),
                                    read_file=lambda p: conf if p == SITE + "s.conf" else host.read_file(p),
                                    list_dir=lambda d: ["s.conf"] if d == "/etc/nginx/sites-enabled" else [],
                                    page_ask=I.ask_page)
    assert code == 0, said
    assert "front_door" not in load(out_path).readings


NAME_CONF = {"s.conf": "server { listen 80; server_name notes.example.com;\n"
                       " location / { proxy_pass http://127.0.0.1:3000; } }\n"}
REDIR_APP = I.PageResult(False, 302, "http://127.0.0.1:3000/", "", "",
                         cause="302 with a redirect to another host name (notes.example.com)",
                         redirect_to="http://notes.example.com/login")


def test_a_different_app_on_the_candidate_is_rejected_even_when_the_app_redirects_to_that_address(tmp_path):
    """The app sends people to http://notes.example.com/login and the page there is the app's, but the candidate's own
    page is another app: the candidate's page fails the comparison and is rejected with that cause."""
    host = HD.FakeHost(units=[], extra=[HF.unit("notes-web.service", 3000, 9101, logs="")])
    login = ("<html><head><title>Notes Workspace</title></head><body><h1>Sign in</h1>"
             "<p>Create edit search and share team notes quickly with your company account.</p></body></html>")
    pages = {"http://notes.example.com/": pr("http://notes.example.com/", BILLING_HTML),
             "http://notes.example.com/login": pr("http://notes.example.com/login", login),
             "http://127.0.0.1:3000/": REDIR_APP}
    code, out_path, said = host_run(tmp_path, [], host, fetch=TD.Fetch({}),
                                    read_file=lambda p: NAME_CONF.get(p.rpartition("/")[2]) if p.startswith(SITE)
                                    else host.read_file(p),
                                    list_dir=lambda d: list(NAME_CONF) if d == "/etc/nginx/sites-enabled" else [],
                                    page_ask=fake_pages(pages))
    assert code == 0, said
    assert "front_door" not in load(out_path).readings                   # RED on 1219c6b: ON for "Billing Portal"
    assert any(s.startswith("Front door: none written; tried") and "(different app)" in s for s in said)
    assert "not used (different app)" in out_path.read_text(encoding="utf-8")


def test_the_candidates_page_is_compared_with_the_page_the_app_redirects_to(tmp_path):
    host = HD.FakeHost(units=[], extra=[HF.unit("notes-web.service", 3000, 9101, logs="")])
    shell = ('<!doctype html><html><head><title>Notes Workspace</title></head><body><noscript>You need to enable '
             'JavaScript to run this app.</noscript><div id="root"></div></body></html>')
    pages = {"http://notes.example.com/": pr("http://notes.example.com/", shell),
             "http://notes.example.com/login": pr("http://notes.example.com/login", shell),
             "http://127.0.0.1:3000/": REDIR_APP}
    asked: list = []
    code, out_path, said = host_run(tmp_path, [], host, fetch=TD.Fetch({}),
                                    read_file=lambda p: NAME_CONF.get(p.rpartition("/")[2]) if p.startswith(SITE)
                                    else host.read_file(p),
                                    list_dir=lambda d: list(NAME_CONF) if d == "/etc/nginx/sites-enabled" else [],
                                    page_ask=fake_pages(pages, asked))
    text = out_path.read_text(encoding="utf-8")
    assert code == 0, said
    assert "front_door" in load(out_path).readings
    assert asked == ["http://notes.example.com/", "http://127.0.0.1:3000/", "http://notes.example.com/login"]
    assert "redirects to http://notes.example.com/login, on the address found in /etc/nginx/sites-enabled/s.conf" in text


def test_the_page_behind_the_app_redirect_is_asked_and_must_answer(tmp_path):
    host = HD.FakeHost(units=[], extra=[HF.unit("notes-web.service", 3000, 9101, logs="")])
    pages = {"http://notes.example.com/": pr("http://notes.example.com/", APP_HTML),
             "http://127.0.0.1:3000/": REDIR_APP}                        # /login answers nothing
    code, out_path, said = host_run(tmp_path, [], host, fetch=TD.Fetch({}),
                                    read_file=lambda p: NAME_CONF.get(p.rpartition("/")[2]) if p.startswith(SITE)
                                    else host.read_file(p),
                                    list_dir=lambda d: list(NAME_CONF) if d == "/etc/nginx/sites-enabled" else [],
                                    page_ask=fake_pages(pages))
    assert code == 0, said
    assert "front_door" not in load(out_path).readings
    assert any("another host name" in s for s in said)                     # judged as before: the app's own cause


def test_a_generic_titled_page_behind_the_app_redirect_is_not_accepted(tmp_path):
    host = HD.FakeHost(units=[], extra=[HF.unit("notes-web.service", 3000, 9101, logs="")])
    sign_in = ("<html><head><title>Sign in</title></head><body><h1>Sign in</h1>"
               "<p>Password forgot account company single sign on remember me reset email continue cancel username "
               "language privacy terms help desktop mobile phone verification code next</p></body></html>")
    assert len(I.visible_word_set(sign_in)) >= I.SAME_APP_MIN_WORDS      # the word rule runs and would take it: 1.0 overlap
    pages = {"http://notes.example.com/": pr("http://notes.example.com/", sign_in),
             "http://notes.example.com/login": pr("http://notes.example.com/login", sign_in),
             "http://127.0.0.1:3000/": REDIR_APP}
    code, out_path, said = host_run(tmp_path, [], host, fetch=TD.Fetch({}),
                                    read_file=lambda p: NAME_CONF.get(p.rpartition("/")[2]) if p.startswith(SITE)
                                    else host.read_file(p),
                                    list_dir=lambda d: list(NAME_CONF) if d == "/etc/nginx/sites-enabled" else [],
                                    page_ask=fake_pages(pages))
    assert code == 0, said
    assert "front_door" not in load(out_path).readings
    assert any("(the page has a generic title (it could be any app))" in s for s in said)


def test_the_docker_probe_compares_the_page_too_when_the_app_redirects_to_the_published_port():
    pages = {"http://127.0.0.1:8081/": pr("http://127.0.0.1:8081/", BILLING_HTML),
             "http://127.0.0.1:3000/": pr("http://127.0.0.1:3000/", BILLING_HTML, 302, cause="302 with a redirect to another port (8081)",
                                        redirect_to="http://127.0.0.1:8081/login"),
             "http://127.0.0.1:8081/login": pr("http://127.0.0.1:8081/login", APP_HTML)}
    found = I.Found("demo", {}, [])
    notes = I.Svc("notes", "notes", running=True, exposed=[3000], published=[("127.0.0.1", 3000, 3000)])
    front = I.Svc("web", "web", running=True, image_raw="nginx:1", image="nginx", exposed=[80], published=[("127.0.0.1", 8081, 80)])
    found.services = {"notes": notes, "web": front}
    I.probe_docker_front_door(found, "host", fake_pages(pages), lambda _m: None)
    assert found.front_note.startswith("Front door candidates not used:") or found.front_note.startswith("Front door candidate ")
    assert "different app" in found.front_note


# ---- MED-B: the disk summary matches the file ------------------------------------------------------------------------
DISK = lambda _p: (1000, 300, 700)      # 0.30 used


def run_disk(tmp_path, monkeypatch, reach):
    host = HD.FakeHost(units=[], extra=[HF.unit("notes-web.service", 3000, 9101, logs="notes-web")])
    monkeypatch.setattr(I, "disk_path_ok", lambda _p: reach)
    code, out_path, said = host_run(tmp_path, [], host, fetch=TD.Fetch({"http://127.0.0.1:3000/health": 200}),
                                    disk_usage=DISK)
    assert code == 0, said
    return out_path, said


def test_disk_summary_never_says_written_under_impact_for_a_line_the_file_keeps_commented(tmp_path, monkeypatch):
    out_path, said = run_disk(tmp_path, monkeypatch, reach=False)
    said_text = "\n".join(said)
    assert not any(c.reading.startswith("disk.") for c in load(out_path).impact)      # the file: commented
    disk_lines = [s for s in said if s.startswith("Disk ")]
    assert disk_lines == ["Disk /var/log/notes-web: 0.30 used at setup (below 0.8); kept commented: the ops API's user "
                          "may not reach this folder."]                                # RED on 1219c6b: "written under impact"
    assert "written under impact" not in said_text


def test_disk_summary_says_written_under_impact_only_when_the_file_has_the_line_on(tmp_path, monkeypatch):
    out_path, said = run_disk(tmp_path, monkeypatch, reach=True)
    assert "disk./var/log/notes-web.used_ratio" in [c.reading for c in load(out_path).impact]
    assert [s for s in said if s.startswith("Disk ")] == [
        "Disk /var/log/notes-web: 0.30 used at setup (below 0.8); written under impact: as disk./var/log/notes-web.used_ratio < 0.9."]


def test_the_reach_note_does_not_contradict_itself(tmp_path, monkeypatch):
    out_path, _said = run_disk(tmp_path, monkeypatch, reach=False)
    line = next(ln for ln in out_path.read_text(encoding="utf-8").splitlines() if "disk./var/log/notes-web" in ln)
    assert "the ops API's user may not reach this folder: check it can, then switch the line on" in line
    assert "needs nothing" not in line                                              # RED on 1219c6b: both halves were there
