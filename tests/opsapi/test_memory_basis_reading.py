"""The ops API's reading answer carries the basis of a no-limit memory ratio, and only when the Value has one."""
from clockbot.opsapi.agentview import value_dict
from clockbot.readings.value import ok

BASIS = "of the host's memory: the service has no memory limit"


def test_the_answer_of_a_value_with_a_basis_carries_it():
    got = value_dict(ok("web.memory_ratio", 0.92, "runtime", 1000.0, basis=BASIS), "web.memory_ratio")
    assert got["value"] == 0.92 and got["basis"] == BASIS


def test_the_answer_of_a_value_without_one_has_no_basis_key():
    assert "basis" not in value_dict(ok("web.memory_ratio", 0.5, "runtime", 1000.0), "web.memory_ratio")
