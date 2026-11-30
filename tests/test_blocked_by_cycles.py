"""Dependency cycles are refused at the links table, including raw writes."""

import pytest
from psycopg.errors import CheckViolation, LockNotAvailable

from precis.errors import BadInput
from precis.store import Store
from tests._refs import insert_gripe


def test_cross_kind_cycle_names_path_and_leaves_existing_links(store: Store) -> None:
    a = store.insert_ref(kind="todo", slug=None, title="Wait for B")
    b = insert_gripe(store, "Wait for C")
    c = store.insert_ref(kind="todo", slug=None, title="Wait for A")
    store.add_link(src_ref_id=a.id, dst_ref_id=b.id, relation="blocked-by")
    store.add_link(src_ref_id=c.id, dst_ref_id=b.id, relation="blocks")

    with store.pool.connection() as conn:
        with pytest.raises(
            BadInput, match=rf"td{c.id} -> td{a.id} -> gr{b.id} -> td{c.id}"
        ):
            store.add_link(
                src_ref_id=c.id, dst_ref_id=a.id, relation="blocked-by", conn=conn
            )
        with pytest.raises(BadInput, match=rf"td{a.id} -> td{a.id}"):
            store.add_link(
                src_ref_id=a.id, dst_ref_id=a.id, relation="blocked-by", conn=conn
            )
        # A caller-managed transaction can continue after the refusal.
        assert conn.execute(
            "SELECT count(*) FROM links WHERE src_ref_id = ANY(%s)",
            ([a.id, b.id, c.id],),
        ).fetchone() == (2,)


def test_raw_dependency_insert_and_repoint_are_guarded(store: Store) -> None:
    a, b, c = [
        store.insert_ref(kind="todo", slug=None, title=title).id
        for title in ("First task", "Second task", "Third task")
    ]
    store.add_link(src_ref_id=a, dst_ref_id=b, relation="blocked-by")
    edge = store.add_link(src_ref_id=b, dst_ref_id=c, relation="blocked-by")
    with store.pool.connection() as conn:
        with (
            pytest.raises(CheckViolation, match="blocked-by cycle"),
            conn.transaction(),
        ):
            conn.execute(
                "INSERT INTO links (src_ref_id, dst_ref_id, relation, set_by) "
                "VALUES (%s, %s, 'blocks', 'agent')",
                (a, c),
            )
        with (
            pytest.raises(CheckViolation, match="blocked-by cycle"),
            conn.transaction(),
        ):
            conn.execute(
                "UPDATE links SET dst_ref_id = %s WHERE link_id = %s", (a, edge.id)
            )


def test_concurrent_dependency_writers_take_the_same_lock(store: Store) -> None:
    a = store.insert_ref(kind="todo", slug=None, title="First concurrent task").id
    b = store.insert_ref(kind="todo", slug=None, title="Second concurrent task").id
    insert = (
        "INSERT INTO links (src_ref_id, dst_ref_id, relation, set_by) "
        "VALUES (%s, %s, 'blocked-by', 'agent')"
    )
    with store.pool.connection() as first, store.pool.connection() as second:
        first.execute(insert, (a, b))
        with pytest.raises(LockNotAvailable), second.transaction():
            second.execute("SET LOCAL lock_timeout = '100ms'")
            second.execute(insert, (b, a))
        first.commit()
        with (
            pytest.raises(CheckViolation, match="blocked-by cycle"),
            second.transaction(),
        ):
            second.execute(insert, (b, a))
