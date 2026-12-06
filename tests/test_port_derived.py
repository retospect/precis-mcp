"""Derived results retain routing, freshness and the old text's quantities."""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal

import pytest

from precis.port.runner import Runner
from tests.test_port_copy import (
    _connect,
    _rows,
    _run,
    _snapshot,
    copy_database,  # noqa: F401
    old_database,  # noqa: F401
)

pytestmark = pytest.mark.db


@pytest.fixture
def derived_database(old_database: str) -> Iterator[str]:  # noqa: F811
    with _connect(old_database) as connection:
        connection.execute(
            "UPDATE chunks SET keywords = ARRAY['mof'], numerics = ARRAY['3.5', '1.523 eV'], "
            'keywords_meta = \'{"version":"1.1","keywords":[{"long":"framework","score":0.8}]}\' '
            "WHERE chunk_id = 200"
        )
        connection.execute(
            "UPDATE chunks SET content_sha = encode(sha256(convert_to(text, 'UTF8')), 'hex') "
            "WHERE chunk_id IN (208, 210)"
        )
        connection.execute(
            "UPDATE chunks SET keywords = ARRAY['previous'], keywords_meta = jsonb_build_object('content_sha', repeat('f',64)) "
            "WHERE chunk_id = 210"
        )
        connection.execute(
            "INSERT INTO chunk_embeddings(chunk_id, embedder, vector, status, content_sha, ref_id, kind) "
            "SELECT c.chunk_id, 'bge-m3', array_fill(0.1::real, ARRAY[1024])::public.vector, 'ok', "
            "CASE WHEN c.chunk_id = 210 THEN repeat('f',64) ELSE c.content_sha END, c.ref_id, r.kind "
            "FROM chunks c JOIN refs r USING(ref_id) WHERE c.chunk_id IN (200, 201, 202, 208, 210, 211, 901)"
        )
        connection.execute(
            "INSERT INTO chunk_summaries(chunk_id, summarizer, text, content_sha) "
            "SELECT chunk_id, 'rake-lemma', 'Derived summary', "
            "CASE WHEN chunk_id = 210 THEN repeat('f',64) ELSE content_sha END "
            "FROM chunks WHERE chunk_id IN (200, 208, 210, 211)"
        )
        connection.execute(
            "INSERT INTO chunk_summaries(chunk_id, summarizer, status, text) "
            "VALUES (204, 'rake-lemma', 'failed', NULL)"
        )
        connection.execute(
            "INSERT INTO ref_embeddings(ref_id, embedder, embedding) "
            "VALUES (1100, 'bge-m3', array_fill(0.2::real, ARRAY[1024])::public.vector)"
        )
        connection.execute(
            "INSERT INTO claim_embeddings(hub_ref_id, embedder, claim_sha, vector) "
            "VALUES (1107, 'bge-m3', 'unknown-old-claim', array_fill(0.3::real, ARRAY[1024])::public.vector)"
        )
    yield old_database


def test_a_card_becomes_a_summary_of_its_thing_and_includes_seeded_cards(
    derived_database: str,
) -> None:
    _run(derived_database)
    assert _rows(
        derived_database,
        "SELECT record, kind, text FROM core.summary WHERE record = 1100 AND kind = 'card_combined'",
    ) == [{"record": 1100, "kind": "card_combined", "text": "Paper card"}]
    assert (
        _rows(derived_database, "SELECT count(*) AS n FROM core.summary")[0]["n"] >= 141
    )
    assert not _rows(
        derived_database, "SELECT id FROM core.record WHERE text = 'Paper card'"
    )


def test_keywords_preserve_quantity_spellings_and_only_unitless_values_become_numbers(
    derived_database: str,
) -> None:
    _run(derived_database)
    row = _rows(
        derived_database,
        "SELECT terms, numbers, of_hash = r.hash AS current FROM core.keyword k JOIN core.record r ON r.id = k.record WHERE record = 200",
    )[0]
    assert set(row["terms"]) == {"mof", "3.5", "1.523 eV"}
    assert row["numbers"] == [Decimal("3.5")]
    assert row["current"] is True
    assert _rows(
        derived_database,
        "SELECT value->>'version' AS version FROM core.state WHERE record = 200 AND key = 'derive.keywords_meta.200'",
    ) == [{"version": "1.1"}]


def test_a_vector_uses_its_things_type_partition_and_registered_embedder(
    derived_database: str,
) -> None:
    _run(derived_database)
    assert _rows(
        derived_database,
        "SELECT e.record, e.type, e.root, e.embedder, e.part, e.tableoid::regclass::text AS partition, "
        "public.vector_dims(e.vector) AS dim, e.of_hash = r.hash AS current "
        "FROM core.embedding e JOIN core.record r ON r.id = e.record WHERE e.record = 200",
    ) == [
        {
            "record": 200,
            "type": "paper",
            "root": 1100,
            "embedder": "bge-m3",
            "part": "body",
            "partition": "core.embedding_paper",
            "dim": 1024,
            "current": True,
        }
    ]


def test_a_type_without_a_legal_partition_slug_keeps_the_shared_partition(
    derived_database: str,
) -> None:
    with _connect(derived_database) as connection:
        connection.execute(
            "INSERT INTO kinds(slug, title) VALUES ('hyphen-kind', 'Hyphen kind')"
        )
        connection.execute(
            "INSERT INTO refs(ref_id, kind, title) VALUES (1200, 'hyphen-kind', 'Other thing')"
        )
        connection.execute(
            "INSERT INTO chunks(chunk_id, ref_id, ord, chunk_kind, text) VALUES (1201, 1200, 0, 'paragraph', 'Other body')"
        )
        connection.execute(
            "INSERT INTO chunk_embeddings(chunk_id, embedder, vector, ref_id, kind) "
            "VALUES (1201, 'bge-m3', array_fill(0.1::real, ARRAY[1024])::public.vector, 1200, 'hyphen-kind')"
        )
    _run(derived_database)
    assert _rows(
        derived_database,
        "SELECT tableoid::regclass::text AS partition FROM core.embedding WHERE record = 1201",
    ) == [{"partition": "core.embedding_shared"}]


def test_a_folded_bodys_vector_moves_to_the_thing_when_the_text_is_identical(
    derived_database: str,
) -> None:
    _run(derived_database)
    assert _rows(
        derived_database,
        "SELECT e.record, e.root, e.type, e.of_hash = r.hash AS current FROM core.embedding e "
        "JOIN core.record r ON r.id = e.record WHERE e.record = 1101",
    ) == [{"record": 1101, "root": 1101, "type": "memory", "current": True}]


def test_a_card_vector_names_its_summary_part_and_never_certifies_an_unknown_source(
    derived_database: str,
) -> None:
    _run(derived_database)
    row = _rows(
        derived_database,
        "SELECT e.part, e.of_hash = s.of_hash AS same_source, e.of_hash <> r.hash AS stale "
        "FROM core.embedding e JOIN core.record r ON r.id = e.record "
        "JOIN core.summary s ON s.record = e.record AND s.kind = 'card_combined' "
        "WHERE e.record = 1100 AND e.part = 'summary:card_combined'",
    )[0]
    assert row == {"part": "summary:card_combined", "same_source": True, "stale": True}


def test_derived_rows_from_changed_text_remain_visibly_stale(
    derived_database: str,
) -> None:
    _run(derived_database)
    assert _rows(
        derived_database,
        "SELECT e.of_hash <> r.hash AS stale_vector, s.of_hash <> r.hash AS stale_summary "
        "FROM core.record r JOIN core.embedding e ON e.record = r.id "
        "JOIN core.summary s ON s.record = r.id WHERE r.id = 210",
    ) == [{"stale_vector": True, "stale_summary": True}]
    assert _rows(
        derived_database,
        "SELECT k.of_hash <> r.hash AS stale_keyword FROM core.keyword k JOIN core.record r ON r.id = k.record WHERE record = 210",
    ) == [{"stale_keyword": True}]
    assert _rows(
        derived_database,
        "SELECT e.of_hash = r.hash AS current FROM core.record r JOIN core.embedding e ON e.record = r.id WHERE r.id = 208",
    ) == [{"current": True}]


def test_ref_and_claim_vectors_keep_distinct_parts_without_inventing_freshness(
    derived_database: str,
) -> None:
    _run(derived_database)
    assert _rows(
        derived_database,
        "SELECT e.part, e.of_hash <> r.hash AS stale FROM core.embedding e JOIN core.record r ON r.id = e.record "
        "WHERE e.part IN ('title', 'claim') ORDER BY e.part",
    ) == [{"part": "claim", "stale": True}, {"part": "title", "stale": True}]


def _assert_tag_vector(address: str, name: str, value: float) -> None:
    assert _rows(
        address,
        "SELECT e.part, e.embedder, e.vector::real[] AS vector "
        "FROM core.alias a JOIN core.record r ON r.id = a.record AND r.type = 'tag' "
        "JOIN core.embedding e ON e.record = r.id "
        "WHERE a.scheme = 'tag' AND a.value = %s",
        (name,),
    ) == [{"part": "tag", "embedder": "bge-m3", "vector": [value] * 1024}]
    assert _rows(
        address,
        "SELECT s.reason FROM port.embedding_source s "
        "JOIN core.alias a ON a.record = s.record "
        "WHERE s.source = 'tag_embeddings' AND a.scheme = 'tag' AND a.value = %s",
        (name,),
    ) == [{"reason": None}]


def test_an_open_tag_vector_uses_the_value_as_its_full_name(
    derived_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with _connect(derived_database) as connection, connection.transaction():
        connection.execute(
            "INSERT INTO tags(namespace, value) VALUES ('OPEN', 'source:bbc')"
        )
        connection.execute(
            "INSERT INTO ref_tags(ref_id,tag_id,set_by) SELECT 1100,tag_id,'fixture-author' FROM tags WHERE namespace = 'OPEN' AND value = 'source:bbc'"
        )
        connection.execute(
            "INSERT INTO tag_embeddings(namespace, value, embedder, vector) "
            "VALUES ('OPEN', 'source:bbc', 'bge-m3', array_fill(0.125::real, ARRAY[1024])::public.vector)"
        )
    _run(derived_database)
    _assert_tag_vector(derived_database, "source:bbc", 0.125)
    assert "08 omitted vectors tag_embeddings" not in capsys.readouterr().out


def test_a_fixed_namespace_tag_vector_uses_the_namespace_and_value(
    derived_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # old_database already includes the STATUS/open tag.
    with _connect(derived_database) as connection:
        connection.execute(
            "INSERT INTO tag_embeddings(namespace, value, embedder, vector) "
            "VALUES ('STATUS', 'open', 'bge-m3', array_fill(0.25::real, ARRAY[1024])::public.vector)"
        )
    _run(derived_database)
    _assert_tag_vector(derived_database, "STATUS:open", 0.25)
    assert "08 omitted vectors tag_embeddings" not in capsys.readouterr().out


def test_an_empty_tag_part_vector_arrives_on_the_unnamed_tag(
    derived_database: str,
) -> None:
    with _connect(derived_database) as connection, connection.transaction():
        connection.execute(
            "INSERT INTO tags(namespace, value) VALUES ('OPEN', 'thread:')"
        )
        connection.execute(
            "INSERT INTO ref_tags(ref_id,tag_id,set_by) SELECT 1100,tag_id,'fixture-author' FROM tags WHERE namespace = 'OPEN' AND value = 'thread:'"
        )
        connection.execute(
            "INSERT INTO tag_embeddings(namespace, value, embedder, vector) "
            "VALUES ('OPEN', 'thread:', 'bge-m3', array_fill(0.375::real, ARRAY[1024])::public.vector)"
        )
    _run(derived_database)
    _assert_tag_vector(derived_database, "thread:unnamed", 0.375)


def test_a_tag_vector_without_a_usable_name_is_omitted_and_count_checks_pass(
    derived_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with _connect(derived_database) as connection, connection.transaction():
        connection.execute("INSERT INTO tags(namespace, value) VALUES ('OPEN', ':')")
        connection.execute(
            "INSERT INTO tag_embeddings(namespace, value, embedder, vector) "
            "VALUES ('OPEN', ':', 'bge-m3', array_fill(0.5::real, ARRAY[1024])::public.vector)"
        )
    _run(derived_database)
    assert _rows(
        derived_database,
        "SELECT s.record, s.reason FROM port.embedding_source s "
        "JOIN public.tags t ON t.tag_id = s.old_id "
        "WHERE s.source = 'tag_embeddings' AND t.namespace = 'OPEN' AND t.value = ':'",
    ) == [{"record": None, "reason": "unused"}]
    assert not _rows(
        derived_database, "SELECT record FROM core.embedding WHERE part = 'tag'"
    )
    assert "08 omitted vectors tag_embeddings unused: 1" in capsys.readouterr().out
    for name, query in next(s for s in Runner().steps if s.step == 8).checks:
        assert _rows(derived_database, query) == [], name


def test_a_vector_without_a_tag_row_or_carrier_is_left_out_as_unused(
    derived_database: str,
) -> None:
    with _connect(derived_database) as connection:
        connection.execute(
            "INSERT INTO tag_embeddings(namespace, value, embedder, vector) "
            "VALUES ('OPEN', 'source:orphan', 'bge-m3', array_fill(0.625::real, ARRAY[1024])::public.vector)"
        )
    assert not _rows(
        derived_database,
        "SELECT tag_id FROM tags WHERE namespace = 'OPEN' AND value = 'source:orphan'",
    )
    runner = Runner()
    for number in range(1, 8):
        runner.run(derived_database, step=number)
    # A vector alone is not a carrier of its tag.
    assert (
        _rows(
            derived_database,
            "SELECT r.type, r.title FROM core.alias a JOIN core.record r ON r.id = a.record "
            "JOIN port.tag_source s ON s.name = a.value AND s.source = 'embedding' "
            "WHERE a.scheme = 'tag' AND a.value = 'source:orphan' AND s.old_id IS NULL",
        )
        == []
    )
    # The vector is keyed by its old (namespace, value), not by a tag number.
    runner.run(derived_database, step=8)
    assert (
        _rows(
            derived_database,
            "SELECT e.part, e.embedder FROM core.embedding e JOIN core.alias a "
            "ON a.record = e.record WHERE a.scheme = 'tag' AND a.value = 'source:orphan'",
        )
        == []
    )
    assert _rows(
        derived_database,
        "SELECT reason FROM port.embedding_source WHERE source = 'tag_embeddings' AND old_key = 'OPEN' || chr(31) || 'source:orphan'",
    ) == [{"reason": "unused"}]


def test_retired_failed_and_job_results_are_omitted_and_reported_without_work_or_vector_indexes(
    derived_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(derived_database)
    assert not _rows(
        derived_database, "SELECT record FROM core.embedding WHERE record IN (211, 901)"
    )
    # Keep migration-owned namespace work while refusing copy-generated work.
    assert not _rows(derived_database, "SELECT record FROM port.new_work")
    assert not _rows(
        derived_database,
        "SELECT i.indexrelid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "JOIN pg_am a ON a.oid = c.relam JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'core' AND a.amname = 'hnsw'",
    )
    output = capsys.readouterr().out
    assert "omitted summaries chunk_summaries failed: 1" in output
    assert "SELECT core.index('paper', 'bge-m3');" in output


@pytest.mark.parametrize("include_survivor_results", [False, True])
def test_aliased_piece_results_are_omitted_and_counted_as_retired(
    derived_database: str,
    capsys: pytest.CaptureFixture[str],
    include_survivor_results: bool,
) -> None:
    with _connect(derived_database) as connection:
        connection.execute(
            "UPDATE chunks SET keywords = ARRAY['aliased'] WHERE chunk_id = 211"
        )
        connection.execute(
            "UPDATE chunk_summaries SET text = 'Aliased summary' WHERE chunk_id = 211"
        )
        if not include_survivor_results:
            connection.execute("DELETE FROM chunk_embeddings WHERE chunk_id = 200")
            connection.execute("DELETE FROM chunk_summaries WHERE chunk_id = 200")
            connection.execute(
                "UPDATE chunks SET keywords = NULL, numerics = '{}'::text[], "
                "keywords_meta = NULL WHERE chunk_id = 200"
            )
    before = _snapshot(derived_database)
    _run(derived_database)
    assert _snapshot(derived_database) == before
    assert _rows(
        derived_database,
        "SELECT new_id, destination FROM port.piece WHERE old_id = 211",
    ) == [{"new_id": 200, "destination": "alias"}]
    assert not _rows(
        derived_database, "SELECT id FROM core.record WHERE id = 211 OR version"
    )
    assert _rows(
        derived_database,
        "SELECT reason FROM port.summary_source WHERE source = 'chunk_summaries' AND chunk_id = 211",
    ) == [{"reason": "retired"}]
    assert _rows(
        derived_database, "SELECT reason FROM port.keyword_source WHERE chunk_id = 211"
    ) == [{"reason": "retired"}]
    assert _rows(
        derived_database,
        "SELECT reason FROM port.embedding_source WHERE source = 'chunk_embeddings' AND old_id = 211",
    ) == [{"reason": "retired"}]
    assert _rows(
        derived_database,
        "SELECT text FROM core.summary WHERE record = 200 AND kind = 'rake-lemma'",
    ) == ([{"text": "Derived summary"}] if include_survivor_results else [])
    assert _rows(
        derived_database,
        "SELECT terms, numbers FROM core.keyword WHERE record = 200",
    ) == (
        [{"terms": ["1.523 eV", "3.5", "mof"], "numbers": [Decimal("3.5")]}]
        if include_survivor_results
        else []
    )
    assert _rows(
        derived_database,
        "SELECT record FROM core.embedding WHERE record = 200 AND embedder = 'bge-m3' AND part = 'body'",
    ) == ([{"record": 200}] if include_survivor_results else [])
    output = capsys.readouterr().out
    assert "08 omitted summaries chunk_summaries retired: 1" in output
    assert "08 omitted keywords retired: 1" in output
    assert "08 omitted vectors chunk_embeddings retired: 1" in output


def test_every_derived_check_passes_without_changing_old_rows_or_repeating_results(
    derived_database: str,
) -> None:
    before = _snapshot(derived_database)
    _run(derived_database)
    assert _snapshot(derived_database) == before
    for name, query in next(s for s in Runner().steps if s.step == 8).checks:
        assert _rows(derived_database, query) == [], name
    copied = _snapshot(derived_database, ("core", "port"))
    assert Runner().run(derived_database) == []
    assert _snapshot(derived_database, ("core", "port")) == copied
