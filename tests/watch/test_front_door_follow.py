"""The drill-2 miss, end to end with the real rule code: the public front door answers 301 to a https address that
does not work. The service's own health URL stays fine, so only a front-door reading can see it.

The rig is the watcher test's own (virtual-time loop, real ReadingsSource, real rules, fake intake); only the
transport is wrapped, so the front door's host answers the way a site does after its `url` changed to https."""
from __future__ import annotations

import httpx

from tests.watch.test_watcher import doc, play, refused_error

FRONT = "shop.example.com"
IMPACT = '{reading: front_door, op: "==", value: 1}'


def file(follow: bool) -> str:
    probe = (f"front_door: {{probe: 'http://{FRONT}/', samples: 2, fail_min: 2, "
             f"label: 'the site as a customer reaches it'" + (", follow: true}" if follow else "}"))
    return doc(impact=IMPACT) + "readings:\n  " + probe + "\n"


def front_door_301_to_dead_https(monkeypatch, asked):
    """Wrap the rig's transport: the front door's host answers http with 301 to https, and https is refused."""
    real = httpx.MockTransport

    def wrapped(handler):
        async def h(request):
            if request.url.host == FRONT:
                asked.append(str(request.url))
                if request.url.scheme == "https":
                    refused_error(request)
                return httpx.Response(301, headers={"Location": f"https://{FRONT}/"})
            return await handler(request)
        return real(h)

    monkeypatch.setattr(httpx, "MockTransport", wrapped)


def test_a_front_door_that_301s_to_a_dead_https_address_raises_customer_check_failing_with_follow(tmp_path, monkeypatch):
    asked: list = []
    front_door_301_to_dead_https(monkeypatch, asked)
    # for_s is 60: the line is violated from the first tick and held 60 s; the run is 200 s
    rig = play(tmp_path, monkeypatch, file(follow=True), duration=200)
    assert rig.intake.changes() == [("CustomerCheckFailing", "firing")], rig.intake.changes()
    assert any(u.startswith("https://") for u in asked), "the follow never took the redirect"


def test_known_bad_the_same_file_without_follow_raises_nothing(tmp_path, monkeypatch):
    # The drill-2 miss: 301 is up (200-399), the service's own health URL is fine, no incident.
    asked: list = []
    front_door_301_to_dead_https(monkeypatch, asked)
    rig = play(tmp_path, monkeypatch, file(follow=False), duration=200)
    assert rig.intake.changes() == []
    assert not any(u.startswith("https://") for u in asked)
