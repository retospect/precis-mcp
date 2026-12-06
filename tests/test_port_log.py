"""Historical log routing on the disposable old-layout fixture."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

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
def logged_database(old_database: str) -> Iterator[str]:  # noqa: F811
    with _connect(old_database) as connection:
        connection.execute(
            "INSERT INTO ref_events(ref_id, source, event, payload, duration_ms, cost_usd, ts) VALUES "
            "(1100, 'log-reader', 'opened', '{\"view\":\"full\"}', 12, 0.25, '2026-03-01T00:00:00Z'), "
            "(900, 'log-reader', 'finished', NULL, NULL, NULL, '2026-03-01T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO chunk_events(chunk_id, event_kind, prev_text, source, ts) VALUES "
            "(208, 'edited', 'Saved earlier paragraph', '{\"writer\":{\"actor\":\"log-editor\"}}', '2026-03-02T00:00:00Z'), "
            "(202, 'edited', 'Earlier memory body', '{\"actor\":\"log-editor\"}', '2026-03-02T00:00:00Z'), "
            "(1100, 'created', NULL, '{}', '2026-03-02T00:00:00Z'), "
            "(901, 'created', NULL, '{}', '2026-03-02T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO revisions(target_kind, target_id, event, actor, reason, prev_state, at) "
            "SELECT 'ref', ref_id, 'edited', 'revision-editor', 'Saved edit', "
            "to_jsonb(r) || jsonb_build_object('title', 'Earlier title'), '2026-03-03T00:00:00Z' "
            "FROM refs r WHERE ref_id = 1101"
        )
        connection.execute(
            "INSERT INTO chunk_corrections(ref_id, chunk_id, extracted_span, corrected_span, tier, created_by) "
            "VALUES (1100, 200, 'bad span', 'correct span', 'human-read', 'correction-reader')"
        )
    yield old_database


def test_a_things_log_keeps_its_actor_time_payload_and_cost(
    logged_database: str,
) -> None:
    _run(logged_database)
    row = _rows(
        logged_database,
        "SELECT record, actor, at, payload FROM core.event WHERE event = 'legacy.ref.opened'",
    )[0]
    assert row["record"] == 1100
    assert row["actor"] == "log-reader"
    assert row["at"].isoformat().startswith("2026-03-01")
    assert row["payload"]["payload"] == {"view": "full"}
    assert row["payload"]["duration_ms"] == 12
    assert row["payload"]["cost_usd"] == 0.25


def test_a_piece_log_points_at_the_piece_and_names_its_saved_version(
    logged_database: str,
) -> None:
    _run(logged_database)
    row = _rows(
        logged_database,
        "SELECT e.record, e.actor, e.payload, v.text FROM core.event e "
        "JOIN core.record v ON v.id = (e.payload->>'previous_record')::bigint "
        "WHERE e.event = 'legacy.chunk.edited'",
    )[0]
    assert row["record"] == 208
    assert row["actor"] == "log-editor"
    assert row["text"] == "Saved earlier paragraph"
    assert "prev_text" not in row["payload"]


def test_a_folded_bodys_log_points_at_its_thing(logged_database: str) -> None:
    _run(logged_database)
    assert _rows(
        logged_database,
        "SELECT record, payload->>'prev_text' AS previous FROM core.event WHERE payload->>'old_chunk_id' = '202'",
    ) == [{"record": 1101, "previous": "Earlier memory body"}]


def test_a_colliding_piece_number_uses_the_map_instead_of_the_things_number(
    logged_database: str,
) -> None:
    _run(logged_database)
    piece = _rows(logged_database, "SELECT new_id FROM port.piece WHERE old_id = 1100")[
        0
    ]["new_id"]
    assert piece > 6000
    assert _rows(
        logged_database,
        "SELECT record FROM core.event WHERE payload->>'old_chunk_id' = '1100'",
    ) == [{"record": piece}]


def test_a_ref_revision_names_the_saved_record_without_repeating_its_text(
    logged_database: str,
) -> None:
    _run(logged_database)
    row = _rows(
        logged_database,
        "SELECT e.record, e.payload, v.title FROM core.event e "
        "JOIN core.record v ON v.id = (e.payload->>'previous_record')::bigint "
        "WHERE e.event = 'legacy.revision.edited'",
    )[0]
    assert row["record"] == 1101
    assert row["title"] == "Earlier title"
    assert "prev_state" not in row["payload"]


def test_an_extraction_correction_becomes_an_attributed_content_log(
    logged_database: str,
) -> None:
    _run(logged_database)
    assert _rows(
        logged_database,
        "SELECT record, actor, payload->>'corrected_span' AS corrected FROM core.event "
        "WHERE event = 'legacy.correction'",
    ) == [{"record": 200, "actor": "correction-reader", "corrected": "correct span"}]


def test_a_string_writer_identity_is_registered_before_piece_edit_attribution(
    logged_database: str,
) -> None:
    with _connect(logged_database) as connection:
        connection.execute(
            "INSERT INTO chunk_events(chunk_id, event_kind, prev_text, source, ts) "
            "VALUES (208, 'edited', 'Another previous paragraph', '{\"writer\":\"string-editor\"}', '2026-04-01T00:00:00Z')"
        )
    _run(logged_database)
    assert _rows(
        logged_database, "SELECT edited_by FROM core.record WHERE id = 208"
    ) == [{"edited_by": "string-editor"}]
    assert _rows(
        logged_database,
        "SELECT actor FROM core.event WHERE payload->'source'->>'writer' = 'string-editor'",
    ) == [{"actor": "string-editor"}]


def test_job_log_lines_are_omitted_and_counted_by_source_and_kind(
    logged_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(logged_database)
    assert not _rows(
        logged_database, "SELECT id FROM core.event WHERE record IN (900, 901)"
    )
    output = capsys.readouterr().out
    assert "omitted events ref_events job: 1" in output
    assert "omitted events chunk_events job: 1" in output


def test_every_log_check_passes_without_changing_old_rows_or_replaying_events(
    logged_database: str,
) -> None:
    from precis.port.runner import Runner

    before = _snapshot(logged_database)
    _run(logged_database)
    assert _snapshot(logged_database) == before
    for name, query in next(s for s in Runner().steps if s.step == 7).checks:
        assert _rows(logged_database, query) == [], name
    copied = _snapshot(logged_database, ("core", "port"))
    assert Runner().run(logged_database) == []
    assert _snapshot(logged_database, ("core", "port")) == copied
