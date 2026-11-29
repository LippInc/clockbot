"""Loader round 13: z1b (a short hex-looking word may sit in a real name), one home for the secret-shape rule
(`clockbot/secretshape.py`, standard library only) and the `rollout_at` service reading."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from clockbot.profile import SERVICE_READINGS, load
from clockbot.profile.schema import secret_rule
from tests.profile.test_loader_unit import GOOD, named, plus, refused, write

# ---- z1b: real names load --------------------------------------------------------------------------------------------------------------
REAL_NAMES = [
    "postgres-db01-replica-europe-west", "worker2-queue-consumer-v2-production-db01", "api-gateway-7f3a9c2-ingress-controller",
    "api-7f3a9c2-ingress-controller-production", "redis-cache-0a1b-primary-eu-central-prod", "orders-service-9c4e1f2a-canary-deployment",
    "POSTGRES-DB01-REPLICA-EUROPE-WEST-ZONE", "api-gateway-7f3a9c2e1-ingress-controller", "api-gateway-a3f9c2e1b7d4-ingress-controller", "billing_worker_queue_db01_replica_europe_west",
]
# a name whose words are all names, as before z1b (no hex-looking word at all)
OLD_NAMES = ["payment-gateway-eu-central-primary-ingress", "frontend-web-cluster-production-europe-west-2"]


@pytest.mark.parametrize("name", REAL_NAMES + OLD_NAMES)
def test_a_real_name_with_a_short_hex_looking_word_is_not_a_secret(name):
    assert len(name) >= 32 and secret_rule(name) is None


@pytest.mark.parametrize("name", REAL_NAMES)
def test_the_same_name_inside_a_url_path_is_not_a_secret(name):
    assert secret_rule(f"https://example.test/clusters/{name}/status") is None


# ---- z1b: secret shapes stay refused ---------------------------------------------------------------------------------------------------
STILL_REFUSED = [
    ("a uuid", "550e8400-e29b-41d4-a716-446655440000"),
    ("a uuid, upper case", "550E8400-E29B-41D4-A716-446655440000"),
    ("deploy-<uuid>", "deploy-550e8400-e29b-41d4-a716-446655440000"),
    ("svc with hex-looking groups", "svc-a1b2-c3d4-e5f6-0001-0002-0003-x"),
    ("a 40-char hex sha", "0123456789abcdef0123456789abcdef01234567"),
    ("a 32-char hex run", "0123456789abcdef0123456789abcdef"),
    ("a mixed-case 40-char token", "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5bC7d"),
    ("base64 with a plus", "wJalrXUtnFEMI+K7MDENG+bPxRfiCYEXAMPLEKEY12"),
    ("base64 with a slash", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY12"),
    ("a hex word of 13 characters", "api-gateway-7f3a9c2e1b7d4-ingress-controller"),
    ("mostly hex words", "db01-a1b2-c3d4-e5f6-ingress-deadbeef-cafe0001"),
    ("hex words and no word with g-z", "db01-a1b2-c3d4-e5f6-0001-b2c3-d4e5-f6a7"),
    ("an sk- key", "sk-" + "a" * 40),
    ("a ghp_ token", "ghp_" + "A1b2C3d4" * 5),
    ("an AWS key id", "AKI" + "AABCDEFGHIJKLMNOP"),
    ("a private key header", "-----" + "BEGIN PRIVATE KEY" + "-----"),
]


@pytest.mark.parametrize("what,value", STILL_REFUSED, ids=[w for w, _ in STILL_REFUSED])
def test_a_secret_shaped_value_is_still_refused(what, value):
    assert secret_rule(value) is not None


# ---- z1b: each of the three conditions holds its own case -------------------------------------------------------------------------------
def test_the_blob_word_is_at_most_twelve_characters():
    # z1b said 8; a git short sha is 7 to 12 characters (round 14 fix run: a real service name must load)
    assert secret_rule("api-gateway-7f3a9c2-ingress-controller") is None
    assert secret_rule("api-gateway-7f3a9c2e-ingress-controller") is None
    assert secret_rule("api-gateway-7f3a9c2e1-ingress-controller") is None
    assert secret_rule("api-gateway-a3f9c2e1b7d4-ingress-controller") is None
    assert secret_rule("api-gateway-a3f9c2e1b7d45-ingress-controller") is not None


def test_the_hex_words_are_fewer_than_half_of_the_words():
    assert secret_rule("alpha-bravo-charlie-delta-db01-a1b2-echo-foxtrot") is None   # 2 of 8
    assert secret_rule("alpha-bravo-db01-a1b2-c3d4-e5f6-echo-foxtrot-golf") is None  # 4 of 9
    assert secret_rule("alpha-bravo-db01-a1b2-c3d4-e5f6-echo-foxtrot") is not None   # 4 of 8


def test_one_word_of_three_or_more_characters_holds_a_letter_g_to_z():
    assert secret_rule("cafe-bead-dead-face-db01-ace-fade-deed-xyz") is None
    assert secret_rule("cafe-bead-dead-face-db01-ace-fade-deed") is not None     # no word with g-z
    assert secret_rule("cafe-bead-dead-face-db01-ace-fade-deed-xy") is not None  # g-z only in a 2-letter word


def test_the_rule_reaches_the_loader(tmp_path):
    text = plus("  c: {verb: set_switch, targets: [web], argv: [/usr/bin/true, --cluster, postgres-db01-replica-europe-west], when: [{reading: db.up, op: '==', value: 0}]}")
    assert load(write(tmp_path, text))
    text = plus("  c: {verb: set_switch, targets: [web], argv: [/usr/bin/true, --id, 550e8400-e29b-41d4-a716-446655440000], when: [{reading: db.up, op: '==', value: 0}]}")
    named(refused(tmp_path, text), "actions.c.argv.2", "looks like a secret")


# ---- one home for the rule ---------------------------------------------------------------------------------------------------------------
def test_the_secret_rule_module_imports_only_the_standard_library():
    root = Path(__file__).resolve().parents[2]
    code = ("import sys; sys.path.insert(0, %r); import clockbot.secretshape as s; "
            "bad = [m for m in ('pydantic', 'pydantic_core', 'yaml') if m in sys.modules]; "
            "assert not bad, bad; assert s.secret_rule('postgres-db01-replica-europe-west') is None; "
            "assert s.secret_rule('550e8400-e29b-41d4-a716-446655440000')") % str(root)
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=str(root))
    assert done.returncode == 0, done.stderr[-600:]


def test_the_schema_names_are_the_module_names():
    import clockbot.secretshape as s
    from clockbot.profile import schema
    for n in ("secret_rule", "echo", "path_part", "ECHO_RE", "SLACK_HOOK"):
        assert getattr(schema, n) is getattr(s, n), n


# ---- rollout_at --------------------------------------------------------------------------------------------------------------------------
def test_rollout_at_is_a_service_runtime_reading():
    assert "rollout_at" in SERVICE_READINGS


@pytest.mark.parametrize("where", ["impact", "when"])
def test_web_rollout_at_is_a_known_trusted_reading(tmp_path, where):
    from tests.profile.test_loader_round9 import at
    text, _ = at(where, "web.rollout_at")
    p = load(write(tmp_path, text))
    assert p


def test_an_unknown_name_is_still_not_a_reading(tmp_path):
    from tests.profile.test_loader_round9 import at
    text, path = at("impact", "web.rollout_never")
    named(refused(tmp_path, text), path, "not a reading")
