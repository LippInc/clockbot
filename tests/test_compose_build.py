"""Clockbot's own image is built by exactly one service.

Every Python service runs the same image, clockbot-py:dev. When each of them also carries
`build: .`, Docker Compose 2.40 (Ubuntu's docker-compose-v2 package, containerd image store)
builds them all at once and every build but one fails with 'image "...clockbot-py:dev":
already exists', so a fresh `docker compose up` on a plain Linux host stops before any
container starts (seen on a fresh Ubuntu 26.04 server, 2026-11-28; Compose v5 on Docker
Desktop builds once and hid it). So: one service holds `build: .` and has no profile (a plain
`docker compose up` always builds it), and every other service on that image says
`pull_policy: never`, so Compose never tries to pull a tag that exists only locally.

build_problems() returns every broken rule as text; the real file must give none, and each
planted break below must be caught.
"""
import copy
from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parents[1] / "docker-compose.yml"
IMAGE = "clockbot-py:dev"


def load():
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def build_problems(doc) -> list[str]:
    problems = []
    on_image = {name: svc for name, svc in (doc.get("services") or {}).items()
                if (svc or {}).get("image") == IMAGE}
    if not on_image:
        return [f"no service runs {IMAGE}"]
    builders = sorted(n for n, s in on_image.items() if "build" in s)
    if len(builders) != 1:
        problems.append(f"{len(builders)} services build {IMAGE} ({', '.join(builders) or 'none'}); "
                        "exactly one may")
    for name in builders:
        if on_image[name].get("profiles"):
            problems.append(f"{name} builds {IMAGE} but sits in profiles "
                            f"{on_image[name]['profiles']}, so a plain `docker compose up` "
                            "would not build it")
    for name, svc in sorted(on_image.items()):
        if name not in builders and svc.get("pull_policy") != "never":
            problems.append(f"{name} runs {IMAGE} without pull_policy: never "
                            "(Compose would try to pull a local-only tag)")
    return problems


def test_real_compose_builds_the_image_once():
    assert build_problems(load()) == []


def test_planted_breaks_are_caught():
    real = load()
    builder = next(n for n, s in real["services"].items()
                   if s.get("image") == IMAGE and "build" in s)
    other = next(n for n, s in real["services"].items()
                 if s.get("image") == IMAGE and "build" not in s)

    every = copy.deepcopy(real)  # the old layout: build on every service
    for svc in every["services"].values():
        if svc.get("image") == IMAGE:
            svc["build"] = "."
    assert any("services build" in p for p in build_problems(every))

    none = copy.deepcopy(real)
    del none["services"][builder]["build"]
    assert any("0 services build" in p for p in build_problems(none))

    profiled = copy.deepcopy(real)
    profiled["services"][builder]["profiles"] = ["eval"]
    assert any("sits in profiles" in p for p in build_problems(profiled))

    pulls = copy.deepcopy(real)
    del pulls["services"][other]["pull_policy"]
    assert any(f"{other} runs" in p for p in build_problems(pulls))
