"""Item 3: setup dependency proposals for Docker (compose + inspect) and host (systemd unit properties)."""
from __future__ import annotations

import json
from pathlib import Path

import yaml

from clockbot.setup import init_docker as I
from tests.setup import test_init_docker as T

FIX = Path(__file__).resolve().parent / "fixtures"


def test_compose_fixture_proposes_list_and_map_depends_on_and_filters_health_and_undrafted():
    doc = yaml.safe_load((FIX / "depends-compose.yml").read_text(encoding="utf-8"))
    # web, api, db have health URLs; cache has no health URL; ghost is not drafted
    got = I.compose_depends_on(doc["services"], has_health={"web", "api", "db"})
    assert got == {"web": ["api"], "api": ["db"], "db": [], "cache": []}


def test_compose_depends_on_never_proposes_a_cycle():
    services = {
        "web": {"depends_on": {"api": {"condition": "service_healthy"}}},
        "api": {"depends_on": ["db"]},
        "db": {"depends_on": ["web"]},
    }
    got = I.compose_depends_on(services, has_health={"web", "api", "db"})
    # Must break the cycle (web -> api -> db, dropping db -> web)
    assert got["web"] == ["api"] and got["api"] == ["db"] and got["db"] == []


def test_docker_discover_never_proposes_a_cycle(tmp_path):
    from clockbot.profile import load
    cs = [
        T.mk("a-1", "web", exposed=[8000], published={8000: 8080}, depends="api:service_started:true"),
        T.mk("a-2", "api", exposed=[8001], published={8001: 8081}, depends="web:service_started:true"),
    ]
    f = T.Fetch({"http://127.0.0.1:8080/health": 200, "http://127.0.0.1:8081/health": 200})
    code, text, said, *_ = T.run_init(tmp_path, cs, fetch=f)
    assert code == 0
    prof = load(tmp_path / "clockbot.yaml")
    edges = [(src, dst) for src in ("web", "api") for dst in prof.services[src].depends_on]
    assert len(edges) == 1 and edges[0] in {("web", "api"), ("api", "web")}


def test_host_systemd_proposes_from_requires_and_bindsto_only_and_filters_health_and_undrafted():
    props = json.loads((FIX / "systemd-props.json").read_text(encoding="utf-8"))
    calls = []

    def fake_run(argv):
        calls.append(list(argv))
        if argv[:2] == ["systemctl", "show"]:
            unit = argv[2]
            return (0, props[unit]) if unit in props else (1, "")
        return 1, ""

    units = {"web": "web.service", "api": "api.service", "db": "db.service", "cache": "cache.service"}
    got = I.systemd_depends_on(units, has_health={"web", "api", "db"}, run=fake_run)
    # web: Requires=api.service (kept), sysinit.target (not drafted -> left out),
    #      BindsTo=cache.service (no health -> left out), After=db.service (ignored), Wants=extra.service (ignored)
    # api: Requires=db.service (kept), Wants=web.service (ignored)
    assert got == {"web": ["api"], "api": ["db"], "db": [], "cache": []}
    assert all(c[:2] == ["systemctl", "show"] and "--property=Requires,BindsTo" in c for c in calls)


def test_host_systemd_never_proposes_a_cycle():
    props = {
        "web.service": "Requires=api.service\nBindsTo=\n",
        "api.service": "Requires=\nBindsTo=web.service\n",
    }

    def fake_run(argv):
        return 0, props.get(argv[2], "")

    got = I.systemd_depends_on({"web": "web.service", "api": "api.service"}, has_health={"web", "api"}, run=fake_run)
    assert got == {"web": ["api"], "api": []}
