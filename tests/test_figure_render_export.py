"""A ``render_pending`` graph figure is rendered at export time (gr343055):
the export embeds the rendered image, not the deferred placeholder, and a
failing render surfaces as an export warning instead of a silent fallback."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import docx
import pytest

from precis.dispatch import Hub
from precis.export.docx import export_docx
from precis.handlers.draft import _PLACEHOLDER_PNG, DraftHandler
from precis.handlers.todo import TodoHandler
from precis.store import Store

# A valid 2x1 PNG (differs from the 1x1 placeholder), written by the recipe
# so the test needs no matplotlib.
_GOOD_SRC = (
    "import base64, struct, zlib\n"
    "def chunk(t, d):\n"
    "    c = struct.pack('>I', len(d)) + t + d\n"
    "    return c + struct.pack('>I', zlib.crc32(t + d))\n"
    "png = (b'\\x89PNG\\r\\n\\x1a\\n'\n"
    "       + chunk(b'IHDR', struct.pack('>IIBBBBB', 2, 1, 8, 0, 0, 0, 0))\n"
    "       + chunk(b'IDAT', zlib.compress(b'\\x00\\x10\\xf0'))\n"
    "       + chunk(b'IEND', b''))\n"
    "open(out, 'wb').write(png)\n"
)


def _receipt_id(body: str) -> int:
    """The numeric ``id`` key of the first v1 next-call hint in a put receipt."""
    m = re.search(r'"id": (\d+)', body)
    assert m, body
    return int(m[1])


def test_pathway_source_renders_lazily(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.errors import NotFound
    from precis.render.figure import ensure_rendered, needs_render

    store = hub.live_store
    source = store.insert_ref(
        kind="pathway", slug="source-path", title="Path", meta={"graph": {}}
    )
    _ref, old = _pending_figure(hub, _GOOD_SRC)
    handler = DraftHandler(hub=hub)
    handler.put(
        id="g",
        chunk_kind="figure",
        text="Pathway figure",
        meta={"view": {"source": "pathway:source-path"}},
        at={"last": True},
    )
    fig = next(
        c
        for c in store.drafts.reading_order(old.ref_id)
        if c.chunk_kind == "figure" and c.chunk_id != old.chunk_id
    )
    assert fig.meta["figure"]["render_pending"]
    assert fig.meta["render"]["options"]["kinetics"] is True

    def render(
        store_arg: Store, ref_arg: Any, **options: Any
    ) -> tuple[bytes, dict[str, Any]]:
        assert ref_arg.id == source.id
        assert options == {"view": "profile", "kinetics": True}
        return _PLACEHOLDER_PNG, {
            "schema": 1,
            "source": {"kind": "pathway", "ref_id": source.id},
            "rows": [],
        }

    monkeypatch.setattr("precis.quest.figures.pathway_profile_figure", render)
    assert ensure_rendered(store, fig) is None
    fresh = store.drafts.get_draft_chunk(fig.dc)
    assert fresh is not None
    assert not needs_render(store, fresh)
    assert fresh.meta["figure"]["data_package"]["source"]["ref_id"] == source.id
    store.stamp_ref_meta(source.id, {"changed": True})
    assert needs_render(store, fresh)
    with pytest.raises(NotFound):
        handler.put(
            id="g",
            chunk_kind="figure",
            text="Missing",
            meta={"view": {"source": "pathway:missing-source"}},
        )


def _created_quest_id(resp: Any) -> int:
    import re

    m = re.search(r"\bqu(\d+)\b", resp.body)
    assert m is not None, f"no quest handle in ack: {resp.body!r}"
    return int(m.group(1))


def test_quest_frontier_source_renders_lazily(hub: Hub) -> None:
    from precis.errors import BadInput, NotFound
    from precis.handlers.quest import QuestHandler
    from precis.render.figure import ensure_rendered, needs_render

    store = hub.live_store
    qid = _created_quest_id(QuestHandler(hub=hub).put(text="A catalyst quest"))
    store.stamp_ref_meta(
        qid,
        {
            "rubric_objectives": [
                {"key": "energy", "sense": "min"},
                {"key": "cost", "sense": "min"},
            ]
        },
    )
    candidates = []
    for i in range(3):
        candidate = store.insert_ref(
            kind="structure",
            slug=f"candidate-{i}",
            title=f"Candidate {i}",
            meta={"cost": float(i + 1), "geom_hash_c": f"test-{i}"},
        )
        candidates.append(candidate)
        store.structure_record_run(
            candidate.id,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=1,
            max_disp=0.0,
            energy=-float(i + 1),
        )
        if i < 2:
            store.add_link(src_ref_id=candidate.id, dst_ref_id=qid, relation="serves")

    _ref, old = _pending_figure(hub, _GOOD_SRC)
    handler = DraftHandler(hub=hub)
    view = {
        "source": f"quest:qu{qid}#frontier",
        "x": "cost",
        "y": "energy",
        "top_n": 2,
        "label": "handles",
    }
    handler.put(
        id="g",
        chunk_kind="figure",
        text="Quest frontier figure",
        meta={"view": view},
        at={"last": True},
    )
    fig = next(
        c
        for c in store.drafts.reading_order(old.ref_id)
        if c.chunk_kind == "figure" and c.chunk_id != old.chunk_id
    )
    assert fig.meta["figure"]["render_pending"]
    assert fig.meta["render"]["kind"] == "quest_pareto"

    assert ensure_rendered(store, fig) is None
    fresh = store.drafts.get_draft_chunk(fig.dc)
    assert fresh is not None
    assert not needs_render(store, fresh)
    blob = store.drafts.get_chunk_blob(fig.handle)
    assert (
        blob is not None
        and blob[0].startswith(b"\x89PNG")
        and blob[0] != _PLACEHOLDER_PNG
    )
    snapshot = fresh.meta["figure"]["data_package"]
    assert snapshot["source"]["kind"] == "quest"
    assert snapshot["params"]["x_measure"] == "cost"
    assert snapshot["params"]["label"] == "handles"
    assert len(snapshot["rows"]) == 2
    links = store.links_for(fig.ref_id, direction="out", relation="derived-from")
    assert any(
        link.dst_ref_id == qid and link.src_chunk_id == fig.chunk_id for link in links
    )

    store.add_link(src_ref_id=candidates[2].id, dst_ref_id=qid, relation="serves")
    assert needs_render(store, fresh)
    store.remove_link(src_ref_id=candidates[2].id, dst_ref_id=qid, relation="serves")
    assert not needs_render(store, fresh)
    store.stamp_ref_meta(candidates[0].id, {"cost": 0.5})
    assert needs_render(store, fresh)
    assert ensure_rendered(store, fresh) is None
    refreshed = store.drafts.get_draft_chunk(fig.dc)
    assert refreshed is not None and not needs_render(store, refreshed)
    assert {r["cost"] for r in refreshed.meta["figure"]["data_package"]["rows"]} == {
        0.5,
        2.0,
    }

    with pytest.raises(BadInput, match="rubric objective keys"):
        handler.put(
            id="g",
            chunk_kind="figure",
            text="Invalid axis",
            meta={"view": {**view, "x": "missing"}},
        )
    with pytest.raises(NotFound):
        handler.put(
            id="g",
            chunk_kind="figure",
            text="Missing",
            meta={"view": {"source": "quest:qu99999999#frontier"}},
        )


def _pending_figure(hub: Hub, src: str):
    pid = _receipt_id(TodoHandler(hub=hub).put(text="proj").body)
    d = DraftHandler(hub=hub)
    d.put(id="g", title="T", project=pid)
    d.put(
        id="g",
        chunk_kind="table",
        table={"header": ["x", "y"], "rows": [[1, 2], [3, 4]]},
        at={"last": True},
    )
    ref = hub.live_store.get_ref(kind="draft", id="g")
    assert ref is not None
    table = next(
        c
        for c in hub.live_store.drafts.reading_order(ref.id)
        if c.chunk_kind == "table"
    )
    d.put(
        id="g",
        chunk_kind="figure",
        text="Fig 1. Graph.",
        render=src,
        plots=[table.dc],
        at={"last": True},
    )
    fig = next(
        c
        for c in hub.live_store.drafts.reading_order(ref.id)
        if c.chunk_kind == "figure"
    )
    return ref, fig


def _docx_image_shas(path: Path) -> list[str]:
    doc = docx.Document(str(path))
    return [
        hashlib.sha256(r.target_part.blob).hexdigest()
        for r in doc.part.rels.values()
        if "image" in r.reltype
    ]


def test_docx_export_renders_pending_graph_figure(hub: Hub, tmp_path: Path) -> None:
    ref, fig = _pending_figure(hub, _GOOD_SRC)
    assert fig.meta["figure"]["render_pending"] is True
    blob = hub.live_store.drafts.get_chunk_blob(fig.handle)
    assert blob is not None and blob[0] == _PLACEHOLDER_PNG

    res = export_docx(hub.live_store, ref, target_path=tmp_path / "g.docx")

    shas = _docx_image_shas(res.path)
    placeholder_sha = hashlib.sha256(_PLACEHOLDER_PNG).hexdigest()
    assert len(shas) == 1 and shas[0] != placeholder_sha
    assert not [w for w in res.warnings if "render" in w]
    # persisted: blob replaced, flag cleared, so a second export reuses it
    blob = hub.live_store.drafts.get_chunk_blob(fig.handle)
    assert blob is not None and hashlib.sha256(blob[0]).hexdigest() == shas[0]
    meta = hub.live_store.drafts.draft_chunk_meta(fig.handle)
    assert "render_pending" not in meta["figure"]


def test_docx_export_surfaces_render_failure(hub: Hub, tmp_path: Path) -> None:
    ref, fig = _pending_figure(hub, "raise ValueError('bad recipe')\n")
    res = export_docx(hub.live_store, ref, target_path=tmp_path / "g.docx")

    assert _docx_image_shas(res.path) == []  # placeholder not embedded
    assert any(
        fig.dc in w and "render failed" in w and "bad recipe" in w for w in res.warnings
    ), res.warnings
    # still pending, so the next export retries
    meta = hub.live_store.drafts.draft_chunk_meta(fig.handle)
    assert meta["figure"]["render_pending"] is True


def test_latex_export_renders_pending_graph_figure(hub: Hub, tmp_path: Path) -> None:
    from precis.export.latex import export_draft

    ref, fig = _pending_figure(hub, _GOOD_SRC)
    res = export_draft(hub.live_store, ref, target_dir=tmp_path)
    pics = list(tmp_path.rglob(f"{fig.dc}.png"))
    assert len(pics) == 1
    assert pics[0].read_bytes() != _PLACEHOLDER_PNG
    assert not [w for w in res.warnings if "render" in w]


def test_latex_export_surfaces_render_failure(hub: Hub, tmp_path: Path) -> None:
    from precis.export.latex import export_draft

    ref, fig = _pending_figure(hub, "raise ValueError('bad recipe')\n")
    res = export_draft(hub.live_store, ref, target_dir=tmp_path)
    assert not list(tmp_path.rglob(f"{fig.dc}.png"))
    assert any(
        fig.dc in w and "render failed" in w and "bad recipe" in w for w in res.warnings
    ), res.warnings


def _web_client(runtime_with_store, tmp_path: Path):
    from fastapi.testclient import TestClient

    from precis_web.app import create_app
    from precis_web.config import WebConfig

    return TestClient(
        create_app(
            runtime=runtime_with_store,
            web_config=WebConfig(auth_required=False, corpus_dir=tmp_path),
        )
    )


def test_blob_route_renders_pending_figure(
    hub: Hub, runtime_with_store, tmp_path: Path
) -> None:
    _ref, fig = _pending_figure(hub, _GOOD_SRC)
    r = _web_client(runtime_with_store, tmp_path).get(f"/drafts/blob/{fig.handle}")
    assert r.status_code == 200
    assert r.content != _PLACEHOLDER_PNG and r.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert "x-render-error" not in r.headers
    meta = hub.live_store.drafts.draft_chunk_meta(fig.handle)
    assert "render_pending" not in meta["figure"]


def test_blob_route_failed_render_serves_placeholder_with_error(
    hub: Hub, runtime_with_store, tmp_path: Path
) -> None:
    _ref, fig = _pending_figure(hub, "raise ValueError('bad recipe')\n")
    r = _web_client(runtime_with_store, tmp_path).get(f"/drafts/blob/{fig.handle}")
    assert r.status_code == 200
    assert r.content == _PLACEHOLDER_PNG
    assert "render failed" in r.headers["x-render-error"]
    assert r.headers["cache-control"] == "no-store"


def test_graph_rerenders_after_plotted_table_edit(hub: Hub, tmp_path: Path) -> None:
    """Editing a plotted table after the first render makes the figure stale:
    the next export re-renders (cached_key no longer matches)."""
    ref, fig = _pending_figure(hub, _GOOD_SRC)
    drafts = hub.live_store.drafts
    export_docx(hub.live_store, ref, target_path=tmp_path / "a.docx")
    key1 = drafts.draft_chunk_meta(fig.handle)["render"]["cached_key"]

    # unchanged data: no re-render, key stable
    export_docx(hub.live_store, ref, target_path=tmp_path / "b.docx")
    assert drafts.draft_chunk_meta(fig.handle)["render"]["cached_key"] == key1

    table = next(c for c in drafts.reading_order(ref.id) if c.chunk_kind == "table")
    DraftHandler(hub=hub).edit(
        id=table.dc, table={"header": ["x", "y"], "rows": [[1, 9], [3, 4]]}
    )
    from precis.render.figure import needs_render

    fig2 = drafts.get_draft_chunk(fig.dc)
    assert needs_render(hub.live_store, fig2)
    export_docx(hub.live_store, ref, target_path=tmp_path / "c.docx")
    key2 = drafts.draft_chunk_meta(fig.handle)["render"]["cached_key"]
    assert key2 != key1
    assert not needs_render(hub.live_store, drafts.get_draft_chunk(fig.dc))
