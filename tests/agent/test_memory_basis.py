"""What the agent is shown for a memory ratio of a service with no memory limit: the number and its basis, in the
reading line the model reads and in the report's leak note."""
from clockbot.agent import report as rep
from clockbot.agent.collector import reading_line

from .test_agent_fixes import build, memory_item, restart_events

BASIS = "of the host's memory: the service has no memory limit"


def test_the_reading_line_of_a_no_limit_service_names_the_basis():
    text, value = reading_line("web.memory_ratio", {"state": "ok", "value": 0.92, "basis": BASIS})
    assert value == 0.92 and text == f"web.memory_ratio 0.92 ({BASIS})"


def test_the_reading_line_of_a_service_with_a_limit_is_the_bare_number():
    assert reading_line("web.memory_ratio", {"state": "ok", "value": 0.92}) == ("web.memory_ratio 0.92", 0.92)


def host_item(svc, ratio):
    item = memory_item(svc, ratio)
    text = f"{svc}.memory_ratio {ratio} ({BASIS})"
    item["text"] = text
    item["data"]["lines"][0]["text"] = text
    return item


def test_the_leak_note_names_the_basis_of_a_no_limit_service():
    r = build(restart_events(([host_item("shop-blue", 0.40)], [host_item("shop-blue", 0.88)])))
    assert "does not fix a leak" in r.restart_note
    assert f"shop-blue.memory_ratio ({BASIS}) went from 40% to 88%" in r.restart_note


def test_the_leak_note_of_a_service_with_a_limit_says_no_basis():
    r = build(restart_events(([memory_item("shop-blue", 0.40)], [memory_item("shop-blue", 0.88)])))
    assert "shop-blue.memory_ratio went from 40% to 88%" in r.restart_note and "host" not in r.restart_note
