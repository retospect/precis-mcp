"""Pure-rewrite unit tests for ``precis migrate-refs``.

The DB-bound scan/apply is exercised by the handler/draft suites; here we
pin the span-dispatch grammar with injected resolvers (no DB), since the
rewrite core is the risky part of the migration.
"""

from __future__ import annotations

import pytest

from precis.cli import migrate_refs
from precis.utils import handle_registry, mentions
from tests.conftest import id_of


def _record(kind, ident):
    """Resolve a small fixed universe; unknown idents stay legacy."""
    table = {"6184": "me6184", "kong24": "fi42", "7": "td7"}
    return table.get(ident)


def _chunk(base58):
    return {"abc123": "dc41"}.get(base58)


def _rw(text):
    return migrate_refs.rewrite(text, resolve_record=_record, resolve_chunk=_chunk)


def test_bare_kind_ref_becomes_handle() -> None:
    out, ch, _ = _rw("as shown in memory:6184, the effect holds")
    assert out == "as shown in [me6184], the effect holds"
    assert ch == [("memory:6184", "[me6184]")]


def test_authoring_link_collapses_to_handle() -> None:
    out, _, _ = _rw("provenance [[memory:6184]] here")
    assert out == "provenance [me6184] here"


def test_display_link_target_rewrites_text_preserved() -> None:
    out, _, _ = _rw("see [the note](memory:6184) now")
    assert out == "see [the note](me6184) now"


def test_pilcrow_bare_bracket_becomes_dc() -> None:
    out, _, _ = _rw("compare [¶abc123] above")
    assert out == "compare [dc41] above"


def test_pilcrow_display_link_becomes_dc() -> None:
    out, _, _ = _rw("compare [the intro](¶abc123)")
    assert out == "compare [the intro](dc41)"


def test_paper_mention_left_as_citation() -> None:
    out, ch, unres = _rw("per paper:kong24 and paper:smith2024~3")
    assert out == "per paper:kong24 and paper:smith2024~3"
    assert ch == [] and unres == []


def test_section_citation_left_untouched() -> None:
    out, ch, unres = _rw("as in [§kong24~3] and [§smith2024]")
    assert out == "as in [§kong24~3] and [§smith2024]"
    assert ch == [] and unres == []


def test_unresolvable_mention_stays_legacy() -> None:
    # ``time:30`` over-fires the kind:ref regex but isn't an allowlist
    # kind; ``memory:9999`` is an allowlist kind that doesn't resolve —
    # reported unresolved, left in place.
    out, ch, unres = _rw("at time:30 see memory:9999")
    assert out == "at time:30 see memory:9999"
    assert ch == [] and unres == ["memory:9999"]


def test_already_migrated_handle_is_idempotent() -> None:
    out, ch, unres = _rw("see [me6184] and [dc41]")
    assert out == "see [me6184] and [dc41]"
    assert ch == [] and unres == []


def test_url_display_link_untouched() -> None:
    out, _, _ = _rw("[DDG](https://duckduckgo.com)")
    assert out == "[DDG](https://duckduckgo.com)"


def test_chunk_addressed_mention_left_alone() -> None:
    # a ~chunk suffix has no bare-handle form, so it stays legacy.
    out, ch, _ = _rw("see memory:6184~2 there")
    assert out == "see memory:6184~2 there"
    assert ch == []


def test_dangling_pilcrow_stays_legacy() -> None:
    out, ch, unres = _rw("compare [¶missing]")
    assert out == "compare [¶missing]"
    assert ch == [] and unres == ["[¶missing]"]


def test_kind_resolves_to_actual_kind() -> None:
    # written ``memory:kong24`` but the row is really a finding → fi42.
    out, _, _ = _rw("see memory:kong24 here")
    assert out == "see [fi42] here"


def test_mixed_forms_in_one_body() -> None:
    out, ch, _ = _rw(
        "see memory:6184, [[todo:7]], [¶abc123], paper:kong24 and [§kong24~1]"
    )
    assert out == "see [me6184], [td7], [dc41], paper:kong24 and [§kong24~1]"
    assert len(ch) == 3


# ── DB-backed scan + apply (real Postgres via the hub fixture) ────────


def _memory_body_text(store, ref_id: int) -> str:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT text FROM chunks WHERE ref_id = %s AND chunk_kind = 'memory_body'",
            (ref_id,),
        ).fetchone()
    return row[0] if row else ""


def test_scan_and_apply_memory(hub) -> None:
    from precis.handlers.memory import MemoryHandler

    store = hub.store
    handler = MemoryHandler(hub=hub)
    target = store.insert_ref(kind="memory", slug=None, title="cited note").id
    me = handle_registry.format_handle("memory", target)
    # A memory's body lives in a memory_body chunk (migration 0050), so mint it
    # through the handler — a bare insert_ref would leave no body to scan.
    body = id_of(handler.put(text=f"as shown in memory:{target}, it holds").body)

    found = migrate_refs._scan_memories(store)
    plan = {c.ident: c.new for c in found}
    assert plan[body] == f"as shown in [{me}], it holds"

    for c in found:
        handler.edit(id=c.ident, mode="replace", text=c.new)

    # The rewrite lands in the body chunk (the prose), not refs.title.
    assert _memory_body_text(store, body) == f"as shown in [{me}], it holds"
    # the auto-mention link to the target survives the rewrite
    links = {
        link.dst_ref_id
        for link in store.links_for(body, direction="out", relation="related-to")
    }
    assert target in links
    # idempotent: a second scan finds nothing
    assert all(c.ident != body for c in migrate_refs._scan_memories(store))


def test_scan_and_apply_draft(hub) -> None:
    from precis.handlers.draft import DraftHandler

    store = hub.store
    draft = DraftHandler(hub=hub)
    target = store.insert_ref(kind="memory", slug=None, title="cited note").id
    me = handle_registry.format_handle("memory", target)
    proj = store.insert_ref(kind="todo", slug=None, title="Proj").id
    draft.put(id="nt", title="T", project=proj)
    ref = store.get_ref(kind="draft", id="nt")
    title = store.drafts.reading_order(ref.id)[0]
    # New chunks mint no base-58 handle — forge the stored anchor a
    # pre-retirement row carries.
    title_h = "t1tAb58"
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE chunks SET handle = %s WHERE chunk_id = %s",
            (title_h, title.chunk_id),
        )
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"see memory:{target} and [¶{title_h}]",
        at={"after": f"¶{title_h}"},
    )

    found = migrate_refs._scan_drafts(store)
    para = store.drafts.reading_order(ref.id)[1]
    dc_title = handle_registry.format_handle(
        "draft", _chunk_id(store, title_h), chunk=True
    )
    plan = {c.ident: c.new for c in found}
    assert plan[para.dc] == f"see [{me}] and [{dc_title}]"

    for c in found:
        store.drafts.edit_text(c.ident, c.new, source={"tool": "migrate-refs"})

    reread = store.drafts.reading_order(ref.id)[1]
    assert reread.text == f"see [{me}] and [{dc_title}]"


def _chunk_id(store, base58):
    with store.pool.connection() as conn:
        return int(
            conn.execute(
                "SELECT chunk_id FROM chunks WHERE handle = %s", (base58,)
            ).fetchone()[0]
        )


def _draft_chunk(hub, name: str, text: str = "x"):
    from precis.handlers.draft import DraftHandler

    store = hub.store
    proj = store.insert_ref(kind="todo", slug=None, title="Proj").id
    DraftHandler(hub=hub).put(id=name, title="T", project=proj)
    ref = store.get_ref(kind="draft", id=name)
    return store, store.drafts.reading_order(ref.id)[0]


def _set_handle(store, chunk_id: int, handle: str) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE chunks SET handle = %s WHERE chunk_id = %s", (handle, chunk_id)
        )


def test_resolver_legacy_handle_shadowing_missing_decimal_target(hub) -> None:
    """``Dc<n>`` parses as the decimal grammar but names no live chunk ``n``;
    the kept ``chunks.handle`` fallback must still convert it."""
    store, title = _draft_chunk(hub, "shadow")
    missing = title.chunk_id + 900000
    legacy = f"Dc{missing}"
    _set_handle(store, title.chunk_id, legacy)
    _, resolve_chunk = migrate_refs._make_resolvers(store)
    assert resolve_chunk(legacy) == f"dc{title.chunk_id}"


def test_resolver_live_decimal_handle_is_kept(hub) -> None:
    store, title = _draft_chunk(hub, "livedc")
    resolve_record, resolve_chunk = migrate_refs._make_resolvers(store)
    assert resolve_chunk(f"dc{title.chunk_id}") == f"dc{title.chunk_id}"
    rewritten, _, misses = migrate_refs.rewrite(
        f"see [¶Dc000{title.chunk_id}]",
        resolve_record=resolve_record,
        resolve_chunk=resolve_chunk,
    )
    assert not misses
    assert rewritten == f"see [dc{title.chunk_id}]"
    assert mentions.BARE_BRACKET_REF_PATTERN.search(rewritten)


def test_resolver_skips_retired_chunk_anchor(hub) -> None:
    store, title = _draft_chunk(hub, "retd")
    _set_handle(store, title.chunk_id, "t1Retired")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE chunks SET retired_at = now() WHERE chunk_id = %s",
            (title.chunk_id,),
        )
    _, resolve_chunk = migrate_refs._make_resolvers(store)
    assert resolve_chunk("t1Retired") is None


def test_batch_limit_only_counts_rewrites(capsys: pytest.CaptureFixture[str]) -> None:
    unresolved = migrate_refs.Change("dc1", "old", "old", [], ["[¶missing]"])
    first = migrate_refs.Change("dc2", "old", "new", [("old", "new")], [])
    second = migrate_refs.Change("dc3", "old", "new", [("old", "new")], ["[¶other]"])

    batch, misses = migrate_refs._plan_batch(
        "draft chunks", [unresolved, first, second], 1
    )

    assert batch == [first]
    assert misses == 2
    report = capsys.readouterr().err
    assert "1 to rewrite" in report
    assert "2 unresolved references across 2 items" in report
