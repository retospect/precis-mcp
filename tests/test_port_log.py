"""Old logs and edit history remain in the untouched source archive."""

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


def test_old_logs_create_no_legacy_events(
    logged_database: str,
) -> None:
    _run(logged_database)
    assert not _rows(
        logged_database,
        "SELECT id FROM core.event WHERE event LIKE 'legacy.%'",
    )
    assert not _rows(logged_database, "SELECT id FROM port.new_event")


def test_saved_content_creates_no_version_records(
    logged_database: str,
) -> None:
    _run(logged_database)
    assert not _rows(logged_database, "SELECT id FROM core.record WHERE version")
    assert not _rows(
        logged_database,
        "SELECT id FROM core.record WHERE title = 'Earlier title' "
        "OR text IN ('Saved earlier paragraph', 'Earlier memory body')",
    )


def test_a_colliding_piece_number_keeps_its_current_record_without_a_legacy_event(
    logged_database: str,
) -> None:
    _run(logged_database)
    piece = _rows(logged_database, "SELECT new_id FROM port.piece WHERE old_id = 1100")[
        0
    ]["new_id"]
    assert piece > 6000
    assert _rows(
        logged_database,
        "SELECT text, version FROM core.record WHERE id = %s",
        (piece,),
    ) == [{"text": "Collision paragraph", "version": False}]
    assert not _rows(
        logged_database,
        "SELECT id FROM core.event WHERE event LIKE 'legacy.%%' AND record = %s",
        (piece,),
    )


@pytest.mark.parametrize(
    "table",
    [
        "public.ref_events",
        "public.chunk_events",
        "public.revisions",
        "public.chunk_corrections",
    ],
)
def test_the_log_archive_keeps_every_row_and_value(
    logged_database: str, table: str
) -> None:
    before = _snapshot(logged_database)
    assert before[table]
    _run(logged_database)
    assert _snapshot(logged_database)[table] == before[table]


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
        "SELECT slug FROM core.actor WHERE slug = 'string-editor'",
    ) == [{"slug": "string-editor"}]
    assert not _rows(
        logged_database, "SELECT id FROM core.event WHERE event LIKE 'legacy.%'"
    )


def test_copying_twice_leaves_old_rows_unchanged_and_replays_no_events(
    logged_database: str,
) -> None:
    from precis.port.runner import Runner

    before = _snapshot(logged_database)
    _run(logged_database)
    assert _snapshot(logged_database) == before
    assert not _rows(logged_database, "SELECT id FROM core.record WHERE version")
    assert not _rows(
        logged_database, "SELECT id FROM core.event WHERE event LIKE 'legacy.%'"
    )
    copied = _snapshot(logged_database, ("core", "port"))
    assert Runner().run(logged_database) == []
    assert _snapshot(logged_database, ("core", "port")) == copied
