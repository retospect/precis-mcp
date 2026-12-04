"""Get-surface hints for kind='gripe' (call-error cluster fixes).

gr503545: the timeline selectors ``args={'comment': K}`` /
``args={'comments': K}`` are legal inside ``view='full'`` too — the
skill introduced them next to "full is the complete read", so
``view='full', args={'comments': K}`` meant "body + the newest K" and
was refused anyway. Other views still refuse (a silent drop), with a
``next=`` showing both legal shapes.

gr503549: ``view='abstract'`` (a paper/patent spelling generalised onto
gripes) reads as ``view='body'`` and ``view='tags'`` as the title card,
each named by an ``interpreted:`` line; an unknown view's ``Unsupported``
leads its ``next=`` with the nearest view when there is one.
"""

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput, Unsupported
from precis.handlers.gripe import GripeHandler
from precis.mcpd.verbcall import render_verb


def _gripe(handler: GripeHandler, comments: int = 3) -> int:
    handler.put(text="hint fixture body\nsecond body line")
    rid = next(r.id for r in handler.store.list_refs(kind="gripe"))
    for i in range(1, comments + 1):
        handler.put(id=rid, text=f"comment number {i}")
    return rid


# ── gr503545: selectors inside view='full' ────────────────────────────


def test_full_with_comments_window_is_body_plus_newest_k(hub: Hub) -> None:
    handler = GripeHandler(hub=hub)
    rid = _gripe(handler)
    body = handler.get(id=rid, view="full", comments=2).body
    assert "hint fixture body" in body and "second body line" in body
    assert "comments: newest 2 of 3" in body
    assert "comment number 2" in body and "comment number 3" in body
    assert "comment number 1" not in body


def test_full_with_comment_selector_is_body_plus_one_uncapped(hub: Hub) -> None:
    handler = GripeHandler(hub=hub)
    rid = _gripe(handler)
    body = handler.get(id=rid, view="full", comment=2).body
    assert "hint fixture body" in body
    assert "comment 2 of 3" in body and "comment number 2" in body
    assert "## comment 1" not in body and "## comment 3" not in body


def test_full_without_selector_stays_the_uncapped_read(hub: Hub) -> None:
    handler = GripeHandler(hub=hub)
    rid = _gripe(handler)
    body = handler.get(id=rid, view="full").body
    for i in (1, 2, 3):
        assert f"comment number {i}" in body
    assert "comments: newest" not in body


def test_selectors_on_other_views_refuse_naming_full(hub: Hub) -> None:
    handler = GripeHandler(hub=hub)
    rid = _gripe(handler)
    for view in ("body", "links", "log"):
        with pytest.raises(BadInput) as exc:
            handler.get(id=rid, view=view, comments=2)
        assert '"view": "full"' in str(exc.value.next)
        assert '"view": "comments"' in str(exc.value.next)


# ── gr503549: abstract/tags spellings read as gripe views ────────────


def test_view_abstract_reads_as_body(hub: Hub) -> None:
    handler = GripeHandler(hub=hub)
    rid = _gripe(handler)
    body = handler.get(id=rid, view="abstract").body
    assert body.startswith("interpreted: view='abstract' read as view='body'")
    assert "hint fixture body" in body and "second body line" in body


def test_view_tags_reads_as_the_title_card(hub: Hub) -> None:
    handler = GripeHandler(hub=hub)
    rid = _gripe(handler)
    body = handler.get(id=rid, view="tags").body
    assert "interpreted: view='tags' read as the default view" in body
    assert "title: hint fixture body" in body
    assert "comments: 3" in body
    assert "second body line" in body  # the default read carries the body


def test_unknown_view_leads_with_the_nearest(hub: Hub) -> None:
    handler = GripeHandler(hub=hub)
    rid = _gripe(handler)
    with pytest.raises(Unsupported) as near:
        handler.get(id=rid, view="bodys")
    assert '"view": "body"' in str(near.value.next)
    with pytest.raises(Unsupported) as exc:
        handler.get(id=rid, view="bogus")
    assert exc.value.options is not None and "full" in exc.value.options


# ── gr514629: handles quoted in a gripe name their read path ─────────
#
# A gripe's body routinely quotes the rows it is about by handle
# (``pc<N>`` a chunk, ``jo<N>`` a job, ``pa<N>`` a paper). The title
# card lists them on a ``refs in text:`` line naming
# ``get(id='<handle>')`` as the read path; a handle pasted into the
# wrong kind's ``id=`` refuses with the same call as the ``next=``.


def test_card_names_the_universal_handles_the_body_quotes(hub: Hub) -> None:
    handler = GripeHandler(hub=hub)
    handler.put(
        text="re-run lost rows from table pc5155615 (job jo512227, "
        "paper pa509706); b1 and zz99 are not handles"
    )
    rid = next(r.id for r in handler.store.list_refs(kind="gripe"))
    body = handler.get(id=rid).body
    assert "refs in text: pc5155615, jo512227, pa509706" in body
    assert 'get {"path": "<kind>/get", "id": "<handle>"}' in body
    assert "zz99" not in body.split("refs in text:")[1].split("—")[0]


def test_card_matches_handles_case_insensitively(hub: Hub) -> None:
    """``PC5155615`` (a shouted handle) lists the same — the registry
    folds the prefix case at resolve time."""
    handler = GripeHandler(hub=hub)
    handler.put(text="the table PC5155615 lost five rows")
    rid = next(r.id for r in handler.store.list_refs(kind="gripe"))
    body = handler.get(id=rid).body
    assert "refs in text: PC5155615" in body


def test_card_drops_chunk_handles_with_no_handle_read(hub: Hub) -> None:
    """``gc<N>``/``jc<N>`` (numeric-kind chunks) have no ``get(id=…)``
    path — naming them under "each reads via get" would lie."""
    handler = GripeHandler(hub=hub)
    handler.put(text="comment gc12 and event jc34 plus the table pc55")
    rid = next(r.id for r in handler.store.list_refs(kind="gripe"))
    body = handler.get(id=rid).body
    assert "refs in text: pc55" in body
    refs_line = next(l for l in body.splitlines() if l.startswith("refs in text:"))
    assert "gc12" not in refs_line and "jc34" not in refs_line


def test_card_omits_refs_line_when_no_handle_parses(hub: Hub) -> None:
    handler = GripeHandler(hub=hub)
    rid = _gripe(handler)
    body = handler.get(id=rid).body
    assert "refs in text:" not in body


def test_handle_in_wrong_kinds_id_names_the_direct_get(hub: Hub) -> None:
    """``get(kind='gripe', id='pc5155615')`` (a chunk handle under the
    wrong kind=) refuses naming ``get(id='pc5155615')`` — the call that
    reads the chunk's text — instead of only the search misdirection."""
    handler = GripeHandler(hub=hub)
    with pytest.raises(BadInput) as exc:
        handler.get(id="pc5155615")
    nxt = str(exc.value.next)
    assert 'get {"path": "paper/get", "id": "pc5155615"}' in nxt
    assert 'search {"t": "gripe"' in nxt


def test_record_handle_in_wrong_kind_names_the_direct_get(hub: Hub) -> None:
    handler = GripeHandler(hub=hub)
    with pytest.raises(BadInput) as exc:
        handler.get(id="jo512227")
    nxt = str(exc.value.next)
    assert 'get {"path": "job/get", "id": "jo512227"}' in nxt
    assert "no kind=" in nxt


def test_same_kind_record_handle_names_the_int(hub: Hub) -> None:
    """``gr5`` on kind='gripe' itself (a direct handler call — dispatch
    rewrites it to 5 upstream) names the integer, not a redirect."""
    handler = GripeHandler(hub=hub)
    with pytest.raises(BadInput) as exc:
        handler.get(id="gr42")
    assert "the id is 42" in str(exc.value.next)


def test_same_kind_chunk_handle_names_the_owning_ref(hub: Hub) -> None:
    """A ``gc<N>`` (this kind's own chunk code) has no direct handle
    read — the hint names the owning ref's views, not ``get(id=…)``."""
    handler = GripeHandler(hub=hub)
    with pytest.raises(BadInput) as exc:
        handler.get(id="gc42")
    nxt = str(exc.value.next)
    assert "owning ref" in nxt
    assert 'get {"path": "gripe/get", "id": "gc42"}' not in nxt


def test_other_numeric_chunk_handle_also_names_the_owning_ref(hub: Hub) -> None:
    """A ``jc<N>`` (job chunk — another no-read kind) gets the same
    honest refusal, not the ``get(id=…)`` promise."""
    handler = GripeHandler(hub=hub)
    with pytest.raises(BadInput) as exc:
        handler.get(id="jc42")
    nxt = str(exc.value.next)
    assert "owning ref" in nxt
    assert 'get {"path": "job/get", "id": "jc42"}' not in nxt


def test_no_chunk_handle_read_kinds_is_the_numeric_chunk_kinds() -> None:
    """Pin the derived set: exactly the numeric-ref kinds that expose a
    chunk code. A numeric kind that later declares
    ``supports_chunk_selectors`` must leave this set (and earns its
    ``get(id=…)`` naming back)."""
    from precis.handlers._numeric_ref import _no_chunk_handle_read_kinds

    assert _no_chunk_handle_read_kinds() == {
        "gripe",
        "message",
        "finding",
        "job",
        "quest",
        "llm",
    }


def test_non_handle_still_names_the_search_path(hub: Hub) -> None:
    """A slug-ish non-handle keeps the pre-existing search hint."""
    handler = GripeHandler(hub=hub)
    with pytest.raises(BadInput) as exc:
        handler.get(id="backlog_foo")
    assert 'search {"t": "gripe"' in str(exc.value.next)
    assert 'get {"path"' not in str(exc.value.next)


# ── gr547802: a comment selector past the last names count + window ──


def test_comment_selector_past_the_last_names_count_and_window(
    hub: Hub,
) -> None:
    """gr547802: ``args={'comment': K}`` past the last comment says how
    many comments exist and the valid window, and its ``next=`` is the
    highest valid comment call. The old ``next=`` was a bare ord list — not callable —
    and one session re-issued the failing get 46 times."""
    handler = GripeHandler(hub=hub)
    rid = _gripe(handler)  # comments 1..3
    with pytest.raises(BadInput) as exc:
        handler.get(id=rid, view="comments", comment=9)
    assert f"gripe {rid} has no comment 9" in str(exc.value)
    assert "3 comments" in str(exc.value) and "1..3" in str(exc.value)
    nxt = str(exc.value.next)
    assert nxt.startswith("get {")
    assert f'"id": {rid}' in nxt and '"view": "comments"' in nxt
    assert '"comment": 3' in nxt
    assert "comment number 3" in handler.get(id=rid, view="comments", comment=3).body


def test_comment_selector_on_a_commentless_gripe_still_gives_a_call(
    hub: Hub,
) -> None:
    """gr551839: ``args={'comment': K}`` on a gripe with ZERO comments
    says 'has no comments' and the ``next=`` is the full read, not
    another comments call — one session re-issued the failing
    comment-1 get 120 times."""
    handler = GripeHandler(hub=hub)
    rid = _gripe(handler, comments=0)
    with pytest.raises(BadInput) as exc:
        handler.get(id=rid, view="comments", comment=1)
    assert f"gripe {rid} has no comments" in str(exc.value)
    nxt = str(exc.value.next)
    assert "0 comments" in str(exc.value)
    assert "stop requesting comment numbers" in str(exc.value)
    assert nxt == f"{render_verb('get', 'gripe', id=rid, view='full')}"
    assert '"view": "comments"' not in nxt
    assert "hint fixture body" in handler.get(id=rid, view="full").body


def test_comment_range_out_of_bounds_gives_a_call(hub: Hub) -> None:
    """gr573039: the range-case twin of gr551839 — the message names the
    count and valid span, and the ``next=`` is the working window call,
    not a bare ord list."""
    handler = GripeHandler(hub=hub)
    rid = _gripe(handler)  # comments 1..3
    with pytest.raises(BadInput) as exc:
        handler.get(id=rid, view="comments", comments="5-9")
    assert f"gripe {rid} has no comments in range '5-9'" in str(exc.value)
    assert "3 comments" in str(exc.value) and "1..3" in str(exc.value)
    nxt = str(exc.value.next)
    assert nxt == (
        f"{render_verb('get', 'gripe', id=rid, view='comments', comments='1-3')}"
    )
    assert (
        "comment number 3" in handler.get(id=rid, view="comments", comments="1-3").body
    )


def test_comment_range_on_a_commentless_gripe_gives_the_full_read(hub: Hub) -> None:
    """The commentless twin: the next is the full read, not another
    comments call."""
    handler = GripeHandler(hub=hub)
    rid = _gripe(handler, comments=0)
    with pytest.raises(BadInput) as exc:
        handler.get(id=rid, view="comments", comments="1-2")
    assert "0 comments" in str(exc.value)
    nxt = str(exc.value.next)
    assert nxt == f"{render_verb('get', 'gripe', id=rid, view='full')}"
    assert '"view": "comments"' not in nxt


def test_comment_selector_gapped_numbers_list_what_exists(hub: Hub) -> None:
    """gr819216 twin: a replaced comment leaves a hole; the refusal
    lists the actual numbers and its next= is the whole-timeline read,
    not a number inside the hole."""
    handler = GripeHandler(hub=hub)
    rid = _gripe(handler)  # comments 1..3
    with handler.store.tx() as conn:
        conn.execute("DELETE FROM chunks WHERE ref_id = %s AND ord = %s", (rid, 2))
    with pytest.raises(BadInput, match="no comment 2") as exc:
        handler.get(id=rid, view="comments", comment=2)
    assert "2 comments" in str(exc.value)
    assert "valid numbers: 1, 3" in str(exc.value)
    assert "valid: 1..3" not in str(exc.value)
    assert (
        str(exc.value.next) == f"{render_verb('get', 'gripe', id=rid, view='comments')}"
    )


# ── gr819219: cohort-list and kind names spelled in view= ──────────


def test_list_view_name_in_view_reads_as_id_path(hub: Hub) -> None:
    """gr819219: ``get(kind='gripe', view='open')`` — the caller spelled
    the cohort list in ``view=``; ``id='/open'`` is the one reading, so
    the get folds to it and says so (mcp-authoring rule 9)."""
    handler = GripeHandler(hub=hub)
    _gripe(handler)
    resp = handler.get(view="open")
    assert resp.body.startswith("interpreted: view='open' read as id='/open'")
    assert "hint fixture body" in resp.body


def test_stats_name_in_view_reads_as_the_stats_page(hub: Hub) -> None:
    handler = GripeHandler(hub=hub)
    resp = handler.get(view="stats")
    assert resp.body.startswith("interpreted: view='stats' read as id='/stats'")
    assert "Gripe progress" in resp.body


def test_match_name_in_view_lands_on_the_match_gate(hub: Hub) -> None:
    """``view='match'`` folds to ``id='/match'`` — its own arg gate then
    names the missing trace."""
    handler = GripeHandler(hub=hub)
    with pytest.raises(BadInput) as exc:
        handler.get(view="match")
    assert "trace" in str(exc.value)


def test_list_id_with_same_named_view_drops_the_duplicate(hub: Hub) -> None:
    """``id='/open', view='open'`` is redundant, not ambiguous — the
    duplicate view= drops and the listing renders."""
    handler = GripeHandler(hub=hub)
    _gripe(handler)
    resp = handler.get(id="/open", view="open")
    assert resp.body.startswith("interpreted: view='open' repeats id='/open'")
    assert "hint fixture body" in resp.body


def test_unrelated_slash_id_with_view_is_not_folded(hub: Hub) -> None:
    """Only a cohort name folds: ``id='/foo', view='foo'`` is no list."""
    handler = GripeHandler(hub=hub)
    with pytest.raises(Unsupported, match="unknown list view '/foo'") as exc:
        handler.get(id="/foo", view="foo")
    hint = str(exc.value.next)
    assert hint.startswith("list views available for 'gripe': ")
    assert {"/open", "/stats", "/queue", "/match"} <= set(
        hint.split(": ")[1].split(", ")
    )
    assert "/foo" not in hint


def test_search_view_on_a_list_id_keeps_the_list_guard(hub: Hub) -> None:
    """review td819547 on gr819219: ``id='/open', view='flow'`` is a
    list id with a stray view= — the refusal is the base's "list id
    takes no view=", not the get→search redirect. The ``/stats`` early
    intercept already guarded itself; the base-routed lists only met
    the guard inside super().get(), AFTER the view= vocabulary — so
    ``/open`` was pointed at ``search()`` while ``/stats`` was told to
    drop view=."""
    handler = GripeHandler(hub=hub)
    for lid in ("/open", "/wontfix", "/done", "/parked", "/held", "/recent"):
        with pytest.raises(Unsupported) as exc:
            handler.get(id=lid, view="flow")
        assert f"list id {lid!r} takes no view=" in str(exc.value)
        assert "search(" not in str(exc.value.next)


def test_count_view_on_a_list_id_keeps_the_list_guard(hub: Hub) -> None:
    """Same ordering for the other search-view name: ``id='/open',
    view='count'`` refuses as a stray view=, not a ``search()``
    redirect — the concrete-id redirect test below keeps its shape."""
    handler = GripeHandler(hub=hub)
    with pytest.raises(Unsupported) as exc:
        handler.get(id="/open", view="count")
    assert "list id '/open' takes no view=" in str(exc.value)


def test_known_get_view_on_a_list_id_keeps_the_list_guard(hub: Hub) -> None:
    """``id='/open', view='comments'`` — a real single-ref view name on
    a list id is still the list-id refusal, not a failed ref coerce."""
    handler = GripeHandler(hub=hub)
    with pytest.raises(Unsupported) as exc:
        handler.get(id="/open", view="comments")
    assert "list id '/open' takes no view=" in str(exc.value)


def test_gripe_owned_list_ids_keep_their_own_view_guards(hub: Hub) -> None:
    """The early intercepts keep their more specific refusals:
    ``/match`` names its trace arg, ``/queue`` the fix-loop filters."""
    handler = GripeHandler(hub=hub)
    with pytest.raises(BadInput) as exc:
        handler.get(id="/match", view="flow")
    assert "id='/match' takes no view=" in str(exc.value)
    assert '"trace":' in str(exc.value.next)
    with pytest.raises(BadInput) as exc:
        handler.get(id="/queue", view="flow")
    assert "id='/queue' takes no view=" in str(exc.value)


def test_stats_list_id_guard_names_stats(hub: Hub) -> None:
    handler = GripeHandler(hub=hub)
    with pytest.raises(Unsupported) as exc:
        handler.get(id="/stats", view="flow")
    assert "list id '/stats' takes no view=" in str(exc.value)


def test_list_id_with_plain_listing_view_still_renders(hub: Hub) -> None:
    """``view='index'`` folds to the plain listing (gr492994) — the
    guard's own fold still applies on the gripe path."""
    handler = GripeHandler(hub=hub)
    _gripe(handler)
    resp = handler.get(id="/open", view="index")
    assert "hint fixture body" in resp.body


def test_match_view_on_concrete_id_names_the_trace_arg(hub: Hub) -> None:
    handler = GripeHandler(hub=hub)
    with pytest.raises(Unsupported) as exc:
        handler.get(id=_gripe(handler), view="match")
    assert '"trace":' in str(exc.value.next)


def test_list_name_in_view_with_id_refuses_naming_the_path(hub: Hub) -> None:
    """A cohort-list name in view= on a CONCRETE id is ambiguous — the
    refusal leads with the ``id='/<view>'`` call, not a nearest
    single-ref view."""
    handler = GripeHandler(hub=hub)
    rid = _gripe(handler)
    with pytest.raises(Unsupported) as exc:
        handler.get(id=rid, view="open")
    assert "unknown view 'open'" in str(exc.value)
    assert str(exc.value.next).find('"id": "/open"') >= 0


def test_kind_name_in_view_names_the_kind_call(hub: Hub) -> None:
    """gr819219's 'alert' shape: a kind name in view= means the caller
    wants ``kind=<that>`` — the refusal says so."""
    from precis.handlers.alert import AlertHandler

    hub.register_handler("alert", AlertHandler(hub=hub))
    handler = GripeHandler(hub=hub)
    rid = _gripe(handler)
    with pytest.raises(Unsupported) as exc:
        handler.get(id=rid, view="alert")
    assert "unknown view 'alert'" in str(exc.value)
    nxt = str(exc.value.next)
    assert 'search {"t": "alert"' in nxt
    assert 'get {"path": "alert/get", "id": "<alert id>"}' in nxt
    assert f'"id": {rid}' not in nxt.split('get {"path": "gripe/get"')[0]


def test_search_view_name_in_view_redirects_to_search(hub: Hub) -> None:
    """``view='count'`` is search-side — the get redirect names the
    verb that owns it (gr48523's shape)."""
    handler = GripeHandler(hub=hub)
    with pytest.raises(BadInput) as exc:
        handler.get(id=_gripe(handler), view="count")
    assert "search view" in str(exc.value)
    assert 'search {"t": "gripe", "view": "count"}' in str(exc.value.next)


def test_status_and_detail_spellings_fold(hub: Hub) -> None:
    """The card already carries STATUS: — 'status' folds to the card;
    'detail' (the alert spelling) folds to 'full'. Each names the
    reading."""
    handler = GripeHandler(hub=hub)
    rid = _gripe(handler)
    body = handler.get(id=rid, view="status").body
    assert body.startswith("interpreted: view='status' read as the default view")
    body = handler.get(id=rid, view="detail").body
    assert body.startswith("interpreted: view='detail' read as view='full'")
    assert "hint fixture body" in body


def test_get_only_kind_in_view_gets_no_search_hint(hub: Hub) -> None:
    """``view='provenance'``: provenance has no search, so the refusal
    must not recommend ``search(kind='provenance')``."""
    from precis.protocol import KindSpec

    class _GetOnlyProvenance:
        spec = KindSpec(
            kind="provenance",
            title="Provenance fixture",
            description="get-only test fixture",
            supports_get=True,
        )

    hub.register_handler("provenance", _GetOnlyProvenance())
    handler = GripeHandler(hub=hub)
    with pytest.raises(Unsupported) as exc:
        handler.get(id=_gripe(handler), view="provenance")
    nxt = str(exc.value.next)
    assert 'search {"t": "provenance"' not in nxt
    assert 'get {"path": "provenance/get"' in nxt


def test_unregistered_kind_in_view_is_reported_unavailable(hub: Hub) -> None:
    """Review td819547: the handle registry knows 'provenance' even when
    boot dropped the kind (missing optional dep, failed plugin import), so
    with no handler registered the refusal must report the kind
    unavailable — not point at a search that dead-ends on dispatch."""
    handler = GripeHandler(hub=hub)
    with pytest.raises(Unsupported) as exc:
        handler.get(id=_gripe(handler), view="provenance")
    nxt = str(exc.value.next)
    assert 'search {"t": "provenance"' not in nxt
    assert 'get {"path": "provenance/get"' not in nxt
    assert "kind='provenance' is not available in this build" in nxt


def test_unavailable_kind_hint_carries_the_boot_reason(hub: Hub) -> None:
    """A dark kind's hint names the boot verdict's reason when the hub
    recorded one (``loadabilities``), matching the dispatch refusal."""
    from precis.kind_gate import Loadability

    hub.loadabilities["provenance"] = Loadability(
        kind="provenance", loaded=False, reason="optional dep not installed"
    )
    handler = GripeHandler(hub=hub)
    with pytest.raises(Unsupported) as exc:
        handler.get(id=_gripe(handler), view="provenance")
    nxt = str(exc.value.next)
    assert (
        "kind='provenance' is not available in this build (optional dep not installed)"
        in nxt
    )
    assert 'search {"t": "provenance"' not in nxt
