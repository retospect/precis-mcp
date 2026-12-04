"""gr825823: the retired-handle sweep's prescribed verification step is reliable.

A memory-retirement todo (gr770641) prescribes re-running
``search(kind='memory', q=<retired handle>, mode='lexical')`` and paging
through the results to confirm a reference rewrite caught every mention
before the todo closes. This pins that contract against the store: a
retired handle mentioned in live memory bodies, hooks or titles is found
by every exact mode, and paging the ranked result returns exactly the set
the retirement pass itself found — so the prescribed replay can be trusted
to confirm a retired-handle sweep complete.
"""

from __future__ import annotations

import pytest

from precis.dispatch import Hub
from precis.embedder import MockEmbedder
from precis.handlers.memory import MemoryHandler
from precis.mcpd.verbcall import render_verb
from precis.store import Store
from precis.workers.memory_retirement import run_memory_retirement_pass
from tests.conftest import id_of

pytestmark = pytest.mark.db


def _handler(store: Store) -> MemoryHandler:
    return MemoryHandler(hub=Hub(store=store))


def test_retired_handle_mentions_found_in_every_mode(store: Store) -> None:
    """The gripe's shape (gr825823): a retired handle's bracketed mention in
    live memory prose must be a lexical/verbatim/literal hit."""
    memory = _handler(store)
    retiring = id_of(memory.put(text="the node that got retired").body)
    store.retire_ref(retiring)
    handle = f"me{retiring}"

    in_body = id_of(memory.put(text=f"superseded by [{handle}] in the sweep").body)
    in_hook = id_of(memory.put(text="plain body", meta={"hook": f"see {handle}"}).body)
    in_title = id_of(memory.put(text="plain body", title=f"the [{handle}] ruling").body)
    expected = {in_body, in_hook, in_title}

    for mode in ("lexical", "verbatim", "literal"):
        stream = {h.ref_id for h in memory.search_hits(q=handle, mode=mode)}
        assert expected <= stream, f"mode={mode} missed: {expected - stream}"
        rendered = memory.search(q=handle, mode=mode, page_size=25)
        assert set(rendered.result_ids or ()) == expected


@pytest.mark.parametrize("status", ["absorbed", "archived", "retired"])
def test_handle_query_finds_mentions_in_out_of_force_rulings(
    store: Store, status: str
) -> None:
    """gr826652: the sweep's prescribed replay is ``q=<retired handle>`` on
    the default view — a handle is an address lookup, not recall, so a
    ruling node that is no longer in force but still cites the handle is
    a hit. Without it the replay misses exactly the mentions the pass
    itself scans (``scan_mentions`` reads raw ``memory_body`` chunks and
    counts hidden rulings), so the todo's find-every-mention step could
    never confirm the rewrite."""
    memory = _handler(store)
    retiring = id_of(memory.put(text="the node that got retired").body)
    store.retire_ref(retiring)
    handle = f"me{retiring}"
    hidden = id_of(
        memory.put(
            text=f"Prior evidence: [{handle}].",
            tags=["ruling"],
            meta={"status": status},
        ).body
    )
    for mode in ("lexical", "verbatim", "literal", "hybrid"):
        rendered = memory.search(q=handle, mode=mode)
        assert hidden in (rendered.result_ids or ()), mode
        indexed = memory.search(q=handle, mode=mode, view="index")
        assert hidden in (indexed.result_ids or ()), mode


def test_non_handle_query_still_hides_out_of_force_rulings(store: Store) -> None:
    """The hide still holds for ordinary recall: a free-text ``q`` that
    matches an out-of-force ruling's body keeps it out of the default
    view — only the address-lookup shape exempts it."""
    memory = _handler(store)
    hidden = id_of(
        memory.put(
            text="the shadedqueue feeds every retry",
            tags=["ruling"],
            meta={"status": "absorbed"},
        ).body
    )
    live = id_of(memory.put(text="the shadedqueue feeds every retry").body)
    for mode in ("lexical", "verbatim"):
        rendered = memory.search(q="shadedqueue", mode=mode)
        assert live in (rendered.result_ids or ()), mode
        assert hidden not in (rendered.result_ids or ()), mode


@pytest.mark.parametrize("view", [None, "index"])
def test_handle_query_excludes_out_of_force_rulings_from_vector_leg(
    store: Store, view: str | None
) -> None:
    embedder = MockEmbedder(dim=store.embedding_dim())
    memory = MemoryHandler(hub=Hub(store=store, embedder=embedder))
    retiring = id_of(memory.put(text="the node that got retired").body)
    store.retire_ref(retiring)
    handle = f"me{retiring}"
    vector = embedder.embed_one(handle)

    def seed(text: str, status: str | None = None) -> int:
        ref_id = id_of(
            memory.put(
                text=text,
                tags=["ruling"] if status else None,
                meta={"status": status} if status else None,
            ).body
        )
        (body,) = store.chunks.list_chunks_for_ref(ref_id)
        store.chunks.update_chunk_embedding(body.id, vector)
        return ref_id

    mention = seed(f"Prior evidence: [{handle}].", "absorbed")
    hidden = {
        seed(f"Previous evidence for {status} policy.", status)
        for status in ("absorbed", "archived", "retired")
    }
    live = seed("Current evidence for active policy.")

    assert set(
        memory.search(q=handle, mode="semantic", view=view).result_ids or ()
    ) == {live}
    for mode in (None, "hybrid"):
        hits = set(memory.search(q=handle, mode=mode, view=view).result_ids or ())
        assert hits == {mention, live}
        assert hits.isdisjoint(hidden)
    excluded = memory.search(
        q=handle, mode="hybrid", view=view, exclude_ref_ids=[mention]
    )
    assert set(excluded.result_ids or ()) == {live}


def test_sweep_replay_pages_to_the_pass_set(store: Store) -> None:
    """End-to-end: the retirement pass's own mention scan and the todo's
    prescribed search replay must agree, page by page (a >page_size mention
    set proves paging is part of the contract)."""
    memory = _handler(store)
    old = store.insert_ref(kind="memory", slug=None, title="the retired node")
    handle = f"me{old.id}"
    mentioned = [
        id_of(memory.put(text=f"memory {i} supersedes [{handle}] in prose").body)
        for i in range(12)
    ]
    mentioned.append(
        id_of(
            memory.put(
                text=f"a speculative reference to [{handle}]",
                tags=["DREAM:speculative"],
            ).body
        )
    )
    store.retire_ref(old.id)

    assert run_memory_retirement_pass(store, limit=32).extra["todos_filed"] == 1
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
    pass_set = {
        int(line.removeprefix("- me"))
        for line in text.splitlines()
        if line.startswith("- me")
    }
    assert pass_set == set(mentioned)

    replay = meta["search"]
    assert replay == {
        "kind": "memory",
        "q": handle,
        "mode": "lexical",
        "args": {"include_speculative": True},
    }
    assert (
        f"`{render_verb('search', 'memory', q=handle, mode='lexical', include_speculative=True)}"
        "`"
    ) in text
    page_size = 10
    seen: set[int] = set()
    page = 1
    while True:
        resp = memory.search(
            q=replay["q"],
            mode=replay["mode"],
            page_size=page_size,
            page=page,
            **replay["args"],
        )
        ids = set(resp.result_ids or ())
        if not ids:
            break
        assert not ids & seen, f"page {page} repeated {ids & seen}"
        seen |= ids
        if len(ids) < page_size:
            break
        page += 1
    assert seen == pass_set
