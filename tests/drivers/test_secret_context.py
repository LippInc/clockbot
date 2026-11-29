"""Fix run 1, item 6 and 7: the secrets a log line carries in context (a key, a header, a URL's userinfo) are masked in the
MASK path (`mask_secrets`, `mask_lines`, `logshape.shape_lines`) only. `secret_rule` itself, which the loader uses to refuse
owner text and names, does not learn them; it learns the short well-known prefixes."""
from __future__ import annotations

import pytest

from clockbot import secretshape
from clockbot.drivers import logshape

M = "[secret masked]"
S = "2026-11-29T00:00:00Z "


def shaped(text: str) -> str:
    return logshape.shape_lines([S + text])[0][len(S):]


# ---- 1 and 2: key=value, key: value and JSON pairs with a secret-looking key -----------------------------------------------
@pytest.mark.parametrize("line,out", [
    ("login ok password=hunter2 user=bob", f"login ok password={M} user=bob"),
    ("login ok passwd=hunter2 pwd=x1 secret=s3 user=bob", f"login ok passwd={M} pwd={M} secret={M} user=bob"),
    ("GET /v1/x?api_key=k3y_ab12cd34 200", f"GET /v1/x?api_key={M} 200"),
    ("GET /cb?token=Qw3rTy9Uio 302", f"GET /cb?token={M} 302"),
    ("GET /cb?a=1&token=Qw3rTy9Uio&b=2", f"GET /cb?a=1&token={M}&b=2"),
    ("client_secret: Tr0ub4dor&3", f"client_secret: {M}"),
    ("db_password=hunter2 host=db", f"db_password={M} host=db"),
    ("DB-PASSWORD=hunter2", f"DB-PASSWORD={M}"),
    ("PASSWORD=hunter2", f"PASSWORD={M}"),
    ("apikey=abcd1234 access_key=AK12 private_key=PK12", f"apikey={M} access_key={M} private_key={M}"),
    ("apiKey=abcd1234 clientSecret=zz9 accessKey=qq1 privateKey=pp2", f"apiKey={M} clientSecret={M} accessKey={M} privateKey={M}"),
    ("auth=abc123 session=s%3Aabc sid=Fe26 token=t0k", f"auth={M} session={M} sid={M} token={M}"),
    ("auth_token=abc123 session_id=x sessionid=y", f"auth_token={M} session_id=x sessionid=y"),
    ('{"user":"bob","password":"hunter2"}', '{"user":"bob","password":"' + M + '"}'),
    ('{"user": "bob", "password": "hunter 2 with spaces"}', '{"user": "bob", "password": "' + M + '"}'),
    ("{'password': 'hunter2', 'ok': True}", "{'password': '" + M + "', 'ok': True}"),
    ('{\\"password\\":\\"hunter2\\"}', '{\\"password\\":\\"' + M + '\\"}'),
    ('{"api_key":"k3y","token":"t0k","secret":"s3"}', '{"api_key":"' + M + '","token":"' + M + '","secret":"' + M + '"}'),
    ('msg="login password=abc user=bob"', 'msg="login password=' + M + ' user=bob"'),
])
def test_a_secret_looking_key_has_its_value_masked(line, out):
    assert shaped(line) == out
    assert secretshape.mask_secrets(line) == out


# ---- 3: URL userinfo ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("line,out", [
    ("connecting postgres://app:S3cretPass@db:5432/shop", f"connecting postgres://app:{M}@db:5432/shop"),
    ("redis://:hunter2@cache:6379/0", f"redis://:{M}@cache:6379/0"),
    ("amqp://guest:guest@mq:5672/ ok", f"amqp://guest:{M}@mq:5672/ ok"),
    ("mysql://u:p@ss@host/db", f"mysql://u:{M}@host/db"),
    ("proxy=http://bob:pw@proxy:3128", f"proxy=http://bob:{M}@proxy:3128"),
])
def test_the_password_in_a_url_is_masked_and_the_rest_of_the_url_stays(line, out):
    assert shaped(line) == out


# ---- 4, 5, 6: header values ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("line,out", [
    ("Authorization: Bearer abc123def456", f"Authorization: {M}"),
    ("Authorization: Basic YWxhZGRpbjpvcGVuc2VzYW1l", f"Authorization: {M}"),
    ("authorization: Bearer Zx9Qm2Lp7Rt4Vw8Yb3Nc6Kd1 user=bob", f"authorization: {M} user=bob"),
    ("Proxy-Authorization: Basic YWxh", f"Proxy-Authorization: {M}"),
    ("Authorization: abc123", f"Authorization: {M}"),
    ('{"Authorization":"Bearer xyz","host":"a"}', '{"Authorization":"' + M + '","host":"a"}'),
    ("Cookie: session=s%3Aabc123.XyZ987", f"Cookie: {M}"),
    ("Cookie: a=1; b=2; c=3", f"Cookie: {M}"),
    ("Set-Cookie: sid=Fe26.2**abc; HttpOnly", f"Set-Cookie: {M}"),
    ('{"Cookie":"a=1; b=2","host":"a"}', '{"Cookie":"' + M + '","host":"a"}'),
    ("X-Api-Key: 9f8e7d6c", f"X-Api-Key: {M}"),
    ("X-Auth-Token: abcd", f"X-Auth-Token: {M}"),
    ("Private-Token: abcd host=x", f"Private-Token: {M} host=x"),
    ("x-api-key: 9f8e7d6c", f"x-api-key: {M}"),
])
def test_the_value_of_a_credential_header_is_masked(line, out):
    assert shaped(line) == out


# ---- 7: short well-known prefixes are secret_rule's own ----------------------------------------------------------------------
@pytest.mark.parametrize("token", ["glpat-abcd1234efgh", "glpat-Ab3dE6gH9jK2mN5pQ8sT", "ghs_abcd1234", "ghu_abcd1234", "ghr_abcd1234",
                                   "github_pat_11ABC0123", "sk_live_4eC39HqLyjWD", "sk_test_4eC39HqLyjWD", "rk_live_4eC39HqLyjWD",
                                   "xox" + "s-1234567890-abcd", "xox" + "r-1234567890-abcd", "AIza" + "SyA-1234567890abcdefghijklmnopqrstu"])
def test_secret_rule_knows_the_short_prefixes(token):
    assert secretshape.secret_rule(token) is not None
    assert secretshape.secret_rule("x " + token) is not None
    assert M in shaped("key " + token + " end") and token not in shaped("key " + token + " end")


@pytest.mark.parametrize("name", ["glpat", "glpat-x", "ghs", "ghs_", "ghs_ab", "my-glpat-service", "sk_live", "AIza", "github_pat"])
def test_a_name_that_only_looks_a_little_like_a_prefix_is_not_a_secret(name):
    assert secretshape.secret_rule(name) is None


# ---- the context rules are not secret_rule's: the loader's refusal of owner text and names is unchanged ------------------------
@pytest.mark.parametrize("text", ["password=hunter2", "token=abc", "Authorization: Bearer abc123", "postgres://app:S3cretPass@db/x",
                                  "Cookie: a=1", "client_secret: x", "redis://:hunter2@cache"])
def test_secret_rule_itself_does_not_learn_the_context_forms(text):
    assert secretshape.secret_rule(text) is None


# ---- already caught, still caught --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("token", ["AKIA" + "IOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                                   "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
                                   "sk_live_4eC39HqLyjWDarjtT1zdp7dc", "AIza" + "SyA-1234567890abcdefghijklmnopqrstu",
                                   "github_pat_11ABCDEFG0123456789_abcdefghijklmnop", "ghp_" + "Ab3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0eF3hJ6"])
def test_what_was_already_caught_still_is(token):
    assert token not in shaped("using " + token + " now")


# ---- over-masking checks ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("line", [
    "password_reset_count=3", "max_tokens=500 tokens=5", "token bucket refilled", "tokens: 5", "session_count=4 sessions=2",
    "author=bob authors=3", "key=abc cache_key=a1", "cookie_policy=strict", "password_reset_count: 3",
    "GET http://svc:8080/api/items?page=2 200", "https://example.com/a/b?x=1", "http://host:8080/", "mailto:user@host",
    "user:bob time=3ms", "password= user=bob", "password=", "Authorization header missing",
    "set cookie policy", "request took 12:30:45", "status=200 path=/login", "tokenizer=bpe", "ssid=home",
    "sidecar=envoy", "outside=1 inside=2", "passwords=3",
])
def test_a_line_that_is_not_a_secret_is_left_alone(line):
    assert shaped(line) == line


def test_masking_is_idempotent():
    once = shaped("password=hunter2 Authorization: Bearer abc postgres://a:b@h/x")
    assert logshape.shape_lines([S + once])[0][len(S):] == once
