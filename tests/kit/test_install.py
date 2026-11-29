"""P5-9: tools/kit_install.py, the installer for the kit without Docker.

Every test writes only under a temporary root folder the test creates (`--root`); nothing here touches this
machine's real root, runs systemd, or reaches the network (the fetch function is the test's own). The pins are
fake ones whose sha256 matches fake tarballs the test builds, because the real pins name real releases.
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import os
import tarfile
from pathlib import Path

import pytest

from clockbot.kit import EBPF_RED_LINE, units, verify_units
from clockbot.kit.units import Pin

TOOL = Path(__file__).resolve().parents[2] / "tools" / "kit_install.py"
spec = importlib.util.spec_from_file_location("kit_install_tool", TOOL)
kit_install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kit_install)

BASE = "https://example.invalid/releases"


def tarball(members: dict[str, bytes], kind: dict[str, bytes] | None = None) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class World:
    """Fake pins, the tarballs they name, and a fetch function that serves them (and records every call)."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.calls: list[str] = []
        self.pins: dict[str, Pin] = {}
        for name, version, binary, flat in (("prometheus", "9.1.0", "prometheus", False),
                                            ("node_exporter", "9.2.0", "node_exporter", False),
                                            ("obi", "9.3.0", "obi", True)):
            for arch in ("amd64", "arm64"):
                stem = f"{name}-{version}.linux-{arch}" if not flat else f"{name}-v{version}-linux-{arch}"
                member = binary if flat else f"{stem}/{binary}"
                data = tarball({member: f"#!fake {name} {arch}\n".encode()})
                self.files[f"{BASE}/{name}/{stem}.tar.gz"] = data
        for name, version, binary, flat in (("prometheus", "9.1.0", "prometheus", False),
                                            ("node_exporter", "9.2.0", "node_exporter", False),
                                            ("obi", "9.3.0", "obi", True)):
            files = {}
            for arch in ("amd64", "arm64"):
                stem = f"{name}-{version}.linux-{arch}" if not flat else f"{name}-v{version}-linux-{arch}"
                data = self.files[f"{BASE}/{name}/{stem}.tar.gz"]
                files[arch] = (f"{stem}.tar.gz", hashlib.sha256(data).hexdigest())
            sums = None
            if name == "obi":
                sums = "SHA256SUMS"
            self.pins[name] = Pin(name=name, version=version, binary=binary, files=files, base_url=f"{BASE}/{name}",
                                  flat=flat, sums_name=sums)
        self.publish_sums()

    def publish_sums(self):
        pin = self.pins["obi"]
        text = "".join(f"{sha}  {filename}\n" for filename, sha in pin.files.values())
        self.files[f"{pin.base_url}/SHA256SUMS"] = text.encode()

    def fetch(self, url: str, max_bytes: int) -> bytes:
        self.calls.append(url)
        assert max_bytes > 0
        if url not in self.files:
            raise OSError(f"404 for {url}")
        return self.files[url]

    def env(self, **overrides) -> "kit_install.Env":
        base = dict(fetch=self.fetch, pins=self.pins, machine="x86_64", system="Linux", kernel_release="6.8.0-45-generic",
                    btf_present=True, read_version=lambda binary: None)
        base.update(overrides)
        return kit_install.Env(**base)


@pytest.fixture
def world():
    return World()


def run(argv, env, root, capsys, *extra):
    code = kit_install.main([*argv, "--root", str(root), *extra], env)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def tree(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(str(p.relative_to(root)).replace(os.sep, "/") for p in root.rglob("*"))


def forbid_network(url, max_bytes):
    raise AssertionError(f"the dry run reached the network: {url}")


# ---- a dry run is the default ----------------------------------------------------------------------------

def test_without_write_it_is_a_dry_run_that_writes_and_downloads_nothing(world, tmp_path, capsys):
    root = tmp_path / "root"
    code, out, err = run([], world.env(fetch=forbid_network), root, capsys)
    assert code == 0, err
    assert not root.exists()
    assert "dry run" in out and "--write" in out


def test_the_dry_run_prints_every_file_it_would_write_and_where(world, tmp_path, capsys):
    root = tmp_path / "root"
    code, out, err = run(["--ebpf", "--ports", "80,443"], world.env(fetch=forbid_network), root, capsys)
    assert code == 0, err
    for name, text in units.unit_files(ebpf=True, open_ports=[80, 443]).items():
        assert f"/etc/systemd/system/{name}" in out and text in out
    assert "/etc/clockbot-kit/prometheus.yml" in out and units.host_prometheus_config(True) in out
    for pin in world.pins.values():
        assert pin.url("amd64") in out and pin.files["amd64"][1] in out


def test_the_dry_run_does_not_say_it_installed_anything(world, tmp_path, capsys):
    _, out, _ = run([], world.env(fetch=forbid_network), tmp_path / "root", capsys)
    assert "wrote" not in out.lower() and "installed" not in out.lower().replace("not installed", "")


def test_the_real_pins_appear_in_the_default_dry_run(tmp_path, capsys):
    env = kit_install.default_env()
    env = kit_install.Env(**{**env.__dict__, "fetch": forbid_network, "machine": "x86_64", "system": "Linux"})
    code, out, err = run([], env, tmp_path / "root", capsys)
    assert code == 0, err
    for name in ("prometheus", "node_exporter"):
        assert units.PINS[name].files["amd64"][1] in out
        assert units.PINS[name].url("amd64") in out


# ---- --write ----------------------------------------------------------------------------------------------

def test_write_puts_every_file_under_the_root_and_the_units_verify_clean(world, tmp_path, capsys):
    root = tmp_path / "root"
    code, out, err = run(["--write", "--ebpf", "--ports", "80,443"], world.env(), root, capsys)
    assert code == 0, err
    assert (root / "etc/clockbot-kit/prometheus.yml").read_text(encoding="utf-8") == units.host_prometheus_config(True)
    for name, text in units.unit_files(ebpf=True, open_ports=[80, 443]).items():
        assert (root / "etc/systemd/system" / name).read_text(encoding="utf-8") == text
    assert verify_units.directory(root / "etc/systemd/system").clean
    assert (root / "opt/clockbot-kit/prometheus-9.1.0/prometheus").read_bytes().startswith(b"#!fake prometheus amd64")
    assert (root / "opt/clockbot-kit/node_exporter-9.2.0/node_exporter").exists()
    assert (root / "opt/clockbot-kit/obi-9.3.0/obi").exists()
    assert not any(p.suffix == ".gz" for p in root.rglob("*")), "the tarballs are not kept"


def test_write_in_tier1_makes_no_obi_files(world, tmp_path, capsys):
    root = tmp_path / "root"
    code, _, err = run(["--write"], world.env(), root, capsys)
    assert code == 0, err
    assert not any("obi" in path for path in tree(root))
    assert not any("obi" in url for url in world.calls)


@pytest.mark.skipif(os.name == "nt", reason="file modes are a POSIX matter")
def test_binaries_are_executable_and_not_writable_by_the_service_user(world, tmp_path, capsys):
    root = tmp_path / "root"
    run(["--write"], world.env(), root, capsys)
    mode = (root / "opt/clockbot-kit/prometheus-9.1.0/prometheus").stat().st_mode & 0o777
    assert mode == 0o755
    assert (root / "etc/systemd/system/clockbot-kit-prometheus.service").stat().st_mode & 0o777 == 0o644


def test_write_prints_the_files_and_the_commands_it_leaves_to_the_owner(world, tmp_path, capsys):
    root = tmp_path / "root"
    _, out, _ = run(["--write", "--ebpf", "--ports", "80"], world.env(), root, capsys)
    assert units.unit_files(ebpf=True, open_ports=[80])["clockbot-kit-prometheus.service"] in out
    assert "useradd" in out and "daemon-reload" in out and "enable --now" in out
    assert "http://127.0.0.1:9090" in out
    assert EBPF_RED_LINE in out


def test_tier1_does_not_print_the_red_line(world, tmp_path, capsys):
    _, out, _ = run(["--write"], world.env(), tmp_path / "root", capsys)
    assert EBPF_RED_LINE not in out


def test_the_installer_runs_no_command_of_its_own(world, tmp_path, capsys, monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("the installer started a process"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("the installer started a process"))
    assert run(["--write", "--ebpf", "--ports", "80"], world.env(), tmp_path / "root", capsys)[0] == 0


def test_arm64_uses_the_arm64_files(world, tmp_path, capsys):
    root = tmp_path / "root"
    code, _, err = run(["--write"], world.env(machine="aarch64"), root, capsys)
    assert code == 0, err
    assert all("arm64" in url for url in world.calls)
    assert b"arm64" in (root / "opt/clockbot-kit/prometheus-9.1.0/prometheus").read_bytes()


def test_an_arch_flag_overrides_the_machine(world, tmp_path, capsys):
    code, out, _ = run(["--arch", "arm64"], world.env(fetch=forbid_network, machine="x86_64"), tmp_path / "root", capsys)
    assert code == 0 and "linux-arm64" in out


def test_an_architecture_without_a_pin_is_refused_naming_the_supported_ones(world, tmp_path, capsys):
    code, out, err = run(["--write"], world.env(machine="riscv64"), tmp_path / "root", capsys)
    assert code == 2 and "riscv64" in err and "amd64" in err and "arm64" in err
    assert not (tmp_path / "root").exists() and world.calls == []


# ---- a wrong sha256 is refused (known-bad) -----------------------------------------------------------------

def test_a_tarball_with_a_wrong_sha256_is_refused_and_nothing_is_written(world, tmp_path, capsys):
    pin = world.pins["node_exporter"]
    filename, sha = pin.files["amd64"]
    url = pin.url("amd64")
    world.files[url] = world.files[url] + b"x"          # one byte more: the pinned hash no longer matches
    root = tmp_path / "root"
    code, out, err = run(["--write"], world.env(), root, capsys)
    assert code == 2
    assert filename in err and sha in err and hashlib.sha256(world.files[url]).hexdigest() in err
    assert tree(root) == [], "nothing may be written when any tarball fails its check"


def test_the_first_tarball_good_and_the_last_bad_still_writes_nothing(world, tmp_path, capsys):
    url = world.pins["obi"].url("amd64")
    world.files[url] = b"not the release"
    root = tmp_path / "root"
    code, _, err = run(["--write", "--ebpf", "--ports", "80"], world.env(), root, capsys)
    assert code == 2 and "obi" in err
    assert tree(root) == []


def test_a_release_whose_sums_file_disagrees_with_the_pin_is_refused(world, tmp_path, capsys):
    pin = world.pins["obi"]
    filename, sha = pin.files["amd64"]
    sums = world.files[f"{pin.base_url}/SHA256SUMS"].decode().replace(sha, "0" * 64)
    world.files[f"{pin.base_url}/SHA256SUMS"] = sums.encode()
    root = tmp_path / "root"
    code, _, err = run(["--write", "--ebpf", "--ports", "80"], world.env(), root, capsys)
    assert code == 2 and "SHA256SUMS" in err and sha in err
    assert tree(root) == []


def test_a_sums_file_that_does_not_list_the_tarball_is_refused(world, tmp_path, capsys):
    pin = world.pins["obi"]
    world.files[f"{pin.base_url}/SHA256SUMS"] = b"\n"
    code, _, err = run(["--write", "--ebpf", "--ports", "80"], world.env(), tmp_path / "root", capsys)
    assert code == 2 and "SHA256SUMS" in err and tree(tmp_path / "root") == []


def test_a_download_that_fails_is_refused_naming_the_url_and_writes_nothing(world, tmp_path, capsys):
    del world.files[world.pins["prometheus"].url("amd64")]
    root = tmp_path / "root"
    code, _, err = run(["--write"], world.env(), root, capsys)
    assert code == 1 and world.pins["prometheus"].url("amd64") in err
    assert tree(root) == []


# ---- a hostile tarball (its sha256 matches the pin, so the content is the question) -----------------------

def pinned_world_with(world, name, data):
    pin = world.pins[name]
    filename, _ = pin.files["amd64"]
    world.files[pin.url("amd64")] = data
    files = dict(pin.files)
    files["amd64"] = (filename, hashlib.sha256(data).hexdigest())
    world.pins[name] = Pin(**{**pin.__dict__, "files": files})
    world.publish_sums()


def symlink_tarball(top: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo(f"{top}/prometheus")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/shadow"
        tar.addfile(info)
    return buffer.getvalue()


def special_tarball(top: str, kind: bytes, linkname: str = "") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo(f"{top}/prometheus")
        info.type = kind
        info.linkname = linkname
        tar.addfile(info)
    return buffer.getvalue()


TOP = "prometheus-9.1.0.linux-amd64"


@pytest.fixture(autouse=True)
def nothing_extracts_to_disk(monkeypatch):
    """The installer reads the one binary it wants into a staging file by its exact name. It never calls
    TarFile.extract / extractall (which honour the names inside a tarball) or makelink: a regression to those would
    write wherever a hostile member name says (tar-slip), and this fails the test the moment it is called."""
    def forbidden(*args, **kwargs):
        pytest.fail("the installer extracted a tar member to disk by the name inside the tarball")
    for name in ("extract", "extractall", "_extract_member", "makelink"):
        monkeypatch.setattr(tarfile.TarFile, name, forbidden)


@pytest.mark.parametrize("label, data, reason", [
    ("the binary is missing", tarball({f"{TOP}/other": b"x"}), "holds no"),
    ("the binary is under another folder", tarball({f"../{TOP}/prometheus": b"x"}), "holds no"),
    ("the binary is a symlink to a system file", special_tarball(TOP, tarfile.SYMTYPE, "/etc/shadow"), "not a plain file"),
    ("the binary is a hard link", special_tarball(TOP, tarfile.LNKTYPE, f"{TOP}/other"), "not a plain file"),
    ("the binary is a directory", special_tarball(TOP, tarfile.DIRTYPE), "not a plain file"),
    ("not a gzip tarball", b"this is not a tar file", "not a gzip"),
    ("the binary is empty", tarball({f"{TOP}/prometheus": b""}), "empty"),
], ids=lambda v: v if isinstance(v, str) and " " in v and len(v) > 12 else "")
def test_a_tarball_that_is_not_what_the_pin_names_is_refused_for_its_reason_and_nothing_is_written(
        world, tmp_path, capsys, label, data, reason):
    pinned_world_with(world, "prometheus", data)
    root = tmp_path / "root"
    code, _, err = run(["--write"], world.env(), root, capsys)
    assert code == 2, label
    assert "prometheus" in err and reason in err, (label, err)
    assert list(tmp_path.rglob("*")) == [], f"{label}: something was written under the test folder"


def test_members_that_try_to_escape_are_ignored_and_only_the_binary_is_written(world, tmp_path, capsys):
    data = tarball({"../../escaped.txt": b"x", "/abs-escaped.txt": b"x", f"{TOP}/prometheus": b"#!real\n"})
    pinned_world_with(world, "prometheus", data)
    root = tmp_path / "root"
    code, _, err = run(["--write"], world.env(), root, capsys)
    assert code == 0, err
    assert not [p for p in tmp_path.rglob("*") if "escaped" in p.name]
    assert (root / "opt/clockbot-kit/prometheus-9.1.0/prometheus").read_bytes() == b"#!real\n"
    assert all(p.is_relative_to(root) for p in tmp_path.rglob("*") if p != root)


def test_a_binary_over_the_size_limit_is_refused(world, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(kit_install, "MAX_BINARY_BYTES", 8)
    code, _, err = run(["--write"], world.env(), tmp_path / "root", capsys)
    assert code == 2 and "8 bytes" in err and tree(tmp_path / "root") == []


# ---- files that are already there --------------------------------------------------------------------------

def test_a_second_run_changes_nothing_and_says_so(world, tmp_path, capsys):
    root = tmp_path / "root"
    assert run(["--write"], world.env(), root, capsys)[0] == 0
    before = {p: (root / p).read_bytes() for p in tree(root) if (root / p).is_file()}
    world.calls.clear()
    code, out, err = run(["--write"], world.env(), root, capsys)
    assert code == 0, err
    assert {p: (root / p).read_bytes() for p in tree(root) if (root / p).is_file()} == before
    assert world.calls == [], "binaries that are already there are not downloaded again"
    assert "already" in out


def test_a_file_the_owner_changed_is_refused_not_overwritten(world, tmp_path, capsys):
    root = tmp_path / "root"
    run(["--write"], world.env(), root, capsys)
    config = root / "etc/clockbot-kit/prometheus.yml"
    config.write_text("# mine\n", encoding="utf-8")
    code, _, err = run(["--write"], world.env(), root, capsys)
    assert code == 2 and "prometheus.yml" in err and "--force" in err
    assert config.read_text(encoding="utf-8") == "# mine\n"


def test_force_overwrites_the_changed_file(world, tmp_path, capsys):
    root = tmp_path / "root"
    run(["--write"], world.env(), root, capsys)
    config = root / "etc/clockbot-kit/prometheus.yml"
    config.write_text("# mine\n", encoding="utf-8")
    assert run(["--write", "--force"], world.env(), root, capsys)[0] == 0
    assert config.read_text(encoding="utf-8") == units.host_prometheus_config()


def test_the_dry_run_reports_a_file_that_would_be_refused(world, tmp_path, capsys):
    root = tmp_path / "root"
    run(["--write"], world.env(), root, capsys)
    (root / "etc/systemd/system/clockbot-kit-prometheus.service").write_text("[Service]\nUser=root\n", encoding="utf-8")
    code, _, err = run([], world.env(fetch=forbid_network), root, capsys)
    assert code == 2 and "clockbot-kit-prometheus.service" in err


def test_a_write_that_the_system_refuses_says_to_run_with_sudo(world, tmp_path, capsys, monkeypatch):
    def deny(path, data, mode):
        raise PermissionError(13, "Permission denied", str(path))
    monkeypatch.setattr(kit_install, "write_atomic", deny)
    code, _, err = run(["--write"], world.env(), tmp_path / "root", capsys)
    assert code == 1 and "sudo" in err and "Permission denied" in err


# ---- the eBPF tier: its own limits -------------------------------------------------------------------------

def test_ebpf_needs_ports(world, tmp_path, capsys):
    code, _, err = run(["--ebpf"], world.env(fetch=forbid_network), tmp_path / "root", capsys)
    assert code == 2 and "--ports" in err


def test_ports_need_ebpf(world, tmp_path, capsys):
    code, _, err = run(["--ports", "80"], world.env(fetch=forbid_network), tmp_path / "root", capsys)
    assert code == 2 and "--ebpf" in err


@pytest.mark.parametrize("ports", ["0", "65536", "80,80", "80;1", "", "80,"])
def test_a_bad_port_list_is_refused_naming_the_limit(world, tmp_path, capsys, ports):
    code, _, err = run(["--ebpf", "--ports", ports], world.env(fetch=forbid_network), tmp_path / "root", capsys)
    assert code == 2 and ("1 to 65535" in err or "twice" in err), err


def test_obi_as_root_needs_ebpf_and_writes_a_root_unit(world, tmp_path, capsys):
    code, _, err = run(["--obi-as-root"], world.env(fetch=forbid_network), tmp_path / "root", capsys)
    assert code == 2 and "--ebpf" in err
    root = tmp_path / "root"
    assert run(["--write", "--ebpf", "--ports", "80", "--obi-as-root"], world.env(), root, capsys)[0] == 0
    text = (root / "etc/systemd/system/clockbot-kit-obi.service").read_text(encoding="utf-8")
    assert "User=root\n" in text and verify_units.unit("clockbot-kit-obi.service", text).clean


@pytest.mark.parametrize("kernel, ok", [("5.7.19", False), ("5.8.0", True), ("5.8.0-generic", True), ("6.8.0-45-generic", True),
                                       ("4.18.0-553.el8_10.x86_64", False), ("5.10.0-1017-azure", True)])
def test_ebpf_needs_linux_5_8_or_later(world, tmp_path, capsys, kernel, ok):
    root = tmp_path / "root"
    code, _, err = run(["--write", "--ebpf", "--ports", "80"], world.env(kernel_release=kernel), root, capsys)
    if ok:
        assert code == 0, err
    else:
        assert code == 2 and "5.8" in err and kernel in err
        assert tree(root) == []


def test_ebpf_needs_btf(world, tmp_path, capsys):
    code, _, err = run(["--write", "--ebpf", "--ports", "80"], world.env(btf_present=False), tmp_path / "root", capsys)
    assert code == 2 and "/sys/kernel/btf/vmlinux" in err and tree(tmp_path / "root") == []


def test_a_kernel_text_that_cannot_be_read_is_refused_for_ebpf(world, tmp_path, capsys):
    code, _, err = run(["--write", "--ebpf", "--ports", "80"], world.env(kernel_release="weird"), tmp_path / "root", capsys)
    assert code == 2 and "weird" in err


def test_tier1_does_not_look_at_the_kernel(world, tmp_path, capsys):
    code, _, err = run(["--write"], world.env(kernel_release="3.10.0", btf_present=False), tmp_path / "root", capsys)
    assert code == 0, err


# ---- the real root --------------------------------------------------------------------------------------------

def test_write_to_the_real_root_needs_linux(world, capsys):
    code = kit_install.main(["--write"], world.env(system="Windows", fetch=forbid_network))
    out = capsys.readouterr()
    assert code == 2 and "Linux" in out.err and "Windows" in out.err


def test_a_dry_run_names_nothing_wrong_on_another_system(world, capsys):
    assert kit_install.main([], world.env(system="Windows", fetch=forbid_network)) == 0


# ---- the --apt path -------------------------------------------------------------------------------------------

SENTINEL = b"# the owner's own prometheus.yml\nscrape_configs: []\n"


def seed_distro_files(root: Path):
    (root / "etc/prometheus").mkdir(parents=True)
    (root / "etc/prometheus/prometheus.yml").write_bytes(SENTINEL)
    (root / "etc/default").mkdir(parents=True)
    (root / "etc/default/prometheus").write_bytes(b'ARGS=""\n')
    (root / "etc/default/prometheus-node-exporter").write_bytes(b'ARGS=""\n')


def distro_snapshot(root: Path) -> dict[str, bytes]:
    return {p: (root / p).read_bytes() for p in tree(root) if (root / p).is_file() and (p.startswith("etc/prometheus") or p.startswith("etc/default"))}


def test_apt_dry_run_prints_the_command_the_jobs_and_the_args_and_writes_nothing(world, tmp_path, capsys):
    root = tmp_path / "root"
    code, out, err = run(["--apt"], world.env(fetch=forbid_network), root, capsys)
    assert code == 0, err
    assert not root.exists()
    assert "apt install prometheus prometheus-node-exporter" in out
    for text in units.apt_files().values():
        assert text in out
    assert "dry run" in out


def test_apt_write_never_writes_the_distro_config_files_known_bad_target(world, tmp_path, capsys):
    root = tmp_path / "root"
    seed_distro_files(root)
    before = distro_snapshot(root)
    code, out, err = run(["--apt", "--write"], world.env(fetch=forbid_network), root, capsys)
    assert code == 0, err
    assert distro_snapshot(root) == before, "an owner's distro config file changed"
    assert (root / "etc/prometheus/prometheus.yml").read_bytes() == SENTINEL
    written = [p for p in tree(root) if p not in before and (root / p).is_file()]
    assert written and all(p.startswith("etc/clockbot-kit/apt/") for p in written), written
    for name, text in units.apt_files().items():
        assert (root / "etc/clockbot-kit/apt" / name).read_text(encoding="utf-8") == text


def test_apt_write_creates_no_distro_folder_when_there_is_none(world, tmp_path, capsys):
    root = tmp_path / "root"
    assert run(["--apt", "--write"], world.env(fetch=forbid_network), root, capsys)[0] == 0
    assert not (root / "etc/prometheus").exists() and not (root / "etc/default").exists()
    assert not (root / "etc/systemd").exists() and not (root / "opt").exists()


def test_apt_with_the_systemd_collector_changes_only_the_node_exporter_args(world, tmp_path, capsys):
    _, out, _ = run(["--apt", "--systemd-collector"], world.env(fetch=forbid_network), tmp_path / "root", capsys)
    assert "--collector.systemd" in out


def test_apt_refuses_the_ebpf_tier_which_has_no_distro_package(world, tmp_path, capsys):
    code, _, err = run(["--apt", "--ebpf", "--ports", "80"], world.env(fetch=forbid_network), tmp_path / "root", capsys)
    assert code == 2 and "OBI" in err and "package" in err


@pytest.mark.parametrize("prometheus, node, code", [
    ("2.30.0", "1.3.1", 2), ("2.31.0", "1.3.1", 0), ("2.45.3", "1.7.0", 0), ("2.31.2", "1.3.0", 2), ("2.31.2", "1.2.9", 2),
    (None, None, 0), ("2.31.2", None, 0),
])
def test_apt_takes_a_minimum_version_of_what_is_already_installed(world, tmp_path, capsys, prometheus, node, code):
    versions = {"prometheus": prometheus, "prometheus-node-exporter": node}
    got, out, err = run(["--apt"], world.env(fetch=forbid_network, read_version=versions.get), tmp_path / "root", capsys)
    assert got == code, (out, err)
    if code == 2:
        assert "2.31" in err or "1.3.1" in err
        assert ("2.30.0" in err) or ("1.3.0" in err) or ("1.2.9" in err)


def test_apt_with_a_version_it_cannot_read_is_refused(world, tmp_path, capsys):
    versions = {"prometheus": "banana", "prometheus-node-exporter": None}
    code, _, err = run(["--apt"], world.env(fetch=forbid_network, read_version=versions.get), tmp_path / "root", capsys)
    assert code == 2 and "banana" in err


def test_apt_refused_version_writes_nothing(world, tmp_path, capsys):
    root = tmp_path / "root"
    versions = {"prometheus": "2.30.0"}
    code, _, _ = run(["--apt", "--write"], world.env(fetch=forbid_network, read_version=versions.get), root, capsys)
    assert code == 2 and tree(root) == []


# ---- the command line -------------------------------------------------------------------------------------------

def test_host_is_accepted_as_a_word_so_setup_py_can_pass_its_arguments_through(world, tmp_path, capsys):
    assert run(["--host"], world.env(fetch=forbid_network), tmp_path / "root", capsys)[0] == 0


@pytest.mark.parametrize("argv", [["--nonsense"], ["--ports"], ["--arch", "mips"], ["--root"], ["extra"]])
def test_an_unknown_or_incomplete_argument_is_a_usage_refusal_that_writes_nothing(world, capsys, argv, tmp_path):
    code = kit_install.main(argv, world.env(fetch=forbid_network))
    err = capsys.readouterr().err
    assert code == 2 and "usage" in err.lower()


def test_help_prints_usage_and_exits_zero(world, capsys):
    assert kit_install.main(["-h"], world.env(fetch=forbid_network)) == 0
    assert "--write" in capsys.readouterr().out


# ---- fix run 1, MED-1: folders the installer creates are 0755 whatever the caller's umask --------------------

def test_every_folder_the_installer_creates_is_given_0755_explicitly(world, tmp_path, capsys, monkeypatch):
    # mkdir's mode is cut by the umask, so only an explicit chmod makes the folders reachable by the service user.
    # This runs everywhere (it records the calls); the umask test below needs POSIX.
    chmods: list[tuple[str, int]] = []
    real = os.chmod
    monkeypatch.setattr(os, "chmod", lambda path, mode, *a, **k: (chmods.append((str(path), mode)), real(path, mode, *a, **k))[1])
    root = tmp_path / "root"
    assert run(["--write"], world.env(), root, capsys)[0] == 0
    given = {Path(p).relative_to(root).as_posix() for p, mode in chmods if mode == 0o755 and Path(p).is_dir()}
    for folder in ("opt/clockbot-kit", "opt/clockbot-kit/prometheus-9.1.0", "etc/clockbot-kit", "etc/systemd/system"):
        assert folder in given, f"{folder} was created without an explicit 0755 (chmods: {sorted(given)})"


@pytest.mark.skipif(os.name == "nt", reason="umask and directory modes are POSIX; the test above covers the calls everywhere")
def test_folders_are_0755_under_umask_077(world, tmp_path, capsys):
    old = os.umask(0o077)
    try:
        root = tmp_path / "root"
        assert run(["--write"], world.env(), root, capsys)[0] == 0
    finally:
        os.umask(old)
    for folder in ("opt/clockbot-kit", "opt/clockbot-kit/prometheus-9.1.0", "etc/clockbot-kit"):
        assert (root / folder).stat().st_mode & 0o777 == 0o755, folder


# ---- fix run 1, MED-2: the OBI fence needs cgroup v2 ----------------------------------------------------------

def test_ebpf_needs_cgroup_v2_so_the_loopback_fence_is_real(world, tmp_path, capsys):
    root = tmp_path / "root"
    code, _, err = run(["--write", "--ebpf", "--ports", "80"], world.env(cgroup2=False), root, capsys)
    assert code == 2 and "cgroup v2" in err and "/sys/fs/cgroup/cgroup.controllers" in err
    assert "loopback" in err and tree(root) == [] and world.calls == []


def test_tier1_does_not_need_cgroup_v2(world, tmp_path, capsys):
    assert run(["--write"], world.env(cgroup2=False), tmp_path / "root", capsys)[0] == 0


def test_the_default_environment_reads_cgroup_v2_and_btf_from_the_system_root_it_is_given(tmp_path):
    sys_root = tmp_path / "fake-system"
    assert kit_install.default_env(sys_root).cgroup2 is False
    (sys_root / "sys/fs/cgroup").mkdir(parents=True)
    (sys_root / "sys/fs/cgroup/cgroup.controllers").write_text("cpu memory\n", encoding="utf-8")
    assert kit_install.default_env(sys_root).cgroup2 is True
    assert kit_install.default_env(sys_root).btf_present is False
    (sys_root / "sys/kernel/btf").mkdir(parents=True)
    (sys_root / "sys/kernel/btf/vmlinux").write_bytes(b"x")
    assert kit_install.default_env(sys_root).btf_present is True


# ---- fix run 1, MED-3: no traceback for a stranger, and a warning when root runs a tree others can write ----------

import shlex
import subprocess
import sys
from types import SimpleNamespace


def test_without_the_clockbot_packages_it_prints_the_command_to_use_not_a_traceback():
    # -I -S: no site-packages, so pydantic and yaml cannot be imported, as with a bare system python3
    done = subprocess.run([sys.executable, "-I", "-S", str(TOOL), "--ebpf", "--ports", "80"], capture_output=True, text=True)
    assert done.returncode == 2, (done.stdout, done.stderr)
    assert "Traceback" not in done.stderr and "ModuleNotFoundError" not in done.stderr
    assert "sudo" in done.stderr and "kit_install.py" in done.stderr and "--ebpf --ports 80" in done.stderr
    assert "virtualenv" in done.stderr


def test_the_dry_run_ends_with_the_exact_command_to_run_it_for_real(world, tmp_path, capsys):
    root = tmp_path / "root"
    code, out, _ = run(["--ebpf", "--ports", "80,443"], world.env(fetch=forbid_network), root, capsys)
    expected = "sudo " + " ".join(shlex.quote(part) for part in
                                  [sys.executable, str(TOOL), "--ebpf", "--ports", "80,443", "--root", str(root), "--write"])
    assert code == 0 and expected in out


def test_the_real_run_does_not_print_the_command_again(world, tmp_path, capsys):
    _, out, _ = run(["--write"], world.env(), tmp_path / "root", capsys)
    assert "To do this for real" not in out


def _stat(uid, mode):
    return SimpleNamespace(st_uid=uid, st_mode=mode)


def test_root_running_a_tree_others_can_write_gets_a_warning_naming_the_path(world, tmp_path, capsys):
    tool_folder = Path(kit_install.__file__).resolve().parent

    def stat(path):
        return _stat(1000, 0o40755) if Path(path) == tool_folder else _stat(0, 0o40755)

    code, _, err = run(["--write"], world.env(is_root=True, stat=stat), tmp_path / "root", capsys)
    assert code == 0, err
    assert "warning" in err.lower() and str(tool_folder) in err and "root" in err


@pytest.mark.parametrize("uid, mode", [(0, 0o40775), (0, 0o40757), (1000, 0o40755)], ids=["group-writable", "world-writable", "owned by a user"])
def test_each_way_a_path_can_be_replaced_by_a_non_root_user_is_a_warning(world, tmp_path, capsys, uid, mode):
    code, _, err = run(["--write"], world.env(is_root=True, stat=lambda path: _stat(uid, mode)), tmp_path / "root", capsys)
    assert code == 0 and "warning" in err.lower()


def test_root_running_a_tree_only_root_can_write_gets_no_warning(world, tmp_path, capsys):
    code, _, err = run(["--write"], world.env(is_root=True, stat=lambda path: _stat(0, 0o40755)), tmp_path / "root", capsys)
    assert code == 0 and "warning" not in err.lower()


def test_a_user_who_is_not_root_gets_no_warning(world, tmp_path, capsys):
    code, _, err = run(["--write"], world.env(is_root=False, stat=lambda path: _stat(1000, 0o40777)), tmp_path / "root", capsys)
    assert code == 0 and "warning" not in err.lower()


# ---- fix run 1, MED-4: the apt path shows the owner's current ARGS, read-only, next to the flags to add ----------

def test_apt_shows_the_current_args_lines_read_only_and_never_a_shorter_retention(world, tmp_path, capsys):
    root = tmp_path / "root"
    seed_distro_files(root)
    (root / "etc/default/prometheus").write_bytes(b'ARGS="--web.external-url=https://x.example --storage.tsdb.retention.time=30d"\n')
    before = distro_snapshot(root)
    code, out, err = run(["--apt"], world.env(fetch=forbid_network), root, capsys)
    assert code == 0, err
    assert "Your current ARGS in /etc/default/prometheus" in out
    assert "--storage.tsdb.retention.time=30d" in out and "--web.external-url=https://x.example" in out
    assert "--storage.tsdb.retention.time=2d" not in out and "retention.size=1GB" not in out
    assert distro_snapshot(root) == before


def test_apt_says_so_when_the_distro_default_file_is_not_there(world, tmp_path, capsys):
    code, out, _ = run(["--apt"], world.env(fetch=forbid_network), tmp_path / "root", capsys)
    assert code == 0 and "no /etc/default/prometheus found" in out


def test_apt_tells_the_owner_to_check_the_config_before_restarting(world, tmp_path, capsys):
    _, out, _ = run(["--apt"], world.env(fetch=forbid_network), tmp_path / "root", capsys)
    assert "promtool check config /etc/prometheus/prometheus.yml" in out


# ---- fix run 1, LOW-1: an existing binary is kept only when its hash matches the pin ---------------------------------

PROM_BIN = "opt/clockbot-kit/prometheus-9.1.0/prometheus"


def test_a_sidecar_records_the_binary_hash_and_the_pin_it_came_from(world, tmp_path, capsys):
    root = tmp_path / "root"
    run(["--write"], world.env(), root, capsys)
    binary = (root / PROM_BIN).read_bytes()
    pin_sha = world.pins["prometheus"].files["amd64"][1]
    assert (root / (PROM_BIN + ".sha256")).read_text(encoding="utf-8") == f"{hashlib.sha256(binary).hexdigest()}  {pin_sha}\n"


def test_a_tampered_binary_is_downloaded_again_not_kept(world, tmp_path, capsys):
    root = tmp_path / "root"
    run(["--write"], world.env(), root, capsys)
    good = (root / PROM_BIN).read_bytes()
    (root / PROM_BIN).write_bytes(b"#!tampered\n")
    world.calls.clear()
    code, out, err = run(["--write"], world.env(), root, capsys)
    assert code == 0, err
    assert (root / PROM_BIN).read_bytes() == good and world.pins["prometheus"].url("amd64") in world.calls
    assert "does not match" in out


def test_a_binary_with_no_sidecar_is_downloaded_again(world, tmp_path, capsys):
    root = tmp_path / "root"
    run(["--write"], world.env(), root, capsys)
    (root / (PROM_BIN + ".sha256")).unlink()
    world.calls.clear()
    assert run(["--write"], world.env(), root, capsys)[0] == 0
    assert world.pins["prometheus"].url("amd64") in world.calls


def test_a_binary_staged_for_another_architecture_is_replaced_not_kept(world, tmp_path, capsys):
    root = tmp_path / "root"
    run(["--write"], world.env(), root, capsys)
    assert b"amd64" in (root / PROM_BIN).read_bytes()
    assert run(["--write", "--arch", "arm64"], world.env(), root, capsys)[0] == 0
    assert b"arm64" in (root / PROM_BIN).read_bytes()


def test_the_dry_run_says_whether_a_present_binary_matches_the_pin(world, tmp_path, capsys):
    root = tmp_path / "root"
    run(["--write"], world.env(), root, capsys)
    _, out, _ = run([], world.env(fetch=forbid_network), root, capsys)
    assert "hash matches the pin, kept" in out
    (root / PROM_BIN).write_bytes(b"x")
    _, out, _ = run([], world.env(fetch=forbid_network), root, capsys)
    assert "does not match the pin" in out and "downloaded again" in out


# ---- fix run 1, LOW-2: the binary is streamed through a staging folder, not held whole in memory -------------------

@pytest.mark.parametrize("chunk", [3, 1 << 20])
def test_the_binary_is_copied_in_chunks_and_the_staging_folder_is_removed(world, tmp_path, capsys, monkeypatch, chunk):
    import tempfile
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setattr(kit_install, "COPY_CHUNK", chunk)
    root = tmp_path / "root"
    assert run(["--write"], world.env(), root, capsys)[0] == 0
    data = (root / PROM_BIN).read_bytes()
    assert data.startswith(b"#!fake prometheus amd64")
    assert (root / (PROM_BIN + ".sha256")).read_text(encoding="utf-8").startswith(hashlib.sha256(data).hexdigest())
    assert list(scratch.iterdir()) == [], "the staging folder was not removed"


def test_the_staging_folder_is_removed_when_a_later_download_is_refused(world, tmp_path, capsys, monkeypatch):
    import tempfile
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    world.files[world.pins["node_exporter"].url("amd64")] += b"x"
    root = tmp_path / "root"
    assert run(["--write"], world.env(), root, capsys)[0] == 2
    assert list(scratch.iterdir()) == [] and tree(root) == []


# ---- fix run 1, LOW-7: help for a stranger when something goes wrong ----------------------------------------------

def test_next_steps_create_the_group_too_and_show_how_to_confirm_it_works(world, tmp_path, capsys):
    _, out, _ = run(["--write", "--ebpf", "--ports", "80"], world.env(), tmp_path / "root", capsys)
    assert "useradd --system --user-group --no-create-home" in out
    assert "curl -s http://127.0.0.1:9090/-/ready" in out
    assert "systemctl status clockbot-kit-prometheus.service clockbot-kit-node-exporter.service clockbot-kit-obi.service" in out
    assert "python tools/setup.py check" in out


def test_next_steps_show_how_to_remove_the_kit(world, tmp_path, capsys):
    _, out, _ = run(["--write"], world.env(), tmp_path / "root", capsys)
    assert "systemctl disable --now clockbot-kit-prometheus.service clockbot-kit-node-exporter.service" in out
    assert "rm /etc/systemd/system/clockbot-kit-prometheus.service" in out
    assert "rm -r /opt/clockbot-kit /etc/clockbot-kit /var/lib/clockbot-kit" in out
    assert "userdel clockbot-kit" in out


@pytest.mark.parametrize("busy, extra", [(9090, []), (9100, []), (9400, ["--ebpf", "--ports", "80"])])
def test_a_port_the_kit_needs_that_is_already_in_use_is_a_warning_with_a_way_out(world, tmp_path, capsys, busy, extra):
    code, out, _ = run(extra, world.env(fetch=forbid_network, port_in_use=lambda port: port == busy), tmp_path / "root", capsys)
    assert code == 0
    assert f"port {busy} is already in use" in out and "point clockbot.yaml at your own" in out


def test_a_free_port_is_not_mentioned(world, tmp_path, capsys):
    _, out, _ = run(["--ebpf", "--ports", "80"], world.env(fetch=forbid_network, port_in_use=lambda port: False), tmp_path / "root", capsys)
    assert "already in use" not in out


def test_port_9400_is_not_checked_without_the_ebpf_tier(world, tmp_path, capsys):
    seen = []
    run([], world.env(fetch=forbid_network, port_in_use=lambda port: seen.append(port) or False), tmp_path / "root", capsys)
    assert sorted(seen) == [9090, 9100]


# ---- fix run 1, lead call: the apt dry run does not present the /etc/default changes as required ---------------------

def test_apt_dry_run_calls_the_etc_default_texts_optional_and_restart_does_not_depend_on_them(world, tmp_path, capsys):
    _, out, _ = run(["--apt"], world.env(fetch=forbid_network), tmp_path / "root", capsys)
    assert "2. Copy the scrape job into your own file" in out
    assert "the /etc/default texts are optional" in out
    assert "so the added jobs, and any flag you chose to add, take effect" in out
