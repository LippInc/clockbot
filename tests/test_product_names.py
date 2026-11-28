"""Product code must not carry this sandbox's names: every occurrence is pinned so counts can only shrink.

Scans every .py / .html / .js / .css file under clockbot/ (skipping any sandbox/,
harness/, tests/, tools/ or docs/ directory) for these names, case-insensitive:
shop, shop-blue, shop-green, shop_blue, shop_green, payments, degraded_mode,
recommendations, checkout, switch_back, toxiproxy, active_color, blue, green.
Clockbot must stay pluggable into any app, so its code may hardcode neither the
demo shop's name nor its words.

Matching is whole-word: a match must not continue into [A-Za-z0-9_-] on either
side, so a hyphen or underscore joins into one compound word — "shop-blue"
counts once as "shop-blue", not also as "shop" or "blue", and "checkout_p95_s"
is not the word "checkout" while the route string "/checkout" is.

tests/product_names_allowlist.json pins today's count per (file, name), written
by `python tests/test_product_names.py --write-allowlist`. The test fails when
a count grows or a new (file, name) pair appears (a sandbox name must not enter
product code), and equally when a count drops below its entry: the list is
tightened in the same commit that removes a name, so it can only shrink.

When CLOCKBOT_HOLDOUT_NAMES_FILE names a file, each non-blank line is one
held-out app name (an app outside this repo) that gets zero tolerance in
product code; unset, that check skips for the run.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PRODUCT = REPO / "clockbot"
ALLOWLIST = Path(__file__).resolve().parent / "product_names_allowlist.json"
EXTENSIONS = (".py", ".html", ".js", ".css")
EXCLUDED_DIRS = {"sandbox", "harness", "tests", "tools", "docs"}

NAMES = (
    "shop", "shop-blue", "shop-green", "shop_blue", "shop_green", "payments",
    "degraded_mode", "recommendations", "checkout", "switch_back", "toxiproxy",
    "active_color", "blue", "green",
)


def product_files() -> list[tuple[str, Path]]:
    out = []
    for path in sorted(PRODUCT.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in EXTENSIONS:
            continue
        parts = path.relative_to(PRODUCT).parts
        if any(part in EXCLUDED_DIRS for part in parts[:-1]):
            continue
        out.append((path.relative_to(REPO).as_posix(), path))
    return out


def pattern_for(name: str) -> re.Pattern:
    return re.compile(
        "(?<![A-Za-z0-9_-])" + re.escape(name) + "(?![A-Za-z0-9_-])",
        re.IGNORECASE,
    )


def scan(names: tuple[str, ...] | list[str]):
    """((file, name) -> count, (file, name) -> [line numbers], files scanned)."""
    patterns = [(name, pattern_for(name)) for name in names]
    counts: dict[tuple[str, str], int] = {}
    lines: dict[tuple[str, str], list[int]] = {}
    files = product_files()
    for rel, path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as err:
            raise RuntimeError(
                f"{rel}: product files must be UTF-8 for the name scan ({err})"
            ) from err
        for lineno, line in enumerate(text.splitlines(), 1):
            for name, pat in patterns:
                found = len(pat.findall(line))
                if found:
                    key = (rel, name)
                    counts[key] = counts.get(key, 0) + found
                    lines.setdefault(key, []).append(lineno)
    return counts, {k: sorted(set(v)) for k, v in lines.items()}, len(files)


def _lines_suffix(line_numbers: list[int]) -> str:
    shown = line_numbers[:8]
    more = len(line_numbers) - len(shown)
    return f" (line {', '.join(str(n) for n in shown)}{f'; +{more} more' if more else ''})"


def test_product_name_counts_match_the_allowlist():
    counts, lines, _ = scan(NAMES)
    allow: dict = json.loads(ALLOWLIST.read_text(encoding="utf-8"))
    pinned = {(f, n): c for f, ns in allow.items() for n, c in ns.items()}

    grew, shrank = [], []
    for rel, name in sorted(set(counts) | set(pinned)):
        today = counts.get((rel, name), 0)
        limit = pinned.get((rel, name), 0)
        where = f'{rel}: "{name}" today {today}, allowlist {limit}'
        if (rel, name) in lines:
            where += _lines_suffix(lines[(rel, name)])
        if today > limit:
            grew.append(where)
        elif today < limit:
            shrank.append(where)

    problems = []
    if grew:
        problems.append(
            "a sandbox name entered or grew in product code — Clockbot must not hardcode the demo "
            "shop's names:\n    " + "\n    ".join(grew)
        )
    if shrank:
        problems.append(
            "a count dropped below its allowlist entry — tighten the allowlist in the same commit "
            "that removes a name (python tests/test_product_names.py --write-allowlist):\n    "
            + "\n    ".join(shrank)
        )
    assert not problems, "\n".join(problems)


def test_holdout_names_never_appear_in_product_code():
    env_file = os.environ.get("CLOCKBOT_HOLDOUT_NAMES_FILE")
    if not env_file:
        pytest.skip(
            "CLOCKBOT_HOLDOUT_NAMES_FILE is not set: no held-out app names to check this run"
        )
    names = [
        line.strip()
        for line in Path(env_file).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    counts, lines, _ = scan(names)
    problems = [
        f'{rel}: "{name}"{_lines_suffix(lines[(rel, name)])}'
        for rel, name in sorted(counts)
    ]
    assert not problems, (
        "held-out app names must never appear in product code — these names belong to apps "
        "outside this repo:\n    " + "\n    ".join(problems)
    )


def main(argv: list[str]) -> int:
    if "--write-allowlist" in argv:
        counts, _, n_files = scan(NAMES)
        if ALLOWLIST.exists():  # shrink-only: a rewrite may never raise a count or add a pair
            old = json.loads(ALLOWLIST.read_text(encoding="utf-8"))
            pinned = {(f, n): c for f, ns in old.items() for n, c in ns.items()}
            grew = [f'{rel}: "{name}" today {c}, allowlist {pinned.get((rel, name), 0)}'
                    for (rel, name), c in sorted(counts.items()) if c > pinned.get((rel, name), 0)]
            if grew:
                print("refused: the allowlist can only shrink, and these would grow (take the names out of "
                      "product code instead):\n    " + "\n    ".join(grew))
                return 1
        nested = {}
        for (rel, name), count in counts.items():
            nested.setdefault(rel, {})[name] = count
        ALLOWLIST.write_text(
            json.dumps(nested, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        print(f"wrote {ALLOWLIST}: {len(counts)} file/name pairs over {n_files} files")
        return 0
    print("usage: python tests/test_product_names.py --write-allowlist")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
