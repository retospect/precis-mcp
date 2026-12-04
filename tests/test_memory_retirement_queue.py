"""Retirement queues a replayable memory rewrite, including prior tombstones."""

from __future__ import annotations

import pytest

from precis.mcpd.verbcall import render_verb
from precis.store import ChunkInsert, Store, Tag
from precis.workers.memory_retirement import run_memory_retirement_pass

pytestmark = pytest.mark.db


def _memory(store: Store, text: str, *, hook: str = "") -> int:
    ref = store.insert_ref(
        kind="memory", slug=None, title="Memory", meta={"hook": hook}
    )
    store.chunks.insert_chunks(
        ref.id, [ChunkInsert(ord=0, text=text, meta={"chunk_kind": "memory_body"})]
    )
    return ref.id


def test_retirement_files_one_replayable_todo_for_all_matches(store: Store) -> None:
    old = store.insert_ref(kind="job", slug=None, title="Obsolete job")
    handle = f"jo{old.id}"
    successors = [
        store.insert_ref(kind="memory", slug=None, title=f"Successor {i}")
        for i in range(2)
    ]
    first = _memory(store, f"See [{handle}] for the background.")
    second = _memory(store, "Body", hook=f"See {handle}")
    prefix_only = _memory(store, f"See {handle}0")
    private = _memory(store, f"See {handle}")
    store.add_tag(private, Tag.open("user_secret:alice"), set_by="system")
    with store.tx() as conn:
        for successor in successors:
            store.add_link(
                src_ref_id=successor.id,
                dst_ref_id=old.id,
                relation="supersedes",
                set_by="agent",
                conn=conn,
            )
        store.append_event(
            old.id,
            source="agent",
            event="deleted",
            payload={"reason": "Split by topic"},
            conn=conn,
        )
        conn.execute("UPDATE refs SET retired_at = now() WHERE ref_id = %s", (old.id,))
        assert not conn.execute(
            "SELECT ref_id FROM refs WHERE meta->>'retired_handle' = %s", (handle,)
        ).fetchall()

    assert run_memory_retirement_pass(store, limit=32).extra["todos_filed"] == 1
    assert run_memory_retirement_pass(store, limit=32).extra["todos_filed"] == 0
    with store.tx() as conn:
        (row,) = conn.execute(
            """
            SELECT r.meta, c.text FROM refs r JOIN chunks c USING (ref_id)
            WHERE r.kind = 'todo' AND r.meta->>'retired_handle' = %s
              AND c.chunk_kind = 'todo_body'
            """,
            (handle,),
        ).fetchall()
    meta, text = row
    assert meta["search"] == {
        "kind": "memory",
        "q": handle,
        "mode": "lexical",
        "args": {"include_speculative": True},
    }
    assert (
        f"`{render_verb('search', 'memory', q=handle, mode='lexical', include_speculative=True)}"
        "`"
    ) in text
    assert meta["retirement_reason"] == "Split by topic"
    assert set(meta["successors"]) == {f"me{ref.id}" for ref in successors}
    assert {line for line in text.splitlines() if line.startswith("- ")} == {
        f"- me{first}",
        f"- me{second}",
    }
    assert f"- me{prefix_only}" not in text.splitlines()
    assert f"- me{private}" not in text.splitlines()


def test_first_pass_seeds_earlier_retirements_and_drops_restored_refs(
    store: Store,
) -> None:
    earlier = store.insert_ref(kind="todo", slug=None, title="Earlier")
    restored = store.insert_ref(kind="todo", slug=None, title="Restored")
    _memory(store, f"Details on td{earlier.id} and td{restored.id}.")
    store.retire_ref(earlier.id)
    store.retire_ref(restored.id)
    store.restore_ref(restored.id)
    with store.tx() as conn:
        # Model a tombstone created before the queue trigger existed.
        conn.execute(
            "DELETE FROM memory_retirement_queue WHERE ref_id = %s", (earlier.id,)
        )
    assert run_memory_retirement_pass(store, limit=32).extra["todos_filed"] == 1
    with store.tx() as conn:
        assert conn.execute(
            "SELECT meta->>'retired_handle' FROM refs "
            "WHERE meta->>'retired_handle' = ANY(%s)",
            ([f"td{earlier.id}", f"td{restored.id}"],),
        ).fetchall() == [(f"td{earlier.id}",)]
