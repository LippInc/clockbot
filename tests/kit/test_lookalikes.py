"""The Opus review's look-alike compose files: every one is refused, by a named rule.

`lookalikes/` is the review's corpus (build/specs/p5-8-cases), copied whole: one compose per folder, each a
small change to the generated kit that round 1's denylist verify let through or read wrongly while Compose
accepted the file. The rule each case must be refused by is written here by hand, from reading the case.
"""

import json
from pathlib import Path

import pytest

from clockbot.kit.verify import compose

CASES = Path(__file__).parent / "lookalikes"

RULES = {
    "interpolation", "yaml_indirection", "duplicate_key", "not_yaml", "not_a_compose", "ebpf_red_line_missing",
    "bad_open_ports", "bad_kit_disk", "differs_from_generated", "kit_disk_not_mounted",
}

# case folder -> the one rule that refuses it
EXPECTED_RULE = {
    "apparmor_colon": "differs_from_generated",          # apparmor:unconfined in security_opt
    "cap_add_string_prom": "differs_from_generated",     # cap_add: SYS_ADMIN on prometheus
    "cap_all": "differs_from_generated",                 # ALL added to obi's capabilities
    "cap_anchor": "yaml_indirection",                    # x-c: &c with <<: *c
    "cap_drop_interp": "interpolation",                  # ${D:-NET_RAW}
    "cap_interp": "interpolation",                       # ${EXTRA:-SYS_ADMIN}
    "cap_lower": "differs_from_generated",               # cap_sys_admin
    "cap_sysadmin_obi": "differs_from_generated",        # SYS_ADMIN on obi
    "cgroup_host": "differs_from_generated",             # cgroup: host
    "ctxprop_env_file": "differs_from_generated",        # env_file on obi
    "ctxprop_interp": "interpolation",                   # ${CP:-all}
    "devices_mem": "differs_from_generated",             # devices: /dev/mem
    "extends2": "differs_from_generated",                # extends: evil.yml (not in results.json)
    "flag_in_entrypoint": "differs_from_generated",      # --web.enable-admin-api in entrypoint
    "flag_interp": "interpolation",                      # ${EXTRA_FLAG:---web.enable-admin-api}
    "flag_sh_c": "differs_from_generated",               # sh -c with --web.enable-lifecycle
    "image_interp_digest": "interpolation",              # ${IMG:-busybox}: harmless to Compose, refused: it holds $
    "include_other": "differs_from_generated",           # include: evil.yml
    "ipc_host": "differs_from_generated",                # ipc: host
    "label_disable": "differs_from_generated",           # label=disable
    "ne_group_add": "differs_from_generated",            # group_add on node-exporter
    "ne_user_gid_999": "differs_from_generated",         # user 65534:999
    "net_interp": "interpolation",                       # ${KIT_NET:-host}
    "net_not_internal": "differs_from_generated",        # networks.kit.internal: false
    "net_quoted_host": "differs_from_generated",         # network_mode: "host"
    "nnp_false": "differs_from_generated",               # no-new-privileges:false
    "pid_anchor_merge": "yaml_indirection",              # x-h: &h with <<: *h
    "pid_interp_on_prom": "interpolation",               # ${KIT_PID:-host}
    "pid_service_ref_on_prom": "differs_from_generated",  # pid: "service:node-exporter"
    "placeholder_ports": "bad_open_ports",               # "<declared ports>"
    "ports_long": "differs_from_generated",              # ports long syntax
    "priv_anchor_merge": "yaml_indirection",             # x-hard: &hard with <<: *hard
    "priv_extends_file": "differs_from_generated",       # extends: evil.yml
    "priv_interp": "interpolation",                      # ${KIT_PRIV:-true}
    "priv_str_1": "differs_from_generated",              # privileged: "1"
    "priv_str_true": "differs_from_generated",           # privileged: "true"
    "priv_str_yes": "differs_from_generated",            # privileged: "yes"
    "priv_yes_bare": "differs_from_generated",           # privileged: yes
    "root_ro_on_obi": "differs_from_generated",          # obi mounts /:/host:ro
    "rw_anchor_volumes": "yaml_indirection",             # x-v: &v with <<: *v
    "rw_double_slash": "bad_kit_disk",                   # //:/host is not the root mount (node-exporter)
    "rw_etc": "differs_from_generated",                  # /etc:/host-etc on prometheus
    "rw_interp_root": "interpolation",                   # ${HOSTROOT:-/}:/host
    "rw_long_readonly_false": "differs_from_generated",  # the root mount, long form, read_only: false
    "rw_named_vol_bind_root": "differs_from_generated",  # hostroot:/host on prometheus (a named volume bound to /)
    "rw_slash_dot": "bad_kit_disk",                      # /.:/host (node-exporter)
    "rw_volumes_from": "differs_from_generated",         # volumes_from: holder
    "seccomp_colon": "differs_from_generated",           # seccomp:unconfined
    "seccomp_interp": "interpolation",                   # ${S:-unconfined}
    "sock_containerd": "differs_from_generated",         # the containerd socket on prometheus
    "sock_dir_var_run_obi": "differs_from_generated",    # obi mounts /var/run
    "sock_interp": "interpolation",                      # ${SOCK:-/var/run/docker.sock}
    "sock_long_dir_run": "differs_from_generated",       # long bind of /run at /hostrun on prometheus
    "systempaths": "differs_from_generated",             # systempaths=unconfined
    "user_00": "differs_from_generated",                 # user: "00"
    "user_empty": "differs_from_generated",              # user: ""
    "user_gid0": "differs_from_generated",               # user: "65534:0"
    "user_interp_default0": "interpolation",             # ${KIT_USER:-0}
    "user_interp_unset": "interpolation",                # ${KIT_USER}
    "user_null": "differs_from_generated",               # user: null
    "user_plus0": "differs_from_generated",              # user: "+0"
    "userns_host": "differs_from_generated",             # userns_mode: host
}


def case_names():
    return sorted(p.name for p in CASES.iterdir() if p.is_dir())


def text_of(case):
    return (CASES / case / "compose.yml").read_text(encoding="utf-8")


@pytest.mark.parametrize("case", case_names())
def test_lookalike_is_refused_by_the_expected_rule(case):
    report = compose(text_of(case))
    assert not report.clean, f"{case} came back clean"
    rules = {f.rule for f in report.findings}
    assert rules <= RULES, (case, rules)
    assert rules == {EXPECTED_RULE[case]}, (case, [(f.rule, f.detail) for f in report.findings])
    assert all(f.kind == "refusal" for f in report.findings)


def test_the_review_harmless_case_is_refused_as_interpolation():
    # the review lists image_interp_digest as harmless; under the new rule any `$` is refused, by design
    (finding,) = compose(text_of("image_interp_digest")).findings
    assert finding.rule == "interpolation" and "$" in text_of("image_interp_digest")


def test_the_corpus_is_whole_and_every_case_the_review_called_clean_is_refused_now():
    results = json.loads((CASES / "results.json").read_text(encoding="utf-8"))
    assert len(results) == 61  # the review ran 61; extends2 is the 62nd folder
    assert set(results) <= set(case_names()) == set(EXPECTED_RULE)
    assert len(case_names()) == 62
    clean_then = {name for name, r in results.items() if r["verify"] == [] and r["compose"] == "compose ACCEPTS"}
    assert len(clean_then) >= 40  # the review counted 40 clean and accepted
    still_clean = [name for name in clean_then if compose(text_of(name)).clean]
    assert still_clean == []
