"""Render orchestration: a computed `figure` chunk —
`meta.render` recipe + `plots`-linked data — rendered to a PNG in `chunk_blobs`.

The non-matplotlib cases prove the *wiring* (bundle → engine → blob → key) and
run anywhere; one gated case renders a real matplotlib chart end-to-end.
"""

from __future__ import annotations

import base64
from typing import Any

import pytest
from psycopg.types.json import Jsonb

from precis.dispatch import Hub
from precis.errors import BadInput, NotFound
from precis.handlers.draft import DraftHandler
from precis.render.figure import invalidation_key, render_figure_chunk


def _proj(hub: Hub) -> int:
    return hub.live_store.insert_ref(kind="todo", slug=None, title="P").id


def _ord(hub: Hub, chunk_id: int) -> int:
    with hub.live_store.pool.connection() as conn:
        row = conn.execute(
            "SELECT ord FROM chunks WHERE chunk_id = %s", (chunk_id,)
        ).fetchone()
    assert row is not None
    return int(row[0])


def _set_render(hub: Hub, chunk_id: int, src: str) -> None:
    """Stamp a figure's `meta.render` recipe (the handler `render=` surface
    isn't built yet — this is what it will write)."""
    with hub.live_store.pool.connection() as conn:
        conn.execute(
            "UPDATE chunks SET meta = meta || %s::jsonb WHERE chunk_id = %s",
            (
                Jsonb({"render": {"kind": "code", "lang": "python", "src": src}}),
                chunk_id,
            ),
        )
        conn.commit()


def _graph_figure(hub: Hub, src: str) -> tuple[int, int]:
    """A draft with a data (table) chunk and a figure that `plots` it,
    carrying the given render `src`. Returns (figure_chunk_id, draft_ref_id)."""
    d = DraftHandler(hub=hub)
    d.put(id="g", title="T", project=_proj(hub))
    ref = hub.live_store.get_ref(kind="draft", id="g")
    assert ref is not None
    d.put(
        id="g",
        chunk_kind="table",
        table={"header": ["x", "y"], "rows": [[1, 2], [3, 4]]},
        at={"last": True},
    )
    data_c = next(
        c
        for c in hub.live_store.drafts.reading_order(ref.id)
        if c.chunk_kind == "table"
    )
    fig = hub.live_store.drafts.add_figure(
        ref_id=ref.id,
        caption="Fig 1.",
        origin="own_graph",
        image=b"\x89PNG\r\n\x1a\nstub",  # deferred placeholder
        mime="image/png",
        at={"last": True},
    )
    hub.live_store.add_link(
        src_ref_id=ref.id,
        src_pos=_ord(hub, fig.chunk_id),
        dst_ref_id=ref.id,
        dst_pos=_ord(hub, data_c.chunk_id),
        relation="plots",
    )
    _set_render(hub, fig.chunk_id, src)
    return fig.chunk_id, ref.id


def test_render_writes_png_and_stamps_key(hub: Hub) -> None:
    # render code that proves the plotted data arrived, then writes a PNG
    src = (
        "t = data['tables'][0]\n"
        "assert t['rows'] == [[1, 2], [3, 4]], t\n"
        "open(out, 'wb').write(b'\\x89PNG\\r\\n\\x1a\\n' + bytes(len(t['rows'])))\n"
    )
    fig_id, _ref = _graph_figure(hub, src)
    fig = hub.live_store.drafts.get_draft_chunk(f"dc{fig_id}")
    assert fig is not None

    out = render_figure_chunk(hub.live_store, fig_id)
    assert out.ok, out.detail
    # the deferred stub was overwritten with the rendered bytes
    blob = hub.live_store.drafts.get_chunk_blob(fig.handle)
    assert blob is not None and blob[0].startswith(b"\x89PNG\r\n\x1a\n")
    assert blob[1] == "image/png"
    # invalidation key stamped at meta.render.cached_key
    meta = hub.live_store.drafts.draft_chunk_meta(fig.handle)
    assert meta["render"]["cached_key"] == out.cached_key
    assert out.cached_key is not None and len(out.cached_key) == 64


def test_render_failure_bubbles_reason(hub: Hub) -> None:
    fig_id, _ref = _graph_figure(hub, "raise ValueError('bad recipe')\n")
    out = render_figure_chunk(hub.live_store, fig_id)
    assert not out.ok
    assert out.error is not None and out.error.startswith("exit:")
    assert "bad recipe" in out.detail


def test_not_a_graph_is_reported(hub: Hub) -> None:
    # a plain uploaded image figure (no meta.render) is not renderable
    d = DraftHandler(hub=hub)
    d.put(id="g", title="T", project=_proj(hub))
    ref = hub.live_store.get_ref(kind="draft", id="g")
    assert ref is not None
    fig = hub.live_store.drafts.add_figure(
        ref_id=ref.id,
        caption="photo",
        origin="original",
        image=b"\x89PNG\r\n\x1a\nimg",
        mime="image/png",
        at={"last": True},
    )
    out = render_figure_chunk(hub.live_store, fig.chunk_id)
    assert not out.ok and out.error == "not-a-graph"


def test_invalidation_key_is_order_independent() -> None:
    assert invalidation_key(["a", "b"]) == invalidation_key(["b", "a"])
    assert invalidation_key(["a", "b"]) != invalidation_key(["a", "c"])


# ── the put surface: render=/plots= through the verbs ─────────────────


def test_put_graph_figure_creates_recipe_plots_and_deferred_image(hub: Hub) -> None:
    d = DraftHandler(hub=hub)
    d.put(id="g", title="T", project=_proj(hub))
    ref = hub.live_store.get_ref(kind="draft", id="g")
    assert ref is not None
    d.put(
        id="g",
        chunk_kind="table",
        table={"header": ["x", "y"], "rows": [[1, 2], [3, 4]]},
        at={"last": True},
    )
    data_c = next(
        c
        for c in hub.live_store.drafts.reading_order(ref.id)
        if c.chunk_kind == "table"
    )

    src = "open(out, 'wb').write(b'\\x89PNG\\r\\n\\x1a\\n' + bytes(len(data['tables'][0]['rows'])))\n"
    r = d.put(
        id="g",
        chunk_kind="figure",
        render=src,
        plots=[data_c.dc],
        text="Fig 1. y vs x.",
        at={"last": True},
    )
    assert "added graph figure dc" in r.body and "plots 1 data source" in r.body
    fig = next(
        c
        for c in hub.live_store.drafts.reading_order(ref.id)
        if c.chunk_kind == "figure"
    )
    meta = hub.live_store.drafts.draft_chunk_meta(fig.handle)
    # recipe stamped, origin own_graph, image deferred (placeholder present)
    assert meta["render"]["src"] == src
    assert meta["figure"]["origin"] == "own_graph"
    assert (
        hub.live_store.drafts.get_chunk_blob(fig.handle) is not None
    )  # placeholder seeded

    # the plots link the put created drives the render end-to-end
    out = render_figure_chunk(hub.live_store, fig.chunk_id)
    assert out.ok, out.detail
    blob = hub.live_store.drafts.get_chunk_blob(fig.handle)
    assert blob is not None and blob[0].startswith(b"\x89PNG\r\n\x1a\n")


def test_put_graph_figure_requires_render_plots_and_caption(hub: Hub) -> None:
    d = DraftHandler(hub=hub)
    d.put(id="g", title="T", project=_proj(hub))
    with pytest.raises(BadInput, match="requires render="):
        d.put(id="g", chunk_kind="figure", plots=["dc1"], text="c", at={"last": True})
    with pytest.raises(BadInput, match=r"requires plots="):
        d.put(id="g", chunk_kind="figure", render="x=1", text="c", at={"last": True})
    with pytest.raises(BadInput, match="requires text="):
        d.put(
            id="g", chunk_kind="figure", render="x=1", plots=["dc1"], at={"last": True}
        )


# ── the edit surface: render=/plots= rewrite the recipe in place ──────
# (gr592839 — the edit used to refuse outright, forcing a delete/re-put
# that lost the dc<id> handle and every prose cross-ref into it)


def test_edit_graph_figure_render_recipe_keeps_handle(hub: Hub) -> None:
    """``edit(id=dc<fig>, render=…)`` rewrites ``meta.render`` on the live
    chunk — the stamped ``cached_key`` drops, ``render_pending`` re-arms,
    and the next render pass re-rasterises under the new code."""
    fig_id, _ref_id = _graph_figure(
        hub, "open(out, 'wb').write(b'\\x89PNG\\r\\n\\x1a\\n' + b'1')"
    )
    fig = hub.live_store.drafts.get_draft_chunk(f"dc{fig_id}")
    assert fig is not None
    out = render_figure_chunk(hub.live_store, fig_id)
    assert out.ok, out.detail  # cached_key stamped

    d = DraftHandler(hub=hub)
    src2 = "open(out, 'wb').write(b'\\x89PNG\\r\\n\\x1a\\n' + b'22')"
    r = d.edit(id=fig.dc, render=src2)
    assert "updated graph figure" in r.body and str(fig.dc) in r.body

    meta = hub.live_store.drafts.draft_chunk_meta(fig.handle)
    assert meta["render"]["src"] == src2
    assert meta["render"]["kind"] == "code"
    assert meta["figure"]["render_pending"] is True
    assert "cached_key" not in meta["render"]
    assert meta["figure"]["origin"] == "own_graph"

    again = hub.live_store.drafts.get_draft_chunk(fig.dc)
    assert again is not None and again.chunk_id == fig_id
    out2 = render_figure_chunk(hub.live_store, fig_id)
    assert out2.ok, out2.detail
    assert out2.cached_key != out.cached_key


def test_edit_figure_plots_replaces_edges_wholesale(hub: Hub) -> None:
    """``plots=`` replaces the figure's data edge set rather than
    appending — the render pass then sees only the new table."""
    fig_id, ref_id = _graph_figure(hub, "x = 1")
    drafts = hub.live_store.drafts
    fig = drafts.get_draft_chunk(f"dc{fig_id}")
    assert fig is not None
    d = DraftHandler(hub=hub)
    d.put(
        id="g",
        chunk_kind="table",
        table={"header": ["a", "b"], "rows": [[5, 6]]},
        at={"last": True},
    )
    tables = [c for c in drafts.reading_order(ref_id) if c.chunk_kind == "table"]
    assert len(tables) == 2

    r = d.edit(id=fig.dc, plots=[tables[1].dc])
    assert "plots 1 data source" in r.body

    with hub.live_store.pool.connection() as conn:
        dsts = {
            int(row[0])
            for row in conn.execute(
                "SELECT dst_chunk_id FROM links "
                "WHERE src_chunk_id = %s AND relation = 'plots'",
                (fig_id,),
            ).fetchall()
        }
    assert dsts == {tables[1].chunk_id}
    bundle = drafts.figure_render_bundle(fig_id)
    assert bundle is not None and len(bundle["tables"]) == 1
    assert bundle["tables"][0]["rows"] == [[5, 6]]
    # render_pending re-armed even though the recipe itself is unchanged
    meta = drafts.draft_chunk_meta(fig.handle)
    assert meta["figure"]["render_pending"] is True


def test_edit_figure_recipe_refusals(hub: Hub) -> None:
    """The recipe args refuse loudly: off a figure chunk, an empty
    render=, view= mixed with render=, and a recipe arg combined with a
    text edit (the caption rewrites separately)."""
    fig_id, ref_id = _graph_figure(hub, "x = 1")
    drafts = hub.live_store.drafts
    fig = drafts.get_draft_chunk(f"dc{fig_id}")
    assert fig is not None
    d = DraftHandler(hub=hub)
    d.put(id="g", chunk_kind="paragraph", text="plain prose", at={"last": True})
    para = next(c for c in drafts.reading_order(ref_id) if c.chunk_kind == "paragraph")
    with pytest.raises(BadInput, match="is a paragraph"):
        d.edit(id=para.dc, render="x = 1")
    with pytest.raises(BadInput, match="non-empty"):
        d.edit(id=fig.dc, render="   ")
    with pytest.raises(BadInput, match="doesn't combine"):
        d.edit(id=fig.dc, view={"source": "structure:x"}, render="x = 1")
    with pytest.raises(BadInput, match="caption separately"):
        d.edit(id=fig.dc, render="x = 1", text="new caption")


def test_edit_figure_rejected_plots_edit_preserves_state(hub: Hub) -> None:
    """A ``plots=`` target that fails validation leaves the figure
    untouched — recipe src, figure meta, the live ``plots`` edges and
    the event log — even when ``render=`` rode along (td593639: the
    recipe used to commit before the targets resolved, so the refusal
    surfaced *after* the rewrite)."""
    fig_id, _ref_id = _graph_figure(hub, "x = 1")
    drafts = hub.live_store.drafts
    fig = drafts.get_draft_chunk(f"dc{fig_id}")
    assert fig is not None
    before_meta = drafts.draft_chunk_meta(fig.handle)

    def _state() -> tuple[set[int], int]:
        with hub.live_store.pool.connection() as conn:
            dsts = {
                int(row[0])
                for row in conn.execute(
                    "SELECT dst_chunk_id FROM links "
                    "WHERE src_chunk_id = %s AND relation = 'plots'",
                    (fig_id,),
                ).fetchall()
            }
            events = conn.execute(
                "SELECT count(*) FROM chunk_events WHERE chunk_id = %s",
                (fig_id,),
            ).fetchone()
        assert events is not None
        return dsts, int(events[0])

    before_edges, before_events = _state()

    d = DraftHandler(hub=hub)
    # missing target — render= rides along, so the old order would have
    # committed the new recipe before the refusal
    with pytest.raises(NotFound, match="plots target"):
        d.edit(id=fig.dc, render="y = 2", plots=["dc999999999"])
    # cross-draft target
    d.put(id="h", title="O", project=_proj(hub))
    d.put(
        id="h",
        chunk_kind="table",
        table={"header": ["a"], "rows": [[9]]},
        at={"last": True},
    )
    other_ref = hub.live_store.get_ref(kind="draft", id="h")
    assert other_ref is not None
    other_table = next(
        c for c in drafts.reading_order(other_ref.id) if c.chunk_kind == "table"
    )
    with pytest.raises(BadInput, match="not a chunk in draft"):
        d.edit(id=fig.dc, render="y = 2", plots=[other_table.dc])

    # neither refusal touched the figure: meta, plots edges, event log
    assert drafts.draft_chunk_meta(fig.handle) == before_meta
    assert _state() == (before_edges, before_events)


def test_edit_figure_recipe_requires_a_graph_to_target(hub: Hub) -> None:
    """``plots=`` alone on a figure with no render recipe, and ``render=``
    alone with no plotted data, both refuse — the put-side requirements
    carried over to the edit path."""
    d = DraftHandler(hub=hub)
    d.put(id="g", title="T", project=_proj(hub))
    ref = hub.live_store.get_ref(kind="draft", id="g")
    assert ref is not None
    d.put(
        id="g",
        chunk_kind="table",
        table={"header": ["a", "b"], "rows": [[1, 2]]},
        at={"last": True},
    )
    data_c = next(
        c
        for c in hub.live_store.drafts.reading_order(ref.id)
        if c.chunk_kind == "table"
    )
    fig = hub.live_store.drafts.add_figure(
        ref_id=ref.id,
        caption="photo",
        origin="original",
        image=b"\x89PNG\r\n\x1a\nimg",
        mime="image/png",
        at={"last": True},
    )
    with pytest.raises(BadInput, match="no render recipe"):
        d.edit(id=fig.dc, plots=[data_c.dc])
    with pytest.raises(BadInput, match="requires plots"):
        d.edit(id=fig.dc, render="x = 1")
    # render= + plots= together DO convert the image figure into a graph
    r = d.edit(id=fig.dc, render="x = 1", plots=[data_c.dc])
    assert "updated graph figure" in r.body
    meta = hub.live_store.drafts.draft_chunk_meta(fig.handle)
    assert meta["render"]["kind"] == "code"
    assert meta["figure"]["origin"] == "own_graph"


def test_real_matplotlib_render(hub: Hub) -> None:
    import subprocess
    import sys

    have = subprocess.run(
        [sys.executable, "-c", "import matplotlib"], capture_output=True
    )
    if have.returncode != 0:
        pytest.skip("matplotlib not installed (the [plot] extra)")

    src = (
        "import matplotlib.pyplot as plt\n"
        "t = data['tables'][0]\n"
        "xs = [r[0] for r in t['rows']]\n"
        "ys = [r[1] for r in t['rows']]\n"
        "plt.plot(xs, ys)  # harness auto-saves to out\n"
    )
    fig_id, _ref = _graph_figure(hub, src)
    out = render_figure_chunk(hub.live_store, fig_id)
    assert out.ok, out.detail
    fig = hub.live_store.drafts.get_draft_chunk(f"dc{fig_id}")
    assert fig is not None
    blob = hub.live_store.drafts.get_chunk_blob(fig.handle)
    assert blob is not None and blob[0].startswith(b"\x89PNG\r\n\x1a\n")
    assert len(blob[0]) > 1000  # a real chart, not the stub


# ── the get surface: view='render' executes the check now (gr592765) ──
# Before this, a pending figure rendered only inside a whole draft_export
# job (or the reader's blob route), so a broken recipe surfaced late.


def _put_graph_figure(hub: Hub, slug: str, src: str, table_dc: str) -> Any:
    """A render-pending graph figure through the real put path (plots
    edge + ``meta.figure.render_pending`` + placeholder blob). Returns the
    LAST figure in reading order, so callers can add several."""
    DraftHandler(hub=hub).put(
        id=slug,
        chunk_kind="figure",
        render=src,
        plots=[table_dc],
        text="y vs x.",
        at={"last": True},
    )
    ref = hub.live_store.get_ref(kind="draft", id=slug)
    assert ref is not None
    return next(
        c
        for c in reversed(hub.live_store.drafts.reading_order(ref.id))
        if c.chunk_kind == "figure"
    )


def _draft_with_table(hub: Hub, slug: str = "g") -> Any:
    """A draft holding one table chunk; returns ``(ref, table chunk)``."""
    d = DraftHandler(hub=hub)
    d.put(id=slug, title="T", project=_proj(hub))
    d.put(
        id=slug,
        chunk_kind="table",
        table={"header": ["x", "y"], "rows": [[1, 2], [3, 4]]},
        at={"last": True},
    )
    ref = hub.live_store.get_ref(kind="draft", id=slug)
    assert ref is not None
    table = next(
        c
        for c in hub.live_store.drafts.reading_order(ref.id)
        if c.chunk_kind == "table"
    )
    return ref, table


def test_render_view_executes_and_writes_the_png(hub: Hub) -> None:
    ref, table = _draft_with_table(hub)
    fig = _put_graph_figure(
        hub,
        ref.slug,
        "open(out, 'wb').write(b'\\x89PNG\\r\\n\\x1a\\n' + b'ok')",
        table.dc,
    )
    r = DraftHandler(hub=hub).get(id=fig.dc, view="render")
    assert fig.dc in r.body and "render ok" in r.body and "chunk_blobs" in r.body
    # td594437 — the rendered PNG is delivered back, not just reported
    assert len(r.images) == 1
    assert r.images[0].data == b"\x89PNG\r\n\x1a\n" + b"ok"
    assert r.images[0].mime == "image/png"
    meta = hub.live_store.drafts.draft_chunk_meta(fig.handle)
    assert "render_pending" not in meta["figure"]  # cleared
    assert meta["render"]["cached_key"]
    blob = hub.live_store.drafts.get_chunk_blob(fig.handle)
    assert blob is not None and blob[0] == b"\x89PNG\r\n\x1a\n" + b"ok"


def test_render_view_returns_the_sandbox_traceback(hub: Hub) -> None:
    ref, table = _draft_with_table(hub)
    fig = _put_graph_figure(hub, ref.slug, "raise ValueError('bad recipe')\n", table.dc)
    r = DraftHandler(hub=hub).get(id=fig.dc, view="render")
    assert "render failed (exit:" in r.body
    assert "ValueError: bad recipe" in r.body  # the child's stderr
    assert 'create {"path": "draft/edit"' in r.body  # the fix pointer
    assert r.images == ()  # no image rides a failure
    # still render-pending: the figure stays retryable, as on export
    meta = hub.live_store.drafts.draft_chunk_meta(fig.handle)
    assert meta["figure"]["render_pending"] is True


def test_render_view_refuses_a_non_figure_chunk(hub: Hub) -> None:
    _ref, table = _draft_with_table(hub)
    with pytest.raises(BadInput, match="figure"):
        DraftHandler(hub=hub).get(id=table.dc, view="render")


def test_render_view_on_an_uploaded_image_reports_no_recipe(hub: Hub) -> None:
    ref, _table = _draft_with_table(hub)
    fig = hub.live_store.drafts.add_figure(
        ref_id=ref.id,
        caption="photo",
        origin="original",
        image=b"\x89PNG\r\n\x1a\nimg",
        mime="image/png",
        at={"last": True},
    )
    r = DraftHandler(hub=hub).get(id=fig.dc, view="render")
    assert fig.dc in r.body and "no render recipe" in r.body
    # the stored image still comes back — the figure's served picture
    assert len(r.images) == 1
    assert r.images[0].data == b"\x89PNG\r\n\x1a\nimg"


def test_draft_render_view_checks_every_figure(hub: Hub) -> None:
    ref, table = _draft_with_table(hub)
    good = _put_graph_figure(
        hub,
        ref.slug,
        "open(out, 'wb').write(b'\\x89PNG\\r\\n\\x1a\\n' + b'ok')",
        table.dc,
    )
    bad = _put_graph_figure(hub, ref.slug, "raise ValueError('broken')\n", table.dc)
    img = hub.live_store.drafts.add_figure(
        ref_id=ref.id,
        caption="img",
        origin="original",
        image=b"\x89PNG\r\n\x1a\ni",
        mime="image/png",
        at={"last": True},
    )
    d = DraftHandler(hub=hub)
    r = d.get(id=ref.slug, view="render")
    assert "figure render check" in r.body
    assert f"{good.dc}  rendered now" in r.body
    assert f"{bad.dc}  FAILED — graph render failed" in r.body
    assert "broken" in r.body  # the stderr tail rides the failure line
    assert f"{img.dc}  skipped" in r.body
    assert "1 rendered now, 0 fresh, 1 uploaded image(s), 1 failed" in r.body
    # the draft-level sweep is a checklist report — no image payloads;
    # the per-figure dc<id> view is the one that delivers the PNG
    assert r.images == ()

    # second pass: the good figure is fresh, the failure still reported
    r2 = d.get(id=ref.slug, view="render")
    assert f"{good.dc}  fresh" in r2.body
    assert f"{bad.dc}  FAILED" in r2.body


def test_hygiene_flags_figures_not_export_ready(hub: Hub) -> None:
    ref, table = _draft_with_table(hub)
    fig = _put_graph_figure(
        hub,
        ref.slug,
        "open(out, 'wb').write(b'\\x89PNG\\r\\n\\x1a\\n' + b'x')",
        table.dc,
    )
    d = DraftHandler(hub=hub)
    r = d.get(id=ref.slug, view="hygiene")
    assert f"{fig.dc} (render pending)" in r.body
    assert '"view": "render"' in r.body
    # after the render check runs it, the figure drops out of the list
    d.get(id=fig.dc, view="render")
    r2 = d.get(id=ref.slug, view="hygiene")
    assert fig.dc not in r2.body


def test_render_view_delivers_the_png_on_the_mcp_wire(
    hub: Hub, runtime_with_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """td594437 — end to end through the tool surface: a successful
    ``view='render'`` returns a ``CallToolResult`` whose content carries
    the rendered PNG as an ``ImageContent`` block next to the text
    report, so a vision-capable caller actually receives the picture."""
    from precis.tools import core as tools_core

    ref, table = _draft_with_table(hub)
    fig = _put_graph_figure(
        hub,
        ref.slug,
        "open(out, 'wb').write(b'\\x89PNG\\r\\n\\x1a\\n' + b'ok')",
        table.dc,
    )
    monkeypatch.setattr(tools_core, "_runtime", runtime_with_store)
    out: Any = tools_core.get(kind="draft", id=fig.dc, view="render")
    parts = list(out.content)
    texts = [p for p in parts if getattr(p, "type", "") == "text"]
    images = [p for p in parts if getattr(p, "type", "") == "image"]
    assert "render ok" in texts[0].text
    assert len(images) == 1
    assert base64.b64decode(images[0].data) == b"\x89PNG\r\n\x1a\n" + b"ok"
    assert images[0].mimeType == "image/png"


def test_render_view_failure_stays_a_text_result(
    hub: Hub, runtime_with_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed render has no image to deliver — the wire result is the
    plain error-report string, not a mixed-content envelope."""
    from precis.tools import core as tools_core

    ref, table = _draft_with_table(hub)
    fig = _put_graph_figure(hub, ref.slug, "raise ValueError('nope')\n", table.dc)
    monkeypatch.setattr(tools_core, "_runtime", runtime_with_store)
    out = tools_core.get(kind="draft", id=fig.dc, view="render")
    assert isinstance(out, str)
    assert "render failed" in out
