"""Draft figures — image blobs in the DB + provenance meta."""

from __future__ import annotations

import base64

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers.draft import DraftHandler, _sniff_mime
from precis.store.store import Store

# A real 1×1 PNG, so the Pillow dimension probe (best-effort) has something
# valid to parse on hosts that have it.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAA"
    + ("C0lEQVR42mNk+M9QDwAD" + "hgGAWjR9awAAAABJRU5E" + "rkJggg==")
)
_PNG_B64 = base64.b64encode(_PNG).decode()

_PERM = {
    "publisher": "Springer Nature",
    "permission_id": "SNCSC-2026-0451",
    "status": "granted",
    "source_paper": "smith19",
}


# ── store ops ────────────────────────────────────────────────────────


def _draft(store: Store):
    proj = store.insert_ref(kind="todo", slug=None, title="Proj").id
    return store.drafts.create_draft(name="nt", title="T", project_ref_id=proj)


def test_add_figure_stores_blob_and_meta(store: Store) -> None:
    ref, title = _draft(store)
    fig = store.drafts.add_figure(
        ref_id=ref.id,
        caption="Fig 1. A widget.",
        origin="original",
        image=_PNG,
        mime="image/png",
        at={"after": title.handle},
    )
    assert fig.chunk_kind == "figure"
    assert fig.text == "Fig 1. A widget."  # caption is the face, not split
    assert fig.meta["figure"]["origin"] == "original"

    # bytes round-trip with their mime
    blob = store.drafts.get_chunk_blob(fig.handle)
    assert blob is not None
    data, mime = blob
    assert data == _PNG and mime == "image/png"

    # appears in reading order carrying its meta
    order = store.drafts.reading_order(ref.id)
    assert order[-1].handle == fig.handle
    assert order[-1].meta["figure"]["origin"] == "original"


def test_add_figure_keeps_permission_in_meta(store: Store) -> None:
    ref, title = _draft(store)
    fig = store.drafts.add_figure(
        ref_id=ref.id,
        caption="Fig 2. Borrowed.",
        origin="third_party",
        image=_PNG,
        mime="image/png",
        at={"after": title.handle},
        figure_meta={"permission": _PERM},
    )
    got = store.drafts.get_draft_chunk(fig.handle)
    assert got is not None
    assert got.meta["figure"]["origin"] == "third_party"
    assert got.meta["figure"]["permission"]["permission_id"] == "SNCSC-2026-0451"


def test_get_chunk_blob_none_for_text_chunk(store: Store) -> None:
    _ref, title = _draft(store)
    assert store.drafts.get_chunk_blob(title.handle) is None


def test_get_chunk_blob_legacy_and_shadowing_handles(store: Store) -> None:
    """gr693825 follow-up: a figure URL carrying the retired opaque anchor
    still serves through the kept ``chunks.handle`` column — including a
    mint that collides with the decimal grammar (``dc<digits>``,
    gr582947): pk lookup misses, the ``is_handle`` fallback lands it."""
    ref, title = _draft(store)
    fig = store.drafts.add_figure(
        ref_id=ref.id,
        caption="legacy",
        origin="original",
        image=_PNG,
        mime="image/png",
        at={"after": title.handle},
    )
    with store.pool.connection() as conn:
        # the pre-retirement opaque anchor forms (new mints store NULL)
        conn.execute(
            "UPDATE chunks SET handle = %s WHERE chunk_id = %s",
            ("5BL5xQ", fig.chunk_id),
        )
    assert store.drafts.get_chunk_blob("5BL5xQ") == (_PNG, "image/png")
    assert store.drafts.get_chunk_blob("¶5BL5xQ") == (_PNG, "image/png")

    # a mint shaped like the decimal grammar whose decimal target is
    # absent still resolves through the handle column (handle-shaped ⇒
    # ``dc`` + 4 digits, 0 excluded from the base-58 alphabet)
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT n FROM generate_series(1111, 9999) n"
            " WHERE n::text !~ '0'"
            "   AND NOT EXISTS (SELECT 1 FROM chunks WHERE chunk_id = n)"
            " LIMIT 1"
        ).fetchone()
        assert row is not None
        shadow = f"dc{int(row[0])}"
        conn.execute(
            "UPDATE chunks SET handle = %s WHERE chunk_id = %s",
            (shadow, fig.chunk_id),
        )
    assert store.drafts.get_chunk_blob(shadow) == (_PNG, "image/png")
    foreign = store.insert_ref(kind="paper", slug="foreign-shadow", title="Foreign").id
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO chunks (chunk_id, ref_id, set_by, ord, chunk_kind, text)"
            " VALUES (%s, %s, 'agent', 0, 'paragraph', 'foreign prose')",
            (int(shadow[2:]), foreign),
        )
    assert store.drafts.get_chunk_blob(shadow) == (_PNG, "image/png")
    # decimal-first precedence is untouched: the real dc<N> address wins
    assert store.drafts.get_chunk_blob(fig.dc) == (_PNG, "image/png")


def test_get_chunk_blob_live_chunk_blocks_opaque_fallback(store: Store) -> None:
    """A ``dc<N>`` naming a LIVE chunk with no blob returns ``None`` — the
    decimal address claims the token, so the read never falls through to
    an unrelated legacy figure whose opaque mint happens to read
    ``dc<N>`` (gr693825 review)."""
    ref, title = _draft(store)
    fig = store.drafts.add_figure(
        ref_id=ref.id,
        caption="shadowed mint",
        origin="original",
        image=_PNG,
        mime="image/png",
        at={"after": title.handle},
    )
    with store.pool.connection() as conn:
        # a live text chunk whose decimal address is handle-shaped
        # (``dc`` + 4 digits, 0 excluded from base-58): the figure's
        # opaque mint reads exactly that address
        row = conn.execute(
            "SELECT n FROM generate_series(1111, 9999) n"
            " WHERE n::text !~ '0'"
            "   AND NOT EXISTS (SELECT 1 FROM chunks WHERE chunk_id = n)"
            " LIMIT 1"
        ).fetchone()
        assert row is not None
        n = int(row[0])
        conn.execute(
            "INSERT INTO chunks (chunk_id, ref_id, set_by, ord, chunk_kind, text)"
            " VALUES (%s, %s, 'agent', 90, 'paragraph', 'plain prose')",
            (n, ref.id),
        )
        conn.execute(
            "UPDATE chunks SET handle = %s WHERE chunk_id = %s",
            (f"dc{n}", fig.chunk_id),
        )
    assert store.drafts.get_chunk_blob(f"dc{n}") is None
    # the figure's own dc address still serves its image
    assert store.drafts.get_chunk_blob(fig.dc) == (_PNG, "image/png")


def test_blob_row_count_and_size(store: Store) -> None:
    ref, title = _draft(store)
    fig = store.drafts.add_figure(
        ref_id=ref.id,
        caption="c",
        origin="original",
        image=_PNG,
        mime="image/png",
        at={"after": title.handle},
    )
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT size_bytes, mime FROM chunk_blobs WHERE chunk_id = %s",
            (fig.chunk_id,),
        ).fetchone()
    assert row == (len(_PNG), "image/png")


# ── clearance gate ─────────────────────────────────────


def test_figure_status_rules() -> None:
    from precis.utils.figure_clearance import figure_status

    assert figure_status({"origin": "original"})[0] is True
    assert figure_status({"origin": "own_graph"})[0] is True
    assert figure_status(
        {"origin": "third_party", "permission": {"status": "granted"}}
    )[0]
    # not granted → uncleared
    assert not figure_status(
        {"origin": "third_party", "permission": {"status": "requested"}}
    )[0]
    # granted but expired → uncleared
    cleared, reason = figure_status(
        {
            "origin": "third_party",
            "permission": {"status": "granted", "expires_at": "2000-01-01"},
        }
    )
    assert not cleared and "expired" in reason
    # granted, future expiry → cleared
    assert figure_status(
        {
            "origin": "third_party",
            "permission": {"status": "granted", "expires_at": "2999-01-01"},
        }
    )[0]


def test_draft_figure_clearance_rollup(store: Store) -> None:
    from precis.utils.figure_clearance import draft_figure_clearance

    ref, title = _draft(store)
    store.drafts.add_figure(
        ref_id=ref.id,
        caption="ours",
        origin="original",
        image=_PNG,
        mime="image/png",
        at={"after": title.handle},
    )
    store.drafts.add_figure(
        ref_id=ref.id,
        caption="borrowed, not granted",
        origin="third_party",
        image=_PNG,
        mime="image/png",
        at={"after": title.handle},
        figure_meta={"permission": {"status": "requested"}},
    )
    summary = draft_figure_clearance(store, ref.id)
    assert summary.total == 2
    assert len(summary.uncleared) == 1
    assert summary.uncleared[0].origin == "third_party"
    assert summary.all_clear is False


# ── set_figure_provenance (edit) ─────────────────────────────────────


def _events(store: Store, chunk_id: int) -> list[str]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT event_kind FROM chunk_events WHERE chunk_id=%s ORDER BY event_id",
            (chunk_id,),
        ).fetchall()
    return [r[0] for r in rows]


def test_set_figure_provenance_updates_meta_and_logs(store: Store) -> None:
    ref, title = _draft(store)
    fig = store.drafts.add_figure(
        ref_id=ref.id,
        caption="c",
        origin="original",
        image=_PNG,
        mime="image/png",
        at={"after": title.handle},
    )
    upd = store.drafts.set_figure_provenance(
        fig.handle, origin="third_party", permission=_PERM
    )
    assert upd is not None
    assert upd.meta["figure"]["origin"] == "third_party"
    assert upd.meta["figure"]["permission"]["permission_id"] == "SNCSC-2026-0451"
    # bytes untouched, history shows the edit
    blob = store.drafts.get_chunk_blob(fig.handle)
    assert blob is not None
    assert blob[0] == _PNG
    assert _events(store, fig.chunk_id) == ["created", "edited"]


def test_set_figure_provenance_rejects_non_figure(store: Store) -> None:
    _ref, title = _draft(store)  # title is a heading, not a figure
    from precis.errors import BadInput

    with pytest.raises(BadInput, match="not a figure"):
        store.drafts.set_figure_provenance(title.handle, permission=_PERM)


# ── handler put path ─────────────────────────────────────────────────


@pytest.fixture
def draft(hub: Hub) -> DraftHandler:
    return DraftHandler(hub=hub)


def _proj(hub: Hub) -> int:
    return hub.live_store.insert_ref(kind="todo", slug=None, title="P").id


def _figures(hub: Hub, slug: str) -> list:
    ref = hub.live_store.get_ref(kind="draft", id=slug)
    assert ref is not None
    return [
        c
        for c in hub.live_store.drafts.reading_order(ref.id)
        if c.chunk_kind == "figure"
    ]


def test_put_figure_original(draft: DraftHandler, hub: Hub) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    r = draft.put(
        id="nt", chunk_kind="figure", text="Fig 1.", image=_PNG_B64, origin="original"
    )
    assert "added figure" in r.body and "[original]" in r.body
    figs = _figures(hub, "nt")
    assert len(figs) == 1 and figs[0].meta["figure"]["origin"] == "original"
    blob = hub.live_store.drafts.get_chunk_blob(figs[0].handle)
    assert blob is not None
    assert blob[0] == _PNG


def test_put_figure_bad_origin(draft: DraftHandler, hub: Hub) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    with pytest.raises(BadInput, match="origin="):
        draft.put(
            id="nt", chunk_kind="figure", text="c", image=_PNG_B64, origin="bogus"
        )


def test_put_figure_caption_required(draft: DraftHandler, hub: Hub) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    with pytest.raises(BadInput, match="caption"):
        draft.put(
            id="nt", chunk_kind="figure", text="  ", image=_PNG_B64, origin="original"
        )


def test_put_figure_bad_base64(draft: DraftHandler, hub: Hub) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    with pytest.raises(BadInput, match="base64"):
        draft.put(
            id="nt", chunk_kind="figure", text="c", image="not!!b64", origin="original"
        )


def test_third_party_requires_permission(draft: DraftHandler, hub: Hub) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    with pytest.raises(BadInput, match="permission"):
        draft.put(
            id="nt",
            chunk_kind="figure",
            text="c",
            image=_PNG_B64,
            origin="third_party",
        )
    # with the paper-trail → stored in meta
    draft.put(
        id="nt",
        chunk_kind="figure",
        text="c",
        image=_PNG_B64,
        origin="third_party",
        permission=_PERM,
    )
    fig = _figures(hub, "nt")[0]
    assert fig.meta["figure"]["permission"]["status"] == "granted"


def test_mime_sniffed_when_omitted(draft: DraftHandler, hub: Hub) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    draft.put(id="nt", chunk_kind="figure", text="c", image=_PNG_B64, origin="original")
    fig = _figures(hub, "nt")[0]
    blob = hub.live_store.drafts.get_chunk_blob(fig.handle)
    assert blob is not None
    _data, mime = blob
    assert mime == "image/png"


def test_edit_permission_via_handler(draft: DraftHandler, hub: Hub) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    draft.put(id="nt", chunk_kind="figure", text="c", image=_PNG_B64, origin="original")
    fig = _figures(hub, "nt")[0]
    r = draft.edit(id=f"{fig.handle}", origin="third_party", permission=_PERM)
    assert "updated figure provenance" in r.body
    upd = hub.live_store.drafts.get_draft_chunk(fig.handle)
    assert upd is not None
    assert upd.meta["figure"]["origin"] == "third_party"
    assert upd.meta["figure"]["permission"]["permission_id"] == "SNCSC-2026-0451"


def test_edit_bad_origin_rejected(draft: DraftHandler, hub: Hub) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    draft.put(id="nt", chunk_kind="figure", text="c", image=_PNG_B64, origin="original")
    fig = _figures(hub, "nt")[0]
    with pytest.raises(BadInput, match="origin="):
        draft.edit(id=f"{fig.handle}", origin="bogus")


# ── blob-SVG figures (the figure medium axis — sniff + sanitize at rest) ─────────────

_SVG_HOSTILE = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
    "<script>alert(1)</script>"
    '<rect width="10" height="10" onload="steal()"/></svg>'
)
_SVG_HOSTILE_B64 = base64.b64encode(_SVG_HOSTILE.encode()).decode()


def test_sniff_mime_detects_svg() -> None:
    assert _sniff_mime(b"<svg xmlns='...'><rect/></svg>") == "image/svg+xml"
    assert _sniff_mime(b"<?xml version='1.0'?>\n<svg><rect/></svg>") == "image/svg+xml"
    assert _sniff_mime(b"\x89PNG\r\n\x1a\n") == "image/png"
    assert _sniff_mime(b"just some text") == "application/octet-stream"


def test_put_svg_figure_sniffed_and_sanitized(draft: DraftHandler, hub: Hub) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    # no explicit mime → sniffed as SVG.
    draft.put(
        id="nt",
        chunk_kind="figure",
        text="Fig 1.",
        image=_SVG_HOSTILE_B64,
        origin="original",
    )
    fig = _figures(hub, "nt")[0]
    blob = hub.live_store.drafts.get_chunk_blob(fig.handle)
    assert blob is not None
    data, mime = blob
    assert mime == "image/svg+xml"
    text = data.decode()
    assert "<script" not in text.lower()  # active content stripped
    assert "onload" not in text.lower()
    assert "<rect" in text.lower()  # the drawing survives


def test_put_svg_figure_explicit_mime_still_sanitized(
    draft: DraftHandler, hub: Hub
) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    draft.put(
        id="nt",
        chunk_kind="figure",
        text="Fig.",
        image=_SVG_HOSTILE_B64,
        origin="original",
        mime="image/svg+xml; charset=utf-8",
    )
    fig = _figures(hub, "nt")[0]
    blob = hub.live_store.drafts.get_chunk_blob(fig.handle)
    assert blob is not None
    data, mime = blob
    assert mime == "image/svg+xml"  # charset param normalised off
    assert "<script" not in data.decode().lower()


def test_put_malformed_svg_rejected(draft: DraftHandler, hub: Hub) -> None:
    draft.put(id="nt", title="T", project=_proj(hub))
    broken = base64.b64encode(b"<svg><rect></svg>").decode()  # unclosed rect
    with pytest.raises(BadInput, match="SVG"):
        draft.put(
            id="nt", chunk_kind="figure", text="c", image=broken, origin="original"
        )
