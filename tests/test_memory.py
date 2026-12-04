"""MemoryHandler — through both direct invocation and full dispatch."""

from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event
from typing import Any

import pytest
from psycopg.errors import LockNotAvailable

from precis import principal
from precis.cli import memory as cli_memory
from precis.dispatch import Hub
from precis.errors import (
    BadInput,
    Gone,
    NotFound,
    Unsupported,
    Upstream,
)
from precis.handlers._numeric_ref import BATCH_ID_CAP
from precis.handlers.memory import MemoryHandler
from precis.mcpd.calls import parse as parse_call
from precis.mcpd.verbcall import render_verb
from precis.response import Response
from precis.runtime import PrecisRuntime
from precis.store import Store, as_dream_actor
from precis.utils import db_retry
from tests.conftest import denonce, id_of

# ---------------------------------------------------------------------------
# Handler-level tests (skip MCP, skip dispatch)
# ---------------------------------------------------------------------------


@pytest.fixture
def handler(hub: Hub) -> MemoryHandler:
    return MemoryHandler(hub=hub)


def test_create_returns_id(handler: MemoryHandler) -> None:
    r = handler.put(text="my first memory")
    # the ack now surfaces the universal handle (``me<id>``).
    assert "created memory me" in r.body


def test_create_requires_text(handler: MemoryHandler) -> None:
    with pytest.raises(BadInput):
        handler.put()


def test_create_then_get(handler: MemoryHandler) -> None:
    r = handler.put(text="findable memory body")
    # parse out the id
    new_id = id_of(r.body)

    got = handler.get(id=new_id)
    assert "findable memory body" in got.body
    assert f"memory {new_id}" in got.body


def test_get_strips_leading_body_line_that_repeats_title(
    handler: MemoryHandler,
) -> None:
    """gr504805: digest-style bodies (``# Heading`` opener) don't print
    the title twice — the header carries it, the body skips the echo."""
    rid = id_of(handler.put(text="# Digest heading\n\nDigest body text").body)
    got = handler.get(id=rid).body
    assert got.count("Digest heading") == 1
    assert "Digest body text" in got


def test_get_single_line_memory_renders_text_once(handler: MemoryHandler) -> None:
    """gr504805: ``title == body`` (a one-line memory) renders once."""
    rid = id_of(handler.put(text="one liner body").body)
    got = handler.get(id=rid).body
    assert got.count("one liner body") == 1


def test_get_unknown_raises(handler: MemoryHandler) -> None:
    with pytest.raises(NotFound):
        handler.get(id=99999)


def test_get_string_id_coerced(handler: MemoryHandler) -> None:
    r = handler.put(text="numeric coercion")
    new_id = id_of(r.body)
    got = handler.get(id=str(new_id))
    assert "numeric coercion" in got.body


def test_get_bad_id(handler: MemoryHandler) -> None:
    with pytest.raises(BadInput, match="integer"):
        handler.get(id="not-a-number")


def test_put_on_existing_id_rejected(handler: MemoryHandler) -> None:
    """Seven-verb cutover: put is creation-only on numeric kinds.

    Mutating an existing memory's text body is no longer exposed —
    capture the new wording as a fresh memory or use
    ``delete + put`` to replace. Tag/link mutation moves to the
    dedicated verbs.
    """
    r = handler.put(text="original")
    new_id = id_of(r.body)

    with pytest.raises(BadInput, match="already exists"):
        handler.put(id=new_id, text="updated")

    # The original text is untouched.
    got = handler.get(id=new_id)
    assert "original" in got.body


def test_update_tags_only(handler: MemoryHandler) -> None:
    # The closed-axis allow-list for memory is empty (per-kind axis
    # enforcement) — memory uses only open tags. Demonstrate updating
    # a memory with two open tags from the documented vocabulary.
    r = handler.put(text="memory with tags")
    new_id = id_of(r.body)

    handler.tag(id=new_id, add=["kind:decision", "confidence-strong"])

    got = handler.get(id=new_id)
    assert "kind:decision" in got.body
    assert "confidence-strong" in got.body


def test_update_open_tags_accumulate(handler: MemoryHandler) -> None:
    """Open tags accumulate (no axis-replacement contract). Two
    confidence-* tags can coexist — the agent is responsible for
    untagging the old value, exactly the pattern documented in
    ``precis-memory-help`` for the open-tag confidence axis."""
    r = handler.put(text="x", tags=["confidence-tentative"])
    new_id = id_of(r.body)

    handler.tag(id=new_id, add=["confidence-strong"])

    got = handler.get(id=new_id)
    # Both stick around — that's the open-tag contract. The
    # remove-on-update workflow uses ``untags=`` (see
    # test_untags_on_put.py).
    assert "confidence-tentative" in got.body
    assert "confidence-strong" in got.body


def test_status_axis_rejected_on_memory(handler: MemoryHandler) -> None:
    """Per-kind axis enforcement: STATUS: belongs on todo/gripe,
    not on memory. The MCP critic flagged ``STATUS:open`` on a memory
    as a smell — the tag is decorative because no STATUS-filtered
    query against ``kind='memory'`` can find it. Reject at the write
    boundary instead."""
    r = handler.put(text="m")
    new_id = id_of(r.body)
    with pytest.raises(BadInput, match="axis not allowed on kind 'memory'"):
        handler.tag(id=new_id, add=["STATUS:open"])


def test_tag_no_op_rejected(handler: MemoryHandler) -> None:
    """``tag()`` with no add= and no remove= is a misuse — reject
    rather than silently no-op so a typo doesn't vanish."""
    r = handler.put(text="x")
    new_id = id_of(r.body)
    with pytest.raises(BadInput, match="requires add= or remove="):
        handler.tag(id=new_id)


def test_delete(handler: MemoryHandler) -> None:
    r = handler.put(text="goodbye")
    new_id = id_of(r.body)

    deleted = handler.delete(id=new_id)
    assert "deleted" in deleted.body

    # MCP critic MINOR-C (round 1): soft-deleted refs raise ``Gone``
    # (distinct from ``NotFound`` for never-existed ids). The row is
    # still addressable at the SQL layer by clearing ``retired_at``.
    with pytest.raises(Gone, match="soft-deleted"):
        handler.get(id=new_id)


def test_delete_missing_raises(handler: MemoryHandler) -> None:
    with pytest.raises(NotFound):
        handler.delete(id=99999)


# ── gr503547: get(view='full'|'meta'|'body'|'index') aliases ──────────


def test_get_view_full_reads_as_default(handler: MemoryHandler) -> None:
    """``view='full'`` is the plain read under another name — run it and
    say so with the ``interpreted:`` line rather than refusing."""
    new_id = id_of(handler.put(text="a complete node").body)
    plain = handler.get(id=new_id)
    full = handler.get(id=new_id, view="full")
    # denonce: the record frame's per-response nonce differs per read (gr739333)
    assert (
        denonce(full.body)
        == f"interpreted: view='full' read as the default view\n{denonce(plain.body)}"
    )
    assert "a complete node" in full.body


def test_get_view_abstract_reads_as_default(handler: MemoryHandler) -> None:
    """gr823455: the paper-flavoured ``view='abstract'`` folds to the
    plain read with an ``interpreted:`` line, not an Unsupported."""
    new_id = id_of(handler.put(text="a complete node").body)
    plain = handler.get(id=new_id)
    r = handler.get(id=new_id, view="abstract")
    assert denonce(r.body) == (
        f"interpreted: view='abstract' read as the default view\n{denonce(plain.body)}"
    )


def test_get_view_trust_renders_the_stamp(handler: MemoryHandler) -> None:
    """gr823455 review: ``view='trust'`` is its own read — the trust
    block a bare get trails (``trust:`` stamp + sha, ``written:``,
    ``grounding:``), not a fold to the default view, which the
    dispatcher leaves stamp-less (the append runs only on
    ``view=None``)."""
    new_id = id_of(handler.put(text="a trusted node").body)
    r = handler.get(id=new_id, view="trust")
    assert r.body.startswith(
        "interpreted: view='trust' read as the node's trust stamp\n"
    )
    assert f"# me{new_id} trust" in r.body
    stamp = next(ln for ln in r.body.splitlines() if ln.startswith("trust: "))
    # the asked-for datum: the stamp and the sha edit(mode='trust')
    # names as expected_sha — the runnable consider call trails it.
    assert " · sha " in stamp
    assert '"mode": "trust"' in stamp


def test_get_view_trust_refuses_a_batch(handler: MemoryHandler) -> None:
    """``view='trust'`` is a single-node read — a batch refuses with
    the corrected call, like the other concrete views."""
    a = id_of(handler.put(text="node a").body)
    b = id_of(handler.put(text="node b").body)
    with pytest.raises(BadInput, match="requires one memory id"):
        handler.get(id=[a, b], view="trust")


def test_get_view_trust_through_dispatch_stamps_once(
    runtime_with_store: PrecisRuntime,
) -> None:
    """The gripe's call shape: dispatch serves the stamp the view names
    — exactly once (the dispatcher's bare-get append stays off a
    view= read, so the branch's own render is the whole story)."""
    out = runtime_with_store.dispatch(
        "put", {"kind": "memory", "text": "dispatch-stamped node"}
    )
    new_id = id_of(out)
    r = runtime_with_store.dispatch(
        "get", {"kind": "memory", "id": new_id, "view": "trust"}
    )
    assert r.count("trust: ") == 1
    assert " · sha " in r


def test_get_view_trust_omits_the_recipe_in_read_scope(
    handler: MemoryHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr823455 review: the stamp read runs the bare get's recipe
    policy — a read-scoped run cannot run the consider call, so
    ``view='trust'`` keeps the stamp and sha and drops the runnable
    edit (gr499041's read-scope suppression)."""
    new_id = id_of(handler.put(text="a trust stamp read in read scope").body)
    monkeypatch.setenv("PRECIS_MCP_READ_ONLY", "1")
    r = handler.get(id=new_id, view="trust")
    stamp = next(ln for ln in r.body.splitlines() if ln.startswith("trust: "))
    assert " · sha " in stamp
    assert '"mode": "trust"' not in r.body


def test_get_view_trust_serves_the_recipe_once_per_session(
    handler: MemoryHandler,
) -> None:
    """The recipe ledger keys the session, not the view: the first
    ``view='trust'`` serves the runnable call, every later one the
    stamp and sha alone (gr823455 review)."""
    from precis import serve_ledger
    from precis.utils.hint_ledger import _clear_for_tests

    _clear_for_tests()
    a = id_of(handler.put(text="first stamped node").body)
    b = id_of(handler.put(text="second stamped node").body)
    with serve_ledger.session_scope(object()):
        first = handler.get(id=a, view="trust")
        again = handler.get(id=a, view="trust")
        other = handler.get(id=b, view="trust")
    assert '"mode": "trust"' in first.body
    for r in (again, other):
        assert '"mode": "trust"' not in r.body
        assert " · sha " in r.body


def test_get_view_trust_shares_the_recipe_ledger_with_bare_gets(
    runtime_with_store: PrecisRuntime,
) -> None:
    """The once-per-session key is one template across surfaces: a
    bare get that already served the consider call leaves
    ``view='trust'`` the stamp and sha alone."""
    from precis import serve_ledger
    from precis.utils.hint_ledger import _clear_for_tests

    _clear_for_tests()
    out = runtime_with_store.dispatch(
        "put", {"kind": "memory", "text": "shared-ledger node"}
    )
    new_id = id_of(out)
    with serve_ledger.session_scope(object()):
        bare = runtime_with_store.dispatch("get", {"kind": "memory", "id": new_id})
        stamped = runtime_with_store.dispatch(
            "get", {"kind": "memory", "id": new_id, "view": "trust"}
        )
    assert '"mode": "trust"' in bare
    assert '"mode": "trust"' not in stamped
    assert " · sha " in stamped


def test_get_view_trust_survives_a_writer_lookup_failure(
    handler: MemoryHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr823455 review: writer attribution is best-effort — a
    ``written_line`` fault reads as a gap line, never a failed get."""
    new_id = id_of(handler.put(text="a node whose writers are opaque").body)

    def _boom(*_a: Any, **_k: Any) -> str | None:
        raise RuntimeError("writer ledger gone")

    monkeypatch.setattr("precis.runtime.trust_verb.written_line", _boom)
    r = handler.get(id=new_id, view="trust")
    assert "written: (lookup failed)" in r.body
    stamp = next(ln for ln in r.body.splitlines() if ln.startswith("trust: "))
    assert " · sha " in stamp


def test_get_view_trust_survives_a_stamp_lookup_failure(
    handler: MemoryHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A footer that cannot resolve reads as the gap line the
    renderer's docstring promises, never a failed get."""
    new_id = id_of(handler.put(text="an unlucky node").body)

    def _boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("trust store gone")

    monkeypatch.setattr("precis.runtime.trust_verb.trust_footer", _boom)
    r = handler.get(id=new_id, view="trust")
    assert "trust: (lookup failed)" in r.body


def test_get_view_body_reads_the_body_section(handler: MemoryHandler) -> None:
    """gr631571: ``view='body'`` is the ``~body`` section read — body
    prose alone, not the card + link rows it used to fold to."""
    new_id = id_of(handler.put(text="body is the node", title="t").body)
    tilde = handler.get(id=f"{new_id}~body")
    r = handler.get(id=new_id, view="body")
    assert denonce(r.body) == (
        f"interpreted: view='body' read as id='me{new_id}~body'\n{denonce(tilde.body)}"
    )
    assert "body is the node" in r.body
    assert "## outbound" not in r.body


def test_get_view_body_batch_maps_per_id(handler: MemoryHandler) -> None:
    """``view='body'`` on ``id=[...]`` maps the ``~body`` read per id."""
    a = id_of(handler.put(text="batch body a", title="ta").body)
    b = id_of(handler.put(text="batch body b", title="tb").body)
    r = handler.get(id=[a, b], view="body")
    assert f"# memory {a}~body" in r.body and f"# memory {b}~body" in r.body
    assert "batch body a" in r.body and "batch body b" in r.body


@pytest.mark.parametrize("view", ["links", "index"])
def test_get_batch_links_honours_max_bytes(handler: MemoryHandler, view: str) -> None:
    a = id_of(handler.put(text="link batch a").body)
    b = id_of(handler.put(text="link batch b").body)
    response = handler.get(id=[a, b], view=view, max_bytes=65536)
    assert response.result_count == 2
    assert response.stated_max_bytes == 65536
    assert "(batch, view='links')" in response.body
    with pytest.raises(BadInput, match="positive integer"):
        handler.get(id=[a, b], view=view, max_bytes=0)


def test_get_view_meta_renders_the_meta_view(handler: MemoryHandler) -> None:
    """gr631571: ``view='meta'`` is the shared meta view (gr613470) —
    the ref's meta dict as JSON, not the card fold."""
    new_id = id_of(
        handler.put(text="meta fixture", meta={"hook": "meta hook line"}).body
    )
    r = handler.get(id=new_id, view="meta")
    assert f"# memory {new_id} — meta" in r.body
    assert '"hook": "meta hook line"' in r.body


def test_get_batch_tilde_selector_ids(handler: MemoryHandler) -> None:
    """gr631571: ``id=[...]`` takes ``me<N>~<sel>`` elements — each
    renders its section read, plain elements the whole node."""
    a = id_of(handler.put(text="tilde batch a", title="ta").body)
    b = id_of(handler.put(text="tilde batch b", title="tb").body)
    r = handler.get(id=[f"me{a}~body", f"me{b}~body"])
    assert "# 2 memory (batch)" in r.body
    assert f"# memory {a}~body" in r.body and f"# memory {b}~body" in r.body
    assert "tilde batch a" in r.body and "tilde batch b" in r.body

    r = handler.get(id=[f"me{a}~body", b])
    assert f"# memory {a}~body" in r.body
    assert f"# memory {b}" in r.body and "tilde batch b" in r.body


def test_get_batch_tilde_selector_stringified_list(
    handler: MemoryHandler,
) -> None:
    """The bracketed-string form a stringified ``id=[...]`` arrives as
    (gr631571's actual call): parse it back to a batch."""
    a = id_of(handler.put(text="stringified a", title="ta").body)
    b = id_of(handler.put(text="stringified b", title="tb").body)
    r = handler.get(id=f"[me{a}~body, me{b}~body]")
    assert f"# memory {a}~body" in r.body and f"# memory {b}~body" in r.body
    r = handler.get(id=f"['me{a}~body', 'me{b}~body']")
    assert f"# memory {a}~body" in r.body and f"# memory {b}~body" in r.body


def test_get_batch_tilde_selector_misses_are_line_blocks(
    handler: MemoryHandler,
) -> None:
    """A missing ref or section is a one-line block, not a call error."""
    a = id_of(handler.put(text="selector miss anchor", title="t").body)
    r = handler.get(id=[f"me{a}~body", "me99999~body", f"me{a}~nope"])
    assert f"# memory {a}~body" in r.body
    assert "me99999~body  " in r.body
    assert f"me{a}~nope  no section ~'nope'" in r.body


def test_get_batch_tilde_selector_caps_like_plain_batch(
    handler: MemoryHandler,
) -> None:
    """The ``~<sel>`` route skips ``_coerce_ids``, so it enforces
    BATCH_ID_CAP itself — and names the same split in ``next=``."""
    ids: list[str | int] = [f"me{i}~body" for i in range(1, BATCH_ID_CAP + 2)]
    with pytest.raises(BadInput, match=f"at most {BATCH_ID_CAP}") as exc:
        handler.get(id=ids)
    nxt = str(exc.value.next)
    assert f'"id": {json.dumps(ids[:BATCH_ID_CAP])}' in nxt
    assert f'"id": {json.dumps(ids[BATCH_ID_CAP:])}' in nxt


def test_get_links_rel_filter(handler: MemoryHandler, store: Store) -> None:
    """gr631571: ``args={'rel': 'part-of'}`` narrows view='links' to one
    relation — the spec-roots-to-programme query the gripe needed."""
    root = id_of(handler.put(text="spec root").body)
    programme = id_of(handler.put(text="the programme").body)
    neighbour = id_of(handler.put(text="loose neighbour").body)
    store.add_link(src_ref_id=root, dst_ref_id=programme, relation="part-of")
    store.add_link(src_ref_id=root, dst_ref_id=neighbour, relation="related-to")

    r = handler.get(id=root, view="links", rel="part-of")
    assert "(rel=part-of)" in r.body
    assert f"me{programme}" in r.body
    assert f"me{neighbour}" not in r.body


def test_get_links_direction_filter(handler: MemoryHandler, store: Store) -> None:
    """``args={'direction': 'out'|'in'}`` renders only one side."""
    node = id_of(handler.put(text="linked node").body)
    parent = id_of(handler.put(text="its hub").body)
    child = id_of(handler.put(text="inbound fan").body)
    store.add_link(src_ref_id=node, dst_ref_id=parent, relation="part-of")
    store.add_link(src_ref_id=child, dst_ref_id=node, relation="related-to")

    out = handler.get(id=node, view="links", direction="out")
    assert "(direction=out)" in out.body
    assert "## outbound" in out.body and "## inbound" not in out.body
    assert f"me{parent}" in out.body and f"me{child}" not in out.body

    inb = handler.get(id=node, view="links", direction="in")
    assert "(direction=in)" in inb.body
    assert "## inbound" in inb.body and "## outbound" not in inb.body
    assert f"me{child}" in inb.body and f"me{parent}" not in inb.body


def test_get_links_direction_refused(handler: MemoryHandler) -> None:
    new_id = id_of(handler.put(text="x").body)
    with pytest.raises(BadInput, match="direction= must be"):
        handler.get(id=new_id, view="links", direction="up")


def test_get_links_filters_refused_on_other_views(handler: MemoryHandler) -> None:
    """rel=/of_kind=/direction= name view='links' options — on any other
    view they refuse rather than silently doing nothing."""
    new_id = id_of(handler.put(text="x").body)
    for kw in ({"rel": "part-of"}, {"of_kind": "todo"}, {"direction": "out"}):
        with pytest.raises(BadInput, match="only apply to memory view='links'"):
            handler.get(id=new_id, **kw)


def test_get_links_batch_rel_filter(handler: MemoryHandler, store: Store) -> None:
    """``id=[...], view='links', args={'rel': ...}`` filters every block."""
    a = id_of(handler.put(text="root a").body)
    b = id_of(handler.put(text="root b").body)
    hub = id_of(handler.put(text="one hub").body)
    other = id_of(handler.put(text="misc node").body)
    store.add_link(src_ref_id=a, dst_ref_id=hub, relation="part-of")
    store.add_link(src_ref_id=b, dst_ref_id=hub, relation="part-of")
    store.add_link(src_ref_id=a, dst_ref_id=other, relation="related-to")

    r = handler.get(id=[a, b], view="links", rel="part-of")
    assert r.body.count("(rel=part-of)") == 2
    assert f"me{hub}" in r.body and f"me{other}" not in r.body


def test_get_links_batch_paged_continuation_keeps_filters(
    handler: MemoryHandler, store: Store
) -> None:
    """A filtered links batch's ``more — next:`` call re-lists the
    unread ids *with* the args= selectors — resuming used to read the
    batch unfiltered."""
    wide = store.insert_ref(kind="memory", slug=None, title="wide", meta={}).id
    b = store.insert_ref(kind="memory", slug=None, title="b", meta={}).id
    c = store.insert_ref(kind="memory", slug=None, title="c", meta={}).id
    # One links-view block big enough to page: enough outbound part-of
    # edges to overflow the batch page cap (the explicit-read cap,
    # gr676312) on their own — rows are at least ~10 bytes each.
    from precis.handlers._numeric_ref import batch_view_page_cap

    n_edges = batch_view_page_cap() // 10 + 100
    for i in range(n_edges):
        leaf = store.insert_ref(kind="memory", slug=None, title=f"leaf {i}", meta={}).id
        store.add_link(src_ref_id=wide, dst_ref_id=leaf, relation="part-of")
    store.add_link(src_ref_id=b, dst_ref_id=wide, relation="part-of")
    store.add_link(src_ref_id=c, dst_ref_id=wide, relation="part-of")
    store.add_link(src_ref_id=b, dst_ref_id=c, relation="related-to")
    store.add_link(src_ref_id=c, dst_ref_id=b, relation="related-to")

    resp = handler.get(id=[wide, b, c], view="links", rel="part-of", direction="out")
    assert resp.result_count == 1
    assert (
        f"2 more — next: {render_verb('get', 'memory', id=[b, c], view='links', rel='part-of', direction='out')}"
        in resp.body
    )
    # Re-issuing the continuation stays filtered.
    rest = handler.get(id=[b, c], view="links", rel="part-of", direction="out")
    assert "(rel=part-of)" in rest.body
    assert "related-to" not in rest.body


def test_get_view_index_reads_as_links(handler: MemoryHandler) -> None:
    """``view='index'`` is the hub index — the links view."""
    victim = id_of(handler.put(text="indexed node").body)
    other = id_of(handler.put(text="neighbour").body)
    handler.link(id=victim, target=f"memory:{other}", rel="related-to")
    r = handler.get(id=victim, view="index")
    assert r.body.startswith("interpreted: view='index' read as view='links'")
    assert f"memory {victim} - links" in r.body


def test_get_view_bogus_still_refused(handler: MemoryHandler) -> None:
    new_id = id_of(handler.put(text="x").body)
    with pytest.raises(Unsupported) as exc:
        handler.get(id=new_id, view="bogus")
    assert "links" in (exc.value.options or [])


# ── gr503546: the Gone tombstone names the live successor ────────────


def test_gone_after_delete_with_reason_points_at_successor(
    handler: MemoryHandler, store: Store
) -> None:
    """``delete(reason='merged into meNNN')`` leaves the audit row the
    Gone reads: the error names the survivor and ``next`` is a get on it."""
    hub = id_of(handler.put(text="the hub everything merged into").body)
    victim = id_of(handler.put(text="a node merged away").body)

    handler.delete(id=victim, reason=f"merged into me{hub}")

    with pytest.raises(Gone) as exc:
        handler.get(id=victim)
    assert f"superseded by me{hub}" in str(exc.value)
    assert isinstance(exc.value.next, str) and f'"id": {hub}' in exc.value.next
    assert exc.value.next.splitlines()[0].startswith("get {")


def test_gone_after_delete_via_supersedes_edge(
    handler: MemoryHandler, store: Store
) -> None:
    """The link-then-delete idiom: an inbound ``supersedes`` edge is the
    trail even without a reason= or meta stamp."""
    survivor = id_of(handler.put(text="the consolidated node").body)
    victim = id_of(handler.put(text="the absorbed node").body)
    handler.link(id=survivor, target=f"memory:{victim}", rel="supersedes")

    handler.delete(id=victim)

    with pytest.raises(Gone) as exc:
        handler.get(id=victim)
    assert f"superseded by me{survivor}" in str(exc.value)


def test_gone_after_bare_delete_next_is_search(
    handler: MemoryHandler, store: Store
) -> None:
    """No trail at all → ``next`` is a search on the tombstone's title
    words (scoped by its SPACE tag), not only the SQL-layer sentence."""
    victim = id_of(handler.put(text="orbit decay notes for kepler station").body)

    handler.delete(id=victim)

    with pytest.raises(Gone) as exc:
        handler.get(id=victim)
    nxt = exc.value.next or ""
    assert isinstance(nxt, str)
    assert nxt.startswith('search {"t": "memory"')
    assert "orbit decay notes" in nxt
    assert "retired_at=NULL" in nxt


def _link_count(store: Store, ref_id: int) -> int:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM links WHERE src_ref_id = %s OR dst_ref_id = %s",
            (ref_id, ref_id),
        ).fetchone()
    assert row is not None
    return int(row[0])


def test_delete_removes_inbound_and_outbound_links(
    handler: MemoryHandler, store: Store
) -> None:
    """gr503031: a soft-deleted memory must not leave edges pointing at the
    tombstone — fisheye renders them as dead ends."""
    victim = id_of(handler.put(text="doomed thread node").body)
    a = id_of(handler.put(text="gotcha that qualifies it").body)
    b = id_of(handler.put(text="another qualifier").body)
    store.add_link(
        src_ref_id=a, dst_ref_id=victim, relation="qualifies", set_by="agent"
    )
    store.add_link(
        src_ref_id=b, dst_ref_id=victim, relation="qualifies", set_by="agent"
    )
    store.add_link(
        src_ref_id=victim, dst_ref_id=a, relation="related-to", set_by="agent"
    )

    r = handler.delete(id=victim)

    assert "deleted" in r.body
    assert "2 inbound" in r.body and "1 outbound" in r.body
    assert _link_count(store, victim) == 0
    assert store.links_for(a, direction="out") == []


def test_delete_migrates_links_to_meta_superseded_by(
    handler: MemoryHandler, store: Store
) -> None:
    """With ``meta.superseded_by`` set the edges move onto the successor —
    the same retarget ``supersede`` makes."""
    victim = id_of(handler.put(text="old node").body)
    succ = id_of(handler.put(text="survivor node").body)
    src = id_of(handler.put(text="citing gotcha").body)
    store.add_link(
        src_ref_id=src, dst_ref_id=victim, relation="qualifies", set_by="agent"
    )
    store.stamp_ref_meta(victim, {"superseded_by": succ})

    r = handler.delete(id=victim)

    assert f"migrated to memory id={succ}" in r.body
    inbound = store.links_for(succ, direction="in")
    assert any(
        link.src_ref_id == src and link.relation == "qualifies" for link in inbound
    )
    assert _link_count(store, victim) == 0


def test_dangling_links_finds_and_prunes_dead_edges(
    handler: MemoryHandler, store: Store
) -> None:
    """``precis memory prune-links``: retired/missing endpoints are listed;
    ``supersedes`` tombstone edges are kept by design."""
    live = id_of(handler.put(text="live node").body)
    dead = id_of(handler.put(text="doomed node").body)
    store.add_link(
        src_ref_id=live, dst_ref_id=dead, relation="related-to", set_by="agent"
    )
    store.add_link(
        src_ref_id=live, dst_ref_id=dead, relation="supersedes", set_by="agent"
    )
    # Seed the pre-fix state: retire_ref alone leaves the edges behind.
    store.retire_ref(dead)

    dangling = store.dangling_links()
    assert len(dangling) == 1
    assert dangling[0]["relation"] == "related-to"
    assert dangling[0]["dst_state"] == "retired"

    # dry-run lists and writes nothing
    out = cli_memory.render_prune_links(store, dry_run=True)
    assert f"{dead}" in out and "dry run" in out
    assert _link_count(store, dead) == 2

    out = cli_memory.render_prune_links(store, dry_run=False)
    assert "removed 1 dangling edge(s)" in out
    assert store.dangling_links() == []
    # the supersedes tombstone still stands
    assert any(
        link.relation == "supersedes" for link in store.links_for(live, direction="out")
    )


def test_search_finds_match(handler: MemoryHandler) -> None:
    handler.put(text="nitrate reduction on copper")
    handler.put(text="something completely different")

    r = handler.search(q="nitrate copper")
    assert "nitrate" in r.body
    assert "1 memory" in r.body


def test_search_no_match(handler: MemoryHandler) -> None:
    handler.put(text="hello world")
    r = handler.search(q="frobnicate")
    assert "no memory entries match" in r.body


@pytest.mark.parametrize("mode", [None, "lexical"])
def test_search_all_words_miss_suggests_refinement(
    handler: MemoryHandler, mode: str | None
) -> None:
    handler.put(text="Graphene nanoribbon fabrication")
    handler.put(text="Transistor channel length measurements")
    q = "graphene nanoribbon transistor channel length on-off ratio"

    miss = handler.search(q=q, mode=mode, page_size=15)
    assert miss.result_count == 0
    assert "No lexical match contains all query words" in miss.body
    assert "Try 1–2 distinctive words" in miss.body

    handler.put(text=q)
    hit = handler.search(q=q, mode=mode, page_size=15)
    assert hit.result_count == 1
    assert "No lexical match" not in hit.body


def test_search_verbatim_finds_exact_sentence(handler: MemoryHandler) -> None:
    """gr662452: verbatim search is the dedup gate the remember and
    search-first recipes trust. A full sentence that sits in a live
    body must surface — including LaTeX-heavy prose and sentences whose
    words KeyBERT never stored — or a "verbatim: no match" mints
    duplicates."""
    sentence = (
        "the rollback window closes when $\\nabla \\cdot \\mathbf{u} = 0$ "
        "holds across the merged mesh"
    )
    handler.put(text=f"Left: none.\n\n{sentence}", title="Rollback window")
    handler.put(text="an unrelated note about indexing", title="Unrelated")

    r = handler.search(q=sentence, mode="verbatim")
    assert "no memory entries match" not in r.body
    assert "Rollback window" in r.body
    assert "1 memory" in r.body

    # Absent the sentence, the answer is an honest no-match again.
    r = handler.search(q="this sentence is nowhere in the graph", mode="verbatim")
    assert "no memory entries match" in r.body


def test_tag_listing_names_size_for_sub_kb_memory(handler: MemoryHandler) -> None:
    """gr568219/gr573411: every listing row names a size — a sub-kB body
    reports decimal kB (``0.4kB``) instead of the blank cell ``size_cell``
    gives under 1 kB or the raw byte count shown before gr573411."""
    handler.put(text="x" * 353, tags=["sizetest"])
    r = handler.search(tags=["sizetest"])
    assert "0.4kB" in r.body


def test_search_requires_q(handler: MemoryHandler) -> None:
    with pytest.raises(BadInput):
        handler.search()
    with pytest.raises(BadInput):
        handler.search(q="   ")


# ---------------------------------------------------------------------------
# Card emission (dreaming foundation): memories become embeddable
# ---------------------------------------------------------------------------


def test_create_emits_memory_body_chunk(handler: MemoryHandler) -> None:
    """A new memory's prose lives in a ``memory_body`` chunk (``ord=0``), not
    ``refs.title`` (migration 0050). That chunk is the single embed source —
    the embed + chunk_keywords workers index it automatically, so semantic
    search finds true neighbours and dreams live in a chunk, not the header.
    The only other chunk is the title+hook header card (``ord=-1``), never the
    body prose (it would double-embed)."""
    body = "electrochemical CO2 reduction on copper"
    r = handler.put(text=body, title="CO2 reduction on Cu")
    new_id = id_of(r.body)
    with handler.store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ord, chunk_kind, text FROM chunks WHERE ref_id = %s ORDER BY ord",
            (new_id,),
        ).fetchall()
        title = conn.execute(
            "SELECT title FROM refs WHERE ref_id = %s", (new_id,)
        ).fetchone()
    assert rows == [
        (-1, "card_combined", "CO2 reduction on Cu"),
        (0, "memory_body", body),
    ]
    # The header is the short title, the prose is in the chunk.
    assert title == ("CO2 reduction on Cu",)


def test_create_attributes_touch_when_agentlog_env_set(
    handler: MemoryHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A memory create attributes its body chunk to the current run when
    ``PRECIS_CURRENT_AGENTLOG`` is set — so a dream's own memories walk
    back to the tick that wrote them (Slice B)."""
    from precis import agentlog

    log_id = agentlog.open_log(handler.store, source="dream", title="t")
    monkeypatch.setenv(agentlog.ENV_VAR, str(log_id))

    handler.put(text="a dream-spawned memory")

    links = handler.store.links_for(log_id, direction="out", relation="touched")
    assert len(links) == 1


def test_create_no_touch_and_no_error_without_agentlog_env(
    handler: MemoryHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No ``PRECIS_CURRENT_AGENTLOG`` (a normal agent/console create) is a
    silent no-op — no link, no error."""
    monkeypatch.delenv("PRECIS_CURRENT_AGENTLOG", raising=False)
    r = handler.put(text="an ordinary memory")
    assert "created memory me" in r.body
    with handler.store.pool.connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM links WHERE relation = 'touched'"
        ).fetchone()
    assert row is not None
    assert row[0] == 0


def test_create_derives_title_when_omitted(handler: MemoryHandler) -> None:
    """Omitting title= derives one from the body's first line (capped 80)."""
    body = "Copper facets steer CO2RED selectivity.\n\nThe (100) face favours…"
    r = handler.put(text=body)
    new_id = id_of(r.body)
    with handler.store.pool.connection() as conn:
        title = conn.execute(
            "SELECT title FROM refs WHERE ref_id = %s", (new_id,)
        ).fetchone()
    assert title == ("Copper facets steer CO2RED selectivity.",)


def test_upsert_card_combined_is_idempotent(store: Store) -> None:
    """Re-emitting replaces (DELETE+INSERT), never duplicates: a memory
    keeps exactly one ``ord=-1`` card, with the latest text."""
    ref = store.insert_ref(kind="memory", slug=None, title="first", meta={})
    store.chunks.upsert_card_combined(ref.id, "first")
    store.chunks.upsert_card_combined(ref.id, "second")
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ord, text FROM chunks WHERE ref_id = %s ORDER BY ord",
            (ref.id,),
        ).fetchall()
    assert rows == [(-1, "second")]


# ---------------------------------------------------------------------------
# supersede: the one guarded destructive merge (dreaming)
# ---------------------------------------------------------------------------


def _id_of(resp: Response) -> int:
    """Parse the id off a ``put`` create-ack (``...id=N``).

    Delegates to the shared :func:`tests.conftest.id_of` helper which
    handles trailing punctuation in the TOON ``Next:`` trailer
    (``delete(..., id=N)``) — historical inline ``rsplit("=", 1)[1]``
    parses broke when the trailer changed.
    """
    return id_of(resp.body)


def _new_id(resp: Response) -> int:
    """Parse the survivor id off a ``supersede`` ack (``...id=N (...)``)."""
    return id_of(resp.body)


def test_supersede_merges_and_soft_deletes(
    handler: MemoryHandler, store: Store
) -> None:
    a = _id_of(handler.put(text="nitrate reduces on copper"))
    b = _id_of(handler.put(text="copper reduces nitrate"))
    r = handler.supersede(merge_ids=[a, b], new_text="Cu reduces nitrate")
    new_id = _new_id(r)
    # survivor is a live memory carrying its text + DREAM:consolidated
    got = handler.get(id=new_id)
    assert "Cu reduces nitrate" in got.body
    assert any(str(t) == "DREAM:consolidated" for t in store.tags_for(new_id))
    # originals are soft-deleted and point back via supersedes edges
    assert store.get_ref(kind="memory", id=a) is None
    assert store.get_ref(kind="memory", id=b) is None
    sup = store.links_for(new_id, direction="out", relation="supersedes")
    assert {link.dst_ref_id for link in sup} == {a, b}
    superseded_a = store.get_ref(kind="memory", id=a, include_deleted=True)
    assert superseded_a is not None
    assert superseded_a.meta["superseded_by"] == new_id


def test_supersede_migrates_links(handler: MemoryHandler, store: Store) -> None:
    keep = _id_of(handler.put(text="keep this neighbour"))
    a = _id_of(handler.put(text="dup one"))
    b = _id_of(handler.put(text="dup two"))
    store.add_link(src_ref_id=a, dst_ref_id=keep, relation="related-to")
    new_id = _new_id(handler.supersede(merge_ids=[a, b], new_text="dup"))
    # a -> keep migrated onto survivor -> keep
    out = store.links_for(new_id, direction="out", relation="related-to")
    assert any(link.dst_ref_id == keep for link in out)
    # the original edge off `a` is gone (only the supersedes edge remains)
    assert not [
        link
        for link in store.links_for(a, relation="related-to")
        if link.relation == "related-to"
    ]


def test_supersede_default_tags_union(handler: MemoryHandler, store: Store) -> None:
    a = _id_of(handler.put(text="alpha", tags=["topic:co2"]))
    b = _id_of(handler.put(text="beta", tags=["confidence-strong"]))
    new_id = _new_id(handler.supersede(merge_ids=[a, b], new_text="ab"))
    tags = {str(t) for t in store.tags_for(new_id)}
    assert {"topic:co2", "confidence-strong", "DREAM:consolidated"} <= tags


def test_supersede_survivor_keeps_the_originals_space(
    handler: MemoryHandler, store: Store
) -> None:
    a = _id_of(handler.put(text="alpha", tags=["SPACE:repo-dev"]))
    b = _id_of(handler.put(text="beta", tags=["SPACE:repo-dev"]))
    new_id = _new_id(handler.supersede(merge_ids=[a, b], new_text="ab"))
    spaces = {str(t) for t in store.tags_for(new_id) if t.prefix == "SPACE"}
    assert spaces == {"SPACE:repo-dev"}


def test_supersede_refuses_a_merge_across_spaces(handler: MemoryHandler) -> None:
    a = _id_of(handler.put(text="alpha", tags=["SPACE:repo-dev"]))
    b = _id_of(handler.put(text="beta"))  # default SPACE:research
    with pytest.raises(BadInput, match="across spaces"):
        handler.supersede(merge_ids=[a, b], new_text="ab")


def test_supersede_requires_two_ids(handler: MemoryHandler) -> None:
    a = _id_of(handler.put(text="solo"))
    with pytest.raises(BadInput, match="2"):
        handler.supersede(merge_ids=[a], new_text="x")
    with pytest.raises(BadInput, match="2 distinct"):
        handler.supersede(merge_ids=[a, a], new_text="x")


def test_supersede_rejects_non_memory(handler: MemoryHandler, store: Store) -> None:
    a = _id_of(handler.put(text="a real memory"))
    todo = store.insert_ref(kind="todo", slug=None, title="not a memory", meta={})
    with pytest.raises(BadInput, match="not a live memory"):
        handler.supersede(merge_ids=[a, todo.id], new_text="x")


def test_supersede_is_compress_only(handler: MemoryHandler) -> None:
    a = _id_of(handler.put(text="short"))
    b = _id_of(handler.put(text="tiny"))
    with pytest.raises(BadInput, match="compress-only"):
        handler.supersede(merge_ids=[a, b], new_text="x" * 200)


def test_supersede_caps_merge_count(handler: MemoryHandler) -> None:
    ids = [_id_of(handler.put(text=f"dup {i}")) for i in range(11)]
    with pytest.raises(BadInput, match="caps at 10"):
        handler.supersede(merge_ids=ids, new_text="merged")


# ---------------------------------------------------------------------------
# Salience: memory search heats its card chunk (dreaming target signal)
# ---------------------------------------------------------------------------


def _card_last_seen(store: Store, ref_id: int) -> datetime:
    cids = store.chunks.card_chunk_ids([ref_id])
    assert len(cids) == 1
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT last_seen FROM chunks WHERE chunk_id = %s", (cids[0],)
        ).fetchone()
    assert row is not None
    return row[0]


def test_memory_search_bumps_card_salience(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _id_of(handler.put(text="copper nitrate reduction pathway"))
    before = _card_last_seen(store, mid)
    handler.search(q="copper nitrate")
    after = _card_last_seen(store, mid)
    assert after > before


def test_memory_search_does_not_bump_for_dream_actor(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _id_of(handler.put(text="palladium hydride storage capacity"))
    before = _card_last_seen(store, mid)
    with as_dream_actor():
        handler.search(q="palladium hydride")
    after = _card_last_seen(store, mid)
    assert after == before


# ---------------------------------------------------------------------------
# Through the runtime dispatcher
# ---------------------------------------------------------------------------


def test_runtime_create_memory(runtime_with_store: PrecisRuntime) -> None:
    out = runtime_with_store.dispatch("put", {"kind": "memory", "text": "via dispatch"})
    assert "created memory me" in out


def test_runtime_create_then_get(runtime_with_store: PrecisRuntime) -> None:
    create = runtime_with_store.dispatch(
        "put", {"kind": "memory", "text": "round trip"}
    )
    new_id = id_of(create)

    got = runtime_with_store.dispatch("get", {"kind": "memory", "id": new_id})
    assert "round trip" in got


def test_runtime_search_memory(runtime_with_store: PrecisRuntime) -> None:
    runtime_with_store.dispatch(
        "put", {"kind": "memory", "text": "kwargs vs modes decision"}
    )
    out = runtime_with_store.dispatch("search", {"kind": "memory", "q": "kwargs"})
    assert "kwargs" in out


def test_runtime_unknown_memory_renders_error(
    runtime_with_store: PrecisRuntime,
) -> None:
    out = runtime_with_store.dispatch("get", {"kind": "memory", "id": 99999})
    assert "[error:NotFound]" in out
    assert "next:" in out


def test_write_body_on_deleted_memory_names_search(
    handler: MemoryHandler,
) -> None:
    """M3 burn-down (gr494831): edit mid-delete refuses Gone with next=."""
    replica_id = id_of(handler.put(text="transient memory").body)
    handler.delete(id=replica_id)
    with pytest.raises(Gone) as exc:
        handler._write_body(replica_id, "after delete", new_title=None, meta_patch={})
    assert exc.value.next is not None
    assert 'search {"t": "memory"' in str(exc.value.next)


# ---------------------------------------------------------------------------
# meta={'hook': ...} — the index line of a SPACE:repo-dev memory
# ---------------------------------------------------------------------------


def test_put_meta_hook_is_stored(handler: MemoryHandler, store: Store) -> None:
    mid = id_of(handler.put(text="body", meta={"hook": "  one line  "}).body)
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.meta["hook"] == "one line"


def test_edit_meta_only_sets_the_hook(handler: MemoryHandler, store: Store) -> None:
    mid = id_of(handler.put(text="body stays").body)
    out = handler.edit(id=mid, meta={"hook": "now hooked"})
    assert "meta: hook" in out.body
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None
    assert ref.meta["hook"] == "now hooked"
    assert handler._body_text(ref) == "body stays"


def test_edit_hook_kwarg_sets_meta_hook(handler: MemoryHandler, store: Store) -> None:
    """gr538472: ``args={'hook': …}`` is the flat spelling of
    ``meta={'hook': …}`` — a metadata patch, no body arg needed."""
    mid = id_of(handler.put(text="body stays").body)
    out = handler.edit(id=mid, hook="flat hook")
    assert "meta: hook" in out.body
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None
    assert ref.meta["hook"] == "flat hook"
    assert handler._body_text(ref) == "body stays"


def test_edit_hook_kwarg_conflicts_with_meta_hook(handler: MemoryHandler) -> None:
    mid = id_of(handler.put(text="x").body)
    with pytest.raises(BadInput, match="passed twice"):
        handler.edit(id=mid, hook="one", meta={"hook": "two"})


@pytest.mark.parametrize("mode", ["replace", "find-replace", None])
def test_edit_meta_only_patches_in_no_anchor_modes(
    handler: MemoryHandler, store: Store, mode: str | None
) -> None:
    """gr538472: title/hook correct under either no-anchor mode when no
    find=/text= is given — explicit body modes still demand anchors."""
    mid = id_of(handler.put(text="body stays").body)
    kw: dict[str, Any] = {} if mode is None else {"mode": mode}
    out = handler.edit(id=mid, title="new title", hook="new hook", **kw)
    assert "meta: hook" in out.body and "new title" in out.body
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None
    assert (ref.title, ref.meta["hook"]) == ("new title", "new hook")
    assert handler._body_text(ref) == "body stays"


@pytest.mark.parametrize("mode", ["insert", "append", "delete"])
def test_edit_body_modes_still_demand_anchors_with_meta(
    handler: MemoryHandler, store: Store, mode: str
) -> None:
    """An anchor-less ``insert``/``append``/``delete`` call is malformed,
    not a metadata patch — the meta must not land."""
    mid = _make(handler)
    with pytest.raises(BadInput):
        handler.edit(id=mid, mode=mode, title="new title", hook="new hook")
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None
    assert ref.title == "anchored" and "hook" not in ref.meta


def test_put_on_existing_meta_refusal_names_the_meta_edit(
    handler: MemoryHandler,
) -> None:
    """gr538472: ``put(id=N, meta=…)`` refuses, but the ``next=`` now
    names the ``edit`` call that does fix title/hook."""
    mid = id_of(handler.put(text="x").body)
    with pytest.raises(BadInput, match="put creates new memories") as exc:
        handler.put(id=mid, meta={"hook": "fix me"})
    nxt = exc.value.next
    assert isinstance(nxt, str)
    assert (
        f"{render_verb('edit', 'memory', id=mid, title='<title>', hook='<one-line index>')}"
        in nxt
    )
    assert '"hook"' in nxt and '"title"' in nxt


def test_runtime_edit_routes_hook_args_to_the_handler(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """gr538472: ``args={'title': …, 'hook': …}`` flattens through the
    verb layer and lands as a metadata patch."""
    mid = id_of(
        runtime_with_store.dispatch(
            "put", {"kind": "memory", "text": "via the verb layer"}
        )
    )
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "memory",
            "id": mid,
            "__extras__": {"title": "verb title", "hook": "verb hook"},
        },
    )
    assert "[error" not in out, out
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None
    assert (ref.title, ref.meta["hook"]) == ("verb title", "verb hook")


def test_edit_meta_type_is_validated(handler: MemoryHandler, store: Store) -> None:
    mid = id_of(handler.put(text="body").body)
    handler.edit(id=mid, meta={"type": "reference"})
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.meta["type"] == "reference"
    with pytest.raises(BadInput, match="meta\\['type'\\]"):
        handler.edit(id=mid, meta={"type": "bogus"})


def test_meta_type_error_names_section_tag_axis(
    handler: MemoryHandler, store: Store
) -> None:
    """gr484231: agents write the repo-dev section vocabulary into
    ``meta['type']``; the error must point at the tag axis."""
    mid = id_of(handler.put(text="x", title="m").body)
    with pytest.raises(BadInput) as exc:
        handler.edit(id=mid, meta={"type": "gotcha"})
    nxt = exc.value.next
    assert isinstance(nxt, str) and "section:" in nxt


def test_edit_meta_with_text_rewrites_both(
    handler: MemoryHandler, store: Store
) -> None:
    mid = id_of(handler.put(text="v1", meta={"hook": "old"}).body)
    handler.edit(id=mid, text="v2", meta={"hook": "new"})
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None
    assert (handler._body_text(ref), ref.meta["hook"]) == ("v2", "new")


# ---------------------------------------------------------------------------
# meta={'expires': ...} — the declared expiry (SPACE:scratch sweep override,
# gr568398); normalized to an absolute Z-labelled instant at write
# ---------------------------------------------------------------------------


def test_put_meta_expires_stores_an_absolute_instant(
    handler: MemoryHandler, store: Store
) -> None:
    mid = id_of(handler.put(text="body", meta={"expires": "2030-01-02"}).body)
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.meta["expires"] == "2030-01-02T00:00:00Z"


def test_put_meta_expires_duration_resolves_at_write(
    handler: MemoryHandler, store: Store
) -> None:
    mid = id_of(handler.put(text="body", meta={"expires": "30d"}).body)
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None
    expires = datetime.fromisoformat(ref.meta["expires"].replace("Z", "+00:00"))
    assert expires > datetime.now(UTC) + timedelta(days=29)


def test_edit_meta_expires_patches(handler: MemoryHandler, store: Store) -> None:
    mid = id_of(handler.put(text="body").body)
    handler.edit(id=mid, meta={"expires": "12h"})
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None
    expires = datetime.fromisoformat(ref.meta["expires"].replace("Z", "+00:00"))
    assert expires > datetime.now(UTC) + timedelta(hours=11)


def test_meta_expires_rejects_unparseable(handler: MemoryHandler) -> None:
    with pytest.raises(BadInput, match="meta\\['expires'\\]"):
        handler.put(text="body", meta={"expires": "whenever"})


def test_get_and_put_ack_show_expiry(handler: MemoryHandler, store: Store) -> None:
    """The create ack and the single-ref read end with the same computed
    expiry line — writer-set TTL or shape default; standing nodes get none
    (gr676320). The line names the actor and the outcome, not just a bare
    date (gr746642)."""
    ack = handler.put(text="transient note body", meta={"expires": "2030-12-01"})
    line1 = (
        "review due 2030-12-01 (writer-set date; garden review/compact) "
        "— see precis-architecture-help"
    )
    assert line1 in ack.body
    memory_id = id_of(ack.body)
    linked_id = id_of(handler.put(text="a linked fact").body)
    store.add_link(src_ref_id=memory_id, dst_ref_id=linked_id, relation="related-to")
    got = handler.get(id=memory_id).body
    assert "Links" in got
    # the record close tag now trails the card's last fact line (gr739333)
    assert got.rstrip().splitlines()[-2] == line1

    ack2 = handler.put(text="Left: none\n\nthread body text", tags=["section:threads"])
    line2 = "retires from recall on the next thread sweep (rule a) — see precis-architecture-help"
    assert line2 in ack2.body
    # same close-tag trail as the first card (gr739333)
    assert handler.get(id=id_of(ack2.body)).body.rstrip().splitlines()[-2] == line2

    scratch = handler.put(
        text="Left: none",
        tags=["section:threads", "SPACE:scratch"],
        meta={"expires": "2030-12-01"},
    )
    assert (
        "scratch sweep retires from recall on or after 2030-12-01 (rule s)"
        in scratch.body
    )

    active = handler.put(text="Left: carry on", tags=["section:threads"])
    assert "thread sweep asks extend/retire/transfer; stays in recall" in active.body

    ack3 = handler.put(text="a durable standing fact")
    assert "expires:" not in ack3.body
    assert "review due" not in ack3.body
    assert "expires:" not in handler.get(id=id_of(ack3.body)).body


def test_thread_put_without_left_line_warns(handler: MemoryHandler) -> None:
    """gr746642: a section:threads node without a 'Left: …' first line
    gets a warning in the create ack — the sweep reads that line as the
    node's resume state."""
    ack = handler.put(text="an idea with no resume marker", tags=["section:threads"])
    assert "warn: section:threads node without a 'Left: …' first line" in ack.body

    ack2 = handler.put(text="Left: port the sync\n\nBody.", tags=["section:threads"])
    assert "warn:" not in ack2.body


def test_stale_thread_with_pending_ask_says_ask_pending_not_a_past_date(
    handler: MemoryHandler, store: Store
) -> None:
    """Review finding on td775760: a thread already past 14 days with a
    pending decision ask read 'review due <past date>' — the date had
    passed, so the footer described a deadline that no longer means
    anything. It names the live state instead: the ask is pending in
    the daily review."""
    from precis.workers.memory_thread_sweep import run_memory_thread_sweep_pass

    tid = id_of(
        handler.put(text="Left: hold\n\nDetail.", tags=["section:threads"]).body
    )
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET updated_at = now() - make_interval(days => 20) "
            "WHERE ref_id = %s",
            (tid,),
        )
        conn.commit()

    assert run_memory_thread_sweep_pass(store).ok == 1
    body = handler.get(id=tid).body
    assert "ask pending in the daily review" in body
    assert "extend / retire / transfer" in body
    assert "review due" not in body


@pytest.mark.parametrize("meta", [{}, {"expires": "2020-01-01"}])
def test_dream_expiry_is_hidden(
    handler: MemoryHandler, store: Store, meta: dict[str, str]
) -> None:
    ack = handler.put(
        text="a speculative thread",
        tags=["DREAM:speculative", "section:threads"],
        meta=meta,
    )
    mid = id_of(ack.body)
    assert "expires:" not in ack.body
    assert "expires:" not in handler.get(id=mid).body
    table = handler._render_hits_table([store.fetch_refs_by_ids([mid])[mid]])
    assert "exp" not in table.splitlines()[0]


def test_hits_table_marks_expiry_and_expired(
    handler: MemoryHandler, store: Store
) -> None:
    """The list view's ``exp`` column shows the date, or ``EXPIRED`` past
    it, and disappears entirely when no hit carries an expiry."""
    fresh = id_of(
        handler.put(text="fresh transient", meta={"expires": "2030-12-01"}).body
    )
    stale = id_of(
        handler.put(text="stale transient", meta={"expires": "2020-01-01"}).body
    )
    standing = id_of(handler.put(text="a durable standing fact").body)
    refs = store.fetch_refs_by_ids([fresh, stale, standing])
    table = handler._render_hits_table([refs[fresh], refs[stale], refs[standing]])
    assert "2030-12-01" in table
    assert "EXPIRED" in table

    table_none = handler._render_hits_table([refs[standing]])
    assert "exp" not in table_none.splitlines()[0]


@pytest.mark.parametrize(
    "bad",
    [
        {"slug": "x"},
        {"order": "third"},
        {"order": True},
        {"hook": 5},
        {"hook": "two\nlines"},
        {"hook": "   "},
        {"hook": ""},
        "not-a-dict",
    ],
)
def test_bad_meta_raises_on_put_and_edit(
    handler: MemoryHandler, store: Store, bad: Any
) -> None:
    mid = id_of(handler.put(text="victim").body)
    with pytest.raises(BadInput):
        handler.put(text="never created", meta=bad)
    with pytest.raises(BadInput):
        handler.edit(id=mid, meta=bad)
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and "hook" not in ref.meta
    assert len(store.list_refs(kind="memory", limit=100)) == 1


def test_bad_meta_key_names_the_allowed_keys(handler: MemoryHandler) -> None:
    with pytest.raises(
        BadInput, match=r"allowed keys: \['hook', 'type', 'expires', 'order'\]"
    ):
        handler.put(text="x", meta={"nope": "y"})


def test_edge_meta_keys_without_link_name_the_edge_route(
    handler: MemoryHandler,
) -> None:
    """gr725289: edge-annotation keys refused without link= must point at
    the put(link=...) route, not just the bare node-meta allowlist."""
    with pytest.raises(BadInput) as excinfo:
        handler.put(
            text="x",
            meta={"model": "m", "prompt_version": "p", "run_id": "r", "why": "w"},
        )
    assert "annotate the creation edge" in str(excinfo.value.next)


def test_edit_edge_meta_keys_do_not_recommend_put(
    handler: MemoryHandler,
) -> None:
    """The put(link=...) hint is creation-only: an edit must not be steered
    into minting a second memory."""
    mid = id_of(handler.put(text="body").body)
    with pytest.raises(BadInput) as excinfo:
        handler.edit(id=mid, meta={"why": "w"})
    assert "put(" not in str(excinfo.value.next)


# ---------------------------------------------------------------------------
# args={'scratch_for': '<owner>'} — the task-scratch pair (gr605669):
# SPACE:scratch + scratch-for:<owner> in one call
# ---------------------------------------------------------------------------


def _space_and_owner_tags(store: Store, mid: int) -> list[str]:
    return sorted(str(t) for t in store.tags_for(mid))


def test_put_scratch_for_stamps_the_task_scratch_pair(
    handler: MemoryHandler, store: Store
) -> None:
    """gr605669: ``scratch_for`` stamps ``SPACE:scratch`` + the owner tag
    in one call — and the closed-axis replace evicts the default
    ``SPACE:research``, leaving scratch the only partition the sweep
    (and a sibling task's recall) sees."""
    mid = id_of(handler.put(text="probe", scratch_for="td575121").body)
    tags = _space_and_owner_tags(store, mid)
    assert "SPACE:scratch" in tags
    assert "scratch-for:td575121" in tags
    assert "SPACE:research" not in tags


def test_put_scratch_for_owner_folds_case_and_prefix(
    handler: MemoryHandler, store: Store
) -> None:
    mid = id_of(handler.put(text="x", scratch_for="scratch-for:TD575121").body)
    assert "scratch-for:td575121" in _space_and_owner_tags(store, mid)


def test_put_scratch_for_reaches_the_handler_through_args(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """The ``args=`` channel flattens into the handler kwarg — the shape
    the skill documents."""
    out = runtime_with_store.dispatch(
        "put",
        {
            "kind": "memory",
            "text": "probe via args",
            "__extras__": {"scratch_for": "td575121"},
        },
    )
    mid = id_of(out)
    tags = _space_and_owner_tags(store, mid)
    assert "SPACE:scratch" in tags
    assert "scratch-for:td575121" in tags


def test_put_scratch_for_idempotent_with_explicit_tags(
    handler: MemoryHandler, store: Store
) -> None:
    mid = id_of(
        handler.put(
            text="x",
            tags=["SPACE:scratch", "scratch-for:td575121", "topic-x"],
            scratch_for="td575121",
        ).body
    )
    tags = _space_and_owner_tags(store, mid)
    assert tags.count("SPACE:scratch") == 1
    assert "scratch-for:td575121" in tags
    assert "topic-x" in tags


def test_put_scratch_for_refuses_a_conflicting_space(
    handler: MemoryHandler,
) -> None:
    with pytest.raises(BadInput, match="SPACE"):
        handler.put(text="x", tags=["SPACE:research"], scratch_for="td575121")


def test_put_scratch_for_refuses_a_second_owner(handler: MemoryHandler) -> None:
    with pytest.raises(BadInput, match="one task owns"):
        handler.put(text="x", tags=["scratch-for:td606761"], scratch_for="td575121")


def test_put_scratch_for_refuses_an_untags_clash(handler: MemoryHandler) -> None:
    with pytest.raises(BadInput, match="untags"):
        handler.put(text="x", untags=["SPACE:scratch"], scratch_for="td575121")


# Conflict checks compare the *stored* tag form (td607021):
# ``Tag.parse_strict`` strips the ``OPEN:`` display sentinel and folds
# open-tag case, so a raw-spelling check would let a second owner or a
# foreign space land beside the pair ``scratch_for`` stamps.


@pytest.mark.parametrize(
    "tag",
    ["OPEN:scratch-for:td606761", "Scratch-For:td606761", "scratch-for:TD606761"],
)
def test_put_scratch_for_refuses_a_stored_second_owner(
    handler: MemoryHandler, tag: str
) -> None:
    with pytest.raises(BadInput, match="one task owns"):
        handler.put(text="x", tags=[tag], scratch_for="td575121")


def test_put_scratch_for_refuses_a_stored_foreign_space(
    handler: MemoryHandler,
) -> None:
    # ``personal`` canonicalises to ``SPACE:personal`` (gr802627) — a
    # foreign space under a spelling the raw-string check would miss.
    with pytest.raises(BadInput, match="SPACE"):
        handler.put(text="x", tags=["personal"], scratch_for="td575121")


def test_put_scratch_for_open_space_spelling_is_not_a_space(
    handler: MemoryHandler, store: Store
) -> None:
    """``OPEN:SPACE:repo-dev`` resolves to the stored open tag
    ``space:repo-dev`` (gr802627 review) — it pins no ``SPACE:`` axis,
    so it writes through beside the scratch pair rather than reading
    as a foreign space."""
    mid = id_of(
        handler.put(text="x", tags=["OPEN:SPACE:repo-dev"], scratch_for="td575121").body
    )
    stored = {(t.namespace, t.prefix, t.value) for t in store.tags_for(mid)}
    assert ("open", None, "space:repo-dev") in stored
    assert ("closed", "SPACE", "scratch") in stored
    assert not any(
        ns == "closed" and p == "SPACE" and v != "scratch" for ns, p, v in stored
    )


def test_put_scratch_for_refuses_an_untags_clash_stored(
    handler: MemoryHandler,
) -> None:
    with pytest.raises(BadInput, match="untags"):
        handler.put(
            text="x",
            untags=["OPEN:scratch-for:td575121"],
            scratch_for="td575121",
        )


def test_put_scratch_for_idempotent_with_stored_pair_spellings(
    handler: MemoryHandler, store: Store
) -> None:
    """The pair under canonicalising spellings — a bare ``scratch``
    flag resolves to ``SPACE:scratch`` on this kind (gr802627) and a
    case-folded owner folds to the same ``scratch-for:`` row — dedupes
    to the pair, never a refusal or a second stored row."""
    mid = id_of(
        handler.put(
            text="x",
            tags=["scratch", "scratch-for:TD575121"],
            scratch_for="td575121",
        ).body
    )
    tags = _space_and_owner_tags(store, mid)
    assert tags.count("SPACE:scratch") == 1
    assert tags.count("scratch-for:td575121") == 1


@pytest.mark.parametrize("owner", ["575121", "not-an-owner", "td", "td1 extra"])
def test_put_scratch_for_refuses_a_bad_owner(
    handler: MemoryHandler, owner: str
) -> None:
    with pytest.raises(BadInput, match="scratch_for"):
        handler.put(text="x", scratch_for=owner)


def test_edit_with_nothing_to_change_names_meta(handler: MemoryHandler) -> None:
    mid = id_of(handler.put(text="x").body)
    with pytest.raises(
        BadInput, match="text=, title=, hook=, rule=, warrant=, or meta="
    ):
        handler.edit(id=mid)
    with pytest.raises(
        BadInput, match="text=, title=, hook=, rule=, warrant=, or meta="
    ):
        handler.edit(id=mid, meta={})


def test_runtime_put_and_edit_route_meta_to_the_handler(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    # The verb layer sends put's meta= as a flat key and edit's through the
    # ``__extras__`` channel (tools/core.py); both reach the handler.
    created = runtime_with_store.dispatch(
        "put",
        {
            "kind": "memory",
            "text": "via the verb layer",
            "tags": ["SPACE:repo-dev"],
            "meta": {"hook": "put hook"},
        },
    )
    mid = id_of(created)
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.meta["hook"] == "put hook"

    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "memory",
            "id": mid,
            "mode": "replace",
            "__extras__": {"meta": {"hook": "edit hook"}},
        },
    )
    assert "[error" not in out and "meta: hook" in out
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.meta["hook"] == "edit hook"

    bad = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "memory",
            "id": mid,
            "mode": "replace",
            "__extras__": {"meta": {"slug": "x"}},
        },
    )
    assert "[error:BadInput]" in bad and "allowed keys" in bad


def test_kindspec_supports_get_search_put(runtime_with_store: PrecisRuntime) -> None:
    handler = runtime_with_store.hub.handler_for("memory")
    assert handler is not None
    assert handler.spec.is_numeric is True
    assert handler.spec.supports_get is True
    assert handler.spec.supports_search is True
    assert handler.spec.supports_put is True
    assert handler.spec.supports_delete is True
    assert handler.spec.supports_tag is True
    assert handler.spec.supports_link is True


# ---------------------------------------------------------------------------
# edit(mode='find-replace' | 'insert') — anchored body edits
# ---------------------------------------------------------------------------

_BODY = "alpha path /old/dir\nbeta line\ngamma tail"


def _make(handler: MemoryHandler, text: str = _BODY) -> int:
    return id_of(handler.put(text=text, title="anchored").body)


def _body(handler: MemoryHandler, store: Store, mid: int) -> str:
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None
    return handler._body_text(ref)


def test_find_replace_unique_hit(handler: MemoryHandler, store: Store) -> None:
    mid = _make(handler)
    out = handler.edit(id=mid, mode="find-replace", find="/old/dir", text="/new/dir")
    assert f"edited body of memory id={mid}" in out.body
    assert _body(handler, store, mid) == _BODY.replace("/old/dir", "/new/dir")
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.title == "anchored"


def test_find_replace_ambiguous_raises_with_candidates(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler, "foo one\nfoo two\nbar")
    with pytest.raises(BadInput, match=r"2 matches") as exc:
        handler.edit(id=mid, mode="find-replace", find="foo", text="baz")
    assert "L1" in str(exc.value) and "L2" in str(exc.value)
    assert _body(handler, store, mid) == "foo one\nfoo two\nbar"


def test_find_replace_not_found_raises(handler: MemoryHandler) -> None:
    mid = _make(handler)
    with pytest.raises(BadInput, match="not found"):
        handler.edit(id=mid, mode="find-replace", find="nonexistent", text="x")


def test_find_replace_match_all(handler: MemoryHandler, store: Store) -> None:
    mid = _make(handler, "foo one\nfoo two\nbar")
    handler.edit(id=mid, mode="find-replace", find="foo", text="baz", match="all")
    assert _body(handler, store, mid) == "baz one\nbaz two\nbar"


def test_find_replace_match_first_nth_and_anchors(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler, "foo one\nfoo two\nfoo three")
    handler.edit(id=mid, mode="find-replace", find="foo", text="X", match="first")
    assert _body(handler, store, mid) == "X one\nfoo two\nfoo three"
    handler.edit(id=mid, mode="find-replace", find="foo", text="Y", match="nth", nth=2)
    assert _body(handler, store, mid) == "X one\nfoo two\nY three"
    handler.edit(id=mid, mode="find-replace", find="foo", text="Z", after=" two")
    assert _body(handler, store, mid) == "X one\nZ two\nY three"


@pytest.mark.parametrize(
    ("where", "text", "expected"),
    [
        ("before", "NEW ", "alpha NEW path /old/dir\nbeta line\ngamma tail"),
        ("after", " NEW", "alpha path NEW /old/dir\nbeta line\ngamma tail"),
    ],
)
def test_insert_before_after(
    handler: MemoryHandler, store: Store, where: str, text: str, expected: str
) -> None:
    mid = _make(handler)
    out = handler.edit(id=mid, mode="insert", find="path", text=text, where=where)
    assert f"inserted into body of memory id={mid}" in out.body
    assert _body(handler, store, mid) == expected


def test_insert_requires_where(handler: MemoryHandler) -> None:
    mid = _make(handler)
    with pytest.raises(BadInput, match="where="):
        handler.edit(id=mid, mode="insert", find="beta", text="x")


def test_append_tacks_text_onto_body_end(handler: MemoryHandler, store: Store) -> None:
    """``mode='append'`` — the word agents reach for when updating a
    thread/resume node (gr484228) — needs no anchor."""
    mid = _make(handler)
    out = handler.edit(id=mid, mode="append", text="delta line")
    assert f"appended to body of memory id={mid}" in out.body
    assert _body(handler, store, mid) == _BODY + "\n\ndelta line"


def test_append_requires_text(handler: MemoryHandler) -> None:
    mid = _make(handler)
    with pytest.raises(BadInput, match="requires text="):
        handler.edit(id=mid, mode="append")


def test_append_takes_no_anchors(handler: MemoryHandler, store: Store) -> None:
    mid = _make(handler)
    with pytest.raises(BadInput, match="no anchors"):
        handler.edit(id=mid, mode="append", find="beta", text="x")
    assert _body(handler, store, mid) == _BODY


def test_append_dry_run_writes_nothing(handler: MemoryHandler, store: Store) -> None:
    mid = _make(handler)
    out = handler.edit(id=mid, mode="append", text="delta line", dry_run=True)
    assert "DRY RUN" in out.body
    assert "+delta line" in out.body
    assert _body(handler, store, mid) == _BODY


def test_empty_text_deletes_the_matched_span(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler)
    handler.edit(id=mid, mode="find-replace", find="beta line\n", text="")
    assert _body(handler, store, mid) == "alpha path /old/dir\ngamma tail"


def test_edit_yielding_empty_body_is_bad_input(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler, "only this")
    with pytest.raises(BadInput, match="empty body"):
        handler.edit(id=mid, mode="find-replace", find="only this", text="")
    assert _body(handler, store, mid) == "only this"


# ---------------------------------------------------------------------------
# gr688478 — relaxed anchor retry for retype drift
# ---------------------------------------------------------------------------


def test_find_replace_relaxed_whitespace_drift(
    handler: MemoryHandler, store: Store
) -> None:
    """The body holds a double space; the agent retyped one — the folded
    retry still finds the anchor and splices the raw span."""
    mid = _make(handler, "alpha  path\nbeta line\ngamma tail")
    handler.edit(id=mid, mode="find-replace", find="alpha path", text="new")
    assert _body(handler, store, mid) == "new\nbeta line\ngamma tail"


def test_find_replace_relaxed_quotes_and_nbsp(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler, "it’s “quoted”\u00a0text tail")
    handler.edit(id=mid, mode="find-replace", find='it\'s "quoted" text', text="X")
    assert _body(handler, store, mid) == "X tail"


def test_insert_relaxed_anchor(handler: MemoryHandler, store: Store) -> None:
    mid = _make(handler)
    handler.edit(id=mid, mode="insert", find="beta  line", text=" INS", where="after")
    assert (
        _body(handler, store, mid) == "alpha path /old/dir\nbeta line INS\ngamma tail"
    )


@pytest.mark.parametrize("batch", [False, True])
def test_find_replace_retries_when_only_context_drifts(
    handler: MemoryHandler, store: Store, batch: bool
) -> None:
    mid = _make(handler, "prefix target suffix\nother target suffix")
    if batch:
        handler.edit(
            id=mid,
            ops=[
                {
                    "find": "target",
                    "text": "new",
                    "after": "  suffix",
                    "before": "prefix ",
                }
            ],
        )
    else:
        handler.edit(
            id=mid, mode="find-replace", find="target", text="new", before="prefix  "
        )
    assert _body(handler, store, mid) == "prefix new suffix\nother target suffix"


def test_find_replace_prefers_complete_literal_anchor(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler, "prefix  target\nprefix target")
    handler.edit(
        id=mid, mode="find-replace", find="target", text="new", before="prefix "
    )
    assert _body(handler, store, mid) == "prefix  target\nprefix new"


def test_find_replace_relaxed_ambiguity_still_errors(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler, "foo\u00a0one\nfoo  two\nbar")
    with pytest.raises(BadInput, match="2 matches"):
        handler.edit(id=mid, mode="find-replace", find="foo", text="x")
    assert _body(handler, store, mid) == "foo\u00a0one\nfoo  two\nbar"


def test_find_replace_relaxed_exact_body_drops_echo(
    handler: MemoryHandler, store: Store
) -> None:
    """A folded find covering the whole displayed body is still the
    full-body rewrite: the hidden title echo does not survive it."""
    mid = _derived(handler, "Echo Title\n\nrest prose")
    handler.edit(id=mid, mode="find-replace", find="rest  prose", text="new body")
    assert _body(handler, store, mid) == "new body"
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.title == "Echo Title"


def test_find_replace_relaxed_miss_still_errors(handler: MemoryHandler) -> None:
    mid = _make(handler)
    with pytest.raises(BadInput, match="not found"):
        handler.edit(id=mid, mode="find-replace", find="totally absent words", text="x")


def test_find_replace_miss_on_title_points_at_title_arg(handler: MemoryHandler) -> None:
    mid = id_of(handler.put(text="body prose here", title="A distinct title").body)
    with pytest.raises(BadInput, match="title") as exc:
        handler.edit(id=mid, mode="find-replace", find="A distinct title", text="x")
    assert "title=" in str(exc.value)


def test_find_replace_ellipsis_anchor_explains_truncation(
    handler: MemoryHandler,
) -> None:
    mid = _make(handler)
    with pytest.raises(BadInput, match="ellipsis"):
        handler.edit(id=mid, mode="find-replace", find="gamma tail…", text="x")


# ---------------------------------------------------------------------------
# gr538501 — a body edit that moves the first line re-derives a derived title
# ---------------------------------------------------------------------------


def _derived(handler: MemoryHandler, text: str) -> int:
    return id_of(handler.put(text=text).body)


def test_find_replace_first_line_rederives_derived_title(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _derived(handler, "old lead\nkept tail")
    out = handler.edit(id=mid, mode="find-replace", find="old lead", text="new lead")
    assert "title re-derived: 'new lead'" in out.body
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.title == "new lead"


def test_replace_first_line_rederives_derived_title(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _derived(handler, "old lead\nkept tail")
    out = handler.edit(id=mid, mode="replace", text="new lead\nkept tail")
    assert "title re-derived: 'new lead'" in out.body
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.title == "new lead"


def test_explicit_title_in_same_call_wins_over_rederivation(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _derived(handler, "old lead\nkept tail")
    out = handler.edit(
        id=mid, mode="replace", text="new lead\nkept tail", title="kept header"
    )
    assert "title now: 'kept header'" in out.body
    assert "re-derived" not in out.body
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.title == "kept header"


def test_hand_set_title_survives_a_first_line_edit(
    handler: MemoryHandler, store: Store
) -> None:
    """A title that never was the body's derivation isn't stale — a
    first-line edit leaves it alone (gr538501)."""
    mid = id_of(handler.put(text="lead line\ntail", title="hand set").body)
    handler.edit(id=mid, mode="find-replace", find="lead line", text="moved lead")
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.title == "hand set"


def test_body_edit_below_the_first_line_keeps_derived_title(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _derived(handler, "lead line\nold tail")
    handler.edit(id=mid, mode="find-replace", find="old tail", text="new tail")
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.title == "lead line"


def test_ops_edit_first_line_rederives_derived_title(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _derived(handler, "old lead\nkept tail")
    out = handler.edit(id=mid, ops=[{"find": "old lead", "text": "new lead"}])
    assert "title re-derived: 'new lead'" in out.body
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.title == "new lead"


def test_dry_run_writes_nothing(handler: MemoryHandler, store: Store) -> None:
    mid = _make(handler)
    before_ids = [c.id for c in store.chunks.list_chunks_for_ref(mid)]
    out = handler.edit(
        id=mid, mode="find-replace", find="/old/dir", text="/new/dir", dry_run=True
    )
    assert "DRY RUN" in out.body
    assert "-alpha path /old/dir" in out.body
    assert "+alpha path /new/dir" in out.body
    assert _body(handler, store, mid) == _BODY
    assert [c.id for c in store.chunks.list_chunks_for_ref(mid)] == before_ids
    with store.tx() as conn:
        events = conn.execute(
            "SELECT count(*) FROM ref_events WHERE ref_id=%s AND event='body_replaced'",
            (mid,),
        ).fetchone()
    assert events is not None and events[0] == 0


def test_dry_run_full_mode(handler: MemoryHandler, store: Store) -> None:
    mid = _make(handler)
    out = handler.edit(
        id=mid, mode="find-replace", find="beta", text="BETA", dry_run="full"
    )
    assert "BETA line" in out.body
    assert _body(handler, store, mid) == _BODY


def test_dry_run_diff_separates_last_lines_without_trailing_newline(
    handler: MemoryHandler, store: Store
) -> None:
    """gr568376: a body with no trailing newline must not glue the last
    ``-`` and ``+`` diff lines together."""
    mid = _make(handler, "head\nold tail")
    out = handler.edit(
        id=mid,
        mode="find-replace",
        find="old tail",
        text="new tail",
        dry_run=True,
    )
    assert "-old tail\n" in out.body
    assert "+new tail" in out.body
    assert "-old tail+new tail" not in out.body
    assert _body(handler, store, mid) == "head\nold tail"


def test_dry_run_on_replace_mode_previews_without_writing(
    handler: MemoryHandler, store: Store
) -> None:
    """gr753021: a whole-body ``mode='replace'`` previews like the
    anchored doors — the old "dry_run previews anchored edits only"
    refusal kept failing on the call agents naturally reach for."""
    mid = _make(handler)
    before_ids = [c.id for c in store.chunks.list_chunks_for_ref(mid)]
    out = handler.edit(id=mid, mode="replace", text="whole new", dry_run=True)
    assert "DRY RUN" in out.body
    assert "-alpha path /old/dir" in out.body
    assert "+whole new" in out.body
    assert _body(handler, store, mid) == _BODY
    assert [c.id for c in store.chunks.list_chunks_for_ref(mid)] == before_ids
    assert _body_events(store, mid) == 0


def test_dry_run_on_replace_mode_previews_title_change(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler)
    out = handler.edit(
        id=mid,
        mode="replace",
        text="whole new",
        title="new header",
        dry_run=True,
    )
    assert "(title would become 'new header')" in out.body
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.title == "anchored"
    assert _body(handler, store, mid) == _BODY


def test_dry_run_on_meta_patch_previews_the_patch(
    handler: MemoryHandler, store: Store
) -> None:
    """The metadata-only door (no ``text=``) previews the patch keys and
    title rather than refusing ``dry_run``."""
    mid = _make(handler)
    out = handler.edit(
        id=mid, title="new header", meta={"hook": "one line"}, dry_run=True
    )
    assert "DRY RUN" in out.body
    assert "hook" in out.body
    assert "title would become 'new header'" in out.body
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.title == "anchored"
    assert (ref.meta or {}).get("hook") is None


def test_omitted_mode_with_text_only_still_replaces_whole_body(
    handler: MemoryHandler, store: Store
) -> None:
    # Direct handler call: mode defaults to 'replace'.
    mid = _make(handler)
    handler.edit(id=mid, text="entirely new body")
    assert _body(handler, store, mid) == "entirely new body"


def test_mcp_default_find_replace_with_text_only_is_refused(
    handler: MemoryHandler, store: Store
) -> None:
    # The verb layer defaults mode to 'find-replace'; text= with no find=
    # must not silently overwrite the body.
    mid = _make(handler)
    with pytest.raises(BadInput, match="find=") as exc:
        handler.edit(id=mid, mode="find-replace", text="oops")
    assert '"mode": "replace"' in (exc.value.next or "")
    assert _body(handler, store, mid) == _BODY


def test_mcp_default_find_replace_with_meta_only_patches_meta(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler)
    handler.edit(id=mid, mode="find-replace", meta={"hook": "via default mode"})
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.meta["hook"] == "via default mode"
    assert handler._body_text(ref) == _BODY


def test_anchored_edit_rides_title_rule_warrant_and_meta(
    handler: MemoryHandler, store: Store
) -> None:
    # gr506768: title=/rule=/warrant= used to be replace-only; they now
    # ride the anchored edit's transaction the way meta= always did.
    mid = _make(handler)
    resp = handler.edit(
        id=mid,
        mode="find-replace",
        find="beta",
        text="BETA",
        title="a sharper header",
        rule="and-intro",
        warrant="both premises hold",
        meta={"hook": "with body edit"},
    )
    assert "title now: 'a sharper header'" in resp.body
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None
    assert ref.meta["hook"] == "with body edit"
    assert ref.meta["rule"] == "and-intro"
    assert ref.meta["warrant"] == "both premises hold"
    assert ref.title == "a sharper header"
    assert "BETA" in _body(handler, store, mid)


def test_title_alone_is_the_retitle_door(handler: MemoryHandler, store: Store) -> None:
    mid = _make(handler)
    resp = handler.edit(id=mid, mode="replace", title="retitled, body kept")
    assert "title now: 'retitled, body kept'" in resp.body
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.title == "retitled, body kept"
    assert _body(handler, store, mid) == _BODY


def test_append_rides_title(handler: MemoryHandler, store: Store) -> None:
    mid = _make(handler)
    resp = handler.edit(id=mid, mode="append", text="a late note", title="new header")
    assert "title now: 'new header'" in resp.body
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.title == "new header"
    assert _body(handler, store, mid).endswith("a late note")


def test_anchored_edit_records_old_body_and_reinserts_chunk(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler)
    old_chunks = store.chunks.list_chunks_for_ref(mid)
    handler.edit(
        id=mid,
        mode="find-replace",
        find="/old/dir",
        text="/new/dir",
        title="Updated path",
        reason="The directory moved.",
    )
    new_chunks = store.chunks.list_chunks_for_ref(mid)
    new_text = _BODY.replace("/old/dir", "/new/dir")
    assert [c.text for c in new_chunks] == [new_text]
    # delete + insert, never an in-place UPDATE: a fresh chunk row.
    assert {c.id for c in new_chunks}.isdisjoint({c.id for c in old_chunks})
    assert new_chunks[0].chunk_kind == "memory_body"
    with store.tx() as conn:
        row = conn.execute(
            "SELECT payload FROM ref_events "
            "WHERE ref_id=%s AND event='body_replaced' ORDER BY 1 DESC LIMIT 1",
            (mid,),
        ).fetchone()
    assert row is not None
    assert row[0]["old_text"] == _BODY
    assert row[0]["new_text"] == new_text
    assert row[0]["reason"] == "The directory moved."
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.title == "Updated path"


def test_find_replace_refuses_leaked_tool_parameter_markup(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler)
    original = store.get_ref(kind="memory", id=mid)
    assert original is not None
    with pytest.raises(BadInput, match="tool parameter markup"):
        handler.edit(
            id=mid,
            mode="find-replace",
            find="/old/dir",
            text='/new/dir</text>\n<parameter name="reason">The directory moved.',
            reason="The directory moved.",
            title="Updated path",
        )
    assert _body(handler, store, mid) == _BODY
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.title == original.title


@pytest.mark.parametrize("replace_all", [True, "true", False, "false"])
def test_runtime_edit_find_replace_all_alias(
    runtime_with_store: PrecisRuntime, store: Store, replace_all: bool | str
) -> None:
    created = runtime_with_store.dispatch(
        "put",
        {
            "kind": "memory",
            "title": "Replacement example",
            "text": "one stale path\ntwo stale paths",
        },
    )
    mid = id_of(created)
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "memory",
            "id": mid,
            "mode": "find-replace",
            "find": "stale",
            "text": "fresh",
            "__extras__": {"replace_all": replace_all},
        },
    )
    handler = runtime_with_store.hub.handler_for("memory")
    assert isinstance(handler, MemoryHandler)
    if replace_all in (True, "true"):
        assert "[error" not in out, out
        assert _body(handler, store, mid) == "one fresh path\ntwo fresh paths"
    else:
        assert "2 matches" in out
        assert _body(handler, store, mid) == "one stale path\ntwo stale paths"


def test_runtime_edit_default_mode_find_replace_reaches_handler(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    created = runtime_with_store.dispatch(
        "put", {"kind": "memory", "text": "one stale path here"}
    )
    mid = id_of(created)
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "memory",
            "id": mid,
            "mode": "find-replace",
            "find": "stale",
            "text": "fresh",
        },
    )
    assert "[error" not in out, out
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None
    handler = runtime_with_store.hub.handler_for("memory")
    assert isinstance(handler, MemoryHandler)
    assert handler._body_text(ref) == "one fresh path here"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"mode": "insert"},
        {"mode": "find-replace", "text": ""},
        {"mode": "find-replace", "text": "   "},
    ],
)
def test_incomplete_anchored_edit_cannot_patch_meta(
    handler: MemoryHandler, store: Store, kwargs: dict[str, Any]
) -> None:
    mid = _make(handler)
    with pytest.raises(BadInput, match="requires find="):
        handler.edit(id=mid, meta={"hook": "must not land"}, **kwargs)
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and "hook" not in ref.meta
    assert _body(handler, store, mid) == _BODY


def test_tool_default_mode_edits_body_and_meta(
    runtime_with_store: PrecisRuntime, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.tools import core

    monkeypatch.setattr(core, "_runtime", runtime_with_store)
    handler = MemoryHandler(hub=runtime_with_store.hub)
    mid = _make(handler)
    out = core.edit(kind="memory", id=mid, find="beta", text="BETA")
    assert isinstance(out, str) and "edited body" in out
    assert "BETA line" in _body(handler, store, mid)
    out = core.edit(kind="memory", id=mid, meta={"hook": "new hook"})
    assert isinstance(out, str) and "updated memory" in out
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.meta["hook"] == "new hook"


def test_anchored_dry_run_does_not_patch_meta(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler)
    handler.edit(
        id=mid,
        mode="insert",
        find="beta",
        text="NEW ",
        where="before",
        dry_run=True,
        meta={"hook": "must not land"},
    )
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and "hook" not in ref.meta
    assert _body(handler, store, mid) == _BODY


def test_stale_anchored_edit_rolls_back_body_meta_events_and_derived_rows(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    mid = _make(handler)
    read_body = handler._body_text
    winner_body = _BODY + "\nconcurrent addition"
    winner_chunk_ids: list[int] = []

    def read_then_commit_other_edit(ref: Any) -> str:
        snapshot = read_body(ref)
        # One-shot: the winner's replace renders link hints that read
        # ``_body_text`` too — they must not re-enter this hook.
        monkeypatch.setattr(handler, "_body_text", read_body)
        handler.edit(id=mid, mode="replace", text=winner_body)
        chunk_id = store.chunks.list_chunks_for_ref(mid)[0].id
        winner_chunk_ids.append(chunk_id)
        with store.tx() as conn:
            conn.execute(
                "INSERT INTO chunk_summaries (chunk_id, summarizer, text) "
                "VALUES (%s, 'llm-v1', 'winner summary')",
                (chunk_id,),
            )
            conn.execute(
                "INSERT INTO chunk_embeddings (chunk_id, embedder) "
                "SELECT %s, name FROM embedders WHERE is_default LIMIT 1",
                (chunk_id,),
            )
        return snapshot

    monkeypatch.setattr(handler, "_body_text", read_then_commit_other_edit)
    with pytest.raises(BadInput, match="changed during the edit"):
        handler.edit(
            id=mid,
            mode="find-replace",
            find="beta",
            text="BETA",
            meta={"hook": "loser"},
        )
    monkeypatch.setattr(handler, "_body_text", read_body)
    assert _body(handler, store, mid) == winner_body
    assert [c.id for c in store.chunks.list_chunks_for_ref(mid)] == winner_chunk_ids
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and "hook" not in ref.meta
    with store.tx() as conn:
        assert conn.execute(
            "SELECT count(*) FROM ref_events WHERE ref_id=%s AND event='body_replaced'",
            (mid,),
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT text FROM chunk_summaries WHERE chunk_id=%s",
            (winner_chunk_ids[0],),
        ).fetchone() == ("winner summary",)
        assert conn.execute(
            "SELECT count(*) FROM chunk_embeddings WHERE chunk_id=%s",
            (winner_chunk_ids[0],),
        ).fetchone() == (1,)

    # A fresh retry removes old derived rows; workers fill the new chunk.
    handler.edit(id=mid, mode="find-replace", find="beta", text="BETA")
    assert _body(handler, store, mid) == winner_body.replace("beta", "BETA")
    with store.tx() as conn:
        for table in ("chunk_summaries", "chunk_embeddings"):
            assert conn.execute(
                f"SELECT count(*) FROM {table} WHERE chunk_id=%s",
                (winner_chunk_ids[0],),
            ).fetchone() == (0,)


def test_competing_anchored_edits_have_one_winner_and_one_retry(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    mid = _make(handler)
    both_read = Barrier(2, timeout=10)
    read_body = handler._body_text

    def synchronized_read(ref: Any) -> str:
        snapshot = read_body(ref)
        both_read.wait()
        return snapshot

    monkeypatch.setattr(handler, "_body_text", synchronized_read)

    def edit(replacement: str) -> str:
        try:
            handler.edit(id=mid, mode="find-replace", find="beta", text=replacement)
        except BadInput as exc:
            assert "changed during the edit" in str(exc)
            return "retry"
        return replacement

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(edit, ["FIRST", "SECOND"]))
    monkeypatch.setattr(handler, "_body_text", read_body)
    assert results.count("retry") == 1
    winner = next(result for result in results if result != "retry")
    assert _body(handler, store, mid) == _BODY.replace("beta", winner)


def test_anchored_edit_after_retirement_cannot_write(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    mid = _make(handler)
    read_body = handler._body_text

    def read_then_retire(ref: Any) -> str:
        snapshot = read_body(ref)
        handler.delete(id=mid)
        return snapshot

    monkeypatch.setattr(handler, "_body_text", read_then_retire)
    with pytest.raises(Gone):
        handler.edit(id=mid, mode="find-replace", find="beta", text="BETA")
    assert [c.text for c in store.chunks.list_chunks_for_ref(mid)] == [_BODY]


def test_edit_body_write_retries_through_lock_contention(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock timeout on the write retries inside the call (gr504486):
    contention inside the retry budget must not surface as an error turn
    at all during an edit burst on one node."""
    mid = _make(handler)
    real_tx = store.tx
    attempts = {"n": 0}

    def contended_tx() -> Any:
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise LockNotAvailable("could not obtain lock")
        return real_tx()

    monkeypatch.setattr(store, "tx", contended_tx)
    monkeypatch.setattr(db_retry.time, "sleep", lambda _s: None)
    out = handler.edit(id=mid, mode="find-replace", find="beta", text="BETA")
    assert f"edited body of memory id={mid}" in out.body
    assert attempts["n"] == 3
    assert _body(handler, store, mid) == _BODY.replace("beta", "BETA")


def test_edit_meta_only_retries_through_lock_contention(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The meta-only patch path (rule=/warrant=/meta=, no body rewrite)
    takes the same lock and gets the same retry."""
    mid = _make(handler)
    real_tx = store.tx
    attempts = {"n": 0}

    def contended_tx() -> Any:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise LockNotAvailable("could not obtain lock")
        return real_tx()

    monkeypatch.setattr(store, "tx", contended_tx)
    monkeypatch.setattr(db_retry.time, "sleep", lambda _s: None)
    out = handler.edit(id=mid, meta={"hook": "patched under contention"})
    assert f"id={mid}" in out.body
    assert attempts["n"] == 2


def test_edit_body_write_lock_exhaustion_refuses_with_next(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock that outlasts the retry budget refuses with a next= naming
    the re-read — not the bare psycopg LockNotAvailable."""
    mid = _make(handler)

    def always_locked() -> Any:
        raise LockNotAvailable("still locked")

    monkeypatch.setattr(store, "tx", always_locked)
    monkeypatch.setattr(db_retry.time, "sleep", lambda _s: None)
    with pytest.raises(Upstream) as excinfo:
        handler.edit(id=mid, mode="replace", text="never written")
    assert excinfo.value.next is not None
    assert "retry the edit" in excinfo.value.next
    assert _body(handler, store, mid) == _BODY


def test_edit_lock_exhaustion_names_the_holder(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr631568: an exhausted budget names the actual lock holder, not a
    phantom "rival writer" — a real FOR UPDATE row lock on the ref shows
    up in the refusal with its backend's application_name."""
    mid = _make(handler)
    monkeypatch.setattr(db_retry.time, "sleep", lambda _s: None)
    with store.pool.connection() as locker:
        locker.execute("SET LOCAL application_name = 'precis test-locker'")
        locker.execute("SELECT ref_id FROM refs WHERE ref_id = %s FOR UPDATE", (mid,))

        def always_locked() -> Any:
            raise LockNotAvailable("still locked")

        monkeypatch.setattr(store, "tx", always_locked)
        try:
            with pytest.raises(Upstream) as excinfo:
                handler.edit(id=mid, mode="replace", text="never written")
        finally:
            locker.rollback()
    assert "precis test-locker" in str(excinfo.value)
    assert "refs" in excinfo.value.cause
    assert excinfo.value.next is not None
    assert '"view": "processing"' in excinfo.value.next
    assert _body(handler, store, mid) == _BODY


def test_edit_lock_exhaustion_without_holder_names_processing(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No live holder resolves to the truth the gripe hit: the block is
    the fresh node's own processing stages cycling short writes, so the
    refusal says that instead of inventing a rival writer."""
    mid = _make(handler)

    def always_locked() -> Any:
        raise LockNotAvailable("still locked")

    monkeypatch.setattr(store, "tx", always_locked)
    monkeypatch.setattr(db_retry.time, "sleep", lambda _s: None)
    with pytest.raises(Upstream) as excinfo:
        handler.edit(id=mid, mode="replace", text="never written")
    assert "no live row-lock holder" in excinfo.value.cause
    assert "processing" in excinfo.value.cause
    assert _body(handler, store, mid) == _BODY


def test_edit_lock_exhaustion_names_shared_lock_member(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """td632689: a shared row lock lands in ``xmax`` as a multixact — a
    separate ID space than ``backend_xid``, where lookup-by-success can
    name an unrelated backend. The holder is resolved through the lock
    wait itself, so the live member backend is named."""
    mid = _make(handler)
    monkeypatch.setattr(db_retry.time, "sleep", lambda _s: None)
    with store.pool.connection() as locker:
        locker.execute("SET LOCAL application_name = 'precis test-share'")
        locker.execute(
            "SELECT ref_id FROM refs WHERE ref_id = %s FOR KEY SHARE", (mid,)
        )

        def always_locked() -> Any:
            raise LockNotAvailable("still locked")

        monkeypatch.setattr(store, "tx", always_locked)
        try:
            with pytest.raises(Upstream) as excinfo:
                handler.edit(id=mid, mode="replace", text="never written")
        finally:
            locker.rollback()
    assert "precis test-share" in str(excinfo.value)
    assert _body(handler, store, mid) == _BODY


def test_edit_lock_exhaustion_skips_compatible_table_lock(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """td632689: ShareUpdateExclusive (VACUUM's mode) never conflicts
    with the write's ROW EXCLUSIVE — its holder must not be reported as
    the blocker alongside the real row-lock holder."""
    mid = _make(handler)
    monkeypatch.setattr(db_retry.time, "sleep", lambda _s: None)
    with (
        store.pool.connection() as vacuumish,
        store.pool.connection() as locker,
    ):
        vacuumish.execute("SET LOCAL application_name = 'precis test-vacuum'")
        vacuumish.execute("LOCK TABLE refs IN SHARE UPDATE EXCLUSIVE MODE")
        locker.execute("SET LOCAL application_name = 'precis test-locker'")
        locker.execute("SELECT ref_id FROM refs WHERE ref_id = %s FOR UPDATE", (mid,))

        def always_locked() -> Any:
            raise LockNotAvailable("still locked")

        monkeypatch.setattr(store, "tx", always_locked)
        try:
            with pytest.raises(Upstream) as excinfo:
                handler.edit(id=mid, mode="replace", text="never written")
        finally:
            locker.rollback()
            vacuumish.rollback()
    assert "precis test-locker" in str(excinfo.value)
    assert "precis test-vacuum" not in str(excinfo.value)
    assert _body(handler, store, mid) == _BODY


def test_edit_lock_exhaustion_ignores_stale_xmax(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """td632689: a committed lock leaves its xid in ``xmax`` — it blocks
    nobody, so the report falls back to the processing-stages line
    instead of resolving the dead xid as a multixact."""
    mid = _make(handler)
    with store.pool.connection() as conn:
        conn.execute("SELECT ref_id FROM refs WHERE ref_id = %s FOR UPDATE", (mid,))
        conn.commit()

    def always_locked() -> Any:
        raise LockNotAvailable("still locked")

    monkeypatch.setattr(store, "tx", always_locked)
    monkeypatch.setattr(db_retry.time, "sleep", lambda _s: None)
    with pytest.raises(Upstream) as excinfo:
        handler.edit(id=mid, mode="replace", text="never written")
    assert "no live row-lock holder" in excinfo.value.cause
    assert _body(handler, store, mid) == _BODY


def test_anchored_edit_resyncs_mentions_and_preserves_manual_links(
    handler: MemoryHandler, store: Store
) -> None:
    old = _make(handler, "old target")
    new = _make(handler, "new target")
    manual = _make(handler, "manual target")
    mid = _make(handler, f"see memory:{old}")
    store.add_link(src_ref_id=mid, dst_ref_id=manual, relation="related-to")
    receipt = handler.edit(
        id=mid, mode="find-replace", find=f"memory:{old}", text=f"memory:{new}"
    ).body
    links = store.links_for(mid, direction="out", relation="related-to")
    # gr826807: the edited-out mention's edge stays, hinted in the receipt.
    assert {link.dst_ref_id for link in links} == {old, new, manual}
    assert f"this link came from a mention you just removed: me{old}. " in receipt
    synced = next(link for link in links if link.dst_ref_id == new).meta
    assert synced == {
        "auto": "mention",
        # gr568170: memory-sourced edges carry the dst's write-time sha
        "asserted_fingerprint": store.target_sha("ref", new),
    }


def test_anchored_edit_of_legacy_title_only_memory(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler)
    with store.tx() as conn:
        conn.execute("DELETE FROM chunks WHERE ref_id=%s", (mid,))
    handler.edit(id=mid, mode="find-replace", find="anchored", text="new body")
    assert _body(handler, store, mid) == "new body"


# ---------------------------------------------------------------------------
# edit(ops=[{find, text, ...}]) — several anchored ops in one transaction
# ---------------------------------------------------------------------------


def _body_events(store: Store, mid: int) -> int:
    with store.tx() as conn:
        row = conn.execute(
            "SELECT count(*) FROM ref_events WHERE ref_id=%s AND event='body_replaced'",
            (mid,),
        ).fetchone()
    assert row is not None
    return int(row[0])


def test_ops_apply_in_order_in_one_write(handler: MemoryHandler, store: Store) -> None:
    mid = _make(handler)
    out = handler.edit(
        id=mid,
        ops=[
            {"find": "/old/dir", "text": "/new/dir"},
            {"op": "insert", "find": "beta", "where": "after", "text": "!"},
            {"op": "append", "text": "delta line"},
        ],
    )
    assert f"edited body of memory id={mid}" in out.body
    assert "3 ops" in out.body
    assert _body(handler, store, mid) == (
        "alpha path /new/dir\nbeta! line\ngamma tail\n\ndelta line"
    )
    assert _body_events(store, mid) == 1


def test_ops_later_op_resolves_against_earlier_result(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler, "aaa")
    handler.edit(
        id=mid,
        ops=[{"find": "aaa", "text": "bbb"}, {"find": "bbb", "text": "ccc"}],
    )
    assert _body(handler, store, mid) == "ccc"


def test_ops_bad_op_refuses_whole_call_naming_index(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler)
    with pytest.raises(BadInput, match=r"ops\[1\]") as excinfo:
        handler.edit(
            id=mid,
            ops=[
                {"find": "/old/dir", "text": "/new/dir"},
                {"find": "nonexistent", "text": "x"},
            ],
        )
    assert excinfo.value.next is not None
    assert _body(handler, store, mid) == _BODY
    assert _body_events(store, mid) == 0


def test_ops_ambiguous_match_names_index(handler: MemoryHandler, store: Store) -> None:
    mid = _make(handler, "foo one\nfoo two\nbar")
    with pytest.raises(BadInput, match=r"ops\[0\].*2 matches"):
        handler.edit(id=mid, ops=[{"find": "foo", "text": "baz"}])
    assert _body(handler, store, mid) == "foo one\nfoo two\nbar"


def test_ops_write_retries_through_lock_contention(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The multi-op batch is one body write: contention inside the
    retry budget retries in-process instead of surfacing an error."""
    from psycopg.errors import LockNotAvailable

    from precis.utils import db_retry

    mid = _make(handler)
    real_tx = store.tx
    attempts = {"n": 0}

    def contended_tx() -> Any:
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise LockNotAvailable("could not obtain lock")
        return real_tx()

    monkeypatch.setattr(store, "tx", contended_tx)
    monkeypatch.setattr(db_retry.time, "sleep", lambda _s: None)
    out = handler.edit(id=mid, ops=[{"find": "beta", "text": "BETA"}])
    assert f"edited body of memory id={mid}" in out.body
    assert attempts["n"] == 3
    assert _body(handler, store, mid) == _BODY.replace("beta", "BETA")


def test_ops_write_lock_exhaustion_refuses_with_next(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from psycopg.errors import LockNotAvailable

    from precis.utils import db_retry

    mid = _make(handler)

    def always_locked() -> Any:
        raise LockNotAvailable("still locked")

    monkeypatch.setattr(store, "tx", always_locked)
    monkeypatch.setattr(db_retry.time, "sleep", lambda _s: None)
    with pytest.raises(Upstream) as excinfo:
        handler.edit(id=mid, ops=[{"find": "beta", "text": "BETA"}])
    assert excinfo.value.next is not None
    assert "retry the edit" in excinfo.value.next
    assert _body(handler, store, mid) == _BODY


def test_ops_rejects_non_list_and_non_dict(handler: MemoryHandler) -> None:
    mid = _make(handler)
    bad: Any
    for bad in ("beta", [], [{"find": "beta", "text": "x"}, "beta"]):
        with pytest.raises(BadInput, match=r"non-empty list|ops\[1\]"):
            handler.edit(id=mid, ops=bad)


def test_ops_unknown_key_and_op_kind(handler: MemoryHandler) -> None:
    mid = _make(handler)
    with pytest.raises(BadInput, match=r"ops\[0\]: unknown key"):
        handler.edit(id=mid, ops=[{"find": "beta", "text": "x", "bogus": 1}])
    with pytest.raises(BadInput, match=r"ops\[0\]: unknown 'op'"):
        handler.edit(id=mid, ops=[{"op": "reorder", "find": "x", "text": "y"}])


def test_ops_reject_top_level_single_edit_args(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler)
    for kw in (
        {"find": "beta"},
        {"text": "x"},
        {"before": "alpha"},
        {"after": "gamma"},
        {"where": "after"},
        {"nth": 1},
        {"match": "all"},
    ):
        with pytest.raises(BadInput, match="per-op"):
            handler.edit(id=mid, ops=[{"find": "beta", "text": "BETA"}], **kw)
    assert _body(handler, store, mid) == _BODY


def test_ops_accepts_ref_level_args_in_one_transaction(
    handler: MemoryHandler, store: Store
) -> None:
    """gr568375: title=/rule=/warrant=/hook= are ref-level — they ride the
    ops batch's one write the way they ride an anchored edit's."""
    mid = _make(handler)
    out = handler.edit(
        id=mid,
        ops=[{"find": "beta", "text": "BETA"}],
        title="retitled header",
        rule="the step",
        warrant="because",
        hook="one-line index",
    )
    assert "title now: 'retitled header'" in out.body
    assert _body(handler, store, mid) == _BODY.replace("beta", "BETA")
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None
    assert ref.title == "retitled header"
    assert ref.meta["rule"] == "the step"
    assert ref.meta["warrant"] == "because"
    assert ref.meta["hook"] == "one-line index"


def test_ops_ref_level_args_dry_run_previews_title(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler)
    out = handler.edit(
        id=mid,
        ops=[{"find": "beta", "text": "BETA"}],
        title="retitled header",
        dry_run=True,
    )
    assert "DRY RUN" in out.body
    assert "(title would become 'retitled header')" in out.body
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.title == "anchored"
    assert _body(handler, store, mid) == _BODY


def test_ops_reject_explicit_insert_or_append_mode(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler)
    for mode in ("insert", "append"):
        with pytest.raises(BadInput, match=f"mode={mode!r}"):
            handler.edit(id=mid, mode=mode, ops=[{"find": "beta", "text": "BETA"}])
    assert _body(handler, store, mid) == _BODY


def test_ops_dry_run_writes_nothing(handler: MemoryHandler, store: Store) -> None:
    mid = _make(handler)
    out = handler.edit(
        id=mid,
        ops=[
            {"find": "beta", "text": "BETA"},
            {"op": "append", "text": "tail"},
        ],
        dry_run=True,
    )
    assert "DRY RUN" in out.body
    assert "+BETA line" in out.body
    assert _body(handler, store, mid) == _BODY
    assert _body_events(store, mid) == 0


def test_ops_empty_result_is_refused(handler: MemoryHandler, store: Store) -> None:
    mid = _make(handler, "only this")
    with pytest.raises(BadInput, match="empty body"):
        handler.edit(id=mid, ops=[{"find": "only this", "text": ""}])
    assert _body(handler, store, mid) == "only this"


def test_ops_takes_meta(handler: MemoryHandler, store: Store) -> None:
    mid = _make(handler)
    handler.edit(id=mid, ops=[{"find": "beta", "text": "BETA"}], meta={"hook": "batch"})
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and ref.meta["hook"] == "batch"
    assert "BETA" in handler._body_text(ref)


def test_runtime_edit_ops_reaches_handler_both_doors(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """The flat ops= verb param and args={'ops': ...} both route."""
    created = runtime_with_store.dispatch(
        "put", {"kind": "memory", "text": "one stale path"}
    )
    mid = id_of(created)
    out = runtime_with_store.dispatch(
        "edit",
        {"kind": "memory", "id": mid, "ops": [{"find": "stale", "text": "fresh"}]},
    )
    assert "[error" not in out, out
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "memory",
            "id": mid,
            "__extras__": {"ops": [{"find": "fresh", "text": "done"}]},
        },
    )
    assert "[error" not in out, out
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None
    handler = runtime_with_store.hub.handler_for("memory")
    assert isinstance(handler, MemoryHandler)
    assert handler._body_text(ref) == "one done path"


@pytest.mark.parametrize("mode", ["replace", "find-replace"])
def test_body_writes_hold_ref_lock_before_store_read_and_replacement(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from psycopg.errors import LockNotAvailable

    mid = _make(handler)
    replace_body = store.chunks.replace_body_chunk

    def assert_locked(*args: Any, **kwargs: Any) -> str | None:
        # A separate live PG transaction must fail before the store even
        # reads the old chunk. This detects removal/misplacement of the lock.
        with pytest.raises(LockNotAvailable), store.tx() as competitor:
            competitor.execute(
                "SELECT ref_id FROM refs WHERE ref_id=%s FOR UPDATE NOWAIT", (mid,)
            )
        return replace_body(*args, **kwargs)

    monkeypatch.setattr(store.chunks, "replace_body_chunk", assert_locked)
    kwargs: dict[str, Any] = {"find": "beta"} if mode == "find-replace" else {}
    handler.edit(id=mid, mode=mode, text="new prose", **kwargs)


@pytest.mark.parametrize("second_fails", [False, True])
def test_shared_runtime_put_keeps_creation_fields_request_local(
    runtime_with_store: PrecisRuntime,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    second_fails: bool,
) -> None:
    from precis.utils import link_target as _link_target

    runtime = runtime_with_store
    target = id_of(runtime.dispatch("put", {"kind": "memory", "text": "target"}))
    link = f"memory:{target}"
    first_resolving = Event()
    second_finished = Event()
    parse_target = _link_target.parse_link_target

    def pause_first(value: str, **kwargs: Any) -> Any:
        if value == link:
            first_resolving.set()
            assert second_finished.wait(10), "second put did not finish"
        return parse_target(value, **kwargs)

    monkeypatch.setattr(_link_target, "parse_link_target", pause_first)

    def payload(label: str) -> dict[str, Any]:
        return {
            "kind": "memory",
            "text": f"body {label}",
            "title": f"title {label}",
            "rule": f"rule {label}",
            "warrant": f"warrant {label}",
            "meta": {"hook": f"hook {label}"},
        }

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(runtime.dispatch, "put", {**payload("A"), "link": link})
        try:
            assert first_resolving.wait(10), "first put did not reach link resolution"
            second_payload = payload("B")
            if second_fails:
                second_payload["text"] = ""
            second = runtime.dispatch("put", second_payload)
        finally:
            second_finished.set()
        first_result = first.result(timeout=10)

    results = [("A", first_result)]
    if second_fails:
        assert "[error:BadInput]" in second
    else:
        results.append(("B", second))
    for label, result in results:
        ref = store.get_ref(kind="memory", id=id_of(result))
        assert ref is not None and ref.title == f"title {label}"
        assert ref.meta == {
            "rule": f"rule {label}",
            "warrant": f"warrant {label}",
            "hook": f"hook {label}",
            "filed_by": {"actor": "agent", "principal": principal.current()},
        }


@pytest.mark.parametrize("mode", ["replace", "find-replace"])
def test_reciprocal_memory_edits_persist_bodies_events_and_mentions(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    first, second = _make(handler, "first"), _make(handler, "second")
    before_mentions = Barrier(2, timeout=10)
    sync_mentions = handler._sync_mention_links

    def synchronized_mentions(
        ref_id: int,
        text: str,
        *,
        conn: Any,
        replace: bool = False,
        previous_text: str | None = None,
    ) -> int:
        conn.execute("SET LOCAL statement_timeout = '5s'")
        before_mentions.wait()
        return sync_mentions(
            ref_id, text, conn=conn, replace=replace, previous_text=previous_text
        )

    monkeypatch.setattr(handler, "_sync_mention_links", synchronized_mentions)
    bodies = {
        first: f"first mentions memory:{second}",
        second: f"second mentions memory:{first}",
    }

    def edit(mid: int) -> Response:
        kwargs: dict[str, Any] = (
            {"find": "first" if mid == first else "second"}
            if mode == "find-replace"
            else {}
        )
        return handler.edit(id=mid, mode=mode, text=bodies[mid], **kwargs)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(edit, [first, second]))
    assert all("body of memory" in result.body for result in results)
    for mid, target in ((first, second), (second, first)):
        assert _body(handler, store, mid) == bodies[mid]
        links = store.links_for(mid, direction="out", relation="related-to")
        assert [link.dst_ref_id for link in links] == [target]
        with store.tx() as conn:
            assert conn.execute(
                "SELECT payload->>'new_text' FROM ref_events "
                "WHERE ref_id=%s AND event='body_replaced'",
                (mid,),
            ).fetchall() == [(bodies[mid],)]


@pytest.mark.parametrize("mode", ["put", "replace", "find-replace"])
def test_mention_sql_failure_cannot_return_success(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    mid, target = _make(handler), _make(handler, "target")
    old_ids = [chunk.id for chunk in store.chunks.list_chunks_for_ref(mid)]
    with store.tx() as conn:
        ref_count = conn.execute("SELECT count(*) FROM refs").fetchone()

    def sql_failure(**kwargs: Any) -> None:
        # Runs on the real caller connection inside the helper's catch-all;
        # a plain Python exception would not put PostgreSQL in INERROR.
        kwargs["conn"].execute("SELECT 1 / 0")

    monkeypatch.setattr(store, "add_link", sql_failure)
    body = f"new body mentioning memory:{target}"
    with pytest.raises(Upstream, match="mention.*write did not commit"):
        if mode == "put":
            handler.put(text=body, meta={"hook": "must not land"})
        else:
            kwargs: dict[str, Any] = {"find": _BODY} if mode == "find-replace" else {}
            handler.edit(
                id=mid, mode=mode, text=body, meta={"hook": "must not land"}, **kwargs
            )
    assert _body(handler, store, mid) == _BODY
    assert [chunk.id for chunk in store.chunks.list_chunks_for_ref(mid)] == old_ids
    ref = store.get_ref(kind="memory", id=mid)
    assert ref is not None and "hook" not in ref.meta
    with store.tx() as conn:
        assert conn.execute("SELECT count(*) FROM refs").fetchone() == ref_count
        assert conn.execute(
            "SELECT count(*) FROM ref_events WHERE ref_id=%s AND event='body_replaced'",
            (mid,),
        ).fetchone() == (0,)


def test_memory_dogfood_counts_body_across_authoring_modes(
    handler: MemoryHandler, store: Store
) -> None:
    tag = "project:r6-body-count-regression"
    body = "alpha beta gamma delta"
    mid = id_of(handler.put(text=body, title="Brief title", tags=[tag]).body)

    def assert_count(expected: str) -> None:
        assert store.chunks.chunk_word_counts([mid], chunk_kind="memory_body") == {
            mid: len(expected.split())
        }
        rows = handler.search(tags=[tag]).body.splitlines()
        row = next(line for line in rows if f"me{mid}" in line)
        assert row.split("\t")[3] == str(len(expected.split()))

    assert_count(body)
    body = "silver sails across quiet harbors"
    handler.edit(id=mid, mode="replace", text=body)
    assert_count(body)
    handler.edit(id=mid, mode="find-replace", find="quiet", text="clear sunlit")
    body = body.replace("quiet", "clear sunlit")
    assert_count(body)
    handler.edit(id=mid, mode="insert", find="harbors", where="before", text="safe ")
    body = body.replace("harbors", "safe harbors")
    assert_count(body)


def test_memory_dogfood_existing_body_count_is_read_only(
    handler: MemoryHandler, store: Store
) -> None:
    body = "Sails cross seas; seven vessels sail safely."
    mid = _make(handler, body)
    ref_before = store.get_ref(kind="memory", id=mid)
    chunks_before = store.chunks.list_chunks_for_ref(mid)
    with store.tx() as conn:
        events_before = conn.execute(
            "SELECT count(*) FROM ref_events WHERE ref_id=%s", (mid,)
        ).fetchone()
        # Confirm the escaping defect rather than assuming the title was read.
        pattern = conn.execute("SELECT E'\\s+'").fetchone()
        assert pattern == ("s+",)
    assert store.chunks.chunk_word_counts([mid], chunk_kind="memory_body") == {mid: 7}
    assert store.get_ref(kind="memory", id=mid) == ref_before
    assert store.chunks.list_chunks_for_ref(mid) == chunks_before
    with store.tx() as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM ref_events WHERE ref_id=%s", (mid,)
            ).fetchone()
            == events_before
        )


def test_memory_dogfood_counts_whitespace_and_only_body_chunks(
    handler: MemoryHandler, store: Store
) -> None:
    from precis.store.types import ChunkInsert

    mid = _make(handler, " \tgo\tto\nshore  ")
    store.chunks.insert_chunks(
        mid,
        [
            ChunkInsert(ord=1, text=" \t\n ", meta={"chunk_kind": "memory_body"}),
            ChunkInsert(
                ord=2, text=" sails safely ", meta={"chunk_kind": "memory_body"}
            ),
            ChunkInsert(
                ord=3,
                text="ignore these extra words",
                meta={"chunk_kind": "tag_overflow"},
            ),
        ],
    )
    assert store.chunks.chunk_word_counts([], chunk_kind="memory_body") == {}
    assert store.chunks.chunk_word_counts([mid], chunk_kind="memory_body") == {mid: 5}


def test_memory_dogfood_missing_anchor_hint_performs_insert(
    handler: MemoryHandler, store: Store
) -> None:
    mid = _make(handler, "Before exact text after.")
    with pytest.raises(BadInput, match="requires find=") as exc:
        handler.edit(id=mid, mode="insert", meta={"hook": "must not land"})
    assert isinstance(exc.value.next, str)
    tool, path, kwargs = parse_call(exc.value.next)
    assert (tool, path) == ("create", "memory/edit")
    assert kwargs["mode"] == "insert" and kwargs["where"] in ("before", "after")
    assert kwargs["id"] == mid
    handler.edit(**kwargs)
    anchor, addition = kwargs["find"], kwargs["text"]
    replacement = anchor + addition if kwargs["where"] == "after" else addition + anchor
    assert _body(handler, store, mid) == "Before exact text after.".replace(
        anchor, replacement
    )


# ---------------------------------------------------------------------------
# The memory walk: view='fisheye…' (extent ladder), memory-graph slice 1b
# ---------------------------------------------------------------------------


def _mirrored(store: Store, title: str, filename: str | None, *tags: str) -> int:
    from precis.store import Tag

    ref = store.insert_ref(kind="memory", slug=None, title=title)
    if filename is not None:
        store.stamp_ref_meta(ref.id, {"file_mirror": {"filename": filename}})
    for t in tags:
        store.add_tag(ref.id, Tag.parse_strict(t, kind="memory"), set_by="agent")
    return int(ref.id)


def _walk_fixture(hub: Hub) -> tuple[int, int, int, int]:
    store = hub.live_store
    focus = _mirrored(store, "Worker busy", "worker_busy.md", "SPACE:repo-dev")
    section = _mirrored(store, "Worker section", "worker_section.md")
    sib = _mirrored(store, "Sibling note", "sibling.md")
    far = _mirrored(store, "Far note", None)
    store.add_link(src_ref_id=focus, dst_ref_id=section, relation="part-of")
    store.add_link(src_ref_id=focus, dst_ref_id=sib, relation="related-to")
    store.add_link(src_ref_id=sib, dst_ref_id=far, relation="related-to")
    return focus, section, sib, far


def test_fisheye_1hop_renders_rings_with_filenames(
    hub: Hub, handler: MemoryHandler
) -> None:
    focus, section, sib, _far = _walk_fixture(hub)
    out = handler.get(id=focus, view="fisheye+1hop").body
    # the record frame opens the response (gr739333); the focus line follows
    assert out.splitlines()[1].startswith(
        f"me{focus} (worker_busy.md) [memory] Worker busy"
    )
    parts = out.split("Parts:")[1].split("Notes & links:")[0]
    assert f"me{section} (worker_section.md) — Worker section" in parts
    notes = out.split("Notes & links:")[1]
    assert f"related-to: me{sib} (sibling.md) — Sibling note" in notes


def test_fisheye_2hop_renders_counts(hub: Hub, handler: MemoryHandler) -> None:
    focus, *_ = _walk_fixture(hub)
    out = handler.get(id=focus, view="fisheye+2hop").body
    assert "— second hop (2 neighbours out" in out
    assert "  1 memory via related-to" in out


def test_fisheye_plain_rung_still_dispatches(hub: Hub, handler: MemoryHandler) -> None:
    focus, *_ = _walk_fixture(hub)
    out = handler.get(id=focus, view="fisheye").body
    assert "— linked (1 hop) —" not in out
    assert f"me{focus} (worker_busy.md)" in out


def test_memory_invalid_view_lists_the_rungs(hub: Hub, handler: MemoryHandler) -> None:
    from precis.errors import Unsupported

    focus, *_ = _walk_fixture(hub)
    with pytest.raises(Unsupported) as ei:
        handler.get(id=focus, view="fisheye+9hop")
    msg = str(ei.value) + " " + str(getattr(ei.value, "next", ""))
    for rung in (
        "kwd",
        "summary",
        "verbatim",
        "fisheye",
        "fisheye+1hop",
        "fisheye+2hop",
    ):
        assert rung in msg
    with pytest.raises(BadInput):
        handler.get(id=focus, view="fisheye+9hop+recall")


def _embedded_memory(rt: PrecisRuntime, text: str, space: str) -> int:
    out = rt.dispatch("put", {"kind": "memory", "text": text, "tags": [space]})
    ref_id = id_of(out)
    store = rt.hub.live_store
    (cid,) = store.chunks.card_chunk_ids([ref_id])
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO chunk_embeddings (chunk_id, embedder, vector, status, attempts) "
            "VALUES (%s, 'bge-m3', %s, 'ok', 1) "
            "ON CONFLICT (chunk_id, embedder) DO UPDATE "
            "SET vector = EXCLUDED.vector, status = 'ok'",
            (cid, rt.hub.embed_one(text)),
        )
    return ref_id


def test_recall_stays_inside_the_focus_space(runtime_with_store: PrecisRuntime) -> None:
    rt = runtime_with_store
    text = "copper catalyses nitrate reduction near-identical body"
    dev_a = _embedded_memory(rt, text, "SPACE:repo-dev")
    dev_b = _embedded_memory(rt, text, "SPACE:repo-dev")
    res = _embedded_memory(rt, text, "SPACE:research")
    h = MemoryHandler(hub=rt.hub)
    dev_out = h.get(id=dev_a, view="+recall").body.split("— recall")[1]
    assert f"me{dev_b}" in dev_out
    assert f"me{res}" not in dev_out
    res_out = h.get(id=res, view="fisheye+1hop+recall").body.split("— recall")[1]
    assert f"me{dev_a}" not in res_out and f"me{dev_b}" not in res_out


# ---------------------------------------------------------------------------
# Recall: search(view='index') — the index line is the hit (slice 2)
# ---------------------------------------------------------------------------


def _put_repo_dev(
    handler: MemoryHandler,
    store: Store,
    text: str,
    title: str,
    *,
    hook: str | None = None,
    filename: str | None = None,
) -> int:
    meta = {"hook": hook} if hook else None
    out = handler.put(text=text, title=title, tags=["SPACE:repo-dev"], meta=meta)
    ref_id = id_of(out.body)
    if filename:
        store.stamp_ref_meta(ref_id, {"file_mirror": {"filename": filename}})
    return ref_id


def test_search_view_index_renders_handle_filename_and_hook(
    handler: MemoryHandler, store: Store
) -> None:
    a = _put_repo_dev(
        handler,
        store,
        "The quokka scheduler stalls when heartbeat lapses.",
        "Quokka stall",
        hook="restart the quokka scheduler",
        filename="quokka_stall.md",
    )
    b = _put_repo_dev(
        handler,
        store,
        "Native quokka note\nsecond line",
        "Quokka native",
    )
    out = handler.search(q="quokka", tags=["SPACE:repo-dev"], view="index").body
    lines = out.splitlines()
    # Every row names a size — sub-kB bodies report decimal kB
    # (gr568219, gr573411). These fresh memories have no grounding audit,
    # so the size cell is followed by the unaudited chip (gr634490).
    line_a = next(ln for ln in lines if f"me{a}" in ln)
    assert line_a.startswith(
        f"- Quokka stall (me{a}, quokka_stall.md) — restart the quokka scheduler · "
    )
    assert re.search(r"· \d+(?:\.\d+)?kB · grounding: not audited$", line_a)
    # no hook, no mirror filename: first body line stands in for the hook
    line_b = next(ln for ln in lines if f"me{b}" in ln)
    assert line_b.startswith(f"- Quokka native (me{b}) — Native quokka note · ")
    assert re.search(r"· \d+(?:\.\d+)?kB · grounding: not audited$", line_b)
    assert all(ln.startswith("- ") for ln in lines)


def test_search_view_index_is_refused_for_other_views_only(
    handler: MemoryHandler,
) -> None:
    with pytest.raises(BadInput) as ei:
        handler.search(q="x", view="nope")
    assert "index" in str(ei.value) + str(getattr(ei.value, "options", ""))


def test_search_default_view_is_unchanged(handler: MemoryHandler, store: Store) -> None:
    _put_repo_dev(handler, store, "zebra body text", "Zebra title", hook="zebra hook")
    default = handler.search(q="zebra", tags=["SPACE:repo-dev"]).body
    assert default == handler.search(q="zebra", tags=["SPACE:repo-dev"], view=None).body
    assert "zebra hook" not in default
    assert "Zebra title" in default


@pytest.mark.parametrize("mode", ["put", "replace", "find-replace", "insert"])
@pytest.mark.parametrize("driver_error", [False, True])
def test_mention_connection_loss_cannot_return_success(
    handler: MemoryHandler,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    driver_error: bool,
) -> None:
    from psycopg import Connection, connect
    from psycopg.pq import TransactionStatus

    old_target, new_target = _make(handler, "old target"), _make(handler, "new target")
    manual = _make(handler, "manual target")
    old_body = f"original memory:{old_target}"
    mid = id_of(
        handler.put(
            text=old_body, title="original title", meta={"hook": "original hook"}
        ).body
    )
    store.add_link(src_ref_id=mid, dst_ref_id=manual, relation="related-to")
    dsn = store.dsn
    assert dsn is not None

    def persisted_state() -> list[Any]:
        # Open a fresh physical connection each time, never the lost caller
        # connection or a cached object. Include identities and metadata so
        # both removal of old mentions and insertion of new ones must undo.
        with connect(dsn) as fresh:
            return [
                fresh.execute(
                    "SELECT ref_id, title, meta FROM refs ORDER BY ref_id"
                ).fetchall(),
                fresh.execute(
                    "SELECT chunk_id, ref_id, text FROM chunks ORDER BY chunk_id"
                ).fetchall(),
                fresh.execute(
                    "SELECT event_id, ref_id, event, payload FROM ref_events ORDER BY event_id"
                ).fetchall(),
                fresh.execute(
                    "SELECT link_id, src_ref_id, dst_ref_id, relation, meta FROM links ORDER BY link_id"
                ).fetchall(),
            ]

    before = persisted_state()
    add_link = store.add_link
    closed: list[Connection] = []

    def insert_then_disconnect(**kwargs: Any) -> Any:
        result = add_link(**kwargs)
        if kwargs["dst_ref_id"] == new_target and not closed:
            conn = kwargs["conn"]
            assert conn.info.transaction_status == TransactionStatus.INTRANS
            conn.close()
            closed.append(conn)
            if driver_error:
                conn.execute("SELECT 1")  # real driver error caught by shared helper
        return result

    monkeypatch.setattr(store, "add_link", insert_then_disconnect)
    text = f"replacement memory:{new_target}"
    failure = None
    try:
        if mode == "put":
            handler.put(text=text, title="new title", meta={"hook": "new hook"})
        else:
            kwargs: dict[str, Any] = {}
            if mode == "replace":
                kwargs["title"] = "changed title"
            elif mode == "find-replace":
                kwargs["find"] = old_body
            else:
                kwargs.update(find=old_body, where="after")
                text = " " + text
            handler.edit(
                id=mid, mode=mode, text=text, meta={"hook": "changed hook"}, **kwargs
            )
    except Upstream as exc:
        failure = exc

    assert len(closed) == 1
    assert closed[0].info.transaction_status == TransactionStatus.UNKNOWN
    assert persisted_state() == before
    assert failure is not None, "closed mention connection returned false success"
    assert "the memory write did not commit" in failure.cause
    assert isinstance(failure.next, str)
    if mode == "put":
        assert 'retry the original create {"path": "memory/put"}' in failure.next
        retried = handler.put(text=text, title="new title", meta={"hook": "new hook"})
        new_id = id_of(retried.body)
        assert len(persisted_state()[0]) == len(before[0]) + 1
        assert _body(handler, store, new_id) == text
        assert [
            link.dst_ref_id
            for link in store.links_for(new_id, direction="out", relation="related-to")
        ] == [new_target]
    else:
        assert failure.next.startswith(f"{render_verb('get', 'memory', id=mid)}")


# ---------------------------------------------------------------------------
# Attribution gate (precis.handlers._attribution)
# ---------------------------------------------------------------------------


def _audit_tags(store: Store, ref_id: int) -> list[str]:
    return [str(t) for t in store.tags_for(ref_id) if str(t).startswith("AUDIT:")]


def test_attribution_gate_tags_and_advises_on_create(
    handler: MemoryHandler, store: Store
) -> None:
    src = id_of(handler.put(text="source note: the film is thick").body)
    bad = handler.put(text=f"the scale is ≈10 nm per memory:{src}.")
    bad_id = id_of(bad.body)
    assert (
        f'ungrounded: "10 nm" near memory:{src} — not in the cited text; '
        'drop the attribution or write "(my estimate)"'
    ) in bad.body
    assert "AUDIT:ungrounded-number" in _audit_tags(store, bad_id)
    # The header shows the verdict on its own line.
    assert "AUDIT:ungrounded-number:" in handler.get(id=bad_id).body

    grounded_src = id_of(handler.put(text="source: the scale is about 10 nm").body)
    ok = handler.put(text=f"the scale is ≈10 nm per memory:{grounded_src}.")
    assert "ungrounded" not in ok.body
    assert _audit_tags(store, id_of(ok.body)) == []

    own = handler.put(text=f"the scale is ≈10 nm (my estimate), cf. memory:{src}.")
    assert _audit_tags(store, id_of(own.body)) == []


def test_attribution_gate_clean_rewrite_clears_tag(
    handler: MemoryHandler, store: Store
) -> None:
    src = id_of(handler.put(text="no figures here").body)
    mid = id_of(handler.put(text=f"it is 5 nm per memory:{src}.").body)
    assert _audit_tags(store, mid) == ["AUDIT:ungrounded-number"]

    r = handler.edit(
        id=mid,
        mode="find-replace",
        find="5 nm per",
        text="small, see",
    )
    assert "ungrounded" not in r.body
    assert _audit_tags(store, mid) == []

    # Anchored edit that reintroduces the miss re-tags and advises.
    r = handler.edit(id=mid, mode="find-replace", find="small", text="7 nm")
    assert 'ungrounded: "7 nm"' in r.body
    assert _audit_tags(store, mid) == ["AUDIT:ungrounded-number"]
    # Whole-body replace with clean prose clears it again.
    r = handler.edit(id=mid, mode="replace", text="no figures at all")
    assert _audit_tags(store, mid) == []


def test_attribution_gate_reject_mode(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = id_of(handler.put(text="nothing numeric").body)
    monkeypatch.setenv("PRECIS_MEMORY_ATTRIBUTION_GATE", "reject")
    with pytest.raises(BadInput, match="ungrounded") as exc:
        handler.put(text=f"it is 5 nm per memory:{src}.")
    assert "my estimate" in (exc.value.next or "")
    # An unresolvable cite is not a grounding failure, even in reject mode.
    handler.put(text="it is 5 nm per memory:99999999.")


def test_agent_can_tag_audit_on_memory(handler: MemoryHandler, store: Store) -> None:
    mid = id_of(handler.put(text="plain note").body)
    handler.tag(id=mid, add=["AUDIT:ungrounded-number"])
    assert _audit_tags(store, mid) == ["AUDIT:ungrounded-number"]


def test_attribution_fail_open_keeps_existing_flag(
    handler: MemoryHandler,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    src = id_of(handler.put(text="no figures here").body)
    mid = id_of(handler.put(text=f"it is 5 nm per memory:{src}.").body)
    assert _audit_tags(store, mid) == ["AUDIT:ungrounded-number"]

    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr("precis.handlers.memory.ungrounded_cited_numbers", boom)
    with caplog.at_level(logging.WARNING, logger="precis.handlers.memory"):
        assert handler._attribution_misses("anything 5 nm memory:1") is None
    warned = [r for r in caplog.records if "failed open" in r.getMessage()]
    assert warned, "the fail-open path must log"
    assert warned[0].exc_info is not None, "with the traceback, or it is undebuggable"
    handler.edit(id=mid, mode="replace", text="no figures at all")
    assert _audit_tags(store, mid) == ["AUDIT:ungrounded-number"]


def test_attribution_clean_rewrite_keeps_hand_set_flag(
    handler: MemoryHandler, store: Store
) -> None:
    mid = id_of(handler.put(text="plain note").body)
    handler.tag(id=mid, add=["AUDIT:ungrounded-number"])  # set_by agent
    handler.edit(id=mid, mode="replace", text="still plain, no figures")
    assert _audit_tags(store, mid) == ["AUDIT:ungrounded-number"]


# ---------------------------------------------------------------------------
# thread lead-line hint on edit
# ---------------------------------------------------------------------------


def _thread(handler: MemoryHandler, *tags: str) -> int:
    return id_of(
        handler.put(
            text="Left: wire the hook\nmore detail",
            title="a thread",
            tags=["SPACE:repo-dev", *tags],
        ).body
    )


def test_thread_edit_hint_echoes_an_unchanged_lead_line(
    handler: MemoryHandler,
) -> None:
    edits: list[dict[str, Any]] = [
        {"mode": "find-replace", "find": "more detail", "text": "x y"},
        {"mode": "replace", "text": "Left: wire the hook\nnew body"},
        {"mode": "insert", "find": "more detail", "text": "!", "where": "after"},
    ]
    for kw in edits:
        mid = _thread(handler, "section:threads")
        out = handler.edit(id=mid, **kw)
        assert "hint: lead line still reads 'Left: wire the hook'" in out.body
        assert (
            f"{render_verb('edit', 'memory', id=mid, mode='find-replace', find='Left: wire the hook', text='Left: …')}"
        ) in out.body
        assert f"finished: {render_verb('delete', 'memory', id=mid)}" in out.body


def test_thread_edit_hint_truncates_a_long_lead_line(
    handler: MemoryHandler,
) -> None:
    long = "Left: " + "z" * 300
    mid = id_of(
        handler.put(
            text=f"{long}\nb", title="t", tags=["SPACE:repo-dev", "section:threads"]
        ).body
    )
    out = handler.edit(id=mid, mode="find-replace", find="\nb", text="\nc")
    assert "hint: lead line still reads 'Left: zzz" in out.body
    assert "z" * 300 not in out.body and "…'" in out.body


def test_thread_edit_hint_find_is_a_body_substring_for_long_lead(
    handler: MemoryHandler,
) -> None:
    long = "Left: " + "z" * 300
    mid = id_of(
        handler.put(
            text=f"{long}\nb", title="t", tags=["SPACE:repo-dev", "section:threads"]
        ).body
    )
    out = handler.edit(id=mid, mode="find-replace", find="\nb", text="\nc")
    m = re.search(r'"find": "([^"]*)", "text": "Left: …"', out.body)
    assert m is not None
    assert m.group(1) in long and len(m.group(1)) < 120


def test_thread_edit_hint_absent_when_the_lead_line_changed(
    handler: MemoryHandler,
) -> None:
    mid = _thread(handler, "section:threads")
    out = handler.edit(
        id=mid, mode="find-replace", find="wire the hook", text="hook wired"
    )
    assert "lead line" not in out.body
    out = handler.edit(id=mid, mode="replace", text="Left: other\nmore detail")
    assert "lead line" not in out.body


def test_thread_edit_hint_absent_on_non_thread_nodes(
    handler: MemoryHandler,
) -> None:
    mid = _thread(handler, "section:gotchas")
    out = handler.edit(id=mid, mode="find-replace", find="more detail", text="x")
    assert "lead line" not in out.body
    out = handler.edit(id=mid, mode="replace", text="Left: wire the hook\nzzz")
    assert "lead line" not in out.body


def test_agent_cannot_write_system_dream_values(handler: MemoryHandler) -> None:
    """gr478481: DREAM:consolidated / DREAM:acquire are system-minted; the
    agent put/tag verbs refuse them. DREAM:speculative stays writable (the
    dream agent uses it), and the system supersede path still stamps
    consolidated."""
    for bad in ("DREAM:consolidated", "DREAM:acquire"):
        with pytest.raises(BadInput, match="system-set"):
            handler.put(text="a hunch", tags=[bad])
    resp = handler.put(text="a hunch", tags=["DREAM:speculative"])
    mid = id_of(resp.body)
    assert "DREAM:speculative" in {str(t) for t in handler.store.tags_for(mid)}
    # The dream's thread marker must coexist with DREAM:speculative — a
    # closed ``DREAM:thread`` value can't (closed-axis replace semantics),
    # so it is the open tag ``dream-thread`` (gr504795).
    resp = handler.put(text="a thread", tags=["dream-thread", "DREAM:speculative"])
    tid = id_of(resp.body)
    assert {"dream-thread", "DREAM:speculative"} <= {
        str(t) for t in handler.store.tags_for(tid)
    }
    for bad in ("DREAM:consolidated", "DREAM:acquire"):
        with pytest.raises(BadInput, match="system-set"):
            handler.tag(id=mid, add=[bad])
    # the system writer path is unaffected
    sid = handler.write_system(text="sys note", tags=["DREAM:consolidated"])
    assert "DREAM:consolidated" in {str(t) for t in handler.store.tags_for(sid)}
    # a system note gets no default SPACE tag (not research recall)
    assert not any(str(t).startswith("SPACE:") for t in handler.store.tags_for(sid))
    # supersede's new_tags= is an agent write too
    other = id_of(handler.put(text="a hunch, again").body)
    with pytest.raises(BadInput, match="system-set"):
        handler.supersede(
            merge_ids=[mid, other], new_text="a hunch", new_tags=["DREAM:acquire"]
        )


def test_dream_thread_daily_cap_counts_both_tag_spellings(
    handler: MemoryHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write-boundary thread cap counts ``dream-thread`` (current) and
    the legacy bare ``thread:`` together — renaming the tag doesn't buy a
    fresh allowance (2026-10 dream hygiene)."""
    monkeypatch.setenv("PRECIS_THREAD_DAILY_CAP", "2")
    handler.put(text="thread one", tags=["dream-thread", "DREAM:speculative"])
    handler.put(text="thread two", tags=["thread:", "DREAM:speculative"])
    with pytest.raises(BadInput, match="capped at 2"):
        handler.put(text="thread three", tags=["dream-thread", "DREAM:speculative"])


def test_search_scope_title_vs_body(handler: MemoryHandler, store: Store) -> None:
    ref_id = _put_repo_dev(
        handler,
        store,
        "ocelot lives only in the body",
        "Pangolin header",
        hook="lemur hook",
    )
    for scope in ("title", "body"):
        for view in (None, "index"):
            hit_t = handler.search(q="pangolin", mode="lexical", scope=scope, view=view)
            hit_b = handler.search(q="ocelot", mode="lexical", scope=scope, view=view)
            found_t = f"me{ref_id}" in hit_t.body or f"memory {ref_id}" in hit_t.body
            found_b = f"me{ref_id}" in hit_b.body or f"memory {ref_id}" in hit_b.body
            assert found_t == (scope == "title"), (scope, view, "title word")
            assert found_b == (scope == "body"), (scope, view, "body word")
    # omitted = both
    assert f"memory {ref_id}" in handler.search(q="pangolin", mode="lexical").body
    assert f"memory {ref_id}" in handler.search(q="ocelot", mode="lexical").body


def test_search_scope_rejects_other_values(handler: MemoryHandler) -> None:
    with pytest.raises(BadInput) as ei:
        handler.search(q="x", scope="everything")
    assert "title" in str(getattr(ei.value, "options", "")) + str(ei.value)
    with pytest.raises(BadInput):
        handler.search(q="x", scope="nope", view="index")


def _card_text(store: Store, ref_id: int) -> str | None:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT text FROM chunks WHERE ref_id = %s AND ord = -1 "
            "AND chunk_kind = 'card_combined'",
            (ref_id,),
        ).fetchone()
    return None if row is None else str(row[0])


def test_header_card_makes_title_and_hook_searchable(
    handler: MemoryHandler, store: Store
) -> None:
    ref_id = _put_repo_dev(
        handler,
        store,
        "the body talks about something else entirely",
        "Wombat sizing rule",
        hook="narwhal pinning",
    )
    assert _card_text(store, ref_id) == "Wombat sizing rule\nnarwhal pinning"
    for word in ("wombat", "narwhal"):
        default = handler.search(q=word, mode="lexical").body
        assert f"memory {ref_id}" in default, word
        # The render shows the body, not the card text.
        assert "something else entirely" in default
        index = handler.search(
            q=word, mode="lexical", tags=["SPACE:repo-dev"], view="index"
        ).body
        assert f"me{ref_id}" in index, word


def test_title_edit_reemits_header_card(handler: MemoryHandler, store: Store) -> None:
    ref_id = _put_repo_dev(handler, store, "plain body prose", "Quokka header")
    handler.edit(id=ref_id, text="plain body prose", title="Axolotl header")
    assert _card_text(store, ref_id) == "Axolotl header"
    assert f"memory {ref_id}" not in handler.search(q="quokka", mode="lexical").body
    assert f"memory {ref_id}" in handler.search(q="axolotl", mode="lexical").body
    handler.edit(id=ref_id, meta={"hook": "tapir hook"})
    assert _card_text(store, ref_id) == "Axolotl header\ntapir hook"
    assert f"memory {ref_id}" in handler.search(q="tapir", mode="lexical").body


def test_header_card_text_skips_empty_parts() -> None:
    from precis.store._chunks_ops import header_card_text

    assert header_card_text("  Title ", None) == "Title"
    assert header_card_text("", " hook ") == "hook"
    assert header_card_text(None, "  ") == ""


def test_put_thread_node_hints_at_a_same_prefix_peer(
    handler: MemoryHandler,
) -> None:
    """gr485358: one section:threads node per campaign — a second ``put``
    whose title prefix (text before the first date) matches a live thread
    node's gets a Next row offering the in-place rewrite."""
    first = handler.put(
        text="Left: slice 1 done\n\nstate",
        title="Fleet wave — 2026-10-13",
        tags=["SPACE:repo-dev", "section:threads"],
    )
    first_id = id_of(first.body)

    second = handler.put(
        text="Left: slice 2 next\n\nstate",
        title="Fleet wave — 2026-10-14",
        tags=["SPACE:repo-dev", "section:threads"],
    )

    assert (
        f"{render_verb('edit', 'memory', id=f'me{first_id}', mode='replace').removesuffix('}')}"
        in second.body
    )
    assert "already covers 'fleet wave'" in second.body


def test_put_thread_node_no_hint_on_a_fresh_prefix(
    handler: MemoryHandler,
) -> None:
    handler.put(
        text="Left: slice 1 done\n\nstate",
        title="Fleet wave — 2026-10-13",
        tags=["SPACE:repo-dev", "section:threads"],
    )

    other = handler.put(
        text="Left: start\n\nstate",
        title="Parser rewrite — 2026-10-14",
        tags=["SPACE:repo-dev", "section:threads"],
    )

    assert "already covers" not in other.body
    # a non-thread node with a matching prefix is not a duplicate either
    plain = handler.put(
        text="a note",
        title="Fleet wave — 2026-10-15",
        tags=["SPACE:repo-dev"],
    )
    assert "already covers" not in plain.body


def test_put_inline_link_routes_edge_annotation_to_the_edge(
    handler: MemoryHandler, store: Store
) -> None:
    """gr715314: ``put(link=, rel='derived-from', meta={model, prompt_version,
    run_id, why, evidence})`` annotates the new edge; the node's meta keeps
    only its own allowlisted keys."""
    src = id_of(handler.put(text="the source memory").body)
    edge = {
        "model": "m1",
        "prompt_version": "v1",
        "run_id": "r1",
        "why": "setup read from the paper",
        "evidence": "pc1",
    }
    new = id_of(
        handler.put(
            text="a derived setup",
            link=f"memory:{src}",
            rel="derived-from",
            meta={"hook": "setup note", **edge},
        ).body
    )
    ref = store.get_ref(kind="memory", id=new)
    assert ref is not None
    node_meta = ref.meta or {}
    assert node_meta.get("hook") == "setup note"
    assert not set(edge) & set(node_meta)
    assert "link_meta" not in node_meta
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta FROM links WHERE src_ref_id = %s AND dst_ref_id = %s",
            (new, src),
        ).fetchone()
    assert row is not None and edge.items() <= row[0].items()


def test_put_edge_annotation_without_link_still_refused(
    handler: MemoryHandler,
) -> None:
    with pytest.raises(BadInput, match="not writable"):
        handler.put(text="no link", meta={"run_id": "r1"})


def test_put_inline_link_to_paper_chunk_under_machine_writer(
    handler: MemoryHandler, store: Store
) -> None:
    """gr715314's reported shape, end to end: a worker's setup put targets
    an actual paper chunk (a ``pc…`` handle) under a model writer context.
    All five annotation keys land on the chunk edge — admitted by the
    machine-edge gate — while the memory node keeps only its own meta."""
    from precis.store.revision_context import revision_context
    from precis.utils import handle_registry

    paper = store.insert_ref(kind="paper", slug="gr715314-setup-paper", title="p")
    with store.pool.connection() as conn:
        row = conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text, meta) "
            "VALUES (%s, 0, 'paragraph', 'methods chunk', '{}'::jsonb) "
            "RETURNING chunk_id",
            (paper.id,),
        ).fetchone()
        assert row is not None
        chunk_id = int(row[0])
    pin = handle_registry.format_handle("paper", chunk_id, chunk=True)
    edge = {
        "model": "gpt-6-astra",
        "prompt_version": "read-paper-v2",
        "run_id": "run-gr715314",
        "why": "the setup is stated in this methods chunk",
        "evidence": [pin],
    }
    with revision_context(trust_origin="generated", model="gpt-6-astra"):
        new = id_of(
            handler.put(
                text="Setup: DFT PBE+U (VASP)",
                link=pin,
                rel="derived-from",
                meta={"hook": "setup note", **edge},
            ).body
        )
    ref = store.get_ref(kind="memory", id=new)
    assert ref is not None
    node_meta = ref.meta or {}
    assert node_meta.get("hook") == "setup note"
    assert not set(edge) & set(node_meta)
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT l.meta, dc.ord AS dst_ord, l.dst_chunk_id "
            "FROM links l LEFT JOIN chunks dc ON dc.chunk_id = l.dst_chunk_id "
            "WHERE l.src_ref_id = %s AND l.dst_ref_id = %s",
            (new, paper.id),
        ).fetchone()
    assert row is not None
    link_meta, dst_ord, dst_chunk_id = row
    assert edge.items() <= link_meta.items()
    assert dst_ord == 0
    assert dst_chunk_id == chunk_id


def _body_chunk_id(store: Store, ref_id: int) -> int:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT chunk_id FROM chunks WHERE ref_id = %s "
            "AND chunk_kind = 'memory_body'",
            (ref_id,),
        ).fetchone()
    assert row is not None
    return int(row[0])


def test_edit_replace_repoints_inbound_chunk_scoped_edge(
    handler: MemoryHandler, store: Store
) -> None:
    """gr782951's exact shape: an inbound ``derived-from`` edge pinned on
    the ``memory_body`` chunk (``memory:chunk:<id>``) survives a whole-body
    ``edit(mode='replace')`` — re-pointed onto the replacement chunk, not
    cascade-deleted with the old one — and the ack names the re-point."""
    mid = id_of(handler.put(text="old body prose").body)
    src = store.insert_ref(kind="paper", slug="gr782951-src", title="src")
    old_chunk = _body_chunk_id(store, mid)
    store.add_link(
        src_ref_id=src.id, dst_ref_id=mid, dst_pos=0, relation="derived-from"
    )

    resp = handler.edit(id=mid, mode="replace", text="rewritten body prose")

    new_chunk = _body_chunk_id(store, mid)
    assert new_chunk != old_chunk
    with store.pool.connection() as conn:
        link = conn.execute(
            "SELECT dst_chunk_id FROM links "
            "WHERE src_ref_id = %s AND dst_ref_id = %s "
            "AND relation = 'derived-from'",
            (src.id, mid),
        ).fetchone()
    assert link is not None, "chunk-scoped edge was dropped by the rewrite"
    assert int(link[0]) == new_chunk
    assert "re-pointed 1 edge(s)" in resp.body


def test_edit_find_replace_repoints_outbound_chunk_scoped_edge(
    handler: MemoryHandler, store: Store
) -> None:
    """The same cascade hole on the source side: an edge whose
    ``src_chunk_id`` is the rewritten ``memory_body`` chunk survives an
    anchored ``find-replace`` body edit."""
    mid = id_of(handler.put(text="alpha beta gamma").body)
    dst = store.insert_ref(kind="paper", slug="gr782951-dst", title="dst")
    store.add_link(
        src_ref_id=mid, src_pos=0, dst_ref_id=dst.id, relation="derived-from"
    )

    resp = handler.edit(id=mid, mode="find-replace", find="beta", text="BETA")

    new_chunk = _body_chunk_id(store, mid)
    with store.pool.connection() as conn:
        link = conn.execute(
            "SELECT src_chunk_id FROM links "
            "WHERE src_ref_id = %s AND dst_ref_id = %s "
            "AND relation = 'derived-from'",
            (mid, dst.id),
        ).fetchone()
    assert link is not None, "chunk-scoped edge was dropped by the rewrite"
    assert int(link[0]) == new_chunk
    assert "re-pointed 1 edge(s)" in resp.body


def test_delete_body_chunk_degrounds_chunk_scoped_edges(
    handler: MemoryHandler, store: Store
) -> None:
    """Clearing the body outright (no replacement chunk to re-home onto)
    de-grounds a chunk-pinned edge to ref-level instead of dropping it —
    gr782951's sanctioned fallback."""
    mid = id_of(handler.put(text="body to clear").body)
    src = store.insert_ref(kind="paper", slug="gr782951-clear-src", title="src")
    store.add_link(
        src_ref_id=src.id, dst_ref_id=mid, dst_pos=0, relation="derived-from"
    )

    cleared = store.chunks.delete_body_chunk(mid, chunk_kind="memory_body")

    assert cleared == "body to clear"
    with store.pool.connection() as conn:
        link = conn.execute(
            "SELECT dst_chunk_id FROM links "
            "WHERE src_ref_id = %s AND dst_ref_id = %s "
            "AND relation = 'derived-from'",
            (src.id, mid),
        ).fetchone()
    assert link is not None, "chunk-scoped edge was dropped by the clear"
    assert link[0] is None


def test_edit_replace_keeps_stamped_edge_trust(
    handler: MemoryHandler, store: Store
) -> None:
    """Review td784428 (1): the re-home is bookkeeping, not the body
    writer's claim — a trust-stamped inbound edge keeps its own
    origin/confidence across a rewrite under a converted writer (it used
    to restamp to the writer's ``<origin>/hunch``)."""
    from precis.store.revision_context import revision_context

    mid = id_of(handler.put(text="old body prose").body)
    src = store.insert_ref(kind="paper", slug="gr782951-trust-src", title="s")
    with revision_context(trust_origin="human", trust_actor_type="human"):
        store.add_link(
            src_ref_id=src.id, dst_ref_id=mid, dst_pos=0, relation="derived-from"
        )

    with revision_context(trust_origin="computed", trust_actor_type="worker"):
        handler.edit(id=mid, mode="replace", text="rewritten body prose")

    new_chunk = _body_chunk_id(store, mid)
    with store.pool.connection() as conn:
        link = conn.execute(
            "SELECT dst_chunk_id, trust_origin, trust_confidence,"
            " trust_write_version FROM links"
            " WHERE src_ref_id = %s AND dst_ref_id = %s"
            " AND relation = 'derived-from'",
            (src.id, mid),
        ).fetchone()
    assert link is not None
    assert int(link[0]) == new_chunk
    assert (link[1], link[2], int(link[3])) == ("human", "hunch", 1)


def test_replace_body_chunk_context_free_keeps_stamped_edge(
    handler: MemoryHandler, store: Store
) -> None:
    """Review td784428 (1): a context-free rewrite — the
    ``cli/conventions.py`` shape — no longer aborts on a trust-stamped
    chunk-pinned edge; the stamp holds."""
    from precis.store.revision_context import revision_context

    mid = id_of(handler.put(text="old body prose").body)
    src = store.insert_ref(kind="paper", slug="gr782951-cf-src", title="s")
    with revision_context(trust_origin="human", trust_actor_type="human"):
        store.add_link(
            src_ref_id=src.id, dst_ref_id=mid, dst_pos=0, relation="derived-from"
        )

    # No write context at all — the pre-fix UPDATE refused on the
    # version-1 edge and took the whole rewrite down with it.
    store.chunks.replace_body_chunk(mid, "new body", chunk_kind="memory_body")

    new_chunk = _body_chunk_id(store, mid)
    with store.pool.connection() as conn:
        link = conn.execute(
            "SELECT dst_chunk_id, trust_origin, trust_confidence,"
            " trust_write_version FROM links"
            " WHERE src_ref_id = %s AND dst_ref_id = %s"
            " AND relation = 'derived-from'",
            (src.id, mid),
        ).fetchone()
    assert link is not None
    assert int(link[0]) == new_chunk
    assert (link[1], link[2], int(link[3])) == ("human", "hunch", 1)


def _second_body_chunk(store: Store, ref_id: int, ord_: int = 5) -> int:
    """A duplicate ``memory_body`` chunk — the state behind every
    two-pins-collapse-on-rewrite test."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text, meta) "
            "VALUES (%s, %s, 'memory_body', 'duplicate body', '{}'::jsonb) "
            "RETURNING chunk_id",
            (ref_id, ord_),
        ).fetchone()
    assert row is not None
    return int(row[0])


def _link_id_on(store: Store, chunk_id: int) -> int:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT link_id FROM links WHERE dst_chunk_id = %s", (chunk_id,)
        ).fetchone()
    assert row is not None
    return int(row[0])


def _attach_evidence(store: Store, link_id: int, ref_id: int, chunk_id: int) -> None:
    """One ``anchors`` + ``evidence_anchors`` pair on ``link_id`` — the
    row the collision drop takes with it."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "INSERT INTO anchors (target_type, quote, fingerprint, ref_id,"
            " chunk_id, char_start, char_end) VALUES"
            " ('text', 'the quoted span', 'fp', %s, %s, 0, 5)"
            " RETURNING anchor_id",
            (ref_id, chunk_id),
        ).fetchone()
        assert row is not None
        conn.execute(
            "INSERT INTO evidence_anchors (link_id, anchor_id) VALUES (%s, %s)",
            (link_id, int(row[0])),
        )


def test_edit_replace_discloses_collapsed_edge_and_evidence(
    handler: MemoryHandler, store: Store
) -> None:
    """Review td784428 (3): two edges pinned on two doomed body chunks
    collapse onto one tuple on the rewrite — the lower link_id survives,
    the other drops with its ``evidence_anchors``, and the ack names the
    loss instead of reporting only the move."""
    mid = id_of(handler.put(text="old body prose").body)
    src = store.insert_ref(kind="paper", slug="gr782951-coll-src", title="s")
    store.add_link(
        src_ref_id=src.id, dst_ref_id=mid, dst_pos=0, relation="derived-from"
    )
    dupe = _second_body_chunk(store, mid)
    store.add_link(
        src_ref_id=src.id, dst_ref_id=mid, dst_pos=5, relation="derived-from"
    )
    loser = _link_id_on(store, dupe)
    _attach_evidence(store, loser, mid, dupe)

    resp = handler.edit(id=mid, mode="replace", text="rewritten body prose")

    assert "re-pointed 1 edge(s)" in resp.body
    assert "dropped 1 edge(s)" in resp.body
    assert "1 evidence anchor(s)" in resp.body
    new_chunk = _body_chunk_id(store, mid)
    with store.pool.connection() as conn:
        links = conn.execute(
            "SELECT link_id, dst_chunk_id FROM links"
            " WHERE src_ref_id = %s AND dst_ref_id = %s"
            " AND relation = 'derived-from'",
            (src.id, mid),
        ).fetchall()
        evidence = conn.execute(
            "SELECT count(*) FROM evidence_anchors WHERE link_id = %s",
            (loser,),
        ).fetchone()
    assert len(links) == 1
    assert int(links[0][0]) != loser and int(links[0][1]) == new_chunk
    assert evidence == (0,)


def test_delete_body_chunk_discloses_degrounded_collision(
    handler: MemoryHandler, store: Store
) -> None:
    """Review td784428 (3) on the clear path: a chunk-pinned edge
    de-grounded by ``delete_body_chunk`` can land on an identical
    ref-level edge — the ref-level twin survives, the pinned edge drops
    and the report names it (and the evidence it took)."""
    from precis.store._chunks_ops import ChunkLinkRehome

    mid = id_of(handler.put(text="body to clear").body)
    src = store.insert_ref(kind="paper", slug="gr782951-twin-src", title="s")
    store.add_link(src_ref_id=src.id, dst_ref_id=mid, relation="derived-from")
    store.add_link(
        src_ref_id=src.id, dst_ref_id=mid, dst_pos=0, relation="derived-from"
    )
    pinned = _link_id_on(store, _body_chunk_id(store, mid))
    _attach_evidence(store, pinned, mid, _body_chunk_id(store, mid))

    rehome: list[ChunkLinkRehome] = []
    cleared = store.chunks.delete_body_chunk(
        mid, chunk_kind="memory_body", repointed_out=rehome
    )

    assert cleared == "body to clear"
    assert rehome[0].moved == 0
    assert rehome[0].dropped == (pinned,)
    assert rehome[0].evidence_lost == 1
    with store.pool.connection() as conn:
        links = conn.execute(
            "SELECT link_id, dst_chunk_id FROM links"
            " WHERE src_ref_id = %s AND dst_ref_id = %s"
            " AND relation = 'derived-from'",
            (src.id, mid),
        ).fetchall()
    assert len(links) == 1
    assert int(links[0][0]) != pinned and links[0][1] is None


def test_delete_body_chunk_reports_racing_ref_level_twin(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review td784428 (FIX 2): a ref-level ``add_link`` can claim the
    de-grounded destination tuple between the re-home's collision read
    and its UPDATE — its FK ``FOR KEY SHARE`` does not wait on the
    rewrite's ``FOR NO KEY UPDATE``. The clear used to die on the bare
    unique violation; the savepoint retry re-plans, sees the committed
    twin, and drops + reports the colliding pin instead."""
    import precis.store._chunks_ops as chunks_ops
    from precis.store._chunks_ops import ChunkLinkRehome

    mid = id_of(handler.put(text="body to clear").body)
    src = store.insert_ref(kind="paper", slug="gr782951-racetwin-src", title="s")
    store.add_link(
        src_ref_id=src.id, dst_ref_id=mid, dst_pos=0, relation="derived-from"
    )
    pinned = _link_id_on(store, _body_chunk_id(store, mid))
    _attach_evidence(store, pinned, mid, _body_chunk_id(store, mid))

    real_plan = chunks_ops._chunk_link_move_plan
    raced = False

    def plan_then_race(
        conn: Any, doomed_ids: list[int], new_id: int | None
    ) -> tuple[int, list[int]]:
        nonlocal raced
        plan = real_plan(conn, doomed_ids, new_id)
        if not raced:
            raced = True
            # The competitor commits after the plan's snapshot but
            # before the UPDATE — the de-grounded twin the move wanted.
            store.add_link(src_ref_id=src.id, dst_ref_id=mid, relation="derived-from")
        return plan

    monkeypatch.setattr(chunks_ops, "_chunk_link_move_plan", plan_then_race)
    rehome: list[ChunkLinkRehome] = []
    cleared = store.chunks.delete_body_chunk(
        mid, chunk_kind="memory_body", repointed_out=rehome
    )

    assert cleared == "body to clear"
    assert rehome[0].moved == 0
    assert rehome[0].dropped == (pinned,)
    assert rehome[0].evidence_lost == 1
    with store.pool.connection() as conn:
        links = conn.execute(
            "SELECT link_id, dst_chunk_id FROM links"
            " WHERE src_ref_id = %s AND dst_ref_id = %s"
            " AND relation = 'derived-from'",
            (src.id, mid),
        ).fetchall()
    assert len(links) == 1
    assert int(links[0][0]) != pinned and links[0][1] is None


def test_edit_dry_run_discloses_pinned_edge_plan(
    handler: MemoryHandler, store: Store
) -> None:
    """Review td784428 (3): the dry-run names the re-homes and the drops
    — the gripe's preview listed the dependant edge without saying it
    could die."""
    mid = id_of(handler.put(text="old body prose").body)
    src = store.insert_ref(kind="paper", slug="gr782951-dry-src", title="s")
    store.add_link(
        src_ref_id=src.id, dst_ref_id=mid, dst_pos=0, relation="derived-from"
    )
    dupe = _second_body_chunk(store, mid)
    store.add_link(
        src_ref_id=src.id, dst_ref_id=mid, dst_pos=5, relation="derived-from"
    )
    _attach_evidence(store, _link_id_on(store, dupe), mid, dupe)

    resp = handler.edit(id=mid, mode="replace", text="new body", dry_run=True)

    assert "1 would re-point onto the rewritten chunk" in resp.body
    assert "1 would drop" in resp.body
    assert "1 evidence anchor(s) lost" in resp.body
    # A meta-only preview doesn't rewrite the body — no edge plan.
    meta = handler.edit(id=mid, meta={"hook": "idx"}, dry_run=True)
    assert "Chunk-pinned edges" not in meta.body


def test_replace_body_chunk_serializes_racing_chunk_pin(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review td784428 (2): a link insert pinned on the doomed chunk,
    racing the rewrite inside its transaction, must serialize — fail the
    FK check once the chunk is gone rather than commit an edge the
    cascade then silently deletes."""
    import precis.store._chunks_ops as chunks_ops

    mid = id_of(handler.put(text="old body prose").body)
    src = store.insert_ref(kind="paper", slug="gr782951-race-src", title="s")
    doomed = _body_chunk_id(store, mid)
    locked = Event()
    release = Event()
    real_rehome = chunks_ops._rehome_chunk_links

    def paused(conn: Any, doomed_ids: list[int], new_id: int | None) -> Any:
        locked.set()
        assert release.wait(timeout=30)
        return real_rehome(conn, doomed_ids, new_id)

    monkeypatch.setattr(chunks_ops, "_rehome_chunk_links", paused)
    racer_error: list[BaseException] = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(
            store.chunks.replace_body_chunk,
            mid,
            "new body",
            chunk_kind="memory_body",
        )
        assert locked.wait(timeout=30)
        with store.pool.connection() as racer:
            racer.execute("SET LOCAL lock_timeout = '2s'")
            try:
                racer.execute(
                    "INSERT INTO links (src_ref_id, dst_ref_id, dst_chunk_id,"
                    " relation, set_by)"
                    " VALUES (%s, %s, %s, 'derived-from', 'agent')",
                    (src.id, mid, doomed),
                )
                racer.commit()
            except Exception as exc:  # any refusal counts
                racer_error.append(exc)
        release.set()
        writer.result(timeout=30)
    assert racer_error, (
        "the racing pin committed an edge to the doomed chunk — the "
        "rewrite's DELETE then cascaded it away silently"
    )
    with store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM links WHERE src_ref_id = %s AND dst_ref_id = %s",
            (src.id, mid),
        ).fetchone()
    assert n == (0,)


def test_replace_body_chunk_serializes_concurrent_rewrites(
    handler: MemoryHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review td784428 (4): two concurrent rewrites on one ref serialize
    on the parent ``refs`` row — the second waits out the first's
    commit, then reads the fresh body and replaces IT. Without the ref
    lock the second resumed its doomed-chunk lock to zero rows and
    appended a second body at the next ord."""
    import precis.store._chunks_ops as chunks_ops

    mid = id_of(handler.put(text="old body prose").body)
    locked = Event()
    release = Event()
    real_rehome = chunks_ops._rehome_chunk_links

    def paused(conn: Any, doomed_ids: list[int], new_id: int | None) -> Any:
        locked.set()
        assert release.wait(timeout=30)
        return real_rehome(conn, doomed_ids, new_id)

    monkeypatch.setattr(chunks_ops, "_rehome_chunk_links", paused)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            store.chunks.replace_body_chunk,
            mid,
            "first rewrite",
            chunk_kind="memory_body",
        )
        assert locked.wait(timeout=30)
        second = pool.submit(
            store.chunks.replace_body_chunk,
            mid,
            "second rewrite",
            chunk_kind="memory_body",
        )
        release.set()
        first.result(timeout=30)
        # The second writer saw the first's committed body (its return
        # is the replaced text), then overwrote it — never a second
        # body chunk.
        assert second.result(timeout=30) == "first rewrite"
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ord, text FROM chunks WHERE ref_id = %s "
            "AND chunk_kind = 'memory_body' ORDER BY ord",
            (mid,),
        ).fetchall()
    assert [(int(r[0]), r[1]) for r in rows] == [(0, "second rewrite")]


def test_edit_replace_records_one_body_revise_act(
    handler: MemoryHandler, store: Store
) -> None:
    """Review td784428 (4): a single body rewrite's audit is the one
    ``revise`` act a plain DELETE + INSERT records — the scratch-ord
    settle runs under ``precis.trust_internal`` (migration 0369) so
    ``chunks_trust_body_update`` cannot re-run the body guard for a
    move that changes no content."""
    from precis.store.revision_context import revision_context

    mid = id_of(handler.put(text="old body prose").body)
    with revision_context(trust_origin="computed", trust_actor_type="worker"):
        handler.edit(id=mid, mode="replace", text="rewritten body prose")

    with store.pool.connection() as conn:
        body_acts = [
            act
            for (acts,) in conn.execute(
                "SELECT trust_acts FROM revisions "
                "WHERE target_kind = 'ref' AND target_id = %s",
                (mid,),
            )
            for act in (acts or [])
            if isinstance(act, dict) and act.get("via") == "body"
        ]
    assert len(body_acts) == 1
    assert body_acts[0]["action"] == "revise"
