"""gr334695: a caller kwarg that lands in a handler verb method's bare
``**_kw`` catch-all — instead of an explicit parameter, or a parameter
forwarded to it via the cooperative-inheritance ``super().<verb>(...,
**_kw)`` chain — must raise, not silently vanish.

Three prod incidents motivated the dispatch-boundary strictness gate
(:func:`precis.runtime.dispatch._handler_accepted_kwargs`,
:meth:`precis.runtime.dispatch.DispatchMixin._invoke_handler`):
``TodoHandler.put`` swallowing ``executor=``/``job_type=``/``params=``
(gr333433), ``DraftHandler.edit`` swallowing ``mode=``/``where=`` (data
loss, gr334153), and the original gripe report. Both of those specific
handler signatures are already fixed (they now declare the kwargs
explicitly) — the regression coverage here pins the *general* boundary
gate: a representative still-unrecognized kwarg on a plain handler
raises the new ``BadInput``, the two fixed paths keep working through
the actual dispatch boundary, and a deliberately-tolerant handler
(``@tolerates_extra_kwargs``) is unaffected.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from precis.dispatch import Hub
from precis.protocol import Handler, KindSpec
from precis.response import Response
from precis.runtime import PrecisRuntime
from precis.store import Store
from tests.test_random import _seed_oracle_with_embeddings


def test_mro_forwarding_accepted_kwargs_unions_the_forwarding_chain() -> None:
    """:func:`_handler_accepted_kwargs` must union in an ancestor's own
    explicit params only when the resolved override actually forwards
    its catch-all — not blindly for every class in the MRO. Pins both
    directions: a forwarding override (``FindingHandler.get`` →
    ``super().get()``) picks up ``NumericRefHandler.get``'s params, while
    a non-forwarding override (``CitationHandler.put``, which never
    calls ``super().put()``) does NOT pick up unrelated
    ``NumericRefHandler.put`` params like ``auto_refresh_days``."""
    from precis.handlers.citation import CitationHandler
    from precis.handlers.finding import FindingHandler
    from precis.handlers.todo import TodoHandler
    from precis.runtime.dispatch import _handler_accepted_kwargs

    citation_put = _handler_accepted_kwargs(CitationHandler, "put")
    assert "source_handle" in citation_put
    assert "auto_refresh_days" not in citation_put

    finding_get = _handler_accepted_kwargs(FindingHandler, "get")
    assert {"id", "view", "q"} <= finding_get

    todo_put = _handler_accepted_kwargs(TodoHandler, "put")
    assert {"executor", "job_type", "params", "text"} <= todo_put


def test_unrecognized_top_level_kwarg_raises_bad_input(
    runtime_with_store: PrecisRuntime,
) -> None:
    """A kwarg that's on no explicit parameter anywhere in
    ``CitationHandler``'s own (non-forwarding) ``put`` signature raises,
    naming the accepted kwargs — it must not vanish into ``**_kw``."""
    out = runtime_with_store.dispatch(
        "put",
        {
            "kind": "citation",
            "source_handle": "pa1~1",
            "not_a_real_citation_kwarg": "should raise",
        },
    )
    assert "[error:BadInput]" in out
    assert "not_a_real_citation_kwarg" in out
    assert "does not accept" in out
    # The accepted-kwargs list is surfaced so the caller can self-correct.
    assert "source_handle" in out


def test_todo_put_executor_job_type_params_still_reach_meta(
    runtime_with_store: PrecisRuntime,
    store,
) -> None:
    """gr333433 fixed path, pinned at the actual dispatch boundary (not
    just ``TodoHandler.put`` called directly): the strictness gate must
    recognize these as explicit ``TodoHandler.put`` params, not reject
    them as unknown."""
    out = runtime_with_store.dispatch(
        "put",
        {
            "kind": "todo",
            "text": "run the sandbox smoke check",
            "executor": "claude_inproc",
            "job_type": "plan_tick",
            "params": {"model": "sonnet"},
        },
    )
    assert "[error:" not in out, out
    m = re.search(r'"id": (\d+)', out)
    assert m is not None, out
    ref = store.get_ref(kind="todo", id=int(m.group(1)))
    assert ref is not None
    assert ref.meta.get("executor") == "claude_inproc"
    assert ref.meta.get("job_type") == "plan_tick"
    assert ref.meta.get("params") == {"model": "sonnet"}


def test_draft_edit_mode_insert_where_still_reach_the_handler(
    runtime_with_store: PrecisRuntime,
    store,
) -> None:
    """gr334153 fixed path, pinned at the actual dispatch boundary: the
    strictness gate must recognize ``mode=``/``where=`` as
    ``DraftHandler.edit``'s own explicit params, not reject them (or —
    worse — let them fall through to a stale-behaviour catch-all)."""
    proj_out = runtime_with_store.dispatch("put", {"kind": "todo", "text": "proj"})
    proj_id = int(re.search(r'"id": (\d+)', proj_out).group(1))  # type: ignore[union-attr]

    draft_out = runtime_with_store.dispatch(
        "put",
        {
            "kind": "draft",
            "id": "gr334695-strictness-draft",
            "title": "Draft Title",
            "project": proj_id,
        },
    )
    assert "[error:" not in draft_out, draft_out

    anchor = "The classification remains unresolved."
    chunk_out = runtime_with_store.dispatch(
        "put",
        {
            "kind": "draft",
            "id": "gr334695-strictness-draft",
            "chunk_kind": "paragraph",
            "text": anchor,
            "at": {"last": True},
        },
    )
    assert "[error:" not in chunk_out, chunk_out
    dc = re.search(r"\bdc\d+\b", chunk_out)
    assert dc is not None, chunk_out

    edit_out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "draft",
            "id": dc.group(0),
            "mode": "insert",
            "find": anchor,
            "text": " A new sentence.",
            "where": "after",
        },
    )
    assert "[error:" not in edit_out, edit_out

    chunk = store.drafts.get_draft_chunk(dc.group(0))
    assert chunk is not None
    assert anchor in chunk.text
    assert "A new sentence." in chunk.text


def test_search_scope_refusal_names_accepting_kinds(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr632147: the slim search schema advertises ``scope=`` on every
    kind, but it is the one-ref find-in-ref read and only some searches
    implement it — a kind without it refuses and the refusal must name
    the kinds that accept it, not just list the refusing kind's own
    accepted kwargs."""
    out = runtime_with_store.dispatch(
        "search",
        {"kind": "gripe", "q": "x", "scope": "gr1"},
    )
    assert "[error:BadInput]" in out
    assert "does not accept ['scope']" in out
    assert "kinds accepting scope=:" in out
    takers = out.split("kinds accepting scope=: ", 1)[1].partition(";")[0]
    assert "paper" in takers.split(", ")
    # gr817804: todo gained scope= (the td-handle subtree read) — the
    # live-computed takers hint names it.
    assert "todo" in takers.split(", ")
    assert "skill" in out
    # gr729755: scope= is not a typo of chunk_scope= (a title/body filter
    # that never scopes to a ref) — no corrected call may suggest it.
    assert "chunk_scope" not in out.split("kinds accepting scope=")[0]
    assert '"chunk_scope"' not in out


def test_link_note_refusal_names_takers_without_invalid_workaround(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr676754: unsupported note= names takers without a second bad call."""
    out = runtime_with_store.dispatch(
        "link",
        {"kind": "cad", "id": "example", "target": "fi1", "note": "reviewed"},
    )
    assert "does not accept ['note']" in out
    assert "kinds accepting note=: " in out
    takers = out.split("kinds accepting note=: ", 1)[1].partition(";")[0].split(", ")
    assert "finding" in takers
    assert "todo" in takers
    assert "folder" not in takers
    assert "meta={'note':" not in out


def test_link_reason_refusal_names_takers_for_this_call_shape(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr753970: an unsupported reason= on link names the kinds whose
    link really takes it — the ``merge_link_reason`` overrides (with
    ``PaperHandler.link`` covering cfp and datasheet by inheritance)
    plus the ``link_meta``-gated base kinds — computed live like the
    note= hint, not from signature membership alone (the base declares
    ``reason`` but refuses it at runtime when ``link_meta`` is
    False)."""
    out = runtime_with_store.dispatch(
        "link",
        {"kind": "cad", "id": "example", "target": "fi1", "reason": "why"},
    )
    assert "does not accept ['reason']" in out
    assert "kinds accepting reason=:" in out
    takers = out.split("kinds accepting reason=: ", 1)[1].partition(";")[0]
    assert takers.split(", ") == [
        "cfp",
        "checklist",
        "datasheet",
        "finding",
        "gripe",
        "memory",
        "paper",
        "quest",
        "taxon",
        "todo",
    ]


def test_link_reason_hint_suppressed_where_reason_never_applies(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr753970: rel='parent' (a virtual placement edge with no meta to
    carry a reason), mode='remove' (``merge_link_reason`` is add-only)
    and a fan-in id refuse reason= on every kind — naming takers there
    would point at kinds the call still can't use, so the hint stays
    silent."""
    base = {"kind": "cad", "id": "example", "target": "fi1", "reason": "why"}
    for extra in ({"rel": "parent"}, {"mode": "remove"}, {"id": ["a", "b"]}):
        out = runtime_with_store.dispatch("link", {**base, **extra})
        assert "does not accept ['reason']" in out
        assert "kinds accepting reason=" not in out


def test_link_note_refusal_on_memory_points_to_reason(
    runtime_with_store: PrecisRuntime,
) -> None:
    """callerr:d1aeb3626a6e68cf: memory links spell the edge's why reason=."""
    out = runtime_with_store.dispatch(
        "link",
        {
            "kind": "memory",
            "id": 1,
            "target": "memory:2",
            "mode": "add",
            "rel": "related-to",
            "note": "why",
        },
    )
    assert "does not accept ['note']" in out
    assert "on memory the edge's why is reason=" in out


def test_link_note_refusal_on_considered_names_required_fields(
    runtime_with_store: PrecisRuntime,
) -> None:
    out = runtime_with_store.dispatch(
        "link",
        {
            "kind": "memory",
            "id": 1,
            "target": "memory:2",
            "rel": "considered",
            "note": "why",
        },
    )
    assert "does not accept ['note']" in out
    assert "meta.verdict, meta.depth and meta.reason" in out
    assert "requires a substantive reason=" not in out
    assert "the edge's why is reason=" not in out


@pytest.mark.parametrize(
    "extra",
    [{"mode": "remove"}, {"id": [1, 3]}],
    ids=["removal", "id-list"],
)
def test_link_note_refusal_on_memory_omits_reason_hint_when_unusable(
    runtime_with_store: PrecisRuntime, extra: dict[str, object]
) -> None:
    call: dict[str, object] = {
        "kind": "memory",
        "id": 1,
        "target": "memory:2",
        "mode": "add",
        "rel": "related-to",
        "note": "why",
    }
    call.update(extra)
    out = runtime_with_store.dispatch("link", call)
    assert "does not accept ['note']" in out
    assert "is reason=" not in out


@pytest.mark.parametrize("kind", ["gripe", "paper", "checklist"])
def test_link_note_refusal_on_reason_kind_points_to_reason(
    runtime_with_store: PrecisRuntime, kind: str
) -> None:
    """The hint follows the kinds whose link applies ``reason=`` —
    ``link_meta`` kinds via the shared base link (gripe, quest) and
    overrides that merge it themselves (paper, taxon, checklist,
    memory)."""
    out = runtime_with_store.dispatch(
        "link",
        {"kind": kind, "id": 1, "target": "me1", "note": "why"},
    )
    assert "does not accept ['note']" in out
    assert f"on {kind} the edge's why is reason=" in out


@pytest.mark.parametrize("kind", ["citation", "alert", "folder"])
def test_link_note_refusal_on_reason_optout_kind_omits_reason_hint(
    runtime_with_store: PrecisRuntime, kind: str
) -> None:
    """td753606 review: the base ``NumericRefHandler.link`` declares
    ``reason`` on every numeric-ref kind's signature but applies it only
    on ``link_meta`` kinds — citation/alert inherit it outright and
    folder forwards ``**_kw`` to it, so on those kinds a ``reason=``
    retry is refused again. The hint must follow the behavioural check,
    not the signature."""
    out = runtime_with_store.dispatch(
        "link",
        {"kind": kind, "id": 1, "target": "me1", "note": "why"},
    )
    assert "does not accept ['note']" in out
    assert "is reason=" not in out


def test_link_note_refusal_on_todo_parent_edge_omits_reason_hint(
    runtime_with_store: PrecisRuntime,
) -> None:
    """td753606 review: ``rel='parent'`` is todo's reserved virtual move
    — no ``links`` row exists to hold meta, so a single-id add still
    refuses ``reason=`` and the hint must not name it."""
    out = runtime_with_store.dispatch(
        "link",
        {
            "kind": "todo",
            "id": 1,
            "target": "td2",
            "rel": "parent",
            "note": "why",
        },
    )
    assert "edge is virtual" in out
    assert "is reason=" not in out


def test_tolerant_handler_ignores_unrecognized_extras(
    runtime_with_store: PrecisRuntime, store: Store, hub: Hub
) -> None:
    """``RandomHandler.get`` is explicitly opted out
    (``@tolerates_extra_kwargs``) — an unrecognized top-level kwarg must
    still be silently ignored, exactly as before the gate existed."""
    _seed_oracle_with_embeddings(store, hub, "extras", ["only block"])
    out = runtime_with_store.dispatch(
        "get",
        {
            "kind": "random",
            "some_unrelated_kwarg_nobody_declared": True,
        },
    )
    assert "[error:" not in out, out
    assert "`oracle:extras~0`" in out


def test_patent_and_edgar_put_stubs_are_marked_tolerant() -> None:
    """``PatentHandler.put``/``EdgarHandler.put`` always reject the call
    regardless of kwargs (the kind is read-only) — both are opted out of
    the strictness gate via ``@tolerates_extra_kwargs`` so a bogus kwarg
    can never preempt their domain-specific "read-only" message with a
    generic "unrecognized kwarg" ``BadInput`` instead. Checked directly
    against the marker (rather than through a live ``dispatch()`` call)
    because both kinds gate on optional third-party credentials that
    aren't configured in the test environment — that gate fires in
    ``_resolve_handler``, before ``_invoke_handler`` ever runs, so it
    can't exercise this decision anyway."""
    from precis.handlers.edgar import EdgarHandler
    from precis.handlers.patent import PatentHandler
    from precis.protocol import TOLERATES_EXTRA_KWARGS_ATTR

    assert getattr(PatentHandler.put, TOLERATES_EXTRA_KWARGS_ATTR, False) is True
    assert getattr(EdgarHandler.put, TOLERATES_EXTRA_KWARGS_ATTR, False) is True


# ── gr676945: the args= key gate must be MRO-aware, like the top-level ──
# strictness gate (gr593341). The numeric-ref overrides forward their
# ``**_kw`` to ``NumericRefHandler.search``, which declares id_min=/id_max=
# — the list footer advertises ``args={'id_min': N, 'id_max': M}`` — so an
# own-signature-only check refused it on memory, job, finding and quest.


class _RangeSearchBase:
    """Stand-in for ``NumericRefHandler``: declares the range bounds."""

    def search(
        self,
        q: str | None = None,
        *,
        id_min: int | None = None,
        id_max: int | None = None,
        **_ignored: Any,
    ) -> Response:
        return Response(body=f"stub search id_min={id_min} id_max={id_max}")


class _ForwardingRangeStub(_RangeSearchBase, Handler):
    """A ``search`` override declaring nothing, forwarding ``**_kw`` up
    the chain — the cooperative-inheritance shape the gate must see
    through. ``_RangeSearchBase`` precedes ``Handler`` in the MRO so the
    accepted-kwargs walk reaches the declaring base before ``Handler``'s
    own (non-forwarding) ``search`` dead-end."""

    spec = KindSpec(
        kind="range-stub",
        title="Range stub",
        description="gr676945 args= key gate fixture",
        supports_search=True,
    )

    def search(self, q: str | None = None, **_kw: Any) -> Response:
        return super().search(q, **_kw)


def test_forwarded_kwarg_accepted_in_args(
    runtime_with_store: PrecisRuntime,
) -> None:
    """An args= key that no layer's own signature names but a base up the
    forwarding chain declares (id_min) passes the args= key gate and
    reaches the handler; a key no layer accepts still refuses the same
    way."""
    stub = _ForwardingRangeStub()
    stub._register_with(runtime_with_store.hub)

    ok = runtime_with_store.dispatch(
        "search", {"kind": "range-stub", "__extras__": {"id_min": 1}}
    )
    assert "[error" not in ok, ok
    assert "id_min=1" in ok

    bad = runtime_with_store.dispatch(
        "search", {"kind": "range-stub", "__extras__": {"bogus": 1}}
    )
    assert "[error:BadInput]" in bad
    assert "'bogus'" in bad
