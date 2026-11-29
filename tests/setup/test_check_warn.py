"""`check` warns when an app-wide impact line waits less than the longest `start_s` (the P5-6 review, MED-3).

An app-wide impact line is one no service owns (a reading with no service in its name, or a disk). Its group is
paged on after the line's own `for_s` (when 0, the CustomerCheckFailing rule's, 60 s unless the file changes it). If
Clockbot restarts a service whose boot takes longer, customers get a page for a normal boot. The warning never
refuses a file: the file still loads and `check` still exits 0.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from clockbot.setup import check as C

HEAD = """version: 1
app: {name: shop}
services:
  web: {platform: {kind: docker, project: shop, service: web}, health: "http://web:8000/healthz", stateless: true, start_s: START_WEB}
  jobs: {platform: {kind: docker, project: shop, service: jobs}, stateless: true, start_s: START_JOBS}
readings:
  checkout_page: {probe: "http://web:8000/checkout"}
impact:
  - {reading: web.up, op: "==", value: 1}
IMPACT_LINES
alerts:
  sources:
    - {id: builtin, kind: builtin, rules: RULES}
actions:
  restart_jobs: {verb: restart, targets: [jobs], mode: watch}
"""


def mk(tmp_path, start_web=90, start_jobs=300, line="  - {reading: checkout_page, op: \"==\", value: 1, for_s: 60}",
       rules="on", name="clockbot.yaml"):
    text = (HEAD.replace("START_WEB", str(start_web)).replace("START_JOBS", str(start_jobs))
            .replace("IMPACT_LINES", line).replace("RULES", rules))
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def run(p):
    out: list = []
    code = C.main([str(p)], say=out.append)
    return code, "\n".join(out)


def test_a_line_that_waits_less_than_the_longest_boot_is_warned_with_both_numbers_and_the_service(tmp_path):
    code, out = run(mk(tmp_path))
    assert code == 0, out                                  # a warning, never a refusal
    assert "warning:" in out
    assert "checkout_page" in out and "for_s 60" in out and "start_s 300" in out and "jobs" in out
    assert "restart" in out                                # says why it matters (Clockbot's own restart)


def test_the_file_still_loads_the_summary_is_unchanged_and_the_other_lists_follow(tmp_path):
    code, out = run(mk(tmp_path))
    assert code == 0 and ": OK" in out and "built-in alert rules" in out and "action modes" in out


def test_a_line_at_or_above_the_longest_boot_is_not_warned(tmp_path):
    for for_s in (300, 301, 600):
        code, out = run(mk(tmp_path, line=f"  - {{reading: checkout_page, op: \"==\", value: 1, for_s: {for_s}}}"))
        assert code == 0 and "warning:" not in out, (for_s, out)


def test_the_longest_start_s_is_the_files_not_the_first_services(tmp_path):
    code, out = run(mk(tmp_path, start_web=500, start_jobs=40,
                       line="  - {reading: checkout_page, op: \"==\", value: 1, for_s: 200}"))
    assert "start_s 500" in out and "web" in out and "for_s 200" in out
    code, out = run(mk(tmp_path, start_web=500, start_jobs=40,
                       line="  - {reading: checkout_page, op: \"==\", value: 1, for_s: 500}"))
    assert "warning:" not in out


def test_a_line_with_no_for_s_waits_the_rules_own_for_s_and_the_warning_says_which(tmp_path):
    code, out = run(mk(tmp_path, line="  - {reading: checkout_page, op: \"==\", value: 1}"))
    assert code == 0 and "for_s 60" in out and "CustomerCheckFailing" in out and "start_s 300" in out
    # the rule's own setting counts when the file raises it
    text = mk(tmp_path).read_text(encoding="utf-8").replace("for_s: 60}", "}").replace(
        "rules: on", "rules: {CustomerCheckFailing: {for_s: 400}}")
    p = tmp_path / "raised.yaml"
    p.write_text(text, encoding="utf-8")
    code, out = run(p)
    assert code == 0 and "warning:" not in out, out


def test_a_line_that_belongs_to_a_service_is_not_app_wide_and_gets_no_warning(tmp_path):
    # web.up is the web service's line: its own hold-off covers a boot, so it is not this warning's business
    code, out = run(mk(tmp_path, line="  - {reading: web.up, op: \"!=\", value: 0, for_s: 5}"))
    assert code == 0 and "warning:" not in out, out


def test_every_app_wide_line_that_is_too_short_is_named(tmp_path):
    two = ("  - {reading: checkout_page, op: \"==\", value: 1, for_s: 10}\n"
           "  - {reading: disk./var/lib/data.used_ratio, op: \"<\", value: 0.95, for_s: 20}")
    code, out = run(mk(tmp_path, line=two))
    assert code == 0 and out.count("start_s 300") >= 2 and "for_s 10" in out and "for_s 20" in out


def test_with_the_built_in_rules_off_nothing_pages_so_nothing_is_warned(tmp_path):
    code, out = run(mk(tmp_path, rules="off"))
    assert code == 0 and "warning:" not in out


def test_a_file_without_any_boot_time_over_zero_is_not_warned(tmp_path):
    code, out = run(mk(tmp_path, start_web=0, start_jobs=0, line="  - {reading: checkout_page, op: \"==\", value: 1}"))
    assert code == 0 and "warning:" not in out


def test_init_drafts_never_trip_the_warning(tmp_path):
    # init writes per-service impact lines only
    from tests.setup import test_init_docker as T
    code, text, said, *_ = T.run_init(tmp_path, T.load_fixture("notes"), T.Fetch({"http://127.0.0.1:8080/healthz": 200}))
    assert code == 0
    code, out = run(tmp_path / "clockbot.yaml")
    assert code == 0 and "warning:" not in out, out


def test_render_robots_txt_health_url_warns_naming_the_service(tmp_path):
    doc = ("version: 1\n"
           "app: {name: app}\n"
           "services:\n"
           "  api: {platform: {kind: render, service: srv-d0cjkelq67qs70c2pugg}, "
           'health: "https://app.onrender.com/robots.txt"}\n'
           "  ok: {platform: {kind: render, service: srv-d0cjkelq67qs70c2puga}, "
           'health: "https://ok.onrender.com/healthz"}\n'
           "  local: {platform: {kind: docker, project: app, service: local}, "
           'health: "http://local:8000/robots.txt"}\n')
    p = tmp_path / "render.yaml"
    p.write_text(doc, encoding="utf-8")
    code, out = run(p)
    assert code == 0, out
    warn_lines = [ln for ln in out.splitlines() if ln.startswith("warning:")]
    assert len(warn_lines) == 1, out
    assert "api" in warn_lines[0] and "/robots.txt" in warn_lines[0] and "Render" in warn_lines[0]


def test_render_robots_txt_notes_wrapped_and_qualified():
    readme = Path(__file__).resolve().parents[2] / "deploy" / "docker" / "README.md"
    robots_lines = [ln for ln in readme.read_text(encoding="utf-8").splitlines() if "/robots.txt" in ln]
    assert len(robots_lines) == 1
    assert len(robots_lines[0]) <= 120 and "(step 2)" not in robots_lines[0] and "k8s" not in robots_lines[0]
    doc = C.render_robots_warnings.__doc__ or ""
    assert "spun down" in doc and "broken" in doc
