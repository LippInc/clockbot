"""ProcessDriver with a fake `connect`: nothing listens, nothing is started."""
from __future__ import annotations

import socket

import pytest

from clockbot.drivers.base import DriverError, DriverRefused
from clockbot.drivers.process import REFUSED, ProcessDriver, tcp_connect
from clockbot.opsapi.preconditions import MET, NOT_MET
from clockbot.profile.schema import Action

from .fakes import FakeClock, Svc

SVC = Svc(kind="process", port=8080)


class Connect:
    def __init__(self, up=True):
        self.up, self.calls = up, []

    def __call__(self, host, port, timeout_s):
        self.calls.append((host, port, timeout_s))
        return self.up


def driver(up=True):
    c = Connect(up)
    return ProcessDriver(connect=c, clock=FakeClock()), c


async def test_resolve_when_something_answers():
    d, c = driver(True)
    assert await d.resolve(SVC) == "127.0.0.1:8080"
    assert c.calls == [("127.0.0.1", 8080, 2.0)]


async def test_resolve_when_nothing_answers_names_the_port_and_the_wait():
    d, _ = driver(False)
    with pytest.raises(DriverError, match=r"nothing accepts TCP on 127\.0\.0\.1:8080 within 2 s"):
        await d.resolve(SVC)


async def test_state_is_running_one_or_zero_from_the_same_connect():
    assert await driver(True)[0].state(SVC) == {"running": 1}
    assert await driver(False)[0].state(SVC) == {"running": 0}


@pytest.mark.parametrize("verb", ["restart", "rollback", "scale", "set_switch", "compress_logs", "run_action", "page"])
async def test_every_verb_is_refused_with_the_reason(verb):
    d, c = driver(True)
    with pytest.raises(DriverRefused) as err:
        d.steps(verb, "127.0.0.1:8080", {})
    assert REFUSED in str(err.value) and verb in str(err.value)
    assert REFUSED == "a bare process is fixed only through the actions you declare for it (run_action)"
    assert c.calls == []


@pytest.mark.parametrize("port", [0, 65536, -1, "80", None, True])
async def test_a_port_outside_the_contract_is_refused_by_name(port):
    d, c = driver(True)
    with pytest.raises(DriverError, match="from 1 to 65535"):
        await d.resolve(Svc(kind="process", port=port))
    assert c.calls == []


async def test_another_platform_kind_is_refused():
    with pytest.raises(DriverError, match="process"):
        await driver()[0].state(Svc(kind="systemd", unit="x.service"))


def action(*targets):
    return Action.model_validate({"verb": "run_action", "targets": list(targets), "argv": ["/bin/true"]})


async def test_check_the_port_answers_or_not():
    services = {"app": SVC, "other": Svc(kind="systemd", unit="x.service")}
    got = await driver(True)[0].check(action("app", "other"), services)
    assert [(c.name, c.state) for c in got] == [("app: port 8080 answers", MET)]
    bad = await driver(False)[0].check(action("app"), services)
    assert [c.state for c in bad] == [NOT_MET] and "within 2 s" in bad[0].detail


async def test_the_default_connect_sees_a_real_listener_and_a_closed_port():
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        assert tcp_connect("127.0.0.1", port, 2.0) is True
    assert tcp_connect("127.0.0.1", port, 2.0) is False  # closed again
