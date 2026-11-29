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


# ---- 7: well-known prefixes followed by a credential-length run are secret_rule's own ----------------------------------------
REAL = {   # token-shaped: the prefix and a body as long as a real token's (built from parts so no scanner reads one whole in this file)
    "ghs": "ghs_" + "Ab3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0eF3hJ6",
    "ghu": "ghu_" + "Ab3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0eF3hJ6",
    "ghr": "ghr_" + "Ab3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0eF3hJ6",
    "github_pat": "github_pat_" + "11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJ",
    "glpat": "glpat-" + "Ab3dE6gH9jK2mN5pQ8sT",
    "sk_live": "sk_live_" + "4eC39HqLyjWDarjtT1zdp7dc",
    "sk_test": "sk_test_" + "4eC39HqLyjWDarjtT1zdp7dc",
    "rk_live": "rk_live_" + "4eC39HqLyjWDarjtT1zdp7dc",
    "xoxs": "xox" + "s-1234567890-1234567890123-Ab3dE6gH9jK2mN5pQ8sT",
    "xoxr": "xox" + "r-1234567890-1234567890123-Ab3dE6gH9jK2mN5pQ8sT",
    "AIza": "AIza" + "SyA-1234567890abcdefghijklmnopqrstu",
}


@pytest.mark.parametrize("token", list(REAL.values()), ids=list(REAL))
def test_secret_rule_knows_the_prefixed_tokens(token):
    assert secretshape.secret_rule(token) is not None
    assert secretshape.secret_rule("x " + token) is not None
    assert M in shaped("key " + token + " end") and token not in shaped("key " + token + " end")


@pytest.mark.parametrize("name", ["glpat", "glpat-x", "ghs", "ghs_", "ghs_ab", "my-glpat-service", "sk_live", "AIza", "github_pat",
                                  # the names a real owner's file has (review of bb86caf, LOW-3): all must load
                                  "ghs_labels", "ghr_sync", "ghu_portal", "search_ghr_reports", "my-ghs_worker", "restart_ghs_labels",
                                  "sk_test_runner", "rk_live_feed", "xoxs-bridge", "xoxr-relay", "glpat-proxy", "github_pat_rotator",
                                  "Rotates the ghs_xxxx install token hourly", "ghs_labels_sync_service", "xoxs-bridge-2"])
def test_a_name_that_only_looks_a_little_like_a_prefix_is_not_a_secret(name):
    assert secretshape.secret_rule(name) is None
    assert secretshape.echo(name) != "this value" or not secretshape.ECHO_RE.fullmatch(name)


@pytest.mark.parametrize("prefix,body", [("ghs_", "a" * 19), ("glpat-", "b" * 19), ("sk_live_", "c" * 15), ("github_pat_", "d" * 19)])
def test_one_short_of_a_credential_length_is_still_a_name(prefix, body):
    assert secretshape.secret_rule(prefix + body) is None


def test_the_older_prefixes_are_unchanged():
    for token in ("sk-abcd1234efgh", "ghp_abcd1234", "gho_abcd1234", "xoxb-abcd1234", "xoxa-abcd1234", "xoxp-abcd1234"):
        assert secretshape.secret_rule(token) is not None, token


# ---- the context rules are not secret_rule's: the loader's refusal of owner text and names is unchanged ------------------------
@pytest.mark.parametrize("text", ["password=hunter2", "token=abc", "Authorization: Bearer abc123", "postgres://app:S3cretPass@db/x",
                                  "Cookie: a=1", "client_secret: x", "redis://:hunter2@cache"])
def test_secret_rule_itself_does_not_learn_the_context_forms(text):
    assert secretshape.secret_rule(text) is None


# ---- already caught, still caught --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("token", ["AKIA" + "IOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                                   "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
                                   "sk_live_4eC39HqLyjWDarjtT1zdp7dc", "AIza" + "SyA-1234567890abcdefghijklmnopqrstu",
                                   REAL["github_pat"], "ghp_" + "Ab3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0eF3hJ6"])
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


# ---- fix run 2, LOW-3: the loader still refuses a token-shaped value in a setup file and loads the plausible names -------------
def _setup(tmp_path, service="web"):
    (tmp_path / "clockbot.yaml").write_text(
        "version: 1\napp: {name: notes}\nservices:\n"
        f"  {service}: {{platform: {{kind: docker, project: notes, service: {service}}}}}\n", encoding="utf-8")
    return tmp_path / "clockbot.yaml"


@pytest.mark.parametrize("name", ["ghs_labels", "search_ghr_reports", "sk_test_runner", "xoxs-bridge"])
def test_the_loader_loads_a_service_named_like_a_prefix(tmp_path, name):
    from clockbot.profile import load
    assert name in load(_setup(tmp_path, name)).services


@pytest.mark.parametrize("token", [REAL["ghs"], REAL["glpat"], REAL["sk_test"], REAL["xoxs"]])
def test_the_loader_still_refuses_a_token_shaped_value(tmp_path, token):
    from clockbot.profile import ProfileError, load
    path = _setup(tmp_path)
    path.write_text(path.read_text(encoding="utf-8").replace("kind: docker,", f"kind: docker, note: {token},"), encoding="utf-8")
    with pytest.raises(ProfileError):
        load(path)


# ---- fix run 2, LOW-1: one unquoted status word after a secret-looking key is the log's own word, not the secret ----------------
@pytest.mark.parametrize("line", [
    "token: expired", "token: expired, retrying in 5s", "auth=failed user=alice", "auth: failed for alice", "secret: not found",
    "error: secret: not found", "session: started for user 42", "session: stopped", "password=missing", "token=invalid",
    "ERROR authorization: denied for user bob", "api_key: required", "password: null", "token=none", "secret=unset", "sid: new",
    "auth=ok", "token: refused", "token: revoked", "session=empty",
])
def test_one_status_word_after_a_secret_looking_key_reads_as_written(line):
    assert shaped(line) == line


@pytest.mark.parametrize("line,out", [
    ("token: abc123def456", f"token: {M}"),
    ("token: abc123def456 retrying", f"token: {M} retrying"),
    ("token=expired1 user=bob", f"token={M} user=bob"),
    ("password=hunter2", f"password={M}"),
    ("secret: Expired", f"secret: {M}"),                                  # a status word is lower-case; this may be a value
    ("token: expired.", f"token: {M}"),                                   # not a bare word any more
    ("password: 'expired'", f"password: '{M}'"),                          # quoted: a value
    ('{"token":"expired"}', '{"token":"' + M + '"}'),
    ('password="failed"', 'password="' + M + '"'),
])
def test_a_real_value_after_the_key_is_still_masked(line, out):
    assert shaped(line) == out


def test_a_cookie_named_in_prose_masks_only_its_name_value_pairs_and_the_line_after_it_survives():
    line = "WARN invalid cookie: signature mismatch, ERROR count 3"
    assert shaped(line) == line
    assert "ERROR count 3" in shaped("WARN bad Cookie: sid=abc123; theme=dark ERROR count 3")
    assert "abc123" not in shaped("WARN bad Cookie: sid=abc123; theme=dark ERROR count 3")


# ---- fix run 2, LOW-2: Authorization with any one scheme word, a Go-style bracket, `=`; PGPASSWORD -------------------------------
@pytest.mark.parametrize("line,leak", [
    ("map[Accept:[*/*] Authorization:[Bearer opaque123tok]]", "opaque123tok"),
    ("Authorization=Bearer opaque123tok", "opaque123tok"),
    ("Authorization: ApiKey opaque123tok", "opaque123tok"),
    ("authorization: bearer opaque123tok", "opaque123tok"),
    ("Authorization: AWS4-HMAC-SHA256 opaque123tok", "opaque123tok"),
    ("Authorization:Bearer opaque123tok", "opaque123tok"),
    ('{"Authorization":"ApiKey opaque123tok"}', "opaque123tok"),
    ("PGPASSWORD=hunter2 psql -h db", "hunter2"),
    ("MYSQLPASSWORD=hunter2", "hunter2"),
    ("export PGPASSWD=hunter2", "hunter2"),
])
def test_the_forms_the_second_review_found_under_masked_are_masked(line, leak):
    out = shaped(line)
    assert leak not in out and M in out


def test_the_context_around_the_masked_authorization_stays():
    out = shaped("map[Accept:[*/*] Authorization:[Bearer opaque123tok]]")
    assert out.startswith("map[Accept:[*/*] Authorization:") and out.endswith("]]")
    assert shaped("Authorization: Bearer opaque123tok user=bob") == f"Authorization: {M} user=bob"
    assert shaped("authorization: abc123 user=bob") == f"authorization: {M} user=bob"       # one lower-case word: just the value
    assert shaped("PGPASSWORD=hunter2 psql -h db") == f"PGPASSWORD={M} psql -h db"


# ---- fix run 3, 1: pass, passphrase, credential(s) as last key words ----------------------------------------------------------
@pytest.mark.parametrize("line,out", [
    ("login pass=hunter2 user=bob", f"login pass={M} user=bob"),
    ("login pass: hunter2 user=bob", f"login pass: {M} user=bob"),
    ("DB_PASS=hunter2 DB_HOST=db", f"DB_PASS={M} DB_HOST=db"),
    ("db-pass=hunter2", f"db-pass={M}"),
    ("dbPass=hunter2", f"dbPass={M}"),
    ("passphrase=correct horse", f"passphrase={M} horse"),
    ("ssh_passphrase: hunter2", f"ssh_passphrase: {M}"),
    ("SMTP_CREDENTIALS=bob:hunter2", f"SMTP_CREDENTIALS={M}"),
    ("credentials=bob:hunter2 host=x", f"credentials={M} host=x"),
    ("credential: abc123def", f"credential: {M}"),
    ('{"credentials":"bob:hunter2","pass":"hunter2"}', '{"credentials":"' + M + '","pass":"' + M + '"}'),
])
def test_pass_passphrase_and_credentials_keys_have_their_values_masked(line, out):
    assert shaped(line) == out


@pytest.mark.parametrize("line", [
    "pass=ok", "pass: failed", "pass=true", "credentials=missing", "credentials: invalid", "DB_PASS=unset", "passphrase: required",
    "bypass=1", "compass=north", "passed=3 failed=0", "pass_count=3", "passes=4", "credentialed=yes", "pass-through=on",
])
def test_a_status_word_or_a_different_word_after_the_new_keys_reads_as_written(line):
    assert shaped(line) == line


# ---- fix run 3, 2: the mysql family on a logged command line ---------------------------------------------------------------------
@pytest.mark.parametrize("line,out", [
    ("exec: mysql -uroot -phunter2 shop", f"exec: mysql -uroot -p{M} shop"),
    ("mysqldump -h db -u root -pS3cret shop > /tmp/x.sql", f"mysqldump -h db -u root -p{M} shop > /tmp/x.sql"),
    ("mysqladmin -pS3cret status", f"mysqladmin -p{M} status"),
    ("mariadb -u app -pS3cret", f"mariadb -u app -p{M}"),
    ("docker exec db mysql -uroot -phunter2 -e 'select 1'", f"docker exec db mysql -uroot -p{M} -e 'select 1'"),
    ("mysql -u root -p'hunter 2' shop", f"mysql -u root -p'{M}' shop"),
    ('mysql -u root -p"hunter 2" shop', f'mysql -u root -p"{M}" shop'),
    ("mysql --password=hunter2 -h db", f"mysql --password={M} -h db"),
])
def test_the_value_attached_to_p_on_a_mysql_command_line_is_masked(line, out):
    assert shaped(line) == out


@pytest.mark.parametrize("line", [
    "mysql -p", "mysql -u root -p -h db", "mysql -u root -p shop", "mysql -h db -P 3306 -u root", "mysql -h db -P3306",
    "mysqldump -P 3306 shop", "mysqld -p 3306", "psql -h db -p5432 shop", "pg_dump -p5432 shop", "ssh -p2222 host",
    "docker run -p8080:80 nginx", "curl -p http://x", "mysqldump -h db -u root shop",
])
def test_p_alone_the_port_and_other_programs_options_stay(line):
    assert shaped(line) == line


# ---- fix run 3, 3: an Authorization scheme word is a word without digits followed by a credential that is not key=value --------
@pytest.mark.parametrize("line,out", [
    ("Authorization: ApiKey abc", f"Authorization: {M}"),
    ("Authorization: Sk3cr3tValue user=bob", f"Authorization: {M} user=bob"),
    ("Authorization: Secretvalue user=bob", f"Authorization: {M} user=bob"),
    ("Authorization: Secretvalue", f"Authorization: {M}"),
    ("Authorization: Sk3cr3tValue next", f"Authorization: {M} next"),
    ("Authorization: S3cr3t-Value then", f"Authorization: {M} then"),
    ("Authorization: AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20260101/us-east-1/s3/aws4_request", f"Authorization: {M}"),
    ("Authorization: Bearer abc123def456 user=bob", f"Authorization: {M} user=bob"),
    ("authorization: Token opaque123 user=bob", f"authorization: {M} user=bob"),
    ("Authorization=Sk3cr3tValue user=bob", f"Authorization={M} user=bob"),
])
def test_an_authorization_scheme_word_has_no_digits_and_is_followed_by_a_credential(line, out):
    assert shaped(line) == out


# ---- fix run 4: a quoted mysql password may hold the other quote; an unquoted one runs to the next whitespace -------------------------------
@pytest.mark.parametrize("line,out", [
    ('mysql -p"it\'s" shop', f'mysql -p"{M}" shop'),
    ("mysql -p'ab\"cd' shop", f"mysql -p'{M}' shop"),
    ("mysql -pab'cd shop", f"mysql -p{M} shop"),
    ('mysql -pab"cd shop', f"mysql -p{M} shop"),
    ("mysql -p'ab'cd shop", f"mysql -p{M} shop"),
    ('mysql -p"unterminated shop', f'mysql -p{M} shop'),
    ("mysqldump -u root -p'it\"s a \"pass' shop", f"mysqldump -u root -p'{M}' shop"),
    ('mysql -u root -p"two words" -h db', f'mysql -u root -p"{M}" -h db'),
])
def test_a_mysql_password_with_a_quote_in_it_is_masked_whole(line, out):
    assert shaped(line) == out


@pytest.mark.parametrize("line", ['mysql -p"" shop', "mysql -p'' -h db", "mysql -p shop", "mysql -h db -P 3306"])
def test_an_empty_quoted_password_and_the_prompt_stay(line):
    assert shaped(line) == line


def test_the_mysql_mask_is_idempotent_for_quoted_values():
    once = shaped("mysql -p\"it's\" shop")
    assert logshape.shape_lines([S + once])[0][len(S):] == once


# ---- fix run 5: a quoted -p value runs to its own closing quote; glued characters after it go too; the JSON-escaped form -------------------
@pytest.mark.parametrize("line,out", [
    ('mysql -p"my pass", -h db', f"mysql -p{M} -h db"),
    ("mysql -p'my pass'; echo ok", f"mysql -p{M} echo ok"),
    ('mysql -p"my pass") shop', f"mysql -p{M} shop"),
    ('mysql -p"my pass"|gzip', f"mysql -p{M}"),
    ("mysqldump -u root -p'my pass'> /tmp/x.sql", f"mysqldump -u root -p{M} /tmp/x.sql"),
    (r'mysql -u root -p\"my pass\" shop', r'mysql -u root -p\"' + M + r'\" shop'),
    (r'mysql -p\"my pass\", -h db', f"mysql -p{M} -h db"),
    (r'{"cmd":"mysql -u root -p\"my pass\" shop"}', r'{"cmd":"mysql -u root -p\"' + M + r'\" shop"}'),
    (r'mysql -p\"unterminated shop', f"mysql -p{M} shop"),
])
def test_a_quoted_mysql_password_is_masked_to_its_own_closing_quote(line, out):
    assert shaped(line) == out
    assert "my pass" not in shaped(line) and "pass\"" not in shaped(line).replace(M, "")


def test_the_escaped_and_glued_forms_mask_the_same_line_twice_alike():
    for line in (r'mysql -p\"my pass\" shop', 'mysql -p"my pass", -h db'):
        once = shaped(line)
        assert logshape.shape_lines([S + once])[0][len(S):] == once
