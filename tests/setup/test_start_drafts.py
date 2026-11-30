"""The drafts (`init` for Docker and for a host) write one `start` action per service, databases included, in mode auto, and
none for a clustered or replicated store (G10). Restart actions are unchanged: still watch, never auto.

The start action runs on its own only after a crash (the ops API's checks, tested in tests/opsapi/test_start_verb*.py), which
is why the draft may write `mode: "auto"` for it and for nothing else.
"""
from __future__ import annotations

import re

import pytest

from clockbot.profile import load
from clockbot.setup import init_docker as I
from tests.setup import test_init_host_fix1 as HF
from tests.setup.test_init_docker import Fetch, auto_failures, load_fixture, mk, notes_draft, run_init, uncommented

NOTE = "starts it only after a crash or OOM kill; a clean stop (yours, a backup's) pages you instead"


def start_lines(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if re.match(r'^  "start_', ln)]


def auto_lines(text: str) -> list[str]:
    return [ln for ln in uncommented(text) if 'mode: "auto"' in ln or "mode: auto" in ln]


def check_modes(text: str) -> None:
    """The rule the draft keeps: `auto` on a start line, and on a log compression line only while it is commented out
    (setup-autonomy); never on a restart, never on any other live line."""
    for ln in text.splitlines():
        if 'verb: "restart"' in ln:
            assert "auto" not in ln.replace("auto-", ""), ln
    assert not auto_failures(text), auto_failures(text)
    assert all('{verb: "start"' in ln for ln in auto_lines(text)), auto_lines(text)


# ---- Docker ----------------------------------------------------------------------------------------------------------
def test_every_service_gets_one_start_action_a_database_too(tmp_path):
    text, _ = notes_draft(tmp_path)                                    # web, db, cache
    p = load(tmp_path / "clockbot.yaml")
    assert sorted(start_lines(text)) == sorted([
        f'  "start_{s}": {{verb: "start", targets: ["{s}"], mode: "auto", budget: "1/h"}}' for s in ("web", "db", "cache")])
    for s in ("web", "db", "cache"):
        a = p.actions[f"start_{s}"]
        assert (a.verb, tuple(a.targets), a.mode, a.budget) == ("start", (s,), "auto", "1/h")
    assert p.services["db"].stateful and p.services["cache"].stateful          # the narrow database rule applies to them
    assert NOTE in text
    check_modes(text)


def test_restart_actions_are_unchanged_watch_and_only_for_the_non_databases(tmp_path):
    text, _ = notes_draft(tmp_path)
    assert '  "restart_web": {verb: "restart", targets: ["web"], mode: "watch", budget: "2/h"}' in text
    assert '"restart_db"' not in text and '"restart_cache"' not in text
    check_modes(text)


@pytest.mark.parametrize("image,service", [
    ("patroni/patroni:3", "pg"), ("bitnami/mariadb-galera:11", "db"), ("cockroachdb/cockroach:v23", "crdb"),
    ("cassandra:5", "cass"), ("quay.io/coreos/etcd:v3.5", "etcd"), ("hashicorp/consul:1.18", "kv"),
    ("zookeeper:3.9", "zk"), ("bitnami/redis-sentinel:7", "sentinel"), ("bitnami/redis-cluster:7", "rc"),
    ("mongo:7", "mongo-replica-1"), ("scylladb/scylla", "scylla"),
    ("acme/app:1", "patroni-proxy")])                                  # the service's own name counts too
def test_known_bad_a_clustered_store_gets_no_start_action_and_a_note(tmp_path, image, service):
    cs = [mk("a-1", service, image=image, exposed=[5432], published={5432: 5432}), mk("a-2", "web")]
    code, text, said, *_ = run_init(tmp_path, cs, Fetch())
    assert code == 0
    p = load(tmp_path / "clockbot.yaml")
    assert f"start_{service}" not in p.actions and "start_web" in p.actions
    assert f"# no start action for {service}" in text or "start action" in "\n".join(said)
    assert any(f"`{service}`: no start action" in line and "clustered or replicated" in line for line in said)
    check_modes(text)


@pytest.mark.parametrize("image", ["postgres:16", "redis:7", "mysql:8", "mongo:7", "memcached", "rabbitmq:3", "bitnami/postgresql:16",
                                   "valkey/valkey:8", "clickhouse/clickhouse-server"])
def test_a_plain_single_node_database_gets_a_start_action(tmp_path, image):
    cs = [mk("a-1", "store", image=image, exposed=[5432], published={5432: 5432}), mk("a-2", "web")]
    code, text, *_ = run_init(tmp_path, cs, Fetch())
    assert code == 0 and '"start_store": {verb: "start", targets: ["store"], mode: "auto", budget: "1/h"}' in text
    assert load(tmp_path / "clockbot.yaml").actions["start_store"].mode == "auto"


def test_a_draft_that_is_all_clustered_stores_has_no_actions_and_says_why(tmp_path):
    code, text, said, *_ = run_init(tmp_path, [mk("a-1", "crdb", image="cockroachdb/cockroach:v23")], Fetch())
    assert code == 0 and "actions: {}" in text and "# no start action for crdb" in text
    assert load(tmp_path / "clockbot.yaml").actions == {}


def test_an_exporter_is_not_a_clustered_store_by_its_image_words(tmp_path):
    cs = [mk("a-1", "exp", image="oliver006/redis_exporter:v1", exposed=[9121], published={9121: 9121})]
    code, text, *_ = run_init(tmp_path, cs, Fetch())
    assert code == 0 and "start_exp" in text


def test_the_monitoring_tools_get_a_start_action_too(tmp_path):
    from tests.setup.test_init_docker import AM_PATH, AM_TEXT
    code, text, *_ = run_init(tmp_path, load_fixture("monitored"), Fetch({"http://127.0.0.1:9000/health": 200}), {AM_PATH: AM_TEXT})
    p = load(tmp_path / "clockbot.yaml")
    assert {a for a in p.actions if a.startswith("start_")} == {f"start_{s}" for s in p.services}
    check_modes(text)


def test_known_bad_the_mode_check_fails_a_restart_line_in_auto():
    text = '  "restart_web": {verb: "restart", targets: ["web"], mode: "auto", budget: "2/h"}\n'
    with pytest.raises(AssertionError):
        check_modes(text)
    with pytest.raises(AssertionError):
        check_modes('  "x": {verb: "compress_logs", targets: ["web"], folder: "/a", ratio: 0.8, mode: "auto"}\n')


def test_is_clustered_unit():
    assert I.is_clustered("mariadb-galera.service", "", None) and not I.is_clustered("mariadb.service", "", "database")
    assert I.is_clustered("rc", "bitnami/redis-cluster", "database") and not I.is_clustered("cluster-admin-ui", "acme/ui", None)


# ---- host ------------------------------------------------------------------------------------------------------------
def test_the_host_draft_writes_a_start_for_every_unit_and_none_for_a_clustered_one(tmp_path):
    text = HF.build("live-shaped")
    lines = start_lines(text)
    assert lines and all('mode: "auto", budget: "1/h"' in ln for ln in lines)
    prof = HF.write_load(tmp_path, "live", text)
    assert {a for a in prof.actions if a.startswith("start_")} == {f"start_{s}" for s in prof.services}
    assert prof.services["mysql"].stateful and "start_mysql" in prof.actions
    assert NOTE in text
    check_modes(text)


def test_the_host_draft_of_a_galera_unit_has_no_start_action(tmp_path):
    text = HF.build("db-only-no-impact-no-actions")
    assert start_lines(text) == [] and "start_mariadb-galera" not in text
    check_modes(text)


# ---- M2: the database comment and summary say what the draft does (never "only watch" next to an auto start) -----------
DB_COMMENT = ("Clockbot never restarts it on its own; `start_<id>` below starts it only after a crash or OOM kill. "
              "Change this if it is wrong.")


def test_known_bad_m2_the_docker_database_comment_does_not_say_only_watched(tmp_path):
    text, said = notes_draft(tmp_path)
    assert text.count(f"Looks like a database or cache (from its image name or ports): {DB_COMMENT}") == 2   # db and cache
    assert "will only watch it" not in text and "watched only" not in "\n".join(said)
    assert "looks like a database or cache: no restart action; started only after a crash" in "\n".join(said)


def test_a_clustered_database_comment_does_not_point_at_a_start_action_it_has_not(tmp_path):
    code, text, said, *_ = run_init(tmp_path, [mk("a-1", "etcd", image="quay.io/coreos/etcd:v3.5", exposed=[2379]), mk("a-2", "web")], Fetch())
    assert code == 0 and "start_<id>" not in text
    assert "Clockbot never restarts it on its own, and no start action is drafted for it. Change this if it is wrong." in text
    assert "looks like a database or cache: no restart action, no start action" in "\n".join(said)


def test_known_bad_m2_the_host_database_comment(tmp_path):
    text = HF.build("live-shaped")
    assert f"Looks like a database or cache (from its unit name or ports): {DB_COMMENT}" in text
    assert "will only watch it" not in text


def test_the_host_why_for_a_datastore_does_not_say_watched_only():
    from clockbot.setup import init_host as H
    assert "watched only" not in H.WHY_DB and "no restart action" in H.WHY_DB


# ---- L2: more replicated-store names (spilo, repmgr, standby, secondary); kafka and elasticsearch stay startable -----------
@pytest.mark.parametrize("image,service", [
    ("ghcr.io/zalando/spilo-16:3.0", "pg"), ("bitnami/postgresql-repmgr:16", "pg"), ("postgres:16", "pg-standby"),
    ("mongo:7", "mongo-secondary"), ("mongo:7", "mongo_standby_2")])
def test_known_bad_l2_a_spilo_repmgr_standby_or_secondary_store_gets_no_start_action(tmp_path, image, service):
    cs = [mk("a-1", service, image=image, exposed=[5432], published={5432: 5432}), mk("a-2", "web")]
    code, text, said, *_ = run_init(tmp_path, cs, Fetch())
    assert code == 0
    p = load(tmp_path / "clockbot.yaml")
    assert f"start_{service}" not in p.actions and "start_web" in p.actions
    assert any(f"`{service}`: no start action" in line and "clustered or replicated" in line for line in said)
    check_modes(text)


@pytest.mark.parametrize("image", ["apache/kafka:3.7", "bitnami/kafka:3.7", "elasticsearch:8.13", "opensearchproject/opensearch:2"])
def test_l2_kafka_and_elasticsearch_keep_their_start_action(tmp_path, image):
    """Lead call: they are built to rejoin after a crash; the cluster rule is for consensus stores."""
    cs = [mk("a-1", "store", image=image, exposed=[9092], published={9092: 9092}), mk("a-2", "web")]
    code, text, *_ = run_init(tmp_path, cs, Fetch())
    assert code == 0 and "start_store" in load(tmp_path / "clockbot.yaml").actions


def test_l2_a_qualifier_counts_only_on_a_database():
    assert I.is_clustered("pg-standby", "postgres:16", "database") and I.is_clustered("m-secondary", "mongo:7", "database")
    assert not I.is_clustered("standby-ui", "acme/ui", None) and not I.is_clustered("secondary-web", "acme/web", None)
    assert I.is_clustered("x", "ghcr.io/zalando/spilo-16", None) and I.is_clustered("x", "bitnami/postgresql-repmgr", None)


# ---- L5: the "no start action for X (clustered)" comment is written in the log-folders-only branch too -------------------
def test_known_bad_l5_a_clustered_store_with_only_a_log_folder_still_gets_its_comment(tmp_path):
    from tests.setup.test_init_disks import bind
    c = mk("a-1", "etcd", image="quay.io/coreos/etcd:v3.5", exposed=[2379])
    c["Mounts"] = [bind("/srv/etcd/logs", "/var/log/etcd")]
    code, text, said, *_ = run_init(tmp_path, [c], Fetch())
    assert code == 0 and "compress_etcd" in text and "#actions:" in text      # the log-folders-only branch
    assert "# no start action for etcd: it looks like a clustered or replicated store" in text
    assert load(tmp_path / "clockbot.yaml").actions == {}


def test_l5_the_host_log_folder_only_draft_names_the_clustered_unit_too():
    text = HF.build("db-only-no-impact-no-actions")
    assert "#actions:" in text and "# no start action for mariadb-galera" in text
