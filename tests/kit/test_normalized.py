"""The normalized second check, for `clockbot check`.

Compose resolves a file its own way (interpolation, profiles, defaults, relative paths). `verify.normalized`
runs `docker compose ... config` on one file and `verify.compose_config` compares two such outputs with the
same exact-difference rule as the raw check. Nothing here starts a container; `config` only parses.
The docker tests skip, with the reason, when docker is not on PATH.
"""
import copy

import pytest

from clockbot.kit import generate, verify

SMALL = {
    "name": "clockbot-kit",
    "services": {
        "prometheus": {"user": "65534:65534", "command": ["--config.file=/etc/prometheus/prometheus.yml", "--web.enable-lifecycle"],
                       "volumes": ["a"]},
        "node-exporter": {"pid": "host", "read_only": True},
    },
}


def _extra_key(c):
    c["services"]["prometheus"]["privileged"] = True


def _extra_service(c):
    c["services"]["evil"] = {"image": "busybox"}


def _missing_key(c):
    del c["services"]["prometheus"]["user"]


def _missing_service(c):
    del c["services"]["node-exporter"]


def _longer_list(c):
    c["services"]["prometheus"]["volumes"].append("b")


def _shorter_list(c):
    del c["services"]["prometheus"]["command"][1:]


def _other_list_item(c):
    c["services"]["prometheus"]["volumes"][0] = "b"


def _other_type(c):
    c["services"]["node-exporter"]["read_only"] = 1


def _other_top_level_value(c):
    c["name"] = "other"


def _nested_change(c):
    c["services"]["node-exporter"]["volumes"] = [{"type": "bind", "source": "/", "target": "/host", "read_only": False}]


def test_equal_configs_are_clean_even_with_another_key_order():
    reordered = {"services": {k: dict(reversed(list(v.items()))) for k, v in reversed(list(SMALL["services"].items()))}, "name": SMALL["name"]}
    report = verify.compose_config(SMALL, reordered)
    assert report.clean and report.findings == ()


def test_one_changed_value_names_the_dotted_path_and_both_values():
    owner = copy.deepcopy(SMALL)
    owner["services"]["prometheus"]["user"] = "0:0"
    (finding,) = verify.compose_config(owner, SMALL).findings
    assert (finding.service, finding.rule, finding.kind) == ("prometheus", "differs_from_generated", "refusal")
    assert finding.detail == 'services.prometheus.user: expected \'65534:65534\', found \'0:0\''


@pytest.mark.parametrize(
    ["mutate", "detail"],
    [
        (_extra_key, "services.prometheus.privileged: expected <absent>, found True"),
        (_extra_service, "services.evil: expected <absent>, found {'image': 'busybox'}"),
        (_missing_key, 'services.prometheus.user: expected \'65534:65534\', found <missing>'),
        (_missing_service, "services.node-exporter: expected {'pid': 'host', 'read_only': True}, found <missing>"),
        (_longer_list, "services.prometheus.volumes[1]: expected <absent>, found 'b'"),
        (_shorter_list, "services.prometheus.command[1]: expected '--web.enable-lifecycle', found <missing>"),
        (_other_list_item, "services.prometheus.volumes[0]: expected 'a', found 'b'"),
        (_other_type, "services.node-exporter.read_only: expected True, found 1"),
        (_other_top_level_value, "name: expected 'clockbot-kit', found 'other'"),
        (_nested_change, "services.node-exporter.volumes: expected <absent>, found [{'type': 'bind', 'source': '/', 'target': '/host', 'read_only': False}]"),
    ],
)
def test_each_kind_of_difference_is_named_by_its_path(mutate, detail):
    owner = copy.deepcopy(SMALL)
    mutate(owner)
    (finding,) = verify.compose_config(owner, SMALL).findings
    assert (finding.rule, finding.detail) == ("differs_from_generated", detail)


def test_a_nested_change_inside_a_list_item_is_named_by_its_path():
    expected = copy.deepcopy(SMALL)
    expected["services"]["node-exporter"]["volumes"] = [{"type": "bind", "source": "/", "target": "/host", "read_only": True}]
    owner = copy.deepcopy(expected)
    owner["services"]["node-exporter"]["volumes"][0]["read_only"] = False
    (finding,) = verify.compose_config(owner, expected).findings
    assert finding.detail == "services.node-exporter.volumes[0].read_only: expected True, found False"
    assert finding.service == "node-exporter"


def test_a_long_value_is_shown_cut_to_80_characters():
    owner = copy.deepcopy(SMALL)
    expected = copy.deepcopy(SMALL)
    expected["services"]["prometheus"]["user"] = "u" * 300
    (finding,) = verify.compose_config(owner, expected).findings
    shown = finding.detail.split("expected ", 1)[1].split(", found", 1)[0]
    assert len(shown) == 80 and shown.endswith("...") and "u" * 60 in shown


# ---- through docker compose config ---------------------------------------------------------------------

SERVICES = {"prometheus", "node-exporter", "obi"}


def _golden():
    return generate.compose_text(ebpf=True, open_ports=(80, 443), kit_disks=("/data",))


def _write(path, text=None):
    text = _golden() if text is None else text
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _mount_fields(volume):
    """The mount fields that matter, whatever Compose version printed them: Compose 2.40 adds
    `bind.create_host_path: true` to each short-form bind, Compose 5 does not."""
    return {
        "type": volume["type"], "source": volume["source"], "target": volume["target"],
        "read_only": volume.get("read_only"), "propagation": volume.get("bind", {}).get("propagation"),
    }


def _read_only_rslave(source, target):
    return {"type": "bind", "source": source, "target": target, "read_only": True, "propagation": "rslave"}


def _check_the_golden_as_compose_prints_it(found):
    assert found["name"] == "clockbot-kit"
    # obi too: it sits behind a profile, so the command names the profile and Compose resolves it
    assert set(found["services"]) == SERVICES
    assert [_mount_fields(v) for v in found["services"]["node-exporter"]["volumes"]] == [
        _read_only_rslave("/", "/host"), _read_only_rslave("/data", "/host/data"),
    ]


def _as_compose_2_40_prints_it(config):
    config = copy.deepcopy(config)
    for service in config["services"].values():
        for volume in service.get("volumes", []):
            if volume["type"] == "bind":
                volume["bind"]["create_host_path"] = True
    return config


def test_the_golden_assertions_hold_for_both_shapes_compose_prints_the_mounts():
    # no docker needed: the same config as Compose 5 prints it and as Compose 2.40.3 prints it
    shape_5 = {
        "name": "clockbot-kit",
        "services": {
            "prometheus": {"volumes": [{"type": "volume", "source": "kit-tsdb", "target": "/prometheus", "volume": {}}]},
            "obi": {},
            "node-exporter": {"volumes": [
                {"type": "bind", "source": "/", "target": "/host", "read_only": True, "bind": {"propagation": "rslave"}},
                {"type": "bind", "source": "/data", "target": "/host/data", "read_only": True, "bind": {"propagation": "rslave"}},
            ]},
        },
    }
    _check_the_golden_as_compose_prints_it(shape_5)
    shape_240 = _as_compose_2_40_prints_it(shape_5)
    assert shape_240["services"]["node-exporter"]["volumes"][0]["bind"]["create_host_path"] is True
    _check_the_golden_as_compose_prints_it(shape_240)
    # known bad: a read-write mount, a wrong propagation, a missing kit disk each fail the same assertion
    for mutate in (
        lambda c: c["services"]["node-exporter"]["volumes"][1].update(read_only=False),
        lambda c: c["services"]["node-exporter"]["volumes"][0]["bind"].update(propagation="shared"),
        lambda c: c["services"]["node-exporter"]["volumes"].pop(),
    ):
        bad = copy.deepcopy(shape_240)
        mutate(bad)
        with pytest.raises(AssertionError):
            _check_the_golden_as_compose_prints_it(bad)


def test_normalized_reads_the_whole_golden_through_docker_compose_config(tmp_path):
    path = _write(tmp_path / "compose.yml")
    found, reason = verify.normalized_with_reason(path)
    if found is None:
        pytest.skip(f"normalized check not run: {reason}")
    _check_the_golden_as_compose_prints_it(found)
    assert verify.normalized(path) == found
    # the owner's file and the regenerated one, run through this same Compose, read equal whatever its version
    regenerated = _write(tmp_path / "regenerated" / "compose.yml")
    expected, reason = verify.normalized_with_reason(regenerated, project_directory=tmp_path)
    if expected is None:
        pytest.skip(f"normalized check not run: {reason}")
    assert verify.compose_config(found, expected).clean


def test_the_regenerated_file_from_another_folder_reads_the_same(tmp_path):
    owner = _write(tmp_path / "compose.yml")
    expected_file = _write(tmp_path / "expected" / "compose.yml")
    found, reason = verify.normalized_with_reason(owner)
    expected, reason2 = verify.normalized_with_reason(expected_file, project_directory=tmp_path)
    if found is None or expected is None:
        pytest.skip(f"normalized check not run: {reason or reason2}")
    assert verify.compose_config(found, expected).clean
    # without project_directory the relative bind resolves against the other folder: a difference names it
    elsewhere, _ = verify.normalized_with_reason(expected_file)
    (finding,) = verify.compose_config(found, elsewhere).findings
    assert finding.detail.startswith("services.prometheus.volumes[0].source: expected ")


def test_a_change_compose_sees_in_the_owner_file_is_a_difference(tmp_path):
    path = _write(tmp_path / "compose.yml")
    found, reason = verify.normalized_with_reason(path)
    if found is None:
        pytest.skip(f"normalized check not run: {reason}")
    owner = copy.deepcopy(found)
    owner["services"]["prometheus"]["user"] = "0:0"
    (finding,) = verify.compose_config(owner, found).findings
    assert finding.detail == 'services.prometheus.user: expected \'65534:65534\', found \'0:0\''  # expected = regenerated


def test_normalized_returns_none_with_a_reason_when_docker_cannot_read_the_file(tmp_path):
    broken = _write(tmp_path / "broken.yml", "services:\n  prometheus:\n    cap_add: SYS_ADMIN\n")
    config, reason = verify.normalized_with_reason(broken)
    assert config is None and isinstance(reason, str) and reason
    assert verify.normalized(broken) is None
    assert verify.normalized(tmp_path / "missing.yml") is None


def test_normalized_takes_a_path_with_shell_characters_as_one_argument(tmp_path):
    path = _write(tmp_path / "a b&c;d" / "compose.yml")
    found, reason = verify.normalized_with_reason(path)
    if found is None:
        pytest.skip(f"normalized check not run: {reason}")
    assert set(found["services"]) == SERVICES
