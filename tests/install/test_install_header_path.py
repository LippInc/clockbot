"""Install polish F7: compose.yml's header said `init --out deploy/docker/clockbot.yaml`; init writes there by default."""
from __future__ import annotations

from pathlib import Path

from clockbot.setup import init_docker

COMPOSE = Path(__file__).resolve().parents[2] / "deploy" / "docker" / "compose.yml"


def header() -> str:
    """The comment block at the top of the file, up to the first line that is not a comment."""
    out = []
    for line in COMPOSE.read_text(encoding="utf-8").splitlines():
        if not line.startswith("#"):
            break
        out.append(line)
    return chr(10).join(out)


def test_f7_the_header_names_the_path_init_writes_by_default():
    assert init_docker.DOCKER_FILE == "deploy/docker/clockbot.yaml"
    h = header()
    assert f"init --out {init_docker.DOCKER_FILE}" not in h, "the header still tells the owner to pass init's default as --out"
    assert "init --app" in h and init_docker.DOCKER_FILE in h
