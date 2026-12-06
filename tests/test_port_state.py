"""Maintenance state and attention survive record folding without replay."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from psycopg.types.json import Jsonb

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
def state_database(old_database: str) -> Iterator[str]:  # noqa: F811
    with _connect(old_database) as connection:
        connection.execute(
            "UPDATE refs SET updated_at = '2026-03-06T00:00:00Z', auto_refresh_days = 7, "
            "refreshed_at = '2026-03-01T00:00:00Z', last_viewed_at = '2026-03-05T00:00:00Z', "
            "last_recalled_at = '2026-03-04T00:00:00Z', human_verified_by = 'fixture-author', "
            "human_verified_at = '2026-03-02T00:00:00Z', human_verified_note = 'Checked', "
            'meta = meta || \'{"pipeline":{"pending":true},"custom_field":"content"}\' WHERE ref_id = 1101'
        )
        connection.execute(
            "UPDATE refs SET meta = meta || '{\"markup_refetch\":true}' WHERE ref_id = 1100"
        )
        connection.execute(
            "UPDATE chunks SET accesses = 5, last_seen = '2026-03-03T00:00:00Z', "
            "last_dreamt = '2026-03-02T00:00:00Z', last_watched = '2026-03-01T00:00:00Z' "
            "WHERE chunk_id = 202"
        )
        connection.execute(
            "UPDATE chunks SET meta = meta || '{\"no_index\":true}', accesses = 4 WHERE chunk_id = 200"
        )
        connection.execute(
            "INSERT INTO ref_reads(ref_id, n_agent, n_human, last_agent_at, last_human_at, "
            "prev_agent_at, last_agent_reader, first_read_at) VALUES "
            "(1101, 2, 3, '2026-03-04T00:00:00Z', '2026-03-02T00:00:00Z', "
            "'2026-03-01T00:00:00Z', 'reader', '2026-02-01T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO ref_body_bytes(ref_id, body_bytes, computed_at) "
            "VALUES (1101, 11, '2026-03-01T00:00:00Z') ON CONFLICT(ref_id) "
            "DO UPDATE SET body_bytes = EXCLUDED.body_bytes, computed_at = EXCLUDED.computed_at"
        )
    yield old_database


def test_refresh_and_maintenance_clocks_become_namespaced_state(
    state_database: str,
) -> None:
    _run(state_database)
    states = {
        r["key"]: r["value"]
        for r in _rows(
            state_database, "SELECT key, value FROM core.state WHERE record = 1101"
        )
    }
    assert states["core.auto_refresh_days"] == 7
    assert states["core.refreshed_at"].startswith("2026-03-01")
    assert states["core.updated_at"].startswith("2026-03-06")
    assert states["core.body_bytes"] == 11


def test_trust_and_verification_state_keep_the_old_values(state_database: str) -> None:
    _run(state_database)
    old = _rows(
        state_database,
        "SELECT trust_origin, trust_confidence, trust_write_version FROM refs WHERE ref_id = 1101",
    )[0]
    states = {
        r["key"]: r["value"]
        for r in _rows(
            state_database, "SELECT key, value FROM core.state WHERE record = 1101"
        )
    }
    for column, value in old.items():
        assert states[f"provenance.{column}"] == value
    assert states["provenance.human_verified_by"] == "fixture-author"
    assert states["provenance.human_verified_note"] == "Checked"


def test_deferred_metadata_moves_to_its_module_while_custom_content_stays_in_data(
    state_database: str,
) -> None:
    _run(state_database)
    assert _rows(
        state_database,
        "SELECT value FROM core.state WHERE record = 1101 AND key = 'factory.pipeline'",
    ) == [{"value": {"pending": True}}]
    assert _rows(
        state_database,
        "SELECT value FROM core.state WHERE record = 1100 AND key = 'paper.markup_refetch'",
    ) == [{"value": True}]
    data = _rows(state_database, "SELECT data FROM core.record WHERE id = 1101")[0][
        "data"
    ]
    assert data["custom_field"] == "content"
    assert "pipeline" not in data


def test_a_folded_body_keeps_its_counter_and_attention_times_on_the_thing(
    state_database: str,
) -> None:
    _run(state_database)
    row = _rows(state_database, "SELECT * FROM core.attention WHERE record = 1101")[0]
    assert row["reads"] == 10
    assert row["seen_at"].isoformat().startswith("2026-03-03")
    assert row["dreamt_at"].isoformat().startswith("2026-03-02")
    assert row["watched_at"].isoformat().startswith("2026-03-01")
    assert row["recalled_at"].isoformat().startswith("2026-03-04")
    assert row["read_at"].isoformat().startswith("2026-03-05")


def test_the_focused_reader_split_and_previous_times_remain_available(
    state_database: str,
) -> None:
    _run(state_database)
    value = _rows(
        state_database,
        "SELECT value FROM core.state WHERE record = 1101 AND key = 'core.ref_reads'",
    )[0]["value"]
    assert (value["n_agent"], value["n_human"]) == (2, 3)
    assert value["last_agent_reader"] == "reader"
    assert value["prev_agent_at"].startswith("2026-03-01")


def test_no_index_leaves_content_data_and_preserves_its_source_value(
    state_database: str,
) -> None:
    _run(state_database)
    assert _rows(
        state_database,
        "SELECT value FROM core.state WHERE record = 200 AND key = 'search.no_index'",
    ) == [{"value": True}]
    assert _rows(
        state_database,
        "SELECT value FROM core.state WHERE record = 200 AND key = 'search.legacy_no_index.200'",
    ) == [{"value": True}]
    assert not _rows(
        state_database,
        "SELECT id FROM core.record WHERE id = 200 AND data ? 'no_index'",
    )


@pytest.mark.parametrize("meta", ['broken {"json"', ["old", {"pipeline": "content"}]])
def test_state_source_counts_pass_with_non_object_metadata(
    state_database: str, meta: str | list[object]
) -> None:
    from precis.port.runner import Runner

    with _connect(state_database) as connection:
        connection.execute(
            "UPDATE refs SET meta = %s WHERE ref_id = 1102", (Jsonb(meta),)
        )
    _run(state_database)
    check = dict(next(step for step in Runner().steps if step.step == 9).checks)[
        "state_source_counts"
    ]
    assert _rows(state_database, check) == []
    assert not _rows(state_database, "SELECT id FROM core.record WHERE id = 1102")
    assert (
        _rows(
            state_database,
            "SELECT key FROM core.state WHERE record = 1102 ORDER BY key",
        )
        == []
    )
    assert _rows(
        state_database, "SELECT reason FROM port.left_out WHERE ref_id = 1102"
    ) == [{"reason": "metadata"}]


def test_every_state_check_passes_without_changing_old_rows_or_counting_accesses_twice(
    state_database: str,
) -> None:
    from precis.port.runner import Runner

    before = _snapshot(state_database)
    _run(state_database)
    assert _snapshot(state_database) == before
    for name, query in next(s for s in Runner().steps if s.step == 9).checks:
        assert _rows(state_database, query) == [], name
    copied = _snapshot(state_database, ("core", "port"))
    assert Runner().run(state_database) == []
    assert _snapshot(state_database, ("core", "port")) == copied
