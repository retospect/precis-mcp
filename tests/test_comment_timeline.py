"""Shared comment timeline (gripe + todo): append, display policy, hide/restore,
unknown-args hint, and todo details-body find-replace/insert."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers.gripe import GripeHandler
from precis.handlers.todo import TodoHandler
from precis.mcpd.verbcall import render_verb
from precis.store.types import TODO_BODY_KIND


@pytest.fixture
def gripe(hub: Hub) -> GripeHandler:
    return GripeHandler(hub=hub)


@pytest.fixture
def todo(hub: Hub) -> TodoHandler:
    return TodoHandler(hub=hub)


def _new(handler: GripeHandler | TodoHandler, text: str = "base text") -> int:
    handler.put(text=text)
    return handler.store.list_refs(kind=handler.kind, limit=1)[0].id


def _pick(
    which: str, gripe: GripeHandler, todo: TodoHandler
) -> GripeHandler | TodoHandler:
    return gripe if which == "gripe" else todo


@pytest.mark.parametrize("which", ["gripe", "todo"])
def test_append_ack_and_display_policy(
    which: str, gripe: GripeHandler, todo: TodoHandler
) -> None:
    h = _pick(which, gripe, todo)
    create_ack = h.put(text="base text").body
    rid = h.store.list_refs(kind=h.kind, limit=1)[0].id
    for i in range(1, 6):
        ack = h.put(id=rid, text=f"note-{i}").body
    # gr570089: the comment ack is one line — the repeated display-policy
    # pointer and hide-a-comment spelling (~230 B × ~8k comment puts a
    # fortnight) moved off it. The reads they named still live in the
    # view='comments' footer and the create ack's Next: block.
    assert ack == f"appended comment 5 to {which} {rid}."
    assert "Next:" in create_ack
    if which == "gripe":
        out = h.get(id=rid).body
        assert "## comment " not in out
        assert "comments: 5" in out
    else:
        out = h.get(id=rid).body
        heads = [ln for ln in out.splitlines() if ln.startswith("## comment ")]
        assert [ln.split()[2] for ln in heads] == ["5", "4", "3"]
        assert "Z" in heads[0] and "·" in heads[0]
        oneliners = [ln for ln in out.splitlines() if ln.startswith("comment ")]
        assert [ln.split()[1] for ln in oneliners] == ["2", "1"]
        assert oneliners[0].endswith("· note-2")
        assert out.index("note-5") < out.index("note-4") < out.index("note-3")
        assert "comments: newest 3 (long ones cut mid-text), older as one-liners" in out
        assert f"{render_verb('get', which, id=rid, view='comments')}" in out
    full = h.get(id=rid, view="comments").body
    assert full.index("note-1") < full.index("note-2") < full.index("note-5")
    assert full.count("## comment ") == 5


def test_todo_bare_get_clips_long_comments(todo: TodoHandler) -> None:
    rid = _new(todo)
    texts = [f"head-{i}" + str(i) * 5988 + f"tail-{i}" for i in range(1, 4)]
    for text in texts:
        todo.put(id=rid, text=text)
    out = todo.get(id=rid).body
    assert len(out) < 7500
    assert out.count("chars cut") == 3
    for i in range(1, 4):
        assert f"head-{i}" in out and f"tail-{i}" in out
        assert (
            f"{render_verb('get', 'todo', id=rid, view='comments', comment=i)}" in out
        )
    assert "long ones cut mid-text" in out
    # The explicit view pages whole comments; each single read is uncapped.
    full = todo.get(id=rid, view="comments").body
    assert texts[0] in full
    assert "comments 2-3 elided" in full
    assert "chars cut" not in full
    for i, text in enumerate(texts, start=1):
        single = todo.get(id=rid, view="comments", comment=i).body
        assert text in single
        assert "chars cut" not in single


@pytest.mark.parametrize("size", [2000, 2500, 2501])
def test_todo_comment_cut_slack(todo: TodoHandler, size: int) -> None:
    rid = _new(todo)
    text = "x" * size
    todo.put(id=rid, text=text)
    out = todo.get(id=rid).body
    assert ("chars cut" in out) == (size > 2500)
    if size <= 2500:
        assert text in out


@pytest.mark.parametrize("prefix", ["spec:", "brief:"])
def test_todo_spec_comment_not_clipped(todo: TodoHandler, prefix: str) -> None:
    rid = _new(todo)
    text = prefix + "x" * (6000 - len(prefix))
    todo.put(id=rid, text=text)
    out = todo.get(id=rid).body
    assert text in out
    assert "chars cut" not in out


def test_todo_comment_ord_never_collides_with_body(todo: TodoHandler) -> None:
    rid = _new(todo)
    todo.put(id=rid, text="c1")  # no body yet
    todo.edit(id=rid, mode="replace", body="late body")
    todo.put(id=rid, text="c2")
    chunks = todo.store.chunks.list_chunks_for_ref(rid)
    ords = [c.ord for c in chunks]
    assert len(ords) == len(set(ords)) == 3
    assert {c.chunk_kind for c in chunks} == {"todo_body", "todo_comment"}


def test_todo_put_other_kwargs_still_refused(todo: TodoHandler) -> None:
    # ``tags=``/``untags=`` ride along on the comment append since
    # gr570088 (tests/test_todo_comment_tags.py) — the create-only
    # kwargs keep their refusal.
    rid = _new(todo)
    for kw in ({"prio": 3}, {"parent_id": rid}, {"body": "b"}):
        with pytest.raises(BadInput, match="not supported"):
            todo.put(id=rid, text="hi", **kw)
    with pytest.raises(BadInput, match="not supported"):
        todo.put(id=rid)


@pytest.mark.parametrize("which", ["gripe", "todo"])
def test_hide_and_restore(which: str, gripe: GripeHandler, todo: TodoHandler) -> None:
    h = _pick(which, gripe, todo)
    rid = _new(h)
    for i in range(1, 5):
        h.put(id=rid, text=f"note-{i}")
    hide = {"comment": 4}
    assert (
        f"would hide comment 4 of {which} {rid}"
        in h.delete(id=rid, args=hide, dry_run=True).body
    )
    previewed = h.get(id=rid, view="comments").body
    assert "note-4" in previewed and "[hidden]" not in previewed
    assert 4 not in h.store.fetch_refs_by_ids({rid})[rid].meta.get(
        "hidden_comments", []
    )
    assert "hid comment 4" in h.delete(id=rid, args={"comment": 4}).body
    out = h.get(id=rid).body  # the ref itself is still live
    assert "note-4" not in out
    if which == "todo":
        assert "1 hidden comment — view='comments' shows them" in out
    full = h.get(id=rid, view="comments").body
    assert "## comment 4" in full and "[hidden]" in full and "note-4" in full
    assert h.store.fetch_refs_by_ids({rid})[rid].meta["hidden_comments"] == [4]
    assert "already hidden" in h.delete(id=rid, args={"comment": 4}).body
    restore = {"comment": 4, "restore": True}
    assert (
        f"would restore comment 4 of {which} {rid}"
        in h.delete(id=rid, args=restore, dry_run=True).body
    )
    assert h.store.fetch_refs_by_ids({rid})[rid].meta["hidden_comments"] == [4]
    assert "restored comment 4" in h.delete(id=rid, args=restore).body
    assert "note-4" in h.get(id=rid, view="comments").body
    assert "was not hidden" in h.delete(id=rid, args=restore).body


@pytest.mark.parametrize("which", ["gripe", "todo"])
def test_hide_refusals(which: str, gripe: GripeHandler, todo: TodoHandler) -> None:
    h = _pick(which, gripe, todo)
    rid = _new(h)
    if which == "todo":
        todo.edit(id=rid, mode="replace", body="details")
    h.put(id=rid, text="only")
    body_ord = next(
        c.ord
        for c in h.store.chunks.list_chunks_for_ref(rid)
        if c.chunk_kind.endswith("_body")
    )
    with pytest.raises(BadInput, match="not a comment"):
        h.delete(id=rid, args={"comment": body_ord})
    with pytest.raises(BadInput, match="no comment 99"):
        h.delete(id=rid, args={"comment": 99})
    with pytest.raises(BadInput):
        h.delete(id=rid, args={"comment": "abc"})
    with pytest.raises(BadInput):
        h.delete(id=rid, args={"restore": True})
    # no refusal retired the ref (gripe's bare get is the title card —
    # the comment text lives in the comments view)
    assert "only" in h.get(id=rid, view="comments").body


def test_delete_without_args_still_soft_deletes(gripe: GripeHandler) -> None:
    rid = _new(gripe)
    assert "deleted" in gripe.delete(id=rid).body


def test_delete_args_keys_declared() -> None:
    assert GripeHandler.ARGS_KEYS["delete"] == frozenset({"comment", "restore"})
    assert TodoHandler.ARGS_KEYS["delete"] == frozenset({"comment", "restore"})


# ── todo get comment selectors (gr567276) ─────────────────────────


def _todo_with_notes(todo: TodoHandler, n: int = 5) -> int:
    rid = _new(todo)
    for i in range(1, n + 1):
        todo.put(id=rid, text=f"note-{i}")
    return rid


def test_todo_comments_view_last_shows_newest_k(todo: TodoHandler) -> None:
    """``args={'last': K}`` — the spelling prod callers reached for —
    reads the newest K comments inside ``view='comments'``."""
    rid = _todo_with_notes(todo)
    out = todo.get(id=rid, view="comments", last=2).body
    assert "note-5" in out and "note-4" in out
    assert "note-3" not in out
    assert "newest 2 of 5" in out


def test_todo_bare_get_comment_selector_reads_as_comments_view(
    todo: TodoHandler,
) -> None:
    """A bare get with a comment selector has one reading —
    ``view='comments'`` — so it runs and names the reading."""
    rid = _todo_with_notes(todo)
    out = todo.get(id=rid, comment=2).body
    assert "read as view='comments'" in out
    assert "note-2" in out and "note-5" not in out


def test_todo_missing_comment_selector_names_the_miss_and_reads(
    todo: TodoHandler,
) -> None:
    """gr819217: a get naming a comment the todo lacks names the miss and
    still reads — the card on a bare get, the whole timeline on an
    explicit view='comments' (the refusal sent prod callers retrying with
    the args dropped; the gripe mirror gr819216 shows the explicit-view
    shape in the ledger)."""
    rid = _todo_with_notes(todo)
    out = todo.get(id=rid, comment=99).body
    # the bare-get notice names the miss and the valid span (review
    # td819532 — the skill promises it) and the card fallback still
    # shows the newest-3 / one-liner comment summary
    assert "names no comment" in out
    assert "valid: 1..5" in out
    assert "showing the card" in out
    assert "comments: newest 3" in out and "note-5" in out
    full = todo.get(id=rid, view="comments", comment=99).body
    assert "names no comment" in full
    assert "valid: 1..5" in full
    assert full.index("note-1") < full.index("note-5")
    # the commentless twin names the empty timeline instead of refusing
    empty = _new(todo)
    out = todo.get(id=empty, view="comments", comment=1).body
    assert "names no comment" in out
    assert "0 comments" in out
    bare_empty = todo.get(id=empty, comment=1).body
    assert "names no comment" in bare_empty
    assert "0 comments" in bare_empty
    assert "showing the card" in bare_empty


def test_todo_bare_get_comment_miss_renders_the_checked_snapshot(
    todo: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """review td819532: the bare-get miss must check and render against
    ONE chunk read — the old code read twice, so a comment landing
    between the two made the response call a number missing while the
    card displayed that same comment."""
    rid = _todo_with_notes(todo, 2)
    real = todo.store.chunks.list_chunks_for_ref
    calls = 0

    def appends_after_check(ref_id: int, **kw: Any) -> list[Any]:
        nonlocal calls
        calls += 1
        rows = real(ref_id, **kw)
        # a comment appended between the selector check and the render
        if calls > 1 and ref_id == rid and rows:
            rows = [
                *rows,
                dataclasses.replace(rows[-1], ord=97, text="late-note"),
            ]
        return rows

    monkeypatch.setattr(todo.store.chunks, "list_chunks_for_ref", appends_after_check)
    out = todo.get(id=rid, comment=97).body
    assert "names no comment" in out
    assert "late-note" not in out


def test_todo_bare_get_comment_hit_renders_the_checked_snapshot(
    todo: TodoHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = _todo_with_notes(todo, 2)
    real = todo.store.chunks.list_chunks_for_ref
    reads = 0

    def deletes_after_check(ref_id: int, **kw: Any) -> list[Any]:
        nonlocal reads
        rows = real(ref_id, **kw)
        if ref_id == rid:
            reads += 1
            if reads > 1:
                return [
                    row
                    for row in rows
                    if row.chunk_kind != "todo_comment" or row.ord != 2
                ]
        return rows

    monkeypatch.setattr(todo.store.chunks, "list_chunks_for_ref", deletes_after_check)
    out = todo.get(id=rid, comment=2).body
    assert "note-2" in out
    assert "note-1" not in out
    assert "names no comment" not in out
    assert reads == 1


def test_todo_comments_view_window_and_single(todo: TodoHandler) -> None:
    rid = _todo_with_notes(todo)
    out = todo.get(id=rid, view="comments", comments="2-3").body
    assert "note-2" in out and "note-3" in out
    assert "note-4" not in out
    one = todo.get(id=rid, view="comments", comments=1).body
    assert "note-5" in one and "note-4" not in one


def test_todo_comment_selector_on_other_view_refuses(todo: TodoHandler) -> None:
    rid = _todo_with_notes(todo)
    with pytest.raises(BadInput, match="view='comments'") as exc:
        todo.get(id=rid, view="body", last=1)
    assert '"comments": 5' in str(exc.value.next)


def test_todo_comment_selector_bad_values_refuse(todo: TodoHandler) -> None:
    rid = _todo_with_notes(todo)
    # gr819217: a single missing comment number used to refuse with
    # "has no comment 99" — it now names the miss and reads the whole
    # timeline (pinned in
    # test_todo_missing_comment_selector_names_the_miss_and_reads).
    with pytest.raises(BadInput, match="not both"):
        todo.get(id=rid, view="comments", comment=1, last=2)
    with pytest.raises(BadInput, match=">= 1"):
        todo.get(id=rid, view="comments", last=0)


def test_todo_comment_range_out_of_bounds_gives_a_call(todo: TodoHandler) -> None:
    """gr573039: the out-of-range window names the count and valid span
    and its ``next=`` is the working window call — the old next was a
    bare ord list and one session re-issued the failing get 7 times."""
    rid = _todo_with_notes(todo)  # notes 1..5
    with pytest.raises(BadInput, match="no comments in range") as exc:
        todo.get(id=rid, view="comments", comments="11-14")
    assert "5 comments" in str(exc.value) and "1..5" in str(exc.value)
    nxt = str(exc.value.next)
    assert nxt == (
        f"{render_verb('get', 'todo', id=rid, view='comments', comments='1-5')}"
    )
    assert "note-1" in todo.get(id=rid, view="comments", comments="1-5").body


def test_todo_comment_range_on_commentless_todo_gives_the_card(
    todo: TodoHandler,
) -> None:
    """The commentless twin: the next is the card read, not another
    comments call (gr551839's shape)."""
    rid = _new(todo)
    with pytest.raises(BadInput, match="no comments in range") as exc:
        todo.get(id=rid, view="comments", comments="2-3")
    assert "0 comments" in str(exc.value)
    assert str(exc.value.next) == f"{render_verb('get', 'todo', id=rid)}"


# ── gr819216: gapped comment numbers ────────────────────────────────


def test_valid_numbers_note() -> None:
    from precis.handlers._comment_timeline import valid_numbers_note

    assert valid_numbers_note([]) == " (0 comments)"
    assert valid_numbers_note([1, 2, 3]) == " — it has 3 comments, valid: 1..3"
    assert valid_numbers_note([1, 2, 4, 5]) == (
        " — it has 4 comments, valid numbers: 1, 2, 4, 5"
    )
    gapped_long = list(range(1, 4)) + list(range(5, 20))  # 18 numbers, hole at 4
    note = valid_numbers_note(gapped_long)
    assert "valid numbers:" in note and "… (+6 more)" in note
    assert "1, 2, 3, 5" in note


def _delete_comment_chunk(handler: TodoHandler, rid: int, ord_: int) -> None:
    """Hard-delete one comment chunk — what a replaced comment (the
    factory's re-brief, todo_chain.post_brief) leaves behind."""
    with handler.store.tx() as conn:
        conn.execute("DELETE FROM chunks WHERE ref_id = %s AND ord = %s", (rid, ord_))


def test_todo_comment_selector_gapped_numbers_list_what_exists(
    todo: TodoHandler,
) -> None:
    """gr819216 + gr819217: a replaced comment leaves a hole in the
    numbering, and a single missing number no longer refuses — it names
    the miss and reads the whole timeline. The named miss must not
    claim a contiguous valid range (two sessions re-issued in-range
    numbers 89 times, getting out only by dropping the selector):
    gapped ords list the actual numbers."""
    rid = _todo_with_notes(todo)  # notes 1..5
    _delete_comment_chunk(todo, rid, 3)
    out = todo.get(id=rid, view="comments", comment=3).body
    assert "names no comment" in out
    assert "4 comments" in out
    assert "valid numbers: 1, 2, 4, 5" in out
    assert "valid: 1..5" not in out
    assert "## comment 4" in out and "note-4" in out
    # the bare get's card notice lists the real numbers too (review
    # td819532) — never the span that claims the hole exists
    bare = todo.get(id=rid, comment=3).body
    assert "names no comment" in bare
    assert "valid numbers: 1, 2, 4, 5" in bare
    assert "valid: 1..5" not in bare
    assert "note-5" in bare


def test_todo_comment_range_gapped_numbers_list_what_exists(
    todo: TodoHandler,
) -> None:
    """The range refusal carries the same lying span — gapped ords list
    the actual numbers; the window next still renders what exists."""
    rid = _todo_with_notes(todo)  # notes 1..5
    _delete_comment_chunk(todo, rid, 2)
    with pytest.raises(BadInput, match="no comments in range") as exc:
        todo.get(id=rid, view="comments", comments="2-2")
    assert "valid numbers: 1, 3, 4, 5" in str(exc.value)
    assert str(exc.value.next) == (
        f"{render_verb('get', 'todo', id=rid, view='comments', comments='1-5')}"
    )


def test_todo_missing_comment_contiguous_keeps_span(todo: TodoHandler) -> None:
    """Contiguous numbering keeps the compact ``valid: A..B`` span in
    the named miss (gr547802's span pin) — a single missing number
    still reads the whole timeline rather than refusing (gr819217)."""
    rid = _todo_with_notes(todo)  # notes 1..5
    out = todo.get(id=rid, view="comments", comment=99).body
    assert "names no comment" in out
    assert "5 comments" in out and "valid: 1..5" in out
    assert out.index("note-1") < out.index("note-5")


def test_todo_get_args_last_flows_through_dispatch(
    runtime_with_store: Any,
) -> None:
    """The prod failure was ``args={'last': 2}`` rejected at the args
    gate — it now flattens onto ``get`` like every accepted kwarg."""
    rt = runtime_with_store
    h = rt.hub.handler_for("todo")
    h.put(text="dispatch fixture.")
    rid = h.store.list_refs(kind="todo", limit=1)[0].id
    for i in range(3):
        h.put(id=rid, text=f"dnote-{i}")
    body, is_error = rt.dispatch_with_status(
        "get", {"kind": "todo", "id": rid, "__extras__": {"last": 2}}
    )
    assert not is_error, body
    assert "dnote-2" in body and "dnote-1" in body and "dnote-0" not in body


def test_todo_get_missing_comment_flows_through_dispatch(
    runtime_with_store: Any,
) -> None:
    """gr819217 through the public door: the retry report shows the
    failing call carried ``args=`` (removed on the retry that succeeded)
    but not which view it named — the gripe mirror gr819216 shows the
    shape in the prod ledger: ``view='comments'`` + ``args=``. Both
    spellings now name the miss and read instead of refusing."""
    rt = runtime_with_store
    h = rt.hub.handler_for("todo")
    h.put(text="dispatch fixture.")
    rid = h.store.list_refs(kind="todo", limit=1)[0].id
    for i in range(1, 4):
        h.put(id=rid, text=f"dnote-{i}")
    bare, is_error = rt.dispatch_with_status(
        "get", {"kind": "todo", "id": rid, "__extras__": {"comment": 99}}
    )
    assert not is_error, bare
    assert "names no comment" in bare
    assert "dnote-3" in bare
    explicit, is_error = rt.dispatch_with_status(
        "get",
        {"kind": "todo", "id": rid, "view": "comments", "__extras__": {"comment": 99}},
    )
    assert not is_error, explicit
    assert "names no comment" in explicit
    assert "valid: 1..3" in explicit
    assert (
        explicit.index("dnote-1")
        < explicit.index("dnote-2")
        < explicit.index("dnote-3")
    )


# ── todo details-body find-replace / insert (gr478556) ───────────────


def _todo_with_body(todo: TodoHandler, body: str = "alpha beta gamma beta") -> int:
    rid = _new(todo, "title")
    todo.edit(id=rid, mode="replace", body=body)
    return rid


def _body(todo: TodoHandler, rid: int) -> str:
    return next(
        c.text
        for c in todo.store.chunks.list_chunks_for_ref(rid)
        if c.chunk_kind == TODO_BODY_KIND
    )


def test_find_replace_edits_body_and_keeps_comments(todo: TodoHandler) -> None:
    rid = _todo_with_body(todo)
    todo.put(id=rid, text="keep me")
    r = todo.edit(id=rid, mode="find-replace", find="alpha", text="ALPHA")
    assert "edited details body" in r.body
    assert _body(todo, rid) == "ALPHA beta gamma beta"
    comments = [
        c.text
        for c in todo.store.chunks.list_chunks_for_ref(rid)
        if c.chunk_kind == "todo_comment"
    ]
    assert comments == ["keep me"]
    assert "body_replaced" in todo.get(id=rid, view="log").body


def test_find_replace_not_found_and_ambiguous(todo: TodoHandler) -> None:
    rid = _todo_with_body(todo)
    with pytest.raises(BadInput):
        todo.edit(id=rid, mode="find-replace", find="zzz", text="x")
    with pytest.raises(BadInput):
        todo.edit(id=rid, mode="find-replace", find="beta", text="x")
    todo.edit(id=rid, mode="find-replace", find="beta", text="B", match="all")
    assert _body(todo, rid) == "alpha B gamma B"


def test_insert_and_dry_run(todo: TodoHandler) -> None:
    rid = _todo_with_body(todo)
    dry = todo.edit(
        id=rid, mode="insert", find="alpha", text=" NEW", where="after", dry_run=True
    )
    assert "NEW" in dry.body
    assert _body(todo, rid) == "alpha beta gamma beta"  # nothing written
    todo.edit(id=rid, mode="insert", find="alpha", text=" NEW", where="after")
    assert _body(todo, rid) == "alpha NEW beta gamma beta"


def test_find_replace_requires_body_and_find(todo: TodoHandler) -> None:
    rid = _new(todo)
    with pytest.raises(BadInput, match="no details body"):
        todo.edit(id=rid, mode="find-replace", find="a", text="b")
    with pytest.raises(BadInput, match="requires find="):
        todo.edit(id=rid, mode="find-replace", text="b")
    rid2 = _todo_with_body(todo)
    with pytest.raises(BadInput, match="replace-only"):
        todo.edit(id=rid2, mode="find-replace", find="a", text="b", body="x")


#: Corpus literal — ``scripts/impacted-tests``' corpus scan resolves a
#: repo-path string in a test's source into a coupling, so a todo.py
#: diff selects this file even when the index and the coverage map miss
#: it (gr599427: td599717's checked land skipped this spec pin and main
#: went red).
_TODO_HANDLER_SRC = "src/precis/handlers/todo.py"


def test_todo_spec_edit_modes() -> None:
    assert TodoHandler.spec.edit_modes == (
        "replace",
        "find-replace",
        "insert",
        "delete",
        "gate",
    )


def test_hidden_comments_ignores_non_int_and_bool() -> None:
    from types import SimpleNamespace

    from precis.handlers._comment_timeline import hidden_comments

    ref: Any = SimpleNamespace(meta={"hidden_comments": [2, True, "3"]})
    assert hidden_comments(ref) == {2}
