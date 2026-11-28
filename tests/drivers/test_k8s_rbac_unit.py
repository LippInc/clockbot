"""The generated RBAC: what it grants and, above all, what it leaves out."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from clockbot.drivers.k8s_rbac import main, render_rbac
from clockbot.profile import load

FIXTURES = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).resolve().parents[2]
FORBIDDEN_VERBS = {"delete", "deletecollection", "create", "update", "watch", "*", "bind", "escalate", "impersonate"}
FORBIDDEN_RESOURCES = {"secrets", "pods/exec", "pods/attach", "pods/portforward", "pods/log", "configmaps", "*",
                       "serviceaccounts", "roles", "rolebindings", "nodes", "namespaces"}


def docs(name="k8s-shop.yaml"):
    text = render_rbac(load(FIXTURES / name))
    return text, [d for d in yaml.safe_load_all(text) if d]


def role(docs_, ns):
    return next(d for d in docs_ if d["kind"] == "Role" and d["metadata"]["namespace"] == ns)


def rules_for(r, resource, verb):
    return [x for x in r["rules"] if resource in x["resources"] and verb in x["verbs"]]


def test_one_service_account_role_and_binding_per_namespace():
    _, ds = docs()
    kinds = sorted((d["kind"], d["metadata"]["namespace"]) for d in ds)
    assert kinds == sorted([(k, ns) for ns in ("data", "shop") for k in ("ServiceAccount", "Role", "RoleBinding")])
    for rb in (d for d in ds if d["kind"] == "RoleBinding"):
        assert rb["subjects"] == [{"kind": "ServiceAccount", "name": "clockbot", "namespace": rb["metadata"]["namespace"]}]
        assert rb["roleRef"] == {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "clockbot-driver"}


def test_get_and_patch_only_on_the_named_deployments():
    _, ds = docs()
    shop = role(ds, "shop")
    (get,) = rules_for(shop, "deployments", "get")
    assert get["resourceNames"] == ["api", "worker"] and get["verbs"] == ["get"]
    (patch,) = rules_for(shop, "deployments", "patch")
    assert patch["resourceNames"] == ["api", "worker"] and patch["verbs"] == ["patch"] and patch["apiGroups"] == ["apps"]
    cache = role(ds, "data")                                   # the watched-only deployment may be read, never patched
    assert rules_for(cache, "deployments", "get")[0]["resourceNames"] == ["cache"]
    assert rules_for(cache, "deployments", "patch") == []


def test_scale_is_granted_only_to_deployments_a_scale_action_targets():
    _, ds = docs()
    (sc,) = rules_for(role(ds, "shop"), "deployments/scale", "patch")
    assert sc["resourceNames"] == ["api"] and sc["verbs"] == ["patch"]
    _, ds2 = docs("k8s-watch-only.yaml")
    assert rules_for(role(ds2, "quiet"), "deployments/scale", "patch") == []


def test_a_watch_only_service_is_never_patchable():
    _, ds = docs("k8s-watch-only.yaml")
    r = role(ds, "quiet")
    assert not any("patch" in x["verbs"] for x in r["rules"])
    assert rules_for(r, "deployments", "get")[0]["resourceNames"] == ["web"]


def test_pods_replicasets_and_metrics_are_read_only():
    _, ds = docs()
    r = role(ds, "shop")
    for res, group in (("replicasets", "apps"), ("pods", ""), ("pods", "metrics.k8s.io")):
        (rule,) = [x for x in r["rules"] if res in x["resources"] and group in x["apiGroups"]]
        assert rule["verbs"] == ["get", "list"] and "resourceNames" not in rule


@pytest.mark.parametrize("name", ["k8s-shop.yaml", "k8s-watch-only.yaml"])
def test_nothing_else_is_granted(name):
    _, ds = docs(name)
    for r in (d for d in ds if d["kind"] == "Role"):
        for rule in r["rules"]:
            assert not set(rule["verbs"]) & FORBIDDEN_VERBS, rule
            assert not set(rule["resources"]) & FORBIDDEN_RESOURCES, rule
            assert set(rule["verbs"]) <= {"get", "list", "patch"}
            if "patch" in rule["verbs"]:
                assert rule["resourceNames"], "a patch rule without resourceNames would reach every deployment"
            assert "nonResourceURLs" not in rule


def test_no_k8s_service_grants_nothing():
    text, ds = docs("k8s-none.yaml")
    assert ds == [] and text.startswith("#")


def test_output_is_lf_only_and_deterministic():
    text, _ = docs()
    assert "\r" not in text and text.endswith("\n")
    assert text == render_rbac(load(FIXTURES / "k8s-shop.yaml"))
    assert text.index("namespace: data") < text.index("namespace: shop")


def test_the_cli_prints_the_same_bytes(capsysbinary):
    assert main([str(FIXTURES / "k8s-shop.yaml")]) == 0
    out = capsysbinary.readouterr().out
    assert out == render_rbac(load(FIXTURES / "k8s-shop.yaml")).encode() and b"\r" not in out


def test_the_cli_as_a_module_and_a_bad_file(tmp_path):
    ok = subprocess.run([sys.executable, "-m", "clockbot.drivers.k8s_rbac", str(FIXTURES / "k8s-watch-only.yaml")],
                        cwd=ROOT, capture_output=True)
    assert ok.returncode == 0 and b"kind: Role" in ok.stdout and b"\r" not in ok.stdout
    bad = tmp_path / "bad.yaml"
    bad.write_text("version: 1\nbogus: 1\n")
    r = subprocess.run([sys.executable, "-m", "clockbot.drivers.k8s_rbac", str(bad)], cwd=ROOT, capture_output=True)
    assert r.returncode == 1 and r.stdout == b""
    assert subprocess.run([sys.executable, "-m", "clockbot.drivers.k8s_rbac"], cwd=ROOT, capture_output=True).returncode == 2
