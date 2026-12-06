"""Tags become named things and taggings retain namespace rules and expiry."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from precis.port.runner import PortError, Runner
from tests.test_port_copy import (
    _connect,
    _rows,
    _run,
    _snapshot,
)
from tests.test_port_copy import copy_database as copy_database
from tests.test_port_copy import old_database as old_database

pytestmark = pytest.mark.db


@pytest.fixture
def tagged_database(old_database: str) -> str:
    with _connect(old_database) as connection, connection.transaction():
        connection.execute(
            "INSERT INTO tags (tag_id, namespace, value, created_at) VALUES "
            "(1200, 'OPEN', 'area:copy', '2026-01-01T00:00:00Z'), "
            "(1201, 'FLAG', 'copy-flag', '2026-01-01T00:00:00Z'), "
            "(1202, 'STATUS', 'doing', '2026-01-01T00:00:00Z'), "
            "(1203, 'STATUS', 'blocked', '2026-01-01T00:00:00Z'), "
            "(1204, 'OPEN', 'ask-user:see-chunk-8', '2026-01-01T00:00:00Z'), "
            "(1205, 'OPEN', 'area:other', '2026-01-01T00:00:00Z'), "
            "(1206, 'OPEN', 'alert-state:open', '2026-01-01T00:00:00Z'), "
            "(1207, 'OPEN', 'alert-state:resolved', '2026-01-01T00:00:00Z'), "
            "(1208, 'PRIO', 'high', '2026-01-01T00:00:00Z'), "
            "(1209, 'OPEN', 'copy-merged', '2026-01-01T00:00:00Z'), "
            "(1210, 'FLAG', 'copy-merged', '2026-01-02T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO ref_tags "
            "(ref_id, tag_id, set_by, created_at, expires_at) VALUES "
            "(1100, 1200, 'fixture-author', '2026-02-01T00:00:00Z', NULL), "
            "(1100, 1205, 'fixture-author', '2026-02-02T00:00:00Z', NULL), "
            "(1101, 1200, 'fixture-author', '2026-02-01T00:00:00Z', '2035-01-01T00:00:00Z'), "
            "(1101, 1202, 'fixture-author', '2026-03-01T00:00:00Z', NULL), "
            "(1101, 1203, 'fixture-author', '2026-04-01T00:00:00Z', NULL), "
            "(1102, 1204, 'fixture-author', '2026-03-01T00:00:00Z', NULL), "
            "(1102, 1208, 'fixture-author', '2026-03-01T00:00:00Z', NULL), "
            "(1105, 1206, 'fixture-author', '2026-03-01T00:00:00Z', NULL), "
            "(1105, 1207, 'fixture-author', '2026-04-01T00:00:00Z', NULL), "
            "(1100, 1209, 'fixture-author', '2026-03-01T00:00:00Z', NULL), "
            "(1100, 1210, 'fixture-author', '2026-04-01T00:00:00Z', NULL), "
            "(900, 1200, 'fixture-author', '2026-02-01T00:00:00Z', NULL)"
        )
        connection.execute(
            "UPDATE ref_tags SET principal = 'copy-principal' "
            "WHERE ref_id = 1101 AND tag_id = 1200"
        )
        connection.execute(
            "INSERT INTO chunk_tags (chunk_id, tag_id, set_by, created_at) VALUES "
            "(1100, 1200, 'fixture-author', '2026-02-01T00:00:00Z'), "
            "(202, 1201, 'fixture-author', '2026-02-01T00:00:00Z'), "
            "(211, 1201, 'fixture-author', '2026-02-01T00:00:00Z'), "
            "(914, 1200, 'fixture-author', '2026-02-01T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO chunks (chunk_id, ref_id, ord, chunk_kind, text, created_at) "
            "VALUES (1250, 1102, 8, 'tag_overflow', "
            "'ask-user: Which source should be used?', '2026-03-01T00:00:00Z')"
        )
        connection.execute(
            "UPDATE refs SET prio = CASE ref_id WHEN 1102 THEN 3 ELSE 8 END "
            "WHERE ref_id IN (1102, 1104)"
        )
        connection.execute(
            "INSERT INTO refs (ref_id, kind, title, prio, created_at, updated_at) "
            "VALUES (1251, 'quest', 'Prioritized quest', 5, "
            "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO tag_embeddings (namespace, value, embedder) "
            "VALUES ('OPEN', 'area:embedding-only', 'bge-m3')"
        )
    return old_database


def test_a_tag_is_a_live_thing_under_its_namespace_thing(
    tagged_database: str,
) -> None:
    _run(tagged_database)
    assert _rows(
        tagged_database,
        "SELECT t.type, t.root, t.title, t.version, t.retired_at, "
        "n.type AS namespace_type, n.title AS namespace_title, n.parent, n.data "
        "FROM core.alias a JOIN core.record t ON t.id = a.record "
        "JOIN core.record n ON n.id = t.parent "
        "WHERE a.scheme = 'tag' AND a.value = 'area:copy'",
    ) == [
        {
            "type": "tag",
            "root": None,
            "title": "copy",
            "version": False,
            "retired_at": None,
            "namespace_type": "tag",
            "namespace_title": "area",
            "parent": None,
            "data": {"single": False},
        }
    ]
    assert _rows(
        tagged_database,
        "SELECT n.id FROM core.alias a JOIN core.record t ON t.id = a.record "
        "JOIN core.record n ON n.id = t.parent "
        "JOIN core.alias na ON na.record = n.id "
        "WHERE a.scheme = 'tag' AND a.value = 'area:copy' "
        "AND na.scheme = 'tag' AND na.value = 'area:'",
    )


def test_a_tag_on_a_thing_keeps_its_actor_and_creation_time(
    tagged_database: str,
) -> None:
    _run(tagged_database)
    assert _rows(
        tagged_database,
        "SELECT t.record, t.namespace, t.single, t.set_by, t.created_at "
        "FROM core.tagging t JOIN core.alias a ON a.record = t.tag "
        "WHERE a.scheme = 'tag' AND a.value = 'area:copy' AND t.record = 1100",
    ) == [
        {
            "record": 1100,
            "namespace": "area",
            "single": False,
            "set_by": "fixture-author",
            "created_at": datetime(2026, 2, 1, tzinfo=UTC),
        }
    ]


def test_a_tag_on_a_piece_uses_the_new_piece_id(tagged_database: str) -> None:
    _run(tagged_database)
    target = _rows(
        tagged_database, "SELECT new_id FROM port.piece WHERE old_id = 1100"
    )[0]["new_id"]
    assert target != 1100
    assert _rows(
        tagged_database,
        "SELECT record FROM core.tagging t JOIN port.tag p ON p.new_id = t.tag "
        "WHERE p.old_id = 1200 AND record = %s",
        (target,),
    ) == [{"record": target}]


def test_a_folded_body_tag_lands_on_the_owning_thing(tagged_database: str) -> None:
    _run(tagged_database)
    assert _rows(
        tagged_database,
        "SELECT record FROM core.tagging t JOIN port.tag p ON p.new_id = t.tag "
        "WHERE p.old_id = 1201 AND record = 1101",
    ) == [{"record": 1101}]


def test_a_retired_piece_tag_stays_only_in_source(
    tagged_database: str,
) -> None:
    _run(tagged_database)
    assert (
        _rows(
            tagged_database,
            "SELECT record FROM core.tagging t JOIN port.tag p ON p.new_id = t.tag "
            "WHERE p.old_id = 1201 AND record = 200",
        )
        == []
    )
    assert _rows(
        tagged_database,
        "SELECT reason FROM port.tagging_source WHERE source = 'piece' AND old_id = 211",
    ) == [{"reason": "retired"}]
    assert _rows(
        tagged_database,
        "SELECT new_id, destination FROM port.piece WHERE old_id = 211",
    ) == [{"new_id": 200, "destination": "alias"}]
    assert not _rows(
        tagged_database,
        "SELECT id FROM core.record WHERE id IN (211, 212) OR version",
    )


def test_a_tagging_keeps_its_expiry(tagged_database: str) -> None:
    _run(tagged_database)
    assert _rows(
        tagged_database,
        "SELECT expires_at FROM core.tagging t JOIN port.tag p ON p.new_id = t.tag "
        "WHERE p.old_id = 1200 AND record = 1101",
    ) == [{"expires_at": datetime(2035, 1, 1, tzinfo=UTC)}]


def test_a_tagging_principal_becomes_its_registered_actor(
    tagged_database: str,
) -> None:
    _run(tagged_database)
    assert _rows(
        tagged_database,
        "SELECT t.set_by FROM core.tagging t JOIN port.tag p ON p.new_id = t.tag "
        "JOIN core.actor a ON a.slug = t.set_by "
        "WHERE p.old_id = 1200 AND record = 1101",
    ) == [{"set_by": "copy-principal"}]


def test_the_latest_tag_wins_in_a_single_valued_closed_namespace(
    tagged_database: str,
) -> None:
    _run(tagged_database)
    assert _rows(
        tagged_database,
        "SELECT a.value, t.single FROM core.tagging t "
        "JOIN core.alias a ON a.record = t.tag AND a.scheme = 'tag' "
        "WHERE t.record = 1101 AND t.namespace = 'STATUS'",
    ) == [{"value": "STATUS:blocked", "single": True}]


def test_an_uppercase_axis_keeps_every_value_a_record_carries(
    tagged_database: str,
) -> None:
    with _connect(tagged_database) as connection, connection.transaction():
        connection.execute(
            "INSERT INTO tags (tag_id, namespace, value, created_at) VALUES "
            "(1220, 'MATERIAL', 'mof', '2026-01-01T00:00:00Z'), "
            "(1221, 'MATERIAL', 'metal', '2026-01-01T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO ref_tags (ref_id, tag_id, set_by, created_at) VALUES "
            "(1100, 1220, 'fixture-author', '2026-02-01T00:00:00Z'), "
            "(1100, 1221, 'fixture-author', '2026-03-01T00:00:00Z')"
        )
    _run(tagged_database)
    assert _rows(
        tagged_database,
        "SELECT a.value, t.single FROM core.tagging t "
        "JOIN core.alias a ON a.record = t.tag AND a.scheme = 'tag' "
        "WHERE t.record = 1100 AND t.namespace = 'MATERIAL' ORDER BY a.value",
    ) == [
        {"value": "MATERIAL:metal", "single": False},
        {"value": "MATERIAL:mof", "single": False},
    ]


def test_distinct_values_coexist_in_an_open_namespace(tagged_database: str) -> None:
    _run(tagged_database)
    assert _rows(
        tagged_database,
        "SELECT a.value FROM core.tagging t "
        "JOIN core.alias a ON a.record = t.tag AND a.scheme = 'tag' "
        "WHERE t.record = 1100 AND t.namespace = 'area' ORDER BY a.value",
    ) == [{"value": "area:copy"}, {"value": "area:other"}]


def test_the_alert_state_namespace_remains_single_valued(
    tagged_database: str,
) -> None:
    _run(tagged_database)
    assert _rows(
        tagged_database,
        "SELECT a.value, t.single FROM core.tagging t "
        "JOIN core.alias a ON a.record = t.tag AND a.scheme = 'tag' "
        "WHERE t.record = 1105 AND t.namespace = 'alert-state'",
    ) == [{"value": "alert-state:resolved", "single": True}]


def test_a_bare_flag_has_no_namespace_parent(tagged_database: str) -> None:
    _run(tagged_database)
    assert _rows(
        tagged_database,
        "SELECT r.title, r.parent FROM core.record r "
        "JOIN core.alias a ON a.record = r.id "
        "WHERE a.scheme = 'tag' AND a.value = 'copy-flag'",
    ) == [{"title": "copy-flag", "parent": None}]


def test_equivalent_open_and_flag_tags_share_one_target_and_one_tagging(
    tagged_database: str,
) -> None:
    _run(tagged_database)
    mapping = _rows(
        tagged_database,
        "SELECT old_id, new_id FROM port.tag WHERE old_id IN (1209, 1210) ORDER BY old_id",
    )
    assert len(mapping) == 2
    assert mapping[0]["new_id"] == mapping[1]["new_id"]
    assert _rows(
        tagged_database,
        "SELECT count(*) AS n FROM core.tagging WHERE record = 1100 AND tag = %s",
        (mapping[0]["new_id"],),
    ) == [{"n": 1}]


def test_a_redirected_yield_tag_keeps_its_copied_overflow_target(
    tagged_database: str,
) -> None:
    _run(tagged_database)
    assert _rows(
        tagged_database,
        "SELECT a.value, c.text FROM core.tagging t "
        "JOIN core.alias a ON a.record = t.tag AND a.scheme = 'tag' "
        "JOIN port.piece p ON p.old_id = 1250 "
        "JOIN core.record c ON c.id = p.new_id "
        "WHERE t.record = 1102 AND a.value = 'ask-user:see-chunk-8' AND c.root = t.record",
    ) == [
        {
            "value": "ask-user:see-chunk-8",
            "text": "ask-user: Which source should be used?",
        }
    ]


@pytest.mark.parametrize("record, priority", [(1102, "3"), (1104, "8"), (1251, "5")])
def test_workflow_priority_is_a_single_numeric_tag_from_the_priority_column(
    tagged_database: str, record: int, priority: str
) -> None:
    _run(tagged_database)
    assert _rows(
        tagged_database,
        "SELECT a.value, t.single FROM core.tagging t "
        "JOIN core.alias a ON a.record = t.tag AND a.scheme = 'tag' "
        "WHERE t.record = %s AND t.namespace = 'PRIO'",
        (record,),
    ) == [{"value": f"PRIO:{priority}", "single": True}]


def test_a_tag_embedding_without_a_carrier_does_not_create_a_tag_record(
    tagged_database: str,
) -> None:
    _run(tagged_database)
    assert (
        _rows(
            tagged_database,
            "SELECT r.type, r.title FROM core.alias a JOIN core.record r ON r.id = a.record "
            "WHERE a.scheme = 'tag' AND a.value = 'area:embedding-only'",
        )
        == []
    )
    assert _rows(
        tagged_database,
        "SELECT reason FROM port.embedding_source WHERE source = 'tag_embeddings' AND old_key = 'OPEN' || chr(31) || 'area:embedding-only'",
    ) == [{"reason": "unused"}]


def test_every_kept_tag_maps_above_the_old_floor_and_every_cut_has_a_reason(
    tagged_database: str,
) -> None:
    _run(tagged_database)
    assert not _rows(
        tagged_database,
        "SELECT t.tag_id FROM tags t LEFT JOIN port.tag p ON p.old_id = t.tag_id "
        "LEFT JOIN core.record r ON r.id = p.new_id "
        "JOIN port.tag_decision d ON d.source = 'tag' AND d.old_id = t.tag_id "
        "WHERE (d.reason IS NULL AND (p.old_id IS NULL OR r.type <> 'tag' OR r.id <= 6000)) "
        "OR (d.reason IS NOT NULL AND p.old_id IS NOT NULL)",
    )
    assert _rows(tagged_database, "SELECT count(*) AS n FROM port.tag") == _rows(
        tagged_database,
        "SELECT count(*) AS n FROM port.tag_source WHERE source = 'tag'",
    )


def test_an_old_tag_handle_resolves_to_its_new_tag_record(
    tagged_database: str,
) -> None:
    _run(tagged_database)
    assert _rows(
        tagged_database,
        "SELECT record FROM core.alias WHERE scheme = 'handle' AND value = 'tg1200'",
    ) == _rows(
        tagged_database,
        "SELECT new_id AS record FROM port.tag WHERE old_id = 1200",
    )


@pytest.mark.parametrize(
    "namespace, value",
    # The old schema allows a free name in OPEN only (tags_namespace_check).
    [("OPEN", "alert-source:budget:quota")],
)
def test_a_tag_name_splits_at_its_first_colon_and_keeps_its_taggings(
    tagged_database: str, namespace: str, value: str
) -> None:
    with _connect(tagged_database) as connection, connection.transaction():
        connection.execute(
            "INSERT INTO tags (tag_id, namespace, value) VALUES (1300, %s, %s)",
            (namespace, value),
        )
        connection.execute(
            "INSERT INTO ref_tags(ref_id, tag_id, set_by) "
            "VALUES (1100, 1300, 'fixture-author')"
        )
        connection.execute(
            "INSERT INTO chunk_tags(chunk_id, tag_id, set_by) "
            "VALUES (200, 1300, 'fixture-author')"
        )
    _run(tagged_database)
    # Resolve the copied alias directly; older core.tag_id rejects extra colons.
    assert _rows(
        tagged_database,
        "SELECT t.title, n.title AS namespace FROM core.alias a "
        "JOIN core.record t ON t.id = a.record JOIN core.record n ON n.id = t.parent "
        "JOIN port.tag p ON p.new_id = t.id AND p.old_id = 1300 "
        "WHERE a.scheme = 'tag' AND a.value = 'alert-source:budget:quota'",
    ) == [{"title": "budget:quota", "namespace": "alert-source"}]
    assert _rows(
        tagged_database,
        "SELECT t.record, t.namespace FROM core.tagging t "
        "JOIN core.alias a ON a.record = t.tag "
        "WHERE a.scheme = 'tag' AND a.value = 'alert-source:budget:quota' ORDER BY t.record",
    ) == [
        {"record": 200, "namespace": "alert-source"},
        {"record": 1100, "namespace": "alert-source"},
    ]


def test_an_empty_tag_part_becomes_unnamed_with_the_same_taggings(
    tagged_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with _connect(tagged_database) as connection, connection.transaction():
        connection.execute(
            "INSERT INTO tags(tag_id, namespace, value) VALUES (1300, 'OPEN', 'thread:')"
        )
        connection.execute(
            "INSERT INTO ref_tags(ref_id, tag_id, set_by, created_at, expires_at) "
            "VALUES (1101, 1300, 'fixture-author', '2026-02-01T00:00:00Z', '2035-01-01T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO chunk_tags(chunk_id, tag_id, set_by, created_at) "
            "VALUES (200, 1300, 'fixture-author', '2026-02-01T00:00:00Z')"
        )
    _run(tagged_database)
    assert _rows(
        tagged_database,
        "SELECT t.title, n.title AS namespace FROM port.tag p "
        "JOIN core.record t ON t.id = p.new_id JOIN core.record n ON n.id = t.parent "
        "JOIN core.alias a ON a.record = t.id "
        "WHERE p.old_id = 1300 AND a.scheme = 'tag' AND a.value = 'thread:unnamed'",
    ) == [{"title": "unnamed", "namespace": "thread"}]
    assert _rows(
        tagged_database,
        "SELECT t.record, t.namespace, t.set_by, t.created_at, t.expires_at "
        "FROM core.tagging t JOIN port.tag p ON p.new_id = t.tag "
        "WHERE p.old_id = 1300 ORDER BY t.record",
    ) == [
        {
            "record": record,
            "namespace": "thread",
            "set_by": "fixture-author",
            "created_at": datetime(2026, 2, 1, tzinfo=UTC),
            "expires_at": expiry,
        }
        for record, expiry in [(200, None), (1101, datetime(2035, 1, 1, tzinfo=UTC))]
    ]
    output = capsys.readouterr().out
    assert "06 tags given the tag part unnamed: 1" in output
    assert "06 tags left out for an unusable name: 0" in output


def test_an_unused_tag_without_a_namespace_is_left_out_and_reported(
    tagged_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with _connect(tagged_database) as connection:
        connection.execute(
            "INSERT INTO tags(tag_id, namespace, value) VALUES (1300, 'OPEN', ':')"
        )
    _run(tagged_database)
    assert not _rows(tagged_database, "SELECT new_id FROM port.tag WHERE old_id = 1300")
    assert not _rows(
        tagged_database,
        "SELECT record FROM core.alias WHERE "
        "(scheme = 'tag' AND value = ':') OR (scheme = 'handle' AND value = 'tg1300')",
    )
    output = capsys.readouterr().out
    assert "06 tags left out for an unusable name: 1" in output
    assert "06 tags given the tag part unnamed: 0" in output


@pytest.mark.parametrize("subject", ["thing", "piece"])
def test_a_carried_tag_without_a_namespace_fails_tag_map(
    tagged_database: str, subject: str
) -> None:
    with _connect(tagged_database) as connection, connection.transaction():
        connection.execute(
            "INSERT INTO tags(tag_id, namespace, value) VALUES (1300, 'OPEN', ':')"
        )
        if subject == "thing":
            connection.execute(
                "INSERT INTO ref_tags(ref_id, tag_id, set_by) "
                "VALUES (1100, 1300, 'fixture-author')"
            )
        else:
            connection.execute(
                "INSERT INTO chunk_tags(chunk_id, tag_id, set_by) "
                "VALUES (200, 1300, 'fixture-author')"
            )
    with pytest.raises(PortError, match="tag_map"):
        _run(tagged_database)
    assert not _rows(tagged_database, "SELECT step FROM port.step WHERE step = 6")
    assert not _rows(tagged_database, "SELECT record FROM core.tagging")


def test_an_existing_name_in_the_tag_scheme_cannot_be_silently_repointed(
    tagged_database: str,
) -> None:
    with _connect(tagged_database) as connection:
        connection.execute(
            "INSERT INTO ref_identifiers (id_kind, id_value, ref_id) "
            "VALUES ('tag', 'area:copy', 1100)"
        )
    with pytest.raises(PortError, match="collisions") as refused:
        _run(tagged_database)
    assert "area:copy" in str(refused.value)
    assert not _rows(tagged_database, "SELECT step FROM port.step WHERE step = 6")
    assert _rows(
        tagged_database,
        "SELECT record FROM core.alias WHERE scheme = 'tag' AND value = 'area:copy'",
    ) == [{"record": 1100}]


def test_an_old_tag_handle_cannot_take_a_name_owned_by_another_record(
    tagged_database: str,
) -> None:
    with _connect(tagged_database) as connection:
        connection.execute("UPDATE refs SET handle = 'tg1200' WHERE ref_id = 1100")
    with pytest.raises(PortError, match="handle_collisions") as refused:
        _run(tagged_database)
    assert "tg1200" in str(refused.value)
    assert not _rows(tagged_database, "SELECT step FROM port.step WHERE step = 6")
    assert _rows(
        tagged_database,
        "SELECT record FROM core.alias WHERE scheme = 'handle' AND value = 'tg1200'",
    ) == [{"record": 1100}]


def test_taggings_of_jobs_and_skipped_pieces_are_left_out(
    tagged_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(tagged_database)
    assert not _rows(
        tagged_database, "SELECT record FROM core.tagging WHERE record IN (900, 914)"
    )
    output = capsys.readouterr().out
    assert "06 omitted taggings thing: 1" in output
    assert "06 omitted taggings piece: 1" in output


def test_every_tag_check_returns_no_rows_after_the_tag_step(
    tagged_database: str,
) -> None:
    runner = Runner()
    for number in range(1, 7):
        runner.run(tagged_database, step=number)
    for name, query in runner.steps[5].checks:
        assert _rows(tagged_database, query) == [], name


def test_copying_tags_leaves_all_old_tables_unchanged(tagged_database: str) -> None:
    before = _snapshot(tagged_database)
    _run(tagged_database)
    assert _snapshot(tagged_database) == before


def test_copying_tags_twice_does_nothing_the_second_time(tagged_database: str) -> None:
    _run(tagged_database)
    before = _snapshot(tagged_database, ("public", "core", "port"))
    assert Runner().run(tagged_database) == []
    assert _snapshot(tagged_database, ("public", "core", "port")) == before


@pytest.mark.parametrize(
    "namespace,value,reason,carrier",
    [
        ("EMBEDATTEMPT", "3", "attempt", 1100),
        ("OPEN", "attempt:summary", "attempt", 1100),
        ("OPEN", "child-failed:old-job", "child-failed", 1100),
        ("ROLECASCADE", "1", "marker", 1100),
        ("BIBMARK", "1", "marker", 1100),
        ("CHASETRIG", "2", "marker", 1100),
        ("OPEN", "plan:543631", "one-off", 1100),
        ("OPEN", "topic:2d-material", "one-off", 1100),
        ("OPEN", "interest:2d-materials", "one-off", 1100),
        ("OPEN", "cluster:6-ml-active-learning", "one-off", 1100),
        ("OPEN", "quest:161906", "id", 1100),
        ("OPEN", "release-main:023e89ea9ded", "id", 1100),
        ("OPEN", "discovered-via:cite:zwolinska20", "id", 1100),
        ("OPEN", "area:unused", "unused", 1106),
    ],
)
def test_each_tag_cut_omits_its_tagging_and_vector_with_a_reason(
    tagged_database: str,
    capsys: pytest.CaptureFixture[str],
    namespace: str,
    value: str,
    reason: str,
    carrier: int,
) -> None:
    with _connect(tagged_database) as connection, connection.transaction():
        connection.execute(
            "INSERT INTO tags(tag_id, namespace, value) VALUES (1500, %s, %s)",
            (namespace, value),
        )
        connection.execute(
            "INSERT INTO ref_tags(ref_id, tag_id, set_by) VALUES (%s,1500,'fixture-author')",
            (carrier,),
        )
        connection.execute(
            "INSERT INTO tag_embeddings(namespace,value,embedder,vector) "
            "VALUES (%s,%s,'bge-m3',array_fill(0.125::real, ARRAY[1024])::public.vector)",
            (namespace, value),
        )
    _run(tagged_database)
    assert _rows(
        tagged_database,
        "SELECT reason FROM port.tag_decision WHERE source = 'tag' AND old_id = 1500",
    ) == [{"reason": reason}]
    assert not _rows(tagged_database, "SELECT new_id FROM port.tag WHERE old_id = 1500")
    assert not _rows(
        tagged_database,
        "SELECT record FROM core.alias WHERE scheme = 'handle' AND value = 'tg1500'",
    )
    assert _rows(
        tagged_database,
        "SELECT reason FROM port.embedding_source WHERE source = 'tag_embeddings' AND old_id = 1500",
    ) == [{"reason": reason}]
    assert _rows(
        tagged_database,
        "SELECT reason FROM port.tagging_source WHERE source = 'thing' AND old_tag = 1500",
    ) == [{"reason": "retired" if reason == "unused" else reason}]
    assert f"08 omitted vectors tag_embeddings {reason}:" in capsys.readouterr().out


@pytest.mark.parametrize(
    "namespace,value",
    [
        ("OPEN", "EMBEDATTEMPT:3"),
        ("FLAG", "attempt:kept"),
        ("OPEN", "child-failed-other"),
        ("OPEN", "CASCADE:kept"),
        ("OPEN", "planning:kept"),
        ("OPEN", "discovered-via:get"),
    ],
)
def test_tag_cut_patterns_respect_the_old_namespace_and_prefix_boundary(
    tagged_database: str,
    namespace: str,
    value: str,
) -> None:
    with _connect(tagged_database) as connection, connection.transaction():
        connection.execute(
            "INSERT INTO tags(tag_id,namespace,value) VALUES (1500,%s,%s)",
            (namespace, value),
        )
        connection.execute(
            "INSERT INTO ref_tags(ref_id,tag_id,set_by) VALUES (1100,1500,'fixture-author')"
        )
    _run(tagged_database)
    assert _rows(
        tagged_database,
        "SELECT reason FROM port.tag_decision WHERE source = 'tag' AND old_id = 1500",
    ) == [{"reason": None}]
    assert _rows(
        tagged_database,
        "SELECT record FROM core.tagging t JOIN port.tag p ON p.new_id = t.tag WHERE p.old_id = 1500",
    ) == [{"record": 1100}]
