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


def allowed(ds, ns, verb, resource, name, group="apps", sa=("clockbot", "clockbot")):
    """Would the one ServiceAccount `sa` = (namespace, name) be let do `verb` on `resource`/`name` in `ns`? A tiny RBAC
    evaluator over the rendered objects: a RoleBinding in `ns` naming the account, its Role's rules (additive)."""
    for rb in (d for d in ds if d["kind"] == "RoleBinding" and d["metadata"]["namespace"] == ns):
        if not any(x == {"kind": "ServiceAccount", "name": sa[1], "namespace": sa[0]} for x in rb["subjects"]):
            continue
        r = next((d for d in ds if d["kind"] == "Role" and d["metadata"]["namespace"] == ns
                  and d["metadata"]["name"] == rb["roleRef"]["name"]), None)
        for rule in (r or {}).get("rules", []):
            if (group in rule["apiGroups"] and resource in rule["resources"] and verb in rule["verbs"]
                    and (not rule.get("resourceNames") or name in rule["resourceNames"])):
                return True
    return False


def test_one_service_account_in_the_home_namespace_and_a_role_binding_in_each_declared_namespace():
    _, ds = docs()
    assert [(d["kind"], d["metadata"]["namespace"], d["metadata"]["name"]) for d in ds if d["kind"] == "ServiceAccount"]         == [("ServiceAccount", "clockbot", "clockbot")]
    for kind in ("Role", "RoleBinding"):
        assert sorted(d["metadata"]["namespace"] for d in ds if d["kind"] == kind) == ["data", "shop"]
    for rb in (d for d in ds if d["kind"] == "RoleBinding"):
        assert rb["subjects"] == [{"kind": "ServiceAccount", "name": "clockbot", "namespace": "clockbot"}]
        assert rb["roleRef"] == {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "clockbot-driver"}


def test_the_home_namespace_is_a_parameter():
    ds = [d for d in yaml.safe_load_all(render_rbac(load(FIXTURES / "k8s-shop.yaml"), home_namespace="ops")) if d]
    assert [d["metadata"]["namespace"] for d in ds if d["kind"] == "ServiceAccount"] == ["ops"]
    assert all(rb["subjects"][0]["namespace"] == "ops" for rb in ds if rb["kind"] == "RoleBinding")
    assert allowed(ds, "data", "get", "deployments", "cache", sa=("ops", "clockbot"))


def test_one_token_reaches_the_deployments_of_both_namespaces():
    _, ds = docs()
    assert allowed(ds, "shop", "get", "deployments", "api") and allowed(ds, "data", "get", "deployments", "cache")
    assert allowed(ds, "shop", "patch", "deployments", "worker")
    assert not allowed(ds, "data", "patch", "deployments", "cache")          # watched only
    assert not allowed(ds, "shop", "get", "deployments", "undeclared")
    assert not allowed(ds, "shop", "get", "deployments", "cache")            # a name declared in the other namespace
    assert not allowed(ds, "other", "get", "deployments", "api")             # a namespace nobody declared


def test_a_scale_only_deployment_can_be_scaled_but_its_template_cannot_be_patched():
    text = render_rbac(load(FIXTURES / "k8s-scale-only.yaml"))
    ds = [d for d in yaml.safe_load_all(text) if d]
    assert allowed(ds, "pools", "patch", "deployments/scale", "sc") and allowed(ds, "pools", "get", "deployments", "sc")
    assert not allowed(ds, "pools", "patch", "deployments", "sc")            # an image patch must be refused
    assert allowed(ds, "pools", "patch", "deployments", "web")               # restart target keeps patch
    assert not allowed(ds, "pools", "patch", "deployments/scale", "web")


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


def test_the_cli_takes_the_home_namespace(capsysbinary):
    assert main([str(FIXTURES / "k8s-watch-only.yaml"), "--home-namespace", "ops"]) == 0
    ds = [d for d in yaml.safe_load_all(capsysbinary.readouterr().out.decode()) if d]
    assert [d["metadata"]["namespace"] for d in ds if d["kind"] == "ServiceAccount"] == ["ops"]
    assert main([str(FIXTURES / "k8s-watch-only.yaml"), "--home-namespace", "Not A Name"]) == 2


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


# ---- N5 ---------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["ops\n", "Ops", "-ops", "ops-", "", "a b", "x" * 64])
def test_the_home_namespace_must_be_a_whole_namespace_name(bad):
    with pytest.raises(ValueError):
        render_rbac(load(FIXTURES / "k8s-shop.yaml"), home_namespace=bad)
    assert main([str(FIXTURES / "k8s-watch-only.yaml"), "--home-namespace", bad]) == 2


def test_the_rendered_yaml_creates_the_home_namespace_before_the_service_account():
    text, ds = docs()
    assert [d["kind"] for d in ds[:2]] == ["Namespace", "ServiceAccount"]
    assert ds[0]["metadata"] == {"name": "clockbot"} and ds[1]["metadata"]["namespace"] == "clockbot"
    ds2 = [d for d in yaml.safe_load_all(render_rbac(load(FIXTURES / "k8s-shop.yaml"), home_namespace="ops")) if d]
    assert ds2[0] == {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "ops"}}
    assert [d["kind"] for d in ds2].count("Namespace") == 1                  # only the home namespace, never an app's
    assert "# no service" not in text
