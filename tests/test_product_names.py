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

tests/product_names_allowlist/ pins today's count per (file, name) in four files, one per
part-7 lane (agent-a.json, agent-b.json, agent-c.json, opsapi.json), so parallel lanes never
edit the same file; each product file is pinned in exactly one of them, the lane that owns it
(LANE_OWNERS below). The folder is written by
`python tests/test_product_names.py --write-allowlist`. The test fails when
a count grows or a new (file, name) pair appears (a sandbox name must not enter
product code), and equally when a count drops below its entry: the list is
tightened in the same commit that removes a name, so it can only shrink.

One narrow exclusion exists: agent-c.json may hold an "_exclusions" list of
{"file", "table", "reason"} entries. Each one removes exactly the words inside that one table
literal (a module-level assignment found by parsing the module with ast, never by line number)
from the scan of that file; a table that does not exist fails loudly. The holdout check below
ignores exclusions.

When CLOCKBOT_HOLDOUT_NAMES_FILE names a file, each non-blank line is one
held-out app name (an app outside this repo) that gets zero tolerance in
product code; unset, that check skips for the run.
"""
from __future__ import annotations

import ast
import bisect
import json
import os
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PRODUCT = REPO / "clockbot"
ALLOWLIST = Path(__file__).resolve().parent / "product_names_allowlist"  # a folder of lane files
LANE_FILES = ("agent-a.json", "agent-b.json", "agent-c.json", "opsapi.json")
EXCLUSIONS_KEY = "_exclusions"
EXCLUSIONS_FILE = "agent-c.json"  # the only lane file that may hold exclusions
EXCLUSION_FIELDS = {"file", "table", "reason"}
EXTENSIONS = (".py", ".html", ".js", ".css")
EXCLUDED_DIRS = {"sandbox", "harness", "tests", "tools", "docs"}

# Part 7 ownership (design map section 3): which lane file pins which product file.
# audit.py is lane H's file, but its entries sit in agent-a.json (H only rewords a comment there).
LANE_OWNERS = {
    "agent-a.json": [
        "clockbot/agent/" + n + ".py" for n in
        ("appview", "opsclient", "collector", "rules", "verifier", "incident", "server", "__main__",
         "audit", "smoke")
    ],  # (clockbot/runbooks.py was A's too; part 2's legacy lane deleted it)
    "agent-b.json": ["clockbot/agent/" + n + ".py" for n in ("brain", "prompt", "basis")],
    "agent-c.json": [
        "clockbot/agent/report.py", "clockbot/agent/cause.py", "clockbot/oncall.py",
        "clockbot/dashboard/*", "clockbot/intake/*",
    ],
    "opsapi.json": ["clockbot/opsapi/*"],
}

NAMES = (
    "shop", "shop-blue", "shop-green", "shop_blue", "shop_green", "payments",
    "degraded_mode", "recommendations", "checkout", "switch_back", "toxiproxy",
    "active_color", "blue", "green",
)

_NEWLINE = re.compile(r"\r\n|\r|\n")


class AllowlistError(Exception):
    """The allowlist folder or an exclusion in it is malformed; never silently ignored."""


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


def lane_for(rel: str) -> str | None:
    """The lane file that owns product file `rel`, or None when no lane does."""
    for lane, patterns in LANE_OWNERS.items():
        for pat in patterns:
            if pat.endswith("/*"):
                if rel.startswith(pat[:-1]):
                    return lane
            elif rel == pat:
                return lane
    return None


def load_allowlist(directory: Path | None = None):
    """(pinned {(file, name): count}, owner {file: lane file}, exclusions [dict]) from the folder.

    Raises AllowlistError when the folder is not exactly the four lane files, when a product file
    is pinned in two lane files, or when an exclusion is malformed or sits outside agent-c.json.
    """
    directory = Path(ALLOWLIST if directory is None else directory)
    if not directory.is_dir():
        raise AllowlistError(f"{directory} is not a folder (the allowlist is one file per lane)")
    present = sorted(p.name for p in directory.iterdir())
    if present != sorted(LANE_FILES):
        raise AllowlistError(f"{directory} must hold exactly {sorted(LANE_FILES)}, found {present}")
    pinned: dict[tuple[str, str], int] = {}
    owner: dict[str, str] = {}
    exclusions: list[dict] = []
    for lane in LANE_FILES:
        data = json.loads((directory / lane).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise AllowlistError(f"{lane}: must be a JSON object")
        for key, value in data.items():
            if key == EXCLUSIONS_KEY:
                if lane != EXCLUSIONS_FILE:
                    raise AllowlistError(f"{lane}: exclusions are only allowed in {EXCLUSIONS_FILE}")
                for entry in value:
                    if not isinstance(entry, dict) or set(entry) != EXCLUSION_FIELDS or not all(
                        isinstance(v, str) and v.strip() for v in entry.values()
                    ):
                        raise AllowlistError(
                            f"{lane}: an exclusion needs exactly non-empty {sorted(EXCLUSION_FIELDS)}: {entry!r}"
                        )
                    exclusions.append(entry)
                continue
            if key in owner:
                raise AllowlistError(
                    f"{key} is pinned in both {owner[key]} and {lane}: one lane file per product file"
                )
            owner[key] = lane
            for name, count in value.items():
                pinned[(key, name)] = count
    return pinned, owner, exclusions


def _table_span(rel: str, text: str, table: str) -> tuple[int, int]:
    """(start, end) character offsets of the literal assigned to module-level `table`, from the AST."""
    try:
        tree = ast.parse(text)
    except SyntaxError as err:
        raise AllowlistError(f"exclusion for {rel}: the module does not parse ({err})") from err
    found = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target.id]
        else:
            continue
        if table in targets and node.value is not None:
            found.append(node.value)
    if not found:
        raise AllowlistError(
            f"exclusion names table {table!r} but {rel} has no module-level assignment to it"
        )
    if len(found) > 1:
        raise AllowlistError(f"exclusion names table {table!r} but {rel} assigns it {len(found)} times")
    value = found[0]
    if not isinstance(value, (ast.Dict, ast.Set, ast.List, ast.Tuple)):
        raise AllowlistError(
            f"exclusion names table {table!r} in {rel}, but it is not a dict/set/list/tuple literal"
        )
    starts = [0] + [m.end() for m in _NEWLINE.finditer(text)]

    def offset(lineno: int, col_bytes: int) -> int:
        base = starts[lineno - 1]
        line = _NEWLINE.split(text[base:], 1)[0]
        return base + len(line.encode("utf-8")[:col_bytes].decode("utf-8", "ignore"))

    return offset(value.lineno, value.col_offset), offset(value.end_lineno, value.end_col_offset)


def scan(names: tuple[str, ...] | list[str], exclusions: list[dict] | tuple = ()):
    """((file, name) -> count, (file, name) -> [line numbers], files scanned).

    `exclusions` ({file, table, reason} dicts) drop the words inside each named table literal.
    """
    patterns = [(name, pattern_for(name)) for name in names]
    counts: dict[tuple[str, str], int] = {}
    lines: dict[tuple[str, str], list[int]] = {}
    files = product_files()
    by_file: dict[str, list[str]] = {}
    for ex in exclusions:
        by_file.setdefault(ex["file"], []).append(ex["table"])
    for missing in sorted(set(by_file) - {rel for rel, _ in files}):
        raise AllowlistError(f"exclusion names file {missing}, which is not a scanned product file")
    for rel, path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as err:
            raise RuntimeError(
                f"{rel}: product files must be UTF-8 for the name scan ({err})"
            ) from err
        spans = [_table_span(rel, text, table) for table in by_file.get(rel, [])]
        line_starts = [0] + [m.end() for m in _NEWLINE.finditer(text)]
        for name, pat in patterns:
            for m in pat.finditer(text):
                if any(a <= m.start() < b for a, b in spans):
                    continue
                key = (rel, name)
                counts[key] = counts.get(key, 0) + 1
                lines.setdefault(key, []).append(bisect.bisect_right(line_starts, m.start()))
    return counts, {k: sorted(set(v)) for k, v in lines.items()}, len(files)


def _lines_suffix(line_numbers: list[int]) -> str:
    shown = line_numbers[:8]
    more = len(line_numbers) - len(shown)
    return f" (line {', '.join(str(n) for n in shown)}{f'; +{more} more' if more else ''})"


def compare(counts, lines, pinned) -> list[str]:
    """The problems (empty when none) between today's counts and the pinned counts."""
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
    return problems


def test_product_name_counts_match_the_allowlist():
    pinned, _, exclusions = load_allowlist()
    counts, lines, _ = scan(NAMES, exclusions)
    problems = compare(counts, lines, pinned)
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
    counts, lines, _ = scan(names)  # no exclusions: a held-out name is zero tolerance everywhere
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
        old_pinned, old_owner, exclusions = {}, {}, []
        had_list = ALLOWLIST.exists()
        if had_list:  # shrink-only: a rewrite may never raise a count or add a pair
            old_pinned, old_owner, exclusions = load_allowlist()
        counts, _, n_files = scan(NAMES, exclusions)
        grew = [f'{rel}: "{name}" today {c}, allowlist {old_pinned.get((rel, name), 0)}'
                for (rel, name), c in sorted(counts.items())
                if had_list and c > old_pinned.get((rel, name), 0)]
        if grew:
            print("refused: the allowlist can only shrink, and these would grow (take the names out of "
                  "product code instead):\n    " + "\n    ".join(grew))
            return 1
        lanes: dict[str, dict] = {lane: {} for lane in LANE_FILES}
        for (rel, name), count in sorted(counts.items()):
            lane = old_owner.get(rel) or lane_for(rel)
            if lane is None:
                print(f"refused: {rel} belongs to no lane (see LANE_OWNERS); add it there first")
                return 1
            lanes[lane].setdefault(rel, {})[name] = count
        ALLOWLIST.mkdir(parents=True, exist_ok=True)
        for lane, nested in lanes.items():
            if lane == EXCLUSIONS_FILE and exclusions:
                nested = {**nested, EXCLUSIONS_KEY: exclusions}
            (ALLOWLIST / lane).write_text(
                json.dumps(nested, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        print(f"wrote {ALLOWLIST}: {len(counts)} file/name pairs over {n_files} files "
              f"in {len(LANE_FILES)} lane files")
        return 0
    print("usage: python tests/test_product_names.py --write-allowlist")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
