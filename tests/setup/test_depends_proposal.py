"""Item 3: the Docker draft's `depends_on` never proposes a cycle (`init_docker.filter_depends_on`, used by `discover()`)."""
from __future__ import annotations

from tests.setup import test_init_docker as T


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
