"""P5-9: the kit without Docker. Golden systemd units, the host prometheus.yml, and `verify_units`.

The goldens under tests/kit/units/ are written by hand, not by the generator. `verify_units` holds a unit equal
to what the kit generates (the same design as the compose check in P5-8), and names the safety rule a bad unit
breaks. Every refusal test changes one thing in a golden with `mutate`, which fails if the text it meant to
change is not there, so a mutation that silently does nothing cannot pass for a refusal.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from clockbot.kit import EBPF_RED_LINE, OBI_CAPABILITIES, compose_text, generate, units, verify_units

GOLDEN = Path(__file__).resolve().parent / "units"

PROM = "clockbot-kit-prometheus.service"
NODE = "clockbot-kit-node-exporter.service"
OBI = "clockbot-kit-obi.service"
CAPS = " ".join(f"CAP_{cap}" for cap in OBI_CAPABILITIES)


def golden(name: str) -> str:
    return (GOLDEN / name).read_text(encoding="utf-8")


def mutate(text: str, old: str, new: str) -> str:
    assert old in text, f"the mutation target {old!r} is not in the unit: the test would prove nothing"
    return text.replace(old, new, 1)


def rules(report) -> set[str]:
    return {finding.rule for finding in report.findings}


# ---- the goldens ----------------------------------------------------------------------------------------

GOLDEN_UNITS = [
    ("tier1 prometheus", dict(), PROM, "clockbot-kit-prometheus.service"),
    ("tier1 node-exporter", dict(), NODE, "clockbot-kit-node-exporter.service"),
    ("node-exporter with the systemd collector", dict(systemd_collector=True), NODE, "node-exporter-systemd.service"),
    ("obi", dict(ebpf=True, open_ports=[80, 443]), OBI, "clockbot-kit-obi.service"),
    ("obi as root", dict(ebpf=True, open_ports=[80, 443], obi_as_root=True), OBI, "obi-root.service"),
]


@pytest.mark.parametrize("label, options, unit_name, golden_name", GOLDEN_UNITS, ids=[g[0] for g in GOLDEN_UNITS])
def test_golden_units_are_byte_exact(label, options, unit_name, golden_name):
    assert units.unit_files(**options)[unit_name] == golden(golden_name)


def test_tier1_makes_two_units_and_ebpf_makes_three():
    assert sorted(units.unit_files()) == [NODE, PROM]
    assert sorted(units.unit_files(ebpf=True, open_ports=[8080])) == [NODE, OBI, PROM]


def test_golden_host_prometheus_yml():
    assert units.host_prometheus_config() == golden("prometheus.yml")
    assert units.host_prometheus_config(ebpf=True) == golden("prometheus-ebpf.yml")


def test_the_host_prometheus_yml_comes_from_the_docker_generator_not_a_copy(monkeypatch):
    # job names, the global block and every port come from clockbot.kit.generate.prometheus_config
    docker = yaml.safe_load(generate.prometheus_config(ebpf=True))
    host = yaml.safe_load(units.host_prometheus_config(ebpf=True))
    assert host["global"] == docker["global"]
    assert [j["job_name"] for j in host["scrape_configs"]] == [j["job_name"] for j in docker["scrape_configs"]]
    ports = lambda doc: [t.rsplit(":", 1)[1] for j in doc["scrape_configs"] for c in j["static_configs"] for t in c["targets"]]
    assert ports(host) == ports(docker)
    # and a change in the generator reaches the host file: it is read at call time, not copied
    real = generate.prometheus_config
    monkeypatch.setattr(generate, "prometheus_config", lambda ebpf=False: real(ebpf).replace("scrape_interval: 15s", "scrape_interval: 30s"))
    assert "scrape_interval: 30s" in units.host_prometheus_config()


def test_the_host_prometheus_yml_refuses_a_generator_whose_targets_changed(monkeypatch):
    real = generate.prometheus_config
    monkeypatch.setattr(generate, "prometheus_config", lambda ebpf=False: real(ebpf).replace("node-exporter:9100", "exporter:9100"))
    with pytest.raises(ValueError, match="node-exporter:9100"):
        units.host_prometheus_config()


def test_the_two_halves_of_the_kit_do_not_drift():
    compose = yaml.safe_load(compose_text(ebpf=True, open_ports=[80]))
    prom_command = compose["services"]["prometheus"]["command"]
    for flag in units.RETENTION_FLAGS:
        assert flag in prom_command
    assert compose["services"]["obi"]["environment"]["OTEL_EBPF_PROMETHEUS_PORT"] == str(units.OBI_METRICS_PORT)
    assert compose["services"]["obi"]["cap_add"] == list(OBI_CAPABILITIES)
    assert compose["services"]["prometheus"]["mem_limit"] == "256m" and "MemoryMax=256M" in units.unit_files()[PROM]
    for name, image in (("prometheus", generate.PROMETHEUS_IMAGE), ("node_exporter", generate.NODE_EXPORTER_IMAGE),
                        ("obi", generate.OBI_IMAGE)):
        assert f":v{units.PINS[name].version}@" in image, f"{name}: the tarball pin and the image pin name different versions"
    assert f"CapabilityBoundingSet={CAPS}" in units.unit_files(ebpf=True, open_ports=[80])[OBI]


def test_the_red_line_is_in_the_obi_unit_word_for_word():
    assert EBPF_RED_LINE in units.unit_files(ebpf=True, open_ports=[80])[OBI]


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
@pytest.mark.parametrize("name", ["prometheus", "node_exporter", "obi"])
def test_every_pin_has_a_sha256_a_filename_and_an_https_url(name, arch):
    pin = units.PINS[name]
    filename, sha256 = pin.files[arch]
    assert re.fullmatch(r"[0-9a-f]{64}", sha256)
    assert filename.endswith(f"linux-{arch}.tar.gz") and pin.version in filename
    assert pin.url(arch) == f"{pin.base_url}/{filename}" and pin.url(arch).startswith("https://github.com/")


def test_the_unit_text_holds_no_sandbox_name():
    banned = re.compile(r"\b(shop|payments|checkout|recommendations|toxiproxy|blue|green)\b", re.I)
    for text in [*units.unit_files(ebpf=True, open_ports=[80]).values(), units.host_prometheus_config(True),
                 *units.apt_files(True).values()]:
        assert not banned.search(text)


# ---- the generator's own limits --------------------------------------------------------------------------

def test_ports_need_the_ebpf_part_and_the_ebpf_part_needs_ports():
    with pytest.raises(ValueError, match="ebpf is off"):
        units.unit_files(open_ports=[80])
    with pytest.raises(ValueError, match="at least one port"):
        units.unit_files(ebpf=True)
    with pytest.raises(ValueError, match="obi_as_root"):
        units.unit_files(obi_as_root=True)


@pytest.mark.parametrize("bad", [0, 65536, "80;rm", "08x", -1])
def test_a_bad_port_is_refused_naming_it(bad):
    with pytest.raises(ValueError, match="not a number from 1 to 65535"):
        units.unit_files(ebpf=True, open_ports=[bad])


def test_two_ports_are_written_in_the_order_given():
    text = units.unit_files(ebpf=True, open_ports=["8443", 80])[OBI]
    assert "Environment=OTEL_EBPF_OPEN_PORT=8443,80\n" in text


# ---- verify_units: good input ----------------------------------------------------------------------------

@pytest.mark.parametrize("label, options, unit_name, golden_name", GOLDEN_UNITS, ids=[g[0] for g in GOLDEN_UNITS])
def test_every_generated_unit_is_clean(label, options, unit_name, golden_name):
    report = verify_units.unit(unit_name, units.unit_files(**options)[unit_name])
    assert report.clean, report.findings


def test_comments_spacing_and_key_order_are_not_differences():
    text = golden("clockbot-kit-prometheus.service")
    lines = text.splitlines()
    service = lines.index("[Service]")
    end = lines.index("[Install]") - 1
    body = lines[service + 1:end]
    reordered = "\n".join(
        ["# an owner's note", *lines[:service + 1], *reversed(body), "; another note", "", *lines[end + 1:], ""]
    ).replace("NoNewPrivileges=yes", "NoNewPrivileges = yes")
    assert verify_units.unit(PROM, reordered).clean


def test_a_line_continuation_that_builds_the_same_exec_start_is_clean():
    text = golden("clockbot-kit-prometheus.service")
    cut = mutate(text, " --storage.tsdb.path=", " \\\n  --storage.tsdb.path=")
    assert verify_units.unit(PROM, cut).clean


def test_the_report_carries_the_regenerated_text():
    report = verify_units.unit(OBI, golden("clockbot-kit-obi.service"))
    assert report.expected_text == golden("clockbot-kit-obi.service")


# ---- verify_units: the packet's six refusals, each named -------------------------------------------------

def test_a_missing_no_new_privileges_is_refused_by_name():
    for name, text in ((PROM, golden(PROM)), (NODE, golden(NODE)), (OBI, golden(OBI))):
        report = verify_units.unit(name, mutate(text, "NoNewPrivileges=yes\n", ""))
        assert "no_new_privileges_missing" in rules(report), name
        assert not report.clean


@pytest.mark.parametrize("value", ["no", "false", "0"])
def test_no_new_privileges_switched_off_is_refused_by_name(value):
    report = verify_units.unit(PROM, mutate(golden(PROM), "NoNewPrivileges=yes", f"NoNewPrivileges={value}"))
    assert "no_new_privileges_missing" in rules(report)


@pytest.mark.parametrize("name", [PROM, NODE])
@pytest.mark.parametrize("user_line", ["User=root", "User=0", "User=", None])
def test_a_root_user_on_a_service_other_than_obi_is_refused_by_name(name, user_line):
    text = golden(name)
    bad = mutate(text, "User=clockbot-kit\n", "" if user_line is None else user_line + "\n")
    report = verify_units.unit(name, bad)
    assert "root_user" in rules(report), report.findings


def test_obi_may_run_as_root_with_its_six_capabilities():
    assert verify_units.unit(OBI, golden("obi-root.service")).clean


def test_obi_with_no_user_line_is_refused_but_not_as_root_user():
    report = verify_units.unit(OBI, mutate(golden(OBI), "User=clockbot-kit\n", ""))
    assert not report.clean and "root_user" not in rules(report)


@pytest.mark.parametrize("name", [PROM, NODE])
@pytest.mark.parametrize("bound", ["CapabilityBoundingSet=CAP_NET_BIND_SERVICE", "CapabilityBoundingSet=~CAP_SYS_ADMIN", None])
def test_a_non_empty_bounding_set_on_a_service_other_than_obi_is_refused_by_name(name, bound):
    bad = mutate(golden(name), "CapabilityBoundingSet=\n", "" if bound is None else bound + "\n")
    assert "bounding_set_not_empty" in rules(verify_units.unit(name, bad))


def test_ambient_capabilities_on_a_service_other_than_obi_are_refused_by_name():
    bad = mutate(golden(PROM), "NoNewPrivileges=yes\n", "NoNewPrivileges=yes\nAmbientCapabilities=CAP_NET_BIND_SERVICE\n")
    assert "ambient_capabilities" in rules(verify_units.unit(PROM, bad))


def test_an_obi_bounding_set_holding_sys_admin_is_refused_by_name_and_the_detail_names_it():
    bad = mutate(golden(OBI), f"CapabilityBoundingSet={CAPS}", f"CapabilityBoundingSet={CAPS} CAP_SYS_ADMIN")
    report = verify_units.unit(OBI, bad)
    found = [f for f in report.findings if f.rule == "obi_capabilities"]
    assert found and "CAP_SYS_ADMIN" in found[0].detail


@pytest.mark.parametrize("change", [
    ("CapabilityBoundingSet=" + CAPS, "CapabilityBoundingSet=" + CAPS.replace(" CAP_BPF", "", 1).replace("CAP_BPF ", "", 1)),
    ("AmbientCapabilities=" + CAPS, "AmbientCapabilities=" + CAPS + " CAP_SYS_ADMIN"),
    ("AmbientCapabilities=" + CAPS + "\n", ""),
    ("CapabilityBoundingSet=" + CAPS + "\n", ""),
    ("CapabilityBoundingSet=" + CAPS, "CapabilityBoundingSet=~CAP_SYS_ADMIN"),
    ("CapabilityBoundingSet=" + CAPS, "CapabilityBoundingSet=cap_sys_admin " + CAPS),
    ("CapabilityBoundingSet=" + CAPS, "CapabilityBoundingSet=CAP_SYS_ADMIN\nCapabilityBoundingSet=" + CAPS),
], ids=["a capability missing", "ambient holds sys_admin", "no ambient", "no bounding set", "inverted set",
        "lower-case sys_admin", "a second bounding line adds one"])
def test_an_obi_capability_set_that_is_not_exactly_the_six_is_refused_by_name(change):
    report = verify_units.unit(OBI, mutate(golden(OBI), *change))
    assert "obi_capabilities" in rules(report), report.findings


@pytest.mark.parametrize("name, flag", [(PROM, "0.0.0.0:9090"), (PROM, ":9090"), (PROM, "[::]:9090"), (PROM, "192.168.1.5:9090"),
                                       (NODE, "0.0.0.0:9100"), (NODE, ":9100"), (NODE, "10.0.0.2:9100")])
def test_a_listen_address_that_is_not_loopback_is_refused_by_name(name, flag):
    port = flag.rsplit(":", 1)[1]
    bad = mutate(golden(name), f"--web.listen-address=127.0.0.1:{port}", f"--web.listen-address={flag}")
    assert "listen_not_loopback" in rules(verify_units.unit(name, bad))


@pytest.mark.parametrize("name", [PROM, NODE])
def test_a_missing_listen_address_is_refused_by_name_the_default_is_every_interface(name):
    bad = re.sub(r" --web\.listen-address=\S+", "", golden(name))
    assert bad != golden(name)
    assert "listen_not_loopback" in rules(verify_units.unit(name, bad))


def test_a_second_listen_address_on_a_public_interface_is_refused_by_name():
    bad = mutate(golden(NODE), "--web.listen-address=127.0.0.1:9100", "--web.listen-address=127.0.0.1:9100 --web.listen-address=0.0.0.0:9100")
    assert "listen_not_loopback" in rules(verify_units.unit(NODE, bad))


@pytest.mark.parametrize("change", [
    ("IPAddressDeny=any\n", ""),
    ("IPAddressAllow=localhost", "IPAddressAllow=any"),
    ("IPAddressAllow=localhost", "IPAddressAllow=localhost 0.0.0.0/0"),
    ("IPAddressDeny=any", "IPAddressDeny=10.0.0.0/8"),
], ids=["no deny", "allow any", "allow everything too", "deny only one block"])
def test_obi_must_be_fenced_to_loopback_since_it_documents_no_listen_address(change):
    assert "listen_not_loopback" in rules(verify_units.unit(OBI, mutate(golden(OBI), *change)))


def test_obi_with_no_allow_line_is_unreachable_not_exposed_so_it_is_a_difference_only():
    report = verify_units.unit(OBI, mutate(golden(OBI), "IPAddressAllow=localhost\n", ""))
    assert rules(report) == {"differs_from_generated"}


@pytest.mark.parametrize("flag, rule", [
    ("--web.enable-admin-api", "admin_api_enabled"),
    ("--web.enable-admin-api=true", "admin_api_enabled"),
    ("--web.enable-lifecycle", "lifecycle_enabled"),
    ("--web.enable-lifecycle=true", "lifecycle_enabled"),
])
def test_the_admin_or_lifecycle_flag_is_refused_by_name(flag, rule):
    bad = mutate(golden(PROM), " --web.listen-address=", f" {flag} --web.listen-address=")
    assert rule in rules(verify_units.unit(PROM, bad))


def test_the_admin_flag_on_node_exporter_is_refused_too():
    bad = mutate(golden(NODE), " --web.listen-address=", " --web.enable-admin-api --web.listen-address=")
    assert "admin_api_enabled" in rules(verify_units.unit(NODE, bad))


# ---- verify_units: what the named rules do not list -------------------------------------------------------

@pytest.mark.parametrize("prefix", ["+", "!", "!!"])
def test_an_exec_start_prefix_that_keeps_full_privileges_is_refused_by_name(prefix):
    bad = mutate(golden(PROM), "ExecStart=/opt", f"ExecStart={prefix}/opt")
    assert "exec_privileged_prefix" in rules(verify_units.unit(PROM, bad))


def test_the_obi_red_line_must_be_in_the_unit_word_for_word():
    bad = mutate(golden(OBI), EBPF_RED_LINE, "The eBPF tier can read every process on this machine.")
    assert "ebpf_red_line_missing" in rules(verify_units.unit(OBI, bad))


@pytest.mark.parametrize("value, why", [
    ("OTEL_EBPF_OPEN_PORT=<declared ports>", "placeholder"),
    ("OTEL_EBPF_OPEN_PORT=80,80", "twice"),
    ("OTEL_EBPF_OPEN_PORT=70000", "range"),
])
def test_obi_ports_that_are_not_a_valid_list_are_refused_by_name(value, why):
    bad = mutate(golden(OBI), "OTEL_EBPF_OPEN_PORT=80,443", value)
    assert "bad_open_ports" in rules(verify_units.unit(OBI, bad)), why


def test_obi_with_no_open_port_line_is_refused_by_name():
    assert "bad_open_ports" in rules(verify_units.unit(OBI, mutate(golden(OBI), "Environment=OTEL_EBPF_OPEN_PORT=80,443\n", "")))


# Things the owner may change: which ports, the systemd collector, root for OBI. Anything else is a difference.
DIFFERENCES = [
    ("an extra pre-start command", PROM, "Restart=on-failure\n", "Restart=on-failure\nExecStartPre=/bin/sh -c 'id > /tmp/x'\n"),
    ("a preloaded library", PROM, "Restart=on-failure\n", "Restart=on-failure\nEnvironment=LD_PRELOAD=/tmp/x.so\n"),
    ("an environment file", NODE, "Restart=on-failure\n", "Restart=on-failure\nEnvironmentFile=/etc/other.env\n"),
    ("a changed binary path", PROM, "/opt/clockbot-kit/prometheus-3.16.0/prometheus", "/usr/local/bin/prometheus"),
    ("another config file", PROM, "--config.file=/etc/clockbot-kit/prometheus.yml", "--config.file=/tmp/p.yml"),
    ("another retention", PROM, "--storage.tsdb.retention.time=2d", "--storage.tsdb.retention.time=15d"),
    ("a new user name", PROM, "User=clockbot-kit", "User=someone"),
    ("a second service section that sets root", PROM, "[Install]", "[Service]\nUser=root\n\n[Install]"),
    ("a bigger memory limit", PROM, "MemoryMax=256M", "MemoryMax=infinity"),
    ("a weaker ProtectSystem", PROM, "ProtectSystem=strict", "ProtectSystem=full"),
    ("a bind to the host network", NODE, "PrivateTmp=yes\n", "PrivateTmp=yes\nBindPaths=/var/run/docker.sock\n"),
    ("a changed pinned version", NODE, "node_exporter-1.13.1/node_exporter", "node_exporter-1.12.0/node_exporter"),
    ("a changed description", OBI, "Description=Clockbot kit: OBI", "Description=Mine"),
    ("OBI context propagation switched on", OBI, "Environment=OTEL_EBPF_PROMETHEUS_PORT=9400\n",
     "Environment=OTEL_EBPF_PROMETHEUS_PORT=9400\nEnvironment=OTEL_EBPF_BPF_CONTEXT_PROPAGATION=all\n"),
    ("OBI on another metrics port", OBI, "OTEL_EBPF_PROMETHEUS_PORT=9400", "OTEL_EBPF_PROMETHEUS_PORT=9401"),
    ("OBI without the BTF condition", OBI, "ConditionPathExists=/sys/kernel/btf/vmlinux\n", ""),
    ("OBI group root while the user is the kit user", OBI, "Group=clockbot-kit", "Group=root"),
]


@pytest.mark.parametrize("label, name, old, new", DIFFERENCES, ids=[d[0] for d in DIFFERENCES])
def test_anything_beyond_the_owners_choices_is_a_difference_naming_where(label, name, old, new):
    report = verify_units.unit(name, mutate(golden(name), old, new))
    assert "differs_from_generated" in rules(report), report.findings
    detail = next(f.detail for f in report.findings if f.rule == "differs_from_generated")
    assert "expected" in detail and "found" in detail


def test_only_the_first_difference_is_reported_and_it_names_a_directive():
    bad = mutate(golden(PROM), "MemoryMax=256M", "MemoryMax=infinity")
    detail = next(f.detail for f in verify_units.unit(PROM, bad).findings if f.rule == "differs_from_generated")
    assert detail.startswith("[Service] MemoryMax")


def test_the_owner_may_add_the_systemd_collector_and_a_port_and_root_for_obi():
    assert verify_units.unit(NODE, golden("node-exporter-systemd.service")).clean
    one_port = mutate(golden(OBI), "OTEL_EBPF_OPEN_PORT=80,443", "OTEL_EBPF_OPEN_PORT=8080")
    assert verify_units.unit(OBI, one_port).clean
    assert verify_units.unit(OBI, units.unit_files(ebpf=True, open_ports=[8080])[OBI]).clean


@pytest.mark.parametrize("text", ["", "hello\n", "[Service]\nnot a directive\n", "User=clockbot-kit\n[Service]\n", "[Unit\n"])
def test_text_that_is_not_a_unit_is_refused_by_name(text):
    assert "not_a_unit" in rules(verify_units.unit(PROM, text))


def test_a_unit_with_another_name_is_refused_by_name():
    assert "unknown_unit" in rules(verify_units.unit("clockbot-kit-other.service", golden(PROM)))
    assert "unknown_unit" in rules(verify_units.unit("prometheus.service", golden(PROM)))


def test_a_unit_text_in_the_wrong_name_is_a_difference():
    # the prometheus unit saved under the node-exporter name
    assert not verify_units.unit(NODE, golden(PROM)).clean


def test_every_finding_detail_is_ascii():
    bad = mutate(golden(PROM), "Description=Clockbot kit", "Description=Clöckbot kit")
    for finding in verify_units.unit(PROM, bad).findings:
        finding.detail.encode("ascii")


def test_a_second_listen_address_is_not_hidden_by_a_first_good_one():
    bad = mutate(golden(PROM), "--web.listen-address=127.0.0.1:9090", "--web.listen-address=127.0.0.1:9090 --web.listen-address=0.0.0.0:9091")
    report = verify_units.unit(PROM, bad)
    assert "listen_not_loopback" in rules(report) and not report.clean


# ---- the folder -------------------------------------------------------------------------------------------

def write_folder(folder: Path, **options):
    for name, text in units.unit_files(**options).items():
        (folder / name).write_text(text, encoding="utf-8", newline="\n")


def test_a_folder_of_generated_units_is_clean(tmp_path):
    write_folder(tmp_path, ebpf=True, open_ports=[80, 443])
    assert verify_units.directory(tmp_path).clean


def test_a_drop_in_folder_for_a_kit_unit_is_refused_by_name(tmp_path):
    write_folder(tmp_path)
    drop = tmp_path / f"{PROM}.d"
    drop.mkdir()
    (drop / "override.conf").write_text("[Service]\nUser=root\n", encoding="utf-8")
    report = verify_units.directory(tmp_path)
    assert "dropin" in rules(report)


def test_a_kit_unit_with_an_unknown_name_in_the_folder_is_refused_by_name(tmp_path):
    write_folder(tmp_path)
    (tmp_path / "clockbot-kit-extra.service").write_text(golden(PROM), encoding="utf-8")
    assert "unknown_unit" in rules(verify_units.directory(tmp_path))


def test_the_folder_check_reports_a_bad_unit_inside_it(tmp_path):
    write_folder(tmp_path)
    (tmp_path / PROM).write_text(mutate(golden(PROM), "NoNewPrivileges=yes\n", ""), encoding="utf-8")
    report = verify_units.directory(tmp_path)
    assert "no_new_privileges_missing" in rules(report)
    assert next(f for f in report.findings if f.rule == "no_new_privileges_missing").service == "prometheus"


def test_units_that_are_not_the_kits_are_left_alone(tmp_path):
    write_folder(tmp_path)
    (tmp_path / "nginx.service").write_text("[Service]\nUser=root\n", encoding="utf-8")
    assert verify_units.directory(tmp_path).clean


def test_a_folder_that_does_not_exist_is_a_refusal_not_a_crash(tmp_path):
    assert "not_a_unit" in rules(verify_units.directory(tmp_path / "missing"))


# ---- the apt path text ------------------------------------------------------------------------------------

def test_golden_apt_files():
    assert units.apt_files() == {
        "scrape-jobs.yml": golden("apt-scrape-jobs.yml"),
        "etc-default-prometheus": golden("apt-default-prometheus"),
        "etc-default-prometheus-node-exporter": golden("apt-default-prometheus-node-exporter"),
    }
    assert units.apt_files(systemd_collector=True)["etc-default-prometheus-node-exporter"] == golden(
        "apt-default-prometheus-node-exporter-systemd")


def test_the_apt_install_command_names_both_packages():
    assert units.apt_install_command() == "apt install prometheus prometheus-node-exporter"


def test_the_apt_scrape_jobs_parse_and_carry_their_own_interval():
    jobs = yaml.safe_load(units.apt_files()["scrape-jobs.yml"])
    assert [j["job_name"] for j in jobs] == ["node-exporter"]
    assert jobs[0]["scrape_interval"] == "15s"
    assert jobs[0]["static_configs"][0]["targets"] == ["127.0.0.1:9100"]


# ---- the minimum version ----------------------------------------------------------------------------------

@pytest.mark.parametrize("component, version, ok", [
    ("prometheus", "2.30", False), ("prometheus", "2.30.9", False), ("prometheus", "2.31", True),
    ("prometheus", "2.31.2", True), ("prometheus", "2.45.3+ds1", True), ("prometheus", "3.16.0", True),
    ("prometheus", "1.8.2", False),
    ("node_exporter", "1.3.0", False), ("node_exporter", "1.3.1", True), ("node_exporter", "1.7.0", True),
    ("node_exporter", "1.2.9", False), ("node_exporter", "0.18.1", False),
])
def test_the_minimum_version_is_a_minimum_not_an_exact_match(component, version, ok):
    assert units.version_at_least(component, version) is ok


@pytest.mark.parametrize("text", ["", "abc", "v", "latest"])
def test_a_version_that_cannot_be_read_is_a_loud_refusal(text):
    with pytest.raises(ValueError, match="version"):
        units.version_at_least("prometheus", text)


def test_the_minimums_are_the_oldest_in_a_supported_ubuntu_lts():
    assert units.MIN_VERSIONS == {"prometheus": (2, 31), "node_exporter": (1, 3, 1)}


# ---- fix run 1, MED-4 and LOW-7: the apt text adds flags and never cuts an owner's history ----------------------

def test_the_apt_text_never_suggests_a_retention_flag_so_it_cannot_shorten_history():
    for name, text in units.apt_files(systemd_collector=True).items():
        assert "--storage.tsdb.retention" not in text, name
        assert "ARGS=" not in text, f"{name}: a whole ARGS line would replace the owner's flags"


def test_the_apt_text_says_add_keep_and_what_a_shorter_retention_does():
    prom = units.apt_files()["etc-default-prometheus"].replace("\n# ", " ")       # a sentence may wrap onto the next comment line
    assert "ADD this flag" in prom and "keep every flag you already have" in prom
    assert "never set a shorter one" in prom and "deletes older data" in prom and "loopback" in prom


# ---- fix run 1, LOW-3, LOW-4, LOW-5, LOW-8 and the regenerate hint (LOW-9) ---------------------------------------

def test_obi_gets_an_unlimited_memlock_so_it_starts_non_root_on_kernels_before_5_11():
    for options in (dict(), dict(obi_as_root=True)):
        assert "LimitMEMLOCK=infinity\n" in units.unit_files(ebpf=True, open_ports=[80], **options)[OBI]
    assert "CAP_SYS_RESOURCE" not in units.unit_files(ebpf=True, open_ports=[80])[OBI]


def test_obi_pins_context_propagation_to_disabled_in_the_unit():
    text = units.unit_files(ebpf=True, open_ports=[80])[OBI]
    assert "Environment=OTEL_EBPF_BPF_CONTEXT_PROPAGATION=disabled\n" in text


@pytest.mark.parametrize("value", ["all", "headers", "ip", ""])
def test_obi_context_propagation_switched_on_is_refused_by_name(value):
    bad = mutate(golden(OBI), "OTEL_EBPF_BPF_CONTEXT_PROPAGATION=disabled", f"OTEL_EBPF_BPF_CONTEXT_PROPAGATION={value}")
    assert "context_propagation" in rules(verify_units.unit(OBI, bad))


def test_obi_with_no_context_propagation_line_is_a_difference():
    bad = mutate(golden(OBI), "Environment=OTEL_EBPF_BPF_CONTEXT_PROPAGATION=disabled\n", "")
    assert rules(verify_units.unit(OBI, bad)) == {"differs_from_generated"}


def test_a_root_obi_also_gets_the_kernel_protections_and_a_kit_user_obi_does_not():
    root = units.unit_files(ebpf=True, open_ports=[80], obi_as_root=True)[OBI]
    kit = units.unit_files(ebpf=True, open_ports=[80])[OBI]
    for line in ("ProtectKernelTunables=yes", "ProtectKernelModules=yes", "ProtectControlGroups=yes", "ProtectKernelLogs=yes"):
        assert line + "\n" in root and line + "\n" not in kit


def test_node_exporter_has_a_memory_limit_so_it_cannot_take_memory_from_the_app():
    assert "MemoryMax=128M\n" in units.unit_files()[NODE]


def test_a_difference_says_how_to_regenerate_the_unit():
    detail = next(f.detail for f in verify_units.unit(PROM, mutate(golden(PROM), "MemoryMax=256M", "MemoryMax=1G")).findings
                  if f.rule == "differs_from_generated")
    assert "kit_install.py --write --force" in detail


# ---- fix run 1, lead call: the loopback flag in the apt text is optional hardening, never a required step ----------

def _loopback_flag_line(lines):
    return next(i for i, line in enumerate(lines) if line.startswith("#   --web.listen-address="))


@pytest.mark.parametrize("name", ["etc-default-prometheus", "etc-default-prometheus-node-exporter"])
@pytest.mark.parametrize("systemd_collector", [False, True])
def test_the_apt_loopback_flag_is_one_optional_hardening_line_not_a_required_step(name, systemd_collector):
    text = units.apt_files(systemd_collector=systemd_collector)[name]
    lines = text.splitlines()
    at = _loopback_flag_line(lines)
    lead = " ".join(lines[max(0, at - 2):at]).lower()
    assert "optional hardening, only if you want it" in lead, "the flag must be introduced as optional, right above it"
    after = " ".join(lines[at + 1:]).lower()
    assert "cuts off remote readers" in after and "another host" in after and "leave it out" in after
    assert "if you add it" in after, "the restart is conditional on the flag being added"
    # nothing before the optional line may tell the owner to add the loopback flag
    assert "loopback" not in " ".join(lines[:max(0, at - 2)]).lower().replace("with loopback", "")
    assert text.count("--web.listen-address=") == 1


def test_the_apt_text_says_the_kit_needs_no_change_to_the_distro_listen_address():
    for name, kit_asks in (("etc-default-prometheus", "127.0.0.1:9090"), ("etc-default-prometheus-node-exporter", "127.0.0.1:9100")):
        text = units.apt_files()[name]
        assert "the kit needs no change to it" in text and kit_asks in text.split("the kit needs no change to it")[1][:200]


def test_the_kits_own_scrape_of_localhost_works_whatever_address_the_distro_listens_on():
    # the code agrees with the text: the scrape job and the printed clockbot.yaml url both name 127.0.0.1, which the
    # distro default (all interfaces) and loopback both answer; no flag is needed for them
    jobs = yaml.safe_load(units.apt_files()["scrape-jobs.yml"])
    assert [t for job in jobs for c in job["static_configs"] for t in c["targets"]] == ["127.0.0.1:9100"]
    assert units.PROMETHEUS_LISTEN == "127.0.0.1:9090" and units.NODE_EXPORTER_LISTEN == "127.0.0.1:9100"


def test_a_required_flag_stays_required_the_systemd_collector_is_asked_for():
    text = units.apt_files(systemd_collector=True)["etc-default-prometheus-node-exporter"].replace("\n# ", " ")
    assert "You asked for the systemd collector, so ADD this flag" in text
    assert text.index("--collector.systemd") < text.index("Optional hardening")
