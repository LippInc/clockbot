"""A memory reading of a service with no memory limit names its basis on the Value itself (the driver says
`memory_ratio_of: host`); a reading against the service's own limit names none."""
from clockbot.readings import OK, runtime_readings

BASIS = "of the host's memory: the service has no memory limit"
STATE = {"running": True, "starts_10m": 0, "oom": False, "memory_ratio": 0.92, "last_change_at": 900.0}


class StateDriver:
    def __init__(self, state):
        self._state = state

    def state(self, service):
        return self._state


async def memory_of(state):
    values = await runtime_readings("web", StateDriver(state), 1000.0)
    return {v.name: v for v in values}["web.memory_ratio"]


async def test_a_memory_ratio_of_the_host_says_so_on_the_value():
    v = await memory_of({**STATE, "memory_ratio_of": "host"})
    assert v.state == OK and v.value == 0.92 and v.basis == BASIS


async def test_a_memory_ratio_of_the_services_own_limit_names_no_basis():
    assert (await memory_of(STATE)).basis is None


async def test_only_the_memory_ratio_carries_the_basis():
    values = await runtime_readings("web", StateDriver({**STATE, "memory_ratio_of": "host"}), 1000.0)
    assert [v.name for v in values if v.basis] == ["web.memory_ratio"]
