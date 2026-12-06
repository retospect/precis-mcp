"""Link copying preserves canonical edges and refuses invalid graph shapes."""

from __future__ import annotations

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
def linked_database(old_database: str) -> str:
    with _connect(old_database) as connection, connection.transaction():
        connection.execute(
            "INSERT INTO relations "
            "(slug, inverse_slug, is_symmetric, functional, acyclic) VALUES "
            "('copy-edge', 'copy-inverse', false, false, false), "
            "('copy-inverse', 'copy-edge', false, false, false), "
            "('copy-piece', NULL, false, false, false), "
            "('copy-job', NULL, false, false, false), "
            "('copy-single', 'copy-slot', false, true, false), "
            "('copy-slot', 'copy-single', false, false, false), "
            "('copy-cycle', NULL, false, false, true), "
            "('copy-symmetric', NULL, true, false, false)"
        )
        connection.execute(
            "INSERT INTO links "
            "(link_id, src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id, "
            "relation, set_by, meta, created_at) VALUES "
            "(1200, 1101, NULL, 1100, NULL, 'copy-inverse', 'fixture-author', "
            '\'{"note":"first","weight":2}\', \'2026-03-01T00:00:00Z\'), '
            "(1201, 1100, NULL, 1101, NULL, 'copy-edge', 'fixture-author', "
            "'{\"note\":\"second\"}', '2026-04-01T00:00:00Z'), "
            "(1202, 1101, NULL, 1100, 1100, 'copy-piece', 'fixture-author', "
            "'{}', '2026-03-01T00:00:00Z'), "
            "(1203, 1100, NULL, 900, NULL, 'copy-job', 'fixture-author', "
            "'{}', '2026-03-01T00:00:00Z'), "
            "(1204, 1100, NULL, 910, 914, 'copy-piece', 'fixture-author', "
            "'{}', '2026-03-01T00:00:00Z'), "
            "(1205, 1101, NULL, 1100, NULL, 'copy-single', 'fixture-author', "
            "'{}', '2026-03-01T00:00:00Z'), "
            "(1206, 1105, NULL, 1100, NULL, 'copy-symmetric', 'fixture-author', "
            "'{}', '2026-03-01T00:00:00Z'), "
            "(1207, 1100, NULL, 1101, 202, 'copy-piece', 'fixture-author', "
            "'{}', '2026-03-01T00:00:00Z')"
        )
    return old_database


def test_an_inverse_link_is_turned_into_the_stored_direction(
    linked_database: str,
) -> None:
    _run(linked_database)
    assert _rows(
        linked_database,
        "SELECT src, dst, type, created_by, created_at FROM core.link "
        "WHERE type = 'copy-edge'",
    ) == [
        {
            "src": 1100,
            "dst": 1101,
            "type": "copy-edge",
            "created_by": "fixture-author",
            "created_at": _rows(
                linked_database,
                "SELECT created_at FROM links WHERE link_id = 1200",
            )[0]["created_at"],
        }
    ]


def test_duplicate_turned_links_keep_the_note_of_the_smallest_old_link_id(
    linked_database: str,
) -> None:
    _run(linked_database)
    assert _rows(
        linked_database, "SELECT note FROM core.link WHERE type = 'copy-edge'"
    ) == [{"note": {"note": "first", "weight": 2}}]


def test_a_piece_link_uses_the_piece_map_when_old_ids_collide(
    linked_database: str,
) -> None:
    _run(linked_database)
    piece = _rows(linked_database, "SELECT new_id FROM port.piece WHERE old_id = 1100")[
        0
    ]["new_id"]
    assert piece != 1100
    assert _rows(
        linked_database,
        "SELECT src, dst FROM core.link WHERE type = 'copy-piece' AND dst = %s",
        (piece,),
    ) == [{"src": 1101, "dst": piece}]


def test_a_link_to_a_folded_body_targets_its_thing(linked_database: str) -> None:
    _run(linked_database)
    assert _rows(
        linked_database,
        "SELECT src, dst FROM core.link WHERE type = 'copy-piece' AND dst = 1101",
    ) == [{"src": 1100, "dst": 1101}]


def test_a_link_whose_source_is_a_piece_uses_the_piece_map(
    linked_database: str,
) -> None:
    with _connect(linked_database) as connection:
        connection.execute(
            "INSERT INTO links "
            "(link_id, src_ref_id, src_chunk_id, dst_ref_id, relation, set_by) "
            "VALUES (1300, 1100, 1100, 1101, 'copy-piece', 'fixture-author')"
        )
    _run(linked_database)
    target = _rows(
        linked_database, "SELECT new_id FROM port.piece WHERE old_id = 1100"
    )[0]["new_id"]
    assert _rows(
        linked_database,
        "SELECT src, dst FROM core.link WHERE type = 'copy-piece' AND src = %s",
        (target,),
    ) == [{"src": target, "dst": 1101}]


def test_a_link_to_a_retired_piece_stays_in_source_while_its_handle_alias_survives(
    linked_database: str,
) -> None:
    with _connect(linked_database) as connection:
        connection.execute(
            "INSERT INTO links "
            "(link_id, src_ref_id, dst_ref_id, dst_chunk_id, relation, set_by) "
            "VALUES (1300, 1101, 1100, 211, 'copy-piece', 'fixture-author')"
        )
    _run(linked_database)
    assert (
        _rows(
            linked_database,
            "SELECT l.src, l.dst, r.version FROM core.link l "
            "JOIN core.record r ON r.id = l.dst "
            "WHERE l.type = 'copy-piece' AND l.dst = 200",
        )
        == []
    )
    assert _rows(
        linked_database, "SELECT reason FROM port.link_source WHERE old_id = 1300"
    ) == [{"reason": "retired"}]
    assert _rows(
        linked_database,
        "SELECT new_id, destination FROM port.piece WHERE old_id = 211",
    ) == [{"new_id": 200, "destination": "alias"}]
    assert not _rows(
        linked_database,
        "SELECT id FROM core.record WHERE id IN (211, 212) OR version",
    )


def test_a_link_to_a_job_is_omitted_and_counted_per_old_type(
    linked_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(linked_database)
    assert not _rows(
        linked_database, "SELECT id FROM core.link WHERE type = 'copy-job'"
    )
    assert "04 omitted links copy-job: 1" in capsys.readouterr().out


def test_a_link_to_a_skipped_design_piece_is_omitted_and_counted(
    linked_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(linked_database)
    assert not _rows(linked_database, "SELECT id FROM core.link WHERE dst = 914")
    assert "04 omitted links copy-piece: 1" in capsys.readouterr().out


def test_a_symmetric_link_stores_the_smaller_endpoint_first(
    linked_database: str,
) -> None:
    _run(linked_database)
    assert _rows(
        linked_database,
        "SELECT src, dst FROM core.link WHERE type = 'copy-symmetric'",
    ) == [{"src": 1100, "dst": 1105}]


def test_a_single_valued_link_keeps_the_old_destination_slot(
    linked_database: str,
) -> None:
    _run(linked_database)
    assert _rows(
        linked_database,
        "SELECT l.src, l.dst, t.single FROM core.link l "
        "JOIN core.link_type t ON t.slug = l.type WHERE l.type = 'copy-slot'",
    ) == [{"src": 1100, "dst": 1101, "single": True}]


def test_competing_single_valued_links_stop_and_roll_back_the_link_step(
    linked_database: str,
) -> None:
    with _connect(linked_database) as connection:
        connection.execute(
            "INSERT INTO links "
            "(link_id, src_ref_id, dst_ref_id, relation, set_by) "
            "VALUES (1300, 1105, 1100, 'copy-single', 'fixture-author')"
        )
    with pytest.raises(PortError, match="single"):
        _run(linked_database)
    assert not _rows(linked_database, "SELECT id FROM core.link")
    assert not _rows(linked_database, "SELECT step FROM port.step WHERE step = 4")


def test_a_cycle_in_an_acyclic_link_type_stops_the_copy(
    linked_database: str,
) -> None:
    with _connect(linked_database) as connection:
        connection.execute(
            "INSERT INTO links "
            "(link_id, src_ref_id, dst_ref_id, relation, set_by) VALUES "
            "(1300, 1100, 1101, 'copy-cycle', 'fixture-author'), "
            "(1301, 1101, 1105, 'copy-cycle', 'fixture-author'), "
            "(1302, 1105, 1100, 'copy-cycle', 'fixture-author')"
        )
    with pytest.raises(PortError, match="cycle"):
        _run(linked_database)
    assert not _rows(linked_database, "SELECT id FROM core.link")


@pytest.mark.parametrize(
    "piece_kind, copied_type",
    [("paragraph", "paragraph"), ("table", "table"), ("figure", "figure_piece")],
)
def test_a_piece_meets_a_link_endpoint_limit_through_its_root(
    old_database: str, piece_kind: str, copied_type: str
) -> None:
    with _connect(old_database) as connection, connection.transaction():
        connection.execute(
            "INSERT INTO relations(slug, domain_kinds, range_kinds) "
            "VALUES ('copy-limited', ARRAY['paper'], ARRAY['finding'])"
        )
        connection.execute(
            "INSERT INTO chunks(chunk_id, ref_id, ord, chunk_kind, text) "
            "VALUES (1300, 1100, 10, %s, 'Paper evidence')",
            (piece_kind,),
        )
        connection.execute(
            "INSERT INTO links(link_id, src_ref_id, src_chunk_id, dst_ref_id, relation, set_by) "
            "VALUES (1300, 1100, 1300, 1107, 'copy-limited', 'fixture-author')"
        )
    _run(old_database)
    # Inspect the copy directly: older dispatch releases reject piece ends.
    assert _rows(
        old_database,
        "SELECT l.src, l.dst, s.type, s.root FROM core.link l "
        "JOIN core.record s ON s.id = l.src WHERE l.type = 'copy-limited'",
    ) == [{"src": 1300, "dst": 1107, "type": copied_type, "root": 1100}]


def test_a_piece_with_a_disallowed_root_fails_the_endpoint_types_check(
    old_database: str,
) -> None:
    with _connect(old_database) as connection, connection.transaction():
        connection.execute(
            "INSERT INTO relations(slug, domain_kinds, range_kinds) "
            "VALUES ('copy-limited', ARRAY['paper'], ARRAY['finding'])"
        )
        connection.execute(
            "INSERT INTO links(link_id, src_ref_id, src_chunk_id, dst_ref_id, relation, set_by) "
            "VALUES (1300, 1105, 208, 1107, 'copy-limited', 'fixture-author')"
        )
    with pytest.raises(PortError, match="endpoint_types"):
        _run(old_database)
    assert not _rows(old_database, "SELECT id FROM core.link")
    assert not _rows(old_database, "SELECT step FROM port.step WHERE step = 4")


def test_an_endpoint_type_the_core_writer_would_refuse_stops_the_copy(
    linked_database: str,
) -> None:
    with _connect(linked_database) as connection:
        connection.execute(
            "UPDATE relations SET domain_kinds = ARRAY['paper'] "
            "WHERE slug = 'copy-piece'"
        )
    with pytest.raises(PortError, match="types"):
        _run(linked_database)


def test_seeded_taxon_links_and_each_distinct_copied_edge_are_counted(
    linked_database: str,
) -> None:
    assert _rows(linked_database, "SELECT count(*) AS n FROM links") == [{"n": 146}]
    _run(linked_database)
    assert _rows(linked_database, "SELECT count(*) AS n FROM core.link") == [{"n": 143}]


def test_a_todo_parent_does_not_create_an_extra_link(linked_database: str) -> None:
    _run(linked_database)
    assert _rows(linked_database, "SELECT parent FROM core.record WHERE id = 1103") == [
        {"parent": 1102}
    ]
    assert not _rows(
        linked_database, "SELECT id FROM core.link WHERE src = 1103 AND dst = 1102"
    )


def test_every_link_check_returns_no_rows_after_the_link_step(
    linked_database: str,
) -> None:
    runner = Runner()
    for number in range(1, 5):
        runner.run(linked_database, step=number)
    for name, query in runner.steps[3].checks:
        assert _rows(linked_database, query) == [], name


def test_copying_links_leaves_all_old_tables_unchanged(linked_database: str) -> None:
    before = _snapshot(linked_database)
    _run(linked_database)
    assert _snapshot(linked_database) == before


def test_copying_links_twice_does_nothing_the_second_time(
    linked_database: str,
) -> None:
    _run(linked_database)
    before = _snapshot(linked_database, ("public", "core", "port"))
    assert Runner().run(linked_database) == []
    assert _snapshot(linked_database, ("public", "core", "port")) == before
