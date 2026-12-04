"""Regression: the ``wants=``/``provenance=`` and ``doi=``/``arxiv=`` doors
must actually open over the ``tools/core.py`` MCP boundary — not just
against the handler directly.

gr262482 / gr250273: ``FindingHandler.put`` has always fully implemented
acquisition mode (``wants=``/``provenance=``) and ``PaperHandler.edit`` has
always fully implemented the ``doi=``/``arxiv=`` identifier upgrade — but
``tools/core.py``'s ``put``/``edit`` never declared or forwarded those
kwargs, so a strict-schema MCP client stripped them before the handler ever
saw them. A test that calls ``FindingHandler.put``/``PaperHandler.edit``
directly (as ``tests/test_finding.py`` does for the acquisition-mode
*behaviour*) never exercises that boundary and would have stayed green
through the whole life of the bug. These round-trip through
``tools_core.put`` / ``tools_core.edit`` themselves — the actual callables
FastMCP wires up — against a real store-backed runtime, so both the
declared-in-signature half AND the forwarded-into-dispatch-payload half of
the fix are pinned together.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

import pytest
from mcp.types import CallToolResult

from precis.handlers._finding_hypothesis import META_PROPOSED_PAYLOAD
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.store.types import ChunkInsert
from precis.tools import core as tools_core
from tests.workers._helpers import seed_chunk, seed_ref


@pytest.fixture
def mounted_runtime(runtime_with_store: PrecisRuntime) -> Iterator[PrecisRuntime]:
    """Mount a store-backed runtime onto ``tools.core._runtime`` so
    ``tools_core.put`` / ``tools_core.edit`` run for real, exactly the way
    FastMCP invokes them — mirrors ``test_mcp_args_kwarg.py``'s
    ``server_runtime`` fixture."""
    tools_core._runtime = runtime_with_store
    try:
        yield runtime_with_store
    finally:
        tools_core._runtime = None


def _body(out: Any) -> str:
    """Pull the text body out of a tool result (mirrors test_mcp_args_kwarg.py)."""
    if isinstance(out, CallToolResult):
        return out.content[0].text  # type: ignore[union-attr]
    return out


def _is_error(out: Any) -> bool:
    return isinstance(out, CallToolResult) and bool(out.isError)


def _mint_provenance_handle(store: Store) -> str:
    """A live ``me<id>`` memory handle for ``provenance=`` to resolve
    against — acquisition mode requires a real ref/chunk handle, not a
    placeholder."""
    with store.tx() as conn:
        ref = store.insert_ref(
            kind="memory", slug=None, title="provenance note", meta={}, conn=conn
        )
        store.chunks.insert_chunks(
            ref.id,
            [
                ChunkInsert(
                    ord=0,
                    text="the note this claim came from",
                    meta={"chunk_kind": "memory_body"},
                )
            ],
            conn=conn,
        )
    return f"me{ref.id}"


def test_put_finding_acquisition_mode_reaches_the_handler_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """``put(kind='finding', wants=..., provenance=...)`` through the real
    MCP callable mints an acquisition-mode finding — not the "requires
    cited_in=" error a dropped ``wants=`` produced before the fix."""
    provenance = _mint_provenance_handle(store)

    out = tools_core.put(
        kind="finding",
        title="DFT predicts a 12% modulus rise under uniaxial strain.",
        body=(
            "Claim: DFT predicts a 12% modulus rise under uniaxial strain. "
            "Setup: pending grounding from the wanted paper below."
        ),
        wants=[{"doi": "10.1234/acquire-door-test"}],
        provenance=provenance,
    )

    assert "requires cited_in" not in out
    assert "STATUS:acquiring" in out
    assert "awaiting evidence from 1 paper" in out
    m = re.search(r"created finding id=(\d+)", out)
    assert m is not None, out
    ref_id = int(m.group(1))
    tags = {str(t) for t in store.tags_for(ref_id)}
    assert "STATUS:acquiring" in tags


def test_edit_paper_doi_upgrades_a_title_only_stub_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``put(kind='paper', title=...)`` mints a title-only stub;
    ``edit(kind='paper', id=..., doi=...)`` through the real MCP callable
    then upgrades it — the repair path that avoided pa262445/pa262447/
    pa262454/pa262456 becoming duplicate stubs before the fix."""
    # No network round-trip: the doi-edit-risk note does a best-effort
    # Crossref lookup after commit (paper.py::_doi_edit_warning) — swallow
    # it to a clean miss so this test is fast and network-independent; the
    # warning text itself isn't what this test is pinning.
    import precis.ingest.crossref as crossref_mod

    monkeypatch.setattr(crossref_mod, "lookup_crossref", lambda doi, mailto="": None)

    mint_out = tools_core.put(kind="paper", title="A Title-Only Paper Stub")
    m = re.search(r"paper id=pa(\d+)", mint_out)
    assert m is not None, mint_out
    ref_id = int(m.group(1))

    out = tools_core.edit(kind="paper", id=ref_id, doi="10.1234/upgrade-door-test")

    assert f"updated paper id={ref_id}" in out
    assert "doi" in out
    identifiers = store.identifiers_for_refs([ref_id]).get(ref_id, {})
    assert identifiers.get("doi") == "10.1234/upgrade-door-test"


def test_edit_paper_doi_empty_string_clears_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """gr353804: ``edit(kind='paper', id=..., doi='')`` through the real
    MCP callable clears a wrong identifier — the door that was
    previously missing entirely (``doi=None``/omitted is a no-op, so
    there was no way to remove a bad DOI short of a human SQL DELETE).
    A dict-shaped ``payload["doi"]`` of ``''`` must survive the
    ``clean = {k: v for k, v in args.items() if v is not None}``
    None-stripping in ``runtime/dispatch.py`` — only ``None`` is
    stripped there, not the empty string this door relies on."""
    mint_out = tools_core.put(
        kind="paper", title="A Wrong-DOI Paper Stub", doi="10.1234/wrong-door-test"
    )
    m = re.search(r"paper id=pa(\d+)", mint_out)
    assert m is not None, mint_out
    ref_id = int(m.group(1))
    assert store.identifiers_for_refs([ref_id]).get(ref_id, {}).get("doi") == (
        "10.1234/wrong-door-test"
    )

    out = tools_core.edit(kind="paper", id=ref_id, doi="")

    assert f"updated paper id={ref_id}" in out
    assert "doi cleared" in out
    identifiers = store.identifiers_for_refs([ref_id]).get(ref_id, {})
    assert "doi" not in identifiers


def test_edit_paper_doi_with_balanced_parens_stores_verbatim_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr658687's exact reported call: ``edit(kind='paper', id='pa507337',
    args={'doi': '10.53469/jrse.2026.08(03).19'})`` was reported to write a
    silently truncated ``10.53469/jrse.2026.08(03`` on the bibtex readback.
    The write path itself stores verbatim — the corrupt identifier was
    minted at ingest by a ``)``-excluding DOI match class, and a
    re-derivation sweep (``remediate`` / ``paper_reextract`` /
    ``apply_resolution`` → ``pdf_sidecar._extract_doi`` →
    ``set_ref_identifier``, a *replace*) could rewrite the truncated value
    after a correct edit — indistinguishable from "the edit truncated it".
    This pins the full ``args={'doi': …}`` → ``ref_identifiers`` →
    ``view='bibtex'`` roundtrip through the real MCP callables so the
    reported shape can't regress untested."""
    import precis.ingest.crossref as crossref_mod

    monkeypatch.setattr(crossref_mod, "lookup_crossref", lambda doi, mailto="": None)

    mint_out = tools_core.put(kind="paper", title="A Parens-DOI Paper Stub")
    m = re.search(r"paper id=pa(\d+)", mint_out)
    assert m is not None, mint_out
    ref_id = int(m.group(1))

    doi = "10.53469/jrse.2026.08(03).19"
    out = tools_core.edit(kind="paper", id=f"pa{ref_id}", args={"doi": doi})

    assert f"updated paper id={ref_id}" in _body(out), _body(out)
    assert "doi" in _body(out)
    identifiers = store.identifiers_for_refs([ref_id]).get(ref_id, {})
    assert identifiers.get("doi") == doi

    bib = tools_core.get(kind="paper", id=f"pa{ref_id}", view="bibtex")
    assert doi in _body(bib)


def test_edit_paper_year_and_journal_reach_the_handler_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """``edit(kind='paper', id=..., year=..., journal=...)`` through the real
    MCP callable repairs a mis-filed record (pa2615: an SI stuck on another
    paper's 2022 year and journal). PaperHandler.edit always took both; the
    verb never declared them, so strict-schema clients had no door."""
    mint_out = tools_core.put(kind="paper", title="A Mis-Filed Supplement Stub")
    m = re.search(r"paper id=pa(\d+)", mint_out)
    assert m is not None, mint_out
    ref_id = int(m.group(1))

    out = tools_core.edit(
        kind="paper", id=ref_id, year=2007, journal="Nature Nanotechnology"
    )

    assert f"updated paper id={ref_id}" in out
    ref = store.get_ref(kind="paper", id=ref_id)
    assert ref is not None
    assert ref.year == 2007
    assert (ref.meta or {}).get("journal") == "Nature Nanotechnology"


def test_edit_finding_testable_by_reaches_the_handler_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """``edit(kind='finding', testable_by=…)`` through the real MCP
    callable sharpens a live hypothesis's falsification terms (gr263258)
    — not a silent ``**_kw`` drop of an undeclared kwarg."""
    _, ch1 = _paper_with_chunk(store, "First hypothesis source")
    _, ch2 = _paper_with_chunk(store, "Second hypothesis source")

    mint_out = tools_core.put(
        kind="finding",
        title="Nanoindentation measures a modulus above 9 GPa in nanobud films.",
        hypothesis=True,
        motivation="Both papers attribute stiffness to the covalent junction; "
        "the transfer to films is untested.",
        testable_by="nanoindentation under matched tip and load",
        motivated_by=[f"pc{ch1}", f"pc{ch2}"],
        llm_models=["test-model"],
    )
    m = re.search(r"fi(\d+) minted", mint_out)
    assert m is not None, mint_out
    hub_ref_id = int(m.group(1))

    out = tools_core.edit(
        kind="finding",
        id=hub_ref_id,
        testable_by="site-resolved AFM force spectroscopy, not ensemble SAXS",
    )

    assert not _is_error(out), _body(out)
    assert f"fi{hub_ref_id}" in _body(out)
    live = store.fetch_refs_by_ids([hub_ref_id])[hub_ref_id]

    payload = live.meta[META_PROPOSED_PAYLOAD]
    assert payload["testable_by"].startswith("site-resolved AFM")
    assert len(live.meta["testable_by_history"]) == 1


def _paper_with_chunk(store: Store, title: str) -> tuple[int, int]:
    """A fresh paper ref plus one body chunk, for use as a hypothesis
    motivator (mirrors ``test_finding_hypothesis_put.py``'s helper)."""
    ref_id = seed_ref(store, title=title, kind="paper")
    chunk_id = seed_chunk(store, ref_id=ref_id, text=f"A passage from {title}.")
    return ref_id, chunk_id


def test_edit_structure_ops_reach_the_handler_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
) -> None:
    """``edit(kind='structure', ops=[...])`` through the real MCP callable
    applies the typed op — pinning the forwarded-into-dispatch-payload half
    of the 2026-08-31 ``ops=``/``args=`` edit wiring (which retired the
    ("structure","edit","ops")/("structure","edit","args") ratchet entries).
    Before it, ops= reached the handler only via the lenient ``__extras__``
    channel; a strict-schema client's edit silently no-opped."""
    tools_core.put(
        kind="structure",
        id="ops-door-test",
        text=(
            '{"cell": {"a": 10, "b": 10, "c": 10, '
            '"pbc": [false, false, false]}, "ops": ['
            '{"op": "add_atom", "element": "C", "frac": [0.5, 0.5, 0.5]}]}'
        ),
    )

    out = tools_core.edit(
        kind="structure",
        id="ops-door-test",
        ops=[{"op": "add_atom", "element": "O", "frac": [0.6, 0.5, 0.5]}],
    )

    # The edited TOC reflects the op having been applied: two atoms, the O
    # among them — a dropped ops= would leave the design at one C atom.
    assert "O2" in out, out


# ---------------------------------------------------------------------------
# gr301897: tag()'s missing meta= and edit()'s silently-swallowed meta=
# ---------------------------------------------------------------------------


def test_tag_todo_meta_reaches_the_handler_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """``tag(kind='todo', id=…, meta={…})`` through the real MCP callable
    promotes an allowlisted key (``llm_tier``) — not the raw ``tag() got an
    unexpected keyword argument 'meta'`` TypeError a missing tool-layer
    meta= produced before the fix. ``TodoHandler.tag`` already implemented
    the allowlisted promotion (``guards.check_meta_keys_promotable`` +
    ``check_llm_tier_meta``); only this door was missing."""
    tools_core.put(kind="todo", text="unblock the plan_tick crash loop")
    ref = store.list_refs(kind="todo", limit=1)[0]

    out = tools_core.tag(kind="todo", id=ref.id, meta={"llm_tier": "opus"})

    assert not _is_error(out), _body(out)
    assert f"id={ref.id}" in _body(out)
    live = store.get_ref(kind="todo", id=ref.id)
    assert live is not None
    assert live.meta.get("llm_tier") == "opus"


def test_edit_pres_meta_reaches_the_handler_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """``edit(kind='pres', id=…, meta={…})`` through the real MCP callable
    lands the metadata patch — ``PresentationHandler.edit`` has always
    accepted ``meta=`` (BibTeX attribution fields), but the tool-layer
    ``edit()`` never declared or forwarded it (a pre-existing
    ``("pres","edit","meta")`` gap in the kwarg-parity ratchet, closed
    alongside gr301897)."""
    tools_core.put(kind="pres", id="deck-meta-door-test", text="Title slide")

    out = tools_core.edit(
        kind="pres", id="deck-meta-door-test", meta={"venue": "demo day"}
    )

    assert not _is_error(out), _body(out)
    ref = store.get_ref(kind="pres", id="deck-meta-door-test")
    assert ref is not None
    assert ref.meta.get("venue") == "demo day"


def test_edit_todo_meta_rejected_loudly_not_swallowed(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """``edit(kind='todo', id=…, meta={…})`` with a shape other than the one
    parking move (``{'llm_tier': None}``, gr439934) must fail loudly naming
    ``meta`` — before the fix this reached the handler's ``**_kw`` catch-all
    and vanished with a bare "success" body and no meta write (gr301897,
    symptom 2 — worse than the tag() TypeError because nothing signalled the
    drop). Other meta mutations belong to ``tag()``'s allowlisted promotion."""
    tools_core.put(kind="todo", text="unblock the plan_tick crash loop")
    ref = store.list_refs(kind="todo", limit=1)[0]

    out = tools_core.edit(kind="todo", id=ref.id, meta={"llm_tier": "opus"})

    assert _is_error(out), _body(out)
    body = _body(out)
    assert "[error:BadInput]" in body
    assert "meta" in body
    live = store.get_ref(kind="todo", id=ref.id)
    assert live is not None
    assert live.meta.get("llm_tier") != "opus"


def test_edit_todo_meta_llm_tier_none_reaches_the_handler_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """``edit(kind='todo', id=…, meta={'llm_tier': None})`` through the real
    MCP callable parks the leaf: the key is deleted, not nulled (gr439934).
    The tool layer defaults mode= to ``'find-replace'``, which the todo kind
    rejects, so a meta-only patch must skip the mode check or the documented
    parking move is unreachable over the door (the quest trap, 4db6836b)."""
    tools_core.put(kind="todo", text="park me: no auto plan_tick")
    ref = store.list_refs(kind="todo", limit=1)[0]
    store.stamp_ref_meta(ref.id, {"llm_tier": "opus"})
    stamped = store.get_ref(kind="todo", id=ref.id)
    assert stamped is not None and stamped.meta.get("llm_tier") == "opus"

    out = tools_core.edit(kind="todo", id=ref.id, meta={"llm_tier": None})

    assert not _is_error(out), _body(out)
    live = store.get_ref(kind="todo", id=ref.id)
    assert live is not None
    assert "llm_tier" not in live.meta


def test_edit_quest_meta_reaches_the_handler_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """``edit(kind='quest', id=…, meta={'compute_lane': 'off'})`` through the
    real MCP callable patches the quest's meta — not the pre-fix
    ``args= keys ['meta'] not accepted by quest.edit`` (``QuestHandler.edit``
    swallowed ``meta=`` via ``**_kw``; quest-tick-incident-fix.md item 1).
    No ``text=`` is passed — the incident-response shape, no statement
    rewrite required. A re-read shows the key, and a *sibling* key already
    on ``meta`` survives the patch (patch-merge via ``store.stamp_ref_meta``,
    not a whole-dict clobber)."""
    mint_out = tools_core.put(kind="quest", text="A quest worth reasoning about")
    m = re.search(r"\bqu(\d+)\b", mint_out)
    assert m is not None, mint_out
    ref_id = int(m.group(1))
    store.stamp_ref_meta(ref_id, {"horizon": "long"})

    out = tools_core.edit(kind="quest", id=ref_id, meta={"compute_lane": "off"})

    assert not _is_error(out), _body(out)
    assert f"id={ref_id}" in _body(out)
    live = store.get_ref(kind="quest", id=ref_id)
    assert live is not None
    assert live.meta.get("compute_lane") == "off"
    assert live.meta.get("horizon") == "long"  # sibling key untouched


def test_edit_quest_meta_unknown_key_rejected_naming_allowlist(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """An unknown ``meta=`` key on ``edit(kind='quest', ...)`` is refused
    loudly, naming the allowlist — not a silent drop into ``**_kw``."""
    mint_out = tools_core.put(kind="quest", text="A quest with a guarded meta")
    m = re.search(r"\bqu(\d+)\b", mint_out)
    assert m is not None, mint_out
    ref_id = int(m.group(1))

    out = tools_core.edit(kind="quest", id=ref_id, meta={"anything_goes": "nope"})

    assert _is_error(out), _body(out)
    body = _body(out)
    assert "[error:BadInput]" in body
    assert "anything_goes" in body
    assert "compute_lane" in body  # the allowlist is named in the error
    live = store.get_ref(kind="quest", id=ref_id)
    assert live is not None
    assert "anything_goes" not in (live.meta or {})


def test_put_todo_prio_reaches_the_handler_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """``put(kind='todo', prio=…)`` through the real MCP callable lands on
    the ``refs.prio`` column — ``TodoHandler.put`` accepted ``prio=`` all
    along (with validation whose error text even said ``put(prio=N)``), but
    the tool-layer ``put()`` neither declared nor forwarded it, so priority
    was uncallable over MCP and the operational workaround was raw SQL
    (``UPDATE refs SET prio=1``)."""
    out = tools_core.put(kind="todo", text="expedite the gate fix", prio=2)

    assert not _is_error(out), _body(out)
    ref = store.list_refs(kind="todo", limit=1)[0]
    live = store.get_ref(kind="todo", id=ref.id)
    assert live is not None
    assert live.prio == 2


def test_tag_todo_prio_kwarg_and_prio_tag_alias_set_the_column(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """``tag(kind='todo', id=…, prio=…)`` sets the column over the MCP door,
    and the ``PRIO:`` tag alias translates + strips (the gripe/quest
    semantics, now shared by todo): ``add=['PRIO:high']`` → ``prio=3`` with
    no ``PRIO:`` tag row left behind; removing the alias clears the column."""
    tools_core.put(kind="todo", text="prio surface round-trip")
    ref = store.list_refs(kind="todo", limit=1)[0]

    out = tools_core.tag(kind="todo", id=ref.id, prio=1)
    assert not _is_error(out), _body(out)
    live = store.get_ref(kind="todo", id=ref.id)
    assert live is not None
    assert live.prio == 1

    out = tools_core.tag(kind="todo", id=ref.id, add=["PRIO:high"])
    assert not _is_error(out), _body(out)
    live = store.get_ref(kind="todo", id=ref.id)
    assert live is not None
    assert live.prio == 3
    assert not any(str(t).startswith("PRIO:") for t in store.tags_for(ref.id))

    out = tools_core.tag(kind="todo", id=ref.id, remove=["PRIO:high"])
    assert not _is_error(out), _body(out)
    assert "prio=cleared" in _body(out)  # not the misreadable "prio=None"
    live = store.get_ref(kind="todo", id=ref.id)
    assert live is not None
    assert live.prio is None


def test_tag_gripe_and_quest_prio_kwarg_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """The verb-level ``prio=`` door opens for gripe and quest too — their
    ``tag()`` used to swallow the kwarg via ``**_kw`` (silent no-op), the
    exact bug class the verb declaration exists to prevent."""
    tools_core.put(kind="gripe", text="doable view drops claimed leaves")
    gripe = store.list_refs(kind="gripe", limit=1)[0]
    out = tools_core.tag(kind="gripe", id=gripe.id, prio=3)
    assert not _is_error(out), _body(out)
    live = store.get_ref(kind="gripe", id=gripe.id)
    assert live is not None
    assert live.prio == 3

    tools_core.put(kind="quest", text="ship a self-continuing todo tree")
    quest = store.list_refs(kind="quest", limit=1)[0]
    out = tools_core.tag(kind="quest", id=quest.id, prio=4)
    assert not _is_error(out), _body(out)
    live = store.get_ref(kind="quest", id=quest.id)
    assert live is not None
    assert live.prio == 4


def test_put_todo_prio_out_of_range_rejected_loudly(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """An out-of-range ``prio=`` fails with the teaching BadInput, not a DB
    CHECK violation — pins that validation runs at the handler boundary
    even when the value arrives through the newly-opened verb door."""
    out = tools_core.put(kind="todo", text="bad prio", prio=99)

    assert _is_error(out), _body(out)
    assert "[error:BadInput]" in _body(out)
    assert "1..10" in _body(out)


# ---------------------------------------------------------------------------
# gr329157: material/component value writes had a store-op ``method=`` param
# with no handler kwarg and no verb-level door at all — every MCP-written
# ``material_values``/``component_spec_values`` row had ``method IS NULL``.
# ---------------------------------------------------------------------------


def test_put_material_method_reaches_the_handler_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """``put(kind='material', method=…)`` through the real MCP callable lands
    on ``material_values.method`` — before the fix, ``method=`` fell into
    ``MaterialHandler.put``'s ``**_kw`` catch-all (the handler didn't even
    declare it) and was silently dropped."""
    tools_core.put(kind="material", id="6061-t6", title="Aluminum 6061-T6")

    out = tools_core.put(
        kind="material",
        id="6061-t6",
        property="density",
        value=2700,
        unit="kg/m3",
        method="measured",
    )

    assert not _is_error(out), _body(out)
    ref = store.get_ref(kind="material", id="6061-t6")
    assert ref is not None
    values = store.material_values_for_ref(ref.id)
    assert values[0]["method"] == "measured"


def test_put_component_method_reaches_the_handler_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """Same door, component side (``component-kind`` copied ``material``'s
    star schema verbatim, migration 0093 — the same gap, same fix)."""
    tools_core.put(
        kind="component",
        id="m6-a2-bolt",
        title="M6x20 A2 socket cap",
        category="fastener",
    )

    out = tools_core.put(
        kind="component",
        id="m6-a2-bolt",
        spec="thread_pitch",
        value=1.0,
        unit="mm",
        method="measured",
    )

    assert not _is_error(out), _body(out)
    ref = store.get_ref(kind="component", id="m6-a2-bolt")
    assert ref is not None
    values = store.component_values_for_ref(ref.id)
    assert values[0]["method"] == "measured"


# ---------------------------------------------------------------------------
# gr330034 / gr261385: some MCP client bridges auto-parse a JSON-shaped
# ``text=`` STRING into a dict/list before this tool's declared ``text: str``
# schema sees it. ``structure``'s only documented authoring entry point is
# ``put(text=<JSON>)``, so the coercion made the kind uninvokable ("Input
# should be a valid string ... input_type=dict") from those clients while it
# stayed silent for kinds whose ``text=`` is ordinary prose (never JSON-
# shaped) — net effect, structure authoring was write-only-fails-always
# ("read-only in practice") for such clients. ``tools.core.put``/``edit`` now
# widen ``text=`` to ``str | dict | list`` and re-serialize the coerced shape
# back to the canonical JSON string before dispatch.
# ---------------------------------------------------------------------------

_STRUCT_PD_DICT: dict[str, Any] = {
    "cell": {"a": 10.0, "b": 10.0, "c": 10.0, "pbc": [True, True, False]},
    "ops": [
        {"op": "add_atom", "element": "Pd", "frac": [0.0, 0.0, 0.0]},
        {"op": "add_atom", "element": "Pd", "frac": [0.26, 0.0, 0.0]},
        {"op": "add_bond", "i": "aPd1", "j": "aPd2", "order": 1},
    ],
}


def test_put_structure_text_as_coerced_dict_reaches_the_handler_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """The reported repro: a client-side bridge hands ``put(kind='structure',
    text=...)`` a dict (its own auto-parse of the JSON string the caller
    actually authored) instead of a string. ``tools_core.put`` must still
    mint the design — not the pydantic ``Input should be a valid string``
    crash the coercion produced before the fix."""
    out = tools_core.put(kind="structure", id="pd_pair_dict", text=_STRUCT_PD_DICT)

    assert not _is_error(out), _body(out)
    body = _body(out)
    assert "created" in body
    assert "Pd2" in body and "Pd1" in body

    ref = store.get_ref(kind="structure", id="pd_pair_dict")
    assert ref is not None


def test_put_structure_text_as_ordinary_string_is_unchanged(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """A client that did NOT coerce (the common case, and the only shape the
    kind's help docs teach) still round-trips exactly as before — the
    dict/list branch in ``_coerce_text_body`` must be a no-op for a plain
    string."""
    text = json.dumps(_STRUCT_PD_DICT)

    out = tools_core.put(kind="structure", id="pd_pair_str", text=text)

    assert not _is_error(out), _body(out)
    body = _body(out)
    assert "created" in body
    assert "Pd2" in body and "Pd1" in body


def test_edit_structure_text_as_coerced_dict_reaches_the_handler_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
) -> None:
    """``edit(kind='structure', text=...)`` accepts the same JSON-as-``ops``
    payload as ``put`` (``StructureHandler.edit`` falls back to parsing
    ``text`` when ``ops=`` is omitted) — a coerced dict there must normalize
    the same way as on ``put``."""
    tools_core.put(kind="structure", id="pd_pair_edit_dict", text=_STRUCT_PD_DICT)

    out = tools_core.edit(
        kind="structure",
        id="pd_pair_edit_dict",
        text={"ops": [{"op": "add_atom", "element": "O", "frac": [0.6, 0.5, 0.5]}]},
    )

    assert not _is_error(out), _body(out)
    assert "O3" in _body(out), _body(out)


def test_edit_memory_text_as_ordinary_string_is_unchanged(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """A non-JSON-shaped ``edit(text=...)`` (ordinary prose, the common case
    for most kinds) must pass through ``_coerce_text_body`` untouched —
    pins the "no coercion happened" branch on ``edit`` the same way the put
    test above pins it for ``put``."""
    mint_out = tools_core.put(kind="memory", text="original note body")
    m = re.search(r'"id": (\d+)', mint_out)
    assert m is not None, mint_out
    ref_id = int(m.group(1))

    out = tools_core.edit(
        kind="memory", id=ref_id, mode="replace", text="revised note body"
    )

    assert not _is_error(out), _body(out)
    ref = store.get_ref(kind="memory", id=ref_id)
    assert ref is not None


# ---------------------------------------------------------------------------
# gr333433: ``put(kind='todo', executor=…, job_type=…, params=…)`` silently
# dropped those kwargs — the verb schema advertises them (declared for the
# 'job' kind's submit path), but ``TodoHandler.put`` had no matching kwarg,
# so they fell into its ``**_kw`` catch-all and vanished. A todo minted this
# way looked identical to a plain planner todo (no error, no meta written),
# so the dispatch worker (which reads its config from ``meta.executor``/
# ``meta.job_type``/``meta.params`` on the todo row) never picked it up.
# ---------------------------------------------------------------------------


def test_put_todo_executor_job_type_params_land_in_meta_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """``put(kind='todo', executor=…, job_type=…, params=…)`` through the
    real MCP callable lands exactly the shape the dispatch worker reads
    (``workers/dispatch.py`` selects ``r.meta->>'executor'``,
    ``r.meta->>'job_type'``, ``r.meta->'params'``) — not a silent no-op."""
    out = tools_core.put(
        kind="todo",
        text="run the sandbox smoke check",
        executor="claude_inproc",
        job_type="plan_tick",
        params={"model": "sonnet"},
    )

    assert not _is_error(out), _body(out)
    ref = store.list_refs(kind="todo", limit=1)[0]
    live = store.get_ref(kind="todo", id=ref.id)
    assert live is not None
    assert live.meta.get("executor") == "claude_inproc"
    assert live.meta.get("job_type") == "plan_tick"
    assert live.meta.get("params") == {"model": "sonnet"}


def test_put_todo_executor_kwarg_wins_over_same_key_in_meta(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """An explicit ``executor=`` kwarg overrides the same key already
    present in ``meta=`` — same "declared kwarg beats the bag" precedent
    ``prio=`` already follows against a ``PRIO:`` tag."""
    out = tools_core.put(
        kind="todo",
        text="explicit kwarg beats meta bag",
        meta={"executor": "stale_runner"},
        executor="claude_inproc",
    )

    assert not _is_error(out), _body(out)
    ref = store.list_refs(kind="todo", limit=1)[0]
    live = store.get_ref(kind="todo", id=ref.id)
    assert live is not None
    assert live.meta.get("executor") == "claude_inproc"


def test_put_todo_executor_dispatch_meta_skips_the_default_llm_tier_stamp(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """A parented todo minted with ``executor=`` must NOT also get the
    parented-write default ``meta.llm_tier='opus'`` stamp (the todo already
    declared its own auto-run signal) — pins that the kwarg lands in
    ``meta`` early enough for the existing "already chose an executor"
    skip-condition to see it."""
    parent_out = tools_core.put(kind="todo", text="strategic root")
    assert not _is_error(parent_out), _body(parent_out)
    parent_id = store.list_refs(kind="todo", limit=1)[0].id

    out = tools_core.put(
        kind="todo",
        text="dispatched leaf",
        parent_id=parent_id,
        executor="claude_inproc",
        job_type="plan_tick",
        params={"model": "sonnet"},
    )

    assert not _is_error(out), _body(out)
    assert "llm_tier" not in _body(out)
    children = [
        r for r in store.list_refs(kind="todo", limit=5) if r.parent_id == parent_id
    ]
    assert len(children) == 1, children
    live = store.get_ref(kind="todo", id=children[0].id)
    assert live is not None
    assert "llm_tier" not in live.meta
    assert live.meta.get("executor") == "claude_inproc"


def test_put_todo_manual_reaches_the_handler_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """gr660003: ``put(kind='todo', parent_id=…, manual=True)`` through the
    real MCP callable suppresses the parented default
    ``meta.llm_tier='opus'`` stamp — pins both halves of the gr262482
    pattern (verb-level declaration + dispatch-payload forwarding) for the
    flag a hand-written backlog/review item relies on to stay inert. A
    strict-schema client stripping ``manual=`` would leave the leaf armed
    for a billed plan_tick, exactly the gr660003 report."""
    parent_out = tools_core.put(kind="todo", text="strategic root")
    assert not _is_error(parent_out), _body(parent_out)
    parent_id = store.list_refs(kind="todo", limit=1)[0].id

    out = tools_core.put(
        kind="todo",
        text="a manual review item",
        parent_id=parent_id,
        manual=True,
    )

    assert not _is_error(out), _body(out)
    assert "manual=True: no meta.llm_tier stamped" in _body(out)
    children = [
        r for r in store.list_refs(kind="todo", limit=5) if r.parent_id == parent_id
    ]
    assert len(children) == 1, children
    live = store.get_ref(kind="todo", id=children[0].id)
    assert live is not None
    assert "llm_tier" not in live.meta
    # control: the parented default still stamps without the flag
    out2 = tools_core.put(kind="todo", text="an armed child", parent_id=parent_id)
    assert not _is_error(out2), _body(out2)
    armed = [
        r
        for r in store.list_refs(kind="todo", limit=5)
        if r.parent_id == parent_id and r.id != children[0].id
    ]
    assert len(armed) == 1, armed
    live2 = store.get_ref(kind="todo", id=armed[0].id)
    assert live2 is not None and live2.meta.get("llm_tier") == "opus"


def test_command_profile_put_structure_text_as_coerced_dict_funnels_through(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """The ``PRECIS_MCP_PROFILE=command`` seam: ``server.precis(command,
    text=...)`` itself widens ``text=`` the same way (a client bridge can
    coerce it before ``precis()``'s own tool schema sees it), then hands
    the dict, unchanged, into ``parse_command`` → ``TOOL_REGISTRY['put'][
    'func'](**kwargs)`` — i.e. ``tools_core.put`` itself, which is where the
    actual re-serialization happens. This proves the command profile
    doesn't need its own copy of the normalization logic — it funnels
    through the exact same verb function pinned by the typed-profile tests
    above."""
    from precis.server import precis as command_profile_precis

    # The command profile still parses the old call text; build it from its
    # parts so the cutover's literal rewrite leaves this input alone.
    fields = {"kind": "structure", "id": "pd_pair_command_profile"}
    command = "put(" + ", ".join(f"{k}={v!r}" for k, v in fields.items()) + ")"
    out = command_profile_precis(command, text=_STRUCT_PD_DICT)

    assert not _is_error(out), _body(out)
    body = _body(out)
    assert "created" in body
    assert "Pd2" in body and "Pd1" in body
    assert store.get_ref(kind="structure", id="pd_pair_command_profile") is not None


# ---------------------------------------------------------------------------
# docs/backlog/job-put-requires-passthrough.md: put(kind='job', requires=…)
# must reach JobHandler.put over the real MCP door — the handler has
# accepted meta.requires since 47671907, but tools/core.py::put never
# declared or forwarded it, so a strict-schema MCP client stripped it
# before the handler saw it (the gr262482 parity pattern parent_id=/prio=
# were both fixed for).
# ---------------------------------------------------------------------------


def test_put_job_requires_reaches_the_handler_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
    store: Store,
) -> None:
    """``put(kind='job', ..., requires={'gpu': 1})`` through the real MCP
    callable lands on ``meta.requires`` — the resource-slot reservation
    token the worker holds from claim to terminal — not silently dropped."""
    todo_out = tools_core.put(kind="todo", text="mint a GPU-bound job")
    assert not _is_error(todo_out), _body(todo_out)
    todo_id = store.list_refs(kind="todo", limit=1)[0].id

    out = tools_core.put(
        kind="job",
        job_type="plan_tick",
        executor="claude_inproc",
        parent_id=todo_id,
        params={"model": "sonnet"},
        requires={"gpu": 1},
    )

    assert not _is_error(out), _body(out)
    body = _body(out)
    m = re.search(r"created job id=(\d+)", body)
    assert m is not None, body
    job_id = int(m.group(1))
    ref = store.get_ref(kind="job", id=job_id)
    assert ref is not None
    assert ref.meta.get("requires") == {"gpu": 1}


def test_put_se_ops_reach_the_handler_over_the_mcp_door(
    mounted_runtime: PrecisRuntime,
) -> None:
    """``put(kind='se', ops=[...])`` through the real MCP callable builds the
    design (gr458472): before ``put`` declared ``ops=`` a strict-schema
    client's kwarg was dropped and the call raised the empty-ops refusal."""
    out = tools_core.put(
        kind="se",
        id="ops-door-se",
        ops=[{"op": "add_block", "name": "fork", "envelope": "box:w0.04d0.02h0.08"}],
    )
    assert "fork" in out, out
