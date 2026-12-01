"""DraftHandler — the verb surface over the draft store ops."""

from __future__ import annotations

import ast
import base64
import re
from typing import Any

import pytest

from precis.dispatch import Hub
from precis.draft import lint as _draft_lint
from precis.errors import BadInput, Gone, NotFound, ResultBudgetExceeded, Unsupported
from precis.handlers.draft import DraftHandler
from precis.store.store import Store
from tests.conftest import denonce
from tests.factories import insert_gist


def _dc(body: str) -> str:
    """Extract the universal handles ``dc<id>`` handle from a draft response."""
    m = re.search(r"dc\d+", body)
    assert m is not None, f"no dc handle in {body!r}"
    return m.group(0)


_denonce = denonce


@pytest.fixture
def draft(hub: Hub) -> DraftHandler:
    return DraftHandler(hub=hub)


def _proj(hub: Hub) -> int:
    return hub.live_store.insert_ref(kind="todo", slug=None, title="Proj").id


def _order(hub: Hub, slug: str) -> list:
    ref = hub.live_store.get_ref(kind="draft", id=slug)
    assert ref is not None
    return hub.live_store.drafts.reading_order(ref.id)


def _paper_chunk_handle(hub: Hub, paper_id: int) -> str:
    """A real, resolvable ``pc<id>`` handle — the write path hard-rejects
    handle-shaped references that resolve to nothing, so tests wanting an
    incidental clean citation must cite something real."""
    from precis.store.types import ChunkInsert

    row = hub.live_store.chunks.insert_chunks(
        paper_id, [ChunkInsert(ord=0, text="supporting passage")]
    )[0]
    return f"pc{row.id}"


def _chunk_text(hub: Hub, handle: str) -> str | None:
    ch = hub.live_store.drafts.get_draft_chunk(handle)
    assert ch is not None
    return ch.text


def _chunk_meta(hub: Hub, handle: str) -> dict[str, Any]:
    ch = hub.live_store.drafts.get_draft_chunk(handle)
    assert ch is not None
    return ch.meta


def test_create_requires_project_then_outlines(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    with pytest.raises(BadInput, match="project="):
        draft.put(id="nt", title="Title")  # no project
    r = draft.put(id="nt", title="Title", project=proj)
    assert "created draft 'nt'" in r.body
    out = draft.get(id="nt").body
    assert "Title" in out and bool(re.search(r"dc\d+", out)) and "[heading]" in out


@pytest.mark.parametrize(
    ("kind", "prefix", "slug"), [("memory", "me", None), ("pres", "pr", "prov-src")]
)
def test_chunk_provenance_link_add_and_remove(
    draft: DraftHandler, hub: Hub, kind: str, prefix: str, slug: str | None
) -> None:
    draft.put(id="provenance", title="Draft", project=_proj(hub))
    chunk = _order(hub, "provenance")[0]
    source = hub.live_store.insert_ref(kind=kind, slug=slug, title="Source")
    target = f"{kind}:{prefix}{source.id}"

    with pytest.raises(BadInput, match="targets a chunk"):
        draft.link(id="provenance", target=target, rel="derived-from")

    ack = draft.link(id=chunk.dc, target=target, rel="derived-from")
    assert chunk.dc in ack.body
    (edge,) = hub.live_store.links_for(
        chunk.ref_id, direction="out", relation="derived-from"
    )
    assert edge.src_chunk_id == chunk.chunk_id
    assert edge.dst_ref_id == source.id
    assert edge.dst_chunk_id is None

    draft.link(id=chunk.dc, target=target, rel="derived-from", mode="remove")
    assert not hub.live_store.links_for(
        chunk.ref_id, direction="out", relation="derived-from"
    )


def test_recent_list_path_redirects_to_search(draft: DraftHandler, hub: Hub) -> None:
    # gr48523(2): a '/recent'-style list path on a slug-addressed kind used to
    # dead-end as "slug '/recent' not found". It now raises a BadInput that
    # names the real recovery path (search) instead of a bogus NotFound.
    with pytest.raises(BadInput, match="no '/recent' list view") as ei:
        draft.get(id="/recent")
    assert "search(kind='draft'" in (ei.value.next or "")


def test_dry_run_previews_text_edit_without_writing(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr48518: edit(kind='draft', ..., dry_run=True) used to be swallowed in
    **_kw and the edit applied anyway — a data-loss footgun. It must now render
    a diff preview and write NOTHING (the user wants to see scary rewrites
    before committing)."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="The original paragraph text.",
        at={"after": _order(hub, "nt")[0].handle},
    )
    para_h = _order(hub, "nt")[1].handle

    # whole-chunk rewrite, dry-run → diff preview, no write
    r = draft.edit(
        id=f"{para_h}", text="A completely rewritten paragraph.", dry_run=True
    )
    assert "[dry-run]" in r.body
    assert "original paragraph" in r.body and "rewritten paragraph" in r.body
    assert _chunk_text(hub, para_h) == "The original paragraph text."

    # find-replace, dry-run → preview, no write
    r2 = draft.edit(id=f"{para_h}", find="original", text="pristine", dry_run=True)
    assert "[dry-run]" in r2.body
    assert _chunk_text(hub, para_h) == "The original paragraph text."

    # dry_run='full' shows the whole post-edit text
    r3 = draft.edit(id=f"{para_h}", text="Brand new body.", dry_run="full")
    assert "Brand new body." in r3.body
    assert _chunk_text(hub, para_h) == "The original paragraph text."

    # Applying for real (no dry_run) still writes.
    draft.edit(id=f"{para_h}", text="Committed text.")
    assert _chunk_text(hub, para_h) == "Committed text."


def test_edit_review_verdict_retract_deletes_ledger_row(
    draft: DraftHandler, hub: Hub
) -> None:
    """The un-review door: `edit(review=<checker>,
    verdict='retract')` un-reviews instead of recording — the edit-door twin
    of `Store.retract_review` (tested at the store level in
    test_chunk_review.py), wired through the shared `edit` verb so the web
    reader's un-review endpoint can write through it too."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="A paragraph.",
        at={"after": _order(hub, "nt")[0].handle},
    )
    para = _order(hub, "nt")[1]

    draft.edit(id=f"{para.handle}", review="human", verdict="approved")
    assert [
        r.checker for r in hub.live_store.drafts.review_status_for_chunk(para.chunk_id)
    ] == ["human"]

    r = draft.edit(id=f"{para.handle}", review="human", verdict="retract")
    assert "retracted human review" in r.body
    assert hub.live_store.drafts.review_status_for_chunk(para.chunk_id) == []

    # Retracting again (nothing left to retract) is a clean no-op, not an error.
    r2 = draft.edit(id=f"{para.handle}", review="human", verdict="retract")
    assert "no human review to retract" in r2.body


def test_put_claim_chunk_kind_inserts_without_fk_violation(
    draft: DraftHandler, hub: Hub
) -> None:
    """gripe 57812: put(kind='draft', chunk_kind='claim', ...) into a Claims
    heading (or a bare batched multi-claim write) used to fail with a raw
    ForeignKeyViolation — 'claim' was never registered in chunk_kinds, so the
    INSERT tripped chunks_chunk_kind_fkey (migration 0083 registers it,
    mirroring the 0031 table/aside/listing/term additions). Users had to fall
    back to chunk_kind='paragraph'; now a single claim and a batch both land."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle

    r1 = draft.put(
        id="nt",
        chunk_kind="claim",
        text="1. A widget comprising a frobnicator.",
        at={"after": title_h},
    )
    assert "added 1 chunk" in r1.body
    dc1 = _dc(r1.body)
    chunk1 = hub.live_store.drafts.get_draft_chunk(dc1)
    assert chunk1 is not None
    assert chunk1.chunk_kind == "claim"

    # a second claim, batched right after the first
    r2 = draft.put(
        id="nt",
        chunk_kind="claim",
        text="2. The widget of claim 1, wherein the frobnicator is annular.",
        at={"after": dc1},
    )
    assert "added 1 chunk" in r2.body
    order = _order(hub, "nt")
    assert sum(1 for c in order if c.chunk_kind == "claim") == 2


def test_put_code_chunk_kind_is_verbatim(draft: DraftHandler, hub: Hub) -> None:
    """gr592769: ``chunk_kind='code'`` — registered by migration 0289 (it
    used to die on chunks_chunk_kind_fkey, the same shape as run_log/claim
    before it). The payload is verbatim: ONE chunk even across blank
    lines, no dangling-handle gate on ``[dc…]``-shaped tokens inside, no
    prose lint hints, no mention edges minted, no hygiene scan — and the
    language tag rides ``meta.language``."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    mem = hub.live_store.insert_ref(kind="memory", slug=None, title="note").id

    # The same handle-shaped token in a paragraph is hard-refused …
    with pytest.raises(BadInput, match="unresolved reference"):
        draft.put(
            id="nt",
            chunk_kind="paragraph",
            text="see [dc999999999]",
            at={"after": title_h},
        )
    # … but inside a code payload it is literal source.
    r = draft.put(
        id="nt",
        chunk_kind="code",
        text=(
            "put(kind='draft', id='dc999999999')  # ZQWX\n"
            f"**not bold** -- verbatim -- memory:{mem}\n\n"
            "second block stays in ONE chunk"
        ),
        meta={"language": "python"},
        at={"after": title_h},
    )
    assert "added 1 chunk" in r.body
    assert "⚠" not in r.body
    dc = _dc(r.body)
    chunk = hub.live_store.drafts.get_draft_chunk(dc)
    assert chunk is not None
    assert chunk.chunk_kind == "code"
    assert "\n\n" in (chunk.text or "")  # blank line kept inside one chunk
    assert chunk.meta.get("language") == "python"

    # No mention edge minted from inside the code payload.
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    assert not [
        link
        for link in hub.live_store.links_for(
            ref.id, direction="out", relation="related-to"
        )
        if link.dst_ref_id == mem
    ]

    # An edit keeps the verbatim contract: [dc…] tokens land, no hints.
    r2 = draft.edit(id=dc, text="edited **still** verbatim [dc999999999]")
    assert "edited" in r2.body and "⚠" not in r2.body
    got = hub.live_store.drafts.get_draft_chunk(dc)
    assert got is not None
    assert got.text == "edited **still** verbatim [dc999999999]"

    # The hygiene view never scans inside the code payload (ZQWX is
    # acronym-shaped and undefined anywhere else).
    hygiene = draft.get(id="nt", view="hygiene").body
    assert "undefined abbreviation" not in hygiene


def test_dry_run_rejected_on_structural_op(draft: DraftHandler, hub: Hub) -> None:
    """dry_run has no diff semantics for structural ops (e.g. move) — it must
    reject rather than silently write."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="Body.",
        at={"after": _order(hub, "nt")[0].handle},
    )
    order = _order(hub, "nt")
    title_h, para_h = order[0].handle, order[1].handle
    with pytest.raises(BadInput, match="dry_run has no preview"):
        draft.edit(id=f"{para_h}", move={"before": title_h}, dry_run=True)
    # Order unchanged — the move was refused.
    assert [c.handle for c in _order(hub, "nt")][0] == title_h


def test_move_unknown_key_refused(draft: DraftHandler, hub: Hub) -> None:
    """edit(move={'parent': …}) used to report "moved" while flattening
    the chunk to the root end (gr572842) — now a loud refusal naming the
    valid forms."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    draft.put(
        id="nt",
        chunk_kind="heading",
        text="Intro",
        at={"after": title_h},
    )
    intro_h = _order(hub, "nt")[1].handle
    with pytest.raises(BadInput, match="unknown key") as ei:
        draft.edit(id=f"{intro_h}", move={"parent": title_h})
    assert "'into'" in str(ei.value)  # refusal names the reparent form
    # Order unchanged — the move was refused.
    assert [c.handle for c in _order(hub, "nt")][1] == intro_h


def test_add_read_edit_move_delete(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle

    # add a section heading after the title
    r = draft.put(
        id="nt",
        chunk_kind="heading",
        text="Introduction",
        at={"after": title_h},
    )
    assert "added 1 chunk" in r.body
    intro_h = _order(hub, "nt")[1].handle

    # read it back verbatim (chunk addressing)
    assert "Introduction" in draft.get(id=f"{intro_h}").body

    # edit its text in place
    draft.edit(id=f"{intro_h}", text="Intro v2")
    intro_chunk = hub.live_store.drafts.get_draft_chunk(intro_h)
    assert intro_chunk is not None
    assert intro_chunk.text == "Intro v2"

    # move it before the title
    draft.edit(id=f"{intro_h}", move={"before": title_h})
    assert [c.handle for c in _order(hub, "nt")][0] == intro_h

    # retire it (soft-delete)
    draft.delete(id=f"{intro_h}")
    assert intro_h not in [c.handle for c in _order(hub, "nt")]


def test_get_accepts_draft_tilde_chunk_selector(draft: DraftHandler, hub: Hub) -> None:
    """gr477862: ``<slug>~dc<N>`` / ``dr<ref>~dc<N>`` address the chunk."""
    draft.put(id="selt", title="T", project=_proj(hub))
    draft.put(
        id="selt",
        chunk_kind="heading",
        text="Introduction",
        at={"after": _order(hub, "selt")[0].handle},
    )
    ref = hub.live_store.get_ref(kind="draft", id="selt")
    assert ref is not None
    dc = _order(hub, "selt")[1].dc
    plain = draft.get(id=dc).body
    assert "Introduction" in plain
    # the record frame's per-response nonce (gr739333) differs per call
    assert _denonce(draft.get(id=f"selt~{dc}").body) == _denonce(plain)
    assert _denonce(draft.get(id=f"dr{ref.id}~{dc}").body) == _denonce(plain)
    with pytest.raises(BadInput):
        draft.get(id="selt~nonsense")
    with pytest.raises(NotFound):
        draft.get(id="selt~dc999999999")


def test_edit_introducing_dangling_ref_raises_before_write(
    draft: DraftHandler, hub: Hub
) -> None:
    """A write that introduces a `[handle]` resolving to nothing at all is a
    hard BadInput BEFORE it lands — the MCP twin of the web inline editor's
    422 save-gate. A dead ref already present in the chunk does NOT block an
    unrelated rewrite: it is standing debt, not this edit's regression."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="A clean paragraph.",
        at={"after": title_h},
    )
    para_h = _order(hub, "nt")[1].handle

    # introducing a dead ref → refused, naming the offending token…
    with pytest.raises(BadInput, match=r"dc999999"):
        draft.edit(id=f"{para_h}", text="Now cites [dc999999].")
    # …and the chunk is untouched (the raise happened before the write)
    assert _chunk_text(hub, para_h) == "A clean paragraph."

    # a put introducing one is refused the same way
    with pytest.raises(BadInput, match=r"45650"):
        draft.put(
            id="nt",
            chunk_kind="paragraph",
            text="As shown in [45650], the effect holds.",
            at={"after": title_h},
        )

    # the find-replace path is gated too
    with pytest.raises(BadInput, match=r"dc999999"):
        draft.edit(id=f"{para_h}", find="clean", text="clean [dc999999]")

    # a dead ref seeded by a legacy path (direct store write) doesn't block
    # a later rewrite that merely keeps it — and isn't re-nagged either
    hub.live_store.drafts.edit_text(para_h, "Legacy dead ref [dc999999] here.")
    r2 = draft.edit(id=f"{para_h}", text="Reworded, still cites [dc999999].")
    assert "this edit introduced unresolved reference(s)" not in r2.body


def test_add_empty_block_inserts_paragraph_after_anchor(
    draft: DraftHandler, hub: Hub
) -> None:
    """The inline `+` affordance inserts an EMPTY paragraph after a block — the
    web `/drafts/{id}/block` endpoint calls `store.drafts.add_chunks` directly (the
    `put` verb rejects empty `text=`). It lands right after the anchor in
    reading order, ready to type into."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="paragraph", text="First.", at={"after": title_h})
    para_h = _order(hub, "nt")[1].handle
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    chunks = hub.live_store.drafts.add_chunks(
        ref_id=ref.id, chunk_kind="paragraph", text="", at={"after": para_h}
    )
    assert len(chunks) == 1 and chunks[0].text == ""
    order = [c.handle for c in _order(hub, "nt")]
    assert order.index(chunks[0].handle) == order.index(para_h) + 1


def test_split_keeps_handle_and_inserts_tail_after(
    draft: DraftHandler, hub: Hub
) -> None:
    """The inline Enter-split (web `/block/{h}/split`): the current chunk keeps
    its handle + the `before` text, a new chunk with the `after` text lands
    right after it. Mirrors what the endpoint does via edit_text + add_chunks."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    draft.put(
        id="nt", chunk_kind="paragraph", text="Hello world", at={"after": title_h}
    )
    para_h = _order(hub, "nt")[1].handle
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    hub.live_store.drafts.edit_text(para_h, "Hello ")
    new = hub.live_store.drafts.add_chunks(
        ref_id=ref.id,
        chunk_kind="paragraph",
        text="world",
        at={"after": para_h},
        split=False,
    )[0]
    para_chunk = hub.live_store.drafts.get_draft_chunk(para_h)
    assert para_chunk is not None
    assert para_chunk.text == "Hello "  # first keeps handle + before
    new_chunk = hub.live_store.drafts.get_draft_chunk(new.handle)
    assert new_chunk is not None
    assert new_chunk.text == "world"
    handles = [c.handle for c in _order(hub, "nt")]
    assert handles.index(new.handle) == handles.index(para_h) + 1


def test_merge_prev_joins_text_and_deletes_block(draft: DraftHandler, hub: Hub) -> None:
    """Backspace-merge (web `/block/{h}/merge-prev`): the block's text is
    appended onto the previous one and this block retired, caret at the join
    offset. Mirrors what the endpoint does via the atomic
    ``DraftStore.merge_prev_block`` (gr176088 part 2b)."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="paragraph", text="Hello", at={"after": title_h})
    p1 = _order(hub, "nt")[1].handle
    hub.live_store.drafts.edit_text(
        p1, "Hello "
    )  # the editor saves verbatim (put would strip)
    draft.put(id="nt", chunk_kind="paragraph", text="world", at={"after": p1})
    p2 = _order(hub, "nt")[2].handle

    prev = hub.live_store.drafts.get_draft_chunk(p1)
    assert prev is not None
    caret = len(prev.text or "")
    hub.live_store.drafts.merge_prev_block(p2, p1, "world")

    assert caret == 6
    merged = hub.live_store.drafts.get_draft_chunk(p1)
    assert merged is not None
    assert merged.text == "Hello world"
    assert p2 not in [c.handle for c in _order(hub, "nt")]


def test_newly_dangling_returns_only_new_breakage(
    draft: DraftHandler, hub: Hub
) -> None:
    """`_newly_dangling(new, old)` is the inline editor's hard-gate core (the
    web `/drafts/{id}/text` endpoint 422s on a non-empty result). It returns
    `(chunk_tokens, finding_slugs)` — only refs dead in *new* that weren't
    already dead in *old*."""
    # a newly-introduced dead chunk ref
    assert draft._newly_dangling("cites [dc999999]", "clean") == (["dc999999"], [])
    # dead in both old and new → pre-existing, not this edit's fault
    assert draft._newly_dangling("[dc999999] kept", "had [dc999999]") == ([], [])
    # nothing unresolved either side
    assert draft._newly_dangling("plain new text", "plain old text") == ([], [])


def test_outline_prefers_summary_then_keywords_then_text(
    draft: DraftHandler, hub: Hub
) -> None:
    """The default outline render glosses each block with its llm-v1
    summary, falling back to keywords, then the truncated first line."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    # three paragraphs: one summarised, one keyworded, one bare
    for body in ("Para with summary.", "Para with keywords.", "Bare paragraph text."):
        draft.put(id="nt", chunk_kind="paragraph", text=body, at={"after": title_h})
    order = _order(hub, "nt")  # T, then the 3 paras (newest-after-title first)
    by_text = {c.text: c for c in order}
    summ = by_text["Para with summary."]
    kw = by_text["Para with keywords."]
    insert_gist(hub.live_store, summ.chunk_id, "A crisp one-line gist.")
    with hub.live_store.pool.connection() as conn:
        conn.execute(
            "UPDATE chunks SET keywords = %s WHERE chunk_id = %s",
            (["alpha", "beta", "gamma"], kw.chunk_id),
        )
        conn.commit()

    out = draft.get(id="nt").body
    assert "A crisp one-line gist." in out  # summary wins
    assert "alpha, beta, gamma" in out  # keywords fallback
    assert "Bare paragraph text." in out  # raw-text fallback


def test_stale_gist_falls_back_to_text(draft: DraftHandler, hub: Hub) -> None:
    """gr514407: an llm-v1 gist written against older text used to keep
    rendering after the chunk changed, so an editor read a summary of
    prose that is no longer there. ``block_views`` now serves the gist
    only while its recorded ``content_sha`` still matches the chunk's —
    a stale (or legacy sha-less) row falls through to keywords/text
    until the summarize worker re-derives it."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="Fresh proposal text the gist predates.",
        at={"after": title_h},
    )
    para = _order(hub, "nt")[1]
    store = hub.live_store
    insert_gist(store, para.chunk_id, "Stale gist about replaced text.", sha="deadbeef")

    views = store.drafts.block_views(para.ref_id)
    assert views[para.handle]["summary"] == ""

    out = draft.get(id="nt").body
    assert "Stale gist" not in out
    assert "Fresh proposal text" in out

    # Re-stamp the row at the current sha (what the worker's upsert does)
    # and the gist renders again.
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE chunk_summaries SET content_sha = "
            "(SELECT content_sha FROM chunks WHERE chunk_id = %s) "
            "WHERE chunk_id = %s",
            (para.chunk_id, para.chunk_id),
        )
        conn.commit()
    out = draft.get(id="nt").body
    assert "Stale gist about replaced text." in out


def test_explicit_outline_view_matches_default_render(
    draft: DraftHandler, hub: Hub
) -> None:
    """view='outline' is accepted as an alias for the default outline render
    (view omitted) — many independent planner jobs guessed the concept name
    the error message itself uses and hit a dead-end BadInput."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    default = draft.get(id="nt").body
    explicit = draft.get(id="nt", view="outline").body
    assert explicit == default
    # a genuinely-unknown view still raises, listing the real views
    with pytest.raises(BadInput, match="unknown draft view"):
        draft.get(id="nt", view="nope")


def test_chunk_view_fisheye_routes_to_render_eye_not_silent_degrade(
    draft: DraftHandler, hub: Hub
) -> None:
    """``view=`` is the sole door onto the turn-taking persona threads focus ladder on a draft
    chunk. It used to fall through to the lone-chunk render (silent degrade)
    when the label wasn't a recognised whole-chunk view; now a ladder label
    routes to ``render_eye`` and anything unknown raises."""
    proj = _proj(hub)
    draft.put(id="nt", title="Proposal", project=proj)
    title_dc = _order(hub, "nt")[0].dc
    intro = _add_heading(draft, hub, title_dc, "Introduction")
    _add_para(draft, intro, "First paragraph text.")
    mid = _dc(
        draft.put(
            id="nt",
            chunk_kind="paragraph",
            text="Second paragraph text.",
            at={"into": intro, "last": True},
        ).body
    )
    _add_para(draft, intro, "Third paragraph text.")

    # default (view omitted) is unchanged: the lone chunk, no neighbours.
    lone = draft.get(id=mid).body
    assert "Second paragraph" in lone
    assert "First paragraph" not in lone
    # The unprompted-discovery fisheye promo on a bare single-chunk
    # read names the shared door truthfully (gr621056): extent= is the
    # one door on every kind's get — a draft section renders its
    # spatial span, a paper chunk its cluster context. The earlier
    # "only draft and finding" wording was doubly wrong: it hid the
    # doc-kind eyes that now exist, and finding's eye was never the
    # spatial one this text describes.
    assert "extent='fisheye'" in lone
    assert "every kind" in lone

    fisheye = draft.get(id=mid, view="fisheye").body
    assert "Second paragraph" in fisheye  # the focal chunk
    assert "Introduction" in fisheye  # ancestor context
    assert "First paragraph" in fisheye or "Third paragraph" in fisheye  # a neighbour

    # a genuinely unknown view still raises — no silent chunk-render fallback.
    with pytest.raises(BadInput, match="unknown draft chunk view"):
        draft.get(id=mid, view="bogus")


def test_numeric_paper_ref_hints_chunk_handle_form(
    draft: DraftHandler, hub: Hub
) -> None:
    """Writing a paper citation as a bare `paper:<id>` mention nudges
    toward the canonical inline chunk handle `[pc<id>]`; a bare handle
    citation does not trigger the hint."""
    proj = _proj(hub)
    paper = hub.live_store.insert_ref(kind="paper", slug="liu24", title="Liu 2024")
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle

    r = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"The rate rises sharply, as paper:{paper.id}~3 reports.",
        at={"after": th},
    )
    assert f"paper:{paper.id}~3" in r.body  # the offending mention is named
    assert "[pc<id>]" in r.body  # suggests the chunk-handle citation form

    r2 = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"A second mechanism is plausible [{_paper_chunk_handle(hub, paper.id)}].",
        at={"after": th},
    )
    assert "paper: mention" not in r2.body  # a bare [pc<id>] handle is fine


def test_whole_paper_citation_hints_toward_chunk(draft: DraftHandler, hub: Hub) -> None:
    """A bare whole-paper handle `[pa<id>]` (no chunk) is tolerated but
    nudged toward `[pc<id>]`; a chunk-level citation trips nothing."""
    proj = _proj(hub)
    paper = hub.live_store.insert_ref(kind="paper", slug="liu24", title="Liu 2024")
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle

    r = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"This follows the approach of [pa{paper.id}].",
        at={"after": th},
    )
    assert f"[pa{paper.id}]" in r.body
    assert "whole-paper citation" in r.body
    assert "[pc<id>]" in r.body

    r2 = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"A second mechanism is plausible [{_paper_chunk_handle(hub, paper.id)}].",
        at={"after": th},
    )
    assert "whole-paper citation" not in r2.body


def test_whole_paper_citation_hint_scoped_to_new_write(
    draft: DraftHandler, hub: Hub
) -> None:
    """Editing a chunk that already carried a `[pa<id>]` citation doesn't
    re-nag about it — only a *newly introduced* whole-paper cite fires."""
    proj = _proj(hub)
    paper = hub.live_store.insert_ref(kind="paper", slug="liu24", title="Liu 2024")
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"This follows [pa{paper.id}].",
        at={"after": th},
    )
    dc = "dc" + str(_order(hub, "nt")[-1].chunk_id)

    r = draft.edit(id=dc, text=f"This follows [pa{paper.id}], with a caveat.")
    assert "whole-paper citation" not in r.body


def test_literal_cite_in_draft_is_flagged(draft: DraftHandler, hub: Hub) -> None:
    r"""Typing a literal ``\cite{}``/``\citequote{}`` into a draft body is
    flagged — in a draft you cite by the ``[pc<id>]`` handle and the
    export engine writes the ``\cite``. A bare handle does not trip it."""
    proj = _proj(hub)
    paper = hub.live_store.insert_ref(kind="paper", slug="liu24", title="Liu 2024")
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle

    r = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=r"As reported \cite{smith2020}, the rate rises.",
        at={"after": th},
    )
    assert "literal \\cite" in r.body  # the lint fires

    r2 = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"The rate rises further [{_paper_chunk_handle(hub, paper.id)}].",
        at={"after": th},
    )
    assert "literal \\cite" not in r2.body  # a bare [pc<id>] handle is clean


def test_edit_requires_chunk_handle(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    with pytest.raises(BadInput, match="targets a chunk"):
        draft.edit(id="nt", text="x")  # a slug, not a dc handle


def test_edit_refusal_options_name_the_drafts_chunk_ids(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr523122: ``edit(kind='draft')`` aimed at the draft itself — its
    slug, or the ``<slug>~dc<N>`` selector spelling ``get`` takes — used
    to refuse bare. The refusal now lists the draft's live ``dc`` handles
    (first 10) in ``options=`` so the next call pastes one."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="paragraph", text="body", at={"after": th})
    dcs = [c.dc for c in _order(hub, "nt")]

    with pytest.raises(BadInput, match="targets a chunk") as exc:
        draft.edit(id="nt", text="x")
    assert exc.value.options == dcs[:10]

    # the '<slug>~dc<N>' selector spelling lands the same refusal+options
    with pytest.raises(BadInput, match="targets a chunk") as exc2:
        draft.edit(id=f"nt~{dcs[-1]}", text="x")
    assert exc2.value.options == dcs[:10]

    # an id that resolves to no draft keeps the plain refusal
    with pytest.raises(BadInput, match="targets a chunk") as exc3:
        draft.edit(id="no-such-draft", text="x")
    assert not exc3.value.options


def test_delete_ref_level_id_soft_deletes_whole_draft(
    draft: DraftHandler, hub: Hub
) -> None:
    """A ref-level id (slug or numeric ref id) deletes the document, not a
    chunk — what ``/drive``'s generic per-row delete button dispatches."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="paragraph", text="body", at={"after": title_h})

    ref_id = hub.live_store.get_ref(kind="draft", id="nt").id  # type: ignore[union-attr]

    # whole-draft delete is confirm-gated like file kinds (gr494831 A4)
    with pytest.raises(BadInput) as ei:
        draft.delete(id="nt")
    assert "confirm='delete-draft-nt'" in str(ei.value.next)
    with pytest.raises(BadInput):
        draft.delete(id="nt", confirm="delete-draft-other")
    assert hub.live_store.get_ref(kind="draft", id="nt") is not None

    r = draft.delete(id="nt", confirm="delete-draft-nt")
    assert "deleted draft" in r.body
    # ref soft-deleted…
    assert hub.live_store.get_ref(kind="draft", id="nt") is None
    # …and every chunk retired with it.
    assert hub.live_store.drafts.reading_order(ref_id) == []

    with pytest.raises(BadInput):
        draft.delete(id="")  # no target at all is still a clean refusal


def test_delete_accepts_reason_audit(draft: DraftHandler, hub: Hub) -> None:
    """gr514339: ``delete(kind='draft', …, reason=…)`` used to raise
    BadInput, so draft retirements carried no audit reason. A chunk-level
    reason= rides ``retire_chunk``'s ``source=`` into the ``retired``
    ``chunk_events`` row; a ref-level reason= lands as a ``deleted``
    ``ref_events`` row (the NumericRefHandler tombstone convention)."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="paragraph", text="doomed", at={"after": th})
    doomed = _handle_of(hub, "doomed")
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None

    draft.delete(id=doomed, reason="superseded")
    with hub.live_store.pool.connection() as conn:
        row = conn.execute(
            "SELECT source FROM chunk_events "
            "WHERE event_kind = 'retired' ORDER BY event_id DESC LIMIT 1"
        ).fetchone()
    assert row is not None
    assert row[0]["reason"] == "superseded"

    draft.delete(id="nt", confirm="delete-draft-nt", reason="merged into nt2")
    with hub.live_store.pool.connection() as conn:
        row = conn.execute(
            "SELECT payload FROM ref_events WHERE ref_id = %s AND event = 'deleted'",
            (ref.id,),
        ).fetchone()
    assert row is not None
    assert row[0]["reason"] == "merged into nt2"


def test_reading_window(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    draft.put(
        id="nt", chunk_kind="paragraph", text="a\n\nb\n\nc", at={"after": title_h}
    )
    order = _order(hub, "nt")  # T, a, b, c
    mid = order[2].dc  # "b"
    # Universal handles sibling span (supersedes the legacy -B+A window): 1 before,
    # 1 after → a, b, c.
    body = draft.get(id=f"{mid}-1..1").body
    assert "a" in body and "b" in body and "c" in body


def _handle_of(hub: Hub, text: str) -> str:
    return next(c.handle for c in _order(hub, "nt") if c.text == text)


def _dc_of(hub: Hub, text: str) -> str:
    """The ``dc<id>`` handle of the chunk whose text is ``text``."""
    return next(c.dc for c in _order(hub, "nt") if c.text == text)


def test_relative_navigation_sibling_ancestor_span(
    draft: DraftHandler, hub: Hub
) -> None:
    """Relative nav over the draft tree: ^ (ancestor), +N/-N
    (sibling step), -lo..hi (sibling span)."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="heading", text="Intro", at={"after": title_h})
    intro_h = _handle_of(hub, "Intro")
    draft.put(id="nt", chunk_kind="paragraph", text="p1", at={"into": intro_h})
    draft.put(id="nt", chunk_kind="paragraph", text="p2", at={"into": intro_h})
    draft.put(id="nt", chunk_kind="heading", text="Methods", at={"after": intro_h})

    p1, p2 = _dc_of(hub, "p1"), _dc_of(hub, "p2")
    intro, methods = _dc_of(hub, "Intro"), _dc_of(hub, "Methods")

    # sibling step
    assert "p2" in draft.get(id=f"{p1}+1").body
    assert "p1" in draft.get(id=f"{p2}-1").body
    # ancestor → enclosing heading
    assert "Intro" in draft.get(id=f"{p1}^").body
    # sibling step across headings
    assert "Methods" in draft.get(id=f"{intro}+1").body
    # span = reading window among siblings
    span = draft.get(id=f"{p1}-0..1").body
    assert "p1" in span and "p2" in span
    # out of range / no ancestor → clean not-found
    with pytest.raises(NotFound):
        draft.get(id=f"{p2}+1")  # p2 is the last child
    with pytest.raises(NotFound):
        draft.get(id=f"{_dc_of(hub, 'T')}^")  # root has no enclosing heading


def test_span_is_a_reading_order_window(draft: DraftHandler, hub: Hub) -> None:
    """gr514405 + gr514337: ``dc<id>-lo..hi`` resolves to a contiguous
    DFS reading-order slice, not a sibling run — the anchor's own subtree
    and the neighbours' contents come along. A sibling-only slice showed
    a ulist's empty container with none of its items, and a span on a
    heading listed bare sibling headings with no prose."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="heading", text="Intro", at={"after": th})
    intro = _dc_of(hub, "Intro")
    draft.put(id="nt", chunk_kind="paragraph", text="lead", at={"into": intro})
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="- item one\n- item two",
        at={"into": intro, "last": True},
    )
    draft.put(id="nt", chunk_kind="heading", text="Methods", at={"after": intro})

    lead = _dc_of(hub, "lead")
    ulist = next(c for c in _order(hub, "nt") if c.chunk_kind == "ulist")

    # Window around the ulist renders its item children (was: the empty
    # container + the next sibling heading only).
    body = draft.get(id=f"{ulist.dc}-0..3").body
    assert "item one" in body and "item two" in body

    # A span on a heading reads through its section and stops before the
    # next sibling section (gr720456).
    body = draft.get(id=f"{intro}-0..5").body
    assert "lead" in body and "item one" in body and "Methods" not in body
    # Both endpoints are signed offsets, not a before-count and length.
    ids = hub.live_store.drafts.draft_relative_chunk_ids(
        f"{intro}-1..3", clamp_heading=True
    )
    section = _order(hub, "nt")
    start = next(i for i, c in enumerate(section) if c.dc == intro)
    assert ids == [c.chunk_id for c in section[start : start + 4]]
    assert hub.live_store.drafts.draft_relative_chunk_ids(f"{intro}+1..3") == [
        c.chunk_id for c in section[start + 1 : start + 4]
    ]

    # Before-context crosses tree boundaries too: 'lead' is Intro's first
    # child, so -1..1 reads [Intro, lead, ulist].
    body = draft.get(id=f"{lead}-1..1").body
    assert "Intro" in body and "lead" in body


def test_span_cut_names_last_chunk_and_continuation(
    draft: DraftHandler, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr720456: a span past the byte budget is cut on a chunk boundary
    and says which chunk was last shown and how to continue."""
    monkeypatch.setenv("PRECIS_MAX_BODY_BYTES", "2048")
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="heading", text="Intro", at={"after": th})
    intro = _dc_of(hub, "Intro")
    for i in range(6):
        draft.put(
            id="nt",
            chunk_kind="paragraph",
            text=f"para{i} " + "x" * 400,
            at={"into": intro, "last": True},
        )
    response = draft.get(id=f"{intro}-0..6")
    assert response.budget_fit is not None
    body = response.budget_fit(2048)
    assert "window cut at dc" in body
    assert "get(kind='draft', id='dc" in body.split("next:")[-1]
    assert f"id='{intro}+" in body.split("next:")[-1]
    assert "truncated: showing" not in body


def test_span_cut_keeps_warnings_for_shown_chunks(
    draft: DraftHandler, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shortened page keeps lint warnings for chunks it still shows and
    drops those for chunks it cut."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="heading", text="Intro", at={"after": th})
    intro = _dc_of(hub, "Intro")
    for i in range(6):
        draft.put(
            id="nt",
            chunk_kind="paragraph",
            text=f"para{i} " + "x" * 400,
            at={"into": intro, "last": True},
        )

    def hint(_store: object, text: str) -> str:
        return "".join(f"\n\nWARN-{tag}" for tag in ("para0", "para5") if tag in text)

    monkeypatch.setattr(_draft_lint, "tombstone_chunk_hint", hint)
    response = draft.get(id=f"{intro}-0..6")
    assert response.budget_fit is not None
    body = response.budget_fit(2048)
    assert "window cut at dc" in body
    assert "WARN-para0" in body
    assert "WARN-para5" not in body


@pytest.mark.parametrize("ranged", [False, True])
def test_chunk_budget_refuses_oversized_first_chunk(
    draft: DraftHandler, hub: Hub, ranged: bool
) -> None:
    """gr720456: never silently skip the remainder of an oversized chunk."""
    draft.put(id="nt", title="T", project=_proj(hub))
    draft.put(id="nt", text="x" * 4000, at={"last": True})
    chunk = _order(hub, "nt")[-1]
    handle = chunk.dc + ("-0..1" if ranged else "")
    response = draft.get(id=handle)
    assert response.budget_fit is not None
    with pytest.raises(ResultBudgetExceeded, match="no chunks shown") as exc:
        response.budget_fit(1000)
    assert handle in str(exc.value)


def test_chunk_budget_includes_single_chunk_footer(
    draft: DraftHandler, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A large children footer cannot send a single read to byte truncation."""
    draft.put(id="nt", title="T", project=_proj(hub))
    root = _order(hub, "nt")[0].dc
    monkeypatch.setattr(draft, "_children_hint", lambda chunk: "x" * 4000)
    response = draft.get(id=root)
    assert response.budget_fit is not None
    with pytest.raises(ResultBudgetExceeded, match="no chunks shown"):
        response.budget_fit(1000)


def test_plain_list_budget_continuation(
    draft: DraftHandler, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """List expansion reserves runtime suffix bytes and resumes at the next item."""
    from precis._result_budget import fit_result_body

    draft.put(id="nt", title="T", project=_proj(hub))
    draft.put(
        id="nt",
        text="\n".join(f"- item{i} " + "x" * 600 for i in range(6)),
        at={"last": True},
    )
    chunks = _order(hub, "nt")
    container = next(c for c in chunks if c.chunk_kind == "ulist")
    response = draft.get(id=container.dc)
    monkeypatch.setenv("PRECIS_MAX_BODY_BYTES", "1600")
    suffix = "\nRuntime hint " + "s" * 200
    body = fit_result_body(
        response.body + suffix,
        verb="get",
        kind="draft",
        context_limited=True,
        targeted_hint=None,
        structured_fit=response.budget_fit,
        suffix=suffix,
    )
    assert len(body.encode("utf-8")) <= 1600
    assert body.endswith(suffix)
    assert "truncated: showing" not in body
    resume = re.search(r"next: get\(kind='draft', id='([^']+)'\)", body)
    assert resume is not None
    shown = [int(cid) for cid in re.findall(r"^dc(\d+)  \[", body, re.M)]
    remaining = hub.live_store.drafts.draft_relative_chunk_ids(resume[1])
    subtree = set(hub.live_store.drafts.draft_subtree_chunk_ids(container.dc))
    expected = [c.chunk_id for c in chunks if c.chunk_id in subtree]
    assert remaining is not None
    assert shown + remaining == expected


@pytest.mark.parametrize("anchor_heading", [True, False])
def test_span_continuation_preserves_window_across_nested_heading(
    draft: DraftHandler, hub: Hub, anchor_heading: bool
) -> None:
    """gr720456: rebasing at a nested heading dropped its later siblings."""
    import re

    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    root = _order(hub, "nt")[0].dc
    draft.put(id="nt", chunk_kind="heading", text="Intro", at={"into": root})
    intro = _dc_of(hub, "Intro")
    draft.put(id="nt", text="lead " + "x" * 700, at={"into": intro})
    lead = _dc_of(hub, "lead " + "x" * 700)
    draft.put(
        id="nt",
        chunk_kind="heading",
        text="Nested " + "n" * 700,
        at={"into": intro, "last": True},
    )
    nested = _dc_of(hub, "Nested " + "n" * 700)
    draft.put(id="nt", text="nested prose " + "y" * 700, at={"into": nested})
    draft.put(id="nt", chunk_kind="heading", text="Sibling", at={"after": nested})
    sibling = _dc_of(hub, "Sibling")
    draft.put(id="nt", text="sibling prose " + "z" * 700, at={"into": sibling})
    draft.put(id="nt", chunk_kind="heading", text="Outside", at={"after": intro})
    anchor = intro if anchor_heading else lead
    handle = f"{anchor}-1..5" if anchor_heading else f"{anchor}-1..4"
    expected = hub.live_store.drafts.draft_relative_chunk_ids(
        handle, clamp_heading=True
    )
    shown: list[int] = []
    continuations: list[str] = []
    for _ in range(10):
        response = draft.get(id=handle)
        assert response.budget_fit is not None
        body = response.budget_fit(1300)
        shown.extend(int(cid) for cid in re.findall(r"^dc(\d+)  \[", body, re.M))
        continuation = re.search(r"next: get\(kind='draft', id='([^']+)'\)", body)
        if continuation is None:
            break
        handle = continuation[1]
        continuations.append(handle)
        assert handle.startswith(anchor)
    else:
        pytest.fail("continuation did not finish")
    assert continuations
    first_remaining = hub.live_store.drafts.draft_relative_chunk_ids(continuations[0])
    assert first_remaining is not None
    assert first_remaining[0] == int(nested[2:])
    assert shown == expected
    assert len(shown) == len(set(shown))
    # Context windows (including heading-focused ask previews) retain before-context.
    assert hub.live_store.drafts.draft_relative_chunk_ids(f"{intro}-1..1") == [
        int(root[2:]),
        int(intro[2:]),
        int(lead[2:]),
    ]


def test_heading_selector_resolves_to_its_chunk(draft: DraftHandler, hub: Hub) -> None:
    """gr514226: ``id='<draft>~<heading title>'`` resolves the one live
    heading with that text to its dc<N> — before, the selector only took
    chunk handles and the agent had to find the dc id via search."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(
        id="nt",
        chunk_kind="heading",
        text="Statement on AI Use",
        at={"after": th},
    )
    dc = _dc_of(hub, "Statement on AI Use")
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None

    got = draft.get(id="nt~Statement on AI Use").body
    assert _denonce(got) == _denonce(draft.get(id=dc).body)
    # case-insensitive, and a dr<N> head works too
    assert _denonce(draft.get(id="nt~statement on ai use").body) == _denonce(got)
    assert _denonce(draft.get(id=f"dr{ref.id}~Statement on AI Use").body) == _denonce(
        got
    )

    with pytest.raises(BadInput, match="no live heading") as ei:
        draft.get(id="nt~No Such Heading")
    assert "view='toc'" in str(ei.value.next)


def test_heading_selector_ambiguous_names_handles(
    draft: DraftHandler, hub: Hub
) -> None:
    """Two live headings with the same title: the refusal names each
    candidate's dc<N> rather than picking one."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="heading", text="Dup", at={"after": th})
    draft.put(id="nt", chunk_kind="heading", text="Dup", at={"after": th})
    dcs = sorted(c.dc for c in _order(hub, "nt") if c.text == "Dup")
    assert len(dcs) == 2
    with pytest.raises(BadInput, match="2 live headings") as ei:
        draft.get(id="nt~Dup")
    assert sorted(ei.value.options or []) == dcs


def test_chunk_handle_in_view_points_at_id_form(draft: DraftHandler, hub: Hub) -> None:
    """gr514227: ``get(id='<slug>', view='dc<M>')`` used to die on
    "unknown draft view"; the refusal now names the id='dc<M>' form."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    dc = _order(hub, "nt")[0].dc
    with pytest.raises(BadInput, match="not a draft view") as ei:
        draft.get(id="nt", view=dc)
    assert f"id='{dc}'" in str(ei.value.next)


def test_chunk_read_names_live_children(draft: DraftHandler, hub: Hub) -> None:
    """gr514228: a single-chunk read on a chunk with children used to show
    the lead-in alone with no sign more exists; the footer now counts the
    children and names the span read that covers them."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="heading", text="Intro", at={"after": th})
    intro = _dc_of(hub, "Intro")
    draft.put(id="nt", chunk_kind="paragraph", text="lead", at={"into": intro})
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="tail",
        at={"into": intro, "last": True},
    )

    body = draft.get(id=intro).body
    assert "2 live child chunk(s)" in body
    assert f"id='{intro}-0..2'" in body
    # and the span read the hint names really does cover the subtree
    span = draft.get(id=f"{intro}-0..2").body
    assert "lead" in span and "tail" in span

    # a leaf gets no such footer
    leaf = draft.get(id=_dc_of(hub, "lead")).body
    assert "child chunk" not in leaf


def test_put_via_chunk_anchor_inserts_after(draft: DraftHandler, hub: Hub) -> None:
    """gr514408: ``put(kind='draft', id='dc<X>', …)`` writes into the
    anchor's draft, placed just after it — the dc id used to fall through
    to the create-draft path and die on ``project=``. ``mode='create'``
    is a harmless no-op; any other mode is refused with the working
    insert form."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="paragraph", text="first", at={"after": th})
    a = _dc_of(hub, "first")

    # Anchor-form insert: the dc id names the draft AND the position.
    draft.put(id=a, chunk_kind="paragraph", text="second")
    texts = [c.text for c in _order(hub, "nt")]
    assert texts.index("first") < texts.index("second")

    # mode='create' rides along as a no-op; other modes refuse, naming
    # the working form instead of a bare kwarg rejection.
    draft.put(id=a, chunk_kind="paragraph", text="created", mode="create")
    with pytest.raises(BadInput) as ei:
        draft.put(id=a, chunk_kind="paragraph", text="x", mode="import")
    assert "no modes" in str(ei.value)
    assert "at={'after': 'dc<id>'}" in (ei.value.next or "")

    # An explicit at= still wins placement; the anchor then only names
    # the draft. ``after:`` queues behind the anchor's queue (gr592767) —
    # ``first``/``second``/``created`` all anchored inside it, so
    # ``at-end`` lands last.
    draft.put(id=a, chunk_kind="paragraph", text="at-end", at={"after": th})
    texts = [c.text for c in _order(hub, "nt")]
    assert texts[-1] == "at-end"

    # An unknown anchor → NotFound, not a slug lookup.
    with pytest.raises(NotFound):
        draft.put(id="dc99999999", chunk_kind="paragraph", text="x")


def test_batch_get_of_dc_handles(draft: DraftHandler, hub: Hub) -> None:
    """gr514406: ``get(kind='draft', id=[list of dc ids])`` used to
    stringify the list and resolve it as one draft slug → NotFound.
    Each element now reads through the single-id path."""
    from precis.handlers._numeric_ref import BATCH_ID_CAP

    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="paragraph", text="alpha", at={"after": th})
    draft.put(id="nt", chunk_kind="paragraph", text="beta", at={"after": th})
    a, b = _dc_of(hub, "alpha"), _dc_of(hub, "beta")

    body = draft.get(id=[a, b]).body
    assert "alpha" in body and "beta" in body

    # A missing element degrades to a one-line block, not a batch-killer.
    body = draft.get(id=[a, "dc99999999", b]).body
    assert "alpha" in body and "dc99999999  not found" in body

    # Mixed address forms: slug → outline, dc handle → verbatim chunk.
    body = draft.get(id=["nt", b]).body
    assert "[heading]" in body and "beta" in body

    # BadInput cases: empty, over-cap, non-scalar elements, q on a list.
    with pytest.raises(BadInput):
        draft.get(id=[])
    with pytest.raises(BadInput):
        draft.get(id=[a] * (BATCH_ID_CAP + 1))
    with pytest.raises(BadInput):
        nested: Any = [[a]]
        draft.get(id=nested)
    with pytest.raises(BadInput):
        draft.get(id=[a], q="alpha")


def test_outline_pages_and_caps(
    draft: DraftHandler, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr514404: the default outline is row-capped with an overflow
    pointer at toc/subtree reads, and args={'limit','offset'} pages it —
    an uncapped outline ran to ~842 KB on dr42995, unusable for finding
    sections."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    for i in range(6):
        draft.put(
            id="nt",
            chunk_kind="paragraph",
            text=f"para{i}",
            at={"after": th},
        )

    # Under the cap: every row renders, no pager footer.
    body = draft.get(id="nt").body
    assert "para0" in body and "para5" in body
    assert "rows " not in body

    monkeypatch.setattr(DraftHandler, "_OUTLINE_ROW_CAP", 3)
    body = draft.get(id="nt").body
    assert "para0" in body and "para1" in body and "para5" not in body
    assert "of 7" in body and "view='toc'" in body

    # Explicit paging: limit+offset walks the row space (insert-after-
    # title order queues in call order, gr592767: T, para0, para1, para2,
    # para3, para4, para5).
    body = draft.get(id="nt", args={"limit": 2, "offset": 0}).body
    assert "para0" in body and "para1" not in body and "para2" not in body
    body = draft.get(id="nt", args={"limit": 2, "offset": 2}).body
    assert "para1" in body and "para2" in body and "para0" not in body
    body = draft.get(id="nt", args={"offset": 6}).body
    assert "para5" in body

    with pytest.raises(BadInput):
        draft.get(id="nt", args={"limit": 0})
    with pytest.raises(BadInput):
        draft.get(id="nt", args={"offset": -1})


def test_links_view_rel_and_of_kind_filters(draft: DraftHandler, hub: Hub) -> None:
    """gr514335/514336: view='links' accepts args={'rel':…,'of_kind':…}
    so an agent doesn't have to page a hot draft's whole graph to find
    one relation — the unfiltered view ran to ~200 KB on dr42995."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    todo = hub.live_store.insert_ref(kind="todo", slug=None, title="owner")
    log1 = hub.live_store.insert_ref(kind="agentlog", slug=None, title="run 1")
    hub.live_store.add_link(src_ref_id=ref.id, dst_ref_id=todo.id, relation="draft-of")
    hub.live_store.add_link(src_ref_id=log1.id, dst_ref_id=ref.id, relation="touched")

    full = draft.get(id="nt", view="links").body
    assert "touched" in full and "draft-of" in full

    # rel= matches the stored relation in BOTH directions: the inbound
    # touched edge survives, the outbound draft-of edge drops out.
    body = draft.get(id="nt", view="links", args={"rel": "touched"}).body
    assert "touched" in body and "draft-of" not in body

    # of_kind= keeps only links whose other endpoint is that kind.
    body = draft.get(id="nt", view="links", args={"of_kind": "todo"}).body
    assert "draft-of" in body and "touched" not in body

    # Both compose; a filter that empties a non-empty graph says so.
    body = draft.get(
        id="nt",
        view="links",
        args={"rel": "touched", "of_kind": "agentlog"},
    ).body
    assert "touched" in body
    body = draft.get(id="nt", view="links", args={"rel": "cites"}).body
    assert "no links matching" in body and "drop the filter" in body

    # A typo'd relation is a BadInput naming the vocabulary, not a
    # silent empty graph.
    with pytest.raises(BadInput):
        draft.get(id="nt", view="links", args={"rel": "tuchd"})


def test_toc_view_headings_only_numbered_and_subtree(
    draft: DraftHandler, hub: Hub
) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="heading", text="Introduction", at={"after": th})
    intro = _handle_of(hub, "Introduction")
    draft.put(id="nt", chunk_kind="heading", text="Background", at={"into": intro})
    draft.put(id="nt", chunk_kind="heading", text="Methods", at={"after": intro})
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="prose body here",
        at={"into": intro, "last": True},
    )

    toc = draft.get(id="nt", view="toc").body
    # TOON table: headings only, addressed by dc handle, depth in a `level`
    # column; the paragraph is excluded
    assert "level" in toc  # TOON schema column
    assert "Introduction" in toc and "Methods" in toc
    assert "prose body here" not in toc
    bg = next(c for c in _order(hub, "nt") if c.text == "Background")
    assert bg.dc in toc and "Background" in toc

    # TOC rooted at a heading (any hierarchy level)
    sub = draft.get(id=intro, view="toc").body
    assert "Background" in sub
    assert "Methods" not in sub and "prose body here" not in sub


def test_edit_base_sha_blocks_stale_overwrite(draft: DraftHandler, hub: Hub) -> None:
    """Optimistic concurrency: an edit carrying a base_sha that no longer
    matches the chunk's content_sha is rejected (the draft editable-document model — don't clobber
    a change that landed since the caller last read)."""
    from precis.errors import BadInput
    from precis.store._draft_ops import content_sha

    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="paragraph", text="original", at={"after": title_h})
    para_h = _order(hub, "nt")[1].dc

    stale = content_sha("original")
    # correct base_sha → succeeds, chunk now says v2
    draft.edit(id=para_h, text="v2", base_sha=stale)
    assert _chunk_text(hub, para_h) == "v2"

    # the same (now stale) base_sha → rejected, text unchanged
    with pytest.raises(BadInput, match="changed since you read it"):
        draft.edit(id=para_h, text="v3", base_sha=stale)
    assert _chunk_text(hub, para_h) == "v2"

    # no base_sha → force overwrite still works
    draft.edit(id=para_h, text="v4")
    assert _chunk_text(hub, para_h) == "v4"


def test_chunk_read_surfaces_sha(draft: DraftHandler, hub: Hub) -> None:
    from precis.store._draft_ops import content_sha

    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    out = draft.get(id=f"{title_h}").body
    # Read shows a 12-char sha prefix, not the full 64-hex digest.
    assert f"sha:{content_sha('T')[:12]}" in out
    assert content_sha("T") not in out  # full digest is not shown


def test_retired_chunk_read_discloses_retired_state(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr192827(8): a retired chunk stays readable by direct ``dc<id>`` handle
    (gripe 49153) but is invisible to search and reading order — undisclosed,
    that asymmetry reads as a search bug (text you can plainly read that
    ``mode='regex'`` won't match). The read must say the chunk is retired."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    para = draft.put(
        id="nt", chunk_kind="paragraph", text="centering payload", at={"last": True}
    )
    para_h = _dc(para.body)
    para_chunk = hub.live_store.drafts.get_draft_chunk(para_h)
    assert para_chunk is not None
    hub.live_store.drafts.retire_chunk(para_chunk.handle)

    out = draft.get(id=para_h).body
    assert "⚠ RETIRED" in out
    assert "excluded from reading order, search" in out
    # the text itself still reads (live-or-retired direct address)
    assert "centering payload" in out

    # regex search over the draft correctly skips it — the disclosure above
    # is what makes this a non-surprise
    r = draft.search(q="centering", mode="regex", scope="nt")
    assert "no draft chunk matches" in r.body

    # a live chunk carries no retired marker
    live = draft.get(id=f"{_order(hub, 'nt')[0].handle}").body
    assert "RETIRED" not in live


def test_retired_chunk_read_names_event_and_restore(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr700659: a cascade-retired descendant read names the ancestor's
    ``retired`` event, still shows its text, and points at a restore."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    sec = draft.put(id="nt", chunk_kind="heading", text="Sec", at={"last": True})
    sec_h = _dc(sec.body)
    para = draft.put(
        id="nt", chunk_kind="paragraph", text="body to keep", at={"into": sec_h}
    )
    para_h = _dc(para.body)
    draft.put(id="nt", chunk_kind="paragraph", text="other", at={"last": True})
    sec_chunk = hub.live_store.drafts.get_draft_chunk(sec_h)
    assert sec_chunk is not None
    hub.live_store.drafts.retire_chunk(sec_chunk.handle, mode="cascade")

    out = draft.get(id=para_h).body
    assert "body to keep" in out
    assert f"its ancestor {sec_h}" in out
    assert "mode=cascade" in out
    assert "Restore" in out
    # the restore call names the real draft slug and the chunk's own kind
    assert "id='nt'" in out
    assert "chunk_kind='paragraph'" in out
    assert f"at={{'into': restored_{sec_h}, 'last': True}}" in out


def test_retired_chunk_restore_targets_recreated_parent(
    draft: DraftHandler, hub: Hub
) -> None:
    """A separate child read points back to the parent recovery."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    outer = draft.put(id="nt", chunk_kind="heading", text="Outer", at={"last": True})
    outer_h = _dc(outer.body)
    inner = draft.put(id="nt", chunk_kind="heading", text="Inner", at={"into": outer_h})
    inner_h = _dc(inner.body)
    para = draft.put(
        id="nt", chunk_kind="paragraph", text="nested body", at={"into": inner_h}
    )
    para_h = _dc(para.body)
    draft.put(id="nt", chunk_kind="paragraph", text="tail", at={"last": True})
    inner_chunk = hub.live_store.drafts.get_draft_chunk(inner_h)
    assert inner_chunk is not None
    hub.live_store.drafts.retire_chunk(inner_chunk.handle, mode="cascade")

    out = draft.get(id=para_h).body
    assert "nested body" in out
    assert f"its ancestor {inner_h}" in out
    assert f"id={inner_h!r}) to recover the parent first" in out
    assert f"at={{'into': restored_{inner_h}, 'last': True}}" in out
    assert f"at={{'after': '{para_h}'}}" not in out


def test_retired_chunk_under_live_parent_restores_into_ghost_slot(
    draft: DraftHandler, hub: Hub
) -> None:
    """The single-retire case: parent still live, so ``after`` the
    retired chunk recovers its old position (the ghost-slot bracket of
    gripe 49153)."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    sec = draft.put(id="nt", chunk_kind="heading", text="Sec", at={"last": True})
    sec_h = _dc(sec.body)
    para = draft.put(
        id="nt", chunk_kind="paragraph", text="drop me", at={"into": sec_h}
    )
    para_h = _dc(para.body)
    draft.put(id="nt", chunk_kind="paragraph", text="stays", at={"last": True})
    para_chunk = hub.live_store.drafts.get_draft_chunk(para_h)
    assert para_chunk is not None
    hub.live_store.drafts.retire_chunk(para_chunk.handle)

    out = draft.get(id=para_h).body
    assert "drop me" in out
    # parent (sec) is live → after-self ghost slot, not an ``into`` anchor
    assert f"at={{'after': '{para_h}'}}" in out
    assert "'into'" not in out


def test_retired_list_read_shows_items_and_restore(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr700659: a retired ulist/olist read expands to its retired
    subtree — before, the live-only expansion rendered a completely
    empty body. The retirement notice must still fire even though the
    window holds more than one chunk."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="- alpha\n- beta",
        at={"last": True},
    )
    draft.put(id="nt", chunk_kind="paragraph", text="tail", at={"last": True})
    ulist = next(c for c in _order(hub, "nt") if c.chunk_kind == "ulist")
    hub.live_store.drafts.retire_chunk(ulist.handle, mode="cascade")

    out = draft.get(id=ulist.dc).body
    assert "alpha" in out and "beta" in out
    assert "⚠ RETIRED" in out
    assert "mode=cascade" in out
    assert "Restore" in out
    assert f"at={{'after': '{ulist.dc}'}}" in out  # root chunk → ghost slot


def test_retired_heading_lists_retired_children(draft: DraftHandler, hub: Hub) -> None:
    """gr700659: a retired heading's read names the retired descendants
    the cascade took with it — the "~20 headings lost their bodies"
    case — each still readable by its own handle."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    sec = draft.put(id="nt", chunk_kind="heading", text="Sec", at={"last": True})
    sec_h = _dc(sec.body)
    p1 = draft.put(
        id="nt", chunk_kind="paragraph", text="first body", at={"into": sec_h}
    )
    p1_h = _dc(p1.body)
    sub = draft.put(
        id="nt",
        chunk_kind="heading",
        text="Sub",
        at={"into": sec_h, "last": True},
    )
    sub_h = _dc(sub.body)
    p2 = draft.put(id="nt", chunk_kind="paragraph", text="sub body", at={"into": sub_h})
    p2_h = _dc(p2.body)
    draft.put(id="nt", chunk_kind="paragraph", text="after", at={"last": True})
    sec_chunk = hub.live_store.drafts.get_draft_chunk(sec_h)
    assert sec_chunk is not None
    hub.live_store.drafts.retire_chunk(sec_chunk.handle, mode="cascade")

    out = draft.get(id=sec_h).body
    assert "⚠ RETIRED" in out
    assert f"at={{'into': restored_{sec_h}, 'last': True}}" in out
    assert f"at={{'into': restored_{sub_h}, 'last': True}}" in out
    assert p1_h in out and "first body" in out
    assert sub_h in out and "Sub" in out
    assert p2_h in out and "sub body" in out
    # and each listed child read gives its own restore call
    child = draft.get(id=p1_h).body
    assert "Restore" in child and "first body" in child


def _execute_restore(draft: DraftHandler, body: str) -> dict[str, str]:
    """Run the displayed calls with the handles returned by previous puts."""
    handles: dict[str, str] = {}
    for line in body.splitlines():
        if not line.startswith("restored_"):
            continue
        assignment = ast.parse(line).body[0]
        assert isinstance(assignment, ast.Assign)
        target = assignment.targets[0]
        call = assignment.value
        assert isinstance(target, ast.Name) and isinstance(call, ast.Call)
        # Only placement values can refer to earlier acknowledgments.
        for kwarg in call.keywords:
            if kwarg.arg == "at":
                assert isinstance(kwarg.value, ast.Dict)
                kwarg.value.values = [
                    ast.Constant(handles[value.id])
                    if isinstance(value, ast.Name)
                    else value
                    for value in kwarg.value.values
                ]
        kwargs = {
            kwarg.arg: ast.literal_eval(kwarg.value)
            for kwarg in call.keywords
            if kwarg.arg is not None
        }
        assert kwargs.pop("kind") == "draft"
        handles[target.id] = _dc(draft.put(**kwargs).body)
    return handles


def test_retired_wrapper_restores_mixed_content_in_cascade_order(
    draft: DraftHandler, hub: Hub
) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    drafts = hub.live_store.drafts
    sec = _dc(
        draft.put(id="nt", chunk_kind="heading", text="Section", at={"last": True}).body
    )
    holder = drafts.add_chunks(
        ref_id=ref.id, chunk_kind="paragraph", text="", at={"into": sec}
    )[0]
    draft.put(
        id="nt",
        text="1. Previously removed\n2. Kept item\n3. Kept too",
        at={"into": holder.dc},
    )
    old_item = next(c for c in _order(hub, "nt") if c.text == "Previously removed")
    drafts.retire_chunk(old_item.handle)
    source = "def f():\n    return 1\n\n\ndef g():\n    pass"
    draft.put(id="nt", chunk_kind="code", text=source, at={"into": holder.dc})
    draft.put(id="nt", text="Final prose", at={"into": holder.dc})
    draft.put(id="nt", text="Live tail", at={"last": True})
    heading = drafts.get_draft_chunk(sec)
    assert heading is not None
    drafts.retire_chunk(heading.handle, mode="cascade")

    out = draft.get(id=sec).body
    assert "Previously removed" not in out
    assert out.index("chunk_kind='olist'") < out.index("chunk_kind='code'")
    assert out.index("chunk_kind='code'") < out.index("text='Final prose'")
    handles = _execute_restore(draft, out)
    order = _order(hub, "nt")
    new_heading = next(c for c in order if c.dc == handles[f"restored_{sec}"])
    children = [c for c in order if c.parent_chunk_id == new_heading.chunk_id]
    assert [c.chunk_kind for c in children] == ["olist", "code", "paragraph"]
    assert children[1].text == source and children[2].text == "Final prose"
    assert [c.text for c in order if c.parent_chunk_id == children[0].chunk_id] == [
        "Kept item",
        "Kept too",
    ]


@pytest.mark.parametrize(
    ("kind", "other_kind"), [("ulist", "olist"), ("olist", "ulist")]
)
def test_explicit_single_item_list_nests_under_an_item(
    draft: DraftHandler, hub: Hub, kind: str, other_kind: str
) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    draft.put(id="nt", text="- first\n- second", at={"last": True})
    parent = next(c for c in _order(hub, "nt") if c.text == "first")
    sibling = _dc(
        draft.put(
            id="nt",
            chunk_kind=other_kind,
            text="- existing\n- sibling",
            at={"into": parent.dc},
        ).body
    )
    result = draft.put(
        id="nt", chunk_kind=kind, text="- only child", at={"after": sibling}
    ).body

    order = _order(hub, "nt")
    children = [c for c in order if c.parent_chunk_id == parent.chunk_id]
    assert [c.dc for c in children] == [sibling, _dc(result)]
    nested = children[1]
    assert nested.chunk_kind == kind
    (item,) = [c for c in order if c.parent_chunk_id == nested.chunk_id]
    assert (item.chunk_kind, item.text) == ("item", "only child")


def test_retired_list_recipe_preserves_nested_and_single_item_lists(
    draft: DraftHandler, hub: Hub
) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    drafts = hub.live_store.drafts
    sec = _dc(
        draft.put(id="nt", chunk_kind="heading", text="Section", at={"last": True}).body
    )
    draft.put(
        id="nt", text="- top\n  - nested a\n  - nested b\n- second", at={"into": sec}
    )
    lone = draft.put(id="nt", text="- gone\n- stays alone", at={"last": True})
    lone_h = _dc(lone.body)
    drafts.retire_chunk(next(c for c in _order(hub, "nt") if c.text == "gone").handle)
    heading = drafts.get_draft_chunk(sec)
    assert heading is not None
    drafts.retire_chunk(heading.handle, mode="cascade")
    list_out = draft.get(id=sec).body
    assert "text='- top\\n  - nested a\\n  - nested b\\n- second'" in list_out

    handles = _execute_restore(draft, list_out)
    order = _order(hub, "nt")
    new_heading = next(c for c in order if c.dc == handles[f"restored_{sec}"])
    (restored,) = [c for c in order if c.parent_chunk_id == new_heading.chunk_id]
    assert restored.chunk_kind == "ulist"
    texts = [c.text for c in order if c.chunk_kind == "item"]
    assert sorted(texts) == sorted(
        ["top", "nested a", "nested b", "second", "stays alone"]
    )

    lone_chunk = drafts.get_draft_chunk(lone_h)
    assert lone_chunk is not None
    drafts.retire_chunk(lone_chunk.handle, mode="cascade")
    out = draft.get(id=lone_h).body
    assert "chunk_kind='ulist', text='- stays alone'" in out
    handles = _execute_restore(draft, out)
    order = _order(hub, "nt")
    container = next(c for c in order if c.dc == handles[f"restored_{lone_h}"])
    assert container.chunk_kind == "ulist"
    (item,) = [c for c in order if c.parent_chunk_id == container.chunk_id]
    assert (item.chunk_kind, item.text) == ("item", "stays alone")


def test_edit_accepts_short_sha_prefix(draft: DraftHandler, hub: Hub) -> None:
    """The 12-char prefix shown on read is a valid base_sha; a full
    64-char digest still works too (prefix match)."""
    from precis.store._draft_ops import content_sha

    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    para = draft.put(
        id="nt", chunk_kind="paragraph", text="original", at={"last": True}
    )
    para_h = _dc(para.body)

    short = content_sha("original")[:12]
    draft.edit(id=para_h, text="v2", base_sha=short)  # prefix → succeeds
    assert _chunk_text(hub, para_h) == "v2"

    full = content_sha("v2")  # full digest is also a valid prefix
    draft.edit(id=para_h, text="v3", base_sha=full)
    assert _chunk_text(hub, para_h) == "v3"


def test_edit_rejects_too_short_sha(draft: DraftHandler, hub: Hub) -> None:
    from precis.errors import BadInput

    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    para = draft.put(
        id="nt", chunk_kind="paragraph", text="original", at={"last": True}
    )
    para_h = _dc(para.body)
    with pytest.raises(BadInput, match="too short"):
        draft.edit(id=para_h, text="v2", base_sha="abc")


def test_abbrev_loop_hint_define_and_silence(draft: DraftHandler, hub: Hub) -> None:
    """Writing an undefined acronym hints the LLM; defining a term
    (meta.short) and marking not_abbrev both clear it."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle

    r = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="We graft KSJW onto the MOF at 1 bar.",
        at={"after": title_h},
    )
    assert "undefined abbreviation" in r.body and "KSJW" in r.body and "MOF" in r.body
    para_h = next(c.dc for c in _order(hub, "nt") if c.text.startswith("We graft"))

    # define KSJW (filed under an auto-created Glossary heading)
    draft.put(
        id="nt",
        chunk_kind="term",
        text="Kil Solvent Joule Warbler",
        meta={"short": "KSJW"},
    )
    assert "Glossary" in [
        c.text for c in _order(hub, "nt") if c.chunk_kind == "heading"
    ]
    # silence MOF
    draft.edit(id="nt", not_abbrev=["MOF"])

    # re-edit the paragraph → both now resolved, no abbrev hint
    r2 = draft.edit(id=para_h, text="We graft KSJW onto the MOF again.")
    assert "undefined abbreviation" not in r2.body


def test_abbrev_loop_skips_species_and_slice_labels(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr592768: a chemistry report drew an undefined-abbrev finding for
    every species formula (NO, NH3, OH, N2O) and slice label (S1–S7, B1,
    A1–A5). Those shapes are corpus noise now; real acronyms still hint."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle

    r = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=(
            "Slices S1 to S7, B1 and A1 to A5: NO, NH3, OH and N2O rise over the MOF."
        ),
        at={"after": title_h},
    )
    assert "MOF" in r.body
    for tok in ("NO", "NH3", "OH", "N2O", "S1", "S7", "B1", "A1", "A5"):
        assert tok not in r.body


def test_temperature_form_hint(draft: DraftHandler, hub: Hub) -> None:
    """A malformed temperature/unit notation lands but trips the
    ``temperature/unit formatting`` hint; the canonical ``63 °C`` / ``±1 °C``
    is silent. Spacing follows SI (value, space, unit symbol) and matches the
    claim-sentence canon; an **angle** is not a unit symbol and stays tight,
    so ``85°`` must not fire."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle

    bad = [
        "Anneal at 63°C for an hour.",  # no space before the unit symbol
        "Anneal at 63° C for an hour.",  # space on the wrong side
        "Anneal at 63oC for an hour.",  # 'o' as degree
        "Anneal at 63℃ for an hour.",  # single-char degree-C
        r"Anneal at $63^\circ$C.",  # LaTeX
        "Anneal at 63 degrees Celsius.",  # spelt out
        "Hold to +/- 1 of the setpoint.",  # +/- tolerance
    ]
    for text in bad:
        r = draft.put(id="nt", chunk_kind="paragraph", text=text, at={"after": title_h})
        assert "temperature/unit formatting" in r.body, text

    # the canonical forms trip nothing — including a bare angle, which is
    # not a unit symbol and must stay tight
    for ok in (
        "Anneal at 63 °C.",
        "Hold to ±1 °C over 63–65 °C.",
        "The tilt angle reaches 85° at saturation.",
    ):
        r = draft.put(id="nt", chunk_kind="paragraph", text=ok, at={"after": title_h})
        assert "temperature/unit formatting" not in r.body, ok


def test_math_form_hint(draft: DraftHandler, hub: Hub) -> None:
    r"""A ``$…$`` span the LaTeX exporter would demote to literal text trips
    the ``math that won't render`` hint on the write path (delegating to
    ``export/latex.py::lint_math_spans`` — the exporter's own predicates);
    clean math is silent; an edit that merely keeps a pre-existing broken
    span is not re-nagged — only what the write introduced fires."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle

    r = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=r"The ratio $\sqrt{2/\sqrt{3}$ holds.",
        at={"after": title_h},
    )
    assert "math that won't render" in r.body and "unbalanced" in r.body
    para_h = next(c.dc for c in _order(hub, "nt") if c.text.startswith("The ratio"))

    # clean math is silent
    r2 = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=r"Euler: $e^{i\pi} = -1$.",
        at={"after": title_h},
    )
    assert "math that won't render" not in r2.body

    # an unrelated rewrite that keeps the pre-existing broken span: no re-nag
    r3 = draft.edit(id=para_h, text=r"The ratio $\sqrt{2/\sqrt{3}$ still holds.")
    assert "math that won't render" not in r3.body

    # …but a NEW money-dollar mispairing introduced by the edit fires
    r4 = draft.edit(
        id=para_h,
        text=r"The ratio $\sqrt{2/\sqrt{3}$ holds; costs $5 per two units $.",
    )
    assert "math that won't render" in r4.body and "prose/currency" in r4.body

    # the find= replace path carries the hint too (the touched span changed)
    r5 = draft.edit(id=para_h, find="two units", text="three units")
    assert "math that won't render" in r5.body


def test_defined_abbrevs_collects_terms_and_inline(
    draft: DraftHandler, hub: Hub
) -> None:
    """defined_abbrevs returns {short: long} from term chunks AND inline
    `Long Form (ABBR)` first-uses; an explicit term wins on a clash."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    title_h = _order(hub, "nt")[0].handle

    # inline definition in prose → picked up by Schwartz-Hearst
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="We use polyethyleneimine (PEI) as the amine.",
        at={"after": title_h},
    )
    # an explicit term chunk for a different abbrev
    draft.put(
        id="nt",
        chunk_kind="term",
        text="metal-organic framework",
        meta={"short": "MOF"},
    )

    abb = hub.live_store.drafts.defined_abbrevs(ref.id)
    assert abb["PEI"] == "polyethyleneimine"
    assert abb["MOF"] == "metal-organic framework"


def test_requests_by_handle_runs_against_real_pg(draft: DraftHandler, hub: Hub) -> None:
    """The reader's in-flight panel query (`_requests_by_handle`) must run
    against real Postgres — its `LIKE 'ask-user:%%'` / `'child-failed:%%'`
    literals need doubled `%` or psycopg rejects the placeholder. The
    fake-store web tests can't catch this (no real SQL parse)."""
    from precis.store.types import Tag
    from precis_web.routes.drafts import _requests_by_handle

    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    para_h = _order(hub, "nt")[0].handle
    # an anchored change-request todo, tagged asking-the-user
    todo = hub.live_store.insert_ref(kind="todo", slug=None, title="tighten")
    hub.live_store.stamp_ref_meta(todo.id, {"anchor": f"{para_h}"})
    hub.live_store.add_tag(todo.id, Tag.open("ask-user:which-para"))

    out = _requests_by_handle(hub.live_store, [para_h])  # must not raise
    reqs = out.get(para_h, [])
    assert any(r["asking"] == "which-para" for r in reqs)


def test_resolve_ask_question_resolves_see_chunk_overflow(hub: Hub) -> None:
    """A >80-char ask-user question overflows into a ``tag_overflow`` chunk
    and the tag becomes ``ask-user:see-chunk-N``. resolve_ask_question must
    read the chunk back so the UI shows the real question, not the opaque
    "see chunk 0" slug. Short inline questions and the bare marker pass
    through unchanged."""
    from precis.store.types import ChunkInsert

    store = hub.live_store
    todo = store.insert_ref(kind="todo", slug=None, title="fix bolding")
    q = (
        "Which did you mean? (A) fold the ~100 label-headings back inline "
        "(B) point me at a specific chunk (C) a renderer/export setting."
    )
    store.chunks.insert_chunks(
        todo.id,
        [
            ChunkInsert(
                ord=0,
                text=f"ask-user: {q}",
                meta={"chunk_kind": "tag_overflow", "tag_namespace": "ask-user"},
            )
        ],
    )
    assert store.drafts.resolve_ask_question(todo.id, "see-chunk-0") == q
    assert store.drafts.resolve_ask_question(todo.id, "which para?") == "which para?"
    assert store.drafts.resolve_ask_question(todo.id, "") == ""
    assert store.drafts.resolve_ask_question(todo.id, "see-chunk-9") == ""


def test_requests_by_handle_surfaces_question_and_fail_reason(
    draft: DraftHandler, hub: Hub
) -> None:
    """The reader's per-block panel must show the real ask-user question
    (resolving a see-chunk redirect) and *why* a child job failed (its
    job_summary), so the operator never sees a bare "see chunk 0" / "failed".
    """
    from precis.store.types import ChunkInsert, Tag
    from precis_web.routes.drafts import _requests_by_handle

    store = hub.live_store
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    para_h = _order(hub, "nt")[0].handle

    # (1) a request waiting on the user, with an overflowed question.
    asking = store.insert_ref(kind="todo", slug=None, title="fix the bolding")
    store.stamp_ref_meta(asking.id, {"anchor": f"{para_h}"})
    q = (
        "Which did you mean? (A) fold the label-headings back inline "
        "(B) point me at a specific chunk (C) a renderer/export setting."
    )
    store.chunks.insert_chunks(
        asking.id,
        [
            ChunkInsert(
                ord=0,
                text=f"ask-user: {q}",
                meta={"chunk_kind": "tag_overflow", "tag_namespace": "ask-user"},
            )
        ],
    )
    store.add_tag(asking.id, Tag.open("ask-user:see-chunk-0"))

    # (2) a request blocked by a failed child job carrying the reason.
    failing = store.insert_ref(kind="todo", slug=None, title="add citations")
    store.stamp_ref_meta(failing.id, {"anchor": f"{para_h}"})
    job = store.insert_ref(
        kind="job", slug=None, title="plan_tick", parent_id=failing.id, meta={}
    )
    store.add_tag(
        job.id, Tag.closed("STATUS", "failed"), set_by="system", replace_prefix=True
    )
    store.chunks.insert_chunks(
        job.id,
        [
            ChunkInsert(
                ord=0,
                text="API Error: violates our Usage Policy. Try rephrasing.",
                meta={"chunk_kind": "job_summary"},
            )
        ],
    )
    store.add_tag(failing.id, Tag.open(f"child-failed:{job.id}"))

    reqs = _requests_by_handle(store, [para_h]).get(para_h, [])
    ask_req = next(r for r in reqs if r["ref_id"] == asking.id)
    assert ask_req["asking"] == q  # full question, not "see chunk 0"
    assert ask_req["ask_tag"] == "ask-user:see-chunk-0"
    assert ask_req["request"] == "fix the bolding"
    fail_req = next(r for r in reqs if r["ref_id"] == failing.id)
    assert fail_req["failed"] is True
    assert "Usage Policy" in fail_req["fail_reason"]


def test_requests_by_handle_fail_reason_falls_back_to_job_event(
    draft: DraftHandler, hub: Hub
) -> None:
    """When the failed child job has no ``job_summary`` chunk (the common
    case — ``record_failure`` writes only a ``job_event``; most executors
    write ``job_summary`` only on their SUCCESS tail), ``fail_reason``
    still surfaces something instead of blank: the first line of the
    latest ``job_event`` chunk."""
    from precis.store.types import ChunkInsert, Tag
    from precis_web.routes.drafts import _requests_by_handle

    store = hub.live_store
    proj = _proj(hub)
    draft.put(id="nt2", title="T", project=proj)
    para_h = _order(hub, "nt2")[0].handle

    failing = store.insert_ref(kind="todo", slug=None, title="add citations")
    store.stamp_ref_meta(failing.id, {"anchor": f"{para_h}"})
    job = store.insert_ref(
        kind="job", slug=None, title="plan_tick", parent_id=failing.id, meta={}
    )
    store.add_tag(
        job.id, Tag.closed("STATUS", "failed"), set_by="system", replace_prefix=True
    )
    store.chunks.insert_chunks(
        job.id,
        [
            ChunkInsert(
                ord=0,
                text=(
                    "runner: killed at wall-clock deadline (handle {...})\n"
                    "--- tail ---\nraw subprocess output, not for the UI"
                ),
                meta={"chunk_kind": "job_event"},
            )
        ],
    )
    store.add_tag(failing.id, Tag.open(f"child-failed:{job.id}"))

    reqs = _requests_by_handle(store, [para_h]).get(para_h, [])
    fail_req = next(r for r in reqs if r["ref_id"] == failing.id)
    assert fail_req["failed"] is True
    assert fail_req["fail_reason"] == (
        "runner: killed at wall-clock deadline (handle {...})"
    )
    assert "raw subprocess output" not in fail_req["fail_reason"]


def test_chunk_connections_and_edit_stats(draft: DraftHandler, hub: Hub) -> None:
    """chunk_connections returns refs linked to a chunk (the dream/
    provenance surface); chunk_edit_stats counts edits."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    draft.put(
        id="nt", chunk_kind="paragraph", text="A claim.", at={"after": f"{title_h}"}
    )
    para = next(c for c in _order(hub, "nt") if c.text == "A claim.")
    dref = hub.live_store.get_ref(kind="draft", id="nt")
    assert dref is not None
    mem = hub.live_store.insert_ref(kind="memory", slug=None, title="A dreamt idea")
    with hub.live_store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO links (src_ref_id, src_chunk_id, dst_ref_id, relation, set_by) "
            "VALUES (%s, %s, %s, 'derived-from', 'agent')",
            (dref.id, para.chunk_id, mem.id),
        )

    conns = hub.live_store.drafts.chunk_connections(dref.id, [para.handle])
    assert conns[para.handle][0]["kind"] == "memory"
    assert conns[para.handle][0]["title"] == "A dreamt idea"
    assert conns[para.handle][0]["relation"] == "derived-from"
    assert conns[para.handle][0]["direction"] == "out"

    # edit the chunk → an 'edited' event is logged
    draft.edit(id=f"{para.handle}", text="A revised claim.")
    stats = hub.live_store.drafts.chunk_edit_stats(dref.id, [para.handle])
    assert stats[para.handle]["edits"] >= 1


def test_scoped_chunk_reads_verify_handle_kind(draft: DraftHandler, hub: Hub) -> None:
    """gr693825: the scoped chunk readers key on ``chunk_id`` — so a
    foreign-namespace handle (``pe<N>`` where ``N`` is a draft chunk's id)
    must NOT read that chunk's data back under a false plan address. The
    handle's kind code is verified against the owning ref's true kind in
    ``chunk_connections``, ``chunk_edit_stats`` and ``block_views``."""
    from precis.utils import handle_registry

    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    para = _order(hub, "nt")[0]
    dref = hub.live_store.get_ref(kind="draft", id="nt")
    assert dref is not None
    pe = handle_registry.format_handle("plan", para.chunk_id, chunk=True)

    assert hub.live_store.drafts.chunk_connections(dref.id, [pe]) == {}
    assert hub.live_store.drafts.chunk_edit_stats(dref.id, [pe]) == {}
    assert hub.live_store.drafts.block_views(dref.id, [pe]) == {}
    # … while the same chunk under its own ``dc<N>`` resolves.
    assert para.dc in hub.live_store.drafts.block_views(dref.id, [para.dc])


def test_anchored_todos_groups_by_handle_and_keeps_done(
    draft: DraftHandler, hub: Hub
) -> None:
    """``Store.anchored_todos`` (gripe 178766) is the single query BOTH the
    classic reader's change-request cards (``_requests_by_handle``, now a
    thin wrapper) and ``precis_web.draft_links.chunk_links``'s ``flags``
    read — a standalone anchored todo (no project link, no job) is
    otherwise invisible outside the block it's pinned to. Matches the
    ``dc<id>`` handle anchor form,
    groups by the bare handle, and keeps done/won't-do (clickable, just
    de-emphasised) rather than dropping them."""
    from precis.store.types import Tag

    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    para_h = _order(hub, "nt")[0].handle
    open_todo = hub.live_store.insert_ref(kind="todo", slug=None, title="tighten this")
    hub.live_store.stamp_ref_meta(open_todo.id, {"anchor": f"{para_h}"})
    done_todo = hub.live_store.insert_ref(kind="todo", slug=None, title="already fixed")
    hub.live_store.stamp_ref_meta(done_todo.id, {"anchor": para_h})  # bare form too
    hub.live_store.add_tag(done_todo.id, Tag.closed("STATUS", "done"))

    out = hub.live_store.drafts.anchored_todos([para_h])
    reqs = out.get(para_h, [])
    assert {r["ref_id"] for r in reqs} == {open_todo.id, done_todo.id}
    done = next(r for r in reqs if r["ref_id"] == done_todo.id)
    assert done["done"] is True and done["status"] == "done"
    # active-first ordering (_REQUEST_ORDER): open sorts ahead of done.
    assert reqs[0]["ref_id"] == open_todo.id
    # unrelated handle sees no anchored todos.
    assert hub.live_store.drafts.anchored_todos(["ZZZZZZ"]) == {}


# ── queued UX fixes: abbrev scoping, promote hint, link redirect ──


def test_edit_does_not_renag_preexisting_abbrev(draft: DraftHandler, hub: Hub) -> None:
    """Editing a chunk that already contained an undefined acronym must
    not re-nag about it — only abbreviations the edit introduces."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    p = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="MOF systems are promising.",
        at={"last": True},
    )
    h = _dc(p.body)
    # First write nags about MOF (newly introduced).
    assert "MOF" in p.body
    # Editing the same chunk (MOF still present, not newly introduced) → no MOF nag.
    out = draft.edit(id=h, text="MOF systems are very promising.").body
    assert "undefined abbreviation" not in out


def test_edit_nags_only_new_abbrev(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    p = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="MOF systems are promising.",
        at={"last": True},
    )
    h = _dc(p.body)
    # Introduce a NEW acronym (DAC) on edit → it should be nagged, MOF should not.
    out = draft.edit(id=h, text="MOF systems help DAC efforts.").body
    assert "DAC" in out and "undefined abbreviation" in out


def test_promote_hint_on_inline_definition(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    out = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="We use multivariate templated modulation (MTVM) here.",
        at={"last": True},
    ).body
    # Inline def detected → promote hint, not an 'undefined' nag.
    assert "inline definition" in out
    assert "chunk_kind='term'" in out and "MTVM" in out


def test_no_promote_hint_when_already_a_term(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    draft.put(
        id="nt",
        chunk_kind="term",
        text="multivariate templated modulation",
        meta={"short": "MTVM"},
    )
    out = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="We use multivariate templated modulation (MTVM) here.",
        at={"last": True},
    ).body
    assert "inline definition" not in out  # no promotion offer
    assert "hand-written abbreviation definition(s): MTVM" in out
    report = draft.get(id="nt", view="hygiene").body
    assert "hand-written abbreviation definition(s): dc" in report
    assert ":MTVM" in report


def test_authored_glossary_definition_after_first_use(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr725250: hygiene catches a definition after export's first use."""
    draft.put(id="nt", title="T", project=_proj(hub))
    draft.put(
        id="nt", chunk_kind="term", text="molecular dynamics", meta={"short": "MD"}
    )
    draft.put(
        id="nt", chunk_kind="paragraph", text="MD simulations.", at={"last": True}
    )
    put = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="Molecular dynamics (MD) follows.",
        at={"last": True},
    )
    assert "hand-written abbreviation definition(s): MD" in put.body
    chunk = _dc_of(hub, "Molecular dynamics (MD) follows.")
    edited = draft.edit(id=chunk, text="Molecular dynamics (MD) still follows.")
    assert "hand-written abbreviation" not in edited.body
    assert ":MD" in draft.get(id="nt", view="hygiene").body
    draft.edit(id=chunk, text="MD still follows.")
    assert "hand-written abbreviation" not in draft.get(id="nt", view="hygiene").body


def test_draft_link_verb_redirects_to_prose(hub: Hub) -> None:
    """A non-placement draft link still teaches the markdown-ref model.

    The link verb exists on drafts now (folder placement);
    any other relation raises with both the placement recipe and the
    embed-a-handle-in-prose teaching (formerly a runtime verb
    redirect on the unsupported-verb path).
    """
    from precis.config import PrecisConfig
    from precis.dispatch import boot
    from precis.embedder import make_embedder
    from precis.runtime import PrecisRuntime

    store = hub.live_store
    DraftHandler(hub=hub).put(id="nt", title="T", project=_proj(hub), text="body")
    dcs = [c.dc for c in _order(hub, "nt")]
    rt = PrecisRuntime(
        config=PrecisConfig(),
        hub=boot(
            store=store, embedder=make_embedder("mock", dim=store.embedding_dim())
        ),
    )
    out = rt.dispatch("link", {"kind": "draft", "id": dcs[0], "target": dcs[0]})
    assert "only rel='parent'" in out
    assert "[dc<target>]" in out


# ── Fix A: the draft surfaces stuck / in-flight work on it ──────────


def test_outline_surfaces_blocked_work(draft: DraftHandler, hub: Hub) -> None:
    """A failed enrichment job parks its parent silently; the draft
    outline now walks draft→project→subtree and shows it as blocked."""
    from precis.store.types import Tag
    from precis.utils.job_bubble import bubble_job_failure

    store = hub.live_store
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)

    child = store.insert_ref(
        kind="todo", slug=None, title="Enrich CNT section", parent_id=proj
    )
    store.add_tag(
        child.id, Tag.closed("STATUS", "open"), set_by="agent", replace_prefix=True
    )
    job = store.insert_ref(
        kind="job", slug=None, title="plan_tick", parent_id=child.id, meta={}
    )
    store.add_tag(
        job.id, Tag.closed("STATUS", "failed"), set_by="system", replace_prefix=True
    )
    bubble_job_failure(store, job.id)

    out = draft.get(id="nt").body
    assert "Work in progress" in out
    assert f"todo:{child.id}" in out
    assert "blocked" in out
    # gr192827 item 3: the per-job history line collapses to a
    # per-status count ("1 failed"), not the raw ``job:<id> failed``.
    assert "1 failed" in out
    assert f"job:{job.id}" not in out


def test_outline_clean_draft_has_no_work_section(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    assert "Work in progress" not in draft.get(id="nt").body


def test_outline_wip_job_history_collapses_to_counts(
    draft: DraftHandler, hub: Hub
) -> None:
    """A todo with many retried child jobs used to print the whole
    history (``job:187049 succeeded, job:187242 succeeded, …`` x20) —
    gr192827 item 3 collapses it to per-status counts."""
    from precis.store.types import Tag

    store = hub.live_store
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)

    child = store.insert_ref(
        kind="todo", slug=None, title="Enrich section", parent_id=proj
    )
    store.add_tag(
        child.id, Tag.closed("STATUS", "open"), set_by="agent", replace_prefix=True
    )
    statuses = ["succeeded"] * 5 + ["failed"] + ["running"]
    for st in statuses:
        job = store.insert_ref(
            kind="job", slug=None, title="tick", parent_id=child.id, meta={}
        )
        store.add_tag(
            job.id, Tag.closed("STATUS", st), set_by="system", replace_prefix=True
        )

    out = draft.get(id="nt").body
    assert "Work in progress" in out
    assert "5 ok / 1 failed / 1 running" in out
    # No raw per-job ``job:<id> <status>`` entries leak into the summary.
    assert "succeeded" not in out


def test_outline_surfaces_hygiene_debt(draft: DraftHandler, hub: Hub) -> None:
    """Undefined abbreviations and whole-paper citations anywhere in the
    draft surface as a Hygiene section on every outline read — not just
    the write that introduced them — so legacy/bulk-authored content that
    never passed through an incremental edit still gets flagged."""
    proj = _proj(hub)
    paper = hub.live_store.insert_ref(kind="paper", slug="liu24", title="Liu 2024")
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"The GFET switches slowly, per [pa{paper.id}].",
        at={"after": th},
    )

    out = draft.get(id="nt").body
    assert "## Hygiene" in out
    assert "GFET" in out
    assert f"[pa{paper.id}]" in out


def test_outline_clean_draft_has_no_hygiene_section(
    draft: DraftHandler, hub: Hub
) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    assert "## Hygiene" not in draft.get(id="nt").body


def test_hygiene_footer_surfaces_missing_doi(draft: DraftHandler, hub: Hub) -> None:
    """docs/backlog/draft-doi-completeness-check.md: a cited paper with no
    DOI shows up in the Hygiene footer's DOI line, advisory (``⚠``), never
    blocking anything."""
    proj = _proj(hub)
    paper = hub.live_store.insert_ref(kind="paper", slug="nodoi24", title="No DOI")
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"Background per [pa{paper.id}].",
        at={"after": th},
    )

    out = draft.get(id="nt").body
    assert "## Hygiene" in out
    assert "⚠ DOI:" in out
    assert "missing DOI" in out


def test_hygiene_footer_all_clear_when_dois_validated(
    draft: DraftHandler, hub: Hub
) -> None:
    proj = _proj(hub)
    paper = hub.live_store.insert_ref(kind="paper", slug="hasdoi24", title="Has DOI")
    hub.live_store.insert_ref_identifiers(
        paper.id, [("doi", "10.1/hasdoi24", "manual")]
    )
    hub.live_store.set_doi_validation(paper.id, status="valid")
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"Background per [pa{paper.id}].",
        at={"after": th},
    )

    out = draft.get(id="nt").body
    assert "ℹ DOI: all 1 cited paper(s) have a validated DOI." in out
    assert "⚠ DOI:" not in out


def _cite_paper(draft: DraftHandler, hub: Hub, paper_id: int) -> None:
    """Minimal draft ``nt`` citing ``[pa<paper_id>]`` once."""
    draft.put(id="nt", title="T", project=_proj(hub))
    th = _order(hub, "nt")[0].handle
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"Background per [pa{paper_id}].",
        at={"after": th},
    )


def test_hygiene_footer_flags_non_crossref_authors(
    draft: DraftHandler, hub: Hub
) -> None:
    """A cited paper with a DOI whose byline didn't come from Crossref
    (S2 prefill / heuristic / never resolved) gets an advisory Hygiene
    line naming it — the stale-bibliography early warning."""
    paper = hub.live_store.insert_ref(
        kind="paper",
        slug="stale24",
        title="Stale",
        authors=[{"name": "A.K. Geim"}],
        meta={"authors_source": "heuristic"},
    )
    hub.live_store.insert_ref_identifiers(paper.id, [("doi", "10.1/stale24", "manual")])
    _cite_paper(draft, hub, paper.id)

    out = draft.get(id="nt").body
    assert "authors not yet Crossref-resolved" in out
    assert "stale24" in out


def test_hygiene_authors_line_silent_when_crossref_or_verified(
    draft: DraftHandler, hub: Hub
) -> None:
    """No authors warning when the byline is Crossref-sourced; a
    human-verified byline is exempt even without a Crossref stamp (a
    hand correction outranks Crossref — enrich skips it too)."""
    good = hub.live_store.insert_ref(
        kind="paper",
        slug="good24",
        title="Good",
        authors=[{"given": "A. K.", "family": "Geim"}],
        meta={"authors_source": "crossref"},
    )
    hub.live_store.insert_ref_identifiers(good.id, [("doi", "10.1/good24", "manual")])
    hand = hub.live_store.insert_ref(
        kind="paper",
        slug="hand24",
        title="Hand-fixed",
        authors=[{"name": "S. V. Morozov"}],
    )
    hub.live_store.insert_ref_identifiers(hand.id, [("doi", "10.1/hand24", "manual")])
    hub.live_store.set_human_verified(hand.id, by="reto")
    draft.put(id="nt", title="T", project=_proj(hub))
    th = _order(hub, "nt")[0].handle
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"Per [pa{good.id}] and [pa{hand.id}].",
        at={"after": th},
    )

    assert "authors not yet Crossref-resolved" not in draft.get(id="nt").body


def test_hygiene_authors_line_needs_a_doi(draft: DraftHandler, hub: Hub) -> None:
    """No DOI → nothing to resolve against, so no authors warning (the
    DOI-completeness line already owns the missing-DOI complaint)."""
    paper = hub.live_store.insert_ref(
        kind="paper", slug="nodoi25", title="No DOI", authors=[{"name": "A.K. Geim"}]
    )
    _cite_paper(draft, hub, paper.id)

    assert "authors not yet Crossref-resolved" not in draft.get(id="nt").body


def test_hygiene_flags_title_only_record_without_doi(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr725252: a cited paper whose record carries only a title (no
    authors, year or venue) and no DOI prints as a bare reference — the
    completeness line names it and its missing fields."""
    paper = hub.live_store.insert_ref(
        kind="paper", slug="haddon1993", title="Chemistry of the Fullerenes"
    )
    _cite_paper(draft, hub, paper.id)

    out = draft.get(id="nt").body
    assert "lack author/year/venue on their record" in out
    assert "haddon1993 (no authors/year/venue)" in out


def test_hygiene_completeness_line_silent_when_record_complete(
    draft: DraftHandler, hub: Hub
) -> None:
    """A cited paper with authors, year and venue gets no completeness
    warning."""
    paper = hub.live_store.insert_ref(
        kind="paper",
        slug="full2020",
        title="Full",
        authors=[{"given": "A. K.", "family": "Geim"}],
        year=2020,
        meta={"journal": "Nature"},
    )
    _cite_paper(draft, hub, paper.id)

    assert "lack author/year/venue" not in draft.get(id="nt").body


def test_hygiene_completeness_byline_with_doi_not_double_flagged(
    draft: DraftHandler, hub: Hub
) -> None:
    """A DOI-bearing paper with no byline is the author-source line's
    case (the enrich pass repairs it) — the completeness line must not
    name its authors leg again."""
    paper = hub.live_store.insert_ref(
        kind="paper",
        slug="doiauthors2020",
        title="DOI but no byline",
        year=2020,
        meta={"journal": "Nature"},
    )
    hub.live_store.insert_ref_identifiers(
        paper.id, [("doi", "10.1/doiauthors", "manual")]
    )
    _cite_paper(draft, hub, paper.id)

    assert "lack author/year/venue" not in draft.get(id="nt").body


def test_hygiene_completeness_flags_verified_empty_byline_with_doi(
    draft: DraftHandler, hub: Hub
) -> None:
    """review td732177: a DOI-bearing record with an empty byline is
    exempt from the author-source line once human-verified — the
    completeness line must still name its authors leg, else the record
    carries no author warning at all."""
    paper = hub.live_store.insert_ref(
        kind="paper",
        slug="verifiedempty2020",
        title="Verified, empty byline",
        year=2020,
        meta={"journal": "Nature"},
    )
    hub.live_store.insert_ref_identifiers(
        paper.id, [("doi", "10.1/verifiedempty", "manual")]
    )
    hub.live_store.set_human_verified(paper.id, by="reto")
    _cite_paper(draft, hub, paper.id)

    out = draft.get(id="nt").body
    assert "verifiedempty2020 (no authors)" in out
    assert "authors not yet Crossref-resolved" not in out


def test_hygiene_completeness_flags_crossref_empty_byline_with_doi(
    draft: DraftHandler, hub: Hub
) -> None:
    """review td732177: same hole on the Crossref side — a
    Crossref-stamped record with an empty byline is exempt from the
    author-source line, so the completeness line owns the warning."""
    paper = hub.live_store.insert_ref(
        kind="paper",
        slug="crossrefempty2020",
        title="Crossref-stamped, empty byline",
        year=2020,
        meta={"journal": "Nature", "authors_source": "crossref"},
    )
    hub.live_store.insert_ref_identifiers(
        paper.id, [("doi", "10.1/crossrefempty", "manual")]
    )
    _cite_paper(draft, hub, paper.id)

    out = draft.get(id="nt").body
    assert "crossrefempty2020 (no authors)" in out
    assert "authors not yet Crossref-resolved" not in out


def test_hygiene_flags_one_word_author_name(draft: DraftHandler, hub: Hub) -> None:
    """gr732612: a cited paper whose byline holds a one-word author name
    gets an advisory line naming it — the cite-time backstop for records
    damaged before the ORCID fix (the enrich alert only fires when the
    cross-check re-verifies a row)."""
    paper = hub.live_store.insert_ref(
        kind="paper",
        slug="mononym2008",
        title="Mononym",
        authors=[
            {"name": "Yoo, EunJoo"},
            {"given": "Jedeok"},
            {"name": "Hosono, Eiji"},
        ],
        year=2008,
        meta={"journal": "Nano Letters", "authors_source": "orcid"},
    )
    _cite_paper(draft, hub, paper.id)

    out = draft.get(id="nt").body
    assert "one-word author name" in out
    assert "mononym2008 (Jedeok)" in out


def test_hygiene_mononym_line_flags_any_writer(draft: DraftHandler, hub: Hub) -> None:
    """The one-word check is source-agnostic: a Crossref-stamped record
    with a stored single-token name is flagged too — a damaged byline
    stays damaged whichever tier wrote it."""
    paper = hub.live_store.insert_ref(
        kind="paper",
        slug="crossrefmononym",
        title="Crossref mononym",
        authors=[{"name": "Jedeok"}, {"name": "Yoo, EunJoo"}],
        year=2008,
        meta={"journal": "Nano Letters", "authors_source": "crossref"},
    )
    _cite_paper(draft, hub, paper.id)

    out = draft.get(id="nt").body
    assert "one-word author name" in out
    assert "crossrefmononym (Jedeok)" in out


def test_hygiene_mononym_line_silent_when_byline_full(
    draft: DraftHandler, hub: Hub
) -> None:
    """A cited paper whose authors all carry a surname gets no one-word
    warning."""
    paper = hub.live_store.insert_ref(
        kind="paper",
        slug="twoword2008",
        title="Two-word byline",
        authors=[{"given": "EunJoo", "family": "Yoo"}],
        year=2008,
        meta={"journal": "Nano Letters"},
    )
    _cite_paper(draft, hub, paper.id)

    assert "one-word author name" not in draft.get(id="nt").body


@pytest.mark.parametrize("type_key", ["record_type", "entry_type"])
@pytest.mark.parametrize("record_type", ["software", "dataset"])
def test_hygiene_completeness_record_cite_exempt_from_venue(
    draft: DraftHandler, hub: Hub, type_key: str, record_type: str
) -> None:
    """A typed whole-record cite (software/dataset) has no venue by
    design — the venue leg must not flag it; with authors + year the
    record is complete."""
    paper = hub.live_store.insert_ref(
        kind="paper",
        slug="precismcp2026",
        title="precis-mcp",
        authors=[{"name": "Stamm, Reto"}],
        year=2026,
        meta={type_key: record_type, "publisher": "Zenodo"},
    )
    _cite_paper(draft, hub, paper.id)

    assert "lack author/year/venue" not in draft.get(id="nt").body


def test_hygiene_completeness_flags_partial_record(
    draft: DraftHandler, hub: Hub
) -> None:
    """Only the missing fields are named — a paper with authors and a
    venue but no year prints ``(no year)``."""
    paper = hub.live_store.insert_ref(
        kind="paper",
        slug="noyear2020",
        title="No year",
        authors=[{"name": "A.K. Geim"}],
        meta={"journal": "Nature"},
    )
    _cite_paper(draft, hub, paper.id)

    out = draft.get(id="nt").body
    assert "noyear2020 (no year)" in out


def test_hygiene_view_lists_incomplete_records_unelided(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr192827 item 9 shape: view='hygiene' renders the completeness
    list in full (no ``+N more`` tail)."""
    paper = hub.live_store.insert_ref(kind="paper", slug="bare2024", title="Bare")
    _cite_paper(draft, hub, paper.id)

    out = draft.get(id="nt", view="hygiene").body
    assert "bare2024 (no authors/year/venue)" in out
    assert "more — see" not in out


def test_hygiene_view_returns_full_lists_unelided(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr192827 item 9: get(kind='draft', view='hygiene') returns the
    COMPLETE undefined-abbreviation and whole-paper-cite lists, un-elided
    (no "+N more" truncation) — and nothing else, no outline body / WIP
    block. The default outline footer keeps its truncated-to-8 rendering
    unchanged."""
    proj = _proj(hub)
    paper = hub.live_store.insert_ref(kind="paper", slug="liu24", title="Liu 2024")
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    abbrevs = [f"ABBR{i}" for i in range(12)]
    prose = " ".join(f"The {a} device works." for a in abbrevs)
    prose += f" See [pa{paper.id}] for background."
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=prose,
        at={"after": th},
    )

    # The outline footer still elides — behavior preserved.
    outline = draft.get(id="nt").body
    assert "more" in outline

    out = draft.get(id="nt", view="hygiene").body

    # Every abbreviation present, none elided behind "+N more".
    for a in abbrevs:
        assert a in out, f"{a} missing from un-elided hygiene view"
    assert "more)" not in out
    assert f"[pa{paper.id}]" in out

    # Not the outline body or WIP block — hygiene-only.
    assert "hygiene report" in out
    assert not re.search(r"— \d+ chunks?\b", out)
    assert "[paragraph]" not in out
    assert "[heading]" not in out
    assert "## Work in progress" not in out


# ── drift check (docs/backlog/cite-pins-hub-version.md, task 2) ─────


def test_hygiene_flags_drifted_cite_with_both_statements(
    draft: DraftHandler, hub: Hub
) -> None:
    """A reworded cited hub shows up in ``view='hygiene'`` as drifted,
    quoting BOTH statements and the citing ``dc<id>`` — the acceptance
    criterion: a flag that can't say what the claim used to say costs the
    reader a second pass."""
    from precis.taproot.canon import CanonicalClaim
    from precis.taproot.hub import mint_hub, refine_claim_sentence
    from precis.utils import handle_registry

    old_sentence = "Graphene has a tensile strength of 130 GPa."
    hub_id = mint_hub(hub.live_store, CanonicalClaim(sentence=old_sentence, scope={}))
    fi = handle_registry.format_handle("finding", hub_id)

    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"as shown in [{fi}], the effect holds",
        at={"after": th},
    )
    dc = _order(hub, "nt")[1].dc

    result = refine_claim_sentence(
        hub.live_store,
        hub_id,
        "Nanoindentation measurements show graphene has a tensile strength of 130 GPa.",
    )

    out = draft.get(id="nt", view="hygiene").body
    assert "drifted cite" in out
    assert dc in out
    assert old_sentence in out
    assert result["new_title"] in out


def test_hygiene_drift_cleared_by_rewriting_the_citing_chunk(
    draft: DraftHandler, hub: Hub
) -> None:
    """Rewriting the citing chunk's prose clears the drift line without
    any hub-side change (the pin re-stamps)."""
    from precis.taproot.canon import CanonicalClaim
    from precis.taproot.hub import mint_hub, refine_claim_sentence
    from precis.utils import handle_registry

    hub_id = mint_hub(
        hub.live_store,
        CanonicalClaim(
            sentence="Graphene has a tensile strength of 130 GPa.", scope={}
        ),
    )
    fi = handle_registry.format_handle("finding", hub_id)

    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"as shown in [{fi}], the effect holds",
        at={"after": th},
    )
    para_h = _order(hub, "nt")[1].handle

    refine_claim_sentence(
        hub.live_store,
        hub_id,
        "Nanoindentation measurements show graphene has a tensile strength of 130 GPa.",
    )
    assert "drifted cite" in draft.get(id="nt", view="hygiene").body

    draft.edit(id=f"{para_h}", text=f"as reported in [{fi}], the effect still holds")
    assert "drifted cite" not in draft.get(id="nt", view="hygiene").body


def test_hygiene_unstamped_cite_never_reads_as_drifted_or_clean(
    draft: DraftHandler, hub: Hub
) -> None:
    """A pre-pin (unstamped) cite must never appear as drifted, and its
    unknown status is surfaced separately from drift — never folded into
    the drifted list, never silently swallowed as 'clean'."""
    from precis.taproot.canon import CanonicalClaim
    from precis.taproot.hub import mint_hub

    hub_id = mint_hub(
        hub.live_store,
        CanonicalClaim(
            sentence="Graphene has a tensile strength of 130 GPa.", scope={}
        ),
    )
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    # Hand-write a legacy cites edge, bypassing sync_draft_links — the
    # shape every edge had before the pin existed.
    hub.live_store.add_link(
        src_ref_id=ref.id,
        dst_ref_id=hub_id,
        relation="cites",
        src_pos=0,
        set_by="agent",
        meta={"auto": "mention"},
    )

    out = draft.get(id="nt", view="hygiene").body
    assert "drifted cite" not in out
    assert "predate version pinning" in out
    assert "1 cite(s)" in out or "1 cite" in out


def test_hygiene_drift_degrades_when_old_title_not_recorded(
    draft: DraftHandler, hub: Hub
) -> None:
    """An edge stamped before the title pin existed (``cited_pub_id`` but
    no ``cited_title``) must degrade to a clear 'not recorded' phrasing —
    never crash, never claim the old title was empty."""
    from precis.taproot.canon import CanonicalClaim
    from precis.taproot.hub import mint_hub, refine_claim_sentence

    hub_id = mint_hub(
        hub.live_store,
        CanonicalClaim(
            sentence="Graphene has a tensile strength of 130 GPa.", scope={}
        ),
    )
    old_pub_id = hub.live_store.current_pub_ids([hub_id])[hub_id]

    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    hub.live_store.add_link(
        src_ref_id=ref.id,
        dst_ref_id=hub_id,
        relation="cites",
        src_pos=0,
        set_by="agent",
        meta={"auto": "mention", "cited_pub_id": old_pub_id},
    )

    refine_claim_sentence(
        hub.live_store,
        hub_id,
        "Nanoindentation measurements show graphene has a tensile strength of 130 GPa.",
    )

    out = draft.get(id="nt", view="hygiene").body
    assert "drifted cite" in out
    assert "old statement not recorded" in out


# ── Fix C: dangling [finding #slug] markers are flagged on read ─────


def test_dangling_finding_marker_flagged(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="See [finding #amdursky-azurin-review] and [finding #dahl-cytochrome].",
        at={"after": title_h},
    )
    para_h = _order(hub, "nt")[1].dc
    out = draft.get(id=para_h).body
    assert "unresolved finding reference" in out
    assert "#amdursky-azurin-review" in out
    assert "#dahl-cytochrome" in out


def test_clean_chunk_has_no_finding_warning(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="Plain prose with no markers at all.",
        at={"after": title_h},
    )
    para_h = _order(hub, "nt")[1].dc
    out = draft.get(id=para_h).body
    assert "unresolved finding" not in out


def test_numeric_chunk_ref_flagged(draft: DraftHandler, hub: Hub) -> None:
    # A numeric id ([45650]) where a handle belongs is warned about on
    # read. The handler put/edit paths now REFUSE to introduce one
    # (test_edit_introducing_dangling_ref_raises_before_write), so the
    # read hint covers legacy content — seeded via the store directly.
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].dc
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    hub.live_store.drafts.add_chunks(
        ref_id=ref.id,
        chunk_kind="paragraph",
        text="As shown in [45650], the effect holds.",
        at={"after": title_h},
    )
    para_h = _order(hub, "nt")[1].dc
    out = draft.get(id=para_h).body
    assert "unresolved reference" in out
    assert "[45650]" in out


def test_bracket_number_chemical_nomenclature_not_flagged(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr263760: IUPAC supramolecular nomenclature uses a bracketed number
    lexically fused to prose — suffix (``[2]rotaxane``) or infix
    (``calix[4]arene``) — and must NOT be mistaken for a dangling handle
    attempt. The synthetic ``[99999]rotaxane`` case exercises the lexical
    exemption at the five-digit threshold. ``test_numeric_chunk_ref_flagged``
    covers a standalone five-digit number."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].dc
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=(
            "The [2]rotaxane and [24]crown-8 host bind within calix[4]arene, "
            "pillar[5]arene, and [60]fullerene cages. Compare [99999]rotaxane."
        ),
        at={"after": title_h},
    )
    para_h = _order(hub, "nt")[1].dc
    out = draft.get(id=para_h).body
    assert "unresolved reference" not in out


def test_bracket_crystallographic_direction_not_flagged(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr735831: a crystallographic direction is ordinary prose — ``[001]``,
    ``[110]``, ``[111]`` (and the four-index ``[0001]``), like a numbered
    citation ``[12]``, writes as-is: no ``BadInput`` on ``put``, no
    unresolved-reference hint on read. A standalone number at row-id
    length is still a flagged handle attempt — ``test_numeric_chunk_
    ref_flagged`` and the put-refusal in ``test_edit_introducing_dangling_
    ref_raises_before_write`` pin ``[45650]``; this test pins the boundary
    from the prose side."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].dc
    text = (
        "Dislocation hops run along [001], [110], and [111], the c-axis "
        "texture is [0001], indexed per [12] and [2024]."
    )
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=text,
        at={"after": title_h},
    )
    para_h = _order(hub, "nt")[1].dc
    assert _chunk_text(hub, para_h) == text
    out = draft.get(id=para_h).body
    assert "unresolved reference" not in out

    # a row-id-length standalone numeric is still refused as a handle attempt
    with pytest.raises(BadInput, match=r"99999"):
        draft.put(
            id="nt",
            chunk_kind="paragraph",
            text="Still a handle attempt [99999].",
            at={"after": title_h},
        )


def test_valid_chunk_ref_not_flagged(draft: DraftHandler, hub: Hub) -> None:
    # A real, resolvable [[dc<id>]] reference must NOT trip the warning.
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].dc
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"See the title at [{title_h}] for context.",
        at={"after": title_h},
    )
    para_h = _order(hub, "nt")[1].dc
    out = draft.get(id=para_h).body
    assert "unresolved reference" not in out


# ── gr265228 ask 3: a cite target that's a real, soft-deleted ref is
#    reported as a distinct tombstone, not a plain "resolves to nothing"
#    dangling reference ─────────────────────────────────────────────


def _mint_retired_finding(hub: Hub) -> int:
    """A finding ref that exists but has been soft-deleted — the
    tombstone case, distinct from a handle that never resolved to
    anything at all."""
    ref = hub.live_store.insert_ref(
        kind="finding", slug=None, title="dead claim", meta={}
    )
    hub.live_store.retire_ref(ref.id)
    return ref.id


def test_tombstone_cite_flagged_distinctly(draft: DraftHandler, hub: Hub) -> None:
    fid = _mint_retired_finding(hub)
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].dc
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"As shown, X holds [fi{fid}].",
        at={"after": title_h},
    )
    para_h = _order(hub, "nt")[1].dc
    out = draft.get(id=para_h).body
    assert f"fi{fid} is deleted (tombstone)" in out
    # Not double-counted as a plain "resolves to nothing" dangling ref.
    assert "unresolved reference(s)" not in out


def test_tombstone_cite_distinct_from_plain_dangling(
    draft: DraftHandler, hub: Hub
) -> None:
    """A chunk with BOTH a tombstone cite and a genuinely-nowhere handle
    gets both hints, each with its own wording."""
    fid = _mint_retired_finding(hub)
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].dc
    # The bogus handle would be refused by the handler write-gate; seed via
    # the store directly, as legacy content would have entered.
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    hub.live_store.drafts.add_chunks(
        ref_id=ref.id,
        chunk_kind="paragraph",
        text=f"Cites a dead hub [fi{fid}] and a bogus handle [dc999999].",
        at={"after": title_h},
    )
    para_h = _order(hub, "nt")[1].dc
    out = draft.get(id=para_h).body
    assert f"fi{fid} is deleted (tombstone)" in out
    # Exactly [dc999999] on the plain-dangling line — the tombstone
    # handle is reported separately, not folded into this list.
    assert "unresolved reference(s): [dc999999]." in out


def test_chunk_cite_of_retired_source_is_a_tombstone_not_a_hard_block(
    draft: DraftHandler, hub: Hub
) -> None:
    """A `[pc<id>]` whose paper was soft-deleted stops resolving exactly
    like a `[fi<id>]` whose finding was — so the write-path hard gate must
    treat it the same way: advisory, never a refusal. Blocking it would
    make a structural edit (pasting the prose that carries the cite into a
    new chunk) impossible without deleting a citation. A handle naming no
    chunk row at all is still a typo, and still blocks."""
    from precis.store.types import ChunkInsert

    store = hub.live_store
    paper = store.insert_ref(kind="paper", slug="gone24", title="Gone 2024")
    row = store.chunks.insert_chunks(paper.id, [ChunkInsert(ord=0, text="passage")])[0]
    cite = f"pc{row.id}"
    store.retire_ref(paper.id)

    # the resolver can no longer see it — this IS the dangling bucket…
    assert cite in _draft_lint.dangling_chunk_tokens(store, f"[{cite}]")
    # …but the hard gate carves it out as a tombstone
    assert _draft_lint.newly_unresolvable_tokens(store, f"[{cite}]") == []

    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle
    r = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"Carried over from a retired source [{cite}].",
        at={"after": title_h},
    )
    assert "dc" in r.body  # the write landed

    # a chunk handle backed by no row at all stays a hard refusal
    assert _draft_lint.newly_unresolvable_tokens(store, "[pc999999]") == ["pc999999"]
    # …and a tombstone earlier in the text must not stop the scan: a NEW
    # broken ref after one still blocks.
    assert _draft_lint.newly_unresolvable_tokens(
        store, f"[{cite}] then [pc999999]"
    ) == ["pc999999"]


def test_preexisting_dead_ref_does_not_mask_a_newly_introduced_one(
    draft: DraftHandler, hub: Hub
) -> None:
    """The gate's diff scope SKIPS a ref that was already dead — it must not
    stop scanning at one. A chunk carrying standing debt is still protected
    from acquiring a second dead reference."""
    store = hub.live_store
    assert _draft_lint.newly_unresolvable_tokens(
        store, "[dc999999] and [dc888888]", "[dc999999]"
    ) == ["dc888888"]


def test_uncited_pinned_finding_tombstone_not_flagged(
    draft: DraftHandler, hub: Hub
) -> None:
    """A pinned cite (``[fi<id>>pc<id>]``) is out of this check's scope —
    same bare-bracket-only scope as the pre-existing dangling-handle
    check (:data:`precis.draft.lint._CHUNK_REF`)."""
    fid = _mint_retired_finding(hub)
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].dc
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=f"Pinned cite [fi{fid}>pc1] stays out of scope.",
        at={"after": title_h},
    )
    para_h = _order(hub, "nt")[1].dc
    out = draft.get(id=para_h).body
    assert "tombstone" not in out


# ── word count + word targets (proposal writing) ─────────────────────


def _add_heading(draft: DraftHandler, hub: Hub, after_dc: str, text: str) -> str:
    r = draft.put(id="nt", chunk_kind="heading", text=text, at={"after": after_dc})
    return _dc(r.body)


def _add_para(draft: DraftHandler, into_dc: str, text: str) -> None:
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text=text,
        at={"into": into_dc, "last": True},
    )


def test_wordcount_view_counts_and_verdicts(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="Proposal", project=proj)
    title_dc = _order(hub, "nt")[0].dc
    intro = _add_heading(draft, hub, title_dc, "Introduction")
    _add_para(draft, intro, "one two three four five")  # 5 words

    # No target yet → verdict 'none', count shown.
    out = draft.get(id="nt", view="wordcount").body
    assert "Introduction" in out
    assert "total: 5 words" in out
    assert "none" in out

    # Set a target the section is under, then re-check.
    draft.edit(id=intro, word_target={"min": 50, "max": 100})
    out = draft.get(id="nt", view="wordcount").body
    assert "under" in out
    assert "off target" in out  # the ⚠ trailer fires

    # Widen the target so the section is within range → ok, no warning.
    draft.edit(id=intro, word_target={"min": 1, "max": 10})
    out = draft.get(id="nt", view="wordcount").body
    assert "ok" in out
    assert "off target" not in out


def test_wordcount_scoped_to_heading_subtree(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="Proposal", project=proj)
    title_dc = _order(hub, "nt")[0].dc
    a = _add_heading(draft, hub, title_dc, "Aims")
    _add_para(draft, a, "alpha beta")  # 2
    b = _add_heading(draft, hub, a, "Budget")
    _add_para(draft, b, "one two three four")  # 4

    whole = draft.get(id="nt", view="wordcount").body
    assert "total: 6 words" in whole

    scoped = draft.get(id=a, view="wordcount").body
    assert "total: 2 words" in scoped
    assert "Budget" not in scoped  # sibling excluded from the subtree


def test_word_target_validation(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_dc = _order(hub, "nt")[0].dc
    intro = _add_heading(draft, hub, title_dc, "Intro")

    with pytest.raises(BadInput, match="exceeds max"):
        draft.edit(id=intro, word_target={"min": 500, "max": 100})

    # A word target on a non-heading (paragraph) is rejected.
    _add_para(draft, intro, "some prose here")
    para_dc = _order(hub, "nt")[-1].dc
    with pytest.raises(BadInput, match="heading"):
        draft.edit(id=para_dc, word_target={"min": 1, "max": 10})


def test_word_target_clear(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_dc = _order(hub, "nt")[0].dc
    intro = _add_heading(draft, hub, title_dc, "Intro")
    draft.edit(id=intro, word_target={"min": 1, "max": 5})
    assert "word_target" in _chunk_meta(hub, intro)
    draft.edit(id=intro, word_target={})  # clear
    assert "word_target" not in _chunk_meta(hub, intro)


def test_edit_retired_or_unknown_chunk_is_typed(draft: DraftHandler, hub: Hub) -> None:
    """gripe #45083: editing a stale/retired handle used to surface the
    opaque ``[error:Internal] internal error in edit`` fallback (a raw
    ValueError from the store). It must now be a typed, actionable error."""
    proj = _proj(hub)
    draft.put(id="rt", title="T", project=proj)
    # A second live chunk so retiring the target doesn't hit "last live chunk".
    r = draft.put(id="rt", chunk_kind="paragraph", text="doomed body")
    para_h = _order(hub, "rt")[-1].handle
    # Retire it out from under the caller, then edit the now-stale handle.
    hub.live_store.drafts.retire_chunk(para_h)
    with pytest.raises(Gone, match="retired"):
        draft.edit(id=para_h, text="new text")
    # An unknown / garbage handle → typed NotFound (not the opaque fallback).
    with pytest.raises(NotFound):
        draft.edit(id="dc999999999", text="x")


def test_edit_text_store_op_typed_errors(store: Store) -> None:
    """Store-level guard: ``edit_text`` on a retired chunk raises ``Gone``,
    on an unknown handle raises ``NotFound`` — never a bare ValueError."""
    proj = store.insert_ref(kind="todo", slug=None, title="Proj").id
    ref, _title = store.drafts.create_draft(name="es", title="T", project_ref_id=proj)
    para = store.drafts.add_chunks(ref_id=ref.id, chunk_kind="paragraph", text="doomed")
    handle = para[-1].handle
    store.drafts.retire_chunk(handle)
    with pytest.raises(Gone, match="retired"):
        store.drafts.edit_text(handle, "new text")
    with pytest.raises(NotFound):
        store.drafts.edit_text("zzzznotarealhandle", "x")


# ---------------------------------------------------------------------------
# OPEN-ITEMS follow-on to gripe #45083 / 138ed8cf: that fix typed only
# ``edit_text``'s path (the ``text=`` whole-chunk rewrite). Nothing pinned
# that the REST of the draft chunk-mutator verb set also returns a typed
# error — through the real dispatch path, which does the PrecisError →
# rendered-``[error:…]``-string mapping (``PrecisRuntime.dispatch_with_
# status``), not the bare handler/store call. A future mutator added
# without threading the typed-error convention would regress silently
# (opaque ``[error:Internal] internal error in edit`` / a bare traceback)
# and nothing here would catch it. Two contracts, both driven through
# ``dispatch_with_status``:
#
#   * a ``dc<id>`` that was NEVER allocated -> typed NotFound
#   * an already-retired handle -> typed Gone (except ``delete``, which is
#     a deliberate idempotent no-op on a retired target — see the
#     dedicated test below)
# ---------------------------------------------------------------------------

_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAA"
    + ("C0lEQVR42mNk+M9QDwAD" + "hgGAWjR9awAAAABJRU5E" + "rkJggg==")
)

#: A chunk_id that a fresh per-test DB will never have allocated.
_UNKNOWN_DC = "dc999999999"


@pytest.mark.parametrize(
    "shape_id,verb,args",
    [
        ("edit-text", "edit", {"text": "new text"}),
        ("edit-find-replace", "edit", {"find": "x", "text": "y"}),
        ("edit-move", "edit", {"move": {"before": _UNKNOWN_DC}}),
        ("edit-style", "edit", {"style": "intro"}),
        ("edit-list-kind", "edit", {"list_kind": "olist"}),
        ("edit-word-target", "edit", {"word_target": {"min": 1, "max": 10}}),
        ("edit-figure-origin", "edit", {"origin": "original"}),
        ("edit-figure-permission", "edit", {"permission": {"status": "granted"}}),
        ("delete", "delete", {}),
    ],
)
def test_dispatch_typed_error_unknown_chunk_all_mutator_shapes(
    runtime_with_store: Any, shape_id: str, verb: str, args: dict[str, Any]
) -> None:
    """Every draft chunk-mutator verb shape, on a ``dc<id>`` that never
    existed, returns typed [error:NotFound] through the real dispatch
    path — never the opaque [error:Internal] ValueError fallback."""
    body, is_error = runtime_with_store.dispatch_with_status(
        verb, {"kind": "draft", "id": _UNKNOWN_DC, **args}
    )
    assert is_error, f"{shape_id}: expected an error, got {body!r}"
    assert "[error:NotFound]" in body, f"{shape_id}: {body!r}"
    assert "[error:Internal]" not in body, f"{shape_id}: {body!r}"
    assert "ValueError" not in body, f"{shape_id}: {body!r}"


@pytest.mark.parametrize(
    "shape_id,chunk_kind,seed_text,build_args",
    [
        ("edit-text", "paragraph", "doomed body", lambda title_dc: {"text": "fixed"}),
        (
            "edit-find-replace",
            "paragraph",
            "doomed body",
            lambda title_dc: {"find": "doomed", "text": "fixed"},
        ),
        (
            "edit-move",
            "paragraph",
            "doomed body",
            lambda title_dc: {"move": {"before": title_dc}},
        ),
        ("edit-style", "heading", "Sec", lambda title_dc: {"style": "intro"}),
        ("edit-list-kind", "ulist", "", lambda title_dc: {"list_kind": "olist"}),
        (
            "edit-word-target",
            "heading",
            "Sec",
            lambda title_dc: {"word_target": {"min": 1, "max": 10}},
        ),
    ],
)
def test_dispatch_typed_error_retired_chunk_all_mutator_shapes(
    runtime_with_store: Any,
    shape_id: str,
    chunk_kind: str,
    seed_text: str,
    build_args: Any,
) -> None:
    """Every draft chunk-mutator verb shape, on an already-retired handle,
    returns typed [error:Gone] through the real dispatch path — never the
    opaque [error:Internal] ValueError fallback (gripe #45083 / 138ed8cf
    fixed only the ``edit_text`` path; this pins the whole verb set)."""
    store = runtime_with_store.store
    proj = store.insert_ref(kind="todo", slug=None, title="Proj").id
    ref, title = store.drafts.create_draft(
        name=f"rt-{shape_id}", title="T", project_ref_id=proj
    )
    target = store.drafts.add_chunks(
        ref_id=ref.id,
        chunk_kind=chunk_kind,
        text=seed_text,
        at={"after": title.handle},
    )[0]
    store.drafts.retire_chunk(target.handle)
    args = {"kind": "draft", "id": target.dc, **build_args(title.dc)}
    body, is_error = runtime_with_store.dispatch_with_status("edit", args)
    assert is_error, f"{shape_id}: expected an error, got {body!r}"
    assert "[error:Gone]" in body, f"{shape_id}: {body!r}"
    assert "[error:Internal]" not in body, f"{shape_id}: {body!r}"
    assert "ValueError" not in body, f"{shape_id}: {body!r}"


@pytest.mark.parametrize(
    "arg_name,arg_value",
    [("origin", "original"), ("permission", {"status": "granted"})],
)
def test_dispatch_typed_error_retired_figure_provenance(
    runtime_with_store: Any, arg_name: str, arg_value: Any
) -> None:
    """The figure-provenance edit shape (``origin=``/``permission=``) on an
    already-retired figure chunk also returns typed [error:Gone]."""
    store = runtime_with_store.store
    proj = store.insert_ref(kind="todo", slug=None, title="Proj").id
    ref, title = store.drafts.create_draft(
        name=f"rtfig-{arg_name}", title="T", project_ref_id=proj
    )
    fig = store.drafts.add_figure(
        ref_id=ref.id,
        caption="c",
        origin="original",
        image=_PNG_1X1,
        mime="image/png",
        at={"after": title.handle},
    )
    store.drafts.retire_chunk(fig.handle)
    body, is_error = runtime_with_store.dispatch_with_status(
        "edit", {"kind": "draft", "id": fig.dc, arg_name: arg_value}
    )
    assert is_error, body
    assert "[error:Gone]" in body, body
    assert "[error:Internal]" not in body and "ValueError" not in body, body


def test_dispatch_delete_already_retired_chunk_is_idempotent_not_error(
    runtime_with_store: Any,
) -> None:
    """``delete`` on an already-retired handle is a deliberate idempotent
    no-op (the store's ``retire_chunk`` returns silently when
    ``retired_at`` is already set) — a success body, not a typed error.
    Pinned separately from the Gone/NotFound contract above so a future
    change that makes it raise (or, worse, blow up with a bare
    ValueError) is caught either way."""
    store = runtime_with_store.store
    proj = store.insert_ref(kind="todo", slug=None, title="Proj").id
    ref, title = store.drafts.create_draft(
        name="rt-delete-idempotent", title="T", project_ref_id=proj
    )
    target = store.drafts.add_chunks(
        ref_id=ref.id,
        chunk_kind="paragraph",
        text="doomed body",
        at={"after": title.handle},
    )[0]
    store.drafts.retire_chunk(target.handle)
    body, is_error = runtime_with_store.dispatch_with_status(
        "delete", {"kind": "draft", "id": target.dc}
    )
    assert not is_error, body
    assert "retired" in body
    assert "[error:Internal]" not in body and "ValueError" not in body


def test_authors_edit_sets_byline_with_affiliation(
    draft: DraftHandler, hub: Hub
) -> None:
    proj = _proj(hub)
    draft.put(id="byl", title="A Study", project=proj)
    r = draft.edit(
        id="byl",
        authors=[
            {"name": "Doe, Jane", "affiliation": "MIT", "ror": "https://ror.org/x"},
            {"family": "Roe", "given": "John"},
        ],
    )
    assert "set 2 authors" in r.body and "1 with affiliation" in r.body
    ref = hub.live_store.get_ref(kind="draft", id="byl")
    assert ref is not None
    # persisted to the first-class authors column, affiliation/ror preserved,
    # names canonicalised to the sortable {"name"} shape.
    assert ref.authors == [
        {"name": "Doe, Jane", "affiliation": "MIT", "ror": "https://ror.org/x"},
        {"name": "Roe, John"},
    ]


# ---------------------------------------------------------------------------
# scaffold — paper-writing pipeline rung 4 (docs/backlog/paper-writing-pipeline.md §"Document classes"): edit(kind='draft',
# scaffold=…) lays down a genre's standard section skeleton via the shared
# precis.draft.scaffolds table (see also tests/test_draft_scaffold.py for
# the store-level scaffold_sections behavior).
# ---------------------------------------------------------------------------


def test_scaffold_edit_book(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="bk", title="A Book", project=proj)
    r = draft.edit(id="bk", scaffold="book")
    assert "scaffolded 8 sections on bk (book)" in r.body
    ro = _order(hub, "bk")
    assert [c.text for c in ro[1:]] == [
        "Preface",
        "Introduction",
        "Background",
        "Chapter 1",
        "Chapter 2",
        "Chapter 3",
        "Conclusion",
        "Bibliography",
    ]


def test_scaffold_edit_summary(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="sm", title="A Summary", project=proj)
    r = draft.edit(id="sm", scaffold="summary")
    assert "scaffolded 4 sections on sm (summary)" in r.body
    ro = _order(hub, "sm")
    assert [c.text for c in ro[1:]] == [
        "Summary",
        "Key Points",
        "Details",
        "References",
    ]


def test_scaffold_edit_unknown_class(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="bad", title="T", project=proj)
    with pytest.raises(BadInput, match="unknown scaffold class") as ei:
        draft.edit(id="bad", scaffold="screenplay")
    assert "book" in (ei.value.next or "") and "paper" in (ei.value.next or "")


def test_scaffold_edit_by_chunk_handle(draft: DraftHandler, hub: Hub) -> None:
    # scaffold is a draft-level op — a chunk handle inside the draft resolves to
    # its owning draft, same as authors=/not_abbrev= (``_resolve_draft_any``).
    proj = _proj(hub)
    draft.put(id="via-chunk", title="T", project=proj)
    title_handle = _order(hub, "via-chunk")[0].handle
    r = draft.edit(id=title_handle, scaffold="report")
    assert "scaffolded 5 sections on via-chunk (report)" in r.body


# ---------------------------------------------------------------------------
# get(project=…) — reverse lookup (paper-writing pipeline rung 4;
# backlog_draft_by_project): the draft(s) bound to a project todo via the
# draft-of link.
# ---------------------------------------------------------------------------


def test_get_by_project_returns_bound_draft_outline(
    draft: DraftHandler, hub: Hub
) -> None:
    proj = _proj(hub)
    draft.put(id="pd", title="Project Draft", project=proj)
    by_id = draft.get(id="pd").body
    by_project = draft.get(project=proj).body
    assert by_project == by_id


def test_get_by_project_no_draft_raises_not_found(
    draft: DraftHandler, hub: Hub
) -> None:
    proj = _proj(hub)
    with pytest.raises(NotFound, match="no draft bound"):
        draft.get(project=proj)


def test_get_id_and_project_together_is_bad_input(
    draft: DraftHandler, hub: Hub
) -> None:
    proj = _proj(hub)
    draft.put(id="pd2", title="T", project=proj)
    with pytest.raises(BadInput, match="id= or project="):
        draft.get(id="pd2", project=proj)


# ---------------------------------------------------------------------------
# Wire-level: edit(kind='draft', scaffold=…) / get(kind='draft', project=…)
# through precis.tools.core — mirrors test_mermaid.py's
# test_mcp_edit_tool_persists_vocab_and_notes / test_chunk_review.py's
# test_mcp_edit_tool_records_review pattern. Regression guard: a param
# missing from the tools/core.py wire signature is silently dropped before
# reaching the handler even though the handler itself accepts it.
# ---------------------------------------------------------------------------


def test_mcp_edit_tool_scaffolds_draft(
    monkeypatch, hub: Hub, runtime_with_store
) -> None:
    import precis.tools.core as core

    monkeypatch.setattr(core, "_runtime", runtime_with_store)

    proj = _proj(hub)
    draft = DraftHandler(hub=hub)
    draft.put(id="wire-scaffold", title="T", project=proj)

    out = core.edit(kind="draft", id="wire-scaffold", scaffold="summary")
    assert isinstance(out, str) and "scaffolded 4 sections" in out
    ro = _order(hub, "wire-scaffold")
    assert [c.text for c in ro[1:]] == [
        "Summary",
        "Key Points",
        "Details",
        "References",
    ]


def test_mcp_get_tool_looks_up_draft_by_project(
    monkeypatch, hub: Hub, runtime_with_store
) -> None:
    import precis.tools.core as core

    monkeypatch.setattr(core, "_runtime", runtime_with_store)

    proj = _proj(hub)
    draft = DraftHandler(hub=hub)
    draft.put(id="wire-project", title="Wired", project=proj)

    out = core.get(kind="draft", project=proj)
    assert isinstance(out, str) and "Wired" in out and "wire-project" in out


# ---------------------------------------------------------------------------
# Machine-owned draft guard — a quest dossier (or its paper projection) is
# structured/rewritten by its owning process's own code
# (precis.quest.dossier), never by an agent through this handler's ordinary
# put/edit/delete surface. gr-precedent: a generic draft-hygiene todo once
# executed against a live dossier through exactly this surface, retiring its
# narrative AND its pinned ledger chunk and silently losing the whole
# attempt-tree ledger (quest 202469 / dossier 202546, Aug 2026).
# ---------------------------------------------------------------------------


def _make_dossier(hub: Hub) -> tuple[int, str, str]:
    """Mint an owner ref + its dossier draft via the real quest-side
    machine writer (`precis.quest.dossier.ensure_dossier`) — the same path
    a live quest tick takes. Returns (owner_ref_id, dossier_slug, narrative_dc)."""
    from precis.quest.dossier import ensure_dossier

    owner = hub.live_store.insert_ref(kind="todo", slug=None, title="Owner process")
    dossier_ref_id = ensure_dossier(hub.live_store, owner.id)
    ref = hub.live_store.get_ref(kind="draft", id=dossier_ref_id)
    assert ref is not None and ref.slug is not None
    body = hub.live_store.drafts.reading_order(dossier_ref_id)
    narrative = next(c for c in body if c.chunk_kind != "heading")
    return owner.id, ref.slug, narrative.dc


def test_put_refuses_on_dossier_owned_draft(draft: DraftHandler, hub: Hub) -> None:
    owner_id, slug, _narrative_dc = _make_dossier(hub)
    with pytest.raises(Unsupported, match="dossier") as ei:
        draft.put(
            id=slug, chunk_kind="paragraph", text="agent-added text", at={"last": True}
        )
    assert str(owner_id) in str(ei.value)


def test_edit_refuses_on_dossier_owned_draft(draft: DraftHandler, hub: Hub) -> None:
    _owner_id, _slug, narrative_dc = _make_dossier(hub)
    with pytest.raises(Unsupported, match="dossier"):
        draft.edit(id=narrative_dc, text="agent rewrite")


def test_delete_refuses_on_dossier_owned_draft(draft: DraftHandler, hub: Hub) -> None:
    _owner_id, _slug, narrative_dc = _make_dossier(hub)
    with pytest.raises(Unsupported, match="dossier"):
        draft.delete(id=narrative_dc)


def test_edit_title_and_scaffold_also_refuse_on_dossier_owned_draft(
    draft: DraftHandler, hub: Hub
) -> None:
    """Draft-level edit ops (title=/scaffold=/…) resolve through
    ``_resolve_draft_any``, the same guarded path — not just the per-chunk
    text-edit branch."""
    _owner_id, slug, _narrative_dc = _make_dossier(hub)
    with pytest.raises(Unsupported, match="dossier"):
        draft.edit(id=slug, title="Retitled")
    with pytest.raises(Unsupported, match="dossier"):
        draft.edit(id=slug, scaffold="summary")


def test_paper_of_owned_draft_also_refused(draft: DraftHandler, hub: Hub) -> None:
    """The sibling ``paper-of`` relation (the reader-facing paper
    projection) is guarded identically to ``dossier-of``."""
    owner = hub.live_store.insert_ref(kind="todo", slug=None, title="Paper owner")
    proj = hub.live_store.insert_ref(kind="todo", slug=None, title="Paper project")
    ref, _heading = hub.live_store.drafts.create_draft(
        name="paper-proj",
        title="A Paper",
        project_ref_id=proj.id,
        relation="draft-of",
    )
    hub.live_store.add_link(src_ref_id=ref.id, dst_ref_id=owner.id, relation="paper-of")
    with pytest.raises(Unsupported, match="paper") as ei:
        draft.edit(id="paper-proj", title="Retitled")
    assert str(owner.id) in str(ei.value)


def test_ordinary_draft_unaffected_by_machine_owner_guard(
    draft: DraftHandler, hub: Hub
) -> None:
    """(b) the guard is scoped to dossier-of/paper-of-owned drafts only — a
    plain project draft's put/edit/delete are untouched."""
    proj = _proj(hub)
    draft.put(id="plain", title="Plain Draft", project=proj)
    r = draft.put(
        id="plain", chunk_kind="paragraph", text="hello world", at={"last": True}
    )
    handle = _dc(r.body)
    draft.edit(id=handle, text="hello again")  # no raise
    draft.delete(id=handle)  # no raise


def test_machine_write_path_bypasses_handler_and_still_works(
    draft: DraftHandler, hub: Hub
) -> None:
    """(c) the CRITICAL regression check: the quest tick's own writers
    (`store.edit_text` / `store.add_chunks`, exactly what
    `precis.quest.dossier.rewrite_dossier`/`add_attempt` call) go straight
    to the store, never through this handler — so they must keep working on
    a dossier ref even though the agent-facing put/edit/delete verbs now
    refuse it. A guard that also blocked the quest tick would break every
    live quest."""
    from precis.quest.dossier import add_attempt, read_ledger, read_narrative

    owner_id, slug, narrative_dc = _make_dossier(hub)

    # First, confirm the handler DOES refuse this ref (sanity for the
    # regression check below to mean anything).
    with pytest.raises(Unsupported):
        draft.edit(id=narrative_dc, text="agent rewrite")

    # The machine path: rewrite_dossier (store.edit_text) + add_attempt
    # (store.edit_text on the pinned ledger chunk) — both bypass
    # DraftHandler entirely and must succeed.
    from precis.quest.dossier import rewrite_dossier

    rewrite_dossier(hub.live_store, owner_id, "The current understanding.")
    assert read_narrative(hub.live_store, owner_id) == "The current understanding."

    assert add_attempt(hub.live_store, owner_id, "try approach X") is True
    assert "try approach X" in read_ledger(hub.live_store, owner_id)

    # And the low-level store ops `ensure_dossier`/`rewrite_dossier` call
    # under the hood — same as the module docstring — also still work
    # directly.
    dossier_ref_id = hub.live_store.get_ref(kind="draft", id=slug)
    assert dossier_ref_id is not None
    hub.live_store.drafts.add_chunks(
        ref_id=dossier_ref_id.id, chunk_kind="paragraph", text="scratch", split=False
    )


def test_title_edit_retitles_the_first_heading_not_a_later_one(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr262873: a draft with two root-level headings — the actual title
    heading (first, in reading order) and an unrelated heading further
    down (e.g. 'Glossary') — must have `title=` rewrite the FIRST/title
    heading only. The regression: ``ORDER BY pos ASC`` without
    ``COLLATE "C"`` sorts under the connection's locale collation, where a
    later-inserted key can rank ahead of an earlier one byte-wise (e.g.
    ``'k' < 'V'`` under en_US despite ``'V' < 'k'`` in the byte order
    ``key_between`` assumes) — silently overwriting the WRONG heading."""
    proj = _proj(hub)
    draft.put(id="nt", title="Original Title", project=proj)
    title_h = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="heading", text="Glossary", at={"after": title_h})
    glossary_h = _handle_of(hub, "Glossary")

    r = draft.edit(id="nt", title="New Title")
    assert "Original Title" in r.body and "New Title" in r.body

    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None and ref.title == "New Title"
    assert _chunk_text(hub, title_h) == "New Title"
    assert _chunk_text(hub, glossary_h) == "Glossary"


def test_title_edit_refuses_when_root_headings_tie_on_position(
    draft: DraftHandler, hub: Hub
) -> None:
    """Two live root headings sharing the exact same ``pos`` (a data
    integrity anomaly — fractional keys are per-insert-unique in normal
    operation) leave "first in reading order" genuinely undefined. The
    store op refuses rather than picking one to clobber."""
    proj = _proj(hub)
    draft.put(id="nt", title="Original Title", project=proj)
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    title_chunk = hub.live_store.drafts.reading_order(ref.id)[0]

    with hub.live_store.drafts.tx() as conn:
        conn.execute(
            """INSERT INTO chunks
                 (ref_id, ord, chunk_kind, text, pos, parent_chunk_id)
               VALUES (%s, %s, 'heading', 'Glossary', %s, NULL)""",
            (ref.id, 1, title_chunk.pos),
        )

    with pytest.raises(BadInput, match="ambiguous"):
        draft.edit(id="nt", title="New Title")


# ── edit meta=: ref-level patch (gr345334) vs chunk-level term-attrs ────


def test_edit_meta_at_slug_patches_ref_pronunciation_lexicon(
    draft: DraftHandler, hub: Hub
) -> None:
    """``edit(kind='draft', id=<slug>, meta={'pronunciation': …})`` now has
    an in-place edit — previously ``put``'s ``meta=`` only set it at
    creation. Top-level key merge: the whole ``pronunciation`` dict is
    replaced; a sibling ref.meta key set separately is untouched."""
    proj = _proj(hub)
    draft.put(
        id="nt",
        title="T",
        project=proj,
        meta={"pronunciation": {"boxel": "BOX-ell"}},
    )
    # A sibling ref.meta key, set through an unrelated existing op — must
    # survive the pronunciation patch below untouched.
    draft.edit(id="nt", authoring="on")

    r = draft.edit(
        id="nt", meta={"pronunciation": {"boxel": "BOX-ell", "precis": "PRAY-see"}}
    )
    assert "nt" in r.body and "pronunciation" in r.body

    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    assert ref.meta["pronunciation"] == {"boxel": "BOX-ell", "precis": "PRAY-see"}
    assert ref.meta["authoring_enabled"] is True  # untouched by the patch


def test_edit_meta_at_slug_null_value_deletes_key(
    draft: DraftHandler, hub: Hub
) -> None:
    """A key set to ``None`` in the ref-level ``meta=`` patch DELETES it —
    the same clear-a-key convention as the chunk-level term-attrs patch
    (``set_term_attrs``), not a stored JSON null."""
    proj = _proj(hub)
    draft.put(
        id="nt",
        title="T",
        project=proj,
        meta={"pronunciation": {"boxel": "BOX-ell"}},
    )
    draft.edit(id="nt", meta={"pronunciation": None})
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    assert "pronunciation" not in ref.meta


def test_edit_meta_at_slug_rejects_unknown_ref_meta_key(
    draft: DraftHandler, hub: Hub
) -> None:
    """Only the allowlisted ref-meta keys (``pronunciation``) are reachable
    through ``edit(kind='draft', id=<slug>, meta=…)`` — an arbitrary key
    is refused, naming the accepted set, rather than silently landing in
    refs.meta as an untyped side door."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    with pytest.raises(BadInput, match="not_a_real_key") as exc:
        draft.edit(id="nt", meta={"not_a_real_key": "x"})
    assert "pronunciation" in (exc.value.next or "")


def test_edit_meta_at_chunk_handle_still_routes_to_term_attrs(
    draft: DraftHandler, hub: Hub
) -> None:
    """Regression pin: ``edit(kind='draft', id='dc<id>', meta=…)`` (a
    chunk handle) is UNCHANGED by gr345334 — it still patches the
    ``term`` leaf's attribute bag, never the ref-level path above.
    ``test_edit_meta_patches_term_attribute_bag``
    (tests/test_term_registry_store.py) covers the same op from the
    registry-store side; this pins it from the handler-dispatch side."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    r = draft.put(
        id="nt",
        chunk_kind="term",
        text="metal-organic framework",
        meta={"short": "MOF"},
    )
    dc = _dc(r.body)
    resp = draft.edit(id=dc, meta={"manufacturer": "Acme"})
    assert "term attributes" in resp.body
    leaf = hub.live_store.drafts.get_draft_chunk(dc)
    assert leaf is not None
    assert leaf.meta["manufacturer"] == "Acme"
    # A key an agent tries to slip into a term leaf that only makes sense
    # at ref level (``pronunciation``) is simply ignored by
    # set_term_attrs's own allowlist — no crossover between the two paths.
    assert "pronunciation" not in leaf.meta


# ── edit meta={'draft_refresh': …}: the scanner opt-in door (gr662152) ──


def test_edit_meta_draft_refresh_opts_out_preserving_staleness(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr662152: ``edit(kind='draft', id=<slug>,
    meta={'draft_refresh': {'enabled': False}})`` is the missing opt-out
    door — the ``draft_refresh_scan`` cadence gates on
    ``meta.draft_refresh.enabled``. It's a MERGE inside the subdict (not
    ``pronunciation``'s wholesale replace), so a custom
    ``staleness_days`` survives the toggle."""
    proj = _proj(hub)
    draft.put(
        id="nt",
        title="T",
        project=proj,
        meta={"draft_refresh": {"enabled": True, "staleness_days": 30}},
    )
    r = draft.edit(id="nt", meta={"draft_refresh": {"enabled": False}})
    assert "draft_refresh" in r.body
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    assert ref.meta["draft_refresh"] == {"enabled": False, "staleness_days": 30}

    # Toggling back on, and setting days alone, both merge too.
    draft.edit(id="nt", meta={"draft_refresh": {"enabled": True, "staleness_days": 7}})
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    assert ref.meta["draft_refresh"] == {"enabled": True, "staleness_days": 7}


def test_edit_meta_draft_refresh_subkey_none_pops_to_default(
    draft: DraftHandler, hub: Hub
) -> None:
    """A subkey set to ``None`` pops it — ``{'staleness_days': None}``
    resets to the scanner's 14-day default without touching the flag."""
    proj = _proj(hub)
    draft.put(
        id="nt",
        title="T",
        project=proj,
        meta={"draft_refresh": {"enabled": True, "staleness_days": 30}},
    )
    draft.edit(id="nt", meta={"draft_refresh": {"staleness_days": None}})
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    assert ref.meta["draft_refresh"] == {"enabled": True}


def test_edit_meta_draft_refresh_none_pops_whole_subdict(
    draft: DraftHandler, hub: Hub
) -> None:
    """``meta={'draft_refresh': None}`` — the outer clear-a-key
    convention — deletes the whole subdict: a full opt-out (the scan
    only looks at ``enabled == true``)."""
    proj = _proj(hub)
    draft.put(
        id="nt",
        title="T",
        project=proj,
        meta={"draft_refresh": {"enabled": True, "staleness_days": 30}},
    )
    draft.edit(id="nt", meta={"draft_refresh": None})
    ref = hub.live_store.get_ref(kind="draft", id="nt")
    assert ref is not None
    assert "draft_refresh" not in ref.meta


def test_edit_meta_draft_refresh_validates_subdict(
    draft: DraftHandler, hub: Hub
) -> None:
    """The ``draft_refresh`` key is allowlisted but stays TYPED — an
    unknown subkey, a non-dict / empty value, a non-bool ``enabled`` or
    a bad ``staleness_days`` are refused, never silently stored."""
    proj = _proj(hub)
    draft.put(
        id="nt", title="T", project=proj, meta={"draft_refresh": {"enabled": True}}
    )

    def ref_meta() -> dict[str, Any]:
        ref = hub.live_store.get_ref(kind="draft", id="nt")
        assert ref is not None
        return dict(ref.meta["draft_refresh"])

    with pytest.raises(BadInput, match="enabeld"):
        draft.edit(id="nt", meta={"draft_refresh": {"enabeld": False}})
    with pytest.raises(BadInput, match="non-empty dict"):
        draft.edit(id="nt", meta={"draft_refresh": "yes"})
    with pytest.raises(BadInput, match="non-empty dict"):
        draft.edit(id="nt", meta={"draft_refresh": {}})
    with pytest.raises(BadInput, match="boolean"):
        draft.edit(id="nt", meta={"draft_refresh": {"enabled": "maybe"}})
    with pytest.raises(BadInput, match="positive int"):
        draft.edit(id="nt", meta={"draft_refresh": {"staleness_days": 0}})
    with pytest.raises(BadInput, match="positive int"):
        draft.edit(id="nt", meta={"draft_refresh": {"staleness_days": True}})

    # Every refusal left the stored subdict untouched.
    assert ref_meta() == {"enabled": True}

    # An on/off string coerces, as does a digit string for days.
    draft.edit(id="nt", meta={"draft_refresh": {"enabled": "off"}})
    assert ref_meta() == {"enabled": False}
    draft.edit(id="nt", meta={"draft_refresh": {"staleness_days": "21"}})
    assert ref_meta() == {"enabled": False, "staleness_days": 21}


def test_put_converts_markdown_bullets_to_a_structured_list(
    draft: DraftHandler, hub: Hub
) -> None:
    """Bullets are an input syntax: a paragraph block that is wholly a list
    lands as a ulist + item children, the shape the PDF/docx exports read.
    Left as paragraph text it rendered only in the web reader and collapsed
    to one run-on line everywhere else."""
    draft.put(id="nt", title="Title", project=_proj(hub))
    r = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="- NO side\n    - Bader charge shows 0.39 e\n- NH3 side",
    )
    assert "markdown bullets → structured list" in r.body
    assert "3 items" in r.body
    # the response names the containers, not one handle per bullet
    assert "added 1 chunk" in r.body
    kinds = [(c.chunk_kind, c.depth) for c in _order(hub, "nt")]
    assert kinds == [
        ("heading", 0),
        ("ulist", 0),
        ("item", 1),
        ("ulist", 2),
        ("item", 3),
        ("item", 1),
    ]


def test_put_leaves_a_hyphen_led_paragraph_alone(draft: DraftHandler, hub: Hub) -> None:
    """The guards: a single bullet is not a list, and prose that merely
    opens with a dash stays one paragraph."""
    draft.put(id="nt", title="Title", project=_proj(hub))
    r = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="- the dash opens a clause\nand the rest runs on as prose.",
    )
    assert "markdown bullets" not in r.body
    assert [c.chunk_kind for c in _order(hub, "nt")] == ["heading", "paragraph"]


def test_put_list_chunk_kind_converts_bullets(draft: DraftHandler, hub: Hub) -> None:
    """gr684738: chunk_kind='ulist'/'olist' + markdown bullets lands the
    structured list — the same conversion paragraph gets — instead of a
    zero-item container carrying raw markdown no export reads. The named
    kind wins over the bullet markers."""
    draft.put(id="nt", title="Title", project=_proj(hub))
    heading = _order(hub, "nt")[0]
    r = draft.put(
        id="nt", chunk_kind="ulist", text="- a\n- b", at={"after": heading.handle}
    )
    assert "markdown bullets → structured list" in r.body
    assert "[ulist] holding 2 items" in r.body
    assert [(c.chunk_kind, c.depth) for c in _order(hub, "nt")] == [
        ("heading", 0),
        ("ulist", 0),
        ("item", 1),
        ("item", 1),
    ]
    # '-' markers under chunk_kind='olist' still mint an olist.
    r2 = draft.put(id="nt", chunk_kind="olist", text="- c\n- d")
    assert "[olist] holding 2 items" in r2.body
    assert [c.chunk_kind for c in _order(hub, "nt")] == [
        "heading",
        "ulist",
        "item",
        "item",
        "olist",
        "item",
        "item",
    ]


def test_put_list_chunk_kind_refuses_non_list_text(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr684738: a ulist/olist container carries no prose — non-bullet
    text= refuses with the working call, and nothing is minted."""
    draft.put(id="nt", title="Title", project=_proj(hub))
    with pytest.raises(BadInput, match="list container"):
        draft.put(id="nt", chunk_kind="ulist", text="a plain sentence")
    with pytest.raises(BadInput, match="list container"):
        draft.put(id="nt", chunk_kind="ulist", text="- a\n- b\n\nPlain prose")
    assert [c.chunk_kind for c in _order(hub, "nt")] == ["heading"]


def test_outline_collapses_a_list_to_one_row(draft: DraftHandler, hub: Hub) -> None:
    """A survey whose sections are bullet lists has thousands of items; the
    outline shows shape, and the container read shows the items."""
    draft.put(id="nt", title="Title", project=_proj(hub))
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="- alpha\n    - nested\n- beta",
    )
    out = draft.get(id="nt").body
    assert "[item]" not in out
    assert "[ulist] 3 items: alpha · beta" in out
    assert "1 list collapsed" in out


def test_container_read_renders_the_items(draft: DraftHandler, hub: Hub) -> None:
    draft.put(id="nt", title="Title", project=_proj(hub))
    draft.put(id="nt", chunk_kind="paragraph", text="- alpha\n    - nested\n- beta")
    container = next(c for c in _order(hub, "nt") if c.chunk_kind == "ulist")
    body = draft.get(id=container.dc).body
    assert "alpha" in body and "nested" in body and "beta" in body


def test_hygiene_view_on_heading_scopes_to_subtree_and_window_view_is_clear(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr458943: view='hygiene' on a dc heading is honoured (scoped to its
    subtree); a window + ladder view is a clear BadInput, not 'unresolvable'."""
    draft.put(id="nt", title="T", project=_proj(hub))
    th = _order(hub, "nt")[0].handle
    draft.put(id="nt", chunk_kind="heading", text="Introduction", at={"after": th})
    intro = _handle_of(hub, "Introduction")
    draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="The GFET switches slowly.",
        at={"into": intro, "last": True},
    )
    intro_dc = next(c.dc for c in _order(hub, "nt") if c.text == "Introduction")
    out = draft.get(id=intro_dc, view="hygiene").body
    assert "hygiene report" in out
    assert "GFET" in out

    with pytest.raises(BadInput, match="window"):
        draft.get(id=f"{intro_dc}-1..2", view="kwd")


def test_bare_identifier_hint(draft: DraftHandler, hub: Hub) -> None:
    """gripe 454749: a raw arXiv id / DOI in prose lands but warns; a plain
    decimal is silent."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    title_h = _order(hub, "nt")[0].handle

    for text in (
        "The preprint arXiv:2604.13729 shows it.",
        "See arXiv:hep-th/9901001 for details.",
        "Measured in doi 10.1038/s41586-020-2649-2 originally.",
    ):
        r = draft.put(id="nt", chunk_kind="paragraph", text=text, at={"after": title_h})
        assert "bare identifier in prose" in r.body, text
    r = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="The value rose to 2604.13729 units in 2024.",
        at={"after": title_h},
    )
    assert "bare identifier in prose" not in r.body


def test_house_style_write_hint_and_hygiene_view(draft: DraftHandler, hub: Hub) -> None:
    """Em-dash / bold / ``--`` in prose land with an advisory ``house style``
    hint; clean prose and math subscripts are silent. ``view='hygiene'``
    counts violations per rule and shows the all-clear on a clean draft."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle

    assert "✓ house style" in draft.get(id="nt", view="hygiene").body

    ok = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="Level $P_5$ in snake_case.",
        at={"after": th},
    )
    assert "house style" not in ok.body
    assert "✓ house style" in draft.get(id="nt", view="hygiene").body

    bad = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="It is **best** — and tailor -- improve.",
        at={"after": th},
    )
    assert "⚠ house style" in bad.body
    assert "em_dash at 1:16" in bad.body
    advice = "split the sentence first and give each sentence one main fact"
    assert advice in bad.body

    out = draft.get(id="nt", view="hygiene").body
    assert "⚠ house style: 3 violation(s) in 1 chunk(s)" in out
    assert "1 em_dash, 1 bold, 1 double_hyphen" in out
    assert advice in out
    assert "✓ house style" not in out


def test_sentence_start_identifier_hint_and_hygiene(
    draft: DraftHandler, hub: Hub
) -> None:
    """gr592934: a sentence opening with a known lowercase identifier —
    a built-in or a glossary ``term`` short — trips the write-path hint
    and the hygiene line; 'The <identifier>' and `backticks` are the
    offered fixes, mid-sentence uses stay silent."""
    proj = _proj(hub)
    draft.put(id="nt", title="T", project=proj)
    th = _order(hub, "nt")[0].handle
    draft.put(
        id="nt",
        chunk_kind="term",
        text="A coined fullerene.",
        meta={"short": "nanobud"},
    )

    ok = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="The nanobud synthesis works, and precis stores it.",
        at={"after": th},
    )
    assert "lowercase identifier" not in ok.body
    assert "lowercase identifier" not in draft.get(id="nt").body

    bad = draft.put(
        id="nt",
        chunk_kind="paragraph",
        text="nanobud, the coined fullerene, works. land_slice then ships it.",
        at={"after": th},
    )
    assert "sentence opens with lowercase identifier(s): land_slice" in bad.body

    out = draft.get(id="nt", view="hygiene").body
    assert "2 sentence(s) open with a lowercase identifier" in out
    assert "('nanobud')" in out and "('land_slice')" in out


def test_bare_xref_hint(draft: DraftHandler, hub: Hub) -> None:
    """A ``[dc…]``/``[¶dc…]`` cross-ref with no lead-in word warns;
    'see'/'section'/'(' /',' lead-ins and chained refs are silent."""
    proj = _proj(hub)
    draft.put(id="bx", title="T", project=proj)
    title_h = _order(hub, "bx")[0].handle
    title_dc = _order(hub, "bx")[0].dc

    # Both the bare ``dc<N>`` and the sigiled ``¶dc<N>`` forms resolve and
    # (in docx) render as a numbered cross-ref — both warn when dropped
    # bare into prose.
    for xref in (f"[{title_dc}]", f"[¶{title_dc}]"):
        r = draft.put(
            id="bx",
            chunk_kind="paragraph",
            text=f"Atoms sit within a continuous covalent lattice {xref}.",
            at={"after": title_h},
        )
        assert f"bare cross-ref {xref}" in r.body
        assert "write 'see [dc…]' or '([dc…])'" in r.body

    for ok in (
        f"Atoms sit in a lattice, see [{title_dc}].",
        f"Atoms sit in a lattice (see section [{title_dc}]).",
        f"Atoms sit in a lattice ([{title_dc}]).",
        f"Atoms sit in a lattice, [{title_dc}].",
        f"Atoms sit in a lattice, see [{title_dc}] and [{title_dc}].",
        f"Atoms sit in Fig. [{title_dc}].",
    ):
        r2 = draft.put(id="bx", chunk_kind="paragraph", text=ok, at={"after": title_h})
        assert "bare cross-ref" not in r2.body, ok


def test_caption_number_hint(draft: DraftHandler, hub: Hub) -> None:
    """A figure/table caption opening with its own float label ("Figure
    1b.", "Table 0.") trips the caption hint on write — the exporters
    prepend the assigned "Figure N:"/"Table N:" themselves, so the
    authored label prints doubled (gr592852). A caption without a
    self-label is silent."""
    proj = _proj(hub)
    draft.put(id="cn", title="T", project=proj)

    r = draft.put(
        id="cn",
        chunk_kind="figure",
        text="Figure 1b. Top view.",
        image="aGk=",
        origin="original",
        at={"last": True},
    )
    assert "caption starts with its own float label" in r.body

    r = draft.put(
        id="cn",
        chunk_kind="table",
        table={"header": ["day", "n"], "rows": [["Mon", 3]]},
        caption="Table 0. Numbers for the week",
        at={"last": True},
    )
    assert "caption starts with its own float label" in r.body

    # clean captions stay silent
    r = draft.put(
        id="cn",
        chunk_kind="figure",
        text="Top view of the lattice.",
        image="aGk=",
        origin="original",
        at={"last": True},
    )
    assert "float label" not in r.body
    r = draft.put(
        id="cn",
        chunk_kind="table",
        table={"header": ["day", "n"], "rows": [["Tue", 4]]},
        caption="Numbers for the week",
        at={"last": True},
    )
    assert "float label" not in r.body


def test_hygiene_flags_self_labeled_captions(draft: DraftHandler, hub: Hub) -> None:
    """The hygiene report catches a self-labeled caption already sitting
    in the draft (gr592852) — not just captions written through the
    hinted put/edit path."""
    proj = _proj(hub)
    draft.put(id="hc", title="T", project=proj)
    draft.put(
        id="hc",
        chunk_kind="table",
        table={"header": ["day", "n"], "rows": [["Mon", 3]]},
        caption="Table 0. Numbers for the week",
        at={"last": True},
    )
    r = draft.get(id="hc", view="hygiene")
    assert "carry their own Figure/Table number" in r.body


def test_title_heading_dup_hint(draft: DraftHandler, hub: Hub) -> None:
    """A heading first in reading order that repeats the draft title warns."""
    from precis.draft import lint as _draft_lint

    proj = _proj(hub)
    draft.put(id="td", title="Carbon  Nanobuds", project=proj)
    store = hub.store
    assert store is not None
    ref = store.get_ref(kind="draft", id="td")
    assert ref is not None
    first = _order(hub, "td")[0]
    assert "duplicate title" in _draft_lint.title_heading_dup_hint(
        store, ref.id, first.chunk_id, "heading", "carbon nanobuds"
    )
    # different text, non-heading, or not first: silent
    for kind, text, cid in (
        ("heading", "Introduction", first.chunk_id),
        ("paragraph", "Carbon Nanobuds", first.chunk_id),
        ("heading", "Carbon Nanobuds", first.chunk_id + 999),
    ):
        assert _draft_lint.title_heading_dup_hint(store, ref.id, cid, kind, text) == ""


def test_char_target_wordcount_verdict_and_clear(draft: DraftHandler, hub: Hub) -> None:
    proj = _proj(hub)
    draft.put(id="nt", title="Proposal", project=proj)
    title_dc = _order(hub, "nt")[0].dc
    intro = _add_heading(draft, hub, title_dc, "Box")
    _add_para(draft, intro, "one two three four five")  # 23 chars with spaces

    draft.edit(id=intro, char_target={"max": 10})
    assert _chunk_meta(hub, intro)["char_target"] == {"min": 0, "max": 10}
    out = draft.get(id="nt", view="wordcount").body
    assert "23 chars" in out
    assert "off char target" in out
    assert "over" in out

    draft.edit(id=intro, char_target={"min": 1, "max": 30})
    out = draft.get(id="nt", view="wordcount").body
    assert "off char target" not in out

    with pytest.raises(BadInput, match="char_target min=40 exceeds max"):
        draft.edit(id=intro, char_target={"min": 40, "max": 30})

    draft.edit(id=intro, char_target={})
    assert "char_target" not in _chunk_meta(hub, intro)


# ── error contract (gr494831 M3: a refusal names the fix) ────────────


def test_delete_unknown_chunk_names_the_toc_listing(
    draft: DraftHandler, hub: Hub
) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    with pytest.raises(NotFound, match="draft chunk 'dc999999' not found") as ei:
        draft.delete(id="dc999999")
    assert "view='toc'" in str(ei.value.next)
    assert "get(kind='draft'" in str(ei.value.next)


def test_get_unknown_chunk_names_the_toc_listing(draft: DraftHandler, hub: Hub) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    with pytest.raises(NotFound, match="draft chunk 'dc999999' not found") as ei:
        draft.get(id="dc999999")
    assert "view='toc'" in str(ei.value.next)


def test_svg_figure_errors_carry_a_next(draft: DraftHandler, hub: Hub) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    bad_b64 = base64.b64encode(b"\xff\xfe not utf-8 svg").decode()
    with pytest.raises(BadInput, match="UTF-8") as ei:
        draft.put(
            id="nt",
            chunk_kind="figure",
            text="Fig 1. …",
            image=bad_b64,
            origin="original",
            mime="image/svg+xml",
        )
    assert "image=" in str(ei.value.next)


def test_search_tags_filter_and_regex_refusal(draft: DraftHandler, hub: Hub) -> None:
    """gr648738: ``tags=`` is a declared search param, not a BadInput."""
    from precis.store.types import Tag

    for slug in ("tagged", "plain"):
        draft.put(id=slug, title=slug.title(), project=_proj(hub))
        draft.put(
            id=slug,
            chunk_kind="paragraph",
            text="zeolite selectivity",
            at={"last": True},
        )
    ref = hub.live_store.get_ref(kind="draft", id="tagged")
    assert ref is not None
    hub.live_store.add_tag(ref.id, Tag.open("project:nox"), set_by="user")

    out = draft.search(q="zeolite selectivity", mode="lexical", tags=["project:nox"])
    assert "zeolite" in out.body
    assert "Plain" not in out.body
    with pytest.raises(BadInput):
        draft.search(q="zeolite", mode="regex", tags=["project:nox"])


def test_put_logs_phase_timings(
    draft: DraftHandler, hub: Hub, caplog: pytest.LogCaptureFixture
) -> None:
    """gr676929 slice 1: each chunk put logs one ``draft.put phases``
    record carrying the four phase timings plus the number of chunks the
    put added (``added_chunks``; td700938 replaced the whole-draft
    ``draft_chunks`` count, a post-commit DB read, with it), so a slow put
    attributes to a phase from server logs alone."""
    import logging

    draft.put(id="nt", title="T", project=_proj(hub))
    with caplog.at_level(logging.INFO, logger="precis.handlers.draft"):
        draft.put(id="nt", chunk_kind="paragraph", text="a plain paragraph")

    recs = [r for r in caplog.records if "draft.put phases" in r.getMessage()]
    assert len(recs) == 1
    msg = recs[0].getMessage()
    for key in (
        "dangling_refs=",
        "add_chunks=",
        "sync_draft_links=",
        "attribute_touch=",
        "added_chunks=1",
        "slug=nt",
    ):
        assert key in msg


@pytest.mark.parametrize(
    "bad",
    [
        "a bare string",
        {"text": "ok", "bogus": 1},
        42,
        {"chunk_kind": "paragraph"},
    ],
)
def test_put_chunks_rejects_malformed_entries(
    draft: DraftHandler, hub: Hub, bad: Any
) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    with pytest.raises(BadInput) as ei:
        draft.put(id="nt", chunks=[{"text": "fine"}, bad])
    assert "chunks[1]" in ei.value.cause
    for whole in ([], [{"text": "x"}] * 51):
        with pytest.raises(BadInput):
            draft.put(id="nt", chunks=whole)


def test_put_chunks_schema_keeps_raw_entries() -> None:
    from mcp.server.fastmcp.utilities.func_metadata import func_metadata

    from precis.tools import put

    schema = func_metadata(put, structured_output=False)
    entries = [{"text": "valid"}, "a bare string", 42]
    model = schema.arg_model.model_validate(
        {"kind": "draft", "id": "nt", "chunks": entries}
    )
    assert model.model_dump()["chunks"] == entries


def test_put_chunks_refuses_combinations(draft: DraftHandler, hub: Hub) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    anchor = _dc(draft.put(id="nt", chunk_kind="paragraph", text="seed").body)
    entries = [{"text": "x"}]
    with pytest.raises(BadInput):
        draft.put(id="nt", chunks=entries, terms=["t"])
    with pytest.raises(BadInput):
        draft.put(id="nt", chunks=entries, copy_of="nt")
    with pytest.raises(BadInput):
        draft.put(id=anchor, chunks=entries)


def test_put_chunks_batch_is_atomic(
    draft: DraftHandler, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    before = len(_order(hub, "nt"))
    good: list[dict[str, Any]] = [
        {"text": "first para\n\nsecond block of the same entry"},
        {"text": "A heading", "chunk_kind": "heading", "meta": {"level": 2}},
        {"text": "- one\n- two", "chunk_kind": "ulist"},
    ]
    with pytest.raises(BadInput) as ei:
        draft.put(
            id="nt",
            chunks=[*good, {"text": "bad", "chunk_kind": "no-such-kind"}],
        )
    assert "chunks[3]" in ei.value.cause
    assert len(_order(hub, "nt")) == before

    calls: list[Any] = []
    orig = draft.sync_draft_links

    def spy(*a: Any, **kw: Any) -> Any:
        calls.append((a, kw))
        return orig(*a, **kw)

    monkeypatch.setattr(draft, "sync_draft_links", spy)
    body = draft.put(
        id="nt", chunks=[*good, {"text": "last para", "chunk_kind": "paragraph"}]
    ).body
    assert body.startswith("added 4 chunks to nt:")
    assert len(calls) == 1
    order = _order(hub, "nt")[before:]
    # an explicit ulist entry parses its bullets: a textless container plus
    # its two item children (gr684738), in place of the one raw-text chunk
    assert [c.text for c in order] == [
        "first para\n\nsecond block of the same entry",
        "A heading",
        "",
        "one",
        "two",
        "last para",
    ]
    assert [c.chunk_kind for c in order] == [
        "paragraph",
        "heading",
        "ulist",
        "item",
        "item",
        "paragraph",
    ]
    assert calls == [
        ((order[0].ref_id,), {"restamp_chunk_ids": {c.chunk_id for c in order}})
    ]
    assert len(re.findall(r"dc\d+ \(", body)) == 4


def test_put_chunks_placement(draft: DraftHandler, hub: Hub) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    foreign = _dc(draft.put(id="other", title="Other", project=_proj(hub)).body)
    seed = _dc(draft.put(id="nt", chunk_kind="paragraph", text="seed").body)
    for at in (
        {"into": foreign},
        {"before": foreign},
        {"after": foreign},
        {"before": None, "after": seed},
        {"after": None},
        {"into": 1},
        {"after": "dc0"},
    ):
        with pytest.raises(BadInput, match=r"chunks\[1\]"):
            draft.put(id="nt", chunks=[{"text": "first"}, {"text": "bad", "at": at}])
        assert [c.text for c in _order(hub, "nt")] == ["T", "seed"]

    draft.put(
        id="nt",
        at={"before": seed},
        chunks=[{"text": "before"}, {"text": "root", "at": {}}],
    )
    assert [c.text for c in _order(hub, "nt")] == ["T", "before", "seed", "root"]


def test_put_chunks_resolves_earlier_entry(draft: DraftHandler, hub: Hub) -> None:
    """One batch, one transaction: a later entry's ``at`` may anchor to a
    chunk an earlier entry just minted — the heading's ``dc<N>`` is the
    next ``chunk_id`` the batch allocates."""
    draft.put(id="nt", title="T", project=_proj(hub))
    heading_dc = f"dc{_order(hub, 'nt')[-1].chunk_id + 1}"
    draft.put(
        id="nt",
        chunks=[
            {"text": "Section", "chunk_kind": "heading", "meta": {"level": 2}},
            {"text": "Child", "at": {"into": heading_dc}},
        ],
    )
    _, heading, child = _order(hub, "nt")
    assert heading.dc == heading_dc
    assert child.parent_chunk_id == heading.chunk_id


def test_put_chunks_accepts_tables_and_figures(draft: DraftHandler, hub: Hub) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    body = draft.put(
        id="nt",
        chunks=[
            {"chunk_kind": "table", "text": "| Count |\n| --- |\n| 2 |"},
            {"chunk_kind": "figure", "text": "Caption"},
        ],
    ).body
    _, table, figure = _order(hub, "nt")
    assert table.meta["table"]["rows"] == [[2]]
    assert figure.text == "Caption"
    assert body.splitlines() == [
        "added 2 chunks to nt:",
        f"{table.dc} (table)",
        f"{figure.dc} (figure)",
    ]
