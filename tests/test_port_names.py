"""Names remain resolvable without silently choosing a colliding record."""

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
def named_database(old_database: str) -> str:
    with _connect(old_database) as connection, connection.transaction():
        connection.execute(
            "UPDATE refs SET handle = 'copy-paper', code = 'copy-code' "
            "WHERE ref_id = 1100"
        )
        connection.execute(
            "UPDATE refs SET handle = 'copy-job-name' WHERE ref_id = 900"
        )
        connection.execute(
            "UPDATE chunks SET handle = 'copy-piece' WHERE chunk_id = 1100"
        )
        connection.execute(
            "UPDATE chunks SET handle = 'copy-folded' WHERE chunk_id = 202"
        )
        connection.execute(
            "UPDATE chunks SET handle = 'copy-skipped' WHERE chunk_id = 914"
        )
        connection.execute(
            "INSERT INTO ref_identifiers (id_kind, id_value, ref_id, source) VALUES "
            "('doi', '10.1234/copy', 1100, 'fixture-author'), "
            "('copy-id', 'unheld-job', 900, 'fixture-author')"
        )
        connection.execute(
            "INSERT INTO identifier_schemes (scheme) VALUES ('copy-alias')"
        )
        connection.execute(
            "INSERT INTO ref_aliases (scheme, value, ref_id) "
            "VALUES ('copy-alias', 'paper-name', 1100)"
        )
    return old_database


def test_an_identifier_keeps_its_scheme_and_resolves_to_its_record(
    named_database: str,
) -> None:
    _run(named_database)
    assert _rows(
        named_database,
        "SELECT record FROM core.alias WHERE scheme = 'doi' AND value = '10.1234/copy'",
    ) == [{"record": 1100}]


def test_a_registered_alias_keeps_its_scheme_and_resolves_to_its_record(
    named_database: str,
) -> None:
    _run(named_database)
    assert _rows(
        named_database,
        "SELECT record FROM core.alias "
        "WHERE scheme = 'copy-alias' AND value = 'paper-name'",
    ) == [{"record": 1100}]


def test_a_thing_handle_resolves_in_the_handle_scheme(named_database: str) -> None:
    _run(named_database)
    assert _rows(
        named_database,
        "SELECT record FROM core.alias WHERE scheme = 'handle' AND value = 'copy-paper'",
    ) == [{"record": 1100}]


def test_a_thing_code_resolves_in_the_code_scheme(named_database: str) -> None:
    _run(named_database)
    assert _rows(
        named_database,
        "SELECT record FROM core.alias WHERE scheme = 'code' AND value = 'copy-code'",
    ) == [{"record": 1100}]


def test_a_piece_handle_resolves_through_the_collision_map(
    named_database: str,
) -> None:
    _run(named_database)
    target = _rows(named_database, "SELECT new_id FROM port.piece WHERE old_id = 1100")[
        0
    ]["new_id"]
    assert target != 1100
    assert _rows(
        named_database,
        "SELECT record FROM core.alias WHERE scheme = 'handle' AND value = 'copy-piece'",
    ) == [{"record": target}]


def test_a_folded_body_handle_resolves_to_the_owning_thing(
    named_database: str,
) -> None:
    _run(named_database)
    assert _rows(
        named_database,
        "SELECT record FROM core.alias WHERE scheme = 'handle' AND value = 'copy-folded'",
    ) == [{"record": 1101}]


def test_every_piece_keeps_its_old_pc_name_even_without_a_stored_handle(
    named_database: str,
) -> None:
    _run(named_database)
    assert _rows(
        named_database,
        "SELECT record FROM core.alias WHERE scheme = 'handle' AND value = 'pc200'",
    ) == [{"record": 200}]
    assert _rows(
        named_database,
        "SELECT record FROM core.alias WHERE scheme = 'handle' AND value = 'pc1100'",
    ) == _rows(
        named_database,
        "SELECT new_id AS record FROM port.piece WHERE old_id = 1100",
    )


def test_a_superseded_piece_name_resolves_to_its_terminal_successor(
    named_database: str,
) -> None:
    _run(named_database)
    assert _rows(
        named_database,
        "SELECT record FROM core.alias WHERE scheme = 'handle' AND value = 'pc211'",
    ) == [{"record": 200}]
    assert _rows(
        named_database,
        "SELECT new_id, destination FROM port.piece WHERE old_id = 211",
    ) == [{"new_id": 200, "destination": "alias"}]
    assert not _rows(
        named_database,
        "SELECT id FROM core.record WHERE id IN (211, 212) OR version",
    )


def test_an_owner_specific_piece_name_is_retained_alongside_its_pc_name(
    named_database: str,
) -> None:
    _run(named_database)
    assert _rows(
        named_database,
        "SELECT value, record FROM core.alias WHERE scheme = 'handle' "
        "AND value IN ('dc208', 'pc208') ORDER BY value",
    ) == [{"value": "dc208", "record": 208}, {"value": "pc208", "record": 208}]


def test_a_cad_chunk_does_not_take_a_module_owned_node_address(
    named_database: str,
) -> None:
    _run(named_database)
    assert not _rows(
        named_database,
        "SELECT record FROM core.alias WHERE scheme = 'handle' AND value = 'ca917'",
    )
    assert _rows(
        named_database,
        "SELECT record FROM core.alias WHERE scheme = 'handle' AND value = 'pc917'",
    ) == [{"record": 917}]


def test_equal_names_of_the_same_record_are_deduplicated(named_database: str) -> None:
    with _connect(named_database) as connection:
        connection.execute(
            "INSERT INTO ref_identifiers (id_kind, id_value, ref_id) "
            "VALUES ('handle', 'copy-paper', 1100)"
        )
    _run(named_database)
    assert _rows(
        named_database,
        "SELECT record FROM core.alias WHERE scheme = 'handle' AND value = 'copy-paper'",
    ) == [{"record": 1100}]


def test_colliding_names_list_the_competing_records_and_stop_the_name_step(
    named_database: str,
) -> None:
    with _connect(named_database) as connection:
        connection.execute(
            "INSERT INTO ref_identifiers (id_kind, id_value, ref_id) "
            "VALUES ('handle', 'copy-paper', 1101)"
        )
    with pytest.raises(PortError, match="collisions") as refused:
        _run(named_database)
    assert all(value in str(refused.value) for value in ("copy-paper", "1100", "1101"))
    # The modules name their own tags before the copy starts; the name step
    # itself must have left nothing.
    assert not _rows(
        named_database, "SELECT scheme FROM core.alias WHERE scheme <> 'tag'"
    )
    assert not _rows(named_database, "SELECT step FROM port.step WHERE step = 5")


def test_names_of_jobs_and_skipped_pieces_are_omitted_and_counted(
    named_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(named_database)
    assert not _rows(
        named_database,
        "SELECT value FROM core.alias WHERE value IN "
        "('copy-job-name', 'copy-skipped', 'unheld-job', 'pc901', 'pc914')",
    )
    output = capsys.readouterr().out
    assert "05 omitted names handle:" in output
    assert "05 omitted names copy-id: 1" in output


def test_every_name_check_returns_no_rows_after_the_name_step(
    named_database: str,
) -> None:
    runner = Runner()
    for number in range(1, 6):
        runner.run(named_database, step=number)
    for name, query in runner.steps[4].checks:
        assert _rows(named_database, query) == [], name


def test_copying_names_leaves_all_old_tables_unchanged(named_database: str) -> None:
    before = _snapshot(named_database)
    _run(named_database)
    assert _snapshot(named_database) == before


def test_copying_names_twice_does_nothing_the_second_time(
    named_database: str,
) -> None:
    _run(named_database)
    before = _snapshot(named_database, ("public", "core", "port"))
    assert Runner().run(named_database) == []
    assert _snapshot(named_database, ("public", "core", "port")) == before


def test_a_retired_handle_resolves_on_the_live_successor_without_moving_other_rows(
    named_database: str,
) -> None:
    with _connect(named_database) as connection, connection.transaction():
        connection.execute(
            "UPDATE refs SET handle = 'retired-name', code = 'retired-code', "
            'meta = \'{"superseded_by":"me1101"}\' WHERE ref_id = 1106'
        )
        connection.execute(
            "INSERT INTO ref_identifiers(id_kind,id_value,ref_id) VALUES ('cut-id','retired-id',1106)"
        )
        connection.execute("INSERT INTO relations(slug) VALUES ('retired-edge')")
        connection.execute(
            "INSERT INTO links(src_ref_id,dst_ref_id,relation,set_by) VALUES (1100,1106,'retired-edge','fixture-author')"
        )
        connection.execute(
            "INSERT INTO tags(tag_id,namespace,value) VALUES (1500,'OPEN','retired:only')"
        )
        connection.execute(
            "INSERT INTO ref_tags(ref_id,tag_id,set_by) VALUES (1106,1500,'fixture-author')"
        )
    _run(named_database)
    assert _rows(
        named_database,
        "SELECT value,record FROM core.alias WHERE scheme = 'handle' AND value IN ('retired-name','me1106') ORDER BY value",
    ) == [
        {"value": "me1106", "record": 1101},
        {"value": "retired-name", "record": 1101},
    ]
    assert not _rows(
        named_database,
        "SELECT value FROM core.alias WHERE value IN ('retired-code','retired-id','retired:only')",
    )
    assert not _rows(
        named_database, "SELECT id FROM core.link WHERE type = 'retired-edge'"
    )
    assert _rows(
        named_database,
        "SELECT reason FROM port.link_source WHERE old_type = 'retired-edge'",
    ) == [{"reason": "retired"}]
    assert _rows(
        named_database,
        "SELECT reason FROM port.tagging_source WHERE source = 'thing' AND old_id = 1106",
    ) == [{"reason": "retired"}]


@pytest.mark.parametrize("successor", [None, "me4999", "me1106", "jo900"])
def test_a_retired_thing_without_a_copied_live_end_keeps_no_handle(
    named_database: str,
    successor: str | None,
) -> None:
    from psycopg.types.json import Jsonb

    with _connect(named_database) as connection:
        connection.execute(
            "UPDATE refs SET handle = 'retired-name', meta = %s WHERE ref_id = 1106",
            (Jsonb({"superseded_by": successor}),),
        )
    _run(named_database)
    assert not _rows(
        named_database,
        "SELECT record FROM core.alias WHERE scheme = 'handle' AND value IN ('retired-name','me1106')",
    )
