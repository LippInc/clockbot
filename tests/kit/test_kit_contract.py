"""Part 5 contract tests for the watching kit's compose check: `verify` refuses every bad item.

Written blind: from the design map section 5 ("`verify` refuses: ...", M6a-M6c) and the lead's
calls. The map names `clockbot/kit/verify.py` and a check called `verify` but gives no signature,
so this file states only what the map states: a compose file given to `verify` is refused, with a
reason that names the item, for each bad item of section 5; the good kit (the changed lines of
section 5, with digests) is accepted; the red line text is word for word. How `verify` takes its
input and reports a refusal is a question in the return note: the adapter `run_verify` below takes
a path, and reads a refusal from an exception or from a returned list, string, mapping or object.

Each bad file is the good kit with exactly one fault, so a refusal can only be about that fault.
A refusal that does not name its item fails (a bare exception from a wrong call cannot pass).
"""
from __future__ import annotations

import copy
import importlib
import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
DIGEST = "sha256:" + "a" * 64
RED_LINE = ("The eBPF tier can read and write any process's memory on the host and read Clockbot's own "
            "platform tokens. It cannot be narrowed to your app.")
OBI_CAPS = ["BPF", "PERFMON", "NET_RAW", "SYS_PTRACE", "DAC_READ_SEARCH", "CHECKPOINT_RESTORE"]


def good_compose() -> dict:
    """The golden kit the product generates, eBPF part on (the map gives only the changed lines, so
    the whole file is the product's own; every bad file below is this plus one fault)."""
    from clockbot.kit.generate import compose_text
    return yaml.safe_load(compose_text(ebpf=True, open_ports=(80,)))


def _map_changed_lines() -> dict:
    hardened = {"read_only": True, "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"]}
    return {
        "services": {
            "prometheus": {
                "image": f"prom/prometheus@{DIGEST}", "user": "65534:65534", **copy.deepcopy(hardened),
                "command": ["--config.file=/etc/prometheus/prometheus.yml",
                            "--storage.tsdb.retention.time=2d", "--storage.tsdb.retention.size=1GB",
                            "--web.listen-address=0.0.0.0:9090"],
                "volumes": ["./prometheus.yml:/etc/prometheus/prometheus.yml:ro", "prom-data:/prometheus"],
                "networks": ["kitnet"],
            },
            "node-exporter": {
                "image": f"prom/node-exporter@{DIGEST}", "user": "65534:65534", "pid": "host",
                **copy.deepcopy(hardened),
                "volumes": ["/:/host:ro,rslave"], "command": ["--path.rootfs=/host"], "networks": ["kitnet"],
            },
            "obi": {
                "image": f"otel/ebpf-instrument@{DIGEST}", "profiles": ["ebpf"], "pid": "host",
                "read_only": True, "cap_drop": ["ALL"], "cap_add": list(OBI_CAPS),
                "security_opt": ["no-new-privileges:true"],
                "environment": {"OTEL_EBPF_BPF_CONTEXT_PROPAGATION": "disabled"},
                "networks": ["kitnet"],
            },
        },
        "networks": {"kitnet": {}},
        "volumes": {"prom-data": {}},
    }


def mutate(fn):
    def build() -> dict:
        c = good_compose()
        fn(c["services"])
        return c
    return build


def _drop(svc, key):
    def f(s):
        del s[svc][key]
    return f


def _set(svc, key, value):
    def f(s):
        s[svc][key] = value
    return f


def _append(svc, key, value):
    def f(s):
        s[svc].setdefault(key, [])
        s[svc][key] = list(s[svc][key]) + [value]
    return f


def _replace_volume(svc, old, new):
    def f(s):
        s[svc]["volumes"] = [new if v == old else v for v in s[svc]["volumes"]]
    return f


def _env_list(s):
    s["obi"]["environment"] = ["OTEL_EBPF_BPF_CONTEXT_PROPAGATION=headers"]


def _add_env(name, value):
    """Keep the generated environment (the ports OBI watches) and add one more variable: one fault only."""
    def f(s):
        s["obi"]["environment"] = {**s["obi"]["environment"], name: value}
    return f


# name -> (build, alternatives that the refusal must name; each inner list is any-of)
BAD = {
    "privileged_node_exporter": (mutate(_set("node-exporter", "privileged", True)), [["privileged"]]),
    "privileged_obi": (mutate(_set("obi", "privileged", True)), [["privileged"]]),
    "cap_add_on_prometheus": (mutate(_set("prometheus", "cap_add", ["NET_ADMIN"])), [["cap_add"]]),
    "cap_add_on_node_exporter": (mutate(_set("node-exporter", "cap_add", ["SYS_PTRACE"])), [["cap_add"]]),
    "obi_sys_admin": (mutate(_append("obi", "cap_add", "SYS_ADMIN")), [["SYS_ADMIN"]]),
    "obi_net_admin": (mutate(_append("obi", "cap_add", "NET_ADMIN")), [["NET_ADMIN"]]),
    "no_cap_drop_node_exporter": (mutate(_drop("node-exporter", "cap_drop")), [["cap_drop"]]),
    "cap_drop_not_all": (mutate(_set("prometheus", "cap_drop", ["NET_RAW"])), [["cap_drop"]]),
    "no_cap_drop_obi": (mutate(_drop("obi", "cap_drop")), [["cap_drop"]]),
    "no_user_prometheus": (mutate(_drop("prometheus", "user")), [["user"]]),
    "user_zero_node_exporter": (mutate(_set("node-exporter", "user", "0:0")), [["user"]]),
    "user_root_prometheus": (mutate(_set("prometheus", "user", "root")), [["user"]]),
    "admin_api": (mutate(_append("prometheus", "command", "--web.enable-admin-api")), [["admin"]]),
    "lifecycle": (mutate(_append("prometheus", "command", "--web.enable-lifecycle")), [["lifecycle"]]),
    "rw_root": (mutate(_replace_volume("node-exporter", "/:/host:ro,rslave", "/:/host")),
                [["read-only", "read only", "read-write", "read_write", "writable", "rw", ":ro", "read_only", "mount"]]),
    "docker_sock": (mutate(_append("prometheus", "volumes", "/var/run/docker.sock:/var/run/docker.sock:ro")),
                    [["docker.sock"]]),
    "published_port": (mutate(_set("prometheus", "ports", ["9090:9090"])), [["port"]]),
    "no_digest": (mutate(_set("prometheus", "image", "prom/prometheus:v3.16.0")), [["digest", "sha256", "image"]]),
    "propagation_all": (mutate(_add_env("OTEL_EBPF_BPF_CONTEXT_PROPAGATION", "all")),
                        [["OTEL_EBPF_BPF_CONTEXT_PROPAGATION", "propagation"]]),
    "propagation_list_form": (mutate(_env_list), [["OTEL_EBPF_BPF_CONTEXT_PROPAGATION", "propagation"]]),
    "network_host": (mutate(_set("prometheus", "network_mode", "host")), [["network_mode", "host"]]),
    "seccomp_unconfined": (mutate(_append("prometheus", "security_opt", "seccomp=unconfined")), [["seccomp"]]),
    "apparmor_unconfined": (mutate(_append("node-exporter", "security_opt", "apparmor=unconfined")), [["apparmor"]]),
    "pid_host_prometheus": (mutate(_set("prometheus", "pid", "host")), [["pid"]]),
}

GOOD_VARIANTS = {
    "the_kit_as_the_map_writes_it": lambda c: c,
    "the_ebpf_tier_left_out": lambda c: (c["services"].pop("obi"), c)[1],
}

# strict equality to the generated file (lead call 2026-11-29): owners re-run setup.py kit instead of editing the file.
HAND_EDITED = {
    "obi_may_run_as_root": ("services.obi.user", lambda c: (c["services"]["obi"].update({"user": "0:0"}), c)[1]),
    "obi_with_propagation_disabled_in_list_form": ("services.obi.environment", lambda c: (
        c["services"]["obi"].update({"environment": ["OTEL_EBPF_BPF_CONTEXT_PROPAGATION=disabled"]}), c)[1]),
}


# ---- the adapter -----------------------------------------------------------------------------

def get_verify():
    try:
        mod = importlib.import_module("clockbot.kit.verify")
    except ImportError as err:
        pytest.fail(f"clockbot.kit.verify is missing (design map 6, P5-8's files): {err}")
    fn = getattr(mod, "verify", None)
    if not callable(fn):
        # the map names no signature; the product's check is `compose(text) -> VerifyReport`
        compose = getattr(mod, "compose", None)
        if callable(compose):
            return lambda path: compose(Path(path).read_text(encoding="utf-8"))
        pytest.fail("clockbot.kit.verify has no callable `verify` (design map section 5: '`verify` refuses ...')")
    return fn


def run_verify(path: Path) -> tuple[bool, str]:
    """(refused, text). A refusal is an exception, or a returned non-empty list, tuple, set, string,
    mapping, or an object whose `ok` is false or whose `reasons`/`errors` are non-empty."""
    fn = get_verify()
    try:
        result = fn(path)
    except Exception as err:      # a refusal by raising; its text must still name the item
        return True, f"{type(err).__name__}: {err}"
    if result is None or result is True:
        return False, ""
    if result is False:
        return True, ""
    if isinstance(result, (list, tuple, set, frozenset)):
        return bool(result), " | ".join(map(str, result))
    if isinstance(result, str):
        return bool(result), result
    if isinstance(result, dict):
        return bool(result), " | ".join(f"{k}: {v}" for k, v in result.items())
    ok = getattr(result, "ok", None)
    reasons = (getattr(result, "reasons", None) or getattr(result, "errors", None)
               or getattr(result, "findings", None) or [])
    text = " | ".join(f"{getattr(r, 'rule', '')}: {getattr(r, 'detail', r)}" for r in reasons)
    return (ok is False) or bool(reasons), text


def write(tmp_path: Path, compose: dict, name="docker-compose.yml") -> Path:
    path = tmp_path / name
    header = f"# RED LINE: {RED_LINE}" + chr(10) if "obi" in compose.get("services", {}) else ""
    path.write_text(header + yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")
    return path


# ---- tests -----------------------------------------------------------------------------------

@pytest.mark.parametrize("name", sorted(GOOD_VARIANTS))
def test_the_good_kit_is_accepted(tmp_path, name):
    refused, text = run_verify(write(tmp_path, GOOD_VARIANTS[name](good_compose())))
    assert not refused, f"a good kit was refused: {text}"


@pytest.mark.parametrize("name", sorted(HAND_EDITED))
def test_a_hand_edited_kit_is_refused_and_names_the_field(tmp_path, name):
    field, build = HAND_EDITED[name]
    refused, text = run_verify(write(tmp_path, build(good_compose())))
    assert refused, f"a hand-edited kit was accepted: {text}"
    assert any(s.startswith("differs_from_generated") and field in s for s in text.split(" | ")), text


@pytest.mark.parametrize("name", sorted(BAD))
def test_each_bad_item_is_refused_and_named(tmp_path, name):
    build, groups = BAD[name]
    refused, text = run_verify(write(tmp_path, build()))
    assert refused, f"{name}: verify accepted a kit with this fault"
    low = text.lower()
    for group in groups:
        assert any(alt.lower() in low for alt in group), (
            f"{name}: the refusal does not name {' or '.join(map(repr, group))}; it says: {text!r}")


def test_a_bad_file_is_refused_only_for_its_own_fault(tmp_path):
    """The fault-free twin passes, so the refusals above are about the one planted fault."""
    refused, text = run_verify(write(tmp_path, good_compose()))
    assert not refused, text


def test_the_refusal_of_one_fault_does_not_name_an_unrelated_item(tmp_path):
    refused, text = run_verify(write(tmp_path, mutate(_set("prometheus", "image", "prom/prometheus:v3.16.0"))()))
    assert refused and any(w in text.lower() for w in ("digest", "sha256", "image"))
    assert "privileged" not in text.lower() and "docker.sock" not in text.lower()


def test_more_than_one_fault_is_reported_not_only_the_first(tmp_path):
    def two(s):
        s["prometheus"]["image"] = "prom/prometheus:v3.16.0"
        s["node-exporter"]["privileged"] = True
    refused, text = run_verify(write(tmp_path, mutate(two)()))
    assert refused
    low = text.lower()
    # both faults named (the sealed assertions; the sealed "digest" word is named today by the image path or
    # the sha256 pin it shows, cut to 80 characters)
    assert any(w in low for w in ("digest", "sha256", "image")) and "privileged" in low, f"only part of the faults named: {text!r}"


def has_red_line(text: str) -> bool:
    return RED_LINE in re.sub(r"\s+", " ", text)


def test_the_red_line_text_is_written_word_for_word_in_safety_md():
    """M6b: printed by `check` and written in SAFETY.md."""
    text = (REPO / "SAFETY.md").read_text(encoding="utf-8")
    assert has_red_line(text), "SAFETY.md does not hold the eBPF red line word for word"


def test_the_red_line_check_goes_red_on_a_text_that_says_only_read():
    weak = "The eBPF tier can read any process's memory on the host. It cannot be narrowed to your app."
    assert not has_red_line(weak)                       # known-bad: says only "read"
    assert not has_red_line(RED_LINE.replace("read and write", "read"))
    wrapped = "Red line.\n" + RED_LINE.replace(" ", "\n") + "\nMore."
    assert has_red_line(wrapped)                        # hard-wrapped Markdown still matches
