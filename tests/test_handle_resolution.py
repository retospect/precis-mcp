"""Universal-handle resolution + surface dispatch — DB-backed.

Handles are *computed*, not stored: ``<2-char code><decimal pk>``. This
proves the resolution slice end-to-end — the store decodes a handle back
to its ref/chunk (``resolve_handle``), and the verb surface infers
``kind`` from a handle id with no ``kind=``, routing identically to the
explicit ``kind=`` path.
"""

from __future__ import annotations

import importlib.util
from typing import Any

import pytest

from precis.errors import BadInput, Denied
from precis.response import Response
from precis.runtime import PrecisRuntime
from precis.runtime.dispatch import _KIND_GATE
from precis.store import Store
from precis.utils import handle_registry
from tests._refs import insert_gripe
from tests.conftest import denonce

# The full-hub fixture (runtime_with_store) boots every handler, which needs
# the [paper] extra (pysbd). Absent on host; present in the container gate.
_NEEDS_PAPER_EXTRA = pytest.mark.skipif(
    importlib.util.find_spec("pysbd") is None,
    reason="full-hub boot needs the [paper] extra",
)


def test_resolve_handle_numeric_kind(store: Store) -> None:
    ref = store.insert_ref(kind="memory", slug=None, title="resolve me")
    h = handle_registry.format_handle("memory", ref.id)  # 'me<ref_id>'
    resolved = store.resolve_handle(h)
    assert resolved is not None
    assert resolved.kind == "memory"
    assert resolved.ref_id == ref.id
    assert resolved.public_id == str(ref.id)  # numeric → str(ref_id)


def test_resolve_handle_slug_kind(store: Store) -> None:
    ref = store.insert_ref(kind="oracle", slug="uh36-oracle", title="o")
    h = handle_registry.format_handle("oracle", ref.id)  # 'or<ref_id>'
    assert h[:2] == handle_registry.KIND_CODES["oracle"]
    resolved = store.resolve_handle(h)
    assert resolved is not None
    assert resolved.public_id == "uh36-oracle"  # slug kind → slug


def test_skill_handle_resolves_and_links(store: Store) -> None:
    from precis.utils.link_target import parse_link_target

    ref_id = store.ensure_skill_ref("precis-search-help")
    handle = handle_registry.format_handle("skill", ref_id)
    resolved = store.resolve_handle(handle)
    assert resolved is not None
    assert resolved.kind == "skill"
    assert resolved.public_id == "precis-search-help"
    target = parse_link_target(handle, store=store)
    assert target.ref_id == ref_id
    assert target.kind == "skill"


@_NEEDS_PAPER_EXTRA
def test_surface_get_skill_by_handle_routes_and_stamps_recall(
    runtime_with_store: PrecisRuntime, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_MAX_BODY_BYTES", "200000")
    ref_id = store.ensure_skill_ref("precis-search-help")
    handle = handle_registry.format_handle("skill", ref_id)
    via_handle, err = runtime_with_store.dispatch_with_status(
        "get", {"kind": "skill", "id": handle, "view": "toc"}
    )
    via_slug, slug_err = runtime_with_store.dispatch_with_status(
        "get", {"kind": "skill", "id": "precis-search-help", "view": "toc"}
    )
    assert not err and not slug_err
    assert via_handle == via_slug
    body, body_err = runtime_with_store.dispatch_with_status(
        "get", {"kind": "skill", "id": handle}
    )
    assert not body_err and "precis-search-help" in body
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT last_recalled_at FROM refs WHERE ref_id = %s", (ref_id,)
        ).fetchone()
    assert row is not None and row[0] is not None


def test_resolve_handle_kind_mismatch_is_rejected(store: Store) -> None:
    # A memory's id under the *todo* code must not resolve — the prefix
    # claims a kind the row doesn't have (typo guard).
    ref = store.insert_ref(kind="memory", slug=None, title="mismatch")
    wrong = handle_registry.format_handle("todo", ref.id)  # 'td<ref_id>'
    assert store.resolve_handle(wrong) is None


def test_resolve_handle_rejects_unknown_legacy_and_unresolvable(store: Store) -> None:
    assert store.resolve_handle("me0") is None  # no ref_id 0
    assert store.resolve_handle("miller23") is None  # legacy slug
    assert store.resolve_handle("tg42") is None  # tag code (not refs-backed)
    assert store.resolve_handle("pc999999") is None  # no such chunk


def test_resolve_handle_folds_prefix_case(store: Store) -> None:
    ref = store.insert_ref(kind="memory", slug=None, title="fold")
    h = handle_registry.format_handle("memory", ref.id)
    assert store.resolve_handle(h.upper()) is not None  # 'ME5' → memory


@_NEEDS_PAPER_EXTRA
def test_surface_get_by_handle_routes_like_explicit_kind(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    ref = store.insert_ref(kind="memory", slug=None, title="dispatch eq")
    h = handle_registry.format_handle("memory", ref.id)
    # get with NO kind= — the handle self-identifies its kind.
    via_handle = runtime_with_store.dispatch("get", {"id": h})
    via_explicit = runtime_with_store.dispatch(
        "get", {"kind": "memory", "id": str(ref.id)}
    )
    assert denonce(via_handle) == denonce(via_explicit)


@_NEEDS_PAPER_EXTRA
def test_surface_get_handle_list_infers_shared_kind(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    refs = [store.insert_ref(kind="memory", slug=None, title=f"b{i}") for i in range(2)]
    hs = [handle_registry.format_handle("memory", r.id) for r in refs]
    via_handles = runtime_with_store.dispatch("get", {"id": hs})
    via_explicit = runtime_with_store.dispatch(
        "get", {"kind": "memory", "id": [str(r.id) for r in refs]}
    )
    assert denonce(via_handles) == denonce(via_explicit)


def test_plan_node_handle_reads_back_through_dispatch(
    runtime_with_store: PrecisRuntime, store: Store, hub
) -> None:
    """gr495745: ``get(kind='plan', id='pe<N>')`` used to 404 — the
    dispatcher rewrote the chunk handle to ``slug~ord``, a selector the
    plan kind has no grammar for. A node handle (bare, explicit kind, or
    relative) must reach PlanHandler untouched."""
    import re

    from precis.handlers.plan import PlanHandler

    plan = PlanHandler(hub=hub)
    proj = store.insert_ref(kind="todo", slug=None, title="Proj").id
    plan.put(id="p1", title="P", project=proj)
    r1 = plan.put(id="p1", text="first step", at={"last": True})
    m1 = re.search(r"pe\d+", r1.body)
    assert m1 is not None
    pe1 = m1.group(0)
    r2 = plan.put(id="p1", text="second step", at={"last": True})
    m2 = re.search(r"pe\d+", r2.body)
    assert m2 is not None
    pe2 = m2.group(0)

    out, err = runtime_with_store.dispatch_with_status("get", {"id": pe1})
    assert not err and "first step" in out
    out, err = runtime_with_store.dispatch_with_status(
        "get", {"kind": "plan", "id": pe1}
    )
    assert not err and "first step" in out
    # relative navigation stays on the plan too
    out, err = runtime_with_store.dispatch_with_status("get", {"id": f"{pe1}+1"})
    assert not err and "second step" in out
    out, err = runtime_with_store.dispatch_with_status(
        "get", {"kind": "plan", "id": f"{pe1}+1"}
    )
    assert not err and "second step" in out
    assert pe1 != pe2


def test_plan_eye_takes_a_node_handle_and_refuses_the_plan(
    runtime_with_store: PrecisRuntime, store: Store, hub
) -> None:
    """``extent=`` on a plan handle names the pe<id> form; on a pe<id> it
    renders the eye."""
    import re

    from precis.handlers.plan import PlanHandler

    plan = PlanHandler(hub=hub)
    proj = store.insert_ref(kind="todo", slug=None, title="Proj").id
    plan.put(id="p1", title="P", project=proj)
    r1 = plan.put(id="p1", text="first step", at={"last": True})
    m1 = re.search(r"pe\d+", r1.body)
    assert m1 is not None
    pe1 = m1.group(0)

    out, err = runtime_with_store.dispatch_with_status(
        "get", {"kind": "plan", "id": pe1, "extent": "fisheye+1hop"}
    )
    assert not err and "first step" in out, out
    out, err = runtime_with_store.dispatch_with_status(
        "get", {"kind": "plan", "id": "p1", "extent": "fisheye"}
    )
    assert err and "pass a pe<id> handle" in out, out
    assert '"extent": "fisheye+1hop"' in out, out


@_NEEDS_PAPER_EXTRA
def test_surface_get_handle_list_mixed_kinds(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    m = store.insert_ref(kind="memory", slug=None, title="m")
    other = store.insert_ref(kind="todo", slug=None, title="t")
    hs = [
        handle_registry.format_handle("memory", m.id),
        handle_registry.format_handle("todo", other.id),
    ]
    out, error = runtime_with_store.dispatch_with_status("get", {"id": hs})
    assert not error, out
    assert all(handle in out for handle in hs), out
    assert out.index(hs[0]) < out.index(hs[1])


@_NEEDS_PAPER_EXTRA
@pytest.mark.parametrize("reverse", [False, True])
def test_surface_get_finding_and_paper_chunk_batch(
    runtime_with_store: PrecisRuntime, store: Store, reverse: bool
) -> None:
    """gr720467: finding and paper-chunk handles resolve independently."""
    finding = store.insert_ref(kind="finding", slug=None, title="Mixed batch claim")
    paper = store.insert_ref(kind="paper", slug="mixed-batch-paper", title="Paper")
    chunk_id = _insert_chunk(store, paper.id)
    handles = [
        handle_registry.format_handle("finding", finding.id),
        handle_registry.format_handle("paper", chunk_id, chunk=True),
    ]
    if reverse:
        handles.reverse()
    out, error = runtime_with_store.dispatch_with_status("get", {"id": handles})
    assert not error, out
    assert "Mixed batch claim" in out and "chunk body" in out, out
    assert out.index(handles[0]) < out.index(handles[1])


def test_mixed_get_checks_every_kind_before_reading(
    runtime_stateless: PrecisRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mixed batch cannot use an allowed first kind to read a denied kind."""
    checked: list[str] = []

    def gate(verb: str, args: dict[str, Any]) -> None:
        checked.append(args["kind"])
        if args["kind"] == "handle":
            raise Denied("handle scope required", next="use a handle credential")

    def refuse_read(*args: Any, **kwargs: Any) -> None:
        pytest.fail("a mixed batch read before checking all resolved kinds")

    monkeypatch.setattr(runtime_stateless, "_dispatch_resolved_kind", refuse_read)
    token = _KIND_GATE.set(gate)
    try:
        with pytest.raises(Denied, match="handle scope required"):
            # provenance:/handle: are live on a storeless hub.
            runtime_stateless._dispatch_inner_core(
                "get", {"id": ["provenance:1", "handle:2"]}
            )
    finally:
        _KIND_GATE.reset(token)
    assert checked == ["provenance", "handle"]


@pytest.mark.parametrize("size", [51, 300, 301])
def test_mixed_get_batch_cap(
    runtime_stateless: PrecisRuntime, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    """Mixed reads accept 300 addresses regardless of the scalar view."""
    reads: list[str] = []

    def read(verb: str, args: dict[str, Any]) -> Response:
        reads.append(args["id"])
        return Response(body=args["id"])

    monkeypatch.setattr(runtime_stateless, "_dispatch_inner_core", read)
    handles = ["provenance:1"] * (size - 1) + ["handle:2"]
    if size > 300:
        with pytest.raises(BadInput, match="at most 300 IDs"):
            runtime_stateless._dispatch_mixed_get({"id": handles})
        assert reads == []
    else:
        response = runtime_stateless._dispatch_mixed_get({"id": handles})
        assert response is not None and response.result_count == size
        assert reads == handles


@_NEEDS_PAPER_EXTRA
def test_mixed_get_preserves_handle_shaped_public_id(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """gr720467 review: a resolved slug must not be resolved as a handle again."""
    decoy = store.insert_ref(kind="paper", slug="mixed-decoy", title="Wrong target")
    slug = handle_registry.format_handle("paper", decoy.id)
    target = store.insert_ref(kind="paper", slug=slug, title="Intended target")
    memory = store.insert_ref(kind="memory", slug=None, title="Other kind")
    handle = handle_registry.format_handle("paper", target.id)
    scalar, scalar_error = runtime_with_store.dispatch_with_status(
        "get", {"id": handle}
    )
    out, error = runtime_with_store.dispatch_with_status(
        "get", {"id": [handle, handle_registry.format_handle("memory", memory.id)]}
    )
    assert not scalar_error and not error, (scalar, out)
    assert "Intended target" in scalar and "Intended target" in out
    assert "Wrong target" not in out


# --- chunk handles (universal handles — computed from chunk_id) -------------------


def _insert_chunk(store: Store, ref_id: int, *, ord_: int = 0) -> int:
    with store.pool.connection() as c:
        row = c.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text, meta) "
            "VALUES (%s, %s, 'paragraph', %s, '{}'::jsonb) RETURNING chunk_id",
            (ref_id, ord_, "chunk body"),
        ).fetchone()
    assert row is not None
    return int(row[0])


def test_chunk_handle_resolves_to_chunk_and_owning_ref(store: Store) -> None:
    ref = store.insert_ref(kind="paper", slug="uh36-chunk-paper", title="p")
    chunk_id = _insert_chunk(store, ref.id)
    h = handle_registry.format_handle("paper", chunk_id, chunk=True)  # 'pc<id>'
    assert h[:2] == handle_registry.CHUNK_CODES["paper"]  # 'pc'
    resolved = store.resolve_handle(h)
    assert resolved is not None
    assert resolved.kind == "paper"
    assert resolved.chunk_id == chunk_id
    assert resolved.ref_id == ref.id
    assert resolved.chunk_ord == 0
    assert resolved.public_id == "uh36-chunk-paper"  # owning ref's slug


def test_chunk_handle_kind_mismatch_is_rejected(store: Store) -> None:
    # A paper chunk's id under the *draft* chunk code must not resolve.
    ref = store.insert_ref(kind="paper", slug="uh36-mismatch", title="p")
    chunk_id = _insert_chunk(store, ref.id)
    wrong = handle_registry.format_handle("draft", chunk_id, chunk=True)  # 'dc<id>'
    assert store.resolve_handle(wrong) is None


def test_render_prefers_computed_uhandle_over_legacy() -> None:
    # Pure render test (no DB): a hit with a universal handle emits the
    # handle and NOT the legacy slug~pos (cutover).
    from precis.utils.search_merge import SearchHit, _render_hit

    hit = SearchHit(
        score=1.0,
        kind="paper",
        title="t",
        preview="p",
        slug="miller23",
        pos=4,
        uhandle="pc40",
    )
    out = _render_hit(1, hit, show_label=False)
    assert "pc40" in out  # universal handle emitted
    assert "miller23~4" not in out  # legacy form not emitted

    # No uhandle (code-less kind) → header falls back to legacy.
    bare = _render_hit(
        1,
        SearchHit(score=1.0, kind="paper", title="t", preview="p", slug="x", pos=0),
        show_label=False,
    )
    header = bare.strip().splitlines()[0]
    assert header == "## 1. x~0"


def test_block_emitter_computes_chunk_handle() -> None:
    # The block→SearchHit adapter computes uhandle from (kind, chunk_id).
    from precis.utils.search_merge import block_hits_to_search_hits

    class _Block:
        id = 40
        ord = 4
        text = "body"
        keywords: list[str] = []

    class _Ref:
        id = 7
        slug = "miller23"
        title = "t"

    hits = block_hits_to_search_hits([(_Block(), _Ref(), 1.0)], kind="paper")
    assert hits[0].uhandle == "pc40"


# --- input acceptance (cutover): handles round-trip ------------


def test_parse_link_target_accepts_record_handle(store: Store) -> None:
    from precis.utils.link_target import parse_link_target

    ref = store.insert_ref(kind="memory", slug=None, title="link me")
    h = handle_registry.format_handle("memory", ref.id)  # 'me<id>'
    tgt = parse_link_target(h, store=store)
    assert tgt.ref_id == ref.id
    assert tgt.kind == "memory"
    assert tgt.pos is None  # record handle → ref-level


def test_parse_link_target_accepts_chunk_handle(store: Store) -> None:
    from precis.utils.link_target import parse_link_target

    ref = store.insert_ref(kind="paper", slug="uh36-link-chunk", title="p")
    chunk_id = _insert_chunk(store, ref.id, ord_=2)
    h = handle_registry.format_handle("paper", chunk_id, chunk=True)  # 'pc<id>'
    tgt = parse_link_target(h, store=store)
    assert tgt.ref_id == ref.id
    assert tgt.pos == 2  # chunk handle → block pos (== chunks.ord)


def test_parse_link_target_unresolvable_handle_is_not_found(store: Store) -> None:
    from precis.errors import NotFound
    from precis.utils.link_target import parse_link_target

    with pytest.raises(NotFound):
        parse_link_target("me999999", store=store)  # well-formed, no such ref


def test_parse_link_target_legacy_kindslug_still_works(store: Store) -> None:
    # The canonical kind:slug form keeps working (its ':' defeats the
    # handle parse, so it falls through to the legacy grammar).
    from precis.utils.link_target import parse_link_target

    ref = store.insert_ref(kind="memory", slug=None, title="legacy")
    tgt = parse_link_target(f"memory:{ref.id}", store=store)
    assert tgt.ref_id == ref.id


@_NEEDS_PAPER_EXTRA
def test_paper_exclude_accepts_handle(store: Store) -> None:
    from precis.handlers._paper_search import _normalise_exclude_slug

    ref = store.insert_ref(kind="paper", slug="uh36-excl", title="p")
    chunk_id = _insert_chunk(store, ref.id)
    h = handle_registry.format_handle("paper", chunk_id, chunk=True)
    # A chunk handle resolves to the owning paper slug (coarse, ref-level).
    assert _normalise_exclude_slug(h, store=store) == "uh36-excl"
    # A record handle too.
    rh = handle_registry.format_handle("paper", ref.id)
    assert _normalise_exclude_slug(rh, store=store) == "uh36-excl"


# --- relative navigation — flat ord kinds --------------------


def test_resolve_relative_sibling_steps(store: Store) -> None:
    ref = store.insert_ref(kind="paper", slug="uh36-rel", title="p")
    cids = [_insert_chunk(store, ref.id, ord_=i) for i in range(4)]
    h1 = handle_registry.format_handle("paper", cids[1], chunk=True)  # ord 1
    assert store.chunks.resolve_relative(f"{h1}+1") == ("paper", "uh36-rel~2")
    assert store.chunks.resolve_relative(f"{h1}+2") == ("paper", "uh36-rel~3")
    assert store.chunks.resolve_relative(f"{h1}-1") == ("paper", "uh36-rel~0")
    assert store.chunks.resolve_relative(f"{h1}++") == ("paper", "uh36-rel~2")


def test_resolve_relative_zero_step_is_the_chunk_itself(store: Store) -> None:
    """A redundant ``±0`` step resolves to the anchor chunk's own selector."""
    ref = store.insert_ref(kind="paper", slug="uh36-rel-zero", title="p")
    cids = [_insert_chunk(store, ref.id, ord_=i) for i in range(3)]
    h1 = handle_registry.format_handle("paper", cids[1], chunk=True)  # ord 1
    assert store.chunks.resolve_relative(f"{h1}-0") == ("paper", "uh36-rel-zero~1")
    assert store.chunks.resolve_relative(f"{h1}+0") == ("paper", "uh36-rel-zero~1")


def test_resolve_relative_out_of_range_is_none(store: Store) -> None:
    ref = store.insert_ref(kind="paper", slug="uh36-rel-edge", title="p")
    cids = [_insert_chunk(store, ref.id, ord_=i) for i in range(3)]
    last = handle_registry.format_handle("paper", cids[2], chunk=True)  # ord 2 = max
    first = handle_registry.format_handle("paper", cids[0], chunk=True)  # ord 0
    assert store.chunks.resolve_relative(f"{last}+1") is None  # past the end
    assert store.chunks.resolve_relative(f"{first}-1") is None  # before the start


def test_resolve_relative_span_clamps(store: Store) -> None:
    ref = store.insert_ref(kind="paper", slug="uh36-span", title="p")
    cids = [_insert_chunk(store, ref.id, ord_=i) for i in range(5)]
    h2 = handle_registry.format_handle("paper", cids[2], chunk=True)  # ord 2
    assert store.chunks.resolve_relative(f"{h2}-1..1") == ("paper", "uh36-span~1..3")
    # clamps to the document bounds [0, 4]
    assert store.chunks.resolve_relative(f"{h2}-9..9") == ("paper", "uh36-span~0..4")


def test_resolve_relative_ancestor_on_flat_kind_is_none(store: Store) -> None:
    ref = store.insert_ref(kind="paper", slug="uh36-flat", title="p")
    cid = _insert_chunk(store, ref.id, ord_=0)
    h = handle_registry.format_handle("paper", cid, chunk=True)
    assert store.chunks.resolve_relative(f"{h}^") is None  # papers have no hierarchy


def test_resolve_relative_non_relative_is_none(store: Store) -> None:
    ref = store.insert_ref(kind="paper", slug="uh36-abs", title="p")
    cid = _insert_chunk(store, ref.id, ord_=0)
    h = handle_registry.format_handle("paper", cid, chunk=True)
    assert store.chunks.resolve_relative(h) is None  # absolute handle, no operator


@_NEEDS_PAPER_EXTRA
def test_surface_record_handle_carries_chunk_selector(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    ref = store.insert_ref(kind="paper", slug="uh36-pa-sel", title="p")
    for i in range(3):
        _insert_chunk(store, ref.id, ord_=i)
    pa = handle_registry.format_handle("paper", ref.id)  # 'pa<id>'
    # A record handle with a trailing chunk selector resolves like the slug
    # form: pa<id>~0..2 == slug~0..2.
    assert denonce(runtime_with_store.dispatch("get", {"id": f"{pa}~0..2"})) == (
        denonce(runtime_with_store.dispatch("get", {"id": "uh36-pa-sel~0..2"}))
    )


@_NEEDS_PAPER_EXTRA
def test_surface_get_relative_routes_to_sibling(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    ref = store.insert_ref(kind="paper", slug="uh36-rel-surface", title="p")
    cids = [_insert_chunk(store, ref.id, ord_=i) for i in range(3)]
    h0 = handle_registry.format_handle("paper", cids[0], chunk=True)
    # get(id='pc<id0>+1') with no kind= → the next chunk, same as the explicit
    # slug~1 selector.
    via_relative = runtime_with_store.dispatch("get", {"id": f"{h0}+1"})
    via_selector = runtime_with_store.dispatch("get", {"id": "uh36-rel-surface~1"})
    assert denonce(via_relative) == denonce(via_selector)


@_NEEDS_PAPER_EXTRA
def test_surface_get_chunk_handle_routes_to_selector(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    ref = store.insert_ref(kind="paper", slug="uh36-chunk-surface", title="p")
    chunk_id = _insert_chunk(store, ref.id, ord_=0)
    h = handle_registry.format_handle("paper", chunk_id, chunk=True)
    # get(id='pc…') with no kind= → translated to the `slug~ord` selector,
    # returning the chunk identically to the explicit selector.
    via_handle = runtime_with_store.dispatch("get", {"id": h})
    via_selector = runtime_with_store.dispatch("get", {"id": "uh36-chunk-surface~0"})
    assert denonce(via_handle) == denonce(via_selector)


@_NEEDS_PAPER_EXTRA
def test_surface_get_card_chunk_handle_routes_to_selector(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """gr334152: a search-emitted ``pc<id>`` handle for a synthetic
    card-variant chunk (``ord<0``) must resolve, not raise "unparseable
    chunk selector after ~: -1" — the same round trip as the ord>=0 case
    in ``test_surface_get_chunk_handle_routes_to_selector`` above."""
    ref = store.insert_ref(kind="paper", slug="uh334152-card-surface", title="p")
    chunk_id = store.chunks.upsert_card_combined(ref.id, "Title\n\nAbstract.")
    h = handle_registry.format_handle("paper", chunk_id, chunk=True)
    via_handle = runtime_with_store.dispatch("get", {"id": h})
    via_selector = runtime_with_store.dispatch(
        "get", {"id": "uh334152-card-surface~-1"}
    )
    assert denonce(via_handle) == denonce(via_selector)


# --- gr311336: a CacheBackedHandler chunk handle (news) must render the
# chunk, not misroute into a URL-validation error. Regression coverage for
# the capability-gating change: the paper case above (a hand-rolled
# slug-document kind) must keep routing exactly as before, unaffected by
# the switch away from the public_id-vs-ref_id numeric proxy.


def _put_news_ref(store: Store, *, slug: str, blocks: list[tuple[int, str]]):
    from precis.store.types import ChunkInsert

    return store.put_cache_entry(
        kind="news",
        slug=slug,
        title="a news article",
        body_blocks=[ChunkInsert(ord=o, text=t) for o, t in blocks],
        provider="news",
        request_hash=f"uh311336-{slug}",
        ttl_seconds=None,
    )


@_NEEDS_PAPER_EXTRA
def test_news_chunk_handle_renders_the_chunk_not_a_bad_input(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """gr311336: ``get(id='nc<id>')`` from a news search hit used to
    rewrite to ``slug~0`` and then blow up inside the base
    ``CacheBackedHandler.get`` (zero ``slug~ord`` grammar → BadInput "not
    a fetchable article URL"). It must now render that one chunk's body —
    not the whole article, not an error."""
    ref, _cache = _put_news_ref(
        store,
        slug="uh311336-news-chunks",
        blocks=[(0, "first paragraph body"), (1, "second paragraph body")],
    )
    target = next(c for c in store.chunks.list_chunks_for_ref(ref.id) if c.ord == 1)
    h = handle_registry.format_handle("news", target.id, chunk=True)  # 'nc<id>'
    assert h[:2] == handle_registry.CHUNK_CODES["news"]

    out, is_error = runtime_with_store.dispatch_with_status("get", {"id": h})
    assert not is_error, out
    assert "[error:" not in out
    assert "second paragraph body" in out
    # It's the ONE chunk, not the whole document.
    assert "first paragraph body" not in out


@_NEEDS_PAPER_EXTRA
def test_news_record_handle_still_works(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """The record handle (``nw<id>``) path is untouched by the chunk-
    selector capability gating."""
    ref, _cache = _put_news_ref(
        store, slug="uh311336-news-record", blocks=[(0, "article body text")]
    )
    h = handle_registry.format_handle("news", ref.id)  # 'nw<id>'
    assert h[:2] == handle_registry.KIND_CODES["news"]

    out, is_error = runtime_with_store.dispatch_with_status("get", {"id": h})
    assert not is_error, out
    assert "article body text" in out


@_NEEDS_PAPER_EXTRA
def test_news_recent_listing_carries_record_handle(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """gr311336: ``/recent`` must advertise the record handle alongside the
    slug — "the handle is its stable address" wasn't true from listings
    before this."""
    ref, _cache = _put_news_ref(
        store, slug="uh311336-news-recent", blocks=[(0, "listed article body")]
    )
    h = handle_registry.format_handle("news", ref.id)
    out = runtime_with_store.dispatch("get", {"kind": "news", "id": "/recent"})
    assert h in out
    assert "uh311336-news-recent" in out


# --- syntactic fallback for a soft-deleted / never-existed handle ------
#
# resolve_handle only returns a live row (or a merge survivor), so it
# comes back None for a soft-deleted ref and for a ref_id that never
# existed alike. Before the fallback, both fell through to bare-slug
# inference and landed on the numeric-ref handler's "id must be an
# integer" BadInput — misleading, because the same handle worked fine
# before the ref was soft-deleted (gr192827).


@_NEEDS_PAPER_EXTRA
def test_surface_get_soft_deleted_gripe_handle_shows_tombstone(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    ref = insert_gripe(store, "doomed", meta={})
    store.retire_ref(ref.id)
    h = handle_registry.format_handle("gripe", ref.id)  # 'gr<ref_id>'
    out, is_error = runtime_with_store.dispatch_with_status("get", {"id": h})
    assert not is_error
    assert "soft-deleted" in out
    assert "doomed" in out
    assert "must be an integer" not in out


@_NEEDS_PAPER_EXTRA
def test_surface_get_never_existed_handle_is_not_found(
    runtime_with_store: PrecisRuntime,
) -> None:
    out, is_error = runtime_with_store.dispatch_with_status(
        "get", {"id": "gr999999999"}
    )
    assert is_error
    assert "[error:NotFound]" in out
    assert "not found" in out
    assert "must be an integer" not in out


@_NEEDS_PAPER_EXTRA
def test_surface_get_never_existed_slug_kind_handle_is_not_found(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr311329: a well-formed handle for a *slug*-addressed kind
    (paper) has no live row to read a slug from, so it used to fall
    all the way through bare-slug inference to the generic "missing
    kind=" ``BadInput`` — misleading, since adding ``kind=`` fixes
    nothing (the ref was simply never there). It must resolve straight
    to ``NotFound``, same as the numeric-kind case above."""
    out, is_error = runtime_with_store.dispatch_with_status(
        "get", {"id": "pa999999999"}
    )
    assert is_error
    assert "[error:NotFound]" in out
    assert "not found" in out
    assert "missing kind" not in out


@_NEEDS_PAPER_EXTRA
def test_surface_get_never_existed_slug_kind_handle_no_recent_hint_leak(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """gr311329 sub-issue: the (now-removed) "you were last working on
    kind=X" hint was sourced from an un-scoped
    ``ORDER BY refs.updated_at DESC`` over the whole corpus, not this
    call's own history — writing an unrelated kind here must not leak
    into this NotFound's hint text."""
    store.insert_ref(kind="memory", slug=None, title="unrelated write", meta={})
    out, is_error = runtime_with_store.dispatch_with_status(
        "get", {"id": "pa999999999"}
    )
    assert is_error
    assert "last working on" not in out


@_NEEDS_PAPER_EXTRA
def test_surface_get_live_handle_routing_unchanged(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    ref = insert_gripe(store, "alive", meta={})
    h = handle_registry.format_handle("gripe", ref.id)
    via_handle = runtime_with_store.dispatch("get", {"id": h})
    via_explicit = runtime_with_store.dispatch(
        "get", {"kind": "gripe", "id": str(ref.id)}
    )
    assert denonce(via_handle) == denonce(via_explicit)


@_NEEDS_PAPER_EXTRA
def test_surface_get_soft_deleted_handle_explicit_mismatched_kind_falls_through(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    ref = insert_gripe(store, "doomed too", meta={})
    store.retire_ref(ref.id)
    h = handle_registry.format_handle("gripe", ref.id)  # 'gr<ref_id>'
    # An explicit kind= that disagrees with the handle's own type code must
    # not be silently overridden — the mismatch falls through to normal
    # validation instead of routing to the (wrong) gripe handler.
    out, is_error = runtime_with_store.dispatch_with_status(
        "get", {"kind": "memory", "id": h}
    )
    assert is_error
    # Falls through to bare-slug inference for kind='memory', which has no
    # slug matching a gripe handle — a clean not-found, not a Gone routed
    # to the wrong kind.
    assert "[error:Gone]" not in out


@_NEEDS_PAPER_EXTRA
def test_surface_get_zero_step_routes_to_the_chunk(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """``get(kind='paper', id='pc<id>-0')`` — the redundant no-op — resolves
    to the chunk itself, identically to the absolute handle. With an explicit
    matching kind= (the shape the user hit)."""
    ref = store.insert_ref(kind="paper", slug="uh36-zero-surface", title="p")
    chunk_id = _insert_chunk(store, ref.id, ord_=0)
    h = handle_registry.format_handle("paper", chunk_id, chunk=True)
    via_zero = runtime_with_store.dispatch("get", {"kind": "paper", "id": f"{h}-0"})
    via_handle = runtime_with_store.dispatch("get", {"kind": "paper", "id": h})
    via_selector = runtime_with_store.dispatch("get", {"id": "uh36-zero-surface~0"})
    assert denonce(via_zero) == denonce(via_handle) == denonce(via_selector)


@_NEEDS_PAPER_EXTRA
def test_unresolved_record_handle_names_other_kinds_id_space(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """gr534656: ``pa<N>`` where N is a live ref of another kind must
    say so — the recovery is the real kind's handle, not a blind
    re-try of the same id."""
    ref = insert_gripe(store, "id space probe", meta={})
    out, is_error = runtime_with_store.dispatch_with_status(
        "get", {"kind": "paper", "id": f"pa{ref.id}"}
    )
    assert is_error
    assert "[error:NotFound]" in out
    assert "gripe" in out
    assert f"gr{ref.id}" in out


@_NEEDS_PAPER_EXTRA
def test_unresolved_chunk_handle_names_the_chunk_space(
    runtime_with_store: PrecisRuntime,
) -> None:
    """gr534656: ``pc<N>`` is a chunk handle — the miss must say that,
    not read it as a paper slug."""
    out, is_error = runtime_with_store.dispatch_with_status(
        "get", {"kind": "paper", "id": "pc999999999"}
    )
    assert is_error
    assert "[error:NotFound]" in out
    assert "chunk handle" in out


# --- gr593338: a numeric-kind chunk handle (``jc<N>``) routes to its owner ---


@_NEEDS_PAPER_EXTRA
def test_surface_get_job_chunk_handle_reads_owning_job(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """gr593338: ``get(kind='job', id='jc<N>')`` conflates the chunk code
    with a job id — but the handle pins exactly one readable thing, the
    owning job, so dispatch routes there (with the rewrite named)."""
    ref = store.insert_ref(kind="job", slug=None, title="jc owner", meta={})
    chunk_id = _insert_chunk(store, ref.id)
    h = handle_registry.format_handle("job", chunk_id, chunk=True)
    assert h[:2] == "jc"

    out, is_error = runtime_with_store.dispatch_with_status(
        "get", {"kind": "job", "id": h}
    )
    assert not is_error, out
    assert f"# job {ref.id}" in out
    assert "owning ref" in out
    assert "must be an integer" not in out


@_NEEDS_PAPER_EXTRA
def test_surface_get_bare_job_chunk_handle_also_routes(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """Same owner routing without an explicit ``kind=``."""
    ref = store.insert_ref(kind="job", slug=None, title="jc owner", meta={})
    chunk_id = _insert_chunk(store, ref.id)
    h = handle_registry.format_handle("job", chunk_id, chunk=True)

    out, is_error = runtime_with_store.dispatch_with_status("get", {"id": h})
    assert not is_error, out
    assert f"# job {ref.id}" in out


@_NEEDS_PAPER_EXTRA
def test_surface_delete_job_chunk_handle_still_refuses(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """``delete`` never redirects a handle silently — ``jc<N>`` keeps the
    honest refusal instead of deleting the owning job."""
    ref = store.insert_ref(kind="job", slug=None, title="keep me", meta={})
    chunk_id = _insert_chunk(store, ref.id)
    h = handle_registry.format_handle("job", chunk_id, chunk=True)

    out, is_error = runtime_with_store.dispatch_with_status(
        "delete", {"kind": "job", "id": h}
    )
    assert is_error
    assert "must be an integer" in out
    assert store.get_ref(kind="job", id=ref.id) is not None


@_NEEDS_PAPER_EXTRA
def test_surface_get_unknown_job_chunk_handle_is_not_found(
    runtime_with_store: PrecisRuntime,
) -> None:
    """A ``jc<N>`` with no live chunk keeps the honest chunk-space miss."""
    out, is_error = runtime_with_store.dispatch_with_status(
        "get", {"kind": "job", "id": "jc999999999"}
    )
    assert is_error
    assert "chunk" in out


@_NEEDS_PAPER_EXTRA
def test_surface_eye_get_of_quest_chunk_handle_keeps_the_entry(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """td628398 regression: the owner redirect for a numeric-kind chunk
    handle must not swallow an eye get — ``extent=`` on ``ql<N>`` focuses
    the logbook entry's text, not the quest's gist."""
    from precis.quest.logbook import append_entry

    quest = store.insert_ref(kind="quest", slug=None, title="Entry focus")
    append_entry(store, quest.id, text="first entry", entry_type="note", by="agent")
    append_entry(
        store, quest.id, text="entry body marker", entry_type="note", by="agent"
    )
    entry = store.chunks.list_chunks_for_ref(quest.id)[1]
    h = handle_registry.format_handle("quest", entry.id, chunk=True)
    assert h[:2] == "ql"

    out, is_error = runtime_with_store.dispatch_with_status(
        "get", {"kind": "quest", "id": h, "extent": "fisheye"}
    )
    assert not is_error, out
    assert "entry body marker" in out
    out, is_error = runtime_with_store.dispatch_with_status(
        "get", {"id": h, "extent": "fisheye"}
    )
    assert not is_error, out
    assert "entry body marker" in out
