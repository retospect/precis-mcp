"""DatasheetHandler — the evidence-role sibling of PaperHandler.

Verifies the *declared* differences from paper (corpus_role, no put,
restricted views, handle code) plus the datasheet-of relation wiring, without
ingesting a real PDF. The shared get/search machinery is exercised by the
paper handler tests; here we only assert the datasheet-specific spec + a
registration smoke test."""

from __future__ import annotations

from typing import Any

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers.datasheet import DatasheetHandler
from precis.handlers.paper import PaperHandler
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.store.types import _INVERSE_RELATIONS
from precis.utils import handle_registry
from tests.workers._helpers import seed_chunk


def test_datasheet_is_an_evidence_role_document() -> None:
    assert DatasheetHandler.spec.kind == "datasheet"
    # Unlike a cfp (spec), a datasheet *is* citable — but in its own kind so
    # it never mixes into academic paper search.
    assert DatasheetHandler.spec.corpus_role == "evidence"


def test_datasheet_subclasses_paper_for_dry_reuse() -> None:
    assert issubclass(DatasheetHandler, PaperHandler)


def test_datasheet_put_is_a_url_pull_and_has_no_citation_export_views(
    hub: Hub,
) -> None:
    # put queues a URL pull (gr492689); it never mints a stub.
    assert DatasheetHandler.spec.supports_put is True
    # Reading verbs are inherited.
    assert DatasheetHandler.spec.supports_get is True
    assert DatasheetHandler.spec.supports_search is True
    # Citation-export views are dropped (evidence for a part, not a bib entry).
    views = DatasheetHandler(hub=hub).accepted_views()
    assert "bibtex" not in views
    assert "ris" not in views
    assert "bibliography" not in views
    # …but the reading views carry over.
    assert "toc" in views
    assert "abstract" in views
    # gr520326: the figure-crop / page-render door — datasheet is the
    # kind that motivated it, so it must accept the view.
    assert "page_image" in views


def test_datasheet_handle_codes_registered() -> None:
    assert handle_registry.code_for_kind("datasheet") == "da"
    assert handle_registry.code_for_kind("datasheet", chunk=True) == "dk"
    kind, is_chunk = handle_registry.kind_for_code("da")
    assert kind == "datasheet" and is_chunk is False


def test_datasheet_of_relation_is_registered_with_inverse() -> None:
    # Migration 0054 seeds the part-linkage relation the handler docstring
    # advertises; the Literal + inverse map must stay in sync with the seed.
    assert _INVERSE_RELATIONS["datasheet-of"] == "has-datasheet"
    assert _INVERSE_RELATIONS["has-datasheet"] == "datasheet-of"


def test_meta_patch_normalises_vendor_subtype_part() -> None:
    patch = DatasheetHandler._datasheet_meta_patch(
        "  Espressif Systems  ", "app-note", " c2934569 "
    )
    assert patch == {
        "vendor": "Espressif Systems",
        "subtype": "app-note",
        "part_lcsc": "C2934569",  # upper-cased LCSC C-number
    }


def test_meta_patch_omitted_fields_untouched() -> None:
    # None ⇒ leave alone; blank string ⇒ explicit clear.
    assert DatasheetHandler._datasheet_meta_patch(None, None, None) == {}
    assert DatasheetHandler._datasheet_meta_patch("", None, None) == {"vendor": ""}


def test_meta_patch_rejects_unknown_subtype() -> None:
    with pytest.raises(BadInput):
        DatasheetHandler._datasheet_meta_patch(None, "brochure", None)


def test_paper_edit_fields_cover_paper_bib_signature() -> None:
    """Regression (gr202712): every bibliographic kwarg PaperHandler.edit
    accepts must be forwarded by the datasheet allow-list — journal/entry_type
    were silently dropped after cfc88e89 widened the paper editor."""
    import inspect

    from precis.handlers.datasheet import _PAPER_EDIT_FIELDS

    paper_params = inspect.signature(PaperHandler.edit).parameters
    assert {"journal", "entry_type"} <= set(_PAPER_EDIT_FIELDS)
    for field in _PAPER_EDIT_FIELDS:
        assert field in paper_params, f"{field} not a PaperHandler.edit kwarg"


def test_edit_with_no_fields_is_rejected(store: Store) -> None:
    handler = DatasheetHandler(hub=Hub(store=store))
    with pytest.raises(BadInput):
        handler.edit(id="whatever")  # no meta + no bibliographic field


def test_datasheet_empty_search_names_datasheet_not_paper(store: Store) -> None:
    """Regression: datasheet subclasses PaperHandler and reuses its search
    path, whose empty-result branch once hardcoded the noun as "no paper
    blocks match" — leaking the *paper* kind on a datasheet miss."""
    lex_only = DatasheetHandler(hub=Hub(store=store))
    resp = lex_only.search(q="zzqqxx-no-such-token")
    assert "no datasheet blocks match" in resp.body
    assert "paper" not in resp.body


def test_datasheet_empty_list_names_datasheet_not_paper(store: Store) -> None:
    """Regression (gr311347 #12): the ``get(id=None)`` empty-corpus
    listing inherited PaperHandler's "no papers ingested yet - use
    `precis jobs ingest-bundles`" — paper-pipeline phrasing that doesn't
    apply to a datasheet (acquired via a part's ``datasheet_url`` or the
    ``<inbox>/datasheets/`` watch dir, never that job)."""
    resp = DatasheetHandler(hub=Hub(store=store)).get()
    assert "no datasheets ingested yet" in resp.body
    assert "ingest-bundles" not in resp.body
    assert "datasheets/" in resp.body


def test_datasheet_put_ssrf_refusal_carries_next(store: Store) -> None:
    """gr494831 M3: a hint-less raise is a bug; the SSRF refusal must name
    a copy-pasteable recovery call."""
    handler = DatasheetHandler(hub=Hub(store=store))
    with pytest.raises(BadInput, match="url refused") as ei:
        handler.put(args={"url": "http://127.0.0.1/x.pdf", "part": "C19191684"})
    assert ei.value.next and 'create {"path": "datasheet/put"' in str(ei.value.next)


# ── put(args={'stub': True}) — the manual-fill door (gr520099) ──────


def _catalog_row(n: int) -> dict[str, object]:
    from precis.vendor import catalog

    row = catalog.normalize_jlcparts_row(
        {
            "lcsc": n,
            "manufacturer": "Acme",
            "mfr_part": f"ACME{n}",
            "description": "10k 0402 resistor",
            "basic": 1,
            "stock": 100,
            "package": "0402",
            "datasheet": None,
        }
    )
    assert row is not None
    return row


def test_put_stub_mints_linked_bodiless_datasheet(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """``args={'part': 'C…', 'stub': True}`` mints a bodiless datasheet
    titled ``<mfr> <mfr_part>``, slugged ``<mfr>_<MPN>`` (the gr519904
    ruling), already linked ``datasheet-of`` the part's lazy ref — no
    pull, no facts job."""
    from precis.utils import handle_registry
    from precis.vendor.datasheets import datasheet_state

    store.parts_import([_catalog_row(25900)])
    out = runtime_with_store.dispatch(
        "put", {"kind": "datasheet", "args": {"part": "C25900", "stub": True}}
    )
    assert "datasheet stub da" in out
    assert "<inbox>/datasheets/" in out

    rows = store.stub_backlog(kind="datasheet")
    assert len(rows) == 1
    row = rows[0]
    assert row["title"] == "Acme ACME25900"
    assert row["part_lcsc"] == "C25900"
    handle = handle_registry.format_handle("datasheet", row["ref_id"])
    assert handle in out

    ref = store.get_ref(kind="datasheet", id=row["ref_id"])
    assert ref is not None and ref.slug == "acme_ACME25900"
    assert (ref.meta or {})["subtype"] == "datasheet"
    assert (ref.meta or {})["vendor"] == "Acme"

    ds = datasheet_state(store, "C25900")["datasheet"]
    assert ds == (ref.id, "acme_ACME25900")
    # A stub queues no pull: the part carries no datasheet_pull record.
    assert datasheet_state(store, "C25900")["pull"] is None


def test_put_stub_is_idempotent(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    store.parts_import([_catalog_row(25900)])
    runtime_with_store.dispatch(
        "put", {"kind": "datasheet", "args": {"part": "C25900", "stub": True}}
    )
    again = runtime_with_store.dispatch(
        "put", {"kind": "datasheet", "args": {"part": "C25900", "stub": True}}
    )
    assert "already tracks" in again
    assert len(store.stub_backlog(kind="datasheet")) == 1


def test_put_stub_refuses_the_url_combo(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    out = runtime_with_store.dispatch(
        "put",
        {
            "kind": "datasheet",
            "args": {"part": "C25900", "stub": True, "url": "https://x.test/a.pdf"},
        },
    )
    assert "stub and url" in out
    assert store.stub_backlog(kind="datasheet") == []


def test_put_stub_unknown_part_is_refused(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    # _resolve_part gates the stub door the same as the pull door: a
    # C-number the catalog doesn't hold (and JLC can't resolve) is a
    # NotFound, not a mint.
    out = runtime_with_store.dispatch(
        "put", {"kind": "datasheet", "args": {"part": "C99999999", "stub": True}}
    )
    assert "not in the catalog" in out
    assert store.stub_backlog(kind="datasheet") == []


# ── search views: status / ingest / source line (gr520077) ──────────
#
# ``view='status'`` answers "did this pull work, and what body did it
# leave" without SQL — the pull record lives on the part's
# ``meta.datasheet_pull``, body state on the linked datasheet.
# ``view='ingest'`` lists recent landings per ref (not paper's per-day
# rate). ``view='chase-queue'`` stays paper-only.


def _ds(
    store: Store,
    *,
    cite_key: str,
    title: str = "X",
    part_lcsc: str = "",
    source_url: str = "",
    subtype: str = "",
) -> int:
    meta: dict[str, object] = {}
    if part_lcsc:
        meta["part_lcsc"] = part_lcsc
    if source_url:
        meta["source_url"] = source_url
    if subtype:
        meta["subtype"] = subtype
    return store.insert_ref(kind="datasheet", slug=cite_key, title=title, meta=meta).id


def test_status_view_datasheet_row_shows_part_pull(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    rid = _ds(store, cite_key="kxob25", title="KXOB25-05X3F", part_lcsc="C5358484")
    pid = store.ensure_part_ref("C5358484", uncatalogued_ok=True)
    store.update_ref(
        pid,
        meta_patch={
            "datasheet_pull": {
                "status": "failed",
                "reason": "not_pdf",
                "at": "2026-10-25T00:00:00Z",
                "url": "https://example.com/x.html",
            }
        },
    )
    handle = handle_registry.format_handle("datasheet", rid)
    out = runtime_with_store.dispatch(
        "search", {"kind": "datasheet", "view": "status", "ids": [handle]}
    )
    assert handle in out
    assert "[kxob25]" in out
    assert "stub" in out
    assert "no-pdf  — KXOB25-05X3F" in out
    assert "C5358484" in out
    assert "pull: failed: not_pdf" in out
    assert "https://example.com/x.html" in out


def test_status_view_c_number_shows_pull_and_linked(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    rid = _ds(store, cite_key="refds", title="ref manual", part_lcsc="C25804")
    seed_chunk(store, ref_id=rid, ord=0, text="pinout table")
    pid = store.ensure_part_ref("C25804", uncatalogued_ok=True)
    store.add_link(src_ref_id=rid, dst_ref_id=pid, relation="datasheet-of")
    store.update_ref(
        pid,
        meta_patch={
            "datasheet_pull": {
                "status": "ok",
                "url": "https://example.com/ds.pdf",
                "at": "2026-10-24T00:00:00Z",
                "last_attempt": {
                    "status": "failed",
                    "reason": "fetch_timeout",
                    "at": "2026-10-25T00:00:00Z",
                },
            }
        },
    )
    out = runtime_with_store.dispatch(
        "search", {"kind": "datasheet", "view": "status", "ids": ["C25804"]}
    )
    assert "C25804" in out
    assert "pull: ok" in out
    assert "latest re-pull failed: fetch_timeout" in out
    handle = handle_registry.format_handle("datasheet", rid)
    assert handle in out
    assert "[refds]" in out
    assert "full-text" in out


def test_status_view_part_never_pulled(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    store.ensure_part_ref("C25900", uncatalogued_ok=True)
    out = runtime_with_store.dispatch(
        "search", {"kind": "datasheet", "view": "status", "ids": ["C25900"]}
    )
    assert "pull: never tried" in out
    assert "(no datasheet linked)" in out


def test_status_view_needs_ids(runtime_with_store: PrecisRuntime) -> None:
    out = runtime_with_store.dispatch("search", {"kind": "datasheet", "view": "status"})
    assert "ids=" in out


def test_ingest_view_lists_recent_datasheets(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    rid = _ds(
        store,
        cite_key="newds",
        title="New Sheet",
        part_lcsc="C5156220",
        source_url="https://example.com/n.pdf",
    )
    seed_chunk(store, ref_id=rid, ord=0, text="body text")
    stub = _ds(store, cite_key="stubds", title="stub sheet")
    # A same-age paper must not leak into the datasheet listing.
    store.insert_ref(kind="paper", slug="pp2024x", title="paper x")
    out = runtime_with_store.dispatch("search", {"kind": "datasheet", "view": "ingest"})
    assert "datasheets landed" in out
    assert handle_registry.format_handle("datasheet", rid) in out
    assert "[newds]" in out
    assert "New Sheet" in out
    assert "part C5156220" in out
    assert "source https://example.com/n.pdf" in out
    assert "1 chunks" in out
    assert "[stubds]" in out
    assert handle_registry.format_handle("datasheet", stub) in out
    assert "pp2024x" not in out


def test_ingest_view_days_validated(runtime_with_store: PrecisRuntime) -> None:
    for bad in (0, 91):
        out = runtime_with_store.dispatch(
            "search", {"kind": "datasheet", "view": "ingest", "days": bad}
        )
        assert "days" in out, out


def test_overview_shows_source_url(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    rid = _ds(
        store, cite_key="srcds", title="t", source_url="https://example.com/ds.pdf"
    )
    out = runtime_with_store.dispatch(
        "get",
        {"kind": "datasheet", "id": handle_registry.format_handle("datasheet", rid)},
    )
    assert "source: https://example.com/ds.pdf" in out


def test_unknown_search_view_omits_chase_queue(store: Store) -> None:
    hub = Hub(store=store)
    with pytest.raises(BadInput) as ei:
        DatasheetHandler(hub=hub).search(view="bogus")
    options = ei.value.options or []
    assert "chase-queue" not in options
    assert "status" in options and "ingest" in options
    with pytest.raises(BadInput) as ei2:
        PaperHandler(hub=hub).search(view="bogus")
    assert "chase-queue" in (ei2.value.options or [])


def test_chase_queue_refuses_datasheet(runtime_with_store: PrecisRuntime) -> None:
    out = runtime_with_store.dispatch(
        "search", {"kind": "datasheet", "view": "chase-queue"}
    )
    assert "paper-only" in out
    # kind='paper' is still served.
    ok = runtime_with_store.dispatch("search", {"kind": "paper", "view": "chase-queue"})
    assert "paper-only" not in ok


# ── edit bib fields + part-card primary datasheet (gr520510) ────────
#
# DatasheetHandler.edit forwards ``**bib`` — a computed dict — so the
# dispatcher's MRO walk stops at its own signature: a bibliographic
# kwarg that isn't named there is refused both top-level and in
# ``args=``. The bib fields are now named params. The part card's
# primary datasheet prefers ``subtype`` 'datasheet'/'reference-manual'
# over 'app-note', newest ``datasheet-of`` link breaking ties.


def test_edit_accepts_title_top_level(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    rid = _ds(store, cite_key="titleds", title="Old Title")
    handle = handle_registry.format_handle("datasheet", rid)
    out = runtime_with_store.dispatch(
        "edit", {"kind": "datasheet", "id": handle, "title": "New Title"}
    )
    assert "error" not in out.lower()
    ref = store.get_ref(kind="datasheet", id=rid)
    assert ref is not None and ref.title == "New Title"


def test_edit_accepts_title_in_args(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    rid = _ds(store, cite_key="argds", title="Old Title")
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "datasheet",
            "id": handle_registry.format_handle("datasheet", rid),
            "__extras__": {"title": "Args Title"},
        },
    )
    assert "error" not in out.lower()
    ref = store.get_ref(kind="datasheet", id=rid)
    assert ref is not None and ref.title == "Args Title"


def test_edit_accepts_reason(runtime_with_store: PrecisRuntime, store: Store) -> None:
    rid = _ds(store, cite_key="reasonds", title="Old Title")
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "datasheet",
            "id": handle_registry.format_handle("datasheet", rid),
            "title": "Reasoned",
            "reason": "title was the MPN, not the doc name",
        },
    )
    assert "error" not in out.lower()
    ref = store.get_ref(kind="datasheet", id=rid)
    assert ref is not None and ref.title == "Reasoned"


def test_edit_args_reason_combines_with_field_edits(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """gr551841: ``args={'reason': …}`` on a field edit — the shape
    every door teaches — was refused at the args= gate, then as 'an
    args= door call doesn't combine' once the key was declared. A
    reason-only args= is not a door call: it records on the revisions
    row like the verb-level ``reason=`` and runs the edit."""
    rid = _ds(store, cite_key="reasargs", title="Old Title")
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "datasheet",
            "id": handle_registry.format_handle("datasheet", rid),
            "title": "Reasoned",
            "__extras__": {"reason": "title was the MPN, gr551841"},
        },
    )
    assert "error" not in out.lower()
    ref = store.get_ref(kind="datasheet", id=rid)
    assert ref is not None and ref.title == "Reasoned"
    ev = [e for e in store.events_for(rid) if e.event == "metadata_edited"]
    assert len(ev) == 1


def test_edit_args_reason_alone_still_needs_a_field(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """A reason with no field and no door is the same refusal paper
    gives — not a silent no-op."""
    rid = _ds(store, cite_key="reasonly", title="Old Title")
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "datasheet",
            "id": handle_registry.format_handle("datasheet", rid),
            "__extras__": {"reason": "just a reason"},
        },
    )
    assert "needs at least one field" in out


def test_edit_still_refuses_an_unknown_kwarg(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    rid = _ds(store, cite_key="bogusds", title="Old Title")
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "datasheet",
            "id": handle_registry.format_handle("datasheet", rid),
            "bogus_field": "x",
        },
    )
    assert "bogus_field" in out


def test_datasheet_states_prefers_canonical_subtype(store: Store) -> None:
    """The app-note linked newest (and minted first — the prod shape that
    surfaced this) must not beat a reference-manual for the primary slot."""
    pid = store.ensure_part_ref("C2895249", uncatalogued_ok=True)
    appnote = _ds(store, cite_key="appnote", title="app note", subtype="app-note")
    manual = _ds(
        store, cite_key="refman", title="ref manual", subtype="reference-manual"
    )
    store.add_link(src_ref_id=appnote, dst_ref_id=pid, relation="datasheet-of")
    store.add_link(src_ref_id=manual, dst_ref_id=pid, relation="datasheet-of")
    # Give the app-note the *newer* link — subtype still outranks recency.
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE links SET created_at = '2026-06-01' WHERE src_ref_id = %s",
            (appnote,),
        )
        conn.execute(
            "UPDATE links SET created_at = '2026-01-01' WHERE src_ref_id = %s",
            (manual,),
        )
        conn.commit()
    from precis.vendor.datasheets import datasheet_state

    assert datasheet_state(store, "C2895249")["datasheet"] == (manual, "refman")


# ── forwarded paper edit doors (gr548255) ──────────────────────────
#
# ``clear`` / ``move_identifier_to`` / ``pdf_pointer`` act on rows every
# kind carries (refs.authors/year, ref_identifiers, refs.pdf_sha256), so
# the datasheet edit forwards the args= call to the paper implementation
# — a converted paper's wrong byline/year is the case that needed it.
_DS_CLEAR_SHA = "c" * 64


def _ds_with_byline(store: Store, cite_key: str) -> int:
    """A datasheet carrying the wrong paper's byline/year — the shape a
    ``convert_to`` flip leaves (gr548255)."""
    rid = store.insert_ref(
        kind="datasheet",
        slug=cite_key,
        title="A Datasheet",
        authors=[{"family": "Wrong", "given": "W."}],
        year=2019,
        meta={"authors_source": "crossref"},
    ).id
    # A converted paper may still carry paper_authors rows
    # (set_paper_authors no-ops on non-paper kinds) — the clear door
    # must wipe them too, so seed one by hand.
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO paper_authors (ref_id, position, family, "
            "name_raw, source) VALUES (%s, 1, 'Wrong', 'Wrong W.', 'pdf')",
            (rid,),
        )
    return rid


def _ds_ref(store: Store, rid: int):
    return store.fetch_refs_by_ids([rid], include_deleted=True)[rid]


def test_edit_clear_door_clears_authors_and_year(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    rid = _ds_with_byline(store, "cleards")
    assert _ds_ref(store, rid).authors
    handle = handle_registry.format_handle("datasheet", rid)
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "datasheet",
            "id": handle,
            "__extras__": {
                "clear": ["authors", "year"],
                "reason": "converted paper kept the donor's byline",
            },
        },
    )
    assert "error" not in out.lower()
    ref = _ds_ref(store, rid)
    assert ref.year is None
    assert not ref.authors
    assert "authors_source" not in (ref.meta or {})
    with store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM paper_authors WHERE ref_id = %s", (rid,)
        ).fetchone()
    assert n is not None and n[0] == 0
    ev = [e for e in store.events_for(rid) if e.event == "metadata_cleared"]
    assert len(ev) == 1
    assert sorted(ev[0].payload["cleared"]) == ["authors", "year"]


def test_edit_clear_door_dry_run_writes_nothing(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    rid = _ds_with_byline(store, "cleardry")
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "datasheet",
            "id": handle_registry.format_handle("datasheet", rid),
            "dry_run": True,
            "__extras__": {"clear": ["year"], "reason": "x"},
        },
    )
    assert "DRY RUN" in out
    assert _ds_ref(store, rid).year == 2019
    assert not [e for e in store.events_for(rid) if e.event == "metadata_cleared"]


def test_edit_authors_empty_hint_names_a_working_call(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """The ``authors=[]`` refusal's ``next=`` names
    ``args={'clear': ['authors']}`` — that call must actually run on a
    datasheet (it refused before the doors were forwarded, gr548255)."""
    rid = _ds_with_byline(store, "hintds")
    handler = DatasheetHandler(hub=Hub(store=store))
    with pytest.raises(BadInput, match="does not clear the byline") as ei:
        handler.edit(id=rid, authors=[])
    nxt = str(ei.value.next)
    assert '"path": "datasheet/edit"' in nxt
    assert '"clear": ["authors"]' in nxt
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "datasheet",
            "id": handle_registry.format_handle("datasheet", rid),
            "__extras__": {"clear": ["authors"], "reason": "wrong byline"},
        },
    )
    assert "error" not in out.lower()
    assert not _ds_ref(store, rid).authors


def test_edit_clear_door_refuses_a_field_combo(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    rid = _ds_with_byline(store, "combods")
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "datasheet",
            "id": handle_registry.format_handle("datasheet", rid),
            "vendor": "Acme",
            "__extras__": {"clear": ["year"], "reason": "x"},
        },
    )
    assert "doesn't combine" in out
    assert _ds_ref(store, rid).year == 2019


def test_edit_move_identifier_door_on_datasheet(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """The other shared row door: a wrong pdf_sha256 identifier row on
    one datasheet re-homes onto the datasheet it belongs to."""
    a = _ds(store, cite_key="midsrcds", title="src")
    b = _ds(store, cite_key="midtgtds", title="tgt")
    store.set_ref_identifier(a, "pdf_sha256", _DS_CLEAR_SHA, source="test")
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "datasheet",
            "id": handle_registry.format_handle("datasheet", a),
            "__extras__": {
                "move_identifier_to": {
                    "scheme": "pdf_sha256",
                    "value": _DS_CLEAR_SHA,
                    "to": handle_registry.format_handle("datasheet", b),
                },
                "reason": "the file is the other sheet's",
            },
        },
    )
    assert "error" not in out.lower()
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id FROM ref_identifiers WHERE id_kind = 'pdf_sha256' "
            "AND id_value = %s",
            (_DS_CLEAR_SHA,),
        ).fetchall()
    assert [int(r[0]) for r in rows] == [b]


def _ds_pdf(store: Store, rid: int, sha: str, *, pointer: bool = False) -> None:
    """A pdfs row + the ref's pdf_sha256 identifier row; ``pointer=True``
    also seats ``refs.pdf_sha256`` on it."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO pdfs (pdf_sha256, content_hash, page_count, "
            "size_bytes, storage_path) VALUES (%s, %s, 3, 10, 'x.pdf') "
            "ON CONFLICT DO NOTHING",
            (sha, sha),
        )
        if pointer:
            conn.execute(
                "UPDATE refs SET pdf_sha256 = %s WHERE ref_id = %s", (sha, rid)
            )
        conn.execute(
            "INSERT INTO ref_identifiers (id_kind, id_value, ref_id, source) "
            "VALUES ('pdf_sha256', %s, %s, 'test') ON CONFLICT DO NOTHING",
            (sha, rid),
        )


def _ds_pdf_sha(store: Store, rid: int) -> str | None:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT pdf_sha256 FROM refs WHERE ref_id = %s", (rid,)
        ).fetchone()
    return row[0] if row else None


def test_edit_pdf_pointer_door_on_datasheet(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """A datasheet's pointer re-seats on another sha its own identifier
    rows claim — body untouched, both rows stay."""
    rid = _ds(store, cite_key="ptrds", title="ptr")
    sha_a = "a" * 64
    sha_b = "b" * 64
    _ds_pdf(store, rid, sha_a, pointer=True)
    _ds_pdf(store, rid, sha_b)
    out = runtime_with_store.dispatch(
        "edit",
        {
            "kind": "datasheet",
            "id": handle_registry.format_handle("datasheet", rid),
            "__extras__": {"pdf_pointer": sha_b, "reason": "wrong file"},
        },
    )
    assert "error" not in out.lower()
    assert _ds_pdf_sha(store, rid) == sha_b
    ev = [e for e in store.events_for(rid) if e.event == "pdf_repointed"]
    assert len(ev) == 1
    assert ev[0].payload["from"] == sha_a
    assert ev[0].payload["to"] == sha_b


def test_edit_paper_only_doors_refused_on_datasheet(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    """``split_body`` mints a *paper* and ``merge_into`` folds refs —
    neither reaches the handler through the declared args= gate."""
    rid = _ds(store, cite_key="paperdoorsds", title="pd")
    handle = handle_registry.format_handle("datasheet", rid)
    for door_args in (
        {"split_body": {"title": "x"}, "reason": "x"},
        {"merge_into": "da1", "reason": "x"},
    ):
        out = runtime_with_store.dispatch(
            "edit",
            {"kind": "datasheet", "id": handle, "__extras__": door_args},
        )
        assert "not accepted by datasheet.edit" in out, out
    # A direct call bypasses the dispatch gate — the handler's own
    # filter refuses the same doors before forwarding.
    handler = DatasheetHandler(hub=Hub(store=store))
    with pytest.raises(BadInput, match="paper-only"):
        handler.edit(id=rid, args={"split_body": {"title": "x"}, "reason": "x"})
    with pytest.raises(BadInput, match="paper-only"):
        handler.edit(id=rid, args={"merge_into": "da1", "reason": "x"})


def test_datasheet_states_tie_goes_to_newest_link(store: Store) -> None:
    pid = store.ensure_part_ref("C25804", uncatalogued_ok=True)
    older = _ds(store, cite_key="olderds", title="older")
    newer = _ds(store, cite_key="newerds", title="newer")
    store.add_link(src_ref_id=older, dst_ref_id=pid, relation="datasheet-of")
    store.add_link(src_ref_id=newer, dst_ref_id=pid, relation="datasheet-of")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE links SET created_at = '2026-06-01' WHERE src_ref_id = %s",
            (older,),
        )
        conn.execute(
            "UPDATE links SET created_at = '2026-01-01' WHERE src_ref_id = %s",
            (newer,),
        )
        conn.commit()
    from precis.vendor.datasheets import datasheet_state

    # 'older' holds the newer link — recency beats the lower ref_id.
    assert datasheet_state(store, "C25804")["datasheet"] == (older, "olderds")


def test_datasheet_states_stub_never_primary(store: Store) -> None:
    """A bodiless stub minted after a filled sheet (``_put_stub`` allows
    it) holds the newer link — ``pdf_sha256 IS NULL`` must still sort
    last, so the stub never takes the primary slot."""
    pid = store.ensure_part_ref("C25804", uncatalogued_ok=True)
    filled = _ds(store, cite_key="filledds", title="filled sheet")
    stub = _ds(store, cite_key="stubds", title="stub sheet")
    store.add_link(src_ref_id=filled, dst_ref_id=pid, relation="datasheet-of")
    store.add_link(src_ref_id=stub, dst_ref_id=pid, relation="datasheet-of")
    sha = f"{filled:064d}"
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO pdfs (pdf_sha256, content_hash, page_count, "
            "size_bytes, storage_path) VALUES (%s, %s, 1, 100, '/tmp/held') "
            "ON CONFLICT (pdf_sha256) DO NOTHING",
            (sha, sha),
        )
        conn.execute(
            "UPDATE refs SET pdf_sha256 = %s WHERE ref_id = %s",
            (sha, filled),
        )
        # The stub holds the newer link — recency alone would pick it.
        conn.execute(
            "UPDATE links SET created_at = '2026-01-01' WHERE src_ref_id = %s",
            (filled,),
        )
        conn.execute(
            "UPDATE links SET created_at = '2026-06-01' WHERE src_ref_id = %s",
            (stub,),
        )
        conn.commit()
    from precis.vendor.datasheets import datasheet_state

    assert datasheet_state(store, "C25804")["datasheet"] == (filled, "filledds")


# ── put(args={'mfr_part', 'manufacturer', 'url'}) — non-LCSC door ───
#
# (gr519849) A consigned part has no C-number, so ``mfr_part`` find-or-
# mints a ``component`` ref (category electronic, supply consign),
# stamps the agent URL as its supplier identity link — the stamp is
# what makes ``datasheet_pull``'s ``component_ref_id`` leg legal — and
# queues that pull. ``url`` is required (no catalog row to fall back
# to) and the door refuses to combine with ``part`` or ``stub``.


@pytest.fixture
def no_ssrf_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """``assert_public_http_url`` does real DNS; the test URLs never
    resolve, so the guard is stubbed to a pass."""
    monkeypatch.setattr(
        "precis.handlers.datasheet.assert_public_http_url", lambda url: None
    )


def _pull_jobs(store: Store) -> list[tuple[dict[str, Any], Any]]:
    """``(meta, parent_id)`` per ``datasheet_pull`` job ref, in mint order."""
    with store.pool.connection() as conn:
        return [
            (dict(r[0]), r[1])
            for r in conn.execute(
                "SELECT meta, parent_id FROM refs WHERE kind = 'job' "
                "  AND meta->>'job_type' = 'datasheet_pull' ORDER BY ref_id"
            ).fetchall()
        ]


def test_put_mfr_part_mints_component_and_queues_pull(
    runtime_with_store: PrecisRuntime, store: Store, no_ssrf_gate: None
) -> None:
    out = runtime_with_store.dispatch(
        "put",
        {
            "kind": "datasheet",
            "args": {
                "mfr_part": "FC0V474ZFTBR24",
                "manufacturer": "KEMET",
                "url": "https://x.test/fc0v.pdf",
            },
        },
    )
    assert "created component kemet-fc0v474zftbr24" in out
    assert "datasheet pull queued" in out

    ref = store.get_ref(kind="component", id="kemet-fc0v474zftbr24")
    assert ref is not None
    meta = ref.meta or {}
    assert meta["mpn"] == "FC0V474ZFTBR24"
    assert meta["manufacturer"] == "KEMET"
    assert meta["category"] == "electronic"
    assert meta["supply"] == "consign"
    links = meta["supplier_links"]
    assert len(links) == 1
    assert links[0]["supplier"] == "manufacturer"
    assert links[0]["datasheet_url"] == "https://x.test/fc0v.pdf"
    assert links[0]["match_confidence"] == "agent_supplied_url"

    jobs = _pull_jobs(store)
    assert len(jobs) == 1
    job_meta, parent_id = jobs[0]
    assert job_meta["params"] == {
        "component_ref_id": ref.id,
        "url": "https://x.test/fc0v.pdf",
    }
    assert parent_id == ref.id
    assert str(job_meta["idem_key"]).startswith(f"datasheet_pull:component:{ref.id}:")


def test_put_mfr_part_second_call_reuses_component_and_job(
    runtime_with_store: PrecisRuntime, store: Store, no_ssrf_gate: None
) -> None:
    args = {
        "kind": "datasheet",
        "args": {
            "mfr_part": "FC0V474ZFTBR24",
            "manufacturer": "KEMET",
            "url": "https://x.test/fc0v.pdf",
        },
    }
    runtime_with_store.dispatch("put", args)
    again = runtime_with_store.dispatch("put", args)
    assert "reused component kemet-fc0v474zftbr24" in again
    assert "already queued" in again
    assert len(_pull_jobs(store)) == 1
    with store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM refs WHERE kind = 'component'"
        ).fetchone()
    assert n == (1,)


def test_put_refuses_part_and_mfr_part_together(
    runtime_with_store: PrecisRuntime,
) -> None:
    out = runtime_with_store.dispatch(
        "put",
        {
            "kind": "datasheet",
            "args": {"part": "C25900", "mfr_part": "ACME25900"},
        },
    )
    assert "two addressing doors" in out


def test_put_mfr_part_requires_url(
    runtime_with_store: PrecisRuntime, store: Store
) -> None:
    out = runtime_with_store.dispatch(
        "put", {"kind": "datasheet", "args": {"mfr_part": "FC0V474ZFTBR24"}}
    )
    assert "mfr_part= needs url=" in out
    with store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM refs WHERE kind = 'component'"
        ).fetchone()
    assert n == (0,)


def test_put_refuses_stub_and_mfr_part(
    runtime_with_store: PrecisRuntime,
) -> None:
    out = runtime_with_store.dispatch(
        "put",
        {
            "kind": "datasheet",
            "args": {"mfr_part": "FC0V474ZFTBR24", "stub": True},
        },
    )
    assert "stub= is the C-number door" in out


def test_part_get_reports_in_flight_pull(hub: Hub, store: Store) -> None:
    """gr519849: while a ``datasheet_pull`` job is queued/running the part
    card says so — ``meta.datasheet_pull`` is only written when the job
    ends, so without the in-flight check a mid-pull part read as "not
    pulled yet"."""
    from precis.handlers.part import PartHandler

    handler = PartHandler(hub=hub, live_lookup=lambda s, l: None)
    store.parts_import([_catalog_row(25900)])
    store.insert_ref(
        kind="job",
        slug=None,
        title="pull",
        meta={
            "job_type": "datasheet_pull",
            "params": {"lcsc": "C25900"},
            "idem_key": "datasheet_pull:C25900",
        },
    )
    out = handler.get(id="C25900").body
    assert "pull queued or running" in out
    assert "not pulled yet" not in out

    # The contrast: an uncatalogued part queues nothing on read, so a
    # never-pulled one still reports "not pulled yet".
    store.ensure_part_ref("C25901", uncatalogued_ok=True)
    out = handler.get(id="C25901").body
    assert "not pulled yet" in out
