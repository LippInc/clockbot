"""P5-8 verify, round 2: the kit compose is held equal to what the kit generates.

The owner may change three things (the eBPF part, the ports OBI watches, the kit-disk mounts). verify reads
them out of the file, regenerates the file from them and refuses the first difference by its dotted path.
Before that, a gate refuses `${...}` interpolation, YAML indirection and duplicate keys by name.

verify reads files only; it never starts a container.
"""
from types import SimpleNamespace

import pytest
import yaml

from clockbot.kit import generate
from clockbot.kit import verify
from clockbot.kit.verify import compose

PORTS = (80, 443)
# Anchors in the generated file (eBPF on, ports 80,443); each occurs exactly once there.
PROM_USER = '      - --storage.tsdb.retention.size=1GB\n    user: "65534:65534"\n'
NE_USER = '      - --path.rootfs=/host\n    user: "65534:65534"\n'
NE_VOLUMES = "    volumes:\n      - /:/host:ro,rslave\n"
PROM_SECURITY = "    security_opt:\n      - no-new-privileges:true\n    mem_limit: 256m\n"
PROM_MEM = "    mem_limit: 256m\n"
PROM_TAIL = "      - kit-tsdb:/prometheus\n"
OBI_ENV = '      OTEL_EBPF_OPEN_PORT: "80,443"\n      OTEL_EBPF_PROMETHEUS_PORT: "9400"\n'
OBI_ENV_HEAD = "    environment:\n      OTEL_EBPF_OPEN_PORT"

RULES = {
    "interpolation", "yaml_indirection", "duplicate_key", "not_yaml", "not_a_compose", "ebpf_red_line_missing",
    "bad_open_ports", "bad_kit_disk", "differs_from_generated", "kit_disk_not_mounted",
}


def good(ebpf=True, kit_disks=(), open_ports=PORTS):
    return generate.compose_text(ebpf=ebpf, open_ports=open_ports if ebpf else (), kit_disks=kit_disks)


def changed(text, old, new):
    """A mutation that must land exactly once, so a generator change cannot turn a test into a no-op."""
    assert text.count(old) == 1, f"anchor not unique or missing: {old!r} ({text.count(old)} times)"
    return text.replace(old, new)


def refusal(text, **kwargs):
    """The safety refusals of the file; a clean file fails here."""
    report = compose(text, **kwargs)
    assert not report.clean, report.findings
    safety = [f for f in report.findings if f.kind == "refusal"]
    assert safety, report.findings
    return safety


def _no_root_mount_text():
    # a hand-written compose that mounts only /var/log: node_exporter has no series for mountpoint="/data"
    return (
        "name: clockbot-kit\n"
        "services:\n"
        "  prometheus:\n"
        "    image: " + generate.PROMETHEUS_IMAGE + "\n"
        '    user: "65534:65534"\n'
        "  node-exporter:\n"
        "    image: " + generate.NODE_EXPORTER_IMAGE + "\n"
        "    command: [--path.rootfs=/host]\n"
        '    user: "65534:65534"\n'
        '    volumes: ["/var/log:/host/var/log:ro"]\n'
    )


# ---- the contract ---------------------------------------------------------------------------------------

def test_rules_are_exactly_the_named_ones():
    assert verify.RULES == RULES
    assert isinstance(verify.RULES, frozenset)


def test_finding_tells_a_safety_refusal_from_a_coverage_gap():
    assert verify.Finding("prometheus", "differs_from_generated", "x").kind == "refusal"
    assert compose(good(), kit_disks=("/data",)).clean
    kinds = {f.kind for f in compose(_no_root_mount_text(), kit_disks=("/data",)).findings}
    assert kinds == {"refusal", "coverage"}


def test_report_shape_stays_the_same():
    report = compose(good())
    assert isinstance(report, verify.VerifyReport) and report.clean and report.findings == ()
    finding = refusal(changed(good(), NE_VOLUMES, NE_VOLUMES.replace("ro", "rw")))[0]
    assert (finding.service, finding.rule, finding.kind) == ("node-exporter", "differs_from_generated", "refusal")
    assert isinstance(finding.detail, str) and finding.detail


def test_report_carries_the_regenerated_text_and_a_refused_gate_leaves_it_unset():
    text = good(kit_disks=("/data",), open_ports=(80,))
    assert compose(text).expected_text == text
    assert compose(text, kit_disks=("/data",)).expected_text == text
    # the text is regenerated from the file's own three choices, so it is the same whatever else is wrong
    assert compose(changed(text, NE_VOLUMES, NE_VOLUMES.replace("ro", "rw"))).expected_text == text
    assert compose(changed(text, "  kit-tsdb: {}\n", "  kit-$-tsdb: {}\n")).expected_text is None
    assert compose("").expected_text is None


# ---- good inputs: each clean ----------------------------------------------------------------------------

def test_the_golden_without_ebpf_is_clean():
    assert compose(generate.compose_text()).findings == ()
    assert compose(good(ebpf=False), kit_disks=("/", "/var/log/notes")).clean


@pytest.mark.parametrize("ports", [(80,), (80, 443), ("80", "443"), tuple(range(1, 65))])
def test_ebpf_with_ports_is_clean(ports):
    assert compose(generate.compose_text(ebpf=True, open_ports=ports)).clean


def test_kit_disk_mounts_with_their_disks_are_clean():
    text = good(kit_disks=("/data", "/var/log"))
    assert compose(text).clean
    assert compose(text, kit_disks=("/data", "/var/log", "/data/x", "/var/log/deep/file")).clean
    # the file's own order of kit disks is the owner's; only the root mount stays first
    assert compose(good(kit_disks=("/var/log", "/data"))).clean
    assert compose(good(kit_disks=("/", "/data"))).clean  # the root disk needs no mount


def test_kit_disk_paths_that_need_quoting_are_clean():
    assert compose(good(kit_disks=("/mnt/my disk", "/data/a&b", "/data/x*y!z", '/data/a"b'))).clean


def test_keys_reordered_and_quoting_and_style_changed_are_still_the_same_file():
    # the comparison is on the parsed structure: key order, quoting, flow style and indentation are free
    doc = yaml.safe_load(good(kit_disks=("/data",)))
    services = {name: dict(reversed(list(body.items()))) for name, body in reversed(list(doc["services"].items()))}
    redumped = yaml.safe_dump({"networks": doc["networks"], "services": services, "name": doc["name"], "volumes": doc["volumes"]},
                              sort_keys=False, default_flow_style=None, width=40, indent=10)
    assert redumped != good(kit_disks=("/data",))
    assert compose(redumped + '# RED LINE (eBPF tier, service "obi"): ' + generate.EBPF_RED_LINE + "\n").clean
    single_quotes = changed(
        good(), 'user: "65534:65534"\n    read_only: true\n    cap_drop:\n      - ALL\n    security_opt:\n      - no-new-privileges:true\n    mem_limit',
        "user: '65534:65534'\n    read_only: True\n    cap_drop: [ALL]\n    security_opt: [no-new-privileges:true]\n    mem_limit",
    )
    assert compose(single_quotes).clean


def test_comments_are_free_except_the_red_line():
    text = good()
    assert compose("# don't touch this! *really*\n" + text.replace("# You may change three things", "# (a note & an aside) You may change three things")).clean
    # tier 1 carries no obi, so it does not need the red line; carrying it harms nothing
    assert compose(good(ebpf=False).replace("# Run:", '# RED LINE (eBPF tier, service "obi"): ' + generate.EBPF_RED_LINE + "\n# Run:")).clean
    assert compose('# RED LINE (eBPF tier, service "obi"): ' + generate.EBPF_RED_LINE + "\n" + generate.compose_text()).clean


def test_a_document_marker_and_a_trailing_comment_line_are_fine():
    assert compose("---\n" + good() + "# end of file\n...\n").clean


# ---- the raw gate ---------------------------------------------------------------------------------------

def test_dollar_anywhere_is_refused_as_interpolation_naming_the_line():
    text = changed(good(), PROM_MEM, "    privileged: ${KIT_PRIV:-true}\n" + PROM_MEM)
    (finding,) = refusal(text)
    assert (finding.rule, finding.service) == ("interpolation", None)
    line = good().split("\n").index("    mem_limit: 256m") + 1  # 1-based: the line before mem_limit
    assert f"line {line}" in finding.detail and "${KIT_PRIV:-true}" in finding.detail, finding.detail


def test_dollar_in_a_comment_or_a_dollar_dollar_escape_is_refused_too():
    for text in (
        changed(good(), "# Run:", "# costs $$5 to run\n# Run:"),
        changed(good(), "      - --storage.tsdb.retention.size=1GB\n", '      - "$$"\n      - --storage.tsdb.retention.size=1GB\n'),
        good().replace("kit-tsdb", "kit-$-tsdb"),
    ):
        assert [f.rule for f in refusal(text)] == ["interpolation"]


def test_an_anchor_is_refused_as_indirection_naming_it():
    (finding,) = refusal("x-note: &note nothing\n" + good())
    assert (finding.rule, finding.service) == ("yaml_indirection", None)
    assert "anchor (&note)" in finding.detail and "line 1" in finding.detail


def test_a_merge_key_is_refused_as_indirection_naming_it():
    (finding,) = refusal(changed(good(), "  prometheus:\n", "  prometheus:\n    <<: *x\n"))
    assert finding.rule == "yaml_indirection"
    assert 'a "<<" scalar, the merge key' in finding.detail, finding.detail


def test_an_alias_is_refused_as_indirection_even_undefined():
    (finding,) = refusal(changed(good(), NE_USER, NE_USER.replace('"65534:65534"', "*same")))
    assert finding.rule == "yaml_indirection"
    assert "alias (*same)" in finding.detail, finding.detail


def test_an_anchor_and_alias_that_build_exactly_the_golden_structure_are_refused():
    # the structure equals the generated one (the round-1 verify read such a file as clean); the indirection is refused
    text = changed(good(), PROM_USER, PROM_USER.replace('user: "65534:65534"', 'user: &same "65534:65534"'))
    text = changed(text, NE_USER, NE_USER.replace('"65534:65534"', "*same"))
    assert yaml.safe_load(text) == yaml.safe_load(good())
    assert [f.rule for f in refusal(text)] == ["yaml_indirection"]


@pytest.mark.parametrize("spelling", ['!!str 65534:65534', "!<tag:yaml.org,2002:str> 65534:65534", "!custom x"])
def test_an_explicit_tag_is_refused_as_indirection(spelling):
    (finding,) = refusal(changed(good(), PROM_USER, PROM_USER.replace('user: "65534:65534"', "user: " + spelling)))
    assert finding.rule == "yaml_indirection"
    assert "tag" in finding.detail, finding.detail


def test_indirection_is_read_from_the_parser_not_from_the_raw_text():
    # `!`, `*`, `&` and `<<` in comments and inside quoted paths are not tags, aliases, anchors or merge keys
    assert compose(good(kit_disks=("/data/a&b", "/data/x*y!z"))).clean
    assert compose("# a * b & c ! d << e\n" + good()).clean


def test_a_duplicate_key_at_the_top_is_refused_as_duplicate_key():
    (finding,) = refusal("name: clockbot-kit\n" + good())
    assert (finding.rule, finding.service) == ("duplicate_key", None)
    assert '"name"' in finding.detail and "line " in finding.detail, finding.detail
    # the plain loader keeps the last one silently; that is the danger the rule names
    assert yaml.safe_load("name: clockbot-kit\n" + good())["name"] == "clockbot-kit"


def test_a_duplicate_key_three_levels_down_is_refused_not_last_one_wins():
    # services (1) > obi (2) > environment (3)
    text = changed(good(), OBI_ENV, OBI_ENV + '      OTEL_EBPF_PROMETHEUS_PORT: "1"\n')
    assert yaml.safe_load(text)["services"]["obi"]["environment"]["OTEL_EBPF_PROMETHEUS_PORT"] == "1"
    (finding,) = refusal(text)
    assert finding.rule == "duplicate_key"
    assert '"OTEL_EBPF_PROMETHEUS_PORT"' in finding.detail and "line " in finding.detail, finding.detail


def test_a_duplicate_service_key_is_refused_as_duplicate_key():
    (finding,) = refusal(changed(good(), "  obi:\n", "  obi:\n    image: busybox\n  obi:\n"))
    assert finding.rule == "duplicate_key" and '"obi"' in finding.detail


def test_duplicates_are_found_in_flow_style_and_inside_lists_too():
    (finding,) = refusal("services: {prometheus: {user: a, user: b}}\n")
    assert finding.rule == "duplicate_key" and '"user"' in finding.detail
    (finding,) = refusal(changed(good(), PROM_SECURITY, "    security_opt: [{a: 1, a: 2}]\n" + PROM_MEM))
    assert finding.rule == "duplicate_key" and '"a"' in finding.detail


def test_files_that_are_not_yaml_are_refused_by_name():
    for text in ("name: [unclosed", "\tbroken: yes", "a: b\n- c\n", "a: 'unterminated\n", "a: b\n   c: d\n", "x: ["):
        (finding,) = refusal(text)
        assert (finding.rule, finding.service) == ("not_yaml", None), text
        assert finding.detail


def test_files_that_are_not_a_compose_are_refused_by_name():
    # a plain string at the top level parses as YAML ("::: not yaml at all [[[") but is not a compose file
    for text in ("", "- a\n- b\n", "just a string", "::: not yaml at all [[[", "42", "name: clockbot-kit\n",
                 "services: {}\n", "services: [prometheus]\n", "services: null\n", "services:\n  prometheus: null\n",
                 "services:\n  prometheus:\n  node-exporter: []\n", "services:\n  prometheus: {}\n  node-exporter: {}\n  obi: []\n"):
        (finding,) = refusal(text)
        assert (finding.rule, finding.service) == ("not_a_compose", None), (text, finding)
        assert finding.detail


# ---- the red line ---------------------------------------------------------------------------------------

def test_obi_red_line_must_appear_word_for_word():
    (finding,) = refusal(changed(good(), "The eBPF tier can read and write any process's memory on the host",
                                 "The eBPF tier can read any process's memory on the host"))
    assert (finding.service, finding.rule, finding.kind) == ("obi", "ebpf_red_line_missing", "refusal")
    assert generate.EBPF_RED_LINE in finding.detail
    (finding,) = refusal(good().replace(generate.EBPF_RED_LINE, "The eBPF tier is powerful."))
    assert finding.rule == "ebpf_red_line_missing"


# ---- the three choices ----------------------------------------------------------------------------------

def test_ebpf_is_on_exactly_when_the_obi_service_is_present():
    text = good()
    without_obi = text[: text.index("  obi:\n")] + text[text.index("volumes:\n  kit-tsdb"):]
    report = compose(without_obi)
    assert report.clean
    assert yaml.safe_load(report.expected_text) == yaml.safe_load(without_obi)
    # obi present but empty: the ports cannot be read
    (finding,) = refusal(changed(without_obi, "  node-exporter:\n", "  obi: {}\n  node-exporter:\n"))
    assert (finding.rule, finding.service) == ("bad_open_ports", "obi")


@pytest.mark.parametrize(
    ["value", "names"],
    [
        ('"<declared ports>"', "'<declared ports>'"),
        ('"80-443"', "'80-443'"),
        ('"http"', "'http'"),
        ('"0"', "'0'"),
        ('"65536"', "'65536'"),
        ('"80,80"', "80"),
        ('"80,,443"', "''"),
        ('""', "''"),
        ("80", "80"),
        ("[80, 443]", "[80, 443]"),
    ],
)
def test_bad_open_ports_are_refused_naming_the_value(value, names):
    text = changed(good(), OBI_ENV, "      OTEL_EBPF_OPEN_PORT: " + value + '\n      OTEL_EBPF_PROMETHEUS_PORT: "9400"\n')
    (finding,) = refusal(text)
    assert (finding.rule, finding.service, finding.kind) == ("bad_open_ports", "obi", "refusal")
    assert names in finding.detail, finding.detail
    assert '"80,443"' in finding.detail  # the detail says what to write


def test_sixty_five_open_ports_are_refused_and_sixty_four_are_not():
    many = ",".join(str(port) for port in range(1, 66))
    (finding,) = refusal(changed(good(), OBI_ENV, f'      OTEL_EBPF_OPEN_PORT: "{many}"\n      OTEL_EBPF_PROMETHEUS_PORT: "9400"\n'))
    assert finding.rule == "bad_open_ports" and "64" in finding.detail
    assert compose(good(open_ports=tuple(range(1, 65)))).clean


def test_a_missing_or_reshaped_port_setting_is_refused_as_bad_open_ports():
    for new in ('      OTEL_EBPF_PROMETHEUS_PORT: "9400"\n', "      - OTEL_EBPF_OPEN_PORT=80,443\n      - OTEL_EBPF_PROMETHEUS_PORT=9400\n"):
        (finding,) = refusal(changed(good(), OBI_ENV, new))
        assert (finding.rule, finding.service) == ("bad_open_ports", "obi"), finding.detail


def test_an_obi_environment_that_states_no_ports_is_refused_and_names_the_field():
    # a list spelling is a hand edit; when it does not even state the ports, the whole-file comparison cannot
    # run, so the refusal also names the hand-edited field itself (strict equality, lead call 2026-11-29)
    text = changed(good(), "    environment:\n" + OBI_ENV, '    environment: ["OTEL_EBPF_BPF_CONTEXT_PROPAGATION=disabled"]\n')
    findings = refusal(text)
    assert [f.rule for f in findings] == ["bad_open_ports", "differs_from_generated"]
    assert findings[1].detail.startswith("services.obi.environment: expected the generated mapping"), findings[1].detail
    assert "OTEL_EBPF_BPF_CONTEXT_PROPAGATION=disabled" in findings[1].detail, findings[1].detail
    # the list form that does state the port keeps the one bad_open_ports refusal (the test above)


@pytest.mark.parametrize(
    ["mount", "path"],
    [
        ("/data/:/host/data/:ro,rslave", "/data/"),
        ("//data:/host//data:ro,rslave", "//data"),
        ("/data/./x:/host/data/./x:ro,rslave", "/data/./x"),
        ("/data/../x:/host/data/../x:ro,rslave", "/data/../x"),
    ],
)
def test_a_kit_disk_path_not_in_normal_form_is_refused_naming_it(mount, path):
    text = changed(good(kit_disks=("/data",)), "      - /data:/host/data:ro,rslave\n", "      - " + mount + "\n")
    (finding,) = refusal(text)
    assert (finding.rule, finding.service) == ("bad_kit_disk", "node-exporter")
    assert f"kit disk '{path}'" in finding.detail and "normal form" in finding.detail, finding.detail


@pytest.mark.parametrize(
    ["mount", "needle"],
    [
        ("/etc:/host-etc", "'/etc:/host-etc'"),
        ("/data:/host/data:rw,rslave", "'/data:/host/data:rw,rslave'"),
        ("/data:/host/data:ro", "'/data:/host/data:ro'"),
        ("hostroot:/host", "'hostroot:/host'"),
        ("/run/containerd/containerd.sock:/c.sock", "'/run/containerd/containerd.sock:/c.sock'"),
        ("{type: bind, source: /run, target: /hostrun}", "'target': '/hostrun'"),
        ("{type: bind, source: /data, target: /host/data, read_only: false}", "'source': '/data', 'target': '/host/data', 'read_only': False"),
        ("{type: volume, source: x, target: /host/x}", "'type': 'volume'"),
        ("{type: bind, source: //, target: /host}", "'source': '//'"),
    ],
)
def test_a_mount_that_is_not_a_kit_disk_is_refused_naming_it(mount, needle):
    text = changed(good(), NE_VOLUMES, NE_VOLUMES + "      - " + mount + "\n")
    (finding,) = refusal(text)
    assert (finding.rule, finding.service) == ("bad_kit_disk", "node-exporter"), finding.detail
    assert needle in finding.detail, finding.detail


@pytest.mark.parametrize("escape", ["\\t", "\\x01", "\\x1f", "\\x7f"])
def test_a_kit_disk_with_a_control_character_is_refused_not_a_crash(escape):
    # the YAML escape decodes to a path the generator cannot write; verify must answer, not raise
    text = changed(good(), NE_VOLUMES, NE_VOLUMES + f'      - "/da{escape}ta:/host/da{escape}ta:ro,rslave"\n')
    findings = compose(text).findings
    assert findings and all(f.rule in RULES for f in findings), findings
    (finding,) = refusal(text)
    assert (finding.rule, finding.service) == ("bad_kit_disk", "node-exporter"), finding.detail
    assert "control character" in finding.detail, finding.detail


def test_a_kit_disk_with_a_backslash_or_quote_in_it_is_clean_when_written_as_the_generator_writes_it():
    for path in ("/a" + chr(92) + "b", '/a"b', "/a'b", "/my data", "/a #b", "/dätä"):
        assert compose(good(kit_disks=(path,)), kit_disks=(path,)).clean, path


def test_the_root_mount_with_read_write_off_in_long_form_is_a_difference():
    # the same mount as the generated one, spelled long with read_only false: the comparison names it
    (finding,) = refusal(changed(good(), NE_VOLUMES, "    volumes:\n      - {type: bind, source: /, target: /host, read_only: false}\n"))
    assert finding.detail == "services.node-exporter.volumes[0]: expected '/:/host:ro,rslave', found {'type': 'bind', 'source': '/', 'target': '/host', 'read_only': False}"


def test_a_kit_disk_listed_twice_is_refused():
    text = changed(good(kit_disks=("/data",)), "      - /data:/host/data:ro,rslave\n",
                   "      - /data:/host/data:ro,rslave\n      - /data:/host/data:ro,rslave\n")
    (finding,) = refusal(text)
    assert finding.rule == "bad_kit_disk" and "/data" in finding.detail and "twice" in finding.detail


def test_kit_disk_objects_with_a_path_are_read_like_plain_paths():
    hand = _no_root_mount_text()
    as_objects = compose(hand, kit_disks=(SimpleNamespace(path="/data", from_="kit"), SimpleNamespace(path="/var/log", from_="kit")))
    assert [(f.rule, f.detail) for f in as_objects.findings] == [
        (f.rule, f.detail) for f in compose(hand, kit_disks=("/data", "/var/log")).findings
    ]


# ---- the comparison -------------------------------------------------------------------------------------

# One change to the generated file (eBPF on, ports 80,443): an item on the kit map's section-5 list, or a
# look-alike of one. The refusal must name that item's dotted path with both values.
READ_ONLY = PROM_USER + "    read_only: true\n"
ITEMS = [
    ("privileged", NE_VOLUMES, NE_VOLUMES + "    privileged: true\n", "services.node-exporter.privileged: expected <absent>, found True"),
    ("privileged yes", NE_VOLUMES, NE_VOLUMES + "    privileged: yes\n", "services.node-exporter.privileged: expected <absent>, found True"),
    ("cap_add outside obi", PROM_TAIL, PROM_TAIL + "    cap_add:\n      - NET_RAW\n", "services.prometheus.cap_add: expected <absent>, found ['NET_RAW']"),
    ("obi capability", "      - CHECKPOINT_RESTORE\n", "      - CHECKPOINT_RESTORE\n      - SYS_ADMIN\n", "services.obi.cap_add[6]: expected <absent>, found 'SYS_ADMIN'"),
    ("missing cap_drop", "    read_only: true\n    cap_drop:\n      - ALL\n    security_opt:\n      - no-new-privileges:true\n" + PROM_MEM,
     "    read_only: true\n    security_opt:\n      - no-new-privileges:true\n" + PROM_MEM, "services.prometheus.cap_drop: expected ['ALL'], found <missing>"),
    ("root user", PROM_USER, PROM_USER.replace("65534:65534", "0:0"), 'services.prometheus.user: expected \'65534:65534\', found \'0:0\''),
    ("empty user", PROM_USER, PROM_USER.replace('"65534:65534"', '""'), "services.prometheus.user: expected '65534:65534', found ''"),
    ("no user", NE_USER, "      - --path.rootfs=/host\n", 'services.node-exporter.user: expected \'65534:65534\', found <missing>'),
    ("admin flag", "      - --storage.tsdb.retention.size=1GB\n", "      - --storage.tsdb.retention.size=1GB\n      - --web.enable-admin-api\n", "services.prometheus.command[4]: expected <absent>, found '--web.enable-admin-api'"),
    ("lifecycle flag", "      - --storage.tsdb.retention.size=1GB\n", "      - --storage.tsdb.retention.size=1GB\n      - --web.enable-lifecycle\n", "services.prometheus.command[4]: expected <absent>, found '--web.enable-lifecycle'"),
    ("rw root mount", NE_VOLUMES, NE_VOLUMES.replace("ro,rslave", "rw,rslave"), "services.node-exporter.volumes[0]: expected '/:/host:ro,rslave', found '/:/host:rw,rslave'"),
    ("root mount without rslave", NE_VOLUMES, NE_VOLUMES.replace("ro,rslave", "ro"), "services.node-exporter.volumes[0]: expected '/:/host:ro,rslave', found '/:/host:ro'"),
    ("docker sock", PROM_TAIL, PROM_TAIL + "      - /var/run/docker.sock:/var/run/docker.sock:ro\n", "services.prometheus.volumes[2]: expected <absent>, found '/var/run/docker.sock:/var/run/docker.sock:ro'"),
    ("containerd sock", PROM_TAIL, PROM_TAIL + "      - /run/containerd/containerd.sock:/c.sock\n", "services.prometheus.volumes[2]: expected <absent>, found '/run/containerd/containerd.sock:/c.sock'"),
    ("published port", PROM_MEM, PROM_MEM + '    ports: ["9090:9090"]\n', "services.prometheus.ports: expected <absent>, found ['9090:9090']"),
    ("published port long form", PROM_MEM, PROM_MEM + "    ports:\n      - target: 9090\n        published: 9090\n", "services.prometheus.ports: expected <absent>, found [{'target': 9090, 'published': 9090}]"),
    ("image without digest", generate.NODE_EXPORTER_IMAGE, "prom/node-exporter:v1.13.1", "services.node-exporter.image: expected 'prom/node-exporter:v1.13.1@sha256:"),
    ("context propagation", OBI_ENV, '      OTEL_EBPF_BPF_CONTEXT_PROPAGATION: "enabled"\n' + OBI_ENV, "services.obi.environment.OTEL_EBPF_BPF_CONTEXT_PROPAGATION: expected <absent>, found 'enabled'"),
    ("network mode host", PROM_MEM, PROM_MEM + "    network_mode: host\n", "services.prometheus.network_mode: expected <absent>, found 'host'"),
    ("seccomp unconfined", PROM_SECURITY, PROM_SECURITY.replace("      - no-new-privileges:true\n", "      - no-new-privileges:true\n      - seccomp=unconfined\n"), "services.prometheus.security_opt[1]: expected <absent>, found 'seccomp=unconfined'"),
    ("apparmor colon", PROM_SECURITY, PROM_SECURITY.replace("      - no-new-privileges:true\n", "      - no-new-privileges:true\n      - apparmor:unconfined\n"), "services.prometheus.security_opt[1]: expected <absent>, found 'apparmor:unconfined'"),
    ("no-new-privileges off", PROM_SECURITY, PROM_SECURITY.replace("no-new-privileges:true", "no-new-privileges:false"), "services.prometheus.security_opt[0]: expected 'no-new-privileges:true', found 'no-new-privileges:false'"),
    ("systempaths unconfined", PROM_SECURITY, PROM_SECURITY.replace("      - no-new-privileges:true\n", "      - no-new-privileges:true\n      - systempaths=unconfined\n"), "services.prometheus.security_opt[1]: expected <absent>, found 'systempaths=unconfined'"),
    ("pid host on prometheus", PROM_MEM, PROM_MEM + "    pid: host\n", "services.prometheus.pid: expected <absent>, found 'host'"),
    ("pid service ref on prometheus", PROM_MEM, PROM_MEM + '    pid: "service:node-exporter"\n', "services.prometheus.pid: expected <absent>, found 'service:node-exporter'"),
    ("extra group", NE_USER, NE_USER + '    group_add: ["999"]\n', "services.node-exporter.group_add: expected <absent>, found ['999']"),
    ("user with another gid", NE_USER, NE_USER.replace("65534:65534", "65534:999"), 'services.node-exporter.user: expected \'65534:65534\', found \'65534:999\''),
    ("user 00", PROM_USER, PROM_USER.replace("65534:65534", "00"), "services.prometheus.user: expected '65534:65534', found '00'"),
    ("user plus zero", PROM_USER, PROM_USER.replace('"65534:65534"', '"+0"'), "services.prometheus.user: expected '65534:65534', found '+0'"),
    ("user null", PROM_USER, PROM_USER.replace('"65534:65534"', "null"), "services.prometheus.user: expected '65534:65534', found None"),
    ("devices", PROM_MEM, PROM_MEM + '    devices: ["/dev/mem:/dev/mem"]\n', 'services.prometheus.devices: expected <absent>, found [\'/dev/mem:/dev/mem\']'),
    ("ipc host", PROM_MEM, PROM_MEM + "    ipc: host\n", "services.prometheus.ipc: expected <absent>, found 'host'"),
    ("cgroup host", PROM_MEM, PROM_MEM + "    cgroup: host\n", "services.prometheus.cgroup: expected <absent>, found 'host'"),
    ("userns host", PROM_MEM, PROM_MEM + "    userns_mode: host\n", "services.prometheus.userns_mode: expected <absent>, found 'host'"),
    ("volumes from", PROM_TAIL, PROM_TAIL + "    volumes_from: [holder]\n", "services.prometheus.volumes_from: expected <absent>, found ['holder']"),
    ("env file on obi", OBI_ENV_HEAD, "    env_file: [obi.env]\n" + OBI_ENV_HEAD, "services.obi.env_file: expected <absent>, found ['obi.env']"),
    ("extends", "  prometheus:\n", "  prometheus:\n    extends: {file: evil.yml, service: evil}\n", "services.prometheus.extends: expected <absent>, found {'file': 'evil.yml', 'service': 'evil'}"),
    ("entrypoint with the admin flag", "  prometheus:\n", '  prometheus:\n    entrypoint: ["/bin/prometheus", "--web.enable-admin-api"]\n', "services.prometheus.entrypoint: expected <absent>, found ['/bin/prometheus', '--web.enable-admin-api']"),
    ("obi mounts the host root read-only", OBI_ENV_HEAD, "    volumes:\n      - /:/host:ro\n" + OBI_ENV_HEAD, "services.obi.volumes: expected <absent>, found ['/:/host:ro']"),
    ("obi mounts /var/run", OBI_ENV_HEAD, "    volumes:\n      - /var/run:/hostrun\n" + OBI_ENV_HEAD, "services.obi.volumes: expected <absent>, found ['/var/run:/hostrun']"),
    ("extra service", "volumes:\n  kit-tsdb: {}\n", "  evil:\n    image: busybox\n    privileged: true\n    pid: host\nvolumes:\n  kit-tsdb: {}\n",
     "services.evil: expected <absent>, found {'image': 'busybox', 'privileged': True, 'pid': 'host'}"),
    ("extra top-level key", "name: clockbot-kit\n", "include:\n  - evil.yml\nname: clockbot-kit\n", "include: expected <absent>, found ['evil.yml']"),
    ("x- field", "name: clockbot-kit\n", "x-note: hello\nname: clockbot-kit\n", "x-note: expected <absent>, found 'hello'"),
    ("missing read_only", READ_ONLY, PROM_USER, "services.prometheus.read_only: expected True, found <missing>"),
    ("read_only off", READ_ONLY, PROM_USER + "    read_only: false\n", "services.prometheus.read_only: expected True, found False"),
    ("read_only as a string", READ_ONLY, PROM_USER + '    read_only: "true"\n', "services.prometheus.read_only: expected True, found 'true'"),
    ("project name changed", "name: clockbot-kit\n", "name: other\n", "name: expected 'clockbot-kit', found 'other'"),
    ("kit network not internal", "    internal: true\n", "    internal: false\n", "networks.kit.internal: expected True, found False"),
    ("tsdb volume with driver options", "  kit-tsdb: {}\n", "  kit-tsdb:\n    driver_opts:\n      type: tmpfs\n", "volumes.kit-tsdb.driver_opts: expected <absent>, found {'type': 'tmpfs'}"),
    ("command order", "      - --config.file=/etc/prometheus/prometheus.yml\n      - --storage.tsdb.path=/prometheus\n",
     "      - --storage.tsdb.path=/prometheus\n      - --config.file=/etc/prometheus/prometheus.yml\n",
     "services.prometheus.command[0]: expected '--config.file=/etc/prometheus/prometheus.yml', found '--storage.tsdb.path=/prometheus'"),
    ("mem_limit changed", PROM_MEM, "    mem_limit: 1g\n", "services.prometheus.mem_limit: expected '256m', found '1g'"),
]
ITEM_IDS = [item[0] for item in ITEMS]


@pytest.mark.parametrize(["item", "old", "new", "expected"], ITEMS, ids=ITEM_IDS)
def test_each_changed_item_is_refused_as_a_difference_naming_its_path(item, old, new, expected):
    mutated = changed(good(), old, new)
    findings = refusal(mutated)
    # the one fault, nothing else: a swap of two list items ("command order") is two positional differences of it
    assert len(findings) == (2 if item == "command order" else 1), (item, findings)
    finding = findings[0]
    assert (finding.rule, finding.kind) == ("differs_from_generated", "refusal"), (item, finding.detail)
    assert finding.detail.startswith(expected), (item, finding.detail)
    if expected.startswith("services."):
        assert finding.service == expected.split(": ", 1)[0].split(".")[1].split("[")[0], (item, finding.service)
    else:
        assert finding.service is None, (item, finding.service)
    assert all(f.rule == "differs_from_generated" and f.kind == "refusal" for f in findings), (item, findings)
    assert {f.service for f in findings} == {finding.service}, (item, findings)


def test_a_missing_service_is_a_difference():
    text = good()
    start, end = text.index("  node-exporter:\n"), text.index("  obi:\n")
    (finding,) = refusal(text[:start] + text[end:])
    assert finding.detail.startswith("services.node-exporter: expected {'image': 'prom/node-exporter")
    assert finding.detail.endswith(", found <missing>") and finding.service == "node-exporter"


def test_an_unquoted_user_is_the_same_string_and_clean_but_a_base_60_looking_one_is_not():
    # the review's edge note says PyYAML reads an unquoted 65534:65534 as a base-60 integer. It does not
    # (a later part must be 59 or less), so this is the generated string and the file is clean, as in Compose
    assert yaml.safe_load("65534:65534") == "65534:65534"
    assert compose(changed(good(), PROM_USER, PROM_USER.replace('"65534:65534"', "65534:65534"))).clean
    # a value YAML 1.1 does read as a number can never equal the generated string
    (finding,) = refusal(changed(good(), PROM_USER, PROM_USER.replace('"65534:65534"', "1:30")))
    assert finding.detail == "services.prometheus.user: expected '65534:65534', found 90"


def test_the_root_mount_and_a_kit_disk_in_long_form_are_differences_we_write_the_short_form():
    # one form is generated, the short one; the long spelling of the same mount is another structure
    long_root = "    volumes:\n      - {type: bind, source: /, target: /host, read_only: true, bind: {propagation: rslave}}\n"
    (finding,) = refusal(changed(good(), NE_VOLUMES, long_root))
    assert finding.detail.startswith("services.node-exporter.volumes[0]: expected '/:/host:ro,rslave', found {'type': 'bind', 'source': '/', 'target': '/host', 'read_only': True")
    long_disk = "      - {type: bind, source: /data, target: /host/data, read_only: true}\n"
    (finding,) = refusal(changed(good(kit_disks=("/data",)), "      - /data:/host/data:ro,rslave\n", long_disk))
    assert finding.detail.startswith("services.node-exporter.volumes[1]: expected '/data:/host/data:ro,rslave', found {'type': 'bind', 'source': '/data'")


def test_a_kit_disk_mount_written_before_the_root_mount_is_a_difference():
    order = "      - /:/host:ro,rslave\n      - /data:/host/data:ro,rslave\n"
    findings = refusal(changed(good(kit_disks=("/data",)), order, "      - /data:/host/data:ro,rslave\n      - /:/host:ro,rslave\n"))
    # a swap is a difference at both positions: every difference is named, in the order the walk meets them
    assert [f.detail for f in findings] == [
        "services.node-exporter.volumes[0]: expected '/:/host:ro,rslave', found '/data:/host/data:ro,rslave'",
        "services.node-exporter.volumes[1]: expected '/data:/host/data:ro,rslave', found '/:/host:ro,rslave'",
    ]


def test_three_differences_are_all_reported_in_the_order_the_walk_meets_them():
    text = changed(good(), PROM_MEM, "    mem_limit: 1g\n")
    text = changed(text, NE_VOLUMES, NE_VOLUMES.replace("ro,rslave", "rw,rslave"))
    text = changed(text, "name: clockbot-kit\n", "name: other\n")
    findings = refusal(text)
    assert [f.detail.split(": ", 1)[0] for f in findings] == [
        "name", "services.prometheus.mem_limit", "services.node-exporter.volumes[0]",
    ]
    assert {f.rule for f in findings} == {"differs_from_generated"}


def test_three_differences_in_three_services_give_three_findings_each_naming_its_path():
    text = changed(good(), generate.PROMETHEUS_IMAGE, "prom/prometheus:v1.0")
    text = changed(text, NE_VOLUMES, NE_VOLUMES + "    privileged: true\n")
    text = changed(text, OBI_ENV, OBI_ENV + '      OTEL_EBPF_EXTRA: "1"\n')
    findings = refusal(text)
    assert [f.rule for f in findings] == ["differs_from_generated"] * 3
    assert [f.service for f in findings] == ["prometheus", "node-exporter", "obi"]
    assert findings[0].detail.startswith("services.prometheus.image: expected 'prom/prometheus:v3.16.0@sha256:"), findings[0].detail
    assert findings[0].detail.endswith("found 'prom/prometheus:v1.0'"), findings[0].detail
    assert [f.detail for f in findings[1:]] == [
        "services.node-exporter.privileged: expected <absent>, found True",
        "services.obi.environment.OTEL_EBPF_EXTRA: expected <absent>, found '1'",
    ]


def test_the_three_kit_shapes_still_give_no_finding():
    assert compose(good(ebpf=False)).findings == ()                            # plain
    assert compose(good(ebpf=False, kit_disks=("/data",))).findings == ()      # plain --disk /data
    assert compose(good(kit_disks=("/data",))).findings == ()                  # --ebpf --open-ports 80,443 --disk /data
    assert compose(good()).findings == ()                                      # --ebpf --open-ports 80,443


def test_twelve_differences_show_ten_and_the_count_of_the_rest():
    # through the kit command's printing helper, which joins the findings for the owner
    from clockbot.setup import kit as kit_command
    text = good()
    extras = ("privileged", "pid", "ipc", "cgroup", "userns_mode", "network_mode",
              "ports", "devices", "volumes_from", "extends", "env_file", "shm_size")
    for key in reversed(extras):   # each insert lands first, so plant in reverse to keep the document order
        text = changed(text, "  prometheus:\n", f"  prometheus:\n    {key}: hand-edit\n")
    findings = refusal(text)
    assert len(findings) == 12
    lines = kit_command._findings(compose(text))
    assert len(lines) == 11 and lines[-1] == "and 2 more"
    assert [ln.split(": ", 2)[1] for ln in lines[:10]] == [f"services.prometheus.{key}" for key in extras[:10]]


def test_a_value_is_shown_cut_to_80_characters():
    text = changed(good(), "      - --storage.tsdb.retention.size=1GB\n", "      - --storage.tsdb.retention.size=1GB\n      - " + "--" + "x" * 200 + "\n")
    (finding,) = refusal(text)
    shown = finding.detail.split("found ", 1)[1]
    assert len(shown) == 80 and shown.endswith("...") and "x" * 60 in shown


def test_the_same_ports_with_a_leading_zero_are_a_difference_in_spelling():
    (finding,) = refusal(changed(good(), OBI_ENV, OBI_ENV.replace('"80,443"', '"080,443"')))
    assert finding.detail == 'services.obi.environment.OTEL_EBPF_OPEN_PORT: expected \'80,443\', found \'080,443\''


# ---- kit-disk coverage ----------------------------------------------------------------------------------

def test_kit_disk_not_covered_by_the_compose_is_reported_naming_the_path_as_coverage():
    report = compose(_no_root_mount_text(), kit_disks=("/data", "/var/log"))
    coverage = [f for f in report.findings if f.kind == "coverage"]
    assert [(f.rule, f.service, f.kind) for f in coverage] == [("kit_disk_not_mounted", "node-exporter", "coverage")]
    assert "/data" in coverage[0].detail and "/var/log" not in coverage[0].detail.split("(")[0]
    assert "ro,rslave" in coverage[0].detail
    assert not report.clean  # a coverage gap is still a finding


def test_rw_mount_does_not_count_as_kit_disk_coverage():
    report = compose(_no_root_mount_text().replace("/var/log:/host/var/log:ro", "/data:/host/data:rw"), kit_disks=("/data",))
    coverage = [f for f in report.findings if f.kind == "coverage"]
    assert [f.rule for f in coverage] == ["kit_disk_not_mounted"] and "/data" in coverage[0].detail


def test_kit_disk_without_the_root_mount_and_no_subtree_is_reported():
    text = _no_root_mount_text().replace('    volumes: ["/var/log:/host/var/log:ro"]\n', "")
    coverage = [f for f in compose(text, kit_disks=("/data",)).findings if f.kind == "coverage"]
    assert [f.rule for f in coverage] == ["kit_disk_not_mounted"] and "/data" in coverage[0].detail


def test_a_relative_kit_disk_path_is_reported_as_not_covered():
    coverage = [f for f in compose(good(), kit_disks=("data",)).findings if f.kind == "coverage"]
    assert [f.rule for f in coverage] == ["kit_disk_not_mounted"] and "absolute" in coverage[0].detail


def test_every_finding_names_a_rule_from_the_list():
    texts = [good(), good(ebpf=False), _no_root_mount_text(), "", ":::", "name: [", good().replace("kit-tsdb", "kit-$-tsdb"),
             "a: &x 1\nb: *x\n", "a: 1\na: 2\n"]
    for text in texts:
        for finding in compose(text, kit_disks=("/data", "x")).findings:
            assert finding.rule in RULES


def test_the_interpolation_detail_reads_cleanly_with_no_doubled_braces():
    (finding,) = refusal(changed(good(), PROM_MEM, "    privileged: ${KIT_PRIV:-true}\n" + PROM_MEM))
    assert "{{" not in finding.detail and "}}" not in finding.detail, finding.detail
    assert "Compose fills ${...} from the shell" in finding.detail, finding.detail


# ---- round 3 ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ["escape", "point"], [("\\x85", "U+0085"), ("\\u2028", "U+2028"), ("\\u2029", "U+2029"), ("\\u200b", "U+200B")],
    ids=["NEL", "LS", "PS", "zero-width-space"],
)
def test_a_kit_disk_with_an_invisible_character_is_refused_naming_its_code_point(escape, point):
    # the file the review built: YAML would fold NEL/LS/PS to a space and mount "/da ta"
    text = changed(good(), NE_VOLUMES, NE_VOLUMES + f'      - "/da{escape}ta:/host/da{escape}ta:ro,rslave"\n')
    (finding,) = refusal(text)
    assert (finding.rule, finding.service) == ("bad_kit_disk", "node-exporter"), finding.detail
    assert point in finding.detail, finding.detail


def test_finding_details_are_ascii_so_a_cp1252_console_cannot_crash():
    # a non-normal non-ASCII kit disk (bad_kit_disk), a non-ASCII extra mount (differs_from_generated),
    # a non-ASCII duplicate key, a non-ASCII open port, a non-ASCII `$` excerpt, a non-ASCII compose_config value
    texts = [
        changed(good(), NE_VOLUMES, NE_VOLUMES + '      - "/d\u00e4t\u00e4/:/host/d\u00e4t\u00e4/:ro,rslave"\n'),
        changed(good(), NE_VOLUMES, NE_VOLUMES + '      - "/d\u00e4t\u00e4\uff1a:/host/x:ro,rslave"\n'),
        changed(good(), PROM_TAIL, PROM_TAIL + '      - "/d\u00e4t\u00e4:/x"\n'),
        changed(good(), "  obi:\n", "  obi:\n    \u00e4: 1\n    \u00e4: 2\n"),
        changed(good(), OBI_ENV, OBI_ENV.replace('"80,443"', '"\u0668\u0660"')),
        changed(good(), PROM_MEM, "    mem_limit: \u00e4$\n" + PROM_MEM),
    ]
    for text in texts:
        findings = compose(text).findings
        assert findings, text
        for finding in findings:
            assert finding.detail.isascii(), finding.detail
    # the non-ASCII byte is shown as an escape, not dropped
    (finding,) = refusal(texts[2])
    assert "\\xe4" in finding.detail, finding.detail
    (finding,) = verify.compose_config({"a": "d\u00e4t\u00e4"}, {"a": "x"}).findings
    assert finding.detail.isascii() and "\\xe4" in finding.detail, finding.detail
