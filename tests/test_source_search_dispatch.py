"""``search`` source-search wiring through the runtime dispatcher.

The store engine is pinned in ``test_search_across_kinds.py``; here we
exercise the dispatch interception: a ``sort=`` / ``since=`` / ``until=``
search routes to :meth:`PrecisRuntime._dispatch_source_search` (the
cross-kind chunk primitive) rather than the per-handler fan-out, resolves
the kind set, and renders. End to end through ``runtime.dispatch``.
"""

from __future__ import annotations

from typing import Any

import pytest

from precis.config import PrecisConfig
from precis.dispatch import boot
from precis.embedder import MockEmbedder
from precis.runtime import PrecisRuntime
from precis.store import ChunkInsert, Store
from precis.utils import handle_registry


def _seed(rt: PrecisRuntime, kind: str, slug: str, title: str, text: str) -> int:
    store = rt.hub.store
    assert store is not None
    ref = store.insert_ref(kind=kind, slug=slug, title=title)
    emb = rt.hub.embedder
    vec = emb.embed_one(text) if emb is not None else None
    store.chunks.insert_chunks(ref.id, [ChunkInsert(ord=0, text=text, embedding=vec)])
    return ref.id


def test_sort_recency_routes_and_returns_hits(
    runtime_with_store: PrecisRuntime,
) -> None:
    rt = runtime_with_store
    _seed(
        rt, "paper", "src-a", "Alpha study", "spintronic magnon transport in insulators"
    )
    _seed(rt, "web", "src-b", "Beta note", "spintronic magnon transport review")

    out = rt.dispatch(
        "search",
        {"kind": "paper,web", "q": "spintronic magnon transport", "sort": "recency"},
    )
    # Both kinds' refs surface through the single cross-kind primitive.
    assert "Alpha study" in out
    assert "Beta note" in out


def test_recency_render_shows_total_and_per_kind_breakdown(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr503440: the recency-ordered source search reports the "N of K"
    total and per-kind breakdown — the over-fetched pool made a bare
    "# N matches" hide how much further the query reaches."""
    rt = runtime_with_store
    _seed(
        rt, "paper", "tot-a", "Alpha study", "spintronic magnon transport in insulators"
    )
    _seed(rt, "web", "tot-b", "Beta note", "spintronic magnon transport review")

    out = rt.dispatch(
        "search",
        {
            "kind": "paper,web",
            "q": "spintronic magnon transport",
            "sort": "recency",
        },
    )
    assert "2 total · paper: 1, web: 1" in out


def test_since_far_future_yields_empty(runtime_with_store: PrecisRuntime) -> None:
    rt = runtime_with_store
    _seed(rt, "paper", "src-c", "Gamma", "topological insulator surface states")

    out = rt.dispatch(
        "search",
        {"kind": "paper", "q": "topological insulator", "since": "2999-01-01"},
    )
    assert "no matches" in out.lower()


def test_bad_since_surfaces_error(runtime_with_store: PrecisRuntime) -> None:
    rt = runtime_with_store
    body, is_error = rt.dispatch_with_status(
        "search",
        {"kind": "paper", "q": "anything", "since": "not-a-date"},
    )
    assert is_error
    assert "since=" in body


def test_source_search_marks_non_production_embedder(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr249198: the sort=/since=/until= source-search primitive runs
    the semantic leg against the fixture's ``MockEmbedder`` — which
    never raises, so the existing degrade-to-lexical path never fires
    even though the vector is deterministic noise. The envelope must
    say so.
    """
    rt = runtime_with_store
    _seed(rt, "paper", "src-d", "Delta study", "quantum spin liquid frustration")
    out = rt.dispatch(
        "search",
        {"kind": "paper", "q": "quantum spin liquid", "sort": "recency"},
    )
    assert "non-production" in out
    assert "mock" in out


def test_since_composes_with_exclude(runtime_with_store: PrecisRuntime) -> None:
    """gr608576: a creation-date bound no longer refuses ``exclude=`` —
    the slug resolves into the same ref-id channel ``uncited=`` uses."""
    rt = runtime_with_store
    _seed(rt, "paper", "excl-keep", "Keep study", "spintronic magnon transport alpha")
    _seed(rt, "paper", "excl-drop", "Drop study", "spintronic magnon transport beta")

    out = rt.dispatch(
        "search",
        {
            "kind": "paper",
            "q": "spintronic magnon transport",
            "since": "2020-01-01",
            "exclude": ["excl-drop"],
        },
    )
    assert "Keep study" in out
    assert "Drop study" not in out


def test_since_composes_with_broad_legs(runtime_with_store: PrecisRuntime) -> None:
    """gr608576: ``queries=``/``answers=`` fuse extra legs on the
    source-search path instead of being refused."""
    rt = runtime_with_store
    _seed(rt, "paper", "broad-a", "Broad Alpha", "spintronic magnon transport alpha")

    out = rt.dispatch(
        "search",
        {
            "kind": "paper",
            "q": "spintronic magnon",
            "since": "2020-01-01",
            "queries": ["magnon transport study"],
            "answers": ["a passage about magnon transport"],
        },
    )
    assert "Broad Alpha" in out


def test_queries_alone_promotes_first_phrasing_to_q(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr799613: ``queries=`` with no ``q=`` on the source-search path
    promotes its first phrasing to the q leg — the same equivalence
    ``PaperHandler.search`` applies; ``q`` is leg 0 either way. The
    rest fuse behind it instead of dying on "requires q="."""
    rt = runtime_with_store
    _seed(rt, "paper", "qonly-a", "Qonly study", "spintronic magnon transport qonly")

    out = rt.dispatch(
        "search",
        {
            "kind": "paper",
            "since": "2020-01-01",
            "queries": ["spintronic magnon transport", "magnon qonly study"],
        },
    )
    assert "Qonly study" in out
    assert "requires q=" not in out


def test_queries_alone_non_paper_keeps_queryless_refusal(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr799613 review: the bare-``queries=`` promotion is scoped to
    the single-kind paper call — a dated ``queries=``-only search on
    another kind, or a mixed kind set, keeps the queryless refusal
    rather than silently ranking."""
    rt = runtime_with_store

    for kind in ("finding", "paper,finding"):
        body, is_error = rt.dispatch_with_status(
            "search",
            {
                "kind": kind,
                "since": "2020-01-01",
                "queries": ["spintronic magnon transport"],
            },
        )
        assert is_error, (kind, body)
        assert "requires q=" in body


def test_queries_alone_deduped_comma_list_keeps_refusal(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr799613 review: ``kind='paper,paper'`` dedupes to ``['paper']``
    during cross-kind resolution — but it was not an explicit
    single-paper request, so the bare-``queries=`` promotion stays off
    and the queryless refusal stands."""
    rt = runtime_with_store
    body, is_error = rt.dispatch_with_status(
        "search",
        {
            "kind": "paper,paper",
            "since": "2020-01-01",
            "queries": ["spintronic magnon transport"],
        },
    )
    assert is_error, body
    assert "requires q=" in body


def test_queries_alone_paper_kind_code_still_promotes(
    runtime_with_store: PrecisRuntime,
) -> None:
    """``kind='pa'`` code-expands to ``paper`` — still an explicit
    single-paper request, so the promotion fires."""
    rt = runtime_with_store
    _seed(rt, "paper", "pa-code", "Pa code study", "spintronic magnon pacode")

    out = rt.dispatch(
        "search",
        {
            "kind": "pa",
            "since": "2020-01-01",
            "queries": ["spintronic magnon pacode"],
        },
    )
    assert "Pa code study" in out
    assert "requires q=" not in out


def test_queries_cap_counts_raw_list_before_blank_drop(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr799613 review: the leg cap binds the caller's raw list —
    nine entries with a blank member still refuse; dropping the blank
    first would smuggle the ninth leg in under the cap."""
    rt = runtime_with_store
    body, is_error = rt.dispatch_with_status(
        "search",
        {
            "kind": "paper",
            "since": "2020-01-01",
            "__extras__": {"queries": ["", *(f"variant {i}" for i in range(8))]},
        },
    )
    assert is_error, body
    assert "max 8" in body


def test_queries_cap_counts_all_blank_raw_list(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr799613 review: the raw cap binds what the caller passed, not
    what survives blank-dropping — nine blank entries on the dated
    route refuse "max 8" too. The promotion used to return on the empty
    usable-leg list before it ever counted, so a list padded with
    nothing but blanks slipped the bound entirely."""
    rt = runtime_with_store
    body, is_error = rt.dispatch_with_status(
        "search",
        {
            "kind": "paper",
            "since": "2020-01-01",
            "__extras__": {"queries": [""] * 9},
        },
    )
    assert is_error, body
    assert "max 8" in body


def test_queries_alone_good_true_keeps_refusal(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr799613 review: ``good=True`` is the async deep-search campaign
    submit, not a ranked search — precis-search-help limits the
    bare-``queries=`` promotion to ranked search. Dispatch declines the
    promotion on a campaign submit (top-level and nested
    ``args={'good': True}``), the handler sites stand down, and the call
    keeps the campaign's own "requires q=" refusal instead of minting a
    coordinator job off a promoted leg."""
    rt = runtime_with_store

    body, is_error = rt.dispatch_with_status(
        "search",
        {"kind": "paper", "good": True, "queries": _QONLY},
    )
    assert is_error, body
    assert "requires q=" in body

    body, is_error = rt.dispatch_with_status(
        "search",
        {"kind": "paper", "queries": _QONLY, "__extras__": {"good": True}},
    )
    assert is_error, body
    assert "requires q=" in body


@pytest.mark.parametrize("view", ["status", "ingest"])
@pytest.mark.parametrize("scoped", [False, True])
def test_paper_diagnostic_view_refuses_queries(
    runtime_with_store: PrecisRuntime, view: str, scoped: bool
) -> None:
    rt = runtime_with_store
    call: dict[str, Any] = {
        "kind": "paper",
        "view": view,
        "queries": ["nitrate ammonia"],
    }
    if scoped:
        store = rt.hub.store
        assert store is not None
        taxon = store.insert_ref(kind="taxon", slug=None, title="diagnostic scope")
        call["under"] = f"taxon:{taxon.id}"

    body, is_error = rt.dispatch_with_status("search", call)
    assert is_error, body
    assert f"queries= cannot filter paper search view={view!r}" in body


def test_queries_alone_plan_view_refuses_both_lengths(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr799613 review: ``view='plan'`` renders the route the call would
    take and runs no ranking — dispatch must not promote a bare
    ``queries=`` there: with promotion a one-entry list became ``q=``
    while a two-entry list rode as a filter, so the same shape rendered
    two ways by leg count. The promotion declines for ``view='plan'``
    and the plan renderer refuses the queries-only shape for both list
    lengths."""
    rt = runtime_with_store

    for queries in (
        ["spintronic magnon plan"],
        ["spintronic magnon plan", "magnon route plan"],
    ):
        body, is_error = rt.dispatch_with_status(
            "search",
            {"kind": "paper", "view": "plan", "queries": queries},
        )
        assert is_error, (queries, body)
        assert "queries=-only" in body


def test_under_listing_refuses_leftover_ranking_args(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr799613 review: a taxon ``under=`` listing without ``q=`` refuses
    the ranking flags it cannot apply rather than silently dropping
    them — but only when they carry something to drop: a real
    ``good=True`` submit, a nonempty ``answers=`` passage list, and a
    ``queries=`` list with at least one usable leg on a shape that
    declined the promotion (``good=True`` here — a bare list on the
    plain call promotes its phrasing to ``q=`` upstream and ranks inside
    the scope, the table's ``under-scoped`` row). No-op values keep the
    newest-first listing: ``good=False``, and empty / all-blank /
    all-``'*'`` leg lists, which fuse nothing anywhere."""
    rt = runtime_with_store
    member = _seed(rt, "paper", "und-a", "Under study", "spintronic magnon under scope")
    store = rt.hub.store
    assert store is not None
    taxon = store.insert_ref(kind="taxon", slug=None, title="under afm")
    store.add_link(src_ref_id=member, dst_ref_id=taxon.id, relation="instance-of")
    under = f"taxon:{taxon.id}"

    for key, value in (
        ("answers", ["a passage about magnons"]),
        ("good", True),
        ("queries", ["a usable phrasing"]),
    ):
        body, is_error = rt.dispatch_with_status(
            "search",
            {"kind": "paper", "under": under, key: value, "good": True}
            if key == "queries"
            else {"kind": "paper", "under": under, key: value},
        )
        assert is_error, (key, value, body)
        assert f"{key}=" in body, (key, value, body)
        assert "newest first" not in body, (key, value, body)

    for key, value in (
        ("queries", []),
        ("queries", ["*"]),
        ("queries", ["", "   "]),
        ("answers", []),
        ("good", False),
    ):
        body, is_error = rt.dispatch_with_status(
            "search",
            {"kind": "paper", "under": under, key: value},
        )
        assert not is_error, (key, value, body)
        assert "newest first" in body, (key, value, body)


def test_queries_cap_normalized_for_explicit_q(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr799613 review: with an explicit ``q=`` the ``queries=`` cap
    keeps this path's normalization — ``_str_list`` drops the blank
    first, so eight usable rephrasings padded with one empty entry
    still run (the raw-list count refused a dated call that always
    worked). Nine usable entries still refuse."""
    rt = runtime_with_store
    _seed(rt, "paper", "qcap-a", "Qcap study", "spintronic magnon transport qcap")

    body, is_error = rt.dispatch_with_status(
        "search",
        {
            "kind": "paper",
            "q": "spintronic magnon",
            "since": "2020-01-01",
            "__extras__": {"queries": ["", *(f"variant {i}" for i in range(8))]},
        },
    )
    assert not is_error, body

    body, is_error = rt.dispatch_with_status(
        "search",
        {
            "kind": "paper",
            "q": "spintronic magnon",
            "since": "2020-01-01",
            "__extras__": {"queries": [f"variant {i}" for i in range(9)]},
        },
    )
    assert is_error, body
    assert "max 8" in body


def test_answers_cap_counts_normalized_list(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr799613 review: ``answers=`` keeps this path's normalization —
    ``_str_list`` drops blanks before the cap, so eight usable HyDE
    passages plus one blank still run (the raw-list count refused a
    call that always worked). Nine usable passages still refuse."""
    rt = runtime_with_store
    _seed(rt, "paper", "ans-a", "Answers study", "spintronic magnon transport ans")

    out = rt.dispatch(
        "search",
        {
            "kind": "paper",
            "q": "spintronic magnon",
            "since": "2020-01-01",
            "answers": ["", *(f"passage {i}" for i in range(8))],
        },
    )
    assert "Answers study" in out
    assert "max 8" not in out

    body, is_error = rt.dispatch_with_status(
        "search",
        {
            "kind": "paper",
            "q": "spintronic magnon",
            "since": "2020-01-01",
            "answers": [f"passage {i}" for i in range(9)],
        },
    )
    assert is_error, body
    assert "max 8" in body


def test_since_knobs_work_nested_in_args(runtime_with_store: PrecisRuntime) -> None:
    """gr608576: the knobs callers learned as ``args={…}`` on paper
    search hoist onto the source-search path rather than refusing."""
    rt = runtime_with_store
    _seed(rt, "paper", "nest-keep", "Nested Keep", "spintronic magnon transport nest")
    _seed(rt, "paper", "nest-drop", "Nested Drop", "spintronic magnon transport nest")

    out = rt.dispatch(
        "search",
        {
            "kind": "paper",
            "q": "spintronic magnon transport",
            "since": "2020-01-01",
            "__extras__": {
                "exclude": ["nest-drop"],
                "queries": ["magnon transport nested"],
                "view": "index",
            },
        },
    )
    assert "Nested Keep" in out
    assert "Nested Drop" not in out


def test_source_search_pages(runtime_with_store: PrecisRuntime) -> None:
    """gr608576: ``page=`` walks the fused per-ref list and the response
    advertises the working ``args={'page': N+1}`` continuation
    (gr608577 — the spelling that survives the MCP boundary)."""
    rt = runtime_with_store
    for i in range(3):
        _seed(rt, "paper", f"pg-{i}", f"Page study {i}", "spintronic magnon paging")

    out = rt.dispatch(
        "search",
        {
            "kind": "paper",
            "q": "spintronic magnon paging",
            "since": "2020-01-01",
            "page_size": 2,
        },
    )
    assert "Page study" in out
    assert "args={'since': '2020-01-01', 'page': 2}" in out

    page2 = rt.dispatch(
        "search",
        {
            "kind": "paper",
            "q": "spintronic magnon paging",
            "since": "2020-01-01",
            "page_size": 2,
            "page": 2,
        },
    )
    assert "Page study" in page2


def test_source_search_pages_past_pool_dominating_ref(
    runtime_with_store: PrecisRuntime,
) -> None:
    """td609888: the fused pool caps *chunks* before refs collapse — one
    ref with 80+ matching chunks must not hide the other refs or
    suppress the ``page=N+1`` continuation hint."""
    rt = runtime_with_store
    store = rt.hub.store
    assert store is not None
    dom = store.insert_ref(kind="paper", slug="pg-dom", title="Dominant study")
    store.chunks.insert_chunks(
        dom.id,
        [
            ChunkInsert(ord=i, text="magnon caloritronics " * 6, embedding=None)
            for i in range(85)
        ],
    )
    _seed(rt, "paper", "pg-tail-a", "Tail alpha", "magnon caloritronics tail alpha")
    _seed(rt, "paper", "pg-tail-b", "Tail beta", "magnon caloritronics tail beta")

    args = {
        "kind": "paper",
        "q": "magnon caloritronics",
        "since": "2020-01-01",
        "mode": "lexical",
        "page_size": 2,
    }
    out = rt.dispatch("search", dict(args))
    assert "args={'since': '2020-01-01', 'page': 2}" in out
    page2 = rt.dispatch("search", {**args, "page": 2})
    seen = out + page2
    for title in ("Dominant study", "Tail alpha", "Tail beta"):
        assert title in seen
    # Three refs over two rows a page: the probe must not over-promise.
    assert "'page': 3" not in page2


def test_source_search_pin_counts_against_page(
    runtime_with_store: PrecisRuntime,
) -> None:
    """td609888: the pinned identity card is a page row, not a freebie —
    the fused row it displaces on page 1 must still be reachable on a
    later page (the page-2 offset accounts for the pinned row)."""
    rt = runtime_with_store
    store = rt.hub.store
    assert store is not None
    pin_ref = store.insert_ref(kind="paper", slug="pin-target", title="Pinned study")
    handle = handle_registry.format_handle("paper", pin_ref.id)
    for slug in ("pin-a", "pin-b", "pin-c"):
        _seed(rt, "paper", slug, f"Study {slug}", f"cites {handle} on magnon pinning")

    args = {
        "kind": "paper",
        "q": handle,
        "since": "2020-01-01",
        "mode": "lexical",
        "page_size": 2,
    }
    out = rt.dispatch("search", dict(args))
    # Page 1 leads with the pinned card plus one fetched row (top_k=2).
    assert "Pinned study" in out
    assert "args={'since': '2020-01-01', 'page': 2}" in out
    page2 = rt.dispatch("search", {**args, "page": 2})
    seen = out + page2
    # All three fetched refs surface across the two pages — the row the
    # pin displaced on page 1 is not skipped by the page-2 offset.
    for slug in ("pin-a", "pin-b", "pin-c"):
        assert f"Study {slug}" in seen


def test_source_search_bad_page_refuses(runtime_with_store: PrecisRuntime) -> None:
    rt = runtime_with_store
    body, is_error = rt.dispatch_with_status(
        "search",
        {"kind": "paper", "q": "anything", "since": "2020-01-01", "page": 0},
    )
    assert is_error
    assert "page=" in body


def test_source_search_exclude_dead_handle_warns(
    runtime_with_store: PrecisRuntime,
) -> None:
    """A named handle that resolves nowhere is reported, not silently
    skipped (same ``⚠ exclude=`` contract as the paper path)."""
    rt = runtime_with_store
    _seed(rt, "paper", "dead-a", "Dead study", "spintronic magnon deadhandle")

    out = rt.dispatch(
        "search",
        {
            "kind": "paper",
            "q": "spintronic magnon deadhandle",
            "since": "2020-01-01",
            "exclude": ["pa999999"],
        },
    )
    assert "Dead study" in out
    assert "⚠ exclude=" in out


def test_source_search_still_refuses_unknown_view(
    runtime_with_store: PrecisRuntime,
) -> None:
    """``view='index'``/``'ids'`` are no-op aliases; any other view the
    path can't render is still refused."""
    rt = runtime_with_store
    _seed(rt, "paper", "view-a", "View study", "spintronic magnon viewcheck")

    out = rt.dispatch(
        "search",
        {
            "kind": "paper",
            "q": "spintronic magnon viewcheck",
            "since": "2020-01-01",
            "view": "index",
        },
    )
    assert "View study" in out

    body, is_error = rt.dispatch_with_status(
        "search",
        {
            "kind": "paper",
            "q": "spintronic magnon viewcheck",
            "since": "2020-01-01",
            "view": "bogus",
        },
    )
    assert is_error
    assert "not applied" in body


def test_source_search_no_marker_for_production_embedder(store: Store) -> None:
    """The converse: a backend that reports itself production must not
    carry the warning."""

    class _ProductionStubEmbedder(MockEmbedder):
        """Deterministic vectors (store-dim compatible) but flagged as
        a production backend — stands in for a real remote/bge-m3
        embedder without the network/torch dependency."""

        @property
        def backend(self) -> str:
            return "remote"

        @property
        def is_production(self) -> bool:
            return True

    rt = PrecisRuntime(
        config=PrecisConfig(),
        hub=boot(
            store=store, embedder=_ProductionStubEmbedder(dim=store.embedding_dim())
        ),
    )
    _seed(rt, "paper", "src-e", "Epsilon study", "quantum spin liquid frustration")
    out = rt.dispatch(
        "search",
        {"kind": "paper", "q": "quantum spin liquid", "sort": "recency"},
    )
    assert "non-production" not in out


_QONLY = ["spintronic magnon qtable", "magnon qtable study"]
_NINE = [f"qtable variant {i}" for i in range(9)]


def _set_keywords(rt: PrecisRuntime, ref_id: int, keywords: list[str]) -> None:
    """Stamp chunk keyword labels — the column ``kw=`` AND-filters on."""
    store = rt.hub.store
    assert store is not None
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE chunks SET keywords = %s WHERE ref_id = %s",
            (keywords, ref_id),
        )
        conn.commit()


@pytest.mark.parametrize(
    ("label", "call", "outcome"),
    [
        ("plain", {"kind": "paper", "queries": _QONLY}, ("ranked", None)),
        (
            "dated",
            {
                "kind": "paper",
                "since": "2020-01-01",
                "until": "2999-01-01",
                "queries": _QONLY,
            },
            ("ranked", None),
        ),
        # the folder scope is a cross-kind door that applies q only —
        # a bare ``queries=`` refuses on every leg count, never
        # silently promoted to an ordinary ``q=`` (gr799613 review)
        (
            "folder",
            {"kind": "paper", "folder": "lib", "queries": _QONLY},
            ("refused", "folder-scoped search requires q="),
        ),
        # one-leg variant: promotion consuming the entire list would
        # bypass the folder refusal, so the single phrasing is the
        # sharpest regression probe (gr799613 review)
        (
            "folder-one-leg",
            {"kind": "paper", "folder": "lib", "queries": _QONLY[:1]},
            ("refused", "folder-scoped search requires q="),
        ),
        (
            "stubs",
            {"kind": "paper", "view": "stubs", "queries": _QONLY},
            ("refused", "not applied by a view='stubs'"),
        ),
        (
            "stubs-one-leg",
            {"kind": "paper", "view": "stubs", "queries": _QONLY[:1]},
            ("refused", "not applied by a view='stubs'"),
        ),
        (
            "kw",
            {"kind": "paper", "queries": _QONLY, "__extras__": {"kw": "magnon"}},
            ("kw-scoped", None),
        ),
        (
            "toc",
            {"kind": "paper", "view": "toc", "queries": _QONLY},
            ("ranked", None),
        ),
        (
            "count",
            {"kind": "paper", "view": "count", "queries": _QONLY},
            ("refused", "not applied by view='count'"),
        ),
        (
            "under",
            {"kind": "paper", "queries": _QONLY},
            ("under-scoped", None),
        ),
        # an explicit ``q='*'`` is a caller-chosen query: it folds to
        # the match-all contract but is never replaced by a leg — the
        # fold rides a marker through dispatch (gr799613 review)
        (
            "star-q",
            {"kind": "paper", "q": "*", "queries": _QONLY[:1]},
            ("refused", "requires q="),
        ),
        # a ``'*'`` inside ``queries=`` is a query-list entry, not the
        # caller's match-all: it folds to no-query and the first real
        # phrasing promotes — the call ranks on every dispatch route
        # (gr799613 review)
        (
            "star-leg",
            {"kind": "paper", "queries": ["*", *_QONLY[:1]]},
            ("ranked", None),
        ),
        (
            "star-leg-dated",
            {
                "kind": "paper",
                "since": "2020-01-01",
                "queries": ["*", *_QONLY[:1]],
            },
            ("ranked", None),
        ),
        # an all-``'*'`` list carries no phrasing at all — the queryless
        # refusal stands, same as an all-blank list
        (
            "all-star",
            {"kind": "paper", "queries": ["*"]},
            ("refused", "requires q="),
        ),
        # literal/verbatim run a single-leg pass in search_chunks_multi
        # and fuse nothing — promoting would silently drop every leg
        # after the first, so the promotion declines and the queryless
        # refusal stands on the plain and dated routes alike
        # (gr799613 review)
        (
            "literal",
            {"kind": "paper", "queries": _QONLY, "mode": "literal"},
            ("refused", "requires q="),
        ),
        (
            "verbatim",
            {"kind": "paper", "queries": _QONLY, "mode": "verbatim"},
            ("refused", "requires q="),
        ),
        (
            "literal-dated",
            {
                "kind": "paper",
                "since": "2020-01-01",
                "queries": _QONLY,
                "mode": "literal",
            },
            ("refused", "requires q="),
        ),
        (
            "verbatim-dated",
            {
                "kind": "paper",
                "since": "2020-01-01",
                "queries": _QONLY,
                "mode": "verbatim",
            },
            ("refused", "requires q="),
        ),
        # an omitted kind= was never an explicit single-paper request —
        # dispatch declines the promotion and the cross-kind fan-out
        # keeps its queryless refusal (gr799613 review)
        (
            "no-kind",
            {"queries": _QONLY},
            ("refused", "cross-kind search requires q="),
        ),
        (
            "cfp",
            {"kind": "cfp", "queries": _QONLY},
            ("refused", "queries= needs q="),
        ),
        (
            "datasheet",
            {"kind": "datasheet", "queries": _QONLY},
            ("refused", "requires q="),
        ),
        (
            "paper,paper",
            {"kind": "paper,paper", "queries": _QONLY},
            ("refused", "cross-kind search requires q="),
        ),
        (
            "eight-plus-blank",
            {"kind": "paper", "queries": [*_QONLY, *_NINE[:6], ""]},
            ("refused", "max 8"),
        ),
        ("nine-usable", {"kind": "paper", "queries": _NINE}, ("refused", "max 8")),
    ],
)
def test_queries_alone_table(
    runtime_with_store: PrecisRuntime,
    label: str,
    call: dict[str, Any],
    outcome: tuple[str, str | None],
) -> None:
    """gr799613: one table over the ``queries=``-only paper search crossed
    with every branch that used to test ``q`` first. ``ranked`` = the
    promoted phrasing found the seeded paper; ``kw-scoped`` /
    ``under-scoped`` = the promoted call ranked inside its scope and
    filtered the outsider out; ``refused`` = the named error — the
    queryless contract, the leg cap, the shape's own unapplied-args
    refusal, or the explicit-``q='*'`` match-all contract (a leg never
    replaces a caller-chosen query)."""
    rt = runtime_with_store
    member = _seed(
        rt, "paper", "qtable-a", "Qtable study", "spintronic magnon qtable study"
    )

    expect, error = outcome
    if expect in ("kw-scoped", "under-scoped"):
        outsider = _seed(
            rt,
            "paper",
            "qtable-out",
            "Qtable outsider",
            "spintronic magnon qtable outsider",
        )
        if expect == "kw-scoped":
            _set_keywords(rt, member, ["magnon"])
            _set_keywords(rt, outsider, ["thermal"])
        else:
            store = rt.hub.store
            assert store is not None
            taxon = store.insert_ref(kind="taxon", slug=None, title="qtable afm")
            store.add_link(
                src_ref_id=member, dst_ref_id=taxon.id, relation="instance-of"
            )
            call = {**call, "under": f"taxon:{taxon.id}"}

    body, is_error = rt.dispatch_with_status("search", dict(call))
    if expect == "ranked":
        assert not is_error, (label, body)
        assert "Qtable study" in body, (label, body)
    elif expect == "refused":
        assert is_error, (label, body)
        assert error is not None and error in body, (label, body)
    else:
        # scoped ranking: the cohort/kw filter keeps the member and
        # drops the outsider — not the unfiltered list and not the
        # newest-first under= listing that drops the ranking
        assert not is_error, (label, body)
        assert "newest first" not in body, (label, body)
        assert "Qtable study" in body, (label, body)
        assert "Qtable outsider" not in body, (label, body)


def test_star_query_leg_same_through_all_routes(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr799613 review: ``queries=['*', '<phrase>']`` with no ``q=``
    must answer the same through every route. A ``'*'`` list entry is
    the match-all spelling folded to no-query (gr538071) — NOT the
    caller's explicit match-all — so the first real phrasing promotes
    and the search ranks: plain dispatch, dated (source-search)
    dispatch, and a direct ``PaperHandler.search`` call alike. The
    earlier build promoted the ``'*'`` before the fold and then read it
    back as an explicit caller ``q='*'``, which refused the dispatched
    routes while the direct handler call proceeded."""
    rt = runtime_with_store
    _seed(rt, "paper", "star-leg-a", "Star leg study", "spintronic magnon starleg")

    plain, plain_err = rt.dispatch_with_status(
        "search",
        {"kind": "paper", "queries": ["*", "spintronic magnon starleg"]},
    )
    assert not plain_err, plain
    assert "Star leg study" in plain

    dated, dated_err = rt.dispatch_with_status(
        "search",
        {
            "kind": "paper",
            "since": "2020-01-01",
            "queries": ["*", "spintronic magnon starleg"],
        },
    )
    assert not dated_err, dated
    assert "Star leg study" in dated

    handler = rt.hub.handler_for("paper")
    assert handler is not None
    resp = handler.search(queries=["*", "spintronic magnon starleg"])
    assert "Star leg study" in resp.body


def test_plan_view_keeps_explicit_match_all_and_odd_queries(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr799613 review: an explicit ``q='*'`` with ``queries=`` still
    renders the plan (match-all is a caller choice), and a non-list
    ``queries`` value never reaches list coercion."""
    rt = runtime_with_store

    body, is_error = rt.dispatch_with_status(
        "search",
        {"kind": "paper", "view": "plan", "q": "*", "queries": ["magnon"]},
    )
    assert not is_error, body
    assert "search plan" in body

    body, is_error = rt.dispatch_with_status(
        "search",
        {"kind": "paper", "view": "plan", "queries": 1},
    )
    assert "TypeError" not in body, body
