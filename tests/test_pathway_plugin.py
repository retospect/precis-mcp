"""precis_pathway `pathway` kind + `autocatpath_explore` job (bundle-pathway-
in-tree proposal, docs/backlog/bundle-pathway-in-tree-plugin.md).

Ported from autocatpath's ``tests/test_precis_bridge.py`` (+ the slab case
from ``tests/test_precis_runner_slab.py``) now that the glue lives in this
repo as ``src/precis_pathway/``.

Two layers, mirroring ``tests/test_protein_plugin.py``:

* the **pure runner/analysis/views** (``precis_pathway.runner`` /
  ``.analysis`` / ``.text_views`` / ``.toon_views``) — needs only autocatpath's
  own deps (EMT is free), no DB;
* the **handler** (``precis_pathway.handler.PathwayHandler``) + the
  ``autocatpath_explore`` job dispatch — needs the shared test Postgres (the
  ``store`` fixture) with the plugin migration applied.

Skips cleanly (whole module) if ``autocatpath`` isn't installed.
"""

from __future__ import annotations

import copy
import io
import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests._autocatpath import needs_engine

needs_engine()

# Heaviest cluster in the suite: real materials/chemistry compute (seed fanout,
# computed graphs, EMT analysis) — ~65% of the top-50 durations live here, at
# 15–110s each. Marked `slow` so `scripts/test -m 'not slow'` gives a
# full-minus-glacial run while the ship gate (and `/go` before a deploy) still
# runs everything. See docs/conventions/testing.md § "Judging effectiveness".
pytestmark = pytest.mark.slow

from precis.dispatch import Hub, _try
from precis.store import Store
from precis.workers import job_types as jt
from precis_pathway import job as pathway_job
from precis_pathway import runner, scratch
from precis_pathway.handler import PathwayHandler
from precis_pathway.persist import pathway_title, persist_result
from precis_pathway.types import DetachedHandle, PathwayArtifact, PollResult
from tests._timing import budget

SMOKE = """
name: bridge_smoke
substrate: "NO"
target: "NO3"
network: oxidation
slab: {element: Pd, size: [2, 2, 3], vacuum: 8.0, fix_layers: 1, relax_lattice: false}
mlip: {backend: emt}
search: {seeds: [0], neb_images: 3, neb_max_steps: 15, neb_retries: 0, max_steps: 40, pose_count: 2}
"""

# Two seeds — §B-1 seed fan-out (run_seed_partial x N + aggregate_seed_partials)
# needs >1 seed to exercise pooling; SMOKE's single seed can't.
FANOUT = """
name: fanout_smoke
substrate: "NO"
target: "NO3"
network: oxidation
slab: {element: Pd, size: [2, 2, 3], vacuum: 8.0, fix_layers: 1, relax_lattice: false}
mlip: {backend: emt}
search: {seeds: [0, 1], neb_images: 3, neb_max_steps: 15, neb_retries: 0, max_steps: 40, pose_count: 2}
"""

# Branching network — connected (supply bridges), so it has a real root→target
# path and exercises the interleaved profile / compare. The linear `oxidation`
# SMOKE is disconnected (rate-limiting still works via max-over-edges fallback).
BRANCH = """
name: branch_smoke
substrate: "NO"
target: "NO3"
network: branching
slab: {element: Pd, size: [2, 2, 3], vacuum: 8.0, fix_layers: 1, relax_lattice: false}
mlip: {backend: emt}
search: {seeds: [0], neb_images: 3, neb_max_steps: 12, neb_retries: 0, max_steps: 30, pose_count: 2}
"""


def _yaml_dict(text: str) -> dict:
    from autocatpath.config import _load_yaml

    return _load_yaml(text)


# ─────────────────────────── fixtures ───────────────────────────


@pytest.fixture
def pathway_store(store: Store) -> Store:
    """The shared test store with the precis_pathway migration seeded (the
    `pathway` kind + `pathway_body` chunk kind)."""
    return store


@pytest.fixture
def register_autocatpath_explore() -> Any:
    """Inject the `autocatpath_explore` job_type into the registry for the
    test (no entry point at test time)."""
    jt._REGISTRY["autocatpath_explore"] = pathway_job.SPEC
    yield
    jt._REGISTRY.pop("autocatpath_explore", None)


class _FakeCtx:
    """Minimal precis DispatchContext double for the job dispatcher."""

    def __init__(self, *, store: Store, params: dict[str, Any]) -> None:
        self.store = store
        self.ref_id = 0  # no such ref: the scratch reaper sees "unstamped"
        self.meta: dict[str, Any] = {"params": params}
        self.status: str | None = None
        self.failure: str | None = None
        self.chunks: list[tuple[str, str]] = []
        self.meta_updates: dict[str, Any] = {}
        self.open_tag: str | None = None
        self.failure_class: str | None = None

    def record_failure(
        self,
        reason: str,
        *,
        open_tag: str | None = None,
        failure_class: str | None = None,
    ) -> None:
        self.failure = reason
        self.status = "failed"
        self.open_tag = open_tag
        self.failure_class = failure_class

    def set_status(self, value: str) -> None:
        self.status = value

    def append_chunk(self, kind: str, text: str) -> None:
        self.chunks.append((kind, text))

    def set_meta(self, **fields: Any) -> None:
        self.meta_updates.update(fields)


_RUN_CACHE: dict[str, PathwayArtifact] = {}
_REAL_RUN = runner.run_pathway_from_yaml


def _cached_run(yaml_text: str) -> PathwayArtifact:
    """`runner.run_pathway_from_yaml`, computed once per distinct config for the
    whole module and handed back as a deep copy (gr346717). Tests that assert on
    views/summaries of a computed artifact share one real EMT run instead of
    paying ~1 min each; `test_runner_emt_smoke_and_determinism` and the
    seed fan-out/subprocess tests still run the pipeline for real."""
    if yaml_text not in _RUN_CACHE:
        _RUN_CACHE[yaml_text] = _REAL_RUN(yaml_text)
    return copy.deepcopy(_RUN_CACHE[yaml_text])


# Tests that keep the genuine, uncached pipeline end to end (the rest share
# `_cached_run` via the autouse fixture below).
_REAL_EMT_TESTS = frozenset(
    {"test_runner_emt_smoke_and_determinism", "test_handler_roundtrip"}
)


@pytest.fixture(autouse=True)
def _share_emt_runs(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """`PathwayHandler.put` computes in-process via `runner.run_pathway_from_yaml`
    (always EMT). Serve it from the module cache so the view/put tests don't each
    re-run the pipeline; the opt-out tests above stay real."""
    if request.node.name in _REAL_EMT_TESTS:
        return

    def _cached(text: str, **_kw: Any) -> PathwayArtifact:
        return _cached_run(text)

    monkeypatch.setattr(runner, "run_pathway_from_yaml", _cached)


# ─────────────────────────── pure runner: autocatpath-only, no DB ──────────


def test_runner_emt_smoke_and_determinism() -> None:
    art = _REAL_RUN(SMOKE)
    r = art["results_json"]
    assert r["backend"] == "emt"
    assert r["nodes"] and r["edges"], "network produced no states/steps"
    assert art["methods_md"].startswith("# Methods")
    assert art["graph_json"]["nodes"] and art["graph_json"]["links"]
    # every state's relaxed geometry is harvested for slice-1 ingest
    assert set(art["structures_extxyz"]) == set(r["nodes"])
    # deterministic content address for an unchanged config
    assert _REAL_RUN(SMOKE)["content_key"] == art["content_key"]


# ─────────────────────── §B-1 seed fan-out: pure runner ────────────────────


def test_model_specs_and_seed_content_key() -> None:
    cfg = _yaml_dict(FANOUT)
    assert runner.model_specs(cfg) == [("emt", None)]
    k0 = runner.seed_content_key(cfg, seed=0, model_index=0)
    k1 = runner.seed_content_key(cfg, seed=1, model_index=0)
    assert k0 != k1  # seed differentiates
    assert runner.seed_content_key(cfg, seed=0, model_index=0) == k0  # deterministic
    assert k0 != runner.content_key(runner.effective_config(cfg))  # not the base key


def _json_eq(a: Any, b: Any) -> bool:
    """Structural equality that treats NaN as equal to NaN (unlike ``==``) —
    barrier/delta_e ``Estimate``s legitimately carry ``nan`` for an
    unsampled edge, and Python's ``float('nan') != float('nan')`` would
    otherwise fail a byte-identical comparison on values that print
    identically."""
    import json

    return json.dumps(a, sort_keys=True, default=str) == json.dumps(
        b, sort_keys=True, default=str
    )


def test_run_seed_partial_shape() -> None:
    cfg = _yaml_dict(FANOUT)
    result = runner.run_seed_partial(cfg, 0, 0, force_backend="emt")
    assert result["seed"] == 0
    assert result["model_index"] == 0
    assert result["model"] == "emt"
    partial = result["partial"]
    assert partial["seed"] == 0
    assert partial["states"], "no states in the per-seed partial"
    assert partial["model"] == "emt"
    # relax_lattice: false in FANOUT -> this unit never touched the lattice
    assert result["lattice"] == {}
    # per-state relaxed geometry rides back on the partial (slice-1b) so the
    # aggregate can hand it to the native structure ingest — the fix for
    # fan-out pathways showing "no geometry linked". No poison:* keys leak.
    structures = result["structures"]
    assert structures, "no per-state geometry collected in the fan-out unit"
    assert not any(name.startswith("poison:") for name in structures)
    sample = next(iter(structures.values()))
    assert "extxyz" in sample and "energy" in sample
    assert sample["extxyz"].strip(), "empty extxyz payload"


def test_seed_fanout_matches_monolith_run() -> None:
    """The whole point of §B-1: fanning ``run()``'s (model, seed) loop out
    across ``run_seed_partial`` x N + ``aggregate_seed_partials`` must
    reproduce EXACTLY what the monolith ``run_pathway`` computes in one
    shot — this is a dispatch/orchestration change, not a numerics change.
    Both paths are deterministic (seeded rattle, EMT), so results must be
    byte-identical, not just close."""
    cfg = _yaml_dict(FANOUT)
    monolith = runner.run_pathway(cfg)

    seed_results = [runner.run_seed_partial(cfg, seed, 0) for seed in (0, 1)]
    fanout = runner.aggregate_seed_partials(cfg, seed_results)

    assert fanout["content_key"] == monolith["content_key"]
    assert _json_eq(fanout["results_json"]["nodes"], monolith["results_json"]["nodes"])
    assert _json_eq(fanout["results_json"]["edges"], monolith["results_json"]["edges"])
    assert fanout["results_json"]["n_samples"] == monolith["results_json"]["n_samples"]
    assert _json_eq(fanout["graph_json"], monolith["graph_json"])

    # per-state geometry: the fan-out must now harvest the same states the
    # monolith does (regression guard — this was silently empty, which is
    # why fan-out pathways rendered "no geometry linked" for every state).
    assert fanout["structures_extxyz"], "fan-out dropped all per-state geometry"
    # Both execution paths retain the same relaxed-site minimum entries.
    assert set(monolith["structures_extxyz"]) == set(fanout["structures_extxyz"])

    # and the scalar summary quest.compute.harvest_measures reads matches too
    from precis_pathway._dispatch_common import summarize

    assert summarize(fanout) == summarize(monolith)


def test_step_only_minimum_reaches_analysis(monkeypatch: pytest.MonkeyPatch) -> None:
    """gr593139: a landing unique to step 2 must survive into the score graph."""
    from autocatpath.pipeline import Results
    from autocatpath.uncertainty import aggregate

    from precis.utils import trust_gate

    steps = {
        "NO->NO2": {"reactant": "NO", "product": "NO2", "barrier": 0.4, "delta_e": 0.0},
        "NO2->NO3": {
            "reactant": "NO2",
            "product": "NO3",
            "barrier": 0.8,
            "delta_e": -0.5,
        },
    }
    records = [
        {
            "check": "endpoint_identity",
            "id": f"{state}#{step}#s0#endpoint_identity",
            "verdict": "pass",
            "severity": "warn",
            "state": state,
            "seed": 0,
            "step": step,
            "evidence": {"fingerprint": fp, "e_eV": energy},
        }
        for state, step, fp, energy in (
            ("NO", "NO->NO2", "root", -10.0),
            ("NO2", "NO->NO2", "minimum-a", -10.0),
            ("NO2", "NO2->NO3", "minimum-b", -9.5),
            ("NO3", "NO2->NO3", "product", -10.0),
        )
    ]
    units: list[dict[str, Any]] = [
        {
            "model_index": 0,
            "model": "emt",
            "seed": 0,
            "partial": {
                "states": {"NO": -10.0, "NO2": -10.0, "NO3": -10.0},
                "steps": steps,
            },
        }
    ]
    results = Results(
        node_energies={s: aggregate([-10.0], 0.3) for s in ("NO", "NO2", "NO3")},
        edges=[
            {
                "name": name,
                **{
                    k: aggregate([v], 0.3) if isinstance(v, float) else v
                    for k, v in ent.items()
                },
            }
            for name, ent in steps.items()
        ],
        pathway=["NO", "NO2", "NO3"],
        models=["emt"],
        trust=records,
    )
    minima = trust_gate.endpoint_minima(records, (None, set()))
    assert minima["NO2"]["minimum-a"] == {(0, "NO->NO2"): -10.0}
    assert minima["NO2"]["minimum-b"] == {(0, "NO2->NO3"): -9.5}
    _, block, wiring = runner._endpoint_minima_payload(results, units)
    assert block["barriers"]["NO->NO2"]["m0->m0"]["barrier"] == 0.4
    assert block["barriers"]["NO2->NO3"]["m1->m0"]["barrier"] == 0.8
    assert block["states"]["NO2"]["m1"]["state_entry"] == "NO2@m1"
    unwired = copy.deepcopy(results)
    runner._wire_minima_results(results, units, wiring, energy_thresh=0.3)
    assert results.node_energies["NO2@m1"].mean == pytest.approx(-9.5)
    measured = [e for e in results.edges if e.get("barrier").n]
    assert [(e["reactant"], e["product"]) for e in measured] == [
        ("NO", "NO2"),
        ("NO2@m1", "NO3"),
    ]
    cfg = runner.Config.from_dict(_yaml_dict(FANOUT))
    summary, graph = runner._analysis_payloads(cfg, results)
    assert "NO2@m1" in summary["nodes"]
    assert any(n["id"] == "NO2@m1" for n in graph["nodes"])
    assert "NO2@m1" in str(summary["traps"])
    assert summary["score"]

    # Exercise the production orchestration too: moving wiring after
    # _analysis_payloads would leave this score/trap report pooled.
    monkeypatch.setattr(runner, "run", lambda *a, **k: unwired)
    monkeypatch.setattr(
        runner,
        "_capture_run_units",
        lambda module: (
            [
                {
                    "model_index": 0,
                    "partial": {**units[0]["partial"], "seed": 0, "model": "emt"},
                    "collect": {},
                }
            ],
            lambda: None,
        ),
    )
    artifact = runner.run_pathway(_yaml_dict(FANOUT))
    for key in ("nodes", "edges", "score", "traps", "selectivity"):
        assert _json_eq(artifact["results_json"][key], summary[key])


def test_endpoint_agreement_records_carry_tol() -> None:
    """gr508948: every ``endpoint_agreement`` trust record in the persisted
    artifact carries ``evidence.tol_eV`` — the tolerance the engine judged
    ``delta_meV`` against — so a fail is interpretable without reading
    engine source. Other checks are untouched."""
    from autocatpath import trust as trust_mod

    cfg = _yaml_dict(FANOUT)
    seed_results = [runner.run_seed_partial(cfg, seed, 0) for seed in (0, 1)]
    fanout = runner.aggregate_seed_partials(cfg, seed_results)

    trust = fanout["results_json"].get("trust") or []
    recs = [r for r in trust if r.get("check") == "endpoint_agreement"]
    assert recs, "expected endpoint_agreement records in a 2-seed fan-out"
    assert all(
        r["evidence"]["tol_eV"] == float(trust_mod.ENDPOINT_TOL_EV) for r in recs
    )
    others = [r for r in trust if r.get("check") != "endpoint_agreement"]
    assert all("tol_eV" not in (r.get("evidence") or {}) for r in others)


def test_stamp_endpoint_tol_respects_engine_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_stamp_endpoint_tol`` is additive: an engine that already minted a
    per-call ``tol_eV`` keeps its own value; a missing constant or a
    non-endpoint record is a no-op."""
    from autocatpath import trust as trust_mod

    results = SimpleNamespace(
        trust=[
            {"check": "endpoint_agreement", "evidence": {"tol_eV": 0.2}},
            {"check": "endpoint_agreement", "evidence": {"delta_meV": 1.0}},
            {"check": "saddle_verified", "evidence": {}},
        ]
    )
    runner._stamp_endpoint_tol(results)
    assert results.trust[0]["evidence"]["tol_eV"] == 0.2  # engine's own wins
    assert results.trust[1]["evidence"]["tol_eV"] == float(trust_mod.ENDPOINT_TOL_EV)
    assert "tol_eV" not in results.trust[2]["evidence"]

    # An engine without the constant (older/newer) stamps nothing — the
    # record still carries its verdict + delta, never a fabricated value.
    monkeypatch.delattr(trust_mod, "ENDPOINT_TOL_EV")
    results2 = SimpleNamespace(trust=[{"check": "endpoint_agreement", "evidence": {}}])
    runner._stamp_endpoint_tol(results2)
    assert "tol_eV" not in results2.trust[0]["evidence"]


@pytest.mark.parametrize(
    ("tol", "original", "expected"), [(0.08, "fail", "pass"), (0.02, "pass", "fail")]
)
def test_endpoint_ruling_regrades_fresh_records(
    monkeypatch: pytest.MonkeyPatch, tol: float, original: str, expected: str
) -> None:
    from precis.utils import trust_gate

    monkeypatch.setattr(trust_gate, "ruled_endpoint_tol_ev", lambda: tol)
    # The 65 meV disagreement failed at 50 meV. The 35 meV one passed.
    evidence = {"tol_eV": 0.05, "delta_meV": 65 if original == "fail" else 35}
    record = {
        "check": "endpoint_agreement",
        "verdict": original,
        "severity": "fatal",
        "evidence": evidence,
    }
    historical = copy.deepcopy(record)
    runner._stamp_endpoint_tol(SimpleNamespace(trust=[record]))
    assert record["verdict"] == expected
    assert evidence["tol_eV"] == tol
    assert trust_gate.thresholds_from([historical], {}).endpoint_tol_ev == 0.05


def test_stamp_endpoint_tol_explicit_ruling_regrades_and_validates() -> None:
    """The explicit-ruling path (what the aggregate child runs): a valid
    ruling regrades and stamps; a NaN/±∞/negative one raises rather than
    grading against a limit that turns every comparison into a pass
    (gr593140 review)."""
    evidence = {"tol_eV": 0.05, "delta_meV": 65}
    record = {
        "check": "endpoint_agreement",
        "verdict": "fail",
        "severity": "fatal",
        "evidence": evidence,
    }
    runner._stamp_endpoint_tol(SimpleNamespace(trust=[record]), ruling=0.08)
    assert record["verdict"] == "pass"
    assert evidence["tol_eV"] == 0.08

    for bad in (float("nan"), float("inf"), -0.1):
        with pytest.raises(ValueError, match="not finite and non-negative"):
            runner._stamp_endpoint_tol(SimpleNamespace(trust=[]), ruling=bad)


def test_aggregate_subprocess_ships_the_resolved_ruling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The production fan-out path: the child interpreter starts with no
    bound settings store, so the parent resolves the endpoint-tolerance
    ruling and ships it in the request (gr593140 review)."""
    from precis.utils import trust_gate

    captured: dict[str, Any] = {}

    def fake_run(request: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        captured.clear()
        captured.update(request)
        return {"stub": True}

    monkeypatch.setattr(runner, "_run_request_subprocess", fake_run)
    monkeypatch.setattr(trust_gate, "ruled_endpoint_tol_ev", lambda: 0.08)
    runner.aggregate_seed_partials_subprocess({"name": "x"}, [])
    assert captured["endpoint_tol_ruling"] == 0.08

    monkeypatch.setattr(trust_gate, "ruled_endpoint_tol_ev", lambda: None)
    runner.aggregate_seed_partials_subprocess({"name": "x"}, [])
    assert captured["endpoint_tol_ruling"] is None


def test_subprocess_main_passes_endpoint_tol_ruling_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The aggregate child hands the shipped ruling to
    :func:`aggregate_seed_partials`; a request file from an older build
    (no key) passes ``None`` — resolve-in-child, the behavior before the
    key existed."""
    import json as _json

    seen: dict[str, Any] = {}

    def fake_aggregate(*args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.clear()
        seen.update(kwargs)
        return {"stub": True}

    monkeypatch.setattr(runner, "aggregate_seed_partials", fake_aggregate)
    req = tmp_path / "req.json"
    out = tmp_path / "out.json"
    req.write_text(
        _json.dumps(
            {
                "mode": "aggregate",
                "config": {},
                "seed_results": [],
                "endpoint_tol_ruling": 0.08,
            }
        ),
        encoding="utf-8",
    )
    rc = runner._subprocess_main(["prog", str(req), str(out)])
    assert rc == 0
    assert seen["endpoint_tol_ruling"] == 0.08

    req.write_text(
        _json.dumps({"mode": "aggregate", "config": {}, "seed_results": []}),
        encoding="utf-8",
    )
    rc = runner._subprocess_main(["prog", str(req), str(out)])
    assert rc == 0
    assert seen["endpoint_tol_ruling"] is None


def test_aggregate_subprocess_grades_under_the_shipped_ruling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end through the real child: under an active ruling every
    persisted ``endpoint_agreement`` record carries the ruled tolerance —
    not the engine default a storeless child would otherwise stamp."""
    from precis.utils import trust_gate

    monkeypatch.setattr(trust_gate, "ruled_endpoint_tol_ev", lambda: 0.08)
    cfg = _yaml_dict(FANOUT)
    seed_results = [runner.run_seed_partial(cfg, seed, 0) for seed in (0, 1)]
    artifact = runner.aggregate_seed_partials_subprocess(cfg, seed_results)

    recs = [
        r
        for r in artifact["results_json"].get("trust") or []
        if r.get("check") == "endpoint_agreement"
    ]
    assert recs, "expected endpoint_agreement records in a 2-seed fan-out"
    assert all(r["evidence"]["tol_eV"] == 0.08 for r in recs)


def test_run_kinetics_missing_module_sets_kinetics_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployed engine that predates ``autocatpath.kinetics`` (the fleet's
    pinned floor, 0.13.0 — monkeypatched here since the test image itself
    bakes a newer engine that DOES carry the module) is feature-detected
    rather than treated as a bug: ``run_kinetics`` folds a `kinetics_error`
    onto ``results_json`` and never raises, so the aggregate this rides on
    still succeeds."""
    from autocatpath import __version__ as engine_version

    art = _cached_run(SMOKE)
    monkeypatch.setattr(runner, "_import_kinetics", lambda: None)
    runner.run_kinetics(art["config"], art)
    assert (
        art["results_json"]["kinetics_error"]
        == f"engine {engine_version} lacks kinetics"
    )
    assert "kinetics" not in art["results_json"]


def test_run_kinetics_success_folds_solve_result_onto_results_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A feature-detected engine (monkeypatched here — the fleet's pinned
    0.13.0 has no real ``kinetics`` module to exercise) has its ``solve()``
    result folded onto ``results_json["kinetics"]`` verbatim, keyed off the
    SAME ``nodes``/``edges``/``score.activity.span_eV`` the aggregate just
    produced."""
    from autocatpath.kinetics import reprice

    art = _cached_run(SMOKE)
    canned = {"tof": 4.2e-3, "product": "NO3", "drc": {"X_RC": {"NO->NO2": 0.9}}}
    calls: dict[str, Any] = {}

    class _FakeKinetics:
        @staticmethod
        def solve(
            cfg,
            nodes,
            edges,
            net,
            refs,
            *,
            span,
            mari,
            thermo_record,
            log,
            priced_pressures=None,
        ):
            calls["nodes"] = nodes
            calls["edges"] = edges
            calls["span"] = span
            calls["mari"] = mari
            calls["thermo_record"] = thermo_record
            calls["priced_pressures"] = priced_pressures
            return canned

    monkeypatch.setattr(runner, "_import_kinetics", lambda: _FakeKinetics)
    monkeypatch.setattr(_FakeKinetics, "reprice", staticmethod(reprice), raising=False)
    runner.run_kinetics(art["config"], art)

    assert art["results_json"]["kinetics"] == canned
    assert "kinetics_error" not in art["results_json"]
    assert calls["nodes"] == art["results_json"]["nodes"]
    assert calls["edges"] == art["results_json"]["edges"]
    assert calls["mari"] is None  # this flow runs no coverage scan
    assert calls["thermo_record"] == art["results_json"].get("thermo")
    assert calls["priced_pressures"] == runner._stored_node_pressures(
        art["results_json"]
    )


def _fake_reprice(nodes, _ledgers, refs, *_args):
    """Budget/exception fakes preserve refs without doing pressure physics."""
    return nodes, refs


def test_run_kinetics_solve_exception_sets_kinetics_error_never_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kinetics is a diagnostic bonus riding on a successful aggregate, never
    load-bearing for it: ANY exception the solve raises lands as
    ``kinetics_error`` — ``run_kinetics`` itself never raises."""
    art = _cached_run(SMOKE)

    class _FakeKinetics:
        reprice = staticmethod(_fake_reprice)

        @staticmethod
        def solve(*_a: Any, **_k: Any) -> dict:
            raise ValueError("no usable transitions")

    monkeypatch.setattr(runner, "_import_kinetics", lambda: _FakeKinetics)
    runner.run_kinetics(art["config"], art)  # must not raise

    assert art["results_json"]["kinetics_error"] == "no usable transitions"
    assert "kinetics" not in art["results_json"]


class _KinT:
    """Minimal stand-in for an engine ``Transition`` — the calibration only
    reads ``.a``/``.b`` for the state count."""

    def __init__(self, a: str, b: str) -> None:
        self.a, self.b = a, b


def _fake_kinetics(seen: dict[str, Any]) -> type:
    """A fake engine carrying the two seams the MC-budget calibration needs
    (``build_transitions`` + ``steady_state``) plus ``solve``.  ``seen``
    collects what ``solve`` actually ran with."""

    class _FakeKinetics:
        reprice = staticmethod(_fake_reprice)

        @staticmethod
        def build_transitions(g, edges, links, ledgers, refs, t, p, area, **_kw):
            return [
                _KinT("a", "b"),
                _KinT("b", "c"),
                _KinT("c", "d"),
                _KinT("d", "a"),
            ], []

        @staticmethod
        def site_area_A2(slab):
            return 1.0

        def steady_state(transitions, root, **_kw):
            return {"a": 1.0}, {"nullity": 1}

        @staticmethod
        def solve(
            cfg,
            nodes,
            edges,
            net,
            refs,
            *,
            span,
            mari,
            thermo_record,
            log,
            priced_pressures=None,
        ):
            seen["n_samples"] = cfg.kinetics.n_samples
            return {
                "tof": 1e-3,
                "sensitivity": {"tof": {"p5": 1e-4, "p95": 1e-2}},
                "warnings": [],
            }

    return _FakeKinetics


def test_run_kinetics_shrinks_mc_samples_to_fit_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr502251: a network whose projected Monte-Carlo cost would blow the
    wall-clock budget gets a calibrated smaller ``n_samples`` rather than a
    killed child — the reduced count AND the CI band it produced are recorded
    on the result."""
    art = _cached_run(SMOKE)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(runner, "_import_kinetics", lambda: _fake_kinetics(seen))
    # 4 transitions: per draw (2*4+1)*0.05 = 0.45 s; avail = 0.6*200 -
    # (1+8+8)*0.05 = 119.15 s -> cap 264, below the configured 500.
    monkeypatch.setattr(runner, "_steady_state_seconds", lambda *a, **k: 0.05)

    runner.run_kinetics(art["config"], art, budget_s=200)

    kin = art["results_json"]["kinetics"]
    used = seen["n_samples"]
    assert runner._MC_SAMPLE_FLOOR <= used < 500
    assert kin["mc_budget"]["n_samples"] == used
    assert kin["mc_budget"]["configured"] == 500
    assert kin["mc_budget"]["tof_ci"] == {"p5": 1e-4, "p95": 1e-2}
    assert any(f"reduced samples ({used} of 500, budget)" in w for w in kin["warnings"])


def test_run_kinetics_refuses_when_even_the_floor_busts_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Below the 100-sample floor the band is noise on a hopeless budget —
    refuse before solving instead of burning the ceiling."""
    art = _cached_run(SMOKE)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(runner, "_import_kinetics", lambda: _fake_kinetics(seen))
    monkeypatch.setattr(runner, "_steady_state_seconds", lambda *a, **k: 0.05)

    # avail = 0.6*50 - 0.85 = 29.15 s -> cap 64 < the 100-draw floor.
    runner.run_kinetics(art["config"], art, budget_s=50)

    err = art["results_json"]["kinetics_error"]
    assert "projected" in err and "refused" in err
    assert "n_samples" not in seen, "solve must not have run"
    assert "kinetics" not in art["results_json"]


def test_run_kinetics_keeps_configured_samples_when_they_fit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A budget with headroom leaves ``n_samples`` alone — no calibration
    marker, no warning, the configured 500 reaches the engine."""
    art = _cached_run(SMOKE)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(runner, "_import_kinetics", lambda: _fake_kinetics(seen))
    monkeypatch.setattr(runner, "_steady_state_seconds", lambda *a, **k: 0.05)

    runner.run_kinetics(art["config"], art, budget_s=900)

    assert seen["n_samples"] == 500
    kin = art["results_json"]["kinetics"]
    assert "mc_budget" not in kin
    assert not any("reduced samples" in w for w in kin["warnings"])


def test_run_kinetics_unbounded_budget_skips_calibration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``budget_s=0`` is the explicitly-unbounded path — no probe, no cap."""
    art = _cached_run(SMOKE)
    seen: dict[str, Any] = {}

    class _FakeKinetics:
        reprice = staticmethod(_fake_reprice)

        @staticmethod
        def build_transitions(*_a, **_kw):
            pytest.fail("calibration must not run without a budget")

        @staticmethod
        def solve(
            cfg,
            nodes,
            edges,
            net,
            refs,
            *,
            span,
            mari,
            thermo_record,
            log,
            priced_pressures=None,
        ):
            seen["n_samples"] = cfg.kinetics.n_samples
            return {"tof": 1e-3}

    monkeypatch.setattr(runner, "_import_kinetics", lambda: _FakeKinetics)
    runner.run_kinetics(art["config"], art, budget_s=0)

    assert seen["n_samples"] == 500


def test_kinetics_child_passes_the_budget_to_run_kinetics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The child's calibration needs the parent's ceiling — it travels in the
    request envelope."""
    seen: dict[str, Any] = {}

    def _fake_run_kinetics(
        config: dict, artifact: dict, *, budget_s: int | None = None
    ) -> None:
        seen["budget_s"] = budget_s

    monkeypatch.setattr(runner, "run_kinetics", _fake_run_kinetics)
    out = tmp_path / "out.json"
    runner._kinetics_child(
        {"mode": "kinetics", "config": {"name": "x"}, "budget_s": 120},
        str(out),
    )
    assert seen["budget_s"] == 120


def test_summarize_passes_through_che_electro_scalars() -> None:
    """`summarize()` (`_dispatch_common`, the seam
    `_dispatch_common.finish` unpacks straight onto the JOB's own meta) picks
    up catpath's CHE electrochemistry scalars from ``results_json`` verbatim
    — a null ``P_side`` ("insufficient data", the guarded-fork case) is
    skipped, not fabricated as 0.0, and the two diagnostics that stay in
    ``meta.results`` only (``span_target_at_Uopt``, ``T``) are never
    promoted onto the scalar summary / job meta."""
    from precis_pathway._dispatch_common import summarize

    art = _cached_run(SMOKE)
    art = {
        **art,
        "results_json": {
            **art["results_json"],
            "U_L": -0.9,
            "U_opt": -0.7,
            "span_at_UL": 1.3,
            "span_at_Uopt": 1.1,
            "span_target_at_Uopt": 1.05,
            "P_side": None,
            "T": 298.15,
            # The smoke run's toy NEB carries a fatal on-route
            # ``neb_convergence`` fail, which the trust gate (gr345341, next
            # test) would rightly turn into ``<key>_untrusted_value`` — this
            # test is about the pass-through SHAPE, so declare the barrier
            # available.
            "trust_summary": {"barrier": {"available": True}},
        },
    }
    out = summarize(art)
    assert out["U_L"] == -0.9
    assert out["U_opt"] == -0.7
    assert out["span_at_UL"] == 1.3
    assert out["span_at_Uopt"] == 1.1
    assert "P_side" not in out  # null -> skipped, not stamped as 0.0
    assert "span_target_at_Uopt" not in out  # diagnostic-only, stays in meta.results
    assert "T" not in out  # diagnostic-only, stays in meta.results


def test_summarize_gates_che_route_scalars_on_barrier_blockers() -> None:
    """gr345341 (pw341034: U_opt = -41.5 V off a collapsed 0 eV OH+H->H2O
    saddle). When the engine's trust summary says the route barrier is
    blocked, the four route scalars leave the ranked summary (stashed as
    ``<key>_untrusted_value``) and ``electro_note`` names the blockers;
    ``P_side`` keeps its own engine-side gate and passes through."""
    from precis_pathway._dispatch_common import summarize

    art = _cached_run(SMOKE)
    blocked = {
        "U_L": -0.105,
        "U_opt": -41.5,
        "span_at_UL": 2.0,
        "span_at_Uopt": 1.6,
        "P_side": 0.12,
        "trust_summary": {
            "barrier": {
                "available": False,
                "blocked_by": [
                    "OH+H->H2O#s0#multistart",
                    "OH+H->H2O#s0#saddle_verified",
                ],
            }
        },
    }
    out = summarize({**art, "results_json": {**art["results_json"], **blocked}})
    for k in ("U_L", "U_opt", "span_at_UL", "span_at_Uopt"):
        assert k not in out
    assert out["U_opt_untrusted_value"] == -41.5
    assert out["electro_trusted"] is False
    assert "OH+H->H2O#s0#multistart" in out["electro_note"]
    assert out["P_side"] == 0.12

    # engine verdict available -> trusted, values under their real keys
    ok = {**blocked, "trust_summary": {"barrier": {"available": True}}}
    out = summarize({**art, "results_json": {**art["results_json"], **ok}})
    assert out["U_opt"] == -41.5 and out["electro_trusted"] is True

    # no trust_summary (older engine): fall back to the structured records —
    # a fatal fail on a route step blocks, an off-route one does not
    trust: list[dict[str, str]] = [
        {
            "id": "NO@N->NO@O#wb",
            "step": "NO@N->NO@O",
            "check": "wrong_binder",
            "severity": "fatal",
            "verdict": "fail",
        },
    ]
    recs = {
        **blocked,
        "trust_summary": None,
        "route_steps": ["*->NO@N", "OH+H->H2O"],
        "trust": trust,
    }
    out = summarize({**art, "results_json": {**art["results_json"], **recs}})
    assert out["U_opt"] == -41.5 and out["electro_trusted"] is True
    trust.append(
        {
            "id": "OH+H->H2O#s0#multistart",
            "step": "OH+H->H2O",
            "check": "multistart",
            "severity": "fatal",
            "verdict": "fail",
        }
    )
    out = summarize({**art, "results_json": {**art["results_json"], **recs}})
    assert "U_opt" not in out
    assert out["electro_note"].endswith("OH+H->H2O#s0#multistart")


def test_summarize_stamps_a_non_null_p_side() -> None:
    from precis_pathway._dispatch_common import summarize

    art = _cached_run(SMOKE)
    art = {**art, "results_json": {**art["results_json"], "P_side": 0.12}}
    assert summarize(art)["P_side"] == 0.12


def test_selectivity_scalars_lifts_selectivity_margin_and_worst_product() -> None:
    """`_selectivity_scalars` (the piece `summarize` folds in) reads catpath
    >=0.6.0's engine scorecard (``results.score``) for the ranking margins,
    but still reads ``results.selectivity.most_competitive_side_product``
    for the naming context."""
    from precis_pathway._dispatch_common import _selectivity_scalars

    out = _selectivity_scalars(
        {
            "selectivity": {"most_competitive_side_product": "N2O*"},
            "score": {"selectivity": {"margin_eV": 0.35}},
        }
    )
    assert out["selectivity_margin"] == 0.35
    assert out["side_worst"] == "N2O*"


def test_selectivity_scalars_absent_margin_is_skipped_not_fabricated() -> None:
    """A `None`/missing ``score.selectivity.margin_eV`` never stamps a
    fabricated 0.0 — the key is simply absent, same convention as
    `summarize`'s null-``P_side`` handling."""
    from precis_pathway._dispatch_common import _selectivity_scalars

    out = _selectivity_scalars(
        {
            "selectivity": {"most_competitive_side_product": "N2O*"},
            "score": {"selectivity": {"margin_eV": None}},
        }
    )
    assert "selectivity_margin" not in out
    assert out["side_worst"] == "N2O*"


def test_selectivity_scalars_trap_margin_from_scorecard() -> None:
    """`score.trap.margin_eV` — best-route span minus the worst OFF-route
    state's escape climb; the worst state's name rides along as
    ``trap_worst``."""
    from precis_pathway._dispatch_common import _selectivity_scalars

    out = _selectivity_scalars({"score": {"trap": {"margin_eV": -0.7, "worst": "O*"}}})
    assert out["trap_margin"] == -0.7
    assert out["trap_worst"] == "O*"


def test_selectivity_scalars_no_off_route_states_is_absent_not_zero() -> None:
    """No off-route states -> ``score.trap.margin_eV`` is ``None`` — the
    key is absent, not a fabricated 0.0, and `trap_worst` is likewise
    absent (no state to name)."""
    from precis_pathway._dispatch_common import _selectivity_scalars

    out = _selectivity_scalars({"score": {"trap": {"margin_eV": None, "worst": None}}})
    assert "trap_margin" not in out
    assert "trap_worst" not in out


def test_selectivity_scalars_poison_margin_from_scorecard() -> None:
    """`score.poison.margin_eV` is the ranking scalar (worst screened
    species' mean ``delta_vs_substrate``); ``poison_verdicts`` still comes
    from ``results.poisons.species``, carrying every species' verdict
    string, not just the worst one's."""
    from precis_pathway._dispatch_common import _selectivity_scalars

    out = _selectivity_scalars(
        {
            "poisons": {
                "species": {
                    "CO": {
                        "e_ads": {},
                        "delta_vs_substrate": {"mean": -0.42},
                        "verdict": "blocks",
                    },
                    "H2O": {"delta_vs_substrate": {"mean": 0.3}, "verdict": "weak"},
                }
            },
            "score": {"poison": {"margin_eV": -0.42}},
        }
    )
    assert out["poison_margin"] == -0.42
    assert out["poison_verdicts"] == {"CO": "blocks", "H2O": "weak"}


def test_selectivity_scalars_no_score_yields_nothing() -> None:
    """An artifact off a pre-0.6.0 engine has no ``score`` section —
    `_selectivity_scalars` must return an empty dict, not raise, fabricate
    keys, or fall back to a hand-computed span-based measure."""
    from precis_pathway._dispatch_common import _selectivity_scalars

    assert _selectivity_scalars({"nodes": [], "edges": []}) == {}


def test_selectivity_scalars_lifts_score_context_strings() -> None:
    """The 0.6.0 scorecard's `limiting_factor` + `worst_problem` ride out as
    naming context alongside the numeric margins."""
    from precis_pathway._dispatch_common import _selectivity_scalars

    out = _selectivity_scalars(
        {
            "score": {
                "limiting_factor": "trap",
                "worst_problem": "NH3+O needs 2.45 eV to escape vs span 1.81 eV",
                "trap": {"margin_eV": -0.64},
            }
        }
    )
    assert out["limiting_factor"] == "trap"
    assert out["worst_problem"].startswith("NH3+O needs")
    assert out["trap_margin"] == -0.64
    # a malformed score section (non-string fields) lifts nothing
    assert _selectivity_scalars({"score": {"limiting_factor": 3}}) == {}


def test_kinetics_scalars_trusted_lifts_tof_log_tof_and_band() -> None:
    """A trusted solve (finite ``tof``, no disagreeing guard bracket) lifts
    the raw TOF, its log10, the Monte-Carlo 5-95 % band (also log10'd), and
    which transition carries the largest |X_RC| — the whole point of the
    log-space band is Pareto-friendliness (TOF spans decades)."""
    from precis_pathway._dispatch_common import _kinetics_scalars

    out = _kinetics_scalars(
        {
            "kinetics": {
                "tof": 1000.0,
                "sensitivity": {"tof": {"median": 1000.0, "p5": 100.0, "p95": 10000.0}},
                "drc": {"X_RC": {"NO->NO2": 0.1, "NO2->NO3": 0.95}},
            }
        }
    )
    assert out["kinetics_trusted"] is True
    assert out["tof"] == 1000.0
    assert out["log_tof"] == pytest.approx(3.0)
    assert out["log_tof_p5"] == pytest.approx(2.0)
    assert out["log_tof_p95"] == pytest.approx(4.0)
    assert out["drc_top"] == "NO2->NO3"


def test_kinetics_scalars_guard_bracket_disagreement_is_untrusted() -> None:
    """``tof_bracket.agree is False`` (excluded steps turn out load-bearing
    at their optimistic bound) marks the solve untrusted: the raw ``tof``
    still rides out (for display), but ``log_tof``/the band never do."""
    from precis_pathway._dispatch_common import _kinetics_scalars

    out = _kinetics_scalars({"kinetics": {"tof": 5.0, "tof_bracket": {"agree": False}}})
    assert out["kinetics_trusted"] is False
    assert out["tof"] == 5.0
    assert "log_tof" not in out
    assert "log_tof_p5" not in out
    assert out["kinetics_note"] == "guard bracket: excluded steps load-bearing"


def test_kinetics_scalars_non_finite_tof_is_untrusted_and_absent() -> None:
    """A non-finite (``nan``/``inf``) TOF is untrusted AND absent — never a
    fabricated raw value, unlike the guard-bracket case above."""
    from precis_pathway._dispatch_common import _kinetics_scalars

    out = _kinetics_scalars({"kinetics": {"tof": float("nan")}})
    assert out["kinetics_trusted"] is False
    assert "tof" not in out
    assert out["kinetics_note"] == "tof not finite"


def test_kinetics_scalars_non_positive_tof_is_untrusted() -> None:
    """A finite but non-positive TOF is a solver anomaly (a turnover
    frequency can be arbitrarily small but never zero/negative) — it must
    NOT read as a confidently-measured dead candidate at the log floor."""
    from precis_pathway._dispatch_common import _kinetics_scalars

    for bad in (0.0, -3.5):
        out = _kinetics_scalars(
            {
                "kinetics": {
                    "tof": bad,
                    "sensitivity": {"tof": {"p5": 1e-6, "p95": 1e-2}},
                }
            }
        )
        assert out["kinetics_trusted"] is False
        assert out["tof"] == bad  # raw value still surfaced for forensics
        assert "log_tof" not in out
        assert "log_tof_p5" not in out and "log_tof_p95" not in out
        assert out["kinetics_note"] == "tof non-positive (solver anomaly)"


def test_kinetics_scalars_bracket_agrees_stays_trusted() -> None:
    """``tof_bracket.agree is True`` (or the bracket simply absent) does not
    gate trust — only an explicit ``agree is False`` does."""
    from precis_pathway._dispatch_common import _kinetics_scalars

    out = _kinetics_scalars({"kinetics": {"tof": 2.0, "tof_bracket": {"agree": True}}})
    assert out["kinetics_trusted"] is True
    assert out["log_tof"] == pytest.approx(math.log10(2.0))


def test_kinetics_scalars_error_string_lifts_trust_false_and_note() -> None:
    """No `kinetics` dict but a `kinetics_error` string (the engine predates
    the module, or the solve blew up) -> `kinetics_trusted=False` + the
    error text as `kinetics_note`, no numeric keys at all."""
    from precis_pathway._dispatch_common import _kinetics_scalars

    out = _kinetics_scalars({"kinetics_error": "engine 0.13.0 lacks kinetics"})
    assert out == {
        "kinetics_trusted": False,
        "kinetics_note": "engine 0.13.0 lacks kinetics",
    }


def test_kinetics_scalars_neither_key_present_yields_nothing() -> None:
    """Kinetics was never attempted on this artifact (a pre-slice-A job, or
    one whose `run_kinetics` call never ran) -> no fabricated keys."""
    from precis_pathway._dispatch_common import _kinetics_scalars

    assert _kinetics_scalars({"nodes": {}, "edges": []}) == {}


def test_kinetics_scalars_lift_q_over_k_and_environment_basis() -> None:
    """Kinetics v2 slice 1: every solve's Q/K and environment basis ride
    along as scalars; a solve without them (older engine) gets neither."""
    from precis_pathway._dispatch_common import _kinetics_scalars

    out = _kinetics_scalars(
        {"kinetics": {"tof": 2.0, "q_over_k": 1e-31, "environment_basis": "ab" * 32}}
    )
    assert out["q_over_k"] == 1e-31
    assert out["environment_basis"] == "ab" * 32
    assert out["kinetics_trusted"] is True
    bare = _kinetics_scalars({"kinetics": {"tof": 2.0}})
    assert "q_over_k" not in bare and "environment_basis" not in bare


def test_kinetics_scalars_uncited_sticking_is_untrusted_with_the_gas_named() -> None:
    """D1: an environment-block solve whose sticking coefficient has no
    source keeps its raw tof but drops trust (no log_tof), the note naming
    every uncited gas."""
    from precis_pathway._dispatch_common import _kinetics_scalars

    out = _kinetics_scalars(
        {
            "kinetics": {
                "tof": 5.0,
                "warnings": [
                    "kinetics: no barrier carries a spread",
                    "sticking uncited: H2",
                    "sticking uncited: NO",
                ],
            }
        }
    )
    assert out["kinetics_trusted"] is False
    assert out["kinetics_note"] == "sticking uncited: H2; sticking uncited: NO"
    assert out["tof"] == 5.0 and "log_tof" not in out
    # the bracket guard still reads first (unchanged ordering)
    both = _kinetics_scalars(
        {
            "kinetics": {
                "tof": 5.0,
                "tof_bracket": {"agree": False},
                "warnings": ["sticking uncited: H2"],
            }
        }
    )
    assert both["kinetics_note"] == "guard bracket: excluded steps load-bearing"


def test_summarize_folds_in_kinetics_scalars() -> None:
    """End-to-end: `summarize()` (the seam `finish()` unpacks onto the JOB's
    own meta) picks up the kinetics scalars alongside barrier/span/CHE/
    selectivity, off a real computed artifact's `results_json`."""
    from precis_pathway._dispatch_common import summarize

    art = _cached_run(SMOKE)
    art = {
        **art,
        "results_json": {**art["results_json"], "kinetics": {"tof": 10.0}},
    }
    out = summarize(art)
    assert out["kinetics_trusted"] is True
    assert out["tof"] == 10.0
    assert out["log_tof"] == pytest.approx(1.0)


def test_aggregate_seed_partials_retry_skips_nothing_extra() -> None:
    """A retry that re-supplies the SAME partials (e.g. a re-run aggregate
    after a transient failure) is a pure function of its inputs — same
    partials in, same artifact out. (The "skip completed seeds" dedup
    itself lives one layer up, in quest.compute.dispatch_autocatpath's
    content-addressed todo tree — this just confirms the aggregate step
    has no hidden state to make that safe.)"""
    cfg = _yaml_dict(FANOUT)
    seed_results = [runner.run_seed_partial(cfg, seed, 0) for seed in (0, 1)]
    a1 = runner.aggregate_seed_partials(cfg, seed_results)
    a2 = runner.aggregate_seed_partials(cfg, seed_results)
    assert _json_eq(a1["results_json"], a2["results_json"])


def test_content_key_discriminates_config() -> None:
    base = {"name": "x", "mlip": {"backend": "emt"}}
    assert runner.content_key(base) != runner.content_key(
        {"name": "x", "mlip": {"backend": "mace"}}
    )
    assert runner.content_key(base) == runner.content_key(dict(base))


def test_content_key_discriminates_environment() -> None:
    """The effective config carries the environment block (engine >= 0.32
    writes it into to_dict), so two environments address two runs and a
    legacy config's key is untouched by the block's existence."""
    base = {"name": "x", "mlip": {"backend": "emt"}}
    env = {"T": 298.15, "gases": {"inputs": {"NO": 0.1, "H2": 1.0}, "outputs": "far"}}
    far = runner.effective_config({**base, "environment": env})
    other = runner.effective_config(
        {
            **base,
            "environment": {
                **env,
                "gases": {"inputs": {"NO": 0.1, "H2": 1.0}, "outputs": {"NH3": 1e-3}},
            },
        }
    )
    legacy = runner.effective_config(base)
    assert "environment" in far and "environment" not in legacy
    keys = {runner.content_key(c) for c in (far, other, legacy)}
    assert len(keys) == 3


def test_chem_safe_yaml_keeps_NO_a_string() -> None:
    # YAML 1.1 would coerce bare NO -> False; autocatpath's loader must not.
    art = _cached_run(SMOKE)
    assert art["config"]["substrate"] == "NO"


def test_network_topology_and_mermaid_no_compute() -> None:
    # The "argue before you compute" surface: build the network (rule-based, no
    # ML) and render it as text + mermaid.
    from precis_pathway.text_views import (
        graph_to_mermaid,
        topology_to_mermaid,
        topology_to_text,
    )

    topo = runner.network_topology(_yaml_dict(SMOKE))
    assert topo["states"] and topo["steps"]
    assert "NO3" in {s["name"] for s in topo["states"]}  # target intermediate present
    assert all("composition" in s for s in topo["states"])

    mer = topology_to_mermaid(topo)
    assert mer.startswith("flowchart LR") and "-->" in mer
    txt = topology_to_text(topo)
    assert "Intermediates" in txt and "Elementary steps" in txt

    # a computed run renders with energies + barriers
    gmer = graph_to_mermaid(_cached_run(SMOKE)["graph_json"])
    assert "Ea" in gmer and "eV" in gmer


def test_analysis_over_computed_graph() -> None:
    from precis.utils import reaction_graph as analysis

    art = _cached_run(BRANCH)
    g, res = art["graph_json"], art["results_json"]
    root, target = analysis.roots(g, res)
    assert root in {n["id"] for n in g["nodes"]}  # root is a real node, not the label

    rl = analysis.rate_limiting(g, root, target)
    assert rl and rl["ea"] is not None and "→" in rl["step"]

    span = analysis.energetic_span(g, root, target)
    path, cols = analysis.profile_positions(g, root, target)
    if any(c["kind"] == "ts" and c["value"] is None for c in cols):
        assert span is None
    else:
        assert span is not None and span >= 0.0

    ranked = analysis.barriers_ranked(g)
    eas = [r["ea"] for r in ranked]
    # highest barrier first; uncomputed (None/NaN) barriers trail. sorted() on
    # a list holding NaN has no defined order, so compare the finite prefix.
    finite = [e for e in eas if e is not None and not math.isnan(e)]
    assert eas[: len(finite)] == sorted(finite, reverse=True)

    assert path and cols[0]["kind"] == "state"
    assert any(c["kind"] == "ts" for c in cols)  # ≥1 barrier column on the path


def test_barriers_ranked_puts_nan_and_missing_barriers_last() -> None:
    from precis.utils import reaction_graph as analysis

    g = {
        "links": [
            {"source": "a", "target": "b", "barrier": 0.1},
            {"source": "b", "target": "c", "barrier": float("nan")},
            {"source": "c", "target": "d", "barrier": 0.9},
            {"source": "d", "target": "e"},
            {"source": "e", "target": "f", "barrier": 0.0},
        ]
    }
    eas = [r["ea"] for r in analysis.barriers_ranked(g)]
    assert eas[:3] == [0.9, 0.1, 0.0]
    assert eas[3] is None and eas[4] is None  # NaN normalised to None (gr460408)


def test_toon_views_and_aligned_compare() -> None:
    from precis.utils import reaction_graph as analysis
    from precis_pathway import toon_views

    a1 = _cached_run(BRANCH)
    meta = {
        "graph": a1["graph_json"],
        "results": a1["results_json"],
        "warnings": a1["warnings"],
    }
    assert toon_views.intermediates_toon(meta).startswith("{state")
    assert "Ea_eV" in toon_views.steps_toon(meta)
    ana = toon_views.analysis_text(meta)
    assert "rate-limiting" in ana and "barriers (descending)" in ana

    # aligned interleaved compare: two candidates sharing the branching network
    a2 = _cached_run(BRANCH.replace("element: Pd", "element: Pt"))

    def _cand(slug: str, art: PathwayArtifact, el: str) -> dict:
        g, res = art["graph_json"], art["results_json"]
        r, t = analysis.roots(g, res)
        return {"slug": slug, "lever": el, "graph": g, "root": r, "target": t}

    out = toon_views.compare_toon([_cand("pd", a1, "Pd"), _cand("pt", a2, "Pt")])
    assert "RATE" in out and "SPAN" in out
    assert "‡" in out  # aligned → barrier columns present (not the scalar fallback)
    assert "pd" in out and "pt" in out


def test_intermediates_and_steps_surface_structure_handles() -> None:
    # gripe 161576: `structure_refs` ({state -> structure ref_id}, written by
    # ingest.py) must round-trip into a drill-down handle an agent can hand
    # straight to get(kind='structure', id=..., view='atom').
    from precis_pathway import toon_views

    art = _cached_run(BRANCH)
    states = art["results_json"]["pathway"]
    assert len(states) >= 2

    meta_with_refs = {
        "graph": art["graph_json"],
        "results": art["results_json"],
        "warnings": art["warnings"],
        "structure_refs": {states[0]: 101, states[1]: 202},
    }
    inter = toon_views.intermediates_toon(meta_with_refs)
    assert "structure" in inter
    assert "st101" in inter and "st202" in inter
    assert "get(kind='structure'" in inter  # the drill-down hint

    steps = toon_views.steps_toon(meta_with_refs)
    assert "structures" in steps
    assert "st101" in steps or "st202" in steps
    assert "get(kind='structure'" in steps

    # no structure_refs at all (older pathway / preview-only run) — never errors,
    # column present but blank, no drill-down hint dangling with nothing to point at.
    meta_no_refs = {
        "graph": art["graph_json"],
        "results": art["results_json"],
        "warnings": art["warnings"],
    }
    inter_bare = toon_views.intermediates_toon(meta_no_refs)
    assert "structure" in inter_bare  # column header still present
    assert "get(kind='structure'" not in inter_bare
    assert "st101" not in inter_bare and "st202" not in inter_bare

    steps_bare = toon_views.steps_toon(meta_no_refs)
    assert "get(kind='structure'" not in steps_bare


def test_pathway_skill_discoverable() -> None:
    from precis.utils import skill_common

    skill_common.skills_map_cache_clear()  # re-scan so the bundled skill is seen
    body = skill_common.load_skills_map().get("precis-pathway-help", "")
    # The skill writes its example with double quotes (house style:
    # `view="compare"`), matching every other precis skill — assert that
    # form, not the single-quoted variant the test originally carried.
    assert body and 'view="compare"' in body and "rate-limiting" in body


# ─────────────────────────── slab input seam (pure) ─────────────────────


def _extxyz(atoms: Any) -> str:
    from ase.io import write as ase_write

    buf = io.StringIO()
    ase_write(buf, atoms, format="extxyz")
    return buf.getvalue()


class _Stop(Exception):
    pass


def _capture_run(monkeypatch: pytest.MonkeyPatch) -> dict:
    captured: dict = {}

    def _fake_run(cfg: Any, log: Any = None) -> Any:
        captured["prebuilt_slab"] = getattr(cfg, "_prebuilt_slab", None)
        raise _Stop  # short-circuit before any compute

    monkeypatch.setattr(runner, "run", _fake_run)
    return captured


_SLAB_CONFIG = {
    "substrate": "NO",
    "target": "NO2",
    "network": "oxidation",
    "slab": {"element": "Pd", "size": [2, 2, 3]},
}


def test_run_pathway_hydrates_and_threads_injected_slab(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from autocatpath.config import SlabConfig
    from autocatpath.structures import build_slab

    captured = _capture_run(monkeypatch)
    slab = build_slab(SlabConfig(element="Pd", size=(2, 2, 3)))
    with pytest.raises(_Stop):
        runner.run_pathway(_SLAB_CONFIG, slab_extxyz=_extxyz(slab))
    got = captured["prebuilt_slab"]
    assert got is not None
    assert len(got) == len(slab)
    assert got.get_chemical_formula() == slab.get_chemical_formula()


def test_run_pathway_without_slab_leaves_config_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _capture_run(monkeypatch)
    with pytest.raises(_Stop):
        runner.run_pathway(_SLAB_CONFIG)
    assert captured["prebuilt_slab"] is None  # label-built slab, as before


def test_injected_slab_does_not_leak_into_content_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Atoms travel on a runtime attr, never into to_dict/content_key —
    so two runs that differ only by slab bytes still key on the config."""
    from autocatpath.config import Config, SlabConfig
    from autocatpath.structures import build_slab

    cfg = Config.from_dict(_SLAB_CONFIG)
    key_before = runner.content_key(cfg.to_dict())
    cfg._prebuilt_slab = build_slab(SlabConfig(element="Pd", size=(2, 2, 3)))
    assert runner.content_key(cfg.to_dict()) == key_before


# ─────────────────────────── handler: needs the shared test DB ─────────────


def _handler(store: Store) -> PathwayHandler:
    """Construct the handler AND register it with the hub — `_register_with`
    is what stashes `self.hub` (dispatch does this on load; a bare
    `PathwayHandler(hub=...)` leaves `self.hub` unset)."""
    hub = Hub(store=store)
    h = PathwayHandler(hub=hub)
    h._register_with(hub)
    return h


def test_constructs_without_any_flag(store: Store) -> None:
    """`pathway` carries no private enable flag — constructing the handler
    no longer raises `InitError` for a missing env var. Pinned so the
    dark-ship gate cannot creep back: an operator who wants the kind off
    uses `PRECIS_KINDS_DISABLED`, the one general control.

    Note this only makes the *kind* reachable; it does not start compute.
    An autocatpath run still has to be minted deliberately as a job."""
    PathwayHandler(hub=Hub(store=store))


def test_handler_roundtrip(pathway_store: Store) -> None:
    h = _handler(pathway_store)
    slug = "bridge-smoke"

    put = h.put(id="bridge_smoke", text=SMOKE)
    assert f"created pathway '{slug}'" in put.body, put.body

    ref = pathway_store.get_ref(kind="pathway", id=slug)
    assert ref is not None and ref.meta["results"]["nodes"]
    assert ref.meta["backend_forced"] == "emt"
    blocks = pathway_store.chunks.list_chunks_for_ref(ref.id)
    assert blocks and blocks[0].text.startswith("# Methods")

    assert (
        "Relative energies and activation barriers"
        in h.get(id=slug, view="profile").body
    )
    assert "Ea=" in h.get(id=slug, view="network").body
    assert "substrate" in h.get(id=slug, view="config").body

    # regen cache-hit
    assert "unchanged (cache hit" in h.put(id="bridge_smoke", text=SMOKE).body

    h.delete(id=slug)
    assert pathway_store.get_ref(kind="pathway", id=slug) is None


def test_preview_no_compute(pathway_store: Store) -> None:
    h = _handler(pathway_store)
    slug = "preview-test"

    r = h.put(id="preview_test", text=SMOKE, mode="preview")
    assert "previewed" in r.body and "mermaid" in r.body, r.body

    ref = pathway_store.get_ref(kind="pathway", id=slug)
    assert ref is not None
    assert ref.meta["status"] == "preview"
    assert ref.meta["topology"]["steps"], "topology not stored"
    # views render on a preview (no results yet)
    assert "flowchart" in h.get(id=slug, view="mermaid").body
    assert "Intermediates" in h.get(id=slug, view="intermediates").body


def test_put_typo_mode_raises_and_mints_no_job(
    pathway_store: Store,
    register_autocatpath_explore: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr343054: `PathwayHandler.put` only branched on `mode == 'preview'`
    and never validated `mode=` against the KindSpec's declared set, so a
    typo'd mode (e.g. 'previw') fell through to the real run/dispatch path
    instead of raising. A route node is set here so the pre-fix behaviour
    would have minted a real `autocatpath_explore` compute job — proving
    the fix stops it before that dispatch, not just before the in-process
    EMT run."""
    from precis.errors import BadInput

    monkeypatch.setenv("PRECIS_AUTOCATPATH_ROUTE_NODE", "spruce")
    h = _handler(pathway_store)

    with pytest.raises(BadInput) as exc_info:
        h.put(id="typo_mode_test", text=SMOKE, mode="previw")
    assert exc_info.value.options == [
        "preview",
        "revalidate",
        "recompute_kinetics",
        "verify",
        "measure_modes",
        "export",
    ]

    assert pathway_store.get_ref(kind="pathway", id="typo-mode-test") is None
    with pathway_store.pool.connection() as c:
        rows = c.execute(
            "SELECT count(*) FROM refs WHERE kind='job' AND retired_at IS NULL"
        ).fetchone()
    assert rows is not None and rows[0] == 0, "typo'd mode must not mint a job"


def test_put_valid_modes_still_work(pathway_store: Store) -> None:
    """The two declared behaviours — omit mode= (run) and mode='preview'
    (cheap network build, no compute) — are unaffected by the new mode=
    validation."""
    h = _handler(pathway_store)

    r = h.put(id="valid_mode_run", text=SMOKE)
    assert "created pathway" in r.body, r.body

    r = h.put(id="valid_mode_preview", text=SMOKE, mode="preview")
    assert "previewed" in r.body, r.body


def test_get_unknown_view_raises_bad_input_naming_accepted_set(
    pathway_store: Store,
) -> None:
    """gr343054: an unknown `view=` (typo or stale doc) must never silently
    fall through to the default analysis/profile output — it must raise,
    naming the declared enum."""
    from precis.errors import BadInput

    h = _handler(pathway_store)
    h.put(id="unknown_view_test", text=SMOKE)

    with pytest.raises(BadInput) as exc_info:
        h.get(id="unknown-view-test", view="netwrok")
    accepted = exc_info.value.options
    assert accepted == list(PathwayHandler.spec.views)


def test_all_declared_views_dispatch(pathway_store: Store) -> None:
    """Every one of the 20 views the KindSpec declares must still pass
    through `get` (not itself get rejected as 'unknown') once the view=
    validation lands. kinetics-sweep (slice 4) was routed but undeclared,
    so get rejected it; manifest is kinetics v2 slice 10, tpd slice 9."""
    h = _handler(pathway_store)
    slug = "views-smoke"
    h.put(id="views_smoke", text=SMOKE)

    declared = PathwayHandler.spec.views
    assert len(declared) == 20
    assert {
        "kinetics-sweep",
        "kinetics-summary",
        "manifest",
        "tpd",
        "optimum",
        "objective",
    } <= set(declared)
    for view in declared:
        if view == "bundle-plan":
            # Needs a stored seed envelope; without one it refuses by name
            # (not as an unknown view) — the declared-and-routed contract.
            from precis.errors import BadInput

            with pytest.raises(BadInput, match="autocatpath_seed"):
                h.get(id=slug, view=view)
            continue
        resp = h.get(id=None if view == "kinetics-summary" else slug, view=view)
        assert resp.body, f"view={view!r} returned an empty body"


def test_compare_view(pathway_store: Store) -> None:
    h = _handler(pathway_store)

    h.put(id="cmp_pd", text=BRANCH)  # element Pd, branching (connected)
    h.put(id="cmp_pt", text=BRANCH.replace("element: Pd", "element: Pt"))
    h.put(id="cmp_cu", text=BRANCH.replace("element: Pd", "element: Cu"))

    out = h.get(id="cmp-pd", view="compare").body
    assert "RATE" in out and "SPAN" in out, out
    # gr553326: every candidate cell — not only the requested one — leads
    # with its own pw<id> handle next to the slug.
    for slug in ("cmp-pd", "cmp-pt", "cmp-cu"):
        ref = pathway_store.get_ref(kind="pathway", id=slug)
        assert ref is not None
        assert f"pw{ref.id} {slug}" in out, out


def test_compare_names_each_candidate_structure(pathway_store: Store) -> None:
    """gr592665: the compare table's `candidate` column resolves each row's
    ``meta.candidate_ref`` to the structure's `st<N>` handle + title — the
    dopant/site identity a bare slug never carried."""
    cand = pathway_store.insert_ref(
        kind="structure",
        slug="cmp-cand",
        title="Pd111-Ta-adatom-fcc-1",
        meta={},
    )
    pw_id = _store_synthetic_pathway(pathway_store, "cmp-cand-pd", element="Pd")
    pathway_store.update_ref(pw_id, meta_patch={"candidate_ref": str(cand.id)})
    _store_synthetic_pathway(pathway_store, "cmp-cand-pt", element="Pt")

    out = _handler(pathway_store).get(id="cmp-cand-pd", view="compare").body
    assert "candidate" in out
    assert f"st{cand.id} Pd111-Ta-adatom-fcc-1" in out


def test_every_read_leads_with_pw_handle_and_web_path(
    pathway_store: Store,
) -> None:
    """gr553326: a pathway slug led nowhere — no view printed the numeric
    ref id, so the ``/refs/pathway/<id>`` reader was unreachable short of
    ``extent='fisheye'``. Every read (the default card, every declared
    view, a ``~step`` read, the "still computing" status body) now leads
    with ``pw<id> · /refs/pathway/<id>`` — path only, no host."""
    h = _handler(pathway_store)
    slug = "handle-smoke"
    h.put(id="handle_smoke", text=SMOKE)
    ref = pathway_store.get_ref(kind="pathway", id=slug)
    assert ref is not None
    want = f"pw{ref.id} · /refs/pathway/{ref.id}"

    for view in (None, *PathwayHandler.spec.views):
        if view == "kinetics-summary":
            from precis.errors import BadInput

            with pytest.raises(BadInput, match="population view"):
                h.get(id=slug, view=view)
            assert "Kinetics summary:" in h.get(view=view).body
            continue
        if view == "bundle-plan":
            # Refuses without a stored seed envelope; nothing to lead with.
            from precis.errors import BadInput

            with pytest.raises(BadInput, match="autocatpath_seed"):
                h.get(id=slug, view=view)
            continue
        resp = h.get(id=slug, view=view)
        # config/mermaid are verbatim payloads — a leading line would
        # break YAML parse / mermaid paste, so their handle rides as a
        # payload-native comment instead (test below pins parseability).
        if view == "config":
            assert resp.body.rstrip().endswith(f"# {want}")
        elif view == "mermaid":
            assert resp.body.startswith("```mermaid\nflowchart")
            assert f"%% {want}" in resp.body
        else:
            assert resp.body.startswith(want + "\n"), (
                f"view={view!r}: {resp.body[:120]}"
            )

    links = ((ref.meta or {}).get("graph") or {}).get("links") or []
    assert links, "SMOKE produced no graph edges to step-read"
    edge = links[0]
    step = f"{edge['source']}→{edge['target']}"
    assert h.get(id=f"{slug}~{step}").body.startswith(want + "\n")

    computing = pathway_store.insert_ref(
        kind="pathway",
        slug="handle-computing",
        title="t",
        meta={"status": "computing", "content_key": "k"},
    )
    cbody = h.get(id="handle-computing").body
    assert cbody.startswith(f"pw{computing.id} · /refs/pathway/{computing.id}\n")
    assert "computing" in cbody


def test_config_and_mermaid_payloads_still_parse(pathway_store: Store) -> None:
    """gr553326 review: the leading ``pw<id> · …`` header broke the two
    verbatim payloads — ``view='config'`` is a raw YAML snapshot and
    ``view='mermaid'`` a fenced diagram meant to paste whole. The handle
    now rides as a payload-native comment: a trailing ``#`` line on the
    YAML (``yaml.safe_load`` still parses) and a ``%%`` line inside the
    mermaid fence (the body still opens on the diagram keyword)."""
    import yaml

    h = _handler(pathway_store)
    h.put(id="payload_cfg", text=SMOKE)
    ref = pathway_store.get_ref(kind="pathway", id="payload-cfg")
    assert ref is not None
    want = f"pw{ref.id} · /refs/pathway/{ref.id}"

    cfg = h.get(id="payload-cfg", view="config").body
    parsed = yaml.safe_load(cfg)
    assert isinstance(parsed, dict) and parsed["substrate"] == "NO"
    assert cfg.rstrip().endswith(f"# {want}")

    mmd = h.get(id="payload-cfg", view="mermaid").body
    assert mmd.startswith("```mermaid\nflowchart")
    assert mmd.endswith(f"%% {want}\n```")


# ── the potential lever: args={'U': x} (Phase 1 item 1 of
# docs/backlog/pathway-conditions-effects-report.md) ─────────────────────

#: A→B is a PCET supply bridge (B absorbed one reservoir H), B→C a chemical
#: step with a 0.8 eV barrier. At U = 0 the span is the B-state ladder plus
#: the barrier (1.3 eV); at U = −0.5 V the B/C states drop by 0.5 eV, so the
#: span falls to 0.8 eV while the barrier itself does not move.
_LEVER_GRAPH = {
    "nodes": [
        {"id": "A", "rel_energy": 0.0, "n_H": 0},
        {"id": "B", "rel_energy": 0.5, "n_H": 1},
        {"id": "C", "rel_energy": 0.2, "n_H": 1},
    ],
    "links": [
        {"source": "A", "target": "B", "kind": "supply", "delta_e": 0.5},
        {
            "source": "B",
            "target": "C",
            "kind": "reaction",
            "barrier": 0.8,
            "delta_e": -0.3,
        },
    ],
}

#: The results envelope `_LEVER_GRAPH` is read with. `analysis.roots` resolves
#: (root, target) from the topological `pathway` order and `target`;
#: `analysis_text`'s headline reads `models`/`n_samples`; `_compare`'s sibling
#: query keys on `substrate`/`target`. A real run carries a few dozen more keys
#: the potential-lever views never touch.
_LEVER_RESULTS: dict[str, Any] = {
    "substrate": "NO",
    "target": "C",
    "pathway": ["A", "B", "C"],
    "models": ["emt"],
    "n_samples": 1,
}


def _lever_meta() -> dict[str, Any]:
    """A pathway `meta` shaped like a stored run, with no run behind it —
    the views read only `graph`/`results`/`warnings`. Deep-copied so a test
    that re-levers in place can't leak into the next one."""
    return {
        "graph": copy.deepcopy(_LEVER_GRAPH),
        "results": dict(_LEVER_RESULTS),
        "warnings": [],
    }


def _store_synthetic_pathway(store: Store, slug: str, *, element: str) -> int:
    """Store a `ready` pathway ref with no EMT pipeline behind it (gr346717).

    `handler.get` resolves the ref and reads `refs.meta` and nothing else, so a
    synthetic `PathwayArtifact` pushed through the *real* `persist_result` is
    indistinguishable from a computed run for every view — at ~0s instead of
    the ~60s a `run_pathway_from_yaml` costs. `ingest=False`: there are no
    structures to ingest and the geometry-less warning would be noise."""
    artifact: PathwayArtifact = {
        "content_key": f"synthetic-{slug}",
        "autocatpath_version": "test",
        "config": {"slab": {"element": element}},
        "config_snapshot_yaml": "",
        "results_json": dict(_LEVER_RESULTS),
        "graph_json": copy.deepcopy(_LEVER_GRAPH),
        "methods_md": "synthetic fixture — no pipeline run",
        "structures_extxyz": {},
        "warnings": [],
    }
    with store.tx() as conn:
        ref = store.insert_ref(
            kind="pathway",
            slug=slug,
            title=pathway_title(artifact) or slug,
            meta={"status": "computing"},
            conn=conn,
        )
    persist_result(store, ref.id, artifact, pathway_slug=slug, ingest=False)
    return int(ref.id)


def test_persist_result_replaces_the_computing_placeholder_title(
    pathway_store: Store,
) -> None:
    """A dispatched run seeds `pathway <slug> (computing)` because no artifact
    exists yet; completion must replace it. It did not until 2026-09-30, so 697
    of prod's 701 pathway refs advertised themselves as still computing — 528
    of them `status: ready`. The fixture above cannot catch this: it seeds the
    *final* title, which is the in-process path's shape, not the job path's."""
    slug = "title-retitle-on-persist"
    artifact: PathwayArtifact = {
        "content_key": f"synthetic-{slug}",
        "autocatpath_version": "test",
        "config": {"slab": {"element": "Pd"}},
        "config_snapshot_yaml": "",
        "results_json": dict(_LEVER_RESULTS),
        "graph_json": copy.deepcopy(_LEVER_GRAPH),
        "methods_md": "synthetic fixture — no pipeline run",
        "structures_extxyz": {},
        "warnings": [],
    }
    with pathway_store.tx() as conn:
        ref = pathway_store.insert_ref(
            kind="pathway",
            slug=slug,
            title=f"pathway {slug} (computing)",
            meta={
                "status": "computing",
                "requested_seeds": [1, 7],
                "executed_seeds": [1],
            },
            conn=conn,
        )

    persist_result(pathway_store, ref.id, artifact, pathway_slug=slug, ingest=False)

    # By id, not `get_ref(kind='pathway', …)`: the kind is gated on the
    # `catalyst` extra, which the dev image does not install, so the
    # kind-resolving getter raises `unknown kind` here.
    after = pathway_store.fetch_refs_by_ids([ref.id])[ref.id]
    assert after.meta["status"] == "ready"
    assert after.meta["requested_seeds"] == [1, 7]
    assert after.meta["executed_seeds"] == [1]
    assert "(computing)" not in after.title
    assert after.title == pathway_title(artifact)


def test_analysis_at_potential_shifts_states_not_barriers() -> None:
    from precis.utils import reaction_graph as analysis

    assert analysis.has_potential_lever(_LEVER_GRAPH)
    assert not analysis.has_potential_lever({"nodes": [{"id": "A", "rel_energy": 0.0}]})

    g0 = analysis.at_potential(_LEVER_GRAPH, 0.0)
    assert [n["rel_energy"] for n in g0["nodes"]] == [0.0, 0.5, 0.2]
    assert analysis.energetic_span(g0, "A", "C") == pytest.approx(1.3)
    assert analysis.most_endergonic_step(g0, "A", "C") == {
        "step": "A→B",
        "delta_g": pytest.approx(0.5),
        "kind": "supply",
    }

    g = analysis.at_potential(_LEVER_GRAPH, -0.5)
    assert [n["rel_energy"] for n in g["nodes"]] == pytest.approx([0.0, 0.0, -0.3])
    # the supply (PCET) bridge's ΔE follows the endpoints' n_H difference; the
    # chemical step (equal n_H) keeps its ΔE and its barrier.
    by_step = {(e["source"], e["target"]): e for e in g["links"]}
    assert by_step[("A", "B")]["delta_e"] == pytest.approx(0.0)
    assert by_step[("B", "C")]["delta_e"] == pytest.approx(-0.3)
    assert by_step[("B", "C")]["barrier"] == 0.8
    assert analysis.energetic_span(g, "A", "C") == pytest.approx(0.8)
    assert analysis.rate_limiting(g, "A", "C") == analysis.rate_limiting(g0, "A", "C")
    # the input graph is untouched (a copy, never an in-place re-lever)
    assert _LEVER_GRAPH["nodes"][1]["rel_energy"] == 0.5


def test_toon_views_at_potential() -> None:
    from precis.utils import reaction_graph as analysis
    from precis_pathway import toon_views

    meta = _lever_meta()
    assert analysis.has_potential_lever(meta["graph"])
    plain = toon_views.analysis_text(meta)
    assert "V vs RHE" not in plain and "most endergonic" not in plain

    out = toon_views.analysis_text(meta, U=-0.3)
    assert "at U = -0.30 V vs RHE" in out
    assert "‡ barriers are U-independent" in out
    assert "energetic span (whole-path apparent barrier) at U = -0.30 V" in out
    assert "most endergonic route step at U:" in out

    g = meta["graph"]
    r, t = analysis.roots(g, meta["results"])
    stamped = {"slug": "pd", "lever": "Pd", "graph": g, "root": r, "target": t}
    legacy_graph = {
        "nodes": [{k: v for k, v in n.items() if k != "n_H"} for n in g["nodes"]],
        "links": g["links"],
    }
    legacy = {
        "slug": "old",
        "lever": "Pd",
        "graph": legacy_graph,
        "root": r,
        "target": t,
    }
    cmp_out = toon_views.compare_toon([stamped, legacy], U=0.4)
    assert "at U = +0.40 V vs RHE" in cmp_out and "ranked by SPAN at U" in cmp_out
    assert "shown unshifted: old" in cmp_out
    assert "pd" in cmp_out and "old" in cmp_out


def test_get_views_at_potential(pathway_store: Store) -> None:
    import json

    from precis.errors import BadInput

    h = _handler(pathway_store)
    _store_synthetic_pathway(pathway_store, "lever-pd", element="Pd")
    _store_synthetic_pathway(pathway_store, "lever-pt", element="Pt")

    ana = h.get(id="lever-pd", view="analysis", args={"U": -0.3}).body
    assert "at U = -0.30 V vs RHE" in ana and "most endergonic route step" in ana
    # the default view at a stated potential is the analysis at that potential
    assert h.get(id="lever-pd", args={"U": -0.3}).body == ana
    assert "V vs RHE" not in h.get(id="lever-pd", view="analysis").body

    prof = h.get(id="lever-pd", view="profile", args={"U": 0.5}).body
    # the graph-path profile folds n_H·eU into the state rows themselves
    # (B/C carry n_H=1 → +0.5 eV; A carries n_H=0 → unshifted) and stamps
    # the applied potential on its trailing line.
    assert "at U=0.5 V vs RHE" in prof
    assert "A: 0.0 ± ?" in prof and "B: 1.0 ± ?" in prof and "C: 0.7 ± ?" in prof

    cmp_out = h.get(id="lever-pd", view="compare", args={"U": 0.5}).body
    assert "ranked by SPAN at U" in cmp_out
    assert "lever-pd" in cmp_out and "lever-pt" in cmp_out

    for bad in (
        {"U": "x"},
        {"U": True},
        {"U": float("nan")},
        {"u": 0.1},
        {"U": 0.1, "T": 300},
    ):
        with pytest.raises(BadInput):
            h.get(id="lever-pd", view="analysis", args=bad)
    with pytest.raises(BadInput, match="does not apply"):
        h.get(id="lever-pd", view="steps", args={"U": 0.1})

    # a pre-CHE graph (no node carries n_H) refuses the lever instead of
    # silently shifting by zero.
    ref = pathway_store.get_ref(kind="pathway", id="lever-pd")
    assert ref is not None
    meta = dict(ref.meta)
    meta["graph"] = {
        **meta["graph"],
        "nodes": [
            {k: v for k, v in n.items() if k != "n_H"} for n in meta["graph"]["nodes"]
        ],
    }
    with pathway_store.pool.connection() as c:
        c.execute(
            "UPDATE refs SET meta = %s::jsonb WHERE ref_id = %s",
            (json.dumps(meta), ref.id),
        )
    with pytest.raises(BadInput, match="no n_H"):
        h.get(id="lever-pd", view="profile", args={"U": 0.5})
    # unlevered still fine
    assert "Relative energies" in h.get(id="lever-pd", view="profile").body


def test_native_structure_ingest(pathway_store: Store) -> None:
    h = _handler(pathway_store)
    slug = "ingest-test"

    h.put(id="ingest_test", text=SMOKE)
    ref = pathway_store.get_ref(kind="pathway", id=slug)
    assert ref is not None
    srefs = ref.meta.get("structure_refs") or {}
    assert srefs, "no structure refs ingested"
    assert set(srefs) <= set(ref.meta["results"]["pathway"])  # one per state

    sid = next(iter(srefs.values()))
    with pathway_store.pool.connection() as c:
        kind = c.execute(
            "SELECT kind FROM refs WHERE ref_id=%s AND retired_at IS NULL", (sid,)
        ).fetchone()
        natoms_row = c.execute(
            "SELECT count(*) FROM struct_atoms WHERE ref_id=%s AND retired_version IS NULL",
            (sid,),
        ).fetchone()
    assert natoms_row is not None
    natoms = natoms_row[0]
    assert kind and kind[0] == "structure"
    assert natoms > 0, "structure ref has no atoms"

    # linked back to the pathway
    links = pathway_store.links_for(ref.id, direction="out", relation="related-to")
    assert any(getattr(link, "dst_ref_id", None) == sid for link in links)


def _slab_artifact(content_key: str, dopant: str | None) -> PathwayArtifact:
    """A synthetic artifact whose ``structures_extxyz`` carry a 3x3x4 Pd
    slab — clean Pd36, or Pd35X1 with one atom swapped for ``dopant`` —
    under two states (bare slab + an adsorbate), like a real harvest."""
    from ase import Atom
    from autocatpath.config import SlabConfig
    from autocatpath.structures import build_slab

    bare = build_slab(SlabConfig(element="Pd", size=(3, 3, 4)))
    if dopant is not None:
        bare[0].symbol = dopant
    covered = bare.copy()
    top = float(covered.positions[:, 2].max())
    covered.append(Atom("N", position=(0.0, 0.0, top + 2.0)))
    covered.append(Atom("H", position=(0.9, 0.0, top + 2.0)))
    return {
        "content_key": content_key,
        "autocatpath_version": "test",
        "config": {"slab": {"element": "Pd"}},
        "config_snapshot_yaml": "",
        "results_json": dict(_LEVER_RESULTS),
        "graph_json": copy.deepcopy(_LEVER_GRAPH),
        "methods_md": "synthetic fixture — no pipeline run",
        "structures_extxyz": {"*": _extxyz(bare), "NH*": _extxyz(covered)},
        "warnings": [],
    }


def test_structure_ingest_disambiguates_same_key_different_slab(
    pathway_store: Store,
) -> None:
    """gr482121: ``runner.content_key`` is slab-blind by design, so same-config
    candidates on one engine version shared it — and the old
    ``pw-{key}-{state}`` ingest slug made each pathway's ``structure_save``
    overwrite the previous one's geometry in place (26 pathways on
    content_key 89507f6a ended pointing at the last writer's Pd35Sc1
    structures). The slug now also carries a fingerprint of the structure
    set: different slabs land on disjoint refs, and a re-ingest of
    identical geometry still replaces in place rather than duplicating."""
    key = "shared-content-key"
    clean = _slab_artifact(key, None)  # Pd36
    doped = _slab_artifact(key, "Sc")  # Pd35Sc1

    def _persist(
        slug: str, artifact: PathwayArtifact, ref_id: int | None = None
    ) -> tuple[int, dict[str, int]]:
        if ref_id is None:
            with pathway_store.tx() as conn:
                ref = pathway_store.insert_ref(
                    kind="pathway",
                    slug=slug,
                    title=f"pathway {slug} (computing)",
                    meta={"status": "computing"},
                    conn=conn,
                )
            ref_id = int(ref.id)
        persist_result(pathway_store, ref_id, artifact, pathway_slug=slug)
        meta = pathway_store.fetch_refs_by_ids([ref_id])[ref_id].meta
        return ref_id, dict(meta.get("structure_refs") or {})

    clean_id, clean_refs = _persist("pw-clean-pd36", clean)
    _doped_id, doped_refs = _persist("pw-doped-pd35sc1", doped)

    # Same content_key and the same state names — disjoint structure refs.
    assert set(clean_refs) == set(doped_refs) == {"*", "NH*"}
    assert not set(clean_refs.values()) & set(doped_refs.values())

    # Each ref holds its OWN slab's composition and names its own pathway —
    # the second persist must not have overwritten the first's geometry.
    for rid, want_composition, want_title in (
        (clean_refs["*"], {"Pd": 36}, "pw-clean-pd36"),
        (clean_refs["NH*"], {"Pd": 36, "N": 1, "H": 1}, "pw-clean-pd36"),
        (doped_refs["*"], {"Pd": 35, "Sc": 1}, "pw-doped-pd35sc1"),
        (doped_refs["NH*"], {"Pd": 35, "Sc": 1, "N": 1, "H": 1}, "pw-doped-pd35sc1"),
    ):
        sref = pathway_store.fetch_refs_by_ids([rid])[rid]
        assert sref.meta["composition"] == want_composition
        assert sref.title.startswith(want_title)
    with pathway_store.pool.connection() as c:
        sc_row = c.execute(
            "SELECT count(*) FROM struct_atoms WHERE ref_id = %s "
            "AND element = 'Sc' AND retired_version IS NULL",
            (clean_refs["*"],),
        ).fetchone()
        n_row = c.execute(
            "SELECT count(*) FROM refs WHERE kind = 'structure' AND retired_at IS NULL"
        ).fetchone()
    assert sc_row is not None and sc_row[0] == 0, (
        "clean pathway's bare-slab ref picked up dopant atoms"
    )

    # Re-ingesting the same geometry onto the same pathway replaces in
    # place: identical structure_refs, no new structure refs minted.
    _id2, clean_refs2 = _persist("pw-clean-pd36", clean, ref_id=clean_id)
    assert clean_refs2 == clean_refs
    with pathway_store.pool.connection() as c:
        n_row2 = c.execute(
            "SELECT count(*) FROM refs WHERE kind = 'structure' AND retired_at IS NULL"
        ).fetchone()
    assert n_row is not None and n_row2 is not None and n_row2[0] == n_row[0]


def test_put_dispatches_job_when_route_node_set(
    pathway_store: Store,
    register_autocatpath_explore: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured route node ⇒ mint an `autocatpath_explore` job parented on
    the pathway (compute lane, via `can_own_jobs`), not an inline run."""
    monkeypatch.setenv("PRECIS_AUTOCATPATH_ROUTE_NODE", "spruce")
    hub = Hub(store=pathway_store)
    h = _try(PathwayHandler, hub=hub)
    assert h is not None

    r = h.put(id="route_test", text=SMOKE)
    assert "dispatched autocatpath compute" in r.body and "spruce" in r.body, r.body

    ref = pathway_store.get_ref(kind="pathway", id="route-test")
    assert ref is not None
    assert ref.meta["status"] == "computing"
    assert ref.meta["route_node"] == "spruce"

    with pathway_store.pool.connection() as c:
        rows = c.execute(
            "SELECT ref_id, meta FROM refs WHERE kind='job' AND parent_id=%s "
            "AND retired_at IS NULL",
            (ref.id,),
        ).fetchall()
    assert rows, "no autocatpath_explore job minted"
    _job_id, jmeta = rows[0]
    assert jmeta["job_type"] == "autocatpath_explore"
    assert jmeta["executor"] == "ssh_node"
    assert jmeta["params"]["target_node"] == "spruce"


def test_put_route_node_env_list_pins_first_node(
    pathway_store: Store,
    register_autocatpath_explore: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The multi-node deploy renders the env as the comma-joined capability
    list; this single-job surface must pin the FIRST node — the raw CSV
    string would match no worker's ``PRECIS_NODE`` and wedge unclaimed."""
    monkeypatch.setenv("PRECIS_AUTOCATPATH_ROUTE_NODE", "spruce, cedar, poplar")
    hub = Hub(store=pathway_store)
    h = _try(PathwayHandler, hub=hub)
    assert h is not None

    h.put(id="route_list_test", text=SMOKE)
    ref = pathway_store.get_ref(kind="pathway", id="route-list-test")
    assert ref is not None
    assert ref.meta["route_node"] == "spruce"

    with pathway_store.pool.connection() as c:
        rows = c.execute(
            "SELECT meta FROM refs WHERE kind='job' AND parent_id=%s "
            "AND retired_at IS NULL",
            (ref.id,),
        ).fetchall()
    assert rows and rows[0][0]["params"]["target_node"] == "spruce"


def test_autocatpath_explore_dispatch_writes_back(pathway_store: Store) -> None:
    """The `autocatpath_explore` job dispatch (what ssh_node runs) computes +
    writes back onto the pathway ref."""
    slug = "dispatch-test"
    eff = runner.effective_config(_yaml_dict(SMOKE), force_backend="emt")
    with pathway_store.tx() as c:
        ref = pathway_store.insert_ref(
            kind="pathway",
            slug=slug,
            title="t",
            meta={"content_key": runner.content_key(eff), "status": "computing"},
            conn=c,
        )
        from precis.store.types import ChunkInsert

        pathway_store.chunks.insert_chunks(
            ref.id,
            [
                ChunkInsert(
                    ord=0, text="placeholder", meta={"chunk_kind": "pathway_body"}
                )
            ],
            conn=c,
        )
    ctx = _FakeCtx(
        store=pathway_store,
        params={
            "pathway_ref_id": ref.id,
            "config": _yaml_dict(SMOKE),
            "force_backend": "emt",
            "target_node": "spruce",
        },
    )
    pathway_job._dispatch(ctx, pathway_job.SPEC)

    assert ctx.failure is None, ctx.failure
    assert ctx.status == "succeeded"
    got = pathway_store.get_ref(kind="pathway", id=slug)
    assert got is not None
    assert got.meta["results"]["nodes"], "results not written back"
    assert got.meta["produced_by"] == "autocatpath_explore"
    assert got.meta["ran_on"] == "spruce"
    blocks = pathway_store.chunks.list_chunks_for_ref(got.id)
    assert blocks[0].text.startswith("# Methods")


# ─────────────────── §B-1 seed fan-out: seed / aggregate job dispatch ──────


def test_seed_job_dispatch_writes_partial_onto_its_own_meta(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `autocatpath_seed` job dispatch (what ssh_node runs — the gr180096
    wedge fix) runs ONE (model, seed) unit and stashes the partial for the
    sibling aggregate job to read.

    ``_dispatch`` now runs the compute OUT of the worker process (gr191351 —
    the in-worker MACE/CUDA deadlock). Here we route the subprocess variant to
    the in-process ``run_seed_partial`` so the shape assertions stay fast and
    deterministic without a real child spawn; the real subprocess boundary is
    covered by ``test_run_seed_partial_subprocess_*`` below."""
    from precis_pathway import seed_job

    monkeypatch.setattr(
        runner,
        "run_seed_partial_subprocess",
        lambda *a, **k: runner.run_seed_partial(
            *a,
            **{kk: vv for kk, vv in k.items() if kk not in {"timeout", "on_started"}},
        ),
    )

    ctx = _FakeCtx(
        store=pathway_store,
        params={
            "config": _yaml_dict(FANOUT),
            "force_backend": "emt",
            "seed": 1,
            "model_index": 0,
            "content_key": "deadbeef",
            "target_node": "spruce",
        },
    )
    seed_job._dispatch(ctx, seed_job.SPEC)

    assert ctx.failure is None, ctx.failure
    assert ctx.status == "succeeded"
    assert ctx.meta_updates["content_key"] == "deadbeef"
    assert ctx.meta_updates["seed"] == 1
    assert ctx.meta_updates["model_index"] == 0
    assert ctx.meta_updates["model"] == "emt"
    partial = ctx.meta_updates["partial"]
    assert isinstance(partial, dict) and partial["states"]
    # model_index==0 unit: relaxed per-state geometry rides the meta to the
    # aggregate (dropping it here was the fan-out geometry regression)
    assert ctx.meta_updates["structures"], "seed meta carries no geometry"
    assert any(kind == "job_summary" for kind, _text in ctx.chunks)


def test_seed_job_dispatch_sizes_timeout_from_wall_seconds(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_dispatch`` runs the compute out-of-process and bounds it at the job's
    declared ``resources.wall_seconds`` (gr191351) — the value that keeps a
    genuine MACE/CUDA hang from wedging the worker for the whole ssh_node lease.
    Passing no wall budget falls back to the subprocess default (unset)."""
    from precis_pathway import seed_job

    seen: dict[str, Any] = {}

    def _fake_sub(
        config: dict[str, Any],
        seed: int,
        model_index: int,
        *,
        force_backend: str | None = None,
        slab_extxyz: str | None = None,
        timeout: int = runner._DEFAULT_SEED_TIMEOUT_S,
        on_started: Any = None,
    ) -> dict[str, Any]:
        seen.update(
            seed=seed,
            model_index=model_index,
            timeout=timeout,
            force_backend=force_backend,
        )
        return {
            "seed": seed,
            "model": "emt",
            "model_index": model_index,
            "partial": {"states": {"s0": {}}},
            "lattice": {},
        }

    monkeypatch.setattr(runner, "run_seed_partial_subprocess", _fake_sub)

    ctx = _FakeCtx(
        store=pathway_store,
        params={
            "config": _yaml_dict(FANOUT),
            "force_backend": "emt",
            "seed": 2,
            "model_index": 0,
            "content_key": "k",
            "resources": {"wall_seconds": 1234},
        },
    )
    seed_job._dispatch(ctx, seed_job.SPEC)

    assert ctx.status == "succeeded", ctx.failure
    assert seen["seed"] == 2
    assert seen["force_backend"] == "emt"
    assert seen["timeout"] == 1234  # the declared wall budget, not the default


def test_seed_job_dispatch_child_killed_error_tags_infra_child_killed(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_dispatch`` catches ``runner.ChildKilledError`` specifically and
    passes ``open_tag="infra:child-killed"`` through to ``ctx.record_
    failure`` — the generic layer that stamps the tag before marking the
    job failed (parked-leaf-recovery, docs/backlog/parked-leaf-
    recovery.md), so the bubble's bounded infra-retry applies instead of
    an immediate content-class latch."""
    from precis_pathway import seed_job

    def _fake_sub(*a: Any, **k: Any) -> Any:
        raise runner.ChildKilledError(
            "autocatpath_seed subprocess failed (rc=-9, SIGKILL, …)",
            exit_code=-9,
            exit_signal="SIGKILL",
        )

    monkeypatch.setattr(runner, "run_seed_partial_subprocess", _fake_sub)

    ctx = _FakeCtx(
        store=pathway_store,
        params={
            "config": _yaml_dict(FANOUT),
            "seed": 0,
            "model_index": 0,
        },
    )
    seed_job._dispatch(ctx, seed_job.SPEC)

    assert ctx.status == "failed"
    assert ctx.open_tag == "infra:child-killed"
    assert ctx.failure_class == "infra"
    assert "rc=-9" in (ctx.failure or "")
    assert ctx.meta_updates["exit_code"] == -9
    assert ctx.meta_updates["exit_signal"] == "SIGKILL"


def test_seed_job_dispatch_generic_error_does_not_tag_infra_child_killed(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain (non-``ChildKilledError``) exception from the subprocess
    call — the pre-existing content-class path — leaves ``open_tag``
    unset, unchanged from before this feature."""
    from precis_pathway import seed_job

    def _fake_sub(*a: Any, **k: Any) -> Any:
        raise RuntimeError("autocatpath_seed compute error: bad backend")

    monkeypatch.setattr(runner, "run_seed_partial_subprocess", _fake_sub)

    ctx = _FakeCtx(
        store=pathway_store,
        params={
            "config": _yaml_dict(FANOUT),
            "seed": 0,
            "model_index": 0,
        },
    )
    seed_job._dispatch(ctx, seed_job.SPEC)

    assert ctx.status == "failed"
    assert ctx.open_tag is None
    assert ctx.failure_class is None


_BAD_PLACEMENT = (
    "ValueError: placement {'symbol': 'H', 'site': 'fcc', 'height': 1.1} puts "
    "H 1.10 A from Pd33 in the slab -- inside it, not on it"
)


def test_seed_job_dispatch_invalid_placement_is_classified_deterministic(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The candidate-geometry validation error (gr496915) is stamped
    ``invalid-geometry`` so the sweeper latches it final instead of retrying."""
    from precis_pathway import seed_job

    def _fake_sub(*a: Any, **k: Any) -> Any:
        raise ValueError(_BAD_PLACEMENT.removeprefix("ValueError: "))

    monkeypatch.setattr(runner, "run_seed_partial_subprocess", _fake_sub)
    ctx = _FakeCtx(
        store=pathway_store,
        params={"config": _yaml_dict(FANOUT), "seed": 0, "model_index": 0},
    )
    seed_job._dispatch(ctx, seed_job.SPEC)

    assert ctx.status == "failed"
    assert ctx.failure_class == seed_job.INVALID_GEOMETRY_CLASS
    assert "inside it, not on it" in (ctx.failure or "")


@pytest.mark.parametrize(
    "reason",
    [
        "autocatpath_seed: run failed: ValueError: something else entirely",
        "autocatpath_seed: run failed: CUDA out of memory",
        "autocatpath_seed: run failed: placement is fine",
    ],
)
def test_seed_job_geometry_class_is_narrow(reason: str) -> None:
    """Other errors, including other ValueErrors, stay unclassified."""
    from precis_pathway import seed_job

    assert seed_job._geometry_failure_class(reason) is None
    assert (
        seed_job._geometry_failure_class(_BAD_PLACEMENT)
        == seed_job.INVALID_GEOMETRY_CLASS
    )


def test_seed_job_poll_infra_failure_tags_infra_child_killed(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_poll`` reads ``status["infra"]`` (set by ``poll_seed_partial_
    detached`` on its no-envelope branch) and passes the same
    ``open_tag="infra:child-killed"`` through."""
    from precis_pathway import seed_job

    monkeypatch.setattr(
        runner,
        "poll_seed_partial_detached",
        lambda handle, **_kw: {
            "state": "failed",
            "error": "child process exited without writing result.json",
            "tail": "",
            "infra": True,
        },
    )

    ctx = _FakeCtx(
        store=pathway_store,
        params={"seed": 0, "model_index": 0},
    )
    terminal = seed_job._poll(ctx, {"pid": 1})

    assert terminal is True
    assert ctx.status == "failed"
    assert ctx.open_tag == "infra:child-killed"
    assert ctx.failure_class == "infra"
    assert ctx.meta_updates["compute_handle_released"] is True


def test_seed_job_poll_non_infra_failure_does_not_tag_infra_child_killed(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed poll WITHOUT the ``infra`` marker (e.g. the child's own
    in-band error envelope, ``ok=False``) leaves ``open_tag`` unset."""
    from precis_pathway import seed_job

    monkeypatch.setattr(
        runner,
        "poll_seed_partial_detached",
        lambda handle, **_kw: {
            "state": "failed",
            "error": "ValueError: bad backend",
            "tail": "",
        },
    )

    ctx = _FakeCtx(
        store=pathway_store,
        params={"seed": 0, "model_index": 0},
    )
    terminal = seed_job._poll(ctx, {"pid": 1})

    assert terminal is True
    assert ctx.status == "failed"
    assert ctx.open_tag is None
    assert ctx.failure_class is None


def test_seed_job_poll_done_persists_then_finalizes_scratch(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The done branch persists the result (inf-bearing evidence included —
    the batch-2 shape, docs/backlog/autocatpath-seed-child-killed-
    shredding.md) and only THEN reclaims the scratch dir via
    ``finalize_seed_partial_detached``."""
    from precis_pathway import seed_job

    done = {
        "state": "done",
        "result": {
            "model": "emt",
            "partial": {
                "states": {"N": {"evidence": {"min_dist_A": float("inf")}}},
                "warnings": [],
            },
        },
        "tail": "ok",
    }
    monkeypatch.setattr(
        runner, "poll_seed_partial_detached", lambda handle, **_kw: done
    )
    finalized: list[Any] = []
    monkeypatch.setattr(
        scratch,
        "finalize_seed_partial_detached",
        lambda handle, **_kw: finalized.append(handle),
    )
    monkeypatch.setattr(seed_job, "_job_stamped", lambda ctx: True)

    ctx = _FakeCtx(store=pathway_store, params={"seed": 3, "model_index": 1})
    handle = {"pid": 1, "dir": "/nonexistent-scratch"}
    terminal = seed_job._poll(ctx, handle)

    assert terminal is True
    assert ctx.status == "succeeded"
    partial = ctx.meta_updates["partial"]
    assert partial["states"]["N"]["evidence"]["min_dist_A"] == float("inf")
    assert finalized == [handle]


def test_seed_job_poll_done_persist_failure_keeps_scratch_for_retry(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A persist failure must propagate WITHOUT finalizing the scratch —
    the surviving envelope is what makes the next poll a retry instead of a
    false ``infra:child-killed`` terminalization."""
    from precis_pathway import seed_job

    monkeypatch.setattr(
        runner,
        "poll_seed_partial_detached",
        lambda handle, **_kw: {
            "state": "done",
            "result": {"model": "emt", "partial": {"states": {}, "warnings": []}},
            "tail": "",
        },
    )
    finalized: list[Any] = []
    monkeypatch.setattr(
        scratch,
        "finalize_seed_partial_detached",
        lambda handle, **_kw: finalized.append(handle),
    )
    monkeypatch.setattr(seed_job, "_job_stamped", lambda ctx: True)

    class _PersistBoom(_FakeCtx):
        def set_meta(self, **fields: Any) -> None:
            raise RuntimeError("persist failed")

    ctx = _PersistBoom(store=pathway_store, params={"seed": 0, "model_index": 0})
    with pytest.raises(RuntimeError, match="persist failed"):
        seed_job._poll(ctx, {"pid": 1, "dir": "/nonexistent-scratch"})
    assert finalized == []


def test_run_seed_partial_subprocess_end_to_end_emt() -> None:
    """The real out-of-process boundary: a fresh child runs one EMT seed and the
    parent parses back the JSON-serialisable partial. Proves the subprocess round
    -trip (the gr191351 isolation) actually works end-to-end, EMT standing in for
    the MACE backend that must not load in the worker process."""
    cfg = _yaml_dict(FANOUT)
    result = runner.run_seed_partial_subprocess(cfg, 0, 0, force_backend="emt")
    assert result["seed"] == 0
    assert result["model"] == "emt"
    assert result["partial"]["states"], "no states in the per-seed partial"


def test_run_seed_partial_subprocess_timeout_is_killed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that exceeds its wall budget is SIGKILLed by subprocess and surfaces
    as a clean RuntimeError — so the blocking ssh_node dispatch returns (failed)
    rather than wedging the worker pass for the lease horizon (gr191351)."""
    import subprocess

    def _fake_run(cmd: list[str], **kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd, float(kw.get("timeout") or 1))

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="wall budget"):
        runner.run_seed_partial_subprocess({}, 0, 0, timeout=1)


def test_run_seed_partial_subprocess_child_error_surfaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child that reports an in-band error envelope (rc 0, ok=False) raises a
    RuntimeError naming the error — the parent never mistakes it for success."""
    import json as _json
    import subprocess

    def _fake_run(cmd: list[str], **kw: Any) -> Any:
        out_path = cmd[-1]
        with open(out_path, "w", encoding="utf-8") as fh:
            _json.dump({"ok": False, "error": "ValueError: bad backend"}, fh)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="compute error.*bad backend"):
        runner.run_seed_partial_subprocess({}, 0, 0, timeout=10)


# ── ChildKilledError classification (parked-leaf-recovery,
#    docs/backlog/parked-leaf-recovery.md) ──────────────────────────


def test_run_seed_partial_subprocess_signal_death_raises_child_killed_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A negative returncode (killed by signal — SIGKILL/OOM) raises the
    dedicated :class:`~precis_pathway.runner.ChildKilledError`, not a bare
    ``RuntimeError`` — the generic layer (``seed_job._dispatch``) reads this
    to classify the failure as infra."""
    import subprocess

    def _fake_run(cmd: list[str], **kw: Any) -> Any:
        return subprocess.CompletedProcess(cmd, -9, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(runner.ChildKilledError, match="rc=-9, SIGKILL") as exc_info:
        runner.run_seed_partial_subprocess({}, 0, 0, timeout=10)
    assert exc_info.value.exit_code == -9
    assert exc_info.value.exit_signal == "SIGKILL"


def test_run_seed_partial_subprocess_no_result_file_raises_child_killed_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exit with rc=0 but no result envelope written is ALSO infra-class
    (the child died/was killed before it could write anything) even though
    the returncode itself isn't negative."""
    import subprocess

    def _fake_run(cmd: list[str], **kw: Any) -> Any:
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(runner.ChildKilledError, match="rc=0"):
        runner.run_seed_partial_subprocess({}, 0, 0, timeout=10)


def test_run_seed_partial_subprocess_positive_rc_with_envelope_stays_generic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A positive nonzero returncode WITH the result envelope present (an
    unhandled-but-non-fatal child exception that still exited normally) is
    NOT infra-classifiable — a bare ``RuntimeError``, unchanged from before
    this feature."""
    import json as _json
    import subprocess

    def _fake_run(cmd: list[str], **kw: Any) -> Any:
        out_path = cmd[-1]
        with open(out_path, "w", encoding="utf-8") as fh:
            _json.dump({"ok": True, "result": {}}, fh)
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="weird exit")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError) as exc_info:
        runner.run_seed_partial_subprocess({}, 0, 0, timeout=10)
    assert not isinstance(exc_info.value, runner.ChildKilledError)


# ────────── §H piece 4: detached submit/poll/kill (gr187627) ──────────
#
# Stub children (never real autocatpath) — ``_child_cmd`` is monkeypatched
# so these exercise the real Popen/poll/killpg plumbing without paying for
# an EMT run or depending on timing races against the actual compute.

_STUB_GATED_OK = """\
import json, os, sys, time
req_path, out_path = sys.argv[1], sys.argv[2]
with open(req_path, encoding="utf-8") as fh:
    req = json.load(fh)
go_path = os.path.join(os.path.dirname(out_path), "go")
while not os.path.exists(go_path):
    time.sleep(0.02)
result = {
    "seed": req["seed"],
    "model": "stub",
    "model_index": req["model_index"],
    "partial": {"states": {"s0": {}}, "warnings": []},
    "lattice": {},
}
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump({"ok": True, "result": result}, fh)
"""

_STUB_FAILS_LOUDLY = """\
import sys
sys.stderr.write("boom stub failure\\n")
sys.exit(3)
"""

# Same as _STUB_GATED_OK but prints to stdout first — exercises the success
# path's tail capture (gr193672-adjacent: the success branch used to discard
# the child's captured output entirely).
_STUB_GATED_OK_WITH_LOG = """\
import json, os, sys, time
req_path, out_path = sys.argv[1], sys.argv[2]
with open(req_path, encoding="utf-8") as fh:
    req = json.load(fh)
print("hello from stub stdout")
go_path = os.path.join(os.path.dirname(out_path), "go")
while not os.path.exists(go_path):
    time.sleep(0.02)
result = {
    "seed": req["seed"],
    "model": "stub",
    "model_index": req["model_index"],
    "partial": {"states": {"s0": {}}, "warnings": []},
    "lattice": {},
}
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump({"ok": True, "result": result}, fh)
"""

_STUB_SLEEPS = """\
import time
time.sleep(30)
"""

# Writes a deliberately-truncated result.json (bypassing the real child's
# atomic tmp+os.replace) then stays alive — exercises poll's OWN
# defense-in-depth for an unreadable file, independent of the atomic-write
# fix (which just makes this scenario rare, not impossible: a poll landing
# on ANY other transient read glitch must still get this right).
_STUB_TRUNCATED_THEN_SLEEPS = """\
import sys, time
out_path = sys.argv[2]
with open(out_path, "w", encoding="utf-8") as fh:
    fh.write('{"ok": true, "resul')
time.sleep(30)
"""


def _write_stub(tmp_path: Path, text: str, name: str = "stub.py") -> Path:
    script = tmp_path / name
    script.write_text(text, encoding="utf-8")
    return script


def _patch_child_cmd(monkeypatch: pytest.MonkeyPatch, script: Path) -> None:
    import sys

    monkeypatch.setattr(
        runner, "_child_cmd", lambda req, out: [sys.executable, str(script), req, out]
    )


def _poll_until_terminal(handle: DetachedHandle, *, timeout: float = 5.0) -> PollResult:
    import time

    status: PollResult = {"state": "running"}
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = runner.poll_seed_partial_detached(handle)
        if status["state"] != "running":
            return status
        time.sleep(0.02)
    return status  # pragma: no cover - only hit on a genuine test hang


def test_submit_seed_partial_detached_returns_handle_without_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``submit`` spawns the child detached and returns almost immediately —
    the whole point of the protocol is that the caller never waits on the
    run. The gated stub can't finish until the test releases it, so a fast
    return proves ``submit`` didn't block on completion."""
    import os
    import time

    script = _write_stub(tmp_path, _STUB_GATED_OK)
    _patch_child_cmd(monkeypatch, script)

    before = time.time()
    handle = runner.submit_seed_partial_detached({}, 7, 1, force_backend="emt")
    elapsed = time.time() - before

    assert elapsed < budget(2.0)  # never waits on the (gated, un-released) child
    assert {"pid", "pgid", "dir", "started_at"} <= set(handle)
    assert handle["pgid"] == handle["pid"]
    assert os.path.isdir(handle["dir"])
    assert os.path.exists(os.path.join(handle["dir"], "request.json"))

    # cleanup: release the gate so the child exits instead of leaking.
    open(os.path.join(handle["dir"], "go"), "w", encoding="utf-8").close()
    _poll_until_terminal(handle)


@pytest.mark.parametrize("identity_readable", [True, False])
def test_detached_submit_captures_identity_on_spawning_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, identity_readable: bool
) -> None:
    import subprocess

    launched: list[bool] = []

    def fake_popen(*_args: Any, **kwargs: Any) -> Any:
        assert kwargs["start_new_session"] is True
        launched.append(True)
        return SimpleNamespace(pid=4321)

    def proc_read(path: Path, *_args: Any, **_kwargs: Any) -> str:
        assert launched  # Identity belongs to the child just launched.
        if not identity_readable:
            raise PermissionError("proc is unavailable")
        if str(path) == "/proc/sys/kernel/random/boot_id":
            return "boot-identity\n"
        assert str(path) == "/proc/4321/stat"
        # Parenthesized comm includes both whitespace and a closing paren.
        return "4321 (seed ) worker) S " + "0 " * 18 + "987654 0 0"

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(Path, "read_text", proc_read)
    monkeypatch.setattr(runner, "_child_cmd", lambda *_args: ["fake-child"])
    handle = runner.submit_seed_partial_detached({}, 7, 1, work_dir=str(tmp_path))

    assert handle["pid"] == handle["pgid"] == 4321
    if identity_readable:
        assert handle["boot_id"] == "boot-identity"
        assert handle["start_time"] == 987654
    else:
        assert "boot_id" not in handle
        assert "start_time" not in handle


def test_poll_seed_partial_detached_running_then_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The happy path: running while gated, done (with the child's result)
    once released. The scratch dir SURVIVES "done" (a failed persist must be
    retryable — docs/backlog/autocatpath-seed-health.md), a
    re-poll is idempotent, and ``finalize_seed_partial_detached`` reclaims
    the dir once the caller has persisted."""
    import os

    script = _write_stub(tmp_path, _STUB_GATED_OK)
    _patch_child_cmd(monkeypatch, script)
    handle = runner.submit_seed_partial_detached({}, 7, 1)

    assert runner.poll_seed_partial_detached(handle) == {"state": "running"}

    open(os.path.join(handle["dir"], "go"), "w", encoding="utf-8").close()
    status = _poll_until_terminal(handle)

    assert status["state"] == "done"
    assert status["result"]["seed"] == 7
    assert status["result"]["model_index"] == 1
    assert status["result"]["partial"]["states"]
    assert status["tail"] == ""  # the stub prints nothing
    assert os.path.exists(handle["dir"])  # envelope kept for the persist
    # Re-poll (the persist-failed retry path): same terminal answer, even
    # with the child long exited and already reaped.
    assert runner.poll_seed_partial_detached(handle)["state"] == "done"
    runner.finalize_seed_partial_detached(handle)
    assert not os.path.exists(handle["dir"])
    runner.finalize_seed_partial_detached(handle)  # idempotent


def test_poll_seed_partial_detached_done_captures_stdout_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The success branch used to discard the child's stdout/stderr
    entirely (only the failure branches captured a tail) — now it grabs
    the scratch dir's log content BEFORE cleanup wipes it."""
    import os

    script = _write_stub(tmp_path, _STUB_GATED_OK_WITH_LOG)
    _patch_child_cmd(monkeypatch, script)
    handle = runner.submit_seed_partial_detached({}, 7, 1)

    assert runner.poll_seed_partial_detached(handle) == {"state": "running"}

    open(os.path.join(handle["dir"], "go"), "w", encoding="utf-8").close()
    status = _poll_until_terminal(handle)

    assert status["state"] == "done"
    assert "hello from stub stdout" in status["tail"]


def test_poll_seed_partial_detached_done_reaps_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BLOCKER regression: the succeeding-job path is the COMMON one, so a
    reap only on the crash branch leaks a ``<defunct>`` zombie per job the
    fan-out runs. After a "done" poll the pid must be genuinely gone — a
    same-process ``os.waitpid``/``os.kill`` probe on a lingering zombie
    would NOT raise, so a raise here is the proof it was actually reaped."""
    import os

    script = _write_stub(tmp_path, _STUB_GATED_OK)
    _patch_child_cmd(monkeypatch, script)
    handle = runner.submit_seed_partial_detached({}, 3, 0)
    open(os.path.join(handle["dir"], "go"), "w", encoding="utf-8").close()

    status = _poll_until_terminal(handle)
    assert status["state"] == "done"

    with pytest.raises(ChildProcessError):
        os.waitpid(handle["pid"], os.WNOHANG)
    with pytest.raises(ProcessLookupError):
        os.kill(handle["pid"], 0)


def test_poll_seed_partial_detached_unreadable_json_while_alive_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BLOCKER regression: an unreadable/truncated result.json while the
    child is STILL ALIVE must not terminalize the job — only a genuinely
    dead process with a broken file is an infra failure. Prevents a poll
    that lands mid-write from misclassifying a SUCCEEDING job as failed."""
    import os
    import time

    script = _write_stub(tmp_path, _STUB_TRUNCATED_THEN_SLEEPS)
    _patch_child_cmd(monkeypatch, script)
    handle = runner.submit_seed_partial_detached({}, 0, 0)

    out_path = os.path.join(handle["dir"], "result.json")
    deadline = time.time() + 5
    while time.time() < deadline and not os.path.exists(out_path):
        time.sleep(0.02)
    assert os.path.exists(out_path)  # the (truncated) file is there...

    status = runner.poll_seed_partial_detached(handle)

    assert status == {"state": "running"}  # ...but the child is alive, so
    assert os.path.exists(handle["dir"])  # not terminalized, not cleaned up

    runner.kill_seed_partial_detached(handle)  # cleanup


def test_poll_seed_partial_detached_failed_child_no_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child that exits non-zero without ever writing ``result.json``
    (rc != 0, no envelope) is folded into a failed state carrying the
    stderr tail — not polled forever. INFRA-class (parked-leaf-recovery,
    docs/backlog/parked-leaf-recovery.md): the compute never ran, so the
    state dict carries ``"infra": True`` — ``seed_job._poll`` reads this to
    stamp ``open_tag="infra:child-killed"`` on the job."""
    import os

    script = _write_stub(tmp_path, _STUB_FAILS_LOUDLY)
    _patch_child_cmd(monkeypatch, script)
    handle = runner.submit_seed_partial_detached({}, 0, 0)

    status = _poll_until_terminal(handle)

    assert status["state"] == "failed"
    assert "result.json" in status["error"]
    assert "boom stub failure" in status["tail"]
    assert status["infra"] is True
    assert not os.path.exists(handle["dir"])


def test_kill_seed_partial_detached_terminates_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``kill`` SIGKILLs the whole detached process group and removes the
    scratch dir — the ``ssh_node`` wall-clock deadline backstop."""
    import os
    import time

    script = _write_stub(tmp_path, _STUB_SLEEPS)
    _patch_child_cmd(monkeypatch, script)
    handle = runner.submit_seed_partial_detached({}, 0, 0)
    os.kill(handle["pid"], 0)  # still alive

    runner.kill_seed_partial_detached(handle)
    time.sleep(0.3)

    with pytest.raises(ProcessLookupError):
        os.kill(handle["pid"], 0)
    assert not os.path.exists(handle["dir"])


def test_subprocess_main_round_trips_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child entrypoint writes an ``ok`` envelope on success and an error
    envelope (never a bare crash) on failure — the contract the parent parses."""
    import json as _json

    monkeypatch.setattr(
        runner, "run_seed_partial", lambda *a, **k: {"seed": 3, "model": "emt"}
    )
    req = tmp_path / "req.json"
    out = tmp_path / "out.json"
    req.write_text(
        _json.dumps({"config": {}, "seed": 3, "model_index": 0}), encoding="utf-8"
    )
    rc = runner._subprocess_main(["prog", str(req), str(out)])
    assert rc == 0
    payload = _json.loads(out.read_text(encoding="utf-8"))
    assert payload["ok"] and payload["result"]["seed"] == 3

    def _boom(*a: Any, **k: Any) -> Any:
        raise ValueError("nope")

    monkeypatch.setattr(runner, "run_seed_partial", _boom)
    rc = runner._subprocess_main(["prog", str(req), str(out)])
    assert rc == 1
    payload = _json.loads(out.read_text(encoding="utf-8"))
    assert payload["ok"] is False and "nope" in payload["error"]


def test_seed_job_dispatch_malformed_params_fails_cleanly(
    pathway_store: Store,
) -> None:
    from precis_pathway import seed_job

    ctx = _FakeCtx(store=pathway_store, params={"config": {}})  # missing seed
    seed_job._dispatch(ctx, seed_job.SPEC)
    assert ctx.status == "failed"
    assert ctx.failure and "malformed params" in ctx.failure


# ─────── §H piece 4: autocatpath_seed's detached submit/poll/kill ─────────


@pytest.mark.parametrize("launch_fails", [False, True])
def test_seed_submit_records_requested_before_launch_and_executed_only_on_start(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch, launch_fails: bool
) -> None:
    from precis_pathway import seed_job

    ctx = _FakeCtx(
        store=pathway_store, params={"config": {}, "seed": 7, "model_index": 0}
    )
    handle = {"pid": 4321}

    def launch(*_args: Any, **_kwargs: Any) -> Any:
        assert ctx.meta_updates["requested_seeds"] == [7]
        assert ctx.meta_updates["executed_seeds"] == []
        if launch_fails:
            raise OSError("failed to spawn")
        return handle

    monkeypatch.setattr(runner, "submit_seed_partial_detached", launch)
    returned = seed_job._submit(ctx, seed_job.SPEC)

    assert returned is (None if launch_fails else handle)
    assert ctx.meta_updates["executed_seeds"] == ([] if launch_fails else [7])
    if not launch_fails:
        monkeypatch.setattr(
            runner,
            "poll_seed_partial_detached",
            lambda *_args, **_kwargs: {"state": "failed", "error": "compute failed"},
        )
        monkeypatch.setattr(seed_job, "_reap_scratch", lambda *_args, **_kwargs: None)
        assert seed_job._poll(ctx, handle) is True
        assert ctx.status == "failed"
        assert ctx.meta_updates["executed_seeds"] == [7]


def test_seed_submit_launch_failure_tags_infra_child_killed(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr692015: a detached launch that raises never started the compute —
    an infra failure, not a verdict on the task. ``_submit`` passes
    ``open_tag="infra:child-killed"`` (and ``failure_class="infra"``) so the
    bubble bounded-retries instead of latching ``child-failed:`` at once."""
    from precis_pathway import seed_job

    def launch(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("failed to spawn")

    monkeypatch.setattr(runner, "submit_seed_partial_detached", launch)
    ctx = _FakeCtx(
        store=pathway_store, params={"config": {}, "seed": 7, "model_index": 0}
    )

    assert seed_job._submit(ctx, seed_job.SPEC) is None

    assert ctx.status == "failed"
    assert "submit failed: failed to spawn" in (ctx.failure or "")
    assert ctx.open_tag == "infra:child-killed"
    assert ctx.failure_class == "infra"


def test_seed_requested_diagnostic_preserves_prior_execution(
    pathway_store: Store,
) -> None:
    from precis_pathway import seed_job

    ctx = _FakeCtx(store=pathway_store, params={"seed": 7})
    ctx.meta["executed_seeds"] = [7]
    seed_job._record_requested_seed(ctx, 7)
    assert ctx.meta_updates == {"requested_seeds": [7], "executed_seeds": [7]}


@pytest.mark.parametrize("job_meta_fails", [False, True])
def test_seed_submit_diagnostic_failure_never_discards_handle(
    monkeypatch: pytest.MonkeyPatch, job_meta_fails: bool
) -> None:
    from precis_pathway import seed_job

    failures: list[str] = []

    def fail_connection() -> Any:
        raise OSError("diagnostic database unavailable")

    def set_meta(**_fields: Any) -> None:
        if job_meta_fails:
            raise OSError("job diagnostics unavailable")

    ctx = SimpleNamespace(
        meta={
            "params": {"config": {}, "seed": 7, "model_index": 0, "pathway_ref_id": 1}
        },
        store=SimpleNamespace(pool=SimpleNamespace(connection=fail_connection)),
        set_meta=set_meta,
        append_chunk=lambda *_args: None,
        record_failure=failures.append,
    )
    handle = {"pid": 4321}
    monkeypatch.setattr(
        runner, "submit_seed_partial_detached", lambda *_a, **_k: handle
    )

    assert seed_job._submit(ctx, seed_job.SPEC) is handle
    assert failures == []


@pytest.mark.parametrize("kind", ["pathway", "todo"])
def test_seed_started_pathway_union_is_ordered_unique_and_kind_scoped(
    pathway_store: Store, kind: str
) -> None:
    from precis_pathway import seed_job

    with pathway_store.tx() as conn:
        ref = pathway_store.insert_ref(
            kind=kind,
            slug=f"seed-diagnostic-{kind}" if kind == "pathway" else None,
            title="seed diagnostics",
            meta={"executed_seeds": [], "requested_seeds": [9, 2], "unrelated": "keep"},
            conn=conn,
        )
    ctx = _FakeCtx(store=pathway_store, params={"pathway_ref_id": int(ref.id)})
    for seed in [9, 2, 9]:
        seed_job._record_started_seed(ctx, seed)
    meta = pathway_store.fetch_refs_by_ids([ref.id])[ref.id].meta
    assert meta["executed_seeds"] == ([2, 9] if kind == "pathway" else [])
    assert meta["requested_seeds"] == [9, 2]
    assert meta["unrelated"] == "keep"


def test_concurrent_seed_starts_union_pathway_executions(pathway_store: Store) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from precis_pathway import seed_job

    with pathway_store.tx() as conn:
        ref = pathway_store.insert_ref(
            kind="pathway",
            slug="concurrent-seed-diagnostics",
            title="concurrent seed diagnostics",
            meta={"executed_seeds": []},
            conn=conn,
        )
    barrier = threading.Barrier(4)

    def started(seed: int) -> None:
        ctx = _FakeCtx(store=pathway_store, params={"pathway_ref_id": int(ref.id)})
        barrier.wait(timeout=10)
        seed_job._record_started_seed(ctx, seed)
        assert ctx.meta_updates["executed_seeds"] == [seed]

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(started, [9, 2, 9, 3]))

    meta = pathway_store.fetch_refs_by_ids([ref.id])[ref.id].meta
    assert meta["executed_seeds"] == [2, 3, 9]


@pytest.mark.parametrize("outcome", ["done", "failed", "timeout", "launch-failed"])
def test_legacy_seed_records_spawn_evidence_even_when_compute_fails(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    import subprocess

    from precis_pathway import seed_job

    ctx = _FakeCtx(
        store=pathway_store, params={"config": {}, "seed": 7, "model_index": 0}
    )

    def run(cmd: list[str], **_kwargs: Any) -> Any:
        assert ctx.meta_updates == {"requested_seeds": [7], "executed_seeds": []}
        if outcome == "launch-failed":
            raise OSError("failed to spawn")
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(cmd, 1)
        if outcome == "failed":
            return subprocess.CompletedProcess(cmd, -9, stdout="", stderr="")
        Path(cmd[-1]).write_text(
            json.dumps({"ok": True, "result": {"model": "emt", "partial": {}}}),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(runner, "_child_cmd", lambda req, out: ["fake-child", req, out])
    seed_job._dispatch(ctx, seed_job.SPEC)

    assert ctx.meta_updates["executed_seeds"] == (
        [] if outcome == "launch-failed" else [7]
    )
    assert ctx.status == ("succeeded" if outcome == "done" else "failed")


def test_legacy_seed_callback_failure_preserves_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    def run(cmd: list[str], **_kwargs: Any) -> Any:
        Path(cmd[-1]).write_text(
            json.dumps({"ok": True, "result": {"seed": 7}}), encoding="utf-8"
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def failed_diagnostic() -> None:
        raise OSError("diagnostics unavailable")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(runner, "_child_cmd", lambda req, out: ["fake-child", req, out])
    result = runner.run_seed_partial_subprocess({}, 7, 0, on_started=failed_diagnostic)
    assert result["seed"] == 7


def test_seed_job_submit_returns_handle_and_does_not_set_status(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_submit`` hands back the launcher's handle untouched and — unlike
    ``_dispatch`` — must NOT drive STATUS: the row stays ``running`` (set by
    the claim) until a LATER pass's ``_poll`` sees it terminal."""
    from precis_pathway import seed_job

    handle_out = {"pid": 111, "pgid": 111, "dir": "/tmp/nope", "started_at": 1.0}
    monkeypatch.setattr(
        runner, "submit_seed_partial_detached", lambda *a, **k: dict(handle_out)
    )
    ctx = _FakeCtx(
        store=pathway_store,
        params={
            "config": _yaml_dict(FANOUT),
            "force_backend": "emt",
            "seed": 1,
            "model_index": 0,
            "content_key": "deadbeef",
        },
    )

    handle = seed_job._submit(ctx, seed_job.SPEC)

    assert handle == handle_out
    assert ctx.status is None
    assert ctx.failure is None
    assert any(kind == "job_event" for kind, _text in ctx.chunks)


def test_seed_job_submit_malformed_params_fails_cleanly(
    pathway_store: Store,
) -> None:
    """Mirrors ``_dispatch``'s malformed-params path exactly — ``ctx.
    record_failure`` and a ``None`` return (never a raised exception, since
    ``ssh_node._run_one`` doesn't wrap ``submit`` in a job_type-specific
    try/except)."""
    from precis_pathway import seed_job

    ctx = _FakeCtx(store=pathway_store, params={"config": {}})  # missing seed
    handle = seed_job._submit(ctx, seed_job.SPEC)
    assert handle is None
    assert ctx.status == "failed"
    assert ctx.failure and "malformed params" in ctx.failure


def test_seed_job_poll_running_returns_false(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis_pathway import seed_job

    monkeypatch.setattr(
        runner, "poll_seed_partial_detached", lambda handle, **_kw: {"state": "running"}
    )
    ctx = _FakeCtx(store=pathway_store, params={})
    terminal = seed_job._poll(ctx, {"pid": 1})
    assert terminal is False
    assert ctx.status is None
    assert "compute_handle_released" not in ctx.meta_updates


def test_seed_job_poll_done_malformed_params_releases_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis_pathway import seed_job

    updates: dict[str, Any] = {}
    failures: list[str] = []
    reaped: list[Any] = []
    ctx = SimpleNamespace(
        meta={"params": {"seed": "invalid", "model_index": 0}},
        set_meta=lambda **fields: updates.update(fields),
        record_failure=failures.append,
    )
    handle = {"pid": 4321}
    monkeypatch.setattr(
        runner,
        "poll_seed_partial_detached",
        lambda *_args, **_kwargs: {"state": "done", "result": {}},
    )
    monkeypatch.setattr(
        seed_job,
        "_reap_scratch",
        lambda _ctx, handle, **_kwargs: reaped.append(handle),
    )

    assert seed_job._poll(ctx, handle) is True
    assert updates["compute_handle_released"] is True
    assert len(failures) == 1 and "malformed params" in failures[0]
    assert reaped == [handle]


def test_seed_job_poll_done_sets_meta_and_succeeds(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On "done", ``_poll`` must produce the SAME ``meta`` shape
    ``_dispatch`` writes (content_key/seed/model_index/model/partial/
    lattice) so a caller reading ``meta.partial`` back can't tell which
    protocol ran the job."""
    from precis_pathway import seed_job

    result = {
        "seed": 1,
        "model": "emt",
        "model_index": 0,
        "partial": {"states": {"s0": {}}, "warnings": []},
        "lattice": {"emt": 3.9},
        "structures": {"s0": {"energy": -1.0, "extxyz": "1\nX 0 0 0\n"}},
        "bands": {
            "s0": [{"images_energy": [0.0, 0.8, 0.1], "n_images": 3, "barrier": 0.8}]
        },
        "ts": {
            "s0": {
                "ts_energy": 0.7,
                "ts_image": 1,
                "band_images": 3,
                "barrier": 0.8,
            }
        },
    }
    monkeypatch.setattr(
        runner,
        "poll_seed_partial_detached",
        lambda handle, **_kw: {"state": "done", "result": result},
    )
    ctx = _FakeCtx(
        store=pathway_store,
        params={
            "config": _yaml_dict(FANOUT),
            "seed": 1,
            "model_index": 0,
            "content_key": "deadbeef",
        },
    )

    terminal = seed_job._poll(ctx, {"pid": 1, "dir": "/tmp/nope"})

    assert terminal is True
    assert ctx.failure is None
    assert ctx.status == "succeeded"
    assert set(ctx.meta_updates) == {
        "compute_handle_released",
        "content_key",
        "seed",
        "model_index",
        "model",
        "partial",
        "lattice",
        "structures",
        "weights_sha256",
        "bands",
        "ts",
    }
    assert ctx.meta_updates["content_key"] == "deadbeef"
    assert ctx.meta_updates["compute_handle_released"] is True
    assert ctx.meta_updates["seed"] == 1
    assert ctx.meta_updates["model_index"] == 0
    assert ctx.meta_updates["model"] == "emt"
    assert ctx.meta_updates["partial"] == result["partial"]
    assert ctx.meta_updates["lattice"] == {"emt": 3.9}
    assert ctx.meta_updates["structures"] == result["structures"]
    assert ctx.meta_updates["bands"] == result["bands"]
    for profiles in ctx.meta_updates["bands"].values():
        assert all("images_energy" in p for p in profiles)
    assert ctx.meta_updates["ts"] == result["ts"]
    for stamp in ctx.meta_updates["ts"].values():
        assert set(stamp) == {"ts_energy", "ts_image", "band_images", "barrier"}
    assert any(kind == "job_summary" for kind, _text in ctx.chunks)
    assert not any(kind == "run_log" for kind, _text in ctx.chunks)  # no tail given


def test_seed_job_poll_done_appends_run_log_when_tail_present(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-empty ``tail`` on the "done" status becomes a ``run_log`` chunk,
    written BEFORE ``job_summary`` — the run's diagnostic breadcrumb, not
    just the terminal success line."""
    from precis_pathway import seed_job

    result = {
        "seed": 1,
        "model": "emt",
        "model_index": 0,
        "partial": {"states": {"s0": {}}, "warnings": []},
        "lattice": {},
    }
    monkeypatch.setattr(
        runner,
        "poll_seed_partial_detached",
        lambda handle, **_kw: {
            "state": "done",
            "result": result,
            "tail": "run output here",
        },
    )
    ctx = _FakeCtx(
        store=pathway_store,
        params={"config": _yaml_dict(FANOUT), "seed": 1, "model_index": 0},
    )

    terminal = seed_job._poll(ctx, {"pid": 1, "dir": "/tmp/nope"})

    assert terminal is True
    kinds = [kind for kind, _text in ctx.chunks]
    assert kinds.index("run_log") < kinds.index("job_summary")
    run_log_text = next(text for kind, text in ctx.chunks if kind == "run_log")
    assert "run output here" in run_log_text
    assert "seed=1, model#0" in run_log_text


def test_seed_job_poll_done_caps_run_log_at_4000_chars(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A huge tail is trimmed to its LAST 4000 chars — the most recent
    output is the diagnostically useful end, not the start."""
    from precis_pathway import seed_job

    result = {
        "seed": 0,
        "model": "emt",
        "model_index": 0,
        "partial": {"states": {}, "warnings": []},
        "lattice": {},
    }
    huge_tail = "x" * 3000 + "END_MARKER" + "y" * 4000
    monkeypatch.setattr(
        runner,
        "poll_seed_partial_detached",
        lambda handle, **_kw: {"state": "done", "result": result, "tail": huge_tail},
    )
    ctx = _FakeCtx(
        store=pathway_store,
        params={"config": _yaml_dict(FANOUT), "seed": 0, "model_index": 0},
    )

    seed_job._poll(ctx, {"pid": 1, "dir": "/tmp/nope"})

    run_log_text = next(text for kind, text in ctx.chunks if kind == "run_log")
    assert "END_MARKER" not in run_log_text  # trimmed off the LAST-4000 window
    assert run_log_text.endswith("y" * 4000)


def test_seed_job_poll_failed_records_failure(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis_pathway import seed_job

    monkeypatch.setattr(
        runner,
        "poll_seed_partial_detached",
        lambda handle, **_kw: {
            "state": "failed",
            "error": "boom",
            "tail": "stderr tail",
        },
    )
    ctx = _FakeCtx(
        store=pathway_store, params={"config": {}, "seed": 0, "model_index": 0}
    )

    terminal = seed_job._poll(ctx, {"pid": 1})

    assert terminal is True
    assert ctx.status == "failed"
    assert ctx.failure is not None
    assert "boom" in ctx.failure
    assert "stderr tail" in ctx.failure


def test_seed_job_kill_delegates_to_runner(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis_pathway import seed_job

    calls: list[Any] = []
    monkeypatch.setattr(
        scratch,
        "kill_seed_partial_detached",
        lambda handle, **_kw: calls.append(handle),
    )
    ctx = _FakeCtx(store=pathway_store, params={})

    seed_job._kill(ctx, {"pid": 1, "pgid": 1, "dir": "/tmp/nope"})

    assert calls == [{"pid": 1, "pgid": 1, "dir": "/tmp/nope"}]


_FANOUT_PARTIALS = Path(__file__).parent / "fixtures" / "fanout_seed_partials.json"
_SEED_PARTIALS: list[dict[str, Any]] | None = None


def _seed_partials() -> list[dict[str, Any]]:
    """The FANOUT seed units, baked (``tests/fixtures/fanout_seed_partials.json``)
    — ``run_seed_partial`` is deterministic (seeded rattle, EMT) and the
    aggregate-dispatch tests exercise the collect/merge/persist seam, not the
    seed compute. Baking them removes ~45 s of real EMT per xdist worker —
    the leg that pushed this test past the 300 s pytest-timeout and got its
    worker killed on a loaded VM (gr514388). The seed compute itself keeps
    real coverage in ``test_run_seed_partial_shape`` and
    ``test_seed_fanout_matches_monolith_run``. Deepcopy on the way out, same
    contract as ``_cached_run``."""
    global _SEED_PARTIALS
    if _SEED_PARTIALS is None:
        _SEED_PARTIALS = json.loads(_FANOUT_PARTIALS.read_text(encoding="utf-8"))[
            "seed_results"
        ]
    return copy.deepcopy(_SEED_PARTIALS)


def _seed_a_todo_tree(
    store: Store, cfg: dict, seeds: tuple[int, ...] = (0, 1)
) -> tuple[Any, int, list[dict[str, Any]]]:
    """Build a minimal (pathway ref + aggregate todo + N succeeded seed-todo
    -> seed-job children) tree, mirroring the shape
    ``quest.compute.dispatch_autocatpath`` mints — enough for
    ``aggregate_job._dispatch`` to walk. Returns ``(pathway_ref, agg_todo_id,
    seed_results)`` — the seed units also serve as the expected-merge input,
    so the caller never re-derives them."""
    from precis.store import Tag
    from precis.store.types import ChunkInsert

    eff = runner.effective_config(cfg, force_backend="emt")
    baked = {r["seed"]: r for r in _seed_partials()}
    seed_results: list[dict[str, Any]] = []
    with store.tx() as c:
        ref = store.insert_ref(
            kind="pathway",
            slug="aggregate-dispatch-test",
            title="t",
            meta={"content_key": runner.content_key(eff), "status": "computing"},
            conn=c,
        )
        store.chunks.insert_chunks(
            ref.id,
            [
                ChunkInsert(
                    ord=0, text="placeholder", meta={"chunk_kind": "pathway_body"}
                )
            ],
            conn=c,
        )
        agg_todo = store.insert_ref(
            kind="todo", slug=None, title="agg", meta={}, conn=c
        )
        for seed in seeds:
            result = baked[seed]
            seed_results.append(result)
            seed_todo = store.insert_ref(
                kind="todo",
                slug=None,
                title=f"seed {seed}",
                meta={},
                parent_id=agg_todo.id,
                conn=c,
            )
            job = store.insert_ref(
                kind="job",
                slug=None,
                title="seed job",
                meta={
                    "job_type": "autocatpath_seed",
                    "seed": seed,
                    "model_index": 0,
                    "model": result["model"],
                    "partial": result["partial"],
                    "lattice": result.get("lattice") or {},
                    # what seed_job._dispatch/_poll now stamp — the geometry's
                    # only route across the job boundary (2026-08-13 fix)
                    "structures": result.get("structures") or {},
                },
                parent_id=seed_todo.id,
                conn=c,
            )
            store.add_tag(
                job.id, Tag.closed("STATUS", "succeeded"), set_by="system", conn=c
            )
    return ref, int(agg_todo.id), seed_results


def test_aggregate_job_dispatch_combines_seed_partials_and_writes_pathway(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `autocatpath_aggregate` job dispatch (what the dispatch worker
    mints under T_agg once every seed todo is done — see
    ``quest.compute.dispatch_autocatpath``'s docstring) walks the seed-todo
    tree, combines the partials (pure numpy), and writes the SAME pathway
    contract `autocatpath_explore` used to write in one shot."""
    from precis_pathway import aggregate_job
    from precis_pathway import runner as runner_mod

    # gr514388: a real kinetics solve on this network wedges inside the
    # engine's ``_evolve`` BDF ``solve_ivp`` fallback — the same suspect path
    # ``run_kinetics_subprocess``'s docstring names — so under xdist
    # contention the 300 s pytest-timeout SIGKILLs the worker ("node down",
    # observed on unmodified main). Stub the fold exactly like the sibling
    # dispatch tests; the real solve and the bounded-child machinery keep
    # their coverage in the run_kinetics tests and
    # tests/test_pathway_kinetics_timeout.py.
    monkeypatch.setattr(
        runner_mod,
        "run_kinetics_subprocess",
        lambda config, artifact, **_kw: artifact["results_json"].__setitem__(
            "kinetics", {"tof": 4.2e-3}
        ),
    )

    cfg = _yaml_dict(FANOUT)
    ref, agg_todo_id, seed_results = _seed_a_todo_tree(pathway_store, cfg)

    ctx = _FakeCtx(
        store=pathway_store,
        params={
            "pathway_ref_id": ref.id,
            "pathway_slug": ref.slug,
            "config": cfg,
            "force_backend": "emt",
            "target_node": "spruce",
        },
    )
    ctx.meta["dispatched_from_todo"] = agg_todo_id
    aggregate_job._dispatch(ctx, aggregate_job.SPEC)

    assert ctx.failure is None, ctx.failure
    assert ctx.status == "succeeded"
    assert ctx.meta_updates["n_states"] > 0
    got = pathway_store.get_ref(kind="pathway", id=ref.slug)
    assert got is not None
    assert got.meta["results"]["nodes"], "results not written back"
    assert got.meta["produced_by"] == "autocatpath_aggregate"
    assert got.meta["ran_on"] == "spruce"
    assert got.meta["n_seed_partials"] == 2
    blocks = pathway_store.chunks.list_chunks_for_ref(got.id)
    assert blocks[0].text.startswith("# Methods")

    # per-state geometry survived the seed->aggregate job boundary and was
    # ingested as linked structure refs (the 2026-08-13 fan-out regression:
    # the glue dropped `structures`, so every pathway shipped geometry-less)
    assert got.meta["n_structures"] > 0
    struct_refs = got.meta.get("structure_refs") or {}
    assert struct_refs, "aggregate persisted no structure_refs"
    assert all(isinstance(v, int) for v in struct_refs.values())

    # matches the merge of the same partials. A full ``run_pathway`` monolith
    # used to sit here as the oracle (~7 s of real EMT on a quiet host — the
    # redundant leg that pushed this test past the 300 s pytest-timeout under
    # xdist contention, gr514388). The in-process merge is pure numpy and
    # proves the same thing transitively: fan-out == monolith byte-identity
    # is test_seed_fanout_matches_monolith_run's job.
    merged = runner.aggregate_seed_partials(cfg, seed_results, force_backend="emt")
    assert _json_eq(got.meta["results"]["nodes"], merged["results_json"]["nodes"])

    # slice A: kinetics runs right after the aggregate — stubbed here (see
    # the monkeypatch above) — yielding either a real solve (`kinetics`) or
    # a diagnostic note (`kinetics_error`, e.g. a deployed engine predating
    # the module, a solve that couldn't converge on this tiny fan-out
    # network, or the wall-clock ceiling firing); either way it never fails
    # the aggregate itself (`ctx.status == "succeeded"`, asserted above), and
    # exactly one of the two keys lands.
    r = got.meta["results"]
    assert ("kinetics" in r) != ("kinetics_error" in r)
    assert any(kind == "job_event" and "kinetics" in text for kind, text in ctx.chunks)


def test_aggregate_job_dispatch_folds_in_kinetics_when_engine_has_it(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A feature-detected engine (monkeypatched — the fleet's pinned 0.13.0
    has no real ``kinetics`` module) has ``run_kinetics``'s fold-in reach
    the persisted pathway's ``results.kinetics``, and the dispatch logs a
    ``job_event`` chunk naming the TOF."""
    from precis_pathway import aggregate_job
    from precis_pathway import runner as runner_mod

    canned = {"tof": 7.5e-2}
    # See the sibling missing-module test: the solve is out-of-process by
    # default now, so stub the in-process function AND take the documented
    # `…_SECONDS=0` hatch, or the child would ignore the stub entirely.
    monkeypatch.setenv(runner_mod._KINETICS_TIMEOUT_ENV, "0")
    monkeypatch.setattr(
        runner_mod,
        "run_kinetics",
        lambda config, artifact, **_kw: artifact["results_json"].__setitem__(
            "kinetics", canned
        ),
    )

    cfg = _yaml_dict(FANOUT)
    ref, agg_todo_id, _ = _seed_a_todo_tree(pathway_store, cfg)
    ctx = _FakeCtx(
        store=pathway_store,
        params={
            "pathway_ref_id": ref.id,
            "pathway_slug": ref.slug,
            "config": cfg,
            "force_backend": "emt",
        },
    )
    ctx.meta["dispatched_from_todo"] = agg_todo_id
    aggregate_job._dispatch(ctx, aggregate_job.SPEC)

    assert ctx.failure is None, ctx.failure
    assert ctx.status == "succeeded"
    got = pathway_store.get_ref(kind="pathway", id=ref.slug)
    assert got is not None
    assert got.meta["results"]["kinetics"] == canned
    assert any(kind == "job_event" and "7.500e-02" in text for kind, text in ctx.chunks)


def test_aggregate_job_dispatch_kinetics_missing_engine_module_never_fails(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deployed engine predating ``autocatpath.kinetics`` (monkeypatched
    here — the test image bakes a newer engine that DOES carry the module)
    surfaces a ``kinetics_error`` note and a ``kinetics skipped`` chunk;
    the aggregate itself still succeeds."""
    from precis_pathway import aggregate_job
    from precis_pathway import runner as runner_mod

    # The solve now runs in a child process by default, which a monkeypatched
    # `_import_kinetics` cannot reach. `…_SECONDS=0` is the documented escape
    # hatch back to in-process, and using it here keeps this test on the real
    # folding path instead of stubbing the call it is meant to exercise. The
    # bounded path has its own coverage in tests/test_pathway_kinetics_timeout.py.
    monkeypatch.setenv(runner_mod._KINETICS_TIMEOUT_ENV, "0")
    monkeypatch.setattr(runner_mod, "_import_kinetics", lambda: None)

    cfg = _yaml_dict(FANOUT)
    ref, agg_todo_id, _ = _seed_a_todo_tree(pathway_store, cfg)
    ctx = _FakeCtx(
        store=pathway_store,
        params={
            "pathway_ref_id": ref.id,
            "pathway_slug": ref.slug,
            "config": cfg,
            "force_backend": "emt",
        },
    )
    ctx.meta["dispatched_from_todo"] = agg_todo_id
    aggregate_job._dispatch(ctx, aggregate_job.SPEC)

    assert ctx.failure is None, ctx.failure
    assert ctx.status == "succeeded"
    got = pathway_store.get_ref(kind="pathway", id=ref.slug)
    assert got is not None
    assert "lacks kinetics" in got.meta["results"]["kinetics_error"]
    assert "kinetics" not in got.meta["results"]
    assert any(
        kind == "job_event" and "kinetics skipped" in text for kind, text in ctx.chunks
    )


def test_aggregate_job_dispatch_no_seed_partials_fails_cleanly(
    pathway_store: Store,
) -> None:
    """An aggregate job minted with no succeeded seed underneath it (a bad
    tree, or all seeds still failing) fails loud rather than writing a
    hollow pathway result."""
    from precis.store.types import ChunkInsert
    from precis_pathway import aggregate_job

    cfg = _yaml_dict(FANOUT)
    eff = runner.effective_config(cfg, force_backend="emt")
    with pathway_store.tx() as c:
        ref = pathway_store.insert_ref(
            kind="pathway",
            slug="empty-aggregate-test",
            title="t",
            meta={"content_key": runner.content_key(eff), "status": "computing"},
            conn=c,
        )
        pathway_store.chunks.insert_chunks(
            ref.id,
            [
                ChunkInsert(
                    ord=0, text="placeholder", meta={"chunk_kind": "pathway_body"}
                )
            ],
            conn=c,
        )
        agg_todo = pathway_store.insert_ref(
            kind="todo", slug=None, title="agg", meta={}, conn=c
        )

    ctx = _FakeCtx(
        store=pathway_store,
        params={"pathway_ref_id": ref.id, "config": cfg, "force_backend": "emt"},
    )
    ctx.meta["dispatched_from_todo"] = int(agg_todo.id)
    aggregate_job._dispatch(ctx, aggregate_job.SPEC)

    assert ctx.status == "failed"
    assert ctx.failure and "no succeeded seed partials" in ctx.failure


def test_aggregate_job_dispatch_requires_dispatched_from_todo(
    pathway_store: Store,
) -> None:
    """A misconfigured aggregate job (not minted under T_agg by the dispatch
    worker) fails loud instead of silently aggregating nothing."""
    from precis_pathway import aggregate_job

    ctx = _FakeCtx(
        store=pathway_store,
        params={"pathway_ref_id": 1, "config": _yaml_dict(FANOUT)},
    )
    aggregate_job._dispatch(ctx, aggregate_job.SPEC)
    assert ctx.status == "failed"
    assert ctx.failure and "dispatched_from_todo" in ctx.failure


def test_child_cmd_unbuffered_so_a_killed_child_still_has_its_log(
    tmp_path: Path,
) -> None:
    """A child killed mid-run must still leave its progress on disk.

    ``_subprocess_main`` reports progress with ``print()`` and both launch
    protocols redirect that stdout into a *file*, where Python block-buffers
    at ~8 KB. Without ``-u`` the buffer is discarded unflushed when the
    process is signalled — so a child that exits cleanly has a complete log
    while one killed by the wall-clock deadline, a worker restart, or a node
    reboot leaves an EMPTY ``stdout.log``, inverting the diagnostic exactly
    where it's needed. Prod carried 85 such failures, every one reporting
    nothing but its two import-time ``torch`` warnings (stderr is
    line-buffered, so only it survived).

    Pins the behaviour, not just the flag: the assertion is that output
    written *before* a kill is readable *after* it. Buffered, the file stays
    empty for the child's whole life and this times out.
    """
    import subprocess
    import sys
    import time

    assert "-u" in runner._child_cmd("req.json", "out.json")

    script = tmp_path / "chatty_child.py"
    script.write_text(
        "import time\nprint('progress: step 1')\ntime.sleep(60)\n", encoding="utf-8"
    )
    log_path = tmp_path / "stdout.log"
    with open(log_path, "wb") as out_fh:
        proc = subprocess.Popen(
            [sys.executable, "-u", str(script)],
            stdout=out_fh,
            start_new_session=True,
        )
    try:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not log_path.read_bytes():
            time.sleep(0.05)
        # Killed WITHOUT ever exiting cleanly — no atexit flush can help here.
        proc.kill()
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:  # pragma: no cover - defensive
            proc.kill()
    assert "progress: step 1" in log_path.read_text(encoding="utf-8")


def test_tail_logs_keeps_stderr_even_when_stdout_is_huge(tmp_path: Path) -> None:
    """The traceback must survive a large progress log.

    ``_tail_logs`` used to concatenate stderr+stdout and take one trailing
    window over the pair. That was indistinguishable from correct while
    stdout was always empty (the child ran buffered, so a killed run flushed
    nothing) — but once the child is unbuffered, hours of ``print()``
    progress push the stderr traceback clean out of the window, losing
    exactly the line that says why the run died. Budget is per stream.
    """
    (tmp_path / "stderr.log").write_text(
        "ValueError: the real reason it died\n", encoding="utf-8"
    )
    (tmp_path / "stdout.log").write_text("progress\n" * 5000, encoding="utf-8")

    tail = runner._tail_logs(str(tmp_path), limit=1000)

    assert "ValueError: the real reason it died" in tail
    assert "progress" in tail
    assert "stderr.log" in tail and "stdout.log" in tail


def test_tail_logs_gives_a_lone_stream_the_whole_budget(tmp_path: Path) -> None:
    """One empty stream must not cost the other half its window."""
    (tmp_path / "stderr.log").write_text("", encoding="utf-8")
    (tmp_path / "stdout.log").write_text("x" * 900, encoding="utf-8")

    tail = runner._tail_logs(str(tmp_path), limit=800)

    assert tail.count("x") == 800


def test_cleanup_detached_retains_failed_scratch_only_when_opted_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retention is opt-in: on by flag for failures, never for successes.

    Unconditional retention would turn a job type that fails ~100×/week into
    a ``/tmp``-filling failure mode on the compute node — one silent outage
    traded for another.
    """
    monkeypatch.delenv("PRECIS_PATHWAY_KEEP_FAILED_SCRATCH", raising=False)

    import tempfile

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    d = tmp_path / "autocatpath-seed-off_failed"
    d.mkdir()
    runner._cleanup_detached(str(d), failed=True)
    assert not d.exists(), "removed by default even on failure"

    monkeypatch.setenv("PRECIS_PATHWAY_KEEP_FAILED_SCRATCH", "1")

    d = tmp_path / "autocatpath-seed-on_failed"
    d.mkdir()
    runner._cleanup_detached(str(d), failed=True)
    assert d.exists(), "retained for forensics when opted in"

    d = tmp_path / "autocatpath-seed-on_succeeded"
    d.mkdir()
    runner._cleanup_detached(str(d), failed=False)
    assert not d.exists(), "a success is never retained — nothing to diagnose"


def test_bare_get_lists_pathways_with_real_slugs(pathway_store: Store) -> None:
    """Search is unsupported on this kind, so a bare get is the only way an
    agent finds a pathway it does not already hold a slug for. It used to
    raise, pointing at an example slug that never existed (2026-10-01)."""
    h = _handler(pathway_store)
    assert "no pathways yet" in h.get().body

    with pathway_store.tx() as conn:
        seeded = []
        for slug, title, status in (
            ("list-ready-a", "NO → NH3 on Pd", "ready"),
            ("list-failed-b", "pathway list-failed-b (failed)", "failed"),
        ):
            meta: dict[str, Any] = {"status": status}
            if status == "ready":
                meta |= {"tier": "neb", "span": 1.5867, "low_confidence": True}
            seeded.append(
                pathway_store.insert_ref(
                    kind="pathway",
                    slug=slug,
                    title=title,
                    meta=meta,
                    conn=conn,
                )
            )

    body = h.get().body
    assert body.startswith("2 pathways (")
    assert "1 ready" in body and "1 failed" in body
    assert (
        f"pw{seeded[0].id} | list-ready-a | NO → NH3 on Pd | - | ready | neb | "
        "1.59 (low confidence) |" in body
    )
    assert (
        "list-failed-b | pathway list-failed-b (failed) | - | failed | - | - |" in body
    )
    assert f"pw{seeded[1].id} | list-failed-b |" in body
    # The next-hint names a real slug, and a ready one: view='analysis' on a
    # failed or computing pathway is a dead end.
    hint = body.rsplit("next: ", 1)[1]
    assert "id='list-ready-a'" in hint


def test_bare_get_names_each_row_candidate(pathway_store: Store) -> None:
    """gr592665: the list's `candidate` column resolves each pathway's
    ``meta.candidate_ref`` stamp to the structure's handle + title — the
    dopant/site identity a bare slug never carried."""
    cand = pathway_store.insert_ref(
        kind="structure",
        slug="pd-ta-adatom",
        title="Pd111-Ta-adatom-fcc-1",
        meta={},
    )
    pathway_store.insert_ref(
        kind="pathway",
        slug="cand-run",
        title="NO → NH3 on Pd",
        meta={"status": "ready", "candidate_ref": str(cand.id)},
    )
    body = _handler(pathway_store).get().body
    assert f"st{cand.id} Pd111-Ta-adatom-fcc-1" in body
    assert "candidate |" in body


def test_get_resolves_a_bare_numeric_ref_id(pathway_store: Store) -> None:
    """gr489163: ``id='246367'`` raised "no pathway" while ``pw246367``
    resolved; the slug is tried first, then an all-digit id as a ref id."""
    from precis.errors import BadInput

    ref = pathway_store.insert_ref(
        kind="pathway",
        slug="numeric-id-pw",
        title="NO → NH3 on Pd",
        meta={"status": "ready", "config": {}},
    )
    h = _handler(pathway_store)
    by_slug = h.get(id="numeric-id-pw", view="config").body
    assert h.get(id=str(ref.id), view="config").body == by_slug
    assert h.get(id=ref.id, view="config").body == by_slug
    with pytest.raises(BadInput, match="no pathway"):
        h.get(id="999999999")


def test_bare_get_names_a_shared_title_once(pathway_store: Store) -> None:
    """Quest candidates all carry one reaction title; repeating it per row
    hid the columns that tell them apart (prod 2026-10-02: 20 rows of
    'NO → NH3 on Pd')."""
    with pathway_store.tx() as conn:
        for slug, tier, span in (
            ("same-a", "neb", 2.02),
            ("same-b", "screening", 0.87),
        ):
            pathway_store.insert_ref(
                kind="pathway",
                slug=slug,
                title="NO → NH3 on Pd",
                meta={"status": "ready", "tier": tier, "span": span},
                conn=conn,
            )
    body = _handler(pathway_store).get().body
    assert "most recently updated, all 'NO → NH3 on Pd':" in body
    assert "slug | candidate | status | tier | span eV | updated" in body
    assert "same-b | - | ready | screening | 0.87 |" in body
    assert body.count("NO → NH3 on Pd") == 1


_WARN_NOISE = (
    "/venv/mace.py:226: UserWarning: weights_only forced\n"
    "  torch.load(f=model_path)\n"
    "/venv/ase.py:432: DeprecationWarning: shape deprecated\n"
    "  a.shape = (-1,) + shape\n"
)


def _have_waitid() -> bool:
    import os
    import sys

    return sys.platform != "win32" and hasattr(os, "waitid")


_needs_waitid = pytest.mark.skipif(
    not _have_waitid(), reason="spawns a real child and uses os.waitid (POSIX/Linux)"
)


def _poll_dead_child(tmp_path: Path, code: str, stderr_text: str) -> PollResult:
    """Spawn a real child running ``code``, wait for it to die WITHOUT
    reaping it (so the poll's own reap records the status), then poll the
    envelope-less scratch dir."""
    import os
    import subprocess
    import sys

    (tmp_path / "stderr.log").write_text(stderr_text, encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-c", code])
    # getattr: waitid is POSIX-Linux only (the test container); mypy on macOS
    # doesn't know it.
    getattr(os, "waitid")(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)  # noqa: B009
    handle: DetachedHandle = {
        "pid": proc.pid,
        "pgid": proc.pid,
        "dir": str(tmp_path),
        "started_at": 0.0,
    }
    return runner.poll_seed_partial_detached(handle)


@_needs_waitid
def test_poll_no_envelope_records_signal_and_drops_warning_noise(
    tmp_path: Path,
) -> None:
    res = _poll_dead_child(
        tmp_path,
        "import os, signal; os.kill(os.getpid(), signal.SIGKILL)",
        _WARN_NOISE + "MemoryError: boom\n",
    )
    assert res["state"] == "failed" and res["infra"] is True
    assert res["exit_signal"] == "SIGKILL" and res["exit_code"] == -9
    assert "(exit_code=-9, exit_signal=SIGKILL)" in res["error"]
    assert res["stderr_tail"] == "MemoryError: boom"
    assert "UserWarning" in res["tail"]  # existing key unchanged


@_needs_waitid
def test_poll_no_envelope_records_sigterm(tmp_path: Path) -> None:
    """gr522921: an earlyoom SIGTERM kill reports the signal in the error
    text every time — the gripe's job record must name how the child died."""
    res = _poll_dead_child(
        tmp_path,
        "import os, signal; os.kill(os.getpid(), signal.SIGTERM)",
        "killed mid-run\n",
    )
    assert res["state"] == "failed" and res["infra"] is True
    assert res["exit_signal"] == "SIGTERM" and res["exit_code"] == -15
    assert "(exit_code=-15, exit_signal=SIGTERM)" in res["error"]


@_needs_waitid
def test_poll_no_envelope_records_nonzero_exit(tmp_path: Path) -> None:
    res = _poll_dead_child(tmp_path, "raise SystemExit(3)", "Traceback\nOops\n")
    assert res["exit_code"] == 3
    assert "exit_signal" not in res
    assert "(exit_code=3, exit_signal=none)" in res["error"]
    assert res["stderr_tail"] == "Traceback\nOops"


def test_poll_no_envelope_reports_unknown_exit_when_not_reaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr522921's shape: the child was reaped by init/a prior worker
    generation (``_exit_info`` has nothing) — the error text still names
    the fields as ``unknown`` instead of dropping them."""
    monkeypatch.setattr(runner, "_process_alive", lambda pid: False)
    monkeypatch.setattr(runner, "_exit_info", lambda pid: {})
    handle: DetachedHandle = {
        "pid": 424242,
        "pgid": 424242,
        "dir": str(tmp_path),
        "started_at": 0.0,
    }
    res = runner.poll_seed_partial_detached(handle)
    assert res["state"] == "failed" and res["infra"] is True
    assert "exit_code" not in res and "exit_signal" not in res
    assert "(exit_code=unknown, exit_signal=unknown)" in res["error"]


@_needs_waitid
def test_poll_no_envelope_warnings_only_stderr_gives_empty_stderr_tail(
    tmp_path: Path,
) -> None:
    res = _poll_dead_child(tmp_path, "raise SystemExit(1)", _WARN_NOISE)
    assert res["stderr_tail"] == ""
    assert res["exit_code"] == 1


@_needs_waitid
def test_poll_with_envelope_leaves_no_reaped_status(tmp_path: Path) -> None:
    import json

    runner._REAPED_STATUS.clear()
    (tmp_path / "result.json").write_text(
        json.dumps({"ok": False, "error": "x"}), encoding="utf-8"
    )
    res = _poll_dead_child(tmp_path, "raise SystemExit(0)", "")
    assert res["state"] == "failed" and "exit_code" not in res
    assert runner._REAPED_STATUS == {}


def test_reaped_status_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    runner._REAPED_STATUS.clear()
    monkeypatch.setattr(runner, "_REAPED_STATUS_CAP", 3)
    pids = iter(range(1000, 1010))
    monkeypatch.setattr(os, "waitpid", lambda p, f: (p, 0))
    for _ in range(10):
        runner._reap_zombie(next(pids))
    assert list(runner._REAPED_STATUS) == [1007, 1008, 1009]
    runner._REAPED_STATUS.clear()


def test_stderr_tail_keeps_only_last_forty_lines(tmp_path: Path) -> None:
    (tmp_path / "stderr.log").write_text(
        "".join(f"line {i}\n" for i in range(100)), encoding="utf-8"
    )
    lines = runner._stderr_tail(str(tmp_path)).splitlines()
    assert len(lines) == 40 and lines[-1] == "line 99"


def test_seed_job_poll_failure_reason_carries_exit_and_stderr(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner's no-envelope error text already spells out the exit
    fields; ``_poll`` passes it through verbatim and mirrors them onto
    job meta for the gripe filer's failure detail (gr522921)."""
    from precis_pathway import seed_job

    monkeypatch.setattr(
        runner,
        "poll_seed_partial_detached",
        lambda handle, **_kw: {
            "state": "failed",
            "error": (
                "child process exited without writing result.json "
                "(exit_code=-9, exit_signal=SIGKILL)"
            ),
            "tail": "",
            "stderr_tail": "MemoryError: boom",
            "exit_code": -9,
            "exit_signal": "SIGKILL",
            "infra": True,
        },
    )
    ctx = _FakeCtx(store=pathway_store, params={"seed": 0, "model_index": 0})
    assert seed_job._poll(ctx, {"pid": 1}) is True
    assert ctx.failure is not None
    assert "exit_code=-9, exit_signal=SIGKILL" in ctx.failure
    assert "MemoryError: boom" in ctx.failure
    assert ctx.meta_updates["exit_code"] == -9
    assert ctx.meta_updates["exit_signal"] == "SIGKILL"


def test_search_finds_pathways_by_text_and_handle(pathway_store: Store) -> None:
    """gr489581: search(kind='pathway') was Unsupported — now finds by
    slug/title/body text or via a linked structure/quest handle."""
    from precis.store.types import ChunkInsert

    ref = pathway_store.insert_ref(
        kind="pathway",
        slug="no-to-nh3-pd",
        title="NO → NH3 on Pd",
        meta={"status": "ready"},
    )
    pathway_store.chunks.insert_chunks(
        ref.id, [ChunkInsert(ord=0, text="nitrate reduction pathway")]
    )
    other = pathway_store.insert_ref(
        kind="structure", slug="se-x", title="slab", meta={}
    )
    pathway_store.add_link(
        src_ref_id=ref.id, dst_ref_id=other.id, relation="related-to"
    )
    h = _handler(pathway_store)
    by_text = h.search(q="nitrate").body
    assert "no-to-nh3-pd" in by_text
    # gr553326: a hit row carries the pw<id> handle beside the slug — the
    # slug alone never reached the numeric id /refs/pathway/<id> keys on.
    hit = next(l for l in by_text.splitlines() if "no-to-nh3-pd" in l)
    assert f"pw{ref.id}" in hit
    assert "no-to-nh3-pd" in h.search(q=f"st{other.id}").body
    assert "no pathways match" in h.search(q="zzzzz-nothing").body


def test_search_resolves_candidate_stamp_and_quest_handle(
    pathway_store: Store,
) -> None:
    """gr592660: a structure's pathways name it via ``meta.candidate_ref``
    (the quest-harvest stamp — no link row), so a bare ``st<N>`` handle
    returned "no pathways match" while ``view='pathways'`` listed them.
    A ``qu<N>`` handle resolves the same population
    ``view='kinetics-summary'`` counts."""
    cand = pathway_store.insert_ref(
        kind="structure", slug="se-cand", title="slab", meta={}
    )
    pathway_store.insert_ref(
        kind="pathway",
        slug="stamped-run",
        title="NO → NH3 on Pd",
        meta={"status": "ready", "candidate_ref": str(cand.id)},
    )
    # A structure → pathway related-to edge is a pivot too (related-to
    # is symmetric; it can sit on either side).
    linked = pathway_store.insert_ref(
        kind="pathway", slug="linked-run", title="x", meta={"status": "ready"}
    )
    pathway_store.add_link(
        src_ref_id=cand.id, dst_ref_id=linked.id, relation="related-to"
    )
    h = _handler(pathway_store)
    body = h.search(q=f"st{cand.id}").body
    assert "stamped-run" in body and "linked-run" in body
    assert "candidate of" in next(l for l in body.splitlines() if "stamped-run" in l)

    quest = pathway_store.insert_ref(
        kind="quest", slug=None, title="the striving", meta={}
    )
    server = pathway_store.insert_ref(
        kind="structure", slug="se-server", title="slab 2", meta={}
    )
    pathway_store.add_link(src_ref_id=server.id, dst_ref_id=quest.id, relation="serves")
    pathway_store.insert_ref(
        kind="pathway",
        slug="quest-run",
        title="y",
        meta={"status": "ready", "candidate_ref": str(server.id)},
    )
    direct = pathway_store.insert_ref(
        kind="pathway", slug="direct-serve", title="z", meta={"status": "ready"}
    )
    pathway_store.add_link(src_ref_id=direct.id, dst_ref_id=quest.id, relation="serves")
    body = h.search(q=f"qu{quest.id}").body
    # The serving structure's candidate, and the direct serves link.
    assert "quest-run" in body and "direct-serve" in body
    assert "stamped-run" not in body


def test_search_args_filters_and_bad_input(pathway_store: Store) -> None:
    """gr592660: ``args={'status','tier','engine','candidate'}`` filter the
    matches on stored meta; declaring them is what lets dispatch reject a
    bogus args= key naming the real ones (``ARGS_KEYS['search']``)."""
    from precis.errors import BadInput

    assert PathwayHandler.ARGS_KEYS["search"] == frozenset(
        {"candidate", "engine", "status", "tier"}
    )
    cand = pathway_store.insert_ref(
        kind="structure", slug="se-filter", title="slab", meta={}
    )
    pathway_store.insert_ref(
        kind="pathway",
        slug="alpha-run",
        title="t",
        meta={
            "status": "ready",
            "candidate_ref": str(cand.id),
            "tier": "screening",
            "autocatpath_version": "0.9.1",
        },
    )
    # No tier stamp — the _pathway_tier derivation kicks in off results.
    pathway_store.insert_ref(
        kind="pathway",
        slug="legacy-run",
        title="t",
        meta={"status": "failed", "results": {"screening": True}},
    )
    pathway_store.insert_ref(
        kind="pathway",
        slug="verify-run",
        title="t",
        meta={"status": "ready", "results": {"template": "coadsorbed"}},
    )
    # Every JSON-falsy spelling of results.neb_schedule reads as verify —
    # _pathway_tier's `not results.get("neb_schedule")`. An explicit null
    # regressed to 'neb' once: #> yields 'null'::jsonb, not SQL NULL.
    falsy_runs = []
    falsy_spellings: tuple[Any, ...] = (None, False, 0, "", [], {})
    for i, falsy in enumerate(falsy_spellings):
        slug = f"falsy-sched-{i}-run"
        falsy_runs.append(slug)
        pathway_store.insert_ref(
            kind="pathway",
            slug=slug,
            title="t",
            meta={
                "status": "ready",
                "results": {"template": "coadsorbed", "neb_schedule": falsy},
            },
        )
    # …while a best_first-pruned coadsorbed result stays 'neb'.
    pathway_store.insert_ref(
        kind="pathway",
        slug="pruned-run",
        title="t",
        meta={
            "status": "ready",
            "results": {
                "template": "coadsorbed",
                "neb_schedule": {"NO->N+O": "refined"},
            },
        },
    )
    pathway_store.insert_ref(
        kind="pathway",
        slug="neb-run",
        title="t",
        meta={"status": "ready", "autocatpath_version": "0.10.0"},
    )
    h = _handler(pathway_store)
    body = h.search(q="run", args={"status": "ready"}).body
    assert "alpha-run" in body and "neb-run" in body
    assert "legacy-run" not in body
    body = h.search(q="run", args={"tier": "screening"}).body
    assert "alpha-run" in body and "legacy-run" in body
    assert "neb-run" not in body
    body = h.search(q="run", args={"tier": "verify"}).body
    assert "verify-run" in body and "neb-run" not in body
    for slug in falsy_runs:
        assert slug in body, slug
    assert "pruned-run" not in body
    body = h.search(q="run", args={"tier": "neb"}).body
    assert "neb-run" in body and "pruned-run" in body
    assert all(slug not in body for slug in falsy_runs)
    # engine is a substring match on meta.autocatpath_version.
    assert "alpha-run" in h.search(q="run", args={"engine": "0.9"}).body
    assert "neb-run" not in h.search(q="run", args={"engine": "0.9"}).body
    # candidate takes the st<N> handle, a bare ref id or the slug.
    for key in (f"st{cand.id}", str(cand.id), "se-filter"):
        body = h.search(q="run", args={"candidate": key}).body
        assert "alpha-run" in body and "neb-run" not in body, key
    # A filter alone is a q-less browse.
    assert "alpha-run" in h.search(args={"status": "ready"}).body
    # Bad inputs refuse with the real vocabulary.
    with pytest.raises(BadInput):
        h.search(q="run", args={"tier": "bogus"})
    with pytest.raises(BadInput):
        h.search(q="run", args={"candidate": "no-such-structure"})
    with pytest.raises(BadInput):
        h.search()


def _stamp_trust(store: Store, slug: str, trust_payload: dict[str, Any]) -> None:
    """Merge a trust-records payload into a stored synthetic pathway's
    results — the fixture runs carry no trust records of their own."""
    import json

    ref = store.get_ref(kind="pathway", id=slug)
    assert ref is not None
    meta = dict(ref.meta)
    meta["results"] = {**meta["results"], **trust_payload}
    with store.pool.connection() as c:
        c.execute(
            "UPDATE refs SET meta = %s::jsonb WHERE ref_id = %s",
            (json.dumps(meta), ref.id),
        )


def _clean_trust() -> dict[str, Any]:
    return {
        "trust_schema": 2,
        "seeds": [0, 1],
        "trust": [
            {
                "check": "neb_convergence",
                "verdict": "pass",
                "severity": "fatal",
                "seed": 0,
                "step": "A->B",
                "evidence": {},
                "id": "c0",
            },
            {
                "check": "neb_convergence",
                "verdict": "pass",
                "severity": "fatal",
                "seed": 1,
                "step": "A->B",
                "evidence": {},
                "id": "c1",
            },
        ],
        "trust_summary": {"barrier": {"available": True, "blocked_by": []}},
    }


def _failing_trust() -> dict[str, Any]:
    return {
        "trust_schema": 2,
        "seeds": [0, 1],
        "trust": [
            {
                "check": "detachment",
                "verdict": "fail",
                "severity": "fatal",
                "seed": 0,
                "step": "A->B",
                "evidence": {"image": 3, "closest_A": 4.8},
                "id": "d0",
            },
            {
                "check": "neb_convergence",
                "verdict": "pass",
                "severity": "fatal",
                "seed": 1,
                "step": "A->B",
                "evidence": {},
                "id": "c1",
            },
        ],
        "trust_summary": {"barrier": {"available": False, "blocked_by": ["d0"]}},
    }


def test_compare_gate_column_and_filter(
    pathway_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr592278: every compare row carries the trust-gate verdict replayed
    per row like view='trust' (a tight rate-limiting spread used to read as
    `conf=ok` on gate-BLOCKED candidates), and args={'gate': ...} filters
    on it."""
    from precis.errors import BadInput
    from precis.quest import compute as compute_mod

    # the synthetic fixture stamps engine "test"; pin the version floor
    # there so a stamped row is judged on its records, not fixture provenance
    monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "test")

    h = _handler(pathway_store)
    _store_synthetic_pathway(pathway_store, "gate-pd", element="Pd")
    _store_synthetic_pathway(pathway_store, "gate-pt", element="Pt")

    out = h.get(id="gate-pd", view="compare").body
    assert "{cand\tcandidate\tgate" in out  # schema carries the column
    assert "n/a (pre-trust-schema)" in out  # synthetic runs: no trust records
    assert "NOT the trust gate" in out  # conf footnote

    # gate applies to view='compare' only; values are pass|blocked
    with pytest.raises(BadInput, match="view='compare' only"):
        h.get(id="gate-pd", view="analysis", args={"gate": "pass"})
    with pytest.raises(BadInput, match="gate is 'pass' or 'blocked'"):
        h.get(id="gate-pd", view="compare", args={"gate": "yes"})

    # filtering rows that are all n/a: an honest empty, with the tally
    msg = h.get(id="gate-pd", view="compare", args={"gate": "pass"}).body
    assert "no pathways with gate='pass'" in msg
    assert "2 compared" in msg

    # one clean 2-seed run (stored summary available) and one with an
    # on-route detachment fatal
    _stamp_trust(pathway_store, "gate-pd", _clean_trust())
    _stamp_trust(pathway_store, "gate-pt", _failing_trust())

    out = h.get(id="gate-pd", view="compare").body
    assert "pass" in out and "blocked (detachment)" in out
    # td625117 review: the credit anchor rides each row — the passing row
    # names its gates + seeds, the blocked row its no-credit reason
    assert "{cand\tcandidate\tgate\tanchor" in out
    assert "seeds [0, 1]" in out
    assert "no credit (detachment)" in out

    keep = h.get(id="gate-pd", view="compare", args={"gate": "pass"}).body
    assert "gate-pd" in keep and "gate-pt" not in keep
    drop = h.get(id="gate-pd", view="compare", args={"gate": "blocked"}).body
    assert "gate-pt" in drop and "gate-pd" not in drop
