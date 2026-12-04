"""Closing a gripe: STATUS:done/wontfix needs a newest ``resolved:`` comment."""

from typing import Any

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput, NotFound
from precis.handlers.gripe import GripeHandler
from precis.mcpd.verbcall import render_verb


def _gripe(hub: Hub) -> tuple[GripeHandler, int]:
    h = GripeHandler(hub=hub)
    h.put(text="Synthetic close-guard gripe")
    gid = next(
        r.id for r in h.store.list_refs(kind="gripe") if "close-guard" in r.title
    )
    return h, gid


def _tags(h: GripeHandler, gid: int) -> set[str]:
    return {str(t) for t in h.store.tags_for(gid)}


@pytest.mark.parametrize(
    "status",
    ["STATUS:done", "STATUS:wontfix", "STATUS:verify", "STATUS:auto_verify"],
)
def test_close_refused_without_resolved_comment(hub: Hub, status: str) -> None:
    h, gid = _gripe(hub)
    with pytest.raises(BadInput) as ei:
        h.tag(id=gid, add=[status])
    assert (
        f"{render_verb('put', 'gripe', id=gid, text='resolved:').removesuffix('"}')}"
        in str(ei.value.next)
    )
    assert f"then {render_verb('tag', 'gripe', id=gid, add=([status]))}" in str(
        ei.value
    )
    assert "STATUS:open" in _tags(h, gid)


def test_closed_alias_refusal_names_resolved_put_then_canonical_tag(hub: Hub) -> None:
    h, gid = _gripe(hub)
    with pytest.raises(BadInput, match="resolved:") as exc:
        h.tag(id=gid, add=["STATUS:closed"])
    hint = str(exc.value.next)
    assert (
        f"{render_verb('put', 'gripe', id=gid, text='resolved:').removesuffix('"}')}"
        in hint
    )
    assert f"then {render_verb('tag', 'gripe', id=gid, add=['STATUS:done'])}" in hint
    assert "STATUS:open" in _tags(h, gid)
    h.put(id=gid, text="resolved: abc123 (r1) — verified")
    h.tag(id=gid, add=["STATUS:done"])
    assert "STATUS:done" in _tags(h, gid)


def test_close_refused_when_newest_comment_is_not_resolved(hub: Hub) -> None:
    h, gid = _gripe(hub)
    h.put(id=gid, text="resolved: abc (r1) — ok")
    h.put(id=gid, text="actually still broken")
    with pytest.raises(BadInput):
        h.tag(id=gid, add=["STATUS:done"])


def test_done_succeeds_after_resolved_comment(hub: Hub) -> None:
    h, gid = _gripe(hub)
    h.put(id=gid, text="resolved: abc123 (r41) — ran the repro, passes")
    h.tag(id=gid, add=["STATUS:done"])
    assert "STATUS:done" in _tags(h, gid)


def test_wontfix_succeeds_after_resolved_comment(hub: Hub) -> None:
    h, gid = _gripe(hub)
    h.put(id=gid, text="resolved: wontfix — by design")
    h.tag(id=gid, add=["STATUS:wontfix"])
    assert "STATUS:wontfix" in _tags(h, gid)


def test_put_with_tags_closes_in_one_call(hub: Hub) -> None:
    h, gid = _gripe(hub)
    h.put(id=gid, text="resolved: abc (r1) — verified", tags=["STATUS:done"])
    assert "STATUS:done" in _tags(h, gid)


def test_put_wontfix_one_call_needs_resolved_prefix(hub: Hub) -> None:
    h, gid = _gripe(hub)
    with pytest.raises(BadInput, match="same-call put"):
        h.put(id=gid, text="dup of gr7", tags=["STATUS:wontfix"])
    assert "STATUS:open" in _tags(h, gid)
    h.put(id=gid, text="resolved: wontfix — dup of gr7", tags=["STATUS:wontfix"])
    assert "STATUS:wontfix" in _tags(h, gid)


def test_other_status_changes_unguarded(hub: Hub) -> None:
    h, gid = _gripe(hub)
    h.tag(id=gid, add=["STATUS:triaged"])
    assert "STATUS:triaged" in _tags(h, gid)


def test_close_cascades_to_blocked_todo(hub: Hub) -> None:
    """gr520237: closing a gripe notifies referrers and unblocks todos
    whose last live blocker cleared — including a ``wontfix`` close,
    which the old ``('done','won''t-do')`` blocker check never saw."""
    from precis.handlers.todo import TodoHandler

    h, gid = _gripe(hub)
    todo = TodoHandler(hub=hub)
    todo.put(text="cascade target leaf")
    tid = next(r.id for r in todo.store.list_refs(kind="todo"))
    todo.store.add_link(src_ref_id=tid, dst_ref_id=gid, relation="blocked-by")
    todo.tag(id=tid, add=["STATUS:blocked"])

    h.put(id=gid, text="resolved: wontfix — by design")
    h.tag(id=gid, add=["STATUS:wontfix"])

    comments = [
        c.text
        for c in todo.store.chunks.list_chunks_for_ref(tid)
        if c.chunk_kind == "todo_comment"
    ]
    assert comments == [
        f"gr{gid} closed (resolved: wontfix — by design) — next: unblocked"
    ]
    assert "STATUS:open" in {str(t) for t in todo.store.tags_for(tid)}

    # Idempotent: a re-close (done after wontfix) does not double-post.
    h.put(id=gid, text="resolved: abc (r1) — verified")
    h.tag(id=gid, add=["STATUS:done"])
    comments = [
        c.text
        for c in todo.store.chunks.list_chunks_for_ref(tid)
        if c.chunk_kind == "todo_comment"
    ]
    assert len(comments) == 1


def test_close_keeps_live_blocker_blocking(hub: Hub) -> None:
    """A todo blocked-by the closed gripe AND another live blocker stays
    blocked — the cascade comments re-evaluate, not unblocked."""
    from precis.handlers.todo import TodoHandler

    h, gid = _gripe(hub)
    other = TodoHandler(hub=hub)
    other.put(text="second cascade leaf")
    tid = next(r.id for r in other.store.list_refs(kind="todo"))
    other.store.add_link(src_ref_id=tid, dst_ref_id=gid, relation="blocked-by")
    # Second blocker stays open, so the close clears only one edge.
    _h2, gid2 = _gripe(hub)
    other.store.add_link(src_ref_id=tid, dst_ref_id=gid2, relation="blocked-by")
    other.tag(id=tid, add=["STATUS:blocked"])

    h.put(id=gid, text="resolved: wontfix — nope")
    h.tag(id=gid, add=["STATUS:wontfix"])

    comments = [
        c.text
        for c in other.store.chunks.list_chunks_for_ref(tid)
        if c.chunk_kind == "todo_comment"
    ]
    assert comments[-1].endswith("next: re-evaluate")
    assert "STATUS:blocked" in {str(t) for t in other.store.tags_for(tid)}


def test_close_cascade_skips_terminal_referrers(hub: Hub) -> None:
    """gr520237: a referrer already at a terminal STATUS is settled —
    no re-evaluate note lands on a done todo, a closed sibling gripe,
    or a finished waiter's timeline."""
    from precis.handlers.todo import TodoHandler
    from precis.store.types import Tag

    h, gid = _gripe(hub)
    todo = TodoHandler(hub=hub)

    todo.put(text="cascade done-referrer leaf")
    tid = next(r.id for r in todo.store.list_refs(kind="todo"))
    todo.store.add_link(src_ref_id=tid, dst_ref_id=gid, relation="fixes")
    todo.tag(id=tid, add=["STATUS:done"])

    todo.put(text="cascade done-waiter leaf")
    wid = next(r.id for r in todo.store.list_refs(kind="todo") if "waiter" in r.title)
    todo.store.add_tag(wid, Tag.open(f"waiting-for:gr{gid}"), set_by="system")
    todo.tag(id=wid, add=["STATUS:done"])

    h2, gid2 = _gripe(hub)
    h2.put(id=gid2, text="resolved: abc (r1) — done first")
    h2.tag(id=gid2, add=["STATUS:done"])
    h2.store.add_link(src_ref_id=gid2, dst_ref_id=gid, relation="related-to")

    h.put(id=gid, text="resolved: def (r2) — verified")
    h.tag(id=gid, add=["STATUS:done"])

    for rid, ckind in (
        (tid, "todo_comment"),
        (wid, "todo_comment"),
        (gid2, "gripe_comment"),
    ):
        assert not [
            c
            for c in h.store.chunks.list_chunks_for_ref(rid)
            if c.chunk_kind == ckind and c.text.startswith(f"gr{gid} closed")
        ]


def test_close_cascade_dedupes_past_intervening_comment(hub: Hub) -> None:
    """gr520237: the dedupe scans ALL the referrer's comments for this
    gripe's close marker, not just the newest — an unrelated comment
    between two closes must not let the note double-post."""
    from precis.handlers.todo import TodoHandler

    h, gid = _gripe(hub)
    todo = TodoHandler(hub=hub)
    todo.put(text="cascade dedupe leaf")
    tid = next(r.id for r in todo.store.list_refs(kind="todo"))
    todo.store.add_link(src_ref_id=tid, dst_ref_id=gid, relation="related-to")

    h.put(id=gid, text="resolved: wontfix — by design")
    h.tag(id=gid, add=["STATUS:wontfix"])
    todo.put(id=tid, text="unrelated comment after the first close")
    h.put(id=gid, text="resolved: abc (r1) — verified")
    h.tag(id=gid, add=["STATUS:done"])

    notes = [
        c.text
        for c in todo.store.chunks.list_chunks_for_ref(tid)
        if c.chunk_kind == "todo_comment" and c.text.startswith(f"gr{gid} closed")
    ]
    assert len(notes) == 1


def test_close_cascade_reaches_waiting_for_tag(hub: Hub) -> None:
    """gr520237: a live ref parked on OPEN ``waiting-for:gr<N>`` — no
    link, just the tag — hears the close as a re-evaluate note; the
    park tag itself is left for the owner to clear."""
    from precis.handlers.todo import TodoHandler
    from precis.store.types import Tag

    h, gid = _gripe(hub)
    todo = TodoHandler(hub=hub)
    todo.put(text="cascade waiter leaf")
    tid = next(r.id for r in todo.store.list_refs(kind="todo"))
    todo.store.add_tag(tid, Tag.open(f"waiting-for:gr{gid}"), set_by="agent")

    h.put(id=gid, text="resolved: abc (r1) — verified")
    h.tag(id=gid, add=["STATUS:done"])

    comments = [
        c.text
        for c in todo.store.chunks.list_chunks_for_ref(tid)
        if c.chunk_kind == "todo_comment"
    ]
    assert comments == [
        f"gr{gid} closed (resolved: abc (r1) — verified) — next: re-evaluate"
    ]
    tags = {str(t) for t in todo.store.tags_for(tid)}
    assert f"waiting-for:gr{gid}" in tags
    assert "STATUS:open" in tags


def test_soft_deleted_get_shows_title_status_and_last_comment(hub: Hub) -> None:
    h, gid = _gripe(hub)
    h.put(id=gid, text="resolved: abc (r1) — verified", tags=["STATUS:done"])
    h.delete(id=gid)
    body = h.get(id=gid).body
    assert "soft-deleted" in body
    assert "Synthetic close-guard gripe" in body
    assert "STATUS:done" in body
    assert "resolved: abc (r1) — verified" in body


def test_create_already_closed_refused(hub: Hub) -> None:
    h = GripeHandler(hub=hub)
    with pytest.raises(BadInput):
        h.put(text="born closed", tags=["STATUS:done"])


def test_create_status_tag_honoured_and_named_in_ack(hub: Hub) -> None:
    """gr648139: ``put(tags=['STATUS:triaged'])`` files the gripe under
    that status, and the ack names the filed value — not the
    ``STATUS:open`` default, which read as the tag being dropped."""
    h = GripeHandler(hub=hub)
    resp = h.put(text="status-on-create gripe", tags=["STATUS:triaged"])
    assert "(STATUS:triaged)" in resp.body
    gid = next(r.id for r in h.store.list_refs(kind="gripe"))
    statuses = [str(t) for t in h.store.tags_for(gid) if str(t).startswith("STATUS:")]
    assert statuses == ["STATUS:triaged"]


def test_create_ack_names_open_default(hub: Hub) -> None:
    h = GripeHandler(hub=hub)
    resp = h.put(text="plain gripe, no status requested")
    assert "(STATUS:open)" in resp.body


def test_delete_without_id_names_the_delete_call(hub: Hub) -> None:
    """M3 burn-down (gr494831): delete without id= refuses with next=."""
    h = GripeHandler(hub=hub)
    with pytest.raises(BadInput, match="requires id=") as exc:
        h.delete()
    assert exc.value.next is not None
    assert 'destroy {"path": "gripe/delete", "id": ' in str(exc.value.next)


def test_unknown_gripe_tombstone_names_search(hub: Hub) -> None:
    """get on an id that never existed (even soft-deleted) carries next=."""
    h = GripeHandler(hub=hub)
    with pytest.raises(NotFound) as exc:
        h._render_tombstone(99999)
    assert exc.value.next is not None
    assert 'search {"t": "gripe"' in str(exc.value.next)


def test_hidden_resolved_comment_does_not_count(hub: Hub) -> None:
    h, gid = _gripe(hub)
    h.put(id=gid, text="resolved: abc (r1) — ok")
    h.delete(id=gid, args={"comment": 1})
    with pytest.raises(BadInput):
        h.tag(id=gid, add=["STATUS:done"])


def test_close_cascade_skips_referrer_with_resolved_comment(hub: Hub) -> None:
    """gr673558: closing a parent posts no wake note on a dependant
    whose own ``resolved:`` already sits newest — the note would bury
    it and fail that dependant's own close gate."""
    from precis.store.types import Tag

    h, gid = _gripe(hub)
    h2, gid2 = _gripe(hub)
    h2.store.add_tag(gid2, Tag.open(f"waiting-for:gr{gid}"), set_by="agent")
    h2.put(id=gid2, text="resolved: wontfix — superseded by the parent")

    h.put(id=gid, text="resolved: abc (r1) — verified")
    h.tag(id=gid, add=["STATUS:done"])

    comments = [
        c.text
        for c in h2.store.chunks.list_chunks_for_ref(gid2)
        if c.chunk_kind == "gripe_comment"
    ]
    assert comments == ["resolved: wontfix — superseded by the parent"]
    h2.tag(id=gid2, add=["STATUS:wontfix"])
    assert "STATUS:wontfix" in _tags(h2, gid2)


def test_close_gate_skips_system_wake_comment(hub: Hub) -> None:
    """gr673558: a wake line already sitting on top of ``resolved:``
    (pre-fix rows, or one a concurrent close still lands) is a system
    notice — the gate reads the newest human/agent comment."""
    h, gid = _gripe(hub)
    h.put(id=gid, text="resolved: wontfix — by design")
    h.put(id=gid, text="gr663868 closed (done) — next: re-evaluate")
    h.tag(id=gid, add=["STATUS:wontfix"])
    assert "STATUS:wontfix" in _tags(h, gid)


def test_close_refused_when_unparked_text_is_human(hub: Hub) -> None:
    """gr673558 review: ``unparked: <note>`` is a prefix any agent
    update can carry — only the generated ``unparked: <type> <value>
    met (<evidence>)`` shape (or a meta-stamped note) is a system wake
    line. A borrowed prefix must not resurrect an older ``resolved:``."""
    h, gid = _gripe(hub)
    h.put(id=gid, text="resolved: wontfix — by design")
    h.put(id=gid, text="unparked: reproduced; still broken")
    with pytest.raises(BadInput):
        h.tag(id=gid, add=["STATUS:wontfix"])
    assert "STATUS:open" in _tags(h, gid)


def test_close_refused_when_close_note_text_is_human(hub: Hub) -> None:
    """Same guard on the cascade-note prefix: a comment naming a close
    without the generated ``— next:`` tail is the referrer's own word."""
    h, gid = _gripe(hub)
    h.put(id=gid, text="resolved: abc (r1) — verified")
    h.put(id=gid, text="gr5 closed (done) — but it regressed, reopening")
    with pytest.raises(BadInput):
        h.tag(id=gid, add=["STATUS:done"])
    assert "STATUS:open" in _tags(h, gid)


def test_close_gate_skips_legacy_unpark_notice(hub: Hub) -> None:
    """Pre-marker rows: the parked wake pass writes ``unparked:
    <type> <value> met (<evidence>)`` — that exact shape still reads
    as a system notice."""
    h, gid = _gripe(hub)
    h.put(id=gid, text="resolved: wontfix — by design")
    h.put(id=gid, text="unparked: ref_done gr1 met (gr1 is done)")
    h.tag(id=gid, add=["STATUS:wontfix"])
    assert "STATUS:wontfix" in _tags(h, gid)


def test_unpark_gripe_comment_is_meta_marked(hub: Hub) -> None:
    """The parked wake pass's note lands through ``unpark_gripe`` with
    ``unpark_notice`` chunk meta, so it never gates its own gripe."""
    from precis.utils.gripe_ops import unpark_gripe

    h, gid = _gripe(hub)
    h.put(id=gid, text="resolved: wontfix — by design")
    assert unpark_gripe(
        h.store, gid, "unparked: date 2026-11-01 met (now is past 2026-11-01)"
    )
    newest = max(
        (
            c
            for c in h.store.chunks.list_chunks_for_ref(gid)
            if c.chunk_kind == "gripe_comment"
        ),
        key=lambda c: c.ord,
    )
    assert newest.meta.get("unpark_notice")
    h.tag(id=gid, add=["STATUS:wontfix"])
    assert "STATUS:wontfix" in _tags(h, gid)


def test_batch_close_with_parked_dependant(hub: Hub) -> None:
    """gr673558 verbatim: a batch ``tag`` closing a parent and its
    parked dependant rolled back entirely — the parent's cascade note
    landed on the dependant before its own gate ran."""
    from precis.store.types import Tag

    h, gid = _gripe(hub)
    h2, gid2 = _gripe(hub)
    h2.store.add_tag(gid2, Tag.open(f"waiting-for:gr{gid}"), set_by="agent")
    h.put(id=gid, text="resolved: wontfix — parent")
    h2.put(id=gid2, text="resolved: wontfix — dependant")
    h.tag(id=[gid, gid2], add=["STATUS:wontfix"])
    assert "STATUS:wontfix" in _tags(h, gid)
    assert "STATUS:wontfix" in _tags(h2, gid2)


# ── gr686283: a land resolution demotes while the fix build is open ─────


def _comments(h: GripeHandler, gid: int) -> list[str]:
    return [
        str(c.text)
        for c in h.store.chunks.list_chunks_for_ref(gid)
        if c.chunk_kind == "gripe_comment"
    ]


def _open_fix_chain(store: Any, gripe_id: int) -> int:
    """Mint a live gripe-fix-direct chain against the gripe; the root id."""
    from precis.plans.templates import mint_gripe_fix_direct

    return int(mint_gripe_fix_direct(store, gripe_id=gripe_id).root_id)


@pytest.mark.parametrize(
    "status", ["STATUS:auto_verify", "STATUS:user_verify", "STATUS:verify"]
)
def test_land_resolution_demoted_while_fix_build_open(hub: Hub, status: str) -> None:
    """gr686283: ``scripts/ship``'s land-notify puts ``resolved: <sha>
    (main, release pending) — landed: <subject>`` with a verify STATUS in
    one call; while the gripe's fix build is in flight the put files
    ``landed (partial)`` and the STATUS write is dropped, so
    gripe-validate has no verify state to auto-close on."""
    h, gid = _gripe(hub)
    root = _open_fix_chain(hub.store, gid)
    resp = h.put(
        id=gid,
        text="resolved: abc123def (main, release pending) — landed: fix(x): y",
        tags=[status],
    )
    assert _comments(h, gid)[-1] == "landed (partial): abc123def — fix(x): y"
    assert status not in _tags(h, gid)
    assert "STATUS:open" in _tags(h, gid)
    assert f"td{root}" in resp.body
    assert "landed (partial)" in resp.body


def test_land_resolution_writes_normally_without_an_open_build(hub: Hub) -> None:
    """No in-flight build — the same put is a plain resolution: the
    comment keeps ``resolved:`` and the verify STATUS lands."""
    h, gid = _gripe(hub)
    resp = h.put(
        id=gid,
        text="resolved: abc123def (main, release pending) — landed: fix(x): y",
        tags=["STATUS:auto_verify"],
    )
    assert _comments(h, gid)[-1].startswith("resolved: abc123def")
    assert "STATUS:auto_verify" in _tags(h, gid)
    assert "interpreted:" not in resp.body


def test_land_resolution_resolves_once_the_build_lands(hub: Hub) -> None:
    """The guard releases with the chain: a demoted land resolves on a
    re-put after the chain root goes terminal."""
    from precis.store.types import Tag

    h, gid = _gripe(hub)
    root = _open_fix_chain(hub.store, gid)
    h.put(
        id=gid,
        text="resolved: abc123def (main, release pending) — landed: fix(x): y",
        tags=["STATUS:auto_verify"],
    )
    assert _comments(h, gid)[-1].startswith("landed (partial):")
    h.store.add_tag(
        root, Tag.closed("STATUS", "done"), set_by="system", replace_prefix=True
    )
    h.put(
        id=gid,
        text="resolved: def456abc (main, release pending) — landed: fix(x): y",
        tags=["STATUS:auto_verify"],
    )
    assert _comments(h, gid)[-1].startswith("resolved: def456abc")
    assert "STATUS:auto_verify" in _tags(h, gid)


def test_open_build_read_fault_demotes_instead_of_resolving(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fault in the open-build read fails safe — partial, no STATUS —
    and the reading names the unreadable state (the factory side's
    policy: a false ``resolved:`` is the worse failure)."""
    import precis.handlers.gripe as gripe_mod

    def boom(store: Any, ids: list[int]) -> dict[int, list[int]]:
        raise RuntimeError("pool gone")

    monkeypatch.setattr(gripe_mod, "_fix_open_roots", boom)
    h, gid = _gripe(hub)
    resp = h.put(
        id=gid,
        text="resolved: abc123def (main, release pending) — landed: fix(x): y",
        tags=["STATUS:auto_verify"],
    )
    assert _comments(h, gid)[-1].startswith("landed (partial): abc123def")
    assert "STATUS:auto_verify" not in _tags(h, gid)
    assert "unreadable" in resp.body


def test_terminal_close_with_an_open_build_still_closes(hub: Hub) -> None:
    """The guard targets the verify states only — a deliberate terminal
    close is unaffected by an in-flight build."""
    h, gid = _gripe(hub)
    _open_fix_chain(hub.store, gid)
    h.put(
        id=gid,
        text="resolved: wontfix — the factory build is obsolete",
        tags=["STATUS:wontfix"],
    )
    assert "STATUS:wontfix" in _tags(h, gid)
    assert _comments(h, gid)[-1].startswith("resolved: wontfix")


def test_nonland_resolved_put_with_verify_tag_is_also_demoted(hub: Hub) -> None:
    """Any ``resolved:`` + verify-state put is a resolution attempt — a
    human/CLI caller gets the same protection, not just land_notify."""
    h, gid = _gripe(hub)
    _open_fix_chain(hub.store, gid)
    h.put(
        id=gid,
        text="resolved: abc (r1) — verified by hand",
        tags=["STATUS:auto_verify"],
    )
    assert _comments(h, gid)[-1] == "landed (partial): abc (r1) — verified by hand"
    assert "STATUS:auto_verify" not in _tags(h, gid)
