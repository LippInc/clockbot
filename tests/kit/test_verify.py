"""P5-8 verify: the kit compose is refused by name for every map-v2 section-5 item.

verify reads files only; it never starts a container.
"""

from pathlib import Path

import pytest

from clockbot.kit import generate
from clockbot.kit.verify import compose

BAD = Path(__file__).parent / "bad"

# A minimal otherwise-clean kit compose: the base every bad file is one mutation away from.
BASELINE = """\
name: clockbot-kit
services:
  prometheus:
    image: prom/prometheus:v3.16.0@sha256:e04987641b57704f408e31f6373ba4138ecf27cb4a165d24aabb6c38fddd0f06
    user: "65534:65534"
    cap_drop: [ALL]
  node-exporter:
    image: prom/node-exporter:v1.13.1@sha256:7296504d4ada44b7d7ab4431e27e9f9900d8488f8d55842f4b12ae2704e16dfe
    user: "65534:65534"
    cap_drop: [ALL]
"""

# (file, the exact set of rule names verify must refuse it by — one bad file per map item)
BAD_FILES = [
    ("privileged.yml", {"privileged"}),
    ("cap_add_outside_obi.yml", {"cap_add_outside_obi"}),
    ("obi_extra_capability.yml", {"obi_capability"}),
    ("missing_cap_drop.yml", {"missing_cap_drop"}),
    ("root_user.yml", {"root_user"}),
    ("no_user.yml", {"root_user"}),
    ("admin_api_flag.yml", {"admin_or_lifecycle_flag"}),
    ("lifecycle_flag.yml", {"admin_or_lifecycle_flag"}),
    ("rw_root_mount.yml", {"rw_root_mount"}),
    ("docker_sock_mount.yml", {"docker_sock_mount"}),
    ("published_port.yml", {"published_port"}),
    ("image_without_digest.yml", {"image_without_digest"}),
    ("context_propagation.yml", {"context_propagation"}),
    ("network_mode_host.yml", {"network_mode_host"}),
    ("seccomp_unconfined.yml", {"unconfined_security_opt"}),
    ("apparmor_unconfined.yml", {"unconfined_security_opt"}),
    ("pid_host_on_prometheus.yml", {"pid_host_on_prometheus"}),
    ("red_line_weakened.yml", {"ebpf_red_line_missing"}),
    ("empty.yml", {"missing_service"}),
]


@pytest.mark.parametrize(["name", "rules"], BAD_FILES)
def test_bad_file_is_refused_by_name(name, rules):
    report = compose((BAD / name).read_text(encoding="utf-8"))
    found = [(f.rule, f.service, f.detail) for f in report.findings]
    assert {f.rule for f in report.findings} == rules, f"{name}: expected {rules}, got {found}"


def test_findings_name_the_service_and_report_is_clean_when_empty():
    report = compose((BAD / "privileged.yml").read_text(encoding="utf-8"))
    assert report.findings[0].service == "node-exporter"
    assert not report.clean

    report = compose((BAD / "empty.yml").read_text(encoding="utf-8"))
    assert len(report.findings) == 2
    assert all(f.service is None for f in report.findings)


def test_baseline_minimal_compose_is_accepted():
    report = compose(BASELINE)
    assert report.findings == ()
    assert report.clean


def test_golden_compose_is_clean_with_kit_disks_under_the_root_mount():
    text = generate.compose_text()
    assert compose(text).findings == ()
    report = compose(text, kit_disks=("/", "/var/log/notes"))
    assert report.findings == ()
    assert report.clean


def test_kit_disk_not_covered_by_the_compose_is_reported_naming_the_path():
    text = (BAD / "disk_not_mounted.yml").read_text(encoding="utf-8")
    report = compose(text, kit_disks=("/data", "/var/log"))
    assert [f.rule for f in report.findings] == ["kit_disk_not_mounted"]
    assert "/data" in report.findings[0].detail
    assert "/var/log" not in report.findings[0].detail


def test_rw_mount_does_not_count_as_kit_disk_coverage():
    text = (BAD / "disk_not_mounted.yml").read_text(encoding="utf-8")
    text = text.replace("/var/log:/host/var/log:ro", "/data:/host/data:rw")
    report = compose(text, kit_disks=("/data",))
    assert [f.rule for f in report.findings] == ["kit_disk_not_mounted"]
    assert "/data" in report.findings[0].detail


def test_kit_disk_without_the_root_mount_and_no_subtree_is_reported():
    text = BASELINE
    report = compose(text, kit_disks=("/data",))
    assert [f.rule for f in report.findings] == ["kit_disk_not_mounted"]
    assert "/data" in report.findings[0].detail


@pytest.mark.parametrize("user_line", ['"0"', '"0:0"', '"root"', '"root:root"', "0"])
def test_root_user_forms_are_refused(user_line):
    text = BASELINE.replace('    user: "65534:65534"', f"    user: {user_line}", 1)
    report = compose(text)
    assert [f.rule for f in report.findings] == ["root_user"], report.findings


def test_root_user_on_node_exporter_is_refused_too():
    text = BASELINE.replace('    user: "65534:65534"', '    user: "0"', 2)
    assert {f.rule for f in compose(text).findings} == {"root_user"}


def test_non_root_user_without_a_group_is_allowed():
    text = BASELINE.replace('    user: "65534:65534"', '    user: "65534"', 1)
    assert compose(text).findings == ()


def test_obi_is_exempt_from_the_user_check():
    # obi_extra_capability.yml carries an obi with no user key; its only refusal must be the capability.
    text = (BAD / "obi_extra_capability.yml").read_text(encoding="utf-8")
    assert "root_user" not in {f.rule for f in compose(text).findings}


def test_context_propagation_disabled_is_allowed():
    text = generate.compose_text()
    text = text.replace(
        '      OTEL_EBPF_OPEN_PORT: "<declared ports>"',
        '      OTEL_EBPF_OPEN_PORT: "<declared ports>"\n'
        '      OTEL_EBPF_BPF_CONTEXT_PROPAGATION: "disabled"',
    )
    assert compose(text).findings == ()


def test_context_propagation_in_env_list_form_is_refused():
    text = generate.compose_text()
    text = text.replace(
        '    environment:\n      OTEL_EBPF_OPEN_PORT: "<declared ports>"\n      OTEL_EBPF_PROMETHEUS_PORT: "9400"\n',
        "    environment:\n      - OTEL_EBPF_BPF_CONTEXT_PROPAGATION=enabled\n      - OTEL_EBPF_PROMETHEUS_PORT=9400\n",
    )
    assert {f.rule for f in compose(text).findings} == {"context_propagation"}


def test_context_propagation_bare_key_without_a_value_is_refused():
    # Unpinned = refused: the file must prove the setting.
    text = generate.compose_text()
    text = text.replace(
        '    environment:\n      OTEL_EBPF_OPEN_PORT: "<declared ports>"\n      OTEL_EBPF_PROMETHEUS_PORT: "9400"\n',
        "    environment:\n      - OTEL_EBPF_BPF_CONTEXT_PROPAGATION\n      - OTEL_EBPF_PROMETHEUS_PORT=9400\n",
    )
    assert {f.rule for f in compose(text).findings} == {"context_propagation"}


def test_flags_in_a_string_command_are_caught():
    text = BASELINE.replace(
        "    user: \"65534:65534\"\n    cap_drop: [ALL]\n  node-exporter:",
        "    command: --config.file=/etc/prometheus/prometheus.yml --web.enable-lifecycle\n"
        "    user: \"65534:65534\"\n    cap_drop: [ALL]\n  node-exporter:",
    )
    assert {f.rule for f in compose(text).findings} == {"admin_or_lifecycle_flag"}


def test_obi_red_line_must_appear_word_for_word():
    text = generate.compose_text()
    assert generate.EBPF_RED_LINE in text
    broken = text.replace(
        "The eBPF tier can read and write any process's memory on the host",
        "The eBPF tier can read any process's memory on the host",
    )
    assert {f.rule for f in compose(broken).findings} == {"ebpf_red_line_missing"}


def test_compose_that_is_not_yaml_is_refused_loudly():
    report = compose("::: not yaml at all [[[")
    assert not report.clean
    assert report.findings[0].detail  # names what is wrong
