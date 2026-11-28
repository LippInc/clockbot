"""The allowlist writer can only shrink the list: a rewrite that would raise a count or add a pair is refused."""
import json

import tests.test_product_names as names


def _pairs(path):
    return {(f, n): c for f, ns in json.loads(path.read_text(encoding="utf-8")).items() for n, c in ns.items()}


def test_a_rewrite_that_would_grow_a_count_is_refused_and_the_file_is_untouched(tmp_path, monkeypatch, capsys):
    counts, _, _ = names.scan(names.NAMES)
    (rel, name), count = next(iter(sorted(counts.items())))
    lower = {}
    for (f, n), c in counts.items():
        lower.setdefault(f, {})[n] = c
    lower[rel][name] = count - 1
    if lower[rel][name] == 0:
        del lower[rel][name]
    allow = tmp_path / "allow.json"
    allow.write_text(json.dumps(lower), encoding="utf-8")
    before = allow.read_text(encoding="utf-8")
    monkeypatch.setattr(names, "ALLOWLIST", allow)
    assert names.main(["--write-allowlist"]) == 1
    assert allow.read_text(encoding="utf-8") == before
    assert f'{rel}: "{name}"' in capsys.readouterr().out


def test_a_rewrite_that_only_shrinks_or_keeps_is_written(tmp_path, monkeypatch):
    counts, _, _ = names.scan(names.NAMES)
    higher = {}
    for (f, n), c in counts.items():
        higher.setdefault(f, {})[n] = c + 1
    allow = tmp_path / "allow.json"
    allow.write_text(json.dumps(higher), encoding="utf-8")
    monkeypatch.setattr(names, "ALLOWLIST", allow)
    assert names.main(["--write-allowlist"]) == 0
    assert _pairs(allow) == counts


def test_the_first_write_with_no_list_yet_is_allowed(tmp_path, monkeypatch):
    allow = tmp_path / "allow.json"
    monkeypatch.setattr(names, "ALLOWLIST", allow)
    assert names.main(["--write-allowlist"]) == 0
    assert _pairs(allow) == names.scan(names.NAMES)[0]
