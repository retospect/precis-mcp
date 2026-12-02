"""Fixtures for the precis_web route tests.

The routes read structured data off a ``Store`` and route writes
through ``runtime.dispatch_with_status``. These fakes implement just
enough of both surfaces to exercise every route without a Postgres
connection: ``list_refs`` / ``search_refs_lexical`` / ``fetch_refs_by_ids``
return canned refs, and the fake pool's cursor returns empty result
sets (so the tag-join / status SQL degrades cleanly — exactly the
defensive path the ``_safe`` wrapper and tag defaults are built for).

``FakeStore`` below subclasses the shared seed in ``tests._fakes`` —
see that module's docstring for the "doesn't parse SQL" caveat that
applies here too (this is why ``test_drive_sql.py`` /
``test_status_sql.py`` / ``test_structure_sql.py`` exist as real-Postgres
companions to the route tests in this directory).
"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from precis.store._draft_ops import DraftReviewRow
from precis.structure.cell import Cell
from precis.structure.scene import Scene
from precis_web.app import create_app
from precis_web.config import WebConfig
from tests._fakes import FakeStore as _FakeStoreBase


def make_ref(**kw: Any) -> SimpleNamespace:
    """A duck-typed ``Ref`` carrying the attrs the routes read."""
    base = {
        "id": 1,
        "kind": "todo",
        "slug": None,
        "title": "untitled",
        "year": None,
        "parent_id": None,
        "pdf_sha256": None,
        "authors": None,
        "updated_at": None,
        "meta": {},
        "human_verified_at": None,
        "human_verified_by": None,
        "human_verified_note": None,
    }
    base.update(kw)
    return SimpleNamespace(**base)


class _FakeCursor:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def fetchall(self) -> list[Any]:
        return self._rows

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None


class _FakeConn:
    def execute(self, sql: str, params: Any = None) -> _FakeCursor:
        return _FakeCursor([])

    @contextmanager
    def transaction(self):
        # Write paths scope their statements (e.g. /tags/delete).
        yield self

    def commit(self) -> None:  # write paths (e.g. vault set/delete) commit
        return None

    def rollback(self) -> None:
        return None


class _FakePool:
    @contextmanager
    def connection(self):
        yield _FakeConn()


class FakeStore(_FakeStoreBase):
    chunks = property(
        lambda self: self
    )  # chunks carve: flat fake doubles as its own sub-store

    def stored_body_byte_counts(self, ref_ids: Any) -> dict[int, int]:
        """The ring's stored-size read (``ref_body_bytes``): the fake has
        no side table, so every ref is "not yet computed" (no size)."""
        return {}

    def __init__(self) -> None:
        super().__init__()
        self.pool = _FakePool()
        #: Kinds the fake's ``ref_kinds_present`` reports as owning
        #: ``refs`` rows — the /drive "Other" facet drops kinds that can
        #: never produce a row (gr664402). Seeded as the un-hubbed
        #: ``_kind_buckets`` fallback roster plus the usual ref-backed
        #: "other" kinds (a populated corpus); a test shrinks it to
        #: exercise the drop.
        self.ref_kinds: set[str] = {
            "agentlog",
            "alert",
            "alias",
            "anki",
            "cad",
            "cfp",
            "checklist",
            "citation",
            "component",
            "concept",
            "conv",
            "datasheet",
            "draft",
            "edgar",
            "figure",
            "finding",
            "fleet",
            "folder",
            "gripe",
            "job",
            "llm",
            "make",
            "markdown",
            "material",
            "math",
            "memory",
            "mermaid",
            "message",
            "news",
            "oracle",
            "orcid",
            "paper",
            "part",
            "patent",
            "pathway",
            "pcb",
            "perplexity-reasoning",
            "perplexity-research",
            "plan",
            "plaintext",
            "pres",
            "profile",
            "protein",
            "provenance",
            "quest",
            "route",
            "rxn",
            "se",
            "semanticscholar",
            "structure",
            "taxon",
            "tex",
            "todo",
            "web",
            "websearch",
            "wikipedia",
            "youtube",
        }
        #: ref_ids the fake reports as carrying OPEN:needs-triage (tests
        #: populate this to exercise the triage panel / tag-clear paths).
        self.triaged_ref_ids: set[int] = set()
        #: {ref_id: {open-value, …}} the fake reports via ``ref_tag_values``
        #: (the batched flag-state probe for a list view — tests populate
        #: it to render active read-later / must-read / skim buttons).
        self.ref_open_values: dict[int, set[str]] = {}
        #: ref_ids soft-deleted via the web delete route (the route calls
        #: the store directly — paper delete is web-only, not dispatched).
        self.deleted_ref_ids: set[int] = set()
        #: {ref_id: ref} soft-deleted refs reachable ONLY via
        #: ``fetch_refs_by_ids(include_deleted=True)`` — seeds the tombstone /
        #: undelete route tests (a dangling link to a removed ref). ``restore_ref``
        #: pops from here; ``restored_ref_ids`` records the calls.
        self.deleted_refs: dict[int, Any] = {}
        self.restored_ref_ids: list[int] = []
        #: (victim, survivor) pairs merged via the resolve-duplicate route.
        self.merges: list[tuple[int, int]] = []
        #: ref_ids stamped via touch_viewed (the reader page-open access
        #: stamp that drives the drafts most-recently-opened order).
        self.viewed: list[int] = []
        #: {ref_id, source, event, payload} dicts written via append_event
        #: (e.g. POST /downloads/mark-tried's manual:open log).
        self.appended_events: list[dict[str, Any]] = []
        #: {login: {ref_id: favorited-at datetime}} — in-memory
        #: ``ref_favorites`` fake for the /favorites routes (per-user,
        #: insertion-ordered dict; ``list_favorites`` returns newest first).
        self.favorites: dict[str, dict[int, Any]] = {}
        #: (ref_id, meta-updates) tuples written via stamp_ref_meta — the
        #: genre/brief workspace writes from the /drafts/<id>/workspace route.
        self.meta_writes: list[tuple[int, dict[str, Any]]] = []
        #: (ref_id, scheme, value) tuples written via set_ref_identifier
        #: (the slug-rename path), plus cite_keys to report as taken so the
        #: collision branch can be exercised.
        self.identifier_writes: list[tuple[int, str, str]] = []
        self.taken_cite_keys: set[str] = set()
        #: {(ref_id, ord): summary} a test seeds to exercise the
        #: chunk_summaries_bulk-backed row preview (Drive search rows).
        self.chunk_summaries: dict[tuple[int, int], str] = {}
        #: Overridable lexical-match total for the count_chunks_lexical
        #: distinct-refs call (the /drive "showing N of ~K" header) — 0 by
        #: default.
        self.result_total = 0
        #: kwargs from the most recent count_chunks_lexical(kinds=…,
        #: distinct_refs=True) call, so a test can assert the filters it
        #: was invoked with.
        self.result_total_call: dict[str, Any] | None = None
        #: Corpus-presence ledger fakes. ``missing_pdf_shas`` are the shas
        #: ``pdf_missing`` reports as held-but-missing (empty → nothing
        #: flagged); ``storage_paths`` seeds ``pdf_storage_path``;
        #: ``storage_path_writes`` records ``set_pdf_storage_path`` calls.
        self.missing_pdf_shas: set[str] = set()
        self.storage_paths: dict[str, str] = {}
        self.storage_path_writes: list[tuple[str, str]] = []
        #: {pdf_sha256: size_bytes} — the ``pdfs.size_bytes`` the
        #: ``pdf_size_bytes`` fake reports (the /files route's
        #: cite_key-fallback corroboration).
        self.pdf_sizes: dict[str, int] = {}
        #: {(sha256, ref_id): (bytes, mime)} — the ``chunk_blobs`` rows the
        #: ``chunk_blob_for_ref`` fake serves (the /files/blob route's
        #: ref-bound fetch).
        self.chunk_blob_seed: dict[tuple[str, int], tuple[bytes, str]] = {}
        #: Canned sidebar-nav hits per scope_ref_id: lists of
        #: (block, ref, score) for the search_blocks_* fakes.
        self.nav_hits: dict[int, list[Any]] = {}
        #: ref_ids passed to bump_salience_for_ref — the reader heats a
        #: document on open (summarize hot tier + dreamer signal).
        self.salience_bumps: list[int] = []
        #: Canned chunk-handle table for resolve_handle: chunk_id ->
        #: (ref_id, ord, kind). Tests populate it to exercise the
        #: console resolver's chunk-handle branch (``pc…``).
        self.chunk_handles: dict[int, tuple[int, int, str]] = {}
        # ── Sources/Cited tabs (the paper viewer's S2 neighbour tabs) ──
        #: Canned S2 neighbour rows the /papers/{id}/refs/{direction}
        #: fragment reads: {(ref_id, 'cites'|'cited_by'): [row, ...]},
        #: each row a SimpleNamespace carrying s2_id/doi/title/year/
        #: held_ref_id (the S2Neighbor fields the routes read).
        self.s2_neighbors: dict[tuple[int, str], list[Any]] = {}
        #: Canned parsed-bibliography rows (citation-sources-tab):
        #: {ref_id: [row, ...]}, each row a SimpleNamespace carrying
        #: marker/raw_text/doi/s2_id/year/held_ref_id (the BibEntry
        #: fields the routes read). Empty by default — the "renders
        #: exactly as today" no-op case (AC2).
        self.bib_entries: dict[int, list[Any]] = {}
        #: Canned held incoming `cites` links (the "held" half of the
        #: Cited tab union): {ref_id: [Link-shaped row with src_ref_id]}.
        self.cites_in: dict[int, list[Any]] = {}
        self.cites_out: dict[int, list[Any]] = {}
        #: Canned quest→quest ``serves`` edges (the quest lineage /
        #: ``/refs/quest`` tree tests) — each a SimpleNamespace carrying
        #: ``src_ref_id``/``dst_ref_id`` per the ``serves`` convention
        #: (``src`` = child/sub-quest, ``dst`` = the quest it serves).
        self.serves_links: list[Any] = []
        #: {(scheme, value): ref_id} — find_ref_by_identifier's canned
        #: table (the fetch-ref route's post-dispatch resolve).
        self.identifier_lookup: dict[tuple[str, str], int] = {}
        #: (ref_id, direction) calls the fake reports as "already fresh"
        #: — unused by default (ensure_s2_neighbors is monkeypatched at
        #: the routes-module import site in the refs-tab tests, so this
        #: store method is rarely exercised directly).
        self.s2_neighbors_fresh_ids: set[int] = set()
        #: (owner_ref_id, held_ref_id, s2_id, doi) tuples recorded by
        #: update_s2_neighbor_held — the fetch-ref route's post-mint
        #: stamp, so a test can assert what was stamped.
        self.s2_neighbor_held_updates: list[
            tuple[int, int, str | None, str | None]
        ] = []
        #: ref_ids lists passed to requeue_stubs_for_fetch(ref_ids=...)
        #: (the single-paper Fetch's queue-jump call).
        self.requeue_ref_id_calls: list[list[int]] = []
        #: {ref_id: Scene} — the pathway-explorer's per-state ``structure_load``
        #: fake (tests/precis_web/test_pathway_detail.py builds real
        #: ``precis.structure.Scene`` objects via ``apply_ops``, same as the
        #: real store's in-memory working object). A ref_id not
        #: seeded here degrades the same as a real store's dangling structure
        #: ref — the route treats a ``structure_load`` failure as "no
        #: geometry linked", never a 500.
        self.structure_scenes: dict[int, Any] = {}
        self.todos = [
            make_ref(id=1, kind="todo", title="Build the thing", parent_id=None),
            make_ref(id=2, kind="todo", title="Draft the spec", parent_id=1),
        ]
        self.papers = [
            make_ref(
                id=10,
                kind="paper",
                slug="smith2024",
                title="A paper",
                year=2024,
                pdf_sha256="abc",
                authors=[{"family": "Smith", "given": "Jane"}],
                meta={"abstract": "<jats:p>We study <b>X</b> in depth.</jats:p>"},
            ),
            make_ref(
                id=11,
                kind="paper",
                slug="jones2025",
                title="Another paper",
                year=2025,
                pdf_sha256="def",
                authors=[{"family": "Jones", "given": "Bob"}],
                meta={},  # no publisher abstract -> backfilled from chunks
            ),
            # Stubs for the Papers-Needed tab — pdf_sha256 None.
            make_ref(
                id=90,
                kind="paper",
                slug="javey2003",
                title="Ballistic carbon nanotube field-effect transistors",
                year=2003,
                pdf_sha256=None,
                authors=[],
                meta={},
            ),
            make_ref(
                id=91,
                kind="paper",
                slug="novoselov2004",
                title="",
                year=None,
                pdf_sha256=None,
                authors=[],
                meta={},
            ),
        ]
        self.memories = [
            make_ref(id=20, kind="memory", title="A decision"),
            make_ref(id=21, kind="memory", title="An idea"),
        ]
        # A failed plan_tick job under an LLM-planner todo (id=81), plus a
        # legacy orphan job (no parent) — the two branches of the job
        # detail actions strip.
        self.todos.append(
            make_ref(
                id=81,
                kind="todo",
                title="Plan the campaign",
                parent_id=None,
                meta={"llm_tier": "opus"},
            )
        )
        self.jobs = [
            make_ref(
                id=80,
                kind="job",
                title="plan_tick (dispatched from todo:81)",
                parent_id=81,
                meta={
                    "job_type": "plan_tick",
                    "executor": "claude_inproc",
                    "transcript": '{"type":"assistant"}',
                },
            ),
            make_ref(
                id=82,
                kind="job",
                title="orphan job",
                parent_id=None,
                meta={"job_type": "fix_gripe"},
            ),
        ]
        self.oracles = [
            make_ref(id=30, kind="oracle", slug="planck-constant", title="Planck"),
        ]
        # A quest for the /refs/quest/<id> hub-dashboard tests. No dossier/
        # paper/servers seeded by default — the dashboard's empty states
        # are exercised against this fixture; individual tests monkeypatch
        # the quest.dossier / quest.gaps reads for the "data present" cases.
        self.quests = [
            make_ref(
                id=97,
                kind="quest",
                title=(
                    "A NO->NH3 catalyst with no external energy\n\n"
                    "Rubric: NH3 selectivity, yield, stability"
                ),
                prio=3,
            ),
        ]
        # Web ref to exercise the expanded-allowlist detail path —
        # T12.6 expanded ``_REFS_BROWSABLE_KINDS`` to 19+ kinds but
        # the legacy ``_REF_KIND_LABEL`` only had 6, so /refs/web/N
        # KeyError'd on the lookup. Carry one fixture so the
        # regression test can hit the route.
        self.webs = [
            make_ref(
                id=70,
                kind="web",
                slug="example.com/page",
                title="A cached web page",
            ),
        ]
        # A pres slide deck for the /pres reader/editor render test.
        self.press = [
            make_ref(
                id=60,
                kind="pres",
                slug="2001-lecture01",
                title="lecture01",
                pdf_sha256="pdeck",
                meta={"authors": ["Payne, M. C."], "venue": "CASTEP Workshop"},
            ),
        ]
        # A datasheet for the /datasheets reader render test — carries the
        # vendor / sub-type / part meta the datasheet Meta panel edits.
        self.datasheets = [
            make_ref(
                id=95,
                kind="datasheet",
                slug="esp32c3",
                title="ESP32-C3 Datasheet",
                pdf_sha256="dsheet",
                meta={
                    "vendor": "Espressif Systems",
                    "subtype": "app-note",
                    "part_lcsc": "C2934569",
                },
            ),
        ]
        # A gripe for the /gripes workbench detail test. ``title`` is the
        # full filed text verbatim (mirrors ``file_gripe_readonly`` —
        # there's no separate title field); the body+comment chunks live
        # in ``_conv_blocks`` below (a generic pos/text/meta/chunk_kind
        # store, not conv-specific despite the attr name).
        self.gripes = [
            make_ref(
                id=96,
                kind="gripe",
                title="the paper slug NotFound error doesn't suggest near matches",
            ),
        ]
        # A cached YouTube transcript for the /refs/youtube detail card.
        # The scraped watch-page meta lives in cache_state.meta (returned
        # by get_cache_entry_by_slug), not on the ref.
        self.youtubes = [
            make_ref(
                id=52100,
                kind="youtube",
                slug="dQw4w9WgXcQ",
                title="Rick Astley - Never Gonna Give You Up",
            ),
        ]
        #: {(kind, slug): cache_state.meta} for get_cache_entry_by_slug.
        self.cache_meta_by_slug: dict[tuple[str, str], dict[str, Any]] = {
            ("youtube", "dQw4w9WgXcQ"): {
                "video_id": "dQw4w9WgXcQ",
                "thumbnail_url": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
                "channel_name": "Rick Astley",
                "channel_url": "https://www.youtube.com/@RickAstleyYT",
                "duration_s": 213,
                "published_at": "2009-10-25",
            },
        }
        self.convs = [
            make_ref(
                id=40,
                kind="conv",
                slug="discord/111/222/333",
                title="A thread",
            ),
        ]
        # Canned turns for conv id=40, keyed by ref_id. Blocks expose
        # ord / text / meta (author, ts) like the real ChunkRow dataclass.
        self._conv_blocks: dict[int, list[Any]] = {
            40: [
                SimpleNamespace(
                    ord=0,
                    text="hello there",
                    meta={"author": "alice", "ts": "2026-06-14T20:00:00Z"},
                ),
                SimpleNamespace(
                    ord=1,
                    text="general kenobi",
                    meta={"author": "bob", "ts": "2026-06-14T20:01:00Z"},
                ),
            ],
            # Gripe 96's body (chunk_kind='gripe_body') + one comment
            # (chunk_kind='gripe_comment') for the /gripes detail test.
            96: [
                SimpleNamespace(
                    ord=0,
                    text="the paper slug NotFound error doesn't suggest near matches",
                    meta={},
                    chunk_kind="gripe_body",
                ),
                SimpleNamespace(
                    ord=1,
                    text="only triggers when the slug has a hyphen",
                    meta={},
                    chunk_kind="gripe_comment",
                ),
            ],
        }

    @property
    def drafts(self) -> FakeStore:
        # Real Store composes a DraftStore sub-store (store.drafts); this
        # fake keeps its draft methods flat on self, so self-as-sub-store
        # satisfies ``store.drafts.<method>(...)`` call sites migrated off
        # the transitional facade (see codereview-store-decomposition).
        return self

    def _for_kind(self, kind: str | None) -> list[Any]:
        pools = {
            "todo": self.todos,
            "paper": self.papers,
            "memory": self.memories,
            "oracle": self.oracles,
            "conv": self.convs,
            "web": self.webs,
            "job": self.jobs,
            "pres": self.press,
            "datasheet": self.datasheets,
            "youtube": self.youtubes,
            "gripe": self.gripes,
            "quest": self.quests,
        }
        if kind is None:
            return [r for pool in pools.values() for r in pool]
        return pools.get(kind, [])

    def get_cache_entry_by_slug(self, *, kind: str, slug: str):
        """Return a (ref, cache) pair for a cached slug, cache carrying
        the scraped ``meta`` dict — enough for the youtube detail card."""
        meta = self.cache_meta_by_slug.get((kind, slug))
        if meta is None:
            return None
        ref = next((r for r in self._for_kind(kind) if r.slug == slug), None)
        if ref is None:
            return None
        return ref, SimpleNamespace(meta=meta)

    def list_chunks_for_ref(self, ref_id: int, **kw: Any) -> list[Any]:
        # Overrides the shared base's ``self._blocks`` lookup — this
        # fixture's canned-block map is named ``_conv_blocks`` and is
        # poked directly by several other test files, so it keeps its
        # own name rather than aliasing onto the base's attribute.
        return list(self._conv_blocks.get(ref_id, []))

    def get_chunk(self, ref_id: int, *, pos=None, slug=None, **kw: Any):
        """Single-chunk lookup over ``_conv_blocks`` by ord — backs the
        Drive title-pin's representative-block probe (the card at
        ``pos=-1``, else a body chunk). ``slug`` isn't modelled."""
        for b in self._conv_blocks.get(ref_id, []):
            if pos is not None and getattr(b, "ord", None) == pos:
                return b
            if (
                slug is not None
                and (getattr(b, "meta", None) or {}).get("slug") == slug
            ):
                return b
        return None

    def find_refs_by_title_similarity(
        self,
        *,
        kind=None,
        kinds=None,
        q,
        limit=3,
        min_similarity=0.6,
        exclude_ref_ids=None,
    ):
        """Canned title-similarity matches for the Drive search's title
        pin — tests seed ``self.title_similarity_hits`` with
        ``[(ref_id, sim)]``. Kind filtering resolves the seeded ref ids
        against the fake pools so a scoped search can't pin outside its
        kind set."""
        hits = list(getattr(self, "title_similarity_hits", []))
        pool = {r.id: r for r in self._for_kind(None)}
        want = set(kinds) if kinds is not None else ({kind} if kind else None)
        excluded = set(exclude_ref_ids or [])
        return [
            (rid, sim)
            for rid, sim in hits
            if rid in pool
            and rid not in excluded
            and (want is None or pool[rid].kind in want)
        ][:limit]

    def fetch_ref_ids_by_slugs(self, slugs, *, kind: str):
        """Resolve cite_key slugs → ref ids (the slug-addressed detail
        route). Live papers in the fixture pool only."""
        wanted = {s for s in slugs if s}
        return [r.id for r in self._for_kind(kind) if r.slug in wanted]

    def chunk_pages(self, ref_id: int, ords) -> dict[int, int]:
        """No page provenance in the fake corpus — sidebar nav still
        works, the PDF jump just has no page hint."""
        return {}

    def bump_salience_for_ref(self, ref_id: int) -> int:
        """Record the reader's on-open heat bump so a test can assert the
        just-viewed document was surfaced to the summarize hot tier."""
        self.salience_bumps.append(ref_id)
        return 0

    def chunk_summaries_for(self, ref_id: int, ords) -> dict[int, str]:
        """No llm-v1 summaries in the fake corpus — search rows carry an
        empty summary and the client falls back to keyword chips."""
        return {}

    def chunk_summaries_bulk(
        self, pairs: list[tuple[int, int]]
    ) -> dict[tuple[int, int], str]:
        """Batch companion to ``chunk_summaries_for`` — reads the
        overridable ``self.chunk_summaries`` seed dict so a test can
        exercise the summary-preview path; empty by default."""
        return {p: self.chunk_summaries[p] for p in pairs if p in self.chunk_summaries}

    def chunk_llm_summaries_for_ref(
        self, ref_id: int, **kw: Any
    ) -> list[dict[str, Any]]:
        """Per-chunk summary list for the rapid-nav /chunks endpoint. Empty
        in the fake corpus (no body chunks); the contract is a list."""
        return []

    def search_chunks_semantic(self, *, query_vec, scope_ref_id=None, limit=20, **kw):
        """Return canned (block, ref, distance) hits for the paper-nav
        search route. Tests populate ``self.nav_hits`` per ref."""
        return list(self.nav_hits.get(scope_ref_id, []))

    def search_chunks_lexical(self, *, q, scope_ref_id=None, limit=20, **kw):
        """Keyword path — same canned hits as the semantic path so the
        route's result-shaping is exercised either way."""
        return list(self.nav_hits.get(scope_ref_id, []))

    def ref_ids_with_chunks(self, ref_ids) -> set[int]:
        # Fake corpus has no body chunks — the "has chunks" badge/filter
        # degrades to "none ingested". Routes handle the empty set.
        return set()

    def count_chunks(self, ref_id: int) -> int:
        return len(self._conv_blocks.get(ref_id, []))

    def links_for(self, ref_id, *, direction="both", relation=None):
        # No follow-up discussions in the fake — detail pages render the
        # empty Discussion state. The one populated case: held incoming
        # `cites` links (the Cited tab's held half) — tests seed
        # ``self.cites_in``.
        if direction == "in" and relation == "cites":
            return list(self.cites_in.get(ref_id, []))
        if direction == "out" and relation == "cites":
            return list(self.cites_out.get(ref_id, []))
        if relation == "serves":
            # Quest lineage / tree tests seed ``self.serves_links``.
            out = []
            for ln in self.serves_links:
                if (direction in ("in", "both") and ln.dst_ref_id == ref_id) or (
                    direction in ("out", "both") and ln.src_ref_id == ref_id
                ):
                    out.append(ln)
            return out
        return []

    def list_s2_neighbors(self, ref_id, direction):
        # The Sources/Cited fragment's neighbour-list read — tests seed
        # ``self.s2_neighbors``; empty by default (renders the "no
        # reference data" note).
        return list(self.s2_neighbors.get((ref_id, direction), []))

    def list_bib_entries(self, ref_id):
        # The Sources tab's parsed-bibliography read (citation-sources-
        # tab) — tests seed ``self.bib_entries``; empty by default (no
        # ``paper_bib_entries`` rows -> today's positional-index-only
        # rendering, AC2).
        return list(self.bib_entries.get(ref_id, []))

    def s2_neighbors_fresh(self, ref_id: int) -> bool:
        return ref_id in self.s2_neighbors_fresh_ids

    def find_ref_by_identifier(self, scheme, value, *, kind=None):
        # fetch-ref's post-dispatch resolve of the minted/reused stub —
        # tests seed ``self.identifier_lookup``.
        return self.identifier_lookup.get((scheme, value))

    def update_s2_neighbor_held(
        self, ref_id, held_ref_id, *, s2_id=None, doi=None, conn=None
    ) -> int:
        self.s2_neighbor_held_updates.append((ref_id, held_ref_id, s2_id, doi))
        n = 0
        for key in ((ref_id, "cites"), (ref_id, "cited_by")):
            for row in self.s2_neighbors.get(key, []):
                if (s2_id and getattr(row, "s2_id", None) == s2_id) or (
                    doi and getattr(row, "doi", None) == doi
                ):
                    row.held_ref_id = held_ref_id
                    n += 1
        return n

    def chunk_connections(self, ref_id, handles):
        # No graph edges in the base fake corpus — DraftFakeStore /
        # SmartDraftFakeStore (and gripe-178766 link-panel tests) override
        # this with canned in/out rows keyed by handle.
        return {}

    def anchored_todos(self, handles):
        # No anchored change-request todos ("flags", gripe 178766) in the
        # base fake corpus — a test overrides this with canned cards keyed
        # by (bare) handle.
        return {}

    def universal_chunks(self, handles):
        # ``{handle: {kind, ref_id, ord, chunk_kind, text}}`` — the fake
        # resolves nothing by default; SmartDraftFakeStore overrides with
        # its own ``_chunks`` (gr553412's badge section-title lookup).
        return {}

    # Figure medium resolver — safe defaults; DraftFakeStore
    # overrides for its blob-backed figure fixtures.
    def chunk_blob_version(self, chunk_id) -> str | None:
        return None

    def chunk_blob_for_ref(self, sha256: str, ref_id: int):
        """``(bytes, mime)`` for a chunk_blobs row, ref-bound — the
        /files/blob route's fetch. Tests seed ``self.chunk_blob_seed``
        with ``{(sha, ref_id): (bytes, mime)}``; the ref binding is part
        of the key because it IS the contract under test."""
        return self.chunk_blob_seed.get((sha256, ref_id))

    def image_blobs_for_ords(self, ref_id: int, ords):
        """``ord → (chunk_id, sha256, mime)`` for blob-carrying chunks —
        empty under the fake corpus; the page_image view's crop probe
        degrades to the page-pointer path."""
        return {}

    def figure_canvas_ref(self, chunk_id):
        return None

    def structure_load(self, ref_id: int):
        """The pathway explorer's geometry source — a canned ``Scene`` from
        ``self.structure_scenes``, mirroring the real ``Store.structure_load``
        return shape (``(Scene, {label: atom_id})``). An unseeded ref_id
        returns an atom-less ``Scene`` (empty ``atoms``/``bonds``/``measures``)
        rather than raising — that's what the real store degrades to for a
        ref with no ``struct_atoms`` rows (missing / not-yet-fetched), not a
        ``KeyError``. The pathway route's "no geometry linked" branch (AC4)
        is keyed on ``not scene.atoms``, so this fake has to hit that same
        branch, not the (still-defensive) exception handler around the call."""
        return self.structure_scenes.get(ref_id) or Scene(
            cell=Cell(np.eye(3) * 10.0)
        ), {}

    def get_ref(self, *, kind: str, id, include_deleted: bool = False):
        for r in (
            self.todos
            + self.papers
            + self.memories
            + self.oracles
            + self.convs
            + self.webs
            + self.jobs
            + self.press
            + self.datasheets
            + self.quests
        ):
            if r.kind == kind and (r.slug == id or r.id == id):
                return r
        # The follow-up route ``put``s a conv via the (faked) runtime
        # dispatch, then resolves the slug → ref here. The fake dispatch
        # doesn't actually create the row, so synthesise the conv for
        # ``followup/`` slugs with a deterministic id.
        if kind == "conv" and isinstance(id, str) and id.startswith("followup/"):
            return make_ref(id=900000, kind="conv", slug=id, title="Follow-up")
        return None

    def resolve_handle(self, handle: str, *, conn: Any = None):
        """Decode a universal handle against the fixture pools.

        Record handles (``pa10``) resolve via the per-kind pool; chunk
        handles (``pc…``) via ``self.chunk_handles`` (``chunk_id ->
        (ref_id, ord, kind)``, populated by tests). Mirrors the real
        store's kind-match guard + ``None``-on-miss contract so the
        console resolver's handle branch can be exercised.
        """
        from precis.store.types import ResolvedHandle
        from precis.utils import handle_registry

        parsed = handle_registry.parse(handle)
        if parsed is None:
            return None
        kind, is_chunk, pk = parsed
        if is_chunk:
            info = self.chunk_handles.get(pk)
            if info is None or info[2] != kind:
                return None
            ref_id, ord_, row_kind = info
            ref = next((r for r in self._for_kind(kind) if r.id == ref_id), None)
            slug = getattr(ref, "slug", None) if ref is not None else None
            return ResolvedHandle(
                ref_id=ref_id,
                kind=kind,
                public_id=slug or str(ref_id),
                chunk_id=pk,
                chunk_ord=ord_,
            )
        ref = next((r for r in self._for_kind(kind) if r.id == pk), None)
        if ref is None:
            return None
        slug = getattr(ref, "slug", None)
        return ResolvedHandle(ref_id=pk, kind=kind, public_id=slug or str(pk))

    def resolve_chunk_token(self, token, *, conn: Any = None):
        """Fake mirror of ``DraftStore.resolve_chunk_token``'s
        universal-first precedence (gr693825): a ``dc<N>`` decimal
        address → its draft chunk; any other well-formed handle → the
        live ``resolve_handle`` target; only then the opaque-mint
        fallback (``get_draft_chunk``'s handle-column lookup) — so a
        legacy mint colliding with the decimal grammar can never outrank
        the live handle."""
        from precis.utils import handle_registry

        get_chunk = getattr(self, "get_draft_chunk", None)
        tok = str(token).strip()
        if tok.startswith("¶"):
            tok = tok[1:]
        parsed = handle_registry.parse(tok)
        if parsed is not None:
            kind, is_chunk, pk = parsed
            if is_chunk and kind == "draft" and get_chunk is not None:
                chunk = get_chunk(tok)
                if chunk is not None:
                    return chunk
            resolved = self.resolve_handle(tok)
            if resolved is not None:
                return resolved
        return get_chunk(tok) if get_chunk is not None else None

    @contextmanager
    def tx(self):
        # Write-path transaction (alert dismiss route). The empty-result
        # _FakeConn makes lifecycle SELECT-then-flip helpers take their
        # not-found no-op branch, which is exactly what route tests need.
        yield _FakeConn()

    def list_refs(
        self,
        *,
        kind: str | None = None,
        limit: int = 50,
        offset: int = 0,
        **kw: Any,
    ):
        return list(self._for_kind(kind))[offset : offset + limit]

    def touch_viewed(self, ref_id: int) -> None:
        # The reader stamps last_viewed_at on page open; record the ids so a
        # test can assert the access was registered.
        self.viewed.append(ref_id)

    def append_event(
        self,
        ref_id: int,
        *,
        source: str,
        event: str,
        payload: dict[str, Any] | None = None,
        duration_ms: int | None = None,
        cost_usd: float | None = None,
        conn: Any = None,
    ) -> int:
        # POST /downloads/mark-tried's manual:open write (and any other
        # direct ref_events append) — record the call so a route smoke test
        # can assert what was logged without a real ref_events table.
        self.appended_events.append(
            {"ref_id": ref_id, "source": source, "event": event, "payload": payload}
        )
        return len(self.appended_events)

    def draft_authoring_enabled(self, ref_id: int) -> bool:
        # Per-document auto-author toggle (drafts/smartdraft Tools pane). The
        # fake reports OFF; a test can subclass to exercise the ON branch.
        return False

    def authored_provenance(self, ref_id: int) -> dict[int, str]:
        # Machine-authored stamp ledger (grounded-authoring reviewer,
        # rung 3d): ``{chunk_id: 'review:<lens>'}`` — smartdraft's
        # ✎ authored stripe/chip. The fake reports nothing authored;
        # a subclass seeds it (see AuthoredFakeStore).
        return {}

    def review_status_for_draft(self, ref_id: int) -> list[DraftReviewRow]:
        # Migration-0086 human/checker review ledger (the ✓ sign-off). The fake
        # reports no reviewable chunks; a subclass returns rows to exercise the
        # rendered ✓ state (see SmartDraftFakeStore).
        return []

    def churn_since_sha(self, chunk_id: int, since_sha: str) -> float | None:
        # gr553413 churn-since-review measure. The fake has no version chain
        # to diff against, so default to None (unmeasurable); a subclass
        # returns a number to pin the reader payload's churn/stale fields.
        return None

    def churn_map_since(self, pairs):
        # Batched form of churn_since_sha (CHURN2 render path) — same
        # "unmeasurable" default, keyed per (chunk_id, approved_sha) pair.
        return {tuple(p): None for p in pairs}

    def sections_churn_map(self, ref_id, heading_chunk_ids, *, checkers):
        # Section-scope churn for heading blocks (CHURN3 multi-heading
        # batch) — default unmeasurable per checker; a subclass returns
        # numbers.
        return {h: {c: None for c in checkers} for h in heading_chunk_ids}

    def review_rollup_for_draft(self, ref_id: int) -> dict[str, int]:
        # The toolbar N/M review-rollup badge.
        # Generic default derived from `review_status_for_draft`'s rows —
        # mirrors `Store.review_rollup_for_draft`'s own logic (prose-only
        # denominator; done = 'human' approved at the current sha) — so a
        # subclass only needs to override `review_status_for_draft` (many
        # already do) to get a correct rollup for free.
        from precis.utils.wordcount import PROSE_CHUNK_KINDS

        prose: dict[int, bool] = {}
        for row in self.review_status_for_draft(ref_id):
            if row.chunk_kind not in PROSE_CHUNK_KINDS:
                continue
            prose.setdefault(row.chunk_id, False)
            if row.checker == "human" and not row.dirty:
                prose[row.chunk_id] = True
        return {"done": sum(1 for v in prose.values() if v), "total": len(prose)}

    def live_paper_cites(self, handles: set[str], slugs: set[str]) -> set[str]:
        # Draft-reader local-vs-external citation colouring. The fake pool
        # parses no SQL, so default to "every cite is local" (unchanged sky
        # §); DraftFakeStore overrides to exercise the external ↗ branch.
        return set(handles) | set(slugs)

    def count_refs(
        self,
        *,
        kind: str | None = None,
        provider: str | None = None,
        tags: list[str] | None = None,
        **kw: Any,
    ) -> int:
        # Mirrors list_refs: this fake ignores tag filtering, so the
        # count matches the unfiltered per-kind pool the triage route
        # paginates over.
        return len(self._for_kind(kind))

    def search_refs_lexical(
        self,
        *,
        q: str,
        kind: str | None = None,
        tags: list[str] | None = None,
        limit: int = 50,
    ):
        return [(r, 1.0) for r in self._for_kind(kind)[:limit]]

    def resolve_ask_question(self, ref_id: int, value: str) -> str:
        """Echo the literal ask value — no tag-overflow chunks in the fake."""
        return value

    def fetch_refs_by_ids(self, ids, *, include_deleted: bool = False):
        pool = {
            r.id: r
            for r in self.todos
            + self.papers
            + self.memories
            + self.oracles
            + self.convs
            + self.webs
            + self.jobs
            + self.press
            + self.datasheets
            + self.youtubes
            + self.gripes
            + self.quests
        }
        if include_deleted:
            # Soft-deleted refs are reachable only when explicitly asked for —
            # the tombstone route's second, include-deleted fetch.
            pool = {**self.deleted_refs, **pool}
        return {i: pool[i] for i in ids if i in pool}

    def neighbourhood(self, kind: str, ref_id: int, **kw: Any):
        """Canned ``Store.neighbourhood`` for the /graph focus page — the
        ref alone at the centre, no edges (the SVG renders an empty
        neighbourhood fine). ``NotFound`` mirrors the real contract."""
        from precis.errors import NotFound

        ref = self.fetch_refs_by_ids([ref_id]).get(ref_id)
        if ref is None or ref.kind != kind:
            raise NotFound(f"{kind} id={ref_id} not found")
        return {
            "focus": {"kind": kind, "id": ref_id, "label": ref.title},
            "nodes": [],
            "edges": [],
            "counts": {},
            "truncated": False,
        }

    def get_paper_authors(self, ref_id):
        """``paper_authors`` row projection off the fake's ``ref.authors``
        jsonb — this fake has no real table, so it reprojects on every
        call via the same :func:`~precis.utils.authors.author_row_from_entry`
        the real store's migration/insert path uses. Good enough for the
        Meta panel author-table route tests (docs/backlog/
        precis.utils.authors module docstring); real DB-backed behaviour (verified_at,
        person_ref_id, the human-source guard) is covered in
        ``tests/test_paper_authors.py``."""
        from precis.utils.authors import author_row_from_entry

        ref = next((r for r in self.papers if r.id == ref_id), None)
        entries = getattr(ref, "authors", None) or [] if ref is not None else []
        rows = []
        for i, entry in enumerate(entries, start=1):
            row = author_row_from_entry(entry, i, source="pdf")
            if row is not None:
                row.setdefault("person_ref_id", None)
                row.setdefault("verified_at", None)
                rows.append(row)
        return rows

    def restore_ref(self, ref_id, *, conn=None) -> bool:
        """Undelete: move a ref out of the deleted pool back into live view.
        Returns whether a soft-deleted ref was restored (idempotent no-op
        otherwise), mirroring ``Store.restore_ref``."""
        self.restored_ref_ids.append(ref_id)
        ref = self.deleted_refs.pop(ref_id, None)
        if ref is None:
            return False
        self.memories.append(ref)  # back into a live pool for follow-on reads
        return True

    def update_ref(
        self,
        ref_id: int,
        *,
        title: str | None = None,
        meta_patch: dict[str, Any] | None = None,
        conn: Any = None,
    ) -> Any:
        """Patch title and/or merge meta keys for a fake ref."""
        for ref in self._for_kind(None):
            if ref.id == ref_id:
                if title is not None:
                    ref.title = title
                if meta_patch:
                    ref.meta = {**(ref.meta or {}), **meta_patch}
                    self.meta_writes.append((ref_id, dict(meta_patch)))
                return ref
        from precis.errors import NotFound

        raise NotFound(f"ref id={ref_id} not found")

    def retire_ref(self, ref_id, *, conn=None):
        """Record the soft-delete; raise NotFound on a repeat (mirrors the
        real store's ``retired_at IS NULL`` guard) so the route's error
        branch can be exercised."""
        from precis.errors import NotFound

        if ref_id in self.deleted_ref_ids:
            raise NotFound(f"ref id={ref_id} not found (or already deleted)")
        self.deleted_ref_ids.add(ref_id)

    def set_human_verified(self, ref_id, *, by, note=None, conn=None):
        """Stamp a fake ref's ``human_verified_*`` trio (mirrors
        ``Store.set_human_verified``); raises NotFound on an unknown ref."""
        import datetime as _dt

        from precis.errors import NotFound

        for ref in self._for_kind(None):
            if ref.id == ref_id:
                ref.human_verified_at = _dt.datetime.now(_dt.UTC)
                ref.human_verified_by = by
                ref.human_verified_note = note
                return
        raise NotFound(f"ref id={ref_id} not found (or already deleted)")

    def clear_human_verified(self, ref_id, *, conn=None):
        """Clear a fake ref's ``human_verified_*`` trio (mirrors
        ``Store.clear_human_verified``); a no-op on an unknown ref."""
        for ref in self._for_kind(None):
            if ref.id == ref_id:
                ref.human_verified_at = None
                ref.human_verified_by = None
                ref.human_verified_note = None
                return

    def merge_refs(self, victim_ref_id, survivor_ref_id):
        """Record a duplicate-merge: soft-delete the victim (mirrors the real
        merge's atomic migrate-links + free-identifiers + soft-delete) and
        log the pair so the resolve-duplicate route's two directions can be
        asserted. The route calls ``dedup.merge_refs`` (store is the bottom
        layer — the fold lives at ingest), so route tests monkeypatch the
        ``papers.merge_refs`` binding onto this method. Returns a canned
        migrated-link count."""
        from precis.errors import BadInput

        if victim_ref_id == survivor_ref_id:
            raise BadInput("cannot merge a ref into itself")
        self.merges.append((victim_ref_id, survivor_ref_id))
        self.retire_ref(victim_ref_id)
        return 0

    def set_ref_identifier(
        self, ref_id, scheme, value, *, source="web-edit", conn=None
    ):
        """Record the identifier write; raise BadInput on a taken cite_key
        (mirrors the real store's cross-ref uniqueness guard) and reflect a
        cite_key change onto the ref's slug."""
        from precis.errors import BadInput

        v = value.strip().lower()
        if scheme == "cite_key" and v in self.taken_cite_keys:
            raise BadInput(f"{scheme}={v!r} already belongs to ref id=999")
        self.identifier_writes.append((ref_id, scheme, v))
        if scheme == "cite_key":
            for r in self.papers:
                if r.id == ref_id:
                    r.slug = v
        return True

    def suggest_cite_key(self, authors, year, *, exclude_ref_id=None, conn=None):
        """Real suggestion logic with no DB-backed collision probe — enough
        to render the suggestion hint in detail-page tests."""
        from precis.identity import make_cite_key

        return make_cite_key(authors, year)

    def abstract_previews(self, ref_ids, *, max_chars: int = 900):
        # Stand in for the leading-chunk backfill: only paper 11 has a
        # body-derived abstract under the fake.
        canned = {11: "Body-derived abstract text for the second paper."}
        return {i: canned[i] for i in ref_ids if i in canned}

    def ref_cite_keys(self, ref_id, *, conn=None):
        """All cite_key aliases for a ref: its current slug plus any canned
        extra aliases. Paper 11 carries a second alias (``jonesalt25``) filed
        under a different shard than its display slug — the multi-alias PDF
        resolver regression case."""
        extra = {11: ["jonesalt25"]}
        r = next((p for p in self.papers if p.id == ref_id), None)
        keys = [r.slug] if r is not None and r.slug else []
        return keys + extra.get(ref_id, [])

    def pdf_storage_path(self, pdf_sha256, *, conn=None):
        """The seeded authoritative path (``resolve_pdf_for_ref`` prefers it),
        or ``None`` so resolution falls back to the cite_key convention."""
        return self.storage_paths.get(pdf_sha256) or None

    def pdf_size_bytes(self, pdf_sha256, *, conn=None):
        """The ingest-recorded byte size — the /files route's corroboration
        on a cite_key-convention hit. ``None`` unless a test seeds
        ``pdf_sizes`` (mirroring a ref whose ``pdfs`` row is unknown to
        this fake)."""
        return self.pdf_sizes.get(pdf_sha256)

    def replace_ref_pdf(self, ref_id, *, old_sha, sha, path, size, pages, source):
        self.storage_paths[sha] = path
        self.pdf_sizes[sha] = size
        self.fetch_refs_by_ids([ref_id])[ref_id].pdf_sha256 = sha
        self.storage_path_writes.append((sha, path))

    def set_pdf_storage_path(self, pdf_sha256, path, *, conn=None):
        """Record + reflect a storage_path correction (the /rename path)."""
        if not pdf_sha256 or not path:
            return False
        self.storage_paths[pdf_sha256] = path
        self.storage_path_writes.append((pdf_sha256, path))
        return True

    def pdf_missing(self, pdf_sha256, *, ttl_days=None):
        """Ledger verdict for the draft reader's held-but-missing ▲ —
        False unless a test seeds the sha into ``missing_pdf_shas``."""
        return pdf_sha256 in self.missing_pdf_shas

    def identifiers_for_refs(self, ref_ids):
        # Paper 10 carries a DOI; paper 11 an arXiv id — exercises both
        # hover-card link branches.
        canned = {
            10: {"doi": "10.1234/example.2024"},
            11: {"arxiv": "2501.01234"},
        }
        return {i: canned[i] for i in ref_ids if i in canned}

    def tags_for(self, ref_id, *, pos=None):
        """Empty tag list — refs detail-page tag strip renders the
        ``no tags yet`` empty state. Routes that exercise add/remove
        path through the fake runtime call recorder, not this method.

        One exception seeds the job detail actions strip: the failed
        plan_tick job (id=80) carries ``STATUS:failed`` +
        ``swept:claim-orphaned``. Its planner parent (id=81) carries
        ``meta.llm_tier='opus'`` instead (§M facet normalization) — see
        the ``self.todos`` fixture — so the retry model dropdown appears
        via ``fetch_refs_by_ids(...).meta``, not a tag."""
        from precis.store import Tag

        if ref_id == 80:
            return [
                Tag.parse_strict("STATUS:failed", kind="job"),
                Tag.open("swept:claim-orphaned"),
            ]
        return []

    def has_tag(self, ref_id, namespace, value):
        """Minimal presence probe — only models OPEN:needs-triage via the
        ``triaged_ref_ids`` set that tests populate."""
        if namespace == "OPEN" and value == "needs-triage":
            return ref_id in self.triaged_ref_ids
        return False

    def ref_tag_values(self, ref_ids, namespace, values):
        """Batched flag-state probe over ``ref_open_values`` (namespace
        ignored — the fake only models the OPEN flag axis)."""
        want = set(values)
        out: dict[int, set[str]] = {}
        for rid in ref_ids:
            present = self.ref_open_values.get(rid, set()) & want
            if present:
                out[rid] = present
        return out

    def search_chunks_across_kinds(self, *, kinds, q, offset=0, **_kw):
        """Canned cross-kind hits for the /items page — one paper + one
        web ref, filtered to the requested kinds. Tests override the raw
        triples via ``self.cross_kind_hits`` and read the applied tag
        filter via ``self.search_tags`` / kind set via ``self.search_kinds``
        / offset via ``self.search_offset`` (pagination)."""
        self.search_tags = _kw.get("tags")
        self.search_kinds = list(kinds)
        self.search_offset = offset
        self.search_sort = _kw.get("sort")
        hits = getattr(self, "cross_kind_hits", None)
        if hits is None:
            pref = make_ref(id=10, kind="paper", slug="smith2024", title="A paper")
            wref = make_ref(
                id=70, kind="web", slug="example.com/page", title="A web page"
            )
            blk_p = SimpleNamespace(id=1001, ord=3, text="passage about the query")
            blk_w = SimpleNamespace(id=1002, ord=0, text="web snippet about the query")
            hits = [(blk_p, pref, 0.9), (blk_w, wref, 0.8)]
        want = set(kinds)
        return [(b, r, s) for (b, r, s) in hits if r.kind in want][offset:]

    def count_chunks_lexical(
        self,
        *,
        q,
        kind=None,
        kinds=None,
        scope_ref_id=None,
        tags=None,
        exclude_ref_ids=None,
        card_kinds=None,
        distinct_refs=False,
        since=None,
        until=None,
    ) -> int:
        """Overridable lexical-match total for the Drive "showing N of ~K"
        header (the consolidated ``kinds=…, distinct_refs=True`` call
        shape) — records the call args (``self.result_total_call``) and
        returns the seeded ``self.result_total`` (0 by default). No other
        route in this test suite drives ``count_chunks_lexical`` through
        ``FakeStore``, so a single fake covers the one call shape."""
        self.result_total_call = {
            "kinds": list(kinds) if kinds is not None else None,
            "kind": kind,
            "q": q,
            "tags": tags,
            "distinct_refs": distinct_refs,
            "since": since,
            "until": until,
        }
        return self.result_total

    def recent_refs(
        self,
        kinds,
        *,
        tags=None,
        has_pdf=None,
        has_chunks=None,
        has_schedule=None,
        has_external_id=None,
        no_oa=None,
        parent_id=None,
        unfiled_only=False,
        ref_ids=None,
        deleted=False,
        oldest=False,
        created=False,
        untried=False,
        downloadable_first=False,
        limit=30,
        offset=0,
        viewer=None,
        updated_since=None,
    ):
        """Canned recent source refs for the /drive default landing —
        one paper (stub, no pdf) + one web, filtered to requested kinds.
        ``self.recent_kinds`` / ``self.recent_tags`` / ``self.recent_has_pdf`` / ``self.recent_has_chunks``
        / ``self.recent_has_schedule`` / ``self.recent_parent_id`` /
        ``self.recent_unfiled_only`` / ``self.recent_ref_ids`` /
        ``self.recent_deleted`` / ``self.recent_offset`` record the filters.
        ``unfiled_only`` is the default top-level "hide filed" view;
        ``ref_ids`` is the ``/drive?cited_by=<draft>`` allow-list (``None`` =
        no restriction, ``[]`` = nothing). ``deleted=True`` serves
        ``self.deleted_recent_refs`` instead (empty by default — tests
        populate it to exercise the "show deleted" toggle). ``untried``
        (the ``sort=untried`` downloads-queue order) is just recorded as
        ``self.recent_untried`` — the FakeStore carries no ``ref_events``,
        so the real last-manual-open ordering is exercised against real PG
        in ``tests/precis_web/test_drive_sql.py`` instead."""
        self.recent_kinds = list(kinds)
        self.recent_tags = tags
        self.recent_has_pdf = has_pdf
        self.recent_has_chunks = has_chunks
        self.recent_has_schedule = has_schedule
        self.recent_has_external_id = has_external_id
        self.recent_no_oa = no_oa
        self.recent_parent_id = parent_id
        self.recent_unfiled_only = unfiled_only
        self.recent_ref_ids = ref_ids
        self.recent_deleted = deleted
        self.recent_oldest = oldest
        self.recent_created = created
        self.recent_untried = untried
        self.recent_downloadable_first = downloadable_first
        self.recent_offset = offset
        rows = self._recent_src(kinds, deleted=deleted, ref_ids=ref_ids)
        if oldest:
            rows = list(reversed(rows))
        return rows[offset:][:limit]

    def _recent_src(self, kinds, *, deleted, ref_ids):
        """Shared filtered row set for ``recent_refs`` + ``count_recent_refs``
        (mirrors the store's one WHERE-builder-two-queries shape)."""
        if ref_ids is not None and not ref_ids:
            return []
        if deleted:
            src = list(getattr(self, "deleted_recent_refs", []))
        else:
            src = [
                make_ref(id=10, kind="paper", slug="smith2024", title="A paper"),
                make_ref(
                    id=70, kind="web", slug="example.com/page", title="A web page"
                ),
            ]
        want = set(kinds)
        rows = [r for r in src if r.kind in want]
        if ref_ids is not None:
            allow = set(ref_ids)
            rows = [r for r in rows if r.id in allow]
        return rows

    def count_recent_refs(
        self,
        kinds,
        *,
        tags=None,
        has_pdf=None,
        has_chunks=None,
        has_schedule=None,
        has_external_id=None,
        no_oa=None,
        parent_id=None,
        unfiled_only=False,
        ref_ids=None,
        deleted=False,
        viewer=None,
        updated_since=None,
    ):
        """Exact count for the /drive browse "of N" header — mirrors
        ``recent_refs``'s filtered set (see ``_recent_src``)."""
        self.count_no_oa = no_oa
        return len(self._recent_src(kinds, deleted=deleted, ref_ids=ref_ids))

    def ref_kinds_present(self) -> set[str]:
        """Kinds the fake reports as owning ``refs`` rows — reads
        ``self.ref_kinds`` (seeded in ``__init__``), the same answer the
        real ``SELECT DISTINCT kind FROM refs`` gives on a populated
        corpus. Backs the /drive "Other" facet's row-source filter."""
        return set(self.ref_kinds)

    def list_folders(self):
        """Canned folder edges for the /items folder-facet dropdown: a
        root folder and one nested child."""
        return [(200, "Root folder", None), (201, "Sub folder", 200)]

    def suggest_tags(self, q, *, limit=10):
        """Canned substring tag suggestions for the /items autocomplete."""
        pool = [("topic", "co2-capture", 42), ("topic", "graphene", 17)]
        ql = (q or "").lower()
        return [(ns, v, n) for (ns, v, n) in pool if ql in f"{ns}:{v}".lower()][:limit]

    def refs_with_body_chunks(self, ref_ids):
        """Which refs the fake reports as ingested. Tests populate
        ``self.ingested_ref_ids``; default empty (all look like stubs)."""
        return {
            rid for rid in ref_ids if rid in getattr(self, "ingested_ref_ids", set())
        }

    def ref_tags_bulk(self, ref_ids):
        """Canned per-ref tags for the /items row chips. Paper #10 carries
        a topical tag + a flag + a machine tag so the display filter is
        exercised (only the topical one should render as a chip)."""
        canned = {
            10: [("topic", "co2-capture"), ("OPEN", "read-later"), ("DREAM", "spec")],
        }
        return {rid: canned[rid] for rid in ref_ids if rid in canned}

    def ref_connections(self, ref_id):
        """Whole-ref graph edges for smartdraft's header meta panel. Empty by
        default; a test that cares overrides this."""
        return []

    def set_draft_title(self, ref_id, title, *, source=None):
        """Rename from the reader header. The fake reports a successful
        write; a test asserting on what was written substitutes its own."""
        return "", True

    def paper_identifiers(self, ref_ids):
        """Canned identifiers for the /items UoL/Scholar links — paper #10
        carries a DOI so its find: links render."""
        return {rid: "10.1038/nature01797" for rid in ref_ids if rid == 10}

    def list_all_tags(self, *, kind=None, page=1, page_size=50):
        """Canned tag-usage rows for the /items tag cloud. A machine
        namespace (DREAM) is included so the exclusion filter is exercised."""
        return [
            ("topic", "carbon-capture", 42),
            ("topic", "graphene", 17),
            ("OPEN", "read-later", 5),
            ("DREAM", "speculative", 999),
        ][:page_size]

    def ingest_timestamps(self, ref_id: int):
        # Canned ingest timeline for the paper detail page. tz-aware
        # datetimes (any may be None for a stub / un-chunked paper).
        from datetime import UTC, datetime

        if ref_id == 10:
            return {
                "ref": datetime(2026, 6, 14, 9, 0, tzinfo=UTC),
                "pdf": datetime(2026, 6, 14, 9, 5, tzinfo=UTC),
                "first_chunk": datetime(2026, 6, 14, 9, 7, tzinfo=UTC),
            }
        return {"ref": None, "pdf": None, "first_chunk": None}

    def stub_backlog(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        awaiting: bool = False,
        id_kinds: tuple = ("doi", "arxiv", "s2"),
        sort: str = "oldest-request",
        no_oa: bool = False,
    ):
        # Two canned stubs: one never-attempted (always shown),
        # one attempted >24h ago with a failure (shown in both views).
        # ``id_kinds``/``sort``/``no_oa`` accepted for signature parity with the
        # real store — the fake's canned two rows aren't re-filtered or
        # re-ordered on them (no route test exercises that combination
        # against this fake; the real predicate/order is covered by
        # tests/test_stubs.py against a real store).
        all_rows = [
            {
                "ref_id": 90,
                "cite_key": "javey2003",
                "identifier": "10.1038/nature01797",
                "last_attempt": "",
                "last_source": "",
                "last_event": "",
                "state": "never attempted",
                "created_at": "2026-07-01T08:00:00+00:00",
                "requested_by": "dream",
                "attempts": 0,
            },
            {
                "ref_id": 91,
                "cite_key": "novoselov2004",
                "identifier": "arxiv:cond-mat/0410550",
                "last_attempt": "2026-06-13T10:00:00+00:00",
                "last_source": "fetcher:unpaywall",
                "last_event": "no_oa_version",
                "state": "no OA version (24h ago)",
                "created_at": "2026-06-10T09:00:00+00:00",
                "requested_by": "system",
                "attempts": 3,
            },
        ]
        # ``awaiting`` filtering — in the real query, recent fetch_ok
        # would be excluded; both canned rows are awaiting here.
        return all_rows[offset : offset + limit]

    def stub_backlog_count(self, *, awaiting: bool = False, no_oa: bool = False) -> int:
        # Mirrors the two canned rows above (both awaiting under the fake);
        # ``no_oa=True`` sizes the canned manual-retrieval bucket below.
        return len(self.manual_retrieval_list()) if no_oa else 2

    def manual_retrieval_list(self, *, limit: int = 50, offset: int = 0):
        # One canned cooled no-OA stub for the /drive stub queue's
        # manual-retrieval section (gr453859). Tests that want the section
        # absent set ``self.manual_rows = []``.
        rows = getattr(
            self,
            "manual_rows",
            [
                {
                    "ref_id": 92,
                    "cite_key": "boys1970",
                    "doi": "10.1080/00268977000101561",
                    "title": "The calculation of small molecular interactions",
                    "year": 1970,
                    "cites": 25000,
                    "requested": "2026-09-20T08:00:00+00:00",
                    "passes": 4,
                }
            ],
        )
        return rows[offset : offset + limit]

    def requeue_stubs_for_fetch(
        self,
        *,
        limit: int = 25,
        ref_ids: list[int] | None = None,
        id_kinds: tuple[str, ...] = ("doi",),
    ) -> int:
        # Canned "one never-tried DOI stub got stamped" so the
        # /drive/requeue-stubs route test has a non-trivial count to
        # assert on without a real store. ``ref_ids`` (the single-paper
        # Fetch's queue-jump call) is recorded, not simulated further.
        if ref_ids is not None:
            self.requeue_ref_id_calls.append(list(ref_ids))
        return 1

    def locked_ref_ids(self, ref_ids):
        # No live Postgres locks under the fake; the Todo tab's
        # processing probe degrades to "nothing locked".
        return set()

    def events_for(self, ref_id, *, limit: int = 100, **kw: Any):
        # One canned status:done event so the history fragment has a
        # row to render; other refs return an empty log.
        if ref_id == 2:
            from datetime import UTC, datetime

            return [
                SimpleNamespace(
                    ts=datetime(2026, 6, 14, 20, 0, tzinfo=UTC),
                    event="status:done",
                    source="web:owner",
                )
            ]
        return []

    # ── ref_favorites (per-user hearts, migration 0211) ──────────────

    def set_favorite(self, login: str, ref_id: int) -> bool:
        from datetime import UTC, datetime

        per = self.favorites.setdefault(login, {})
        if ref_id in per:
            return False
        per[ref_id] = datetime.now(UTC)
        return True

    def unset_favorite(self, login: str, ref_id: int) -> bool:
        return self.favorites.get(login, {}).pop(ref_id, None) is not None

    def is_favorite(self, login: str, ref_id: int) -> bool:
        return ref_id in self.favorites.get(login, {})

    def list_favorites(self, login: str):
        """``FavoriteRow``s over the fixture pools, newest hearted first —
        soft-deleted refs report ``retired_at`` so the list tombstones."""
        from datetime import UTC, datetime

        from precis.store._favorites_ops import FavoriteRow

        pool = {
            **self.fetch_refs_by_ids(list(self.favorites.get(login, {}))),
            **self.deleted_refs,
        }
        return [
            FavoriteRow(
                ref_id=r.id,
                kind=r.kind,
                title=r.title,
                slug=r.slug,
                # Mirrors the real SELECT's refs.handle column (a ref can
                # carry one for its ``kind:id``-less handle address).
                handle=getattr(r, "handle", None),
                ref_updated_at=getattr(r, "updated_at", None),
                retired_at=(
                    getattr(r, "retired_at", None)
                    or (
                        datetime(2026, 1, 1, tzinfo=UTC)
                        if r.id in self.deleted_refs
                        else None
                    )
                ),
                favorited_at=fav_at,
            )
            for ref_id, fav_at in sorted(
                self.favorites.get(login, {}).items(),
                key=lambda kv: kv[1],
                reverse=True,
            )
            if (r := pool.get(ref_id)) is not None
        ]


class FakeRuntime:
    def __init__(self, store: FakeStore) -> None:
        self.store = store
        #: Some draft routes reach ``runtime.hub.embedder`` for query
        #: embedding; tests assign it ad hoc. Declared here so that
        #: assignment type-checks (else mypy flags "no attribute hub").
        self.hub: Any = None
        self.calls: list[tuple[str, dict[str, Any]]] = []
        #: Verbs the fake should report as failures (is_error=True), so
        #: the error-surfacing routes can be exercised without a real
        #: handler raising. The body mimics a handler BadInput message.
        self.error_verbs: set[str] = set()

    def dispatch_with_status(
        self, verb: str, args: dict[str, Any], **_kw: Any
    ) -> tuple[str, bool]:
        self.calls.append((verb, dict(args)))
        if verb in self.error_verbs:
            return (f"invalid {verb}: rejected by handler", True)
        return (f"[{verb}] ok", False)


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(FakeStore())


@pytest.fixture
def client(runtime: FakeRuntime, tmp_path) -> TestClient:
    cfg = WebConfig(auth_required=False, corpus_dir=tmp_path)
    app = create_app(runtime=runtime, web_config=cfg)
    return TestClient(app)
