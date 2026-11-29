"""In-process autocatpath run → a self-contained, JSON-serialisable artifact.

This is the *pure* half of the precis bridge: it imports **only autocatpath**
(no ``precis``), and even that lazily — the five engine names resolve through
PEP 562 ``__getattr__`` on first use, so the module itself is importable and
testable without precis-mcp AND without the ``catalyst`` extra (gr514717;
``Config``/``Results``/``run``/``__version__``/``provenance`` still read as
module attributes, just deferred). The precis-facing handler
(``precis_pathway.handler``) calls ``run_pathway`` and persists what it
returns.

It mirrors :func:`autocatpath.pipeline.write_outputs` — same graph, same
``results.json`` shape, same ``methods.md`` — but assembles everything
*in memory* and skips the matplotlib PNG rendering (deferred to a later
slice), so it stays cheap and has no render-backend dependency.

Slice 0 runs the whole pipeline inline on the EMT backend. §B-1 fans
``run()``'s ``(model, seed)`` loop body out across the precis compute
lane: :func:`run_seed_partial` runs ONE unit
(``autocatpath.pipeline.run_one_seed``), :func:`aggregate_seed_partials`
combines N of them (``autocatpath.pipeline.aggregate_partials``, pure
numpy) back into :func:`run_pathway`'s artifact shape.
``quest.compute.dispatch_autocatpath`` mints the per-seed jobs; the
``autocatpath_seed``/``autocatpath_aggregate`` job_types
(``precis_pathway.seed_job``/``.aggregate_job``) call these two
functions. Heavy backends move to the compute lane the same way
(`me690505` in precis-mcp).
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import signal
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from .coverage_sites import representable_coverages, slab_top_sites
from .keep import install_hooks as _install_keep_hooks
from .keep import record as _keep_record
from .scratch import (
    _cleanup_detached,
    _tail_logs,
)
from .scratch import (
    finalize_seed_partial_detached as finalize_seed_partial_detached,
)
from .scratch import (
    kill_seed_partial_detached as kill_seed_partial_detached,
)
from .step_retry import narrow_partial, narrow_structures
from .types import (
    CoverageScanResult,
    DetachedHandle,
    NetworkTopology,
    PathwayArtifact,
    PollResult,
    SeedPartialResult,
    SeedStructureEntry,
)

if TYPE_CHECKING:
    from autocatpath.config import Config
    from autocatpath.pipeline import Results


def __getattr__(name: str) -> Any:
    """The autocatpath surface, resolved on first use (PEP 562). Importing
    this module stays engine-free so the no-catalyst CI lane can exercise
    the in-process helpers directly; a missing engine raises
    ``ModuleNotFoundError`` at the call that needs it, not at import
    (gr514717). ``runner.__version__`` still reads as the engine version
    (``coverage_job``'s feature-detect messages), unchanged from the
    module-scope import."""
    if name == "__version__":
        from autocatpath import __version__ as engine_version

        return engine_version
    if name == "provenance":
        from autocatpath import provenance

        return provenance
    if name == "Config":
        from autocatpath.config import Config

        return Config
    if name in ("Results", "run"):
        from autocatpath import pipeline

        return getattr(pipeline, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _engine(name: str) -> Any:
    """Read a lazy engine name through this module's attributes. A bare
    global lookup inside a function body would skip ``__getattr__``
    entirely (``NameError``); going through ``sys.modules[__name__]``
    fires the lazy import when unbound AND keeps the
    ``monkeypatch.setattr(runner, name, …)`` seam the module-scope
    imports used to give — a patched ``__dict__`` entry wins over
    ``__getattr__``."""
    return getattr(sys.modules[__name__], name)


log = logging.getLogger(__name__)


class ChildKilledError(RuntimeError):
    """The compute child died by signal (SIGKILL/OOM, a negative
    ``returncode``) or exited without producing its expected
    ``result.json`` — an INFRA-class failure (the environment killed the
    process; the compute never actually ran), never a content-class one.

    Raised only by :func:`run_seed_partial_subprocess` (the blocking
    legacy-dispatch path); the detached submit/poll path
    (:func:`poll_seed_partial_detached`) can't capture a returncode at all
    (nothing keeps the ``Popen`` handle to wait on) so it signals the same
    condition via the returned state dict's ``"infra"`` key instead — see
    its docstring. Both feed
    ``precis_pathway.seed_job``'s ``ctx.record_failure(...,
    open_tag="infra:child-killed")`` call
    (docs/backlog/parked-leaf-recovery.md), the generic layer that stamps
    the tag :data:`precis.utils.job_bubble.INFRA_FAILURE_TAGS` reads to
    bound-retry instead of latching the parent immediately. A plain
    positive nonzero ``returncode`` WITH the result file present (an
    unhandled-but-non-fatal child exception, distinct from an environment
    kill) still raises a bare ``RuntimeError`` — content-class, unchanged.

    ``exit_code``/``exit_signal`` carry the structured fields the message
    text spells out (gr522921: the failure detail needs them every time,
    not just interpolated into prose) — ``exit_signal`` is ``None`` for an
    envelope-less clean exit.
    """

    def __init__(
        self,
        message: str,
        *,
        exit_code: int | None = None,
        exit_signal: str | None = None,
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.exit_signal = exit_signal


#: A ``subprocess`` ``returncode`` is negative-N when the child was
#: terminated by signal N (Python's own convention, mirroring the raw
#: POSIX wait status) — never true of a child that exited normally, even
#: with a nonzero exit code.
def _died_by_signal(returncode: int) -> bool:
    return returncode < 0


def network_topology(config: dict[str, Any]) -> NetworkTopology:
    """Build the reaction network **cheaply** (rule-based, NO ML) and return its
    structure as plain data: intermediates (with composition), atom-conserving
    elementary steps, and stoichiometry supply links.

    This is the "argue before you compute" surface — the LLM can inspect and
    contest the network (is this intermediate real? is this step right?) before
    any relax/NEB is spent. No slab is built and no calculator is loaded, so it
    is fast and dependency-light (ASE/RDKit only, no potential)."""
    Config = _engine("Config")
    from autocatpath.network import build_network

    cfg = Config.from_dict(config)
    net = build_network(
        cfg.slab,
        cfg.network,
        cfg.reagents,
        cfg.substrate,
        cfg.target,
        max_extra=cfg.auto.max_extra,
        max_states=cfg.auto.max_states,
    )
    states = net.states()
    order = net.order()
    return {
        "strategy": cfg.network,
        "substrate": cfg.substrate,
        "target": cfg.target,
        "element": cfg.slab.element,
        "order": order,
        "states": [
            {
                "name": n,
                "label": states[n].label,
                "composition": dict(states[n].adsorbate_counts()),
            }
            for n in order
            if n in states
        ],
        "steps": [
            {"name": s.name, "reactant": s.reactant.name, "product": s.product.name}
            for s in net.steps
        ],
        "links": [{"reactant": a, "product": b} for a, b in net.links],
    }


def _prep(config: dict[str, Any], force_backend: str | None) -> Config:
    """Build the Config, applying a backend override (used by the run and by
    the cache-key computation so they never diverge)."""
    Config = _engine("Config")

    cfg = Config.from_dict(config)
    if force_backend:
        cfg.mlip.backend = force_backend
        cfg.mlip.models = []
    return cfg


@dataclass(frozen=True)
class _PreparedConfig:
    """A ``Config`` paired with whether a prebuilt slab was stamped onto it.

    autocatpath itself defines the injection point: ``pipeline.run``/
    ``run_one_seed``/``aggregate_partials`` (via ``_build_net``) read the
    slab back off the ``Config`` instance they're handed via
    ``getattr(cfg, "_prebuilt_slab", None)`` — a runtime attr, not a
    dataclass field, so it stays out of ``to_dict``/``content_key``. That's
    autocatpath's own side-channel, not something precis can avoid by
    calling it differently; the attribute has to land on the actual object
    those functions see. What precis controls is not repeating the
    "``cfg._prebuilt_slab = ...`` write, then a separate bare ``getattr``
    read back" pattern at each of the three call sites — :func:`_stamp_slab`
    does the write exactly once per prepared ``Config`` and returns this
    pairing, so ``slab_injected`` is a typed field callers read instead of
    re-deriving it.
    """

    cfg: Config
    slab_injected: bool


def _stamp_slab(cfg: Config, slab_extxyz: str | None) -> _PreparedConfig:
    """Stamp ``cfg`` with the prebuilt-slab side-channel (if given) and
    return it paired with whether the stamp happened. The injected geometry
    addresses via ``config.slab.structure_ref`` (set by the caller) rather
    than the Atoms bytes, so the stamp itself never leaks into
    ``effective``/``content_key`` — only ``Config.from_dict`` output does."""
    injected = slab_extxyz is not None
    if slab_extxyz is not None:
        cfg._prebuilt_slab = _hydrate_slab(slab_extxyz)
    return _PreparedConfig(cfg=cfg, slab_injected=injected)


def effective_config(
    config: dict[str, Any], *, force_backend: str | None = None
) -> dict[str, Any]:
    """The normalised config that WILL run (post-backend-override). The handler
    keys the regen cache on this and mints the compute job with it, so the
    in-process and routed paths address the same content."""
    return _prep(config, force_backend).to_dict()


def content_key(config: dict[str, Any]) -> str:
    """Content address for a pathway run: the config + the autocatpath version.

    Regen is keyed on this — an unchanged config against an unchanged
    autocatpath produces the same key, so the handler can skip re-running.
    Deterministic: keys sorted, floats left as-is (config values are
    small and exact). The autocatpath version is folded in so a code bump
    invalidates stale artifacts (autocatpath itself does no hashing —
    provenance is deterministic text only, so precis owns the key).
    """
    __version__ = _engine("__version__")

    canonical = json.dumps(config, sort_keys=True, separators=(",", ":"))
    payload = f"{canonical}\x00autocatpath=={__version__}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _analysis_payloads(
    cfg: Config, results: Results
) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(results_json, graph_json)`` — catpath's own analysis, verbatim.

    Delegates to ``autocatpath.pipeline.analyze`` (>= 0.5.2, the pure
    extraction of ``write_outputs``'s analysis half) so the precis artifact
    carries the SAME summary catpath writes standalone — including the
    ``traps`` / ``poisons`` / ``selectivity`` sections and the CHE scalars —
    and the same graph (supply edges with stamped delta_e, gas-ledger
    labels, CHE n_H stamps). This replaces a hand-mirrored summary dict
    that had already drifted (it silently lacked the CHE keys
    ``_dispatch_common`` reads — a dead pass-through this delegation
    retires) and a local graph rebuild.

    Augments the summary with the precis-only adsorption-barrier trust
    signal (the tether's reseat climb — not part of catpath's own summary).
    """
    import networkx as nx
    from autocatpath.pipeline import analyze

    an = analyze(cfg, results, log=lambda *a, **k: None)
    summary = dict(an.summary)
    # adsorption barrier the dissolving tether had to overcome to reseat a
    # desorbing fragment (per state, plus the pathway max as a single trust /
    # annotation signal precis can harvest). 0 => barrierless (spurious
    # desorption legitimately rescued); large => genuine activated adsorption.
    summary.setdefault("adsorption_barriers", dict(results.ads_barriers))
    summary.setdefault(
        "adsorption_barrier",
        max(results.ads_barriers.values()) if results.ads_barriers else 0.0,
    )
    return summary, nx.node_link_data(an.graph, edges="links")


def _stamp_endpoint_tol(results: Results, *, ruling: float | None = None) -> None:
    """Apply the ruling to freshly graded endpoint records before analysis
    and stamp the tolerance used. Stored results retain their original stamps.

    ``ruling`` lets a caller that resolved the tolerance itself hand it in
    (the aggregate subprocess child has no bound settings store, so its
    parent resolves and ships it with the request); ``None`` resolves it
    here, the in-process path. An explicit ruling that is not a valid gate
    limit raises — grading against NaN would turn every comparison into a
    pass.

    ``autocatpath.trust.endpoint_agreement`` fails a run whose endpoint
    energy sits more than ``ENDPOINT_TOL_EV`` above the (model, state)
    group minimum — today an engine-side constant the artifact never
    recorded, so a ``fail``'s ``delta_meV`` arrived uninterpretable
    (gr508948: a near-universal endpoint-mismatch pattern is only
    diagnosable as chemistry-vs-tolerance-artifact when the reader can see
    the line the deltas were judged against). Without a ruling, preserve
    the engine's own verdict and stamp, filling an absent stamp from the
    engine constant when available.
    """
    from autocatpath import trust as _trust_mod

    from precis.utils.trust_gate import ruled_endpoint_tol_ev, valid_gate_limit

    if ruling is None:
        ruling = ruled_endpoint_tol_ev()
    elif not valid_gate_limit(ruling):
        raise ValueError(
            f"endpoint tolerance ruling {ruling!r} is not finite and "
            "non-negative — refusing to grade against it"
        )
    tol = getattr(_trust_mod, "ENDPOINT_TOL_EV", None)
    for rec in getattr(results, "trust", None) or ():
        if (
            isinstance(rec, dict)
            and rec.get("check") == "endpoint_agreement"
            and isinstance(rec.get("evidence"), dict)
        ):
            evidence = rec["evidence"]
            if ruling is None:
                if isinstance(tol, int | float) and not isinstance(tol, bool):
                    evidence.setdefault("tol_eV", float(tol))
                continue
            if rec.get("verdict") not in ("pass", "fail"):
                continue
            energy, minimum = evidence.get("e_eV"), evidence.get("e_min_eV")
            if all(
                isinstance(value, int | float)
                and not isinstance(value, bool)
                and math.isfinite(value)
                for value in (energy, minimum)
            ):
                delta = energy - minimum
            else:
                delta_mev = evidence.get("delta_meV")
                if (
                    not isinstance(delta_mev, int | float)
                    or isinstance(delta_mev, bool)
                    or not math.isfinite(delta_mev)
                ):
                    continue
                delta = delta_mev / 1000.0
            rec["verdict"] = "fail" if delta > ruling else "pass"
            evidence["tol_eV"] = ruling


def _demote_endpoint_minima(results: Results) -> None:
    """Apply the gr593139 ruling (Reto 2026-11-11) to the freshly minted
    trust records, in place: seeds whose relaxed endpoints differ in
    GEOMETRY — a different fingerprint — land in SEPARATE minima, not a
    disagreement. Each minimum is its own basin entry: identity records
    get a ``minimum`` label (``m0`` = the lowest-energy basin; energy is
    the tie-break only) and every record gets ``n_minima``.

    Every ``endpoint_agreement`` record judged against a non-basin
    minimum is RECOMPUTED against that minimum's own reference:
    ``delta_meV``/``e_min_eV`` move from the basin minimum to the seed's
    own minimum (the basin values keep their provenance under
    ``basin_delta_meV``/``basin_e_min_eV``). Only then does a
    ``fail``/``fatal`` demote to ``marginal``/``warn`` stamped
    ``distinct_minimum`` — when the seed's own minimum AGREES within
    ``tol_eV``. A non-basin minimum whose seeds span more than tol
    hides a real disagreement: it keeps failing, so catpath's
    ``_trust_summary`` (computed in ``_analysis_payloads`` right after
    this) no longer blocks on a basin split but still blocks on a
    within-minimum spread. Unfingerprinted evidence can't prove a
    distinct minimum and fails closed.

    Runs after the engine mints the records and before
    :func:`_analysis_payloads` — same in-place stamp pattern as
    :func:`_stamp_endpoint_tol`, and clustering per ``(model, state)``
    mirrors the engine's own grouping. ``replay_barrier_gate`` recomputes
    the same demotion from stored evidence at view time.
    """
    from precis.utils import trust_gate

    records = [r for r in getattr(results, "trust", None) or () if isinstance(r, dict)]
    if not records:
        return
    scope: tuple[None, set[str]] = (None, set())  # mint-time: the whole network
    by_ms: dict[tuple[Any, Any], list[dict[str, Any]]] = {}
    for r in records:
        if r.get("check") == "endpoint_identity" and r.get("state"):
            by_ms.setdefault((r.get("model"), r["state"]), []).append(r)
    minima_by_model: dict[Any, dict[Any, dict[Any, dict[int, float]]]] = {}
    for (model, state), recs in by_ms.items():
        if model not in minima_by_model:
            minima_by_model[model] = trust_gate.endpoint_minima(
                records, scope, model=model
            )
        groups = minima_by_model[model].get(state) or {}
        ordinals = trust_gate.minimum_ordinals(recs)
        basin = trust_gate.minimum_basin_fp(groups)
        for r in recs:
            ev = r.get("evidence")
            if isinstance(ev, dict):
                ev.setdefault("minimum", ordinals.get(ev.get("fingerprint"), "?"))
                ev["n_minima"] = len(groups)
        for r in records:
            if (
                r.get("check") != "endpoint_agreement"
                or r.get("state") != state
                or r.get("model") != model
            ):
                continue
            ev = r.get("evidence")
            if not isinstance(ev, dict):
                continue
            ev["n_minima"] = len(groups)
            landing = trust_gate.minimum_landing(r, minima_by_model[model])
            if landing is None:
                continue
            fp, within = landing
            ev["minimum"] = ordinals.get(fp, "?")
            if fp == basin:
                continue
            members = groups.get(fp) or {}
            for key, value in (
                ("delta_meV", round(within * 1000.0, 1)),
                ("e_min_eV", min(members.values()) if members else None),
            ):
                if value is not None:
                    if isinstance(ev.get(key), int | float) and not isinstance(
                        ev.get(key), bool
                    ):
                        ev.setdefault(f"basin_{key}", ev[key])
                    ev[key] = value
            tol = ev.get("tol_eV")
            tol = (
                float(tol)
                if isinstance(tol, int | float) and not isinstance(tol, bool)
                else trust_gate.endpoint_tol_ev()
            )
            if (
                r.get("verdict") == "fail"
                and r.get("severity") == "fatal"
                and within <= tol
            ):
                r["verdict"] = "marginal"
                r["severity"] = "warn"
                ev["distinct_minimum"] = True


def _atoms_to_extxyz(atoms: Any) -> str:
    """One relaxed ASE ``Atoms`` → an extxyz string (lossless: cell, pbc,
    per-atom info). The wire form the precis ``structure`` seam ingests."""
    from ase.io import write as ase_write

    buf = io.StringIO()
    ase_write(buf, atoms, format="extxyz")
    return buf.getvalue()


def _structures_extxyz(results: Results) -> dict[str, str]:
    """Serialise the lowest-energy relaxed Atoms per state to extxyz strings.

    Harvested so the slice-1b ``Scene.from_ase`` ingest (structure refs →
    pathway nodes) has the geometries ready.
    """
    return {name: _atoms_to_extxyz(atoms) for name, atoms in results.structures.items()}


def _hydrate_slab(slab_extxyz: str) -> Any:
    """Parse an extxyz string (one frame) into an ASE ``Atoms`` slab.

    extxyz is the wire form the precis ``structure`` seam hands us — lossless
    for cell / pbc / positions / constraints, and JSON-embeddable as a string,
    so ``run_pathway`` keeps its "plain data in, plain data out" contract.
    """
    from ase.io import read as ase_read

    atoms = ase_read(io.StringIO(slab_extxyz), format="extxyz", index=0)
    return atoms


def run_pathway(
    config: dict[str, Any],
    *,
    force_backend: str | None = None,
    slab_extxyz: str | None = None,
    log: Any = lambda *a, **k: None,
) -> PathwayArtifact:
    """Run autocatpath in-process and return a self-contained artifact.

    ``config`` is the parsed pathway YAML (a plain dict). ``force_backend``
    overrides ``mlip.backend`` (slice 0 pins ``emt`` so an unconfigured or
    heavy-backend request still runs the cheap in-process path).
    ``slab_extxyz`` (optional) is an externally-prepared slab — the precis
    ``structure`` seam: when given, autocatpath scores *that* slab instead of
    building an fcc(111) one from the config label, and the reaction's
    adsorbates are placed on it (clean-fcc(111) first cut). ``log`` is a
    autocatpath-style logging callable (default: silent).

    The returned dict is JSON-serialisable end to end (no ASE ``Atoms``
    leak into it) and carries everything the handler persists:

    * ``content_key`` — regen/cache address
    * ``config`` / ``config_snapshot_yaml`` — the authoritative IR + provenance
    * ``results_json`` — energies, barriers, pooled uncertainty, warnings
    * ``graph_json`` — the reaction DAG (node-link)
    * ``methods_md`` — the citable methods paragraph
    * ``structures_extxyz`` — relaxed geometries per state (for slice-1 ingest)
    """
    __version__ = _engine("__version__")
    provenance = _engine("provenance")
    run = _engine("run")

    cfg = _prep(config, force_backend)
    # Key on the EFFECTIVE config (post-override) so the cache address
    # matches what actually ran — not the raw request.
    effective = cfg.to_dict()
    prepared = _stamp_slab(cfg, slab_extxyz)
    pipeline_mod = sys.modules.get(getattr(run, "__module__", "") or "")
    captured, restore = _capture_run_units(pipeline_mod)
    try:
        results = run(prepared.cfg, log=log)
    finally:
        restore()
    _stamp_endpoint_tol(results)
    _demote_endpoint_minima(results)

    # Same per-(model, seed) units the fan-out hands
    # ``aggregate_seed_partials`` — so the monolith emits the same
    # minima entries and wired network instead of a pooled one.
    units = [
        {
            "seed": c["partial"].get("seed"),
            "model": c["partial"].get("model"),
            "model_index": c["model_index"],
            "partial": c["partial"],
            "structures": {
                name: {"energy": float(e), "extxyz": _atoms_to_extxyz(a)}
                for name, (e, a) in (c["collect"] or {}).items()
                if not str(name).startswith("poison:")
            },
        }
        for c in captured
    ]
    extra_xyz, minima_block, wiring = _endpoint_minima_payload(results, units)
    structures_extxyz = _structures_extxyz(results)
    structures_extxyz.update(extra_xyz)

    _wire_minima_results(
        results, units, wiring, energy_thresh=_energy_thresh(prepared.cfg)
    )
    results_json, graph_json = _analysis_payloads(prepared.cfg, results)
    if minima_block:
        results_json["endpoint_minima"] = minima_block
    return {
        "content_key": content_key(effective),
        "autocatpath_version": __version__,
        "config": effective,
        "config_snapshot_yaml": _snapshot_yaml(prepared.cfg),
        "results_json": results_json,
        "graph_json": graph_json,
        "methods_md": provenance.methods_text(prepared.cfg, results),
        "structures_extxyz": structures_extxyz,
        "warnings": list(results.warnings),
    }


def run_pathway_from_yaml(
    text: str,
    *,
    force_backend: str | None = None,
    log: Any = lambda *a, **k: None,
) -> PathwayArtifact:
    """Parse a pathway config YAML and run it. Uses autocatpath's chem-safe
    loader, so ``substrate: NO`` stays the string ``"NO"`` (YAML 1.1 would
    coerce it to ``False``)."""
    from autocatpath.config import _load_yaml

    return run_pathway(_load_yaml(text), force_backend=force_backend, log=log)


# ── §B-1 seed fan-out: run ONE (model, seed) unit, aggregate N of them ─────


def model_specs(
    config: dict[str, Any], *, force_backend: str | None = None
) -> list[tuple[str, str | None]]:
    """The ``(backend, model)`` pairs this config runs — ``cfg.mlip.specs()``,
    exposed so a caller (``quest.compute.dispatch_autocatpath``) can size its
    fan-out without duplicating ``MLIPConfig.specs()``'s own logic.

    The checkpoint seam: which weights FILE a pair loads is decided in
    :func:`run_seed_partial` — ``autocatpath.calculators.resolve_backend``
    maps ``auto`` onto the installed ML backend, ``make_calculator`` loads
    its checkpoint — and hashed for the validation manifest by
    ``precis_pathway.manifest`` (``resolve_weights_path`` /
    ``weights_sha256``)."""
    return _prep(config, force_backend).mlip.specs()


def seed_content_key(
    config: dict[str, Any],
    seed: int,
    model_index: int,
    *,
    force_backend: str | None = None,
) -> str:
    """Content address for ONE ``(model, seed)`` unit: the effective config +
    the seed + which spec in ``mlip.specs()`` + the autocatpath version.

    Mirrors :func:`content_key` (same effective-config + version fold) with
    ``seed``/``model_index`` appended — the version fold is load-bearing the
    same way it is there (a redeployed autocatpath re-keys every seed rather
    than dedup-pinning stale partials, the qu164903 fix)."""
    __version__ = _engine("__version__")

    effective = effective_config(config, force_backend=force_backend)
    canonical = json.dumps(effective, sort_keys=True, separators=(",", ":"))
    payload = (
        f"{canonical}\x00autocatpath=={__version__}"
        f"\x00seed={seed}\x00model_index={model_index}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def root_state(config: dict[str, Any]) -> str:
    """The network's root (``Network.order()[0]`` — the clean slab, the
    energy zero every partial is referenced to in ``aggregate_partials``).
    Built the way the engine's own ``_build_net`` builds it (template /
    desorb / leavers included), rule-based, no ML."""
    Config = _engine("Config")
    from autocatpath.network import build_network

    cfg = Config.from_dict(config)
    net = build_network(
        cfg.slab,
        cfg.network,
        cfg.reagents,
        cfg.substrate,
        cfg.target,
        max_extra=cfg.auto.max_extra,
        max_states=cfg.auto.max_states,
        template=cfg.template,
        desorb=cfg.auto.desorb,
        leavers=cfg.auto.leavers,
    )
    return str(net.order()[0])


def run_seed_partial(
    config: dict[str, Any],
    seed: int,
    model_index: int,
    *,
    force_backend: str | None = None,
    slab_extxyz: str | None = None,
    only_steps: Sequence[str] | None = None,
    checkpoint_dir: str | None = None,
    log: Any = lambda *a, **k: None,
) -> SeedPartialResult:
    """Run ONE ``(model, seed)`` unit of a pathway exploration.

    ``only_steps`` (the step-level retry, :mod:`precis_pathway.step_retry`)
    narrows what this unit RECORDS to the named step(s): the pinned engine
    has no single-step entry point, so the network still runs whole, and
    the partial is reduced afterwards (:func:`~precis_pathway.step_retry.
    narrow_partial` — step entry, its trust records, endpoint + root
    energies) so the retry's evidence is exactly the one measurement the
    aggregate replaces. One step per retry in practice; a sequence is
    accepted so a future engine step filter can take the same argument.

    The precis-side wrapper around ``autocatpath.pipeline.run_one_seed`` —
    the function autocatpath built for exactly this ("deliberately
    standalone and JSON-serialisable so an orchestrator can fan out seeds
    across jobs", per its docstring). Mirrors the per-model prep
    ``pipeline.run()`` does inline for the spec at ``model_index`` (backend
    resolve + bulk-lattice relax to that potential) so a fanned-out seed job
    reproduces exactly what the monolith would have done for that unit —
    then calls ``run_one_seed``. The backend resolve is the weights seam:
    ``resolve_backend`` maps ``auto`` onto the installed ML backend and
    ``make_calculator`` loads that backend's checkpoint; the sha256 of the
    file that resolved is stamped for the validation manifest (D10) by
    ``precis_pathway.manifest`` (``resolve_weights_path`` /
    ``weights_sha256``).

    Returns a JSON-serialisable dict (no ASE ``Atoms`` leak): ``partial``
    (the raw ``run_one_seed`` result, ``model`` tag folded in — same shape
    ``pipeline.run()`` accumulates), ``model`` (the resolved tag string),
    ``lattice`` (``{tag: relaxed_a}`` if this unit relaxed the lattice, else
    ``{}`` — ``aggregate_seed_partials`` merges these back in), and
    ``structures`` (``{state: {"energy": float, "extxyz": str}}`` — the
    lowest-energy relaxed geometry this unit saw per state, serialised to
    extxyz so it survives the JSON job boundary; ``aggregate_seed_partials``
    keeps the min-energy geometry across seeds/models and hands it to the
    native structure ingest, slice-1b), and ``weights_sha256`` (the sha256
    of the checkpoint this unit loaded, D10 — ``None`` for EMT or when the
    file could not be located; the seed lane is where the weights live).

    Keep-everything (gr543776, Reto 2026-11-01): while the engine runs,
    :mod:`precis_pathway.keep`'s hooks capture each reported NEB band
    (``images`` → extxyz, ``images_energy`` → the ~2 kB profile), each
    step's saddle (``ts_collect``, the engine's own seam — passed only
    when this engine's ``run_one_seed`` accepts it), and every finished
    relax (lowest-energy per state). The geometries come back in
    ``artifacts`` (``{relpath: text}`` — landed in the job artifact store
    by ``seed_job``), the profiles in ``bands`` and the saddle stamps in
    ``ts``; ``checkpoint_dir`` additionally writes every artifact to disk
    as it completes — the child's own scratch ``checkpoints/`` — so a
    SIGKILLed or failed seed's finished measurements survive for
    ``seed_job._reap_scratch`` to harvest before the dir is reaped. All
    captures are feature-detected; an older engine loses retention, never
    the run. Items 4–6 (split intermediates, discarded NEB attempts,
    reseat geometries + heights) ride the same hooks' scope stack; a step
    retry (``only_steps``) additionally keeps the full pre-narrow partial
    as ``full-run.json`` (item 3).
    """
    import inspect

    import autocatpath.pipeline as _pipeline
    from autocatpath.calculators import make_calculator, resolve_backend
    from autocatpath.structures import default_lattice, equilibrium_lattice

    run_one_seed = _pipeline.run_one_seed

    cfg = _prep(config, force_backend)
    specs = cfg.mlip.specs()
    if not (0 <= model_index < len(specs)):
        raise ValueError(
            f"model_index={model_index} out of range for {len(specs)} spec(s)"
        )
    backend, model = specs[model_index]
    resolved = resolve_backend(backend)  # `auto` -> best installed ML backend
    if resolved != backend:
        log(f"backend: auto -> {resolved} (best installed ML potential)")
    backend = resolved
    tag = f"{backend}:{model}" if model else backend

    c = copy.deepcopy(cfg)
    c.mlip.backend, c.mlip.model, c.mlip.models = backend, model, []
    prepared = _stamp_slab(c, slab_extxyz)
    c = prepared.cfg
    injected = prepared.slab_injected

    lattice: dict[str, float] = {}
    if c.slab.relax_lattice and c.slab.a is None and not injected:
        a0 = equilibrium_lattice(c.slab.element, lambda: make_calculator(c.mlip))
        a_ref = default_lattice(c.slab.element)
        log(
            f"[{tag}] relaxed lattice a={a0:.4f} A "
            f"(default {a_ref:.4f} A, strain {(a_ref / a0 - 1) * 100:+.2f}%)"
        )
        c.slab.a = a0
        lattice[tag] = a0

    # Capture geometry ONLY from the first model (``model_index == 0``),
    # exactly as ``pipeline.run()`` does (``collect=structures if si == 0``):
    # raw relaxed energies from different MLIP potentials sit on different
    # absolute references, so a cross-model "lowest energy" pick would be an
    # artifact of each potential's zero point, not relaxation quality. Within
    # one model, across seeds, min-energy is meaningful — that's what the
    # aggregate merges. ``collect`` receives ``{state: (energy, Atoms)}`` plus
    # ``poison:<p>`` keys; serialise the non-poison states to extxyz so the
    # geometry crosses the JSON job boundary.
    collect: dict[str, Any] | None = {} if model_index == 0 else None

    # gr543776 keep-everything (see the docstring): install the capture
    # hooks for this one call and hand the engine its own saddle-collect
    # dict when its run_one_seed accepts the kwarg.
    ts_collect: dict[str, Any] = {}
    bands: dict[str, list[dict[str, Any]]] = {}
    artifacts: dict[str, str] = {}
    restore = _install_keep_hooks(
        _pipeline,
        seed=seed,
        bands=bands,
        artifacts=artifacts,
        checkpoint_dir=checkpoint_dir,
        progress=log,
    )
    kw: dict[str, Any] = (
        {"ts_collect": ts_collect}
        if "ts_collect" in inspect.signature(run_one_seed).parameters
        else {}
    )
    try:
        partial = run_one_seed(c, seed, log=log, collect=collect, **kw)
    finally:
        restore()
    partial["model"] = tag
    structures: dict[str, SeedStructureEntry] = {
        name: {"energy": float(energy), "extxyz": _atoms_to_extxyz(atoms)}
        for name, (energy, atoms) in (collect or {}).items()
        if not name.startswith("poison:")
    }
    if only_steps:
        log(f"[{tag}] seed={seed}: step retry — recording only {list(only_steps)}")
        try:
            # gr543776 item 3: the retry computes the whole network and
            # narrow_partial discards all but the retried step — keep the
            # discarded full run (~100 kB) as a job artifact.
            _keep_record(
                artifacts, checkpoint_dir, "full-run.json", json.dumps(partial)
            )
        except Exception:  # retention only; never fails the unit
            log(f"[{tag}] keep: full-run artifact write failed")
        partial = narrow_partial(partial, only_steps, root=root_state(config))
        structures = cast(
            "dict[str, SeedStructureEntry]", narrow_structures(structures, partial)
        )
    weights_sha: str | None = None
    try:
        from precis_pathway import manifest as _vm

        # D10: hash the checkpoint where it actually is — this unit's host.
        # The aggregate's CPU worker usually cannot locate the file, so the
        # manifest's ``_mlips`` prefers this stamp over a host miss.
        weights_sha = _vm.weights_sha256_for(backend, model)
    except Exception:  # provenance only; never fails the unit
        log(f"[{tag}] weights_sha256: could not hash the checkpoint")
    out: SeedPartialResult = {
        "seed": seed,
        "model": tag,
        "model_index": model_index,
        "partial": partial,
        "lattice": lattice,
        "structures": structures,
        "weights_sha256": weights_sha,
    }
    if bands:
        out["bands"] = bands
    ts_summary = {
        str(step): {
            "ts_energy": atoms.info.get("ts_energy"),
            "ts_image": atoms.info.get("ts_image"),
            "band_images": atoms.info.get("band_images"),
            "barrier": atoms.info.get("barrier"),
        }
        for step, atoms in ts_collect.items()
        if getattr(atoms, "info", None) is not None
    }
    if ts_summary:
        out["ts"] = ts_summary
    if artifacts:
        out["artifacts"] = artifacts
    return out


#: Default subprocess wall-clock bound (s) when a job declares no
#: ``resources.wall_seconds`` — mirrors ``quest.compute._autocatpath_wall_seconds``'s
#: own 90-min default so a hand-minted seed still gets the same bound the
#: dispatcher would have stamped.
_DEFAULT_SEED_TIMEOUT_S = 5400


def _child_cmd(req_path: str, out_path: str) -> list[str]:
    """The argv both the blocking (:func:`run_seed_partial_subprocess`) and
    detached (:func:`submit_seed_partial_detached`) protocols spawn — the
    same ``python -m precis_pathway.runner req out`` child entrypoint
    (:func:`_subprocess_main`). Factored out so a test can stub the whole
    launch by monkeypatching this one function.

    ``-u`` is load-bearing, not tidiness. The child reports progress with
    ``print()`` (:func:`_subprocess_main` passes
    ``log=lambda *a, **k: print(*a, **k)`` into :func:`run_seed_partial`),
    and both launch protocols redirect that stdout into a *file* — a pipe
    for the blocking sibling, ``stdout.log`` for the detached one. Python
    block-buffers stdout at ~8 KB when it isn't a tty, so without ``-u``
    the progress sits in the child's buffer and is **discarded unflushed**
    when the process is signalled. That inverts the diagnostic exactly
    where it matters: a child that exits cleanly flushes at exit and its
    log is complete, while a child killed by the wall-clock deadline, a
    worker restart, or a node reboot leaves an EMPTY ``stdout.log`` — so
    the failures we most need to explain are the only ones that explain
    nothing. Observed in prod: 85 failed ``autocatpath_seed`` jobs, some
    after 2-3 hours of compute, every one of them carrying an identical
    748-char tail containing nothing but the two import-time ``torch``
    warnings (stderr is line-buffered, so only *it* survived)."""
    import sys

    return [sys.executable, "-u", "-m", "precis_pathway.runner", req_path, out_path]


_MEM_LIMIT_ENV = "PRECIS_AUTOCATPATH_MEM_LIMIT_GB"
#: 32 GB = ~26% of the 121 GB compute node, so three concurrent children
#: (the usual fan-out) still fit under physical RAM. Job 449981 grew ~10 GB/h
#: to ~117 GB and swapped the node; 0 disables the cap.
_DEFAULT_MEM_LIMIT_GB = 32.0


def _mem_limit_bytes() -> int:
    """Per-child memory cap in bytes from ``PRECIS_AUTOCATPATH_MEM_LIMIT_GB``
    (``0`` = uncapped; unparseable -> the default)."""
    raw = os.environ.get(_MEM_LIMIT_ENV, "").strip()
    try:
        gb = float(raw) if raw else _DEFAULT_MEM_LIMIT_GB
    except ValueError:
        gb = _DEFAULT_MEM_LIMIT_GB
    return max(0, int(gb * 1024**3))


def _apply_memory_cap() -> int:
    """Cap this (child) process's heap; returns the bytes applied, 0 if none.

    Runs at the top of :func:`_subprocess_main`, so every launch path (blocking
    seed/coverage, detached seed, kinetics) is covered without a ``preexec_fn``.
    Uses ``RLIMIT_DATA`` (Linux >= 4.7: private writable mappings + brk), not
    ``RLIMIT_AS``: CUDA/torch reserve hundreds of GB of *virtual* address space
    that is never resident, so an AS cap would kill every GPU seed. Over the
    cap, allocations fail and Python raises ``MemoryError``, which the child
    reports as a classified "memory limit exceeded" failure. A no-op (with a
    log line) off Linux, where the limit is not enforced."""
    limit = _mem_limit_bytes()
    if limit <= 0:
        return 0
    if not sys.platform.startswith("linux"):
        log.info(
            "%s: RLIMIT_DATA not enforced on %s; no memory cap",
            _MEM_LIMIT_ENV,
            sys.platform,
        )
        return 0
    import resource

    try:
        _soft, hard = resource.getrlimit(resource.RLIMIT_DATA)
        if hard != resource.RLIM_INFINITY:
            limit = min(limit, hard)
        resource.setrlimit(resource.RLIMIT_DATA, (limit, hard))
    except (ValueError, OSError) as exc:
        log.warning("could not set memory cap (%s); running uncapped", exc)
        return 0
    return limit


def _mem_error_text(limit: int) -> str:
    return (
        f"memory limit exceeded (cap {limit / 1024**3:.0f} GB per child; "
        f"{_MEM_LIMIT_ENV} raises it, 0 disables)"
    )


_CPUSET_RE = re.compile(r"^\d+(-\d+)?(,\d+(-\d+)?)*$")


def _parse_cpuset(spec: str) -> set[int]:
    """Expand taskset list syntax (``"0-4,10-14"``) into CPU ids. ``spec`` must
    already match :data:`_CPUSET_RE`."""
    cpus: set[int] = set()
    for part in spec.split(","):
        lo, _, hi = part.partition("-")
        cpus.update(range(int(lo), int(hi or lo) + 1))
    return cpus


def _pinned_cmd(cmd: list[str], cpuset: str | None) -> list[str]:
    """Prefix ``cmd`` with ``taskset -c <cpuset>`` to pin the host-process
    child to a CPU set (``params.resources.cpuset``, taskset list syntax such
    as ``"0-4,10-14"``). Best-effort: a malformed set, a missing ``taskset``
    binary, a platform without ``os.sched_getaffinity`` (macOS), or a set
    naming CPUs this node lacks (``taskset`` would die with "Invalid
    argument") returns ``cmd`` unpinned rather than failing the job. The
    dispatcher stamps one cpuset on every seed, so the node that runs the
    child checks its own affinity here."""
    if not cpuset:
        return cmd
    if not _CPUSET_RE.match(cpuset):
        log.warning("ignoring malformed resources.cpuset %r; running unpinned", cpuset)
        return cmd
    if not hasattr(os, "sched_getaffinity"):
        log.debug(
            "no os.sched_getaffinity; ignoring cpuset %r, running unpinned", cpuset
        )
        return cmd
    requested = _parse_cpuset(cpuset)
    missing = requested - set(os.sched_getaffinity(0))
    if missing:
        log.warning(
            "resources.cpuset %r names CPUs this node lacks (%s); running unpinned",
            cpuset,
            ",".join(str(c) for c in sorted(missing)),
        )
        return cmd
    if shutil.which("taskset") is None:
        log.warning("taskset not on PATH; ignoring cpuset %r, running unpinned", cpuset)
        return cmd
    return ["taskset", "-c", cpuset, *cmd]


def run_seed_partial_subprocess(
    config: dict[str, Any],
    seed: int,
    model_index: int,
    *,
    force_backend: str | None = None,
    slab_extxyz: str | None = None,
    timeout: int = _DEFAULT_SEED_TIMEOUT_S,
    cpuset: str | None = None,
    only_steps: Sequence[str] | None = None,
    on_started: Callable[[], None] | None = None,
) -> SeedPartialResult:
    """Run :func:`run_seed_partial` in a FRESH child process — killable + isolated.

    Isolation is load-bearing on a GPU node (gr191351): loading MACE/CUDA in the
    long-lived precis-worker process deadlocks — the main thread spins in
    ``libcuda.so`` for hours while the ssh_node lease (2h floor) protects it from
    reclaim, wedging *every* system pass on that host (``cast_audio`` included)
    into a SIGKILL-restart loop. The identical MACE load in a fresh process
    completes in seconds. Running the compute out-of-process also makes a genuine
    hang *killable*: ``subprocess`` SIGKILLs the child at ``timeout`` and this
    raises, so the blocking ``ssh_node`` dispatch returns (as a failure) within a
    bounded time instead of holding the worker's pass for the whole lease horizon.

    ``timeout`` must stay below the ssh_node lease (``max(7200, wall+3600)``) so
    the child is killed before the lease can expire and the job be double-claimed;
    the caller (:mod:`precis_pathway.seed_job`) passes the job's declared
    ``resources.wall_seconds``, which is always < that lease by construction.

    Inputs and the returned dict are exactly :func:`run_seed_partial`'s (all
    JSON-serialisable). The JSON result is exchanged via a temp file, never
    stdout, so MACE's chatty logging can't corrupt it; child stdout/stderr are
    logged for diagnosis and, on failure, folded into the raised error.
    """
    request = {
        "config": config,
        "seed": seed,
        "model_index": model_index,
        "force_backend": force_backend,
        "slab_extxyz": slab_extxyz,
        "only_steps": list(only_steps) if only_steps else None,
    }
    result = _run_request_subprocess(
        request,
        timeout=timeout,
        cpuset=cpuset,
        job_name="autocatpath_seed",
        unit=f"seed={seed} model_index={model_index}",
        prefix="autocatpath-seed-",
        on_started=on_started,
    )
    return cast("SeedPartialResult", result)


def _run_request_subprocess(
    request: dict[str, Any],
    *,
    timeout: int,
    cpuset: str | None,
    job_name: str,
    unit: str,
    prefix: str,
    on_started: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """The blocking child launch both :func:`run_seed_partial_subprocess` and
    :func:`run_coverage_scan_subprocess` share: write ``request`` to a temp
    dir, run :func:`_child_cmd` under ``timeout`` (SIGKILL on expiry), read
    the ``{"ok", "result"|"error"}`` envelope back. ``job_name``/``unit``
    only shape the error text; ``prefix`` names the scratch dir.

    ``subprocess.run`` exposes launch evidence only when it returns or
    times out. Notify ``on_started`` then, before interpreting the result;
    failed launches never notify, and callback failures are diagnostic only.
    """
    import os
    import subprocess
    import tempfile

    def notify_started() -> None:
        if on_started is not None:
            try:
                on_started()
            except Exception:
                log.warning("%s start diagnostic failed", job_name, exc_info=True)

    with tempfile.TemporaryDirectory(prefix=prefix) as td:
        req_path = os.path.join(td, "request.json")
        out_path = os.path.join(td, "result.json")
        with open(req_path, "w", encoding="utf-8") as fh:
            json.dump(request, fh)

        cmd = _pinned_cmd(_child_cmd(req_path, out_path), cpuset)
        try:
            proc = subprocess.run(
                cmd,
                timeout=timeout,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            notify_started()
            # subprocess.run has already SIGKILLed the child by here — the
            # hung MACE/CUDA process is gone, the worker pass is free again.
            tail = (exc.stderr or exc.stdout or "")[-2000:]
            raise RuntimeError(
                f"{job_name} compute exceeded its {timeout}s wall budget "
                f"and was killed ({unit}); last output: {tail!r}"
            ) from exc

        notify_started()
        if proc.stdout:
            log.debug("%s child stdout:\n%s", job_name, proc.stdout[-4000:])
        if proc.stderr:
            log.debug("%s child stderr:\n%s", job_name, proc.stderr[-4000:])

        if proc.returncode != 0 or not os.path.exists(out_path):
            tail = (proc.stderr or proc.stdout or "<no output>")[-2000:]
            if os.path.exists(out_path):
                # The child's own envelope names the cause (e.g. the
                # classified "memory limit exceeded"); prefer it over a
                # possibly-empty stderr tail.
                try:
                    with open(out_path, encoding="utf-8") as fh:
                        tail = str(json.load(fh).get("error") or tail)
                except (OSError, ValueError):
                    pass
            exit_signal_name: str | None = None
            if _died_by_signal(proc.returncode):
                try:
                    exit_signal_name = signal.Signals(-proc.returncode).name
                except ValueError:
                    exit_signal_name = f"SIG{-proc.returncode}"
            msg = (
                f"{job_name} subprocess failed (rc={proc.returncode}"
                f"{f', {exit_signal_name}' if exit_signal_name else ''}, "
                f"{unit}); last output: {tail!r}"
            )
            # INFRA-class: the child was signal-killed (SIGKILL/OOM, a
            # negative returncode) or exited without writing its result
            # envelope at all — no usable result survived. A positive nonzero
            # returncode WITH the envelope present (an unhandled-but-non-
            # fatal child exception that still exited normally) is the one
            # case that reaches this branch (via the OR's first arm) without
            # being infra-classifiable — stays a bare RuntimeError.
            if _died_by_signal(proc.returncode) or not os.path.exists(out_path):
                raise ChildKilledError(
                    msg,
                    exit_code=proc.returncode,
                    exit_signal=exit_signal_name,
                )
            raise RuntimeError(msg)

        with open(out_path, encoding="utf-8") as fh:
            payload = json.load(fh)

    if not payload.get("ok"):
        raise RuntimeError(f"{job_name} compute error ({unit}): {payload.get('error')}")
    return cast("dict[str, Any]", payload["result"])


# ── coverage anchors (surface-Pourbaix slice 1) ───────────────────────────


def coverage_anchor_key(config: dict[str, Any], *, slab_key: str | None = None) -> str:
    """Content address of an anchor set: everything that fixes *which slab,
    which adsorbates at which coverages, on which thermodynamic footing* —
    the config minus its ``mlip`` block (models pool under one key; the
    model tag is recorded per scan) — plus the engine version, like
    :func:`content_key`. The correction set rides in the config (an engine
    that records one does so under ``corrections``), so a correction flip
    changes the key.

    ``coverage.coverages`` is normalised to the theta values the engine
    will actually run on this slab (:func:`representable_coverages`) before
    hashing: the engine snaps each request to an integer count on the
    cell's ``n_top`` sites and reports the achieved ``n / n_top``, so two
    requests that differ only pre-snap — ``[0.25, 0.5, 0.75, 1.0]`` versus
    ``[2/9, 4/9, 7/9, 1]`` on a 9-site cell — are ONE anchor set and must
    pool under one key (gr482107).

    ``slab_key`` discriminates an *injected* slab (engine >= 0.25.0 honours
    ``cfg._prebuilt_slab``): the config's ``slab`` label no longer fixes the
    geometry — two doped candidates sharing it would otherwise pool anchors
    measured on different slabs. Pass a digest of the extxyz (the quest
    dispatch uses ``sha256`` of the exported bytes); same crystal → same
    key → twins still pool. ``None`` = label-built slab, the pre-0.25.0
    behaviour, and keys against it unchanged."""
    __version__ = _engine("__version__")

    cfg = _prep(config, None).to_dict()
    cfg.pop("mlip", None)
    cov = cfg.get("coverage")
    if isinstance(cov, dict):
        cov["coverages"] = representable_coverages(
            cov.get("coverages"), slab_top_sites(cfg)
        )
    canonical = json.dumps(cfg, sort_keys=True, separators=(",", ":"))
    payload = f"{canonical}\x00autocatpath=={__version__}"
    if slab_key:
        payload += f"\x00slab={slab_key}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def run_coverage_scan(
    config: dict[str, Any],
    model_index: int = 0,
    *,
    force_backend: str | None = None,
    slab_extxyz: str | None = None,
    seed: int | None = None,
    log: Any = print,
) -> CoverageScanResult:
    """Run catpath's ab-initio-thermodynamics coverage scan
    (``autocatpath.coverage.scan``) for the MLIP spec at ``model_index`` —
    the anchor generator of ``me692414`` slice 1.

    Without ``slab_extxyz`` the engine's scan builds its own clean slab
    from ``config.slab`` (element + facet). With it, the exported candidate
    slab is stamped through the same ``cfg._prebuilt_slab`` side channel
    the pathway pipeline uses (:func:`_stamp_slab`) — honoured by
    autocatpath >= 0.25.0, which relaxes each ``(adsorbate, coverage)`` on
    the injected geometry and records ``slab_source: injected`` plus a
    ``lattice_source`` in ``coverage.json``. Per-model selection mirrors
    :func:`run_seed_partial`: the scan itself only ever runs
    ``specs()[0]``, so the chosen spec is pinned onto the config before the
    call. JSON-safe return (:class:`CoverageScanResult`).

    ``corrections`` is what the SCAN records (``coverage.json``'s own
    ``corrections`` block), never the config's: on 0.24.0 the scan prices
    ``mu`` from the raw gas energies plus the thermo table only and applies
    neither the gas set nor the H* shift (those run in
    ``pipeline._corrections_plan`` at aggregation; catpath session,
    2026-10-07), so a 0.24.0 anchor is uncorrected whatever the config says
    and must be keyed as such — ``None`` until the engine applies and
    records them (the catpath brief's ask 2).

    ``seed`` goes to ``scan(seed=...)`` as a keyword, never into the
    config: one ``default_rng(seed)`` drives the engine's site order and
    adsorbate rattle (engine >= 0.30.0, which records it as
    ``coverage.json['seed']``), and keeping it out of the config keeps it
    out of :func:`coverage_anchor_key`, so the retries of one anchor set
    pool under one key (gr492112). ``None`` sends no keyword: the unseeded
    scan, and the only call an older engine accepts — the caller gates on
    :func:`coverage_seed_supported`.
    """
    __version__ = _engine("__version__")
    from autocatpath.calculators import resolve_backend
    from autocatpath.coverage import scan

    cfg = _prep(config, force_backend)
    specs = cfg.mlip.specs()
    if not (0 <= model_index < len(specs)):
        raise ValueError(
            f"model_index={model_index} out of range for {len(specs)} spec(s)"
        )
    backend, model = specs[model_index]
    resolved = resolve_backend(backend)
    if resolved != backend:
        log(f"backend: auto -> {resolved} (best installed ML potential)")
    prepared = _stamp_slab(cfg, slab_extxyz)
    c = copy.deepcopy(prepared.cfg)
    c.mlip.backend, c.mlip.model, c.mlip.models = resolved, model, []
    kw: dict[str, Any] = {} if seed is None else {"seed": seed}
    if coverage_geometry_supported():
        # per-point extxyz (gr540872); coverage_job stores it as
        # scan_geometry chunks and keeps it out of the job meta
        kw["keep_geometry"] = True
    data = scan(c, log=log, **kw)
    corrections = data.get("corrections")
    return {
        "model": str(
            data.get("model") or (f"{resolved}:{model}" if model else resolved)
        ),
        "model_index": model_index,
        "coverage": data,
        "engine_version": __version__,
        "corrections": corrections if isinstance(corrections, dict) else None,
    }


#: Default wall-clock bound (s) for a coverage scan child: a handful of
#: adsorbates × four coverages of single relaxes on one slab — minutes on
#: MACE, well inside the seed default.
_DEFAULT_COVERAGE_TIMEOUT_S = 3600


def run_coverage_scan_subprocess(
    config: dict[str, Any],
    model_index: int = 0,
    *,
    force_backend: str | None = None,
    slab_extxyz: str | None = None,
    seed: int | None = None,
    timeout: int = _DEFAULT_COVERAGE_TIMEOUT_S,
    cpuset: str | None = None,
) -> CoverageScanResult:
    """:func:`run_coverage_scan` in a fresh, killable child — the same
    ``python -m precis_pathway.runner`` entrypoint and isolation argument as
    :func:`run_seed_partial_subprocess` (gr191351: never load MACE/CUDA in
    the long-lived worker). ``slab_extxyz`` and ``seed`` ride the request
    envelope the same way the seed child's do."""
    request = {
        "mode": "coverage",
        "config": config,
        "model_index": model_index,
        "force_backend": force_backend,
        "slab_extxyz": slab_extxyz,
        "seed": seed,
    }
    result = _run_request_subprocess(
        request,
        timeout=timeout,
        cpuset=cpuset,
        job_name="surface_coverage_scan",
        unit=f"model_index={model_index}",
        prefix="autocatpath-coverage-",
    )
    return cast("CoverageScanResult", result)


# How long a terminal-branch reap will spin WNOHANG for a proven-done child to
# become reapable before giving up (see _reap_zombie). Short: it only has to
# cover normal exit/teardown, never a pathological libcuda hang.
_TERMINAL_REAP_WAIT_S = 1.0


#: Raw ``waitpid`` status of children THIS process reaped, by pid — lets the
#: no-envelope failure branch say how the child died (the detached ``Popen``
#: is discarded at submit, so nothing else keeps the returncode). Absent for
#: a child reaped by a prior worker generation or by init.
_REAPED_STATUS: dict[int, int] = {}
#: Insertion-ordered cap on :data:`_REAPED_STATUS` (oldest evicted); branches
#: that don't need the status also pop it.
_REAPED_STATUS_CAP = 256


def _exit_info(pid: int) -> dict[str, Any]:
    """``exit_code`` (negative = signal) and ``exit_signal`` (name, e.g.
    ``SIGKILL``) for a child this process reaped; ``{}`` when the status is
    unknown. Pops the entry."""
    status = _REAPED_STATUS.pop(pid, None)
    if status is None:
        return {}
    if os.WIFSIGNALED(status):
        signum = os.WTERMSIG(status)
        try:
            name = signal.Signals(signum).name
        except ValueError:
            name = f"SIG{signum}"
        return {"exit_code": -signum, "exit_signal": name}
    if os.WIFEXITED(status):
        return {"exit_code": os.WEXITSTATUS(status)}
    return {}


_WARNING_LINE_RE = re.compile(r"\b(Deprecation|User|Future)Warning\b")


def _stderr_tail(scratch_dir: str, max_lines: int = 40) -> str:
    """Last ``max_lines`` of ``stderr.log`` with warning noise removed.

    Drops lines naming a Deprecation/User/FutureWarning plus the indented
    source line python prints under each (``warnings.warn(`` and friends),
    so a crash or kill is not buried: the 2026-10 seed failures' raw 2000-char
    tail was warnings only. ``""`` when stderr is absent or all noise."""
    try:
        with open(
            os.path.join(scratch_dir, "stderr.log"), encoding="utf-8", errors="replace"
        ) as fh:
            lines = fh.read().splitlines()
    except OSError:
        return ""
    kept: list[str] = []
    skip_continuation = False
    for line in lines:
        if _WARNING_LINE_RE.search(line):
            skip_continuation = True
            continue
        if skip_continuation and line.startswith((" ", "\t")):
            continue
        skip_continuation = False
        if line.strip():
            kept.append(line)
    return "\n".join(kept[-max_lines:])


def _reap_zombie(pid: int, *, wait_s: float = 0.0) -> bool:
    """``os.waitpid(pid, WNOHANG)`` reap, optionally spun up to ``wait_s``.

    :func:`submit_seed_partial_detached` discards its ``Popen`` right after
    spawning — nothing else ever calls ``.wait()``/``.poll()`` on that PID.
    Without an explicit reap, the child sits ``<defunct>`` in the
    submitting process's table forever — the common succeeding-job case,
    not a rare failure — so this runs on EVERY terminal branch of
    :func:`poll_seed_partial_detached`, not just the crash one.

    ``wait_s`` bounds a short retry spin, never an unbounded block:

    * **liveness** probe (:func:`_process_alive`) uses default ``0.0``: a
      single WNOHANG probe that must never stall on a still-running
      child; not-yet-a-zombie reads as "not reaped", falls through to
      ``kill(pid, 0)``.
    * **terminal** branch of :func:`poll_seed_partial_detached` passes a
      small ``wait_s``: a parsed ``result.json`` envelope (written via
      ``os.replace`` as the child's LAST act, :func:`_subprocess_main`)
      proves it's exiting, but is visible before the child is actually a
      reapable zombie — a plain WNOHANG would lose that race and leak the
      ``<defunct>``. Spinning WNOHANG for bounded ``wait_s`` reaps it
      deterministically.

    ``wait_s`` is a SHORT cap, not full ``os.waitpid(pid, 0)``: a
    MACE/CUDA child can pathologically hang in driver/interpreter
    teardown AFTER writing its envelope (gr191351's "spins in ``libcuda``
    for hours" class, cf. :func:`run_seed_partial_subprocess`), and this
    runs inside the single-threaded ``run_ssh_node_pass`` poll loop whose
    own deadline check fires BEFORE ``poll()`` — an unbounded wait here
    would freeze that worker generation un-killably. On timeout: leave
    the zombie (reaped when the worker recycles) — one leaked
    ``<defunct>`` beats a frozen loop.

    Returns ``True`` if THIS call reaped the child, ``False`` if still
    running when the spin gave up, or ``ChildProcessError``/ECHILD (not
    our child — a restarted worker generation, or already reaped; either
    way an orphaned zombie reparents to init/a subreaper and gets reaped
    there)."""
    import os
    import time

    deadline = time.monotonic() + wait_s
    while True:
        try:
            reaped_pid, _status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return False
        if reaped_pid == pid:
            _REAPED_STATUS.pop(pid, None)  # pid reuse: never report a stale one
            _REAPED_STATUS[pid] = _status
            while len(_REAPED_STATUS) > _REAPED_STATUS_CAP:
                del _REAPED_STATUS[next(iter(_REAPED_STATUS))]
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)


def _process_alive(pid: int) -> bool:
    """Liveness probe that reaps a same-process zombie (:func:`_reap_zombie`)
    before falling back to the cross-process ``kill(pid, 0)`` signal-0
    probe — see :func:`_reap_zombie` for why the reap matters: a bare
    ``os.kill(pid, 0)`` on an un-reaped zombie still succeeds (the kernel
    keeps the process-table entry until it's reaped), so without the reap
    attempt first this would misreport "running" forever for a same-process
    child that already exited."""
    import os

    if _reap_zombie(pid):
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # Signal permitted-but-blocked (pid owned by another user's
        # process) reads as "alive" — same reused-pid caveat the callers'
        # docstrings note; the wall-clock deadline bounds it regardless.
        return True


def submit_seed_partial_detached(
    config: dict[str, Any],
    seed: int,
    model_index: int,
    *,
    force_backend: str | None = None,
    slab_extxyz: str | None = None,
    work_dir: str | None = None,
    cpuset: str | None = None,
    only_steps: Sequence[str] | None = None,
) -> DetachedHandle:
    """Launch :func:`run_seed_partial` in a DETACHED child — the ssh_node
    ``submit`` half of the detached submit/poll protocol (gr187627). Where
    :func:`run_seed_partial_subprocess` blocks the caller for the run's
    whole duration, this returns almost immediately: it writes the request
    file, spawns the same child entrypoint (:func:`_child_cmd`) via
    ``Popen`` in its own session (``start_new_session=True`` — the child
    becomes its own process-group leader, so
    :func:`kill_seed_partial_detached` can reach everything it spawns, not
    just its immediate PID — the same isolation
    :func:`run_seed_partial_subprocess`'s docstring explains for gr191351),
    and returns a handle WITHOUT waiting on it.

    The scratch dir is a PERSISTENT ``tempfile.mkdtemp`` (not the blocking
    sibling's context-managed ``TemporaryDirectory`` — it must outlive this
    call so a LATER pass's :func:`poll_seed_partial_detached` can still find
    ``result.json``, potentially after a worker restart; the compute
    survives independent of the worker, per ``ssh_node``'s re-adopt note).
    Cleanup happens inside :func:`poll_seed_partial_detached` once the job
    reaches a terminal state, or inside :func:`kill_seed_partial_detached`
    on a wall-clock kill — never here.

    Returns the JSON-serialisable handle
    ``{"pid", "pgid", "dir", "started_at", "boot_id", "start_time"}``
    persisted onto ``meta.compute_handle`` by the executor. The Linux
    identity is captured on the spawning node; an unavailable identity
    leaves the handle ineligible for orphan reaping.
    """
    request = {
        "config": config,
        "seed": seed,
        "model_index": model_index,
        "force_backend": force_backend,
        "slab_extxyz": slab_extxyz,
        "only_steps": list(only_steps) if only_steps else None,
    }
    return _spawn_detached(
        request, prefix="autocatpath-seed-", work_dir=work_dir, cpuset=cpuset
    )


def submit_kinetics_job_detached(
    config: dict[str, Any],
    results: dict[str, Any],
    *,
    work_dir: str | None = None,
    cpuset: str | None = None,
) -> DetachedHandle:
    """Launch the ``autocatpath_kinetics`` compute (TPD check, kinetics
    re-solve, (T, p_total) sweep — :func:`precis_pathway.kinetics_job.compute`)
    in a DETACHED child, the same protocol as
    :func:`submit_seed_partial_detached`: the handle goes to
    ``meta.compute_handle``, :func:`poll_seed_partial_detached` reads the
    ``result.json`` envelope (``{"results": <kinetics_* keys>, "notes":
    [<job_event lines>]}``). ``results`` carries only the inputs the engine
    reads (``nodes``/``edges``/``score``/``thermo``)."""
    request = {"mode": "kinetics_job", "config": config, "results": results}
    return _spawn_detached(
        request, prefix="autocatpath-kinjob-", work_dir=work_dir, cpuset=cpuset
    )


def submit_modes_job_detached(
    units: list[dict[str, Any]],
    *,
    work_dir: str | None = None,
    cpuset: str | None = None,
) -> DetachedHandle:
    """Launch the ``autocatpath_modes`` compute
    (:func:`precis_pathway.modes_job.run_compute`) in a DETACHED child, the
    same protocol as :func:`submit_seed_partial_detached`."""
    request = {"mode": "modes_job", "units": units}
    return _spawn_detached(
        request, prefix="autocatpath-modes-", work_dir=work_dir, cpuset=cpuset
    )


def is_cuda_oom(error: BaseException | str) -> bool:
    """Whether ``error`` (an exception, or the ``Type: message`` text
    :func:`measure_unit_modes` keeps of one) is torch out of GPU memory. Read
    from the message: an allocation raises ``OutOfMemoryError`` ("CUDA out of
    memory"), the driver raises ``AcceleratorError`` ("CUDA error: out of
    memory"), and that second type carries every other CUDA error too."""
    text = str(error).lower()
    return "cuda" in text and "out of memory" in text


def modes_calculator(
    unit: dict[str, Any], calcs: dict[str, Any], *, device: str | None = None
) -> tuple[Any, Any]:
    """``(calculator, config)`` for one seed unit of the modes job: the model
    that seed ran, one loaded calculator per model and device across the job.
    ``device`` replaces the config's ``mlip.device``."""
    from autocatpath.calculators import make_calculator, resolve_backend

    cfg = _prep(unit["config"], unit.get("force_backend"))
    backend, model = cfg.mlip.specs()[int(unit.get("model_index") or 0)]
    backend = resolve_backend(backend)
    cfg.mlip.backend, cfg.mlip.model, cfg.mlip.models = backend, model, []
    if device:
        cfg.mlip.device = device
    tag = f"{backend}:{model}@{cfg.mlip.device}"
    if tag not in calcs:
        calcs[tag] = make_calculator(cfg.mlip)
    return calcs[tag], cfg


def measure_unit_modes(
    unit: dict[str, Any], calc: Any, cfg: Any
) -> tuple[dict[str, Any], dict[str, str]]:
    """The engine's normal-mode measurement on each stored geometry of one seed
    unit: ``({state: measurement}, {state: failure})``."""
    from ase.io import read as ase_read
    from autocatpath.thermo import vib_correction

    vib: dict[str, Any] = {}
    failed: dict[str, str] = {}
    for name, extxyz in (unit.get("structures") or {}).items():
        try:
            atoms: Any = ase_read(io.StringIO(extxyz), format="extxyz")
            vib[name] = vib_correction(
                atoms,
                calc,
                int(atoms.info["n_slab"]),
                cfg.conditions.temperature,
                cfg.thermo.freq_floor,
            )
        except Exception as exc:
            failed[name] = f"{type(exc).__name__}: {exc}"
    return vib, failed


def _spawn_detached(
    request: dict[str, Any],
    *,
    prefix: str,
    work_dir: str | None,
    cpuset: str | None,
) -> DetachedHandle:
    """Write ``request`` to a persistent scratch dir and spawn the child
    entrypoint (:func:`_child_cmd`) in its own session; shared by the seed
    and kinetics-job submits. Returns the handle without waiting."""
    import json as _json
    import os
    import subprocess
    import tempfile
    import time
    from pathlib import Path

    scratch = work_dir or tempfile.mkdtemp(prefix=prefix)
    req_path = os.path.join(scratch, "request.json")
    out_path = os.path.join(scratch, "result.json")
    with open(req_path, "w", encoding="utf-8") as fh:
        _json.dump(request, fh)

    cmd = _pinned_cmd(_child_cmd(req_path, out_path), cpuset)
    with (
        open(os.path.join(scratch, "stdout.log"), "wb") as out_fh,
        open(os.path.join(scratch, "stderr.log"), "wb") as err_fh,
    ):
        proc = subprocess.Popen(
            cmd,
            stdout=out_fh,
            stderr=err_fh,
            start_new_session=True,
        )
    # start_new_session=True makes the child its own session/process-group
    # leader, so its pgid is its pid — no separate os.getpgid round-trip.
    handle: DetachedHandle = {
        "pid": proc.pid,
        "pgid": proc.pid,
        "dir": scratch,
        "started_at": time.time(),
    }
    try:
        boot_id = (
            Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        )
        # comm (field 2) can contain spaces and ')'; fields after its final
        # ')' start at field 3, so starttime (field 22) is offset 19.
        stat = Path(f"/proc/{proc.pid}/stat").read_text(encoding="utf-8")
        start_time = int(stat.rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError, UnicodeError):
        # The child may already have exited, or /proc may be unavailable.
        # Never lose its handle just because identity cannot be established.
        log.warning("autocatpath_seed: cannot read identity of child %s", proc.pid)
    else:
        handle["boot_id"] = boot_id
        handle["start_time"] = start_time
    return handle


def poll_seed_partial_detached(
    handle: DetachedHandle, *, defer_cleanup: bool = False
) -> PollResult:
    """Poll one detached submit — the ssh_node ``poll`` half.

    Checks ``result.json`` FIRST: a child that wrote its envelope and exited
    in the same instant must resolve to done/failed, not a stale "running"
    read of a pid that's already gone. ``_subprocess_main`` writes it
    atomically (``result.json.tmp`` + ``os.replace``), so an EXISTING
    ``result.json`` should always be a complete, parseable envelope — an
    unreadable file is therefore treated as a race/defense-in-depth case,
    not the normal failure path: fall back to PID liveness
    (:func:`_process_alive`) instead of terminalizing outright, so a poll
    that somehow still landed mid-write (or hit any other transient read
    glitch) doesn't misclassify a genuinely still-running job as failed.
    Only when the file is absent AND the process is dead does "no envelope"
    itself mean an infra failure (the child crashed before it could write
    one). A reused pid racing back to life in either gap would misread as
    "running" — accepted per the design brief: ``ssh_node``'s wall-clock
    deadline (:func:`kill_seed_partial_detached`) bounds it regardless.

    Every terminal branch reaps the child (:func:`_reap_zombie`) before
    returning — not just the crash path: the succeeding-job path is the
    COMMON one, so skipping the reap there would leave a ``<defunct>``
    zombie per job the fan-out runs, exhausting the worker's process table
    over enough jobs.

    Returns one of ``{"state": "running"}``,
    ``{"state": "done", "result": <run_seed_partial output>, "tail": ...}``,
    or ``{"state": "failed", "error": ..., "tail": ..., "infra": <bool, only
    on the no-envelope branch>}``. FAILED states remove the scratch dir
    (best-effort) after extracting what they need — unless
    ``defer_cleanup=True``, where the caller removes it via
    :func:`finalize_seed_partial_detached` once the job's completion stamp
    has landed (gr496403); the DONE state leaves it
    in place until the caller has persisted the result and calls
    :func:`finalize_seed_partial_detached` — a persist failure must be
    retryable, not a permanent loss of a finished run.
    """
    import json as _json
    import os

    scratch = handle["dir"]
    pid = handle["pid"]
    out_path = os.path.join(scratch, "result.json")

    if os.path.exists(out_path):
        try:
            with open(out_path, encoding="utf-8") as fh:
                payload = _json.load(fh)
        except (OSError, ValueError) as exc:
            # Defense-in-depth (see docstring): still alive -> keep polling,
            # no reap/cleanup (nothing has exited yet); dead with an
            # unreadable file -> a genuine infra failure.
            if _process_alive(pid):
                return {"state": "running"}
            # Annotated (not just the terminal no-envelope branch below):
            # every other ``result =`` rebinding in this function is a bare
            # reassignment of the SAME name, and mypy only allows one
            # explicit annotation per name per function — so this one decl
            # widens the inferred type for all of them, letting each
            # branch's own subset of PollResult's (``total=False``) optional
            # keys coexist without a per-branch cast.
            result: PollResult = {
                "state": "failed",
                "error": f"result.json unreadable: {exc}",
                "tail": _tail_logs(scratch),
            }
            _REAPED_STATUS.pop(pid, None)
            if not defer_cleanup:
                _cleanup_detached(scratch, failed=True)
            return result
        # Envelope parsed cleanly -> the child is done one way or another;
        # reap now, on the SUCCEEDING branch too, or it never happens. A bare
        # WNOHANG would usually observe the envelope (the child's last act)
        # pre-zombie, no-op, and leak the <defunct>; a short bounded spin
        # reaps it deterministically without risking an unbounded block on a
        # slow-teardown child in the poll loop (see _reap_zombie).
        _reap_zombie(pid, wait_s=_TERMINAL_REAP_WAIT_S)
        _REAPED_STATUS.pop(pid, None)  # envelope branches don't use the status
        if payload.get("ok"):
            # Grab the tail BEFORE cleanup wipes the scratch dir — the
            # success path otherwise discards the child's stdout/stderr
            # entirely. The 4000-char budget (the run_log chunk budget
            # seed_job caps at) is now the shared default: the failure
            # branches used to take a terser one, which had it backwards —
            # a successful run's log is the one nobody reads.
            # NO cleanup here: the caller hasn't persisted the result yet.
            # Deleting the scratch dir before the DB write once turned a
            # failed persist into a permanent loss — the next poll found a
            # dead pid with no envelope and misclassified 48 finished seeds
            # as ``infra:child-killed``. The envelope stays on disk until
            # the caller confirms persistence via
            # :func:`finalize_seed_partial_detached`; re-polling this branch
            # is idempotent (:func:`_reap_zombie` tolerates ECHILD).
            return {
                "state": "done",
                "result": payload["result"],
                "tail": _tail_logs(scratch),
            }
        result = {
            "state": "failed",
            "error": str(payload.get("error")),
            "tail": _tail_logs(scratch),
        }
        if not defer_cleanup:
            _cleanup_detached(scratch, failed=True)
        return result

    if _process_alive(pid):
        return {"state": "running"}

    # _process_alive already reaped it (if it was ours to reap) as part of
    # determining "dead" — no separate _reap_zombie call needed here.
    # INFRA-class (parked-leaf-recovery, docs/backlog/
    # parked-leaf-recovery.md): the child exited without writing its result
    # envelope at all — the ``ChildKilledError`` condition, just observed
    # from the detached (no captured returncode) side rather than raised —
    # ``"infra": True`` tells ``seed_job._poll`` to pass
    # ``open_tag="infra:child-killed"`` through to ``ctx.record_failure``.
    # The error text names ``exit_code``/``exit_signal`` EVERY time
    # (gr522921): the structured keys exist only when THIS process reaped
    # the child — after a worker restart the reparented child's status is
    # gone, which used to leave the failure text silent on how it died.
    info = _exit_info(pid)
    if info:
        exit_code: Any = info.get("exit_code", "unknown")
        exit_signal: Any = info.get("exit_signal", "none")
    else:
        exit_code = exit_signal = "unknown"
    result = {
        "state": "failed",
        "error": (
            "child process exited without writing result.json "
            f"(exit_code={exit_code}, exit_signal={exit_signal})"
        ),
        "tail": _tail_logs(scratch),
        "stderr_tail": _stderr_tail(scratch),
        "infra": True,
    }
    if "exit_code" in info:
        result["exit_code"] = info["exit_code"]
    if "exit_signal" in info:
        result["exit_signal"] = info["exit_signal"]
    if not defer_cleanup:
        _cleanup_detached(scratch, failed=True)
    return result


def _reaggregate(values: Iterable[Any], tol: float) -> dict[str, Any]:
    """``Estimate.as_dict()`` rebuilt from a SUBSET of pooled ``values`` —
    mirrors ``autocatpath.uncertainty.aggregate`` field for field (a NaN
    mean and ``no_samples`` on empty, never a fabricated 0.0) so a
    per-minimum re-pool lands the same serialized shape the engine
    produces, without importing the engine here. ``tol`` is the same
    ``energy_thresh`` the pool was originally aggregated under, so a
    re-pooled subset keeps identical ``low_confidence`` semantics."""
    vals = [
        float(v)
        for v in values
        if isinstance(v, int | float)
        and not isinstance(v, bool)
        and math.isfinite(float(v))
    ]
    if not vals:
        return {
            "mean": float("nan"),
            "std": float("nan"),
            "n": 0,
            "values": [],
            "low_confidence": True,
            "reasons": ["no_samples"],
        }
    mean = sum(vals) / len(vals)
    std = (
        math.sqrt(sum((v - mean) ** 2 for v in vals) / (len(vals) - 1))
        if len(vals) > 1
        else 0.0
    )
    return {
        "mean": mean,
        "std": std,
        "n": len(vals),
        "values": vals,
        "low_confidence": std > tol or len(vals) < 2,
        "reasons": [
            r
            for r, hit in (
                ("insufficient_samples", len(vals) < 2),
                ("spread", std > tol),
            )
            if hit
        ],
    }


def _energy_thresh(cfg: Any) -> float:
    """``cfg.search.energy_thresh`` — the spread tolerance
    ``aggregate_partials`` pooled node energies, barriers and delta_e
    under; :func:`_reaggregate` needs it to re-pool a subset of the
    pooled ``values`` with identical ``low_confidence`` semantics."""
    thresh = getattr(getattr(cfg, "search", None), "energy_thresh", None)
    return (
        float(thresh)
        if isinstance(thresh, int | float) and not isinstance(thresh, bool)
        else 0.0
    )


def _endpoint_minima_payload(
    results: Results,
    seed_results: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, str], dict[str, Any], dict[str, Any]]:
    """Per-minimum state entries and per-minimum barriers (gr593139).

    Clustering the pooled ``endpoint_identity`` records by fingerprint
    gives each ``(state, minimum)`` a label — ``m0`` is the basin (the
    lowest-energy minimum; energy is the tie-break only). Every
    NON-basin minimum whose seeds carried geometries becomes its own
    relaxed-site state entry ``<state>@<mK>`` in the returned ``extra``
    extxyz map — the site label the relaxed geometry earned; the basin
    keeps the canonical state name. And every step's barrier is
    regrouped by the ``(reactant-min, product-min)`` pair each seed's
    endpoints sat in — ``m0->m1`` rides different geometry than
    ``m0->m0`` — pooled per pair, so the artifact answers "what barrier
    does THIS minimum give", the half of the ruling a pooled edge
    cannot. An unprovable landing (no fingerprint) groups under ``?``.

    The pair for a step is judged on the STEP's own
    ``endpoint_identity`` record — a state can relax differently on
    adjacent steps. All step-specific landings survive clustering. The
    lowest landing remains the fallback only for a step the records never
    fingerprinted.

    Only ``model_index == 0`` units count — they alone collect geometry
    (:func:`run_seed_partial`), so their energies, barriers and
    fingerprints sit on one potential's scale and grouping them is
    meaningful. Records stamped to another model are excluded; an
    unstamped record counts (freshly aggregated per-seed records can
    predate model stamping). Returns ``(extra_extxyz, block, wiring)``
    — ``({}, {}, {})`` when no geometry model or minima can be resolved;
    ``wiring`` feeds :func:`_wire_minima_network`, which writes the same
    split into the network the artifact's consumers actually read.
    """
    from precis.utils import trust_gate

    records = [r for r in getattr(results, "trust", None) or () if isinstance(r, dict)]
    units = [r for r in seed_results if r.get("model_index") == 0]
    if not records or not units:
        return {}, {}, {}
    tag = next(
        (
            u.get("model")
            for u in units
            if isinstance(u.get("model"), str) and u.get("model")
        ),
        None,
    )
    recs0 = (
        records
        if tag is None
        else [r for r in records if r.get("model") in (None, tag)]
    )
    scope: tuple[None, set[str]] = (None, set())  # mint-time: the whole network
    minima = trust_gate.endpoint_minima(recs0, scope, model=None)
    if not minima:
        return {}, {}, {}

    idents: dict[Any, list[dict[str, Any]]] = {}
    for r in recs0:
        if r.get("check") == "endpoint_identity" and r.get("state"):
            idents.setdefault(r["state"], []).append(r)
    # fingerprint -> "mK" — the trust view's own ordinal labels, so a
    # ``NO2@m1`` entry names the same minimum the endpoint table prints.
    labels = {s: trust_gate.minimum_ordinals(rs) for s, rs in idents.items()}

    # The seed's lowest landing as a legacy fallback and, for barrier-pair assignment, the
    # STEP-specific landing: ``(state, step, seed) -> (fingerprint, e)``.
    collapsed: dict[tuple[Any, Any], tuple[Any, float]] = {}
    for state, groups in minima.items():
        for fp, members in groups.items():
            for landing, energy in members.items():
                seed = landing[0] if isinstance(landing, tuple) else landing
                cur = collapsed.get((state, seed))
                if cur is None or energy < cur[1]:
                    collapsed[(state, seed)] = (fp, energy)
    step_fp: dict[tuple[Any, Any, Any], tuple[Any, float]] = {}
    for r in recs0:
        if r.get("check") != "endpoint_identity" or not r.get("state"):
            continue
        step = r.get("step")
        rec_seed = r.get("seed")
        if not step or not isinstance(rec_seed, int) or isinstance(rec_seed, bool):
            continue
        ev = r.get("evidence")
        if not isinstance(ev, Mapping):
            continue
        e = ev.get("e_eV")
        if not isinstance(e, int | float) or isinstance(e, bool):
            continue
        fp_key = (r["state"], step, rec_seed)
        cur = step_fp.get(fp_key)
        if cur is None or float(e) < cur[1]:
            step_fp[fp_key] = (ev.get("fingerprint"), float(e))

    _missing: Any = object()

    def landing_fp(state: Any, seed: Any, step: Any = None) -> Any:
        """The fingerprint this seed's endpoint on ``step`` landed on —
        the step's own identity record first (the same state can relax
        differently on adjacent steps), else the seed's collapsed
        lowest-energy pick. ``_missing`` when nothing is recorded;
        ``None`` is a measured-but-unfingerprinted landing."""
        if step is not None:
            got = step_fp.get((state, step, seed))
            if got is not None:
                return got[0]
        fallback = collapsed.get((state, seed))
        return fallback[0] if fallback is not None else _missing

    def landing_label(state: Any, seed: Any, step: Any = None) -> str:
        fp = landing_fp(state, seed, step)
        if fp is _missing:
            return "?"
        return labels.get(state, {}).get(fp, "?")

    extra: dict[str, str] = {}
    states_block: dict[str, Any] = {}
    basins: dict[Any, Any] = {}
    for state, groups in minima.items():
        real = {fp: m for fp, m in groups.items() if fp is not None}
        basin = min(real, key=lambda fp: min(real[fp].values()), default=None)
        basins[state] = basin
        per: dict[str, Any] = {}
        for fp, members in groups.items():
            label = labels.get(state, {}).get(fp, "?")
            entry: dict[str, Any] = {
                "seeds": sorted({k[0] if isinstance(k, tuple) else k for k in members}),
                "e_eV": min(members.values()),
            }
            if fp is not None:
                entry["fingerprint"] = fp
                entry["basin"] = fp == basin
            if fp is not None and fp != basin:
                name = f"{state}@{label}"
                entry["state_entry"] = name
                # The minimum's lowest-energy collected geometry.
                best_geo: tuple[float, str] | None = None
                for unit in units:
                    geo = (unit.get("structures") or {}).get(state)
                    if (
                        any(
                            unit.get("seed") == (k[0] if isinstance(k, tuple) else k)
                            for k in members
                        )
                        and isinstance(geo, Mapping)
                        and isinstance(geo.get("extxyz"), str)
                    ):
                        geo_energy = geo.get("energy")
                        rank = (
                            float(geo_energy)
                            if isinstance(geo_energy, int | float)
                            and not isinstance(geo_energy, bool)
                            and math.isfinite(float(geo_energy))
                            else float("inf")
                        )
                        if best_geo is None or rank < best_geo[0]:
                            best_geo = (rank, geo["extxyz"])
                if best_geo is not None:
                    extra[name] = best_geo[1]
            per[label] = entry
        states_block[str(state)] = per

    pairs: dict[str, dict[str, dict[str, Any]]] = {}
    pair_members: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
    for i, unit in enumerate(seed_results):
        if unit.get("model_index") != 0:
            continue
        steps = (unit.get("partial") or {}).get("steps") or {}
        for step, ent in steps.items():
            if not isinstance(ent, Mapping):
                continue
            useed = unit.get("seed")
            a_fp = landing_fp(ent.get("reactant"), useed, step)
            b_fp = landing_fp(ent.get("product"), useed, step)
            a_lab = landing_label(ent.get("reactant"), useed, step)
            b_lab = landing_label(ent.get("product"), useed, step)
            pair = f"{a_lab}->{b_lab}"
            member = pair_members.setdefault(str(step), {}).setdefault(
                (a_lab, b_lab),
                {
                    "a_fp": None if a_fp is _missing else a_fp,
                    "b_fp": None if b_fp is _missing else b_fp,
                    "idxs": [],
                },
            )
            member["idxs"].append(i)
            bucket = pairs.setdefault(str(step), {}).setdefault(
                pair, {"seeds": set(), "barrier": [], "delta_e": []}
            )
            if isinstance(useed, int):
                bucket["seeds"].add(useed)
            for key in ("barrier", "delta_e"):
                value = ent.get(key)
                if (
                    isinstance(value, int | float)
                    and not isinstance(value, bool)
                    and math.isfinite(float(value))
                ):
                    bucket[key].append(float(value))
    barriers_block = {
        step: {
            pair: {
                "seeds": sorted(b["seeds"]),
                "n": len(b["seeds"]),
                "barrier": (
                    sum(b["barrier"]) / len(b["barrier"]) if b["barrier"] else None
                ),
                "barrier_std": (
                    math.sqrt(
                        sum(
                            (v - sum(b["barrier"]) / len(b["barrier"])) ** 2
                            for v in b["barrier"]
                        )
                        / len(b["barrier"])
                    )
                    if len(b["barrier"]) > 1
                    else 0.0
                ),
                "delta_e": (
                    sum(b["delta_e"]) / len(b["delta_e"]) if b["delta_e"] else None
                ),
            }
            for pair, b in by_pair.items()
        }
        for step, by_pair in pairs.items()
        if by_pair
    }
    block: dict[str, Any] = {"model": tag, "states": states_block}
    if barriers_block:
        block["barriers"] = barriers_block
    wiring = {
        "minima": minima,
        "labels": labels,
        "basin": basins,
        "pair_members": pair_members,
    }
    return extra, block, wiring


def _link_stats(link: dict[str, Any], bar: Any, de: Any) -> None:
    """Re-stamp a ``graph_json`` link's flat fields from re-pooled
    Estimate dicts — the same fields ``build_graph`` writes
    (``barrier``/``delta_e`` means, ``*_std``, ``low_confidence`` and
    ``trust_reasons``). A ``None`` estimate leaves that key alone, so a
    link keeps the pooled number for whatever didn't re-pool."""
    low = False
    if isinstance(bar, dict):
        link["barrier"] = bar.get("mean")
        link["barrier_std"] = bar.get("std")
        low = bool(bar.get("low_confidence"))
    if isinstance(de, dict):
        link["delta_e"] = de.get("mean")
        link["delta_e_std"] = de.get("std")
        low = low or bool(de.get("low_confidence"))
    link["low_confidence"] = low
    reasons = list(
        dict.fromkeys(
            list((bar or {}).get("reasons") or [])
            + list((de or {}).get("reasons") or [])
        )
    )
    if reasons:
        link["trust_reasons"] = reasons
    else:
        link.pop("trust_reasons", None)


def _wire_minima_results(
    results: Results,
    seed_results: Sequence[Mapping[str, Any]],
    wiring: Mapping[str, Any],
    *,
    energy_thresh: float,
) -> None:
    """Separate measured minima before the engine computes any summaries."""
    if not wiring:
        return
    from autocatpath.uncertainty import Estimate

    payload: dict[str, Any] = {
        "nodes": {name: est.as_dict() for name, est in results.node_energies.items()},
        "edges": [
            {k: v.as_dict() if isinstance(v, Estimate) else v for k, v in edge.items()}
            for edge in results.edges
        ],
    }
    _wire_minima_network(payload, {}, seed_results, wiring, energy_thresh=energy_thresh)
    results.node_energies = {
        name: Estimate(**est) for name, est in payload["nodes"].items()
    }
    results.edges = [
        {
            k: Estimate(**v)
            if k in ("barrier", "delta_e") and isinstance(v, dict)
            else v
            for k, v in edge.items()
        }
        for edge in payload["edges"]
    ]
    # Site variants retain the canonical state's stoichiometry for CHE and
    # gas-ledger labels; their energy and connectivity come from the landing.
    for name in results.node_energies:
        if name in results.ledgers or "@" not in name:
            continue
        base = name.rsplit("@", 1)[0]
        if base in results.ledgers:
            results.ledgers[name] = results.ledgers[base]


def _wire_minima_network(
    results_json: dict[str, Any],
    graph_json: dict[str, Any],
    seed_results: Sequence[Mapping[str, Any]],
    wiring: Mapping[str, Any],
    *,
    energy_thresh: float,
) -> None:
    """Write the per-minimum split into the CONSUMED network (gr593139).

    The sidecar block :func:`_endpoint_minima_payload` returns describes
    the minima; this rewrites the ``results_json``/``graph_json`` that
    ``_dispatch_common.summarize``, ``run_kinetics`` and every
    results.json consumer actually read, so a demoted endpoint split is
    followed by a network that stops mixing measurements of different
    questions:

    * each non-basin fingerprinted minimum becomes its own
      ``<state>@<mK>`` node, pooled over the seeds that landed there —
      the same state entry the ``extra`` extxyz map names;
    * each measured non-basin minimum pair becomes its own reaction
      edge ``<a>[@<mX>]-><b>[@<mY>]`` pooled over just that pair's
      seeds — ``m0->m1`` is a different barrier than ``m0->m0``;
    * the canonical state/edge re-pools to what is left — the basin
      pair plus every landing that can't be proven distinct
      (unfingerprinted ``?`` landings and the other models' units;
      the same fail-closed rule as the trust gate, never a fabricated
      basin measurement).

    Subsetting the serialized ``values`` pools (never the raw partials)
    keeps the corrections ``aggregate_partials`` already folded in, and
    a length mismatch between a pool and the measurable units leaves
    that entry pooled rather than mislabelled.
    """
    if not isinstance(results_json, dict) or not wiring:
        return
    minima = wiring.get("minima") or {}
    labels = wiring.get("labels") or {}
    basins = wiring.get("basin") or {}
    pair_members = wiring.get("pair_members") or {}
    split: dict[Any, set] = {
        state: {fp for fp in groups if fp is not None and fp != basins.get(state)}
        for state, groups in minima.items()
    }

    def _partial(unit: Mapping[str, Any]) -> Mapping[str, Any]:
        partial = unit.get("partial")
        return partial if isinstance(partial, Mapping) else {}

    nodes = results_json.get("nodes")
    if isinstance(nodes, dict):
        for state, groups in minima.items():
            fps = split.get(state)
            est = nodes.get(state)
            if not fps or not isinstance(est, dict):
                continue
            values = est.get("values")
            if not isinstance(values, list):
                continue
            measuring = [
                i
                for i, u in enumerate(seed_results)
                if state in (_partial(u).get("states") or {})
            ]
            if len(measuring) != len(values):
                continue
            pos = {ui: k for k, ui in enumerate(measuring)}
            assigned: set[int] = set()
            per_minimum: dict[Any, dict[Any, float]] = {}
            for fp, members in groups.items():
                for landing, energy in members.items():
                    seed = landing[0] if isinstance(landing, tuple) else landing
                    for i in measuring:
                        unit = seed_results[i]
                        if unit.get("model_index") != 0 or unit.get("seed") != seed:
                            continue
                        assigned.add(i)
                        raw = _partial(unit)["states"][state]
                        # The pooled value already includes thermo/ledger
                        # corrections. Apply that same offset to this step's
                        # endpoint, which need not be the seed's state pick.
                        value = energy + values[pos[i]] - raw
                        sample_map = per_minimum.setdefault(fp, {})
                        sample_map[seed] = min(sample_map.get(seed, value), value)
            canonical = [values[pos[i]] for i in measuring if i not in assigned]
            for fp, by_seed in per_minimum.items():
                samples = list(by_seed.values())
                if fp not in fps:
                    canonical.extend(samples)
                    continue
                label = (labels.get(state) or {}).get(fp)
                if not label:
                    continue
                nodes[f"{state}@{label}"] = _reaggregate(samples, energy_thresh)
            nodes[state] = _reaggregate(canonical, energy_thresh)

    edges = results_json.get("edges")
    edge_by_name = {e.get("name"): e for e in edges or [] if isinstance(e, dict)}
    gnodes = graph_json.get("nodes") if isinstance(graph_json, dict) else None
    glinks = graph_json.get("links") if isinstance(graph_json, dict) else None
    link_by_name = {l.get("name"): l for l in glinks or [] if isinstance(l, dict)}
    new_edges: list[dict[str, Any]] = []
    new_links: list[dict[str, Any]] = []
    removed_steps: set[str] = set()
    for step, by_pair in pair_members.items():
        edge = edge_by_name.get(step)
        if not isinstance(edge, dict):
            continue
        reactant, product = edge.get("reactant"), edge.get("product")
        moved_pairs: dict[tuple[str, str], dict[str, Any]] = {}
        for (a_lab, b_lab), info in by_pair.items():
            a_split = info.get("a_fp") in split.get(reactant, ())
            b_split = info.get("b_fp") in split.get(product, ())
            if not (a_split or b_split):
                continue
            moved_pairs[(a_lab, b_lab)] = {
                "reactant": f"{reactant}@{a_lab}" if a_split else reactant,
                "product": f"{product}@{b_lab}" if b_split else product,
                "idxs": list(info.get("idxs") or ()),
            }
        for info in moved_pairs.values():
            info["name"] = f"{info['reactant']}->{info['product']}"
        if not moved_pairs:
            continue
        moved_units = {i for p in moved_pairs.values() for i in p["idxs"]}
        measuring_step = {
            i
            for i, u in enumerate(seed_results)
            if step in (_partial(u).get("steps") or {})
        }
        if measuring_step and measuring_step <= moved_units:
            removed_steps.add(step)
        lconf: dict[int, set[str]] = {}
        for i, u in enumerate(seed_results):
            ent = (_partial(u).get("steps") or {}).get(step)
            if isinstance(ent, Mapping) and ent.get("low_confidence"):
                lconf[i] = {
                    str(t)
                    for t in (
                        ent.get("low_confidence_from") or ("edge:low_confidence",)
                    )
                }

        def _stamp_lowconf(
            est: dict[str, Any],
            idxs: Iterable[int],
            lconf: dict[int, set[str]] = lconf,
        ) -> None:
            tags = sorted({t for i in idxs for t in lconf.get(i, set())})
            if tags:
                est["low_confidence"] = True
                est["reasons"] = list(
                    dict.fromkeys(list(est.get("reasons") or []) + tags)
                )

        pooled: dict[str, dict[str, Any]] = {}
        for key in ("barrier", "delta_e"):
            est = edge.get(key)
            values = est.get("values") if isinstance(est, dict) else None
            if not isinstance(values, list):
                continue
            measuring = [
                i
                for i, u in enumerate(seed_results)
                if isinstance((_partial(u).get("steps") or {}).get(step), Mapping)
                and (_partial(u).get("steps") or {})[step].get(key) is not None
            ]
            if len(measuring) != len(values):
                continue
            pos = {ui: k for k, ui in enumerate(measuring)}
            keep_units = [i for i in measuring if i not in moved_units]
            keep = _reaggregate([values[pos[i]] for i in keep_units], energy_thresh)
            pairs2: dict[tuple[str, str], dict[str, Any]] = {}
            for pk, info in moved_pairs.items():
                member = [i for i in info["idxs"] if i in pos]
                pairs2[pk] = _reaggregate(
                    [values[pos[i]] for i in member], energy_thresh
                )
            if key == "barrier":
                _stamp_lowconf(keep, keep_units)
                for pk, info in moved_pairs.items():
                    _stamp_lowconf(pairs2[pk], [i for i in info["idxs"] if i in pos])
            pooled[key] = {"keep": keep, "pairs": pairs2}
        for key, rep in pooled.items():
            edge[key] = rep["keep"]
        for pk, info in moved_pairs.items():
            new_edge: dict[str, Any] = {
                "name": info["name"],
                "reactant": info["reactant"],
                "product": info["product"],
            }
            if "barrier" in pooled:
                new_edge["barrier"] = pooled["barrier"]["pairs"][pk]
            new_edge["delta_e"] = (
                pooled["delta_e"]["pairs"][pk]
                if "delta_e" in pooled
                else edge.get("delta_e")
            )
            new_edges.append(new_edge)
        link = link_by_name.get(step)
        if isinstance(link, dict):
            _link_stats(
                link,
                pooled.get("barrier", {}).get("keep"),
                pooled.get("delta_e", {}).get("keep"),
            )
            for pk, info in moved_pairs.items():
                new_link = dict(link)
                new_link["name"] = info["name"]
                new_link["source"] = info["reactant"]
                new_link["target"] = info["product"]
                _link_stats(
                    new_link,
                    pooled.get("barrier", {}).get("pairs", {}).get(pk),
                    pooled.get("delta_e", {}).get("pairs", {}).get(pk),
                )
                new_links.append(new_link)
    if isinstance(edges, list):
        edges[:] = [e for e in edges if e.get("name") not in removed_steps]
        edges.extend(new_edges)
    if isinstance(glinks, list):
        glinks[:] = [e for e in glinks if e.get("name") not in removed_steps]
        glinks.extend(new_links)

    if not (isinstance(gnodes, list) and isinstance(nodes, dict)):
        return
    gnode_by_id = {n.get("id"): n for n in gnodes if isinstance(n, dict)}
    appended: list[dict[str, Any]] = []
    for name, est in nodes.items():
        if not isinstance(est, dict):
            continue
        gnode = gnode_by_id.get(name)
        if not isinstance(gnode, dict):
            # rsplit: state names already carry site notation (``NO@N``),
            # so ``NO@N@m1``'s canonical base is ``NO@N``, not ``NO``.
            base = (
                gnode_by_id.get(str(name).rsplit("@", 1)[0])
                if "@" in str(name)
                else None
            )
            if not isinstance(base, dict):
                continue
            gnode = dict(base)
            gnode["id"] = name
            appended.append(gnode)
            gnode_by_id[name] = gnode
        mean = est.get("mean")
        if isinstance(mean, int | float) and not isinstance(mean, bool):
            gnode["energy"] = float(mean)
        std = est.get("std")
        if isinstance(std, int | float) and not isinstance(std, bool):
            gnode["energy_std"] = float(std)
        gnode["low_confidence"] = bool(est.get("low_confidence"))
        reasons = est.get("reasons") or []
        if reasons:
            gnode["trust_reasons"] = list(reasons)
        else:
            gnode.pop("trust_reasons", None)
    pathway = results_json.get("pathway")
    root = pathway[0] if isinstance(pathway, list) and pathway else None
    ref = (gnode_by_id.get(root) or {}).get("energy")
    ref = (
        float(ref)
        if isinstance(ref, int | float)
        and not isinstance(ref, bool)
        and math.isfinite(float(ref))
        else 0.0
    )
    for gnode in [*gnodes, *appended]:
        energy = gnode.get("energy")
        if (
            isinstance(energy, int | float)
            and not isinstance(energy, bool)
            and math.isfinite(float(energy))
        ):
            gnode["rel_energy"] = float(energy) - ref
    gnodes.extend(appended)


def _capture_run_units(
    pipeline: Any,
) -> tuple[list[dict[str, Any]], Callable[[], None]]:
    """Wrap ``pipeline.run_one_seed`` for one ``run()`` so the monolith
    keeps the same per-``(model, seed)`` view the fan-out's
    ``seed_results`` hand :func:`_endpoint_minima_payload`: the partial
    itself, and — for the geometry model (the one ``run()`` passes
    ``collect`` to) — that seed's relaxed geometries, merged back into
    ``run()``'s shared dict with its own lowest-energy-wins rule so
    ``results.structures`` is untouched.

    Returns ``(captured, restore)`` — ``captured`` accumulates one
    ``{"partial", "model_index", "collect"}`` entry per call as
    ``run()`` dispatches (``model_index == 0`` exactly when a collect
    dict was substituted, the geometry-model seam); ``restore()`` undoes
    the module-attribute patch and must run in a ``finally``. A pipeline
    without a ``run_one_seed`` seam captures nothing and the minima
    payload degrades to the canonical network — feature-detected, not a
    version floor.
    """
    captured: list[dict[str, Any]] = []
    orig = getattr(pipeline, "run_one_seed", None)
    if not callable(orig):
        return captured, lambda: None

    def hook(*args: Any, **kwargs: Any) -> Any:
        shared = kwargs.get("collect")
        per_seed: dict[str, Any] | None = {} if shared is not None else None
        if per_seed is not None:
            kwargs["collect"] = per_seed
        partial = orig(*args, **kwargs)
        if per_seed is not None and shared is not None:
            for name, geo in per_seed.items():
                prev = shared.get(name)
                # states merge lowest-energy-wins like the engine's own
                # collect; ``poison:`` refs overwrite unconditionally
                # (engine writes them per seed, last wins).
                if prev is None or geo[0] < prev[0] or str(name).startswith("poison:"):
                    shared[name] = geo
        captured.append(
            {
                "partial": partial,
                "model_index": 0 if per_seed is not None else 1,
                "collect": per_seed,
            }
        )
        return partial

    pipeline.run_one_seed = hook
    return captured, lambda: setattr(pipeline, "run_one_seed", orig)


def aggregate_seed_partials(
    config: dict[str, Any],
    # Covariant (Sequence + Mapping, not list[dict]) so a caller can pass
    # either a fresh list[SeedPartialResult] (in-process fan-out, e.g. tests)
    # or the loosely-reconstructed list[dict[str, Any]] the job glue rebuilds
    # from persisted job meta (aggregate_job._collect_seed_results) — both
    # are read-only here (only ``r["partial"]``/``r.get(...)`` access).
    seed_results: Sequence[Mapping[str, Any]],
    *,
    force_backend: str | None = None,
    slab_extxyz: str | None = None,
    endpoint_tol_ruling: float | None = None,
) -> PathwayArtifact:
    """Combine N :func:`run_seed_partial` outputs into the same
    self-contained artifact shape :func:`run_pathway` returns, including the
    per-state relaxed geometries the fan-out now carries (slice-1b): the
    lowest-energy geometry seen for each state across the first-model seeds
    (only ``model_index == 0`` units collect geometry — see
    :func:`run_seed_partial` — so these energies are on one potential's scale
    and min-energy-wins is meaningful, mirroring the monolith).

    gr593139: when seeds landed in distinct minima the canonical state
    keeps the basin geometry and every OTHER fingerprinted minimum gets
    its own ``<state>@<mK>`` extxyz entry; ``results_json
    ["endpoint_minima"]`` records the per-state minima (fingerprint,
    seeds, energy, state entry) and a per-step barrier grouped by the
    ``mA->mB`` minimum pair each seed measured — see
    :func:`_endpoint_minima_payload`. :func:`_wire_minima_network` then
    writes the same split into ``results_json``/``graph_json`` nodes and
    edges themselves, so the network summarize/kinetics consume stops
    pooling barriers across different minima.

    Pure numpy (``autocatpath.pipeline.aggregate_partials`` — no ML deps),
    so this runs in-process on any node, not just wherever the seeds ran.

    ``endpoint_tol_ruling`` is the caller-resolved endpoint-tolerance
    ruling for :func:`_stamp_endpoint_tol` (the subprocess child has no
    bound settings store, so its parent resolves and ships it); ``None``
    resolves it here, in-process.
    """
    __version__ = _engine("__version__")
    provenance = _engine("provenance")
    from autocatpath.pipeline import aggregate_partials

    cfg = _prep(config, force_backend)
    effective = cfg.to_dict()
    prepared = _stamp_slab(cfg, slab_extxyz)

    partials = [r["partial"] for r in seed_results]
    results = aggregate_partials(prepared.cfg, partials)
    _stamp_endpoint_tol(results, ruling=endpoint_tol_ruling)
    _demote_endpoint_minima(results)
    lattice: dict[str, float] = {}
    for r in seed_results:
        lattice.update(r.get("lattice") or {})
    results.lattice = lattice

    # Min-energy geometry per state across the first-model seeds (only those
    # units carry ``structures``). A partial from before this field existed
    # simply contributes nothing (``.get`` → {}), so a mixed-vintage aggregate
    # degrades to "whatever was collected".
    best: dict[str, tuple[float, str]] = {}
    for r in seed_results:
        for name, geo in (r.get("structures") or {}).items():
            energy = geo["energy"]
            if name not in best or energy < best[name][0]:
                best[name] = (energy, geo["extxyz"])
    structures_extxyz = {name: xyz for name, (_e, xyz) in best.items()}
    extra_xyz, minima_block, wiring = _endpoint_minima_payload(results, seed_results)
    structures_extxyz.update(extra_xyz)

    _wire_minima_results(
        results, seed_results, wiring, energy_thresh=_energy_thresh(prepared.cfg)
    )
    results_json, graph_json = _analysis_payloads(prepared.cfg, results)
    if minima_block:
        results_json["endpoint_minima"] = minima_block
    return {
        "content_key": content_key(effective),
        "autocatpath_version": __version__,
        "config": effective,
        "config_snapshot_yaml": _snapshot_yaml(prepared.cfg),
        "results_json": results_json,
        "graph_json": graph_json,
        "methods_md": provenance.methods_text(prepared.cfg, results),
        "structures_extxyz": structures_extxyz,
        "warnings": list(results.warnings),
    }


def aggregate_seed_partials_subprocess(
    config: dict[str, Any],
    seed_results: Sequence[Mapping[str, Any]],
    *,
    force_backend: str | None = None,
    timeout: int = _DEFAULT_SEED_TIMEOUT_S,
) -> PathwayArtifact:
    """:func:`aggregate_seed_partials` in a fresh child, so the per-child
    memory cap (:func:`_apply_memory_cap`) and a wall-clock bound cover the
    combine too (job 449981 grew a worker to ~117 GB and nobody proved it was
    kinetics). Same inputs and returned artifact as the in-process function;
    a cap hit raises ``RuntimeError("... memory limit exceeded ...")``.

    The child interpreter has no bound settings store, so the endpoint
    tolerance ruling is resolved HERE and shipped with the request —
    otherwise fresh aggregates would grade and stamp the engine default
    even under an active ruling (gr593140 review)."""
    from precis.utils.trust_gate import ruled_endpoint_tol_ev

    request = {
        "mode": "aggregate",
        "config": config,
        "seed_results": list(seed_results),
        "force_backend": force_backend,
        # None = no ruling: the child re-resolves, gets None from its
        # unbound store, and stamps the engine default — the pre-ruling
        # behavior, bit for bit.
        "endpoint_tol_ruling": ruled_endpoint_tol_ev(),
    }
    result = _run_request_subprocess(
        request,
        timeout=timeout,
        cpuset=None,
        job_name="autocatpath_aggregate",
        unit=f"{len(seed_results)} seed partial(s)",
        prefix="autocatpath-aggregate-",
    )
    return cast("PathwayArtifact", result)


def coverage_mixtures_supported() -> bool:
    """Whether the installed engine's scan takes ``coverage.mixtures`` —
    co-adsorbed A/B configurations (gr489475). Feature-detected on the
    config dataclass rather than a version floor: an older engine builds
    ``CoverageConfig(**coverage)`` and raises ``TypeError`` on the key,
    so the request side must not send it there."""
    import dataclasses

    from autocatpath.config import CoverageConfig

    return "mixtures" in {f.name for f in dataclasses.fields(CoverageConfig)}


def spectators_supported() -> bool:
    """Whether the installed engine's ``Config`` takes ``spectators`` — the
    background adsorbate layer (autocatpath 0.31.0, catpath PR #8; gr496903).
    Feature-detected on the dataclass fields like
    :func:`coverage_mixtures_supported`: an older engine's
    ``Config.from_dict`` refuses the unknown key."""
    import dataclasses

    Config = _engine("Config")

    return "spectators" in {f.name for f in dataclasses.fields(Config)}


def drop_unsupported_spectators(config: dict[str, Any]) -> dict[str, Any]:
    """``config`` as the installed engine can take it: unchanged when it
    supports ``spectators`` (or none is set), else a copy without the key
    and a logged warning so the dilute run is never mistaken for a dense
    one. The dispatchers call this before the config reaches the engine."""
    if "spectators" not in config or spectators_supported():
        return config
    __version__ = _engine("__version__")

    log.warning(
        "autocatpath engine %s has no Config.spectators; running %r without "
        "the spectator layer",
        __version__,
        config.get("name", "?"),
    )
    return {k: v for k, v in config.items() if k != "spectators"}


def coverage_seed_supported() -> bool:
    """Whether the installed engine's scan takes ``seed`` (gr492112) —
    feature-detected on ``scan``'s signature, the keyword
    :func:`run_coverage_scan` passes; an older scan raises ``TypeError``
    on it, so the request side must not send it there."""
    import inspect

    from autocatpath.coverage import scan

    return "seed" in inspect.signature(scan).parameters


def coverage_geometry_supported() -> bool:
    """Whether the installed engine's scan can return per-point geometry
    (``keep_geometry``, catpath 423c4fa / gr540872) — feature-detected on
    ``scan``'s signature like :func:`coverage_seed_supported`; an older
    engine runs the scan exactly as before."""
    import inspect

    from autocatpath.coverage import scan

    return "keep_geometry" in inspect.signature(scan).parameters


def _import_kinetics() -> Any:
    """The ``autocatpath.kinetics`` module, or ``None`` when the deployed
    engine predates it (the module shipped in engine 0.15.0; the fleet's
    pinned floor, 0.13.0, predates it — a plain ``ImportError``, not a bug).
    A thin, mockable seam so :func:`run_kinetics` never needs a >=0.15
    engine installed to exercise its ImportError / exception handling in
    tests — a caller can monkeypatch this function directly instead of
    faking ``sys.modules``.
    """
    try:
        from autocatpath import kinetics
    except ImportError:
        return None
    return kinetics


def _est_mean(x: Any) -> float:
    """``Estimate`` | ``{"mean": ...}`` | float -> float; a null mean reads as
    NaN so finiteness guards treat both alike (mirrors
    ``autocatpath.kinetics._mean``)."""
    v = x.get("mean") if isinstance(x, dict) else getattr(x, "mean", x)
    return float("nan") if v is None else float(v)


#: Fraction of the kinetics wall-clock budget the calibration may project the
#: solve into; the rest stays headroom for the engine's own bookkeeping and a
#: contended worker.  (witty 2026-10-21, gr502251)
_MC_BUDGET_FRAC = 0.6
#: Below this many Monte-Carlo draws the sensitivity band is not worth
#: reporting — refuse the solve instead of emitting noise on a hopeless
#: budget.
_MC_SAMPLE_FLOOR = 100


def _steady_state_seconds(
    steady: Any, transitions: Any, root: str, t_end: float
) -> float:
    """Wall time of one ``steady_state`` solve — the probe the MC budget
    extrapolates from.  Cheap (ms), so run a few for a stable mean; the small
    iteration cap bounds the probe itself on a pathological input."""
    import inspect
    import time

    params = set(inspect.signature(steady).parameters)
    kw = {"t_end": t_end} if "t_end" in params else {}
    t0 = time.monotonic()
    n = 0
    while n < 5:
        steady(transitions, root, **kw)
        n += 1
        if time.monotonic() - t0 >= 0.05:
            break
    return (time.monotonic() - t0) / n


def _mc_calibrated_samples(
    kinetics: Any,
    cfg: Config,
    net: Any,
    ledgers: dict[str, Any],
    refs: dict[str, Any],
    nodes: dict[str, Any],
    edges: list[dict[str, Any]],
    *,
    budget_s: int,
) -> tuple[int | None, str | None]:
    """The Monte-Carlo draw count that fits the kinetics wall-clock budget on
    THIS worker — ``(n_samples, None)`` to run with, or ``(None, reason)`` to
    refuse before solving.

    WHY THIS EXISTS (gr502251, witty 2026-10-21): ~3% of aggregate jobs burn
    the full 900 s kinetics ceiling.  The cause is not ill-posedness — every
    recent job has >1 absorbing component (stored nullity 4–26, including
    trusted solves) — it is sheer size: the 17 timed-out runs are the largest
    networks (66–76 transitions vs a 54 median), and the cost is dominated by
    ``monte_carlo``'s ``n_samples × ≤(2·n_transitions + 1)`` steady-state
    resolves.  So the solve self-calibrates: build the real transition list
    (the engine's own ``build_transitions``), time one ``steady_state`` solve
    on it, extrapolate, and shrink ``n_samples`` to fit — a reduced band beats
    a killed child that records nothing.  Below the 100-draw floor the band
    isn't worth reporting and the solve is refused instead.

    ``budget_s=0`` (the unbounded in-process path) or an engine missing
    ``build_transitions``/``steady_state`` skips calibration entirely and
    keeps the configured count.
    """
    import inspect

    default = cfg.kinetics.n_samples
    build = getattr(kinetics, "build_transitions", None)
    steady = getattr(kinetics, "steady_state", None)
    area_of = getattr(kinetics, "site_area_A2", None)
    if default <= 0 or budget_s <= 0 or not (build and steady and area_of):
        return default, None
    order = net.order()
    root = order[0] if order else "*"
    g = {name: _est_mean(est) for name, est in nodes.items()}
    want = {
        "sticking": getattr(cfg.kinetics, "sticking", None),
        "target": cfg.kinetics.product or cfg.target,
        "root": root,
        "dg_tol": getattr(cfg.search, "energy_thresh", 0.05),
        "environment": cfg.env() if getattr(cfg, "environment", None) else None,
    }
    have = set(inspect.signature(build).parameters)
    transitions, _skipped = build(
        g,
        edges,
        list(net.links),
        ledgers,
        refs,
        cfg.conditions.temperature,
        dict(cfg.conditions.pressures),
        area_of(net.slab()),
        **{k: v for k, v in want.items() if k in have},
    )
    if not transitions:
        return default, None  # solve raises its own "no usable transitions"
    t_s = _steady_state_seconds(steady, transitions, root, cfg.kinetics.t_end)
    n_trans = len(transitions)
    n_states = len(
        {getattr(t, "a", None) for t in transitions}
        | {getattr(t, "b", None) for t in transitions}
    )
    # one draw costs the v1 MC resolve pass (2T+1); engine >= 0.34 runs the
    # D4 correlated pass on top — a second full pass (2T+1, checks + solve
    # + DRC) plus one TOF-only resolve per extra rho in the sweep
    sweep_extra = len(
        [
            r
            for r in getattr(cfg.kinetics, "rho_sweep", ()) or ()
            if r != getattr(cfg.kinetics, "rho", 0.5)
        ]
    )
    per_draw = (2 * (2 * n_trans + 1) + sweep_extra) * t_s
    fixed = (1 + 2 * n_trans + 2 * n_states) * t_s  # steady + DRC + TRC
    avail = _MC_BUDGET_FRAC * budget_s - fixed
    cap = int(avail / per_draw) if per_draw > 0 else default
    capped = min(default, cap)
    if capped < _MC_SAMPLE_FLOOR:
        proj = fixed + _MC_SAMPLE_FLOOR * per_draw
        return None, (
            f"kinetics: projected solve needs ~{proj:.0f}s even at the "
            f"{_MC_SAMPLE_FLOOR}-sample floor — over "
            f"{_MC_BUDGET_FRAC * budget_s:.0f}s of the {budget_s}s "
            f"wall-clock budget; refused before solving "
            f"({_KINETICS_TIMEOUT_ENV} raises the ceiling)"
        )
    return capped, None


def run_kinetics(
    config: dict[str, Any],
    artifact: PathwayArtifact,
    *,
    budget_s: int | None = None,
    tpd: dict[str, Any] | None = None,
) -> None:
    """Run catpath's post-hoc microkinetics over a just-aggregated pathway,
    in-process, folding the result onto ``artifact["results_json"]`` (mutated
    in place — no return value).

    Mirrors autocatpath's own CLI ``kinetics`` post-processing branch
    (``cli.py``, ``args.cmd == "kinetics"``: rebuild the net + ledger refs +
    thermo-corrected refs from the config, then ``kinetics.solve``), but
    reads ``nodes``/``edges``/``score.activity.span_eV`` straight off the
    in-memory ``results_json`` instead of a ``results.json`` on disk — this
    flow (the aggregate job) never writes one. ``mari`` is always ``None``:
    no coverage scan runs here.

    ``config`` must be the EFFECTIVE (post-backend-override) config —
    typically ``artifact["config"]`` fresh off :func:`aggregate_seed_partials`
    — not the raw dispatch params, whose ``force_backend`` override may
    already be baked into ``artifact["config"]`` and would otherwise silently
    diverge from what actually ran.

    Kinetics is a diagnostic bonus riding on a successful aggregate, never
    load-bearing for it: this function never raises. A deployed engine
    predating the ``kinetics`` module, or any exception the solve raises,
    lands as ``results_json["kinetics_error"]`` instead — the aggregate
    itself still succeeds and persists either way.

    ``tpd`` (kinetics v2 slice 9, engine >= 0.39) is the ``kinetics_tpd``
    payload of :func:`run_kinetics_tpd_subprocess`: its applied offsets put
    the solve on the ``tpd_corrected`` states (provider ``vacuum+tpd``) and
    its comparisons land on the v2 record.
    """
    results_json = artifact["results_json"]
    kinetics = _import_kinetics()
    if kinetics is None:
        __version__ = _engine("__version__")

        results_json["kinetics_error"] = f"engine {__version__} lacks kinetics"
        return
    try:
        from autocatpath.ledger import compute_ledgers
        from autocatpath.pipeline import _build_net, ledger_refs
        from autocatpath.thermo import build_table

        cfg = _prep(config, None)
        nodes = results_json["nodes"]
        edges = results_json["edges"]
        span = ((results_json.get("score") or {}).get("activity") or {}).get("span_eV")
        net = _build_net(cfg)
        ledgers, _warns = compute_ledgers(net)
        refs = ledger_refs(cfg, net, ledgers, log=lambda *a, **k: None)
        table = build_table(cfg)
        if table and refs:
            refs = table.corrected_refs(refs)
        n_samples, refuse = _mc_calibrated_samples(
            kinetics,
            cfg,
            net,
            ledgers,
            refs,
            nodes,
            edges,
            budget_s=(_kinetics_timeout_s() if budget_s is None else max(0, budget_s)),
        )
        if refuse is not None:
            results_json["kinetics_error"] = refuse
            return
        configured = cfg.kinetics.n_samples
        cfg.kinetics.n_samples = n_samples
        extra: dict[str, Any] = {"tpd": tpd} if tpd is not None else {}
        was = _stored_node_pressures(results_json)
        if was is not None:
            # solve moves nodes AND refs from this table, so hand it refs
            # priced there as well
            _, refs = kinetics.reprice(
                {},
                ledgers,
                refs,
                cfg.conditions.temperature,
                cfg.env().pressure,
                lambda m: was.get(m, 1.0),
            )
            extra["priced_pressures"] = was
        out = kinetics.solve(
            cfg,
            nodes,
            edges,
            net,
            refs,
            span=span,
            mari=None,
            thermo_record=results_json.get("thermo"),
            log=lambda *a, **k: None,
            **extra,
        )
        # engine >= 0.33 returns (v1, kinetics_v2); older engines return the
        # v1 dict alone. The v2 record sits BESIDE the v1 block (D8).
        if isinstance(out, tuple):
            result, v2 = out
            results_json["kinetics"] = result
            if isinstance(v2, dict):
                results_json["kinetics_v2"] = v2
        else:
            result = out
            results_json["kinetics"] = result
        if n_samples < configured:
            band = (result.get("sensitivity") or {}).get("tof") or {}
            result["mc_budget"] = {
                "n_samples": n_samples,
                "configured": configured,
                "tof_ci": {"p5": band.get("p5"), "p95": band.get("p95")},
            }
            warns = result.get("warnings")
            if isinstance(warns, list):
                warns.append(
                    f"kinetics: reduced samples ({n_samples} of {configured}, budget)"
                )
    except Exception as exc:
        log.warning("autocatpath kinetics: solve failed", exc_info=True)
        results_json["kinetics_error"] = (
            _mem_error_text(_mem_limit_bytes())
            if isinstance(exc, MemoryError) and _mem_limit_bytes()
            else str(exc)
        )


#: Wall-clock ceiling for the kinetics solve, in seconds. Measured cost on a
#: real production aggregate (job 449981's own inputs, engine 0.22.0): **29
#: seconds**. 900 is thirty times that — generous enough that a slow-but-
#: healthy solve is never cut off, small enough that a wedged one cannot eat
#: a worker. Set to 0 to run in-process with no ceiling (what every caller
#: did before this existed).
_KINETICS_TIMEOUT_ENV = "PRECIS_AUTOCATPATH_KINETICS_SECONDS"
_DEFAULT_KINETICS_TIMEOUT_S = 900


def _kinetics_timeout_s() -> int:
    try:
        return max(0, int(os.environ.get(_KINETICS_TIMEOUT_ENV, "")))
    except ValueError:
        return _DEFAULT_KINETICS_TIMEOUT_S


def run_kinetics_subprocess(
    config: dict[str, Any],
    artifact: PathwayArtifact,
    *,
    timeout: int | None = None,
    tpd: dict[str, Any] | None = None,
) -> None:
    """:func:`run_kinetics` under a wall-clock ceiling, in a killable child.

    Same contract as :func:`run_kinetics` — mutates ``artifact["results_json"]``
    in place, returns nothing, and **never raises**. A timeout is just another
    ``kinetics_error``, so the aggregate this rides on still succeeds and
    persists, exactly as it does for an engine that lacks the module or a
    solve that throws.

    WHY THIS EXISTS. ``run_kinetics``'s own docstring calls kinetics "a
    diagnostic bonus riding on a successful aggregate, never load-bearing",
    but it had no ceiling of any kind and its ``try/except`` cannot interrupt
    a hang. ``autocatpath_aggregate`` job 449981 was claimed four times
    between 2026-09-25 18:00Z and 2026-09-26 07:25Z — once per deploy bounce,
    via the epoch reclaim arm — and each time wrote its "combining N seed
    partial(s)" chunk and then nothing, while its worker grew to ~117 GB. The
    same job's work, replayed against its real inputs on the same engine
    version, takes **33 seconds end to end**. Whatever made those runs
    diverge, a 29-second diagnostic must not be able to hold a worker for
    eleven hours.

    The cause is not established (see
    `gr694966`), which is
    the second reason for the subprocess: a timeout lands a *legible*
    ``kinetics_error`` where today there is only silence, so the next
    occurrence identifies itself instead of needing another archaeology pass.

    Only a separate process can enforce this. A thread cannot be killed out
    of a numpy call, and the suspect path — ``kinetics._evolve``'s BDF
    ``solve_ivp`` fallback — is exactly that. Same reasoning, same machinery
    as :func:`run_seed_partial_subprocess` (gr191351).

    ``timeout=0`` (or ``PRECIS_AUTOCATPATH_KINETICS_SECONDS=0``) restores the
    old unbounded in-process behaviour.
    """
    results_json = artifact["results_json"]
    budget = _kinetics_timeout_s() if timeout is None else max(0, timeout)
    if budget == 0:
        run_kinetics(
            config, artifact, budget_s=0, **({"tpd": tpd} if tpd is not None else {})
        )
        return

    import subprocess
    import tempfile

    request = {
        "mode": "kinetics",
        "config": config,
        # The child's MC-sample calibration needs the ceiling the parent is
        # enforcing — it cannot recompute it once a caller passed an explicit
        # ``timeout``.
        "budget_s": budget,
        # Only what run_kinetics actually reads off results_json. Sending the
        # whole artifact would drag structures_extxyz through two JSON hops
        # for nothing.
        "nodes": results_json.get("nodes"),
        "edges": results_json.get("edges"),
        "score": results_json.get("score"),
        "thermo": results_json.get("thermo"),
        "tpd": tpd,
    }
    with tempfile.TemporaryDirectory(prefix="autocatpath-kinetics-") as td:
        req_path = os.path.join(td, "request.json")
        out_path = os.path.join(td, "result.json")
        with open(req_path, "w", encoding="utf-8") as fh:
            json.dump(request, fh)

        try:
            proc = subprocess.run(
                _child_cmd(req_path, out_path),
                timeout=budget,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
        except subprocess.TimeoutExpired:
            # subprocess.run has SIGKILLed the child by here, so the worker
            # pass is free again — the whole point.
            log.warning("autocatpath kinetics: timed out after %ss", budget)
            results_json["kinetics_error"] = (
                f"kinetics timed out after {budget}s and was killed "
                f"({_KINETICS_TIMEOUT_ENV} raises the ceiling; 0 disables it). "
                "The aggregate itself is unaffected."
            )
            return

        try:
            with open(out_path, encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError):
            # No envelope at all: the child died before it could write one
            # (OOM-killed, import failure, segfault in the engine). Its
            # stderr is the only diagnosis available, so carry the tail.
            tail = (proc.stderr or proc.stdout or "").strip()[-500:]
            results_json["kinetics_error"] = (
                f"kinetics child exited {proc.returncode} without a result"
                + (f": {tail}" if tail else "")
            )
            return

    if "kinetics" in payload or isinstance(payload.get("kinetics_v2"), dict):
        if "kinetics" in payload:
            results_json["kinetics"] = payload["kinetics"]
        # the v2 record rides beside v1 (D8) — and stands alone on an
        # engine that stops writing the v1 block; a pre-0.33 child never
        # emits it and none is fabricated
        if isinstance(payload.get("kinetics_v2"), dict):
            results_json["kinetics_v2"] = payload["kinetics_v2"]
    else:
        results_json["kinetics_error"] = payload.get(
            "kinetics_error", "kinetics child returned no result"
        )


def run_kinetics_sweep_subprocess(
    config: dict[str, Any],
    results_json: dict[str, Any],
    *,
    timeout: int | None = None,
) -> None:
    """The (T, p_total) MF sweep under a wall-clock ceiling, killable.

    Mutates ``results_json`` in place: ``kinetics_sweep`` on success,
    ``kinetics_sweep_error`` on any failure — never raises (the
    ``autocatpath_kinetics`` job turns the error into a job note, never a
    pathway-fatal).  Same child machinery as
    :func:`run_kinetics_subprocess`.
    """
    budget = _kinetics_timeout_s() if timeout is None else max(0, timeout)
    if budget == 0:
        _run_kinetics_sweep(config, results_json)
        return

    import subprocess
    import tempfile

    request = {
        "mode": "kinetics_sweep",
        "config": config,
        "budget_s": budget,
        "nodes": results_json.get("nodes"),
        "edges": results_json.get("edges"),
        "score": results_json.get("score"),
        "thermo": results_json.get("thermo"),
        "kinetics_tpd": results_json.get("kinetics_tpd"),
    }
    with tempfile.TemporaryDirectory(prefix="autocatpath-kinsweep-") as td:
        req_path = os.path.join(td, "request.json")
        out_path = os.path.join(td, "result.json")
        with open(req_path, "w", encoding="utf-8") as fh:
            json.dump(request, fh)
        try:
            proc = subprocess.run(
                _child_cmd(req_path, out_path),
                timeout=budget,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
        except subprocess.TimeoutExpired:
            results_json["kinetics_sweep_error"] = (
                f"kinetics sweep timed out after {budget}s and was killed"
            )
            return
        try:
            with open(out_path, encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError):
            tail = (proc.stderr or proc.stdout or "").strip()[-500:]
            results_json["kinetics_sweep_error"] = (
                f"kinetics sweep child exited {proc.returncode} without a result"
                + (f": {tail}" if tail else "")
            )
            return
    if "kinetics_sweep" in payload:
        results_json["kinetics_sweep"] = payload["kinetics_sweep"]
    else:
        results_json["kinetics_sweep_error"] = payload.get(
            "kinetics_sweep_error", "kinetics sweep child returned no result"
        )


def _stored_node_pressures(results_json: dict[str, Any]) -> dict[str, float] | None:
    """The gas table the stored nodes were priced at (unlisted = 1 bar), from
    ``results.thermo.pressures``; ``None`` when they carry no gas pricing to
    move. A recompute under another environment prices its references at the
    new table, so the nodes must be moved there too: left alone, each node's
    ledger stays at the old table while its closures use the new one."""
    thermo = results_json.get("thermo") or {}
    if thermo.get("mode") in (None, "none"):
        return None
    return {str(k): float(v) for k, v in (thermo.get("pressures") or {}).items()}


def _nodes_at_environment(
    kin: Any,
    cfg: Any,
    ledgers: dict[str, Any],
    refs: dict[str, Any],
    g: dict[str, float],
    results_json: dict[str, Any],
) -> dict[str, float]:
    """Stored node energies moved to ``cfg.env()``'s table."""
    was = _stored_node_pressures(results_json)
    if was is None:
        return g
    moved, _ = kin.reprice(
        g,
        ledgers,
        refs,
        cfg.conditions.temperature,
        lambda m: was.get(m, 1.0),
        cfg.env().pressure,
    )
    return cast("dict[str, float]", moved)


def _run_kinetics_sweep(config: dict[str, Any], results_json: dict[str, Any]) -> None:
    """In-process half of :func:`run_kinetics_sweep_subprocess` — also the
    ``kinetics_sweep`` child's workhorse.  Builds cfg/net/ledgers/refs like
    :func:`run_kinetics`, then calls ``kinetics.sweep`` (the MF (T,
    p_total) grid + optimum + competing map).  Never raises."""
    try:
        from autocatpath import kinetics as _kin
        from autocatpath.ledger import compute_ledgers
        from autocatpath.pipeline import _build_net, ledger_refs
        from autocatpath.thermo import build_table

        cfg = _prep(config, None)
        nodes = results_json["nodes"]
        edges = results_json["edges"]
        net = _build_net(cfg)
        ledgers, _warns = compute_ledgers(net)
        refs = ledger_refs(cfg, net, ledgers, log=lambda *a, **k: None)
        table = build_table(cfg)
        if table and refs:
            refs = table.corrected_refs(refs)
        g = {
            str(k): float(v.get("mean", v) if isinstance(v, dict) else v)
            for k, v in nodes.items()
        }
        g = _nodes_at_environment(_kin, cfg, ledgers, refs, g, results_json)
        target = str(
            (results_json.get("score") or {}).get("target")
            or config.get("target")
            or "NH3"
        )
        tpd = results_json.get("kinetics_tpd")
        payload = _kin.sweep(
            cfg,
            nodes,
            edges,
            net,
            ledgers,
            refs,
            g=g,
            target=target,
            thermo_record=results_json.get("thermo"),
            log=lambda *a, **k: None,
            # slice 9: the sweep prices the tpd_corrected states too
            **({"tpd": tpd} if isinstance(tpd, dict) and tpd.get("offsets") else {}),
        )
        results_json["kinetics_sweep"] = payload
    except Exception as exc:
        log.warning("autocatpath kinetics sweep failed", exc_info=True)
        results_json["kinetics_sweep_error"] = (
            _mem_error_text(_mem_limit_bytes())
            if isinstance(exc, MemoryError) and _mem_limit_bytes()
            else str(exc)
        )


def _kinetics_sweep_child(req: dict[str, Any], out_path: str, mem_cap: int = 0) -> int:
    """Child half of :func:`run_kinetics_sweep_subprocess`."""
    results_json: dict[str, Any] = {
        "nodes": req.get("nodes"),
        "edges": req.get("edges"),
        "score": req.get("score"),
        "thermo": req.get("thermo"),
        "kinetics_tpd": req.get("kinetics_tpd"),
    }
    try:
        _run_kinetics_sweep(req["config"], results_json)
        payload = (
            {"kinetics_sweep": results_json["kinetics_sweep"]}
            if "kinetics_sweep" in results_json
            else {
                "kinetics_sweep_error": results_json.get(
                    "kinetics_sweep_error", "no result"
                )
            }
        )
    except Exception as exc:  # pragma: no cover - _run never raises
        payload = {"kinetics_sweep_error": f"{type(exc).__name__}: {exc}"}
    tmp_path = f"{out_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.replace(tmp_path, out_path)
    return 0


def has_tpd() -> bool:
    """Whether the installed engine carries the slice-9 TPD check (>= 0.39)."""
    kinetics = _import_kinetics()
    return kinetics is not None and hasattr(kinetics, "tpd_check")


def run_kinetics_tpd_subprocess(
    config: dict[str, Any],
    results_json: dict[str, Any],
    *,
    timeout: int | None = None,
) -> None:
    """The D11 TPD check under a wall-clock ceiling, killable (kinetics v2
    slice 9).

    Mutates ``results_json``: ``kinetics_tpd`` (the engine's
    ``kinetics.tpd_check`` payload) on success, ``kinetics_tpd_error``
    otherwise; never raises.  Same child machinery as
    :func:`run_kinetics_sweep_subprocess`.

    Payload shape (both keys are per-adsorbate maps, at *different*
    levels): ``kinetics_tpd["tpd"]`` is ``{adsorbate: record}`` — the
    comparisons, each record carrying ``status`` / ``applied`` /
    ``offset_eV`` — while ``kinetics_tpd["offsets"]`` is a *top-level*
    ``{adsorbate: {offset_eV, …}}`` of the corrections actually applied.
    The gates read the top-level ``offsets`` map, not a per-record
    ``offsets`` key (gr515808): :func:`fold_tpd` folds only when it is
    empty/absent; ``kinetics_job._tpd_leg`` and
    ``revalidate_job.load`` re-solve when it is non-empty and pass the
    whole ``kinetics_tpd`` dict as ``tpd=``.
    """
    budget = _kinetics_timeout_s() if timeout is None else max(0, timeout)
    if budget == 0:
        _run_kinetics_tpd(config, results_json)
        return

    import subprocess
    import tempfile

    request = {
        "mode": "kinetics_tpd",
        "config": config,
        "nodes": results_json.get("nodes"),
        "edges": results_json.get("edges"),
        "score": results_json.get("score"),
        "thermo": results_json.get("thermo"),
    }
    with tempfile.TemporaryDirectory(prefix="autocatpath-kintpd-") as td:
        req_path = os.path.join(td, "request.json")
        out_path = os.path.join(td, "result.json")
        with open(req_path, "w", encoding="utf-8") as fh:
            json.dump(request, fh)
        try:
            proc = subprocess.run(
                _child_cmd(req_path, out_path),
                timeout=budget,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
        except subprocess.TimeoutExpired:
            results_json["kinetics_tpd_error"] = (
                f"TPD check timed out after {budget}s and was killed"
            )
            return
        try:
            with open(out_path, encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError):
            tail = (proc.stderr or proc.stdout or "").strip()[-500:]
            results_json["kinetics_tpd_error"] = (
                f"TPD child exited {proc.returncode} without a result"
                + (f": {tail}" if tail else "")
            )
            return
    if isinstance(payload.get("kinetics_tpd"), dict):
        results_json["kinetics_tpd"] = payload["kinetics_tpd"]
    else:
        results_json["kinetics_tpd_error"] = payload.get(
            "kinetics_tpd_error", "TPD child returned no result"
        )


def _run_kinetics_tpd(config: dict[str, Any], results_json: dict[str, Any]) -> None:
    """In-process half of :func:`run_kinetics_tpd_subprocess`; never raises."""
    try:
        __version__ = _engine("__version__")
        from autocatpath import kinetics as _kin

        if not hasattr(_kin, "tpd_check"):
            results_json["kinetics_tpd_error"] = (
                f"engine {__version__} lacks the TPD check (< 0.39)"
            )
            return
        from autocatpath.ledger import compute_ledgers
        from autocatpath.pipeline import _build_net, ledger_refs
        from autocatpath.thermo import build_table

        cfg = _prep(config, None)
        nodes = results_json["nodes"]
        net = _build_net(cfg)
        ledgers, _warns = compute_ledgers(net)
        refs = ledger_refs(cfg, net, ledgers, log=lambda *a, **k: None)
        table = build_table(cfg)
        if table and refs:
            refs = table.corrected_refs(refs)
        g = {
            str(k): float(v.get("mean", v) if isinstance(v, dict) else v)
            for k, v in nodes.items()
        }
        g = _nodes_at_environment(_kin, cfg, ledgers, refs, g, results_json)
        target = str(
            (results_json.get("score") or {}).get("target")
            or config.get("target")
            or "NH3"
        )
        results_json["kinetics_tpd"] = _kin.tpd_check(
            cfg,
            nodes,
            results_json["edges"],
            net,
            ledgers,
            refs,
            g=g,
            target=target,
            thermo_record=results_json.get("thermo"),
            log=lambda *a, **k: None,
        )
    except Exception as exc:
        log.warning("autocatpath TPD check failed", exc_info=True)
        results_json["kinetics_tpd_error"] = (
            _mem_error_text(_mem_limit_bytes())
            if isinstance(exc, MemoryError) and _mem_limit_bytes()
            else str(exc)
        )


def _kinetics_tpd_child(req: dict[str, Any], out_path: str, mem_cap: int = 0) -> int:
    """Child half of :func:`run_kinetics_tpd_subprocess`."""
    results_json: dict[str, Any] = {
        k: req.get(k) for k in ("nodes", "edges", "score", "thermo")
    }
    _run_kinetics_tpd(req["config"], results_json)
    payload = (
        {"kinetics_tpd": results_json["kinetics_tpd"]}
        if "kinetics_tpd" in results_json
        else {"kinetics_tpd_error": results_json.get("kinetics_tpd_error", "no result")}
    )
    tmp_path = f"{out_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.replace(tmp_path, out_path)
    return 0


def fold_tpd(results_json: dict[str, Any]) -> None:
    """Fold an UNCORRECTED TPD check (no applied offset) onto the stored v2
    record: its comparisons become ``kinetics_v2.tpd``; every other field
    stays the aggregate's (the provider did not change).  A check that
    applied offsets is not folded — the kinetics solve re-runs on the
    corrected states instead (:func:`run_kinetics_subprocess` with
    ``tpd=``). "Applied offsets" means a non-empty top-level
    ``kinetics_tpd["offsets"]`` map (``{adsorbate: {offset_eV, …}}``) —
    the per-adsorbate ``offsets`` a fake payload might nest inside
    ``tpd[<ads>]`` records is not the key this gate reads
    (:func:`run_kinetics_tpd_subprocess` for the full payload shape,
    gr515808)."""
    tpd = results_json.get("kinetics_tpd")
    v2 = results_json.get("kinetics_v2")
    if isinstance(tpd, dict) and not tpd.get("offsets") and isinstance(v2, dict):
        v2["tpd"] = tpd.get("tpd") or None


def _kinetics_child(req: dict[str, Any], out_path: str, mem_cap: int = 0) -> int:
    """Child half of :func:`run_kinetics_subprocess`.

    Rebuilds the minimal artifact shape :func:`run_kinetics` reads, runs it,
    and writes back whichever of ``kinetics``/``kinetics_error`` it produced.
    Written atomically for the same reason the seed child's envelope is
    (``os.replace``; see :func:`_subprocess_main`).
    """
    artifact: dict[str, Any] = {
        "results_json": {
            "nodes": req.get("nodes"),
            "edges": req.get("edges"),
            "score": req.get("score"),
            "thermo": req.get("thermo"),
        }
    }
    try:
        run_kinetics(
            req["config"],
            cast("PathwayArtifact", artifact),
            budget_s=req.get("budget_s"),
            **({"tpd": req["tpd"]} if req.get("tpd") is not None else {}),
        )
        rj = artifact["results_json"]
        payload = (
            {k: rj[k] for k in ("kinetics", "kinetics_v2") if k in rj}
            if "kinetics" in rj or "kinetics_v2" in rj
            else {"kinetics_error": rj.get("kinetics_error", "no result")}
        )
    except Exception as exc:  # pragma: no cover - run_kinetics never raises
        payload = {
            "kinetics_error": (
                _mem_error_text(mem_cap)
                if isinstance(exc, MemoryError) and mem_cap
                else f"{type(exc).__name__}: {exc}"
            )
        }

    tmp_path = f"{out_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.replace(tmp_path, out_path)
    return 0


def _snapshot_yaml(cfg: Config) -> str:
    import yaml

    return yaml.safe_dump(cfg.to_dict(), sort_keys=False)


def _subprocess_main(argv: list[str]) -> int:
    """Child entrypoint for :func:`run_seed_partial_subprocess`.

    Reads a ``run_seed_partial`` request (JSON) from ``argv[1]`` and writes
    ``{"ok": True, "result": <run_seed_partial output>}`` — or ``{"ok": False,
    "error": ...}`` on any exception — to ``argv[2]``. The result goes to a file,
    not stdout, so MACE's stdout logging can't corrupt the JSON envelope the
    parent parses. Never raises: a failure is reported in the envelope so the
    parent can surface a clean job failure rather than an opaque non-zero exit.

    The write is ATOMIC (a same-dir ``.tmp`` file + ``os.replace``), not a
    direct ``open(out_path, "w")`` — load-bearing for
    :func:`poll_seed_partial_detached`, which polls ``out_path`` from a
    separate process with no synchronization: a direct write leaves a
    window where the file exists but is only partially flushed, and a poll
    landing in that window would JSONDecodeError a job that's actually
    SUCCEEDING. ``os.replace`` is atomic on POSIX (same filesystem — both
    paths share this scratch dir), so a poll only ever observes the file
    fully absent or fully written, never in between.
    """
    import os

    req_path, out_path = argv[1], argv[2]
    mem_cap = _apply_memory_cap()
    with open(req_path, encoding="utf-8") as fh:
        req = json.load(fh)
    # `mode` defaults to "seed" so a request file written by an older build
    # — the detached protocol leaves them on disk to be polled later — still
    # parses after this key was introduced.
    if req.get("mode") == "kinetics":
        return _kinetics_child(req, out_path, mem_cap)
    if req.get("mode") == "kinetics_sweep":
        return _kinetics_sweep_child(req, out_path, mem_cap)
    if req.get("mode") == "kinetics_tpd":
        return _kinetics_tpd_child(req, out_path, mem_cap)
    try:
        result: dict[str, Any]
        if req.get("mode") == "aggregate":
            result = dict(
                aggregate_seed_partials(
                    req["config"],
                    req["seed_results"],
                    force_backend=req.get("force_backend"),
                    # Absent on a request file an older build wrote -> None
                    # -> the child resolves it (no store -> engine default),
                    # the behavior before the key existed.
                    endpoint_tol_ruling=req.get("endpoint_tol_ruling"),
                )
            )
        elif req.get("mode") == "kinetics_job":
            from precis_pathway import kinetics_job

            result = kinetics_job.run_compute(
                req["config"],
                req["results"],
                # gr549807: step notes stream here flushed per line so the
                # poll half can show them while the compute still runs.
                progress_path=os.path.join(
                    os.path.dirname(out_path), kinetics_job.PROGRESS_NAME
                ),
            )
        elif req.get("mode") == "modes_job":
            from precis_pathway import modes_job

            result = modes_job.run_compute(req["units"])
        elif req.get("mode") == "coverage":
            result = dict(
                run_coverage_scan(
                    req["config"],
                    int(req.get("model_index", 0)),
                    force_backend=req.get("force_backend"),
                    slab_extxyz=req.get("slab_extxyz"),
                    seed=req.get("seed"),
                    log=lambda *a, **k: print(*a, **k),
                )
            )
        else:
            result = dict(
                run_seed_partial(
                    req["config"],
                    int(req["seed"]),
                    int(req["model_index"]),
                    force_backend=req.get("force_backend"),
                    slab_extxyz=req.get("slab_extxyz"),
                    # Absent on a request file an older build wrote (the
                    # detached protocol leaves them on disk) -> whole network.
                    only_steps=req.get("only_steps") or None,
                    # gr543776: incremental per-measurement checkpoints into
                    # the scratch dir's checkpoints/ — a SIGKILLed child's
                    # finished bands/relaxes survive for _reap_scratch to
                    # harvest. Both launch protocols derive it from out_path,
                    # so request files need no new field.
                    checkpoint_dir=os.path.join(
                        os.path.dirname(out_path), "checkpoints"
                    ),
                    # Child logs go to stdout (parent captures + logs them);
                    # the JSON result travels by file, so this can't corrupt
                    # the envelope.
                    log=lambda *a, **k: print(*a, **k),
                )
            )
        payload: dict[str, Any] = {"ok": True, "result": result}
    except Exception as exc:
        import traceback

        payload = {
            "ok": False,
            "error": (
                _mem_error_text(mem_cap)
                if isinstance(exc, MemoryError) and mem_cap
                else f"{type(exc).__name__}: {exc}"
            ),
            "traceback": traceback.format_exc(),
        }
    tmp_path = f"{out_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.replace(tmp_path, out_path)
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    import sys

    raise SystemExit(_subprocess_main(sys.argv))
