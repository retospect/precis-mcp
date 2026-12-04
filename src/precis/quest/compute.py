"""Quest compute dispatch — candidates become `structure` sims (slice 4b).

The local grind of the autonomous loop: a tick proposes candidate
materials, each becomes a `structure` that ``serves`` the quest (the graph
*is* the memory of explored space); its relax runs inline, reuses a cached
result, or queues a derived compute job. A later harvest reads measures
back into the logbook. Failed
candidates stay linked and get a ``ruled-out:`` tag so the proposer never
re-treads them; converged ones feed the Pareto frontier
(:mod:`precis.quest.frontier`).

A candidate carries an atomistic **structure spec** (``{cell, ops}``) — the
proposer's job (:mod:`precis.quest.tick`). A proposal with no structure
spec is still recorded as a logbook `hypothesis` but mints no sim — a weak
proposer produces no compute, visible rather than silently wrong.

Fresh candidates append a lineage log entry naming their structure and
the proposal chunk, so its rationale is reachable from the candidate's
fisheye. The tick carries the proposal receipt across stages; direct mint
callers record a proposal first. Existing-candidate retry paths never
append a second mint entry.

Compute dispatch is **off by default** (``compute=False`` on the tick); the
manual ``precis quest tick --compute`` and the autonomous coordinator loop
(:mod:`precis.quest.loop`, gated ``PRECIS_QUEST_LOOP_ENABLED``) turn it on.
``dispatch_relax`` reports the handler's relax outcome and version to callers.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from precis.errors import BadInput, NotFound
from precis.mcpd.verbcall import render_verb
from precis.quest.atomcost import atom_cost, dearest
from precis.quest.correction_policy import correction_policy, policy_era
from precis.quest.environment_basis import environment_basis
from precis.quest.failure_class import MECHANICAL as _FAILURE_MECHANICAL
from precis.quest.failure_class import SCIENCE as _FAILURE_SCIENCE
from precis.quest.failure_class import classify_untrusted as _classify_untrusted
from precis.quest.failure_class import untrusted_reasons as _untrusted_reasons
from precis.quest.frontier import _UNTRUSTED_VALUE_SUFFIX
from precis.quest.logbook import (
    LOG_KIND,
    MEASURED_BY,
    append_entry,
    link_entry_structures,
)
from precis.store import Tag
from precis.store.types import ChunkInsert
from precis.structure.canonical import geom_hash_c as _geom_hash_c
from precis.structure.engine_token import (  # noqa: F401  (re-exported: tests/callers use compute._autocatpath_*)
    _AUTOCATPATH_CACHE_EPOCH,
    _AUTOCATPATH_REQ_RE,
    _AUTOCATPATH_VERSION_ENV,
    _autocatpath_engine_token,
    _autocatpath_pinned_version,
)
from precis.structure.preflight import PreflightReason
from precis.structure.preflight import _preflight_enabled as _mlip_preflight_enabled
from precis.structure.preflight import preflight as _mlip_preflight
from precis.utils import trust_gate
from precis.workers.executors import suspended_job_types

if TYPE_CHECKING:
    from psycopg import Connection

    from precis.store import Store

log = logging.getLogger(__name__)

#: The GPU relax rung a quest dispatches by default (cheap ML potential).
_DEFAULT_FIDELITY = "ml"
_CANDIDATE_TAG = "candidate"

#: The tier ladder (docs/proposals — catpath ``search.screening``/``template``
#: bridge): **screening** (relax-only, ``template=parked``, catpath emits no
#: barrier scalar — cheap thermodynamic ranking) → **neb** (full NEB over the
#: coadsorbed template — catpath >= 0.10 resolves an unset ``template`` to
#: ``"coadsorbed"`` for ammonia — pruned by the fast-screening NEB stack) →
#: **verify** (the same coadsorbed network, exhaustive: no best_first
#: pruning, every step re-refined). The two NEB tiers differ by search
#: rigor, not network topology. Fidelity is monotonic in this order —
#: :data:`_TIER_FIDELITY` is the single source of truth other modules
#: (:mod:`precis.quest.graduate`) compare against.
_TIER_SCREENING = "screening"
_TIER_NEB = "neb"
_TIER_VERIFY = "verify"
_TIERS: tuple[str, ...] = (_TIER_SCREENING, _TIER_NEB, _TIER_VERIFY)
_TIER_FIDELITY: dict[str, int] = {_TIER_SCREENING: 0, _TIER_NEB: 1, _TIER_VERIFY: 2}

#: Quest-meta promotion caps (human-set at seed time — see
#: :func:`precis.quest.catalyst_seed.seed_catalyst_quest` — never written by
#: the tick/LLM loop, same convention as ``rubric_composite``).
_DEFAULT_TIER_PROMOTE_NEB = 2
_DEFAULT_TIER_PROMOTE_VERIFY = 3
#: Re-dispatches per pass of candidates whose competitor-set measures sit on
#: an older reaction network (``meta.fidelity_restale_cap``, same human-set
#: convention) — see :func:`promote_tiers`' third pass. A COUNT per pass,
#: not a time-windowed rate: cap=N permits up to N restale promotions each
#: time the pass runs, whatever the quest's tick cadence (gr649534).
#: ``0`` is a wider hold than the restale pass alone: it stops EVERY
#: automatic pathway re-mint on the quest (gr543908,
#: :func:`_automatic_rerun_hold`), promote passes and repair re-dispatches
#: included.
_DEFAULT_TIER_RESTALE = 2
#: How far into the provisional band (beyond the merged frontier) the restale
#: pass looks (``meta.fidelity_restale_band``): a catpath bump re-measures what
#: can change a decision, not every live neb candidate.
_DEFAULT_TIER_RESTALE_BAND = 3

#: Seeds the verify tier runs at minimum — three is catpath's own "minimum
#: for a meaningful spread" (docs/METHODS.md, uncertainty pooling); two would
#: clear ``insufficient_samples`` but report a spread of two points.
_VERIFY_MIN_SEEDS = 3

#: Seeds a neb-tier barrier dispatches up front (gr543165 ruling,
#: 2026-10-31): ≥2 independent seeds at dispatch — default 3 — not one
#: seed plus a rerun on gate failure.
_NEB_DISPATCH_SEEDS = 3


def _apply_tier_config(config: dict[str, Any], tier: str) -> dict[str, Any]:
    """Overlay a ladder ``tier`` onto a catpath reaction config.

    * ``screening`` — relax-only ranking: ``search.screening=True`` +
      ``template="parked"``. catpath's ``results.json`` then carries no
      barrier scalar; the harvest side sees an empty/thermo-only summary and
      lets that flow (:func:`_autocatpath_measures_from_job`). Parked lacks
      N–O scission after hydrogenation and N₂/N₂O coupling, so its
      competitor-set margins are not comparable with neb's; that is handled
      at rank time by the per-measure network basis, not by running
      screening on coadsorbed: a 2026-10-02 replay of 213 neb candidates
      with barriers stripped showed thermo-only margins on coadsorbed rank
      no better (Spearman 0.139 vs the barrier-based margin) at ~1.9× the
      structures (`me568760`).
    * ``neb`` — straight-to-NEB, overlaid with autocatpath's fast-screening
      NEB stack (three ``search`` knobs, each a *default* an explicit
      caller key overrides; a caller-pinned ``neb_schedule`` suppresses the
      whole overlay — hand-tuned NEB config wins wholesale). ``template`` is
      left unset: catpath >= 0.10 resolves it to ``"coadsorbed"`` for
      ammonia (fragment parking is opt-in only), so this tier already
      measures the full network (N2/N2O coupling + NH2OH branch); pinning
      it here would only churn the content key.

      - ``neb_schedule="best_first"`` (0.7): relax every endpoint first,
        then NEB frontier-first on the lowest-optimistic-span route,
        pruning any route whose optimistic span (a thermodynamic *lower
        bound* on its true TS) can't reach within ``neb_margin`` of the
        best refined span — provably safe (skips work, never hides a
        competitive route).
      - ``neb_optimizer="neb-ode"`` (0.8): ASE's adaptive NEBOptimizer vs.
        dense-Hessian BFGS — ~5× fewer MLIP evals for the same barrier on
        Pd(111)+N* in the screening regime
        (gr614723).
      - ``neb_batched=True`` (0.9, MACE-dtype fix 0.9.1, tether-guard fix
        0.11): one MLIP forward per step over all interior images instead
        of serial — physics-identical, runtime self-check degrades to
        serial on any mismatch. Composes with ``neb-ode`` on the
        single-band path (not with the inter-band ``neb_pool_size``, which
        the pipeline doesn't feed yet).

      Together: fewer edges NEB'd (best_first), fewer evals/edge (neb-ode),
      each eval GPU-saturated (batched) — the seed-wall-overrun fix.
    * ``verify`` — same NEB search, same coadsorbed network
      (``template="coadsorbed"`` pinned explicitly) but exhaustive (no
      best_first overlay) — the authoritative final pass re-refines every
      step, removing best_first's honest-absence caveats. Differs from
      ``neb`` by search rigor only.

    The overlay folds into :func:`_autocatpath_content_key` automatically,
    so each tier of the same candidate+reaction content-addresses onto its
    own job/pathway.
    """
    if tier == _TIER_SCREENING:
        cfg = {**config, "search": {**(config.get("search") or {}), "screening": True}}
        cfg["template"] = "parked"
        return cfg
    if tier == _TIER_VERIFY:
        # The authoritative pass must carry a real spread: catpath grades a
        # single-seed Estimate ``insufficient_samples`` (n < 2), which blocks
        # every branch fraction (``P_side``) built on it — a verify run on a
        # quest whose reaction config pins ``seeds: [0]`` would re-measure
        # the barrier and STILL leave selectivity unavailable (qu164903,
        # 2026-09-16). Fewer than :data:`_VERIFY_MIN_SEEDS` seeds are widened
        # to the default triple; an explicit >= 3 list is honoured as-is.
        search = dict(config.get("search") or {})
        seeds = search.get("seeds")
        if not isinstance(seeds, list) or len(seeds) < _VERIFY_MIN_SEEDS:
            search["seeds"] = list(range(_VERIFY_MIN_SEEDS))
        return {**config, "template": "coadsorbed", "search": search}
    # neb (or an unrecognized tier): the fast-screening NEB stack (best_first
    # scheduling + neb-ode optimizer + intra-band batching) unless the caller
    # pinned a schedule explicitly (then the whole hand-tuned NEB config wins).
    search = config.get("search") or {}
    if "neb_schedule" in search:
        return config
    return {
        **config,
        "search": {
            **search,
            "neb_schedule": "best_first",
            "neb_optimizer": "neb-ode",
            "neb_batched": True,
            # k-start barriers (engine >= 0.20.0, trust schema 2): 3 seeded
            # path inits per NEB, reporting the min over VALID paths — a
            # valid path's barrier is an upper bound, so min-over-starts
            # converges to the truth; the run-to-run ~1 eV path lottery
            # becomes a recorded n_valid/n_at_min instead. NOT ignorable by
            # older engines (strict Config), so this key rides the same ship
            # that bumps the fleet's autocatpath floor to 0.20.0.
            "neb_multistart": 3,
        },
    }


@dataclass(frozen=True)
class ComputeStep:
    candidates_created: int
    sims_dispatched: int
    results_harvested: int
    ruled_out: int
    notes: list[str]
    graduated: int = 0
    #: How many of this step's proposals hashed onto an ALREADY-EXISTING
    #: candidate (content-addressed dedup) — see :func:`_ensure_candidate_detail`.
    #: Each dup also gets a one-line ``observation`` in the quest logbook (so
    #: the proposer sees the miss next tick via :func:`precis.quest.tick._logbook_tail`)
    #: in addition to this count.
    duplicate_proposals: int = 0


def _canonical_spec(spec: dict[str, Any]) -> str:
    return json.dumps(spec, sort_keys=True, separators=(",", ":"))


def _candidate_slug(
    quest_id: int, spec: dict[str, Any], *, fresh_attempt: str | None = None
) -> str:
    """Content-addressed slug for the spec and its optional attempt key."""
    digest = hashlib.sha256(_canonical_spec(spec).encode()).hexdigest()[:10]
    slug = f"q{quest_id}cand-{digest}"
    if fresh_attempt is not None:
        attempt_digest = hashlib.sha256(fresh_attempt.encode()).hexdigest()[:10]
        slug = f"{slug}-{attempt_digest}"
    return slug


def _hub_for(store: Store) -> Any:
    from precis.dispatch import Hub

    return Hub(store=store)


def _geom_hash(scene: Any) -> str:
    """Canonical geometry hash — species + rounded scaled (fractional)
    positions, sorted, ``sha256[:12]`` (Slice 4c, candidate dedup). Two
    candidates that resolve to the same atoms in the same positions hash
    identically regardless of proposal name/spec-formatting, so
    :func:`precis.quest.frontier._flag_geom_duplicates` can flag a proposer
    re-discovering an existing material under a new name.

    Reads the precis-native :class:`~precis.structure.scene.Scene` (already
    loaded via ``store.structure_load`` at candidate-creation time) rather than
    materialising ASE ``Atoms`` — the candidate spec is built into a ``Scene``
    by :class:`~precis.handlers.structure.StructureHandler`'s own ``put`` (via
    ``precis.structure.ops.apply_ops``), so this needs no extra dependency and
    no second materialisation.
    """
    rows = sorted(
        (a.element, tuple(round(float(x), 3) for x in a.frac))
        for a in scene.atoms.values()
    )
    payload = json.dumps(rows, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()[:12]


#: Species an ``add_atom``/``add_atom_site`` op places as a *co-adsorbate*
#: (surface coverage) rather than as a dopant adatom — the θ axes the
#: conditions-effects report varies (docs/backlog/
#: pathway-conditions-effects-report.md Phase 1 item 2). A multi-atom
#: species (OH, H2O) arrives as one ``add_adsorbate``-style op once that op
#: exists; until then H/O are what a proposer can actually place.
_COADSORBATE_SPECIES = frozenset({"H", "O", "OH", "H2O", "N", "NH", "NH2", "NH3"})

#: Site name stamped when an atom was placed by raw fractional coordinates
#: (``add_atom``) rather than by naming a site (``add_atom_site``) — honest
#: "placed, site not named", never a guessed hollow/bridge/top.
_RAW_SITE = "frac"

#: Ops whose label mints the arithmetic can't account for — mirrored from
#: ``precis.structure.catalyst_label._UNCOUNTABLE_MINTS`` (the quest
#: package layers above structure, so the closed set is duplicated here
#: with its source named, not imported — the same convention
#: ``catalyst_label._ADSORBATE_ELEMENTS`` uses for this module).
_UNCOUNTABLE_MINTS = frozenset({"from_smiles", "import_fragment"})

#: Hill-formula parse for an ``add_adsorbate`` species' mint bookkeeping —
#: mirrored from ``precis.structure.catalyst_label._FORMULA_RE`` (same
#: duplication convention).
_FORMULA_RE = re.compile(r"([A-Z][a-z]?)(\d*)")


def _formula_counts(species: str) -> dict[str, int] | None:
    """``'H2O' → {'H': 2, 'O': 1}`` — mirrored from
    :func:`precis.structure.catalyst_label._formula_counts`."""
    counts = {el: int(n) if n else 1 for el, n in _FORMULA_RE.findall(species)}
    return counts or None


def _adsorbates() -> dict[str, Any]:
    """:data:`precis.structure.ops.ADSORBATES`, imported lazily — this
    module is loaded by the tick hot path and ``structure.ops`` pulls numpy
    in with it."""
    from precis.structure.ops import ADSORBATES

    return ADSORBATES


def _site_name(site: Any) -> str:
    """The site *type* an ``add_atom_site`` op named — its ``site`` is the
    object ``{"type": "hollow", "anchors": [...]}``
    (:func:`precis.structure.ops._op_add_atom_site`), so the type is the
    part worth carrying into the param space; the anchors are geometry."""
    if isinstance(site, dict):
        t = site.get("type")
        return str(t) if t else _RAW_SITE
    return str(site) if isinstance(site, str) and site else _RAW_SITE


def params_from_spec(
    spec: dict[str, Any] | None, *, base_element: str | None = None
) -> dict[str, Any]:
    """The candidate's point in the quest's named param space, derived from
    the structure spec's own ``ops`` — ``{dopant, n_dopant, site, coads,
    coads_site}``, each key present only when the ops establish it.

    This is the writer half of ``meta.params`` (:attr:`precis.quest.frontier.
    Candidate.params`, the §7.8 named param space): the seam
    ``quest-data-table-and-formula-discovery`` found read-but-never-fed. It
    reads the *proposal's* ops rather than the materialised geometry because
    the ops carry the two things atoms can't: whether a dopant was a
    substitution or an adatom, and which **named site** a co-adsorbate was
    placed on (gr345342 — the results table could only ever report a
    dopant's site, so an H-coverage series showed no site at all).

    ``site`` describes the dopant; ``coads`` maps species → count and
    ``coads_site`` species → the site each was placed on (``'frac'`` for a
    raw-coordinate placement, ``'mixed'`` when one species went to several
    sites). A spec with no ops, or only a ``slab``, yields ``{}``.

    ``base_element`` is the host the slab is made of (the quest's
    ``reaction_config.slab.element``); a ``slab`` op in the spec overrides
    it. More host atoms are never a dopant — a spec that builds its slab
    out of bare ``add_atom`` ops (test fixtures, hand-written specs) would
    otherwise read as an N-atom self-doping.

    ``vacancy`` ops are part of the point too (review td743564): a
    label-list removal names exactly which atoms left (a removed dopant
    leaves the stamp); an ``element``+``count`` site pick removes that
    many atoms of the element — *which* ones is unknowable from the ops
    alone, the count isn't — while an element-less pick draws the
    layer's majority (host) atoms and a ``fraction`` pick's count can't
    be sized off the ops. Mint bookkeeping (``hi`` counters like
    ``precis.structure.catalyst_label``'s) lets a by-label removal find
    an ``add_atom``/``add_adsorbate`` mint that never named its label.
    """
    ops = (spec or {}).get("ops")
    if not isinstance(ops, list):
        return {}
    host = base_element
    for op in ops:
        if isinstance(op, dict) and op.get("op") == "slab":
            el = op.get("element")
            if isinstance(el, str) and el:
                host = el
    # ``set_element`` is keyed by atom label and the stored key is stable
    # (:func:`precis.structure.ops._no_atom_msg` — a transmuted atom keeps
    # its number; only its displayed letter follows the new element), so
    # the same atom can be re-transmuted by a later op. Only the LAST
    # element each key ends up as counts: "dope aPd4 to Ag, then to Cu"
    # is one Cu dopant, and "dope aPd4 to Ag, then back to Pd" is none.
    # Counting per op instead would report two dopants for a corrected
    # choice.
    substituted: dict[str, str] = {}
    added: dict[str, str] = {}  # adatom dopant label -> element
    groups: list[dict[str, Any]] = []  # coads groups: species/site/els/labels
    removed: set[str] = set()  # labels a ``vacancy`` named directly
    site_kills: dict[str, int] = {}  # element -> count an anonymous pick removed
    hi: dict[str, int] = {}  # per-element mint high-water (labels never recycle)
    trusted = True  # mint arithmetic intact (an uncountable mint breaks it)
    for i, op in enumerate(ops):
        if not isinstance(op, dict):
            continue
        name = op.get("op")
        element = op.get("element")
        if not isinstance(element, str) or not element:
            element = None
        if name == "slab":
            # The op mints ``a<El><hi+1>`` … ``a<El><hi+nx*ny*nz>`` — the
            # counter moves even though the slab's atoms are never dopants.
            size = op.get("size")
            if element and isinstance(size, (list, tuple)) and len(size) == 3:
                try:
                    n_mint = int(size[0]) * int(size[1]) * int(size[2])
                except (TypeError, ValueError):
                    n_mint = 0
                if n_mint > 0:
                    hi[element] = hi.get(element, 0) + n_mint
        elif name == "set_element":
            if element is None:
                continue
            atom = op.get("atom")
            substituted[str(atom) if atom is not None else f"?{len(substituted)}"] = (
                element
            )
        elif name == "vacancy":
            if op.get("atom") is not None:
                removed.add(str(op["atom"]))
            elif isinstance(op.get("atoms"), list):
                removed.update(str(a) for a in op["atoms"])
            elif isinstance(op.get("site"), dict):
                v_site = op["site"]
                vel, cnt = v_site.get("element"), v_site.get("count")
                try:
                    countable = (
                        isinstance(vel, str)
                        and bool(vel)
                        and vel != host
                        and isinstance(cnt, (int, float))
                        and not isinstance(cnt, bool)
                        and cnt >= 1
                        and float(cnt).is_integer()
                    )
                except OverflowError:
                    countable = False
                if countable:
                    site_kills[str(vel)] = site_kills.get(str(vel), 0) + int(cnt)
        elif name in ("add_atom", "add_atom_site"):
            if element is None:
                continue
            lab = op.get("label")
            if lab is not None:
                label = str(lab)
            elif trusted:
                hi[element] = hi.get(element, 0) + 1
                label = f"a{element}{hi[element]}"
            else:
                label = f"?add{i}"
            if element == host:
                continue
            site = _site_name(op.get("site")) if name == "add_atom_site" else _RAW_SITE
            if element in _COADSORBATE_SPECIES:
                groups.append(
                    {
                        "species": element,
                        "site": site,
                        "els": {element},
                        "labels": {label},
                    }
                )
            else:
                added[label] = element
        elif name == "add_adsorbate":
            # A whole group (OH, H2O, NH2, …) from one named site — it
            # carries its species directly, no element-sniffing needed.
            species = op.get("species")
            if not isinstance(species, str) or not species:
                continue
            counts = _formula_counts(species)
            if counts is None:
                trusted = False
            labels: set[str] = set()
            if counts is not None and trusted:
                for e, n in counts.items():
                    start = hi.get(e, 0)
                    labels.update(f"a{e}{start + k}" for k in range(1, n + 1))
                    hi[e] = start + n
            groups.append(
                {
                    "species": species,
                    "site": _site_name(op.get("site")),
                    "els": set(counts) if counts else set(),
                    "labels": labels,
                }
            )
        elif name == "ring":
            # Mint bookkeeping only — a ring's atoms are never dopants,
            # but its minted labels move every later implicit mint.
            if element is not None:
                n_raw = op.get("n")
                try:
                    ring_n = int(n_raw) if isinstance(n_raw, (int, float, str)) else 0
                except (TypeError, ValueError):
                    ring_n = 0
                if ring_n > 0:
                    hi[element] = hi.get(element, 0) + ring_n
        elif name in _UNCOUNTABLE_MINTS:
            trusted = False
    units: list[tuple[str, Any]] = []  # ("entry", (element, site)) | ("group", g)
    for _label, element in sorted(substituted.items()):
        if element == host or _label in removed:  # back to host / removed
            continue
        units.append(("entry", (element, "subst")))
    for _label, element in added.items():
        if _label in removed or _label in substituted:
            continue
        units.append(("entry", (element, "adatom")))
    for g in groups:
        # A removed atom destroys the whole adsorbate — a remnant is not
        # the species the stamp names.
        if not g["labels"] & removed:
            units.append(("group", g))
    for element, n in site_kills.items():
        kept: list[tuple[str, Any]] = []
        for kind, u in units:
            hit = u[0] == element if kind == "entry" else element in u["els"]
            if hit and n:
                n -= 1
            else:
                kept.append((kind, u))
        units = kept
    dopants: list[str] = []
    dopant_sites: list[str] = []
    coads: dict[str, int] = {}
    coads_sites: dict[str, set[str]] = {}
    for kind, u in units:
        if kind == "entry":
            dopants.append(u[0])
            dopant_sites.append(u[1])
        else:
            coads[u["species"]] = coads.get(u["species"], 0) + 1
            coads_sites.setdefault(u["species"], set()).add(u["site"])
    out: dict[str, Any] = {}
    if dopants:
        out["dopant"] = ",".join(sorted(set(dopants)))
        out["n_dopant"] = len(dopants)
        sites = set(dopant_sites)
        out["site"] = next(iter(sites)) if len(sites) == 1 else "mixed"
    if coads:
        out["coads"] = dict(sorted(coads.items()))
        out["coads_site"] = {
            sp: (next(iter(s)) if len(s) == 1 else "mixed")
            for sp, s in sorted(coads_sites.items())
        }
    return out


def _quest_slab_element(store: Store, quest_id: int) -> str | None:
    """The quest's declared host element (``meta.reaction_config.slab.
    element``), or ``None`` — best-effort context for
    :func:`params_from_spec`, never fatal to candidate creation."""
    try:
        ref = store.get_ref(kind="quest", id=quest_id)
    except Exception:
        return None
    rc = (getattr(ref, "meta", None) or {}).get("reaction_config")
    if not isinstance(rc, dict):
        return None
    slab = rc.get("slab")
    el = slab.get("element") if isinstance(slab, dict) else None
    return str(el) if el else None


def _candidate_composition(
    scene: Any | None, spec: dict[str, Any] | None
) -> dict[str, int] | None:
    """Element -> atom count for a candidate, from the most reliable source
    available.

    Preferred: the actual materialised geometry (``scene``, the same
    :class:`~precis.structure.scene.Scene` :func:`_geom_hash` reads at the
    same call site) — every atom the spec's ``ops`` produced (host slab,
    substituted dopant, adsorbate) counted directly, so :func:`atom_cost`
    weighs what was actually built, not what was asked for.

    Fallback (``scene`` unavailable — a load failure means :func:`_geom_hash`
    itself already gave up too, see the caller): a coarse count straight
    from the un-materialised ``spec['ops']`` — a ``slab`` op's ``size``
    ``[nx, ny, nz]`` product IS the slab's atom count (confirmed by
    :func:`~precis.structure.ops._op_slab`'s own build), so the host element
    gets that weight; an ``add_atom``/``add_atom_site``/``set_element`` op (a
    dopant substitution or an adsorbate, site-symbolic or raw-coordinate)
    contributes one atom each. Order-of-magnitude only, matching
    :func:`atom_cost`'s own tolerance — this path only fires on the rare
    load failure.

    ``None`` when neither source yields any element.
    """
    if scene is not None:
        counts: dict[str, int] = {}
        for a in scene.atoms.values():
            counts[a.element] = counts.get(a.element, 0) + 1
        if counts:
            return counts
    if not isinstance(spec, dict):
        return None
    ops = spec.get("ops")
    if not isinstance(ops, list):
        return None
    counts = {}
    for op in ops:
        if not isinstance(op, dict):
            continue
        op_name = op.get("op")
        if op_name == "add_adsorbate":
            group = _adsorbates().get(str(op.get("species")))
            for el, _offset in group[1] if group else ():
                counts[el] = counts.get(el, 0) + 1
            continue
        element = op.get("element")
        if not isinstance(element, str) or not element:
            continue
        if op_name == "slab":
            size = op.get("size")
            n = 1
            if isinstance(size, (list, tuple)) and len(size) == 3:
                try:
                    n = max(1, int(size[0]) * int(size[1]) * int(size[2]))
                except (TypeError, ValueError):
                    n = 1
            counts[element] = counts.get(element, 0) + n
        elif op_name in ("add_atom", "add_atom_site", "set_element"):
            counts[element] = counts.get(element, 0) + 1
    return counts or None


def _stamp_atom_cost(
    store: Store, ref_id: int, composition: dict[str, int]
) -> float | None:
    """Best-effort ``atom_cost``/``atom_cost_dearest`` stamp onto ``ref_id``'s
    meta from a composition — isolated from the caller's own try/except (a
    bug in the pure arithmetic here must never cost the caller its own
    stamp, e.g. :func:`_ensure_candidate_detail`'s ``geom_hash``). Returns
    the stamped ``atom_cost`` (or ``None`` — absent composition price
    coverage, or a stamp failure), so a caller that also ratchets
    ``frontier_viewport`` (:func:`harvest_measures`) doesn't have to
    recompute it."""
    try:
        cost = atom_cost(composition)
        if cost is None:
            return None
        meta_stamp: dict[str, Any] = {"atom_cost": cost}
        dearest_note = dearest(composition)
        if dearest_note is not None:
            meta_stamp["atom_cost_dearest"] = dearest_note
        store.stamp_ref_meta(ref_id, meta_stamp)
        return cost
    except Exception:
        log.debug("_stamp_atom_cost: failed for ref %s", ref_id, exc_info=True)
        return None


def _dup_status_summary(store: Store, existing: Any) -> str:
    """One-line status for a duplicate-proposal note: a ``ruled-out:*`` tag,
    else an already-harvested barrier, else ``pending`` (no verdict yet)."""
    ruled = next(
        (
            str(t)
            for t in store.tags_for(existing.id)
            if str(t).startswith("ruled-out:")
        ),
        None,
    )
    if ruled is not None:
        return ruled
    meta = existing.meta or {}
    barrier = meta.get("barrier")
    if isinstance(barrier, (int, float)) and not isinstance(barrier, bool):
        return f"evaluated barrier={barrier:g}"
    return "pending"


def _note_duplicate_proposal(
    store: Store, quest_id: int, proposal: dict[str, Any], slug: str, existing: Any
) -> None:
    """Log a `duplicate proposal` observation so the proposer sees the miss
    next tick (:func:`precis.quest.tick._logbook_tail` feeds the tick prompt) —
    today's silent cache-hit gives the model no signal that it re-proposed
    something already tried."""
    name = str(proposal.get("name") or slug)
    status = _dup_status_summary(store, existing)
    append_entry(
        store,
        quest_id,
        text=f"duplicate proposal: {name} is already candidate {slug} (status: {status})",
        entry_type="observation",
        by=MEASURED_BY,
    )


def _note_symmetry_duplicate(
    store: Store, quest_id: int, proposal: dict[str, Any], existing_handle: str
) -> None:
    """Log a `symmetry-duplicate proposal` observation — the periodic-symmetry
    sibling of :func:`_note_duplicate_proposal`. The proposal's geometry
    resolved to the *same crystal* as an existing candidate under a lattice
    translation, an in-plane rotation, or an in-plane mirror
    (:func:`precis.structure.canonical.geom_hash_c`), so it was never wired
    in as a new candidate."""
    name = str(proposal.get("name") or "(unnamed)")
    append_entry(
        store,
        quest_id,
        text=(
            f"symmetry-duplicate proposal: {name} is the same crystal as "
            f"candidate {existing_handle} under lattice translation/rotation/"
            "mirror — not created as a new candidate"
        ),
        entry_type="observation",
        by=MEASURED_BY,
    )


def _symmetry_duplicate_candidate(store: Store, quest_id: int, chc: str) -> Any | None:
    """This quest's earlier candidate `structure` (if any) whose stamped
    ``meta.geom_hash_c`` equals ``chc`` — the canonical-frame sibling of the
    slug-addressed dedup above, catching a candidate that reformulates an
    already-explored crystal at a different absolute position/orientation.

    Reuses :func:`precis.quest.gaps._live_servers` (the same one-hop `serves`
    query :mod:`precis.quest.frontier` reads its candidates through). The
    fresh candidate this runs for is not yet linked `serves` this quest at
    the point it is called, so it can never self-match here.
    """
    from precis.quest.gaps import _live_servers

    for s in _live_servers(store, quest_id):
        if s.kind == "structure" and (s.meta or {}).get("geom_hash_c") == chc:
            return s
    return None


#: Cap on a rejection reason's length. A preflight report runs to several
#: hundred characters; the proposer needs its actionable head, and the logbook
#: tail this lands in shares the tick prompt's budget.
_REJECT_REASON_CAP = 300


def _reject_reason(exc: BaseException) -> str:
    """One short single-line summary of why a candidate spec was refused."""
    text = " ".join(str(exc).split())
    if len(text) > _REJECT_REASON_CAP:
        text = text[: _REJECT_REASON_CAP - 1].rstrip() + "…"
    return text or exc.__class__.__name__


def _note_rejected_proposal(store: Store, quest_id: int, name: str, reason: str) -> str:
    """Log a `rejected proposal` observation so the proposer sees *why* its spec
    produced no candidate, mirroring :func:`_note_duplicate_proposal`.

    Without this the drop is invisible from both sides: the frontier tree reads
    ``_(No candidates yet.)_`` as if the quest were idle, and the model — told
    nothing — re-emits the same malformed spec every tick (prod logged one
    ``slab`` arg-shape mistake 13× across three days before anyone noticed).
    Returns the note so the caller can also surface it in ``ComputeStep.notes``.
    """
    note = f"rejected proposal: {name} — {reason}"
    append_entry(
        store,
        quest_id,
        text=note,
        entry_type="observation",
        by=MEASURED_BY,
    )
    return note


def _resolve_parent_structure(
    store: Store, quest_id: int, parent_ref: Any
) -> Any | None:
    """Resolve a proposal's optional ``parent`` field to a live candidate
    `structure` ref of THIS quest, or ``None`` when unresolvable.

    ``parent_ref`` is normally the parent candidate's own content-addressed
    slug (``q<quest_id>cand-<digest>``, what :func:`_candidate_slug` mints —
    the same string the proposer sees echoed back in prior ticks), but a bare
    ref id or a universal handle (e.g. ``st5``) also resolves. A structure
    outside this quest's own candidate set does not count as lineage.
    """
    ident = str(parent_ref or "").strip()
    if not ident:
        return None
    ref = None
    if ident.lstrip("-").isdigit():
        ref = store.get_ref(kind="structure", id=int(ident))
    if ref is None:
        ref = store.get_ref(kind="structure", id=ident)
    if ref is None:
        from precis.utils.mentions import resolve_handle_target

        target = resolve_handle_target(store, ident)
        if target is not None:
            cand = store.fetch_refs_by_ids({target.dst_ref_id}).get(target.dst_ref_id)
            if cand is not None and cand.kind == "structure":
                ref = cand
    if ref is None or ref.kind != "structure":
        return None
    servers = store.links_for(quest_id, direction="in", relation="serves")
    if ref.id not in {ln.src_ref_id for ln in servers}:
        return None
    return ref


def _link_parent_if_present(
    store: Store, quest_id: int, proposal: dict[str, Any], child_ref_id: int
) -> str | None:
    """Wire the optional ``parent`` field (a proposal that *varies* an
    existing candidate) as a ``derived-from`` link, child → parent — the same
    relation :meth:`precis.handlers.structure.StructureHandler.derive` uses,
    so the frontier tree (:func:`precis.quest.frontier.render_frontier_tree`)
    reads one lineage vocabulary regardless of how the edge was made.

    Returns a one-line note when ``parent`` is present but unresolvable (never
    raises, never fails the proposal — a lineage miss is just weaker context
    for the frontier tree). Persist the miss for the next tick's context.
    Returns ``None`` when absent, self-referential, or
    successfully linked.
    """
    parent_ref = proposal.get("parent")
    if not parent_ref:
        return None
    parent = _resolve_parent_structure(store, quest_id, parent_ref)
    if parent is None:
        note = (
            f"lineage skipped for st{child_ref_id}: parent {str(parent_ref)[:120]!r} "
            "does not resolve to a live candidate of this quest. "
            "Compute eligibility is unchanged. To retry the lineage link, "
            "resubmit the proposal with a resolvable parent. With dispatch enabled, "
            "resubmission can also queue compute."
        )
        try:
            append_entry(
                store, quest_id, text=note, entry_type="observation", by=MEASURED_BY
            )
        except Exception:
            log.warning(
                "could not log lineage skip for structure %s",
                child_ref_id,
                exc_info=True,
            )
        return note
    if int(parent.id) == int(child_ref_id):
        return None  # self-reference — silently skip, not an error
    try:
        store.add_link(
            src_ref_id=child_ref_id, dst_ref_id=parent.id, relation="derived-from"
        )
    except Exception as e:
        return f"lineage link failed for parent {parent_ref!r}: {e}"
    return None


def _ensure_candidate_detail(
    store: Store,
    quest_id: int,
    proposal: dict[str, Any],
    *,
    hub: Any | None = None,
    slab_element: str | None = None,
) -> tuple[int | None, bool, str | None]:
    """:func:`ensure_candidate`'s full internals — ``(ref_id, was_duplicate,
    note)``. Split out so :func:`run_compute_step` can count dups + surface
    notes without changing :func:`ensure_candidate`'s public ``int | None``
    contract (existing direct callers/tests rely on it).

    The note carries either a lineage miss (candidate created, ``parent``
    unresolvable) or — whenever ``ref_id`` is ``None`` — the reason the
    proposal was refused. **Every ``None`` return pairs with a note**, so a
    dropped candidate is never silent; see :func:`_note_rejected_proposal`.

    ``slab_element`` is the quest's declared host (``meta.reaction_config.
    slab.element``) for :func:`params_from_spec`. A caller looping over a
    tick's proposals passes the one it already read, so the param stamp
    costs no extra query per candidate; ``None`` looks it up.
    """
    name = str(proposal.get("name") or "(unnamed)")
    spec = proposal.get("structure")
    if isinstance(spec, str):
        # A model that emits the spec as a quoted JSON string (copying the
        # prompt's `structure: {...}` shape a quote too far) — parse it
        # rather than drop the proposal; a non-dict result falls through to
        # the same refusal.
        try:
            spec = json.loads(spec)
        except ValueError:
            pass
    if not isinstance(spec, dict):
        return (
            None,
            False,
            _note_rejected_proposal(
                store,
                quest_id,
                name,
                "no `structure` spec — a candidate needs a structure object "
                "(`ops` and/or `cell`), not a name alone",
            ),
        )
    # A candidate needs a cell — either given directly, established by a bulk
    # template op (`slab`) / a `set_cell` op (a Pd(111) slab is 30+ atoms; the
    # proposer emits the compact `slab` op, not a hand-enumerated cell), or
    # inherited from `derive_from` (a clone of an existing candidate the ops
    # then vary — gr552641's dopant-substitution series off a baseline).
    ops = spec.get("ops") or []
    derive_from = str(spec.get("derive_from") or "").strip()
    if derive_from and spec.get("cell") is not None:
        return (
            None,
            False,
            _note_rejected_proposal(
                store,
                quest_id,
                name,
                "spec carries both `derive_from` and `cell` — the clone's cell "
                "is the parent's; drop `cell`",
            ),
        )
    has_cell = (
        spec.get("cell") is not None
        or bool(derive_from)
        or (
            isinstance(ops, list)
            and any(
                isinstance(o, dict) and o.get("op") in ("slab", "set_cell") for o in ops
            )
        )
    )
    if not has_cell:
        return (
            None,
            False,
            _note_rejected_proposal(
                store,
                quest_id,
                name,
                "spec establishes no cell — give a top-level `cell`, an op "
                "that sets one (`slab` for a metal surface, else `set_cell`), "
                "or `derive_from` a candidate to clone",
            ),
        )
    fresh_attempt = proposal.get("fresh_attempt")
    if fresh_attempt is not None:
        if not isinstance(fresh_attempt, str) or not fresh_attempt.strip():
            return (
                None,
                False,
                _note_rejected_proposal(
                    store, quest_id, name, "`fresh_attempt` must be a non-empty string"
                ),
            )
        fresh_attempt = fresh_attempt.strip()
    slug = _candidate_slug(quest_id, spec, fresh_attempt=fresh_attempt)
    existing = store.get_ref(kind="structure", id=slug)
    # A fresh attempt's stamp commits with its quest link. If the structure
    # survived an interrupted mint before that transaction, finish wiring it.
    if existing is not None and (
        fresh_attempt is None
        or (existing.meta or {}).get("fresh_attempt") == fresh_attempt
    ):
        _note_duplicate_proposal(store, quest_id, proposal, slug, existing)
        note = _link_parent_if_present(store, quest_id, proposal, int(existing.id))
        return int(existing.id), True, note

    ref = existing
    if ref is None:
        hub = hub or _hub_for(store)
        from precis.handlers.structure import StructureHandler

        if not proposal.get("name"):
            name = slug
        try:
            if derive_from:
                # Clone the named structure (slug or st<N> handle) and apply the
                # ops on top — StructureHandler.derive keeps the parent's atom
                # labels and records the derived-from link itself, so a dopant
                # series never re-enumerates the baseline's atoms (gr552641). No
                # normalize= is needed: the parent is already canonical and
                # set_element doesn't move atoms.
                StructureHandler(hub=hub).put(
                    id=slug,
                    title=name,
                    args={"derive_from": derive_from, "ops": ops},
                )
            else:
                # normalize=True: quest candidates all live in one canonical
                # periodic-symmetry frame (precis.structure.canonical.normalize_scene)
                # so a translation/rotation/mirror twin of an already-stored candidate
                # hashes identically below instead of minting a phantom sim.
                StructureHandler(hub=hub).put(
                    id=slug, text=json.dumps(spec), title=name, normalize=True
                )
        except Exception as exc:
            log.warning(
                "ensure_candidate: StructureHandler.put raised for quest %s slug %s "
                "— candidate not created",
                quest_id,
                slug,
                exc_info=True,
            )
            return (
                None,
                False,
                _note_rejected_proposal(store, quest_id, name, _reject_reason(exc)),
            )
        ref = store.get_ref(kind="structure", id=slug)
    if ref is None:  # pragma: no cover - insert_ref cite_key reclaim prevents this
        # put reported success but the slug still won't resolve to a live ref.
        # The cite_key reclaim in insert_ref (gr201814) closes the known path
        # here; reaching this now means a *different* orphaning bug. Never
        # silent — an uncounted candidate is exactly the invisible stall
        # gr201814 chased. Warn loudly and skip (don't raise: one bad candidate
        # must not discard the whole compute step's harvest).
        log.warning(
            "ensure_candidate: put succeeded but slug %s did not resolve to a "
            "live structure for quest %s — candidate orphaned, skipping wire",
            slug,
            quest_id,
        )
        return (
            None,
            False,
            _note_rejected_proposal(
                store,
                quest_id,
                name,
                f"internal error: candidate {slug} was stored but does not "
                "resolve — not your spec's fault, re-propose next tick",
            ),
        )
    # Load the fresh scene + compute both geometry hashes BEFORE the
    # link/tag tx (and before the legacy `geom_hash` dedup lived below) so a
    # periodic-symmetry duplicate can be caught and skipped rather than wired
    # in as a new candidate. A load/hash failure here disables BOTH the
    # canonical dedup and the stamp below — same fallback as the legacy
    # `geom_hash`-only code had, never fatal to candidate creation.
    scene: Any = None
    geom_hash: str | None = None
    geom_hash_canonical: str | None = None
    try:
        scene, _handles = store.structure_load(ref.id)
        geom_hash = _geom_hash(scene)
        geom_hash_canonical = _geom_hash_c(scene)
    except Exception:
        log.debug(
            "ensure_candidate: geom_hash stamp failed for %s", slug, exc_info=True
        )

    if geom_hash_canonical is not None and fresh_attempt is None:
        try:
            twin = _symmetry_duplicate_candidate(store, quest_id, geom_hash_canonical)
        except Exception:
            log.debug(
                "ensure_candidate: symmetry-duplicate lookup failed for %s",
                slug,
                exc_info=True,
            )
            twin = None
        if twin is not None:
            from precis.utils import handle_registry

            twin_handle = (
                handle_registry.try_format("structure", twin.id)
                or f"structure:{twin.id}"
            )
            _note_symmetry_duplicate(store, quest_id, proposal, twin_handle)
            try:
                store.stamp_ref_meta(ref.id, {"symmetry_duplicate_of": twin_handle})
                store.retire_ref(ref.id)
            except Exception:
                log.debug(
                    "ensure_candidate: cleanup of symmetry-duplicate %s failed",
                    slug,
                    exc_info=True,
                )
            note = _link_parent_if_present(store, quest_id, proposal, int(twin.id))
            return int(twin.id), True, note

    with store.tx() as conn:
        store.add_link(
            src_ref_id=ref.id, dst_ref_id=quest_id, relation="serves", conn=conn
        )
        store.add_tag(ref.id, Tag.open(_CANDIDATE_TAG), set_by="system", conn=conn)
        if fresh_attempt is not None:
            store.stamp_ref_meta(ref.id, {"fresh_attempt": fresh_attempt}, conn=conn)
    # ``meta.params`` — the candidate's point in the named param space,
    # derived from the ops (:func:`params_from_spec`) and overridden by
    # anything the proposer stamped itself. Written at creation time so the
    # results table and the series view read a stamp, not a re-derivation
    # from atoms that can't see a site or a substitution.
    if slab_element is None:
        slab_element = _quest_slab_element(store, quest_id)
    params = params_from_spec(spec, base_element=slab_element)
    proposed = proposal.get("params")
    if isinstance(proposed, dict):
        params.update(proposed)
    meta_stamp: dict[str, Any] = {}
    if geom_hash is not None:
        meta_stamp["geom_hash"] = geom_hash
        if geom_hash_canonical is not None:
            meta_stamp["geom_hash_c"] = geom_hash_canonical
    if params:
        meta_stamp["params"] = params
    if meta_stamp:
        try:
            store.stamp_ref_meta(ref.id, meta_stamp)
        except Exception:
            log.debug("ensure_candidate: meta stamp failed for %s", slug, exc_info=True)
    # atom_cost (slice B): composition-derived, no sim needed — stamped at
    # creation time so a candidate never spends a tick "awaiting" its own
    # cost. `scene` is `None` above when the load just failed (rare); the
    # composition fallback then reads straight off `spec`'s ops.
    composition = _candidate_composition(scene, spec)
    if composition is not None:
        _stamp_atom_cost(store, int(ref.id), composition)
    note = _link_parent_if_present(store, quest_id, proposal, int(ref.id))
    _note_minted_candidate(store, quest_id, proposal, int(ref.id))
    return int(ref.id), False, note


def _note_minted_candidate(
    store: Store, quest_id: int, proposal: dict[str, Any], candidate_id: int
) -> None:
    """Connect a fresh candidate to the exact hypothesis that motivated it.

    Only the new-candidate branch calls this; slug and symmetry retries
    return earlier. A direct caller or an older checkpoint has no proposal
    receipt, so preserve its rationale in a new hypothesis before linking.
    """
    entry_no: Any = proposal.get("_proposal_entry")
    proposal_chunk = None
    if isinstance(entry_no, int) and not isinstance(entry_no, bool) and entry_no > 0:
        proposal_chunk = store.chunks.get_chunk(quest_id, pos=entry_no - 1)
    if proposal_chunk is None or proposal_chunk.chunk_kind != "quest_log":
        name = str(proposal.get("name") or "(unnamed)")
        rationale = str(proposal.get("rationale") or "").strip()
        entry_no = append_entry(
            store,
            quest_id,
            text=f"candidate: {name} — {rationale}",
            entry_type="hypothesis",
            by="agent",
        )
        proposal_text = f"candidate: {name} — {rationale}"
    else:
        proposal_text = proposal_chunk.text
    proposal_handle = f"qu{quest_id}~{int(entry_no) - 1}"
    append_entry(
        store,
        quest_id,
        text=(
            f"minted [st{candidate_id}] from proposal [{proposal_handle}] — "
            f"{proposal_text}"
        ),
        entry_type="observation",
        by=MEASURED_BY,
        extra_meta={
            "section": "lineage",
            "candidate_id": candidate_id,
            "proposal_entry": proposal_handle,
        },
    )


def ensure_candidate(
    store: Store, quest_id: int, proposal: dict[str, Any], *, hub: Any | None = None
) -> int | None:
    """Create (or reuse) the `structure` server for a proposal's spec.

    Returns the structure ref id, or ``None`` when the proposal carries no
    usable structure spec (nothing to simulate). Content-addressed: a repeat
    proposal of the same material returns the existing structure (and logs a
    `duplicate proposal` observation — :func:`_note_duplicate_proposal`).
    A non-empty ``proposal['fresh_attempt']`` key bypasses geometry dedup
    and gives this spec a separate candidate identity. Replaying the same
    spec and key reuses that candidate. An optional ``proposal['parent']``
    (the slug/handle of a candidate this one
    varies) is wired as a ``derived-from`` lineage link
    (:func:`_link_parent_if_present`). See :func:`_ensure_candidate_detail`
    for the dup-count / lineage-note detail this wrapper discards.
    """
    return _ensure_candidate_detail(store, quest_id, proposal, hub=hub)[0]


@dataclass(frozen=True)
class RelaxDispatch:
    note: str
    outcome: Literal["queued", "reused", "available", "refused"]
    on_version: int | None = None


def dispatch_relax(
    store: Store,
    structure_ref_id: int,
    *,
    hub: Any | None = None,
    fidelity: str = _DEFAULT_FIDELITY,
    model: str | None = None,
    steps: int = 200,
    cell: str | None = None,
    fmax: float | None = None,
    preflight: str | None = None,
) -> RelaxDispatch:
    """Dispatch a relax on a candidate structure (the derived compute lane).

    A thin, **defensive** wrapper over ``StructureHandler.edit(op='relax')``:
    it mints the content-addressed ``struct_relax`` job (idempotent — a second
    dispatch of the same geometry collapses onto the in-flight job). We do NOT
    pass ``requested_by`` — that would arm a ``derived_job_succeeded`` auto-check
    that *closes* the requester, and a quest never closes; the loop instead
    harvests measures when they land (:func:`harvest_measures`). Returns a short
    status note with the outcome and its structure version. Handler refusals
    stay local to the candidate so a compute hiccup does not fail the tick.
    """
    refs = store.fetch_refs_by_ids({structure_ref_id})
    ref = refs.get(structure_ref_id)
    if ref is None or ref.slug is None:
        return RelaxDispatch(
            f"relax skipped: structure {structure_ref_id} not found", "refused"
        )
    hub = hub or _hub_for(store)
    from precis.handlers.structure import RelaxResponse, StructureHandler

    op: dict[str, Any] = {"op": "relax", "fidelity": fidelity, "steps": steps}
    for key, value in {
        "model": model,
        "cell": cell,
        "fmax": fmax,
        "preflight": preflight,
    }.items():
        if value is not None:
            op[key] = value
    try:
        response = StructureHandler(hub=hub).edit(id=str(ref.slug), ops=[op])
    except Exception as e:
        return RelaxDispatch(f"relax dispatch failed for {ref.slug}: {e}", "refused")
    if not isinstance(response, RelaxResponse) or response.ref_id is None:
        return RelaxDispatch(
            f"relax dispatch failed for {ref.slug}: {response.body}", "refused"
        )
    if response.ref_id == structure_ref_id:
        return RelaxDispatch(
            f"relax[{fidelity}] result available for {ref.slug}",
            "available",
            response.on_version,
        )
    outcome: Literal["queued", "reused"] = "reused" if response.reused else "queued"
    return RelaxDispatch(
        f"relax[{fidelity}] {outcome} for {ref.slug} (jo{response.ref_id})",
        outcome,
        response.on_version,
    )


def _job_status(tags: list[Any]) -> str | None:
    """The ``STATUS:`` value off a job's tag list — mirrors
    :func:`precis.handlers.job._status_of` (duplicated rather than imported,
    same call as :mod:`precis.workers.job_types.struct_search`'s own
    ``_CANDIDATE_TAG`` copy: a `quest/` module importing back from
    `handlers/job.py` risks the cycle the registry's lazy loading otherwise
    avoids)."""
    for t in tags:
        s = str(t)
        if s.startswith("STATUS:"):
            return s[len("STATUS:") :]
    return None


def _find_job_by_idem_key(store: Store, idem_key: str) -> tuple[int, str | None] | None:
    """The live ``job`` ref (ANY status) carrying ``meta.idem_key ==
    idem_key``, or ``None`` — ``(job_id, status)``.

    Unlike :meth:`precis.handlers.job.JobHandler._lookup_idem` (which only
    sees **non-terminal** jobs — the retry contract every other job_type
    wants), a ``struct_search`` dispatch must also see a *terminal*
    (succeeded/failed) job: slice 1 dispatches at most one search per
    (quest, config) ever — a failed search is not auto-retried
    (:func:`dispatch_search`'s docstring) — so the terminal-status exclusion
    that lets ``JobHandler.put`` mint a fresh attempt on retry would let this
    caller mint a second search job for the identical config.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT ref_id FROM refs WHERE kind = 'job' AND retired_at IS NULL "
            "AND meta->>'idem_key' = %s ORDER BY ref_id DESC LIMIT 1",
            (idem_key,),
        ).fetchone()
    if row is None:
        return None
    job_id = int(row[0])
    return job_id, _job_status(store.tags_for(job_id))


def dispatch_search(
    store: Store, quest_id: int, *, hub: Any | None = None
) -> str | None:
    """Spend the tick's WIP slot on an AGOX/GOFEE surrogate search instead of
    an LLM-authored structure (global structure search slice 1, shipped
    2026-09-20; slices 2/3 in `docs/backlog/global-structure-search-slice-*`).

    Opt-in via the quest ref's ``meta.search`` (a dict): ``seed`` (a
    structure slug/id/handle that must already ``serve`` this quest — the
    same lineage check :func:`_link_parent_if_present` uses via
    :func:`_resolve_parent_structure`), ``box``/``add`` (required, the same
    shape ``struct_search``'s params schema takes), and optional
    ``algo``/``model``/``budget``/``top_k``/``timeout_s``, passed straight
    through to the job.

    Returns ``None`` when the quest hasn't opted in (no ``meta.search``
    dict) — :func:`~precis.quest.tick._TickRun._stage_compute` then spends
    the whole WIP slot on the LLM's own proposals, unchanged from today.
    Otherwise always returns a one-line note:

    * ``"search skipped: ..."`` — the seed doesn't resolve/serve, or the
      config is missing ``box``/``add``. Not logged here: ``_stage_compute``
      writes every non-``None`` note to the quest logbook as an
      ``observation`` (one writer, so a misconfigured quest that ticks
      forever doesn't double its logbook growth).
    * ``"search: idem_key already exists as job <id> (...)"`` — one search
      per (quest, seed, box, add, algo, model, budget) ever; changing
      ``box``/``add``/... re-arms it (a fresh idem key). A **failed**
      existing job is NOT retried automatically in this slice — the note
      says so, so a human edits ``meta.search`` to re-arm deliberately.
    * ``"search[<algo>] dispatched for <seed slug> (budget <n>)"`` — a fresh
      ``struct_search`` job was minted. This is the only shape
      ``_stage_compute`` reads back to know the slot was spent.

    Never raises past param/spec validation errors it can turn into a note;
    the caller (``_stage_compute``) additionally wraps the call itself, same
    convention as ``run_compute_step``'s own defensive wrapping.
    """
    quest_ref = store.get_ref(kind="quest", id=quest_id)
    search_cfg = (getattr(quest_ref, "meta", None) or {}).get("search")
    if not isinstance(search_cfg, dict):
        return None

    seed_ident = search_cfg.get("seed")
    seed_ref = (
        _resolve_parent_structure(store, quest_id, seed_ident) if seed_ident else None
    )
    if seed_ref is None:
        return f"search skipped: seed {seed_ident!r} does not serve this quest"

    box = search_cfg.get("box")
    add = search_cfg.get("add")
    if not box or not add:
        return "search skipped: meta.search needs both box and add"

    algo = str(search_cfg.get("algo") or "gofee")
    model = search_cfg.get("model") or None
    budget = int(search_cfg.get("budget") or 200)
    top_k = int(search_cfg.get("top_k") or 10)
    timeout_s = search_cfg.get("timeout_s")

    try:
        seed_scene, _handles = store.structure_load(seed_ref.id)
    except Exception as exc:
        return f"search skipped: seed {seed_ref.slug} failed to load ({exc})"

    from precis.structure import cache as relax_cache

    seed_sha = relax_cache.structure_sha(seed_scene)
    config_key = _canonical_spec(
        {"box": box, "add": add, "algo": algo, "model": model, "budget": budget}
    )
    idem_key = f"struct_search:{quest_id}:{seed_sha}:{config_key}"

    existing = _find_job_by_idem_key(store, idem_key)
    if existing is not None:
        job_id, status = existing
        if status == "failed":
            return (
                f"search: idem_key already exists as job {job_id} "
                "(failed — edit meta.search to re-arm)"
            )
        return (
            f"search: idem_key already exists as job {job_id} "
            f"(status {status or 'unknown'})"
        )

    params: dict[str, Any] = {
        "seed_ref_id": seed_ref.id,
        "on_version": store.structure_version(seed_ref.id),
        "box": box,
        "add": add,
        "algo": algo,
        "budget": budget,
        "top_k": top_k,
        "quest_id": quest_id,
    }
    if model:
        params["model"] = model
    if timeout_s is not None:
        params["timeout_s"] = timeout_s
    # Same DFT-node pin struct_relax's own dispatch reads
    # (handlers/structure.py::_dispatch_relax) — deploy renders it from
    # topology; unset just leaves the claim gate to route by capability
    # alone (`has_gpaw`) rather than failing this dispatch synchronously.
    dft_node = os.environ.get("PRECIS_DFT_NODE")
    if dft_node:
        params["target_node"] = dft_node

    hub = hub or _hub_for(store)
    try:
        hub.sibling("job").put(
            job_type="struct_search",
            executor="ssh_node",
            parent_id=seed_ref.id,
            params=params,
            idem_key=idem_key,
        )
    except Exception as exc:
        return f"search dispatch failed for {seed_ref.slug}: {exc}"
    return f"search[{algo}] dispatched for {seed_ref.slug} (budget {budget})"


#: Env pin for the node(s) that run autocatpath (have the plugin + an ML backend).
#: Comma-separated list → the seed fan-out round-robins across them. When unset
#: the routed set comes from the `gpu` resource_slots map; no GPU hosts at all →
#: force-EMT keeps an in-process demo cheap.
_AUTOCATPATH_ROUTE_NODE_ENV = "PRECIS_AUTOCATPATH_ROUTE_NODE"


#: Env pin for the autocatpath NEB wall-time hint (see :func:`_autocatpath_wall_seconds`).
_AUTOCATPATH_WALL_SECONDS_ENV = "PRECIS_AUTOCATPATH_WALL_SECONDS"


#: Env pin for the verify-tier wall hint (see :func:`_autocatpath_wall_seconds`);
#: unset → the verify floor below.
_AUTOCATPATH_VERIFY_WALL_SECONDS_ENV = "PRECIS_AUTOCATPATH_VERIFY_WALL_SECONDS"

#: Floor (s) for the verify-tier wall hint when its env pin is unset — 48 h,
#: the clamp ceiling (gr614723; evidence in :func:`_autocatpath_wall_seconds`).
#: Exhaustive verify seeds have outlasted the previous 25 h runner deadline.
_DEFAULT_VERIFY_WALL_SECONDS = 172800


#: Interim GB10 unified-memory guard (gr491506): the fixed
#: ``search.neb_pool_size`` precis stamps on a GPU-routed MACE run.
#: autocatpath's ``"auto"`` governor sizes the pooled-NEB batch by
#: wall-time-per-graph, not by a hard memory ceiling — on jo489257
#: (the second DGX node, 2026-10-16) it pooled 37 bands into one MACE forward and the
#: driver's unified-memory allocations (invisible to RSS and the unit's
#: MemoryMax) triggered a global OOM kill. 4 keeps the batch small until
#: the engine-side fix (a pending catpath PR) ships; pool width measured
#: ~neutral for wall time on the GB10 anyway (catpath
#: docs/GPU_BATCHING.md §Measured), so the cap costs nothing. Applied
#: via ``setdefault``: an explicit per-quest ``search.neb_pool_size``
#: wins. Remove when the catpath fix is released and adopted.
_GB10_MACE_NEB_POOL_SIZE = 4


#: Env pin for the CPU set seed children run on (``taskset -c``); unset/blank →
#: unpinned. See :func:`_autocatpath_seed_cpuset`.
_AUTOCATPATH_SEED_CPUSET_ENV = "PRECIS_AUTOCATPATH_SEED_CPUSET"

#: Same grammar as ``precis_pathway.runner._CPUSET_RE`` (this module is the
#: pure half of the bridge and does not import ``precis_pathway``).
_CPUSET_RE = re.compile(r"^\d+(-\d+)?(,\d+(-\d+)?)*$")


def _autocatpath_seed_cpuset() -> str | None:
    """CPU set (``"0-4,10-14"``) to stamp into each seed job's
    ``params.resources.cpuset``, or None to run unpinned.

    Env-tunable (``PRECIS_AUTOCATPATH_SEED_CPUSET``): it keeps a seed child off
    the cores a co-tenant needs (the MPI DFT image, or serving) on a 20-core
    GPU twin. ``precis_pathway.seed_job`` hands the value to
    ``runner._pinned_cmd``, which prepends ``taskset -c``. Blank or unset →
    None; a value outside the runner's cpuset grammar logs one warning and
    returns None (unpinned), as if unset. Stamped on seed jobs only, never the
    aggregate. Reviewer verdict: ``reviews/chemistry.review.md`` §10.
    """
    raw = (os.environ.get(_AUTOCATPATH_SEED_CPUSET_ENV) or "").strip()
    if not raw:
        return None
    if not _CPUSET_RE.match(raw):
        log.warning(
            "%s=%r is not a cpuset (e.g. '0-4,10-14'); seeds run unpinned",
            _AUTOCATPATH_SEED_CPUSET_ENV,
            raw,
        )
        return None
    return raw


def _autocatpath_wall_seconds(tier: str | None = None) -> int:
    """Wall-time hint (s) stamped into each autocatpath job's resources.

    General NEB defaults to 24 h (PRECIS_AUTOCATPATH_WALL_SECONDS); exhaustive
    coadsorbed verify seeds get 48 h (PRECIS_AUTOCATPATH_VERIFY_WALL_SECONDS).
    Recent seeds exhausted the former 2.5 h general and 25 h verify runner
    deadlines (gr614723), so the longer defaults preserve their scientific
    search rather than cutting convergence or replaying the failed population.

    An unset or malformed verify pin uses
    ``max(general value, _DEFAULT_VERIFY_WALL_SECONDS)``; a malformed general
    pin uses its 24 h default. Explicit pins clamp to 60 s–48 h. ssh_node
    adds its existing 3600 s margin, giving default deadlines of 25 h and
    49 h. ``params.resources.wall_seconds`` drives both the initial lease and
    detached deadline; the dispatch regressions in tests/test_quest_compute.py
    exercise that wiring. Raising a wall also releases older, shorter
    timeout holds under the existing bounded harvest/retry policy.
    """
    if tier == _TIER_VERIFY:
        raw = os.environ.get(_AUTOCATPATH_VERIFY_WALL_SECONDS_ENV)
        if raw is not None:
            try:
                return max(60, min(172_800, int(raw)))
            except ValueError:
                pass  # malformed pin → the verify floor, as if unset
        return max(_autocatpath_wall_seconds(), _DEFAULT_VERIFY_WALL_SECONDS)
    try:
        n = int(os.environ.get(_AUTOCATPATH_WALL_SECONDS_ENV, "86400"))
    except ValueError:
        return 86400
    return max(60, min(172_800, n))


#: The engine-version token (``_autocatpath_engine_token`` & co.) lives in
#: :mod:`precis.structure.engine_token` — imported above — so wheel-side
#: ``structure/neb.py`` need not import this module.

#: Precis-side summary-contract revision folded into the idem keys
#: alongside the engine token: a completed job's reusable artifact
#: includes the scalar summary stamped by _dispatch_common.summarize, so
#: when THAT contract changes (new/renamed measure keys) completed jobs
#: are stale for harvest even on the same engine. Bump on any
#: summarize() output-schema change. s2 = engine-scorecard margins
#: (selectivity_margin/trap_margin/poison_margin off results.score)
#: replacing the 0.5.2 span-based lifts. s3 = in-process microkinetics
#: (tof/log_tof/log_tof_p5/log_tof_p95/kinetics_trusted/kinetics_note/
#: drc_top — precis_pathway.runner.run_kinetics + _dispatch_common.
#: _kinetics_scalars) folded onto the aggregate's own summary — a completed
#: pre-s3 aggregate job carries none of these keys, so it must re-key for
#: harvest to pick them up.
_AUTOCATPATH_SUMMARY_REV = "s3"


def _autocatpath_current_version() -> str | None:
    """The version floor trust reads: the ``PRECIS_AUTOCATPATH_VERSION``
    env override, else the dist pin — and NO epoch fallback. The epoch is
    a re-key constant, never a real version (see
    :func:`_pinned_network_basis`), so it must not answer "is this
    evidence stale" the way :func:`_autocatpath_engine_token` answers
    "does this idem key still match". The one expression the harvest,
    the restale lane and ``view='trust'`` share — paired with
    :func:`precis.utils.trust_gate.engine_version_stale`."""
    return os.environ.get(_AUTOCATPATH_VERSION_ENV) or _autocatpath_pinned_version()


def _autocatpath_content_key(
    config: dict[str, Any], slab_extxyz: str, *, rerun_nonce: str | None = None
) -> str:
    """Stable idempotency key for an (engine, reaction, exported slab) triple.

    Its own hash (not autocatpath's ``content_key``) so this stays precis-native — a
    re-dispatch of the same engine + geometry + reaction collapses onto the
    in-flight job, while a new engine build (a changed
    :func:`_autocatpath_engine_token`) deliberately misses the old job so the
    candidate is re-scored.

    ``rerun_nonce`` (:func:`request_rerun`'s deliberate-replay salt) folds an
    extra line into the payload, so a rerun of an UNCHANGED
    (engine, reaction, slab) still mints a fresh pathway/job tree instead of
    deduping onto the earlier result it is re-measuring. ``None`` keeps the
    byte-identical payload every existing caller hashes today.
    """
    payload = (
        _autocatpath_engine_token()
        + "+"
        + _AUTOCATPATH_SUMMARY_REV
        + "\n"
        + _canonical_spec(config)
        + "\n"
        + slab_extxyz
    )
    if rerun_nonce is not None:
        payload += f"\nrerun={rerun_nonce}"
    return hashlib.sha256(payload.encode()).hexdigest()


def _autocatpath_reaction_key(config: dict[str, Any]) -> str:
    """The reaction part of :func:`_autocatpath_content_key`'s inputs —
    the canonical spec alone, no engine token and no slab geometry.

    Stamped on the pathway ref at dispatch (``meta.reaction_key``) so a
    re-dispatch can tell "the candidate's current pathway for the same
    reaction" apart from "a pathway for a different reaction" — the slug
    can't answer that (its key folds reaction + geometry + engine
    together), and ``meta.config`` on a ready pathway is catpath's
    normalized *effective* config, not the dispatch-time spec this hashes.
    Two reactions under one candidate therefore keep independent pathways,
    while a fresher evaluation of the SAME reaction supersedes the prior
    (see :func:`dispatch_autocatpath`'s supersede stamp).
    """
    return hashlib.sha256(_canonical_spec(config).encode()).hexdigest()


def _autocatpath_seed_content_key(
    config: dict[str, Any],
    slab_extxyz: str,
    seed: int,
    model_index: int,
    *,
    rerun_nonce: str | None = None,
) -> str:
    """Idem key for ONE ``(model, seed)`` fan-out unit (§B-1, gr180096): the
    same (engine, reaction, exported slab) triple :func:`_autocatpath_content_key`
    hashes, plus which seed / ``mlip.specs()`` entry. The engine-version fold
    is the same standing fix as the base key — MUST stay in the payload so a
    redeployed autocatpath re-keys every seed instead of dedup-pinning a
    stale partial (the qu164903 trap this whole module's docstring warns
    about, now scoped per-seed). ``rerun_nonce`` rides along for the same
    reason it does on the base key — a rerun's seeds must not collapse onto
    the earlier run's todos.
    """
    payload = (
        _autocatpath_engine_token()
        + "+"
        + _AUTOCATPATH_SUMMARY_REV
        + "\n"
        + _canonical_spec(config)
        + "\n"
        + slab_extxyz
        + f"\nseed={seed}\nmodel_index={model_index}"
    )
    if rerun_nonce is not None:
        payload += f"\nrerun={rerun_nonce}"
    return hashlib.sha256(payload.encode()).hexdigest()


#: Precis-native mirror of autocatpath's ``SearchConfig.seeds`` default
#: (``[0, 1, 2]``) — used only when a config omits ``search.seeds``. Compute
#: dispatch stays "no autocatpath import" (see :func:`dispatch_autocatpath`'s
#: docstring): this module never imports the ``autocatpath`` package, so the
#: fan-out shape is read straight off the plain config dict. Keep in sync
#: with ``autocatpath.config.SearchConfig``.
_AUTOCATPATH_DEFAULT_SEEDS: tuple[int, ...] = (0, 1, 2)


def _autocatpath_mlip_specs(config: dict[str, Any]) -> list[tuple[str, str | None]]:
    """Precis-native mirror of ``autocatpath.config.MLIPConfig.specs()`` —
    the ``(backend, model)`` pairs a run covers. Multi-model
    (``mlip.models``) splits into one spec per entry (``"backend:model"`` or
    a bare model name against the top-level backend); otherwise it's the
    single ``(backend, model)`` pair. Read straight off the plain config
    dict rather than importing ``autocatpath.config.Config`` — see
    :func:`dispatch_autocatpath`'s docstring for why. Keep in sync with
    ``MLIPConfig.specs()``.
    """
    mlip = config.get("mlip") or {}
    backend = str(mlip.get("backend") or "emt")
    models = mlip.get("models") or []
    if models:
        out: list[tuple[str, str | None]] = []
        for m in models:
            m = str(m)
            if ":" in m:
                b, mm = m.split(":", 1)
                out.append((b, mm or None))
            else:
                out.append((backend, m))
        return out
    return [(backend, mlip.get("model"))]


def _autocatpath_search_seeds(config: dict[str, Any]) -> list[int]:
    """Precis-native mirror of ``autocatpath.config.SearchConfig.seeds``
    default. See :func:`_autocatpath_mlip_specs` for why this reads the
    plain dict rather than importing autocatpath."""
    seeds = (config.get("search") or {}).get("seeds")
    if not seeds:
        return list(_AUTOCATPATH_DEFAULT_SEEDS)
    return [int(s) for s in seeds]


def _neb_multiseed_config(config: dict[str, Any]) -> dict[str, Any]:
    """The gr543165 multi-seed-at-dispatch overlay for a neb-tier run:
    a declared ``search.seeds`` shorter than :data:`_NEB_DISPATCH_SEEDS`
    is widened with fresh numbers past its max (the declared list still
    leads), so every neb dispatch lands ≥2 — default 3 — independent
    seeds up front. An explicit caller ``seeds`` list (a rerun's) never
    reaches here — the caller named exactly what it wanted."""
    declared = list(dict.fromkeys(_autocatpath_search_seeds(config)))
    if len(declared) >= _NEB_DISPATCH_SEEDS:
        return config
    nxt = max(declared, default=-1) + 1
    declared += list(range(nxt, nxt + _NEB_DISPATCH_SEEDS - len(declared)))
    return {
        **config,
        "search": {**(config.get("search") or {}), "seeds": declared},
    }


def _find_child_todo_by_content_key(
    store: Store, parent_id: int, content_key: str
) -> int | None:
    """A live ``kind='todo'`` child of ``parent_id`` whose
    ``meta.content_key`` matches — the content-addressing seam
    :func:`dispatch_autocatpath`'s tree mint uses so a re-dispatch reuses the
    existing aggregate / per-seed todo instead of minting a duplicate
    (regardless of that todo's current status — open, doing, or done)."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT ref_id FROM refs WHERE kind = 'todo' AND parent_id = %s "
            "AND retired_at IS NULL AND meta->>'content_key' = %s "
            "ORDER BY ref_id LIMIT 1",
            (parent_id, content_key),
        ).fetchone()
    return int(row[0]) if row else None


def _ensure_autocatpath_todo(
    store: Store,
    *,
    parent_id: int,
    content_key: str,
    title: str,
    meta: dict[str, Any],
) -> int:
    """Content-addressed ``get-or-create`` for one node of the autocatpath
    fan-out tree (the aggregate todo, or one per-seed todo under it).

    Reused (not re-minted) on a repeat :func:`dispatch_autocatpath` call for
    the same ``(parent, content_key)`` — this is the "retry skips completed
    seeds" contract: a seed whose todo already exists, in ANY state
    (queued/running/done), is left alone rather than duplicated.

    Uses ``store.insert_ref`` directly rather than ``TodoHandler.put`` —
    same reason the pathway ref just above is a raw ``insert_ref``: this
    tree's parent is the candidate `structure` ref (compute-lane),
    and ``TodoHandler.put``'s ``check_parent_exists`` guard only accepts
    another ``todo`` as a NEW todo's parent (the human-facing intent tree's
    invariant) — these nodes are internal compute-lane machinery, not part
    of that tree, so they bypass the handler layer the same way the
    `pathway` ref does.
    """
    existing = _find_child_todo_by_content_key(store, parent_id, content_key)
    if existing is not None:
        return existing
    with store.tx() as conn:
        ref = store.insert_ref(
            kind="todo",
            slug=None,
            title=title,
            meta={**meta, "content_key": content_key},
            parent_id=parent_id,
            conn=conn,
        )
        store.add_tag(ref.id, Tag.open("ephemeral"), set_by="system", conn=conn)
    return int(ref.id)


def _seed_todo_paused(store: Store, seed_todo_id: int) -> bool:
    """Does the seed leaf carry an open pause tag (``child-failed:<job>``,
    ``halt``, ``ask-user``, …) — the same set the ssh_node claim gate
    (``parent_not_paused``) refuses to run jobs under?

    A job minted under such a todo can never be claimed, so
    :func:`dispatch_autocatpath` holds the re-mint instead.
    """
    from precis.store._todo_sql import _doable_exclusion_clause

    with store.pool.connection() as conn:
        row = conn.execute(
            f"""
            SELECT EXISTS (
              SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
               WHERE rt.ref_id = %s AND t.namespace = 'OPEN'
                 AND {_doable_exclusion_clause()}
            )
            """,
            (seed_todo_id,),
        ).fetchone()
    return bool(row and row[0])


def _seed_todo_handled(store: Store, seed_todo_id: int) -> bool:
    """Does the seed leaf at ``seed_todo_id`` need no fresh ``autocatpath_seed``
    job — i.e. is it *handled* rather than *stuck*?

    True iff either:

    * the todo's own ``STATUS`` is terminal-closed (``done`` / ``won't-do``);
      or
    * it already has a live ``kind='job'`` child whose ``STATUS`` is anything
      but ``failed``/``cancelled`` — i.e. ``succeeded``, or still non-terminal
      (``queued``/``running``/…).

    Deliberate dual of :mod:`precis.workers.auto_check_evaluators.
    child_job_succeeded`'s resolution predicate ("any child job
    ``STATUS:succeeded`` and no live sibling todo"): a seed whose job just
    succeeded but whose auto_check pass hasn't yet flipped the todo to
    ``done`` (runs one dispatch tick behind, see that evaluator's guard 2)
    still reads *handled* here via the job's own STATUS, never re-minted
    out from under the pending flip.

    Only a seed with **no** job (a todo minted by a prior dispatch that
    crashed before ``jobs.put`` landed) or one whose only job(s) are
    ``failed``/``cancelled`` returns ``False`` —
    :func:`dispatch_autocatpath`'s fan-out then falls through to
    :func:`_ensure_autocatpath_todo` (get-or-create, reuses this SAME todo)
    and a fresh ``jobs.put``. Safe even on a race with the idem-key check:
    ``JobHandler._lookup_idem`` (``handlers/job.py``) independently treats
    terminal statuses as non-blocking, so a same-``idem_key`` ``jobs.put``
    mints a new job under the existing todo either way — this predicate
    decides *whether* to call ``jobs.put``, idem backstops the call itself.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            SELECT
              COALESCE(
                (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                  WHERE rt.ref_id = st.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                'open'
              ) IN ('done', 'won''t-do')
              OR EXISTS (
                    SELECT 1 FROM refs j
                      JOIN ref_tags rt2 ON rt2.ref_id = j.ref_id
                      JOIN tags t2 ON t2.tag_id = rt2.tag_id
                     WHERE j.parent_id = st.ref_id AND j.kind = 'job'
                       AND j.retired_at IS NULL
                       AND t2.namespace = 'STATUS'
                       AND t2.value NOT IN ('failed', 'cancelled')
                  )
            FROM refs st WHERE st.ref_id = %(sid)s
            """,
            {"sid": seed_todo_id},
        ).fetchone()
    # A missing todo (shouldn't happen — the caller only calls this with an
    # id it just found via _find_child_todo_by_content_key) reads as handled
    # rather than stuck: fail toward "leave it alone", not toward re-minting.
    return bool(row[0]) if row else True


#: Lead of the refusal :func:`dispatch_autocatpath` returns when no route node
#: has a live ssh_node lane (gr495691). Callers that retry, reset a counter or
#: re-queue on a dispatch note test it with :func:`is_no_live_lane` and stand down.
_NO_LIVE_LANE = "every route node has a retired ssh_node lane"


#: Refusal body when every seed of a dispatch is held under a paused seed todo
#: (``_seed_todo_paused``). Same stand-down contract as :data:`_NO_LIVE_LANE`.
_ALL_SEEDS_HELD = "every seed is held under a paused seed todo"


def is_no_live_lane(note: object) -> bool:
    """True when ``note`` is a dispatch refusal that minted nothing: "no live
    lane left" or "every seed held under a paused seed todo".

    Such a call minted nothing, so a caller must not count it as an attempt:
    no retry bump, no counter reset, no gripe, no re-queue. The note already
    carries the ``next:`` hint; surface it once and stop.
    """
    return (
        isinstance(note, str)
        and (_NO_LIVE_LANE in note or _ALL_SEEDS_HELD in note)
        and "refused" in note
    )


def _note_no_live_lane(notes: list[str], what: str, refusal: str) -> None:
    """Record a held dispatch once per pass: the first carries the refusal
    (with its ``next:``), later ones add nothing, so a quest with hundreds of
    candidates logs one line, not hundreds."""
    if not any(_NO_LIVE_LANE in n or _ALL_SEEDS_HELD in n for n in notes):
        why = "no live lane" if _NO_LIVE_LANE in refusal else "paused seed todos"
        notes.append(f"{what} held, {why}: {refusal}")


def _dispatch_landed(note: object) -> bool:
    """True iff ``note`` is :func:`dispatch_autocatpath`'s success shape —
    the only return that opens with the backend tag, ``"autocatpath[<be>]
    dispatched N seed(s) … + aggregate …"``.

    Every other note it returns minted nothing: the ``skipped:`` guards
    (suspended lane, no config, missing structure, failed preflight), the
    ``refused`` pair (:func:`is_no_live_lane`), and the ``dispatch failed``
    catches (export, pathway ref, tree mint). A retry/amnesty caller that
    counts one of those as a landed attempt spends its budget on a mint
    that never happened — the next pass then reaches the gripe rung and
    re-files the SAME stale failed job, repeating every window for a kill
    that never re-ran (gr521073: four of six gripes filed days after the
    kills they named)."""
    return isinstance(note, str) and note.startswith("autocatpath[")


def _note_no_mint(notes: list[str], what: str, note: str) -> None:
    """``_note_no_live_lane``'s sibling for the other nothing-minted notes
    (:func:`_dispatch_landed` covers what counts as a mint): a ``skipped:``
    or ``dispatch failed`` return is not a refusal carrying a ``next:``,
    it is simply a dispatch that produced no work. One line per pass,
    whichever ``what``/note landed first."""
    if not any("minted nothing" in n for n in notes):
        notes.append(f"{what} minted nothing — no retry spent: {note}")


def _live_route_nodes(store: Store, nodes: list[str]) -> tuple[list[str], str]:
    """``nodes`` minus those whose ssh_node lane is retired, plus a refusal.

    The refusal (empty when a live node remains) names each retired node
    with why, the eligible nodes the heartbeat advertises with a ``gpu``
    slot, and the setting to change. Reads the same lane state the
    off-lane reap does (:func:`precis.workers.sweeper.retired_lane_nodes`).
    """
    from precis.workers.sweeper import retired_lane_nodes

    retired = retired_lane_nodes(store, nodes)
    live = [n for n in nodes if n not in retired]
    if live:
        return live, ""
    why = "; ".join(f"{n}: {r}" for n, r in retired.items())
    advertised = sorted(
        {
            s.host
            for s in store.all_resource_slots()
            if s.resource == "gpu" and s.capacity > 0
        }
        - set(retired)
    )
    eligible = (
        f"next: other gpu hosts advertised in resource_slots: {', '.join(advertised)}"
        if advertised
        else "next: no other host advertises a gpu slot"
    )
    return [], (
        f"{_NO_LIVE_LANE} ({why}). {eligible}; "
        f"or set {_AUTOCATPATH_ROUTE_NODE_ENV} to a node that runs "
        "precis-worker-compute"
    )


def _gpu_node_load(store: Store, nodes: Sequence[str]) -> dict[str, int]:
    """Queued plus running gpu ``ssh_node`` jobs per node, 0 for an idle one.

    Read-only. A job counts toward its pin (``params.target_node``), else the
    host holding its lease, so unpinned running work still loads its node.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT COALESCE(r.meta->'params'->>'target_node',
                            r.meta->>'lease_host') AS node, count(*)
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'job'
               AND r.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value IN ('queued', 'running')
               AND r.meta->>'executor' = 'ssh_node'
               AND (r.meta->'requires'->>'gpu') IS NOT NULL
             GROUP BY 1
            """
        ).fetchall()
    counts = {str(n): int(c) for n, c in rows if n is not None}
    return {n: counts.get(n, 0) for n in nodes}


def dispatch_autocatpath(
    store: Store,
    structure_ref_id: int,
    config: dict[str, Any],
    *,
    hub: Any | None = None,
    force_backend: str | None = None,
    tier: str = _TIER_NEB,
    minted_by_node: dict[str, int] | None = None,
    route_nodes: Sequence[str] | None = None,
    load: dict[str, int] | None = None,
    rerun_nonce: str | None = None,
    rerun_of: int | None = None,
    seeds: Sequence[int] | None = None,
    created_by: str | None = None,
) -> str:
    """Dispatch a autocatpath barrier evaluation on a candidate structure.

    ``minted_by_node``, when given, is filled with the number of seed jobs
    newly minted per ``target_node`` (``"(unpinned)"`` for a seed with none),
    so a caller can report where the work landed (gr496163).

    ``route_nodes`` replaces the env/``resource_slots`` node resolution (the
    caller has already vetted it, gr496506); retired lanes are still dropped.
    ``load``, when given, is a queued-plus-running count per node: each newly
    minted seed then goes to the least-loaded node (ties by name) and bumps
    its count, instead of the position-keyed round-robin. Re-dispatch passes
    one dict across candidates so the whole batch spreads.

    ``tier`` (default ``"neb"``, today's straight-to-NEB shape) selects the
    rung of the **screening → neb → verify** ladder. :func:`_apply_tier_config`
    overlays it onto ``config`` before the device/route logic, so it folds
    into the content-addressed idem key — a promotion is just another call,
    content-addressed onto its own job/pathway (never clobbers the prior
    tier's). The pathway ref is stamped ``meta.tier`` at creation (read by
    :func:`_find_tier_pathway`, the promotion-eligibility +
    `refines`-lineage seam). A re-dispatch of the SAME (candidate, tier)
    under changed config/geometry/engine mints a new content-addressed
    pathway; the mint stamps a prior ``"computing"`` pathway for that pair
    ``meta.status = "superseded"``/``meta.superseded_by = <new id>`` in the
    same transaction (gr197692, never unreachable forever). A ``"ready"``
    prior is superseded too when the new mint is a fresher evaluation of
    the SAME reaction (``meta.reaction_key`` match,
    :func:`_autocatpath_reaction_key`) — the read-side staleness check
    sees only the pathway's own ``status`` — while a ``"ready"`` prior for
    a different reaction stays a completed tier result, untouched.

    ``rerun_nonce`` (:func:`request_rerun` — a deliberate same-config replay)
    salts the content/seed keys so the mint lands a FRESH pathway + job tree
    next to the earlier result instead of deduping onto it. On a rerun the
    supersede stamp above is skipped — the earlier pathway stays ``"ready"``
    (its evidence still ranks until the replay lands, which is the point of
    the comparison) — and the new pathway carries ``meta.rerun_of`` naming
    the prior pathway plus a ``derived-from`` link to it.

    ``seeds``, when given, replaces ``config.search.seeds`` AFTER the tier
    overlay — the dispatch-time multi-seed mode (gr508948: a rerun can pick
    its own seed set, e.g. ``[3, 4]`` for fresh endpoint-agreement evidence,
    instead of re-running the config's pinned list). An explicit caller list
    wins over the verify tier's insufficient-samples widening: the caller
    named exactly the seeds it wanted, and the artifact records them
    (``meta.results.seeds``).

    ``created_by`` names the dispatching path (the pass/handler/door that
    asked for this mint) and lands as ``meta.created_by`` on a freshly
    minted pathway — the provenance stamp "who made this" reads (gr543908:
    a reconciler re-dispatch once minted pathways no one could attribute).
    A dedup hit keeps the existing pathway's own stamp; callers that pass
    nothing fall back to this function's own name.

    §B-1 (gr180096): exports the candidate's relaxed geometry as extxyz,
    ensures a `pathway` ref for the write-back, then mints a **job tree**
    pinned on the candidate — replacing a former single ~90-min in-process
    ``autocatpath_explore`` job (network x N seeds x full NEB) that overran
    its lease and was SIGTERM-deaf:

    ```
    structure (candidate)
      └─ T_agg  (todo, meta.executor=ssh_node, job_type=autocatpath_aggregate)
           ├─ T_seed_0  (todo, meta.auto_check=child_job_succeeded)
           │    └─ job  (autocatpath_seed, seed=0, model_index=0)
           ├─ T_seed_1  (todo, ...)
           │    └─ job  (autocatpath_seed, seed=1, model_index=0)
           ├─ ...  one per (model_index, seed) in cfg.mlip.specs() x cfg.search.seeds
           └─ (once every T_seed_* is STATUS:done) → the dispatch worker
              mints T_agg's own job (autocatpath_aggregate) under T_agg.
    ```

    Each ``T_seed_*`` job is minted HERE, synchronously, content-addressed
    on ``sha(run_config, slab_extxyz, seed, model_index, autocatpath_version)``
    (:func:`_autocatpath_seed_content_key` — version must be in the key,
    same fix as :func:`_autocatpath_content_key`), so a re-dispatch reuses
    any existing seed todo and a killed seed loses only its own compute.
    Reuse is **status-aware** (:func:`_seed_todo_handled`): ``done``/
    ``won't-do``/succeeded-or-live-job seeds are left alone; a seed whose
    only job(s) infra-failed (``failed``/``cancelled`` — never a physical
    verdict, see :func:`_latest_autocatpath_job`) gets a fresh job under the
    SAME todo — the bounded repair path :func:`_stuck_seed_failure` and
    ``harvest_measures``'s seed-lane ladder ride.

    ``T_agg`` carries NO job of its own yet (``meta.executor``/``job_type``/
    ``params`` set, minting left to the existing dispatch worker, which
    already excludes a parent todo with a live child todo) — it becomes
    dispatchable once every seed todo resolves via the existing
    ``child_job_succeeded`` auto_check evaluator, no bespoke wait state
    machine. The two-level nesting (seed job → seed todo → T_agg, not
    direct) is load-bearing: a bare seed job as T_agg's direct child would
    satisfy ``child_job_succeeded`` on the first seed's success, not the
    aggregate's. See `me690505` §3.8.

    The aggregate job (``precis_pathway.aggregate_job``) combines seed
    partials in-process (pure numpy, ``aggregate_partials``, no ML deps) and
    emits the SAME scalar ``barrier`` contract as the legacy monolith, so
    :func:`harvest_measures` needed only a ``_fresh_autocatpath_jobs`` query
    update, not a harvest-logic change.

    Precis-native (no autocatpath import — the `pathway` kind is reached
    only through the store; fan-out shape read off the plain config dict via
    :func:`_autocatpath_mlip_specs`/:func:`_autocatpath_search_seeds`) and
    **defensive**: degrades to a note on any error, never raises — except
    the gr172886 null-route guard: a real multi-node cluster with no GPU
    host advertised in ``resource_slots`` raises loudly rather than silently
    minting an unrouted junk-EMT job.
    """
    if "autocatpath_seed" in suspended_job_types():
        # Operator hold (PRECIS_SUSPENDED_JOB_TYPES, deploy var
        # `precis_suspended_job_types`): mint nothing while the compute lane
        # is suspended — the claim side is independently gated in
        # `claim_executor_jobs`, this just keeps the queue from growing.
        return (
            "autocatpath skipped: compute lane suspended via "
            f"PRECIS_SUSPENDED_JOB_TYPES (structure {structure_ref_id})"
        )
    if not isinstance(config, dict) or not config:
        return (
            f"autocatpath skipped: no reaction config for structure {structure_ref_id}"
        )
    config = _apply_tier_config(config, tier)
    if seeds is not None:
        config = {
            **config,
            "search": {
                **(config.get("search") or {}),
                "seeds": [int(s) for s in seeds],
            },
        }
    elif tier == _TIER_NEB:
        # gr543165: a neb-tier barrier dispatches ≥2 seeds (default 3)
        # up front, not one seed plus rerun-on-fail.
        config = _neb_multiseed_config(config)
    refs = store.fetch_refs_by_ids({structure_ref_id})
    ref = refs.get(structure_ref_id)
    if ref is None or ref.slug is None:
        return f"autocatpath skipped: structure {structure_ref_id} not found"
    hub = hub or _hub_for(store)

    # Export the candidate geometry — the injected-slab seam autocatpath consumes.
    try:
        from precis.structure import export

        scene, _handles = store.structure_load(structure_ref_id)
        if _mlip_preflight_enabled():
            # Tier-0 hard gate (gated, default off): a substrate the MLIP
            # can't handle mints no compute at all — cheaper than burning a
            # GPU NEB on a geometry that would fail anyway, and the proposer
            # gets a dead-end stamp so it stops re-treading the same
            # material. Isolated in its own try so a preflight-internal
            # hiccup (ASE/[dft] missing, or anything else) fails OPEN —
            # it must never be mistaken for the export failure below.
            try:
                verdict = _mlip_preflight(scene)
            except Exception as exc:
                log.debug(
                    "autocatpath preflight degraded (fail-open) for %s: %s",
                    ref.slug,
                    exc,
                )
                verdict = None
            if verdict is not None and not verdict.ok:
                _stamp_preflight_dead_end(
                    store, structure_ref_id, str(ref.slug), verdict.reasons
                )
                summary = "; ".join(r.message for r in verdict.reasons)
                return (
                    f"autocatpath skipped: {ref.slug} failed substrate preflight "
                    f"— {summary}"
                )
        # constraints=True → the slab's frozen bottom layers ride along as a
        # FixAtoms, so autocatpath's injected-slab relax/NEB keeps them fixed.
        slab_extxyz = export.to_extxyz(scene, constraints=True)
    except Exception as e:
        return f"autocatpath dispatch failed for {ref.slug}: export ({e})"

    env_route = os.environ.get(_AUTOCATPATH_ROUTE_NODE_ENV) or ""
    # The env pin accepts a comma-separated list; a single value keeps the old
    # one-node contract.
    nodes = (
        list(route_nodes)
        if route_nodes
        else [n.strip() for n in env_route.split(",") if n.strip()]
    )
    # Env unset → resolve the GPU node(s) from the runtime capability map rather
    # than degrading to an unrouted EMT job (gr172886). The env-set path (the
    # coordinator daemon) never touches resource_slots, so this adds no new
    # dependency to it. EVERY host advertising a live `gpu` slot participates:
    # the seed fan-out below round-robins across them — safe because seed
    # partials land on each job's own DB meta and the aggregate combines them
    # via SQL, never node-local disk.
    if not nodes:
        slots = store.all_resource_slots()
        gpu_hosts = {s.host for s in slots if s.resource == "gpu" and s.capacity > 0}
        if gpu_hosts:
            nodes = sorted(gpu_hosts)
        elif len({s.host for s in slots}) > 1:
            # A real multi-node cluster with no GPU advertised is a prod
            # misconfiguration — minting anyway would silently run junk EMT
            # instead of the intended MACE-on-GPU. Fail loud. Empty/single-host
            # resource_slots is the dev/CI shape (no cluster to misroute onto),
            # so that still falls through to the in-process EMT path below.
            hosts = {s.host for s in slots}
            raise RuntimeError(
                f"autocatpath dispatch for {ref.slug}: no GPU route node — env "
                f"{_AUTOCATPATH_ROUTE_NODE_ENV} unset and no host advertises the "
                f"'gpu' resource, but resource_slots spans {sorted(hosts)}. "
                "Refusing to mint an unrouted EMT job on a cluster (gr172886). "
                f"Set {_AUTOCATPATH_ROUTE_NODE_ENV} or fix the GPU host's "
                "heartbeat/resource_slots."
            )
    if nodes:
        # Retired ssh_node lanes get nothing: a seed pinned there is only
        # swept as infra (gr495691). Fewer nodes round-robin over the rest;
        # none left refuses before anything is minted.
        nodes, refusal = _live_route_nodes(store, nodes)
        if refusal:
            return f"autocatpath refused for {ref.slug}: {refusal}"
    # `node` stays the routed/unrouted discriminator (backend + device policy)
    # and pins the cheap aggregate; the per-seed target is assigned in the
    # mint loop below.
    node = nodes[0] if nodes else None
    # Routed → run the config's own backend on the pinned node; unrouted → EMT
    # (an in-process demo has no ML backend). An explicit override wins either way.
    force = force_backend or (None if node else "emt")
    # Routed nodes are the GPU boxes (topology: autocatpath → the CUDA node), so pin
    # the ML potential to cuda there — autocatpath's MLIPConfig.device defaults to
    # "cpu", which otherwise leaves the GPU idle and the NEB CPU-bound (~20×
    # slower). Copy the config so we neither mutate the caller's dict nor churn
    # the content key when unrouted; an explicit mlip.device wins (setdefault).
    run_config = config
    if node:
        run_config = {**config, "mlip": {**(config.get("mlip") or {})}}
        run_config["mlip"].setdefault("device", "cuda")
        # dtype=mixed (autocatpath 0.6): float32 coarse relax → float64 refine to
        # fmax; NEB tops stay float64, so reported barriers keep float64 accuracy
        # while the per-eval descent runs at ~float32 speed. The seed-wall-overrun
        # lever (paired with best_first NEB scheduling below). Explicit override wins.
        run_config["mlip"].setdefault("dtype", "mixed")
        if any(b == "mace" for b, _model in _autocatpath_mlip_specs(run_config)):
            # GB10 unified-memory guard (gr491506): cap the inter-band
            # pooled-NEB batch — 'auto' pooled 37 bands into one MACE
            # forward on jo489257 and OOM-killed the host. MACE only
            # (EMT/other backends allocate no driver memory); an explicit
            # per-quest ``search.neb_pool_size`` wins.
            search = dict(run_config.get("search") or {})
            search.setdefault("neb_pool_size", _GB10_MACE_NEB_POOL_SIZE)
            run_config = {**run_config, "search": search}
    # Seed job keys are global, even though pathways are scoped to a
    # candidate. Salt both keys for a fresh attempt, including later
    # redispatches. Explicit measurement reruns already have their own salt.
    content_nonce = rerun_nonce
    if content_nonce is None and (ref.meta or {}).get("fresh_attempt"):
        content_nonce = f"fresh-attempt:{structure_ref_id}"
    key = _autocatpath_content_key(run_config, slab_extxyz, rerun_nonce=content_nonce)
    reaction_key = _autocatpath_reaction_key(run_config)
    pslug = f"{ref.slug}-rx-{key[:10]}"

    # A prior pathway for this (candidate, tier), if any — captured BEFORE
    # the mint below, since `_find_tier_pathway` matches on meta.tier and
    # would otherwise also match the new ref we're about to insert (same
    # tier). Used to supersede a stale in-flight prior after a content-key
    # change (gr197692, see the comment at the stamp site below).
    prior_pathway_id = _find_tier_pathway(store, structure_ref_id, tier)

    # Ensure the pathway ref (status=computing) the job writes its graph back onto.
    try:
        existing = store.get_ref(kind="pathway", id=pslug)
        if existing is not None:
            pathway_ref_id = int(existing.id)
        else:
            with store.tx() as conn:
                pref = store.insert_ref(
                    kind="pathway",
                    slug=pslug,
                    title=f"pathway {pslug} (computing)",
                    meta={
                        "content_key": key,
                        # Provenance: which pass/door asked for this mint
                        # (gr543908) — read directly off the pathway, no
                        # log archaeology needed.
                        "created_by": (
                            created_by or "quest.compute.dispatch_autocatpath"
                        ),
                        # The reaction half of the content key — survives
                        # persist_result's meta merge like tier/candidate_ref
                        # do, and is what the ready-prior supersede below
                        # compares (NOT the slug, which folds geometry and
                        # engine in too).
                        "reaction_key": reaction_key,
                        "status": "computing",
                        "candidate_ref": structure_ref_id,
                        # Intent is recorded at mint; only a launched child
                        # adds to executed_seeds, including later failures.
                        "requested_seeds": _autocatpath_search_seeds(run_config),
                        "executed_seeds": [],
                        # dispatch-time tier stamp — the promotion-eligibility
                        # + `refines`-lineage seam (:func:`_find_tier_pathway`)
                        # reads this even while the pathway is still
                        # "computing" (before catpath's own results.json is
                        # available to derive it from).
                        "tier": tier,
                        # A deliberate replay keeps the earlier result linked
                        # for comparison (:func:`request_rerun`) — both keys
                        # are absent on an ordinary dispatch.
                        **(
                            {"rerun_of": rerun_of, "rerun_nonce": rerun_nonce}
                            if rerun_nonce is not None
                            else {}
                        ),
                    },
                    conn=conn,
                )
                pathway_ref_id = int(pref.id)
                # A content key change for this (candidate, tier) — config,
                # geometry, or engine version — means the prior pathway's
                # content_key is now stale: no future dispatch will ever
                # recompute it (the get-or-create above is keyed on the NEW
                # key), so a prior still-"computing" pathway would sit
                # unreachable, permanently, from here on (gr197692). Stamp
                # it superseded in the SAME tx as the mint so the two never
                # diverge.
                #
                # A "ready" prior is superseded too — but ONLY when the new
                # mint evaluates the same reaction (``meta.reaction_key``
                # match, :func:`_autocatpath_reaction_key`): a re-dispatch
                # that mints a new pathway IS the fresher evaluation of
                # that reaction, and a completed pathway's own
                # ``content_key`` never moves, so without the stamp the
                # read-side stale check
                # (``seniority._computed_stale_reason``) could not see it.
                # A "ready" prior for a DIFFERENT reaction (reaction_key
                # differs — or it predates the stamp and carries none) is
                # left strictly alone: it's a completed tier result that
                # `_pathway_tier_sibling` and `handler._compare`'s
                # status='ready' SQL still read.
                if (
                    rerun_nonce is None
                    and prior_pathway_id is not None
                    and prior_pathway_id != pathway_ref_id
                ):
                    row = conn.execute(
                        "SELECT meta FROM refs WHERE ref_id = %s AND kind = 'pathway'",
                        (prior_pathway_id,),
                    ).fetchone()
                    prior_meta = dict(row[0] or {}) if row else {}
                    if prior_meta.get("status") == "computing" or (
                        prior_meta.get("status") == "ready"
                        and prior_meta.get("reaction_key") == reaction_key
                    ):
                        store.stamp_ref_meta(
                            prior_pathway_id,
                            {
                                "status": "superseded",
                                "superseded_by": pathway_ref_id,
                            },
                            conn=conn,
                        )
                elif rerun_of is not None and rerun_of != pathway_ref_id:
                    # A deliberate rerun does NOT supersede the earlier
                    # result — the comparison is the point
                    # (:func:`request_rerun`). Record it as a graph edge so
                    # the two pathways read as one replay series, newest
                    # derived-from its predecessor.
                    store.add_link(
                        src_ref_id=pathway_ref_id,
                        dst_ref_id=rerun_of,
                        relation="derived-from",
                        set_by="system",
                        conn=conn,
                    )
    except Exception as e:
        return f"autocatpath dispatch failed for {ref.slug}: pathway ref ({e})"

    # Fan-out shape: (model_index, seed) pairs — read off the plain config
    # dict, no autocatpath import (see the docstring above).
    specs = _autocatpath_mlip_specs(run_config)
    seeds = _autocatpath_search_seeds(run_config)

    try:
        from precis.handlers.job import JobHandler

        jobs = JobHandler(hub=hub)

        # T_agg: content-addressed on the SAME key as the pathway ref, so a
        # re-dispatch reuses the existing tree instead of minting a
        # duplicate. No job minted here — see the docstring: the dispatch
        # worker mints T_agg's own job once every seed todo below it is done.
        agg_todo_id = _ensure_autocatpath_todo(
            store,
            parent_id=structure_ref_id,
            content_key=key,
            title=f"autocatpath aggregate: {ref.slug} → {pslug}",
            meta={
                "executor": "ssh_node",
                "job_type": "autocatpath_aggregate",
                "params": {
                    "pathway_ref_id": pathway_ref_id,
                    "pathway_slug": pslug,
                    "config": run_config,
                    "force_backend": force,
                    "content_key": key,
                    "target_node": node,
                    "resources": {"wall_seconds": _autocatpath_wall_seconds(tier)},
                    **({"rerun_of": rerun_of} if rerun_of is not None else {}),
                },
            },
        )

        seed_cpuset = _autocatpath_seed_cpuset()
        seed_resources: dict[str, Any] = {
            "wall_seconds": _autocatpath_wall_seconds(tier)
        }
        if seed_cpuset:
            seed_resources["cpuset"] = seed_cpuset

        minted = 0
        held = 0
        for model_index in range(len(specs)):
            for seed_idx, seed in enumerate(seeds):
                # Round-robin the fan-out across every routed GPU host —
                # position-keyed (not minted-count) so a re-dispatch assigns
                # the same node to the same (model, seed) cell regardless of
                # which cells were skipped as already-handled.
                seed_node = (
                    nodes[(model_index * len(seeds) + seed_idx) % len(nodes)]
                    if nodes
                    else None
                )
                skey = _autocatpath_seed_content_key(
                    run_config,
                    slab_extxyz,
                    seed,
                    model_index,
                    rerun_nonce=content_nonce,
                )
                seed_todo_id = _find_child_todo_by_content_key(store, agg_todo_id, skey)
                if seed_todo_id is not None and _seed_todo_handled(store, seed_todo_id):
                    # done/won't-do, or already has a succeeded/live job —
                    # leave it alone (§B-1's original "retry skips it").
                    continue
                if seed_todo_id is not None and _seed_todo_paused(store, seed_todo_id):
                    # `child-failed:` / halt / ask-user on the seed leaf: the
                    # ssh_node claim gate (`parent_not_paused`) skips every job
                    # under it, so a re-mint would sit queued forever
                    # (gr497891: 8 seeds, 7.7 h). The sweeper's `unpark` phase
                    # re-arms the leaf when a retry is warranted; the next
                    # dispatch after it clears the tag mints normally.
                    held += 1
                    continue
                # No seed todo yet, OR one exists but its only job(s) are
                # failed/cancelled — this is the automatic infra-repair path
                # (docs/backlog — qu164903): re-mint a fresh seed job under
                # the SAME todo (get-or-create below reuses it) rather than
                # leaving the candidate wedged behind a dead seed forever.
                if load is not None and nodes:
                    seed_node = min(nodes, key=lambda n: (load.get(n, 0), n))
                seed_todo_id = _ensure_autocatpath_todo(
                    store,
                    parent_id=agg_todo_id,
                    content_key=skey,
                    title=(
                        f"autocatpath seed {seed} model#{model_index}: "
                        f"{ref.slug} → {pslug}"
                    ),
                    meta={"auto_check": {"type": "child_job_succeeded"}},
                )
                seed_resp = jobs.put(
                    job_type="autocatpath_seed",
                    executor="ssh_node",
                    parent_id=seed_todo_id,
                    idem_key=f"autocatpath_seed:{skey}",
                    # gpu slot: serialize seeds one-at-a-time per GPU
                    # (gr192371) — meta.requires, not SPEC.requires.
                    requires={"gpu": 1},
                    params={
                        "config": run_config,
                        "slab_extxyz": slab_extxyz,
                        "seed": seed,
                        "model_index": model_index,
                        "force_backend": force,
                        "content_key": skey,
                        # The engine pin/rev this job was minted under — the
                        # same token folded (hashed) into ``skey``. Kept
                        # readable so a deterministic-failure latch can
                        # record WHICH engine produced it and re-arm when
                        # the deployed engine changes (gr498683).
                        "engine_token": _autocatpath_engine_token(),
                        "target_node": seed_node,
                        # Provenance only: lets the seed job stamp its own
                        # meta.pathway_ref so the pathway page's run-job links
                        # reach the per-seed run_log chunks, not just the
                        # aggregate's transcript.
                        "pathway_ref_id": pathway_ref_id,
                        # Per-seed lease margin — minutes-scale in practice
                        # (one model, one seed), but sized the same as
                        # before: cheap insurance, and the wedge fix is the
                        # job's SHORT compute duration, not a tighter lease.
                        "resources": dict(seed_resources),
                    },
                )
                # Count only a confirmed NEW job: JobHandler.put returns the
                # active job on an idem hit (``reused``), which is no mint and
                # no spend. Counted per commit, so a later seed failing
                # leaves the earlier ones on the books.
                if getattr(seed_resp, "reused", False):
                    continue
                minted += 1
                if load is not None and seed_node:
                    load[seed_node] = load.get(seed_node, 0) + 1
                if minted_by_node is not None:
                    node_key = seed_node or "(unpinned)"
                    minted_by_node[node_key] = minted_by_node.get(node_key, 0) + 1
    except Exception as e:
        return f"autocatpath dispatch failed for {ref.slug}: tree mint ({e})"

    # Protocol drift (gr593142): a run dispatched under a config that differs
    # from the quest's current protocol for this tier gets one deduped
    # logbook line — a re-dispatch deduping onto the same tree repeats the
    # same key, so it stays quiet.
    from precis.quest import protocol as _protocol
    from precis.utils import handle_registry as _handle_registry

    _protocol.note_dispatch_drift(
        store,
        structure_ref_id,
        run_config,
        tier=tier,
        subject=(
            f"{_handle_registry.try_format('structure', structure_ref_id) or ref.slug} "
            f"pw{pathway_ref_id}"
        ),
    )

    total = len(specs) * len(seeds)
    if total and held == total:
        # Nothing could run: every seed sits under a paused seed todo. Report it
        # as a refusal so the retry/amnesty callers stand down (no counter bump,
        # no reset) instead of counting a dispatch that minted nothing.
        return (
            f"autocatpath dispatch refused for {ref.slug}: {_ALL_SEEDS_HELD} "
            "(next: the sweeper unpark phase clears the pause tag once its "
            "cause changes; nothing to do until then)"
        )
    held_note = f", {held} held under a paused seed todo" if held else ""
    return (
        f"autocatpath[{force or 'config'}] dispatched {total} seed(s) "
        f"({minted} new{held_note}) + aggregate for {ref.slug} → pathway {pslug}"
    )


def _serving_quest_id(store: Store, structure_ref_id: int) -> int | None:
    """The quest a candidate `structure` serves (the ``serves`` link
    :func:`ensure_candidate` writes on creation), or ``None`` if there isn't
    one (a candidate probed standalone, e.g. from a test)."""
    links = store.links_for(structure_ref_id, direction="out", relation="serves")
    for link in links:
        return int(link.dst_ref_id)
    return None


def _stamp_preflight_dead_end(
    store: Store,
    structure_ref_id: int,
    slug: str,
    reasons: list[PreflightReason],
) -> None:
    """One-shot dead-end stamp for a preflight-failing candidate — the
    dispatch-time mirror of :func:`harvest_measures`'s ``ruled-out:`` +
    ``dead-end`` pattern for a relax that failed to converge. Tags the
    candidate ``ruled-out:preflight`` and appends a `dead-end` logbook entry
    naming the candidate + its top reason(s), so the next tick's proposer
    sees this substrate as already-explored dead ground instead of
    re-proposing the same broken geometry.

    Idempotent-ish: a no-op once *any* ``ruled-out:`` tag is already present
    (mirrors :func:`harvest_measures`'s ``already_out`` guard) — a repeat
    dispatch attempt on the same still-broken candidate doesn't spam the
    logbook every tick.
    """
    if any(str(t).startswith("ruled-out:") for t in store.tags_for(structure_ref_id)):
        return
    store.add_tag(structure_ref_id, Tag.open("ruled-out:preflight"), set_by="system")
    quest_id = _serving_quest_id(store, structure_ref_id)
    if quest_id is None:
        return
    from precis.utils import handle_registry

    handle = (
        handle_registry.try_format("structure", structure_ref_id)
        or f"structure:{structure_ref_id}"
    )
    top = "; ".join(r.message for r in reasons[:2])
    append_entry(
        store,
        quest_id,
        text=f"ruled out [{handle}] ({slug}): failed substrate preflight — {top}",
        entry_type="dead-end",
        by=MEASURED_BY,
    )


#: Job-meta spellings that carry autocatpath's rate-limiting barrier (eV). The
#: `autocatpath_explore` job exposes a scalar summary so the quest can harvest it
#: without importing autocatpath or reading the (plugin-kind) `pathway` ref.
_AUTOCATPATH_BARRIER_KEYS: tuple[str, ...] = ("barrier", "rate_Ea", "rate_ea", "ea")
_AUTOCATPATH_SPAN_KEYS: tuple[str, ...] = ("span",)

#: CHE electrochemistry scalars (the pathway potential lever)
#: that ride the SAME harvest path — and the SAME trust gate —
#: as the barrier: ``_dispatch_common.finish`` already stamps these verbatim
#: onto the job's own meta (a straight pass-through of catpath's
#: ``results_json``), so lifting them here is the same "read the job meta"
#: move as the barrier/span above. ``span_at_UL`` is deliberately NOT lifted
#: onto the candidate — it stays a job-meta-only diagnostic.
_AUTOCATPATH_ELECTRO_KEYS: tuple[str, ...] = ("U_L", "U_opt", "span_at_Uopt", "P_side")

#: Selectivity / poisoning scalars (catpath >= 0.6.0 engine scorecard,
#: ``results_json.score``; ``precis_pathway._dispatch_common._selectivity_scalars``
#: derives them onto the job meta). Ranking measures like the barrier:
#: ``selectivity_margin`` (eV, maximize — worst branch-point margin: side
#: climb minus the competing main-route climb at the same fork),
#: ``trap_margin`` (eV, maximize — best-route span minus the worst
#: OFF-route state's escape climb; absent when there are no off-route
#: states), ``poison_margin`` (eV, maximize — worst screened poison's
#: ``delta_vs_substrate``, engine-computed).
_AUTOCATPATH_SELECTIVITY_KEYS: tuple[str, ...] = (
    "selectivity_margin",
    "trap_margin",
    "poison_margin",
)
#: Naming context riding alongside the scalars — never measures (strings /
#: dicts; ``frontier._META_NON_MEASURE`` excludes them): the most competitive
#: side product, the deepest trap state, the per-species poison verdicts,
#: and (engine >= 0.6.0 scorecard) which axis limits this candidate plus its
#: one-line ``worst_problem`` statement.
#: The tick prompt surfaces these to the discovery agent / literature step.
_AUTOCATPATH_SELECTIVITY_CONTEXT_KEYS: tuple[str, ...] = (
    "side_worst",
    "trap_worst",
    "poison_verdicts",
    "limiting_factor",
    "worst_problem",
)

#: In-process microkinetics scalars (``precis_pathway.runner.run_kinetics`` +
#: ``_dispatch_common._kinetics_scalars``), ranking measures like the
#: barrier/selectivity ones above: ``tof`` (site^-1 s^-1, raw — a solve's
#: trust gate still lets an untrusted TOF ride out here; the gate below
#: excludes it from the harvested measures the same way ``barrier_trusted``
#: excludes an untrusted barrier), ``log_tof``/``log_tof_p5``/``log_tof_p95``
#: (log10, only ever present on a TRUSTED solve — the Monte-Carlo 5-95 % TOF
#: band, when the run's own barrier uncertainty was enough to sample one).
_AUTOCATPATH_KINETICS_KEYS: tuple[str, ...] = (
    "tof",
    "log_tof",
    "log_tof_p5",
    "log_tof_p95",
)

#: Kinetics scalars that are NOT trust-gated: ``bep_flux_share`` is the very
#: gate that makes a solve untrusted (a gated copy would vanish exactly when
#: it explains the verdict), and ``q_over_k`` describes the solve rather than
#: ranking it. Both stay plottable (kept out of ``frontier._META_NON_MEASURE``).
_AUTOCATPATH_KINETICS_UNGATED_KEYS: tuple[str, ...] = (
    "bep_flux_share",
    "q_over_k",
)

#: Per-solve categorical values for Pareto colour and filtering.
_AUTOCATPATH_KINETICS_CATEGORY_KEYS = (
    "mari",
    "poisoned",
    "surface_holders",
    "kinetics_method",
)

#: ``kinetics_trusted``/``kinetics_note`` context (the kinetics-specific
#: trust verdict — a run_kinetics failure/import-miss, or the guard-bracket
#: excluded-step warning) — never measures on their own, but drive the
#: pop-into-``{key}_untrusted_value`` gate below, same shape as
#: ``barrier_trusted``/``_pathway_quality``.
_AUTOCATPATH_KINETICS_CONTEXT_KEYS: tuple[str, ...] = (
    "kinetics_note",
    "drc_top",
    "drc_note",
    *_AUTOCATPATH_KINETICS_CATEGORY_KEYS,
)

#: Suffix a gated-out kinetics measure is stashed under on an untrusted
#: solve — aliased from the frontier's own constant (the read side of the
#: stash/backfill contract) so the two ends can never drift apart silently.
_KINETICS_UNTRUSTED_VALUE_SUFFIX = _UNTRUSTED_VALUE_SUFFIX

#: Measures the barrier trust gate owns — exactly the set
#: ``frontier._candidate_from_structure`` pops on ``barrier_trusted is
#: False``, plus ``adsorption_barrier`` (not a ranking measure but the
#: same untrusted route's diagnostic — it must not reannotate the kept
#: barrier either). On the trust-first stash an untrusted job moves each
#: under the ``_untrusted_value`` suffix rather than stamping it over a
#: kept trusted barrier (neb-s6 review): the provisional backfill still
#: reads them, the ranking never does.
_BARRIER_GATED_STASH_KEYS: tuple[str, ...] = (
    "barrier",
    "span",
    "U_L",
    "U_L_abs",
    "U_opt",
    "span_at_Uopt",
    "adsorption_barrier",
)

#: The selectivity/poisoning scalars frontier pops on the selectivity
#: verdict (``P_side`` is lifted with the electro keys but gates with
#: selectivity, same as the pop list). Stashed with the losing job only
#: when it carried no explicit ``selectivity_trusted`` — an
#: independently-verdicted selectivity still lands under the frontier's
#: own gate.
_SELECTIVITY_GATED_STASH_KEYS: tuple[str, ...] = (
    "P_side",
    "selectivity_margin",
    "trap_margin",
    "poison_margin",
    # legacy 0.5.2-era names, same stash shape as the frontier's pop list
    "side_span_margin",
    "trap_depth",
)

#: Kinetics derived off the losing job's own pathway — stashed like the
#: barrier group (neb-s7 ruling): that solve ran on the untrusted
#: pathway, so its tof family, its own ``kinetics_trusted`` verdict and
#: its naming context all move under ``_untrusted_value`` with it.
#: Selectivity is NOT here — it keeps its own ``selectivity_trusted``
#: verdict path (:data:`_SELECTIVITY_GATED_STASH_KEYS`).
_KINETICS_GATED_STASH_KEYS: tuple[str, ...] = (
    *_AUTOCATPATH_KINETICS_KEYS,
    "kinetics_trusted",
    "kinetics_note",
    "drc_top",
    "drc_note",
)

#: The ``_pathway_quality`` keys that annotate the *barrier* — they stamp
#: onto the candidate only when the harvest actually carries one
#: (``"barrier" in measures``): a barrierless harvest (a screening pathway
#: emits none) must never re-write the canonical barrier's verdict,
#: anchor or diagnostics with a different pathway's evidence — the same
#: "stamps describe the same value" rule the trust-first stash
#: (:func:`_stash_untrusted_autocatpath`) and the seed gate's own
#: barrierless guard already encode (gr592573: a later screening harvest
#: flipped ``barrier_trusted`` back to True over the seed-blocked neb
#: barrier the candidate still carried).
_BARRIER_SCOPED_QUALITY_KEYS: tuple[str, ...] = (
    "barrier_assurance",
    "barrier_assurance_reasons",
    "barrier_trusted",
    "barrier_blocked_by",
    "barrier_marginal_count",
    "barrier_neb_failed",
    "barrier_desorbed",
    "barrier_wrong_site",
    "barrier_low_confidence",
    "barrier_trust_note",
)

#: Per-run verdicts, flags and counters a stashed job must never stamp
#: over the kept barrier — they describe ITS pathway, not the kept one
#: (an absurd 12 eV job's ``barrier_absurd`` would otherwise flag the
#: kept 0.6 eV trusted value on ``view='trust'``; neb-s6 must-fix 1).
_LOSING_JOB_FLAG_KEYS: tuple[str, ...] = (
    "barrier_assurance",
    "barrier_assurance_reasons",
    "barrier_trusted",
    "barrier_blocked_by",
    "barrier_failure_class",
    "barrier_marginal_count",
    "barrier_low_confidence",
    "barrier_trust_note",
    "barrier_neb_failed",
    "barrier_desorbed",
    "barrier_wrong_site",
    "barrier_absurd",
    "barrier_unrelaxed_geometry",
    "barrier_seed_blocker",
    "barrier_independent_seeds",
    "warnings",
    # per-solve kinetics context: it describes the losing job's own solve
    *_AUTOCATPATH_KINETICS_UNGATED_KEYS,
    *_AUTOCATPATH_KINETICS_CATEGORY_KEYS,
)


def _stash_untrusted_autocatpath(measures: dict[str, Any]) -> None:
    """Move a losing untrusted job's derived keys off the candidate stamp.

    The trust-first stash (neb-s6 must-fix 1): when an untrusted
    autocatpath result arrives while a trusted barrier stands (either
    lane), the job's barrier-gated measures move under
    ``{k}_untrusted_value`` — the same convention the frontier's
    provisional backfill reads — its selectivity group follows when the
    job carried no ``selectivity_trusted`` of its own, and every per-run
    verdict/flag/counter is dropped outright. Nothing the losing job
    derived may reannotate the kept value.
    """
    for k in _BARRIER_GATED_STASH_KEYS:
        v = measures.pop(k, None)
        if v is not None:
            measures[f"{k}{_UNTRUSTED_VALUE_SUFFIX}"] = v
    if "selectivity_trusted" not in measures:
        for k in _SELECTIVITY_GATED_STASH_KEYS:
            v = measures.pop(k, None)
            if v is not None:
                measures[f"{k}{_UNTRUSTED_VALUE_SUFFIX}"] = v
        for k in _AUTOCATPATH_SELECTIVITY_CONTEXT_KEYS:
            measures.pop(k, None)
        measures.pop("selectivity_blocked_by", None)
    for k in _KINETICS_GATED_STASH_KEYS:
        v = measures.pop(k, None)
        if v is not None:
            measures[f"{k}{_UNTRUSTED_VALUE_SUFFIX}"] = v
    for k in _LOSING_JOB_FLAG_KEYS:
        measures.pop(k, None)


def _num_measure(v: Any) -> float | None:
    """A numeric measure, or None (``bool`` is an ``int`` but never a measure)."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    return None


def _autocatpath_measures_from_job(meta: dict[str, Any]) -> dict[str, Any]:
    """Lift the scalar barrier/span from a completed `autocatpath_explore` job's meta.

    Reads a ``result`` sub-dict if present (the bridge's summary), else the meta
    top level. The presence of a numeric barrier IS the "done" signal — a
    still-running job carries none, so it is simply skipped.
    """
    result = meta.get("result")
    src = result if isinstance(result, dict) else meta
    out: dict[str, Any] = {}
    for k in _AUTOCATPATH_BARRIER_KEYS:
        v = _num_measure(src.get(k))
        if v is not None:
            out["barrier"] = v
            break
    for k in _AUTOCATPATH_SPAN_KEYS:
        v = _num_measure(src.get(k))
        if v is not None:
            out["span"] = v
            break
    # adsorption barrier the dissolving tether had to overcome to reseat a
    # desorbing endpoint (pathway max). A trust/annotation diagnostic — NOT a
    # Pareto objective (excluded from ranking via frontier._META_NON_MEASURE).
    v = _num_measure(src.get("adsorption_barrier"))
    if v is not None:
        out["adsorption_barrier"] = v
    # CHE electro scalars (U_L, U_opt, span_at_Uopt, P_side — see
    # _AUTOCATPATH_ELECTRO_KEYS) ride the same harvest + trust gate as the
    # barrier (frontier._candidate_from_structure pops all of them together
    # when the pathway is untrusted). U_L_abs is derived here (the rubric
    # minimizes |U_L|, not U_L's sign) so it lands alongside U_L with no
    # separate harvest step.
    for k in _AUTOCATPATH_ELECTRO_KEYS:
        v = _num_measure(src.get(k))
        if v is not None:
            out[k] = v
    if "U_L" in out:
        out["U_L_abs"] = abs(out["U_L"])
    # Selectivity/poisoning: the three ranking scalars plus their non-numeric
    # naming context (side/trap state names, poison verdicts) — the context
    # rides onto the candidate meta for display + the tick prompt, and
    # frontier's non-measure filter keeps it out of the objective vector.
    for k in _AUTOCATPATH_SELECTIVITY_KEYS:
        v = _num_measure(src.get(k))
        if v is not None:
            out[k] = v
    for k in _AUTOCATPATH_SELECTIVITY_CONTEXT_KEYS:
        ctx = src.get(k)
        if isinstance(ctx, (str, dict)) and ctx:
            out[k] = ctx
    # In-process microkinetics (tof/log_tof/log_tof_p5/log_tof_p95): the same
    # "read the job meta" harvest as everything above, but gated on its OWN
    # trust verdict — ``kinetics_trusted`` already lives on THIS SAME job
    # meta (`_dispatch_common.summarize`/`_kinetics_scalars` stamped it, no
    # separate pathway-ref fetch needed, unlike `barrier_trusted`/
    # `_pathway_quality`). Mirrors that pattern's OUTCOME rather than its
    # read-time mechanics: an untrusted value never lands under its real
    # key at all — it is stashed as ``{key}_untrusted_value`` up front, the
    # same suffix `frontier._candidate_from_structure`'s provisional-
    # candidate machinery (`_merge_provisional_measures`) generically
    # backfills from ``flags``.
    kinetics_trusted = src.get("kinetics_trusted")
    if isinstance(kinetics_trusted, bool):
        out["kinetics_trusted"] = kinetics_trusted
        kin_measures: dict[str, float] = {}
        for k in _AUTOCATPATH_KINETICS_KEYS:
            v = _num_measure(src.get(k))
            if v is not None:
                kin_measures[k] = v
        if kinetics_trusted:
            out.update(kin_measures)
        else:
            for k, v in kin_measures.items():
                out[f"{k}{_KINETICS_UNTRUSTED_VALUE_SUFFIX}"] = v
    for k in _AUTOCATPATH_KINETICS_UNGATED_KEYS:
        v = _num_measure(src.get(k))
        if v is not None:
            out[k] = v
    for k in _AUTOCATPATH_KINETICS_CONTEXT_KEYS:
        ctx = src.get(k)
        if isinstance(ctx, str) and ctx:
            out[k] = ctx
    # Harvest merges meta shallowly: a result with no usable top must clear the
    # previous run's, or the frontier names it beside "No usable rate control".
    if "drc_note" in out and "drc_top" not in out:
        out["drc_top"] = None
    # A new kinetics attempt supersedes the previous solve's picker values.
    # Explicit nulls clear omitted values during the shallow merge, including
    # when the new attempt only reports a kinetics error.
    if "kinetics_trusted" in out or "kinetics_method" in out:
        for k in (
            *_AUTOCATPATH_KINETICS_UNGATED_KEYS,
            *_AUTOCATPATH_KINETICS_CATEGORY_KEYS,
        ):
            out.setdefault(k, None)
    return out


#: Warning substrings (case-sensitive, matched anywhere in a `pathway` ref's
#: ``meta['warnings']`` strings) that mark a harvested barrier as untrustworthy:
#: an NEB edge that never converged, or an adsorbate that desorbed off the slab
#: mid-relax. Kept as module constants so :func:`_pathway_quality` and any
#: future caller (e.g. a diagnostic report) match on the same strings.
_NEB_NOT_CONVERGED = "NEB not converged"
_ADSORBATE_DETACHED = "detached"
#: an endpoint that relaxed bound but through the WRONG atom — the reaction
#: label's ``*`` designates a different binder (autocatpath ``validate.binding_site_ok``).
#: A barrier off a mis-bound endpoint is as untrustworthy as one off a desorbed one.
_WRONG_BINDING_SITE = "wrong-site"

#: Two candidates sharing the same canonical ``geom_hash_c`` (the SAME crystal
#: under lattice translation/rotation/mirror, :func:`precis.structure.canonical.geom_hash_c`)
#: are the same physical system — their barriers at the same ladder tier must
#: agree within measurement noise. A gap wider than this (eV) is not chemistry,
#: it's irreproducibility (qu164903: st239974 vs st243092, 0.479 vs 4.99 eV for
#: translation twins). See :func:`_flag_barrier_twin_disagreement`.
_TWIN_BARRIER_TOL_EV = 0.5


def _pathway_quality_v1(results: dict[str, Any]) -> dict[str, Any]:
    """Derive SEPARATE barrier/selectivity trust verdicts from catpath's
    structured per-step trust records (``results['trust_schema'] == 1``,
    catpath ``docs/backlog/per-step-trust-records.md``), instead of regexing
    ``warnings`` prose.

    ``results`` is the pathway's own ``meta['results']`` (catpath's
    ``results.json``, stored verbatim by
    :func:`precis_pathway.persist.pathway_meta`). TRUSTS
    ``results['trust_summary']`` rather than re-deriving catpath's
    route-scoped fatal-fail scan — a second copy would drift.

    Barrier and selectivity verdicts read from SEPARATE ``trust_summary``
    entries on purpose: an off-route fork competitor can legitimately leave
    ``selectivity`` unavailable (branch fraction uncomputable vs. an
    untrusted comparison) without the route's own barrier being
    untrustworthy — fixes the qu164903 collapse (192/192 candidates
    untrusted from one flagged off-route edge). ``barrier_blocked_by``/
    ``selectivity_blocked_by`` carry the fatal-fail record ids/blocker
    dicts verbatim — citable evidence handles, never rewritten here.

    ``marginal`` verdicts (and any ``severity: warn`` fail) never untrust
    anything — ``trust_summary`` only counts ``severity: fatal`` fails
    scoped to the route; marginals surface as ``barrier_marginal_count``
    for visibility only.
    """
    trust_summary = results.get("trust_summary")
    trust_summary = trust_summary if isinstance(trust_summary, dict) else {}
    barrier = trust_summary.get("barrier")
    barrier = barrier if isinstance(barrier, dict) else {}
    selectivity = trust_summary.get("selectivity")
    selectivity = selectivity if isinstance(selectivity, dict) else {}

    records = results.get("trust")
    records = records if isinstance(records, list) else []
    marginal_count = sum(
        1 for r in records if isinstance(r, dict) and r.get("verdict") == "marginal"
    )

    return {
        "barrier_trusted": bool(barrier.get("available")),
        "barrier_blocked_by": list(barrier.get("blocked_by") or []),
        "selectivity_trusted": bool(selectivity.get("available")),
        "selectivity_blocked_by": list(selectivity.get("blocked_by") or []),
        "barrier_marginal_count": marginal_count,
    }


def _pathway_quality(meta: dict[str, Any]) -> dict[str, Any]:
    """Derive the trust verdict on a harvested barrier from its pathway's meta.

    ``meta`` is the linked `pathway` ref's meta: ``meta['warnings']`` (list
    of human-readable strings) and ``meta['low_confidence']`` — a separate,
    less informative flag (a single-seed run always sets it, autocatpath's
    ``low_confidence = std>tol OR n<2``; rides along for visibility, never
    gates trust alone). Counts warnings mentioning a non-converged NEB edge,
    a desorbed adsorbate, a wrong-site (mis-bound) endpoint;
    ``barrier_trusted`` is False iff any count is nonzero.

    Version-gated on ``meta['results']['trust_schema']`` (catpath's
    structured per-step trust records, ``docs/backlog/per-step-trust-records.md``):
    ``1`` or ``2`` (2 is additive — endpoint-identity/saddle/multistart
    checks, same record shape) delegates to :func:`_pathway_quality_v1`,
    which separates the barrier verdict from selectivity instead of
    collapsing both into one boolean, stitching ``barrier_low_confidence``
    back in from this top-level meta (not part of the trust-records
    contract). Absent (older catpath) falls through to the regex path
    below UNCHANGED — both paths must keep working while prod may run
    pre-trust-records catpath. Any other schema value is treated as absent
    (fall back, never guess), with a ``barrier_trust_note`` explaining why.

    The verdict lands on the candidate **structure** ref only:
    :func:`harvest_measures` stamps these keys onto the structure's meta,
    never back onto the ``pathway`` ref it read them from
    (:func:`precis_pathway.persist.persist_result` writes only raw compute
    outputs there) — querying a ``pathway`` ref for ``barrier_trusted``
    always reads absent/false even when the mirrored structure carries the
    verdict (gr194391).
    """
    results = meta.get("results")
    results = results if isinstance(results, dict) else None
    schema = results.get("trust_schema") if results is not None else None
    if schema in (1, 2):
        # schema 2 (engine 0.20.0) is ADDITIVE over 1: same record shape and
        # verdict vocabulary, new checks (endpoint_identity/agreement,
        # saddle_verified, multistart) — the v1 reader is exactly right for
        # both, and trust_summary (which it delegates to) is catpath's own.
        assert results is not None  # narrows for mypy: schema came from it
        out = _pathway_quality_v1(results)
        out["barrier_low_confidence"] = bool(meta.get("low_confidence"))
        return out

    warnings = meta.get("warnings")
    warnings = warnings if isinstance(warnings, list) else []
    n_neb_failed = sum(1 for w in warnings if _NEB_NOT_CONVERGED in str(w))
    n_desorbed = sum(1 for w in warnings if _ADSORBATE_DETACHED in str(w))
    n_wrong_site = sum(1 for w in warnings if _WRONG_BINDING_SITE in str(w))
    out = {
        "barrier_trusted": n_neb_failed == 0 and n_desorbed == 0 and n_wrong_site == 0,
        "barrier_neb_failed": n_neb_failed,
        "barrier_desorbed": n_desorbed,
        "barrier_wrong_site": n_wrong_site,
        "barrier_low_confidence": bool(meta.get("low_confidence")),
    }
    if schema is not None:
        # A trust_schema present but not == 1: newer than this reader
        # understands. Never guess at the shape — fall back to the regex
        # path (above) and say why, since this function has no logger.
        out["barrier_trust_note"] = (
            f"pathway results carry trust_schema={schema!r}, newer than this "
            "reader (understands schemas 1-2) — fell back to the regex "
            "warning path"
        )
    return out


def _flag_absurd_barrier(
    measures: dict[str, Any], thresholds: trust_gate.Thresholds | None = None
) -> bool:
    """Auto-untrust ``measures['barrier']`` when its magnitude sits beyond
    the enforced absurd bound — a nonphysical reading, not a merely large
    one.

    The bound is the trust view's ``Thresholds.absurd_ev``: the compiled
    :data:`_BARRIER_ABSURD_EV`, or a ``trust.gate.absurd_barrier_ev``
    ruling override when the DB carries one (gr593140 — the ruling moves
    the ENFORCED ceiling, not just the number the view prints). Callers
    pass their resolved ``thresholds``; the default resolves the same
    ruling itself.

    Mutates ``measures`` in place (stamps ``barrier_trusted=False`` and
    ``barrier_absurd=True``) and returns whether it fired. This OVERRIDES a
    ``True`` verdict :func:`_pathway_quality` may already have written —
    warning-free is not the same as physically plausible — but never resets
    an existing ``False`` back to ``True``: this guard only ever adds
    distrust, on top of whatever the warning-based verdict already found.
    """
    bound = (
        thresholds.absurd_ev
        if thresholds is not None
        else trust_gate.thresholds_from([], None).absurd_ev
    )
    barrier = _num_measure(measures.get("barrier"))
    if barrier is None or abs(barrier) <= bound:
        return False
    measures["barrier_trusted"] = False
    measures["barrier_absurd"] = True
    return True


def _is_energy_run(r: Mapping[str, Any]) -> bool:
    """True for a converged run that carries a potential energy — the only
    kind of ``struct_runs`` row that is a *measurement*. The rung-0
    ``clean``/``geo`` passes every structure put/edit records have no
    calculator and hence no energy (``RelaxResult.energy`` is None by
    design); they must never be read as a relax result, a "latest relax",
    or a frontier convergence (gr343666)."""
    return bool(r.get("converged")) and r.get("energy") is not None


def _latest_converged_relax_run(
    runs: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """The most recent CONVERGED, energy-bearing run in ``runs``
    (:meth:`Store.structure_runs`' most-recent-first order), or ``None`` when
    there is none — kept separate from the raw list so :func:`harvest_measures`
    doesn't re-derive "latest converged" scan logic at each barrier landing.
    A build-time ``clean`` pass recorded after the real relax is skipped, so
    it can neither trip nor mask the 0-step unrelaxed-geometry guard."""
    for r in runs:
        if _is_energy_run(r):
            return r
    return None


def _flag_barrier_twin_disagreement(
    store: Store,
    quest_id: int,
    structures: list[Any],
    s: Any,
    candidate_meta: dict[str, Any],
    handle: str,
    *,
    thresholds: trust_gate.Thresholds | None = None,
) -> None:
    """Untrust a freshly-landed barrier (and its symmetry twin's) when two
    candidates that are the SAME crystal (matching ``geom_hash_c``) disagree
    on the barrier at the same ladder tier by more than the enforced twin
    tolerance — the compiled :data:`_TWIN_BARRIER_TOL_EV`, or a
    ``trust.gate.twin_tol_ev`` ruling override read through
    :func:`trust_gate.thresholds_from` (gr593140 — the ruling moves the
    enforced tolerance, not just the displayed one) — the qu164903 corner-saga defect: 0.479 eV
    and 4.99 eV reported for one structure, narrated as chemistry instead of
    measurement noise.

    Only compares candidates where BOTH sides carry a non-null
    ``geom_hash_c`` (the lazy canonical-hash backfill may not have run yet —
    silently skipped, not treated as a mismatch) and BOTH carry a numeric
    ``barrier`` at the SAME ``barrier_fidelity`` (a screening-tier reading is
    not comparable to a verify-tier one). Re-fetches the other candidates' refs
    fresh (rather than trusting ``structures``, captured once at the top of
    :func:`harvest_measures`) so a twin harvested earlier in THIS SAME pass
    is compared against its just-written barrier, not a stale one.

    Idempotent: if ``s`` already carries ``barrier_twin_disagreement``
    pointing at this same twin, no duplicate stamp/note — a harvest that
    reruns without either side re-measuring must not spam the logbook.
    The flag is sticky by design (neb-s7, accepted): once stamped it
    holds ``barrier_trusted`` False on every re-selection until an
    explicit :func:`reset_compute` clears it — no later agreeing harvest
    un-flags it. The demotion also stamps ``barrier_failure_class =
    "science"`` on BOTH twins: a barrier this pass stamped ``mechanical``
    (e.g. engine-stale) before the disagreement surfaced must not keep
    that class — the failure-class rerun arm would dispatch past the
    science blocker (gr593138 review). Defensive like the rest of the
    harvest loop: any lookup failure is a silent no-op, never a crash
    (caller wraps this in ``try/except`` too).
    """
    geom_hash_c = candidate_meta.get("geom_hash_c")
    if not geom_hash_c:
        return
    barrier = _num_measure(candidate_meta.get("barrier"))
    if barrier is None:
        return
    tier = candidate_meta.get("barrier_fidelity")
    if tier is None:
        # Pre-ladder legacy reading with no tier stamp — not comparable
        # (two Nones must not count as "the same tier").
        return
    others = [o for o in structures if o.id != s.id]
    if not others:
        return
    from precis.utils import handle_registry

    fresh = store.fetch_refs_by_ids({o.id for o in others})
    for o in others:
        other_ref = fresh.get(o.id)
        if other_ref is None:
            continue
        other_meta = other_ref.meta or {}
        if (
            not other_meta.get("geom_hash_c")
            or other_meta.get("geom_hash_c") != geom_hash_c
        ):
            continue
        other_barrier = _num_measure(other_meta.get("barrier"))
        if other_barrier is None or other_meta.get("barrier_fidelity") != tier:
            continue
        tol = (
            thresholds.twin_tol_ev
            if thresholds is not None
            else trust_gate.thresholds_from([], None).twin_tol_ev
        )
        if abs(barrier - other_barrier) <= tol:
            continue
        other_handle = (
            handle_registry.try_format("structure", other_ref.id)
            or f"structure:{other_ref.id}"
        )
        if (
            candidate_meta.get("barrier_twin_disagreement") == other_handle
            or other_meta.get("barrier_twin_disagreement") == handle
        ):
            # Already flagged against this same twin — either on our own
            # (possibly stale) local view, or on the twin's FRESH meta: when
            # both twins land fresh barriers in ONE harvest pass, the twin
            # processed first stamps both sides, but this side's
            # ``candidate_meta`` snapshot predates that write — the twin's
            # reverse stamp is the truth that stops a same-pass dup note.
            continue
        store.stamp_ref_meta(
            s.id,
            {
                "barrier_trusted": False,
                "barrier_twin_disagreement": other_handle,
                # The demotion re-classes the stamp: twin disagreement is a
                # SCIENCE failure (irreproducibility — the fix changes the
                # science), and a barrier this pass already stamped
                # ``mechanical`` (e.g. engine-stale) would otherwise keep
                # that class and the rerun arm would dispatch past the
                # blocker (gr593138 review).
                "barrier_failure_class": _FAILURE_SCIENCE,
            },
        )
        store.stamp_ref_meta(
            other_ref.id,
            {
                "barrier_trusted": False,
                "barrier_twin_disagreement": handle,
                "barrier_failure_class": _FAILURE_SCIENCE,
            },
        )
        candidate_meta["barrier_trusted"] = False
        candidate_meta["barrier_twin_disagreement"] = other_handle
        candidate_meta["barrier_failure_class"] = _FAILURE_SCIENCE
        append_entry(
            store,
            quest_id,
            text=(
                f"symmetry-identical structures disagree: [{handle}] "
                f"barrier={barrier:g} eV vs [{other_handle}] "
                f"barrier={other_barrier:g} eV — measurement irreproducibility, "
                "both untrusted, re-measure before ranking"
            ),
            entry_type="result",
            by=MEASURED_BY,
        )


def _flag_few_independent_seeds(
    store: Store,
    pw_meta: dict[str, Any],
    *,
    pathway_ref: int,
    measures: dict[str, Any],
    conn: Connection | None = None,
) -> str | None:
    """Untrust a freshly-landed neb-tier barrier backed by fewer than 2
    DISTINCT same-engine seeds pooled across the pathway's sibling set
    (gr517804, R6/R7 ruling 2026-10-25): one seed leaves
    ``endpoint_agreement`` silent and the stored ``trust_summary`` still
    reads available (the pw336193 vacuous pass). Siblings share
    candidate_ref + engine + tier + IS-geometry + route/config
    (:func:`trust_gate.sibling_key`) and pool their seeds into a union —
    ordering and overlap no longer matter, so a rerun re-using the same
    seed numbers re-verified them rather than wasting them. A sibling
    that never completed contributes nothing, and an unknowable seed set
    (no record seed fields, no declared list) is untrusted, stamped
    ``seeds:unknown``.

    Round-2 R1: when pooled seeds make the union reach 2, endpoint
    agreement is REPLAYED over the merged ``endpoint_identity`` evidence
    (:func:`trust_gate.endpoint_union_blocker`) — two runs that each
    passed only their own vacuous 1-seed check stay untrusted
    (``endpoint:union-not-run``), as does a union whose seeds disagree
    (``endpoint:union-disagree``).

    Mutates ``measures`` in place: stamps ``barrier_independent_seeds``
    (the union size, ``None`` when unknowable) and clears
    ``barrier_seed_blocker`` once the gate passes so a later trusted
    harvest drops a stale blocker; on a shortfall stamps
    ``barrier_trusted=False`` + ``barrier_seed_blocker`` carrying the
    synthetic id (``seeds:<n>-independent`` / ``seeds:unknown`` /
    ``endpoint:union-*``) that ``view='trust'`` renders. The whole gate
    runs only when ``measures`` actually carries a barrier — a barrierless
    harvest (screening, or a neb run with no rate-limiting step) leaves
    the canonical barrier's verdict alone entirely (gr592573).
    Like :func:`_flag_absurd_barrier` it only ever ADDS distrust — it
    never resets a ``False`` back to ``True``.
    Returns the blocker id or ``None``.
    """
    engine = pw_meta.get("autocatpath_version")
    engine = engine if isinstance(engine, str) and engine else None
    # gr518351 ruling (2026-10-26): a run minted on an engine OLDER than
    # the fleet's env-or-pin floor is stale — every seed/agreement number
    # below was computed off evidence the current engine never produced.
    # The check runs wherever trust is read, at EVERY tier (a stale
    # screening or verify barrier demotes exactly like a stale neb one);
    # a NEWER engine is not stale, and an unparseable re-key token
    # compares by equality (:func:`trust_gate.engine_version_stale`).
    current_version = _autocatpath_current_version()
    stale_engine = bool(
        engine
        and current_version
        and trust_gate.engine_version_stale(engine, current_version)
    )
    tier = _pathway_tier(pw_meta)
    if "barrier" not in measures:
        # A barrierless harvest must not re-judge the canonical barrier's
        # seed verdict at all — it rides with the barrier that earned it
        # (gr592573; the non-neb branch below already held this, the neb
        # lane's seed-union bookkeeping now matches).
        return None
    if tier != _TIER_NEB:
        # A barrier landing at another tier must not carry a stale
        # neb-tier seed verdict — clear both keys, but only when this
        # harvest actually replaces the canonical barrier (round-2
        # review: a barrierless screening harvest must not wipe the
        # untrusted neb verdict still on the candidate).
        measures["barrier_independent_seeds"] = None
        if not stale_engine:
            measures["barrier_seed_blocker"] = None
            return None
        measures["barrier_trusted"] = False
        measures["barrier_seed_blocker"] = "engine:stale"
        return "engine:stale"
    results = pw_meta.get("results")
    results = results if isinstance(results, dict) else {}
    records = [r for r in results.get("trust") or [] if isinstance(r, dict)]
    pooled, pooled_identity = trust_gate.sibling_evidence(
        store, meta=pw_meta, exclude_ref_id=pathway_ref, conn=conn
    )
    run = trust_gate.run_seeds(records, engine=engine, declared=results.get("seeds"))
    measures["barrier_independent_seeds"] = (
        len(run | pooled) if run is not None else None
    )
    blk = trust_gate.seed_blocker(
        records,
        engine=engine,
        declared=results.get("seeds"),
        pooled=pooled,
        tier=tier,
        settings=trust_gate.gate_settings(),
    )
    if blk is None and pooled and run is not None:
        # R1: the union reached ≥2 with sibling help — its seeds must
        # actually AGREE at the endpoints, replayed over the merged
        # endpoint_identity records, or the barrier stays untrusted.
        blk = trust_gate.endpoint_union_blocker(
            records,
            pooled_identity,
            trust_gate.route_scope(results),
            run=run,
            union=run | pooled,
            engine=engine,
            tol_eV=trust_gate.thresholds_from(
                records, pw_meta.get("config")
            ).endpoint_tol_ev,
        )[0]
    # gr518351: a run minted on an engine older than the fleet's pin is
    # stale — every seed/agreement number above was computed off
    # evidence the current engine never produced, so it names
    # ``engine:stale`` (the dominant reason) rather than a seed count.
    # The restale pass re-dispatches it on the current token.
    if stale_engine and (blk is None or blk.startswith("seeds:")):
        blk = "engine:stale"
    if blk is None:
        if "barrier" in measures:
            measures["barrier_seed_blocker"] = None
        return None
    measures["barrier_trusted"] = False
    measures["barrier_seed_blocker"] = blk
    return blk


def _stamp_barrier_assurance(
    pw_meta: dict[str, Any],
    measures: dict[str, Any],
    *,
    current_engine: str | None = None,
) -> None:
    """Attach assurance to this barrier only, without granting strict credit."""
    if "barrier" not in measures:
        return
    results = pw_meta.get("results") or {}
    records = [r for r in results.get("trust") or [] if isinstance(r, dict)]
    engine = pw_meta.get("autocatpath_version")
    scope = trust_gate.route_scope(results)
    thresholds = trust_gate.thresholds_from(records, pw_meta.get("config"))
    # Rows that predate the harvest-time absurd guard reach here unflagged
    # (frontier's read-time stamp); a nonphysical magnitude is never WARN.
    _flag_absurd_barrier(measures, thresholds)
    rows = trust_gate.gate_rows(records, scope, thresholds, results, engine=engine)
    rows += trust_gate.precis_guard_rows(
        measures,
        barrier_ea=_num_measure(measures.get("barrier")),
        rate_limit_std=None,
        low_confidence=bool(measures.get("barrier_low_confidence")),
        thresholds=thresholds,
        engine=engine,
        current_engine=current_engine or _autocatpath_current_version(),
    )
    blocker = measures.get("barrier_seed_blocker")
    reasons = []
    edges = results.get("edges") or {}
    if isinstance(edges, dict) and any(
        isinstance(edge, dict) and edge.get("bep") and not edge.get("barrier")
        for name, edge in edges.items()
        if scope[0] and name in scope[0]
    ):
        reasons.append("bep_estimated")
    if blocker in ("seeds:1-independent", "engine:stale"):
        reasons.append(str(blocker))
    elif blocker:
        rows.append({"gate": str(blocker), "verdict": "fail", "blocking": 1})
    for key in ("barrier_neb_failed", "barrier_desorbed", "barrier_wrong_site"):
        if measures.get(key):
            rows.append({"gate": key, "verdict": "fail", "blocking": 1})
    tier, why = trust_gate.barrier_assurance(
        rows,
        trusted=measures.get("barrier_trusted") is True,
        reasons=reasons,
        records=records,
        scope=scope,
        engine=engine,
    )
    if tier == "WARN" and not engine:
        tier, why = "FAIL", ["engine:unknown"]
    measures["barrier_assurance"] = tier
    measures["barrier_assurance_reasons"] = why
    if tier == "FAIL" or tier == "WARN":
        measures["barrier_trusted"] = False


def _barrier_anchor(
    store: Store,
    pw_meta: dict[str, Any],
    *,
    pathway_ref: int,
    tier: str,
    candidate_meta: dict[str, Any],
    measures: dict[str, Any],
    conn: Connection | None = None,
) -> dict[str, Any] | None:
    """The named credit anchor for a harvested pathway barrier
    (gr543165): pathway id + the gate rows that passed + the seed set —
    built from the same gate table ``view='trust'`` renders (engine
    checks, the seed-independence row, the precis guards). ``None``
    when any gate fails outside the creditable set — a reproducible
    ``endpoint_agreement`` second basin is creditable ("credit the
    lower basin"), everything else refuses. Called inside the
    harvest's defensive try/except — never raise."""
    results = pw_meta.get("results")
    results = results if isinstance(results, dict) else {}
    records = [r for r in results.get("trust") or [] if isinstance(r, dict)]
    engine = pw_meta.get("autocatpath_version")
    engine = engine if isinstance(engine, str) and engine else None
    scope = trust_gate.route_scope(results)
    thresholds = trust_gate.thresholds_from(records, pw_meta.get("config"))
    pooled, pooled_identity = trust_gate.sibling_evidence(
        store, meta=pw_meta, exclude_ref_id=pathway_ref, conn=conn
    )
    run = trust_gate.run_seeds(records, engine=engine, declared=results.get("seeds"))
    rows = trust_gate.gate_rows(records, scope, thresholds, results, engine=engine)
    rows.append(
        trust_gate.seed_row(
            records,
            engine=engine,
            declared=results.get("seeds"),
            pooled=pooled,
            tier=tier,
            settings=trust_gate.gate_settings(),
        )
    )
    merged = {**candidate_meta, **measures}
    rows += trust_gate.precis_guard_rows(
        merged,
        barrier_ea=_num_measure(measures.get("barrier")),
        rate_limit_std=None,
        low_confidence=bool(measures.get("barrier_low_confidence")),
        thresholds=thresholds,
        engine=engine,
        current_engine=_autocatpath_current_version(),
    )
    creditable: set[str] = set()
    failing = {
        str(r.get("gate"))
        for r in rows
        if r.get("verdict") == "fail" and r.get("blocking") != "—"
    }
    if failing == {"endpoint_agreement"}:
        repro, _detail, _lower = trust_gate.second_basin(
            [*records, *pooled_identity], scope, engine=engine
        )
        if repro:
            creditable.add("endpoint_agreement")
    from precis.utils import handle_registry

    handle = handle_registry.try_format("pathway", pathway_ref) or f"pw{pathway_ref}"
    return trust_gate.trust_anchor(
        rows,
        pathway=handle,
        seeds=(run | pooled) if run is not None else None,
        creditable=creditable,
    )


def _fresh_autocatpath_jobs(
    store: Store, structure_ref_id: int, upto: int, *, conn: Connection | None = None
) -> list[tuple[int, dict[str, Any]]]:
    """Completed autocatpath result jobs under a candidate, newer than ``upto``.

    Two shapes, both parented under the candidate (§B-1, gr180096):

    * legacy flat — a ``autocatpath_explore`` job directly on the candidate
      (pre-fan-out rows; the job_type stays registered so these don't
      error-loop, see ``precis_pathway/job.py``);
    * the fan-out's aggregate — a ``autocatpath_aggregate`` job one level
      down, under the aggregate todo (``T_agg``, itself a direct child of
      the candidate — see :func:`dispatch_autocatpath`'s docstring for the
      full tree). Both emit the SAME scalar-barrier contract onto their own
      job meta, so :func:`_autocatpath_measures_from_job` reads either
      shape unchanged.

    Returns ``(job_ref_id, meta)`` oldest-first so harvest is deterministic and
    the idempotency bookmark advances monotonically.
    """
    with nullcontext(conn) if conn is not None else store.pool.connection() as c:
        rows = c.execute(
            """
            SELECT j.ref_id, j.meta FROM refs j
             WHERE j.kind = 'job' AND j.retired_at IS NULL AND j.ref_id > %(upto)s
               AND (
                     (j.parent_id = %(sid)s
                      AND j.meta->>'job_type' = 'autocatpath_explore')
                  OR (j.meta->>'job_type' = 'autocatpath_aggregate'
                      AND j.parent_id IN (
                            SELECT ref_id FROM refs
                             WHERE parent_id = %(sid)s AND kind = 'todo'
                               AND retired_at IS NULL
                          ))
               )
             ORDER BY j.ref_id ASC
            """,
            {"sid": structure_ref_id, "upto": upto},
        ).fetchall()
    return [(int(r[0]), dict(r[1] or {})) for r in rows]


def _fresh_struct_neb_runs(
    store: Store, structure_ref_id: int, upto: int
) -> list[dict[str, Any]]:
    """``struct_neb`` runs minted on this candidate (the IS side — an FS/TS
    mention is evidence on THAT run's IS, never a measure of this
    candidate), id > ``upto``, oldest-first.

    All statuses come back so the bookmark only advances past TERMINAL
    rows: a still-live run holds the watermark and is re-read next tick.
    Independent edges complete out of order, so a plain max-id watermark
    would strand a slow run that finishes after a younger sibling.

    ``live`` mirrors :meth:`Store.struct_neb_inflight`'s join: the row's
    own status is job-written, so a ``queued``/``running`` row counts as
    live only while its job is. A row whose job went terminal — or whose
    job ref no longer resolves — is a zombie: terminal for the watermark,
    so a dead run can't wedge every later sibling behind it."""
    cols = (
        "id",
        "status",
        "barrier_fwd_ev",
        "trusted",
        "trust",
        "ts_ref_id",
        "engine",
        "is_ref_id",
        "fs_ref_id",
        "multistart",
        "cache_key",
        "live",
    )
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT r.id, r.status, r.barrier_fwd_ev, r.trusted, r.trust, "
            "r.ts_ref_id, r.engine, r.is_ref_id, r.fs_ref_id, r.multistart, "
            "r.cache_key, "
            "(r.status IN ('queued','running') AND (r.job_ref_id IS NULL OR ("
            "  EXISTS (SELECT 1 FROM refs j WHERE j.ref_id = r.job_ref_id "
            "    AND j.retired_at IS NULL) "
            "  AND NOT EXISTS ("
            "  SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
            "  WHERE rt.ref_id = r.job_ref_id "
            "    AND t.namespace = 'STATUS' "
            "    AND t.value = ANY(%(terminal)s) "
            "    AND (rt.expires_at IS NULL OR rt.expires_at > now())"
            ")))) AS live "
            "FROM struct_neb_runs r "
            "WHERE r.is_ref_id = %(sid)s AND r.id > %(upto)s ORDER BY r.id ASC",
            {
                "sid": structure_ref_id,
                "upto": upto,
                "terminal": ["succeeded", "failed", "cancelled"],
            },
        ).fetchall()
    return [dict(zip(cols, r, strict=True)) for r in rows]


def _neb_seed_barriers(ms: Any) -> dict[int, float] | None:
    """The run's valid per-seed barriers — ``{init_seed: barrier_eV}``
    off the engine's real ``multistart.starts`` shape (autocatpath
    ``neb_barrier`` ≥ 0.32: one ``{init_seed, barrier_eV, converged,
    valid, ...}`` per path init; ``multistart`` itself is ``None`` on a
    single-start ``path_seeds=1`` run).

    ``None`` means the seeds are unknowable — never pools, never trusts
    (the ``seeds:unknown`` ruling). A present dict with no parseable
    ``starts`` is known but empty. Its zero count is subject to the live
    seed floor at harvest and is recorded as ``barrier_independent_seeds=0``.
    ``init_seed`` is the dedupe key the union ruling pools on — seed 0 is
    the same deterministic IDPP init in every run, so repeated seeds
    count once."""
    if not isinstance(ms, dict):
        return None
    raw = ms.get("starts")
    if not isinstance(raw, list):
        return {}
    out: dict[int, float] = {}
    for st in raw:
        if not isinstance(st, dict) or not st.get("valid"):
            continue
        seed = st.get("init_seed")
        b = _num_measure(st.get("barrier_eV"))
        if isinstance(seed, int) and not isinstance(seed, bool) and b is not None:
            out[seed] = b
    return out


def _neb_union_blocked(records: list[Any]) -> bool:
    """True when something OTHER than the multistart seed count already
    blocks trust — union pooling only ever rescues the seed check: any
    ``fail`` verdict, or a required non-multistart check that never
    emitted ``pass`` (the job's ``_NEB_REQUIRED_CHECKS`` minus
    ``multistart``, derived so a new required check blocks here too)."""
    from precis.workers.job_types.struct_neb import _NEB_REQUIRED_CHECKS

    passed = {
        r.get("check")
        for r in records
        if isinstance(r, dict) and r.get("verdict") == "pass"
    }
    return any(
        isinstance(r, dict) and r.get("verdict") == "fail" for r in records
    ) or any(c not in passed for c in _NEB_REQUIRED_CHECKS if c != "multistart")


#: Cross-seed agreement bound for the pooled union — the same 0.05 eV the
#: job's own ``multistart`` check uses (spec §Validation).
_NEB_SEED_AGREE_EV = 0.05


def _struct_neb_measures_from_run(
    store: Store, run: Mapping[str, Any]
) -> dict[str, Any]:
    """Lift the forward barrier + trust verdict off one succeeded
    ``struct_neb`` run row — feeding the per-edge ``meta.neb_edges``
    table (:func:`_neb_edge_entry`), which the candidate-level
    selection (:func:`_neb_candidate_stamp`) reads. Tagged
    ``barrier_source='struct_neb'`` + ``neb_run_id`` for provenance
    (neb-structure-builder slice 4).

    ``warnings`` carries one line per non-``pass`` trust record — the
    single-edge counterpart of the pathway meta's warnings list — and
    the fail counters use the flag names the frontier already reads.
    A run stamped to an older engine token (the cache re-keys on an
    engine bump) never harvests as trusted (gr517804's strict-engine
    ruling: re-run on current).

    Trust needs ≥ ``trust.gate.min_independent_seeds`` (default 2)
    independent same-version seeds agreeing within
    0.05 eV — pooled across the UNION of this edge's succeeded
    same-engine runs (the round-2 ruling): a one-seed run rescued by an
    agreeing sibling trusts; disagreeing or old-engine pools don't.
    Pooling dedupes on ``init_seed`` — the engine numbers starts
    ``0..k-1`` and init 0 is always the same deterministic IDPP path, so
    a re-run's repeated seed is corroboration, not independence (the
    engine's ``neb_barrier`` takes no seed-offset param, so distinct
    init_seeds are the only independence a union can ever prove).
    Pooling only ever rescues the ``multistart`` check — a fail or a
    missing required pass elsewhere stands
    (:func:`_neb_union_blocked`)."""
    records = run.get("trust")
    records = records if isinstance(records, list) else []
    warnings: list[str] = []
    for r in records:
        if not isinstance(r, dict) or r.get("verdict") in (None, "pass", "not-run"):
            continue
        # ``check: verdict — measured (vs tol) — where — reason``
        # (gr522897): the pinned ``check: verdict`` head, then the same
        # diagnostic tail ``view='neb'`` renders — a warning must let a
        # reader tell a real disagreement from tolerance noise.
        warnings.append(trust_gate.record_line(r, sep=": "))

    def _fails(check: str) -> int:
        return sum(
            1
            for r in records
            if isinstance(r, dict)
            and r.get("check") == check
            and r.get("verdict") == "fail"
        )

    from precis.structure.neb import neb_engine_token

    trusted = bool(run.get("trusted"))
    engine, current = run.get("engine"), neb_engine_token()
    stale_demoted = False
    if (
        trusted
        and isinstance(engine, str)
        and trust_gate.engine_version_stale(engine, current)
    ):
        trusted = False
        stale_demoted = True  # names the blocker id ``engine:stale`` below
        warnings.append(
            f"engine:stale — run minted on {engine}, current is {current}; "
            "re-run on current to trust"
        )
    # Slice 5 made a first-order-saddle proof a trust requirement, but a
    # run minted before it keeps a stored ``trusted`` with no frequency
    # record at all — that harvests untrusted (no_freq_check ruling).
    if trusted and not any(
        isinstance(r, dict) and r.get("check") == "frequency" for r in records
    ):
        trusted = False
        warnings.append(
            "frequency: no_freq_check — the run predates the TS-image "
            "saddle check; re-run on current to trust"
        )
    current_engine = isinstance(engine, str) and engine == current
    own_seeds = _neb_seed_barriers(run.get("multistart"))
    seed_min = trust_gate.gate_settings().min_seeds
    if own_seeds is not None and len(own_seeds) < seed_min:
        # A stored pass under a lower floor cannot vouch for pooled seeds.
        trusted = False
    # The union pools {init_seed: [barriers]} — distinct keys are the
    # independent-seed count; EVERY pooled value feeds the agreement
    # spread, so the same deterministic path priced differently across
    # runs counts against agreement rather than being silently deduped
    # away.
    union: dict[int, list[float]] | None = None
    if not trusted and current_engine and own_seeds is not None:
        union = {s: [b] for s, b in own_seeds.items()}
        try:
            for sib in store.struct_neb_edge_pool(
                int(run.get("is_ref_id") or 0),
                int(run.get("fs_ref_id") or 0),
                current,
                exclude_id=int(run.get("id") or 0),
            ):
                for seed, b in (
                    _neb_seed_barriers(sib.get("multistart")) or {}
                ).items():
                    union.setdefault(seed, []).append(b)
        except Exception:
            log.debug(
                "harvest_measures: neb seed pool failed for run %s",
                run.get("id"),
                exc_info=True,
            )
            union = None
    seed_blocker: str | None = None
    if trusted and own_seeds is None:
        # Missing multistart on the harvested run = unknown = untrusted
        # (round-2 ruling) — siblings can't vouch for seeds it never
        # recorded.
        trusted = False
        seed_blocker = "seeds:unknown"
        warnings.append(
            "multistart: seeds:unknown — no seed list on the run; "
            "the union cannot verify it"
        )
    elif not trusted and current_engine and not _neb_union_blocked(records):
        # Everything but the seed count passes — the union decides.
        if own_seeds is None:
            seed_blocker = "seeds:unknown"
            warnings.append(
                "multistart: seeds:unknown — no seed list on the run; "
                "the union cannot verify it"
            )
        elif union is None:
            pass  # pool read failed — no rescue
        elif len(union) < seed_min:
            seed_blocker = f"seeds:{len(union)}-independent"
            warnings.append(
                f"multistart: {len(union)} independent same-engine seed(s) "
                f"across the edge — fewer than {seed_min} (gr517804)"
            )
        elif (
            spread := max(b for bs in union.values() for b in bs)
            - min(b for bs in union.values() for b in bs)
        ) > _NEB_SEED_AGREE_EV:
            seed_blocker = "endpoint:union-disagree"
            warnings.append(
                "multistart: pooled seeds disagree — "
                f"spread {spread:.3f} eV > {_NEB_SEED_AGREE_EV:g} eV"
            )
        else:
            trusted = True
    seed_count = (
        len(union)
        if union is not None
        else (len(own_seeds) if own_seeds is not None else None)
    )
    below_floor = seed_count is not None and seed_count < seed_min
    if below_floor and seed_blocker is None:
        # A KNOWN shortfall names itself even when another gate already
        # demoted the run — a counted zero (a ``multistart`` dict with no
        # parseable ``starts``) is ``seeds:0-independent``, not
        # ``seeds:unknown`` and not silence.
        trusted = False
        seed_blocker = f"seeds:{seed_count}-independent"
        warnings.append(
            f"multistart: {seed_count} independent same-engine seed(s) "
            f"across the edge — fewer than {seed_min} (gr517804)"
        )
    if stale_demoted and (seed_blocker is None or seed_blocker.startswith("seeds:")):
        # Same dominance the pathway lane rules (gr518351): a stale
        # engine outranks a seed count — the re-run replaces it all.
        seed_blocker = "engine:stale"
    # Credit anchor (gr543165): the same named-anchor rule the pathway
    # lane uses binds struct_neb runs — no anchor, no credit. A
    # multistart fail the union rescued stays creditable (the pooled
    # seed set IS the credited evidence).
    anchor = trust_gate.struct_neb_anchor(
        run,
        seeds=(
            set(union)
            if union is not None
            else (set(own_seeds) if own_seeds is not None else None)
        ),
        creditable=({"multistart"} if trusted and _fails("multistart") else ()),
    )
    if anchor is None and trusted:
        trusted = False
        warnings.append(
            "anchor:none — the run's gates/seed set form no "
            "trust-passing anchor; auto-untrusted (gr543165)"
        )
    out: dict[str, Any] = {
        "barrier_source": "struct_neb",
        "neb_run_id": run.get("id"),
        "barrier_fidelity": "struct_neb",
        "barrier_trusted": trusted,
        "warnings": warnings,
        "barrier_neb_failed": _fails("neb_convergence"),
        "barrier_desorbed": _fails("detachment"),
        # No wrong-site check exists on a single edge (the pair gates own
        # endpoint identity) — stamped for flag parity with the
        # autocatpath lane.
        "barrier_wrong_site": 0,
        # The union-seed ruling's bookkeeping — same keys the pathway
        # lane's seed gate stamps, so view='trust' reads one vocabulary.
        "barrier_independent_seeds": seed_count,
        "barrier_seed_blocker": seed_blocker,
        "barrier_anchor": anchor,
    }
    barrier = _num_measure(run.get("barrier_fwd_ev"))
    if barrier is not None:
        out["barrier"] = barrier
        assurance_records = [r for r in records if isinstance(r, dict)]
        # A thin union weakens independence, not saddle verification —
        # the same ruling floor as the union rescue above.
        without_multistart = [
            r for r in assurance_records if r.get("check") != "multistart"
        ]
        if below_floor and not _neb_union_blocked(without_multistart):
            assurance_records = without_multistart
        _stamp_barrier_assurance(
            {"autocatpath_version": engine, "results": {"trust": assurance_records}},
            out,
            current_engine=current,
        )
        if out.get("barrier_assurance") == "WARN" and (
            not own_seeds
            or not any(
                r.get("check") == "frequency" and r.get("verdict") == "pass"
                for r in assurance_records
            )
        ):
            out["barrier_assurance"] = "FAIL"
            out["barrier_assurance_reasons"] = ["seed/frequency:unverified"]
    return out


def _neb_edge_entry(run: Mapping[str, Any], measures: dict[str, Any]) -> dict[str, Any]:
    """One ``meta.neb_edges`` slot — a run's verdict folded into the
    per-edge record the barrier-selection ruling reads (slice-4 review,
    gr512126). The edge identity is ``fs_ref_id`` (displayed as the
    ``st<fs>`` handle); every flag the frontier or the trust view reads
    rides along so the SELECTED edge's stamp needs no second query."""
    entry: dict[str, Any] = {
        "fs_ref_id": run.get("fs_ref_id"),
        "neb_run_id": run.get("id"),
        "engine": run.get("engine"),
        "barrier": measures["barrier"],
        "trusted": bool(measures.get("barrier_trusted")),
        "barrier_assurance": measures.get("barrier_assurance"),
        "barrier_assurance_reasons": measures.get("barrier_assurance_reasons") or [],
        "warnings": list(measures.get("warnings") or []),
        "barrier_neb_failed": int(measures.get("barrier_neb_failed") or 0),
        "barrier_desorbed": int(measures.get("barrier_desorbed") or 0),
        "barrier_wrong_site": int(measures.get("barrier_wrong_site") or 0),
        "barrier_independent_seeds": measures.get("barrier_independent_seeds"),
        "barrier_seed_blocker": measures.get("barrier_seed_blocker"),
        "barrier_anchor": measures.get("barrier_anchor"),
    }
    for flag in ("barrier_absurd", "barrier_unrelaxed_geometry"):
        if measures.get(flag):
            entry[flag] = True
    return entry


def _neb_edge_seed_floor_ok(edge: Mapping[str, Any], min_seeds: int) -> bool:
    """Whether a stored trusted ``neb_edges`` entry still carries the trust
    the CURRENT ruling floor grants (gr593140): its recorded
    ``barrier_independent_seeds`` — the union size minted at write time —
    must meet ``min_seeds``. A raised ``trust.gate.min_independent_seeds``
    ruling demotes entries minted under the lower floor with no new run
    needed, the same re-judgement a moved engine token gets; an entry
    carrying no count at all (minted before the key existed) is
    unprovable and fails closed, the ``seeds:unknown`` rule the live gate
    applies to a fresh run. A recorded ``0`` (a present ``multistart``
    dict with no parseable ``starts``) is a KNOWN shortfall, not an
    exemption: it sits below any live floor and demotes like any other
    short count (gr593140 review — the floor binds zero too)."""
    n = edge.get("barrier_independent_seeds")
    return isinstance(n, int) and not isinstance(n, bool) and n >= min_seeds


def _neb_edge_magnitude_ok(edge: Mapping[str, Any], bound: float) -> bool:
    barrier = _num_measure(edge.get("barrier"))
    return barrier is not None and abs(barrier) <= bound


def _neb_candidate_stamp(
    neb_edges: Mapping[str, Any], candidate_meta: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The candidate-level barrier keys off the per-edge table — the
    review's selection ruling, applied on every fresh edge write:

    * the frontier barrier is the HIGHEST trusted current-engine edge
      barrier (the rate-limiting step over this IS's edges), naming the
      edge + run;
    * no trusted edge → a trusted NON-neb barrier already on the
      candidate (the autocatpath lane's) stands — an untrusted edge
      never overwrites it;
    * neither → the NEWEST untrusted edge shows flagged untrusted (it
      never feeds the frontier as trusted). A stale ``struct_neb`` stamp
      is demoted here too: stored trusted + a moved engine token reads
      untrusted on re-selection. So does a stored trusted edge minted
      under a LOWER seed floor than the current
      ``trust.gate.min_independent_seeds`` ruling (gr593140): its
      recorded ``barrier_independent_seeds`` is re-judged against the
      live floor on every selection, and an entry with no recorded
      count fails closed as unprovable. A demoted pick never keeps the
      PASS it minted under the old ruling next to
      ``barrier_trusted=False`` — the stamp fails closed and
      ``barrier_assurance_reasons`` names the demotion.

    Two verdicts the re-selection must never silently undo (neb-s6):
    a ``barrier_twin_disagreement`` stamp keeps ``barrier_trusted``
    False — the same-crystal twins still disagree, re-stamping trusted
    every pass would rank a ruled-out measurement — and a demotion whose
    only trusted edges went stale names ``engine:stale`` in the
    warnings, so the frontier shows a reason instead of a bare
    untrusted.
    """
    entries = [
        e
        for e in neb_edges.values()
        if isinstance(e, dict) and _num_measure(e.get("barrier")) is not None
    ]
    if not entries:
        return None
    from precis.structure.neb import neb_engine_token

    current = neb_engine_token()

    def _engine(e: Mapping[str, Any]) -> str | None:
        v = e.get("engine")
        return v if isinstance(v, str) and v else None

    # gr518351 ruling: stale means minted on an OLDER engine (ordering
    # when both sides parse); a newer edge keeps its trust, a re-key
    # token still compares by equality.
    live = [
        e
        for e in entries
        if e.get("trusted")
        and (en := _engine(e)) is not None
        and not trust_gate.engine_version_stale(en, current)
    ]
    stale = {
        en
        for e in entries
        if e.get("trusted")
        and (en := _engine(e)) is not None
        and trust_gate.engine_version_stale(en, current)
    }
    # gr593140: a stored trusted edge minted under a LOWER seed floor — or
    # before the union count rode the entry — does not carry the trust the
    # current ruling floor refuses. Re-judged on every selection, same as
    # the engine token, so a raised ``min_independent_seeds`` ruling takes
    # hold with no fresh run.
    seed_min = trust_gate.gate_settings().min_seeds
    bound = trust_gate.thresholds_from([], None).absurd_ev
    trusted_edges = [
        e
        for e in live
        if _neb_edge_seed_floor_ok(e, seed_min) and _neb_edge_magnitude_ok(e, bound)
    ]
    floor_failing = [e for e in live if not _neb_edge_seed_floor_ok(e, seed_min)]
    floor_short = {
        int(e["barrier_independent_seeds"])
        for e in floor_failing
        if isinstance(e.get("barrier_independent_seeds"), int)
        and not isinstance(e["barrier_independent_seeds"], bool)
    }
    if trusted_edges:
        pick = max(trusted_edges, key=lambda e: float(e["barrier"]))
    else:
        if (
            candidate_meta.get("barrier_trusted")
            and candidate_meta.get("barrier_source") != "struct_neb"
        ):
            return None  # the trusted autocatpath barrier stands
        warning_edges = [
            e
            for e in entries
            if e.get("barrier_assurance") == "WARN" and _neb_edge_magnitude_ok(e, bound)
        ]
        pick = (
            max(warning_edges, key=lambda e: float(e["barrier"]))
            if warning_edges
            else max(entries, key=lambda e: int(e.get("neb_run_id") or 0))
        )
    warnings = list(pick.get("warnings") or [])
    unknown_engine = any(e.get("trusted") and _engine(e) is None for e in entries)
    if not trusted_edges:
        if stale:
            warnings.append(
                f"engine:stale — trusted edge(s) minted on "
                f"{', '.join(sorted(stale))}, current is {current}; "
                "re-run on current to trust"
            )
        elif unknown_engine:
            # A pre-stamp trusted edge carries no engine at all — never
            # demote it silently either (neb-s7): ``engine:unknown``
            # names why it lost the pick.
            warnings.append(
                "engine:unknown — trusted edge(s) carry no engine stamp "
                f"(minted pre-stamp), current is {current}; "
                "re-run on current to trust"
            )
        if floor_failing:
            # gr593140: name the ruling-floor demotion like the engine one.
            if floor_short:
                n = min(floor_short)
                warnings.append(
                    f"seeds:{n}-independent — trusted edge(s) minted under "
                    f"a {n}-seed floor, but the current ruling floor is "
                    f"{seed_min}; re-run to trust"
                )
            else:
                warnings.append(
                    "seeds:unknown — trusted edge(s) carry no recorded "
                    "independent-seed count; unprovable under the current "
                    f"ruling floor of {seed_min}, re-run to trust"
                )
    blocked_by: list[str] = []
    magnitude_ok = _neb_edge_magnitude_ok(pick, bound)
    if not magnitude_ok:
        blocked_by.append("barrier:absurd")
        warnings.append(f"barrier magnitude exceeds the current {bound:g} eV bound")
    if not trusted_edges and stale:
        blocked_by.append("engine:stale")
    elif not trusted_edges and unknown_engine:
        blocked_by.append("engine:unknown")
    if not trusted_edges and floor_failing:
        blocked_by.append(
            f"seeds:{min(floor_short)}-independent" if floor_short else "seeds:unknown"
        )
    if pick.get("barrier_seed_blocker"):
        blk = str(pick["barrier_seed_blocker"])
        if blk not in blocked_by:
            blocked_by.append(blk)
    pick_assurance = (
        "PASS" if trusted_edges else (pick.get("barrier_assurance") or "FAIL")
    )
    if not magnitude_ok or (pick_assurance == "PASS" and not trusted_edges):
        # An engine or seed-floor demotion invalidates a stored PASS.
        # Nonphysical magnitudes also invalidate a stored WARN.
        pick_assurance = "FAIL"
    stamp: dict[str, Any] = {
        "barrier": float(pick["barrier"]),
        "barrier_trusted": bool(trusted_edges),
        "barrier_assurance": pick_assurance,
        "barrier_assurance_reasons": []
        if trusted_edges
        else (
            (["barrier:absurd"] if not magnitude_ok else [])
            or pick.get("barrier_assurance_reasons")
            or blocked_by
            or ["strict gate refused"]
        ),
        "barrier_source": "struct_neb",
        "barrier_fidelity": "struct_neb",
        "barrier_pathway_ref_id": None,
        "neb_run_id": pick.get("neb_run_id"),
        "neb_edge_fs_ref_id": pick.get("fs_ref_id"),
        "warnings": warnings,
        "barrier_neb_failed": int(pick.get("barrier_neb_failed") or 0),
        "barrier_desorbed": int(pick.get("barrier_desorbed") or 0),
        "barrier_wrong_site": int(pick.get("barrier_wrong_site") or 0),
        "barrier_independent_seeds": pick.get("barrier_independent_seeds"),
        "barrier_seed_blocker": pick.get("barrier_seed_blocker"),
        "barrier_blocked_by": blocked_by or None,
        "barrier_anchor": pick.get("barrier_anchor"),
    }
    for flag in ("barrier_absurd", "barrier_unrelaxed_geometry"):
        stamp[flag] = True if pick.get(flag) else None
    if not magnitude_ok:
        stamp["barrier_absurd"] = True
    by_key = candidate_meta.get("network_basis_by_key")
    if isinstance(by_key, dict) and "barrier" in by_key:
        # The kept barrier now comes from a direct-NEB run, not a pathway —
        # drop the old pathway basis so engine-staleness demotion can't
        # fire on a foreign stamp (gr592668); the neb lane's own engine
        # token governs this value's staleness.
        stamp["network_basis_by_key"] = {
            k: v for k, v in by_key.items() if k != "barrier"
        }
    twin = candidate_meta.get("barrier_twin_disagreement")
    if twin:
        # The twin guard's verdict is sticky and wins over a fresh
        # trusted pick — carrying the flag through keeps the stamp
        # self-consistent and the sel_dirty compare quiet.
        stamp["barrier_trusted"] = False
        stamp["barrier_twin_disagreement"] = twin
        stamp["barrier_assurance"] = "FAIL"
        stamp["barrier_assurance_reasons"] = ["twin disagreement"]
    # gr593138: the selection stamp carries the failure class too, so both
    # barrier lanes stamp it (the struct_neb selection re-runs every pass —
    # a cleared verdict drops the class with it).
    stamp["barrier_failure_class"] = (
        _classify_untrusted({**candidate_meta, **stamp})
        if stamp.get("barrier_trusted") is False
        else None
    )
    return stamp


def _link_pathway(store: Store, structure_ref_id: int, pathway_ref_id: int) -> None:
    """Wire the evaluating `pathway` into the quest graph (idempotent).

    The autocatpath bridge creates the pathway ref; we link the candidate structure
    to it so a later by-intermediate view can find the per-path profile.
    Symmetric ``related-to`` (the relation the bridge already uses, valid on any
    ref). Defensive: a missing pathway / relation must never break the harvest.
    """
    try:
        existing = store.links_for(
            structure_ref_id, direction="both", relation="related-to"
        )
        if any(pathway_ref_id in (ln.src_ref_id, ln.dst_ref_id) for ln in existing):
            return
        store.add_link(
            src_ref_id=structure_ref_id,
            dst_ref_id=pathway_ref_id,
            relation="related-to",
            set_by="system",
        )
    except Exception:
        pass


def _find_tier_pathway(store: Store, structure_ref_id: int, tier: str) -> int | None:
    """The ref id of the ``tier``-rung `pathway` dispatched for this candidate
    (in-flight or complete), or ``None`` — the promotion-eligibility +
    `refines`-lineage seam.

    Reads the dispatch-time ``meta.tier`` stamp (:func:`dispatch_autocatpath`),
    so this sees an in-flight (``status="computing"``) pathway too, not just a
    finished one — promotion must not re-spend its budget on a candidate
    whose next-tier run is already dispatched but not yet harvested. A
    pathway minted before the ladder existed carries no ``tier`` key and
    never matches — a legacy candidate's pre-ladder pathways are simply
    invisible to this query, matching the ladder-off default (no promotion/
    lineage bookkeeping regresses onto legacy data).
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT ref_id FROM refs WHERE kind = 'pathway' AND retired_at IS NULL "
            "AND meta->>'candidate_ref' = %s AND meta->>'tier' = %s "
            "ORDER BY ref_id DESC LIMIT 1",
            (str(structure_ref_id), tier),
        ).fetchone()
    return int(row[0]) if row else None


def _tier_pathway_meta(
    store: Store, structure_ref_id: int, tier: str
) -> dict[str, Any] | None:
    """Meta of the newest ``tier``-rung `pathway` dispatched for this candidate
    (what :func:`_find_tier_pathway` finds), or ``None`` — the restale pass
    reads its ``status`` (in flight?) and, once complete, its network basis."""
    pid = _find_tier_pathway(store, structure_ref_id, tier)
    if pid is None:
        return None
    ref = store.fetch_refs_by_ids({pid}).get(pid)
    meta = ref.meta if ref is not None else None
    return dict(meta) if isinstance(meta, dict) else None


#: Measures whose VALUE depends on which reaction network was built — the
#: harvest stamps the network basis on each of them
#: (``meta.network_basis_by_key``, :func:`_network_basis_by_key`), because a
#: later harvest on a different network does not re-measure every key it
#: replaces (a pruned neb run emits no selectivity margin, so the old margin
#: keeps riding under the OLD basis). ``poison_margin`` is deliberately NOT
#: here: it screens adsorption only, no network dependence. Only
#: ``frontier.NETWORK_DEPENDENT_KEYS`` (selectivity_margin/trap_margin/
#: P_side — competitor-set measures) are ever demoted on a basis mismatch;
#: the rest are stamped for provenance but still rank. Why the others stay:
#: a newer network can only ADD steps, which can only lower a main-route
#: span/barrier, so an older value is an upper bound — bias, not corruption.
_NETWORK_BASIS_KEYS: tuple[str, ...] = (
    "barrier",
    "span",
    "U_L",
    "U_L_abs",
    "U_opt",
    "span_at_Uopt",
    "P_side",
    "selectivity_margin",
    "trap_margin",
    *_AUTOCATPATH_KINETICS_KEYS,
    # env_best is evaluated over BOTH the network and its environment
    # basis — the env stamps (quest.environment_stamps) merge the
    # pathway's basis under these two keys so a basis move reprices them
    # (both are in frontier.NETWORK_DEPENDENT_KEYS: demote on ANY
    # mismatch, a slab then falls back to the run-point cohort).
    "env_best_J",
    "env_pareto_fraction",
)


def _network_basis_by_key(
    existing_meta: dict[str, Any],
    measures: dict[str, Any],
    basis: dict[str, Any],
) -> dict[str, Any]:
    """The candidate's ``network_basis_by_key`` after this harvest: the prior
    map (``existing_meta``), with every :data:`_NETWORK_BASIS_KEYS` measure
    present in ``measures`` re-stamped with ``basis`` — keys this harvest did
    not re-measure keep the basis they were actually measured on."""
    prior = existing_meta.get("network_basis_by_key")
    by_key: dict[str, Any] = dict(prior) if isinstance(prior, dict) else {}
    for k in _NETWORK_BASIS_KEYS:
        if measures.get(k) is not None:
            by_key[k] = basis
    return by_key


def _kept_barrier_basis(
    store: Store, candidate_meta: dict[str, Any]
) -> dict[str, Any] | None:
    """The network basis of the pathway the candidate's KEPT barrier was
    harvested from — ``meta.barrier_pathway_ref_id`` (stamped alongside
    ``barrier_source="autocatpath"`` on every landed autocatpath barrier,
    gr592668). A barrierless harvest restamps
    ``network_basis_by_key["barrier"]`` with THIS basis, never its own
    pathway's — the kept barrier's provenance, not the harvest's.
    ``None`` for a ``struct_neb`` barrier (no pathway — its stamp nulls
    the ref), a pre-provenance row or an unresolvable pathway."""
    pid = candidate_meta.get("barrier_pathway_ref_id")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return None
    pw = store.fetch_refs_by_ids({pid}).get(pid)
    return _network_basis(pw.meta if pw is not None else None)


def _resolved_template(config: Mapping[str, Any]) -> str:
    """The reaction-network template a catpath ``config`` builds: its own
    ``template`` when set, else catpath's default (mirrors catpath
    ``network.resolve_template``: ``coadsorbed`` for ``network == "ammonia"``,
    else ``parked``)."""
    template = config.get("template") or (
        "coadsorbed" if config.get("network") == "ammonia" else "parked"
    )
    return str(template)


def _network_basis(pw_meta: dict[str, Any] | None) -> dict[str, Any] | None:
    """Which reaction network a pathway's competitor-set measures (selectivity/
    trap margins, ``P_side``) were taken on — stamped onto the candidate at
    harvest (``meta.network_basis``) so :mod:`precis.quest.frontier` never
    ranks a margin from one network against another's.

    ``{"digest": results.network_digest | None, "template": <resolved>,
    "version": meta.autocatpath_version | None, "environment_basis": <sha256
    | None>, "tpd_basis": <sha256 | "none">}`` (``template`` per
    :func:`_resolved_template`, the environment basis per
    :func:`_environment_basis`, the TPD basis per :func:`_tpd_basis`). ``None`` when ``pw_meta`` isn't a
    dict or carries no ``config`` (nothing to resolve a network from — leave
    the candidate unstamped rather than guess).
    """
    if not isinstance(pw_meta, dict):
        return None
    config = pw_meta.get("config")
    if not isinstance(config, dict) or not config:
        return None
    results = pw_meta.get("results")
    results = results if isinstance(results, dict) else {}
    version = pw_meta.get("autocatpath_version")
    basis: dict[str, Any] = {
        "digest": results.get("network_digest") or None,
        "template": _resolved_template(config),
        "version": str(version) if version else None,
        "environment_basis": _environment_basis(config),
        "tpd_basis": _tpd_basis(results),
    }
    if policy_era(version) != "legacy":
        basis["correction_policy"] = correction_policy(pw_meta)[0]
    return basis


def _correction_policy_issues(pw_meta: dict[str, Any] | None) -> list[str]:
    """The plain-language correction-policy issues of a pathway on an engine
    at 0.24 or later (or of unknown version); empty for a legacy engine."""
    if (
        not isinstance(pw_meta, dict)
        or policy_era(pw_meta.get("autocatpath_version")) == "legacy"
    ):
        return []
    return correction_policy(pw_meta)[1]


def _pinned_network_basis(store: Store, quest_id: int) -> dict[str, Any] | None:
    """The network basis a fresh catpath dispatch lands on for this quest —
    the pinned engine version (``PRECIS_AUTOCATPATH_VERSION`` override or
    the dist pin via :func:`_autocatpath_pinned_version`; the epoch
    fallback is a re-key constant, never a real version, so it does NOT
    pin) plus the template the quest's own neb-tier dispatch resolves
    (:func:`_resolved_template` over :func:`_apply_tier_config`). ``None``
    when no version resolves or the quest declares no reaction — callers
    then rank like-with-like on the observed-newest basis
    (:func:`precis.quest.frontier.current_network_basis`).

    Read as ``apply_network_demotion``'s ``current`` at every ranking
    call site (gr510764): a measure stamped on another engine version is
    pending re-measurement, never final — whether or not any candidate
    has landed on the pinned engine yet, which the observed-newest rule
    could never see (an all-stale quest's newest basis IS the stale one).
    """
    version = _autocatpath_current_version()
    if not version:
        return None
    reaction = _quest_reaction_config(store, quest_id)
    if reaction is None:
        return None
    return {
        "version": str(version),
        "template": _resolved_template(_apply_tier_config(reaction, _TIER_NEB)),
    }


def _tpd_basis(results: Mapping[str, Any]) -> str:
    """Kinetics v2 D11: the applied ``tpd_corrected`` offsets a result was
    priced with — the TPD check's ``tpd_set_sha256`` (reference set plus
    every applied offset), ``"none"`` when no offset was applied or the
    check never ran.  Applying or changing an offset changes it, so a
    margin measured with an offset never ranks against one without
    (:func:`precis.quest.frontier.same_network_basis`)."""
    tpd = results.get("kinetics_tpd")
    tag = tpd.get("tpd_set_sha256") if isinstance(tpd, Mapping) else None
    return str(tag) if tag else "none"


def _environment_basis(config: Mapping[str, Any]) -> str | None:
    """The kinetics v2 environment basis (D1) of a stored pathway config: a
    projection, never a stored stamp — the ``environment:`` block, or the
    legacy ``conditions.pressures`` / ``kinetics.sticking`` keys in
    ``reference`` mode, so every existing measure gets a basis with no
    backfill and two legacy measures with equal conditions still compare.
    The engine-free mirror of the engine's adapter
    (:mod:`precis.quest.environment_basis`, parity-tested), so the basis
    does not depend on which host harvests. ``None`` when the config cannot
    be projected; a ``None`` basis never compares
    (:func:`precis.quest.frontier.same_network_basis`)."""
    return environment_basis(config)


def _candidate_rung(meta: dict[str, Any] | None) -> str | None:
    """The candidate's highest COMPLETED ladder rung, or ``None`` if none.

    ``meta.tier`` is the ladder stamp (:func:`_bump_tier_stamp`);
    ``meta.barrier_fidelity`` is the pre-ladder stamp a neb-era candidate may
    carry alone (same fallback as :func:`promote_tiers`' neb → verify pass).
    """
    meta = meta or {}
    for key in ("tier", "barrier_fidelity"):
        if meta.get(key) in _TIERS:
            return str(meta[key])
    return None


def _redispatch_tier(store: Store, quest_id: int, structure: Any) -> str:
    """The rung an engine-bump re-score re-runs a candidate at.

    Its highest completed rung — the one its canonical barrier came from
    (:func:`_canonicalize_barrier`); re-scoring one rung lower would rank it
    on a lower-fidelity number, and a screening-only candidate re-run at neb
    would spend neb compute on a rung it never earned. A candidate with no
    completed rung re-runs at the quest's entry rung (screening when the quest
    opted into the ladder, else neb — the :func:`run_compute_step` default).
    """
    rung = _candidate_rung(getattr(structure, "meta", None))
    if rung is not None:
        return rung
    return _TIER_SCREENING if _fidelity_levels_enabled(store, quest_id) else _TIER_NEB


def _retry_tier(store: Store, job_meta: dict[str, Any]) -> str:
    """The rung an infra retry re-runs at: the failed run's own.

    Read from the failed job's pathway (``params.pathway_ref_id`` → the
    dispatch-time ``meta.tier`` stamp), so a failed screening seed retries at
    screening rather than escalating to neb. A job with no pathway id or an
    unstamped pathway retries at ``neb``: every pre-ladder retry ran at neb,
    and the candidate's current rung says nothing about which job failed (a
    legacy explore job on a since-promoted candidate would otherwise retry
    at verify — orchestrator review, 2026-10-02).
    """
    params = job_meta.get("params")
    pid = params.get("pathway_ref_id") if isinstance(params, dict) else None
    if pid is not None:
        try:
            pref = store.fetch_refs_by_ids({int(pid)}).get(int(pid))
        except (TypeError, ValueError):
            pref = None
        tier = (pref.meta or {}).get("tier") if pref is not None else None
        if tier in _TIERS:
            return str(tier)
    return _TIER_NEB


def _pathway_tier(pw_meta: dict[str, Any] | None) -> str:
    """The ladder tier a completed pathway belongs to.

    Prefers the dispatch-time stamp (:func:`dispatch_autocatpath`'s
    ``meta.tier``, present on every ladder-aware dispatch); falls back to
    reading catpath's own verbatim ``meta.results`` (``results.screening`` /
    ``results.template`` / ``results.neb_schedule`` — the contract this
    whole ladder is built on, see the module docstring) for a pathway
    dispatched before the stamp existed or minted outside precis. Since
    catpath >= 0.10 runs coadsorbed at BOTH NEB tiers (the ammonia default),
    ``template == "coadsorbed"`` alone no longer implies verify — the neb
    tier's fast-screening overlay is the disambiguator: catpath emits the
    per-step ``results.neb_schedule`` dict only when best_first ran, so a
    coadsorbed result WITH it is neb (pruned) and WITHOUT it is verify
    (exhaustive). A pathway with no signal at all (or no pathway —
    ``pw_meta=None``) defaults to ``"neb"``, today's straight-to-NEB shape —
    the ladder-off behaviour this feature must not regress.
    """
    if isinstance(pw_meta, dict):
        tier = pw_meta.get("tier")
        if tier in _TIERS:
            return str(tier)
        results = pw_meta.get("results")
        results = results if isinstance(results, dict) else {}
        if results.get("screening") is True:
            return _TIER_SCREENING
        if results.get("template") == "coadsorbed" and not results.get("neb_schedule"):
            return _TIER_VERIFY
    return _TIER_NEB


def _canonicalize_barrier(
    existing_meta: dict[str, Any], measures: dict[str, Any], tier: str
) -> None:
    """Mutate ``measures`` (about to be stamped onto the candidate) so the
    ranked ``barrier``/``span`` reflect the HIGHEST-fidelity pathway
    (exhaustive=verify > best_first-pruned=neb), never silently discarding a
    superseded value: when a fresh **verify**-tier barrier supersedes an
    existing **neb**-tier one, the outgoing pruned value moves to
    ``barrier_screen`` (kept as calibration data — the pruned→exhaustive
    delta). ``barrier_fidelity``
    always tracks which tier the candidate's current ``barrier`` came from
    (read by :mod:`precis.quest.graduate`'s verify-gate and
    :mod:`precis.quest.frontier`'s ``Candidate.flags``).

    A screening-tier run never carries a ``barrier`` at all (catpath omits
    it), so this is a no-op whenever ``measures`` has none — the "screening
    contributes no barrier" contract flows through untouched rather than
    being special-cased here.
    """
    if "barrier" not in measures:
        return
    if (
        existing_meta.get("barrier_fidelity") == _TIER_NEB
        and tier == _TIER_VERIFY
        and "barrier" in existing_meta
    ):
        measures["barrier_screen"] = existing_meta["barrier"]
    measures["barrier_fidelity"] = tier


def _bump_tier_stamp(
    existing_meta: dict[str, Any], measures: dict[str, Any], tier: str
) -> None:
    """Stamp ``measures['tier']`` = the highest ladder tier with a completed
    run on this candidate (screening < neb < verify) — independent of
    ``barrier`` (a screening run completes with thermodynamic measures but no
    barrier at all, and still earns the stamp)."""
    current = existing_meta.get("tier")
    current_rank = _TIER_FIDELITY.get(current, -1) if isinstance(current, str) else -1
    if _TIER_FIDELITY.get(tier, 0) >= current_rank:
        measures["tier"] = tier


def _link_refines(
    store: Store, structure_ref_id: int, verify_pathway_ref_id: int
) -> None:
    """When a verify-tier pathway lands for a candidate that also has a
    neb-tier pathway, wire verify → ``refines`` → neb — "a
    higher-fidelity treatment of the same object" (the closed relation
    vocab, ``src/precis/data/skills/precis-relations.md``; the slug itself
    already exists in the DB/``Relation`` literal — minted for taproot claim
    hubs, migration 0100 — this is a second, unrelated use of the same
    general-purpose relation). Idempotent (:meth:`Store.add_link`'s own
    dedup) and defensive: no neb sibling, or any lookup/link failure, is a
    silent no-op — never a harvest failure.
    """
    try:
        neb_id = _find_tier_pathway(store, structure_ref_id, _TIER_NEB)
        if neb_id is None or neb_id == verify_pathway_ref_id:
            return
        store.add_link(
            src_ref_id=verify_pathway_ref_id, dst_ref_id=neb_id, relation="refines"
        )
    except Exception:
        pass


def _latest_relax_job(
    store: Store, structure_ref_id: int
) -> tuple[str, dict[str, Any]] | None:
    """The latest ``struct_relax`` job's ``(STATUS, meta)`` under this candidate.

    ``meta`` carries ``failure_class`` when the job failed (``"infra"`` vs
    ``"non-convergence"`` vs ``"input"`` — see
    :mod:`precis.workers.job_types.struct_relax`), which the harvest loop
    below reads to decide whether a failure is a real verdict on the
    candidate or just the executor dying.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT t.value, j.meta FROM refs j "
            "JOIN ref_tags rt ON rt.ref_id = j.ref_id "
            "JOIN tags t ON t.tag_id = rt.tag_id "
            "WHERE j.parent_id = %s AND j.kind = 'job' AND j.retired_at IS NULL "
            "AND j.meta->>'job_type' = 'struct_relax' AND t.namespace = 'STATUS' "
            "ORDER BY j.ref_id DESC LIMIT 1",
            (structure_ref_id,),
        ).fetchone()
    if row is None:
        return None
    return str(row[0]), dict(row[1] or {})


def _latest_autocatpath_job(
    store: Store, structure_ref_id: int
) -> tuple[str, dict[str, Any]] | None:
    """The latest autocatpath job's ``(STATUS, meta)`` under this candidate,
    across BOTH shapes (mirrors :func:`_fresh_autocatpath_jobs`):

    * legacy flat — a ``autocatpath_explore`` job directly on the candidate
      (pre-fan-out; retired by 47332ad3, nothing mints these anymore);
    * the fan-out's aggregate — a ``autocatpath_aggregate`` job one level
      down, under the aggregate todo (``T_agg``, itself a direct child of
      the candidate — see :func:`dispatch_autocatpath`'s docstring).

    The sibling of :func:`_latest_relax_job` for the barrier lane. Unlike relax —
    where a ``failed`` job may carry a genuine *physical* verdict (non-convergence
    ⇒ rule the candidate out) — a failed autocatpath job is **always** a
    compute/infra failure: the NEB/barrier run crashed, which says nothing about
    whether the material has a viable pathway. So the harvest treats every autocatpath
    failure as retry-eligible and never rules out on it. Watching both
    shapes matters for two reasons: the retry lane must see failures of the CURRENT
    path (``autocatpath_aggregate``, minted by :func:`dispatch_autocatpath`'s
    seed/aggregate fan-out) — the legacy-only query left it blind to those; and a
    failed legacy ``autocatpath_explore`` is always stale pre-fan-out signal (gr191615
    — see the amnesty branch in :func:`harvest_measures`), never current-path noise.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT t.value, j.meta FROM refs j "
            "JOIN ref_tags rt ON rt.ref_id = j.ref_id "
            "JOIN tags t ON t.tag_id = rt.tag_id "
            "WHERE j.kind = 'job' AND j.retired_at IS NULL "
            "AND t.namespace = 'STATUS' "
            "AND ((j.parent_id = %(sid)s "
            "      AND j.meta->>'job_type' = 'autocatpath_explore') "
            "  OR (j.meta->>'job_type' = 'autocatpath_aggregate' "
            "      AND j.parent_id IN ( "
            "            SELECT ref_id FROM refs "
            "             WHERE parent_id = %(sid)s AND kind = 'todo' "
            "               AND retired_at IS NULL "
            "          ))) "
            "ORDER BY j.ref_id DESC LIMIT 1",
            {"sid": structure_ref_id},
        ).fetchone()
    if row is None:
        return None
    return str(row[0]), dict(row[1] or {})


def _stuck_seed_failure(
    store: Store, structure_ref_id: int
) -> tuple[str, dict[str, Any]] | None:
    """The fallback :func:`_latest_autocatpath_job` can't see: a candidate
    wedged behind a dead **seed**, with no aggregate lane even minted yet.

    ``_latest_autocatpath_job`` only watches ``autocatpath_explore``
    (legacy) and ``autocatpath_aggregate`` jobs, but the aggregate never
    mints while any per-seed todo under ``T_agg`` is open (its auto_check
    gate, see :func:`dispatch_autocatpath`) — so a permanently-failed seed
    leaves the candidate with no watched job at all, invisible to the retry
    ladder (qu164903: 9 candidates lost this way). This is the seed-level
    fallback that surfaces that state.

    Returns ``("failed", newest_failed_seed_job_meta)`` iff, in one query,
    looking ONLY at the candidate's newest ``T_agg`` tree (highest
    ``ref_id`` among its non-retired ``autocatpath_aggregate`` todos):
    **no** ``autocatpath_aggregate`` job exists yet under THAT ``T_agg``
    (any status — one existing, even failed, means
    :func:`_latest_autocatpath_job` is the truth for that tree) **and** at
    least one still-open seed todo has a seed job ``STATUS`` of
    ``failed``/``cancelled`` and **no** seed job with any other status —
    i.e. :func:`_seed_todo_handled` ``== False``, restricted to seeds that
    actually tried and failed (never "no job yet", which would false-fire
    on a candidate mid-initial-dispatch).

    Returns ``None`` otherwise. The literal string ``"failed"`` covers both
    underlying ``failed``/``cancelled`` — the caller (``harvest_measures``)
    only branches on ``== "failed"``, and both are equally infra-repairable,
    never a physical verdict (same reasoning as
    :func:`_latest_autocatpath_job`).

    **The newest tree is the truth.** A candidate can carry 2+ independent
    ``T_agg`` trees (a config/tier change re-dispatches under a fresh
    content key). An OLDER stalled tree stays dormant (not repaired, no
    gripe) once a newer tree exists — it is an orphaned subtree a human
    prunes manually. A NEWER stalled tree is repaired even when an older
    tree's aggregate succeeded (the neb->verify promotion case, qu164903
    2026-10-04), which is why :func:`harvest_measures` consults this
    function BEFORE :func:`_latest_autocatpath_job`.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            SELECT j.meta, j.ref_id
              FROM refs t_agg
              JOIN refs seed_todo ON seed_todo.parent_id = t_agg.ref_id
                                  AND seed_todo.kind = 'todo'
                                  AND seed_todo.retired_at IS NULL
              JOIN refs j ON j.parent_id = seed_todo.ref_id
                          AND j.kind = 'job' AND j.retired_at IS NULL
                          AND j.meta->>'job_type' = 'autocatpath_seed'
              JOIN ref_tags rt ON rt.ref_id = j.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
                          AND t.namespace = 'STATUS'
                          AND t.value IN ('failed', 'cancelled')
             WHERE t_agg.parent_id = %(sid)s
               AND t_agg.kind = 'todo' AND t_agg.retired_at IS NULL
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2
                        JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = seed_todo.ref_id
                         AND t2.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) NOT IN ('done', 'won''t-do')
               AND NOT EXISTS (
                     SELECT 1 FROM refs j2
                       JOIN ref_tags rt3 ON rt3.ref_id = j2.ref_id
                       JOIN tags t3 ON t3.tag_id = rt3.tag_id
                      WHERE j2.parent_id = seed_todo.ref_id AND j2.kind = 'job'
                        AND j2.retired_at IS NULL
                        AND t3.namespace = 'STATUS'
                        AND t3.value NOT IN ('failed', 'cancelled')
                   )
               AND t_agg.ref_id = (
                     SELECT max(ta.ref_id) FROM refs ta
                      WHERE ta.parent_id = %(sid)s
                        AND ta.kind = 'todo' AND ta.retired_at IS NULL
                        AND ta.meta->>'job_type' = 'autocatpath_aggregate'
                   )
               AND NOT EXISTS (
                     SELECT 1 FROM refs agg_job
                      WHERE agg_job.kind = 'job' AND agg_job.retired_at IS NULL
                        AND agg_job.meta->>'job_type' = 'autocatpath_aggregate'
                        AND agg_job.parent_id = t_agg.ref_id
                   )
             ORDER BY j.ref_id DESC LIMIT 1
            """,
            {"sid": structure_ref_id},
        ).fetchone()
    if row is None:
        return None
    # `_job_ref_id`: lets the harvest dedup per-seed-job notes (timeout hold).
    return "failed", {**dict(row[0] or {}), "_job_ref_id": int(row[1])}


def _mark_harvested(store: Store, structure_ref_id: int, upto_run_id: int) -> None:
    with store.tx() as conn:
        conn.execute(
            "UPDATE refs SET meta = meta || jsonb_build_object("
            "'quest_harvested_upto', %s::int) WHERE ref_id = %s",
            (upto_run_id, structure_ref_id),
        )


#: How many infra-failure retries a candidate's relax gets before the harvest
#: stops re-dispatching and files a gripe instead (see ``harvest_measures``).
#: Not an env dial — retry-once-then-gripe is the whole point:
#: a higher ceiling would let a genuinely wedged executor silently spin.
_MAX_INFRA_RETRIES = 1

#: Mechanical-rerun limits (gr593138): a candidate whose untrusted barrier
#: classifies MECHANICAL (:mod:`precis.quest.failure_class`) auto-requeues on
#: the current engine — EXEMPT from the fidelity_restale_cap=0 hold (Reto
#: ruling 2026-11-12: the hold covers restale/promote/repair re-mints, not
#: these failure-class recoveries) — under a per-candidate retry cap, a
#: per-quest GPU-hour budget charged at 1.5 GPU-h per dispatched seed job
#: (one per model×seed pair — the budget pre-check estimates that fan-out,
#: :func:`_mechanical_dispatch`), and a cooldown between reruns (the time
#: limit). A zero budget holds every mechanical rerun, never bypasses.
#: Operator overrides: quest meta ``fidelity_mechanical_retry_cap`` (int) and
#: ``fidelity_mechanical_gpu_h_budget`` (float GPU-h).
_MECHANICAL_RERUN_GPU_H_PER_SEED = 1.5
_DEFAULT_MECHANICAL_RETRY_CAP = 2
_DEFAULT_MECHANICAL_GPU_H_BUDGET = 36.0
_MECHANICAL_RERUN_COOLDOWN_HOURS = 6.0


def _mechanical_rerun_arm(
    store: Store,
    quest_id: int,
    s: Any,
    *,
    handle: str,
    hub: Any,
    rerun_held: bool,
    notes: list[str],
) -> None:
    """gr593138: auto-requeue a candidate whose untrusted barrier classifies
    MECHANICAL — stale engine, seed shortfall, infra/timeout markers — on the
    current (pinned) engine, under the retry/cost/cooldown limits.

    Deliberately NOT gated by :func:`_automatic_rerun_hold`: Reto's ruling
    (2026-11-12) is that the ``fidelity_restale_cap=0`` hold exempts exactly
    these mechanical re-runs — science-class stamps never reach this arm, so
    they still wait for the agent/human under the hold and out of it.

    Limits, per the tutorial's failure-classes rule (retry, cost AND time):
    a per-candidate retry cap (``fidelity_mechanical_retry_cap``, default
    :data:`_DEFAULT_MECHANICAL_RETRY_CAP`), a per-quest GPU-hour budget
    (``fidelity_mechanical_gpu_h_budget``, default
    :data:`_DEFAULT_MECHANICAL_GPU_H_BUDGET`) charged at
    :data:`_MECHANICAL_RERUN_GPU_H_PER_SEED` per dispatched seed, and a
    per-candidate cooldown (:data:`_MECHANICAL_RERUN_COOLDOWN_HOURS`) between
    reruns. The seed-blocker shapes (``seeds:…`` / ``endpoint:union-not-run``)
    re-dispatch with the declared seeds plus two fresh numbers past the max —
    more evidence for the SAME science, the "rerun with fresh seed numbers"
    the seed gate's logbook already prescribes; engine-stale shapes re-mint
    everything under the new engine token with no explicit seed list.

    A dispatch that mints nothing (content-addressed dedup, a refused lane)
    spends no cap slot and no budget — the counters bump only on a landed
    mint, the same stand-down contract the infra arms honour (gr521073).
    Silent skips: nothing in flight's way (a computing pathway), dry harvest
    (``hub=None``), no reaction config, a science class, a trusted barrier.
    """
    if hub is None:
        return
    # Read the CURRENT stamp: the pass-start snapshot can
    # predate this harvest's own write — a fresh mechanical stamp would be
    # missed, and a stamp this harvest just replaced with a trusted or
    # science verdict would still read mechanical and dispatch.
    fresh = store.fetch_refs_by_ids({s.id}).get(s.id)
    if fresh is None:
        return
    cur = dict(fresh.meta or {})
    if cur.get("barrier_trusted") is not False:
        return
    # Legacy untrusted stamps carry no stored class: the classifier is pure,
    # so derive it from the stamped meta when the key is absent.
    failure_class = cur.get("barrier_failure_class")
    if failure_class is None:
        failure_class = _classify_untrusted(cur)
    if failure_class != _FAILURE_MECHANICAL:
        return
    if cur.get("barrier_source") == "struct_neb":
        # The gr518351 stale-edge block re-queues struct_neb barriers through
        # enqueue_stale_neb_rerun; an autocatpath fan-out would double-dispatch.
        return
    if _num_measure(cur.get("barrier")) is None:
        return
    if any(str(t).startswith("ruled-out:") for t in store.tags_for(s.id)):
        return
    reaction = _quest_reaction_config(store, quest_id)
    if reaction is None:
        return
    blocker = str(cur.get("barrier_seed_blocker") or "")
    seeds: Sequence[int] | None = None
    if blocker.startswith("seeds:") or blocker == "endpoint:union-not-run":
        declared = _autocatpath_search_seeds(reaction)
        fresh_seeds = [max(declared, default=-1) + 1 + i for i in range(2)]
        seeds = [*declared, *fresh_seeds]
    _mechanical_dispatch(
        store,
        quest_id,
        s,
        reaction,
        hub=hub,
        handle=handle,
        notes=notes,
        seeds=seeds,
        tier=None,
        created_by="harvest_measures:mechanical-rerun",
        what="mechanical rerun",
        rerun_held=rerun_held,
    )


def _mechanical_job_failure(job_meta: Mapping[str, Any]) -> bool:
    """True iff a failed job's own ``failure_class`` is an infra or timeout
    kill — the machine problems the mechanical recovery may requeue even
    under the ``fidelity_restale_cap=0`` hold (gr593138). Off-lane reaps and
    explore-era amnesties keep their own held branches."""
    return job_meta.get("failure_class") in ("infra", "timeout") and not (
        _is_off_lane_reap(dict(job_meta))
    )


def _mechanical_dispatch(
    store: Store,
    quest_id: int,
    s: Any,
    reaction: dict[str, Any],
    *,
    hub: Any,
    handle: str,
    notes: list[str],
    seeds: Sequence[int] | None,
    tier: str | None,
    created_by: str,
    what: str,
    rerun_held: bool,
) -> bool:
    """The shared bounded re-mint of the mechanical recovery: science veto,
    per-candidate retry cap, per-quest GPU-h budget, cooldown — all read
    FRESH from the store so sequential candidates in one pass see each
    other's spend and a stamp landed this same pass still holds.

    The budget pre-check estimates the dispatch's EFFECTIVE fan-out by
    mirroring :func:`dispatch_autocatpath`'s config pipeline (tier overlay,
    explicit-seed override, neb multi-seed widening, per-model specs) —
    estimating from the declared seed count alone would mint widened or
    multi-model reruns straight past the budget. A zero budget is enforced
    as a budget (any positive estimate holds), never a bypass.

    Charges 1.5 GPU-h per seed job actually committed (``minted_by_node``
    counts confirmed new jobs only — a content-addressed reuse is free, and a
    mint that fails midway still pays for the jobs that landed). Returns True
    iff at least one new job was minted."""
    cand = store.fetch_refs_by_ids({s.id}).get(s.id)
    cur = dict(cand.meta or {}) if cand is not None else {}
    qref = store.fetch_refs_by_ids({quest_id}).get(quest_id)
    quest_meta = dict(qref.meta or {}) if qref is not None else {}
    if _science_retry_veto(cur, handle, notes):
        return False
    if _live_computing_pathway(store, s.id) is not None:
        return False  # a rerun is already in flight — the harvest will lift it
    reruns = int(cur.get("barrier_mechanical_reruns", 0) or 0)
    cap = int(
        quest_meta.get("fidelity_mechanical_retry_cap", _DEFAULT_MECHANICAL_RETRY_CAP)
        or 0
    )
    if reruns >= cap:
        notes.append(
            f"mechanical failure for [{handle}] parked: "
            f"retry cap reached ({reruns}/{cap}) — to the quest agent"
        )
        return False
    last = cur.get("barrier_mechanical_rerun_last_at")
    if isinstance(last, str) and last:
        try:
            age_s = (datetime.now(UTC) - datetime.fromisoformat(last)).total_seconds()
            if age_s < _MECHANICAL_RERUN_COOLDOWN_HOURS * 3600:
                return False  # inside the cooldown — the time limit
        except (ValueError, TypeError):
            pass  # an unparsable/naive stamp never blocks; the rerun re-stamps it
    use_tier = tier or _redispatch_tier(
        store, quest_id, cand if cand is not None else s
    )
    # Budget pre-check against the EFFECTIVE fan-out, mirroring
    # :func:`dispatch_autocatpath`'s config pipeline: the tier overlay can
    # widen a short declared seed list (neb >= 3 up front, verify >= 3
    # spread), an explicit caller list wins over the widening, and a
    # multi-model config mints one job per (model, seed) pair. Estimating
    # from the DECLARED seed count alone mints past the budget on every
    # widened or multi-model rerun.
    est_config = _apply_tier_config(reaction, use_tier)
    if seeds is not None:
        est_config = {
            **est_config,
            "search": {
                **(est_config.get("search") or {}),
                "seeds": [int(x) for x in seeds],
            },
        }
    elif use_tier == _TIER_NEB:
        est_config = _neb_multiseed_config(est_config)
    est = (
        _MECHANICAL_RERUN_GPU_H_PER_SEED
        * len(_autocatpath_mlip_specs(est_config))
        * len(_autocatpath_search_seeds(est_config))
    )
    budget = float(
        quest_meta.get(
            "fidelity_mechanical_gpu_h_budget", _DEFAULT_MECHANICAL_GPU_H_BUDGET
        )
        or 0
    )
    spent = float(quest_meta.get("barrier_mechanical_gpu_h_spent", 0) or 0)
    if spent + est > budget:
        notes.append(
            f"mechanical rerun for [{handle}] held: quest GPU-h budget "
            f"{budget:g} exceeded (spent {spent:g}, this rerun {est:g}) "
            "— to the quest agent"
        )
        return False
    minted_by_node: dict[str, int] = {}
    note = dispatch_autocatpath(
        store,
        s.id,
        reaction,
        hub=hub,
        tier=use_tier,
        seeds=seeds,
        minted_by_node=minted_by_node,
        created_by=created_by,
    )
    new_jobs = sum(minted_by_node.values())
    if new_jobs:
        # Jobs committed — charge them even when a later seed's mint failed.
        cost = _MECHANICAL_RERUN_GPU_H_PER_SEED * new_jobs
        store.stamp_ref_meta(
            s.id,
            {
                "barrier_mechanical_reruns": reruns + 1,
                "barrier_mechanical_rerun_last_at": datetime.now(UTC).isoformat(),
            },
        )
        store.stamp_ref_meta(quest_id, {"barrier_mechanical_gpu_h_spent": spent + cost})
    if is_no_live_lane(note):
        _note_no_live_lane(notes, what, note)
        return bool(new_jobs)
    if not _dispatch_landed(note):
        _note_no_mint(notes, what, note)
        return bool(new_jobs)
    if not new_jobs:
        # Content-addressed onto an existing tree: nothing minted, nothing spent.
        _note_no_mint(notes, what, note)
        return False
    hold_note = " (exempt from the fidelity_restale_cap=0 hold)" if rerun_held else ""
    notes.append(
        f"mechanical failure for [{handle}] → re-dispatched on the current "
        f"engine (retry {reruns + 1}/{cap}, {cost:g} GPU-h of the quest "
        f"budget){hold_note}"
    )
    return True


def _is_science_barrier(meta: Mapping[str, Any]) -> bool:
    if meta.get("barrier_trusted") is not False:
        return False
    cls = meta.get("barrier_failure_class")
    if cls is None:
        cls = _classify_untrusted(meta)
    return cls == _FAILURE_SCIENCE


def _science_retry_veto(meta: Mapping[str, Any], handle: str, notes: list[str]) -> bool:
    if not _is_science_barrier(meta):
        return False
    notes.append(
        f"automatic retry for [{handle}] vetoed: barrier stamp is "
        "science-class — to the quest agent"
    )
    return True


def _science_routing_key(meta: Mapping[str, Any]) -> str | None:
    """Fingerprint a science verdict for logbook deduplication."""
    if not _is_science_barrier(meta):
        return None
    blocked_by = meta.get("barrier_blocked_by")
    blockers = (
        sorted(str(b) for b in blocked_by) if isinstance(blocked_by, list) else []
    )
    barrier = meta.get("barrier")
    payload = {
        "r": _untrusted_reasons(meta),
        "b": blockers,
        "s": str(meta.get("barrier_seed_blocker") or ""),
        "v": (
            float(barrier)
            if isinstance(barrier, (int, float)) and not isinstance(barrier, bool)
            else None
        ),
    }
    return hashlib.sha1(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def _route_science_failure(
    store: Store,
    quest_id: int,
    s_id: int,
    handle: str,
    name: str,
    meta: Mapping[str, Any],
) -> bool:
    """gr593138: route a SCIENCE-class untrusted barrier to the quest agent
    in one deduplicated logbook entry naming the blocker(s) — the tick reads
    the logbook. Covers every shape of science stamp, not just a freshly
    harvested autocatpath job: legacy stamps classified from meta (no stored
    class key) and the ``struct_neb`` selection's stamp, which the rerun arm
    deliberately never touches. Deduped on :func:`_science_routing_key` —
    the same stamp routes once; a re-measure that lands a different value or
    blockers routes again. Returns True iff an entry was appended."""
    key = _science_routing_key(meta)
    if key is None:
        return False
    if (meta.get("barrier_science_routed_key") or "") == key:
        return False  # this exact stamp already routed — dedup
    reasons = ", ".join(_untrusted_reasons(meta)) or "unclassified"
    append_entry(
        store,
        quest_id,
        text=(
            f"science failure for [{handle}] ({name}): {reasons} — "
            "to the quest agent: the fix changes the science, "
            "decide the next measurement"
        ),
        entry_type="result",
        by=MEASURED_BY,
    )
    store.stamp_ref_meta(s_id, {"barrier_science_routed_key": key})
    return True


def _seed_timeout_held(
    store: Store,
    cand: Any,
    handle: str,
    seed_meta: dict[str, Any],
    notes: list[str],
) -> bool:
    """True iff a failed seed was deadline-killed (``meta.failure_class ==
    'timeout'``, stamped by ssh_node) and a retry would get no longer wall.

    A same-wall retry only times out again, and a timeout is a sizing
    problem, not an infra fault: the caller then skips the re-dispatch, the
    gripe and the retry counter (and never rules the candidate out). When
    the retry tier's wall is strictly longer than the one the seed ran with
    (an operator raised the pin) this returns False and the normal retry
    proceeds. The note is appended once per seed job, deduped by stamping the
    job id on the candidate (``quest_seed_timeout_noted``).
    """
    if seed_meta.get("failure_class") != "timeout":
        return False
    if seed_meta.get("requires_dropped"):
        # The run claimed with its ``requires`` dropped (the reservation
        # host's heartbeat was dark past the defer window, or the slot map
        # never existed — ``_common.claim_executor_jobs`` stamps the list
        # before running it unreserved). The deadline then measured a
        # co-tenant-contended run, not the seed's solo cost, so the hold
        # doesn't apply: retry at the same wall. Still bounded — the retry
        # path bumps ``_seed_infra_retry_count`` and gripes on recurrence.
        return False
    params = seed_meta.get("params")
    res = params.get("resources") if isinstance(params, dict) else None
    ran = res.get("wall_seconds") if isinstance(res, dict) else None
    try:
        ran_wall = int(ran) if ran is not None else _autocatpath_wall_seconds()
    except (TypeError, ValueError):
        ran_wall = _autocatpath_wall_seconds()
    tier = _retry_tier(store, seed_meta)
    if _autocatpath_wall_seconds(tier) > ran_wall:
        return False
    job_id = seed_meta.get("_job_ref_id")
    if (
        job_id is not None
        and (cand.meta or {}).get("quest_seed_timeout_noted") != job_id
    ):
        store.stamp_ref_meta(cand.id, {"quest_seed_timeout_noted": job_id})
        notes.append(
            f"seed for [{handle}] timed out at the {tier} wall ({ran_wall}s) "
            "— held until the wall is raised, not an infra fault"
        )
    return True


def _is_off_lane_reap(job_meta: dict[str, Any]) -> bool:
    """True iff the job was failed by the sweeper's off-lane-pin reap
    (``workers.sweeper._off_lane_reason``: "pinned to target_node=X, which has
    left the ssh_node lane"). Matched on that wording plus
    ``failure_class='infra'``, so ordinary infra failures keep the ladder."""
    err = str(job_meta.get("error") or "")
    return (
        job_meta.get("failure_class") == "infra"
        and "unclaimable: pinned to target_node=" in err
        and ", which has left the " in err
    )


def _geometry_hold_engine_moved(seed_meta: dict[str, Any]) -> bool:
    """True iff the engine that produced an ``invalid-geometry`` verdict is
    not the engine a re-dispatch would mint under. The "fails identically
    on every re-dispatch" premise of :func:`_seed_geometry_held` only holds
    for the engine that rejected the geometry — once the engine moves, the
    latch's cause may be fixed and the hold must release (gr498683's
    engine-changed re-arm, mirrored here: st497185 stayed wedged on the
    pre-fix H-site rejection minted under autocatpath 0.31.0 while the
    deployed engine was 0.32.0 — the sweeper latch had been re-armed by
    hand, but this hold still refused the re-dispatch).

    Two evidences, cheapest first: the mint-time ``params.engine_token``
    stamp; for pre-stamp jobs, whether the stored ``params.content_key``
    still recomputes under the CURRENT engine token — the engine fold is
    the only part of a same-geometry re-dispatch's seed key that can drift
    (verified on prod: jo497920's stored key recomputes byte-equal under
    ``"0.31.0"``). A rerun-minted seed's key also carries the rerun nonce,
    which reads the same way — still bounded: the released dispatch mints
    a stamped job, so a still-bad geometry re-holds on its next failure.
    An unverifiable latch — no stamp AND missing recompute inputs — keeps
    the hold, the same "no evidence, stays held" posture as the sweeper's
    ``parked_engine_version`` re-arm.
    """
    params = seed_meta.get("params")
    if not isinstance(params, dict):
        return False
    stamped = params.get("engine_token")
    if stamped is not None:
        return str(stamped) != _autocatpath_engine_token()
    try:
        key = _autocatpath_seed_content_key(
            params["config"],
            params["slab_extxyz"],
            params["seed"],
            params["model_index"],
        )
    except (KeyError, TypeError):
        return False
    return key != params.get("content_key")


def _seed_geometry_held(
    store: Store,
    cand: Any,
    handle: str,
    seed_meta: dict[str, Any],
    notes: list[str],
) -> bool:
    """True iff a failed seed was rejected by the candidate's own geometry
    validation (``meta.failure_class == 'invalid-geometry'``, stamped by the
    seed job; gr496915).

    The same candidate fails the same way on every re-dispatch, on every
    node, so the infra ladder would only burn its retry and then file a
    ``quest-infra-failure`` gripe for a fault no executor can fix
    (gr497198, gr497203: placement H 1.10 A inside the slab, the second DGX node and
    the first GPU node alike). The caller skips the re-dispatch, the gripe and the retry
    counter; the candidate is not ruled out (no physical verdict either).
    The note is appended once per seed job, deduped by stamping the job id
    on the candidate (``quest_seed_geometry_noted``).

    The hold is per-ENGINE, not eternal: when the rejecting engine is not
    the engine a re-dispatch would mint under
    (:func:`_geometry_hold_engine_moved`), it releases so the retry ladder
    mints a fresh engine-keyed tree — a still-bad geometry then fails again
    under a stamped job and re-holds on the next pass.
    """
    from precis.workers.sweeper import INVALID_GEOMETRY_CLASS

    if seed_meta.get("failure_class") != INVALID_GEOMETRY_CLASS:
        return False
    if _geometry_hold_engine_moved(seed_meta):
        notes.append(
            f"seed for [{handle}] was rejected under a retired engine rev — "
            "geometry hold released, re-dispatch gets a fresh try"
        )
        return False
    job_id = seed_meta.get("_job_ref_id")
    if (
        job_id is not None
        and (cand.meta or {}).get("quest_seed_geometry_noted") != job_id
    ):
        store.stamp_ref_meta(cand.id, {"quest_seed_geometry_noted": job_id})
        why = str(seed_meta.get("error") or "").strip().splitlines()
        notes.append(
            f"seed for [{handle}] rejected the candidate geometry"
            f"{' — ' + why[0][:160] if why else ''}"
            " — held, re-dispatch would fail identically; not an infra fault"
        )
    return True


def _file_infra_gripe(
    store: Store,
    quest_id: int,
    handle: str,
    job_meta: dict[str, Any],
    *,
    hub: Any,
    sim_kind: str = "relax",
) -> None:
    """File a bounded, visible gripe for a candidate whose ``sim_kind`` sim
    (``relax`` or ``autocatpath``) has now infra-failed twice — never rules the
    candidate out (still no physical verdict), just surfaces the persistent
    executor problem for a human."""
    from precis.handlers.gripe import GripeHandler

    detail = {
        k: job_meta.get(k)
        for k in (
            "failure_class",
            "error",
            "note",
            "job_type",
            "exit_code",
            "exit_signal",
        )
        if k in job_meta
    }
    # ``lease_host`` is stamped at claim time (see the executor claim path in
    # ``precis.workers.executors._common``) onto the job's own ``refs.meta``,
    # so it names the actual node/executor that ran (and failed) this job —
    # falls back to the generic "executor" only for a job that never made it
    # to a claim (so ``lease_host`` was never stamped).
    executor = job_meta.get("lease_host") or "executor"
    GripeHandler(hub=hub).put(
        text=(
            f"quest {quest_id} candidate {handle} {sim_kind} sim infra-failing "
            f"repeatedly (2×) — {executor}. "
            f"Latest {sim_kind} job failure detail: {detail}"
        ),
        tags=["quest-infra-failure"],
    )


#: The seed-lane repair ladder's own retry window — deliberately NOT
#: ``quest_autocatpath_infra_retries`` (the aggregate/explore counter above).
#: That counter is non-windowed (retry-once-EVER per candidate) and is reset
#: to 0 by the gr191615 amnesty branch — reusing it here would let a stale
#: amnesty reset silently re-arm the seed lane too, or (the opposite failure)
#: let one long-lived candidate's earlier aggregate-lane retry permanently
#: exhaust the UNRELATED seed lane's single shot. A transient GPU-node
#: hiccup that infra-kills several correlated seeds is a *fresh* event each
#: time it recurs, independent of whatever the aggregate lane did months
#: earlier — so the seed lane needs its own **windowed** budget (mirroring
#: ``utils/job_bubble.py``'s ``_bump_orphan_retry_count``, window 6h):
#: ``_MAX_INFRA_RETRIES`` free re-dispatches per rolling window, then one
#: gripe, then silence until the window rolls over and a fresh failure
#: re-arms it. One re-dispatch call re-mints EVERY currently-stuck seed
#: under the candidate at once (:func:`dispatch_autocatpath`'s fan-out), so
#: a correlated multi-seed node kill costs exactly one window slot, not one
#: per seed.
_SEED_INFRA_RETRY_WINDOW_HOURS = 6

#: ``jsonb_set``-in-one-``UPDATE`` window read/bump for
#: ``meta.quest_seed_infra_retries`` — same shape as
#: ``utils/job_bubble.py``'s ``_BUMP_ORPHAN_RETRY_SQL``: the count resets
#: to 1 (a fresh window) when ``quest_seed_infra_retries_window_start`` is
#: absent or older than the window, otherwise it keeps climbing. A single
#: atomic ``UPDATE … RETURNING`` — Postgres serialises concurrent writers on
#: the row, no separate lock needed.
_BUMP_SEED_INFRA_RETRY_SQL = """
    UPDATE refs
       SET meta = jsonb_set(
             jsonb_set(
               COALESCE(meta, '{}'::jsonb),
               '{quest_seed_infra_retries}',
               to_jsonb(
                 CASE
                   WHEN (meta->>'quest_seed_infra_retries_window_start') IS NULL
                     OR (meta->>'quest_seed_infra_retries_window_start')::timestamptz
                        < now() - %(window)s::interval
                   THEN 1
                   ELSE COALESCE((meta->>'quest_seed_infra_retries')::int, 0) + 1
                 END
               ),
               true
             ),
             '{quest_seed_infra_retries_window_start}',
             to_jsonb(
               CASE
                 WHEN (meta->>'quest_seed_infra_retries_window_start') IS NULL
                   OR (meta->>'quest_seed_infra_retries_window_start')::timestamptz
                      < now() - %(window)s::interval
                 THEN now()
                 ELSE (meta->>'quest_seed_infra_retries_window_start')::timestamptz
               END
             ),
             true
           )
     WHERE ref_id = %(sid)s
 RETURNING (meta->>'quest_seed_infra_retries')::int
"""


def _seed_infra_retry_count(store: Store, structure_ref_id: int) -> int:
    """Read-only: the candidate's CURRENT-window ``quest_seed_infra_retries``.

    Returns 0 (a fresh window, no write) when the window is absent or has
    lapsed — mirrors :data:`_BUMP_SEED_INFRA_RETRY_SQL`'s own reset branch,
    but without bumping, so ``harvest_measures`` can branch on the ladder
    rung *before* deciding whether to bump at all (only the retry and gripe
    rungs bump — the "already gripe-filed, dedup" rung must not keep
    climbing every tick, see the ladder below)."""
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            SELECT CASE
                     WHEN (meta->>'quest_seed_infra_retries_window_start') IS NULL
                       OR (meta->>'quest_seed_infra_retries_window_start')::timestamptz
                          < now() - %(window)s::interval
                     THEN 0
                     ELSE COALESCE((meta->>'quest_seed_infra_retries')::int, 0)
                   END
              FROM refs WHERE ref_id = %(sid)s
            """,
            {
                "window": f"{_SEED_INFRA_RETRY_WINDOW_HOURS} hours",
                "sid": structure_ref_id,
            },
        ).fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def _bump_seed_infra_retry_count(store: Store, structure_ref_id: int) -> int:
    """Increment ``meta.quest_seed_infra_retries``, windowed. Returns the new
    (post-bump) count. See :func:`_seed_infra_retry_count` for the paired
    read-only half and :data:`_SEED_INFRA_RETRY_WINDOW_HOURS` for why this
    counter is windowed and independent of ``quest_autocatpath_infra_retries``."""
    with store.pool.connection() as conn:
        row = conn.execute(
            _BUMP_SEED_INFRA_RETRY_SQL,
            {
                "window": f"{_SEED_INFRA_RETRY_WINDOW_HOURS} hours",
                "sid": structure_ref_id,
            },
        ).fetchone()
        conn.commit()
    return int(row[0]) if row and row[0] is not None else 0


def _fold_viewport_updates(
    updates: dict[str, tuple[float, float]], measures: dict[str, Any]
) -> None:
    """Fold every numeric value in ``measures`` into ``updates`` (mutated
    in place) as a ``(min, max)`` span — a span, not a single point, so a
    harvest that stamps two different numeric values for the same measure
    key across candidates in one pass (e.g. ``barrier`` on two structures)
    still widens correctly rather than the second stamp clobbering the
    first. See :func:`_ratchet_frontier_viewport`, which this feeds."""
    for key, raw in measures.items():
        if key.endswith("_ref_id"):
            # Provenance ids (``barrier_pathway_ref_id``, …) name refs —
            # numeric, but never a measure axis.
            continue
        v = _num_measure(raw)
        if v is None or not math.isfinite(v):
            continue
        lo, hi = updates.get(key, (v, v))
        updates[key] = (min(lo, v), max(hi, v))


def _ratchet_frontier_viewport(
    store: Store, quest_id: int, updates: dict[str, tuple[float, float]]
) -> None:
    """Widen ``quest.meta.frontier_viewport`` (``{measure: [lo, hi]}``,
    read by :func:`precis.quest.frontier.build_frontier_scatter`) to cover
    every span in ``updates`` — a pure ratchet: an existing pinned range only
    ever grows, never shrinks, so the scatter's axes don't keep re-scaling
    tick over tick as fresh candidates land inside a range a human/agent
    already widened. Creates the dict when absent. A malformed existing
    entry (not a 2-tuple, non-numeric, ``lo > hi``) is treated as absent —
    replaced outright by the fresh span — rather than failing the ratchet
    over cosmetic axis bookkeeping. Best-effort: swallows its own errors so
    a viewport-write hiccup never costs the harvest its real measures."""
    if not updates:
        return
    try:
        refs = store.fetch_refs_by_ids({quest_id})
        ref = refs.get(quest_id)
        raw = (ref.meta or {}).get("frontier_viewport") if ref is not None else None
        viewport: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
        changed = False
        for measure, (lo, hi) in updates.items():
            entry = viewport.get(measure)
            vlo, vhi = lo, hi
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                try:
                    elo, ehi = float(entry[0]), float(entry[1])
                except (TypeError, ValueError):
                    elo = ehi = float("nan")
                if math.isfinite(elo) and math.isfinite(ehi) and elo <= ehi:
                    vlo, vhi = min(lo, elo), max(hi, ehi)
            if [vlo, vhi] != entry:
                viewport[measure] = [vlo, vhi]
                changed = True
        if changed:
            store.stamp_ref_meta(quest_id, {"frontier_viewport": viewport})
    except Exception:
        log.debug(
            "_ratchet_frontier_viewport: failed for quest %s", quest_id, exc_info=True
        )


def harvest_measures(
    store: Store,
    quest_id: int,
    *,
    by: str = "agent",
    hub: Any | None = None,
    relax_cell: str | None = None,
) -> ComputeStep:
    """Read finished sims back into the logbook + rule out failures.

    Every appended entry is a **system measurement**, stamped
    ``by=MEASURED_BY`` ("system") regardless of the caller's ``by`` — a
    model-fabricated "result" entry once read as indistinguishable ground
    truth and stalled the loop (gr171148/171149). ``by`` stays in the
    signature for call-site compat and other uses in this module (e.g.
    dispatch notes, which aren't logbook entries).

    Per candidate `structure` serving the quest:

    * converged **relax** runs → `result` entries (energy + step-count cost
      proxy), idempotent via ``meta.quest_harvested_upto``.
    * completed **autocatpath** (`autocatpath_explore`) jobs → barrier (+span)
      lifted onto the candidate's ``meta`` (frontier reads it), evaluating
      pathway linked into the quest graph, logged as `result`, tracked via
      ``meta.quest_autocatpath_harvested_upto``. Jobs are read oldest-first
      and the pass stops at the first one still running (no measures, no
      terminal ``STATUS``): the bookmark never passes an unresolved job, and
      a newer finished sibling waits behind it rather than being logged
      again on every pass. A job that ended without measures holds nothing.
    * latest relax job failed with a **verdict on the candidate** →
      one-shot ``ruled-out:relax-failed`` tag + `dead-end` entry. Two
      shapes: ``failure_class="non-convergence"`` (the optimiser ran and
      reported a genuine physical failure) logs "relax failed to
      converge"; ``failure_class="input"`` (the job was refused before
      the optimiser ran — an element outside the backend's trained
      coverage, gr811958, or a preparation ``BadInput``) logs "relax
      input refused" and carries the recorded ``meta.error`` instead.
      Either way the verdict only binds while it describes the LIVE
      geometry: the job's ``params.on_version`` is compared against
      ``store.structure_version``, and a verdict minted on a superseded
      version (an edit may have replaced the element the refusal names)
      never rules out — it re-dispatches once per version so the current
      atoms earn their own verdict. The retry preserves the failed request's
      settings. A queued or reused job or a saved result stamps its version
      in ``meta.quest_relax_stale_dispatch_v``; a refused request stays eligible.
    * latest relax job failed with ``failure_class="infra"`` (container/
      executor died, not a physical verdict) → never ruled out. With
      ``hub`` given: first infra failure re-dispatched once
      (``meta.quest_infra_retries``, candidate goes non-terminal, loop
      awaits); second infra failure files a bounded gripe instead (no third
      dispatch, never ruled out). ``hub=None`` preserves note-only behavior.
    * latest **autocatpath** job failed → same retry-once-then-gripe, own
      counter (``meta.quest_autocatpath_infra_retries``), **never** ruled
      out (a crashed NEB is an infra failure, not a "no viable pathway"
      verdict). A failed *legacy* ``autocatpath_explore`` job (retired by
      the seed/aggregate fan-out, `47332ad3` — nothing mints one anymore)
      instead gets one-shot **amnesty**: re-dispatched with the counter
      reset to 0, bypassing the ladder (gr191615 — the poison-fail defect
      that spent it is fixed, the failure carries no signal now).
    * candidate wedged behind a dead **seed** with no aggregate lane minted
      yet (invisible to the two bullets above — neither job kind exists;
      see :func:`_stuck_seed_failure`) → same retry-once-then-gripe on its
      OWN windowed counter (``meta.quest_seed_infra_retries``,
      :func:`_seed_infra_retry_count`/:func:`_bump_seed_infra_retry_count`,
      6h window — kept independent of ``quest_autocatpath_infra_retries``,
      see :data:`_SEED_INFRA_RETRY_WINDOW_HOURS`). Re-dispatch is a plain
      :func:`dispatch_autocatpath` call, re-minting every stuck seed under
      the candidate at once (:func:`_seed_todo_handled`) — closes the
      qu164903 bug class (an infra-killed seed job stuck ``STATUS:failed``
      forever, unwatched).
    * candidate whose barrier landed but classified MECHANICAL
      (gr593138, :mod:`precis.quest.failure_class` — stale engine, seed
      shortfall, infra/timeout markers) → auto-requeued on the current
      engine by :func:`_mechanical_rerun_arm` under a per-candidate retry
      cap, a per-quest GPU-h budget (1.5 GPU-h per dispatched seed job,
      pre-checked against the EFFECTIVE fan-out — models × tier-widened
      seeds — and a zero budget holds, never bypasses) and a cooldown —
      EXEMPT from the fidelity_restale_cap=0 hold (Reto ruling
      2026-11-12). A same-wall timeout / invalid-geometry refusal from
      the failed-seed branch carries through: the arm does not dispatch
      past it. SCIENCE-class stamps (endpoint split, detachment, wrong
      binder, absurd magnitude, twin disagreement) never re-queue: one
      deduplicated :func:`_route_science_failure` entry names the class
      and the blockers for the quest agent — for fresh, legacy AND
      struct_neb-selection stamps — and a capped-out or budget-held
      mechanical rerun parks the same way.
    * candidate missing ``atom_cost`` (composition-derived, needs no sim) →
      backfilled from its materialised geometry.

    Any fresh numeric measure (barrier lane + ``atom_cost`` backfill) widens
    ``quest.meta.frontier_viewport`` (:func:`_ratchet_frontier_viewport`) so
    the frontier scatter's axes auto-cover it.

    Every freshly-landed barrier runs three sanity guards (qu164903: a
    barrier pipeline once emitted 0.479 eV and 4.99 eV for the SAME
    structure): magnitude beyond the enforced absurd bound — the trust
    view's ``Thresholds.absurd_ev``, the compiled
    ``frontier._BARRIER_ABSURD_EV`` or a ``trust.gate.absurd_barrier_ev``
    ruling (gr593140) — auto-untrusts
    (:func:`_flag_absurd_barrier`, overrides a clean :func:`_pathway_quality`
    verdict, never un-flags an already-untrusted one); a barrier off a
    candidate whose latest relax "converged" in 0 steps gets
    ``barrier_unrelaxed_geometry`` (WARNING only, still ranks); two
    candidates sharing ``geom_hash_c`` whose barriers disagree by more than
    the enforced twin tolerance (``Thresholds.twin_tol_ev`` — the compiled
    :data:`_TWIN_BARRIER_TOL_EV` or a ``trust.gate.twin_tol_ev`` ruling)
    at the same ladder tier both get untrusted
    (:func:`_flag_barrier_twin_disagreement` — irreproducibility, not two
    materials).
    """
    from precis.quest.gaps import _live_servers
    from precis.utils import handle_registry
    from precis.workers.executors._common import TERMINAL as _JOB_TERMINAL

    structures = [s for s in _live_servers(store, quest_id) if s.kind == "structure"]
    harvested = ruled_out = 0
    notes: list[str] = []
    viewport_updates: dict[str, tuple[float, float]] = {}
    # The SPSO flags are quest-level inputs: read them once per tick, not
    # once per candidate inside the per-structure loop (the per-candidate
    # helpers still take the meta so standalone callers keep working).
    from precis.quest.surface_anchors import harvest_surface_anchors
    from precis.quest.window_objectives import stamp_window_measures

    quest_ref = store.fetch_refs_by_ids({quest_id}).get(quest_id)
    quest_meta = dict(quest_ref.meta or {}) if quest_ref is not None else {}
    anchors_flagged = bool(quest_meta.get("surface_anchors"))
    # Operator hold (gr543908): fidelity_restale_cap=0 stops every automatic
    # re-dispatch this pass performs (infra retry, stale-era/off-lane
    # amnesty, stuck-seed repair) — the same gate promote_tiers honours.
    rerun_held = _automatic_rerun_hold(store, quest_id, quest_meta)
    for s in structures:
        handle = handle_registry.try_format("structure", s.id) or f"structure:{s.id}"
        name = (s.title or "").splitlines()[0] if s.title else handle
        try:
            from precis.quest.pourbaix import harvest_pourbaix_candidate

            pourbaix_note = harvest_pourbaix_candidate(store, quest_id, s)
            if pourbaix_note:
                notes.append(pourbaix_note)
                harvested += 1
        except Exception:
            log.exception("harvest_measures: Pourbaix harvest failed for %s", s.id)
        if anchors_flagged:
            try:
                anchors_note = harvest_surface_anchors(
                    store, quest_id, s, quest_meta=quest_meta
                )
                if anchors_note:
                    notes.append(anchors_note)
                    harvested += 1
            except Exception:
                log.exception(
                    "harvest_measures: surface-anchors harvest failed for %s", s.id
                )
        # After the anchors harvest: window measures read the
        # resting_termination_at_point it stamps. Stamps whenever the
        # candidate carries coverage scans — the rubric declaration only
        # decides whether they surface as Pareto axes (gr489165).
        try:
            window_note = stamp_window_measures(
                store, quest_id, s, quest_meta=quest_meta
            )
            if window_note:
                notes.append(window_note)
        except Exception:
            log.exception("harvest_measures: window-measures stamp failed for %s", s.id)
        if "atom_cost" not in (s.meta or {}):
            try:
                scene, _handles = store.structure_load(s.id)
                composition = _candidate_composition(scene, None)
                if composition is not None:
                    cost = _stamp_atom_cost(store, s.id, composition)
                    if cost is not None:
                        _fold_viewport_updates(viewport_updates, {"atom_cost": cost})
            except Exception:
                log.debug(
                    "harvest_measures: atom_cost backfill failed for %s",
                    s.id,
                    exc_info=True,
                )
        upto = int((s.meta or {}).get("quest_harvested_upto", 0) or 0)
        runs = store.structure_runs(s.id)
        # Only energy-bearing runs are measurements. A rung-0 ``clean``/``geo``
        # pass (recorded by EVERY structure put/edit, energy None by design —
        # no calculator) is build-time geometry hygiene; harvesting it logged
        # "no energy, N steps, converged", which the tick model read as an
        # infra fault and built a phantom "measurement-trust gate" around
        # (gr343666).
        fresh = [r for r in runs if _is_energy_run(r) and int(r.get("id", 0)) > upto]
        for r in sorted(fresh, key=lambda r: int(r.get("id", 0))):
            energy = r.get("energy")
            e_s = (
                f"E={energy:g} eV" if isinstance(energy, (int, float)) else "no energy"
            )
            append_entry(
                store,
                quest_id,
                text=(
                    f"relax result for [{handle}] ({name}): {e_s}, "
                    f"{r.get('n_steps')} steps, converged"
                ),
                entry_type="result",
                by=MEASURED_BY,
                cost=float(r.get("n_steps") or 0),
            )
            harvested += 1
        if fresh:
            _mark_harvested(store, s.id, max(int(r.get("id", 0)) for r in fresh))

        # Harvest autocatpath barriers: a completed `autocatpath_explore` job under this
        # candidate carries the rate-limiting barrier; lift it onto the
        # candidate's own meta (where the generalised frontier reads it), link
        # the evaluating pathway into the quest graph, and log a result entry.
        cp_upto = int((s.meta or {}).get("quest_autocatpath_harvested_upto", 0) or 0)
        cp_jobs = _fresh_autocatpath_jobs(store, s.id, cp_upto)
        cp_seen = cp_upto
        # Local running view of the candidate's own meta — updated after each
        # stamp below so tier canonicalization (:func:`_canonicalize_barrier`
        # / :func:`_bump_tier_stamp`) sees THIS harvest call's own prior
        # writes, not just what was on disk when the outer `for s in
        # structures` loop fetched `s` (multiple completed jobs can land in
        # one harvest pass).
        candidate_meta = dict(s.meta or {})
        for job_id, jmeta in cp_jobs:
            measures = _autocatpath_measures_from_job(jmeta)
            if not measures:
                if _job_status(store.tags_for(job_id)) in _JOB_TERMINAL:
                    continue  # ended without measures — nothing to wait for
                # Still running: it and every later job retry next tick, so
                # the bookmark stays below the oldest unresolved job. A
                # max-id bookmark skipped this job for good once a newer
                # sibling landed first (gr695327).
                break
            cp_seen = max(cp_seen, job_id)
            pathway_ref = jmeta.get("pathway_ref")
            pw_meta: dict[str, Any] | None = None
            pw_is_pathway = False
            if isinstance(pathway_ref, int) and not isinstance(pathway_ref, bool):
                # Defensive: an unfetchable / meta-less pathway ref stamps no
                # trust flags at all (treated as unknown by graduate_frontier),
                # rather than crashing the harvest.
                try:
                    pw_refs = store.fetch_refs_by_ids({pathway_ref})
                    pw_ref = pw_refs.get(pathway_ref)
                    pw_meta = pw_ref.meta if pw_ref is not None else None
                    pw_is_pathway = pw_ref is not None and pw_ref.kind == "pathway"
                    if isinstance(pw_meta, dict):
                        quality = _pathway_quality(pw_meta)
                        if "barrier" not in measures:
                            # A barrierless harvest must not reannotate the
                            # canonical barrier with THIS pathway's verdict —
                            # its keys ride with the barrier they describe
                            # (:data:`_BARRIER_SCOPED_QUALITY_KEYS`, gr592573).
                            for k in _BARRIER_SCOPED_QUALITY_KEYS:
                                quality.pop(k, None)
                        measures.update(quality)
                except Exception:
                    pass
            # Guard 2 (absurd magnitude): overrides `_pathway_quality`'s
            # verdict, never the reverse — see `_flag_absurd_barrier`. The
            # bound is the trust view's Thresholds (gr593140): a
            # trust.gate.absurd_barrier_ev ruling moves the ENFORCED
            # ceiling, not just the number the view prints.
            pw_results = pw_meta.get("results") if isinstance(pw_meta, dict) else None
            gate_thresholds = trust_gate.thresholds_from(
                [
                    r
                    for r in (pw_results or {}).get("trust") or []
                    if isinstance(r, dict)
                ],
                pw_meta.get("config") if isinstance(pw_meta, dict) else None,
            )
            absurd = _flag_absurd_barrier(measures, gate_thresholds)
            # Guard 4 (seed independence, gr517804 R6/R7): a neb-tier
            # barrier needs ≥2 distinct same-engine seeds pooled across
            # its ready same-geometry/same-route siblings. Defensive like
            # the twin guard: a lookup failure is a no-op, never a crash.
            seed_blk: str | None = None
            if (
                pw_is_pathway
                and isinstance(pw_meta, dict)
                and isinstance(pathway_ref, int)
                and not isinstance(pathway_ref, bool)
            ):
                try:
                    seed_blk = _flag_few_independent_seeds(
                        store,
                        pw_meta,
                        pathway_ref=pathway_ref,
                        measures=measures,
                    )
                except Exception:
                    log.debug(
                        "harvest_measures: seed-independence check failed for %s",
                        s.id,
                        exc_info=True,
                    )
            # Guard 3 (unrelaxed geometry): a WARNING, not an untrust — the
            # barrier still ranks, but the logbook flags it for scrutiny.
            # "No runs / no converged run" is unknown, not zero-step, so it
            # must never false-positive a legacy candidate.
            latest_relax = _latest_converged_relax_run(runs)
            unrelaxed = (
                _num_measure(measures.get("barrier")) is not None
                and latest_relax is not None
                and latest_relax.get("n_steps") == 0
            )
            if unrelaxed:
                measures["barrier_unrelaxed_geometry"] = True
            # Provenance + precedence (neb-s5 review): every barrier this
            # lane lands names its source and clears the struct_neb
            # provenance, so ``barrier``/``barrier_source``/``neb_*``
            # always describe the SAME value. Trust-first, gated on the
            # quest having neb evidence (neb-s6 note D — autocatpath-only
            # quests keep the old newest-wins behaviour): an untrusted
            # incoming barrier never displaces a stored trusted one — it
            # stashes EVERY derived key under the generic
            # ``_untrusted_value`` suffix / drops its per-run flags, so
            # none of its span/selectivity/verdict data reannotates the
            # kept barrier.
            stashed = False
            if "barrier" in measures:
                has_neb_evidence = (
                    bool(candidate_meta.get("neb_edges"))
                    or candidate_meta.get("barrier_source") == "struct_neb"
                )
                if (
                    candidate_meta.get("barrier_trusted")
                    and not measures.get("barrier_trusted")
                    and has_neb_evidence
                ):
                    _stash_untrusted_autocatpath(measures)
                    stashed = True
                else:
                    measures["barrier_source"] = "autocatpath"
                    measures["neb_run_id"] = None
                    measures["neb_edge_fs_ref_id"] = None
                    # Provenance for the kept barrier (gr592668): the pathway
                    # ref this barrier came from, so a later barrierless
                    # harvest can restamp ``network_basis_by_key["barrier"]``
                    # with ITS basis and the backfill can name the source job.
                    measures["barrier_pathway_ref_id"] = (
                        pathway_ref
                        if isinstance(pathway_ref, int)
                        and not isinstance(pathway_ref, bool)
                        else None
                    )
            tier = _pathway_tier(pw_meta)
            _canonicalize_barrier(candidate_meta, measures, tier)
            # Credit anchor (gr543165): a barrier is credited only
            # through a named anchor — pathway id + gates that passed +
            # the seed set. No anchor → no credit; a reproducible
            # endpoint_agreement second basin is the one creditable
            # fail ("credit the lower basin").
            anchor = None
            if (
                not stashed
                and pw_is_pathway
                and "barrier" in measures
                and isinstance(pw_meta, dict)
                and isinstance(pathway_ref, int)
                and not isinstance(pathway_ref, bool)
            ):
                try:
                    anchor = _barrier_anchor(
                        store,
                        pw_meta,
                        pathway_ref=pathway_ref,
                        tier=tier,
                        candidate_meta=candidate_meta,
                        measures=measures,
                    )
                except Exception:
                    log.debug(
                        "harvest_measures: trust anchor failed for %s",
                        s.id,
                        exc_info=True,
                    )
            if not stashed and pw_is_pathway and "barrier" in measures:
                # The anchor rule binds the pathway lane only (the guard
                # above that computed ``anchor`` in the first place) — a
                # non-pathway-kind barrier job (the pre-gr543165
                # ``_pathway_quality`` warnings lane) never had an anchor
                # to begin with and keeps its own trust verdict. And a
                # barrierless harvest carries no barrier to anchor: it
                # must neither credit one (a different pathway's anchor
                # overwriting) nor refuse one (``anchor:none`` demoting
                # the stored barrier's own verdict) — gr592573.
                measures["barrier_anchor"] = anchor
                if anchor is not None and anchor.get("over"):
                    measures["barrier_trusted"] = True
                    measures["barrier_blocked_by"] = []
                elif measures.get("barrier_trusted") and anchor is None:
                    measures["barrier_trusted"] = False
                    blocked = list(measures.get("barrier_blocked_by") or [])
                    measures["barrier_blocked_by"] = [*blocked, "anchor:none"]
            if not stashed and pw_is_pathway and isinstance(pw_meta, dict):
                _stamp_barrier_assurance(pw_meta, measures)
            # Failure class (gr593138): every fresh untrusted stamp carries
            # its class — mechanical failures re-queue on their own (the arm
            # below), science failures ride the entry after the refused-gate
            # log line to the quest agent. A trusted barrier clears the key;
            # the stashed and barrierless cases never rewrite it (a losing
            # job's class must not reannotate the kept barrier —
            # gr592573's barrier-scoped rule).
            if not stashed and "barrier" in measures:
                measures["barrier_failure_class"] = (
                    _classify_untrusted({**candidate_meta, **measures})
                    if measures.get("barrier_trusted") is False
                    else None
                )
            if not stashed:
                # neb-s7: a stashed losing job earns no ladder rung — its
                # ``meta.tier`` raise would graduate the candidate on an
                # untrusted pathway's evidence.
                _bump_tier_stamp(candidate_meta, measures, tier)
            basis = _network_basis(pw_meta)
            if not stashed:
                if basis is not None:
                    measures["network_basis"] = basis  # latest harvest, display
                    issues = _correction_policy_issues(pw_meta)
                    for issue in issues:
                        log.warning("pathway correction provenance: %s", issue)
                    if issues:
                        measures["correction_policy_issues"] = issues
                    elif candidate_meta.get("correction_policy_issues"):
                        measures["correction_policy_issues"] = None
                    measures["network_basis_by_key"] = _network_basis_by_key(
                        candidate_meta, measures, basis
                    )
                if (
                    "barrier" not in measures
                    and _num_measure(candidate_meta.get("barrier")) is not None
                ):
                    # The kept barrier is a PREVIOUS pathway's — restamp its
                    # basis from the pathway it actually came from
                    # (gr592668), never from this barrierless harvest's, so
                    # engine-staleness demotion sees the kept value's own
                    # provenance. A pre-provenance row stays unstamped here;
                    # ``backfill_network_basis`` and the demotion's
                    # missing-basis rule cover it.
                    kept_basis = _kept_barrier_basis(store, candidate_meta)
                    if kept_basis is not None:
                        by_key = measures.get("network_basis_by_key")
                        if not isinstance(by_key, dict):
                            prior = candidate_meta.get("network_basis_by_key")
                            by_key = dict(prior) if isinstance(prior, dict) else {}
                        by_key["barrier"] = kept_basis
                        measures["network_basis_by_key"] = by_key
            store.stamp_ref_meta(s.id, measures)
            candidate_meta.update(measures)
            _fold_viewport_updates(viewport_updates, measures)
            if isinstance(pathway_ref, int) and not isinstance(pathway_ref, bool):
                _link_pathway(store, s.id, pathway_ref)
                if tier == _TIER_VERIFY:
                    _link_refines(store, s.id, pathway_ref)
            b = measures.get(
                "barrier", measures.get(f"barrier{_UNTRUSTED_VALUE_SUFFIX}")
            )
            b_s = f"barrier={b:g} eV" if isinstance(b, (int, float)) else "measured"
            append_entry(
                store,
                quest_id,
                text=f"autocatpath result for [{handle}] ({name}): {b_s}",
                entry_type="result",
                by=MEASURED_BY,
            )
            # Protocol drift (gr593142): the harvested run's stamped protocol
            # vs the quest's current protocol for the pathway's own tier —
            # one deduped line naming what drifted (engine/seeds/network/
            # model/tolerances). Never breaks the harvest.
            if (
                isinstance(pw_meta, dict)
                and isinstance(pathway_ref, int)
                and not isinstance(pathway_ref, bool)
            ):
                from precis.quest import protocol as _protocol

                _protocol.note_harvest_drift(
                    store,
                    quest_id,
                    subject=f"{handle} pw{pathway_ref}",
                    pw_meta=pw_meta,
                )
            blocked_by = measures.get("barrier_blocked_by")
            if (
                measures.get("barrier_trusted") is False
                and isinstance(blocked_by, list)
                and blocked_by
            ):
                # gr522897: a refused gate must name each failing check,
                # its measured value vs tolerance, and which endpoint —
                # resolve the blocker ids back to the pathway's stored
                # records; a synthetic id (``seeds:…``, ``engine:…``,
                # ``no_route``) passes through verbatim.
                pw_results = (
                    pw_meta.get("results") if isinstance(pw_meta, dict) else None
                )
                pw_recs = (
                    pw_results.get("trust") if isinstance(pw_results, dict) else None
                )
                by_id = {
                    str(r.get("id")): r
                    for r in (pw_recs if isinstance(pw_recs, list) else [])
                    if isinstance(r, dict) and r.get("id") is not None
                }
                named = [
                    (
                        trust_gate.record_line(by_id[str(b)])
                        if str(b) in by_id
                        else str(b)
                    )
                    for b in blocked_by[:3]
                ]
                if len(blocked_by) > 3:
                    named.append(f"+{len(blocked_by) - 3} more")
                append_entry(
                    store,
                    quest_id,
                    text=(
                        f"trust gate refused [{handle}] ({name}): " + "; ".join(named)
                    ),
                    entry_type="result",
                    by=MEASURED_BY,
                )
            # gr593138: a freshly-landed SCIENCE-class untrusted barrier is
            # routed to the quest agent by the unified, deduplicated routing
            # site at the end of this candidate's processing (it reads the
            # stamped class back off the current meta, so a same-pass twin
            # demotion is covered too). Mechanical-class stamps are picked
            # up by the rerun arm below instead of waiting for a human.
            harvested += 1
            if absurd:
                append_entry(
                    store,
                    quest_id,
                    text=(
                        f"nonphysical barrier for [{handle}] ({name}): {b_s} "
                        f"exceeds {gate_thresholds.absurd_ev:g} eV — auto-untrusted"
                    ),
                    entry_type="result",
                    by=MEASURED_BY,
                )
            if unrelaxed:
                append_entry(
                    store,
                    quest_id,
                    text=(
                        f"barrier for [{handle}] ({name}) measured on a geometry "
                        "whose relax converged in 0 steps — likely never actually "
                        "relaxed; verify before trusting the ranking"
                    ),
                    entry_type="result",
                    by=MEASURED_BY,
                )
            if seed_blk:
                from precis.utils.trust_gate import seed_execution_note

                seed_diagnostic = (
                    f" {seed_execution_note(pw_meta)}"
                    if seed_blk.startswith("seeds:")
                    else ""
                )
                if seed_blk == "seeds:unknown":
                    detail = (
                        "seed set unknowable — no record seed fields "
                        "and no declared seeds"
                    )
                elif seed_blk == "engine:stale":
                    detail = (
                        "run minted on an engine older than the fleet "
                        "pin — restale re-measures on current"
                    )
                elif seed_blk == "endpoint:union-disagree":
                    detail = "pooled sibling endpoints disagree across seeds"
                elif seed_blk == "endpoint:union-not-run":
                    detail = (
                        "seeds pooled but no cross-seed endpoint "
                        "evidence — agreement unprovable"
                    )
                else:
                    detail = (
                        "fewer than 2 distinct same-engine seeds across "
                        "the run and its ready siblings"
                    )
                tail = (
                    ""
                    if seed_blk == "engine:stale"
                    else " (rerun with fresh seed numbers)"
                )
                append_entry(
                    store,
                    quest_id,
                    text=(
                        f"seed-independence gate for [{handle}] ({name}): "
                        f"{seed_blk}{seed_diagnostic} — {detail}; auto-untrusted{tail}"
                    ),
                    entry_type="result",
                    by=MEASURED_BY,
                )
            # Guard 1 (symmetry-twin disagreement): the fresh barrier is now
            # on disk (`store.stamp_ref_meta` just above), so a same-crystal
            # twin harvested in an EARLIER pass sees it, and one harvested
            # LATER in this same pass compares against it. Defensive: a
            # lookup failure here must never crash the harvest.
            try:
                _flag_barrier_twin_disagreement(
                    store,
                    quest_id,
                    structures,
                    s,
                    candidate_meta,
                    handle,
                    thresholds=gate_thresholds,
                )
            except Exception:
                log.debug(
                    "harvest_measures: barrier-twin check failed for %s",
                    s.id,
                    exc_info=True,
                )
        if cp_seen > cp_upto:
            store.stamp_ref_meta(s.id, {"quest_autocatpath_harvested_upto": cp_seen})

        # Harvest single-edge NEB barriers (neb-structure-builder slice 4):
        # a succeeded ``struct_neb`` run whose IS is this candidate lands
        # on the per-edge ``meta.neb_edges`` table (keyed by fs_ref_id —
        # separate from the autocatpath barrier keys), then the selection
        # ruling (:func:`_neb_candidate_stamp`) picks the candidate-level
        # barrier off it: max trusted current-engine edge, else a trusted
        # non-neb barrier already there, else the newest untrusted edge
        # flagged. Failed runs are never ruled out — a crashed NEB carries
        # no verdict on the material, same rule as the autocatpath lane.
        neb_upto = int((s.meta or {}).get("quest_neb_harvested_upto", 0) or 0)
        neb_seen = neb_upto
        from precis.structure.neb import neb_engine_token

        neb_engine_now = neb_engine_token()
        neb_seed_min = trust_gate.gate_settings().min_seeds
        neb_edges = {
            str(k): dict(v)
            for k, v in (candidate_meta.get("neb_edges") or {}).items()
            if isinstance(v, dict)
        }
        # Only the edge keys this pass actually writes — the store stamps
        # them by key-level merge, so a concurrent harvest's edges can
        # never be wiped by a stale whole-object snapshot.
        edge_patch: dict[str, Any] = {}
        for run in _fresh_struct_neb_runs(store, s.id, neb_upto):
            run_status = str(run.get("status") or "")
            if run_status not in ("succeeded", "failed"):
                if run.get("live"):
                    break  # still live — it and every later run retry next tick
                # Zombie: the job went terminal (or the job ref is gone)
                # without the write-back — the row's own status lies.
                # Reap it so view='neb' stops listing it, then treat it
                # as terminal: it must not wedge the watermark in front
                # of every later sibling.
                ck = run.get("cache_key")
                if ck is not None:
                    store.struct_neb_reap_dead(str(ck))
                neb_seen = int(run["id"])
                continue
            neb_seen = int(run["id"])
            if run_status != "succeeded":
                continue  # terminal with no barrier — not a candidate verdict
            measures = _struct_neb_measures_from_run(store, run)
            if "barrier" not in measures:
                continue  # succeeded but unpriced — nothing to lift
            neb_thresholds = trust_gate.thresholds_from(
                [r for r in run.get("trust") or [] if isinstance(r, dict)],
                None,
            )
            absurd = _flag_absurd_barrier(measures, neb_thresholds)
            latest_relax = _latest_converged_relax_run(runs)
            unrelaxed = latest_relax is not None and latest_relax.get("n_steps") == 0
            if unrelaxed:
                measures["barrier_unrelaxed_geometry"] = True
            # Per-edge update (the ruling): an untrusted value never
            # replaces a trusted CURRENT-engine one on the same edge; a
            # stale-engine trusted entry is no shield, and neither is a
            # trusted entry outside the current seed floor or magnitude
            # bound. A fresh run can replace either.
            entry = _neb_edge_entry(run, measures)
            edge_key = str(entry["fs_ref_id"])
            prev = neb_edges.get(edge_key)
            prev_engine = prev.get("engine") if prev else None
            prev_live_trusted = bool(
                prev
                and prev.get("trusted")
                and isinstance(prev_engine, str)
                and prev_engine
                and not trust_gate.engine_version_stale(prev_engine, neb_engine_now)
                and _neb_edge_seed_floor_ok(prev, neb_seed_min)
                and _neb_edge_magnitude_ok(prev, neb_thresholds.absurd_ev)
            )
            if not (prev_live_trusted and not entry["trusted"]):
                neb_edges[edge_key] = entry
                edge_patch[edge_key] = entry
            ts_id = run.get("ts_ref_id")
            ts_handle = (
                handle_registry.try_format("structure", int(ts_id))
                if isinstance(ts_id, int) and not isinstance(ts_id, bool)
                else None
            ) or (f"st{ts_id}" if ts_id is not None else "?")
            fs_id = run.get("fs_ref_id")
            fs_handle = (
                handle_registry.try_format("structure", int(fs_id))
                if isinstance(fs_id, int) and not isinstance(fs_id, bool)
                else None
            ) or (f"st{fs_id}" if fs_id is not None else "?")
            b = measures["barrier"]
            trusted_txt = "trusted" if measures["barrier_trusted"] else "untrusted"
            warn_tail = ""
            if not measures["barrier_trusted"]:
                ws = [w for w in (measures.get("warnings") or []) if w]
                if ws:
                    warn_tail = "; untrusted: " + "; ".join(str(w) for w in ws[:3])
            append_entry(
                store,
                quest_id,
                text=(
                    f"struct_neb result for [{handle}] ({name}): "
                    f"barrier={b:g} eV ({trusted_txt}), "
                    f"run {run['id']}, edge [{fs_handle}], TS [{ts_handle}]"
                    f"{warn_tail}"
                ),
                entry_type="result",
                by=MEASURED_BY,
            )
            harvested += 1
            if absurd:
                append_entry(
                    store,
                    quest_id,
                    text=(
                        f"nonphysical barrier for [{handle}] ({name}): "
                        f"barrier={b:g} eV exceeds {neb_thresholds.absurd_ev:g} eV "
                        "— auto-untrusted"
                    ),
                    entry_type="result",
                    by=MEASURED_BY,
                )
            if unrelaxed:
                append_entry(
                    store,
                    quest_id,
                    text=(
                        f"barrier for [{handle}] ({name}) measured on a geometry "
                        "whose relax converged in 0 steps — likely never actually "
                        "relaxed; verify before trusting the ranking"
                    ),
                    entry_type="result",
                    by=MEASURED_BY,
                )
        # Selection re-evaluates on EVERY pass with an edge table
        # (neb-s5 review): the trusted-edge filter keys on the CURRENT
        # engine token, so an engine bump demotes a stored trusted stamp
        # with no new run needed — and a same-pass autocatpath overwrite
        # is re-ruled before the harvest returns. ``_neb_candidate_stamp``
        # is pure (no query), so this is cheap.
        sel = _neb_candidate_stamp(neb_edges, candidate_meta) if neb_edges else None
        sel_dirty = sel is not None and any(
            candidate_meta.get(k) != v for k, v in sel.items()
        )
        if edge_patch or neb_seen > neb_upto or sel_dirty:
            # One atomic write: the edge keys merge per-key and the
            # watermark + selection land with them — a crash can't strand
            # the bookmark ahead of the edges, and a concurrent harvest's
            # merge can't wipe what it never saw.
            store.struct_neb_stamp_harvest(
                s.id,
                edge_patch,
                harvested_upto=neb_seen if neb_seen > neb_upto else None,
                extra=sel,
            )
            candidate_meta["neb_edges"] = neb_edges
            if sel is not None:
                candidate_meta.update(sel)
                _fold_viewport_updates(viewport_updates, sel)
            try:
                _flag_barrier_twin_disagreement(
                    store,
                    quest_id,
                    structures,
                    s,
                    candidate_meta,
                    handle,
                    thresholds=trust_gate.thresholds_from([], None),
                )
            except Exception:
                log.debug(
                    "harvest_measures: barrier-twin check failed for %s",
                    s.id,
                    exc_info=True,
                )

        # Stale-engine rerun (gr518351): an edge whose evidence the
        # engine bump stranded — stored ``trusted`` on an old token,
        # demoted to ``engine:stale`` at write time, or carrying no
        # engine stamp at all (``engine:unknown``, ruling 2026-10-26:
        # it too re-queues once rather than staying untrusted forever)
        # — re-queues on the current engine by itself: the handler mint
        # counts against the quest lane's daily cap and dedupes on the
        # recomputed cache key (a queued rerun collapses, a landed one
        # is a cache hit). A genuinely-failed edge does not re-run —
        # the engine is new, the measurement verdict is not in
        # question. ``hub=None`` keeps the note-only behaviour the
        # rest of this function honours.
        #
        # AT-MOST-ONCE per (edge, engine version): ``meta.neb_edges``
        # carries ``rerun_attempted_engine`` once an attempt settles
        # (any note but a cap refusal — the mint's own row is the
        # authoritative record anyway, ``struct_neb_attempted`` covers
        # attempts minted before the stamp existed or a stamp write
        # that raced). A failed rerun leaves a terminal row under the
        # recomputed key: without this it re-minted every daily pass
        # and burned the whole quest NEB cap forever. The quest cap is
        # checked ONCE, up front — a full lane costs one count query,
        # not a ``struct_neb_get`` + four loads per edge per pass.
        if hub is not None and neb_edges:
            eligible: list[tuple[str, dict[str, Any], str | None, int]] = []
            for edge_key, edge in neb_edges.items():
                if not isinstance(edge, dict):
                    continue
                if edge.get("rerun_attempted_engine") == neb_engine_now:
                    continue  # already attempted on this engine version
                e_engine = edge.get("engine")
                e_engine = e_engine if isinstance(e_engine, str) and e_engine else None
                if e_engine is None:
                    stale_edge = bool(edge.get("trusted"))
                else:
                    stale_edge = trust_gate.engine_version_stale(
                        e_engine, neb_engine_now
                    )
                if not stale_edge:
                    continue
                if not (
                    edge.get("trusted")
                    or edge.get("barrier_seed_blocker") == "engine:stale"
                ):
                    continue
                run_id = edge.get("neb_run_id")
                if not isinstance(run_id, int) or isinstance(run_id, bool):
                    continue
                eligible.append((edge_key, edge, e_engine, run_id))
            if eligible:
                from precis.handlers.structure import (
                    StructureHandler,
                    _neb_quest_daily,
                )

                remaining = _neb_quest_daily() - store.struct_neb_quest_mints_24h(
                    quest_id
                )
                neb_handler = None
                rerun_stamps: dict[str, dict[str, Any]] = {}
                for edge_key, edge, e_engine, run_id in eligible:
                    if remaining <= 0:
                        notes.append(
                            f"{handle}: {len(eligible)} stale neb edge(s) "
                            "await rerun — quest daily NEB cap reached"
                        )
                        break
                    try:
                        run_row = store.struct_neb_get(run_id)
                        if run_row is None:
                            continue
                        if neb_handler is None:
                            neb_handler = StructureHandler(hub=hub)
                        note = neb_handler.enqueue_stale_neb_rerun(
                            run=run_row, quest_ref_id=quest_id
                        )
                    except Exception:
                        log.debug(
                            "harvest_measures: stale neb rerun failed for %s",
                            s.id,
                            exc_info=True,
                        )
                        continue
                    if note.startswith("queued"):
                        remaining -= 1
                        append_entry(
                            store,
                            quest_id,
                            text=(
                                f"neb edge for [{handle}] ({name}) re-queued on "
                                f"the current engine (was minted on "
                                f"{e_engine or 'an unstamped engine'}): {note}"
                            ),
                            entry_type="observation",
                            by=MEASURED_BY,
                        )
                    elif note.startswith("not queued"):
                        notes.append(f"{handle}: neb rerun {note}")
                        if "cap reached" in note:
                            break  # the mint refused on a full lane
                    # Settled attempts stamp the edge: something ran, is
                    # running, or already holds a row under the recomputed
                    # key (``struct_neb_attempted`` enforces at-most-once
                    # for those). A ``not queued`` refusal minted nothing —
                    # transient (a full lane, no eligible node, no
                    # converged ml endpoint on the current version) or
                    # permanent (a retired endpoint) — so the edge stays
                    # eligible rather than locking until the next engine
                    # bump (gr518351 ruling).
                    if not note.startswith("not queued"):
                        edge["rerun_attempted_engine"] = neb_engine_now
                        rerun_stamps[edge_key] = dict(edge)
                if rerun_stamps:
                    store.struct_neb_stamp_harvest(s.id, rerun_stamps)

        # Rule out a candidate whose relax job failed for a genuine physical
        # or input reason (once) — but NOT an infra failure (container/
        # executor died), which carries no verdict on the candidate. An
        # infra failure instead gets retried once (hub given), then gripes
        # on a second occurrence — see the docstring above.
        already_out = any(str(t).startswith("ruled-out:") for t in store.tags_for(s.id))
        relax_job = _latest_relax_job(store, s.id)
        if not already_out and relax_job is not None and relax_job[0] == "failed":
            _status, job_meta = relax_job
            failure_class = job_meta.get("failure_class")
            if failure_class == "infra":
                retries = int((s.meta or {}).get("quest_infra_retries", 0) or 0)
                if hub is None:
                    notes.append(
                        f"infra failure for [{handle}] (retry-eligible, not ruled out)"
                    )
                elif retries < _MAX_INFRA_RETRIES:
                    dispatch_relax(store, s.id, hub=hub, cell=relax_cell)
                    store.stamp_ref_meta(s.id, {"quest_infra_retries": retries + 1})
                    notes.append(
                        f"infra failure for [{handle}] → re-dispatched "
                        f"(retry {retries + 1})"
                    )
                elif retries < _MAX_INFRA_RETRIES + 1:
                    _file_infra_gripe(store, quest_id, handle, job_meta, hub=hub)
                    store.stamp_ref_meta(
                        s.id, {"quest_infra_retries": _MAX_INFRA_RETRIES + 1}
                    )
                    notes.append(f"infra failure persists for [{handle}] → gripe filed")
                else:
                    # Already gripe-filed on a prior harvest — dedup, no re-file.
                    notes.append(
                        f"infra failure persists for [{handle}] (gripe already filed)"
                    )
            else:
                # Either verdict is only as current as the geometry it ran
                # on: dispatch stamps ``params.on_version``
                # (``StructureHandler._dispatch_relax``), so a failure filed
                # on a SUPERSEDED version describes atoms the candidate no
                # longer carries — an edit may have replaced the very
                # element the refusal names (gr811958, td812079 review).
                # Ruling the edited candidate out on it would kill it
                # permanently, so a stale verdict re-dispatches once per
                # version instead: the live geometry earns its own verdict,
                # and a genuine refusal on it then rules out honestly.
                # ``hub=None`` stays note-only, as does the
                # fidelity_restale_cap=0 hold.
                raw_params = job_meta.get("params")
                job_params = raw_params if isinstance(raw_params, dict) else {}
                on_version = job_params.get("on_version")
                current_version = store.structure_version(s.id)
                try:
                    stale = (
                        on_version is not None and int(on_version) != current_version
                    )
                except (TypeError, ValueError):
                    stale = False
                if stale:
                    redispatched = (s.meta or {}).get("quest_relax_stale_dispatch_v")
                    if (
                        hub is not None
                        and not rerun_held
                        and redispatched != current_version
                    ):
                        # Replay only relax options. The old input snapshot,
                        # version and routing fields belong to the failed job.
                        settings = {
                            key: job_params[key]
                            for key in (
                                "fidelity",
                                "model",
                                "steps",
                                "cell",
                                "fmax",
                                "preflight",
                            )
                            if key in job_params
                        }
                        if "fidelity" not in settings:
                            settings.setdefault("cell", relax_cell)
                        result = dispatch_relax(store, s.id, hub=hub, **settings)
                        # Inline/cache results save a new version. Stamp the
                        # handler's version so the old verdict cannot trigger
                        # another edit of that result on the next harvest.
                        if result.on_version is not None:
                            store.stamp_ref_meta(
                                s.id,
                                {"quest_relax_stale_dispatch_v": result.on_version},
                            )
                        notes.append(
                            f"stale relax verdict for [{handle}] "
                            f"(job ran on v{on_version}, live v{current_version}) "
                            f"— not ruled out; {result.note}"
                        )
                    else:
                        notes.append(
                            f"stale relax verdict for [{handle}] "
                            f"(job ran on v{on_version}, live v{current_version}) "
                            "— not ruled out"
                        )
                else:
                    # Two verdict shapes reach this branch (gr811958): a real
                    # ``non-convergence`` (the optimiser ran and lost) and an
                    # ``input`` refusal (the job never reached the optimiser —
                    # an element outside the backend's trained coverage, or a
                    # preparation ``BadInput``). Logging the latter as "failed
                    # to converge" would lie about a run that never happened,
                    # so the dead-end carries the recorded refusal instead.
                    store.add_tag(
                        s.id, Tag.open("ruled-out:relax-failed"), set_by="system"
                    )
                    if failure_class == "input":
                        verdict = (
                            "relax input refused — "
                            f"{job_meta.get('error') or 'no reason recorded'}"
                        )
                    else:
                        verdict = "relax failed to converge"
                    append_entry(
                        store,
                        quest_id,
                        text=f"ruled out [{handle}] ({name}): {verdict}",
                        entry_type="dead-end",
                        by=MEASURED_BY,
                    )
                    ruled_out += 1
                    notes.append(f"ruled-out [{handle}]")

        # Autocatpath (barrier-lane) infra failure — the dossier-owned-by-process mirror of the
        # relax infra branch above, on the *barrier* lane. Unlike relax (where a
        # failed job can be a physical non-convergence verdict → rule out), a
        # failed autocatpath job is ALWAYS a compute/infra failure: the NEB
        # run crashed, which says nothing about the material — so it NEVER rules
        # out. Retry-once-then-gripe on a per-candidate counter; the re-dispatch
        # puts a fresh sim back in flight so the loop *awaits* it instead of
        # reading the crash as a dry tick (the laundering §C names). Skipped for
        # an already-ruled-out candidate (a dead geometry earns no more barrier
        # compute), and — like relax — note-only when ``hub`` is absent (dry
        # preview) or the quest has no reaction config to re-dispatch against.
        #
        # `_latest_autocatpath_job` watches two shapes (legacy explore, current
        # aggregate); `_stuck_seed_failure` is a THIRD, seed-level view for a
        # state neither shape can see — a dead seed with no aggregate minted yet
        # in the candidate's NEWEST tree (see its docstring, qu164903). It goes
        # FIRST so a stuck newer tree (neb->verify promotion) wins over a
        # succeeded aggregate from an older tree; when the newest tree has an
        # aggregate job it returns None and `_latest_autocatpath_job` decides.
        # gr593138 carry-through: when the failed-seed guards below refuse
        # a re-dispatch (same-wall timeout, invalid geometry), the refusal
        # must also suppress this pass's failure-class rerun arm — an older
        # mechanical stamp on the candidate would otherwise re-dispatch the
        # fan-out straight past the hold.
        mechanical_held = False
        cp_ruled_out = any(
            str(t).startswith("ruled-out:") for t in store.tags_for(s.id)
        )
        autocatpath_job = _stuck_seed_failure(store, s.id) or _latest_autocatpath_job(
            store, s.id
        )
        if (
            not cp_ruled_out
            and autocatpath_job is not None
            and autocatpath_job[0] == "failed"
        ):
            _cp_status, cp_job_meta = autocatpath_job
            reaction = _quest_reaction_config(store, quest_id)
            mechanical_failure = _mechanical_job_failure(cp_job_meta)
            # Harvest and twin checks can replace the pass-start verdict.
            fresh_candidate = store.fetch_refs_by_ids({s.id}).get(s.id)
            fresh_meta = (fresh_candidate.meta or {}) if fresh_candidate else {}
            # gr191615 amnesty: nothing has minted an `autocatpath_explore` job
            # since the seed/aggregate fan-out landed (47332ad3) — every candidate
            # now runs `autocatpath_aggregate` (see dispatch_autocatpath). So a
            # *failed* explore job seen here is always from the since-fixed
            # poison-fail era: it spent quest_autocatpath_infra_retries on a
            # defect that no longer exists, which strands the candidate behind an
            # already-exhausted counter for a failure with no current bearing.
            # Re-dispatch bypasses the ladder and resets the counter so the fresh
            # current-path run gets its own full §C retry-once-then-gripe.
            # dispatch_autocatpath is content-addressed per engine token
            # (T_agg/seed content keys), so a repeat tick before the new
            # aggregate lands just collapses onto the same tree rather than
            # double-dispatching; the amnesty stops firing on its own once that
            # aggregate job becomes the latest job under the candidate.
            if (
                hub is not None
                and reaction is not None
                and _science_retry_veto(fresh_meta, handle, notes)
            ):
                mechanical_held = True
            elif cp_job_meta.get("job_type") == "autocatpath_explore":
                if hub is None or reaction is None:
                    notes.append(
                        f"stale-era autocatpath failure for [{handle}] "
                        "(amnesty-eligible, not ruled out)"
                    )
                elif rerun_held:
                    notes.append(
                        f"stale-era autocatpath failure for [{handle}] "
                        "(re-dispatch held: fidelity_restale_cap=0)"
                    )
                else:
                    anote = dispatch_autocatpath(
                        store,
                        s.id,
                        reaction,
                        hub=hub,
                        tier=_retry_tier(store, cp_job_meta),
                        created_by="harvest_measures:amnesty-explore",
                    )
                    if is_no_live_lane(anote):
                        # Nothing minted: keep the counter where it is (the
                        # amnesty reset waits for a dispatch that lands).
                        _note_no_live_lane(notes, "amnesty re-dispatch", anote)
                    elif _dispatch_landed(anote):
                        store.stamp_ref_meta(
                            s.id, {"quest_autocatpath_infra_retries": 0}
                        )
                        notes.append(
                            f"stale-era autocatpath failure for [{handle}] → amnesty "
                            "re-dispatch via seed/aggregate"
                        )
                    else:
                        # Skipped/failed dispatch — same nothing-minted
                        # stand-down, no counter reset (gr521073).
                        _note_no_mint(notes, "amnesty re-dispatch", anote)
            elif cp_job_meta.get("job_type") == "autocatpath_seed":
                # The `_stuck_seed_failure` fallback — its own WINDOWED counter
                # (`quest_seed_infra_retries`), deliberately not
                # `quest_autocatpath_infra_retries` (see
                # `_SEED_INFRA_RETRY_WINDOW_HOURS`'s docstring for why the two
                # must stay independent). Same retry-once-then-gripe SHAPE as
                # the aggregate branch below, windowed instead of monotonic.
                if hub is None or reaction is None:
                    notes.append(
                        f"stuck seed for [{handle}] (retry-eligible, not re-dispatched)"
                    )
                elif rerun_held and not mechanical_failure:
                    # Not an infra/timeout kill (e.g. invalid-geometry): held.
                    # The refusal carries through — the rerun arm must not
                    # re-dispatch the fan-out on an older mechanical stamp.
                    mechanical_held = True
                    notes.append(
                        f"stuck seed for [{handle}] "
                        "(re-dispatch held: fidelity_restale_cap=0)"
                    )
                elif _seed_timeout_held(store, s, handle, cp_job_meta, notes):
                    # Deadline-killed at a wall the retry would not raise: no
                    # dispatch, no gripe, no counter bump (not an infra fault).
                    mechanical_held = True  # the rerun arm must honour it too
                elif _seed_geometry_held(store, s, handle, cp_job_meta, notes):
                    # Candidate geometry rejected: deterministic, same hold.
                    mechanical_held = True  # the rerun arm must honour it too
                elif mechanical_failure:
                    mechanical_held = True  # this branch owns the retry
                    # gr593138: an infra/timeout kill is mechanical — exempt
                    # from the hold, bounded by the mechanical retry cap, GPU-h
                    # budget and cooldown (the same-wall timeout and
                    # invalid-geometry guards above still apply).
                    _mechanical_dispatch(
                        store,
                        quest_id,
                        s,
                        reaction,
                        hub=hub,
                        handle=handle,
                        notes=notes,
                        seeds=None,
                        tier=_retry_tier(store, cp_job_meta),
                        created_by="harvest_measures:mechanical-stuck-seed",
                        what="stuck-seed mechanical retry",
                        rerun_held=rerun_held,
                    )
                else:
                    sk_retries = _seed_infra_retry_count(store, s.id)
                    if sk_retries < _MAX_INFRA_RETRIES:
                        snote = dispatch_autocatpath(
                            store,
                            s.id,
                            reaction,
                            hub=hub,
                            tier=_retry_tier(store, cp_job_meta),
                            created_by="harvest_measures:stuck-seed",
                        )
                        if is_no_live_lane(snote):
                            _note_no_live_lane(notes, "stuck-seed re-dispatch", snote)
                        elif _dispatch_landed(snote):
                            _bump_seed_infra_retry_count(store, s.id)
                            notes.append(
                                f"stuck seed for [{handle}] → re-dispatched "
                                f"(retry {sk_retries + 1})"
                            )
                        else:
                            # A skip/dispatch-failure minted nothing — the
                            # retry was never spent, so the ladder must not
                            # climb toward a gripe on the stale failed job
                            # (gr521073).
                            _note_no_mint(notes, "stuck-seed re-dispatch", snote)
                    elif sk_retries < _MAX_INFRA_RETRIES + 1:
                        _file_infra_gripe(
                            store,
                            quest_id,
                            handle,
                            cp_job_meta,
                            hub=hub,
                            sim_kind="autocatpath-seed",
                        )
                        _bump_seed_infra_retry_count(store, s.id)
                        notes.append(
                            f"stuck seed persists for [{handle}] → gripe filed"
                        )
                    else:
                        # Already gripe-filed within this window — dedup, no
                        # re-file (the counter only bumps on the retry/gripe
                        # rungs above, so it stays put until the window rolls).
                        notes.append(
                            f"stuck seed persists for [{handle}] (gripe already filed)"
                        )
            elif _is_off_lane_reap(cp_job_meta) and hub is not None and reaction:
                # Amnesty (gr497193): the aggregate was reaped for a frozen pin
                # to a node that left the lane (gr496916 signature) — a defect
                # since fixed in dispatch, not a fault of this candidate. Same
                # shape as the explore amnesty above: re-dispatch bypasses the
                # ladder; the counter resets only when a dispatch lands.
                if rerun_held:
                    notes.append(
                        f"off-lane-pin failure for [{handle}] "
                        "(re-dispatch held: fidelity_restale_cap=0)"
                    )
                else:
                    onote = dispatch_autocatpath(
                        store,
                        s.id,
                        reaction,
                        hub=hub,
                        tier=_retry_tier(store, cp_job_meta),
                        created_by="harvest_measures:amnesty-off-lane",
                    )
                    if is_no_live_lane(onote):
                        _note_no_live_lane(notes, "off-lane amnesty re-dispatch", onote)
                    elif _dispatch_landed(onote):
                        store.stamp_ref_meta(
                            s.id, {"quest_autocatpath_infra_retries": 0}
                        )
                        notes.append(
                            f"off-lane-pin failure for [{handle}] → amnesty re-dispatch"
                        )
                    else:
                        _note_no_mint(notes, "off-lane amnesty re-dispatch", onote)
            else:
                cp_retries = int(
                    (s.meta or {}).get("quest_autocatpath_infra_retries", 0) or 0
                )
                if hub is None or reaction is None:
                    notes.append(
                        f"autocatpath infra failure for [{handle}] "
                        "(retry-eligible, not ruled out)"
                    )
                elif rerun_held and not mechanical_failure:
                    # Not an infra/timeout kill (e.g. invalid-geometry): held.
                    # The refusal carries through — the rerun arm must not
                    # re-dispatch the fan-out on an older mechanical stamp.
                    mechanical_held = True
                    notes.append(
                        f"autocatpath infra failure for [{handle}] "
                        "(re-dispatch held: fidelity_restale_cap=0)"
                    )
                elif mechanical_failure:
                    mechanical_held = True  # this branch owns the retry
                    # gr593138: infra/timeout kill → bounded mechanical retry,
                    # exempt from the hold; a same-wall timeout stays held
                    # (and carries through to the rerun arm below).
                    if not _seed_timeout_held(store, s, handle, cp_job_meta, notes):
                        _mechanical_dispatch(
                            store,
                            quest_id,
                            s,
                            reaction,
                            hub=hub,
                            handle=handle,
                            notes=notes,
                            seeds=None,
                            tier=_retry_tier(store, cp_job_meta),
                            created_by="harvest_measures:mechanical-infra",
                            what="autocatpath mechanical retry",
                            rerun_held=rerun_held,
                        )
                elif cp_retries < _MAX_INFRA_RETRIES:
                    cnote = dispatch_autocatpath(
                        store,
                        s.id,
                        reaction,
                        hub=hub,
                        tier=_retry_tier(store, cp_job_meta),
                        created_by="harvest_measures:infra-retry",
                    )
                    if is_no_live_lane(cnote):
                        _note_no_live_lane(notes, "autocatpath retry", cnote)
                    elif _dispatch_landed(cnote):
                        store.stamp_ref_meta(
                            s.id, {"quest_autocatpath_infra_retries": cp_retries + 1}
                        )
                        notes.append(
                            f"autocatpath infra failure for [{handle}] → "
                            f"re-dispatched (retry {cp_retries + 1})"
                        )
                    else:
                        _note_no_mint(notes, "autocatpath retry", cnote)
                elif cp_retries < _MAX_INFRA_RETRIES + 1:
                    _file_infra_gripe(
                        store,
                        quest_id,
                        handle,
                        cp_job_meta,
                        hub=hub,
                        sim_kind="autocatpath",
                    )
                    store.stamp_ref_meta(
                        s.id,
                        {"quest_autocatpath_infra_retries": _MAX_INFRA_RETRIES + 1},
                    )
                    notes.append(
                        f"autocatpath infra failure persists for [{handle}] → gripe filed"
                    )
                else:
                    # Already gripe-filed on a prior harvest — dedup, no re-file.
                    notes.append(
                        f"autocatpath infra failure persists for [{handle}] (gripe already filed)"
                    )

        # Failure-class routing (gr593138): ANY science-class untrusted stamp
        # on the candidate — freshly harvested (the per-job class stamp
        # above), a legacy stamp classified from meta (no stored class key),
        # or the struct_neb selection's — gets one deduplicated logbook entry
        # naming the blocker, routed to the quest agent. Reading the CURRENT
        # stamp (not the pass-start snapshot) catches a twin demotion stamped
        # mid-pass. Mechanical stamps never reach this: the rerun arm below
        # owns them.
        fresh_now = store.fetch_refs_by_ids({s.id}).get(s.id)
        if fresh_now is not None:
            _route_science_failure(
                store,
                quest_id,
                s.id,
                handle,
                name,
                dict(fresh_now.meta or {}),
            )

        # Failure-class recovery (gr593138): a candidate whose untrusted
        # barrier classifies MECHANICAL re-queues on the current engine under
        # retry/cost/cooldown limits — NOT held by fidelity_restale_cap=0
        # (Reto ruling 2026-11-12). Science-class stamps and capped-out
        # mechanical ones park for the quest agent; the arm notes why. A
        # refusal already recorded against this candidate's failed seed (the
        # same-wall timeout / invalid-geometry guards above) carries through:
        # the arm must not dispatch past it.
        if not mechanical_held:
            _mechanical_rerun_arm(
                store,
                quest_id,
                s,
                handle=handle,
                hub=hub,
                rerun_held=rerun_held,
                notes=notes,
            )
    _ratchet_frontier_viewport(store, quest_id, viewport_updates)
    return ComputeStep(
        candidates_created=0,
        sims_dispatched=0,
        results_harvested=harvested,
        ruled_out=ruled_out,
        notes=notes,
    )


def _quest_reaction_config(store: Store, quest_id: int) -> dict[str, Any] | None:
    """The reaction `R` a barrier quest evaluates every candidate against.

    Stored on the quest's ``meta.reaction_config`` (a parsed autocatpath config, e.g.
    ``{substrate: 'NO', target: 'NH3', network: 'ammonia'}`` for NO→NH₃ on Pd).
    Absent → the quest ranks on relax measures only (no barrier lane); present →
    each new candidate also gets a autocatpath evaluation.
    """
    refs = store.fetch_refs_by_ids({quest_id})
    ref = refs.get(quest_id)
    cfg = (ref.meta or {}).get("reaction_config") if ref is not None else None
    return cfg if isinstance(cfg, dict) and cfg else None


def _fidelity_levels_enabled(store: Store, quest_id: int) -> bool:
    """``meta.fidelity_levels`` — human-set at seed time (default ``True`` for
    a quest minted via :func:`precis.quest.catalyst_seed.seed_catalyst_quest`,
    see its own docstring), never written by the tick/LLM loop. Absent (a
    quest predating the ladder, or one seeded with ``fidelity_levels=False``)
    keeps today's straight-to-NEB behaviour: :func:`run_compute_step`
    dispatches a new candidate's first autocatpath run at ``tier="neb"`` and
    :func:`promote_tiers` never fires.
    """
    ref = store.get_ref(kind="quest", id=quest_id)
    return bool((ref.meta or {}).get("fidelity_levels")) if ref is not None else False


def _candidate_struct_ids(store: Store, quest_id: int) -> list[int]:
    """The `structure` candidates serving a quest — the barrier/relax targets.

    A quest's ``serves`` in-links mix candidate structures with linked papers,
    the dossier draft, coordinator todos, memories, etc.; only the structures
    are compute candidates, so both re-dispatch and reset filter to this set
    rather than acting on a paper (which would fail an autocatpath export).
    """
    ids = {
        int(link.src_ref_id)
        for link in store.links_for(quest_id, direction="in", relation="serves")
    }
    refs = store.fetch_refs_by_ids(ids)
    return [i for i in ids if (r := refs.get(i)) is not None and r.kind == "structure"]


#: A backfilled measure must be reproduced by its job's summary to within this
#: (eV / V / dimensionless) — the harvest copies the value, so a real match is
#: exact up to JSON float round-trip.
_BACKFILL_MATCH_TOL = 1e-6


def _stored_barrier_basis(
    store: Store,
    meta: dict[str, Any],
    matches: list[tuple[dict[str, Any], dict[str, Any], int]],
) -> dict[str, Any] | None:
    """The basis of the pathway that SOURCED the candidate's stored barrier —
    :func:`backfill_network_basis`'s barrier resolution (gr592668). The
    harvest-stamped ``meta.barrier_pathway_ref_id`` first — it names the
    source even when no surviving job reproduces the value, and wins over
    a job that does (a value match is a coincidence, not a source); else
    the NEWEST reproducing job (jobs arrive oldest-first and a landed
    barrier overwrites, so the newest match is the one the stored value
    came from). ``None`` when no source resolves."""
    pid = meta.get("barrier_pathway_ref_id")
    if isinstance(pid, int) and not isinstance(pid, bool):
        for _m, basis, p in matches:
            if p == pid:
                return basis
        pw = store.fetch_refs_by_ids({pid}).get(pid)
        return _network_basis(pw.meta if pw is not None else None)
    if matches:
        return matches[-1][1]
    return None


def backfill_network_basis(
    store: Store, quest_id: int, *, apply: bool = False
) -> dict[str, Any]:
    """Stamp ``network_basis_by_key`` on a quest's pre-stamp candidates, by
    value match (Reto, review-queue ``catalysis-selectivity-14``).

    For each candidate and each :data:`_NETWORK_BASIS_KEYS` measure it
    carries with no stamp yet, every completed autocatpath job under it
    (:func:`_fresh_autocatpath_jobs` from 0) is read through the harvest's
    own mapping (:func:`_autocatpath_measures_from_job`). The key is stamped
    with the job's pathway basis (:func:`_network_basis`) only when the
    jobs reproducing the stored value (within :data:`_BACKFILL_MATCH_TOL`)
    all name ONE network. No reproducing job → ``no_match``; reproducing
    jobs on two networks → ``ambiguous``; both stay unstamped (legacy: never
    demoted). Never by tier: a pruned neb run emits no margin, so a neb-tier
    candidate can still carry a parked screening margin.

    ``barrier`` is the one exception (gr592668): its source is recorded —
    the harvest's ``meta.barrier_pathway_ref_id`` names the pathway the
    stored barrier came from and wins over the value match (a job that
    reproduces the value on another network did not source it); without
    provenance the newest reproducing job's basis is stamped
    (:func:`_stored_barrier_basis`), so a legacy barrier doesn't ride
    un-demoted against a newer pin. A ``struct_neb`` barrier is never
    stamped at all — it came from no pathway (:func:`_neb_candidate_stamp`
    strips the foreign pathway basis on purpose; restoring one would let
    :func:`precis.quest.frontier.apply_network_demotion` demote direct-NEB
    evidence on a network it was never measured on).

    ``apply=False`` (the default) is a dry run: counts only, nothing written.
    Idempotent: a stamped key is skipped on the next run.
    """
    from precis.quest.frontier import same_network_basis

    counts: dict[str, Any] = {
        "candidates": 0,
        "candidates_with_unstamped": 0,
        "keys_unstamped": 0,
        "stamped": 0,
        "no_match": 0,
        "ambiguous": 0,
        "candidates_written": 0,
        "stamped_by_key": {},
    }
    sids = _candidate_struct_ids(store, quest_id)
    refs = store.fetch_refs_by_ids(set(sids))
    for sid in sorted(sids):
        ref = refs.get(sid)
        if ref is None:
            continue
        counts["candidates"] += 1
        meta = dict(ref.meta or {})
        prior = meta.get("network_basis_by_key")
        by_key: dict[str, Any] = dict(prior) if isinstance(prior, dict) else {}
        # A struct_neb barrier came from no pathway — the neb lane's own
        # engine token governs its staleness and ``_neb_candidate_stamp``
        # strips ``network_basis_by_key["barrier"]`` on purpose. Backfilling
        # one would restore a foreign pathway basis and let the demotion
        # fire on direct-NEB evidence.
        neb_barrier = (
            meta.get("barrier_source") == "struct_neb"
            or meta.get("barrier_fidelity") == "struct_neb"
        )
        todo = [
            k
            for k in _NETWORK_BASIS_KEYS
            if k not in by_key
            and _num_measure(meta.get(k)) is not None
            and not (k == "barrier" and neb_barrier)
        ]
        if not todo:
            continue
        counts["candidates_with_unstamped"] += 1
        counts["keys_unstamped"] += len(todo)

        jobs: list[tuple[dict[str, Any], dict[str, Any], int]] = []
        for _job_id, jmeta in _fresh_autocatpath_jobs(store, sid, 0):
            measures = _autocatpath_measures_from_job(jmeta)
            pid = jmeta.get("pathway_ref")
            if not measures or not isinstance(pid, int) or isinstance(pid, bool):
                continue
            pw = store.fetch_refs_by_ids({pid}).get(pid)
            basis = _network_basis(pw.meta if pw is not None else None)
            if basis is not None:
                jobs.append((measures, basis, pid))

        new: dict[str, Any] = {}
        for k in todo:
            value = float(meta[k])
            matches: list[tuple[dict[str, Any], dict[str, Any], int]] = []
            bases: list[dict[str, Any]] = []
            for measures, basis, pid in jobs:
                v = _num_measure(measures.get(k))
                if v is None or abs(v - value) > _BACKFILL_MATCH_TOL:
                    continue
                matches.append((measures, basis, pid))
                if not any(same_network_basis(basis, b) for b in bases):
                    bases.append(basis)
            pick: dict[str, Any] | None = None
            if k == "barrier":
                # The barrier's source is recorded (gr592668): the
                # harvest-stamped ``barrier_pathway_ref_id`` names it even
                # when the value match names a single different network —
                # a job that reproduces the VALUE did not source the
                # stored barrier.
                pick = _stored_barrier_basis(store, meta, matches)
            if pick is None and len(bases) == 1:
                pick = bases[0]
            if pick is None:
                counts["ambiguous" if bases else "no_match"] += 1
            else:
                new[k] = pick
                counts["stamped"] += 1
                counts["stamped_by_key"][k] = counts["stamped_by_key"].get(k, 0) + 1
        if new and apply:
            store.stamp_ref_meta(sid, {"network_basis_by_key": {**by_key, **new}})
            counts["candidates_written"] += 1
    return counts


#: The barrier-verdict keys :func:`restamp_barrier_trust` recomputes from
#: the ref that sourced the stored barrier (gr592669): the four the gripe
#: names (``barrier_trusted``/``barrier_blocked_by``/``barrier_anchor``/
#: ``network_basis_by_key["barrier"]`` — the basis handled separately, it
#: lives in a nested map) plus every other barrier-scoped verdict key the
#: same harvest order could overwrite with a foreign pathway's evidence
#: (gr592573), so the restamped row is self-consistent, not half-fixed.
#: A key a lane's recompute legitimately produces no value for is
#: normalised to an explicit null — never left carrying a stale foreign
#: stamp — with one exception: ``barrier_anchor`` is DELETED on a lane
#: that never mints one (a job-kind source predates the anchor era), since
#: an explicit null on the autocatpath lane reads as a refused credit to
#: ``frontier._candidate_from_structure``.
_RESTAMP_BARRIER_KEYS: tuple[str, ...] = (
    "barrier_trusted",
    "barrier_blocked_by",
    "barrier_anchor",
    "barrier_assurance",
    "barrier_assurance_reasons",
    "barrier_seed_blocker",
    "barrier_independent_seeds",
    "barrier_neb_failed",
    "barrier_desorbed",
    "barrier_wrong_site",
    "barrier_marginal_count",
    "barrier_low_confidence",
    "barrier_trust_note",
    "barrier_failure_class",
    "barrier_absurd",
)


def _barrier_stamp_source(
    store: Store, sid: int, meta: dict[str, Any], *, conn: Connection | None = None
) -> tuple[int, dict[str, Any], str] | None:
    """Resolve a stamped source or infer it from harvested legacy results.

    The watermark bounds jobs harvest processed. The barrier's own fidelity
    identifies its tier even if a later barrierless job advanced the ladder.
    Trust-first harvest can stash a processed result, so an equal-valued
    stash or competing sources on a candidate with NEB evidence are ambiguous.
    """
    pid = meta.get("barrier_pathway_ref_id")
    if "barrier_pathway_ref_id" in meta:
        if type(pid) is not int:
            return None
        ref = store.fetch_refs_by_ids({pid}, conn=conn).get(pid)
        if ref is None or ref.kind not in {"pathway", "job"}:
            return None
        return pid, dict(ref.meta or {}), ref.kind

    stored = _num_measure(meta.get("barrier"))
    upto = meta.get("quest_autocatpath_harvested_upto")
    tier = meta.get("barrier_fidelity")
    if (
        stored is None
        or type(upto) is not int
        or upto <= 0
        or tier not in (_TIER_NEB, _TIER_VERIFY)
    ):
        return None
    stashed = _num_measure(meta.get(f"barrier{_UNTRUSTED_VALUE_SUFFIX}"))
    if stashed is not None and abs(stashed - stored) <= _BACKFILL_MATCH_TOL:
        return None
    trust_first = bool(meta.get("neb_edges")) or stashed is not None
    pick: tuple[int, dict[str, Any], str] | None = None
    for job_id, jmeta in reversed(_fresh_autocatpath_jobs(store, sid, 0, conn=conn)):
        if job_id > upto:
            continue
        value = _num_measure(_autocatpath_measures_from_job(jmeta).get("barrier"))
        if value is None:
            continue
        pref = jmeta.get("pathway_ref")
        ref = (
            store.fetch_refs_by_ids({pref}, conn=conn).get(pref)
            if type(pref) is int
            else None
        )
        if ref is None or ref.kind not in {"pathway", "job"}:
            return None
        pw_meta = dict(ref.meta or {})
        if _pathway_tier(pw_meta) != tier:
            continue
        if abs(value - stored) > _BACKFILL_MATCH_TOL:
            if trust_first:
                continue
            return None
        if not trust_first:
            return ref.id, pw_meta, ref.kind
        if pick is not None and pick[0] != ref.id:
            return None
        pick = ref.id, pw_meta, ref.kind
    return pick


def _recorded_neb_edge(meta: dict[str, Any]) -> dict[str, Any] | None:
    """The ``meta.neb_edges`` entry that SOURCED the stored barrier —
    the slot the stored stamp itself names (``neb_run_id`` +
    ``neb_edge_fs_ref_id``) reproducing the stored value within
    :data:`_BACKFILL_MATCH_TOL`. Exactly one match resolves; a
    superseded slot (a newer run rewrote the edge) or an ambiguous
    value match resolves none — re-SELECTING across the whole table
    would restamp the stored value with a different edge's verdict and
    anchor, the same evidence/value split the repair exists to remove.
    """
    edges = meta.get("neb_edges")
    if not isinstance(edges, dict):
        return None
    stored = _num_measure(meta.get("barrier"))
    if stored is None:
        return None
    run_id = meta.get("neb_run_id")
    fs_id = meta.get("neb_edge_fs_ref_id")
    matches: list[dict[str, Any]] = []
    for entry in edges.values():
        if not isinstance(entry, dict):
            continue
        if run_id is not None and entry.get("neb_run_id") != run_id:
            continue
        if fs_id is not None and entry.get("fs_ref_id") != fs_id:
            continue
        v = _num_measure(entry.get("barrier"))
        if v is None or abs(v - stored) > _BACKFILL_MATCH_TOL:
            continue
        matches.append(entry)
    return matches[0] if len(matches) == 1 else None


def _restamped_barrier_stamp(
    store: Store, sid: int, meta: dict[str, Any], *, conn: Connection | None = None
) -> tuple[dict[str, Any], dict[str, Any] | None, str] | None:
    """Recompute the stored barrier's verdict from its OWN source —
    ``(top-level stamp, network_basis_by_key["barrier"] or None to drop,
    lane)``. ``None`` when no source resolves.

    The pathway lane replays the harvest's barrier-scoped verdict path
    over the source pathway's meta — :func:`_pathway_quality`, the
    absurd-magnitude guard, the seed-independence gate, the credit-anchor
    rule and the assurance tier, in the harvest's order — so the
    restamped verdict is exactly what the source's own harvest produces
    today, not the foreign evidence a later barrierless harvest stamped
    over it (gr592573/gr592669). The ``struct_neb`` lane replays the
    RECORDED source edge (:func:`_recorded_neb_edge`) through the
    selection's own verdict shape — never a re-selection across the
    table — and drops the pathway basis, as the selection does.

    Two inputs must come from CLEAN barrier evidence, not the stored
    meta's possibly-foreign verdict keys (td763343): the credit anchor
    and the failure class read ``meta`` merged into the fresh
    ``measures``, and a key the fresh evidence never reproduces (a
    stored ``barrier_absurd``/``barrier_desorbed`` from another
    pathway's barrier) would otherwise veto a valid anchor or name a
    science class the source never earned — then the same apply clears
    the stale key and a second run flips the verdict again. The replay
    therefore strips every recomputed key off the candidate meta first;
    ``barrier_twin_disagreement`` survives — its sticky verdict is
    supposed to bind the recompute.
    """
    clean = {k: v for k, v in meta.items() if k not in _RESTAMP_BARRIER_KEYS}
    neb_lane = (
        meta.get("barrier_source") == "struct_neb"
        or meta.get("barrier_fidelity") == "struct_neb"
    )
    if neb_lane:
        edge = _recorded_neb_edge(meta)
        if edge is None:
            return None
        stamp = _neb_candidate_stamp({str(edge.get("fs_ref_id")): edge}, meta)
        if stamp is None:
            return None
        out = {k: stamp.get(k) for k in _RESTAMP_BARRIER_KEYS}
        out["warnings"] = stamp.get("warnings")
        return out, None, "struct_neb"
    src = _barrier_stamp_source(store, sid, meta, conn=conn)
    if src is None:
        return None
    pathway_ref, pw_meta, kind = src
    pw_is_pathway = kind == "pathway"
    lane = "pathway" if pw_is_pathway else "job"
    stored = _num_measure(meta.get("barrier"))
    measures: dict[str, Any] = {}
    if stored is not None:
        measures["barrier"] = stored
    try:
        measures.update(_pathway_quality(pw_meta))
    except Exception:
        return None
    _flag_absurd_barrier(
        measures,
        trust_gate.thresholds_from(
            [
                r
                for r in (pw_meta.get("results") or {}).get("trust") or []
                if isinstance(r, dict)
            ],
            pw_meta.get("config"),
        ),
    )
    if pw_is_pathway:
        # Mirror the harvest: the seed gate, the anchor rule and the
        # assurance tier run on the pathway lane only — a job-kind
        # ``pathway_ref`` (the pre-anchor warnings lane) carries no trust
        # records to gate on and keeps its own ``_pathway_quality``
        # verdict.
        try:
            _flag_few_independent_seeds(
                store, pw_meta, pathway_ref=pathway_ref, measures=measures, conn=conn
            )
        except Exception:
            pass
        anchor = None
        try:
            anchor = _barrier_anchor(
                store,
                pw_meta,
                pathway_ref=pathway_ref,
                tier=_pathway_tier(pw_meta),
                candidate_meta=clean,
                measures=measures,
                conn=conn,
            )
        except Exception:
            pass
        measures["barrier_anchor"] = anchor
        if anchor is not None and anchor.get("over"):
            measures["barrier_trusted"] = True
            measures["barrier_blocked_by"] = []
        elif measures.get("barrier_trusted") and anchor is None:
            measures["barrier_trusted"] = False
            blocked = list(measures.get("barrier_blocked_by") or [])
            measures["barrier_blocked_by"] = [*blocked, "anchor:none"]
        try:
            _stamp_barrier_assurance(pw_meta, measures)
        except Exception:
            pass
    if meta.get("barrier_twin_disagreement"):
        # The twin guard's verdict is sticky (neb-s6): two same-crystal
        # candidates whose barriers disagree keep BOTH untrusted — a
        # re-evaluated clean stamp must not lift it. Demote BEFORE the
        # class is stamped so the flag and the class stay consistent.
        measures["barrier_trusted"] = False
        measures["barrier_assurance"] = "FAIL"
        measures["barrier_assurance_reasons"] = ["twin disagreement"]
    measures["barrier_failure_class"] = (
        _classify_untrusted({**clean, **measures})
        if measures.get("barrier_trusted") is False
        else None
    )
    out = {k: measures.get(k) for k in _RESTAMP_BARRIER_KEYS}
    if not pw_is_pathway:
        # A job-lane barrier never had a credit anchor — the key must be
        # ABSENT (the pre-anchor row shape), not null: an explicit null on
        # this lane reads as a refused credit to the frontier's demotion.
        out.pop("barrier_anchor")
    return out, _network_basis(pw_meta), lane


def _restamp_diff(
    meta: dict[str, Any],
    stamp: dict[str, Any],
    basis: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[str], bool, dict[str, tuple[Any, Any]]] | None:
    """The patch a recomputed ``stamp``+``basis`` implies over ``meta`` —
    ``(top-level updates, key deletes, basis_changed, before→after
    changes)`` — or ``None`` when nothing differs.

    ``meta.get(k) != v`` treats an absent key and an explicit null alike
    — they read identically everywhere except ``barrier_anchor``
    (frontier demotes only a PRESENT null), and a null anchor only ever
    accompanies an already-untrusted verdict, so a missing key needs no
    stamp.
    """
    updates = {k: v for k, v in stamp.items() if meta.get(k) != v}
    deletes = [k for k in ("barrier_anchor",) if k in meta and k not in stamp]
    prior_map = meta.get("network_basis_by_key")
    prior_basis = prior_map.get("barrier") if isinstance(prior_map, dict) else None
    basis_changed = prior_basis != basis
    if not updates and not deletes and not basis_changed:
        return None
    changes: dict[str, tuple[Any, Any]] = {
        k: (meta.get(k), v) for k, v in updates.items()
    }
    for k in deletes:
        changes[k] = (meta.get(k), "<deleted>")
    if basis_changed:
        changes["network_basis_by_key['barrier']"] = (prior_basis, basis)
    return updates, deletes, basis_changed, changes


def _apply_barrier_restamp(
    store: Store,
    quest_id: int,
    sid: int,
    *,
    handle: str,
    name: str,
) -> dict[str, Any]:
    """One structure's repair, committed with its audit entry (td763343).

    Everything a single repair touches lands in ONE transaction: the
    candidate row is read ``FOR UPDATE``, the recompute and the
    keep/repair decision run off that LOCKED meta (never the unlocked
    snapshot the scan took — a barrier a concurrent harvest just landed
    is replayed on ITS OWN source, never stamped with verdicts computed
    for its predecessor), the meta patch + ``barrier_anchor`` delete +
    the logbook ``result`` entry commit together, so a failed audit
    append rolls the repair back and a retry still finds the diff. The
    quest row is locked first (quest→structure order — every other
    writer takes a structure lock for a single statement and never
    reaches for the quest row, so no lock cycle); it serializes the
    entry's ``ord`` against other restamp invocations, and the
    ``chunks(ref_id, ord)`` unique key backstops it against writers
    that take no lock — a collision rolls the repair back, loudly.
    ``{"status": "changed"|"unchanged"|"no_source"|"gone", ...}``.
    """
    out: dict[str, Any] = {}
    with store.tx() as conn:
        conn.execute(
            "SELECT ref_id FROM refs WHERE ref_id = %s FOR UPDATE", (quest_id,)
        ).fetchone()
        row = conn.execute(
            "SELECT meta FROM refs WHERE ref_id = %s AND retired_at IS NULL FOR UPDATE",
            (sid,),
        ).fetchone()
        if row is None:
            return {"status": "gone"}
        meta = dict(row[0] or {})
        if _num_measure(meta.get("barrier")) is None:
            return {"status": "no_source"}
        recomputed = _restamped_barrier_stamp(store, sid, meta, conn=conn)
        if recomputed is None:
            return {"status": "no_source"}
        stamp, basis, lane = recomputed
        diff = _restamp_diff(meta, stamp, basis)
        if diff is None:
            return {"status": "unchanged"}
        updates, deletes, basis_changed, changes = diff
        store.stamp_ref_meta_entries(
            sid,
            updates,
            map_key="network_basis_by_key",
            set_entries={"barrier": basis} if basis is not None else {},
            drop_entries=() if basis is not None else ("barrier",),
            conn=conn,
        )
        if deletes:
            store.clear_ref_meta_keys(
                sid, deletes, source="restamp-barrier-trust", conn=conn
            )
        detail = "; ".join(
            f"{k}: {_restamp_fmt(old)} -> {_restamp_fmt(new)}"
            for k, (old, new) in changes.items()
        )
        text = f"barrier trust restamp for [{handle}] ({name}) ({lane} lane): {detail}"
        entry_meta = {"chunk_kind": LOG_KIND, "entry_type": "result", "by": MEASURED_BY}
        pos = len(store.chunks.list_chunks_for_ref(quest_id, conn=conn))
        store.chunks.insert_chunks(
            quest_id,
            [ChunkInsert(ord=pos, text=text, meta=entry_meta)],
            conn=conn,
        )
        out = {
            "status": "changed",
            "flipped": meta.get("barrier_trusted") != stamp.get("barrier_trusted"),
            "diff": {
                "sid": sid,
                "handle": handle,
                "lane": lane,
                "changes": changes,
            },
            "log_pos": pos,
            "log_text": text,
        }
    # Citation extraction mirrors append_entry's post-commit pass —
    # best-effort per mention, never part of the repair's transaction.
    link_entry_structures(store, quest_id, out["log_pos"], out["log_text"])
    return out


def restamp_barrier_trust(
    store: Store, quest_id: int, *, apply: bool = False
) -> dict[str, Any]:
    """Re-evaluate stored barrier trust stamps against their own sources
    (gr592669, S3).

    Rows stamped before the gr592573 fix carry a barrier-scoped verdict a
    LATER barrierless harvest computed off a different pathway — the
    stored ``barrier`` value is still the source's, but
    ``barrier_trusted``/``barrier_blocked_by``/``barrier_anchor``/
    ``network_basis_by_key["barrier"]`` describe foreign evidence and the
    code fix alone can't correct them. For every candidate structure of
    the quest holding a stored barrier, this resolves the ref the barrier
    came from (:func:`_barrier_stamp_source`: ``barrier_pathway_ref_id``
    provenance, else a matching harvested job of the recorded tier; a
    ``struct_neb`` barrier replays its recorded ``neb_edges`` slot),
    replays that source's own verdict path
    (:func:`_restamped_barrier_stamp`), and restamps the barrier-scoped
    keys that differ — explicit nulls where the source produces no
    stamp, a key delete for ``barrier_anchor`` on the anchorless job
    lane, ``network_basis_by_key["barrier"]`` under a row lock. A
    ``barrier_twin_disagreement`` flag keeps its sticky untrusted
    verdict.

    ``apply=False`` (the default) is a dry run: counts and a per-structure
    before/after ``diffs`` list, nothing written. With ``apply=True``
    every changed structure's patch, anchor delete and logbook ``result``
    entry (each flipped key's before→after) commit in ONE transaction
    (:func:`_apply_barrier_restamp`), and a summary entry closes the
    pass. Idempotent: a second run finds no diffs.
    """
    from precis.utils import handle_registry

    counts: dict[str, Any] = {
        "candidates": 0,
        "with_barrier": 0,
        "no_source": 0,
        "unchanged": 0,
        "changed": 0,
        "flips": 0,
        "written": 0,
        "diffs": [],
    }
    sids = _candidate_struct_ids(store, quest_id)
    refs = store.fetch_refs_by_ids(set(sids))
    for sid in sorted(sids):
        ref = refs.get(sid)
        if ref is None:
            continue
        counts["candidates"] += 1
        meta = dict(ref.meta or {})
        if (
            _num_measure(meta.get("barrier")) is None
            and "barrier_trusted" not in meta
            and meta.get("barrier_source") is None
            and "barrier_anchor" not in meta
        ):
            continue
        counts["with_barrier"] += 1
        handle = handle_registry.try_format("structure", sid) or f"st{sid}"
        name = (ref.title or "").splitlines()[0] if ref.title else handle
        if apply:
            outcome = _apply_barrier_restamp(
                store, quest_id, sid, handle=handle, name=name
            )
            status = outcome["status"]
            if status == "gone":
                continue
            if status == "no_source":
                counts["no_source"] += 1
                continue
            if status == "unchanged":
                counts["unchanged"] += 1
                continue
            counts["changed"] += 1
            counts["flips"] += int(bool(outcome["flipped"]))
            counts["written"] += 1
            counts["diffs"].append(outcome["diff"])
            continue
        if _num_measure(meta.get("barrier")) is None:
            # Verdict stamps with no barrier value have no source to
            # resolve — nothing to replay against.
            counts["no_source"] += 1
            continue
        recomputed = _restamped_barrier_stamp(store, sid, meta)
        if recomputed is None:
            counts["no_source"] += 1
            continue
        stamp, basis, lane = recomputed
        diff = _restamp_diff(meta, stamp, basis)
        if diff is None:
            counts["unchanged"] += 1
            continue
        _updates, _deletes, _basis_changed, changes = diff
        counts["changed"] += 1
        if meta.get("barrier_trusted") != stamp.get("barrier_trusted"):
            counts["flips"] += 1
        counts["diffs"].append(
            {
                "sid": sid,
                "handle": handle,
                "lane": lane,
                "changes": changes,
            }
        )
    if apply and counts["changed"]:
        append_entry(
            store,
            quest_id,
            text=(
                f"barrier trust restamp (gr592669): {counts['with_barrier']} "
                f"candidates with a stored barrier, {counts['no_source']} "
                f"with no resolvable source, {counts['changed']} restamped, "
                f"{counts['flips']} verdict flips"
            ),
            entry_type="result",
            by=MEASURED_BY,
        )
    return counts


def _restamp_fmt(v: Any) -> str:
    """One logbook cell of a before/after diff — repr, capped so a wide
    anchor dict can't flood the entry."""
    s = repr(v)
    return s if len(s) <= 120 else s[:117] + "..."


def redispatch_candidates(
    store: Store,
    quest_id: int,
    *,
    hub: Any | None = None,
    include_ruled_out: bool = False,
    dry_run: bool = False,
    only: Sequence[int] | None = None,
    node: str | None = None,
    spread: bool = False,
) -> str:
    """Re-dispatch a autocatpath barrier eval for every candidate of a quest.

    The maintenance action behind P0: after an engine deploy bumps
    :func:`_autocatpath_engine_token`, each candidate's idem key changes, so this
    mints *fresh* ``autocatpath_explore`` jobs on the deployed engine instead of
    deduping onto stale ones. Idempotent per engine token — with an unchanged
    token every call collapses onto the in-flight/completed job, so re-running is
    safe. Ruled-out candidates are skipped by default (a dead geometry earns no
    more compute); pass ``include_ruled_out=True`` to also re-evaluate candidates
    whose rule-out was decided on now-suspect stale barriers.

    Each candidate re-runs at its own highest completed rung
    (:func:`_redispatch_tier`), not a blanket ``neb``. The note counts
    candidates per rung so the spend is visible; ``dry_run=True`` returns
    that count without dispatching (before dedup — a candidate whose
    content key is unchanged would collapse onto its existing job).

    ``only`` restricts the re-run to those structure ids (a batch walked down
    a ranking). An id that is not a candidate of the quest refuses the whole
    call by name rather than being dropped; a dry run then also lists each
    ``st<id> → rung`` it would mint.

    ``node`` pins every newly minted seed to that node; ``spread`` instead
    gives each to the least-loaded live node (queued plus running gpu jobs,
    ties by name; :func:`_gpu_node_load`). Both refuse a retired-lane node,
    never together, and the ack names the per-node counts (gr496506).
    """
    if node and spread:
        return "redispatch refused: --node and --spread are alternatives, pass one"
    reaction = _quest_reaction_config(store, quest_id)
    if reaction is None:
        return f"redispatch skipped: quest {quest_id} has no reaction_config"
    sids = _candidate_struct_ids(store, quest_id)
    if only is not None:
        missing = sorted(set(only) - set(sids))
        if missing:
            return (
                f"redispatch refused: not candidates of quest {quest_id}: "
                + ", ".join(f"st{m}" for m in missing)
            )
        sids = list(dict.fromkeys(only))  # the caller's ranking order
    refs = store.fetch_refs_by_ids(set(sids))
    plan: list[tuple[int, str]] = []
    ruled_out: list[int] = []
    for sid in sids:
        if not include_ruled_out and any(
            str(t).startswith("ruled-out:") for t in store.tags_for(sid)
        ):
            ruled_out.append(sid)
            continue
        plan.append((sid, _redispatch_tier(store, quest_id, refs.get(sid))))
    skipped = (
        "; skipped (ruled out): " + ", ".join(f"st{s}" for s in ruled_out)
        if only is not None and ruled_out
        else ""
    )

    def _per_rung(tiers: list[str]) -> str:
        counts = {t: tiers.count(t) for t in _TIERS if t in tiers}
        return ", ".join(f"{t} {c}" for t, c in counts.items()) or "none"

    live: list[str] = []
    if plan:
        # Refuse up front (also on a dry run) when no live node could take a
        # seed, rather than minting jobs the sweeper fails (gr495691).
        env_nodes = [
            n.strip()
            for n in (os.environ.get(_AUTOCATPATH_ROUTE_NODE_ENV) or "").split(",")
            if n.strip()
        ]
        slots = store.all_resource_slots()
        route = env_nodes or sorted(
            {s.host for s in slots if s.resource == "gpu" and s.capacity > 0}
        )
        if node:
            known = sorted({s.host for s in slots})
            if known and node not in known:
                return (
                    f"redispatch refused: --node {node} is not a known host; "
                    f"next: one of {', '.join(known)}"
                )
            route = [node]
        if route:
            live, refusal = _live_route_nodes(store, route)
            if refusal:
                return f"redispatch refused: {refusal}"
    route_nodes = [node] if node else None
    load: dict[str, int] | None = None
    if spread and plan:
        load = _gpu_node_load(store, live)
        route_nodes = live
        before = ", ".join(f"{n} {c}" for n, c in sorted(load.items()))
        spread_note = f"; spread over live nodes by load [{before}]"
    else:
        spread_note = ""
    if dry_run:
        head = (
            f"would re-dispatch {len(plan)} candidate(s): "
            f"{_per_rung([t for _, t in plan])}{skipped}{spread_note}"
        )
        if only is None:
            return head
        return "\n".join([head, *(f"  st{sid} → {tier}" for sid, tier in plan)])
    hub = hub or _hub_for(store)
    dispatched: list[str] = []
    minted_by_node: dict[str, int] = {}
    for sid, tier in plan:
        note = dispatch_autocatpath(
            store,
            sid,
            reaction,
            hub=hub,
            tier=tier,
            minted_by_node=minted_by_node,
            route_nodes=route_nodes,
            load=load,
            created_by="redispatch_candidates",
        )
        if note.startswith("autocatpath["):
            dispatched.append(tier)
    # "autocatpath[" also prefixes "dispatched K seed(s) (0 new)", so the
    # candidate count above says nothing about what was minted (gr496163).
    new_seeds = sum(minted_by_node.values())
    if new_seeds:
        per_node = ", ".join(f"{n} {c}" for n, c in sorted(minted_by_node.items()))
        minted = f"{new_seeds} new seed(s) minted [{per_node}]"
    else:
        minted = "WARNING 0 new seeds minted (every seed already live or done)"
    return (
        f"re-dispatched {len(dispatched)} candidate(s), {minted}, on the "
        f"deployed engine ({_per_rung(dispatched)}){skipped}{spread_note}"
    )


def _computing_pathways(store: Store, structure_ref_id: int) -> list[int]:
    """Ref ids of this candidate's ``meta.status='computing'`` `pathway` refs
    (any tier), oldest first — the in-flight set :func:`request_rerun`'s
    no-duplicate bound walks."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ref_id FROM refs WHERE kind = 'pathway' AND retired_at IS NULL "
            "AND meta->>'candidate_ref' = %s AND meta->>'status' = 'computing' "
            "ORDER BY ref_id",
            (str(structure_ref_id),),
        ).fetchall()
    return [int(r[0]) for r in rows]


def _rerun_count(store: Store, structure_ref_id: int, tier: str) -> int:
    """How many deliberate reruns already minted for this (candidate, tier) —
    the ordinal that makes the next rerun nonce unique per replay."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM refs WHERE kind = 'pathway' AND retired_at IS NULL "
            "AND meta->>'candidate_ref' = %s AND meta->>'tier' = %s "
            "AND meta ? 'rerun_of'",
            (str(structure_ref_id), tier),
        ).fetchone()
    return int(row[0]) if row else 0


def _live_computing_pathway(store: Store, structure_ref_id: int) -> int | None:
    """The ref id of a ``computing`` pathway whose job tree is still live
    (``in_flight``/``partial`` — see :func:`precis.quest.loop._pathway_job_tree_state`),
    or ``None`` when nothing is mid-evaluation. A computing stub whose tree is
    terminal/dead (``failed``/``wrongful_kill``) or absent (``unknown``) does not
    hold the lane — the loop's reconciler stamps those independently, so a rerun
    requested over one is not stacking duplicate spend.

    The loop import is lazy: ``quest.loop`` imports this module at top level,
    so a module-level import would be circular.
    """
    from precis.quest.loop import _pathway_job_tree_state

    for pid in _computing_pathways(store, structure_ref_id):
        if _pathway_job_tree_state(store, pid).state in ("in_flight", "partial"):
            return pid
    return None


#: Upper bound on a rerun's explicit ``seeds`` list (gr508948): each seed
#: is a full network evaluation (one ``autocatpath_seed`` job per
#: ``(model, seed)`` cell), so a deliberate multi-seed rerun stays bounded
#: like ``reruns`` itself is (``MAX_RERUNS_PER_TICK``). A bigger seed set is
#: a quest-config change, not a rerun.
_RERUN_MAX_SEEDS = 8


def _validate_rerun_seeds(seeds: Any) -> list[int]:
    """The dispatch-time seed list for :func:`request_rerun`: a non-empty
    list of distinct non-negative ints, at most ``_RERUN_MAX_SEEDS`` of
    them. Anything else raises ``BadInput`` — ``apply_reruns`` catches it as
    a refused entry, the handler surfaces it verbatim."""
    if not isinstance(seeds, (list, tuple)) or not seeds:
        raise BadInput(
            f"seeds must be a non-empty list of ints, got {seeds!r}",
            next="pass e.g. seeds=[3, 4] — each seeds one full network evaluation",
        )
    out: list[int] = []
    for s in seeds:
        if isinstance(s, bool) or not isinstance(s, int) or s < 0:
            raise BadInput(
                f"seeds entries must be non-negative ints, got {s!r}",
                next="pass e.g. seeds=[3, 4]",
            )
        if s not in out:
            out.append(s)
    if len(out) > _RERUN_MAX_SEEDS:
        raise BadInput(
            f"seeds lists at most {_RERUN_MAX_SEEDS} seeds, got {len(out)} — "
            "a bigger seed set is a quest reaction_config change, not a rerun",
            next="pick the most informative seeds; the list order is preserved",
        )
    return out


def request_rerun(
    store: Store,
    structure_ref_id: int,
    *,
    hub: Any | None = None,
    tier: str | None = None,
    seeds: Sequence[int] | None = None,
    by: str = "agent",
) -> str:
    """Request a deliberate rerun of a candidate's autocatpath evaluation.

    The agent/tick-facing door behind ``put(kind='structure', id=N,
    mode='rerun')`` and the tick payload's ``reruns`` field (gr499904):
    re-dispatch the candidate's barrier sim UNCHANGED — same reaction config,
    same exported slab, current engine — so a credited pass can be
    re-measured on demand instead of waiting for an opportunistic automatic
    re-score (qu164903's trust flips were only ever caught by those).

    Unlike a content-key re-dispatch, the mint is salted with an explicit
    ``rerun_nonce`` (``rerun:<sid>:<tier>:<n>`` — n = reruns already minted
    for that pair), so it lands a FRESH pathway + seed/aggregate job tree
    instead of deduping onto the earlier result. The new pathway carries
    ``meta.rerun_of`` + a ``derived-from`` link naming the prior pathway at
    that tier, and the prior is NOT stamped superseded — a rerun re-measures
    for comparison; until it lands, the earlier result still ranks.

    Bounded: refuses while the candidate has ANY live evaluation in flight
    (``_live_computing_pathway``) — one queued rerun at a time, and no
    stacking a replay on an automatic eval that is mid-flight; refuses when
    the structure serves no quest, when the quest's compute lane is off
    (``meta.compute_lane='off'``, the same switch ``_quest_compute_enabled``
    gates the tick loop's dispatches on), and when the quest declares no
    ``meta.reaction_config`` (no autocatpath lane exists to re-run).
    ``tier`` overrides the rung — default the candidate's own highest
    completed rung (:func:`_redispatch_tier`), i.e. the rung whose result a
    rerun reproduces. ``seeds`` (gr508948) overrides the config's
    ``search.seeds`` at dispatch time — multi-seed-on-demand: name exactly
    the seed set this evaluation runs (validated by
    :func:`_validate_rerun_seeds`), e.g. ``[3, 4]`` for a fresh
    endpoint-agreement comparison instead of replaying the pinned list.

    Raises (mcp-authoring contract — the handler surfaces these verbatim):
    ``NotFound`` on an unknown/foreign-structure id; ``BadInput`` with
    ``next=`` on every refusal. Returns the dispatch's own ack plus the
    comparison target on success, and appends an ``observation`` logbook
    entry so the next tick sees the request in context.
    """
    refs = store.fetch_refs_by_ids({structure_ref_id})
    ref = refs.get(structure_ref_id)
    if ref is None or ref.kind != "structure" or ref.slug is None:
        raise NotFound(
            f"structure {structure_ref_id} not found",
            next='search {"t": "structure", "q": "..."} to find a candidate',
        )
    quest_id = _serving_quest_id(store, structure_ref_id)
    if quest_id is None:
        raise BadInput(
            f"{ref.slug} is not a quest compute candidate (nothing serves-linked) "
            "— only a quest candidate carries an autocatpath sim to rerun",
            next=f"{render_verb('get', 'structure', id=str(ref.slug))} to inspect it",
        )
    qref = store.get_ref(kind="quest", id=quest_id)
    if qref is not None and str((qref.meta or {}).get("compute_lane") or "") == "off":
        raise BadInput(
            f"quest qu{quest_id}'s compute lane is off (meta.compute_lane='off')",
            next=f"{render_verb('edit', 'quest', id=quest_id, meta={'compute_lane': 'on'})} "
            "re-arms it — the rerun stays refused while off",
        )
    reaction = _quest_reaction_config(store, quest_id)
    if reaction is None:
        raise BadInput(
            f"quest qu{quest_id} declares no reaction_config — there is no "
            "autocatpath lane to re-run",
            next=f"{render_verb('get', 'quest', id=quest_id)} to see the quest's lanes",
        )
    if tier is not None and tier not in _TIERS:
        raise BadInput(
            f"unknown tier {tier!r}",
            options=list(_TIERS),
            next="omit tier= to rerun at the candidate's highest completed rung",
        )
    rung = tier or _redispatch_tier(store, quest_id, ref)
    seed_list = _validate_rerun_seeds(seeds) if seeds is not None else None
    live = _live_computing_pathway(store, structure_ref_id)
    if live is not None:
        from precis.utils import handle_registry

        handle = handle_registry.try_format("pathway", live) or f"pw{live}"
        raise BadInput(
            f"{ref.slug} already has an evaluation in flight ({handle}, "
            "still computing) — a rerun now would be a duplicate",
            next=f"retry the same call once it lands; watch "
            f"{render_verb('get', 'pathway', id=live)}",
        )
    prior = _find_tier_pathway(store, structure_ref_id, rung)
    nonce = f"rerun:{structure_ref_id}:{rung}:{_rerun_count(store, structure_ref_id, rung) + 1}"
    note = dispatch_autocatpath(
        store,
        structure_ref_id,
        reaction,
        hub=hub,
        tier=rung,
        rerun_nonce=nonce,
        rerun_of=prior,
        seeds=seed_list,
        created_by=f"request_rerun by={by}",
    )
    if not note.startswith("autocatpath["):
        # dispatch's own refusal/skip vocabulary (suspended lane, no live
        # route, every seed held, preflight dead-end, export failure) —
        # surface it as a refusal, not a success-looking ack.
        raise BadInput(
            f"rerun not queued for {ref.slug}: {note}",
            next="fix what the message names, then retry the same call",
        )
    prior_note = f"rerun-of pw{prior}" if prior is not None else "no prior result"
    seeds_note = f"; seeds={seed_list}" if seed_list is not None else ""
    ack = f"{note}; {prior_note}{seeds_note} [{nonce}]"
    try:
        append_entry(
            store,
            quest_id,
            text=f"rerun requested: {ref.slug} at {rung} — {ack}"[:400],
            entry_type="observation",
            by=by,
        )
    except Exception:
        log.warning(
            "request_rerun: logbook note failed for %s", ref.slug, exc_info=True
        )
    return ack


def apply_reruns(
    store: Store,
    quest_id: int,
    entries: Any,
    *,
    hub: Any | None = None,
    cap: int = 2,
    by: str = "agent",
) -> int:
    """Execute a tick payload's ``reruns`` entries — the model's channel for
    deliberately re-running one named candidate's sim (gr499904; the same
    door as ``put(kind='structure', id=N, mode='rerun')``).

    Each entry is ``{"structure": "<st<id> or slug>", "why": ...,
    "seeds": [<ints>] (optional)}``; entries past ``cap`` (the prompt's
    ``rerun_cap``), malformed entries, and per-candidate refusals (unknown
    id, in-flight eval, lane off, invalid seeds) each land as an
    ``observation`` logbook note the next tick reads — a dropped or refused
    rerun is never silent, and a bad entry never fails the tick. While the
    quest sits under ``meta.fidelity_restale_cap=0`` the whole payload is
    held the same way (:func:`_automatic_rerun_hold` — this channel is
    automatic; a deliberate rerun goes through ``request_rerun`` directly).
    Returns the number of reruns actually queued.
    """
    if not isinstance(entries, list):
        return 0
    from precis.errors import PrecisError
    from precis.utils.slug_ref import resolve_live_slug_ref

    queued = 0
    refused: list[str] = []
    if _automatic_rerun_hold(store, quest_id):
        # The tick channel is automatic — the quest's fidelity_restale_cap=0
        # hold (gr543908) drops every entry this tick; a deliberate rerun
        # still goes through ``request_rerun`` directly.
        refused.append(
            f"{len(entries)} rerun entr(ies) held — quest "
            "fidelity_restale_cap=0 (automatic re-runs held)"
        )
        entries = []
    for e in entries[:cap]:
        if not isinstance(e, dict):
            refused.append("malformed entry (not an object)")
            continue
        ident = str(e.get("structure") or "").strip()
        if not ident:
            refused.append("entry has no usable `structure`")
            continue
        try:
            ref = resolve_live_slug_ref(store, kind="structure", id=ident)
            request_rerun(store, int(ref.id), hub=hub, seeds=e.get("seeds"), by=by)
            queued += 1
        except PrecisError as exc:
            # exc.headline carries the message + next=/options= hint.
            refused.append(f"{ident}: {exc}")
        except Exception:
            log.exception(
                "apply_reruns: rerun raised for quest %s entry %r", quest_id, ident
            )
            refused.append(f"{ident}: internal error (see worker log)")
    extra = len(entries) - cap
    if extra > 0:
        refused.append(f"{extra} entr(ies) over the per-tick cap of {cap}")
    for note in refused:
        try:
            append_entry(
                store,
                quest_id,
                text=f"rerun refused: {note}"[:400],
                entry_type="observation",
                by=by,
            )
        except Exception:
            log.warning(
                "apply_reruns: logbook note failed for quest %s",
                quest_id,
                exc_info=True,
            )
    return queued


def apply_neb(
    store: Store,
    quest_id: int,
    entries: Any,
    *,
    hub: Any | None = None,
    cap: int = 1,
    by: str = "agent",
) -> int:
    """Execute a tick payload's ``neb`` entries — the model's channel for
    queueing one CI-NEB edge between two named endpoint designs (gr573265;
    the same gated mint ``put(kind='structure', mode='neb')`` exposes,
    adapted for a caller with no requester todo: each mint attributes
    straight to this quest's rolling-24h lane via
    :meth:`precis.handlers.structure.StructureHandler.queue_neb_edge`).

    Each entry is ``{"is": "<st<id> or slug — the relaxed initial-state
    candidate>", "fs": "<st<id> or slug — its label-matched final state,
    usually a derive_from clone>", "why": ...}``. The IS must be a live
    candidate of THIS quest — a barrier minted on a non-serving structure
    would harvest nowhere (:func:`harvest_measures` only lifts edges whose
    IS ``serves`` the quest). Entries past ``cap``, malformed entries and
    per-edge refusals (unknown handle, a failed pair gate, the quest's
    daily NEB cap) land as ``observation`` logbook notes the next tick
    reads — never silent, never a tick failure. The whole payload is held
    while the quest's compute lane is off (``meta.compute_lane='off'``,
    the same switch :func:`request_rerun` honours). Returns the number of
    entries whose edge queued — a collapse onto an in-flight or cached
    twin counts too (the measurement exists either way).
    """
    if not isinstance(entries, list):
        return 0
    from precis.errors import PrecisError
    from precis.handlers.structure import StructureHandler
    from precis.utils.slug_ref import resolve_live_slug_ref

    queued = 0
    refused: list[str] = []
    landed: list[str] = []
    qref = store.get_ref(kind="quest", id=quest_id)
    if str((getattr(qref, "meta", None) or {}).get("compute_lane") or "") == "off":
        refused.append(f"{len(entries)} neb entr(ies) held — quest compute_lane='off'")
        entries = []
    for e in entries[:cap]:
        if not isinstance(e, dict):
            refused.append("malformed entry (not an object)")
            continue
        is_ident = str(e.get("is") or "").strip()
        fs_ident = str(e.get("fs") or e.get("final") or "").strip()
        why = str(e.get("why") or "").strip()
        if not is_ident or not fs_ident:
            refused.append("entry needs both `is` and `fs`")
            continue
        is_ref = _resolve_parent_structure(store, quest_id, is_ident)
        if is_ref is None:
            refused.append(
                f"{is_ident}: the IS does not resolve to a live candidate "
                "of this quest — a barrier minted on it would harvest "
                "nowhere"
            )
            continue
        try:
            fs_ref = resolve_live_slug_ref(store, kind="structure", id=fs_ident)
        except PrecisError as exc:
            refused.append(f"{fs_ident}: {exc}")
            continue
        try:
            resp = StructureHandler(hub=hub or _hub_for(store)).queue_neb_edge(
                is_id=is_ref.id, fs_id=fs_ref.id, quest_ref_id=quest_id
            )
            queued += 1
            head = str(resp.body).splitlines()[0].lstrip("# ").strip()
            landed.append(f"neb queued: {head}" + (f" — {why}" if why else ""))
        except PrecisError as exc:
            # exc.headline carries the pair-gate/next= hint verbatim.
            refused.append(f"{is_ident} → {fs_ident}: {exc}")
        except Exception:
            log.exception(
                "apply_neb: mint raised for quest %s edge %r → %r",
                quest_id,
                is_ident,
                fs_ident,
            )
            refused.append(f"{is_ident} → {fs_ident}: internal error (see worker log)")
    extra = len(entries) - cap
    if extra > 0:
        refused.append(f"{extra} entr(ies) over the per-tick cap of {cap}")
    for text in landed:
        try:
            append_entry(
                store, quest_id, text=text[:400], entry_type="observation", by=by
            )
        except Exception:
            log.warning(
                "apply_neb: logbook note failed for quest %s", quest_id, exc_info=True
            )
    for note in refused:
        try:
            append_entry(
                store,
                quest_id,
                text=f"neb refused: {note}"[:400],
                entry_type="observation",
                by=by,
            )
        except Exception:
            log.warning(
                "apply_neb: logbook note failed for quest %s",
                quest_id,
                exc_info=True,
            )
    return queued


def _promotion_sort_key(store: Store, quest_id: int, c: Any) -> float:
    """Best-first sort key for a promotion candidate: the quest's declared
    composite objective when configured, else its primary rubric objective —
    the same ranking :func:`precis.quest.frontier.leaderboard` sorts each
    band by. Missing/unmeasured sinks to the bottom (``float('inf')``), same
    convention as ``leaderboard``'s own ``_sort_key``.
    """
    from precis.quest.frontier import _objectives_for, _rubric_composite_for

    composite = _rubric_composite_for(store, quest_id)
    if composite is not None:
        v = c.measures.get(composite["key"])
        return v if isinstance(v, (int, float)) else float("inf")
    objs = _objectives_for(store, quest_id)
    if not objs:
        return float("inf")
    key, sense = objs[0]
    v = c.measures.get(key)
    if v is None:
        return float("inf")
    return v if sense == "min" else -v


def _merged_frontier_ids(fr: Any) -> set[int]:
    """The confirmed frontier plus the provisional candidates on the
    provisional frontier (:func:`precis.quest.frontier._provisional_split`):
    a candidate whose margin was demoted as stale sits in the provisional
    band, and must not lose its frontier standing for that alone."""
    return {c.ref_id for c in fr.frontier} | {
        pc.candidate.ref_id for pc in fr.provisional if pc.on_frontier
    }


def _restale_scope(fr: Any, band_n: int, sort_key: Callable[[Any], float]) -> set[int]:
    """Candidates the restale pass may re-dispatch: the merged frontier
    (:func:`_merged_frontier_ids`) plus the best ``band_n`` of the rest of
    the provisional band, best-first on ``sort_key``."""
    scope = _merged_frontier_ids(fr)
    band = sorted(
        (pc.candidate for pc in fr.provisional if pc.candidate.ref_id not in scope),
        key=sort_key,
    )
    return scope | {c.ref_id for c in band[: max(band_n, 0)]}


def _automatic_rerun_hold(
    store: Store, quest_id: int, qmeta: dict[str, Any] | None = None
) -> bool:
    """``meta.fidelity_restale_cap`` resolved to 0 — the operator hold on
    EVERY automatic pathway re-mint on the quest (gr543908): the promote and
    restale passes (:func:`promote_tiers`), the harvest retry/amnesty
    re-dispatches (:func:`harvest_measures`), the loop reconciler's
    wrongful-kill re-dispatch
    (:func:`precis.quest.loop._reconcile_orphaned_pathways`) and the tick
    payload's ``reruns`` entries (:func:`apply_reruns`). A NEW candidate's
    first dispatch and the deliberate doors — ``request_rerun``,
    ``redispatch_candidates``, a manual ``put(kind='pathway')`` — are not
    automatic re-runs; the hold does not reach them. Neither does it reach
    the failure-class mechanical reruns (gr593138 ruling 2026-11-12):
    untrusted barriers that classify mechanical requeue on the pinned engine
    under their own retry/cost caps — see ``harvest_measures``'s
    mechanical-rerun arm."""
    if qmeta is None:
        qref = store.get_ref(kind="quest", id=quest_id)
        qmeta = qref.meta or {} if qref is not None else {}
    return int(qmeta.get("fidelity_restale_cap", _DEFAULT_TIER_RESTALE) or 0) <= 0


def promote_tiers(
    store: Store, quest_id: int, *, hub: Any | None = None, by: str = "agent"
) -> list[str]:
    """Code-driven tier-ladder promotion — mints the NEXT rung's dispatch for
    whichever candidates earned it. Never an LLM decision (no proposal, no
    prompt): purely a function of the harvested measures + human-set caps.

    A no-op unless the quest opted into the ladder (``meta.fidelity_levels``,
    see :func:`_fidelity_levels_enabled`) and declares a reaction
    (``meta.reaction_config``), and a no-op whole-cloth while
    ``meta.fidelity_restale_cap`` is 0 — the operator hold on every
    automatic re-mint (:func:`_automatic_rerun_hold`, gr543908), not just
    the restale pass's. Two independent promotions, each a fresh
    :func:`dispatch_autocatpath` call at the next tier — content-addressed
    (the tier folds into the config, hence the idem key), so a promotion
    call that lands on an already-in-flight candidate just collapses onto
    the same job/pathway rather than duplicating it:

    * **screening → neb** — up to ``meta.fidelity_promote_neb`` (default
      :data:`_DEFAULT_TIER_PROMOTE_NEB`) live, non-ruled-out candidates
      whose highest completed run is ``screening`` (``structure.meta.tier``)
      and that have no neb-tier pathway dispatched yet
      (:func:`_find_tier_pathway`), ranked best-first
      (:func:`_promotion_sort_key`) on the screening tier's thermodynamic
      measures (U_L_abs / span / …). Ranked on MERGED measures
      (:func:`precis.quest.frontier._merge_provisional_measures`): a
      screened candidate's demoted (older-network) selectivity margin still
      orders it, which is like-with-like because screening-tier candidates
      share one network basis among themselves — otherwise every demoted
      candidate would sort last on an absent measure and the promotion would
      stall into arbitrary order. A candidate with no rankable measure at
      all still sorts last.
    * **neb → verify** — up to ``meta.fidelity_promote_verify`` (default
      :data:`_DEFAULT_TIER_PROMOTE_VERIFY`) live, non-ruled-out candidates
      whose highest completed run is ``neb`` with a trusted barrier
      (``barrier_trusted is True`` + a ``barrier`` measure — the neb tier is
      the only source of a trusted `barrier` before a verify run lands, since
      screening emits none) and no verify-tier pathway dispatched yet.
      Merged-frontier members (:func:`_merged_frontier_ids`: the confirmed
      frontier plus the provisional frontier) go first, then the rest, each
      group ranked best-first on MERGED measures. A neb candidate whose
      margin was demoted as stale (an older network) is ranked by that
      stale margin, not sunk to the bottom: the verify run re-measures it on
      the current network anyway, so the stale value only picks the order,
      and without it the expensive tier would go to whichever candidates
      were re-measured first after a catpath bump. Eligibility is deliberately NOT restricted to
      the frontier: when a rubric axis only the verify tier can measure
      (``P_side`` — pruned competitor barriers / single-seed estimates leave
      selectivity unavailable at neb) keeps every candidate unevaluated, a
      frontier-only rule promotes nobody and the ladder deadlocks (qu164903:
      0 converged points, 0 verify runs, 2026-09-16). A trusted barrier is
      the evidence that the candidate is worth the authoritative pass.

    * **restale** (third pass) — measures taken on an older reaction
      network than the quest's current one are demoted out of every
      ranking here and in the frontier
      (:func:`precis.quest.frontier.apply_network_demotion`); up to
      ``meta.fidelity_restale_cap`` (default :data:`_DEFAULT_TIER_RESTALE`)
      such live, non-ruled-out candidates (a COUNT per pass, not a
      time-windowed rate — gr649534, so cap=1 is not "one a day" on a
      faster cadence), best-first over their MERGED
      (stale-included) measures, are re-dispatched at their own tier so the
      stale keys re-measure on the current network. The "current" basis is
      the PINNED engine's (:func:`_pinned_network_basis` — the dist pin /
      env override) when a version resolves, else the observed-newest
      across candidates (gr510764): a candidate whose keys sit on an older
      engine is stale even when NO candidate has landed on the pinned one
      yet, and a mixed-basis candidate (some keys older than its own latest
      pathway) re-dispatches rather than keeping the older keys parked.
      Only candidates that can change a decision are in scope
      (:func:`_restale_scope`): the merged frontier plus the best
      ``meta.fidelity_restale_band`` (default
      :data:`_DEFAULT_TIER_RESTALE_BAND`) of the provisional band. The rest
      stay provisional with the "older reaction network" reason, so a bump
      does not re-run every live neb candidate. Skipped
      when that tier builds another template than the current basis (a
      screening candidate stays on ``parked``; its margin waits for neb), when
      a pathway at that tier is already computing, or when it already carries
      the current basis. The dispatch content key folds the engine token
      (:func:`_autocatpath_engine_token` — the precis ``autocatpath`` pin /
      env override), the summary rev, the tier-overlaid config and the slab,
      NOT the engine version a worker actually ran: a candidate whose
      re-dispatch mints no new pathway (same key) is logged and skipped
      without spending a cap slot, so the pass never loops on it. A
      candidate whose current-basis run emitted no margin (a pruned neb run)
      keeps its old margin and stays provisional for good: that pathway
      already carries the current basis, so it is skipped. That is by
      design, not a stuck candidate.

    Returns one short note per promotion dispatched; never raises (a
    promotion bug must not cost an already-successful harvest/graduation
    result — the caller, :func:`run_compute_step`, also wraps this in its
    own try/except).
    """
    notes: list[str] = []
    try:
        if not _fidelity_levels_enabled(store, quest_id):
            return notes
        reaction = _quest_reaction_config(store, quest_id)
        if reaction is None:
            return notes
        qref = store.get_ref(kind="quest", id=quest_id)
        qmeta = qref.meta or {} if qref is not None else {}
        cap_neb = int(qmeta.get("fidelity_promote_neb", _DEFAULT_TIER_PROMOTE_NEB) or 0)
        cap_verify = int(
            qmeta.get("fidelity_promote_verify", _DEFAULT_TIER_PROMOTE_VERIFY) or 0
        )
        cap_restale = int(qmeta.get("fidelity_restale_cap", _DEFAULT_TIER_RESTALE) or 0)
        if cap_restale <= 0:
            # Operator hold (gr543908): fidelity_restale_cap=0 stops every
            # automatic re-mint this pass performs — the two promote passes
            # mint new evaluations on existing candidates too, not just
            # restale re-dispatches.
            return notes
        hub = hub or _hub_for(store)

        from precis.quest.frontier import (
            _candidate_from_structure,
            _merge_provisional_measures,
            apply_network_demotion,
            current_network_basis,
            quest_frontier,
            same_network_basis,
        )
        from precis.quest.gaps import _live_servers

        structures = [
            s for s in _live_servers(store, quest_id) if s.kind == "structure"
        ]
        # One current basis per pass: the PINNED engine's when a version
        # resolves (a stamp on any other version is stale, whether or not a
        # current-network measure exists yet — gr510764), else the
        # observed-newest over ALL live structures, so the ranking below is
        # like-with-like (same demotion quest_frontier applies).
        current_basis = _pinned_network_basis(store, quest_id) or current_network_basis(
            [_candidate_from_structure(store, s) for s in structures]
        )

        promoted_ids: set[int] = set()  # dispatched by the two passes above

        def _ranked_candidate(s: Any) -> Any:
            c = _candidate_from_structure(store, s)
            apply_network_demotion([c], current_basis)
            return c

        def _merged_key(c: Any) -> float:
            # Rank on MERGED measures (stale/untrusted values backfilled), so
            # a demoted margin still orders its candidate instead of sinking
            # it to ``inf`` and leaving the order to whoever was re-measured
            # first.
            merged, _ = _merge_provisional_measures(c)
            return _promotion_sort_key(store, quest_id, replace(c, measures=merged))

        # screening → neb
        if cap_neb > 0:
            eligible = []
            for s in structures:
                if (s.meta or {}).get("tier") != _TIER_SCREENING:
                    continue
                if any(str(t).startswith("ruled-out:") for t in store.tags_for(s.id)):
                    continue
                if _find_tier_pathway(store, s.id, _TIER_NEB) is not None:
                    continue
                eligible.append(_ranked_candidate(s))
            # Screening-tier candidates share one network basis among
            # themselves, so their merged margins order them like-with-like.
            eligible.sort(key=_merged_key)
            for c in eligible[:cap_neb]:
                note = dispatch_autocatpath(
                    store,
                    c.ref_id,
                    reaction,
                    hub=hub,
                    tier=_TIER_NEB,
                    created_by="promote_tiers:screening→neb",
                )
                if is_no_live_lane(note):
                    _note_no_live_lane(notes, "screening→neb promotion", note)
                    break  # every candidate would refuse the same way
                promoted_ids.add(c.ref_id)
                notes.append(f"promoted [{c.handle}] screening→neb: {note}")

        # neb → verify (trusted-barrier neb-tier candidates; frontier first)
        if cap_verify > 0:
            frontier_ids = _merged_frontier_ids(quest_frontier(store, quest_id))
            eligible_v = []
            for s in structures:
                smeta = s.meta or {}
                # ``tier`` = highest completed rung (:func:`_bump_tier_stamp`);
                # ``barrier_fidelity`` is the pre-ladder stamp a neb-era
                # candidate may carry alone.
                if (smeta.get("tier") or smeta.get("barrier_fidelity")) != _TIER_NEB:
                    continue
                if any(str(t).startswith("ruled-out:") for t in store.tags_for(s.id)):
                    continue
                c = _ranked_candidate(s)
                if c.flags.get("barrier_trusted") is not True:
                    continue
                if c.measures.get("barrier") is None:
                    continue
                if _find_tier_pathway(store, c.ref_id, _TIER_VERIFY) is not None:
                    continue
                eligible_v.append(c)
            eligible_v.sort(
                key=lambda c: (0 if c.ref_id in frontier_ids else 1, _merged_key(c))
            )
            for c in eligible_v[:cap_verify]:
                note = dispatch_autocatpath(
                    store,
                    c.ref_id,
                    reaction,
                    hub=hub,
                    tier=_TIER_VERIFY,
                    created_by="promote_tiers:neb→verify",
                )
                if is_no_live_lane(note):
                    _note_no_live_lane(notes, "neb→verify promotion", note)
                    break
                promoted_ids.add(c.ref_id)
                notes.append(f"promoted [{c.handle}] neb→verify: {note}")

        # restale: re-dispatch candidates measured on an older network
        if cap_restale > 0 and current_basis is not None:
            band_n = int(
                qmeta.get("fidelity_restale_band", _DEFAULT_TIER_RESTALE_BAND) or 0
            )
            restale_scope = _restale_scope(
                quest_frontier(store, quest_id), band_n, _merged_key
            )
            stale = []
            for s in structures:
                if s.id in promoted_ids or s.id not in restale_scope:
                    continue
                if any(str(t).startswith("ruled-out:") for t in store.tags_for(s.id)):
                    continue
                c = _ranked_candidate(s)
                tier = c.flags.get("tier")
                if not c.flags.get("network_stale") or tier not in _TIERS:
                    continue
                if _resolved_template(
                    _apply_tier_config(reaction, str(tier))
                ) != current_basis.get("template"):
                    # This tier builds another template (screening = parked
                    # by design): a re-dispatch cannot land on the current
                    # network, it would only collapse onto the same job.
                    continue
                pw = _tier_pathway_meta(store, c.ref_id, str(tier))
                if pw is not None:
                    if pw.get("status") == "computing":
                        continue
                    pw_basis = _network_basis(pw)
                    if pw_basis is not None and (
                        same_network_basis(pw_basis, current_basis)
                        # …or a basis that is simply not stale: a pathway
                        # minted on a NEWER engine than the pin never
                        # re-dispatches onto the older token (gr518351).
                        # EQUAL versions are not this case — same engine,
                        # different digest (environment_basis/tpd_basis)
                        # is network-stale, not engine-stale, and must
                        # still re-dispatch.
                        or (
                            pw_basis.get("version") != current_basis.get("version")
                            and not trust_gate.engine_version_stale(
                                pw_basis.get("version"),
                                current_basis.get("version"),
                            )
                        )
                    ):
                        continue
                stale.append((_merged_key(c), c, str(tier)))
            stale.sort(key=lambda t: t[0])
            n_dispatched = n_collapsed = 0
            for _key, c, tier in stale:
                if n_dispatched >= cap_restale:
                    break
                before = _find_tier_pathway(store, c.ref_id, tier)
                note = dispatch_autocatpath(
                    store,
                    c.ref_id,
                    reaction,
                    hub=hub,
                    tier=tier,
                    created_by="promote_tiers:restale",
                )
                if is_no_live_lane(note):
                    _note_no_live_lane(notes, "restale re-dispatch", note)
                    break
                if _find_tier_pathway(store, c.ref_id, tier) == before:
                    # Same content key (engine pin/config/geometry unchanged),
                    # or dispatch skipped: nothing new was minted, so this
                    # candidate would be re-picked every pass. Skip it
                    # without spending a cap slot.
                    n_collapsed += 1
                    log.info(
                        "promote_tiers: restale re-dispatch of %s (%s) minted "
                        "no new pathway: %s",
                        c.handle,
                        tier,
                        note,
                    )
                    continue
                n_dispatched += 1
                stale_keys = c.flags.get("network_stale_keys")
                keys_s = (
                    f" ({', '.join(k for k in stale_keys if isinstance(k, str))})"
                    if isinstance(stale_keys, list) and stale_keys
                    else ""
                )
                notes.append(
                    f"re-dispatched [{c.handle}] ({tier}){keys_s} on the current "
                    f"reaction network: {note}"
                )
            if n_collapsed:
                notes.append(
                    f"restale: {n_collapsed} candidate(s) skipped — re-dispatch "
                    "collapsed onto the existing job (same content key)"
                )
    except Exception:
        log.exception("promote_tiers: promotion pass failed for quest %s", quest_id)
    return notes


#: Candidate-meta keys the barrier lane stamps. :func:`reset_compute` nulls them
#: so a stale (untrusted) barrier stops showing as an `(excluded)` frontier cell
#: while the deployed engine re-scores — the harvest re-stamps real values.
#: Deliberately EXCLUDES ``quest_autocatpath_harvested_upto``: the harvest bookmark
#: is left intact so the old, already-harvested stale jobs stay at/below it and are
#: not re-processed — only the fresh redispatch jobs (higher ref ids) are harvested.
#: Nulling it to 0 would make the next harvest re-read the stale completed job and
#: re-stamp the very barrier this reset just cleared.
#: ``barrier_screen`` / ``barrier_fidelity`` / ``tier`` / ``network_basis`` (+
#: ``_by_key``) are the tier-ladder's own bookkeeping (:func:`_canonicalize_barrier` / :func:`_bump_tier_stamp`)
#: — cleared alongside the barrier itself so a reset candidate's stale tier
#: provenance can't mis-canonicalize the FIRST fresh redispatch result (e.g.
#: reading a stale ``barrier_fidelity="verify"`` and wrongly refusing to
#: stamp a fresh neb-tier barrier as canonical).
_AUTOCATPATH_MEASURE_KEYS: tuple[str, ...] = (
    "barrier_assurance",
    "barrier_assurance_reasons",
    "barrier",
    "span",
    "barrier_trusted",
    "barrier_neb_failed",
    "barrier_desorbed",
    "barrier_wrong_site",
    "barrier_low_confidence",
    # gr593138 failure class + its retry bookkeeping
    "barrier_failure_class",
    "barrier_mechanical_reruns",
    "barrier_mechanical_rerun_last_at",
    # gr593138 science-routing dedup fingerprint — cleared with the class so
    # a post-reset stamp routes fresh
    "barrier_science_routed_key",
    # seed-independence gate stamps (gr517804) — cleared alongside the
    # barrier they annotate
    "barrier_seed_blocker",
    "barrier_independent_seeds",
    "barrier_anchor",
    "barrier_screen",
    "barrier_fidelity",
    "tier",
    "network_basis",
    "network_basis_by_key",
    "correction_policy_issues",
    # selectivity/poisoning scalars + context — same engine, same staleness
    *_AUTOCATPATH_SELECTIVITY_KEYS,
    *_AUTOCATPATH_SELECTIVITY_CONTEXT_KEYS,
    # legacy 0.5.2-era keys — still on prod candidates measured before the
    # scorecard swap; resets must clear them too
    "side_span_margin",
    "trap_depth",
    # in-process microkinetics (slice A) + its trust flags/context — same
    # staleness story as the barrier above
    "kinetics_trusted",
    *_AUTOCATPATH_KINETICS_KEYS,
    *_AUTOCATPATH_KINETICS_UNGATED_KEYS,
    *_AUTOCATPATH_KINETICS_CONTEXT_KEYS,
    *(f"{k}{_KINETICS_UNTRUSTED_VALUE_SUFFIX}" for k in _AUTOCATPATH_KINETICS_KEYS),
    # CHE electro scalars — lifted off the same engine run as the barrier,
    # so a stale engine invalidates them too
    *_AUTOCATPATH_ELECTRO_KEYS,
    "U_L_abs",
    "adsorption_barrier",
    # neb provenance + every derived flag (gr512126 / neb-s6): the
    # barrier's lane, run/edge ids, per-run verdicts and the warnings
    # list — all re-derivable on the next pass. ``neb_edges`` itself is
    # deliberately NOT here: it is harvested evidence, expensive to redo,
    # and the ruling keeps it so the next harvest re-stamps from it.
    "barrier_source",
    "neb_run_id",
    "neb_edge_fs_ref_id",
    "barrier_pathway_ref_id",
    "warnings",
    "barrier_absurd",
    "barrier_unrelaxed_geometry",
    "barrier_twin_disagreement",
    "barrier_trust_note",
    "barrier_blocked_by",
    "barrier_marginal_count",
    "selectivity_trusted",
    "selectivity_blocked_by",
    # every ``_untrusted_value`` stash — a surviving stash would backfill
    # a stale provisional through ``_merge_provisional_measures``
    *(
        f"{k}{_UNTRUSTED_VALUE_SUFFIX}"
        for k in (
            "barrier",
            "span",
            "U_L",
            "U_L_abs",
            "U_opt",
            "span_at_Uopt",
            "adsorption_barrier",
            *_AUTOCATPATH_SELECTIVITY_KEYS,
            "P_side",
            "side_span_margin",
            "trap_depth",
            "env_best_J",
            "env_pareto_fraction",
        )
    ),
    # environment-optimizer stamps (quest.environment_stamps) — derived
    # from the same stored evidence the barrier lane reads; a stale
    # engine invalidates them too.
    "env_best",
    "env_pareto",
    "env_next",
    "env_best_J",
    "env_pareto_fraction",
    # atom_cost/atom_cost_dearest (slice B) are deliberately NOT here: they
    # are derived from composition alone, not from a sim run — a stale
    # engine invalidates a barrier, never a candidate's own atom count, so
    # reset_compute must leave them stamped rather than null a value the
    # next harvest would just re-derive identically anyway.
)


def reset_compute(
    store: Store,
    quest_id: int,
    *,
    keep_dossier: bool = False,
) -> str:
    """Surgically wipe a quest's barrier-lane compute history for a clean
    re-run — WITHOUT discarding the candidate designs or their linked papers.

    The counterpart to :func:`redispatch_candidates` when an engine improvement
    invalidates not just the numbers but the *conclusions* drawn from them. For
    every candidate structure serving the quest it nulls the stamped barrier
    measures + quality flags (so the frontier shows an honest "awaiting" rather
    than a stale `(excluded)` cell — but keeps the harvest bookmark, so the old
    stale jobs aren't re-read and re-stamped; only the fresh redispatch jobs
    land), drops every ``ruled-out:*``
    tag (rule-outs decided on stale barriers must not survive), and drops the
    ``needs-experiment`` graduation tag (a milestone earned on an untrusted
    barrier). Quest-level: unless ``keep_dossier``, resets the dossier to a stub
    (the next tick regenerates it from clean data — otherwise the discovery agent
    keeps reasoning from its confabulated conclusions) and logs a ``decision``
    boundary entry. The relax ``energy`` (a separate lane) is left intact. Run
    :func:`redispatch_candidates` afterwards to re-score on the deployed engine.

    Every DERIVED stamp goes — the neb provenance ids, the
    ``*_untrusted_value`` stashes and the per-run flags — EXCEPT
    ``meta.neb_edges`` (neb-s6 ruling): the per-edge table is harvested
    evidence, expensive to redo, and engine-agnostic (each entry carries
    its own engine stamp). The next harvest re-derives the candidate
    stamp off it via :func:`_neb_candidate_stamp` — a trusted edge on
    the CURRENT engine comes straight back trusted, a stale one reads
    ``engine:stale``; a reset is not a way to force recompute.
    """
    from precis.quest.dossier import rewrite_dossier

    struct_ids = _candidate_struct_ids(store, quest_id)
    cleared_tags = 0
    for sid in struct_ids:
        store.stamp_ref_meta(sid, {k: None for k in _AUTOCATPATH_MEASURE_KEYS})
        for t in store.tags_for(sid):
            ts = str(t)
            if ts.startswith("ruled-out:") or ts == "needs-experiment":
                store.remove_tag(sid, Tag.open(ts))
                cleared_tags += 1
    if not keep_dossier:
        rewrite_dossier(
            store,
            quest_id,
            "# (dossier reset)\n\nPrior barriers were computed by a stale engine "
            "and invalidated; any conclusions built on them are void. Re-running "
            "on the deployed engine — this regenerates from the fresh, trusted "
            "results.\n",
        )
    append_entry(
        store,
        quest_id,
        text=(
            f"compute history reset for a clean re-run across {len(struct_ids)} "
            f"candidate(s): nulled barrier measures + dropped {cleared_tags} stale "
            "ruled-out/graduation tag(s); prior barriers were stale-engine and are "
            "invalidated. Next: `precis quest redispatch`."
        ),
        entry_type="decision",
        by=MEASURED_BY,
    )
    return (
        f"reset {len(struct_ids)} candidate(s): nulled measures + dropped "
        f"{cleared_tags} stale tag(s)"
        + ("" if keep_dossier else " + reset dossier")
        + f" — now run `precis quest redispatch {quest_id}`"
    )


def run_compute_step(
    store: Store,
    quest_id: int,
    proposals: list[dict[str, Any]],
    *,
    hub: Any | None = None,
    dispatch: bool = True,
    by: str = "agent",
) -> ComputeStep:
    """Turn a tick's proposals into candidates + sims, then harvest results.

    Each candidate gets a **relax** (the stability / formation-energy lane) and,
    when the quest declares a reaction (``meta.reaction_config``), a **autocatpath**
    evaluation (the barrier lane) — both on the same structure. They are
    independent measurements (autocatpath relaxes the injected slab internally), so
    they co-dispatch; no cross-tick sequencing is needed for first light.

    ``dispatch=False`` records candidates without minting compute (useful for a
    dry preview). Always harvests any already-finished sims at the end.
    """
    hub = hub or _hub_for(store)
    reaction = _quest_reaction_config(store, quest_id) if dispatch else None
    # A reaction quest's candidates are catalyst slabs — relax the box in-plane
    # (the a/b vectors, c-axis/vacuum pinned) so stability is judged on a
    # *relaxed* slab, not one strained by the bulk-derived lattice constant.
    relax_cell = "inplane" if reaction is not None else None
    # Read once here, not per proposal: `_ensure_candidate_detail` stamps
    # `meta.params` against the quest's host element, and re-fetching the
    # quest ref inside the loop would be one redundant query per candidate.
    slab = (reaction or {}).get("slab")
    slab_element = (
        str(slab.get("element"))
        if isinstance(slab, dict) and slab.get("element")
        else None
    )
    # A new candidate's FIRST autocatpath run defaults to the cheap
    # screening tier when the quest opted into the ladder (relax-only
    # thermodynamic ranking before spending a full NEB) — a ladder-off quest
    # (the default for anything not seeded via seed_catalyst_quest, and every
    # pre-ladder quest/test) keeps today's straight-to-neb dispatch.
    initial_tier = (
        _TIER_SCREENING
        if reaction is not None and _fidelity_levels_enabled(store, quest_id)
        else _TIER_NEB
    )
    created = dispatched = duplicates = 0
    notes: list[str] = []
    for p in proposals or []:
        if not isinstance(p, dict):
            continue
        sid, was_dup, cand_note = _ensure_candidate_detail(
            store, quest_id, p, hub=hub, slab_element=slab_element
        )
        if cand_note is not None:
            # Either a lineage miss on a created candidate, or — when `sid` is
            # None — why the proposal was refused. Both belong in this step's
            # notes; the refusal is also a logbook observation the proposer
            # reads next tick, so it can fix the spec instead of re-emitting it.
            notes.append(cand_note)
        if sid is None:
            continue
        created += 1
        if was_dup:
            duplicates += 1
        if dispatch:
            result = dispatch_relax(store, sid, hub=hub, cell=relax_cell)
            notes.append(result.note)
            if result.outcome in ("queued", "reused"):
                dispatched += 1
            if reaction is not None:
                cnote = dispatch_autocatpath(
                    store,
                    sid,
                    reaction,
                    hub=hub,
                    tier=initial_tier,
                    created_by="run_compute_step:new-candidate",
                )
                if is_no_live_lane(cnote):
                    _note_no_live_lane(notes, "barrier dispatch", cnote)
                else:
                    notes.append(cnote)
                if cnote.startswith("autocatpath["):
                    dispatched += 1

    if dispatch:
        try:
            from precis.quest.pourbaix import dispatch_pourbaix

            pb_notes = dispatch_pourbaix(store, quest_id, hub=hub)
            notes.extend(pb_notes)
            dispatched += sum(note.startswith("created job id=") for note in pb_notes)
        except Exception:
            log.exception(
                "run_compute_step: Pourbaix dispatch failed for quest %s", quest_id
            )
            notes.append("pourbaix_bulk dispatch failed; see worker log")
        try:
            from precis.quest.surface_anchors import dispatch_surface_anchors

            sa_notes = dispatch_surface_anchors(store, quest_id, hub=hub)
            notes.extend(sa_notes)
            dispatched += sum(note.startswith("created job id=") for note in sa_notes)
        except Exception:
            log.exception(
                "run_compute_step: surface-anchors dispatch failed for quest %s",
                quest_id,
            )
            notes.append("surface_coverage_scan dispatch failed; see worker log")

    harvest = harvest_measures(store, quest_id, by=by, hub=hub, relax_cell=relax_cell)
    notes.extend(harvest.notes)

    # Graduate any frontier candidate that has crossed the quest's ceiling
    # (slice 4e) — a deed + a real-world-experiment gap for a human.
    from precis.quest.graduate import graduate_frontier

    graduated = graduate_frontier(store, quest_id, by=by)
    if graduated:
        notes.append(f"graduated {len(graduated)} candidate(s) → needs-experiment")

    # Tier-ladder promotion (code-driven, no LLM surface) — mint the NEXT
    # rung's dispatch for whichever candidates earned it. Own try/except (not
    # just the caller's) so a promotion-pass bug never discards an already-
    # successful harvest/graduation result computed above.
    try:
        promo_notes = promote_tiers(store, quest_id, hub=hub, by=by)
    except Exception:
        log.exception("run_compute_step: tier promotion failed for quest %s", quest_id)
        promo_notes = []
    notes.extend(promo_notes)

    return ComputeStep(
        candidates_created=created,
        sims_dispatched=dispatched,
        results_harvested=harvest.results_harvested,
        ruled_out=harvest.ruled_out,
        notes=notes,
        graduated=len(graduated),
        duplicate_proposals=duplicates,
    )


__all__ = [
    "ComputeStep",
    "apply_neb",
    "dispatch_autocatpath",
    "dispatch_relax",
    "dispatch_search",
    "ensure_candidate",
    "harvest_measures",
    "promote_tiers",
    "redispatch_candidates",
    "request_rerun",
    "reset_compute",
    "run_compute_step",
]
