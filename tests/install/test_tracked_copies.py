"""Everything an install or a build copies out of this repo must be tracked by git.

A COPY source that no commit holds (a leftover scratch file, a generated file) ships content
nobody reviewed and breaks on a fresh clone. This covers every Dockerfile in the repo and the
paths the host install's tar takes (`deploy/host/install.sh`). The same property holds on the
live paths: `tools/install/host_live.sh` builds from a fresh clone.
"""
from __future__ import annotations

import fnmatch
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
INSTALL_SH = REPO / "deploy" / "host" / "install.sh"


def _tracked() -> set[str]:
    out = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=True)
    return set(out.stdout.splitlines())


def _is_tracked(src: str, tracked: set[str]) -> bool:
    """A file source must itself be tracked; a folder source must hold at least one tracked file;
    a wildcard source must match at least one tracked path."""
    if any(c in src for c in "*?["):
        return any(fnmatch.fnmatch(t, src) for t in tracked)
    return src in tracked or any(t.startswith(src + "/") for t in tracked)


def _copy_sources(text: str) -> list[tuple[int, str]]:
    """(line number, source) for every COPY whose source comes from the build context."""
    sources: list[tuple[int, str]] = []
    for n, line in enumerate(text.replace("\\\n", " ").splitlines(), start=1):
        parts = line.strip().split()
        if not parts or parts[0] != "COPY":
            continue
        if line.strip().startswith("COPY ["):
            raise AssertionError(f"Dockerfile line {n}: JSON COPY form is not covered by this test")
        if any(p.startswith("--from=") for p in parts):
            continue  # the source is an earlier build stage, not this repo
        toks = [p for p in parts[1:] if not p.startswith("--")]
        if len(toks) < 2:
            raise AssertionError(f"Dockerfile line {n}: COPY without a source and a dest: {line.strip()!r}")
        sources.extend((n, s) for s in toks[:-1])
    return sources


def _tar_items(text: str) -> list[str]:
    """The paths a `tar -cf - ...` line in install.sh packs, from the repo side."""
    items: list[str] = []
    for m in re.finditer(r"\btar\b[^\n]*-cf\s+-\s+([^)|]+)", text):
        items.extend(tok for tok in m.group(1).split() if not tok.startswith("-"))
    return items


def test_every_dockerfile_copy_source_and_install_tar_path_is_tracked():
    tracked = _tracked()
    problems: list[str] = []

    dockerfiles = sorted(rel for rel in tracked if Path(rel).name.startswith("Dockerfile"))
    assert dockerfiles, "no tracked Dockerfile found: the scan sees nothing, so it proves nothing"
    for rel in dockerfiles:
        for n, src in _copy_sources((REPO / rel).read_text(encoding="utf-8")):
            if not _is_tracked(src, tracked):
                problems.append(f"{rel}:{n}: COPY source {src!r} is not tracked by git")

    items = _tar_items(INSTALL_SH.read_text(encoding="utf-8"))
    assert items, "install.sh has no `tar -cf - <paths>` line: the scan sees nothing, so it proves nothing"
    for src in items:
        if not _is_tracked(src, tracked):
            problems.append(f"deploy/host/install.sh: the tar takes untracked path {src!r}")

    assert problems == [], "untracked copy sources:\n" + "\n".join(problems)
