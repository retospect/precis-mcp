"""Drafts tab routes (Tier-A web viewer/editor).

Self-contained: a draft-aware fake store (chunks / TOC / links) wrapped
in the conftest ``FakeRuntime`` + a TestClient — no Postgres. Exercises
the reader, the ``¶`` handle redirect, the chunk preview popover, and
the change-request POST.
"""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest

pytest.importorskip("fastapi")

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.responses import HTMLResponse

from precis.store._draft_ops import ChunkReviewEntry, DraftChunk, DraftReviewRow
from precis.utils import handle_registry
from precis_web.app import create_app
from precis_web.config import WebConfig
from precis_web.routes import drafts as drafts_routes
from precis_web.routes.drafts import _request_sha

from .conftest import FakeRuntime, FakeStore, make_ref

_DRAFT = make_ref(id=500, kind="draft", slug="nt", title="Nano draft")


def _chunk(
    handle, kind, text, depth, chunk_id, parent_chunk_id=None, ref_id=500, meta=None
):
    # A real DraftChunk — ``resolve_chunk_token``'s winner contract is
    # isinstance-checked in the routes (gr693825). ``handle`` is the
    # retired opaque mint for legacy-mint fixtures (``TBLTBL`` …); the
    # universal ``dc<id>`` stays the live address.
    return DraftChunk(
        chunk_id=chunk_id,
        ref_id=ref_id,
        chunk_kind=kind,
        text=text,
        pos="",
        parent_chunk_id=parent_chunk_id,
        depth=depth,
        meta=meta or {},
        base58=None
        if handle == handle_registry.format_handle("draft", chunk_id, chunk=True)
        else handle,
    )


class _WSCursor:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _WSConn:
    """Serves ``SELECT meta FROM refs WHERE ref_id = %s`` from
    ``store._live_meta``; everything else degrades to empty (matching the
    base ``FakeStore``'s ``_FakeConn``). The base fake always returns empty
    regardless of query, which is fine for every OTHER route here, but the
    ``/workspace`` route's partial-update semantics (a field param of
    ``None`` must leave that key untouched) need a real read-your-writes
    round trip to verify."""

    def __init__(self, store: DraftFakeStore) -> None:
        self._store = store

    def execute(self, sql, params=None):
        if "SELECT meta FROM refs" in sql and params:
            meta = self._store._live_meta.get(params[0])
            return _WSCursor([(meta,)] if meta is not None else [])
        return _WSCursor([])

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None


class _WorkspacePool:
    def __init__(self, store: DraftFakeStore) -> None:
        self._store = store

    @contextmanager
    def connection(self):
        yield _WSConn(self._store)


class DraftFakeStore(FakeStore):
    chunks = property(
        lambda self: self
    )  # chunks carve: flat fake doubles as its own sub-store

    def __init__(self) -> None:
        super().__init__()
        # Mirrors refs.meta for the /workspace route's read-modify-write
        # round trip (see _WSConn above). {} for a ref not yet seeded.
        self._live_meta: dict[int, dict] = {}
        self.pool = _WorkspacePool(self)
        # dc2 is parented under the dc1 heading → ancestors=[dc1],
        # so collapsing dc1 hides it (collapse mechanics).
        self._chunks = [
            _chunk("dc1", "heading", "Nano draft", 0, chunk_id=1),
            _chunk(
                "dc2",
                "paragraph",
                # smith2024 is a paper we hold (local → sky §); ghost404 is an
                # external reference (amber ↗). See DraftFakeStore.live_paper_cites.
                "Intro; see [the title](dc1) and paper:smith2024 vs "
                "paper:ghost404. Uses PEI.",
                1,
                chunk_id=2,
                parent_chunk_id=1,
            ),
            # a figure — origin chip + <img> from /drafts/blob
            _chunk(
                "dc3",
                "figure",
                "Fig 1. A diagram.",
                0,
                chunk_id=3,
                meta={"figure": {"origin": "original"}},
            ),
            # a third-party figure with a permission paper-trail (badge
            # hover popover + click-to-edit).
            _chunk(
                "dc4",
                "figure",
                "Fig 2 (after Smith).",
                0,
                chunk_id=4,
                meta={
                    "figure": {
                        "origin": "third_party",
                        "permission": {
                            "publisher": "Springer Nature",
                            "permission_id": "SNCSC-2026-0451",
                            "status": "granted",
                            "granted_at": "2026-06-18",
                            "source_paper": "smith19",
                        },
                    }
                },
            ),
            # a data table — canonical meta.table + caption,
            # rendered as a real <table> (not the derived pipe markdown).
            _chunk(
                "TBLTBL",
                "table",
                "**Issue register**\n| ID | Title |\n| --- | --- |\n| I1 | alpha |",
                0,
                chunk_id=5,
                meta={
                    "table": {"header": ["ID", "Title"], "rows": [["I1", "alpha"]]},
                    "caption": "Issue register",
                },
            ),
        ]
        # draft-of → project todo 1; related-to → memory 20
        self._links = [
            SimpleNamespace(
                src_ref_id=500, dst_ref_id=1, dst_pos=None, relation="draft-of", meta={}
            ),
            SimpleNamespace(
                src_ref_id=500,
                dst_ref_id=20,
                dst_pos=None,
                relation="related-to",
                meta={"auto": "mention"},
            ),
        ]

    def get_ref(self, *, kind, id, include_deleted=False):
        if kind == "draft" and id in ("nt", 500):
            return _DRAFT
        return super().get_ref(kind=kind, id=id)

    def list_refs(self, *, kind=None, limit=50, offset=0, **kw):
        if kind == "draft":
            return [_DRAFT]
        return super().list_refs(kind=kind, limit=limit, offset=offset, **kw)

    def reading_order(self, ref_id, kind="draft"):
        return list(self._chunks)

    def search_chunks_semantic(
        self, *, query_vec, scope_ref_id=None, limit=None, max_distance=None, **kw
    ):
        # Rank the heading ahead of the intro para (best-first), keyed by
        # chunk_id so the route's chunk_id→handle map resolves them.
        return [
            (SimpleNamespace(id=1), _DRAFT, 0.10),
            (SimpleNamespace(id=2), _DRAFT, 0.42),
        ]

    def block_views(self, ref_id, handles=None):
        # dc2 has a summary; the heading has neither (→ first-line).
        return {"dc2": {"summary": "Intro gist.", "keywords": "pei, nano"}}

    def defined_abbrevs(self, ref_id):
        return {"PEI": "polyethyleneimine"}

    def chunk_connections(self, ref_id, handles):
        return {
            "dc2": [
                {
                    "relation": "derived-from",
                    "direction": "out",
                    "kind": "memory",
                    "ident": "20",
                    "title": "A decision",
                }
            ]
        }

    def chunk_edit_stats(self, ref_id, handles):
        return {"dc2": {"edits": 2, "last_at": None}}

    def live_paper_cites(self, handles, slugs):
        # smith2024 (+ the pc77 chunk) is a paper we hold; everything else —
        # e.g. ghost404 — is external. Drives the §/↗ colour split.
        local = {"smith2024", "pc77"}
        return (set(handles) | set(slugs)) & local

    def draft_toc(self, ref_id, *, root_handle=None):
        return [
            SimpleNamespace(
                dc="dc1", depth=0, title="Nano draft", keywords=[], gist=None
            )
        ]

    def get_draft_chunk(self, handle):
        for c in self._chunks:
            if c.dc == handle:
                return c
        return None

    def review_status_for_draft(self, ref_id):
        # Every chunk is reviewable-but-never-reviewed by default (mirrors
        # the real store's LEFT JOIN: no chunk_review row still yields one
        # sentinel entry per chunk, checker=None). ReviewFakeStore below
        # overrides this to actually track recorded reviews.
        return [
            DraftReviewRow(
                chunk_id=c.chunk_id,
                handle=c.handle,
                chunk_kind=c.chunk_kind,
                section_chunk_id=None,
                checker=None,
                approved_sha=None,
                verdict=None,
                at=None,
                dirty=True,
            )
            for c in self._chunks
        ]

    def review_status_for_chunk(self, chunk_id):
        return []

    def authored_provenance(self, ref_id):
        # Mirrors the real query's shape: any live chunk seeded with
        # meta.authored_by (the new-chunk stamp) appears.
        out = {}
        for c in self._chunks:
            by = (getattr(c, "meta", None) or {}).get("authored_by")
            if by:
                out[c.chunk_id] = by
        return out

    def draft_authoring_enabled(self, ref_id):
        return getattr(self, "_authoring_enabled", False)

    def universal_chunk(self, handle):
        # pc77 = a paper chunk (ref 10, ord 3); anything else unknown.
        if handle == "pc77":
            return {
                "kind": "paper",
                "ref_id": 10,
                "ord": 3,
                "chunk_kind": "paragraph",
                "text": "A cited passage about nanoscale transport.",
            }
        # pk77 mirrors gr264585: a handle whose code prefix decodes to
        # "patent" but whose numeric id really belongs to the same paper
        # chunk 77 (ref 10) — the store derives kind from the owning ref,
        # not the prefix, so this still resolves as "paper".
        if handle == "pk77":
            return {
                "kind": "paper",
                "ref_id": 10,
                "ord": 3,
                "chunk_kind": "paragraph",
                "text": "A cited passage about nanoscale transport.",
            }
        return None

    def get_chunk_blob(self, handle):
        if handle == "dc3":
            return (b"\x89PNG\r\n\x1a\n", "image/png")
        return None

    def chunk_blob_version(self, chunk_id) -> str | None:
        # Both fixture figures are real blob-backed images (medium
        # resolver): dc3 (original) + dc4 (third-party granted).
        found = any(
            c.chunk_id == chunk_id and c.chunk_kind == "figure" for c in self._chunks
        )
        return f"fixturesha{chunk_id:04d}" if found else None

    def links_for(self, ref_id, *, direction="both", relation=None):
        out = [ln for ln in self._links if relation is None or ln.relation == relation]
        if direction == "out":
            out = [ln for ln in out if ln.src_ref_id == ref_id]
        elif direction == "in":
            out = [ln for ln in out if ln.dst_ref_id == ref_id]
        return out

    def fetch_refs_by_ids(self, ids, *, include_deleted=False):
        extra = {20: self.memories[0]}  # memory:20 'A decision'
        base = super().fetch_refs_by_ids(ids, include_deleted=include_deleted)
        base.update({i: extra[i] for i in ids if i in extra})
        return base

    def stamp_ref_meta(self, ref_id, updates, *, conn=None):
        # Records the genre/brief/voice workspace writes (the /workspace
        # route). `meta_writes` is declared on the base FakeStore.
        self.meta_writes.append((ref_id, updates))
        if "authoring_enabled" in updates:
            self._authoring_enabled = bool(updates["authoring_enabled"])
        # Mirror the real store's shallow top-level merge (`meta || updates`)
        # into `_live_meta` so a subsequent /workspace POST's read sees it.
        self._live_meta.setdefault(ref_id, {}).update(updates)


@pytest.fixture
def draft_runtime() -> FakeRuntime:
    return FakeRuntime(DraftFakeStore())


@pytest.fixture
def draft_client(draft_runtime: FakeRuntime, tmp_path) -> TestClient:
    app = create_app(
        runtime=draft_runtime,
        web_config=WebConfig(auth_required=False, corpus_dir=tmp_path),
    )
    return TestClient(app)


def test_index_redirects_to_drive_kind_draft(draft_client: TestClient) -> None:
    """``/drafts`` (the list) is retired into the unified Drive surface
    (nav restructure, mirroring ``routes/papers.py``'s WS1b retirement) —
    it 307-redirects to the ``kind=draft`` facet preset. The reader
    (``/drafts/{ident}``) and "+ New draft" creation (``/drafts/new``,
    tested below and via ``test_drive_new_dropdown_offers_draft_doctype``
    in ``test_routes.py``) are unaffected."""
    r = draft_client.get("/drafts", follow_redirects=False)
    assert r.status_code in (302, 307, 308)
    assert r.headers["location"] == "/drive?k=draft&submitted=1"


def test_index_slash_also_redirects_to_drive(draft_client: TestClient) -> None:
    r = draft_client.get("/drafts/", follow_redirects=False)
    assert r.status_code in (302, 307, 308)
    assert r.headers["location"] == "/drive?k=draft&submitted=1"


def test_index_redirect_preserves_query(draft_client: TestClient) -> None:
    r = draft_client.get("/drafts", params={"q": "widget"}, follow_redirects=False)
    assert r.status_code in (302, 307, 308)
    assert r.headers["location"] == "/drive?k=draft&submitted=1&q=widget"


def test_new_draft_seeds_planner_prompt_and_doctype_brief(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    """Creating a draft mints the project todo carrying the workspace. The
    chosen document type lands as ``meta.workspace.doc_type`` and its
    guidance IS the brief (the planner's standing ``## Project context``).
    The user's description becomes the todo body (the planner's initial
    prompt), and ``meta.llm_tier='opus'`` is the auto-run signal that starts it."""
    draft_client.post(
        "/drafts/new",
        data={
            "title": "Widget Patent",
            "doctype": "patent",
            "summary": "A widget that folds itself.",
        },
        follow_redirects=False,
    )
    verb, args = draft_runtime.calls[0]
    assert verb == "put" and args["kind"] == "todo"
    ws = args["meta"]["workspace"]
    assert ws["doc_type"] == "patent"
    # doc-type guidance is the brief — and ONLY the guidance, not the
    # description (which is the task, not standing context).
    assert "patent application" in ws["brief"].lower()
    assert "folds itself" not in ws["brief"]
    # the description is the planner's initial prompt (the todo body), and
    # meta.llm_tier is what makes the dispatcher auto-run the first tick.
    assert args["text"] == "A widget that folds itself."
    assert args["meta"]["llm_tier"] == "opus"


def test_new_draft_blank_description_rejected(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    """A title alone can't drive the writer: with no description the create
    is rejected (400) and nothing is dispatched — no project todo, no
    ``meta.llm_tier='opus'`` auto-writer armed from just the title."""
    r = draft_client.post(
        "/drafts/new",
        data={"title": "Widget Patent", "doctype": "patent", "summary": ""},
        follow_redirects=False,
    )
    assert r.status_code == 400
    assert "description is required" in r.text.lower()
    # nothing was created — the guard fires before any dispatch.
    assert draft_runtime.calls == []


def test_new_draft_whitespace_description_rejected(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    """A whitespace-only description is treated as blank (stripped)."""
    r = draft_client.post(
        "/drafts/new",
        data={"title": "Widget Patent", "doctype": "patent", "summary": "   \n "},
        follow_redirects=False,
    )
    assert r.status_code == 400
    assert draft_runtime.calls == []


def test_papers_zip_route_streams_zip(
    draft_client: TestClient, monkeypatch, tmp_path
) -> None:
    """``GET /papers.zip`` delegates to ``build_sources_zip`` and streams the
    result as application/zip. We stub the builder (unit-tested elsewhere) to
    keep the route test store-agnostic."""
    import precis.export.sources as src

    def _fake_zip(store, ref, out_path, **kw):
        import zipfile

        with zipfile.ZipFile(out_path, "w") as zf:
            zf.writestr("manifest.txt", "x")
        return src.ZipResult(path=out_path, bundle=src.SourceBundle())

    monkeypatch.setattr(src, "build_sources_zip", _fake_zip)
    r = draft_client.get("/drafts/nt/papers.zip")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"
    assert "nt-papers.zip" in r.headers.get("content-disposition", "")


def test_edit_table_dispatches_structured_edit(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    # The grid editor POSTs JSON; the route resolves the bare handle to dc<id>
    # and dispatches edit(table=…, caption=…) — single-sourced with MCP/CLI.
    r = draft_client.post(
        "/drafts/nt/table",
        json={
            "handle": "dc5",
            "base_sha": "sha0",
            "header": ["element", "gap_eV"],
            "rows": [["Si", "1.12"], ["Ge", "0.67"]],
            "caption": "Band gaps",
        },
    )
    assert r.status_code == 200 and r.json()["ok"] is True
    verb, args = draft_runtime.calls[-1]
    assert verb == "edit" and args["kind"] == "draft" and args["id"] == "dc5"
    assert args["table"]["header"] == ["element", "gap_eV"]
    # numeric-looking cells coerce to numbers (numerics index); text stays text
    assert args["table"]["rows"] == [["Si", 1.12], ["Ge", 0.67]]
    assert args["caption"] == "Band gaps"
    assert args["base_sha"] == "sha0"


def test_edit_table_coerces_only_clean_numbers(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    # Round-trip guard: "007" / "1e3" keep their string form (not mangled to
    # 7 / 1000.0); a blank cell becomes null; a clean float coerces.
    draft_client.post(
        "/drafts/nt/table",
        json={
            "handle": "dc5",
            "header": ["a", "b", "c", "d"],
            "rows": [["007", "1e3", "", "3.5"]],
            "caption": "",
        },
    )
    _, args = draft_runtime.calls[-1]
    assert args["table"]["rows"] == [["007", "1e3", None, 3.5]]


def test_edit_table_bad_block_404(draft_client: TestClient) -> None:
    r = draft_client.post(
        "/drafts/nt/table",
        json={"handle": "NOPExx", "header": ["a"], "rows": [["1"]]},
    )
    assert r.status_code == 404


def test_edit_table_surfaces_linter_error_422(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    # A handler-rejected table (ragged / empty header) bounces 422 with the
    # linter message so the grid keeps the box open. Force the edit verb to
    # fail via the fake's error_verbs hook.
    draft_runtime.error_verbs.add("edit")
    r = draft_client.post(
        "/drafts/nt/table",
        json={"handle": "dc5", "header": ["a", "b"], "rows": [["1"]]},
    )
    assert r.status_code == 422
    assert r.json()["ok"] is False and "rejected by handler" in r.json()["error"]


def test_blob_route_serves_bytes_with_mime(draft_client: TestClient) -> None:
    r = draft_client.get("/drafts/blob/dc3")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.content.startswith(b"\x89PNG")


def test_blob_route_404_when_no_blob(draft_client: TestClient) -> None:
    r = draft_client.get("/drafts/blob/dc1")  # a heading — no blob
    assert r.status_code == 404


def test_edit_figure_permission_dispatches_edit(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    r = draft_client.post(
        "/drafts/nt/figure/dc4/permission",
        data={
            "origin": "third_party",
            "publisher": "Elsevier",
            "permission_id": "EL-999",
            "status": "granted",
            "source_paper": "jones20",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/drafts/nt?focus=dc4"
    verb, args = draft_runtime.calls[-1]
    # posted ``dc<id>`` resolves through to the handler's canonical id.
    assert verb == "edit" and args["kind"] == "draft" and args["id"] == "dc4"
    assert args["origin"] == "third_party"
    assert args["permission"]["publisher"] == "Elsevier"
    assert args["permission"]["permission_id"] == "EL-999"


def test_set_workspace_writes_genre_and_brief(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    # Setting genre + brief stamps meta.workspace on BOTH the draft (500)
    # and its owning project todo (1), so _doc_type (project) + the prompt
    # preview (draft) agree.
    r = draft_client.post(
        "/drafts/nt/workspace",
        data={"doctype": "report", "brief": "Be concise and concrete."},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/drafts/nt"
    writes = draft_runtime.store.meta_writes
    targets = {rid for rid, _ in writes}
    assert targets == {500, 1}
    for _rid, updates in writes:
        ws = updates["workspace"]
        assert ws["doc_type"] == "report"
        assert ws["brief"] == "Be concise and concrete."


def test_set_workspace_rejects_unknown_genre(draft_client: TestClient) -> None:
    r = draft_client.post(
        "/drafts/nt/workspace",
        data={"doctype": "bogus", "brief": ""},
        follow_redirects=False,
    )
    assert r.status_code == 400


def test_clear_workspace_removes_keys(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    # Empty doctype + brief clears both keys from the workspace.
    draft_client.post(
        "/drafts/nt/workspace",
        data={"doctype": "", "brief": ""},
        follow_redirects=False,
    )
    _rid, updates = draft_runtime.store.meta_writes[-1]
    assert "doc_type" not in updates["workspace"]
    assert "brief" not in updates["workspace"]


def test_set_workspace_partial_update_voice_only_keeps_brief(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    # Posting ONLY `voice` (the style ▾ popover) must not clobber a prior
    # genre + brief (the genre ▾ popover) — a field param of `None` (not
    # present in the posted form) means "leave unchanged", not "clear".
    store = cast(DraftFakeStore, draft_runtime.store)
    for rid in (500, 1):
        store._live_meta[rid] = {
            "workspace": {"doc_type": "report", "brief": "Be concise."}
        }
    r = draft_client.post(
        "/drafts/nt/workspace",
        data={"voice": "light-hearted, colloquial, occasional puns"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    writes = draft_runtime.store.meta_writes
    targets = {rid for rid, _ in writes}
    assert targets == {500, 1}
    for _rid, updates in writes:
        ws = updates["workspace"]
        assert ws["doc_type"] == "report"
        assert ws["brief"] == "Be concise."
        assert ws["voice"] == "light-hearted, colloquial, occasional puns"


def test_set_workspace_partial_update_brief_only_keeps_voice(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    # Posting ONLY `brief` (the genre ▾ popover) must not clobber a prior
    # voice (the style ▾ popover).
    store = cast(DraftFakeStore, draft_runtime.store)
    for rid in (500, 1):
        store._live_meta[rid] = {"workspace": {"voice": "wry and terse"}}
    r = draft_client.post(
        "/drafts/nt/workspace",
        data={"brief": "Focus on catalysis."},
        follow_redirects=False,
    )
    assert r.status_code == 303
    writes = draft_runtime.store.meta_writes
    for _rid, updates in writes:
        ws = updates["workspace"]
        assert ws["voice"] == "wry and terse"
        assert ws["brief"] == "Focus on catalysis."
        assert "doc_type" not in ws


def test_list_markers_numbers_olist_and_bullets_ulist() -> None:
    from precis_web.routes.drafts import _list_markers

    chunks = [
        _chunk("OL", "olist", "", 0, chunk_id=10),
        _chunk("OL1", "item", "first", 1, chunk_id=11, parent_chunk_id=10),
        _chunk("OL2", "item", "second", 1, chunk_id=12, parent_chunk_id=10),
        _chunk("UL", "ulist", "", 0, chunk_id=20),
        _chunk("UL1", "item", "alpha", 1, chunk_id=21, parent_chunk_id=20),
        _chunk("UL2", "item", "beta", 1, chunk_id=22, parent_chunk_id=20),
    ]
    marker, ordered = _list_markers(chunks)
    assert marker["dc11"] == "1." and marker["dc12"] == "2."
    assert ordered["dc11"] and ordered["dc12"]
    assert marker["dc21"] == "•" and marker["dc22"] == "•"
    assert not ordered["dc21"]


def test_list_markers_honours_olist_start_and_nesting() -> None:
    from precis_web.routes.drafts import _list_markers

    chunks = [
        _chunk("OL", "olist", "", 0, chunk_id=10, meta={"start": 5}),
        _chunk("OL1", "item", "x", 1, chunk_id=11, parent_chunk_id=10),
        # a nested olist under the first item restarts its own counter
        _chunk("NEST", "olist", "", 1, chunk_id=30, parent_chunk_id=11),
        _chunk("N1", "item", "n", 2, chunk_id=31, parent_chunk_id=30),
        _chunk("OL2", "item", "y", 1, chunk_id=12, parent_chunk_id=10),
    ]
    marker, _ = _list_markers(chunks)
    assert marker["dc11"] == "5." and marker["dc12"] == "6."
    assert marker["dc31"] == "1."  # nested list restarts


# A DISTINCT draft ref (id 701, slug "lst") so its chunks never collide
# with the base "nt"/500 draft in the per-(ref_id, version) reading-order
# cache the reader shares process-wide across tests.
_LIST_DRAFT = make_ref(id=701, kind="draft", slug="lst", title="Lists")


class ListDraftStore(DraftFakeStore):
    def __init__(self) -> None:
        super().__init__()
        self._chunks = [
            _chunk("HEAD", "heading", "Lists", 0, chunk_id=701001, ref_id=701),
            _chunk(
                "OL", "olist", "list", 0, 701010, parent_chunk_id=701001, ref_id=701
            ),
            _chunk(
                "OL1", "item", "first", 1, 701011, parent_chunk_id=701010, ref_id=701
            ),
            _chunk(
                "OL2", "item", "second", 1, 701012, parent_chunk_id=701010, ref_id=701
            ),
            _chunk(
                "UL", "ulist", "list", 0, 701020, parent_chunk_id=701001, ref_id=701
            ),
            _chunk(
                "UL1", "item", "a point", 1, 701021, parent_chunk_id=701020, ref_id=701
            ),
        ]

    def get_ref(self, *, kind, id, include_deleted=False):
        if kind == "draft" and id in ("lst", 701):
            return _LIST_DRAFT
        return super().get_ref(kind=kind, id=id)

    def list_refs(self, *, kind=None, limit=50, offset=0, **kw):
        if kind == "draft":
            return [_LIST_DRAFT]
        return super().list_refs(kind=kind, limit=limit, offset=offset, **kw)

    def reading_order(self, ref_id, kind="draft"):
        return list(self._chunks)


@pytest.fixture
def list_runtime() -> FakeRuntime:
    return FakeRuntime(ListDraftStore())


@pytest.fixture
def list_client(list_runtime: FakeRuntime, tmp_path) -> TestClient:
    app = create_app(
        runtime=list_runtime,
        web_config=WebConfig(auth_required=False, corpus_dir=tmp_path),
    )
    return TestClient(app)


def test_figure_upload_dispatches_put(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    import base64 as _b64

    png = b"\x89PNG\r\n\x1a\n"
    r = draft_client.post(
        "/drafts/nt/figure",
        data={"handle": "dc2", "caption": "Fig 1.", "origin": "original"},
        files={"file": ("x.png", png, "image/png")},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/drafts/nt?focus=dc2"
    verb, args = draft_runtime.calls[-1]
    assert verb == "put" and args["kind"] == "draft"
    assert args["chunk_kind"] == "figure" and args["origin"] == "original"
    assert args["image"] == _b64.b64encode(png).decode()
    assert args["at"] == {"after": "dc2"}
    assert args["mime"] == "image/png"
    assert "permission" not in args


def test_figure_upload_third_party_assembles_permission(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    r = draft_client.post(
        "/drafts/nt/figure",
        data={
            "handle": "dc2",
            "caption": "Fig 2 (after Smith).",
            "origin": "third_party",
            "publisher": "Springer Nature",
            "permission_id": "SNCSC-2026-0451",
            "status": "granted",
            "source_paper": "smith19",
        },
        files={"file": ("x.png", b"\x89PNG\r\n", "image/png")},
        follow_redirects=False,
    )
    assert r.status_code == 303
    _verb, args = draft_runtime.calls[-1]
    perm = args["permission"]
    assert perm["publisher"] == "Springer Nature"
    assert perm["permission_id"] == "SNCSC-2026-0451"
    assert perm["status"] == "granted" and perm["source_paper"] == "smith19"
    # blank optional fields are dropped, not sent as empty strings
    assert "expires_at" not in perm and "scope" not in perm


def test_singular_alias_redirects(draft_client: TestClient) -> None:
    r = draft_client.get("/draft/nt", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/smartdraft/nt"


def test_reader_redirect_carries_focus_query(draft_client: TestClient) -> None:
    """gr693825 review: a 307 redirect does NOT carry the query string —
    the ``?focus=<dc>`` the figure-post ``back`` URLs append used to die at
    this hop, landing the user on an unfocused smartdraft page."""
    for path in ("/drafts/nt?focus=dc4", "/draft/nt?focus=dc4"):
        r = draft_client.get(path, follow_redirects=False)
        assert r.status_code == 307
        assert r.headers["location"] == "/smartdraft/nt?focus=dc4"


def test_delete_draft_with_matching_name_soft_deletes(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    # title is "Nano draft" — typing it deletes (soft) and lands on /drafts.
    r = draft_client.post(
        "/drafts/nt/delete", data={"confirm": "Nano draft"}, follow_redirects=False
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/drafts"
    assert (
        "delete",
        {"kind": "draft", "id": "nt", "confirm": "delete-draft-nt"},
    ) in draft_runtime.calls


def test_delete_draft_accepts_slug_too(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    r = draft_client.post(
        "/drafts/nt/delete", data={"confirm": "  NT "}, follow_redirects=False
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/drafts"
    assert (
        "delete",
        {"kind": "draft", "id": "nt", "confirm": "delete-draft-nt"},
    ) in draft_runtime.calls


def test_delete_draft_wrong_name_does_nothing(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    r = draft_client.post(
        "/drafts/nt/delete", data={"confirm": "not the name"}, follow_redirects=False
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/drafts/nt"  # bounced back to the reader
    assert not [c for c in draft_runtime.calls if c[0] == "delete"]


def test_delete_draft_blank_confirm_does_nothing(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    r = draft_client.post(
        "/drafts/nt/delete", data={"confirm": ""}, follow_redirects=False
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/drafts/nt"
    assert not [c for c in draft_runtime.calls if c[0] == "delete"]


def test_chunk_handle_redirects_into_reader(draft_client: TestClient) -> None:
    r = draft_client.get("/c/dc2", follow_redirects=False)
    assert r.status_code == 303
    location = r.headers["location"]
    assert location.startswith("/smartdraft/nt")
    assert "focus=" in location


def test_unknown_chunk_handle_404s(draft_client: TestClient) -> None:
    r = draft_client.get("/c/dc999", follow_redirects=False)
    assert r.status_code == 404


def test_record_shaped_mint_click_and_preview(
    draft_client: TestClient,
    draft_runtime: FakeRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = cast(DraftFakeStore, draft_runtime.store)
    get_chunk = store.get_draft_chunk
    monkeypatch.setattr(
        store,
        "get_draft_chunk",
        lambda handle: get_chunk("dc2" if handle == "Me1234" else handle),
    )

    click = draft_client.get("/c/Me1234", follow_redirects=False)
    assert click.headers["location"] == "/smartdraft/nt?focus=dc2"
    assert "Uses PEI." in draft_client.get("/preview/chunk/Me1234").text

    async def record_preview(
        request: Request, kind: str, ref_id: str, chunk: str | None
    ) -> HTMLResponse:
        return HTMLResponse(f"{kind}:{ref_id}")

    monkeypatch.setattr(drafts_routes, "preview", record_preview)
    monkeypatch.setattr(
        store,
        "resolve_handle",
        lambda handle: SimpleNamespace(kind="memory", ref_id=1234, chunk_ord=None),
    )
    click = draft_client.get("/c/Me1234", follow_redirects=False)
    assert click.headers["location"] == "/r/memory/1234"
    assert draft_client.get("/preview/chunk/Me1234").text == "memory:1234"


def test_paper_chunk_handle_redirects_through_resolver(
    draft_client: TestClient,
) -> None:
    # /c/<pc-handle> resolves a PAPER chunk (not a draft chunk) → the /r
    # resolver at that chunk (paper → its PDF page via ?chunk=ord).
    r = draft_client.get("/c/pc77", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/r/paper/10?chunk=3"


def test_goto_chunk_redirect_uses_owning_ref_kind_not_handle_prefix(
    draft_client: TestClient,
) -> None:
    # gr264585: goto_chunk must build the /r/<kind>/<id> redirect from the
    # store's resolved (true owning-ref) kind, never re-derive it from the
    # handle's 2-char code prefix — a "pk" (patent) prefix whose chunk_id
    # really belongs to a paper must still land on /r/paper/..., not a dead
    # /r/patent/... redirect.
    r = draft_client.get("/c/pk77", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/r/paper/10?chunk=3"


def test_paper_chunk_preview_shows_quote(draft_client: TestClient) -> None:
    # Hovering a paper-chunk handle resolves its quote "whatever it is",
    # not a dead/missing card.
    r = draft_client.get("/preview/chunk/pc77")
    assert r.status_code == 200
    assert "A cited passage about nanoscale transport." in r.text
    # No fake "click to open →" line — it was a plain <p>, not a link;
    # the anchor the popover hangs off is the click target.
    assert "click to open" not in r.text


def test_unknown_universal_chunk_preview_is_missing(draft_client: TestClient) -> None:
    # A dangling paper-chunk handle degrades to a graceful 'missing' card.
    r = draft_client.get("/preview/chunk/pc999")
    assert r.status_code == 200
    assert "no such" in r.text


def test_chunk_preview_fragment(draft_client: TestClient) -> None:
    # A chunk hover leads with the content + a friendly *source-kind*
    # label ("draft"), not the raw handle or the machine chunk_kind
    # ("paragraph #dc2") it used to show.
    r = draft_client.get("/preview/chunk/dc2")
    assert r.status_code == 200
    assert "Uses PEI." in r.text  # the chunk's own text (the quote)
    assert "draft" in r.text  # friendly source-kind chip
    assert "paragraph" not in r.text  # machine chunk_kind dropped
    assert "dc2" not in r.text  # raw handle no longer surfaced as id/title


def test_chunk_preview_missing_is_graceful(draft_client: TestClient) -> None:
    r = draft_client.get("/preview/chunk/dc999")
    assert r.status_code == 200
    assert "no such" in r.text  # popover 'missing' branch


class _NoProjectStore(DraftFakeStore):
    """A draft with no live ``draft-of`` project todo (the project was never
    linked, or was soft-deleted). ``_project_id`` → None → the job anchors on
    the draft ref itself instead of 400ing."""

    def get_ref(self, *, kind, id, include_deleted=False):
        if kind == "todo" and id == 1:
            return None
        return super().get_ref(kind=kind, id=id)


def test_export_pdf_parents_on_project_when_linked(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    r = draft_client.post("/drafts/nt/export.pdf", follow_redirects=False)
    assert r.status_code == 303
    verb, args = draft_runtime.calls[-1]
    assert verb == "put" and args["job_type"] == "draft_export"
    assert args["parent_id"] == 1  # the draft-of project todo


def test_export_pdf_falls_back_to_draft_ref_when_no_project(tmp_path) -> None:
    """A project-less draft must still export — the job anchors on the draft
    ref (a valid JOB_PARENT_KINDS member), not hard-400."""
    runtime = FakeRuntime(_NoProjectStore())
    app = create_app(
        runtime=runtime, web_config=WebConfig(auth_required=False, corpus_dir=tmp_path)
    )
    r = TestClient(app).post("/drafts/nt/export.pdf", follow_redirects=False)
    assert r.status_code == 303
    verb, args = runtime.calls[-1]
    assert verb == "put" and args["job_type"] == "draft_export"
    assert args["parent_id"] == 500  # the draft ref itself


# ────────────────────────── retraction gate ───────────────────────────
# The gate consumes ``precis.export.retraction.draft_retraction_report`` /
# ``cited_paper_refs`` — stubbed here rather than exercised end-to-end
# (that module's own tests own the walk itself; a real run would need a DB
# and, for ``check=True``, a live Crossref call, which must never happen in
# a test). Stubbing at the ``precis.export.retraction`` module attribute
# works because ``routes/drafts.py`` imports these names locally inside
# each route body, so the patched binding is picked up fresh per request.

import precis.export.retraction as retraction_mod
import precis_web.routes.drafts as drafts_mod
from precis.export.retraction import CitedPaper, DraftRetractionReport
from precis.ingest import doi_fetch, openalex_meta


def _cited(
    slug: str,
    status: str | None,
    *,
    checked_at: object = None,
    doi: str | None = None,
    doi_status: str | None = None,
    doi_validated_at: object = None,
) -> CitedPaper:
    return CitedPaper(
        ref_id=10,
        slug=slug,
        title=f"Paper {slug}",
        status=status,
        checked_at=checked_at,
        doi=doi,
        doi_status=doi_status,
        doi_validated_at=doi_validated_at,
    )


def test_crossref_mailto_falls_back_to_unpaywall_email(monkeypatch) -> None:
    """The retraction walk must reach Crossref's *polite* pool. Without any
    mailto a ``_RETRACTION_CHECK_CAP``-wide walk hits the throttled anonymous
    pool, overruns ``_RETRACTION_CHECK_BUDGET_S`` (measured 94s vs 13s,
    2026-08-12), and the button loops. ``PRECIS_CROSSREF_MAILTO`` wins when
    set; otherwise the already-configured ``PRECIS_UNPAYWALL_EMAIL`` is used —
    never ``None`` when either contact exists."""
    monkeypatch.delenv("PRECIS_CROSSREF_MAILTO", raising=False)
    monkeypatch.delenv("PRECIS_UNPAYWALL_EMAIL", raising=False)
    assert drafts_mod._crossref_mailto() is None

    monkeypatch.setenv("PRECIS_UNPAYWALL_EMAIL", "ops@example.org")
    assert drafts_mod._crossref_mailto() == "ops@example.org"  # fallback

    monkeypatch.setenv("PRECIS_CROSSREF_MAILTO", "crossref@example.org")
    assert drafts_mod._crossref_mailto() == "crossref@example.org"  # specific wins


def test_export_docx_proceeds_with_retracted_citation(
    draft_client: TestClient, monkeypatch
) -> None:
    """A retracted citation reaches the renderer that annotates it."""
    import precis.export.docx as docx_mod

    def fake_report(store, ref, **kw):
        return DraftRetractionReport(
            papers=[_cited("smith2024", "retracted", checked_at="2026-01-01")],
        )

    def fake_export_docx(store, ref, *, target_path, citations="plain", **_kw):
        target_path.write_bytes(b"PK\x03\x04fake-docx")
        return docx_mod.DocxResult(path=target_path, cited_slugs=["smith2024"])

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    monkeypatch.setattr(docx_mod, "export_docx", fake_export_docx)
    r = draft_client.get("/drafts/nt/export.docx")
    assert r.status_code == 200
    assert r.content.startswith(b"PK")


def test_export_docx_defaults_to_endnote_fields_and_stamps_name(
    draft_client: TestClient, monkeypatch
) -> None:
    """The travelling library (EndNote CWYW fields) is the default .docx;
    ``?citations=plain`` opts out; ``?links=0`` drops the inline doi /
    library runs; the download name carries a UTC stamp so two exports of
    one draft never collide in a Downloads folder."""
    import re

    import precis.export.docx as docx_mod

    seen: list[dict[str, object]] = []

    def fake_report(store, ref, **kw):
        return DraftRetractionReport(papers=[])

    def fake_export_docx(store, ref, *, target_path, citations="plain", **kw):
        seen.append({"citations": citations, **kw})
        target_path.write_bytes(b"PK\x03\x04fake-docx")
        return docx_mod.DocxResult(path=target_path, cited_slugs=[])

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    monkeypatch.setattr(docx_mod, "export_docx", fake_export_docx)

    r = draft_client.get("/drafts/nt/export.docx")
    assert r.status_code == 200
    assert seen[-1]["citations"] == "endnote"
    assert seen[-1]["doi_links"] is True and seen[-1]["library_links"] is True
    # gr491602: the GET is a read — it must not ask the exporter to record
    # the ref_events override audit row (explicit write ops only).
    assert "record_override" not in seen[-1]
    assert seen[-1]["record_lint"] is False
    assert re.search(
        r'filename="?nt-\d{8}-\d{4}Z\.docx', r.headers["content-disposition"]
    )

    assert seen[-1]["claim_appendix"] is True

    r = draft_client.get("/drafts/nt/export.docx?citations=plain&links=0&claims=0")
    assert r.status_code == 200
    assert seen[-1]["citations"] == "plain"
    assert seen[-1]["doi_links"] is False and seen[-1]["library_links"] is False
    assert seen[-1]["claim_appendix"] is False


@pytest.mark.parametrize(
    ("query", "citations", "notes"),
    [
        ("", "endnote", True),
        ("audience=external", "endnote", False),
        ("audience=external&notes=1", "endnote", True),
        ("notes=0", "endnote", False),
        ("notes=1", "endnote", True),
        ("citations=plain", "plain", True),
        ("citations=word", "word", True),
        ("citations=zotero&notes=0", "zotero", False),
        ("citations=bogus", "endnote", True),
        ("citations=", "endnote", True),
    ],
)
def test_export_docx_route_parses_citations_and_notes(
    draft_client: TestClient, monkeypatch, query: str, citations: str, notes: bool
) -> None:
    """``?citations=`` takes the four modes (unknown falls back to endnote);
    ``?notes=`` absent follows the audience: on for dev, off for external."""
    import precis.export.docx as docx_mod

    seen: list[dict[str, object]] = []

    def fake_report(store, ref, **kw):
        return DraftRetractionReport(papers=[])

    def fake_export_docx(store, ref, *, target_path, citations="plain", **kw):
        seen.append({"citations": citations, **kw})
        target_path.write_bytes(b"PK\x03\x04fake-docx")
        (target_path.parent / "supplement.zip").write_bytes(b"PK\x05\x06" + bytes(18))
        return docx_mod.DocxResult(path=target_path, cited_slugs=[])

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    monkeypatch.setattr(docx_mod, "export_docx", fake_export_docx)
    r = draft_client.get("/drafts/nt/export.docx?" + query)
    assert r.status_code == 200
    assert seen[-1]["citations"] == citations
    assert seen[-1]["research_notes"] is notes


@pytest.mark.parametrize(
    ("query", "labels"),
    [
        ("", "short"),
        ("labels=full", "full"),
        ("labels=short", "short"),
        ("labels=bogus", "short"),
        ("labels=", "short"),
    ],
)
def test_export_docx_route_parses_labels(
    draft_client: TestClient, monkeypatch, query: str, labels: str
) -> None:
    """``?labels=full`` opts into the spelled-out cross-reference labels;
    the default and any unknown value fall back to ``short`` (the raw
    query text never reaches the exporter)."""
    import precis.export.docx as docx_mod

    seen: list[dict[str, object]] = []

    def fake_report(store, ref, **kw):
        return DraftRetractionReport(papers=[])

    def fake_export_docx(store, ref, *, target_path, citations="plain", **kw):
        seen.append({"citations": citations, **kw})
        target_path.write_bytes(b"PK\x03\x04fake-docx")
        return docx_mod.DocxResult(path=target_path, cited_slugs=[])

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    monkeypatch.setattr(docx_mod, "export_docx", fake_export_docx)
    r = draft_client.get("/drafts/nt/export.docx?" + query)
    assert r.status_code == 200
    assert seen[-1]["xref_labels"] == labels


def test_export_docx_route_unbuilt_mode_is_an_input_error(
    draft_client: TestClient, monkeypatch
) -> None:
    """The real exporter refuses a named-but-unbuilt mode; the route turns
    that into its input-error page rather than a 500."""
    import precis.export as export

    monkeypatch.setattr(export, "IMPLEMENTED_CITATION_MODES", ("endnote", "plain"))

    def fake_report(store, ref, **kw):
        return DraftRetractionReport(papers=[])

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    r = draft_client.get("/drafts/nt/export.docx?citations=zotero")
    assert r.status_code == 422
    assert "not available yet" in r.text


def test_pdf_cache_dir_separates_nolinks_builds() -> None:
    """A ``?links=0`` submission PDF caches apart from the linked build of
    the same version, so neither variant is served for the other."""
    from precis_web.routes import drafts as drafts_mod

    linked = drafts_mod._pdf_cache_dir(7, "12.34")
    plain = drafts_mod._pdf_cache_dir(7, "12.34", links=False)
    assert linked != plain
    assert plain.name.endswith("-nolinks")
    noclaims = drafts_mod._pdf_cache_dir(7, "12.34", claims=False)
    assert noclaims not in (linked, plain) and noclaims.name.endswith("-noclaims")


def test_export_docx_soft_status_does_not_block(
    draft_client: TestClient, monkeypatch
) -> None:
    """``corrected`` / ``expression_of_concern`` annotate but never block —
    the export proceeds with no override needed."""
    import precis.export.docx as docx_mod

    def fake_report(store, ref, **kw):
        return DraftRetractionReport(
            papers=[_cited("smith2024", "corrected", checked_at="2026-01-01")],
        )

    def fake_export_docx(store, ref, *, target_path, citations="plain", **_kw):
        target_path.write_bytes(b"PK\x03\x04fake-docx")
        return docx_mod.DocxResult(path=target_path, cited_slugs=["smith2024"])

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    monkeypatch.setattr(docx_mod, "export_docx", fake_export_docx)
    r = draft_client.get("/drafts/nt/export.docx")
    assert r.status_code == 200


def test_export_docx_unchecked_does_not_block(
    draft_client: TestClient, monkeypatch
) -> None:
    """A cite nobody has ever checked (``checked_at is None``) is a warning,
    never a block — most cites live here under the sparse trigger model."""
    import precis.export.docx as docx_mod

    def fake_report(store, ref, **kw):
        return DraftRetractionReport(
            papers=[_cited("smith2024", None, checked_at=None)]
        )

    def fake_export_docx(store, ref, *, target_path, citations="plain", **_kw):
        target_path.write_bytes(b"PK\x03\x04fake-docx")
        return docx_mod.DocxResult(path=target_path, cited_slugs=["smith2024"])

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    monkeypatch.setattr(docx_mod, "export_docx", fake_export_docx)
    r = draft_client.get("/drafts/nt/export.docx")
    assert r.status_code == 200


def test_export_docx_override_records_trace_in_sources_appendix(
    draft_client: TestClient, monkeypatch
) -> None:
    """``?sources=1&ignore_retractions=1`` forwards the overridden
    ``CitedPaper``(s) into ``build_sources_zip`` — the artifact-level trace
    ``docs/backlog/retraction-override-appendix-trace.md`` shipped for
    (without ``?sources=1`` there's no appendix to record it in — see the
    plain-override test above, which asserts only the log line fires)."""
    import precis.export.docx as docx_mod
    import precis.export.sources as src_mod

    def fake_report(store, ref, **kw):
        return DraftRetractionReport(
            papers=[_cited("smith2024", "retracted", checked_at="2026-01-01")],
        )

    def fake_export_docx(store, ref, *, target_path, citations="plain", **_kw):
        target_path.write_bytes(b"PK\x03\x04fake-docx")
        return docx_mod.DocxResult(path=target_path, cited_slugs=["smith2024"])

    captured: dict[str, Any] = {}

    def fake_zip(store, ref, out_path, **kw):
        import zipfile

        captured.update(kw)
        with zipfile.ZipFile(out_path, "w") as zf:
            zf.writestr("manifest.txt", "x")
        return src_mod.ZipResult(path=out_path, bundle=src_mod.SourceBundle())

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    monkeypatch.setattr(docx_mod, "export_docx", fake_export_docx)
    monkeypatch.setattr(src_mod, "build_sources_zip", fake_zip)
    r = draft_client.get("/drafts/nt/export.docx?sources=1&ignore_retractions=1")
    assert r.status_code == 200
    assert [p.slug for p in captured["retraction_override"]] == ["smith2024"]


def test_export_pdf_dispatches_with_retracted_citation(
    draft_client: TestClient, draft_runtime: FakeRuntime, monkeypatch
) -> None:
    """A retracted citation is carried into the PDF export job."""

    def fake_report(store, ref, **kw):
        assert kw.get("check", False) is False
        return DraftRetractionReport(
            papers=[_cited("smith2024", "retracted", checked_at="2026-01-01")],
        )

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    r = draft_client.post("/drafts/nt/export.pdf", follow_redirects=False)
    assert r.status_code == 303
    verb, args = draft_runtime.calls[-1]
    assert verb == "put" and args["job_type"] == "draft_export"
    assert "ignore_retractions" not in args["params"]


def test_export_pdf_override_dispatches_job(
    draft_client: TestClient, draft_runtime: FakeRuntime, monkeypatch
) -> None:
    """The ``ignore_retractions`` form field overrides the block and the
    ``draft_export`` job is enqueued as usual."""

    def fake_report(store, ref, **kw):
        return DraftRetractionReport(
            papers=[_cited("smith2024", "retracted", checked_at="2026-01-01")],
        )

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    r = draft_client.post(
        "/drafts/nt/export.pdf",
        data={"ignore_retractions": "1"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    verb, args = draft_runtime.calls[-1]
    assert verb == "put" and args["job_type"] == "draft_export"
    # the job carries the override flag so it can re-derive the report and
    # record the trace in the sources appendix (see draft_export.py::_dispatch)
    assert args["params"]["ignore_retractions"] is True


@pytest.mark.parametrize("scope", ["all", "stale", "none"])
def test_export_pdf_threads_retraction_scope(
    draft_client: TestClient,
    draft_runtime: FakeRuntime,
    monkeypatch: pytest.MonkeyPatch,
    scope: str,
) -> None:
    monkeypatch.setattr(
        retraction_mod,
        "draft_retraction_report",
        lambda *a, **kw: DraftRetractionReport(),
    )
    response = draft_client.post(
        "/drafts/nt/export.pdf",
        data={"retraction_check": scope},
        follow_redirects=False,
    )
    assert response.status_code == 303
    params = draft_runtime.calls[-1][1]["params"]
    if scope == "none":
        assert "retraction_check" not in params
    else:
        assert params["retraction_check"] == scope


def test_export_pdf_no_override_omits_ignore_retractions_param(
    draft_client: TestClient, draft_runtime: FakeRuntime, monkeypatch
) -> None:
    """A clean export (nothing retracted) never sets ``ignore_retractions``
    in the job params — the job's re-derived report would find nothing
    overridden anyway, but the param shouldn't even be there."""

    def fake_report(store, ref, **kw):
        return DraftRetractionReport(papers=[])

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    r = draft_client.post("/drafts/nt/export.pdf", follow_redirects=False)
    assert r.status_code == 303
    verb, args = draft_runtime.calls[-1]
    assert verb == "put" and args["job_type"] == "draft_export"
    assert "ignore_retractions" not in args["params"]


# ─────────────────── shared export preflight (both gates) ──────────────────
# The retraction gate + the figure-clearance gate are now one draft-level
# preflight (``precis.export.preflight.draft_export_preflight``) run by every
# export path, so the "download PDF" link, the ``.docx`` download and the
# PDF-job POST all block (or sail through) identically. The clearance walk is
# stubbed at its module attribute (routes reach it via the preflight, which
# imports the name locally per call) — the same technique the retraction fakes
# above use.

import precis.utils.figure_clearance as clearance_mod
from precis.utils.figure_clearance import ClearanceSummary, FigureClear


def _clean_report(store, ref, **kw):
    """A retraction report that blocks nothing (isolates the figure gate)."""
    return DraftRetractionReport(papers=[])


def _uncleared_fig(dc: str, *, assetless: bool) -> FigureClear:
    return FigureClear(
        dc=dc,
        caption="Fig",
        origin=None if assetless else "third_party",
        cleared=False,
        reason="no image yet" if assetless else "permission not granted",
        assetless=assetless,
    )


def test_pdf_download_reaches_compiler_with_retracted_citation(
    draft_client: TestClient, monkeypatch
) -> None:
    """The download can compile a retracted citation from stored state."""
    import precis.export.compile as compile_mod

    monkeypatch.setattr(compile_mod, "have_latexmk", lambda: False)

    def fake_report(store, ref, **kw):
        assert kw.get("check", False) is False
        return DraftRetractionReport(
            papers=[_cited("smith2024", "retracted", checked_at="2026-01-01")],
        )

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    r = draft_client.get("/drafts/nt/pdf")
    assert r.status_code == 503
    assert "latexmk" in r.text


def test_pdf_download_blocked_when_figure_uncleared(
    draft_client: TestClient, monkeypatch
) -> None:
    """The "download PDF" GET now also applies figure clearance — an
    uncleared figure hard-blocks it, the same gate the worker jobs enforce."""
    monkeypatch.setattr(retraction_mod, "draft_retraction_report", _clean_report)
    monkeypatch.setattr(
        clearance_mod,
        "draft_figure_clearance",
        lambda store, ref_id: ClearanceSummary(
            total=2, uncleared=[_uncleared_fig("dc99", assetless=False)]
        ),
    )
    r = draft_client.get("/drafts/nt/pdf")
    assert r.status_code == 409
    assert "dc99" in r.text
    assert "placeholder_figures" in r.text  # tells the user the waiver name


def test_pdf_download_placeholder_waives_assetless_figure(
    draft_client: TestClient, monkeypatch
) -> None:
    """``?placeholder_figures=1`` waives an image-less block on the PDF
    download too (not just reMarkable): the gate is cleared and the route
    proceeds to compile (503 here — no latexmk — but past the 409)."""
    import precis.export.compile as compile_mod

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", _clean_report)
    monkeypatch.setattr(
        clearance_mod,
        "draft_figure_clearance",
        lambda store, ref_id: ClearanceSummary(
            total=1, uncleared=[_uncleared_fig("dc7", assetless=True)]
        ),
    )
    monkeypatch.setattr(compile_mod, "have_latexmk", lambda: False)
    r = draft_client.get("/drafts/nt/pdf?placeholder_figures=1")
    assert r.status_code == 503  # past the clearance gate, stopped only by tooling
    assert "dc7" not in r.text


def test_export_docx_blocked_when_figure_uncleared(
    draft_client: TestClient, monkeypatch
) -> None:
    """The ``.docx`` download gained figure clearance too (it only checked
    retraction before)."""
    monkeypatch.setattr(retraction_mod, "draft_retraction_report", _clean_report)
    monkeypatch.setattr(
        clearance_mod,
        "draft_figure_clearance",
        lambda store, ref_id: ClearanceSummary(
            total=1, uncleared=[_uncleared_fig("dc8", assetless=False)]
        ),
    )
    r = draft_client.get("/drafts/nt/export.docx")
    assert r.status_code == 409
    assert "dc8" in r.text


def test_export_docx_placeholder_waives_assetless_figure(
    draft_client: TestClient, monkeypatch
) -> None:
    """``?placeholder_figures=1`` waives an image-less block on the ``.docx``
    download — the export proceeds."""
    import precis.export.docx as docx_mod

    def fake_export_docx(
        store,
        ref,
        *,
        target_path,
        citations="plain",
        doc_type=None,
        withheld_figures=frozenset(),
        **_kw,
    ):
        assert withheld_figures == frozenset()  # image-less: nothing withheld
        target_path.write_bytes(b"PK\x03\x04fake-docx")
        return docx_mod.DocxResult(path=target_path, cited_slugs=[])

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", _clean_report)
    monkeypatch.setattr(
        clearance_mod,
        "draft_figure_clearance",
        lambda store, ref_id: ClearanceSummary(
            total=1, uncleared=[_uncleared_fig("dc9", assetless=True)]
        ),
    )
    monkeypatch.setattr(docx_mod, "export_docx", fake_export_docx)
    r = draft_client.get("/drafts/nt/export.docx?placeholder_figures=1")
    assert r.status_code == 200
    assert r.content.startswith(b"PK")


def test_export_docx_placeholder_withholds_licensing_block(
    draft_client: TestClient, monkeypatch
) -> None:
    """Without the flag a licensing block on a real image (``assetless=False``)
    hard-stops; with ``placeholder_figures=1`` the export proceeds and the
    figure's handle reaches the exporter as ``withheld_figures``."""
    import precis.export.docx as docx_mod

    seen: dict = {}

    def fake_export_docx(store, ref, *, target_path, **kw):
        seen.update(kw)
        target_path.write_bytes(b"PK\x03\x04fake-docx")
        return docx_mod.DocxResult(path=target_path, cited_slugs=[])

    monkeypatch.setattr(docx_mod, "export_docx", fake_export_docx)
    monkeypatch.setattr(retraction_mod, "draft_retraction_report", _clean_report)
    monkeypatch.setattr(
        clearance_mod,
        "draft_figure_clearance",
        lambda store, ref_id: ClearanceSummary(
            total=1, uncleared=[_uncleared_fig("dc10", assetless=False)]
        ),
    )
    r = draft_client.get("/drafts/nt/export.docx")
    assert r.status_code == 409
    assert "dc10" in r.text
    assert not seen
    r = draft_client.get("/drafts/nt/export.docx?placeholder_figures=1")
    assert r.status_code == 200
    assert seen["withheld_figures"] == frozenset({"dc10"})


def test_export_pdf_blocked_when_figure_uncleared(
    draft_client: TestClient, draft_runtime: FakeRuntime, monkeypatch
) -> None:
    """The PDF-job POST gates figures at the route now — blocked before any
    job is enqueued (previously only the worker caught it, after dispatch)."""
    monkeypatch.setattr(retraction_mod, "draft_retraction_report", _clean_report)
    monkeypatch.setattr(
        clearance_mod,
        "draft_figure_clearance",
        lambda store, ref_id: ClearanceSummary(
            total=1, uncleared=[_uncleared_fig("dc11", assetless=False)]
        ),
    )
    r = draft_client.post("/drafts/nt/export.pdf", follow_redirects=False)
    assert r.status_code == 409
    assert "dc11" in r.text
    assert draft_runtime.calls == []  # never reached dispatch


def test_export_pdf_threads_placeholder_figures_param(
    draft_client: TestClient, draft_runtime: FakeRuntime, monkeypatch
) -> None:
    """The waiver rides into the ``draft_export`` job params so the worker's
    identical clearance gate lets the same image-less figures through."""
    monkeypatch.setattr(retraction_mod, "draft_retraction_report", _clean_report)
    monkeypatch.setattr(
        clearance_mod,
        "draft_figure_clearance",
        lambda store, ref_id: ClearanceSummary(total=1, uncleared=[]),
    )
    r = draft_client.post(
        "/drafts/nt/export.pdf",
        data={"placeholder_figures": "1"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    verb, args = draft_runtime.calls[-1]
    assert verb == "put" and args["job_type"] == "draft_export"
    assert args["params"]["placeholder_figures"] is True


def test_export_pdf_no_placeholder_omits_the_param(
    draft_client: TestClient, draft_runtime: FakeRuntime, monkeypatch
) -> None:
    """No waiver ⇒ no param — the job default (block image-less figures) stands."""
    monkeypatch.setattr(retraction_mod, "draft_retraction_report", _clean_report)
    monkeypatch.setattr(
        clearance_mod,
        "draft_figure_clearance",
        lambda store, ref_id: ClearanceSummary(total=1, uncleared=[]),
    )
    r = draft_client.post("/drafts/nt/export.pdf", follow_redirects=False)
    assert r.status_code == 303
    verb, args = draft_runtime.calls[-1]
    assert "placeholder_figures" not in args["params"]


def test_retraction_status_route_reads_only_no_network(
    draft_client: TestClient, monkeypatch
) -> None:
    """The passive status route is a pure read (``check=False``) — backs the
    export pane's "N of M never checked" warning without ever touching
    Crossref."""

    def fake_report(store, ref, **kw):
        assert "check" not in kw or kw["check"] is False
        return DraftRetractionReport(
            papers=[
                _cited("smith2024", "retracted", checked_at="2026-01-01"),
                _cited("ghost404", None, checked_at=None),
            ],
        )

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    r = draft_client.get("/drafts/nt/retraction-status")
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["blocks_export"] is False
    assert data["total"] == 2
    assert [p["slug"] for p in data["retracted"]] == ["smith2024"]
    assert [p["slug"] for p in data["unchecked"]] == ["ghost404"]
    # The full cited-paper set (item C) — the export pane's citation-health
    # summary links its leading "N cited papers" segment to this list, not
    # just the retracted/unchecked sublists.
    assert [p["slug"] for p in data["papers"]] == ["smith2024", "ghost404"]


def test_retraction_status_route_surfaces_doi_completeness(
    draft_client: TestClient, monkeypatch
) -> None:
    """DOI completeness/validity (docs/backlog/draft-doi-completeness-check.md)
    rides the same status route JSON — missing DOI and never-validated DOI
    are both first-class, distinct buckets, and neither blocks export."""

    def fake_report(store, ref, **kw):
        return DraftRetractionReport(
            papers=[
                _cited("no-doi", None, doi=None),
                _cited(
                    "has-doi",
                    None,
                    doi="10.1/x",
                    doi_status=None,
                    doi_validated_at=None,
                ),
            ],
        )

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    r = draft_client.get("/drafts/nt/retraction-status")
    assert r.status_code == 200
    data = r.json()
    assert data["blocks_export"] is False
    assert [p["slug"] for p in data["missing_doi"]] == ["no-doi"]
    assert [p["slug"] for p in data["doi_unvalidated"]] == ["has-doi"]
    assert "missing DOI" in data["summary"]
    assert "DOI never validated" in data["summary"]


def test_doi_fetch_action_rotates_targets_and_rereads_all_cites(
    draft_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    refs = {
        1: SimpleNamespace(id=1, slug="first", meta={}),
        2: SimpleNamespace(id=2, slug="arxiv", meta={}),
        3: SimpleNamespace(id=3, slug="stub", meta={"entry_type": "dataset"}),
    }
    ids = {1: {"arxiv": "2501.01234"}, 2: {"arxiv": "2501.01235"}, 3: {}}
    lookups: list[str] = []

    def lookup(identifier: str, *, email: str) -> dict[str, str] | None:
        lookups.append(identifier)
        return (
            {"doi": "10.1234/resolved"} if identifier.endswith("2501.01235") else None
        )

    def write(store: Any, ref_id: int, scheme: str, value: str, **kw: Any) -> bool:
        ids[ref_id][scheme] = value
        return True

    def patch(
        store: Any, ref_id: int, *, meta_patch: dict[str, Any], **kw: Any
    ) -> None:
        refs[ref_id].meta.update(meta_patch)

    view = draft_client.get("/smartdraft/nt")
    assert view.status_code == 200
    assert '@click="fetchMissingDois()"' in view.text
    assert "/drafts/nt/doi-fetch" in view.text

    monkeypatch.setattr(
        retraction_mod, "cited_paper_refs", lambda *a, **kw: (list(refs.values()), [])
    )
    monkeypatch.setattr(drafts_mod, "_RETRACTION_CHECK_CAP", 1)
    monkeypatch.setattr(
        DraftFakeStore,
        "fetch_refs_by_ids",
        lambda self, keys: {i: refs[i] for i in keys},
    )
    monkeypatch.setattr(
        DraftFakeStore,
        "identifiers_for_refs",
        lambda self, keys: {i: ids[i] for i in keys},
    )
    monkeypatch.setattr(DraftFakeStore, "set_ref_identifier", write, raising=False)
    monkeypatch.setattr(DraftFakeStore, "update_paper_fields", patch, raising=False)
    monkeypatch.setattr(openalex_meta, "fetch_openalex_work_by_identifier", lookup)

    first = draft_client.post("/drafts/nt/doi-fetch")
    assert first.status_code == 200
    assert first.json()["doi_fetch"]["attempted"] == 1
    assert doi_fetch.FETCH_ATTEMPTED_KEY in refs[1].meta

    second = draft_client.post("/drafts/nt/doi-fetch")
    assert second.status_code == 200
    data = second.json()
    assert data["total"] == 3
    assert [p["slug"] for p in data["missing_doi"]] == ["first", "stub"]
    assert [p["slug"] for p in data["doi_unvalidated"]] == ["arxiv"]
    assert data["missing_doi"][1]["doi_presence_label"] == "no persistent identifier"
    assert "dataset" in data["missing_doi"][1]["doi_entry_type_note"]
    assert lookups == ["arxiv:2501.01234", "arxiv:2501.01235"]

    reread = draft_client.get("/drafts/nt/retraction-status").json()
    assert reread["missing_doi"] == data["missing_doi"]


def test_retraction_check_route_reports_per_paper_status(
    draft_client: TestClient, monkeypatch
) -> None:
    """The watch button's route: per-paper status back as JSON. The check
    walk itself is stubbed — this test is about the route's contract, not
    Crossref (which the retraction-module's own tests cover)."""

    def fake_cited_paper_refs(store, ref, **kw):
        return (
            [
                SimpleNamespace(id=1, slug="smith2024", retraction_checked_at=None),
                SimpleNamespace(
                    id=2, slug="corrected-paper", retraction_checked_at=None
                ),
            ],
            [],
        )

    def fake_report(store, ref, *, cited_slugs=None, check=False, force=False, **kw):
        assert check is True  # the button DOES live-check
        return DraftRetractionReport(
            papers=[
                _cited("smith2024", "retracted", checked_at="2026-01-01"),
                _cited("corrected-paper", "corrected", checked_at="2026-01-01"),
            ],
            checked=True,
        )

    monkeypatch.setattr(retraction_mod, "cited_paper_refs", fake_cited_paper_refs)
    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    r = draft_client.post("/drafts/nt/retraction-check")
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["checked"] is True
    assert [p["slug"] for p in data["retracted"]] == ["smith2024"]
    assert [p["slug"] for p in data["soft"]] == ["corrected-paper"]
    assert data["truncated"] is False
    assert data["checked_now"] == 2


def test_retraction_check_route_rotates_through_a_capped_draft(
    draft_client: TestClient, monkeypatch
) -> None:
    """A draft with more cites than the per-press cap must hand the walk the
    *neediest* cites, and still report on all of them.

    The bug this pins: the route used to slice ``refs[:cap]``, so every press
    re-picked the same head — those came back TTL-fresh, later presses were
    no-ops, and the tail was unreachable through the only user-facing trigger
    there is (observed on a 95-cite draft in prod, 2026-08-12).
    """
    seen: dict = {}
    now = datetime.now(UTC)

    def fake_cited_paper_refs(store, ref, **kw):
        # Head is freshly checked, tail never was — a head slice would pick
        # exactly the wrong two.
        return (
            [
                SimpleNamespace(id=1, slug="fresh-a", retraction_checked_at=now),
                SimpleNamespace(id=2, slug="fresh-b", retraction_checked_at=now),
                SimpleNamespace(id=3, slug="never-c", retraction_checked_at=None),
                SimpleNamespace(id=4, slug="never-d", retraction_checked_at=None),
            ],
            [],
        )

    def fake_report(store, ref, *, cited_slugs=None, check_slugs=None, **kw):
        seen["cited_slugs"] = list(cited_slugs or [])
        seen["check_slugs"] = list(check_slugs or [])
        return DraftRetractionReport(
            papers=[_cited(s, None, checked_at=None) for s in (cited_slugs or [])],
            checked=True,
        )

    monkeypatch.setattr(retraction_mod, "cited_paper_refs", fake_cited_paper_refs)
    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    monkeypatch.setattr(drafts_mod, "_RETRACTION_CHECK_CAP", 2)

    r = draft_client.post("/drafts/nt/retraction-check")
    assert r.status_code == 200
    data = r.json()

    # Only the never-checked pair went to Crossref...
    assert seen["check_slugs"] == ["never-c", "never-d"]
    # ...but the report — and so the pane's "N of M" prompt — covers all four.
    assert seen["cited_slugs"] == ["fresh-a", "fresh-b", "never-c", "never-d"]
    assert data["total"] == 4
    assert data["truncated"] is True
    assert data["truncated_total"] == 4
    assert data["checked_now"] == 2
    assert "press again to continue" in data["summary"]


def test_retraction_check_route_force_flag_passed_through(
    draft_client: TestClient, monkeypatch
) -> None:
    """``force=1`` reaches ``draft_retraction_report`` — otherwise pressing
    the button twice in a day is a silent no-op (TTL short-circuit)."""
    seen = {}

    def fake_cited_paper_refs(store, ref, **kw):
        return (
            [SimpleNamespace(id=1, slug="smith2024", retraction_checked_at=None)],
            [],
        )

    def fake_report(store, ref, *, cited_slugs=None, check=False, force=False, **kw):
        seen["force"] = force
        return DraftRetractionReport(
            papers=[_cited("smith2024", None, checked_at="2026-01-01")], checked=True
        )

    monkeypatch.setattr(retraction_mod, "cited_paper_refs", fake_cited_paper_refs)
    monkeypatch.setattr(retraction_mod, "draft_retraction_report", fake_report)
    draft_client.post("/drafts/nt/retraction-check", data={"force": "1"})
    assert seen["force"] is True


def _fake_signed_in_user(login: str = "reto"):
    """A ``current_user`` stand-in for a signed-in ``WebUser`` — the
    credential is per-user only now, so every "gate is open" test needs a
    concrete login to pair a device against."""
    from precis.users import WebUser

    def _fake_user(request):
        return WebUser(
            id=1,
            login=login,
            abbrev="rs",
            full_name=None,
            email=None,
            disabled_at=None,
            last_login_at=None,
            created_at=None,
            updated_at=None,
        )

    return _fake_user


def _arm_paired_device(monkeypatch, login: str = "reto") -> None:
    """Sign ``login`` in and pair their own reMarkable device — there is no
    deployment-wide fallback secret to arm instead, so opening the gate in a
    test always means a per-user vault entry."""
    from precis import secrets as vault_mod

    monkeypatch.setattr(drafts_mod, "current_user", _fake_signed_in_user(login))
    box = {f"REMARKABLE_RMAPI_CONFIG:{login}": "devicetoken: t\n"}
    monkeypatch.setattr(vault_mod, "is_available", lambda n, *, store=None: n in box)


def test_remarkable_send_falls_back_to_draft_ref_when_no_project(
    tmp_path, monkeypatch
) -> None:
    """The reMarkable send must not 400 on a project-less draft either — same
    draft-ref fallback as export. (Signed in + paired so the gate opens.)"""
    _arm_paired_device(monkeypatch)
    runtime = FakeRuntime(_NoProjectStore())
    app = create_app(
        runtime=runtime, web_config=WebConfig(auth_required=False, corpus_dir=tmp_path)
    )
    r = TestClient(app).post("/drafts/nt/remarkable", follow_redirects=False)
    assert r.status_code == 303
    verb, args = runtime.calls[-1]
    assert verb == "put" and args["job_type"] == "remarkable_send"
    assert args["parent_id"] == 500  # the draft ref itself


def test_remarkable_send_400s_without_credential(
    draft_client: TestClient, monkeypatch
) -> None:
    """No device credential → the route declines (the button is hidden, but a
    stale page must not enqueue a doomed job)."""
    r = draft_client.post("/drafts/nt/remarkable", follow_redirects=False)
    assert r.status_code == 400


def test_remarkable_send_signed_out_400s_even_with_a_global_secret(
    draft_client: TestClient, monkeypatch
) -> None:
    """A legacy deployment-wide-shaped secret must not open the gate for a
    signed-out request — the credential is per-user only, and signing out
    means there is no login to resolve one against."""
    monkeypatch.setenv("REMARKABLE_RMAPI_CONFIG", "devicetoken: leftover-global\n")
    monkeypatch.setenv("REMARKABLE_TOKEN", "leftover-global")
    r = draft_client.post("/drafts/nt/remarkable", follow_redirects=False)
    assert r.status_code == 400


def test_remarkable_send_threads_the_signed_in_login_into_job_params(
    draft_client: TestClient, draft_runtime: FakeRuntime, monkeypatch
) -> None:
    """A signed-in user's login rides the job so it resolves *their* paired
    device — proves the route reads ``current_user`` and forwards it as
    ``params.user``. There is no global credential to gate on instead."""
    _arm_paired_device(monkeypatch)

    r = draft_client.post("/drafts/nt/remarkable", follow_redirects=False)
    assert r.status_code == 303
    verb, args = draft_runtime.calls[-1]
    assert verb == "put" and args["job_type"] == "remarkable_send"
    assert args["params"]["user"] == "reto"
    # Login-scoped idem_key — a signed-in user's send must not coalesce
    # with another user's (or the shared) send of the same draft.
    assert args["idem_key"] == "remarkable_send:nt:reto"


def test_remarkable_send_threads_the_placeholder_figures_checkbox(
    draft_client: TestClient, draft_runtime: FakeRuntime, monkeypatch
) -> None:
    """The "allow placeholder figures" checkbox rides the job as
    ``params.placeholder_figures`` when checked ("1"), and is ABSENT — not
    False — when the hidden input posts empty (unchecked)."""
    _arm_paired_device(monkeypatch)
    r = draft_client.post(
        "/drafts/nt/remarkable",
        data={"placeholder_figures": "1"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    verb, args = draft_runtime.calls[-1]
    assert verb == "put" and args["job_type"] == "remarkable_send"
    assert args["params"]["placeholder_figures"] is True
    r = draft_client.post(
        "/drafts/nt/remarkable",
        data={"placeholder_figures": ""},
        follow_redirects=False,
    )
    assert r.status_code == 303
    _verb, args = draft_runtime.calls[-1]
    assert "placeholder_figures" not in args["params"]


def test_remarkable_papers_send_enqueues_the_right_job(
    draft_client: TestClient, draft_runtime: FakeRuntime, monkeypatch
) -> None:
    """The "papers → reMarkable" button starts a ``remarkable_papers_send``
    job, not ``remarkable_send`` — no export/compile involved."""
    _arm_paired_device(monkeypatch)
    r = draft_client.post("/drafts/nt/remarkable-papers", follow_redirects=False)
    assert r.status_code == 303
    verb, args = draft_runtime.calls[-1]
    assert verb == "put" and args["job_type"] == "remarkable_papers_send"
    assert args["params"]["draft"] == "nt"
    assert args["params"]["user"] == "reto"
    assert args["idem_key"] == "remarkable_papers_send:nt:reto"


def test_remarkable_papers_send_400s_without_credential(
    draft_client: TestClient, monkeypatch
) -> None:
    """No device credential → the route declines (the button is hidden, but a
    stale page must not enqueue a doomed job)."""
    r = draft_client.post("/drafts/nt/remarkable-papers", follow_redirects=False)
    assert r.status_code == 400


def test_remarkable_papers_send_threads_the_signed_in_login_into_job_params(
    draft_client: TestClient, draft_runtime: FakeRuntime, monkeypatch
) -> None:
    """A signed-in user's login rides the job, same as remarkable_send."""
    _arm_paired_device(monkeypatch)

    r = draft_client.post("/drafts/nt/remarkable-papers", follow_redirects=False)
    assert r.status_code == 303
    verb, args = draft_runtime.calls[-1]
    assert verb == "put" and args["job_type"] == "remarkable_papers_send"
    assert args["params"]["user"] == "reto"
    assert args["idem_key"] == "remarkable_papers_send:nt:reto"


def test_remarkable_reading_send_enqueues_the_right_job(
    draft_client: TestClient, draft_runtime: FakeRuntime, monkeypatch
) -> None:
    """The "reading → reMarkable" button starts a ``remarkable_reading_send``
    job, not ``remarkable_papers_send`` — per-source typeset, not a raw
    PDF push."""
    _arm_paired_device(monkeypatch)
    r = draft_client.post("/drafts/nt/remarkable-reading", follow_redirects=False)
    assert r.status_code == 303
    verb, args = draft_runtime.calls[-1]
    assert verb == "put" and args["job_type"] == "remarkable_reading_send"
    assert args["params"]["draft"] == "nt"
    assert args["params"]["user"] == "reto"
    assert args["idem_key"] == "remarkable_reading_send:nt:reto"


def test_remarkable_reading_send_400s_without_credential(
    draft_client: TestClient, monkeypatch
) -> None:
    """No device credential → the route declines (the button is hidden, but a
    stale page must not enqueue a doomed job)."""
    r = draft_client.post("/drafts/nt/remarkable-reading", follow_redirects=False)
    assert r.status_code == 400


def test_remarkable_reading_send_threads_the_signed_in_login_into_job_params(
    draft_client: TestClient, draft_runtime: FakeRuntime, monkeypatch
) -> None:
    """A signed-in user's login rides the job, same as remarkable_send."""
    _arm_paired_device(monkeypatch)

    r = draft_client.post("/drafts/nt/remarkable-reading", follow_redirects=False)
    assert r.status_code == 303
    verb, args = draft_runtime.calls[-1]
    assert verb == "put" and args["job_type"] == "remarkable_reading_send"
    assert args["params"]["user"] == "reto"
    assert args["idem_key"] == "remarkable_reading_send:nt:reto"


# ── hand-driven working set: pen/eye marks + request-ws ──


class WsFakeStore(DraftFakeStore):
    """DraftFakeStore that actually *persists* the sticky working set meta and
    resolves ``dc<id>`` chunk handles (the real store's ``get_draft_chunk``
    contract), so the pen/eye routes round-trip."""

    def __init__(self) -> None:
        super().__init__()
        self._ref_meta: dict[int, dict] = {}

    def get_draft_chunk(self, handle, *, kind="draft"):
        from precis.utils import handle_registry

        p = handle_registry.parse(handle)
        if p and p[1]:  # dc<id> universal chunk handle → look up by chunk_id
            return next((c for c in self._chunks if c.chunk_id == p[2]), None)
        return super().get_draft_chunk(handle)

    def stamp_ref_meta(self, ref_id, updates, *, conn=None):
        super().stamp_ref_meta(ref_id, updates)  # keeps meta_writes for other tests
        self._ref_meta.setdefault(ref_id, {}).update(updates)

    def fetch_refs_by_ids(self, ids, *, include_deleted=False):
        base = super().fetch_refs_by_ids(ids, include_deleted=include_deleted)
        if 500 in ids and 500 not in base:
            base[500] = SimpleNamespace(
                id=500,
                kind="draft",
                title="Nano draft",
                meta=self._ref_meta.get(500, {}),
                retired_at=None,
            )
        return base


def _ws_client(tmp_path):
    rt = FakeRuntime(WsFakeStore())
    app = create_app(
        runtime=rt, web_config=WebConfig(auth_required=False, corpus_dir=tmp_path)
    )
    return rt, TestClient(app)


def test_marks_pen_round_trips_and_auto_opens_an_eye(tmp_path) -> None:
    _rt, client = _ws_client(tmp_path)
    r = client.post("/drafts/nt/marks", json={"op": "pen", "handles": ["dc2"]})
    assert r.status_code == 200
    marks = r.json()["marks"]
    assert "dc2" in marks["pens"]
    assert any(e["handle"] == "dc2" for e in marks["eyes"])  # pen implies eye


def test_marks_clear_wipes_the_set(tmp_path) -> None:
    _rt, client = _ws_client(tmp_path)
    client.post("/drafts/nt/marks", json={"op": "pen", "handles": ["dc2"]})
    r = client.post("/drafts/nt/marks", json={"op": "clear"})
    assert r.json()["marks"] == {"pens": [], "eyes": []}


def test_request_ws_422_without_any_marks(tmp_path) -> None:
    _rt, client = _ws_client(tmp_path)
    r = client.post("/drafts/nt/request-ws", json={"text": "tighten"})
    assert r.status_code == 422


def test_request_ws_falls_back_to_focus_anchor_when_nothing_pinned(tmp_path) -> None:
    # Nothing pinned + a focus anchor → the request still files, anchored on the
    # current para (no working_set) so the ask "just works on the current context".
    rt, client = _ws_client(tmp_path)
    r = client.post("/drafts/nt/request-ws", json={"text": "tighten", "anchor": "dc2"})
    assert r.status_code == 200 and r.json()["ok"]
    verb, args = rt.calls[-1]
    assert verb == "put"
    assert args["meta"]["anchor"] == "dc2"  # the dc<id> form (gr553306)
    assert "working_set" not in args["meta"]  # anchor-only, no working set


def test_request_ws_files_todo_carrying_the_working_set(tmp_path) -> None:
    rt, client = _ws_client(tmp_path)
    client.post("/drafts/nt/marks", json={"op": "pen", "handles": ["dc2"]})
    r = client.post(
        "/drafts/nt/request-ws", json={"text": "tighten this", "model": "opus"}
    )
    assert r.status_code == 200 and r.json()["ok"]
    verb, args = rt.calls[-1]
    assert verb == "put" and args["kind"] == "todo"
    assert args["parent_id"] == 1  # the draft-of project
    assert args["meta"]["working_set"]["edit_hint"] == ["dc2"]  # the pen hint
    assert args["meta"]["anchor"] == "dc2"  # the dc<id> form (gr553306)
    assert "llm_select" not in args["meta"]  # no structured knob → no dict
    assert args["prio"] == 3  # human-authored ask jumps the default queue


def test_request_ws_defaults_to_big_tier_when_model_omitted(tmp_path) -> None:
    """Product decision: default is 'big' (local-first), not the legacy
    'opus'."""
    rt, client = _ws_client(tmp_path)
    r = client.post("/drafts/nt/request-ws", json={"text": "tighten", "anchor": "dc2"})
    assert r.status_code == 200 and r.json()["ok"]
    _verb, args = rt.calls[-1]
    assert args["meta"]["llm_tier"] == "big"


def test_request_ws_threads_structured_selection_onto_llm_select(tmp_path) -> None:
    rt, client = _ws_client(tmp_path)
    r = client.post(
        "/drafts/nt/request-ws",
        json={
            "text": "tighten",
            "anchor": "dc2",
            "placement": "local",
            "reasoning": "high",
            "temperature": 0.4,
        },
    )
    assert r.status_code == 200 and r.json()["ok"]
    _verb, args = rt.calls[-1]
    assert args["meta"]["llm_select"] == {
        "placement": "local",
        "thinking": True,
        "effort": "high",
        "temperature": 0.4,
    }


def test_request_ws_surfaces_the_eye_cap_overflow_note(tmp_path) -> None:
    """gr55762: when the curated eye set overflows ``_EYE_CAP`` on save, the
    response carries the "+N more not eyed" note (not just buried in
    ``meta.working_set`` where nothing renders it to the caller)."""
    from precis_web import draft_eyes

    rt, client = _ws_client(tmp_path)
    n = draft_eyes._EYE_CAP + 5
    handles = [f"dc{9000 + i}" for i in range(n)]
    r = client.post("/drafts/nt/marks", json={"op": "eye", "handles": handles})
    assert r.status_code == 200
    r = client.post("/drafts/nt/request-ws", json={"text": "tighten"})
    assert r.status_code == 200 and r.json()["ok"]
    assert r.json()["note"] == draft_eyes.capped_note(n - draft_eyes._EYE_CAP)
    verb, args = rt.calls[-1]
    assert verb == "put"
    assert args["meta"]["working_set"]["note"] == r.json()["note"]


def test_request_ws_omits_note_when_under_the_cap(tmp_path) -> None:
    rt, client = _ws_client(tmp_path)
    client.post("/drafts/nt/marks", json={"op": "pen", "handles": ["dc2"]})
    r = client.post("/drafts/nt/request-ws", json={"text": "tighten this"})
    assert r.status_code == 200 and r.json()["ok"]
    assert "note" not in r.json()


def test_request_ws_junk_knobs_leave_llm_select_absent(tmp_path) -> None:
    """A websocket ask must not 500 on a junk knob — it just degrades to no
    ``llm_select`` at all."""
    rt, client = _ws_client(tmp_path)
    r = client.post(
        "/drafts/nt/request-ws",
        json={
            "text": "tighten",
            "anchor": "dc2",
            "placement": "moon",
            "reasoning": "extreme",
            "temperature": "hot",
        },
    )
    assert r.status_code == 200 and r.json()["ok"]
    _verb, args = rt.calls[-1]
    assert "llm_select" not in args["meta"]


def test_request_ws_focus_anchor_outranks_a_context_eye(tmp_path) -> None:
    """gr553306: the block the request was typed on (the caller's focus)
    wins over a bare context *eye* — the request must land where the user
    pointed, not where the working set happened to park an eye."""
    rt, client = _ws_client(tmp_path)
    client.post("/drafts/nt/marks", json={"op": "eye", "handles": ["dc3"]})
    r = client.post("/drafts/nt/request-ws", json={"text": "tighten", "anchor": "dc2"})
    assert r.status_code == 200 and r.json()["ok"]
    _verb, args = rt.calls[-1]
    assert args["meta"]["anchor"] == "dc2"


def test_request_ws_dead_focus_anchor_is_a_visible_422(tmp_path) -> None:
    """gr553306: a caller-supplied anchor that resolves to no live block of
    this draft must not mint an unanchored todo — a visible error instead
    of a silent 200."""
    rt, client = _ws_client(tmp_path)
    r = client.post(
        "/drafts/nt/request-ws", json={"text": "tighten", "anchor": "dc999"}
    )
    assert r.status_code == 422 and not r.json()["ok"]
    assert "dc999" in r.json()["error"]
    assert not [c for c in rt.calls if c[0] == "put"]


def test_request_ws_dispatch_error_surfaces_not_silent_200(tmp_path) -> None:
    """gr553306: when the ``put`` dispatch reports a failure, the route
    answers with the error — never ``ok: true`` with nothing minted."""
    rt, client = _ws_client(tmp_path)
    rt.error_verbs.add("put")
    r = client.post("/drafts/nt/request-ws", json={"text": "tighten", "anchor": "dc2"})
    assert r.status_code == 400 and not r.json()["ok"]
    assert "rejected by handler" in r.json()["error"]


def test_request_ws_dispatch_raise_is_a_logged_502(
    tmp_path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """gr553306: an unexpected dispatch exception answers 502 and logs the
    draft and the anchor it was filing on — the failure is never silent."""
    rt, client = _ws_client(tmp_path)

    def boom(verb, args, **_kw):
        raise RuntimeError("handler blew up")

    monkeypatch.setattr(rt, "dispatch_with_status", boom)
    with caplog.at_level("ERROR", logger="precis_web.routes.drafts"):
        r = client.post(
            "/drafts/nt/request-ws", json={"text": "tighten", "anchor": "dc2"}
        )
    assert r.status_code == 502 and not r.json()["ok"]
    assert "nt" in caplog.text and "dc2" in caplog.text


def test_request_ws_dedups_an_identical_recent_request(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQWS2: the same text on the same anchor inside the 60 s window
    returns the existing todo — a second POST mints nothing."""
    rt, client = _ws_client(tmp_path)
    monkeypatch.setattr(
        rt.store,
        "anchored_todos",
        lambda handles: {
            "dc2": [
                {
                    "ref_id": 77,
                    "title": "tighten",
                    "request": "tighten",
                    "request_sha": _request_sha("tighten"),
                    "status": "open",
                    "created_at": datetime.now(UTC),
                }
            ]
        },
    )
    r = client.post("/drafts/nt/request-ws", json={"text": "tighten", "anchor": "dc2"})
    assert r.status_code == 200 and r.json()["ok"]
    assert r.json()["dedup"] is True
    assert r.json()["todo"] == 77
    assert r.json()["state"] == "queued"
    assert not [c for c in rt.calls if c[0] == "put"]


def test_request_ws_same_text_on_a_different_anchor_mints(
    tmp_path, monkeypatch
) -> None:
    """REQWS2 boundary: the dedup keys on (anchor, text) — the same text
    fired at a *different* block is a new request, not a retry."""
    rt, client = _ws_client(tmp_path)
    monkeypatch.setattr(
        rt.store,
        "anchored_todos",
        lambda handles: {
            "dc3": [
                {
                    "ref_id": 77,
                    "title": "tighten",
                    "request": "tighten",
                    "request_sha": _request_sha("tighten"),
                    "status": "open",
                    "created_at": datetime.now(UTC),
                }
            ]
        },
    )
    r = client.post("/drafts/nt/request-ws", json={"text": "tighten", "anchor": "dc2"})
    assert r.status_code == 200 and r.json()["ok"]
    assert "dedup" not in r.json()
    assert rt.calls[-1][0] == "put"


def test_request_ws_stale_identical_request_mints_again(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQWS2 boundary: outside the 60 s window an identical request is a
    fresh ask, not a replay."""
    rt, client = _ws_client(tmp_path)
    old = datetime.now(UTC) - timedelta(seconds=120)
    monkeypatch.setattr(
        rt.store,
        "anchored_todos",
        lambda handles: {
            "dc2": [
                {
                    "ref_id": 77,
                    "title": "tighten",
                    "request": "tighten",
                    "request_sha": _request_sha("tighten"),
                    "status": "open",
                    "created_at": old,
                }
            ]
        },
    )
    r = client.post("/drafts/nt/request-ws", json={"text": "tighten", "anchor": "dc2"})
    assert r.status_code == 200 and r.json()["ok"]
    assert "dedup" not in r.json()
    assert rt.calls[-1][0] == "put"


def test_request_ws_multiline_requests_sharing_a_first_line_both_mint(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQWS3: the dedup keys on the FULL request text (``meta.request_sha``)
    — two multi-line requests that share only a first line are different
    asks, so the second one's instructions mint their own todo instead of
    being swallowed by the first-line dedup."""
    rt, client = _ws_client(tmp_path)
    text_a = "tighten\ndrop the second paragraph"
    monkeypatch.setattr(
        rt.store,
        "anchored_todos",
        lambda handles: {
            "dc2": [
                {
                    "ref_id": 77,
                    "title": "tighten",
                    "request": "tighten",
                    "request_sha": _request_sha(text_a),
                    "status": "open",
                    "created_at": datetime.now(UTC),
                }
            ]
        },
    )
    text_b = "tighten\nexpand the figure caption instead"
    r = client.post("/drafts/nt/request-ws", json={"text": text_b, "anchor": "dc2"})
    assert r.status_code == 200 and r.json()["ok"]
    assert "dedup" not in r.json()
    verb, args = rt.calls[-1]
    assert verb == "put" and args["text"] == text_b
    assert args["meta"]["request_sha"] == _request_sha(text_b)
    # …and an exact replay of the first request still dedups onto its todo.
    r2 = client.post("/drafts/nt/request-ws", json={"text": text_a, "anchor": "dc2"})
    assert r2.json()["dedup"] is True and r2.json()["todo"] == 77
    assert len([c for c in rt.calls if c[0] == "put"]) == 1


@pytest.mark.parametrize(
    "inactive",
    [
        {"failed": True, "fail_reason": "tick blew up"},
        {"status": "done", "done": True},
        {"status": "won't-do", "done": True},
    ],
    ids=["failed", "done", "wont-do"],
)
def test_request_ws_identical_to_an_inactive_request_mints_anew(
    tmp_path, monkeypatch: pytest.MonkeyPatch, inactive: dict
) -> None:
    """REQWS3: the dedup matches only an *active* request (queued or
    running) — an identical ask on top of a failed/done/won't-do row is a
    new request, not a retry of a settled todo."""
    rt, client = _ws_client(tmp_path)
    text = "tighten the methods section"
    row = {
        "ref_id": 77,
        "title": text,
        "request": text,
        "request_sha": _request_sha(text),
        "status": "open",
        "created_at": datetime.now(UTC),
        **inactive,
    }
    monkeypatch.setattr(rt.store, "anchored_todos", lambda handles: {"dc2": [row]})
    r = client.post("/drafts/nt/request-ws", json={"text": text, "anchor": "dc2"})
    assert r.status_code == 200 and r.json()["ok"]
    assert "dedup" not in r.json()
    assert rt.calls[-1][0] == "put"


def test_request_ws_concurrent_identical_posts_mint_once(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQWS3: two near-simultaneous POSTs of the same request — the
    check-then-mint gap is guarded, so only the first bills a todo and the
    second returns its result as a dedup (a direct call to the route —
    the ``_REQUEST_INFLIGHT`` slot is the thing under test)."""
    rt = FakeRuntime(WsFakeStore())
    app = create_app(
        runtime=rt, web_config=WebConfig(auth_required=False, corpus_dir=tmp_path)
    )
    dispatched = 0

    async def slow_dispatch(request, verb, args, **_kw):
        nonlocal dispatched
        dispatched += 1
        await asyncio.sleep(0.2)  # hold the mint open so the rival lands mid-flight
        return ("created todo td123 — queued", False)

    monkeypatch.setattr(drafts_routes, "await_dispatch", slow_dispatch)

    def _post(payload: dict) -> Request:
        body = json.dumps(payload).encode("utf-8")
        sent = False

        async def receive():
            nonlocal sent
            if sent:
                return {"type": "http.request", "body": b"", "more_body": False}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/drafts/nt/request-ws",
                "app": app,
                "headers": [],
                "state": {},
            },
            receive,
        )

    payload = {"text": "tighten the methods", "anchor": "dc2"}

    async def _both():
        return await asyncio.gather(
            drafts_routes.request_change_ws(_post(payload), "nt"),
            drafts_routes.request_change_ws(_post(payload), "nt"),
        )

    r1, r2 = asyncio.run(_both())
    b1, b2 = json.loads(r1.body), json.loads(r2.body)
    assert dispatched == 1
    assert b1["ok"] and b2["ok"]
    assert b1["todo"] == b2["todo"] == 123
    assert (b1.get("dedup"), b2.get("dedup")).count(True) == 1


def test_request_ws_mints_one_anchored_todo_under_project(
    store, runtime_with_store, tmp_path
) -> None:
    """DB/request path (gr553306): POST on a block mints exactly one todo
    anchored on that block's ``dc<id>``, parented on the draft's project —
    the request cannot silently vanish. The response carries its ref_id
    (REQWS2) so the client can badge immediately."""
    proj = store.insert_ref(kind="todo", slug=None, title="P").id
    _ref, head = store.drafts.create_draft(
        name="reqws-mint", title="mint draft", project_ref_id=proj
    )
    app = create_app(
        runtime=runtime_with_store,
        web_config=WebConfig(auth_required=False, corpus_dir=tmp_path),
    )
    client = TestClient(app)

    r = client.post(
        "/drafts/reqws-mint/request-ws",
        json={"text": "where is the tether attached", "anchor": head.dc},
    )
    assert r.status_code == 200 and r.json()["ok"]
    assert r.json()["anchor"] == head.dc

    anchored = store.drafts.anchored_todos([head.dc]).get(head.dc, [])
    assert len(anchored) == 1
    assert r.json()["todo"] == anchored[0]["ref_id"]  # REQWS2 response id
    todo = store.get_ref(kind="todo", id=anchored[0]["ref_id"])
    assert todo is not None
    assert todo.parent_id == proj
    assert todo.meta["anchor"] == head.dc
    assert todo.meta["llm_tier"] == "big"


def test_request_ws_second_identical_post_returns_the_same_todo(
    store, runtime_with_store, tmp_path
) -> None:
    """REQWS2 DB path: a re-fired identical request on the same block inside
    the window returns the same todo id — ``anchored_todos`` still shows
    exactly one row, no second billed mint."""
    proj = store.insert_ref(kind="todo", slug=None, title="P").id
    _ref, head = store.drafts.create_draft(
        name="reqws-dup", title="dup draft", project_ref_id=proj
    )
    app = create_app(
        runtime=runtime_with_store,
        web_config=WebConfig(auth_required=False, corpus_dir=tmp_path),
    )
    client = TestClient(app)
    payload = {"text": "where is the tether", "anchor": head.dc}

    r1 = client.post("/drafts/reqws-dup/request-ws", json=payload)
    r2 = client.post("/drafts/reqws-dup/request-ws", json=payload)
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["todo"] == r2.json()["todo"]
    assert r2.json()["dedup"] is True
    anchored = store.drafts.anchored_todos([head.dc]).get(head.dc, [])
    assert len(anchored) == 1


# ── "around here" bulk expand (``/around``) ──


class AroundFakeStore(WsFakeStore):
    """``WsFakeStore`` (working-set persistence + ``dc<id>`` resolution) plus
    a paragraph citing a held paper by its universal handle — the ring
    target ``/around`` promotes to an eye (``pa10`` is conftest's paper
    id 10, resolved by the base fake's ``resolve_handle``)."""

    def __init__(self) -> None:
        super().__init__()
        self._chunks.append(
            _chunk("CCCCCC", "paragraph", "Grounded in [pa10].", 1, chunk_id=6)
        )


def _around_client(tmp_path):
    rt = FakeRuntime(AroundFakeStore())
    app = create_app(
        runtime=rt, web_config=WebConfig(auth_required=False, corpus_dir=tmp_path)
    )
    return rt, TestClient(app)


def test_around_expands_chunk_into_eyes_and_promotes_its_ring(tmp_path) -> None:
    _rt, client = _around_client(tmp_path)
    r = client.post("/drafts/nt/around", json={"handles": ["dc6"]})
    assert r.status_code == 200 and r.json()["ok"]
    eyes = {e["handle"]: e for e in r.json()["marks"]["eyes"]}
    # The chunk itself is eyed …
    assert "dc6" in eyes and eyes["dc6"]["dc"] is True
    # … and its cited paper rides in as a cluster-map eye (``_DOC_KINDS``
    # get the ``summary`` extent, not fisheye).
    assert "pa10" in eyes
    assert eyes["pa10"]["kind"] == "paper" and eyes["pa10"]["dc"] is False
    assert eyes["pa10"]["extent"] == "summary"


def test_around_accepts_only_dc_handles(tmp_path) -> None:
    """Non-``dc`` handles are filtered at the route; an unresolvable dc
    still lands as a plain eye (``expand_around`` eyes first, then
    best-effort-expands the ring)."""
    _rt, client = _around_client(tmp_path)
    r = client.post("/drafts/nt/around", json={"handles": ["pa10", "dc999"]})
    assert r.status_code == 200 and r.json()["ok"]
    handles = {e["handle"] for e in r.json()["marks"]["eyes"]}
    assert "pa10" not in handles  # a record handle is rejected outright
    assert "dc999" in handles  # eyed, ring skipped (unresolvable chunk)


def test_around_empty_handles_is_a_noop_save(tmp_path) -> None:
    _rt, client = _around_client(tmp_path)
    r = client.post("/drafts/nt/around", json={"handles": []})
    assert r.status_code == 200 and r.json()["ok"]
    assert r.json()["marks"] == {"pens": [], "eyes": []}


def test_around_404s_on_unknown_draft(tmp_path) -> None:
    _rt, client = _around_client(tmp_path)
    r = client.post("/drafts/nope/around", json={"handles": ["dc6"]})
    assert r.status_code == 404


# ── human sign-off checkbox (migration 0086 review ledger) ──────────


class ReviewFakeStore(WsFakeStore):
    """``WsFakeStore`` (dc<id> handle resolution) that also tracks recorded
    reviews in-memory, mirroring ``Store.record_review`` /
    ``review_status_for_{chunk,draft}``. The fake ``edit`` verb dispatch
    (``FakeRuntime.dispatch_with_status``) never touches the store — real
    write-through-the-verb behaviour is a store-level concern tested
    elsewhere — so these tests assert the *route*'s contract (dispatches the
    right ``edit`` args; reads back through the same store methods the row
    renderer uses) rather than an end-to-end DB round trip."""

    def __init__(self) -> None:
        super().__init__()
        self._reviews: dict[int, dict[str, dict]] = {}

    def record_review(self, chunk_id, checker, *, verdict="approved"):
        self._reviews.setdefault(chunk_id, {})[checker] = {
            "approved_sha": "shaX",
            "verdict": verdict,
            "at": None,
            "dirty": False,
        }
        return "shaX"

    def retract_review(self, chunk_id, checker):
        existed = checker in self._reviews.get(chunk_id, {})
        self._reviews.get(chunk_id, {}).pop(checker, None)
        return existed

    def review_status_for_chunk(self, chunk_id):
        return [
            ChunkReviewEntry(checker=checker, **status)
            for checker, status in self._reviews.get(chunk_id, {}).items()
        ]

    def review_status_for_draft(self, ref_id):
        out = []
        for c in self._chunks:
            revs = self._reviews.get(c.chunk_id, {})
            if not revs:
                out.append(
                    DraftReviewRow(
                        chunk_id=c.chunk_id,
                        handle=c.handle,
                        chunk_kind=c.chunk_kind,
                        section_chunk_id=None,
                        checker=None,
                        approved_sha=None,
                        verdict=None,
                        at=None,
                        dirty=True,
                    )
                )
                continue
            for checker, status in revs.items():
                out.append(
                    DraftReviewRow(
                        chunk_id=c.chunk_id,
                        handle=c.handle,
                        chunk_kind=c.chunk_kind,
                        section_chunk_id=None,
                        checker=checker,
                        **status,
                    )
                )
        return out


def _review_client(tmp_path):
    rt = FakeRuntime(ReviewFakeStore())
    app = create_app(
        runtime=rt, web_config=WebConfig(auth_required=False, corpus_dir=tmp_path)
    )
    return rt, TestClient(app)


def test_human_review_route_dispatches_edit_verb(tmp_path) -> None:
    _rt, client = _review_client(tmp_path)
    r = client.post("/drafts/nt/human-review", json={"dc": "dc2"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    verb, args = _rt.calls[-1]
    # The web layer never calls Store.record_review directly — it always
    # goes through the edit verb, so the ledger write stays single-sourced
    # with the MCP/CLI path.
    assert verb == "edit"
    assert args == {
        "kind": "draft",
        "id": "dc2",
        "review": "human",
        "verdict": "approved",
    }
    # The fake edit dispatch only records the call (doesn't mutate the
    # store), so the freshly-read-back status is still empty here.
    assert body["review"] == {}


def test_human_review_route_accepts_base58_handle_and_custom_verdict(
    tmp_path,
) -> None:
    _rt, client = _review_client(tmp_path)
    r = client.post(
        "/drafts/nt/human-review", json={"dc": "dc2", "verdict": "needs-rework"}
    )
    assert r.status_code == 200
    verb, args = _rt.calls[-1]
    assert verb == "edit"
    assert args["id"] == "dc2"  # base-58 handle normalised to the dc address
    assert args["verdict"] == "needs-rework"


def test_human_review_route_404s_for_unknown_handle(tmp_path) -> None:
    _rt, client = _review_client(tmp_path)
    r = client.post("/drafts/nt/human-review", json={"dc": "dc999"})
    assert r.status_code == 404
    assert _rt.calls == []  # never reached the edit verb


def test_human_review_route_404s_for_missing_draft(tmp_path) -> None:
    _rt, client = _review_client(tmp_path)
    r = client.post("/drafts/no-such-draft/human-review", json={"dc": "dc2"})
    assert r.status_code == 404


# ── un-review (the review-retract door) ─────────────────────────────────


def test_retract_review_route_dispatches_edit_retract(tmp_path) -> None:
    _rt, client = _review_client(tmp_path)
    _rt.store.drafts.record_review(2, "human", verdict="approved")  # dc2 == dc2

    r = client.post("/drafts/nt/review/retract", json={"dc": "dc2"})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    # The delete rides the edit verb (the MCP path), not a direct store call.
    assert _rt.calls[-1] == (
        "edit",
        {"kind": "draft", "id": "dc2", "review": "human", "verdict": "retract"},
    )


def test_retract_review_route_names_checker(tmp_path) -> None:
    _rt, client = _review_client(tmp_path)
    _rt.store.drafts.record_review(2, "human")
    _rt.store.drafts.record_review(2, "flow")

    r = client.post("/drafts/nt/review/retract", json={"dc": "dc2", "checker": "flow"})
    assert r.status_code == 200
    assert _rt.calls[-1][1]["review"] == "flow"


def test_retract_review_route_400s_on_verb_error(tmp_path) -> None:
    _rt, client = _review_client(tmp_path)
    _rt.store.drafts.record_review(2, "human")
    _rt.error_verbs.add("edit")
    r = client.post("/drafts/nt/review/retract", json={"dc": "dc2"})
    assert r.status_code == 400


def test_set_title_route_dispatches_edit_title(tmp_path) -> None:
    _rt, client = _review_client(tmp_path)
    r = client.post("/drafts/nt/title", data={"title": "  New name "})
    assert r.status_code == 200
    assert r.json()["title"] == "New name"
    assert _rt.calls[-1] == (
        "edit",
        {"kind": "draft", "id": "nt", "title": "  New name "},
    )


def test_set_title_route_blank_is_422_without_dispatch(tmp_path) -> None:
    _rt, client = _review_client(tmp_path)
    r = client.post("/drafts/nt/title", data={"title": "   "})
    assert r.status_code == 422
    assert _rt.calls == []


def test_retract_review_route_404s_when_no_row_to_retract(tmp_path) -> None:
    _rt, client = _review_client(tmp_path)
    r = client.post("/drafts/nt/review/retract", json={"dc": "dc2"})
    assert r.status_code == 404


def test_retract_review_route_404s_for_unknown_handle(tmp_path) -> None:
    _rt, client = _review_client(tmp_path)
    r = client.post("/drafts/nt/review/retract", json={"dc": "dc999"})
    assert r.status_code == 404


def test_retract_review_route_404s_for_missing_draft(tmp_path) -> None:
    _rt, client = _review_client(tmp_path)
    r = client.post("/drafts/no-such-draft/review/retract", json={"dc": "dc2"})
    assert r.status_code == 404


# ── churn since review (gr553413) — reader payload fields ───────────────


class ChurnFakeStore(ReviewFakeStore):
    """``ReviewFakeStore`` whose review rows are dirty at ``approved_sha``
    ``'old'`` with a scriptable churn — pins ``_review_status_by_chunk``'s
    per-checker ``churn``/``stale`` fields (gr553413). The same scripted
    value answers both the chunk-level ``churn_map_since`` and the
    heading-level ``section_churn_map``."""

    def __init__(self, churn) -> None:
        super().__init__()
        self._churn = churn

    def record_review(self, chunk_id, checker, *, verdict="approved"):
        self._reviews.setdefault(chunk_id, {})[checker] = {
            "approved_sha": "old",
            "verdict": verdict,
            "at": None,
            "dirty": True,
        }
        return "old"

    def churn_map_since(self, pairs):
        for _cid, sha in pairs:
            assert sha == "old"
        return {tuple(p): self._churn for p in pairs}

    def sections_churn_map(self, ref_id, heading_chunk_ids, *, checkers):
        return {h: {c: self._churn for c in checkers} for h in heading_chunk_ids}


def test_review_status_by_chunk_carries_churn_and_stale(tmp_path) -> None:
    from precis.store._draft_review_ops import REVIEW_STALE_THRESHOLD
    from precis_web.routes.drafts import _review_status_by_chunk

    store = ChurnFakeStore(REVIEW_STALE_THRESHOLD + 0.1)
    store.record_review(2, "human")
    record = _review_status_by_chunk(cast(Any, store), 500)[2]["human"]
    assert record["dirty"] is True
    assert record["churn"] == pytest.approx(REVIEW_STALE_THRESHOLD + 0.1)
    assert record["stale"] is True

    store = ChurnFakeStore(REVIEW_STALE_THRESHOLD - 0.1)
    store.record_review(2, "human")
    record = _review_status_by_chunk(cast(Any, store), 500)[2]["human"]
    assert record["dirty"] is True
    assert record["churn"] == pytest.approx(REVIEW_STALE_THRESHOLD - 0.1)
    assert record["stale"] is False

    # an unmeasurable diff (no version chain reaching the sha) reads stale
    store = ChurnFakeStore(None)
    store.record_review(2, "human")
    record = _review_status_by_chunk(cast(Any, store), 500)[2]["human"]
    assert record["churn"] is None
    assert record["stale"] is True


def test_review_status_by_chunk_clean_row_reports_zero_churn(tmp_path) -> None:
    from precis_web.routes.drafts import _review_status_by_chunk

    store = ReviewFakeStore()
    store.record_review(2, "human")  # dirty=False, approved_sha 'shaX'
    record = _review_status_by_chunk(cast(Any, store), 500)[2]["human"]
    assert record["dirty"] is False
    assert record["churn"] == 0.0
    assert record["stale"] is False


def test_heading_record_carries_section_churn(tmp_path) -> None:
    """A HEADING block's per-checker record reports the whole SECTION's
    churn (CHURN2), not just the heading text's — chunk 1 is
    ``DraftFakeStore``'s ``dc1`` heading."""
    from precis_web.routes.drafts import _review_status_by_chunk

    store = ChurnFakeStore(0.9)
    store.record_review(1, "human")
    record = _review_status_by_chunk(cast(Any, store), 500)[1]["human"]
    assert record["churn"] == pytest.approx(0.9)
    assert record["stale"] is True


def test_human_review_post_stale_matches_get(tmp_path) -> None:
    """The ``/human-review`` POST response computes the same churn/stale
    as the GET map — no ``stale`` without a measured basis (CHURN2/3).
    Both a paragraph (dc2, own-text churn) and a heading (dc1 — the GET
    map's whole-section overwrite must apply to the POST answer too)."""
    from precis_web.routes.drafts import _review_status_by_chunk

    store = ChurnFakeStore(0.5)
    rt = FakeRuntime(store)
    app = create_app(
        runtime=rt, web_config=WebConfig(auth_required=False, corpus_dir=tmp_path)
    )
    client = TestClient(app)
    store.record_review(2, "human")  # dirty 'old' row already in place
    store.record_review(1, "human")  # the dc1 heading, same dirty row

    r = client.post("/drafts/nt/human-review", json={"dc": "dc2"})
    assert r.status_code == 200
    post_record = r.json()["review"]["human"]
    get_record = _review_status_by_chunk(cast(Any, rt.store), 500)[2]["human"]
    assert post_record["churn"] == get_record["churn"] == pytest.approx(0.5)
    assert post_record["stale"] == get_record["stale"] is True

    r = client.post("/drafts/nt/human-review", json={"dc": "dc1"})
    assert r.status_code == 200
    post_record = r.json()["review"]["human"]
    get_record = _review_status_by_chunk(cast(Any, rt.store), 500)[1]["human"]
    assert post_record["churn"] == get_record["churn"] == pytest.approx(0.5)
    assert post_record["stale"] == get_record["stale"] is True


def test_heading_record_without_approved_sha_keeps_churn_none(
    tmp_path,
) -> None:
    """A heading record with no ``approved_sha`` (retracted / never
    reviewed) is skipped by the section overwrite — it reports
    ``churn=None``, not a section-wide stale at 1.0 (CHURN3)."""
    from precis_web.routes.drafts import _review_status_by_chunk

    store = ChurnFakeStore(0.9)
    store._reviews[1] = {
        "human": {
            "approved_sha": None,
            "verdict": None,
            "at": None,
            "dirty": True,
        }
    }
    record = _review_status_by_chunk(cast(Any, store), 500)[1]["human"]
    assert record["churn"] is None
    assert record["stale"] is False


# ── document rollup badge (item 8) — prose-only denominator ─────────────


class RollupFakeStore(ReviewFakeStore):
    """3 prose (paragraph) + 2 heading chunks — the rollup badge's
    acceptance-criterion fixture: ``N/M`` counts PROSE chunks only, so the
    2 headings never enter the denominator."""

    def __init__(self) -> None:
        super().__init__()
        self._chunks = [
            _chunk("HEAD01", "heading", "Intro", 0, chunk_id=101),
            _chunk("PARA01", "paragraph", "one", 1, chunk_id=102, parent_chunk_id=101),
            _chunk("PARA02", "paragraph", "two", 1, chunk_id=103, parent_chunk_id=101),
            _chunk("HEAD02", "heading", "Body", 0, chunk_id=104),
            _chunk(
                "PARA03", "paragraph", "three", 1, chunk_id=105, parent_chunk_id=104
            ),
        ]


def _rollup_client(tmp_path):
    rt = FakeRuntime(RollupFakeStore())
    app = create_app(
        runtime=rt, web_config=WebConfig(auth_required=False, corpus_dir=tmp_path)
    )
    return rt, TestClient(app)


def test_rollup_badge_zero_of_three_then_review_complete(tmp_path) -> None:
    rt, client = _rollup_client(tmp_path)

    r = client.post("/drafts/nt/human-review", json={"dc": "dc102"})
    assert r.status_code == 200
    assert r.json()["rollup"] == {"done": 0, "total": 3}

    # The fake `edit` dispatch never mutates the store (route-contract tests
    # only — see ReviewFakeStore's docstring); approve all three prose
    # chunks directly, the way a real edit(review='human') write would land.
    for cid in (102, 103, 105):
        rt.store.drafts.record_review(cid, "human")

    r2 = client.post("/drafts/nt/human-review", json={"dc": "dc102"})
    assert r2.status_code == 200
    assert r2.json()["rollup"] == {"done": 3, "total": 3}  # review-complete


class _DatetimeReviewStore(ReviewFakeStore):
    """A review ledger that stamps a real ``datetime`` ``at`` — what the DB
    actually returns — unlike ``ReviewFakeStore``'s ``at=None``. This is the
    shape that used to 500 the reader once a chunk had been reviewed."""

    def record_review(self, chunk_id, checker, *, verdict="approved"):
        self._reviews.setdefault(chunk_id, {})[checker] = {
            "approved_sha": "shaX",
            "verdict": verdict,
            "at": datetime(2026, 7, 26, 12, 23, 34, tzinfo=UTC),
            "dirty": False,
        }
        return "shaX"


def test_fork_route_dispatches_put_copy_of(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    """POST /drafts/<ident>/fork routes through the same
    ``put(copy_of=, project=)`` verb the MCP/CLI fork uses — the source
    draft as ``copy_of`` and the typed project name — then redirects (to the
    new copy when the ack names it)."""
    r = draft_client.post(
        "/drafts/nt/fork",
        data={"project": "nanobuds-review", "title": "Nanobuds (review copy)"},
        follow_redirects=False,
    )
    assert r.status_code in (302, 303)
    verb, args = draft_runtime.calls[-1]
    assert verb == "put"
    assert args["kind"] == "draft"
    assert args["copy_of"]  # the source draft's slug/id
    assert args["project"] == "nanobuds-review"
    assert args["title"] == "Nanobuds (review copy)"


def test_fork_route_blank_project_is_a_noop(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    """A blank project name never dispatches the fork (the copy must bind to
    a project) — it just redirects back to the source draft."""
    r = draft_client.post(
        "/drafts/nt/fork", data={"project": "   "}, follow_redirects=False
    )
    assert r.status_code in (302, 303)
    assert r.headers["location"] == "/drafts/nt"
    assert not any(v == "put" and "copy_of" in a for v, a in draft_runtime.calls)


def test_set_authoring_route_writes_ref_meta(
    draft_client: TestClient, draft_runtime: FakeRuntime
) -> None:
    """``POST /drafts/{ident}/authoring`` (3e) writes
    ``refs.meta.authoring_enabled`` via ``stamp_ref_meta``."""
    r = draft_client.post(
        "/drafts/nt/authoring", data={"enabled": "1"}, follow_redirects=False
    )
    assert r.status_code in (302, 303)
    assert draft_runtime.store.meta_writes[-1] == (500, {"authoring_enabled": True})

    r = draft_client.post(
        "/drafts/nt/authoring", data={"enabled": "0"}, follow_redirects=False
    )
    assert r.status_code in (302, 303)
    assert draft_runtime.store.meta_writes[-1] == (500, {"authoring_enabled": False})


def test_smartdraft_index_lists_drafts(draft_client: TestClient) -> None:
    # The parallel /smartdraft index lists drafts via list_refs (the same source
    # the classic /drafts index uses) — not a nonexistent list_drafts().
    r = draft_client.get("/smartdraft")
    assert r.status_code == 200
    assert "Nano draft" in r.text
    assert "/smartdraft/nt" in r.text


def test_ref_chips_dedup_sigil_and_kindref() -> None:
    """§kong24~2 and paper:kong24~2 are the same target → one chip."""
    from precis_web.routes.drafts import _ref_chips

    chips = _ref_chips("see [§kong24~2] and also paper:kong24~2 again")
    assert len(chips) == 1
    html = str(chips[0])
    assert "/r/paper/kong24?chunk=2" in html
    # chip carries the lazy quote-preview popover
    assert "/preview/paper/kong24?chunk=2" in html


def test_ref_chips_mixed_case_mint_keeps_its_case() -> None:
    """A ``¶Dc1647``-style token parses as a decimal handle but the chip's
    ``/c/`` target keeps the ORIGINAL case — when the pk is absent the
    resolver's ``chunks.handle`` fallback is case-sensitive (gr693825)."""
    from precis_web.routes.drafts import _ref_chips

    chips = _ref_chips("see [¶Dc1647] and [the note](¶Dc1647)")
    assert len(chips) == 1
    html = str(chips[0])
    assert "/c/Dc1647" in html
    assert "/preview/chunk/Dc1647" in html
    assert "dc1647" not in html.replace("Dc1647", "")


def test_ref_chips_distinct_chunks_stay_separate() -> None:
    from precis_web.routes.drafts import _ref_chips

    chips = _ref_chips("[§kong24~2] [§kong24~21] [§kong24~22]")
    assert len(chips) == 3


def test_ref_chips_missing_pdf_marker() -> None:
    """A cited paper whose PDF is flagged missing carries a red ▲; others don't."""
    from precis_web.routes.drafts import _ref_chips

    chips = _ref_chips("see paper:kong24 here", lambda kind, ident: ident == "kong24")
    html = str(chips[0])
    assert "&#9650;" in html  # the red triangle glyph
    assert re.search(r"text-danger(?![\w-])", html)
    # tooltip is present (apostrophe HTML-escaped, so match the stable prefix)
    assert 'title="PDF missing' in html
    # a present paper (predicate False) gets a plain chip, no marker
    ok = _ref_chips("see paper:kong24 here", lambda kind, ident: False)
    assert "&#9650;" not in str(ok[0])
    # no predicate at all (the historical one-arg call) also stays plain
    assert "&#9650;" not in str(_ref_chips("see paper:kong24 here")[0])


def test_ref_chips_missing_pdf_marker_on_pa_handle() -> None:
    """The ``[pa5]`` universal-handle cite form flags too (the draft's cite form)."""
    from precis_web.routes.drafts import _ref_chips

    # pa5 → ('paper', False, 5); its chip target is /r/paper/5, ident "5".
    chips = _ref_chips("[pa5]", lambda kind, ident: kind == "paper" and ident == "5")
    assert "/r/paper/5" in str(chips[0])
    assert "&#9650;" in str(chips[0])


def test_ref_chips_carry_structured_kind_discriminant() -> None:
    """gr171761: every chip is tagged with its structured ``(kind, is_chunk)``
    (:class:`precis_web.routes.drafts.RefChip`) — a caller like smartdraft's
    ``_cited_sources`` filters on that, not the rendered href. A ``§`` paper
    citation is ``kind="paper", is_chunk=False``; a ``¶`` intra-draft xref
    (not a paper citation at all) is excluded by that predicate."""
    from precis_web.routes.drafts import RefChip, _ref_chips

    chips = _ref_chips("see [§kong24~2] and also [¶abc123]")
    by_kind = {c.kind: c for c in chips}
    assert isinstance(by_kind["paper"], RefChip)
    assert by_kind["paper"].is_chunk is False
    # the ¶ xref is not a paper citation — the "cited sources" predicate
    # (kind == "paper" and not is_chunk) must reject it despite it also
    # rendering as an anchor chip.
    assert by_kind["chunk"].is_chunk is True
    # … and its chip links ``/c/<base58>`` — the opaque anchor still
    # resolves through the kept ``chunks.handle`` column (gr693825).
    assert "/c/abc123" in str(by_kind["chunk"])
    selected = [c for c in chips if c.kind == "paper" and not c.is_chunk]
    assert len(selected) == 1
    assert selected[0] is by_kind["paper"]


def test_ref_chips_pilcrow_wrapped_universal_handle_still_links() -> None:
    """gr693825 retired the opaque ``¶<base58>`` anchor for NEW writes —
    but a ``¶``-sigiled *universal* handle (``[¶pc10]``) still resolves,
    so its chip keeps linking ``/c/pc10`` and carries the parsed kind."""
    from precis_web.routes.drafts import _ref_chips

    chips = _ref_chips("see [¶pc10] above")
    assert len(chips) == 1
    assert chips[0].kind == "paper"
    assert chips[0].is_chunk is True
    assert "/c/pc10" in str(chips[0])


def test_ref_chips_pilcrow_wrapped_record_handle_links_record() -> None:
    """``[¶me5]`` decodes to the *record* it names — a ``/r/memory/5``
    chip with a ``/preview/memory/5`` popover, never a ``/preview/chunk/``
    that cannot resolve a memory record (gr693825 review)."""
    from precis_web.routes.drafts import _ref_chips

    chips = _ref_chips("recall [¶me5]")
    assert len(chips) == 1
    assert chips[0].kind == "memory"
    assert chips[0].is_chunk is False
    html = str(chips[0])
    assert "/r/memory/5" in html and "/preview/memory/5" in html


def test_ref_chips_record_shaped_mint_uses_chunk_fallback_urls() -> None:
    from precis_web.routes.drafts import _ref_chips

    (chip,) = _ref_chips("recall [¶Me1234]")
    assert chip.is_chunk
    assert "/c/Me1234" in str(chip)
    assert "/preview/chunk/Me1234" in str(chip)


def test_ref_chips_paper_chunk_handle_excluded_from_paper_source_filter() -> None:
    """A universal *chunk*-form paper handle (``pc10``) still has
    ``kind == "paper"`` but navigates into the chunk (``/c/pc10``), not a
    whole-paper view — the structured filter must key on ``is_chunk`` too,
    not just ``kind``, to match the historical ``/r/paper/`` href-only
    behaviour."""
    from precis.utils import handle_registry
    from precis_web.routes.drafts import _ref_chips

    h = handle_registry.format_handle("paper", 10, chunk=True)
    chips = _ref_chips(f"[{h}]")
    assert chips[0].kind == "paper"
    assert chips[0].is_chunk is True
    assert [c for c in chips if c.kind == "paper" and not c.is_chunk] == []


def test_provenance_state_sourced_pending_unsourced() -> None:
    """The smartdraft reader's per-paragraph grounding marker: a corpus
    paper/patent citation → "sourced"; a ``[fi<id>]`` finding (source still
    being chased) → "pending"; no citation at all → "unsourced"."""
    from precis.utils import handle_registry
    from precis_web.routes.drafts import provenance_state

    paper_chunk = handle_registry.format_handle("paper", 10, chunk=True)
    assert provenance_state(f"[{paper_chunk}] foo") == "sourced"
    finding = handle_registry.format_handle("finding", 42, chunk=False)
    assert provenance_state(f"[{finding}] foo") == "pending"
    assert provenance_state("plain text") == "unsourced"
    patent_chunk = handle_registry.format_handle("patent", 5, chunk=True)
    assert provenance_state(f"[{patent_chunk}] foo") == "sourced"


def test_provenance_state_computational_evidence() -> None:
    """qu164903 dossier audit, slice A item 1: a paragraph citing a
    simulation structure ([stNNN]) — or a calc/math/pathway record — is real
    grounding, not "cites nothing"; it must classify as "sourced", not
    the red "unsourced" bar. A handle-less numeric paragraph (no citation at
    all) must stay "unsourced"."""
    from precis.utils import handle_registry
    from precis_web.routes.drafts import provenance_state

    structure = handle_registry.format_handle("structure", 245406, chunk=False)
    assert provenance_state(f"[{structure}] the relaxed geometry") == "sourced"
    # A handle-less numeric paragraph (e.g. a bare barrier reading with no
    # citation at all) stays unsourced — the acceptance-criteria contrast.
    assert provenance_state("0.479 eV, measured twice.") == "unsourced"


def test_cited_sources_filters_by_kind_not_href_shape(monkeypatch) -> None:
    """gr171761: ``_cited_sources`` selects chips by their structured
    ``(kind, is_chunk)`` tag, not by sniffing ``'href="/r/paper/'`` out of
    the rendered HTML — so a chip whose href is constructed completely
    differently still classifies correctly as long as it's a non-chunk
    paper chip, and a same-shaped-looking href on a non-paper kind (or a
    chunk-form paper handle) is still excluded."""
    from markupsafe import Markup

    import precis_web.routes.drafts as drafts_mod
    from precis_web.routes import smartdraft
    from precis_web.routes.drafts import RefChip

    weird_paper_chip = RefChip(
        "paper", False, Markup('<a href="/totally/different/path">weird</a>')
    )
    lookalike_href_chip = RefChip(
        "memory", False, Markup('<a href="/r/paper/not-really">lookalike</a>')
    )
    chunk_paper_chip = RefChip("paper", True, Markup('<a href="/c/pc10">chunk</a>'))
    fake_chips = [weird_paper_chip, lookalike_href_chip, chunk_paper_chip]

    def _fake_ref_chips(text: str, is_missing=None) -> list[RefChip]:
        return fake_chips

    monkeypatch.setattr(drafts_mod, "_ref_chips", _fake_ref_chips)

    result = smartdraft._cited_sources(object(), "irrelevant text")
    assert result == [weird_paper_chip]


def test_cited_sources_includes_computational_evidence(monkeypatch) -> None:
    """qu164903 dossier audit, slice A item 4: the "Cited sources"
    rail widens past ``kind == "paper"`` to also surface a cited simulation
    structure / calc / math / pathway record — real evidence the writer
    grounded the paragraph in, just not a literature source."""
    from markupsafe import Markup

    import precis_web.routes.drafts as drafts_mod
    from precis_web.routes import smartdraft
    from precis_web.routes.drafts import RefChip

    paper_chip = RefChip("paper", False, Markup('<a href="/r/paper/1">p</a>'))
    structure_chip = RefChip(
        "structure", False, Markup('<a href="/r/structure/245406">st</a>')
    )
    calc_chip = RefChip("calc", False, Markup('<a href="/r/calc/9">c</a>'))
    memory_chip = RefChip("memory", False, Markup('<a href="/r/memory/5">m</a>'))
    fake_chips = [paper_chip, structure_chip, calc_chip, memory_chip]

    def _fake_ref_chips(text: str, is_missing=None) -> list[RefChip]:
        return fake_chips

    monkeypatch.setattr(drafts_mod, "_ref_chips", _fake_ref_chips)

    result = smartdraft._cited_sources(object(), "irrelevant text")
    assert result == [paper_chip, structure_chip, calc_chip]


class _FakeRef:
    def __init__(
        self,
        slug: str | None,
        pdf_sha256: str | None,
        *,
        id: int = 1,
        aliases: tuple[str, ...] = (),
    ) -> None:
        self.slug = slug
        self.pdf_sha256 = pdf_sha256
        self.id = id
        self.aliases = aliases


class _FakePaperStore:
    """A ledger-backed stand-in: ``get_ref`` returns the paper, and
    ``pdf_missing`` answers from a set of shas the (mocked) corpus-presence
    ledger reports as held-but-missing."""

    def __init__(
        self, ref: _FakeRef | None, *, missing_shas: tuple[str, ...] = ()
    ) -> None:
        self._ref = ref
        self._missing = set(missing_shas)

    def get_ref(self, *, kind: str, id: object) -> _FakeRef | None:
        assert kind == "paper"
        return self._ref

    def ref_cite_keys(self, ref_id: int) -> list[str]:
        return list(self._ref.aliases) if self._ref else []

    def pdf_missing(self, sha: str, *, ttl_days: int | None = None) -> bool:
        return sha in self._missing


def test_paper_pdf_missing() -> None:
    """Marker ⇔ held (pdf_sha256 set) AND the ledger reports it missing.

    Post-Step-2 the marker is a pure DB read (``Store.pdf_missing``): no
    corpus roots, no request-time filesystem stat."""
    from precis_web.routes.drafts import _paper_pdf_missing

    # held (pdf_sha256 set) + ledger says no node holds it → the anomaly
    held_missing = _FakePaperStore(_FakeRef("kong24", "abc"), missing_shas=("abc",))
    assert _paper_pdf_missing(held_missing, "kong24") is True
    # held but the ledger reports a fresh copy somewhere → no flag
    held_present = _FakePaperStore(_FakeRef("kong24", "abc"))
    assert _paper_pdf_missing(held_present, "kong24") is False
    # a stub (no pdf_sha256) is a known state, never the anomaly — even if a
    # stray ledger row existed for some sha
    stub = _FakePaperStore(_FakeRef("kong24", None), missing_shas=("abc",))
    assert _paper_pdf_missing(stub, "kong24") is False
    # a vanished ref asserts nothing
    assert (
        _paper_pdf_missing(_FakePaperStore(None, missing_shas=("abc",)), "5") is False
    )


def test_draft_pdf_503_without_latexmk(draft_client: TestClient, monkeypatch) -> None:
    """No TeX toolchain on the host → a friendly 503, not a 500."""
    monkeypatch.setenv("PRECIS_LATEXMK_BIN", "definitely-no-such-binary-xyz")
    r = draft_client.get("/drafts/nt/pdf", follow_redirects=False)
    assert r.status_code == 503
    assert "latexmk is not installed" in r.text


def test_draft_pdf_serves_cached(
    draft_client: TestClient, monkeypatch, tmp_path
) -> None:
    """A previously-compiled PDF for the current version is served from
    the cache without recompiling."""
    from precis_web.routes import drafts as drafts_mod

    monkeypatch.setattr(
        drafts_mod,
        "_pdf_cache_dir",
        lambda ref_id, version, **_kw: tmp_path,
    )
    (tmp_path / "main.pdf").write_bytes(b"%PDF-1.4 fake\n%%EOF\n")
    r = draft_client.get("/drafts/nt/pdf", follow_redirects=False)
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/pdf"
    # slug + UTC stamp, so successive exports stay distinguishable
    import re

    assert re.search(
        r'filename="?nt-\d{8}-\d{4}Z\.pdf', r.headers["content-disposition"]
    )


def test_pdf_get_does_not_request_override_record(
    draft_client: TestClient, monkeypatch, tmp_path
) -> None:
    """gr491602: the "download PDF" GET is a read — it never passes
    ``record_override`` to the exporter. Only the explicit write ops (the
    queued ``draft_export`` / ``remarkable_send`` jobs, the CLI) record the
    ``export_override`` audit row."""
    import precis.export.compile as compile_mod
    import precis.export.latex as latex_mod
    from precis_web.routes import drafts as drafts_mod

    # The fake compile writes main.pdf into the cache dir — patch it to a
    # per-test tmp dir so the fake PDF doesn't leak into the shared
    # tempfile cache and flip the no-latexmk tests to a cached 200.
    monkeypatch.setattr(
        drafts_mod, "_pdf_cache_dir", lambda ref_id, version, **_kw: tmp_path
    )

    seen: dict[str, object] = {}

    def fake_export(store, ref, *, target_dir, **kw):
        seen.update(kw)
        target_dir.mkdir(parents=True, exist_ok=True)
        return latex_mod.ExportResult(
            main_tex=target_dir / "main.tex",
            bib=target_dir / "refs.bib",
            preamble=target_dir / "preamble.tex",
            latexmkrc=target_dir / ".latexmkrc",
            cited_slugs=[],
            acronyms={},
            warnings=[],
        )

    def fake_compile(out_dir, **_kw):
        pdf = out_dir / "main.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake\n%%EOF\n")
        return compile_mod.CompileResult(ok=True, pdf=pdf, returncode=0, log_tail="")

    monkeypatch.setattr(latex_mod, "export_draft", fake_export)
    monkeypatch.setattr(compile_mod, "have_latexmk", lambda: True)
    monkeypatch.setattr(compile_mod, "compile_pdf", fake_compile)

    r = draft_client.get("/drafts/nt/pdf")
    assert r.status_code == 200
    assert "record_override" not in seen
    assert seen["record_lint"] is False


def test_pdf_cache_dir_separates_withheld_builds() -> None:
    """A PDF compiled with withheld-figure boxes caches apart from the
    clean build of the same version: granting the permissions may not bump
    the version token, and the boxed PDF must not be served after that."""
    from precis_web.routes import drafts as drafts_mod

    plain = drafts_mod._pdf_cache_dir(7, "12.34")
    boxed = drafts_mod._pdf_cache_dir(7, "12.34", withheld=frozenset({"dc10", "dc11"}))
    same = drafts_mod._pdf_cache_dir(7, "12.34", withheld=frozenset({"dc11", "dc10"}))
    assert plain != boxed
    assert boxed == same
    assert boxed.name.startswith("12.34-wh")
    assert drafts_mod._pdf_cache_dir(7, "12.34", sources=True) != plain


def test_pdf_cache_token_includes_ref_updated_at(monkeypatch) -> None:
    """Regression: the PDF cache token folds in the ref's ``updated_at``,
    not just the chunk-level version. A metadata-only edit (setting the
    author via the Authors panel bumps ``refs.updated_at`` but emits no
    ``chunk_event``) must bust the cache — else the stale pre-edit PDF, with
    the fallback ``precis`` byline, is served for the new author."""
    from datetime import datetime

    from precis_web.routes import drafts as drafts_mod

    monkeypatch.setattr(drafts_mod, "_draft_version", lambda store, ref_id: 42)
    ref0 = SimpleNamespace(id=500, updated_at=datetime(2026, 7, 7, 10, tzinfo=UTC))
    ref1 = SimpleNamespace(id=500, updated_at=datetime(2026, 7, 8, 0, 9, tzinfo=UTC))

    tok0 = drafts_mod._pdf_cache_token(None, ref0)
    assert tok0.startswith("42.")  # chunk version still present
    assert tok0 != drafts_mod._pdf_cache_token(None, ref1)  # later edit → new token
    # a missing updated_at degrades to a stable ".0" suffix, never raises
    no_ts = SimpleNamespace(id=1, updated_at=None)
    assert drafts_mod._pdf_cache_token(None, no_ts) == "42.0"


def test_tasks_gist_summarises_long_bodies_only() -> None:
    """A multi-line / long todo body gets a 3-keyword RAKE gist; a short
    single-line one is shown verbatim (no gist)."""
    from precis_web.routes.todo import _gist

    assert _gist("tighten this") == ""  # short single line → no gist
    long_body = (
        "Amine functionalization via post-synthetic impregnation graft "
        "polyethyleneimine onto a mixed-ligand framework by wet impregnation.\n"
        "The resulting material shows high carbon dioxide uptake capacity."
    )
    g = _gist(long_body)
    assert g and " · " in g  # joined keyword phrases


def test_parse_author_lines_pipe_delimited() -> None:
    from precis_web.routes.drafts import _parse_author_lines

    text = (
        "Doe, Jane | MIT | https://ror.org/x\n"
        "Roe, John | Caltech\n"
        "Solo Author\n"
        "   \n"  # blank → dropped
        " | Orphan Affil"  # no name → dropped
    )
    assert _parse_author_lines(text) == [
        {"name": "Doe, Jane", "affiliation": "MIT", "ror": "https://ror.org/x"},
        {"name": "Roe, John", "affiliation": "Caltech"},
        {"name": "Solo Author"},
    ]


def test_draft_author_lines_round_trips() -> None:
    from precis_web.routes.drafts import _draft_author_lines, _parse_author_lines

    ref = make_ref(
        kind="draft",
        slug="nt",
        authors=[
            {"name": "Doe, Jane", "affiliation": "MIT", "ror": "https://ror.org/x"},
            {"name": "Roe, John", "affiliation": "Caltech"},
            {"name": "Solo Author"},
        ],
    )
    lines = _draft_author_lines(ref)
    assert lines.splitlines()[0] == "Doe, Jane | MIT | https://ror.org/x"
    assert lines.splitlines()[1] == "Roe, John | Caltech"
    assert lines.splitlines()[2] == "Solo Author"
    # editing round-trips back to the same entries
    assert _parse_author_lines(lines) == ref.authors


def test_author_lines_orcid_bracket_round_trips() -> None:
    """``Name [ORCID] | Affiliation | ROR``: the bracket parses to an
    ``orcid`` key and renders back; a malformed bracket is dropped."""
    from precis_web.routes.drafts import _draft_author_lines, _parse_author_lines

    text = (
        "Doe, Jane [https://orcid.org/0000-0002-1825-0097] | MIT | https://ror.org/x\n"
        "Roe, John [0000-0001-5109-3700]\n"
        "Lee, Kim [garbage] | Caltech"
    )
    parsed = _parse_author_lines(text)
    assert parsed == [
        {
            "name": "Doe, Jane",
            "affiliation": "MIT",
            "ror": "https://ror.org/x",
            "orcid": "0000-0002-1825-0097",
        },
        {"name": "Roe, John", "orcid": "0000-0001-5109-3700"},
        {"name": "Lee, Kim", "affiliation": "Caltech"},
    ]
    lines = _draft_author_lines(make_ref(kind="draft", slug="nt", authors=parsed))
    assert lines.splitlines()[0] == (
        "Doe, Jane [0000-0002-1825-0097] | MIT | https://ror.org/x"
    )
    assert lines.splitlines()[1] == "Roe, John [0000-0001-5109-3700]"
    assert _parse_author_lines(lines) == parsed


def test_draft_author_lines_empty() -> None:
    from precis_web.routes.drafts import _draft_author_lines

    assert _draft_author_lines(make_ref(kind="draft", authors=None)) == ""


# ── persona-run endpoint (the incremental review fanout) ──────────────────
#
# The fanout's own minting behaviour (only_dirty, subtree scope,
# unsettled-skip, persona x chunk-kind mapping) is unit-tested against a real
# store in tests/test_review_fanout_writeback.py; these assert the ROUTE's
# contract — it resolves dc/persona/only_dirty and calls
# quest.review_fanout.mint_review_fanout with the right arguments (incl.
# the structural/deep_review alias mapping and the scoped-toc 400) — via a
# monkeypatched fanout that just records its call.


def _fake_fanout_recorder(calls: list[dict[str, Any]]):
    def _fanout(
        store,
        ref_id,
        *,
        personas,
        doc_personas,
        author=False,
        only_dirty=False,
        scope=None,
    ):
        calls.append(
            {
                "ref_id": ref_id,
                "personas": personas,
                "doc_personas": doc_personas,
                "only_dirty": only_dirty,
                "scope": scope,
            }
        )
        return {
            "parent_id": 1,
            "minted": [42],
            "skipped": 0,
            "unsettled_skipped": 0,
            "author_minted": 0,
            "chunks_seen": 1,
        }

    return _fanout


def test_review_route_alias_maps_and_scopes_to_dc_chunk(tmp_path, monkeypatch) -> None:
    import precis_web.routes.drafts as drafts_mod

    _rt, client = _review_client(tmp_path)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(drafts_mod, "mint_review_fanout", _fake_fanout_recorder(calls))

    r = client.post("/drafts/nt/review", json={"persona": "structural", "dc": "dc2"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["minted"] == [42]
    assert len(calls) == 1
    call = calls[0]
    assert call["ref_id"] == 500
    assert call["personas"] == ("structure",)  # 'structural' alias -> 'structure'
    assert call["doc_personas"] == ()
    assert call["scope"] == 2  # dc2 -> chunk_id 2
    assert call["only_dirty"] is False  # a dc-scoped call defaults to re-run


def test_review_route_deep_review_alias_maps_to_adversarial(
    tmp_path, monkeypatch
) -> None:
    import precis_web.routes.drafts as drafts_mod

    _rt, client = _review_client(tmp_path)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(drafts_mod, "mint_review_fanout", _fake_fanout_recorder(calls))

    r = client.post("/drafts/nt/review", json={"persona": "deep_review"})
    assert r.status_code == 200
    assert calls[0]["personas"] == ("adversarial",)
    assert calls[0]["scope"] is None  # no dc -> whole draft
    assert calls[0]["only_dirty"] is True  # whole-draft call defaults to incremental


def test_review_route_all_persona_whole_draft_includes_doc_personas(
    tmp_path, monkeypatch
) -> None:
    import precis_web.routes.drafts as drafts_mod
    from precis.quest.review_fanout import ALL_PERSONAS, DOC_PERSONAS

    _rt, client = _review_client(tmp_path)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(drafts_mod, "mint_review_fanout", _fake_fanout_recorder(calls))

    r = client.post("/drafts/nt/review", json={"persona": "all"})
    assert r.status_code == 200
    assert calls[0]["personas"] == ALL_PERSONAS
    assert calls[0]["doc_personas"] == DOC_PERSONAS
    assert calls[0]["scope"] is None


def test_review_route_all_persona_scoped_still_passes_doc_personas_through(
    tmp_path, monkeypatch
) -> None:
    # mint_review_fanout itself gates doc_personas to scope=None (a no-op for a
    # scoped call) — the route doesn't need to special-case this, just pass
    # both through.
    import precis_web.routes.drafts as drafts_mod
    from precis.quest.review_fanout import ALL_PERSONAS, DOC_PERSONAS

    _rt, client = _review_client(tmp_path)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(drafts_mod, "mint_review_fanout", _fake_fanout_recorder(calls))

    r = client.post("/drafts/nt/review", json={"persona": "all", "dc": "dc2"})
    assert r.status_code == 200
    assert calls[0]["personas"] == ALL_PERSONAS
    assert calls[0]["doc_personas"] == DOC_PERSONAS
    assert calls[0]["scope"] == 2


def test_review_route_toc_persona_scoped_to_dc_is_rejected_400(tmp_path) -> None:
    _rt, client = _review_client(tmp_path)
    r = client.post("/drafts/nt/review", json={"persona": "toc", "dc": "dc2"})
    assert r.status_code == 400


def test_review_route_toc_persona_whole_draft_mints_doc_persona_only(
    tmp_path, monkeypatch
) -> None:
    import precis_web.routes.drafts as drafts_mod

    _rt, client = _review_client(tmp_path)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(drafts_mod, "mint_review_fanout", _fake_fanout_recorder(calls))

    r = client.post("/drafts/nt/review", json={"persona": "toc"})
    assert r.status_code == 200
    assert calls[0]["personas"] == ()
    assert calls[0]["doc_personas"] == ("toc",)


def test_review_route_unknown_persona_400(tmp_path) -> None:
    _rt, client = _review_client(tmp_path)
    r = client.post("/drafts/nt/review", json={"persona": "bogus"})
    assert r.status_code == 400


def test_review_route_unknown_dc_404(tmp_path) -> None:
    _rt, client = _review_client(tmp_path)
    r = client.post("/drafts/nt/review", json={"persona": "flow", "dc": "dc999"})
    assert r.status_code == 404


def test_review_route_missing_draft_404(tmp_path) -> None:
    _rt, client = _review_client(tmp_path)
    r = client.post("/drafts/no-such-draft/review", json={"persona": "flow"})
    assert r.status_code == 404


# ── convert to living cites (item 5b) — real-store integration, injected
# cascade fns mirroring tests/test_taproot_backfill.py's pattern ────────


@pytest.fixture
def convert_client(runtime_with_store, tmp_path) -> TestClient:
    return TestClient(
        create_app(
            runtime=runtime_with_store,
            web_config=WebConfig(auth_required=False, corpus_dir=tmp_path),
        )
    )


def _extract_const(sentence: str):
    """Fake ``ExtractFn``: a single atomic claim, no composite — mirrors a
    real :func:`~precis.taproot.canon.extract_claim` result for a chunk
    that decomposes to exactly one atom (``ClaimExtraction`` is the
    real-world return shape; these routes never see decomposition)."""
    from precis.taproot.canon import CanonicalClaim, ClaimExtraction

    return lambda span: ClaimExtraction(
        atoms=(CanonicalClaim(sentence=sentence, scope={}),),
        composite=None,
        not_claims=(),
    )


def _block_none(claim, store, embedder):
    return []


def _verify_all(atoms, passages):
    from precis.taproot.reground import AtomVerifyResult

    p = passages[0]
    return [
        AtomVerifyResult(i, True, p.chunk_ord, p.text, None)
        for i, _ in enumerate(atoms)
    ]


def _qualify_echo(proposed: str, passage: str):
    from precis.taproot.canon import CanonicalClaim
    from precis.taproot.directed import QualifyResult

    return QualifyResult(
        supported=True,
        claim=CanonicalClaim(sentence=proposed, scope={}),
        quote=passage,
        reason="test",
    )


def _seed_convert_draft(runtime_with_store) -> tuple[str, str]:
    """A draft ``cvdraft`` with one paragraph citing ``[pc<chunk>]`` on a
    seeded paper chunk; returns ``(draft slug, paragraph dc<id> handle)``."""
    from precis.handlers.draft import DraftHandler
    from tests.workers._helpers import seed_chunk, seed_ref

    store = runtime_with_store.hub.store
    paper = seed_ref(store, title="src paper", kind="paper")
    # Real body prose: a two-word stub reads as title/author front matter and
    # is refused as evidence grounding (gripe 245842).
    pc = seed_chunk(
        store,
        ref_id=paper,
        text="The measured ribbons remain semiconducting at room temperature.",
    )

    proj = store.insert_ref(kind="todo", slug=None, title="Proj").id
    draft = DraftHandler(hub=runtime_with_store.hub)
    draft.put(id="cvdraft", title="T", project=proj)
    draft_ref = store.get_ref(kind="draft", id="cvdraft")
    title_h = store.drafts.reading_order(draft_ref.id)[0].handle
    draft.put(
        id="cvdraft",
        chunk_kind="paragraph",
        text=f"Ribbons are semiconducting [pc{pc}].",
        at={"after": title_h},
    )
    para = store.drafts.reading_order(draft_ref.id)[-1]
    return "cvdraft", para.dc


def test_convert_cites_dry_run_then_apply_stales_approval(
    convert_client: TestClient, runtime_with_store, monkeypatch
) -> None:
    import precis_web.routes.drafts as drafts_mod

    monkeypatch.setattr(
        drafts_mod,
        "_backfill_extract_claim",
        _extract_const("Ribbons are semiconducting."),
    )
    monkeypatch.setattr(drafts_mod, "_backfill_block", _block_none)
    monkeypatch.setattr(drafts_mod, "_backfill_verify_atoms", _verify_all)
    monkeypatch.setattr(drafts_mod, "_backfill_qualify", _qualify_echo)

    slug, dc = _seed_convert_draft(runtime_with_store)
    store = runtime_with_store.hub.store
    chunk_id = int(dc[2:])

    # Human-approve the chunk at its pre-convert sha.
    store.drafts.record_review(chunk_id, "human")
    assert store.drafts.review_status_for_chunk(chunk_id)[0].dirty is False

    # dry_run=True (also the default): a preview, nothing written.
    r = convert_client.post(
        f"/drafts/{slug}/cites/convert", json={"dc": dc, "dry_run": True}
    )
    assert r.status_code == 200
    body = r.json()
    assert body["dry_run"] is True
    assert body["chunks"][0]["groups"][0]["action"] == "new"
    assert store.drafts.get_draft_chunk(dc).text.startswith(
        "Ribbons are semiconducting [pc"
    )
    assert store.drafts.review_status_for_chunk(chunk_id)[0].dirty is False  # unchanged

    # apply: rewrites [pc<id>] -> [fi<hub>] through the normal edit door.
    r2 = convert_client.post(
        f"/drafts/{slug}/cites/convert", json={"dc": dc, "dry_run": False}
    )
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["dry_run"] is False
    rewritten = body2["chunks"][0]["rewritten_text"]
    assert rewritten is not None and "[fi" in rewritten
    assert store.drafts.get_draft_chunk(dc).text == rewritten

    # Acceptance criterion: the chunk's approval is now stale (content_sha
    # bumped through the edit door).
    assert store.drafts.review_status_for_chunk(chunk_id)[0].dirty is True


def test_convert_cites_dry_run_default_true(
    convert_client: TestClient, runtime_with_store, monkeypatch
) -> None:
    import precis_web.routes.drafts as drafts_mod

    monkeypatch.setattr(
        drafts_mod, "_backfill_extract_claim", _extract_const("A claim.")
    )
    monkeypatch.setattr(drafts_mod, "_backfill_block", _block_none)
    monkeypatch.setattr(drafts_mod, "_backfill_verify_atoms", _verify_all)
    monkeypatch.setattr(drafts_mod, "_backfill_qualify", _qualify_echo)

    slug, dc = _seed_convert_draft(runtime_with_store)
    store = runtime_with_store.hub.store
    before = store.drafts.get_draft_chunk(dc).text

    r = convert_client.post(f"/drafts/{slug}/cites/convert", json={"dc": dc})
    assert r.status_code == 200
    assert r.json()["dry_run"] is True
    assert store.drafts.get_draft_chunk(dc).text == before  # nothing written


def test_convert_cites_unknown_dc_404(convert_client: TestClient) -> None:
    r = convert_client.post(
        "/drafts/no-such-draft/cites/convert", json={"dc": "dc999999"}
    )
    assert r.status_code == 404


# ── /drafts/new poster profile ACL (gr490266) ──────────────────────


@pytest.fixture
def poster_acl(monkeypatch):
    """Sign in as alice; ``resolve_profile_ref`` knows only alice's pf7."""
    monkeypatch.setattr(
        "precis_web.routes.drafts.current_user",
        lambda request: SimpleNamespace(login="alice"),
    )

    def _fake(store, ident, *, owner):
        if owner == "alice" and str(ident) in ("7", "pf7", "mine"):
            return SimpleNamespace(id=7)
        return None

    monkeypatch.setattr("precis.profiles.resolve_profile_ref", _fake)


def _post_poster(client: TestClient, profile: str):
    return client.post(
        "/drafts/new",
        data={
            "title": "Poster",
            "doctype": "poster",
            "summary": "A poster.",
            "profile": profile,
        },
        follow_redirects=False,
    )


def test_new_draft_poster_cross_owner_profile_refused(
    draft_client: TestClient, draft_runtime: FakeRuntime, poster_acl
) -> None:
    r = _post_poster(draft_client, "9")
    assert r.status_code == 400
    assert draft_runtime.calls == []


@pytest.mark.parametrize("sel", ["7", "pf7", "mine"])
def test_new_draft_poster_own_profile_pins_numeric_id(
    draft_client: TestClient, draft_runtime: FakeRuntime, poster_acl, sel: str
) -> None:
    _post_poster(draft_client, sel)
    verb, args = draft_runtime.calls[0]
    assert verb == "put" and args["kind"] == "todo"
    assert args["meta"]["workspace"]["poster"] == {"profile": 7}


def test_new_draft_poster_profile_without_user_refused(
    draft_client: TestClient, draft_runtime: FakeRuntime, monkeypatch
) -> None:
    monkeypatch.setattr("precis_web.routes.drafts.current_user", lambda request: None)
    r = _post_poster(draft_client, "7")
    assert r.status_code == 400
    assert draft_runtime.calls == []


@pytest.mark.parametrize("scope", ["none", "stale", "all"])
def test_pdf_preflight_uses_refreshed_report(
    monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    """Use the check result for the gate even when memoized refs predate it."""
    from types import SimpleNamespace

    from starlette.requests import Request

    from precis_web.routes import drafts

    checked = DraftRetractionReport(papers=[_cited("paper", "retracted")])
    seen: dict[str, Any] = {}

    def check(store: Any, ref: Any, **kwargs: Any) -> DraftRetractionReport:
        seen.update(kwargs)
        return checked

    def gate(store: Any, ref: Any, **kwargs: Any) -> Any:
        assert kwargs["retraction_report"] is checked
        return SimpleNamespace(blocked=True)

    monkeypatch.setattr(retraction_mod, "draft_retraction_report", check)
    monkeypatch.setattr(drafts, "draft_export_preflight", gate)
    monkeypatch.setattr(drafts, "_crossref_mailto", lambda: "crossref@example.org")
    request = Request(
        {
            "type": "http",
            "path": "/drafts/nt/export/start",
            "query_string": f"retraction_check={scope}".encode(),
        }
    )
    store: Any = object()
    assert drafts._export_preflight(
        store, object(), request, check_retractions=True
    ).blocked
    assert seen == {
        "check": scope != "none",
        "force": scope == "all",
        "mailto": "crossref@example.org",
    }
    assert request.scope["retraction_report"] is checked
    assert request.scope["retraction_check"] == scope


def _citation_table() -> Any:
    """A built citation table (gr725269): one retracted paper cited in a
    block, one never-checked paper with no DOI and no full text."""
    from precis.export.citation_table import CitationRow, CitationTable, CitingPlace

    retracted = CitationRow(
        paper=CitedPaper(
            ref_id=3,
            slug="smith2024",
            title="Paper smith2024",
            status="retracted",
            checked_at=datetime(2026, 11, 1, tzinfo=UTC),
            doi="10.1/s",
        ),
        short_ref="Smith'24",
        year=2024,
        fulltext=True,
        check="retracted",
        reason="",
        source="rw",
        places=[CitingPlace("dc2", "Intro", "pa3")],
    )
    unchecked = CitationRow(
        paper=CitedPaper(ref_id=4, slug="ghost404", title="Paper ghost404"),
        short_ref="Ghost'19",
        year=2019,
        fulltext=False,
        check="never",
        reason="no_doi",
        source="",
    )
    return CitationTable(
        rows=[retracted, unchecked], unresolved=[], report=DraftRetractionReport()
    )


def test_citations_page_lists_rows_and_filters(
    draft_client: TestClient, monkeypatch
) -> None:
    """The citation table page (gr725269): compact rows with the citing
    block's jump link, the reason a check cannot run, and the filters."""
    import precis.export.citation_table as table_mod

    monkeypatch.setattr(
        table_mod, "build_citation_table", lambda store, ref: _citation_table()
    )
    r = draft_client.get("/drafts/nt/citations")
    assert r.status_code == 200
    assert "Smith&#39;24" in r.text or "Smith'24" in r.text
    assert "/drafts/nt?focus=dc2" in r.text
    assert "/drafts/nt/retractions/dc2" in r.text
    assert "cannot check: no DOI on record" in r.text
    assert "full text missing" in r.text
    assert "Check all unchecked" in r.text

    only = draft_client.get("/drafts/nt/citations?only=missing")
    assert "ghost404" in only.text and "Paper smith2024" not in only.text

    view = draft_client.get("/smartdraft/nt")
    assert "/drafts/nt/citations" in view.text


def test_citations_check_posts_one_paper_or_all_unchecked(
    draft_client: TestClient, monkeypatch
) -> None:
    import precis.export.citation_table as table_mod

    seen: list[Any] = []

    def fake_check(store, ref, *, ref_ids, mailto):
        seen.append(ref_ids)
        return _citation_table(), 1

    monkeypatch.setattr(table_mod, "check_citations", fake_check)
    one = draft_client.post("/drafts/nt/citations/check", data={"ref_id": "3"})
    assert one.status_code == 200 and "Checked 1 paper(s)." in one.text
    draft_client.post("/drafts/nt/citations/check", data={})
    assert seen == [[3], None]
    bad = draft_client.post("/drafts/nt/citations/check", data={"ref_id": "pa3"})
    assert bad.status_code == 400
