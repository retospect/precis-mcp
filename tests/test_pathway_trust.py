"""precis_pathway trust view: ``get(kind='pathway', id='<slug>',
view='trust')`` — the barrier trust gate replayed from catpath's stored
per-step trust records (``trust_schema`` 1-2, catpath
``docs/backlog/per-step-trust-records.md``): one row per gating check with
input/threshold/verdict/blocking, the blocked set re-derived and checked
against the stored ``trust_summary``. See
``docs/handoff/precis-trust-consumer.md`` (catpath repo) for the record
contract and ``precis.utils.trust_gate`` for the replay.

Store-seeded fake ``meta['results']`` (no calculator, no NEB) — same
rationale as ``test_pathway_kinetics.py``: split out to stay cheap to target
on its own.
"""

from __future__ import annotations

from typing import Any

import pytest

from precis.mcpd.verbcall import render_verb
from tests._autocatpath import needs_engine

needs_engine()

from precis.dispatch import Hub
from precis.store import Store
from precis_pathway.handler import PathwayHandler

# Shaped like the catpath acceptance fixture (test_trust_records.py::
# test_offroute_competitor_blocks_selectivity_not_barrier): a clean on-route
# edge (R->M) plus an off-route fork competitor (M->S) whose detachment
# withholds selectivity without touching the barrier verdict.
_GRAPH: dict[str, Any] = {
    "directed": True,
    "nodes": [{"id": "R"}, {"id": "M"}, {"id": "P"}, {"id": "S"}],
    "links": [
        {
            "source": "R",
            "target": "M",
            "barrier": 0.5,
            "delta_e": -0.1,
            "low_confidence": False,
            "kind": "reaction",
        },
        {
            "source": "M",
            "target": "P",
            "barrier": 0.3,
            "delta_e": -0.2,
            "low_confidence": False,
            "kind": "reaction",
        },
    ],
}
_TRUST_RECORDS = [
    {
        "step": "R->M",
        "seed": 0,
        "check": "neb_convergence",
        "verdict": "pass",
        "severity": "fatal",
        "evidence": {"ts_image": 3},
        "id": "R->M#s0#neb_convergence",
    },
    {
        "state": "M",
        "step": "R->M",
        "seed": 0,
        "check": "relax_convergence",
        "verdict": "marginal",
        "severity": "warn",
        "evidence": {"fmax": 0.048, "steps": 71},
        "id": "M@R->M#s0#relax_convergence",
    },
    {
        "step": "M->S",
        "seed": 0,
        "check": "detachment",
        "verdict": "fail",
        "severity": "fatal",
        "evidence": {"image": 3, "closest_A": 4.81},
        "id": "M->S#s0#detachment",
    },
]
_RESULTS_V1 = {
    "pathway": ["R", "M", "P"],
    "target": "P",
    "trust_schema": 1,
    "trust": _TRUST_RECORDS,
    "route_steps": ["R->M", "M->P"],
    "trust_summary": {
        "barrier": {"available": True, "blocked_by": []},
        "selectivity": {
            "available": False,
            "blocked_by": [
                {
                    "fork": "M",
                    "competitor": "S",
                    "on_route": False,
                    "reasons": ["M->S#s0#detachment"],
                },
            ],
        },
    },
    "P_side": None,
    "P_side_blockers": [
        {"fork": "M", "competitor": "S", "reasons": ["M->S#s0#detachment"]},
    ],
}
_RESULTS_LEGACY = {"pathway": ["R", "M", "P"], "target": "P"}


@pytest.fixture
def pathway_store(store: Store) -> Store:
    """Mirrors ``test_pathway_kinetics.py``'s fixture of the same name
    (duplicated on purpose, keeps this file independently collectable)."""
    return store


def _handler(store: Store) -> PathwayHandler:
    hub = Hub(store=store)
    h = PathwayHandler(hub=hub)
    h._register_with(hub)
    return h


def _seed(store: Store, slug: str, meta: dict[str, Any]) -> int:
    with store.tx() as conn:
        ref = store.insert_ref(
            kind="pathway", slug=slug, title=f"{slug} pathway", meta=meta, conn=conn
        )
    return ref.id


def test_trust_view_renders_gate_rows_and_verdict(
    pathway_store: Store,
) -> None:
    """The gate table renders one row per check. The fixture's only fatal
    fail is off-route (``M->S`` — a selectivity blocker, not a barrier
    one), so the replay agrees with the stored ``available: True`` — but
    a single seed leaves endpoint_agreement silent, and under the
    seed-independence gate (gr517804 R6) a 1-seed neb barrier is BLOCKED,
    the vacuous pass labelled, never read as a real pass."""
    h = _handler(pathway_store)
    _seed(
        pathway_store,
        "trust-rows",
        {"status": "ready", "graph": _GRAPH, "results": _RESULTS_V1},
    )

    r = h.get(id="trust-rows", view="trust")
    assert "gate ·" in r.body
    assert "verdict: FAIL" in r.body
    assert "seeds:1-independent" in r.body
    assert "replay agrees with stored trust_summary" in r.body
    assert "detachment" in r.body
    assert "neb_convergence" in r.body
    ea_line = next(
        ln for ln in r.body.splitlines() if ln.startswith("endpoint_agreement")
    )
    assert "not-run" in ea_line
    assert "## endpoint agreement" in r.body


def test_trust_view_no_trust_schema_gets_guidance_not_empty_table(
    pathway_store: Store,
) -> None:
    """A pathway harvested before the trust-records contract existed (its
    results carry no ``trust_schema``) must get a guidance message, not an
    empty or silently-misleading table."""
    h = _handler(pathway_store)
    _seed(
        pathway_store,
        "trust-legacy",
        {"status": "ready", "graph": _GRAPH, "results": _RESULTS_LEGACY},
    )

    r = h.get(id="trust-legacy", view="trust")
    assert "predates" in r.body
    assert "trust_schema" in r.body
    for rec in _TRUST_RECORDS:
        assert str(rec["id"]) not in r.body


def test_trust_view_schema2_without_records_says_so(
    pathway_store: Store,
) -> None:
    """Schema 2 (catpath 0.20.0) passes the version gate; a results payload
    that carries the schema but an empty ``trust`` list gets the explicit
    no-records message (naming the schema it saw), never an empty table."""
    h = _handler(pathway_store)
    _seed(
        pathway_store,
        "trust-v2-empty",
        {
            "status": "ready",
            "graph": _GRAPH,
            "results": {**_RESULTS_LEGACY, "trust_schema": 2, "trust": []},
        },
    )

    r = h.get(id="trust-v2-empty", view="trust")
    assert "trust_schema=2" in r.body
    assert "no trust records" in r.body
    assert "predates" not in r.body


def test_trust_view_screening_tier_points_at_the_neb_promotion_door(
    pathway_store: Store,
) -> None:
    """gr592663: a screening-tier pathway carries no ``trust_schema`` BY
    DESIGN (the rung is relax-only — no NEB legs), so the view names the
    tier and points at the deliberate neb-tier promotion door on its
    candidate — never "predates" or a bare same-tier engine re-run."""
    h = _handler(pathway_store)
    with pathway_store.tx() as conn:
        cand = pathway_store.insert_ref(
            kind="structure",
            slug="trust-screening-cand",
            title="screening candidate",
            meta={},
            conn=conn,
        )
    _seed(
        pathway_store,
        "trust-screening",
        {
            "status": "ready",
            "tier": "screening",
            "candidate_ref": cand.id,
            "graph": _GRAPH,
            "results": _RESULTS_LEGACY,
        },
    )

    r = h.get(id="trust-screening", view="trust")
    assert "screening tier: no NEB trust records" in r.body
    assert "promote to neb tier to get a gate" in r.body
    assert "predates" not in r.body
    assert (
        f"{render_verb('put', 'structure', id=f'st{cand.id}', mode='rerun', tier='neb')}"
    ) in r.body


def test_trust_view_unstamped_screening_result_same_message(
    pathway_store: Store,
) -> None:
    """The ``results.screening`` fallback (a pathway minted before the
    ``meta.tier`` stamp, or off-ladder) reads identically — screening by
    shape, not by stamp. With no ``candidate_ref`` there is no structure
    door, so the next step is the config-level one."""
    h = _handler(pathway_store)
    _seed(
        pathway_store,
        "trust-screening-unstamped",
        {
            "status": "ready",
            "graph": _GRAPH,
            "results": {**_RESULTS_LEGACY, "screening": True},
        },
    )

    r = h.get(id="trust-screening-unstamped", view="trust")
    assert "screening tier: no NEB trust records" in r.body
    assert "predates" not in r.body
    assert "mode='rerun'" not in r.body
    assert "search.screening" in r.body


def test_trust_view_verify_tier_without_schema_still_predates(
    pathway_store: Store,
) -> None:
    """Only the screening rung is excused: a verify-tier pathway with no
    ``trust_schema`` genuinely predates the records contract — NEB ran
    at that rung, so the records should exist."""
    h = _handler(pathway_store)
    _seed(
        pathway_store,
        "trust-verify-legacy",
        {
            "status": "ready",
            "tier": "verify",
            "graph": _GRAPH,
            "results": _RESULTS_LEGACY,
        },
    )

    r = h.get(id="trust-verify-legacy", view="trust")
    assert "predates" in r.body
    assert "screening tier" not in r.body


def test_trust_view_no_graph_errors_cleanly(pathway_store: Store) -> None:
    """No computed graph → the same not-computed-yet guard as the other
    views, not a crash."""
    h = _handler(pathway_store)
    _seed(pathway_store, "trust-nograph", {"status": "preview"})

    r = h.get(id="trust-nograph", view="trust")
    assert "not computed yet" in r.body
