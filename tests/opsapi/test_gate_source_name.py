"""P-R5: the `runbook_allows` check names the source that sent the alert (`am`, `builtin`, ...), not always
"alertmanager". The legacy book (today's Alertmanager-only route) keeps its own name."""
from clockbot.alerts.book import AlertBook as FileAlertBook
from clockbot.alerts.record import Alert
from clockbot.opsapi.oplog import AlertBook

from .test_registry_unit import PROFILE, world

T = 1_800_000_000.0
BUILTIN = "    - {id: builtin, kind: builtin, rules: on}\n"
TWO_SOURCES = PROFILE.replace("  sources:\n", "  sources:\n" + BUILTIN, 1)


def book_with(source: str, service: str = "api", name: str = "Slow") -> FileAlertBook:
    book = FileAlertBook()
    book.ingest([Alert(id=f"{source}:f1@{T:.3f}", source=source, name=name, status="firing", severity="",
                       fingerprint="f1", service=service, starts_at=T, ends_at=None, labels={}, annotations={})], T)
    return book


def gate(w, action, book):
    return w.registry.gate(w.registry.get(action), {}, book, T)


def test_a_released_action_names_the_source_that_sent_the_alert(tmp_path):
    w = world(tmp_path / "a", TWO_SOURCES)
    met = gate(w, "restart_api", book_with("am"))
    assert met.state == "met" and met.source == "am+setup file"
    met = gate(w, "restart_api", book_with("builtin"))
    assert met.state == "met" and met.source == "builtin+setup file"


def test_an_alert_that_releases_nothing_still_names_its_source(tmp_path):
    w = world(tmp_path / "b", TWO_SOURCES)
    no = gate(w, "squeeze", book_with("builtin"))     # squeeze acts on db: an alert on api does not release it
    assert no.state == "not_met" and no.source == "builtin+setup file"


def test_with_no_alert_at_all_the_check_names_no_source(tmp_path):
    w = world(tmp_path / "c", TWO_SOURCES)
    none = gate(w, "restart_api", FileAlertBook())
    assert none.state == "not_met" and none.source == "alert book" and "alertmanager" not in none.source


def test_known_bad_the_legacy_book_is_alertmanagers_and_keeps_its_name(tmp_path):
    w = world(tmp_path / "d")
    book = AlertBook(w.clock)
    book.ingest({"alerts": [{"status": "firing", "fingerprint": "f1", "labels": {"alertname": "Slow", "app_part": "api"}}]})
    got = w.registry.gate(w.registry.get("restart_api"), {}, book)
    assert got.state == "met" and got.source == "alertmanager+setup file"


def test_a_setup_test_alert_alone_leaves_the_source_a_word_not_an_empty_name(tmp_path):
    from clockbot.alerts import testalert
    w = world(tmp_path / "e", TWO_SOURCES)
    book = FileAlertBook()
    book.ingest([testalert.make("api", T)], T)
    got = gate(w, "restart_api", book)
    assert got.state == "not_met" and "a setup test alert" in got.detail and got.source == "alert book"
