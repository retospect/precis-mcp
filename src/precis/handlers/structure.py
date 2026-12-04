"""StructureHandler — the atomistic cell + bond-graph kind.

A ``structure`` design is a slug-addressed ref: a periodic cell (on
``refs.meta``) filled with atoms + a bond graph (the ``struct_*`` tables). The
LLM authors it as typed *ops* and reads it via *probes*, never pixels. Maps onto
the seven-verb surface:

- ``put``    — create/replace from a JSON spec ``{cell, ops}`` (``id=`` slug),
  or a mode: ``rerun`` (quest replay), ``neb`` / ``md`` (queue compute),
  ``trust`` (an audited harvest trust-stamp correction, no geometry write).
- ``edit``   — apply more ops to an existing design (``ops=`` or ``text=`` JSON).
- ``get``    — list designs, a design's TOC (``id=slug``), a probe
  (``view='atom'|'neighborhood'|'bonds'|'find'|'validate'`` — the hard-reject
  gate findings plus the never-gating VSEPR/hybridization advisory tier), a
  navigation
  probe (``view='line'|'plane'|'bonds_through_plane'|'bonds_in_sphere'|'path'|
  'rings'|'fragments'|'diff'|'pov'``), or an export — all with ``args=``.
  ``view='pair'`` (``args={'other': '<fs-slug>'}``) is the read-only NEB
  endpoint gate table (gr512126, slice 2) — see
  :mod:`precis.structure.pair_check`.
- ``delete`` — soft-retire a whole design.

Neighborhood reads pair live atom labels with stored fractional and minimum-image
Cartesian coordinates, so a vacancy can target a nearby atom even across a
periodic boundary without inferring adjacency from the explicit bond graph.
When the stored bond graph is empty — a rejected or never-relaxed template —
the bond-graph reads (``view='bonds'``, the ``bonds_*`` nav probes,
``path``/``rings``/``fragments``/``diff``, section crossings, the TOC's
bond/fragment counts and ``view='stats'``) fall back to geometry-inferred
bonds tagged ``provenance='inferred'`` (gr830784; the same fallback the web
routes apply). The declared-only gates (``validate``/``vsepr`` findings and
``view='pair'``/``'neb'`` endpoint correspondence) still read the stored
graph.

The relaxer/DFT and file export are rented backends. A dispatched edit
validates and queues an immutable scene; it writes no structure revision.
The worker owns clean/EMT preflight, canonical cache lookup, the MLIP gate,
save/perception and run recording. Repairs that increase validator errors
are discarded with a run warning. Version checks prevent queued work from
overwriting later edits. Inline relax and ordinary put/edit retain their
normal save paths; the tier-0 MLIP gate remains dark by default.

``view='literature'`` assembles a deterministic paper query from the design
(description + host metals / adsorbate / facet from ``scene.composition()``)
and runs the shared paper search; paper-provenance links + a rationale note
(``link(..., note=…)`` → ``links.meta``) show *why* a design was made.

``completion`` and ``completion_digest`` read one captured geometry/run/request
state and delegate to the pure shared derivation. They bypass Scene hydration
and accept no policy/proof input, so polling cannot relax or import a design.

See ``precis-structure-help``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar

import numpy as np

from precis.design.history import recipe_ops, record_revision
from precis.dispatch import Hub, InitError
from precis.errors import BadInput, Internal, NotFound, Unsupported, Upstream
from precis.format import render_agent_table
from precis.handlers._placement import RESERVED_PARENT_REL, place_ref
from precis.handlers._slug_ref_shared import resolve_live_slug_ref
from precis.mcpd.verbcall import render_verb
from precis.protocol import ArgsSpec, Handler, KindSpec
from precis.response import Response
from precis.store._mappers import SEMANTIC_DISTANCE_FLOOR
from precis.structure import (
    Atom,
    Bond,
    OpError,
    RelaxUnsupported,
    Scene,
    apply_ops,
    evaluate_measure,
    export,
    geometry_stats,
    probe,
    validate,
    vsepr,
)
from precis.structure import cache as relax_cache
from precis.structure import relax as run_relax
from precis.structure.canonical import normalize_scene
from precis.structure.card import card_text
from precis.structure.catalyst_label import catalyst_label
from precis.structure.cell import Cell
from precis.structure.importers import (
    bundle_index,
    catalysis_hub,
    get_adapter,
    materials_project,
    mof,
)
from precis.structure.importers.cif import (
    CifRefused,
    CifUnsupported,
    cif_to_scene,
    fetch_cif_url,
)
from precis.structure.importers.extxyz import extxyz_to_scene
from precis.structure.preflight import PreflightReason
from precis.structure.preflight import _preflight_enabled as _mlip_preflight_enabled
from precis.structure.preflight import preflight as _mlip_preflight
from precis.structure.relax_dispatch import pack_scene, phase, unpack_scene
from precis.structure.validate import display_atoms, display_fix
from precis.utils.link_tag_ops import (
    apply_link_ops,
    format_link_tag_ack,
    require_link_target,
    validate_link_mode,
)

if TYPE_CHECKING:
    from psycopg import Connection

    from precis.store.protocols import LinksStore

# NB: ``precis.structure`` re-exports the ``relax`` *function* under that
# name (see ``run_relax`` above), shadowing the submodule — reach
# ``EMT_ELEMENTS`` via the submodule path directly.
from precis.structure.relax import (
    EMT_ELEMENTS,
    RelaxResult,
    estimate_forces_emt,
    route_ml_model,
)
from precis.utils import handle_registry
from precis.utils.edit_resolve import normalize_dry_run
from precis.utils.embed_query import embed_query
from precis.utils.match_all import fold_match_all_q
from precis.utils.next_block import render_next_section
from precis.utils.search_merge import (
    SearchHit,
    distance_as_similarity,
    scores_are_distances,
)

log = logging.getLogger(__name__)


def _atom_arg(args: dict[str, Any], *, alias: str | None = None) -> str:
    """The required atom label for ``view='atom'`` / ``'neighborhood'``.

    ``atom`` is the one key; ``alias`` (``center`` on neighborhood) is also
    accepted. Absent/empty raises BadInput naming the key(s); the caller
    raises NotFound for a present-but-unknown label.
    """
    keys = ("atom", alias) if alias else ("atom",)
    for k in keys:
        v = args.get(k)
        if v is not None and str(v).strip():
            return str(v).strip().split("#")[-1]
    named = " or ".join(f"{k}=" for k in keys)
    raise BadInput(
        f'missing required arg {named} (an atom name or number, e.g. "atom": "Pd2")',
        next='get {"path": "structure/get", "id": "<slug>", "view": "atoms"} for the live labels',
    )


def _atom_display(scene: Scene, label: str) -> str:
    """``scene.atom_name`` for a possibly-retired atom key — bond and
    measure operands can outlive the atom they name, and the stored key
    is the honest residue."""
    return scene.atom_name(label) if label in scene.atoms else label


def _infer_bonds_for_read(scene: Scene) -> bool:
    """Populate a hydrated read-scene's missing bond graph from geometry
    (gr830784): a rejected or never-relaxed template stores zero
    ``struct_bonds`` rows, and without this every bond-graph read
    (``view='bonds'``, the ``bonds_*`` nav probes, ``path``/``rings``/
    ``fragments``/``diff``, section crossings, the TOC bond count)
    reports an empty graph for a structure that physically has
    neighbours — "bonds are auto-detected, never withheld", the same
    ``scene.bonds or detect_bonds`` fallback the web routes apply inline.
    The detected edges carry ``provenance='inferred'``, and the scene is
    hydrated fresh per ``get`` and never re-saved, so the write is
    read-local. Returns True when the graph now holds inferred edges —
    the stored graph was empty AND detection found bonding (an empty or
    truly unbonded scene reports False)."""
    if scene.bonds:
        return False
    scene.bonds = probe.detect_bonds(scene)
    return bool(scene.bonds)


_PROBE_VIEWS = ("atom", "neighborhood", "bonds", "find", "validate", "stats")
_NAV_VIEWS = (
    "line",
    "plane",
    "bonds_through_plane",
    "bonds_in_sphere",
    "path",
    "rings",
    "fragments",
    "diff",
    "pov",
)
_EXPORT_VIEWS = ("poscar", "extxyz", "cif", "pdb")
_VIEWS = (
    *_PROBE_VIEWS,
    *_NAV_VIEWS,
    "atoms",
    "runs",
    "pair",
    "neb",
    "md",
    "electronic",
    "generator",
    "completion",
    "completion_digest",
    "markers",
    "ray",
    "rays",
    "inspect",
    "links",
    "raw",
    "log",
    "literature",
    "pathways",
    "pourbaix",
    "staircase",
    *_EXPORT_VIEWS,
)

#: At or below this many atoms a put/edit/derive ack still inlines the
#: per-atom table after the summary head — the "what you just made" echo.
#: The default ``get`` never inlines (gr592665); the per-atom read is
#: ``view='atoms'`` at any size.
_TOC_INLINE_ATOMS = 40

#: ``next_base`` for ``view='inspect'``'s refusals: a sentinel that
#: ``inspectview.rewrite_next`` replaces with the finished call.
_INSPECT_NEXT_BASE = "structure-inspect-next"

#: ``meta['generated']`` keys ``view='generator'`` elides from the
#: record dump — per-atom payloads (site lists, termination ordinals,
#: seam atoms), the build ``report`` and the surface target/meridian
#: geometry, each kilobytes on a real record (gr514060). The elided names
#: still print in a trailer so the record doesn't read as smaller than
#: it is; ``precis_se``'s ``view='block'`` renders them for a bound
#: block.
_GENERATED_VIEW_ELIDED = frozenset(
    {
        "report",
        "sites",
        "junctions",
        "seam_atoms",
        "terminated",
        "surface_meridian",
        "surface_target",
    }
)

#: Host-metal candidates for the deterministic ``view='literature'`` query
#: heuristic (gr161578) — mirrors the metal/support elements the catalysis-hub
#: adapter's ``_SYMBOLS`` table carries (structure/importers/catalysis_hub.py),
#: minus the light adsorbate/support elements that table also lists (H/C/N/O/
#: Na/Al/Si/K). Kept as a local literal rather than importing the importer's
#: private symbol map, so this module stays decoupled from that one.
_HOST_METAL_ELEMENTS = frozenset(
    {
        "Ti", "Cr", "Mn", "Fe", "Co", "Ni", "Cu", "Zn", "Zr", "Mo",
        "Ru", "Rh", "Pd", "Ag", "W", "Re", "Ir", "Pt", "Au",
    }
)  # fmt: skip


@dataclass(frozen=True, slots=True, kw_only=True)
class RelaxResponse(Response):
    """A queued job or a saved relax result, with its exact structure version."""

    on_version: int


@dataclass
class _NeedsDispatch:
    """A deferred relax request with immutable input and a cheap queue digest.

    ``cache_key`` is the request digest until worker preparation computes
    the canonical run address. The empty POSCAR/order fields preserve the
    legacy job schema; the worker fills them before invoking a backend.
    ``requester_id`` wires an optional waiting todo to the structure's job.
    """

    fidelity: str
    model: str
    steps: int
    cache_key: str
    structure_sha: str
    order: list[str]
    poscar: str
    poscar_labels: list[str]
    requester_id: int | None
    #: Variable-cell relax mode ('inplane'/'full') or None for atoms-only.
    cell: str | None = None
    #: Explicit force-convergence target (eV/Å) — the job's ``fmax`` param;
    #: None ⇒ each rung's own default.
    fmax: float | None = None
    preflight_result: RelaxResult | None = None
    preflight_note: str | None = None
    input_scene: dict[str, Any] | None = None
    preflight: str = "clean"


def _poscar_row_labels(scene: Scene) -> list[str]:
    """Atom labels in the row order ``export.to_poscar`` emits (element-grouped),
    so a relaxed POSCAR's rows map back to labels → canonical rank."""
    order, groups = export._grouped(scene)
    return [a.label for el in order for a in groups[el]]


def _analyze_request_sha(
    *,
    analysis: dict[str, Any],
    dft: dict[str, Any] | None,
    poscar_labels: list[str],
    version: int,
) -> str:
    """The ``electronic_analysis`` request identity (gr592999, td687448).

    Covers the descriptor spec and the ``dft`` block (settings are part
    of the physics — a different functional/k-mesh is a different
    request) plus two things the label-free ``structure_sha`` cannot
    see: the atom-label map the spec's selectors resolve against, and
    the design *version* the evidence must live on. The stamp, the
    electronic view and the frontier's ``mechanism_evidence`` flag all
    read ``on_version == version``, and a re-put bumps the version even
    when the geometry is identical — so reuse keyed on sha alone would
    return evidence the current version can never claim (stale/absent
    forever, with no way to remint).
    """
    blob = json.dumps(
        {
            "analysis": analysis,
            "dft": dft or {},
            "labels": poscar_labels,
            "version": version,
        },
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


def _format_gate_rejection(findings: list[Any]) -> str:
    """One BadInput message for every validator finding blocking a cloud
    relax dispatch (gripe 51393) — names each offending atom pair and why,
    never just "invalid geometry"."""
    lines = [
        f"structure fails the pre-dispatch validator "
        f"({len(findings)} finding(s)) — refusing to mint a cloud relax job:"
    ]
    lines += [f"  [{f.rule}] {f.suggested_fix}" for f in findings]
    return "\n".join(lines)


def _format_preflight_rejection(reasons: list[PreflightReason]) -> str:
    """One BadInput message for every Tier-0 preflight reason (element/clash/
    detached/vacuum/porosity) blocking an edit — names each offending atom
    and why, mirroring :func:`_format_gate_rejection`'s shape."""
    lines = [f"structure preflight rejected this edit ({len(reasons)} issue(s)):"]
    lines += [r.message for r in reasons]
    return "\n".join(lines)


def _format_preflight_caveats(caveats: list[str]) -> str | None:
    """Echo block for the never-gating domain caveats (gripe 285774) — a
    metal-organic straddle or a declared net charge — so a passing edit
    still says "chemistry may be off-distribution" instead of a bare
    "converged". ``None`` when there's nothing to say (the common case)."""
    if not caveats:
        return None
    lines = ["structure preflight caveat(s) — advisory only, not blocking:"]
    lines += caveats
    return "\n".join(lines)


def _combine_echo(*parts: str | None) -> str | None:
    """Join whichever of ``parts`` are non-empty with a blank line, matching
    :meth:`StructureHandler._with_echo`'s own separator — the shared
    append-to-body mechanism for the import-fragment echo and the preflight
    caveat block, which a single response may carry both of."""
    joined = [p for p in parts if p]
    return "\n\n".join(joined) if joined else None


def _run_preflight_gate(scene: Scene) -> list[str]:
    """Tier-0 MLIP preflight — hard reject an edit whose *resulting* scene
    fails (element out of the MLIP's coverage, a clash, a floating
    adsorbate, no vacuum headroom, a porous slab). Only runs when
    ``PRECIS_STRUCTURE_PREFLIGHT`` is on (:func:`_mlip_preflight_enabled`,
    default OFF); called after ops are applied to the in-memory scene but
    *before* ``structure_save`` commits, so a rejection leaves the prior
    version standing (transactional reject + undo — nothing to roll back).

    Fail-**open** on infra (ASE/[dft] missing, or any other unexpected
    preflight-internal error): a preflight that can't run must not block an
    edit. Fail-**closed** only on a real ``not ok`` verdict, which raises
    :class:`BadInput` — the caller does not catch this.

    Returns the passing verdict's never-gating **caveat** messages (gripe
    285774: a metal-organic straddle, a declared net charge) — empty when
    preflight is off, degraded, or found nothing to flag. The caller
    surfaces these as an echo rather than dropping them silently."""
    if not _mlip_preflight_enabled():
        return []
    try:
        verdict = _mlip_preflight(scene)
    except Exception as exc:  # ImportError (no ASE/[dft]) or any other infra hiccup
        log.debug("structure preflight degraded (fail-open): %s", exc)
        return []
    if not verdict.ok:
        raise BadInput(
            _format_preflight_rejection(verdict.reasons),
            next="fix the flagged atom(s) (swap element / reposition / "
            "pack the slab) and re-apply the edit",
        )
    return [c.message for c in verdict.caveats]


def _relax_cache_address(
    scene: Scene,
    *,
    fidelity: str,
    model: str,
    steps: int,
    cell_mode: str | None,
    dispersion: bool = False,
    fmax: float | None = None,
) -> tuple[str, str, list[str]]:
    """The ``(cache_key, structure_sha, canonical_order)`` triple addressing a
    relax of ``scene`` at this fidelity/model/params.

    Called twice on the dispatch-with-no-local-backend path: once over the
    as-authored scene (the early cache-hit lookup, §23.16) and again over the
    pre-relax-cleaned scene actually staged for the cloud job (gripe 51393) —
    so the address that lands on the ``struct_relax`` job / run-cube row
    always matches the geometry that was really computed."""
    params: dict[str, Any] = {"steps": steps}
    if cell_mode is not None:
        params["cell"] = cell_mode
    # Same convention as ``cell``: an explicit fmax changes the convergence
    # contract, so it folds into the key only when asked for — a tight-fmax
    # run never collides with a default one, and every pre-existing row stays
    # a hit.
    if fmax is not None:
        params["fmax"] = fmax
    # Dispersion is part of the calculator's identity, not a display flag: the
    # same model with D3 on and off returns different energies for the same
    # geometry. Keyed in only when ON, so every pre-existing (dispersion-free)
    # run-cube row stays a hit rather than being orphaned by a key change.
    if dispersion:
        params["dispersion"] = True
    cache_key = relax_cache.run_cache_key(
        scene, fidelity=fidelity, model=model, params=params
    )
    structure_sha = relax_cache.structure_sha(scene)
    order = relax_cache.canonical_order(scene)
    return cache_key, structure_sha, order


def _relax_would_dispatch(
    fidelity: str, model: str, *, dispersion: bool = False
) -> tuple[bool, RelaxUnsupported | None]:
    """The routing test ``_run_ops`` applies to a relax rung, factored out
    so the ``edit(dry_run=…)`` preview asks the same question — "would
    applying dispatch, or would it relax inline?" — without running
    anything. Returns ``(would_dispatch, cause)``: ``cause`` is the
    backend check's :class:`RelaxUnsupported` when an ``ml`` rung has no
    local backend, ``None`` for a dispatch-only rung or an inline rung.

    A rung dispatches when its fidelity sits outside the locally-runnable
    set — ``xtb`` and friends are dispatch-only — or when it is ``ml``
    and the import-only backend check fails. This is routing only:
    relax-op *argument* validation (a bad ``cell``/``fmax``/``dispersion``)
    lives in ``_run_ops`` and does not run here, so a preview may name a
    route an invalid op would never reach."""
    if fidelity not in ("clean", "0", "geo", "jiggle", "emt", "ml"):
        return True, None
    if fidelity != "ml":
        return False, None
    # Check imports, not model weights: inline cache hits must not
    # construct a calculator merely to decide where to run.
    from precis.structure.relax import _check_ml_backend

    try:
        _check_ml_backend(model, dispersion=dispersion)
    except RelaxUnsupported as exc:
        return True, exc
    return False, None


def _rung_model(ro: dict[str, Any], scene: Scene, fidelity: str) -> str:
    """The model a relax rung resolves to — the same resolution
    :meth:`StructureHandler._run_ops` applies, kept in one place so the
    ``edit(dry_run=…)`` preview routes on the identical value. An explicit
    ``model`` (even ``""``) wins untouched; otherwise the ``ml`` rung
    routes by composition (gripe 285774), ``xtb`` pins GFN2-xTB, and
    every other rung keeps the historical ``mace_mp`` literal default."""
    explicit_model = ro.get("model")
    if explicit_model is not None:
        return str(explicit_model)
    if fidelity == "ml":
        return route_ml_model(scene)
    if fidelity == "xtb":
        return "gfn2-xtb"
    return "mace_mp"


def _relax_options(
    ro: dict[str, Any], scene: Scene, fidelity: str
) -> tuple[int, str, str | None, float | None, bool]:
    """Resolve and validate options before preview or apply chooses a route."""
    steps = int(ro.get("steps", 200))
    model = _rung_model(ro, scene, fidelity)
    if ro.get("model") is not None:
        if fidelity == "xtb" and model.lower().replace("_", "-") != "gfn2-xtb":
            raise BadInput(
                f"relax model {model!r} does not apply to rung 'xtb' — "
                "the rung is GFN2-xTB only (model='gfn2-xtb' or omit)",
                next="ops=[{'op': 'relax', 'fidelity': 'xtb'}] "
                "(model pins to gfn2-xtb)",
            )
    # Optional variable-cell relax: 'inplane' (slab box, vacuum pinned) or
    # 'full' (bulk). Validated up front so a bad mode is a retryable BadInput
    # rather than being swallowed into the dispatch/Unsupported path below.
    cell_mode = ro.get("cell") or None
    if cell_mode == "fixed":
        cell_mode = None
    if cell_mode is not None and cell_mode not in ("inplane", "full"):
        raise BadInput(
            f"relax cell mode {cell_mode!r} not understood "
            "(use 'inplane', 'full', or omit for an atoms-only relax)",
            options=["inplane", "full"],
        )
    if cell_mode is not None and fidelity in ("clean", "0", "jiggle"):
        raise BadInput(
            "variable-cell relax (cell=…) needs fidelity='ml'; the 'clean' "
            "geometry repair has no stress to relax the cell against",
            next="ops=[{'op': 'relax', 'fidelity': 'ml', 'cell': 'inplane'}]",
        )
    if cell_mode is not None and fidelity == "xtb":
        # Refused here, not left to relax()'s RelaxUnsupported: that
        # exception is the cloud-dispatch trigger below, and a struct_relax
        # job carrying cell= for an atoms-only rung would only fail as
        # infra on the node.
        raise BadInput(
            "variable-cell relax (cell=…) needs fidelity='ml'; rung 'xtb' "
            "relaxes atoms only",
            next="ops=[{'op': 'relax', 'fidelity': 'ml', 'cell': 'inplane'}]",
        )
    # Optional explicit force target (eV/Å) — the way to ask for a tighter
    # relax than the rung's max(tol, 0.05) floor (the β-PdH re-runs). It
    # applies only to an energy rung: a geometry repair has no forces to
    # converge, so fmax there is refused up front like cell=.
    fmax_raw = ro.get("fmax")
    fmax: float | None = None
    if fmax_raw is not None:
        try:
            fmax = float(fmax_raw)
        except (TypeError, ValueError):
            fmax = -1.0
        if not (fmax > 0.0):  # also catches NaN
            raise BadInput(
                f"relax fmax must be a positive force target (eV/Å), got {fmax_raw!r}",
                next="ops=[{'op': 'relax', 'fidelity': 'ml', 'fmax': 0.01}]",
            )
        if fidelity in ("clean", "0", "geo", "jiggle"):
            raise BadInput(
                f"relax fmax is a force target — rung {fidelity!r} is a "
                "geometry repair with no forces to converge",
                next="ops=[{'op': 'relax', 'fidelity': 'ml', 'fmax': 0.01}]",
            )
    # Optional DFT-D3 on top of the MLIP. Off by default (the historical
    # behaviour), but load-bearing for anything held together by van der
    # Waals contact — a host-guest complex or an interlocked ring reads as
    # barely bound without it. Validated here so a wrong rung is a
    # retryable BadInput rather than a RelaxUnsupported swallowed into the
    # cloud-dispatch path below.
    dispersion = bool(ro.get("dispersion", False))
    if dispersion and fidelity != "ml":
        raise BadInput(
            f"dispersion=True needs fidelity='ml'; rung {fidelity!r} has no "
            "potential to correct",
            next="ops=[{'op': 'relax', 'fidelity': 'ml', 'dispersion': true}]",
        )
    return steps, model, cell_mode, fmax, dispersion


def _run_params(res: RelaxResult) -> dict[str, Any] | None:
    """The ``params`` jsonb for a ``struct_runs`` row — audit bookkeeping
    (``cached``) plus the bits of calculator identity that live outside the
    typed columns (``dispersion``). ``None`` when there's nothing to say, so
    the common row keeps its historically-empty params."""
    params: dict[str, Any] = {}
    if res.from_cache:
        params["cached"] = True
    if res.dispersion:
        params["dispersion"] = True
    if res.fmax is not None:
        params["fmax"] = res.fmax
    if res.note:
        params["warning"] = res.note
    return params or None


def _preflight_relax(
    scene: Scene, mode: str, *, steps: int
) -> tuple[RelaxResult, str | None]:
    """Repair a copy; never accept a higher validator error count (gr524236)."""
    candidate = deepcopy(scene)
    before = len(validate(scene))
    result, note = _preflight_relax_unchecked(candidate, mode, steps=steps)
    after = len(validate(candidate))
    if after > before:
        warning = (
            f"preflight repair rejected: validator errors increased "
            f"from {before} to {after}; kept input geometry"
        )
        return RelaxResult(
            rung=result.rung,
            converged=False,
            n_steps=result.n_steps,
            max_disp=0.0,
            curve=[],
            note=warning,
        ), warning
    scene.cell = candidate.cell
    scene.atoms = candidate.atoms
    scene.bonds = candidate.bonds
    scene.measures = candidate.measures
    scene.label_hi = candidate.label_hi
    scene.atom_numbers = candidate.atom_numbers
    return result, note


def _preflight_relax_unchecked(
    scene: Scene, mode: str, *, steps: int
) -> tuple[RelaxResult, str | None]:
    """The cheap local pre-relax that always runs before a heavy relax is
    staged for cloud dispatch (gripe 51393) — turns cloud compute into a
    last resort by repairing mild clashes for free first. ``clean`` (rung 0,
    pure geometry repair) is the default; ``mode='emt'`` opts into ASE's EMT
    rung instead when the element set is covered and ASE is installed.

    Never raises: an ``emt`` request outside its closed element set, or with
    no local ASE, falls back to ``clean`` with a legible ``preflight_note``
    rather than blocking the dispatch."""
    if mode != "emt":
        return run_relax(scene, fidelity="clean", steps=steps), None
    bad = {a.element for a in scene.atoms.values()} - EMT_ELEMENTS
    if bad:
        note = (
            f"preflight='emt' skipped (elements {sorted(bad)} outside EMT's "
            "coverage) — fell back to 'clean'"
        )
        return run_relax(scene, fidelity="clean", steps=steps), note
    if not export.ase_available():
        note = "preflight='emt' skipped (ASE not installed) — fell back to 'clean'"
        return run_relax(scene, fidelity="clean", steps=steps), note
    try:
        return run_relax(scene, fidelity="emt", steps=steps), None
    except RelaxUnsupported as exc:
        note = f"preflight='emt' failed ({exc}) — fell back to 'clean'"
        return run_relax(scene, fidelity="clean", steps=steps), note


def _is_conv_ml_on_version(run: Mapping[str, Any], version: int) -> bool:
    """A ``struct_runs`` row is the endpoint relax a NEB band starts from
    only when it's a converged ``ml`` run on the design's *current*
    version — the ``relaxed`` pair gate's unit, singled out so the mint
    can cite the run row (``is_run_id``/``fs_run_id``)."""
    return (
        run.get("fidelity") == "ml"
        and bool(run.get("converged"))
        and run.get("status") == "succeeded"
        and int(run.get("on_version") or 0) == version
    )


def _neb_conv_run(
    runs: Iterable[Mapping[str, Any]], version: int, model: str | None
) -> Mapping[str, Any] | None:
    """The newest converged ``ml`` run on ``version`` at ``model``
    (``structure_runs`` is newest-first)."""
    for r in runs:
        if _is_conv_ml_on_version(r, version) and str(r.get("model")) == model:
            return r
    return None


#: Env pin + default for the rolling-24h ``struct_neb`` mint cap per quest
#: (spec §Compute — the count covers jobs whose parent todo ``serves`` the
#: quest).
_NEB_QUEST_DAILY_ENV = "PRECIS_STRUCT_NEB_QUEST_DAILY"
_NEB_QUEST_DAILY_DEFAULT = 4

#: Env pin + default for the UTC-day ``struct_neb`` mint cap a quest can't
#: be charged for — calls without ``requested_by=`` (or whose todo serves
#: no quest). The cache key dedupes identical edges but nothing stops a
#: knob-varying loop without this bound (gr512126 review #5).
_NEB_GLOBAL_DAILY_ENV = "PRECIS_STRUCT_NEB_GLOBAL_DAILY"
_NEB_GLOBAL_DAILY_DEFAULT = 20

#: Env pin + default for the UTC-day ``struct_md`` mint cap — the cache
#: key dedupes identical requests but nothing stops a knob-varying loop
#: without this bound (same reasoning as _NEB_GLOBAL_DAILY, gr512126
#: review #5). No per-quest lane in slice 1: every mint counts here.
_MD_DAILY_ENV = "PRECIS_STRUCT_MD_DAILY"
_MD_DAILY_DEFAULT = 20


def _md_daily() -> int:
    raw = os.environ.get(_MD_DAILY_ENV)
    try:
        return max(1, int(raw)) if raw else _MD_DAILY_DEFAULT
    except ValueError:
        return _MD_DAILY_DEFAULT


def _neb_quest_daily() -> int:
    raw = os.environ.get(_NEB_QUEST_DAILY_ENV)
    try:
        return max(1, int(raw)) if raw else _NEB_QUEST_DAILY_DEFAULT
    except ValueError:
        return _NEB_QUEST_DAILY_DEFAULT


def _neb_global_daily() -> int:
    raw = os.environ.get(_NEB_GLOBAL_DAILY_ENV)
    try:
        return max(1, int(raw)) if raw else _NEB_GLOBAL_DAILY_DEFAULT
    except ValueError:
        return _NEB_GLOBAL_DAILY_DEFAULT


def _as_int_or_none(v: Any) -> int | None:
    """Coerce a relax-op requester id to int, tolerating a string id."""
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _vec(args: dict[str, Any], *keys: str, default: Any = None) -> Any:
    """Pull a 3-vector arg (list or comma string) as a numpy array.

    Accepts several alias keys (first present wins) so callers needn't chain
    ``a or b`` — numpy arrays are not truthy.
    """
    raw = default
    for key in keys:
        if key in args and args[key] is not None:
            raw = args[key]
            break
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = [float(x) for x in raw.replace(",", " ").split()]
    return np.asarray(raw, dtype=float)


def _build_cell(spec: dict[str, Any]) -> Cell:
    # An explicit ``null`` on an optional field means "absent → default"
    # (the same convention the ops layer follows for LLM-emitted JSON);
    # a non-number where a number is due is a retryable BadInput, never a
    # raw TypeError the caller surfaces as the refusal reason (gr681307).
    try:
        pbc = tuple(spec["pbc"]) if spec.get("pbc") is not None else (True, True, True)
        lattice = spec.get("lattice")
        if lattice is not None:
            return Cell(np.array(lattice, dtype=float), pbc)
        return Cell.from_lengths_angles(
            float(spec["a"]),
            float(spec["b"]),
            float(spec["c"]),
            float(spec["alpha"]) if spec.get("alpha") is not None else 90.0,
            float(spec["beta"]) if spec.get("beta") is not None else 90.0,
            float(spec["gamma"]) if spec.get("gamma") is not None else 90.0,
            pbc,
        )
    except KeyError as exc:
        raise BadInput(
            f"cell needs 'lattice' or a/b/c (missing {exc})",
            next="cell={'a':8.4,'b':8.4,'c':24,'pbc':[true,true,false]}",
        ) from None
    except (TypeError, ValueError) as exc:
        raise BadInput(
            f"cell fields must be numbers or number arrays — got {spec!r} ({exc})",
            next="cell={'a':8.4,'b':8.4,'c':24,'pbc':[true,true,false]}",
        ) from exc


#: Ops that establish the cell themselves, so a top-level ``cell`` is optional.
_CELL_ESTABLISHING_OPS = frozenset({"slab", "set_cell"})


def _ops_establish_cell(ops: Any) -> bool:
    """True if ``ops`` contains an op that seeds the cell (``slab``/``set_cell``)."""
    return isinstance(ops, list) and any(
        isinstance(o, dict) and o.get("op") in _CELL_ESTABLISHING_OPS for o in ops
    )


#: A minimal copy-pasteable ``put`` payload, shared by every raise that
#: refuses a malformed or cell-less spec so the fix is one call.
_PUT_EXAMPLE = 'create {"path": "structure/put", "id": "<slug>", "text": "{\\"cell\\":{\\"a\\":8.4,\\"b\\":8.4,\\"c\\":24,\\"pbc\\":[true,true,false]},\\"ops\\":[]}"}'


def _looks_like_cif(text: str | None) -> bool:
    """A ``text=`` body that is a CIF rather than the JSON payload: not a
    JSON object, with a ``data_`` block line. :func:`cif_to_scene` makes the
    real check and refuses a body that only looks the part."""
    if not text or text.lstrip().startswith(("{", "[")):
        return False
    return any(line.lstrip().startswith("data_") for line in text.splitlines())


def _payload(text: str | None, args: dict[str, Any] | None) -> dict[str, Any]:
    if args:
        return dict(args)
    if text and text.strip():
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as exc:
            raise BadInput(
                f"structure payload must be JSON: {exc}", next=_PUT_EXAMPLE
            ) from exc
        if not isinstance(obj, dict):
            raise BadInput(
                "structure payload must be a JSON object {cell, ops}",
                next=_PUT_EXAMPLE,
            )
        return obj
    return {}


# ── provenance / method-fingerprint guards (migration 0084) ──
#
# An imported design carries a ``struct_runs`` row with ``provenance =
# 'external'`` and a ``method`` fingerprint (functional/cutoff/spin/…) —
# it is a faithful mirror of a source dataset entry (OC20/OC22, Materials
# Project, …), not something we computed. Two consequences live here:
#
#   * the design stays read-only (``edit`` and ``put`` refuse — see the
#     ``_external_provenance`` guard); all work branches via ``derive``.
#   * an energy delta across two runs is only meaningful when both runs
#     share a method — mixing functionals/cutoffs, or an external energy
#     against a differently-modeled computed relax, is a category error,
#     not a real ΔE. ``guard_energy_comparable`` is the reusable check; no
#     ΔE surface exists in this handler yet, so it isn't wired to a verb —
#     a future one (pathway barriers, cross-run energy tables) should call
#     it before subtracting two energies.


def _format_method_fingerprint(method: Mapping[str, Any] | None) -> str:
    """Compact display of an external run's method fingerprint, e.g.
    ``PBE/500eV``. ``—`` when there's no fingerprint to show (a computed row,
    or an external row that somehow recorded none)."""
    if not method:
        return "—"
    parts: list[str] = []
    if "functional" in method:
        parts.append(str(method["functional"]))
    if "cutoff_eV" in method:
        parts.append(f"{method['cutoff_eV']}eV")
    if not parts:
        parts = [f"{k}={v}" for k, v in sorted(method.items())]
    return "/".join(parts)


def _describe_run_forces(forces: Mapping[str, Any] | None) -> str:
    """Compact ``view='runs'`` label for a run's ``forces`` payload (gripe
    161576) — ``approx (emt)`` for the cheap clean-rung estimate, ``yes
    (<source>)`` for a real emt/ml relax force, ``—`` when none was recorded."""
    if not forces or not forces.get("vectors"):
        return "—"
    source = forces.get("source") or "?"
    return f"approx ({source})" if forces.get("approx") else f"yes ({source})"


def _describe_run_method(run: Mapping[str, Any]) -> str:
    """Human-readable method label for one side of a ΔE comparison error —
    an external run's fingerprint (``PBE/500eV``), or a computed run's
    model (``model=mace``)."""
    if run.get("provenance") == "external":
        return _format_method_fingerprint(run.get("method"))
    return f"model={run.get('model') or '?'}"


def _method_key(run: Mapping[str, Any]) -> tuple[str, Any]:
    """The comparability key for a run's energy: two runs are
    only safely subtracted for a ΔE when this matches — the same computed
    model, or an identical external method fingerprint. Provenance alone
    isn't enough (two 'external' rows from different functionals still
    collide)."""
    if run.get("provenance") == "external":
        method = run.get("method") or {}
        return ("external", tuple(sorted(method.items())))
    return ("computed", run.get("model"))


# ── calculator identity (gripe 161576 remainder) ──
#
# Energetics surface everywhere (view='atom', pathway barriers) but never
# said WHAT produced the numbers. ``format_calc_identity`` is the one place
# that turns a struct_runs row into the compact "calc: …" label both
# view='atom' below and the pathway web explorer
# (precis_web.routes.refs._pathway_state_calc_identities) show — a shared
# pure function so the two surfaces can't drift on how they describe a run.

#: Keys worth surfacing from a computed run's ``params`` jsonb in the
#: ``calc:`` header — a hand-picked, load-bearing subset; most of what
#: lands in ``params`` today (e.g. ``cached``) is audit bookkeeping, not
#: part of the calculator's identity, and the column is otherwise a
#: free-form jsonb blob not worth dumping wholesale.
_CALC_PARAM_DIGEST_KEYS = (
    "steps",
    "fmax",
    "cutoff_eV",
    "kmesh",
    "spin",
    "cell",
    "dispersion",
)


def _format_params_digest(params: Mapping[str, Any] | None) -> str:
    """Comma-joined ``key=value`` for the few ``_CALC_PARAM_DIGEST_KEYS``
    present in ``params`` — ``''`` when none of them were recorded (most
    runs today carry an empty or near-empty ``params``, e.g. just
    ``{"cached": True}``, which isn't load-bearing enough to show here)."""
    if not params:
        return ""
    parts = [
        f"{k}={params[k]}" for k in _CALC_PARAM_DIGEST_KEYS if params.get(k) is not None
    ]
    return ", ".join(parts)


def format_calc_identity(run: Mapping[str, Any] | None) -> str | None:
    """Compact ``calc: …`` header naming what produced a run's numbers.

    A computed run (our relax/NEB pipeline, migration 0043) shows its
    ``model`` plus a short digest of the few load-bearing ``params``. An
    external row (an imported OC20/Materials Project entry, migration 0084)
    shows its method fingerprint (functional/cutoff/kmesh — whichever were
    recorded) plus an explicit ``external`` marker and its ``dataset_doi``
    when present, so an imported PBE energy is never mistaken for one we
    computed. ``None`` when ``run`` is ``None`` — no run row, no line, never
    invented.

    ``run`` is the plain ``{"provenance", "model", "params", "method"}``
    shape each call site assembles from its own ``struct_runs`` read."""
    if run is None:
        return None
    if run.get("provenance") == "external":
        method = run.get("method") or {}
        parts = []
        if method.get("functional"):
            parts.append(str(method["functional"]))
        if method.get("cutoff_eV") is not None:
            parts.append(f"{method['cutoff_eV']}eV")
        if method.get("kmesh"):
            parts.append(f"kmesh {method['kmesh']}")
        fingerprint = "/".join(parts) if parts else "?"
        doi = method.get("dataset_doi")
        tail = f"external — {doi}" if doi else "external"
        return f"calc: {fingerprint} — {tail}"
    model = run.get("model") or "?"
    digest = _format_params_digest(run.get("params"))
    return f"calc: {model}" + (f" ({digest})" if digest else "")


def guard_energy_comparable(run_a: Mapping[str, Any], run_b: Mapping[str, Any]) -> None:
    """Refuse a ΔE across two runs produced by different methods — mixing functionals/cutoffs, or an external dataset energy against
    a differently-modeled computed relax, is a category error, not a real
    energy difference.

    Geometry/graph comparisons (RMSD, bond formed/broken — ``view='diff'``)
    are method-agnostic and unaffected; this guard is only for scalar
    energy deltas. Raises :class:`BadInput` on a mismatch, returns silently
    on a match."""
    if _method_key(run_a) != _method_key(run_b):
        raise BadInput(
            "energies not comparable across methods: "
            f"{_describe_run_method(run_a)} vs {_describe_run_method(run_b)} "
            "— this ΔE is a category error",
            next="compare runs sharing a method/model, or use view='diff' "
            "for a method-agnostic geometry comparison",
        )


# ── on-demand hydrate from an external catalyst DB ──────────
#
# ``get(kind='structure', source='catalysis-hub', ...)`` is the "quest
# worker pokes around and pulls real substrates" surface: resolve a config
# from the source, first-touch hydrate it via the adapter into an ordinary
# (searchable, cited) ``structure`` ref through ``store.structure_import``
# (idempotent — T3), and a repeat lookup by the same ``config_id=`` is a
# cache hit with no refetch. Only ``catalysis-hub`` (T5) has a fetch layer
# wired today; a source with a registered *adapter* but no fetch layer
# raises a clear BadInput rather than silently doing nothing.

#: fetch_config's own filter kwargs, straight off the handler's args=.
_CATALYSIS_HUB_FILTER_KEYS = ("surface_composition", "facet", "first")

#: Best-effort ``q=`` parse for the common "<adsorbate> on <El><facet>"
#: phrasing (e.g. "NO on Pd(111)") — only used when no explicit filter arg
#: is given. Anything fancier is left to a future slice; this is a
#: convenience, not a query language.
_CATALYSIS_HUB_Q_RE = re.compile(r"\bon\s+([A-Za-z]{1,2})\s*\(?\s*(\d{1,3})\s*\)?")


def _resolve_catalysis_hub_filters(
    q: str | None, args: Mapping[str, Any]
) -> dict[str, Any]:
    """Map the handler's ``q=``/explicit filter args onto ``fetch_config``'s
    kwargs (``surface_composition=``/``facet=``/``first=``)."""
    filters: dict[str, Any] = {
        k: args[k] for k in _CATALYSIS_HUB_FILTER_KEYS if args.get(k) is not None
    }
    if not filters and q:
        m = _CATALYSIS_HUB_Q_RE.search(q)
        if m:
            filters["surface_composition"] = m.group(1).capitalize()
            filters["facet"] = m.group(2)
    return filters


# ── paper-provenance links (gr161577, structure → paper) ──────────────────
#
# Ordinary generic links (``link(kind='structure', target='paper:<slug>',
# rel='cites')`` — or any other registered relation) already carry a
# design's "why" — this is just the shared read side: pull the design's
# outbound links whose target is a paper, with the paper's title/DOI and
# the link's own rationale note (``links.meta['note']``, see
# ``StructureHandler.link``'s ``note=``).
#
# NB: a ``motivated-by`` relation reading better for this use-case doesn't
# exist yet — ``links.relation`` FKs against a seeded ``relations`` table
# (doesn't touch it), so minting it needs a migration. Deferred;
# ``cites``/``related-to``/``derived-from`` already cover the "why" today.
# Free-standing (not a method) so both the TOC (below) and the web detail
# route (``precis_web/routes/structure.py``) can call it without importing
# the handler class.


def paper_provenance_rows(store: LinksStore, ref_id: int) -> list[dict[str, str]]:
    """Paper-provenance links off a structure design: ``[{rel, paper, slug,
    doi, note}, ...]``, newest-link-first is not guaranteed — callers that
    care about order should sort. Empty list when there are none."""
    out_links = store.links_for(ref_id, direction="out")
    if not out_links:
        return []
    endpoints = store.fetch_refs_by_ids({lk.dst_ref_id for lk in out_links})
    rows: list[dict[str, str]] = []
    for lk in out_links:
        target = endpoints.get(lk.dst_ref_id)
        if target is None or target.kind != "paper":
            continue
        rows.append(
            {
                "rel": lk.relation,
                "paper": target.title or target.slug or str(target.id),
                "slug": target.slug or str(target.id),
                "doi": (target.meta or {}).get("doi") or "",
                "note": (lk.meta or {}).get("note") or "",
            }
        )
    return rows


def _kv_brief(d: Mapping[str, Any]) -> str:
    """``k=v`` pairs of a record section's scalar entries, in order."""
    return " ".join(
        f"{k}={v}" for k, v in d.items() if isinstance(v, str | int | float | bool)
    )


def _generator_params_brief(rec: Mapping[str, Any]) -> str:
    """The authored params of a ``meta['generated']`` record as one line.

    ``hexfold_scene`` keeps its normalized params under ``scene`` (a
    ``features`` list of dicts plus scene-level scalars), a workspace
    import under ``params``, and a spec generator's only params *are*
    the ``spec`` source — collapsed onto one line."""
    scene = rec.get("scene")
    if isinstance(scene, Mapping):
        parts = [
            _kv_brief(f) for f in scene.get("features") or () if isinstance(f, Mapping)
        ]
        rest = _kv_brief({k: v for k, v in scene.items() if k != "features"})
        if rest:
            parts.append(rest)
        joined = "; ".join(p for p in parts if p)
        if joined:
            return joined
    params = rec.get("params")
    if isinstance(params, Mapping) and params:
        return _kv_brief(params)
    spec = rec.get("spec")
    if isinstance(spec, str) and spec.strip():
        return " ".join(spec.split())
    return ""


def _generator_brief(rec: Any) -> str:
    """The structure search row's ``gen`` cell: the generator name plus
    the authored-params digest (``hexfold_scene rows=6 periods=8
    seams=++++++ strip_rows=4``), ``'—'`` for a design with no
    ``meta['generated']`` record (gr514060)."""
    if not isinstance(rec, Mapping) or not rec.get("generator"):
        return "—"
    brief = _generator_params_brief(rec)
    name = str(rec["generator"])
    if not brief:
        return name
    if len(brief) > 200:
        brief = brief[:197].rstrip() + "…"
    return f"{name} {brief}"


def _op_bad_input(exc: OpError) -> BadInput:
    """An op refusal as the handler's ``BadInput``: the op's own working
    example as ``next=`` when it carries one (gr547306), else the generic
    pointer to the op vocabulary."""
    return BadInput(
        f"op error: {exc}",
        next=exc.next
        or 'get {"path": "skill/get", "id": "precis-structure-help"} for the op vocabulary',
        options=exc.options,
    )


#: Harvest trust-stamp keys ``put(mode='trust')`` may correct (gr592893) —
#: exactly the ``*_trusted`` bool verdict stamps the quest harvest writes
#: onto a candidate's meta (``quest.compute.harvest_measures`` →
#: ``store.stamp_ref_meta``; the frontier re-reads them via
#: ``frontier._candidate_from_structure``). The door corrects ONE key per
#: call; geometry ops, ``tag`` and unrestricted meta writes stay unable to
#: touch these, so a correction is always an explicit, reasoned act.
_TRUST_STAMP_KEYS: frozenset[str] = frozenset(
    {"barrier_trusted", "selectivity_trusted", "kinetics_trusted"}
)

#: Meta key of the append-only audit list each correction extends — one
#: ``{key, from, to, reason, evidence, at}`` record per call (``at`` is a
#: UTC ``Z`` timestamp). A list of dicts, so the frontier's ``_numeric``
#: filter never ranks it; listed in ``frontier._META_NON_MEASURE`` for
#: clarity like the other structured stamps.
_TRUST_STAMP_LOG_KEY = "trust_stamp_log"

#: Bounds on the authored parts of a correction, so one call can't bloat
#: the audit log or a logbook chunk.
_TRUST_REASON_MAX = 2000
_TRUST_EVIDENCE_MAX = 500


class StructureHandler(Handler):
    #: args= keys each verb reads out of ``args`` (gr475332); dispatch
    #: rejects any other key. Keep in step with the verb bodies.
    ARGS: ClassVar[dict[str, ArgsSpec]] = {
        "put": ArgsSpec(
            {
                "cell",
                "ops",
                "description",
                "cif",
                "cif_url",
                "extxyz",
                "source",
                "config_id",
                # args={'derive_from': '<parent>', 'ops': [...]} — the
                # label-matched endpoint door (gr512126 slice 1). Left
                # undeclared at ship, it bounced off the dispatch args-key
                # gate — the pair gates' nexts point at it.
                "derive_from",
                # mode='rerun' only: ladder-rung override (default: the
                # candidate's highest completed rung), and the dispatch-time
                # seed list (default: the reaction config's pinned seeds).
                "tier",
                "seeds",
                # mode='neb' (gr512126 slice 3): the FS endpoint, the
                # engine knob set (structure.neb.NEB_DEFAULTS) and the
                # request context.
                "final",
                "fs",
                "model",
                "requested_by",
                "parent_id",
                "images",
                "path_seeds",
                "fmax",
                "max_steps",
                "retries",
                "tether",
                "optimizer",
                # mode='md' (gr606465): the rung pick plus the engine
                # knob set (structure.md.MD_DEFAULTS); model /
                # requested_by / parent_id are shared with mode='neb'
                # above.
                "fidelity",
                "temperature_k",
                "timestep_fs",
                "steps",
                "friction_per_fs",
                "traj_every",
                "rdf_rmax_A",
                "rdf_nbins",
                "seed",
                # mode='analyze' (gr592999): the descriptor spec for the
                # DFT single point — atom selectors plus the named-bond
                # COHP list and optional DFT knob overrides.
                "dopant",
                "surface",
                "bonds",
                "bond_cutoff",
                "dft",
                # mode='trust' (gr592893): the stamp payload
                # {'<trust_key>': bool|null, 'reason': ..., 'evidence': ...} —
                # the audited harvest trust-stamp correction door (null
                # performs an audited unset).
                "stamp",
                # mode='tc' (gr709908): the cheap-tier Tc estimator's
                # inputs — DOS at E_F per atom per eV, the Debye
                # temperature (or an explicit omega_log), optional
                # per-element ⟨I²⟩ overrides and a provenance note.
                "n_ef",
                "theta_d",
                "omega_log",
                "i2",
                "note",
            }
        ),
        "edit": ArgsSpec({"ops"}),
        "get": ArgsSpec(
            {
                "meta_key",
                "source",
                "q",
                "config_id",
                "surface_composition",
                "facet",
                "first",
                "atom",
                "center",
                "run",
                "radius",
                "element",
                "undercoordinated",
                "origin",
                "direction",
                "dir",
                "point",
                "normal",
                "n",
                "thickness",
                "a",
                "b",
                "from",
                "to",
                "max_size",
                "other",
                "vs",
                "support",
                "reach",
                # view='staircase': the picked point (``point`` doubles as
                # 'U,pH' there, gr489471)
                "U",
                "pH",
                # view='inspect' (precis.structure.inspectview.INSPECT_ARGS);
                # origin / radius / normal are shared with the nav views
                "probe",
                "target",
                "with",
                "axis",
                "pitch",
                "length",
                "profile_samples",
                "events",
                "nominal",
                "ratio",
                "method",
                "grid",
                "radii",
                "name",
                "fs",
                # view='md': args={'run': N, 'trajectory': true} dumps the
                # stored extXYZ frames (gr606465)
                "trajectory",
                # view='links' paging (gr627629)
                "limit",
                "cursor",
            }
        ),
    }

    #: atomic coordinates / CIF / edit ops: the agent-write secret gate (dispatch) skips this kind.
    stores_opaque_text: ClassVar[bool] = True
    #: ``edit(id=[...])`` refuses (gr514482): each id runs its ops plus
    #: the in-process preflight relax, and one transaction across every
    #: design's relax is too long — call edit once per design id.
    edit_id_list: ClassVar[str] = "refuse"

    spec: ClassVar[KindSpec] = KindSpec(
        kind="structure",
        title="Structure",
        description=(
            "Atomistic cell + bond-graph design. put creates/replaces "
            "from JSON {cell:{a,b,c,pbc}|{lattice,pbc}, ops:[...]} (cell optional "
            "when ops start with a `slab` bulk template), or from a CIF "
            "(the flat key cif=<text> or cif_url=<url>); edit applies "
            "more ops (slab/set_cell/add_atom/set_element/vacancy/displace/add_bond/"
            "remove_bond/constrain, plus eye/measure/unmark/remove_measure "
            "markers, plus the fragment-building ops "
            "ring/attach/import_fragment/from_smiles); "
            "get lists designs, shows a TOC (id=slug), or probes "
            "(view 'atom', 'neighborhood', 'bonds', 'find', 'validate' or 'markers', "
            "its own keys flat on the call); "
            "view='literature' assembles a deterministic paper-search query "
            "from the design's own composition/description (no LLM) and runs "
            "it against the paper corpus (gr161578); "
            'get {"path": "structure/get", "source": "catalysis-hub", '
            '"surface_composition": "<surface_composition>", "facet": "<facet>", '
            "\"config_id\": \"<config_id>\"} (or source 'qmof'|'core-mof' with "
            "config_id) on-demand hydrates a config from an "
            "external DB into a cited, read-only design "
            "(a repeat call by config_id is a cache hit, no refetch); "
            'get {"path": "structure/get", "id": "mp-<n>", '
            '"source": "materials-project"} does the '
            "same for a Materials Project bulk crystal (needs the "
            "PRECIS_MP_API_KEY secret); "
            "link relates designs (rel='derived-from') or papers that "
            "motivated the design (rel='cites', note='rationale…', "
            "gr161577; surfaced in the TOC's Provenance: section); "
            "delete soft-retires. "
            "Atom labels show the current element and number, e.g. Al7, "
            "with stable addresses like st123#7. "
            "Postgres-canonical, in-memory probes, no pixels. "
            "See precis-structure-help."
        ),
        supports_get=True,
        supports_put=True,
        supports_edit=True,
        supports_delete=True,
        supports_link=True,
        supports_search=True,
        supports_search_hits=True,
        is_numeric=False,
        id_required=False,
        placement="artifact",
        views=_VIEWS,
        # put(id=<slug-or-handle>, mode='rerun') is the deliberate-replay
        # door onto the quest compute lane (gr499904): re-dispatches the
        # candidate's autocatpath sim unchanged under a fresh nonce, linked
        # to the earlier result. See precis-quest-help / request_rerun.
        # mode='neb' queues one CI-NEB edge between two gated endpoints
        # (gr512126 slice 3) — _put_neb. mode='md' queues one NVT
        # Langevin MD run on the design (gr606465) — _put_md.
        # mode='analyze' mints one electronic_analysis job: a DFT single
        # point on the stored geometry stamping Bader/d-band/PDOS/COHP
        # descriptors (gr592999) — _put_analyze.
        # mode='trust' corrects one harvested trust stamp on the design's
        # meta, audited on the structure + the serving quest's logbook
        # (gr592893) — _put_trust.
        # mode='tc' is the cheap-tier phonon-mediated-Tc estimator
        # (gr709908): Hopfield–McMillan λ + Allen–Dynes T_c from caller-
        # supplied n_ef/θ_D — synchronous, stamps meta['last_tc'] so the
        # frontier row carries λ/Tc measures + mechanism evidence.
        modes=("rerun", "neb", "md", "analyze", "trust", "tc"),
    )

    def __init__(self, *, hub: Hub) -> None:
        if hub.store is None:
            raise InitError("structure: store required")
        self.store = hub.store
        self.embedder = hub.embedder

    # ── put ──────────────────────────────────────────────────────────
    def put(
        self,
        *,
        id: str | int | None = None,
        text: str | None = None,
        title: str | None = None,
        args: dict[str, Any] | None = None,
        normalize: bool = False,
        mode: str | None = None,
        **_kw: Any,
    ) -> Response:
        """``normalize=True`` rewrites the materialized scene into its
        periodic-symmetry canonical frame (:func:`precis.structure.canonical.
        normalize_scene`) right after ops are applied, before preflight/
        validation/save — quest candidates opt in so every stored candidate
        for a quest lives in one canonical frame and translation/rotation/
        mirror twins hash identically. Default off; existing callers
        (dispatch registry included) are unaffected.

        CIF import: ``args={'cif': <text>}`` or ``args={'cif_url': <url>}``
        (or a bare CIF body in ``text=``) builds the design from a CIF
        instead of ops — see :meth:`_put_cif`. extXYZ import:
        ``args={'extxyz': <text>}`` — the workspace atomic geometry format
        (per-atom ``label``/``maker`` columns) — :meth:`_put_extxyz`.

        ``mode='rerun'`` does not touch the design at all — it asks the quest
        compute lane for a deliberate replay of this candidate's autocatpath
        evaluation (:func:`precis.quest.compute.request_rerun`).

        ``mode='trust'`` corrects one harvested trust stamp on the design's
        meta (``barrier_trusted`` & co.) — or unsets it with an audited
        ``None`` — a row-locked, reversible bookkeeping act that never
        touches geometry, bumps the version or writes a revision; see
        :meth:`_put_trust`.

        ``mode='tc'`` stamps the cheap-tier Hopfield–McMillan/Allen–Dynes
        Tc estimate as ``meta['last_tc']`` — the mechanism evidence the
        frontier's flag and λ/Tc measures read; see :meth:`_put_tc`.

        ``args={'derive_from': '<parent>', 'ops': [...]}`` branches a NEW
        design (``id=``) off ``<parent>`` with the ops applied and the
        parent's atom labels kept — the label-matched-endpoint door
        (gr512126; :meth:`_put_derive` → :meth:`derive`)."""
        if mode == "rerun":
            return self._rerun(id=id, args=args)
        if mode == "neb":
            return self._put_neb(id=id, args=args)
        if mode == "md":
            return self._put_md(id=id, args=args)
        if mode == "analyze":
            return self._put_analyze(id=id, args=args)
        if mode == "trust":
            return self._put_trust(id=id, args=args)
        if mode == "tc":
            return self._put_tc(id=id, args=args)
        a = args or {}
        if a.get("derive_from") is not None:
            return self._put_derive(id=id, title=title, args=a)
        cif_text = a.get("cif")
        cif_url = a.get("cif_url")
        if (
            cif_text is None
            and cif_url is None
            and not set(a) - {"description"}
            and _looks_like_cif(text)
        ):
            cif_text = text
        if cif_text is not None or cif_url is not None:
            return self._put_cif(
                id=id,
                title=title,
                cif_text=cif_text,
                cif_url=cif_url,
                args=a,
                normalize=normalize,
            )
        if a.get("extxyz") is not None:
            return self._put_extxyz(
                id=id,
                title=title,
                extxyz_text=a["extxyz"],
                args=a,
                normalize=normalize,
            )
        if a.get("source") is not None or a.get("config_id") is not None:
            raise BadInput(
                "args source=/config_id= name a CIF import's source; they need "
                "args cif= or cif_url=",
                next='create {"path": "structure/put", "cif": "<CIF text>", "source": "core-mof", "config_id": "<refcode>"}',
            )
        if id is None or not str(id).strip():
            raise BadInput(
                'create {"path": "structure/put"} requires id= (the design slug)',
                next='create {"path": "structure/put", "id": "pd111", "text": "{\\"cell\\":{\\"a\\":8.4,\\"b\\":8.4,\\"c\\":24,\\"pbc\\":[true,true,false]},\\"ops\\":[]}"}',
            )
        slug = str(id).strip()
        existing = self.store.get_ref(kind="structure", id=slug)
        if existing is not None and self._external_provenance(existing.id) is not None:
            # An imported reference config is a read-only mirror:
            # `put` targeting its slug would overwrite the geometry in place via
            # structure_save's existing-branch while the external `struct_runs`
            # row keeps describing the old atoms — the same bypass `edit` guards.
            raise BadInput(
                "this is an imported reference config (provenance:external) "
                "— derive a variant instead of overwriting it in place",
                next=f"{render_verb('put', 'structure', id='<new-slug>', derive_from=slug, ops=[])}",
            )
        payload = _payload(text, args)
        ops = payload.get("ops") or []
        if not isinstance(ops, list):
            raise BadInput(
                'create {"path": "structure/put"} \'ops\' must be a list of op objects',
                next=_PUT_EXAMPLE,
            )
        cell_spec = payload.get("cell")
        if cell_spec is not None and not isinstance(cell_spec, dict):
            raise BadInput(
                f'create {{"path": "structure/put"}} \'cell\' must be an object '
                f"({{a, b, c, pbc}} or a 'lattice'), got {cell_spec!r}",
                next=_PUT_EXAMPLE,
            )
        if cell_spec is not None:
            scene = Scene(cell=_build_cell(cell_spec))
        elif _ops_establish_cell(ops):
            # A bulk template (`slab`) or a `set_cell` op provides the cell — the
            # placeholder is overwritten before any atom is placed.
            scene = Scene(cell=Cell(np.eye(3), (True, True, True)))
        else:
            raise BadInput(
                'create {"path": "structure/put"} payload needs a \'cell\' (or a '
                "cell-establishing op like 'slab')",
                next=_PUT_EXAMPLE,
            )
        relax_ops, import_echo = self._apply_ops_with_imports(scene, ops)
        res = self._run_ops(scene, relax_ops)
        if isinstance(res, _NeedsDispatch):
            # put must create the design before its job can have an owner.
            # Preparation itself is deferred just as for edit.
            relax_result: RelaxResult | None = res.preflight_result
            dispatch: _NeedsDispatch | None = res
        else:
            relax_result, dispatch = res, None
        if normalize:
            normalize_scene(scene)
        relax_summary = self._relax_summary(relax_result)
        version = (int(existing.meta.get("version", 0)) + 1) if existing else 1
        desc = str(payload.get("description") or "").strip()
        ttl = (title or slug).strip() or slug
        # Tier-0 preflight (gated, default off): reject before anything
        # persists — the prior version (none yet, for a fresh put) stands.
        # A passing verdict may still carry never-gating domain caveats
        # (gripe 285774) — echoed below, never dropped silently.
        preflight_caveats = _format_preflight_caveats(_run_preflight_gate(scene))
        with self.store.tx() as conn:
            ref, created = self.store.structure_save(
                slug=slug,
                title=ttl,
                scene=scene,
                version=version,
                card_text=self._card_text(
                    ttl,
                    scene,
                    desc,
                    label=self._recipe_label(
                        ops if isinstance(ops, list) else None,
                        {"composition": scene.composition()},
                    ),
                ),
                description=desc,
                relax_summary=relax_summary,
                conn=conn,
            )
            # The revision record (design-workbench slice 2) commits with
            # the version it describes. A put's ops built the whole scene
            # from nothing, so they ARE the delta from an empty design.
            record_revision(self.store, ref.id, rev=version, ops=list(ops), conn=conn)
        self._record_run(ref.id, relax_result, version)
        if dispatch is not None:
            dispatch.input_scene = pack_scene(scene)
            return self._with_echo(
                self._dispatch_relax(ref, version, dispatch),
                _combine_echo(import_echo, preflight_caveats),
            )
        _scene, handles = self.store.structure_load(ref.id)
        verb = "created" if created else "updated"
        return self._with_echo(
            self._toc_response(
                _scene, ref, handles, head_verb=verb, relax_summary=relax_summary
            ),
            _combine_echo(import_echo, preflight_caveats),
        )

    def _rerun(self, *, id: str | int | None, args: dict[str, Any] | None) -> Response:
        """``put(id=<slug-or-handle>, mode='rerun')``: ask the quest compute
        lane to re-run this candidate's autocatpath evaluation unchanged
        (:func:`precis.quest.compute.request_rerun` — mints a fresh,
        nonce-salted job tree linked to the earlier result; refuses while a
        run is in flight). ``args={'tier': 'screening'|'neb'|'verify'}``
        overrides the rung; default is the candidate's highest completed
        rung. ``args={'seeds': [<ints>]}`` picks the seed set this
        evaluation runs (gr508948 — multi-seed at dispatch time, e.g. fresh
        endpoint-agreement evidence); default is the reaction config's
        pinned seeds. The design itself is untouched — no cell/ops accepted
        here."""
        if id is None or not str(id).strip():
            raise BadInput(
                'create {"path": "structure/put", "mode": "rerun"} requires id= (the '
                "candidate slug or st<N> handle)",
                next='create {"path": "structure/put", "id": "st<N>", "mode": "rerun"}',
            )
        ref = resolve_live_slug_ref(self.store, kind="structure", id=str(id).strip())
        tier = (args or {}).get("tier")
        from precis.quest.compute import request_rerun

        note = request_rerun(
            self.store,
            int(ref.id),
            hub=self.hub,
            tier=str(tier) if tier else None,
            seeds=(args or {}).get("seeds"),
        )
        return Response(body=note)

    # ── mode='trust' ─────────────────────────────────────────────────
    def _put_trust(
        self, *, id: str | int | None, args: dict[str, Any] | None
    ) -> Response:
        """``put(id=<slug-or-handle>, mode='trust', args={'stamp': {...}})`` —
        the audited door for harvest trust-stamp corrections (gr592893).

        The quest harvest stamps bool verdicts (``barrier_trusted`` and its
        selectivity/kinetics siblings) onto a candidate structure's
        ``refs.meta``; the frontier reads them on its next pass, so a
        correction here takes effect immediately. Before this door the only
        routes to fix a wrong stamp were a prod SQL write (denied to
        sessions) or waiting for a repair job: ``edit`` takes geometry/bond
        ops only, ``tag`` cannot set meta, and an unrestricted meta write
        is refused at the dispatch gate.

        The stamp payload names ONE :data:`_TRUST_STAMP_KEYS` key whose
        value is a bool verdict — or ``None`` for an audited unset (below) —
        a required ``reason`` and an optional ``evidence`` string (e.g. a
        pathway handle like ``pw339066``), recorded verbatim. Every call:

        * stamps the key via :meth:`Store.trust_stamp_correct` — one
          row-locked read/append/stamp, so concurrent corrections serialize
          instead of overwriting each other's audit entries from stale
          snapshots (td625122 review). No geometry write, no version bump,
          no revision row — the design itself is untouched, so an imported
          reference config may be corrected too;
        * appends one ``{key, from, to, reason, evidence, at}`` record to
          the structure's append-only ``meta.trust_stamp_log`` — the audit
          trail that makes the act reversible (the receipt prints the exact
          reverse call);
        * with ``value=None``, performs the audited **unset**: the key is
          removed from meta (restoring absence — the reverse of stamping a
          previously unset key) and the log records ``to: None``. An unset
          on a key that isn't stamped refuses;
        * appends one ``decision`` entry to the logbook of every quest the
          structure serves (best-effort, isolated per quest — the structure
          audit lands even when a logbook append fails, and the receipt
          names the failed quests instead of reporting "no serving quest").

        This is deliberately NOT ``edit(mode='trust')``: that dispatch door
        is the generic graph trust state (confidence/origin on the ref, via
        revision trust_acts); these harvest stamps are a different axis —
        quest bookkeeping on meta, no revision.
        """
        call = 'create {"path": "structure/put", "id": "<slug>", "mode": "trust", "stamp": {"barrier_trusted": false, "reason": "why", "evidence": "pw<N>"}}'
        if id is None or not str(id).strip():
            raise BadInput(
                'create {"path": "structure/put", "mode": "trust"} requires id= (the '
                "design slug or st<N> handle)",
                next=call,
            )
        ref = resolve_live_slug_ref(self.store, kind="structure", id=str(id).strip())
        payload = (args or {}).get("stamp")
        if not isinstance(payload, dict):
            raise BadInput(
                "mode='trust' needs args={'stamp': {...}} — one trust key, "
                "a reason, optional evidence",
                next=call,
            )
        unknown = sorted(set(payload) - _TRUST_STAMP_KEYS - {"reason", "evidence"})
        if unknown:
            raise BadInput(
                f"stamp payload keys {unknown!r} not accepted",
                options=[*_TRUST_STAMP_KEYS, "reason", "evidence"],
            )
        keys = [k for k in payload if k in _TRUST_STAMP_KEYS]
        if not keys:
            raise BadInput(
                "mode='trust' names one trust-stamp key to correct",
                options=sorted(_TRUST_STAMP_KEYS),
                next=call,
            )
        if len(keys) > 1:
            raise BadInput(
                f"one trust-stamp key per call, got {sorted(keys)}",
                next="issue one mode='trust' call per key",
            )
        key = keys[0]
        value = payload[key]
        unset = value is None
        if not unset and not isinstance(value, bool):
            raise BadInput(
                f"{key} takes a bool trust verdict, or null to unset — got {value!r}",
                next=call,
            )
        reason = str(payload.get("reason") or "").strip()
        if not reason:
            raise BadInput(
                "a trust-stamp correction is an explicit act: give a reason",
                next=call,
            )
        if len(reason) > _TRUST_REASON_MAX:
            raise BadInput(
                f"reason runs {len(reason)} chars (max {_TRUST_REASON_MAX})",
                next="state the decisive evidence in a sentence",
            )
        evidence = str(payload.get("evidence") or "").strip() or None
        if evidence is not None and len(evidence) > _TRUST_EVIDENCE_MAX:
            raise BadInput(
                f"evidence runs {len(evidence)} chars (max {_TRUST_EVIDENCE_MAX})",
                next="pass a handle or short citation, e.g. 'pw339066'",
            )

        handle = handle_registry.try_format("structure", ref.id, chunk=False) or str(
            ref.slug
        )
        name = (ref.title or "").splitlines()[0] if ref.title else handle
        at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        # One row-locked transaction: prior + append + stamp can't interleave.
        prior, entry_count = self.store.trust_stamp_correct(
            ref.id,
            key,
            value,
            log_key=_TRUST_STAMP_LOG_KEY,
            reason=reason,
            evidence=evidence,
            at=at,
        )

        to_txt = "unset" if unset else repr(value)
        ev_txt = f" (evidence: {evidence})" if evidence else ""
        logbook_line = (
            f"trust-stamp correction on [{handle}] ({name}): "
            f"{key} {prior!r} -> {to_txt} — {reason}{ev_txt}"
        )
        logged: list[str] = []
        failed: list[str] = []
        from precis.quest.logbook import append_entry

        for link in self.store.links_for(ref.id, direction="out", relation="serves"):
            quest_id = int(link.dst_ref_id)
            try:
                entry_no = append_entry(
                    self.store,
                    quest_id,
                    text=logbook_line,
                    entry_type="decision",
                    by="agent",
                )
                logged.append(f"qu{quest_id}~{entry_no - 1}")
            except Exception:
                log.exception(
                    "mode='trust': quest %s logbook append failed for st%s",
                    quest_id,
                    ref.id,
                )
                failed.append(f"qu{quest_id}")
        lines = [
            f"trust-stamp: {handle} {key}: {prior!r} -> {to_txt}",
            f"reason: {reason}{ev_txt}",
            f"audit: {_TRUST_STAMP_LOG_KEY} entry #{entry_count} at {at}",
        ]
        if logged:
            lines.append(f"quest logbook: {', '.join(logged)} (decision)")
        if failed:
            lines.append(
                f"quest logbook: append FAILED for {', '.join(failed)} (see server "
                f"log) — the structure audit ({_TRUST_STAMP_LOG_KEY}) carries "
                "the record"
            )
        if not logged and not failed:
            lines.append(
                "quest logbook: no serving quest linked — the structure audit "
                f"({_TRUST_STAMP_LOG_KEY}) carries the record"
            )
        if unset or isinstance(prior, bool):
            lines.append(
                f"reverse: {render_verb('put', 'structure', id=handle, mode='trust', args={'stamp': {key: prior, 'reason': 'why'}})}"
            )
        else:
            lines.append(
                f"reverse: {render_verb('put', 'structure', id=handle, mode='trust', args={'stamp': {key: None, 'reason': 'why'}})}"
                " — unsets the key"
            )
        return Response(body="\n".join(lines))

    # ── mode='tc' ────────────────────────────────────────────────────

    _TC_ARGS = frozenset({"n_ef", "theta_d", "omega_log", "i2", "note"})
    _TC_NOTE_MAX = 500

    def _put_tc(self, *, id: str | int | None, args: dict[str, Any] | None) -> Response:
        """``put(id=<slug-or-handle>, mode='tc', args={'n_ef': <f>,
        'theta_d': <K>})`` — the cheap-tier phonon-mediated-Tc estimate
        (gr709908), stamped as mechanism evidence onto the design.

        Synchronous, no job: :func:`precis.structure.tc.tc_estimate`
        computes Hopfield–McMillan λ from the caller-supplied ``n_ef``
        (DOS at E_F per atom per eV, both spins — read off the DFT run)
        and ``theta_d`` (a Debye temperature in K from elastic constants
        via the Anderson average-velocity formula, or Γ-point phonons;
        ``omega_log`` overrides the ω_log ≈ 0.75·θ_D shortcut when a
        better phonon moment exists), then Allen–Dynes T_c at μ* = 0.10
        and 0.13 with an explicit lo→hi band (the per-element ⟨I²⟩ table
        *is* the uncertainty model, ≈ factor 2). ``i2={'Nb': [lo, hi]}``
        or ``{'Nb': v}`` overrides a table entry; ``note`` is a
        provenance string (e.g. ``'n_ef from electronic run r45'``).

        The stamp is the same versioned contract as ``last_electronic``:
        ``meta['last_tc']`` describes only the version it was computed
        against, so an edit bumps the version and the frontier's
        ``mechanism_evidence`` flag / tc measures stop claiming it. The
        receipt is the one row — λ, ω_log, T_c, band, verdict — the
        quest's mechanism rubric leg reads.
        """
        call = 'create {"path": "structure/put", "id": "<slug>", "mode": "tc", "n_ef": "<states/eV/atom>", "theta_d": "<K>"}'
        if id is None or not str(id).strip():
            raise BadInput(
                'create {"path": "structure/put", "mode": "tc"} requires id= (the '
                "design slug or st<N> handle)",
                next=call,
            )
        a = args or {}
        unknown = sorted(set(a) - self._TC_ARGS)
        if unknown:
            raise BadInput(
                f"mode='tc' args: unknown key(s) {unknown}",
                next=f"the estimator knobs are {sorted(self._TC_ARGS)}",
            )

        def _num(key: str, *, exclusive_floor: bool) -> float | None:
            raw = a.get(key)
            if raw is None:
                return None
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise BadInput(
                    f"mode='tc' args.{key} must be a number, got {raw!r}",
                    next=call,
                )
            v = float(raw)
            if not math.isfinite(v) or (v <= 0.0 if exclusive_floor else v < 0.0):
                op = ">" if exclusive_floor else ">="
                raise BadInput(
                    f"mode='tc' args.{key} must be {op} 0, got {v}",
                    next=call,
                )
            return v

        n_ef = _num("n_ef", exclusive_floor=False)
        if n_ef is None:
            raise BadInput(
                "mode='tc' needs args.n_ef — the DOS at the Fermi level, "
                "per atom per eV (both spins), from the DFT run",
                next=call,
            )
        theta_d = _num("theta_d", exclusive_floor=True)
        omega_log = _num("omega_log", exclusive_floor=True)
        if theta_d is None and omega_log is None:
            raise BadInput(
                "mode='tc' needs args.theta_d (Debye temperature, K — "
                "Anderson average-velocity from elastic constants, or "
                "Γ-point phonons) or args.omega_log directly",
                next=call,
            )
        i2 = a.get("i2")
        if i2 is not None and not isinstance(i2, dict):
            raise BadInput(
                "mode='tc' args.i2 must be an object mapping element "
                "symbols to ⟨I²⟩ in eV/Å² — a number or a [lo, hi] pair",
                next=call,
            )
        note_raw = a.get("note")
        note = str(note_raw).strip() if note_raw is not None else ""
        if len(note) > self._TC_NOTE_MAX:
            raise BadInput(
                f"note runs {len(note)} chars (max {self._TC_NOTE_MAX})",
                next="name the run/source the inputs came from, e.g. "
                "'n_ef from electronic run r45'",
            )

        ref = resolve_live_slug_ref(self.store, kind="structure", id=str(id).strip())
        scene, _ = self.store.structure_load(ref.id)
        if not scene.atoms:
            raise BadInput(
                "mode='tc': the design has no atoms — nothing to "
                "estimate a coupling on",
                next="author atoms first, then estimate",
            )
        version = int((ref.meta or {}).get("version", 0))
        composition = Counter(atom.element for atom in scene.atoms.values())

        from precis.structure.tc import tc_estimate

        try:
            est = tc_estimate(
                n_ef=n_ef,
                theta_d_k=theta_d,
                omega_log_k=omega_log,
                composition=dict(composition),
                i2=i2,
            )
        except (ValueError, TypeError) as exc:
            raise BadInput(f"mode='tc' rejected its inputs: {exc}", next=call) from exc
        at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        stamp = {
            "on_version": version,
            "lambda_ep": round(est.lambda_ep, 4),
            "lambda_band": [round(v, 4) for v in est.lambda_band],
            "omega_log_k": round(est.omega_log_k, 2),
            "tc_k": round(est.tc_k, 4),
            "tc_k_mu013": round(est.tc_k_mu013, 4),
            "tc_band_k": [round(v, 4) for v in est.tc_band_k],
            "verdict": est.verdict,
            "n_ef": n_ef,
            "theta_d_k": theta_d,
            **({"note": note} if note else {}),
            **({"i2_fallback": list(est.i2_fallback)} if est.i2_fallback else {}),
            "at": at,
        }
        stamped = self.store.structure_stamp_tc(
            ref.id, on_version=version, summary=stamp
        )
        if stamped == 0:
            raise Internal(
                "mode='tc': the design's version moved under the call — "
                "the stamp refused superseded geometry; rerun mode='tc'",
                next=call,
            )

        handle = handle_registry.try_format("structure", ref.id, chunk=False) or str(
            ref.slug
        )
        name = (ref.title or "").splitlines()[0] if ref.title else handle
        logbook_inputs = (
            f"θ_D={theta_d:g} K" if theta_d is not None else f"ω_log={omega_log:g} K"
        )
        logbook_line = (
            f"tc estimate on [{handle}] ({name}): "
            f"lambda_ep={est.lambda_ep:.3f} [{est.lambda_band[0]:.3f}–"
            f"{est.lambda_band[1]:.3f}], omega_log={est.omega_log_k:.0f} K, "
            f"Tc(μ*0.10)={est.tc_k:.2f} K [{est.tc_band_k[0]:.2f}–"
            f"{est.tc_band_k[1]:.2f}] — {est.verdict} "
            f"(n_ef={n_ef:g}, {logbook_inputs}; cheap-tier estimate, "
            "hypothesis-generating)"
        )
        logged: list[str] = []
        failed: list[str] = []
        from precis.quest.logbook import append_entry

        for link in self.store.links_for(ref.id, direction="out", relation="serves"):
            quest_id = int(link.dst_ref_id)
            try:
                entry_no = append_entry(
                    self.store,
                    quest_id,
                    text=logbook_line,
                    entry_type="result",
                    by="agent",
                )
                logged.append(f"qu{quest_id}~{entry_no - 1}")
            except Exception:
                log.exception(
                    "mode='tc': quest %s logbook append failed for st%s",
                    quest_id,
                    ref.id,
                )
                failed.append(f"qu{quest_id}")

        fb = (
            f"; ⟨I²⟩ fallback table entry for {', '.join(est.i2_fallback)}"
            if est.i2_fallback
            else ""
        )
        lines = [
            f"tc estimate: {handle} {name} (cheap tier — Hopfield–McMillan "
            "λ + Allen–Dynes; hypothesis-generating, not a DFPT measurement)",
            f"  lambda_ep = {est.lambda_ep:.3f} "
            f"[{est.lambda_band[0]:.3f}–{est.lambda_band[1]:.3f}]",
            f"  omega_log = {est.omega_log_k:.1f} K"
            + (f" (0.75·θ_D={theta_d:g} K)" if theta_d is not None else ""),
            f"  Tc = {est.tc_k:.2f} K at μ*=0.10 "
            f"[{est.tc_band_k[0]:.2f}–{est.tc_band_k[1]:.2f} K]; "
            f"{est.tc_k_mu013:.2f} K at μ*=0.13",
            f"  verdict: {est.verdict}",
            f"inputs: n_ef={n_ef:g} states/eV/atom"
            + (f", θ_D={theta_d:g} K" if theta_d is not None else "")
            + (f", ω_log={omega_log:g} K" if omega_log is not None else "")
            + fb
            + (f"; note: {note}" if note else ""),
            f"stamped meta.last_tc on version {version} — the frontier row "
            "now carries lambda_ep/tc_k measures and 'mechanism evidence: "
            "present'; an edit retires it with the geometry",
        ]
        if logged:
            lines.append(f"quest logbook: {', '.join(logged)} (result)")
        if failed:
            lines.append(
                f"quest logbook: append FAILED for {', '.join(failed)} (see "
                "server log) — the meta.last_tc stamp carries the record"
            )
        return Response(body="\n".join(lines))

    def _put_cif(
        self,
        *,
        id: str | int | None,
        title: str | None,
        cif_text: Any,
        cif_url: Any,
        args: dict[str, Any],
        normalize: bool = False,
    ) -> Response:
        """Create a design from a CIF (text, or a URL fetched through
        ``safe_get``). No ``source=``: an ordinary editable design under
        ``id=``, with no external run. ``source='qmof'|'core-mof'`` plus
        ``config_id=``: the record goes through that source's adapter and
        ``store.structure_import``, so it lands read-only with an external
        run under the import slug; ``id=`` is refused there because the
        import picks the slug. A named-source put never overwrites an
        already-imported ``(source, config_id)`` (that would rewrite a real
        reference record with caller geometry), and its method fingerprint
        records that the caller supplied the CIF.

        The Tier-0 preflight gate is not run: preflight gates authored
        candidates before an MLIP spend, and an imported CIF is reference
        geometry, not a proposal. (Preflight itself no longer assumes a
        slab — a 3D-periodic non-slab cell is classified as bulk and judged
        on packing, gr736332.)"""
        if cif_text is not None and cif_url is not None:
            raise BadInput(
                'create {"path": "structure/put"} takes args cif= or cif_url=, not both',
                next="drop one of args cif= / cif_url=",
            )
        if cif_text is not None and not isinstance(cif_text, str):
            raise BadInput(
                "args cif= must be the CIF text as a string",
                next='create {"path": "structure/put", "id": "<slug>", "cif": "<CIF text>"}',
            )
        source = args.get("source")
        source = str(source).strip().lower() if source is not None else None
        config_id = str(args.get("config_id") or "").strip() or None
        if source is not None:
            if source not in mof.CIF_ADAPTERS:
                raise BadInput(
                    f"no CIF adapter for source {source!r}",
                    next="omit source= for an ordinary design, or use one of "
                    f"{', '.join(mof.CIF_ADAPTERS)}",
                    options=list(mof.CIF_ADAPTERS),
                )
            if config_id is None:
                raise BadInput(
                    f"a {source} import needs config_id= (the record id)",
                    next=f"{render_verb('put', 'structure', cif='<CIF text>', source=source, config_id='<id>')}",
                )
            if id is not None and str(id).strip():
                raise BadInput(
                    f"a {source} import picks its own slug from config_id=; "
                    "id= is not used",
                    next="drop id= and keep source= / config_id=",
                )
            if self.store.find_ref_by_identifier(source, config_id, kind="structure"):
                raise BadInput(
                    f"{source} record {config_id!r} is already imported; a put "
                    "does not overwrite a reference record",
                    next=f"{render_verb('get', 'structure', source=source, config_id=config_id)}"
                    f", or put the CIF under your "
                    "own id= without source=",
                )
        elif id is None or not str(id).strip():
            raise BadInput(
                'create {"path": "structure/put"} with a CIF requires id= (the design slug)',
                next='create {"path": "structure/put", "id": "<slug>", "cif": "<CIF text>"}',
            )
        if cif_url is not None:
            url = str(cif_url).strip()
            if not url.lower().startswith(("http://", "https://")):
                raise BadInput(
                    f"args cif_url= must be an http(s) URL, got {url!r}",
                    next='create {"path": "structure/put", "id": "<slug>", "cif_url": "https://…/x.cif"}',
                )
            import httpx

            try:
                cif_text = fetch_cif_url(url)
            except CifRefused as exc:
                raise BadInput(str(exc), next=exc.next) from exc
            except httpx.HTTPError as exc:
                raise Upstream(
                    f"fetching {url} failed: {exc}",
                    next='retry in a minute, or pass the CIF text as "cif": "<cif>"',
                ) from exc
        else:
            url = None
        try:
            if source is not None:
                adapter_fn = get_adapter(source)
                scene, run, ext_id = adapter_fn(
                    {
                        "id": config_id,
                        "cif_text": cif_text,
                        "method": {"geometry_supplied_by": "put"},
                    }
                )
            else:
                scene = cif_to_scene(cif_text)
        except CifRefused as exc:
            raise BadInput(str(exc), next=exc.next) from exc
        except CifUnsupported as exc:
            raise Unsupported(
                str(exc), next="install it:  pip install 'precis-mcp[dft]'"
            ) from exc
        if source is not None:
            ref_id = self.store.structure_import(scene, run, ext_id)
            return self._render_hydrated(
                [(ref_id, ext_id.dataset, ext_id.config_id, run.method)],
                cached=False,
                note=None if run.energy is not None else "no energy (geometry only)",
            )
        slug = str(id).strip()
        existing = self.store.get_ref(kind="structure", id=slug)
        if existing is not None and self._external_provenance(existing.id) is not None:
            raise BadInput(
                "this is an imported reference config (provenance:external) "
                "— derive a variant instead of overwriting it in place",
                next=f"{render_verb('put', 'structure', id='<new-slug>', derive_from=slug, ops=[])}",
            )
        if normalize:
            normalize_scene(scene)
        version = (int(existing.meta.get("version", 0)) + 1) if existing else 1
        desc = str(args.get("description") or "").strip()
        ttl = (title or slug).strip() or slug
        op: dict[str, Any] = {"op": "import_cif", "natoms": len(scene.atoms)}
        if url is not None:
            op["url"] = url
        with self.store.tx() as conn:
            ref, created = self.store.structure_save(
                slug=slug,
                title=ttl,
                scene=scene,
                version=version,
                card_text=self._card_text(ttl, scene, desc),
                description=desc,
                conn=conn,
            )
            record_revision(self.store, ref.id, rev=version, ops=[op], conn=conn)
        _scene, handles = self.store.structure_load(ref.id)
        return self._toc_response(
            _scene, ref, handles, head_verb="created" if created else "updated"
        )

    def _put_extxyz(
        self,
        *,
        id: str | int | None,
        title: str | None,
        extxyz_text: Any,
        args: dict[str, Any],
        normalize: bool = False,
    ) -> Response:
        """Create a design from extXYZ text — the workspace atomic
        geometry format (structure-workspaces slice 0,
        :func:`precis.structure.importers.extxyz.extxyz_to_scene`): the
        ``label``/``maker`` per-atom columns land on the structure rows.
        No ``source=``/URL path — this is the plain editable-design door
        beside ``_put_cif``'s no-source half."""
        if not isinstance(extxyz_text, str):
            raise BadInput(
                "args extxyz= must be the extXYZ text as a string",
                next='create {"path": "structure/put", "id": "<slug>", "extxyz": "<extxyz text>"}',
            )
        if id is None or not str(id).strip():
            raise BadInput(
                'create {"path": "structure/put"} with extXYZ requires id= (the design slug)',
                next='create {"path": "structure/put", "id": "<slug>", "extxyz": "<extxyz text>"}',
            )
        scene = extxyz_to_scene(extxyz_text)
        slug = str(id).strip()
        existing = self.store.get_ref(kind="structure", id=slug)
        if existing is not None and self._external_provenance(existing.id) is not None:
            raise BadInput(
                "this is an imported reference config (provenance:external) "
                "— derive a variant instead of overwriting it in place",
                next=f"{render_verb('put', 'structure', id='<new-slug>', derive_from=slug, ops=[])}",
            )
        if normalize:
            normalize_scene(scene)
        version = (int(existing.meta.get("version", 0)) + 1) if existing else 1
        desc = str(args.get("description") or "").strip()
        ttl = (title or slug).strip() or slug
        with self.store.tx() as conn:
            ref, created = self.store.structure_save(
                slug=slug,
                title=ttl,
                scene=scene,
                version=version,
                card_text=self._card_text(ttl, scene, desc),
                description=desc,
                conn=conn,
            )
            record_revision(
                self.store,
                ref.id,
                rev=version,
                ops=[{"op": "import_extxyz", "natoms": len(scene.atoms)}],
                conn=conn,
            )
        _scene, handles = self.store.structure_load(ref.id)
        return self._toc_response(
            _scene, ref, handles, head_verb="created" if created else "updated"
        )

    # ── edit ─────────────────────────────────────────────────────────
    def edit(
        self,
        *,
        id: str | int | None = None,
        ops: list[dict[str, Any]] | None = None,
        text: str | None = None,
        args: dict[str, Any] | None = None,
        dry_run: bool | str | None = None,
        turn: str | None = None,
        **_kw: Any,
    ) -> Response:
        """``turn`` is the workbench chat turn this edit came from
        (``<conv-slug>~<block ordinal>``, :mod:`precis_web.design_turn`),
        stamped onto the revision row; ``None`` for every other caller."""
        # Preview mutates only the in-memory scene. It shares relax routing
        # and upfront validation with apply, then renders the scene before
        # any relax, job mint, or save.
        dry_mode = normalize_dry_run(dry_run)
        if id is None or not str(id).strip():
            raise BadInput(
                'create {"path": "structure/edit"} requires id= (the design slug)',
                next='get {"path": "structure/get"} to list designs',
            )
        ref = resolve_live_slug_ref(self.store, kind="structure", id=str(id).strip())
        if self._external_provenance(ref.id) is not None:
            raise BadInput(
                "this is an imported reference config (provenance:external) "
                "— derive a variant instead of editing it in place",
                next=f"{render_verb('put', 'structure', id='<new-slug>', derive_from=ref.slug, ops=[])}",
            )
        op_list = ops
        if op_list is None:
            payload = _payload(text, args)
            op_list = payload.get("ops", payload if isinstance(payload, list) else [])
        if not op_list:
            raise BadInput(
                'create {"path": "structure/edit"} requires ops=',
                next='create {"path": "structure/edit", "id": "pd111", "ops": [{"op": "add_atom_site", "element": "O", "site": {"type": "fcc"}}]}',
            )
        version = self.store.structure_version(ref.id)
        scene, handles = self.store.structure_load(ref.id)
        if self.store.structure_version(ref.id) != version:
            raise BadInput(
                "structure changed while loading the edit input",
                next="retry the edit on the current structure",
            )
        relax_ops, import_echo = self._apply_ops_with_imports(scene, op_list)
        if dry_mode is not None:
            # Preview the post-op scene as a TOC — the same "what you just
            # made" echo the save path emits — plus one line naming the
            # relax tail's route when ops carried a relax rung.
            echo = import_echo
            if relax_ops:
                ro = relax_ops[-1]
                fidelity = str(ro.get("fidelity", "clean"))
                _, model, _, _, dispersion = _relax_options(ro, scene, fidelity)
                would_dispatch, cause = _relax_would_dispatch(
                    fidelity, model, dispersion=dispersion
                )
                if would_dispatch:
                    try:
                        self._validate_relax_dispatch(
                            scene,
                            ro,
                            dispersion=dispersion,
                            structure_id=ref.id,
                            cause=cause,
                        )
                    except Unsupported as exc:
                        relax_line = f"applying would refuse this relax — {exc}"
                    else:
                        relax_line = (
                            "applying would dispatch a struct_relax job for "
                            f"fidelity {fidelity!r}"
                        )
                else:
                    relax_line = (
                        f"applying would run a {fidelity!r} relax inline "
                        "(not run in this preview)"
                    )
                echo = _combine_echo(echo, relax_line)
            return self._with_echo(
                self._toc_response(
                    scene,
                    ref,
                    handles,
                    head_verb="preview (dry run — nothing saved)",
                    preview=True,
                ),
                echo,
            )
        res = self._run_ops(scene, relax_ops, structure_id=ref.id)
        if isinstance(res, _NeedsDispatch):
            return self._with_echo(
                self._dispatch_relax(ref, version, res, ops=op_list, turn=turn),
                import_echo,
            )
        relax_result = res
        relax_summary = self._relax_summary(relax_result)
        version = self.store.structure_version(ref.id) + 1
        desc = str((ref.meta or {}).get("description") or "").strip()
        ttl = ref.title or str(ref.slug)
        # Tier-0 preflight (gated, default off): reject before this new
        # version commits — the prior version stands (transactional undo).
        # A passing verdict may still carry never-gating domain caveats
        # (gripe 285774) — echoed below, never dropped silently.
        with phase(ref.id, "mlip_preflight_gate"):
            preflight_caveats = _format_preflight_caveats(_run_preflight_gate(scene))
        with phase(ref.id, "structure_save"):
            with self.store.tx() as conn:
                self.store.structure_save(
                    slug=str(ref.slug),
                    title=ttl,
                    scene=scene,
                    version=version,
                    card_text=self._card_text(
                        ttl,
                        scene,
                        desc,
                        label=self._recipe_label(
                            self._recorded_recipe(ref.id) + list(op_list),
                            {"composition": scene.composition()},
                        ),
                    ),
                    description=desc,
                    relax_summary=relax_summary,
                    conn=conn,
                )
                # Same transaction as the save: the version and its record are
                # one fact (design-workbench slice 2).
                record_revision(
                    self.store,
                    ref.id,
                    rev=version,
                    ops=list(op_list),
                    turn=turn,
                    conn=conn,
                )
        with phase(ref.id, "record_run"):
            self._record_run(ref.id, relax_result, version)
        _scene, handles = self.store.structure_load(ref.id)
        response = self._toc_response(
            _scene, ref, handles, head_verb="edited", relax_summary=relax_summary
        )
        if relax_result is not None:
            response = RelaxResponse(
                body=response.body, ref_id=ref.id, on_version=version
            )
        return self._with_echo(
            response,
            _combine_echo(import_echo, preflight_caveats),
        )

    def _put_derive(
        self,
        *,
        id: str | int | None,
        title: str | None,
        args: dict[str, Any],
    ) -> Response:
        """``put(kind='structure', id='<new-slug>', args={'derive_from':
        '<parent>', 'ops': [...]})`` — the MCP door onto :meth:`derive`
        (gr512126): branch a new design off a parent, keeping the parent's
        atom labels, so the new design can be a label-matched NEB endpoint
        partner. ``id=`` is the NEW slug; ``derive_from`` is the parent."""
        slug = str(id).strip() if id is not None else ""
        call = 'create {"path": "structure/put", "id": "<new-slug>", "derive_from": "<parent-slug>", "ops": []}'
        if not slug:
            raise BadInput(
                'create {"path": "structure/put", "derive_from": "<parent-slug>"} requires id= '
                "(the NEW design's slug — the parent goes in derive_from=)",
                next=call,
            )
        parent_slug = str(args.get("derive_from") or "").strip()
        if not parent_slug:
            raise BadInput(
                "args 'derive_from' needs the parent design's slug",
                next=call,
            )
        if self.store.get_ref(kind="structure", id=slug) is not None:
            raise BadInput(
                f"design {slug!r} already exists",
                next=f"{render_verb('put', 'structure', id=(slug + '-2'), derive_from=parent_slug, ops=[])}",
            )
        ops = args.get("ops") or []
        if not isinstance(ops, list):
            raise BadInput(
                "args 'ops' must be a list of op objects",
                next='"derive_from": "<parent>", "ops": [{"op": "<op>"}]',
            )
        return self.derive(id=parent_slug, to=slug, ops=ops, title=title)

    # ── derive ───────────────────────────────────────────────────────
    def derive(
        self,
        *,
        id: str | int,
        to: str,
        ops: list[dict[str, Any]] | None = None,
        title: str | None = None,
    ) -> Response:
        """Branch a **new** design ``to`` from ``id`` with ``ops`` applied, linked
        ``derived-from`` the parent (bundle — the instruction-box Apply; over
        MCP this is ``put(id=<new-slug>, args={'derive_from': <parent>})``).

        The parent is untouched, so a before/after ``view='diff'`` works. Applies
        graph/marker ops only — a relax is a separate compute step, never part of
        a proposal. The parent's markers carry over (they live on the scene).
        The ack names whether the atom label set survived the ops — labels
        preserved means the child is pairable with the parent as an endpoint
        pair; a changed atom set is not."""
        parent = resolve_live_slug_ref(self.store, kind="structure", id=str(id).strip())
        to_slug = str(to).strip()
        if not to_slug:
            raise BadInput(
                "derive requires to= (the new design slug)",
                next='create {"path": "structure/put", "id": "<new-slug>", "derive_from": "<parent-slug>", "ops": []}',
            )
        if self.store.get_ref(kind="structure", id=to_slug) is not None:
            raise BadInput(
                f"design {to_slug!r} already exists",
                next="pick a fresh slug for the derived design",
            )
        scene, _ = self.store.structure_load(parent.id)
        parent_labels = set(scene.atoms)
        op_list = ops or []
        if any(isinstance(o, dict) and o.get("op") == "relax" for o in op_list):
            raise BadInput(
                "derive applies graph/marker ops only (no relax)",
                next="drop the relax op, then relax the derived design with "
                'create {"path": "structure/edit", "id": "<new-slug>", "ops": [{"op": "relax", "fidelity": "ml", "steps": 300}]}',
            )
        # Same interception as put/edit so import_fragment works in a derive
        # too (relax was rejected above, so the returned relax tail is empty).
        _relax_tail, import_echo = self._apply_ops_with_imports(scene, op_list)
        ttl = (title or to_slug).strip() or to_slug
        # Tier-0 preflight (gated, default off): same gate put/edit run on a
        # new structure's result — reject before the derived design commits.
        preflight_caveats = _format_preflight_caveats(_run_preflight_gate(scene))
        with self.store.tx() as conn:
            ref, _created = self.store.structure_save(
                slug=to_slug,
                title=ttl,
                scene=scene,
                version=1,
                card_text=self._card_text(
                    ttl,
                    scene,
                    "",
                    label=self._recipe_label(
                        self._recorded_recipe(parent.id) + list(op_list),
                        {"composition": scene.composition()},
                    ),
                ),
                meta_extra={"derived_from": str(parent.slug or parent.id)},
                conn=conn,
            )
            # Revision 1 of the new design is the delta from its parent —
            # the ops the Apply button (or a derive call) handed over.
            record_revision(self.store, ref.id, rev=1, ops=list(op_list), conn=conn)
        # lineage: the derived design points back to its parent
        self.store.add_link(
            src_ref_id=ref.id, dst_ref_id=parent.id, relation="derived-from"
        )
        _scene, handles = self.store.structure_load(ref.id)
        return self._with_echo(
            self._toc_response(_scene, ref, handles, head_verb="derived"),
            _combine_echo(
                import_echo,
                preflight_caveats,
                self._pairability_echo(scene, parent, op_list, parent_labels),
            ),
        )

    @staticmethod
    def _pairability_echo(
        scene: Scene,
        parent: Any,
        op_list: list[dict[str, Any]],
        parent_labels: set[str],
    ) -> str:
        """The derive ack's endpoint-pair verdict (gr512126): whether the
        child's atom LABEL SET still matches the parent's — an NEB band
        interpolates between endpoints by label, so a label-matched pair is
        a candidate and a changed atom set is not."""
        parent_handle = handle_registry.try_format(
            "structure", parent.id, chunk=False
        ) or str(parent.slug)
        added = sorted(set(scene.atoms) - parent_labels)
        removed = sorted(parent_labels - set(scene.atoms))
        if not added and not removed:
            return (
                f"labels preserved · {len(op_list)} ops · "
                f"{len(scene.atoms)} atoms — NEB-pairable with {parent_handle}"
            )
        return (
            f"atom set changed (+{len(added)}/-{len(removed)}): "
            "not NEB-pairable with "
            f"{parent_handle}"
        )

    # ── mode='neb' ───────────────────────────────────────────────────
    def _put_neb(
        self, *, id: str | int | None, args: dict[str, Any] | None
    ) -> Response:
        """``put(id=<is-slug>, mode='neb', args={'final': '<fs-slug>',
        'images': 7, 'path_seeds': 2, 'model': 'mace_mp', 'fmax': 0.05})`` —
        queue one CI-NEB edge between two agent-authored endpoints
        (gr512126, slice 3; `me689902`).

        The pair gates — the same :meth:`_render_pair` table — run first
        and zero-compute: a failed gate refuses with that row's ``next=``
        and nothing is minted; a warn rides the ack. On pass the request
        is content-addressed (``neb.neb_cache_key``): an identical earlier
        success is a cache hit, an in-flight one collapses onto it, and
        only a genuinely new edge mints a ``struct_neb_runs`` row plus the
        ``struct_neb`` job. The rung is ``ml`` only (spec §Compute).
        ``requested_by=<todo>`` arms the wait exactly like a relax and
        counts against the serving quest's daily cap
        (:data:`_NEB_QUEST_DAILY_ENV`, default 4 per rolling 24 h)."""
        from precis.structure.neb import (
            NEB_DEFAULTS,
            normalize_neb_params,
        )

        call = 'create {"path": "structure/put", "id": "<is-slug>", "mode": "neb", "final": "<fs-slug>"}'
        if id is None or not str(id).strip():
            raise BadInput(
                'create {"path": "structure/put", "mode": "neb"} requires id= (the '
                "initial-state design slug or st<N> handle)",
                next=call,
            )
        a = args or {}
        fs_arg = str(a.get("final") or a.get("fs") or "").strip()
        if not fs_arg:
            raise BadInput(
                "mode='neb' needs args final= (the final-state design slug)",
                next=call,
            )
        request_keys = {"final", "fs", "model", "requested_by", "parent_id"}
        unknown = sorted(set(a) - set(NEB_DEFAULTS) - request_keys)
        if unknown:
            raise BadInput(
                f"mode='neb' args: unknown key(s) {unknown}",
                next=f"the engine knobs are {sorted(NEB_DEFAULTS)} plus "
                f"{sorted(request_keys)}",
            )
        try:
            engine_params = normalize_neb_params(
                {k: a[k] for k in NEB_DEFAULTS if k in a}
            )
        except ValueError as exc:
            raise BadInput(
                str(exc),
                next="the engine knobs are " + ", ".join(sorted(NEB_DEFAULTS)),
            ) from exc

        requester_id = _as_int_or_none(a.get("requested_by", a.get("parent_id")))
        return self._neb_gated_dispatch(
            is_id=str(id).strip(),
            fs_id=fs_arg,
            model_arg=str(a.get("model") or "").strip() or None,
            engine_params=engine_params,
            requester_id=requester_id,
            quest_ref_id=None,
        )

    def queue_neb_edge(
        self,
        *,
        is_id: str | int,
        fs_id: str | int,
        quest_ref_id: int | None = None,
    ) -> Response:
        """Queue one CI-NEB edge between two endpoint designs — the same
        gated mint ``put(mode='neb')`` runs, minus the arg parsing, the
        requester-todo wiring and the engine-knob surface (gr573265).

        This is the executor-facing door: a quest tick's ``neb`` payload
        entries (``compute.apply_neb``) and any other in-process caller
        that knows the two endpoints and has no requester todo to arm.
        ``quest_ref_id`` carries the attribution directly — every mint
        counts against that quest's rolling-24h lane
        (:data:`_NEB_QUEST_DAILY_ENV`), exactly as ``requested_by=<todo
        serving the quest>`` does on the MCP call. ``None`` falls to the
        global UTC-day lane, same as an unattributed call."""
        from precis.structure.neb import normalize_neb_params

        return self._neb_gated_dispatch(
            is_id=is_id,
            fs_id=fs_id,
            model_arg=None,
            engine_params=normalize_neb_params({}),
            requester_id=None,
            quest_ref_id=quest_ref_id,
        )

    def _neb_gated_dispatch(
        self,
        *,
        is_id: str | int,
        fs_id: str | int,
        model_arg: str | None,
        engine_params: dict[str, Any],
        requester_id: int | None,
        quest_ref_id: int | None,
    ) -> Response:
        """Resolve the endpoints, run the pair gates, pick the priced
        model, dedupe on the content address and mint — the shared body
        of :meth:`_put_neb` (args parsed) and :meth:`queue_neb_edge`
        (caller-resolved). ``requester_id`` is the todo to arm + source
        of quest attribution; when absent ``quest_ref_id`` attributes the
        mint directly."""
        from precis.structure import pair_check
        from precis.structure.neb import neb_cache_key

        is_ref = resolve_live_slug_ref(self.store, kind="structure", id=str(is_id))
        fs_ref = resolve_live_slug_ref(self.store, kind="structure", id=fs_id)
        if fs_ref.id == is_ref.id:
            raise BadInput(
                "mode='neb': the IS and FS are the same design — an edge "
                "needs two distinct endpoints",
                next="derive a distinct FS — "
                f"{render_verb('put', 'structure', id='<new-slug>', derive_from=is_ref.slug, ops=[])}",
            )
        is_scene, _ = self.store.structure_load(is_ref.id)
        fs_scene, _ = self.store.structure_load(fs_ref.id)
        is_version = int((is_ref.meta or {}).get("version", 0))
        fs_version = int((fs_ref.meta or {}).get("version", 0))
        is_runs = self.store.structure_runs(is_ref.id)
        fs_runs = self.store.structure_runs(fs_ref.id)
        is_slug = str(is_ref.slug or is_ref.id)
        fs_slug = str(fs_ref.slug or fs_id)
        verdict = pair_check.evaluate_pair(
            is_scene,
            fs_scene,
            is_version=is_version,
            fs_version=fs_version,
            is_runs=is_runs,
            fs_runs=fs_runs,
            is_slug=is_slug,
            fs_slug=fs_slug,
        )
        if not verdict.ok:
            fails = verdict.failed
            detail = " · ".join(f"{g.gate} ({g.detail})" for g in fails)
            raise BadInput(
                f"neb pair {is_slug} ↔ {fs_slug} blocked — {detail}",
                next=fails[0].next
                or (
                    f"{render_verb('get', 'structure', id=is_slug, view='pair', other=fs_slug)}"
                    f" for the gate table"
                ),
            )
        warns = [g for g in verdict.gates if g.verdict == pair_check.WARN]

        # The band's calculator must be a model BOTH endpoints converged
        # at on their current versions — the 'relaxed' gate's shared set —
        # else it would price a differently-relaxed geometry than the one
        # the gate checked.
        is_models = pair_check._ml_models(is_runs, is_version)
        fs_models = pair_check._ml_models(fs_runs, fs_version)
        shared = is_models & fs_models
        if model_arg is not None:
            missing = [
                slug
                for slug, models in ((is_slug, is_models), (fs_slug, fs_models))
                if model_arg not in models
            ]
            if missing:
                raise BadInput(
                    f"model {model_arg!r} has no converged ml run on "
                    f"{' and '.join(missing)}'s current version — the band "
                    "would price a differently-relaxed geometry",
                    next=" then ".join(
                        pair_check._relax_edit(s, model=model_arg) for s in missing
                    ),
                )
            model: str | None = model_arg
        else:
            # The IS's freshest shared-model relax names the calculator.
            model = next(
                (
                    str(r["model"])
                    for r in is_runs
                    if str(r.get("model")) in shared
                    and _is_conv_ml_on_version(r, is_version)
                ),
                sorted(shared)[0] if shared else None,
            )
        is_run = _neb_conv_run(is_runs, is_version, model)
        fs_run = _neb_conv_run(fs_runs, fs_version, model)
        cache_key = neb_cache_key(
            is_scene, fs_scene, fidelity="ml", model=model, params=engine_params
        )

        # Content-addressed dedupe before any cap or mint: an identical
        # earlier success is the stored run; an in-flight twin collapses.
        # Both probes repeat inside the mint lock in _dispatch_neb — this
        # is only the fast path that avoids the lock for the common case.
        hit = self.store.struct_neb_cached(cache_key)
        if hit is not None:
            return self._neb_cached_response(hit, is_slug, fs_slug)
        inflight = self.store.struct_neb_inflight(cache_key)
        if inflight is not None:
            return self._neb_inflight_response(inflight, is_slug, fs_slug)

        if requester_id is not None:
            # A named requester must be a live todo (fail fast, before the
            # mint) — same contract as _dispatch_relax.
            from precis.todo import guards as todo_guards

            todo_guards.check_parent_exists(self.store, requester_id)
            for link in self.store.links_for(
                requester_id, direction="out", relation="serves"
            ):
                quest_ref_id = int(link.dst_ref_id)
                break
        return self._dispatch_neb(
            is_ref,
            fs_ref,
            is_version=is_version,
            fs_version=fs_version,
            is_run=is_run,
            fs_run=fs_run,
            model=model,
            engine_params=engine_params,
            cache_key=cache_key,
            requester_id=requester_id,
            quest_ref_id=quest_ref_id,
            warns=warns,
            is_slug=is_slug,
            fs_slug=fs_slug,
        )

    def _dispatch_neb(
        self,
        is_ref: Any,
        fs_ref: Any,
        *,
        is_version: int,
        fs_version: int,
        is_run: Any,
        fs_run: Any,
        model: str | None,
        engine_params: dict[str, Any],
        cache_key: str,
        requester_id: int | None,
        quest_ref_id: int | None,
        warns: list[Any],
        is_slug: str,
        fs_slug: str,
    ) -> Response:
        """Mint the ``struct_neb_runs`` row + ``struct_neb`` job for one
        gated edge — the in-process GPU-node rung (spec §Compute).

        The whole mint runs in one ``store.atomic()`` transaction under a
        per-edge advisory lock (``struct_neb_mint:<cache_key>`` —
        deliberately NOT the job's own ``struct_neb:<cache_key>`` idem
        string, which job.put takes on a second advisory key): lock →
        cached/inflight re-check → the daily-cap count under its own
        lock → run row → job.put → ``job_ref_id`` backfill. ``atomic``
        pins the connection so job.put's own ``tx()`` joins as a
        savepoint — N≥pool-size concurrent mints can't starve the pool,
        and a rollback takes the job ref with it (never a GPU job
        orphaned onto a rolled-back run row). A concurrent identical
        request blocks on the lock, then sees the committed row and
        collapses — no orphan ``queued`` row can wedge the edge. When
        job.put still reports ``reused`` (a live job whose run row this
        request can't see), the fresh row fails with a dedupe note and
        the ack names the run the existing job carries."""
        from precis.handlers.job import _idem_lock_key
        from precis.structure.neb import neb_engine_token
        from precis.workers.job_types import struct_neb
        from precis.workers.job_types.struct_relax import target_node_for

        # In-process ml rung → the compute group, deterministic on the
        # cache key (a re-dispatch lands back on the same host's warm
        # model cache). No node-literal fallback — same rule as relax.
        target = target_node_for("ml", key=cache_key)
        if not target:
            raise Internal(
                "no compute node configured: neither PRECIS_MLIP_NODES, "
                "PRECIS_AUTOCATPATH_ROUTE_NODE nor PRECIS_DFT_NODE is set "
                "on this host, so a struct_neb job would have nowhere to "
                "run — deploy renders them from topology "
                "(precis_capabilities.autocatpath / .dft)",
                next="the node lists are deploy env this host lacks",
            )
        timeout_s = struct_neb._timeout_s()
        hub = self.hub if self.hub is not None else Hub(store=self.store)
        run_params = dict(engine_params)
        if quest_ref_id is not None:
            # The daily cap's attribution — request context, not an
            # engine knob, so it stamps the stored row only and never
            # reaches the cache key or the job's engine params.
            run_params["quest_ref_id"] = str(quest_ref_id)
        engine = neb_engine_token()
        job_resp: Response | None = None
        existing_run_id: int | None = None
        with self.store.atomic() as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (_idem_lock_key(f"struct_neb_mint:{cache_key}"),),
            )
            # The authoritative re-check under the lock — the fast-path
            # probes in _put_neb raced a concurrent mint's commit.
            hit = self.store.struct_neb_cached(cache_key, conn=conn)
            if hit is not None:
                return self._neb_cached_response(hit, is_slug, fs_slug)
            inflight = self.store.struct_neb_inflight(cache_key, conn=conn)
            if inflight is not None:
                return self._neb_inflight_response(inflight, is_slug, fs_slug)
            # Dead rows: a queued/running row whose job went terminal
            # (worker kill, OOM, lease expiry — the row's own status is
            # job-written, so it lies) is failed here. The reap is
            # per-edge — it only clears THIS cache_key on a re-mint;
            # view='neb' on an edge never re-requested still lists the
            # stale row (get stays read-only).
            self.store.struct_neb_reap_dead(cache_key, conn=conn)
            if quest_ref_id is not None:
                conn.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (_idem_lock_key(f"struct_neb_quest:{quest_ref_id}"),),
                )
                cap = _neb_quest_daily()
                minted = self.store.struct_neb_quest_mints_24h(quest_ref_id, conn=conn)
                if minted >= cap:
                    raise BadInput(
                        f"quest daily NEB cap reached — {minted} struct_neb "
                        f"mints for this quest in the last 24 h "
                        f"({_NEB_QUEST_DAILY_ENV}={cap})",
                        next="the rolling window reopens "
                        + self._neb_quest_reopens(quest_ref_id)
                        + " — or run without requested_by= (that lane "
                        f"counts against {_NEB_GLOBAL_DAILY_ENV})",
                    )
            else:
                # No quest to charge: the global UTC-day cap meters it —
                # the mint lock is per-edge, so non-quest mints serialize
                # on this fixed key for the count + insert.
                conn.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (_idem_lock_key("struct_neb_quest:global"),),
                )
                cap = _neb_global_daily()
                minted = self.store.struct_neb_nonquest_mints_today(conn=conn)
                if minted >= cap:
                    raise BadInput(
                        f"daily struct_neb cap reached — {minted} mints "
                        f"today without a quest stamp "
                        f"({_NEB_GLOBAL_DAILY_ENV}={cap})",
                        next="stamp requested_by=<a todo serving a quest> — "
                        f"that lane has its own {_NEB_QUEST_DAILY_ENV} cap — "
                        "or wait for the UTC-day rollover",
                    )
            run_id = self.store.struct_neb_record_run(
                is_ref_id=is_ref.id,
                fs_ref_id=fs_ref.id,
                fidelity="ml",
                model=model,
                params=run_params,
                cache_key=cache_key,
                job_ref_id=None,
                is_run_id=is_run["id"] if is_run else None,
                fs_run_id=fs_run["id"] if fs_run else None,
                is_version=is_version,
                fs_version=fs_version,
                engine=engine,
                conn=conn,
            )
            job_resp = hub.sibling("job").put(
                job_type="struct_neb",
                executor="ssh_node",
                # The IS design owns the job (compute lane, like the relax).
                parent_id=is_ref.id,
                params={
                    "neb_run_id": run_id,
                    "is_ref_id": is_ref.id,
                    "fs_ref_id": fs_ref.id,
                    "is_version": is_version,
                    "fs_version": fs_version,
                    "is_run_id": is_run["id"] if is_run else None,
                    "fs_run_id": fs_run["id"] if fs_run else None,
                    "is_slug": is_slug,
                    "fidelity": "ml",
                    "model": model,
                    "params": engine_params,
                    "cache_key": cache_key,
                    "target_node": target,
                    "timeout_s": timeout_s,
                    # ssh_node sizes the lease max(7200, wall + 1 h margin)
                    # off params.resources.wall_seconds (spec §Compute).
                    "resources": {"wall_seconds": int(timeout_s)},
                },
                idem_key=f"struct_neb:{cache_key}",
            )
            if job_resp.reused:
                # A live job already owns this edge while no run row reads
                # in flight (its own row went terminal — e.g. failed while
                # the job was still finishing). Fail the fresh row with a
                # dedupe note and point the ack at the job's run.
                jref = (
                    self.store.get_ref(kind="job", id=int(job_resp.ref_id))
                    if job_resp.ref_id is not None
                    else None
                )
                jparams = ((jref.meta if jref is not None else None) or {}).get(
                    "params"
                ) or {}
                existing_run_id = (
                    int(jparams["neb_run_id"])
                    if jparams.get("neb_run_id") is not None
                    else None
                )
                self.store.struct_neb_update_run(
                    run_id,
                    status="failed",
                    trust=[
                        {
                            "id": "precis-dedupe",
                            "check": "dedupe",
                            "verdict": "not-run",
                            "severity": "info",
                            "seed": 0,
                            "step": None,
                            "evidence": {
                                "reason": "collapsed onto in-flight job "
                                f"jo{job_resp.ref_id}"
                                + (
                                    f" (run {existing_run_id})"
                                    if existing_run_id is not None
                                    else ""
                                ),
                            },
                        }
                    ],
                    conn=conn,
                )
            elif job_resp.ref_id is not None:
                self.store.struct_neb_update_run(
                    run_id, job_ref_id=job_resp.ref_id, conn=conn
                )
        assert job_resp is not None  # put() raised → tx rolled back, exited
        note = ""
        if requester_id is not None:
            if job_resp.ref_id is None:  # defensive — put always reports the id
                log.warning(
                    "structure._dispatch_neb: job put returned no ref_id "
                    "for requester #%s; skipping requester wiring",
                    requester_id,
                )
            else:
                self._wire_requester(requester_id, job_resp.ref_id)
            note = f" (todo #{requester_id} will block on it)"
        warn_lines = "".join(
            f"# warn {g.gate}: {g.detail}" + (f" — {g.next}" if g.next else "") + "\n"
            for g in warns
        )
        if job_resp.reused:
            existing = (
                self.store.struct_neb_get(existing_run_id)
                if existing_run_id is not None
                else None
            )
            if existing is not None and existing["status"] == "succeeded":
                return self._neb_cached_response(existing, is_slug, fs_slug)
            run_txt = (
                f"run {existing_run_id}" if existing_run_id is not None else "its run"
            )
            status_txt = f" ({existing['status']})" if existing is not None else ""
            return Response(
                body=(
                    f"# struct_neb {run_txt} already owned by jo"
                    f"{job_resp.ref_id}{status_txt} — st{is_ref.id} → "
                    f"st{fs_ref.id} ({is_slug} → {fs_slug}){note}\n\n"
                    "An identical request is owned by that job — this call "
                    "collapsed onto it instead of minting a duplicate.\n\n"
                    f"Poll: {render_verb('get', 'structure', id=is_slug, view='neb')}."
                )
            )
        return Response(
            body=(
                f"queued struct_neb jo{job_resp.ref_id} run {run_id}{note}\n"
                f"st{is_ref.id} → st{fs_ref.id} ({is_slug} → {fs_slug}) · "
                f"ml/{model} · {engine_params['images']} images × "
                f"{engine_params['path_seeds']} seeds · wall cap "
                f"{timeout_s / 3600.0:g} h\n"
                f"{warn_lines}"
                f"\nPoll: {render_verb('get', 'structure', id=is_slug, view='neb')}."
            )
        )

    def enqueue_stale_neb_rerun(
        self, *, run: Mapping[str, Any], quest_ref_id: int | None
    ) -> str:
        """Re-mint a ``struct_neb`` edge whose evidence went engine-stale
        (gr518351 — the strict-gate rerun ruling).

        Faithful replay of the stored ``struct_neb_runs`` row: the same
        edge (IS/FS refs), model and engine knobs, re-resolved against
        CURRENT endpoint versions like a fresh mint — an endpoint that
        no longer carries a converged ml run at the stored model refuses
        rather than minting a job that cannot run. The cache key is
        recomputed, so under a bumped :func:`neb_engine_token` it MISSES
        (the stored row's key folds the old token): the mint's own
        locked probes dedupe a rerun already queued
        (``struct_neb_inflight``) or landed (``struct_neb_cached``), and
        ``quest_ref_id`` counts the mint against the quest lane's daily
        cap (:data:`_NEB_QUEST_DAILY_ENV`).

        At most ONE rerun per (edge, engine version): a prior attempt
        that left a row under the recomputed key — terminal or live,
        :meth:`Store.struct_neb_attempted` — refuses as ``already
        attempted …``, so a failed rerun never re-mints on every
        harvest pass (it used to burn the whole quest NEB cap daily,
        forever). A bumped token changes the key and allows exactly
        one more attempt.

        Returns a one-line note — ``queued …`` / ``collapsed onto …`` /
        ``already priced …`` / ``already attempted …`` /
        ``not queued: <reason>`` — for the harvest's logbook; cap and
        node refusals are notes, never raises. PrecisErrors other than a
        refusal propagate (a mint bug must not masquerade as a note).
        """
        from precis.errors import PrecisError
        from precis.structure.neb import (
            NEB_DEFAULTS,
            neb_cache_key,
            normalize_neb_params,
        )

        is_id, fs_id = run.get("is_ref_id"), run.get("fs_ref_id")
        refs = self.store.fetch_refs_by_ids(
            {
                int(i)
                for i in (is_id, fs_id)
                if isinstance(i, int) and not isinstance(i, bool)
            }
        )
        is_ref = refs.get(is_id) if isinstance(is_id, int) else None
        fs_ref = refs.get(fs_id) if isinstance(fs_id, int) else None
        if is_ref is None or fs_ref is None:
            return f"not queued: an endpoint of run {run.get('id')} is retired"
        raw_params = run.get("params")
        raw_params = raw_params if isinstance(raw_params, dict) else {}
        engine_params = normalize_neb_params(
            {k: raw_params[k] for k in NEB_DEFAULTS if k in raw_params}
        )
        model = str(run["model"]) if run.get("model") else None
        is_version = int((is_ref.meta or {}).get("version", 0))
        fs_version = int((fs_ref.meta or {}).get("version", 0))
        is_run = _neb_conv_run(self.store.structure_runs(is_ref.id), is_version, model)
        fs_run = _neb_conv_run(self.store.structure_runs(fs_ref.id), fs_version, model)
        if is_run is None or fs_run is None:
            missing = "IS" if is_run is None else "FS"
            ref = is_ref if is_run is None else fs_ref
            return (
                f"not queued: {missing} endpoint "
                f"{ref.slug or ref.id} has no converged "
                f"{model or '?'} ml run on its current version"
            )
        is_scene, _ = self.store.structure_load(is_ref.id)
        fs_scene, _ = self.store.structure_load(fs_ref.id)
        cache_key = neb_cache_key(
            is_scene, fs_scene, fidelity="ml", model=model, params=engine_params
        )
        is_slug = str(is_ref.slug or is_ref.id)
        fs_slug = str(fs_ref.slug or fs_ref.id)
        hit = self.store.struct_neb_cached(cache_key)
        if hit is not None:
            return f"already priced on the current engine (run {hit['id']})"
        inflight = self.store.struct_neb_inflight(cache_key)
        if inflight is not None:
            return f"collapsed onto in-flight run {inflight['id']}"
        attempted = self.store.struct_neb_attempted(cache_key)
        if attempted is not None:
            return (
                f"already attempted on this engine (run {attempted['id']} "
                f"{attempted['status']}) — at most one rerun per engine version"
            )
        try:
            resp = self._dispatch_neb(
                is_ref,
                fs_ref,
                is_version=is_version,
                fs_version=fs_version,
                is_run=is_run,
                fs_run=fs_run,
                model=model,
                engine_params=engine_params,
                cache_key=cache_key,
                requester_id=None,
                quest_ref_id=quest_ref_id,
                warns=[],
                is_slug=is_slug,
                fs_slug=fs_slug,
            )
        except PrecisError as exc:
            return f"not queued: {exc}"
        return str(resp.body).splitlines()[0].lstrip("# ").strip()

    @staticmethod
    def _neb_inflight_response(
        inflight: Mapping[str, Any], is_slug: str, fs_slug: str
    ) -> Response:
        """The collapse ack for an identical in-flight request — shared
        by the fast path in ``_put_neb`` and the locked re-check in
        ``_dispatch_neb``."""
        return Response(
            body=(
                f"# struct_neb run {inflight['id']} already "
                f"{inflight['status']} — st{inflight['is_ref_id']} → "
                f"st{inflight['fs_ref_id']} ({is_slug} → {fs_slug})\n\n"
                "An identical request is in flight — it collapses onto "
                "that run instead of minting a duplicate.\n\n"
                f"Poll: {render_verb('get', 'structure', id=is_slug, view='neb')}."
            )
        )

    def _neb_quest_reopens(self, quest_ref_id: int) -> str:
        """When the rolling-24h quest cap window reopens — the oldest mint
        still inside it plus 24 h, rendered UTC."""
        with self.store.pool.connection() as conn:
            row = conn.execute(
                "SELECT min(created_at) FROM struct_neb_runs "
                "WHERE params->>'quest_ref_id' = %s "
                "AND created_at > now() - interval '24 hours'",
                (str(quest_ref_id),),
            ).fetchone()
        if row is None or row[0] is None:
            return "now"
        from datetime import UTC, timedelta

        reopen = row[0] + timedelta(hours=24)
        if reopen.tzinfo is None:
            reopen = reopen.replace(tzinfo=UTC)
        return reopen.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")

    @staticmethod
    def _neb_scalars(run: Mapping[str, Any]) -> str:
        """The priced line shared by the cache-hit ack and ``view='neb'``:
        E_a fwd/rev, ΔE, trusted — ``not priced`` when the band never
        produced a TS (the NULL-barrier contract)."""
        ea, rev, de = (
            run.get("barrier_fwd_ev"),
            run.get("barrier_rev_ev"),
            run.get("delta_e_ev"),
        )
        parts = [f"E_a fwd {ea:.3f} eV" if ea is not None else "not priced"]
        if rev is not None:
            parts.append(f"rev {rev:.3f} eV")
        if de is not None:
            parts.append(f"ΔE {de:.3f} eV")
        parts.append("trusted" if run.get("trusted") else "untrusted")
        return " · ".join(parts)

    def _neb_cached_response(
        self, hit: Mapping[str, Any], is_slug: str, fs_slug: str
    ) -> Response:
        """The zero-compute ack for an identical re-request: report the
        stored run, mint nothing."""
        return Response(
            body=(
                f"# cached struct_neb run {hit['id']} — st{hit['is_ref_id']} → "
                f"st{hit['fs_ref_id']} ({is_slug} → {fs_slug})\n\n"
                f"{self._neb_scalars(hit)}\n\n"
                "An identical request (same endpoint geometry, params and "
                "code version) already priced this edge — no job minted.\n\n"
                f"Band + trust: {render_verb('get', 'structure', id=is_slug, view='neb', run=hit['id'])}"
                f"."
            )
        )

    # ── mode='md' ────────────────────────────────────────────────────
    def _put_md(self, *, id: str | int | None, args: dict[str, Any] | None) -> Response:
        """``put(id=<slug>, mode='md', args={'fidelity': 'ml'|'emt',
        'model': 'mace_mp', 'steps': 1000, 'temperature_k': 300, …})`` —
        queue one NVT Langevin MD run on a design (gr606465).

        The request is content-addressed (``md.md_cache_key``): an
        identical earlier success is a cache hit, an in-flight one
        collapses onto it, and only a genuinely new request mints a
        ``struct_md_runs`` row plus the ``struct_md`` job. Rungs: ``ml``
        (MACE-MP-0 / CHGNet — the proposal's ML-MD rung) and ``emt``
        (the always-on smoke rung — no GPU, no extra). A design with
        every atom held fixed refuses: an all-held trajectory is a
        tautology. ``requested_by=<todo>`` arms the wait exactly like a
        relax; every mint counts against the UTC-day
        :data:`_MD_DAILY_ENV` cap."""
        from precis.structure.md import (
            MD_DEFAULTS,
            md_cache_key,
            normalize_md_params,
        )

        call = 'create {"path": "structure/put", "id": "<slug>", "mode": "md", "fidelity": "ml", "steps": 1000}'
        if id is None or not str(id).strip():
            raise BadInput(
                'create {"path": "structure/put", "mode": "md"} requires id= (the '
                "design slug or st<N> handle)",
                next=call,
            )
        a = args or {}
        request_keys = {"fidelity", "model", "requested_by", "parent_id"}
        unknown = sorted(set(a) - set(MD_DEFAULTS) - request_keys)
        if unknown:
            raise BadInput(
                f"mode='md' args: unknown key(s) {unknown}",
                next=f"the engine knobs are {sorted(MD_DEFAULTS)} plus "
                f"{sorted(request_keys)}",
            )
        fidelity = str(a.get("fidelity") or "ml").strip().lower()
        if fidelity not in ("ml", "emt"):
            raise BadInput(
                f"mode='md' fidelity must be 'ml' or 'emt', got {fidelity!r}",
                next="'ml' is MACE-MP-0/CHGNet on the GPU node; 'emt' is "
                "the always-on ASE smoke rung",
            )
        try:
            engine_params = normalize_md_params(
                {k: a[k] for k in MD_DEFAULTS if k in a}
            )
        except ValueError as exc:
            raise BadInput(
                str(exc),
                next="the engine knobs are " + ", ".join(sorted(MD_DEFAULTS)),
            ) from exc

        ref = resolve_live_slug_ref(self.store, kind="structure", id=str(id).strip())
        scene, _ = self.store.structure_load(ref.id)
        if not scene.atoms:
            raise BadInput(
                "mode='md': the design has no atoms — nothing to propagate",
                next="author atoms first, then run md",
            )
        if all(a_.fixed for a_ in scene.atoms.values()):
            raise BadInput(
                "mode='md': every atom is held fixed — an all-held "
                "trajectory is a tautology, not a run",
                next="free some atoms (edit constrain) or derive a "
                "variant with mobile atoms",
            )
        if fidelity == "emt":
            outside = {a_.element for a_ in scene.atoms.values()} - EMT_ELEMENTS
            if outside:
                raise BadInput(
                    f"mode='md' fidelity='emt' has no parameters for "
                    f"{sorted(outside)} — EMT's coverage is closed",
                    next="use fidelity='ml' (MACE-MP-0/CHGNet)",
                )
            model = "emt"
        else:
            model = str(a.get("model") or "").strip() or route_ml_model(scene)
        version = int((ref.meta or {}).get("version", 0))
        slug = str(ref.slug or id)
        cache_key = md_cache_key(
            scene, fidelity=fidelity, model=model, params=engine_params
        )
        hit = self.store.struct_md_cached(cache_key)
        if hit is not None:
            return self._md_cached_response(hit)
        inflight = self.store.struct_md_inflight(cache_key)
        if inflight is not None:
            return self._md_inflight_response(inflight)

        requester_id = _as_int_or_none(a.get("requested_by", a.get("parent_id")))
        if requester_id is not None:
            # A named requester must be a live todo (fail fast, before the
            # mint) — same contract as _dispatch_relax.
            from precis.todo import guards as todo_guards

            todo_guards.check_parent_exists(self.store, requester_id)
        return self._dispatch_md(
            ref,
            version=version,
            fidelity=fidelity,
            model=model,
            engine_params=engine_params,
            cache_key=cache_key,
            requester_id=requester_id,
            slug=slug,
        )

    def _dispatch_md(
        self,
        ref: Any,
        *,
        version: int,
        fidelity: str,
        model: str | None,
        engine_params: dict[str, Any],
        cache_key: str,
        requester_id: int | None,
        slug: str,
    ) -> Response:
        """Mint the ``struct_md_runs`` row + ``struct_md`` job for one
        request — the in-process GPU-node rung (gr606465).

        Same mint contract as ``_dispatch_neb``: one ``store.atomic()``
        transaction under a per-request advisory lock
        (``struct_md_mint:<cache_key>``) → cached/inflight re-check →
        dead-row reap → the UTC-day cap under its own lock → run row →
        job.put → ``job_ref_id`` backfill. A job.put ``reused`` collapses
        the fresh row as a dedupe (never counts against the cap)."""
        from precis.handlers.job import _idem_lock_key
        from precis.workers.job_types import struct_md
        from precis.workers.job_types.struct_relax import target_node_for

        # Both rungs run in-process on the compute group — 'emt' rides the
        # same lane (deterministic on the cache key, so a re-dispatch
        # lands back on the same host's warm model cache).
        target = target_node_for("ml", key=cache_key)
        if not target:
            raise Internal(
                "no compute node configured: neither PRECIS_MLIP_NODES, "
                "PRECIS_AUTOCATPATH_ROUTE_NODE nor PRECIS_DFT_NODE is set "
                "on this host, so a struct_md job would have nowhere to "
                "run — deploy renders them from topology "
                "(precis_capabilities.autocatpath / .dft)",
                next="the node lists are deploy env this host lacks",
            )
        timeout_s = struct_md._timeout_s()
        hub = self.hub if self.hub is not None else Hub(store=self.store)
        job_resp: Response | None = None
        existing_run_id: int | None = None
        owner_ref_id: int | None = None
        with self.store.atomic() as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (_idem_lock_key(f"struct_md_mint:{cache_key}"),),
            )
            hit = self.store.struct_md_cached(cache_key, conn=conn)
            if hit is not None:
                return self._md_cached_response(hit)
            inflight = self.store.struct_md_inflight(cache_key, conn=conn)
            if inflight is not None:
                return self._md_inflight_response(inflight)
            self.store.struct_md_reap_dead(cache_key, conn=conn)
            # The mint lock is per-request, so daily mints serialize on
            # this fixed key for the count + insert.
            conn.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (_idem_lock_key("struct_md_mint:global"),),
            )
            cap = _md_daily()
            minted = self.store.struct_md_mints_today(conn=conn)
            if minted >= cap:
                raise BadInput(
                    f"daily struct_md cap reached — {minted} mints today "
                    f"({_MD_DAILY_ENV}={cap})",
                    next="wait for the UTC-day rollover, or re-issue an "
                    "identical request (a succeeded run is a zero-compute "
                    "cache hit, never a mint)",
                )
            run_id = self.store.struct_md_record_run(
                structure_ref_id=ref.id,
                on_version=version,
                fidelity=fidelity,
                model=model,
                params=engine_params,
                cache_key=cache_key,
                job_ref_id=None,
                conn=conn,
            )
            job_resp = hub.sibling("job").put(
                job_type="struct_md",
                executor="ssh_node",
                # The design owns the job (compute lane, like the relax).
                parent_id=ref.id,
                params={
                    "md_run_id": run_id,
                    "structure_ref_id": ref.id,
                    "on_version": version,
                    "is_slug": slug,
                    "fidelity": fidelity,
                    "model": model,
                    "params": engine_params,
                    "cache_key": cache_key,
                    "target_node": target,
                    "timeout_s": timeout_s,
                    "resources": {"wall_seconds": int(timeout_s)},
                },
                idem_key=f"struct_md:{cache_key}",
            )
            if job_resp.reused:
                # A live job already owns this request while no run row
                # reads in flight — fail the fresh row as a dedupe (it
                # never counts against the daily cap) and point the ack
                # at the job's run.
                jref = (
                    self.store.get_ref(kind="job", id=int(job_resp.ref_id))
                    if job_resp.ref_id is not None
                    else None
                )
                jparams = ((jref.meta if jref is not None else None) or {}).get(
                    "params"
                ) or {}
                existing_run_id = (
                    int(jparams["md_run_id"])
                    if jparams.get("md_run_id") is not None
                    else None
                )
                owner_ref_id = (
                    int(jparams["structure_ref_id"])
                    if jparams.get("structure_ref_id") is not None
                    else None
                )
                self.store.struct_md_update_run(
                    run_id,
                    status="failed",
                    dedupe=(
                        "collapsed onto in-flight job "
                        f"jo{job_resp.ref_id}"
                        + (
                            f" (run {existing_run_id})"
                            if existing_run_id is not None
                            else ""
                        )
                    ),
                    conn=conn,
                )
            elif job_resp.ref_id is not None:
                self.store.struct_md_update_run(
                    run_id, job_ref_id=job_resp.ref_id, conn=conn
                )
        assert job_resp is not None  # put() raised → tx rolled back, exited
        note = ""
        if requester_id is not None:
            if job_resp.ref_id is None:  # defensive — put always reports the id
                log.warning(
                    "structure._dispatch_md: job put returned no ref_id "
                    "for requester #%s; skipping requester wiring",
                    requester_id,
                )
            else:
                self._wire_requester(requester_id, job_resp.ref_id)
            note = f" (todo #{requester_id} will block on it)"
        if job_resp.reused:
            existing = (
                self.store.struct_md_get(existing_run_id)
                if existing_run_id is not None
                else None
            )
            if existing is not None and existing["status"] == "succeeded":
                return self._md_cached_response(existing)
            run_txt = (
                f"run {existing_run_id}" if existing_run_id is not None else "its run"
            )
            status_txt = f" ({existing['status']})" if existing is not None else ""
            owner_id = (
                int(existing["structure_ref_id"])
                if existing is not None
                else owner_ref_id
            )
            poll = self._md_owner_handle(owner_id) if owner_id is not None else slug
            return Response(
                body=(
                    f"# struct_md {run_txt} already owned by jo"
                    f"{job_resp.ref_id}{status_txt} — st{ref.id} "
                    f"({slug}){note}\n\n"
                    "An identical request is owned by that job — this call "
                    "collapsed onto it instead of minting a duplicate.\n\n"
                    f"Poll: {render_verb('get', 'structure', id=poll, view='md')}."
                )
            )
        return Response(
            body=(
                f"queued struct_md jo{job_resp.ref_id} run {run_id}{note}\n"
                f"st{ref.id} ({slug}) · {fidelity}/{model} · "
                f"{engine_params['steps']} steps × "
                f"{engine_params['timestep_fs']} fs @ "
                f"{engine_params['temperature_k']} K · wall cap "
                f"{timeout_s / 3600.0:g} h\n"
                f"\nPoll: {render_verb('get', 'structure', id=slug, view='md')}."
            )
        )

    def _md_owner_handle(self, structure_ref_id: Any) -> str:
        """The handle a run actually renders under — its OWNING design,
        not the requester's. A same-geometry design's identical request
        collapses onto the owner's row (the cache key is content, not
        ref), and ``view='md'`` only renders runs the asked ref owns, so
        a pointer naming the requester dead-ends in "doesn't belong"."""
        owner = self.store.get_ref(kind="structure", id=int(structure_ref_id))
        if owner is not None and owner.slug:
            return str(owner.slug)
        return f"st{structure_ref_id}"

    def _md_cached_response(self, hit: Mapping[str, Any]) -> Response:
        """The zero-compute ack for an identical re-request: report the
        stored run, mint nothing."""
        msd = hit.get("msd") or {}
        final = msd.get("final_A2")
        msd_txt = f"{final:.3f} Å²" if final is not None else "n/a"
        handle = self._md_owner_handle(hit["structure_ref_id"])
        return Response(
            body=(
                f"# cached struct_md run {hit['id']} — st"
                f"{hit['structure_ref_id']} ({handle})\n\n"
                f"{hit['fidelity']}/{hit['model']} · "
                f"{hit['n_steps']} steps @ {hit['temperature_k']} K · "
                f"{hit['n_frames']} frames · MSD(final) {msd_txt}\n\n"
                "An identical request (same geometry, params and code "
                "version) already ran this trajectory — no job minted.\n\n"
                f"Summary + trajectory: {render_verb('get', 'structure', id=handle, view='md', run=hit['id'])}"
                f"."
            )
        )

    def _md_inflight_response(self, row: Mapping[str, Any]) -> Response:
        """An identical request is already queued/running — collapse onto
        it, mint nothing."""
        handle = self._md_owner_handle(row["structure_ref_id"])
        return Response(
            body=(
                f"# struct_md run {row['id']} already in flight — st"
                f"{row['structure_ref_id']} ({handle}) · status "
                f"{row['status']}\n\n"
                "An identical request is owned by that run — this call "
                "collapsed onto it instead of minting a duplicate.\n\n"
                f"Poll: {render_verb('get', 'structure', id=handle, view='md')}."
            )
        )

    # ── mode='analyze' ───────────────────────────────────────────────

    _ANALYZE_ARGS = frozenset(
        {
            "dopant",
            "surface",
            "bonds",
            "bond_cutoff",
            "dft",
            "requested_by",
            "parent_id",
        }
    )

    def _put_analyze(
        self, *, id: str | int | None, args: dict[str, Any] | None
    ) -> Response:
        """``put(id=<slug>, mode='analyze', args={'dopant': ['Cu28'|'el:Ta'],
        'surface': ['el:Pd'], 'bonds': [{'name': 'Pd-N', 'a': 'el:Pd',
        'b': 'el:N'}], 'bond_cutoff': 1.3, 'dft': {...}})`` — mint one
        ``electronic_analysis`` job: a DFT single point on the design's
        *stored* geometry that stamps Bader charges, d-band centre/width,
        the dopant's projected d-DOS and named-bond COHPs (gr592999).

        The job is a derived compute step (it parents on the structure,
        like a dispatched relax). ``dopant``/``surface`` are atom
        selectors — an atom name, number or stored key, or
        ``el:<symbol>`` — the container resolves them against the staged
        POSCAR row order; a bond's
        ``a``/``b`` are the same. All are optional: omitting a descriptor
        family just leaves it ``unavailable`` in the result.

        Dedupe is two-stage and keys on the whole request identity
        (:func:`_analyze_request_sha`): the descriptor spec + ``dft``
        block *and* the atom-label map the selectors resolve against
        *and* the design version the evidence must stamp. An identical
        completed request (same geometry sha + same request sha, read
        off the ``last_electronic`` stamp) returns the existing run
        without minting; an identical *in-flight* one collapses onto
        the job's idem key. A re-put or edit bumps the version — even
        on identical geometry — so a post-edit request mints a fresh
        single point rather than claiming a superseded version's
        evidence. ``requested_by=<todo>`` arms the wait exactly like a
        relax."""
        call = 'create {"path": "structure/put", "id": "<slug>", "mode": "analyze", "dopant": ["<atom>|el:<El>"], "bonds": [{"name": "Pd-N", "a": "el:Pd", "b": "el:N"}]}'
        if id is None or not str(id).strip():
            raise BadInput(
                'create {"path": "structure/put", "mode": "analyze"} requires id= (the '
                "design slug or st<N> handle)",
                next=call,
            )
        a = args or {}
        unknown = sorted(set(a) - self._ANALYZE_ARGS)
        if unknown:
            raise BadInput(
                f"mode='analyze' args: unknown key(s) {unknown}",
                next=f"the analysis knobs are {sorted(self._ANALYZE_ARGS)}",
            )

        def _selectors(key: str) -> list[str]:
            raw = a.get(key)
            if raw is None:
                return []
            if not isinstance(raw, list) or not all(
                isinstance(s, str) and s.strip() for s in raw
            ):
                raise BadInput(
                    f"mode='analyze' args.{key} must be a list of "
                    "non-empty selector strings",
                    next="a selector is an atom name/number/key ('Cu28') "
                    "or 'el:<symbol>' (every atom of that element)",
                )
            return [s.strip() for s in raw]

        dopant = _selectors("dopant")
        surface = _selectors("surface")
        bonds_raw = a.get("bonds") or []
        if not isinstance(bonds_raw, list):
            raise BadInput(
                "mode='analyze' args.bonds must be a list of "
                "{'name', 'a', 'b'} objects",
                next=call,
            )
        bonds: list[dict[str, str]] = []
        for i, b in enumerate(bonds_raw):
            if not isinstance(b, dict) or not all(
                isinstance(b.get(k), str) and str(b.get(k)).strip()
                for k in ("name", "a", "b")
            ):
                raise BadInput(
                    f"mode='analyze' args.bonds[{i}] needs non-empty "
                    "'name', 'a' and 'b' strings",
                    next=call,
                )
            bonds.append(
                {"name": b["name"].strip(), "a": b["a"].strip(), "b": b["b"].strip()}
            )
        bond_cutoff = a.get("bond_cutoff")
        if bond_cutoff is not None and not isinstance(bond_cutoff, (int, float)):
            raise BadInput(
                "mode='analyze' args.bond_cutoff must be a number "
                "(covalent-radius multiplier, default 1.3)",
                next=call,
            )
        dft = a.get("dft")
        if dft is not None and not isinstance(dft, dict):
            raise BadInput(
                "mode='analyze' args.dft must be an object of DFT knob "
                "overrides (functional, kpts, smearing, h, "
                "spin_polarized)",
                next=call,
            )

        ref = resolve_live_slug_ref(self.store, kind="structure", id=str(id).strip())
        scene, _ = self.store.structure_load(ref.id)
        if not scene.atoms:
            raise BadInput(
                "mode='analyze': the design has no atoms — nothing to "
                "compute a single point on",
                next="author atoms first, then analyze",
            )
        scene.number_atoms()

        def _atom_sel(sel: str) -> str:
            # ``el:<symbol>`` is an element set; anything else is one atom —
            # a display name or bare number resolves to its stored key so
            # the staged POSCAR map matches either surface.
            return sel if sel.startswith("el:") else scene.resolve_atom(sel)

        dopant = [_atom_sel(s) for s in dopant]
        surface = [_atom_sel(s) for s in surface]
        for bond in bonds:
            bond["a"], bond["b"] = _atom_sel(bond["a"]), _atom_sel(bond["b"])
        version = int((ref.meta or {}).get("version", 0))
        slug = str(ref.slug or id)
        structure_sha = relax_cache.structure_sha(scene)
        analysis = {
            **({"dopant": dopant} if dopant else {}),
            **({"surface": surface} if surface else {}),
            **({"bonds": bonds} if bonds else {}),
            **({"bond_cutoff": float(bond_cutoff)} if bond_cutoff is not None else {}),
        }
        poscar_labels = _poscar_row_labels(scene)
        request_sha = _analyze_request_sha(
            analysis=analysis,
            dft=dft,
            poscar_labels=poscar_labels,
            version=version,
        )

        # Completed-run dedupe: the versioned last_electronic stamp names
        # the geometry + request identity (spec, DFT settings, label map,
        # version) it describes, so an identical re-request points at the
        # existing run rather than burning a single point. A stamp from a
        # superseded version — its request_sha differs — mints fresh: the
        # versioned stamp/view/frontier could never claim that run anyway.
        last = (ref.meta or {}).get("last_electronic") or {}
        if (
            last.get("structure_sha") == structure_sha
            and last.get("request_sha") == request_sha
            and last.get("run_id") is not None
        ):
            return Response(
                body=(
                    f"# electronic analysis already on file — st{ref.id} "
                    f"({slug}) run {last['run_id']}\n\n"
                    "An identical request (same version, geometry, atom "
                    "labels and descriptor spec) already completed — no "
                    "job minted.\n\n"
                    f"Descriptors: {render_verb('get', 'structure', id=slug, view='electronic')}"
                    "."
                )
            )

        requester_id = _as_int_or_none(a.get("requested_by", a.get("parent_id")))
        if requester_id is not None:
            from precis.todo import guards as todo_guards

            todo_guards.check_parent_exists(self.store, requester_id)
        return self._dispatch_analyze(
            ref,
            version=version,
            scene=scene,
            structure_sha=structure_sha,
            analysis=analysis,
            request_sha=request_sha,
            poscar_labels=poscar_labels,
            dft=dft,
            requester_id=requester_id,
            slug=slug,
        )

    def _dispatch_analyze(
        self,
        ref: Any,
        *,
        version: int,
        scene: Scene,
        structure_sha: str,
        analysis: dict[str, Any],
        request_sha: str,
        poscar_labels: list[str],
        dft: dict[str, Any] | None,
        requester_id: int | None,
        slug: str,
    ) -> Response:
        """Mint the ``electronic_analysis`` job — the same derived-compute
        lane as ``_dispatch_relax``: parent on the structure, pin to the
        one DFT node (image + GPU + NFS scratch), collapse duplicates on
        the idem key."""
        from precis.workers.job_types.struct_relax import target_node_for

        target = target_node_for("gpaw", key=request_sha)
        if not target:
            raise Internal(
                "no compute node configured: PRECIS_DFT_NODE is unset on "
                "this host, so an electronic_analysis job would have "
                "nowhere to run — deploy renders it from topology "
                "(precis_capabilities.dft)",
                next="the node list is deploy env this host lacks",
            )
        hub = self.hub if self.hub is not None else Hub(store=self.store)
        params = {
            "structure_ref_id": ref.id,
            "on_version": version,
            "structure_sha": structure_sha,
            "request_sha": request_sha,
            "order": relax_cache.canonical_order(scene),
            "poscar_labels": poscar_labels,
            "poscar": export.to_poscar(scene),
            "analysis": analysis,
            **({"dft": dft} if dft else {}),
            "target_node": target,
        }
        with phase(ref.id, "job_put"):
            job_resp = hub.sibling("job").put(
                job_type="electronic_analysis",
                executor="ssh_node",
                # The build subject owns the job (compute lane).
                parent_id=ref.id,
                params=params,
                # Collapse re-submits of the same analysis (same geometry,
                # same spec/DFT settings, same label map, same version —
                # request_sha) onto one in-flight job; a post-edit request
                # mints a fresh job for the new version instead.
                idem_key=(
                    f"electronic_analysis:{ref.id}:{structure_sha}:{request_sha}"
                ),
            )
        note = ""
        if requester_id is not None:
            if job_resp.ref_id is None:  # defensive — put always reports the id
                log.warning(
                    "structure._dispatch_analyze: job put returned no "
                    "ref_id for requester #%s; skipping requester wiring",
                    requester_id,
                )
            else:
                self._wire_requester(requester_id, job_resp.ref_id)
            note = f" (todo #{requester_id} will block on it)"
        if job_resp.reused:
            return Response(
                ref_id=job_resp.ref_id,
                body=(
                    f"# electronic_analysis already in flight — "
                    f"jo{job_resp.ref_id} · st{ref.id} ({slug}){note}\n\n"
                    "An identical request (same version, geometry, atom "
                    "labels and descriptor spec) is owned by that job — "
                    "this call collapsed onto it instead of minting a "
                    "duplicate.\n\n"
                    f"Poll: {render_verb('get', 'job', id=job_resp.ref_id)}; "
                    f"descriptors land on {render_verb('get', 'structure', id=slug, view='electronic')}"
                    f"."
                ),
            )
        return Response(
            ref_id=job_resp.ref_id,
            body=(
                f"# electronic_analysis dispatched to the DFT node{note}\n"
                f"st{ref.id} ({slug}) · single point at the stored "
                f"geometry · descriptors: "
                f"{', '.join(analysis) or 'all auto-detected'}\n\n"
                f"{job_resp.body}\n\n"
                "On completion the run stamps Bader/d-band/PDOS/COHP "
                "descriptors + 'mechanism evidence' onto the design. "
                f"Poll: {render_verb('get', 'structure', id=slug, view='electronic')}"
                "."
            ),
        )

    # ── get ──────────────────────────────────────────────────────────
    def get(
        self,
        *,
        id: str | int | None = None,
        view: str | None = None,
        args: dict[str, Any] | None = None,
        source: str | None = None,
        q: str | None = None,
        **_kw: Any,
    ) -> Response:
        # ``source=`` — on-demand hydrate from an external catalyst DB (T6).
        # The MCP ``get`` tool has no top-level ``source=``/query-filter
        # params yet, so a caller reaches this via
        # ``get(kind='structure', args={'source': 'catalysis-hub', ...})``
        # — the dispatcher forwards the whole ``args=`` dict verbatim
        # because this handler already opts into an ``args`` kwarg (see
        # ``DispatchMixin._invoke_handler``). A direct Python caller (tests,
        # a future in-proc dispatch) may also pass ``source=``/``q=``
        # top-level; both routes are honoured.
        a = args or {}
        src = (source or a.get("source") or "").strip() or None
        if view == "log" and src is not None:
            raise BadInput(
                "structure logs read stored events and cannot hydrate external sources",
                next='get {"path": "structure/get", "id": "<slug>", "view": "log"} without source=',
            )
        if view in ("completion", "completion_digest") and src is not None:
            raise BadInput(
                "completion reads cannot hydrate external sources",
                next='get {"path": "structure/get", "id": "<slug>", "view": "completion"} '
                "without source=",
            )
        if view == "raw" and src is not None:
            raise BadInput(
                "structure raw records read stored refs and cannot hydrate "
                "external sources",
                next='get {"path": "structure/get", "id": "<slug>", "view": "raw"} without source=',
            )
        if src is not None:
            query = q if q is not None else a.get("q")
            if id is not None and str(id).strip() and not a.get("config_id"):
                a = {**a, "config_id": str(id).strip()}
            return self._get_external(source=src, q=query, args=a)
        if id is None or (isinstance(id, str) and id.strip() in ("", "/")):
            if view in ("completion", "completion_digest"):
                raise BadInput(
                    "completion requires a specific structure id",
                    next='get {"path": "structure/get"} to list designs, then '
                    'get {"path": "structure/get", "id": "<slug>", "view": "completion"}',
                )
            return self._render_list()
        ref = resolve_live_slug_ref(self.store, kind="structure", id=str(id).strip())
        if view == "log":
            from precis.handlers._event_log_render import render_event_log

            return render_event_log(self.store, ref.id)
        if view in ("completion", "completion_digest"):
            from precis.structure.completion_read import (
                STRUCTURE_ARGS,
                read_structure_completion,
            )

            try:
                body = read_structure_completion(
                    self.store, ref.id, a, digest=view == "completion_digest"
                )
            except (ValueError, TypeError) as exc:
                raise BadInput(str(exc), options=sorted(STRUCTURE_ARGS)) from exc
            if body is None:
                raise NotFound(
                    f"structure {id!r} no longer exists",
                    next='get {"path": "structure/get"} to list live designs',
                )
            return Response(body=body, ref_id=ref.id)
        if view == "pourbaix":
            # No scene needed — the map reads job meta, not geometry, so it
            # also answers for a structure whose atoms never landed.
            from precis.quest import pourbaix_map

            return Response(
                body=pourbaix_map.render_structure_maps(
                    ref, pourbaix_map.maps_for_structure(self.store, ref)
                )
            )
        if view == "staircase":
            return self._render_staircase(ref, a)
        if view == "generator":
            # meta only — no Scene hydration, so it also answers for a
            # generated design whose atoms never landed (gr514060).
            return self._render_generator(ref)
        if view == "pathways":
            # meta only — the pathway list reads refs.meta, not geometry.
            return self._render_pathways(ref)
        if view == "raw":
            from precis.handlers._raw_render import render_raw

            return Response(
                body=render_raw(
                    self.store,
                    ref,
                    self.store.tags_for(ref.id),
                    meta_key=a.get("meta_key"),
                ),
                result_count=1,
            )
        scene, handles = self.store.structure_load(ref.id)
        if view is None:
            return self._toc_response(scene, ref, handles)
        if view == "atoms":
            return self._toc_response(scene, ref, handles, inline_atoms=True)
        if view == "runs":
            return self._render_runs(ref)
        if view == "markers":
            return self._render_markers(scene)
        if view in ("ray", "rays"):
            return self._render_rays(view, ref, scene, args or {})
        if view == "inspect":
            return self._render_inspect(ref, scene, args or {})
        if view == "literature":
            return self._render_literature(scene, ref)
        if view == "pair":
            return self._render_pair(ref, scene, a)
        if view == "neb":
            return self._render_neb(ref, a)
        if view == "md":
            return self._render_md(ref, a)
        if view == "electronic":
            return self._render_electronic(ref, a)
        if view == "links":
            # Graph-completeness audit item 1 (OPEN-ITEMS.md 🕸️) — sweep of
            # every Handler-direct kind alongside the paper fix.
            from precis.handlers._links_render import render_links_view

            return render_links_view(
                self.store,
                ref,
                sense="structure",
                limit=a.get("limit"),
                cursor=a.get("cursor"),
            )
        if view in _EXPORT_VIEWS:
            return self._render_export(view, scene, str(ref.slug or id), meta=ref.meta)
        if view in _NAV_VIEWS:
            return self._render_nav(view, scene, args or {})
        if view not in _PROBE_VIEWS:
            raise BadInput(
                f"unknown structure view {view!r}",
                next=f"view= one of {list(_VIEWS)}, or omit for the TOC",
            )
        return self._render_probe(view, scene, args or {}, ref=ref)

    def eye(
        self,
        *,
        id: Any = None,
        extent: Any = "fisheye",
        q: str | None = None,
        ring: Any = None,
    ) -> Response:
        """The fisheye ladder — a bare ``st<id>``/slug is the note eye
        (default), ``<ref>~<focus>`` the spatial eye
        (:mod:`precis.handlers._structure_eye`; structure-workspaces 2e).
        ``st<id>#<label>`` is the ``~`` form's alias
        (precis-structure-help's atom addressing). A list of ids is the
        shared batch eye on the note eyes (gr659493)."""
        if isinstance(id, (list, tuple)):
            return super().eye(id=id, extent=extent, q=q, ring=ring)
        from precis.handlers._eye import EYE_NEXT
        from precis.handlers._structure_eye import recall_refusal, render
        from precis.utils.eye_render import parse_extent

        try:
            ext, recall = parse_extent(extent)
        except ValueError as exc:
            raise BadInput(str(exc), next=EYE_NEXT) from exc
        s = str(id or "").strip()
        if s.startswith("structure:"):
            s = s[len("structure:") :]
        focus = ""
        base = s
        if "~" in s:
            base, _sep, focus = s.partition("~")
        elif "#" in s and handle_registry.parse(s.partition("#")[0]):
            # st<id>#<focus> — the precis-structure-help atom alias.
            base, _sep, focus = s.partition("#")
        ref = resolve_live_slug_ref(self.store, kind="structure", id=base)
        if not focus:
            # Bare ref (or an empty trailing separator like `st7#`).
            return super().eye(id=base, extent=extent, q=q, ring=ring)
        if "~" in s and focus.lstrip("-").isdigit():
            # A digit ~ suffix is the chunk selector (st<id>~<ord>),
            # not an atom — the base eye owns it and needs the suffix.
            return super().eye(id=s, extent=extent, q=q, ring=ring)
        if recall:
            raise recall_refusal()
        scene, _handles = self.store.structure_load(ref.id)
        if focus.startswith("ray:"):
            return Response(body=self._ray_eye(ref, scene, focus[4:].strip(), ext))
        return Response(
            body=render(
                self.store, ref, scene, scene.resolve_atom(focus), ext, q=q, ring=ring
            )
        )

    def _ray_eye(self, ref: Any, scene: Scene, name: str, ext: Any) -> str:
        """``st<id>~ray:<name>``: ``kwd`` the header, ``summary`` + per-field
        counts, ``verbatim`` and up the hits (a bare structure has no
        blocks or pockets to cross; its π systems are on the hits)."""
        from precis.workers.working_set import Extent

        lines = self._render_rays("ray", ref, scene, {"name": name}).body.splitlines()
        if ext == Extent.TOC:
            return lines[0]
        counts: dict[str, int] = {}
        for ln in lines[1:]:
            parts = ln.split()
            if len(parts) > 2 and parts[1] == "Å":
                f = parts[2].split(".")[0]
                counts[f] = counts.get(f, 0) + 1
        summary = [
            lines[0],
            "hits: " + " · ".join(f"{k} {v}" for k, v in counts.items()),
        ]
        if ext == Extent.SUMMARY:
            return "\n".join(summary)
        return "\n".join([*summary, *lines[1:]])

    def _render_staircase(self, ref: Any, args: dict[str, Any]) -> Response:
        """``view='staircase'`` — the reaction staircase of this
        structure's best linked pathway (SPSO slice 3), re-tilted at
        ``args['U']`` (V vs RHE; default the serving quest's operating
        point, else the pathway's recorded one, else 0).

        The render itself is the pathway handler's — the affine adapter
        lives in the plugin and core may not import it
        (``tests/test_plugin_import_boundary.py``), so this resolves the
        best pathway in core (``precis.quest.staircase``) and delegates
        through :meth:`Hub.sibling`. A structure without a ready linked
        pathway gets the honest no-pathway answer; a missing plugin
        degrades to the same."""
        u_raw = args.get("U")
        u: float | None = None
        if u_raw is not None:
            if (
                isinstance(u_raw, bool)
                or not isinstance(u_raw, int | float)
                or not math.isfinite(u_raw)
            ):
                raise BadInput(
                    f'"U": {json.dumps(u_raw, ensure_ascii=False, default=str)}: U must be a finite number (V vs RHE)',
                    next='get {"path": "structure/get", "id": "<slug>", "view": "staircase", "U": 0.9}',
                )
            u = float(u_raw)
        from precis.quest import staircase as sq

        pw = sq.best_pathway(self.store, int(ref.id))
        handle = (
            handle_registry.try_format("structure", int(ref.id))
            or f"structure:{ref.id}"
        )
        head = (ref.title or "").splitlines()[0] if ref.title else handle
        if pw is None:
            return Response(
                body=(
                    f"# reaction staircase — {handle} {head}\n\n"
                    "no staircase — no ready pathway is linked to this "
                    "structure (the harvest wires candidates to their "
                    "evaluating pathway with a `related-to` link)."
                )
            )
        # the picked point (gr489471) rides through to the pathway render,
        # which validates it; point= carries its own U
        fwd: dict[str, Any] = {k: args[k] for k in ("pH", "point") if k in args}
        if u is None and "point" not in fwd:
            u = sq.quest_operating_u(self.store, int(ref.id))
        pw_handle = (
            handle_registry.try_format("pathway", int(pw.id)) or f"pathway:{pw.id}"
        )
        try:
            pw_handler = self.hub.sibling("pathway")
        except (KeyError, ImportError, InitError) as exc:
            # plugin absent (no entry point / its import fails) or its
            # init guard tripped
            log.debug("structure %s: pathway sibling unavailable (%s)", ref.id, exc)
            body = (
                f"(staircase render unavailable — the pathway kind is not "
                f"installed here; best linked pathway is {pw_handle})"
            )
        else:
            # the pathway kind is slug-keyed — a bare ref_id would hit its
            # cite_key lookup, never the ref table. Omit U entirely when no
            # quest/point is recorded — the pathway side then falls back to
            # its own operating point (args={'U': None} is a caller bug it
            # rejects). A failure inside the render is the render's, not a
            # missing plugin: it propagates.
            body = pw_handler.get(
                id=str(pw.slug or pw.id),
                view="staircase",
                args={**({"U": u} if u is not None else {}), **fwd},
            ).body
        return Response(
            body=(
                f"# reaction staircase — {handle} {head}\n"
                f"best linked pathway: {pw_handle} "
                f"({(pw.title or '').splitlines()[0] if pw.title else '?'})\n\n"
                f"{body}"
            )
        )

    def _render_pathways(self, ref: Any) -> Response:
        """``view='pathways'`` — every live pathway that ran on this
        candidate (``meta.candidate_ref``, stamped by the quest harvest at
        dispatch — gr540871) with its status and a results-keys summary,
        so "which ready pathways of stN carry ``che_affine``/``her``"
        needs no SQL detour. Meta-only like ``view='pourbaix'``: answers
        for a candidate whose atoms never landed."""
        with self.store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT refs.ref_id, slug_id.id_value, refs.title, refs.meta, "
                "refs.updated_at FROM refs "
                "LEFT JOIN ref_identifiers slug_id "
                "  ON slug_id.ref_id = refs.ref_id AND slug_id.id_kind = 'cite_key' "
                "WHERE refs.kind = 'pathway' AND refs.retired_at IS NULL "
                "  AND refs.meta->>'candidate_ref' = %s "
                "ORDER BY refs.ref_id DESC",
                (str(ref.id),),
            ).fetchall()
        handle = (
            handle_registry.try_format("structure", int(ref.id))
            or f"structure:{ref.id}"
        )
        head = (ref.title or "").splitlines()[0] if ref.title else handle
        if not rows:
            return Response(
                body=(
                    f"# pathways — {handle} {head}\n\n"
                    "no pathway names this structure as its candidate "
                    "(meta.candidate_ref) — a quest harvest stamps it when it "
                    "dispatches an autocatpath run for the candidate."
                )
            )
        table = []
        for ref_id, slug, title, meta, updated in rows:
            meta = meta or {}
            res = meta.get("results")
            keys = ", ".join(sorted(res)) if isinstance(res, dict) and res else "-"
            pw_handle = (
                handle_registry.try_format("pathway", int(ref_id))
                or f"pathway:{ref_id}"
            )
            table.append(
                {
                    "pathway": f"{pw_handle} {slug or ''}".rstrip(),
                    # gr592665: the human title beside the slug — the slug alone
                    # never said which reaction the run priced.
                    "title": (title or "").splitlines()[0] if title else "-",
                    "status": str(meta.get("status") or "?"),
                    "tier": str(meta.get("tier") or "-"),
                    "results": keys,
                    "updated": f"{updated:%Y-%m-%d %H:%MZ}",
                }
            )
        body = (
            f"# pathways — {handle} {head}\n"
            f"{len(table)} pathway(s) ran on this candidate (meta.candidate_ref):\n"
            + render_agent_table(
                table,
                schema=["pathway", "title", "status", "tier", "results", "updated"],
            )
        )
        # The hint names a ready pathway carrying the staircase export
        # first — view='staircase' on one without che_affine only lists
        # what's missing.
        nxt = next(
            (
                slug
                for _id, slug, _t, meta, _u in rows
                if slug
                and (meta or {}).get("status") == "ready"
                and isinstance((meta or {}).get("results"), dict)
                and (meta["results"]).get("che_affine")
            ),
            next((slug for _id, slug, _t, _m, _u in rows if slug), None),
        )
        if nxt:
            body += (
                f"\n\nnext: {render_verb('get', 'pathway', id=str(nxt), view='analysis')} · "
                "view='staircase' for the per-rung ΔG(U)"
            )
        return Response(body=body)

    def _get_external(
        self, *, source: str, q: str | None, args: dict[str, Any]
    ) -> Response:
        """On-demand hydrate one (or a filtered set of) external config(s)
        from ``source``. First touch: fetch → adapter →
        ``store.structure_import`` (idempotent) → render with a citation
        footer. A caller who names an exact ``config_id=`` gets a
        network-free cache hit when that config is already imported — the
        by-id short-circuit checks ``ref_identifiers`` before ever calling
        the fetch layer. A broad filter-only query (``surface_composition=``/
        ``facet=``/``q=`` with no ``config_id=``) always refetches — there's
        no way to know in advance whether the source has new configs
        matching those filters."""
        try:
            adapter_fn = get_adapter(source)
        except ValueError as exc:
            raise BadInput(
                str(exc),
                next='get {"path": "structure/get", "source": "<catalysis-hub|qmof|core-mof>", "config_id": "<id>"}'
                ' or get {"path": "structure/get", "id": "mp-<n>", "source": "materials-project"}',
            ) from exc

        config_id = args.get("config_id")
        if config_id:
            existing_ref_id = self.store.find_ref_by_identifier(
                source, str(config_id), kind="structure"
            )
            if existing_ref_id is not None:
                return self._render_hydrated(
                    [(existing_ref_id, source, str(config_id), None)], cached=True
                )

        if source in mof.CIF_ADAPTERS:
            return self._get_bundle_record(source, config_id, adapter_fn)
        if source == "materials-project":
            return self._get_materials_project(adapter_fn, config_id)
        if source != "catalysis-hub":
            raise BadInput(
                f"on-demand hydrate has no fetch layer wired for source={source!r} yet",
                next="known sources: catalysis-hub, qmof, core-mof, materials-project",
            )
        filters = _resolve_catalysis_hub_filters(q, args)
        try:
            raw_records = catalysis_hub.fetch_config(**filters)
        except catalysis_hub.CatalysisHubUnsupported as exc:
            raise Unsupported(
                str(exc), next="pip install --force-reinstall 'precis-mcp'"
            ) from exc
        except catalysis_hub.CatalysisHubAuthRequired as exc:
            raise Unsupported(
                str(exc),
                next=(
                    f"the {catalysis_hub.CATHUB_KEY_SECRET} secret is rejected "
                    "— replace it on the /secrets page"
                    if exc.keyed
                    else f"set the {catalysis_hub.CATHUB_KEY_SECRET} secret "
                    "(SUNCAT-issued key) on the /secrets page, then retry"
                ),
            ) from exc

        if not raw_records:
            return Response(
                body=f"no {source} configs match {filters!r}\n\n"
                "Next: widen surface_composition=/facet=, or omit filters "
                "for a broader sweep."
            )

        imported: list[tuple[int, str, str, dict[str, Any] | None]] = []
        for raw in raw_records:
            scene, run, ext_id = adapter_fn(raw)
            ref_id = self.store.structure_import(scene, run, ext_id)
            imported.append((ref_id, ext_id.dataset, ext_id.config_id, run.method))

        if config_id:
            matched = [row for row in imported if row[2] == str(config_id)]
            if not matched:
                # The fetch returned configs but none is the requested id —
                # never silently substitute an unrelated record as if it were
                # the one asked for (it could feed the wrong substrate to a
                # quest). Report the miss instead.
                return Response(
                    body=f"no {source} config with config_id={config_id!r} in "
                    f"the fetched set (filters {filters!r} returned "
                    f"{len(imported)} other config(s))\n\n"
                    "Next: check the config_id, or omit it to browse the "
                    "filtered set."
                )
            imported = matched

        return self._render_hydrated(imported, cached=False)

    def _get_bundle_record(
        self, source: str, config_id: Any, adapter_fn: Any
    ) -> Response:
        """Import one QMOF / CoRE MOF record by id (the by-id cache hit has
        already been checked). The NAS bundle index comes first: it holds
        the CIF and, for QMOF, the PBE energy. With no index, QMOF falls
        back to MPContribs when the Materials Project key is in the vault
        (geometry only: MPContribs has no QMOF total energy); otherwise the
        refusal names the index-build command."""
        from precis.config import struct_bundle_index_dir

        if not config_id:
            raise BadInput(
                f"a {source} lookup needs config_id= (the record id); "
                "there is no filter search over a bundle",
                next=f"{render_verb('get', 'structure', source=source, config_id='<id>')}",
            )
        record_id = str(config_id).strip()
        index_dir = struct_bundle_index_dir()
        note: str | None = None
        try:
            raw = bundle_index.load_record(source, record_id, index_dir)
        except bundle_index.BundleIndexError as exc:
            if not bundle_index.index_path(source, index_dir).is_file():
                raw = (
                    self._qmof_from_mpcontribs(record_id) if source == "qmof" else None
                )
                if raw is None:
                    raise Unsupported(str(exc), next=exc.next) from exc
                note = (
                    "no energy: fetched from MPContribs, which has no QMOF total "
                    "energy; index the figshare bundle for PBE energies"
                )
            else:
                raise Unsupported(str(exc), next=exc.next) from exc
        except CifRefused as exc:
            raise BadInput(str(exc), next=exc.next) from exc
        if raw is None:
            raise NotFound(
                f"no {source} record {record_id!r} in the bundle index",
                next="check the id (QMOF ids look like 'qmof-1a2b3c4'; CoRE MOF "
                "ids are the CIF file stem, e.g. 'ABAVIJ_clean')",
            )
        try:
            scene, run, ext_id = adapter_fn(raw)
        except CifRefused as exc:
            raise BadInput(str(exc), next=exc.next) from exc
        except CifUnsupported as exc:
            raise Unsupported(
                str(exc), next="install it:  pip install 'precis-mcp[dft]'"
            ) from exc
        if note is None and run.energy is None:
            note = "no energy (geometry only)"
        ref_id = self.store.structure_import(scene, run, ext_id)
        return self._render_hydrated(
            [(ref_id, ext_id.dataset, ext_id.config_id, run.method)],
            cached=False,
            note=note,
        )

    def _qmof_from_mpcontribs(self, record_id: str) -> dict[str, Any] | None:
        """One QMOF raw record from MPContribs, or ``None`` when the
        Materials Project key is not in the vault (never required)."""
        from precis import secrets
        from precis.workers.job_types.pourbaix_bulk import MP_API_KEY_SECRET

        api_key = (secrets.get_secret(MP_API_KEY_SECRET) or "").strip()
        if not api_key:
            return None
        import httpx

        from precis.utils.http import VendorError

        try:
            raw = mof.fetch_qmof_mpcontribs(record_id, api_key)
        except (httpx.HTTPError, VendorError, ValueError) as exc:
            raise Upstream(
                f"MPContribs qmof lookup for {record_id!r} failed: {exc}",
                next="retry in a minute, or index the QMOF bundle with "
                "`precis structure index-bundle qmof <bundle path>`",
            ) from exc
        if raw is None:
            raise NotFound(
                f"MPContribs has no qmof record {record_id!r}",
                next="check the id (QMOF ids look like 'qmof-1a2b3c4')",
            )
        return raw

    def _get_materials_project(self, adapter_fn: Any, config_id: object) -> Response:
        """Hydrate one Materials Project material by ``mp-<n>`` (cache hit
        already short-circuited by the caller)."""
        material_id = str(config_id or "").strip()
        if not materials_project.valid_material_id(material_id):
            raise BadInput(
                f"materials-project needs an mp-<digits> id, got {material_id!r}",
                next='get {"path": "structure/get", "id": "mp-149", "source": "materials-project"}',
            )
        try:
            raw = materials_project.fetch_record(material_id)
        except materials_project.MaterialsProjectKeyMissing as exc:
            raise Unsupported(
                str(exc),
                next=f"set the {materials_project.MP_KEY_SECRET} secret "
                "(free key from the Materials Project API page) on the "
                "/secrets page, then retry",
            ) from exc
        except materials_project.MaterialsProjectAuthRejected as exc:
            raise Unsupported(
                str(exc),
                next=f"replace the {materials_project.MP_KEY_SECRET} secret "
                "on the /secrets page",
            ) from exc
        if raw is None:
            return Response(
                body=f"materials-project has no material {material_id!r}\n\n"
                "Next: check the id on the Materials Project site."
            )
        try:
            scene, run, ext_id = adapter_fn(raw)
        except ValueError as exc:
            raise BadInput(
                str(exc),
                next="pick another material (ordered structure with a "
                "formation energy)",
            ) from exc
        ref_id = self.store.structure_import(scene, run, ext_id)
        return self._render_hydrated(
            [(ref_id, ext_id.dataset, ext_id.config_id, run.method)], cached=False
        )

    def _render_hydrated(
        self,
        rows: list[tuple[int, str, str, dict[str, Any] | None]],
        *,
        cached: bool,
        note: str | None = None,
    ) -> Response:
        """Render on-demand-hydrate result(s) — a full TOC + citation footer
        for a single config (the common case: a by-id hit, or a filtered
        fetch that resolved to exactly one record), else a summary table.
        ``note`` (one record only) rides on the footer, e.g. that the
        record carries no energy."""
        if len(rows) == 1:
            ref_id, dataset, config_id, method = rows[0]
            ref = self.store.get_ref(kind="structure", id=ref_id)
            assert ref is not None
            scene, handles = self.store.structure_load(ref.id)
            head_verb = "cached" if cached else "hydrated"
            body = self._toc_response(scene, ref, handles, head_verb=head_verb).body
            if method is None:
                method = (self._external_provenance(ref.id) or {}).get("method") or {}
            doi = method.get("dataset_doi")
            footer = f"\n\n# source: {dataset} · config {config_id}"
            if doi:
                footer += f" · doi:{doi}"
            if note:
                footer += f" · {note}"
            return Response(body=body + footer)

        table_rows = []
        for ref_id, dataset, config_id, method in rows:
            ref = self.store.get_ref(kind="structure", id=ref_id)
            handle = handle_registry.try_format("structure", ref_id, chunk=False) or "—"
            doi = (method or {}).get("dataset_doi") or "—"
            table_rows.append(
                {
                    "handle": handle,
                    "design": ref.slug if ref else "—",
                    "dataset": dataset,
                    "config_id": config_id,
                    "doi": doi,
                }
            )
        return Response(
            body=f"# {len(table_rows)} hydrated structure(s)\n"
            + render_agent_table(
                table_rows, schema=["handle", "design", "dataset", "config_id", "doi"]
            )
        )

    def _render_export(
        self, view: str, scene: Scene, slug: str, *, meta: dict[str, Any] | None = None
    ) -> Response:
        """Emit the geometry as a file format. POSCAR/extXYZ/PDB are pure; CIF
        needs ASE (the optional ``[dft]`` extra) — a missing one is Unsupported
        with an install hint, not a crash. PDB names residues from the ref's
        ``meta['chain_atoms']`` when a ``realize_chain`` mint wrote one."""
        if view == "poscar":
            return Response(body=export.to_poscar(scene))
        if view == "extxyz":
            return Response(body=export.to_extxyz(scene))
        if view == "pdb":
            return Response(
                body=export.to_pdb(scene, chain_atoms=(meta or {}).get("chain_atoms"))
            )
        # cif
        if not export.ase_available():
            raise Unsupported(
                "CIF export needs ASE",
                next="install it:  pip install 'precis-mcp[dft]'  (POSCAR/extXYZ work without it)",
            )
        return Response(body=export.to_cif(scene))

    #: Record-descriptor keys pre-0252 rows packed into ``method`` — the
    #: fallback a ``descriptor IS NULL`` row still answers with.
    _DESCRIPTOR_KEYS = ("facet", "surface_composition", "reactants", "products")

    def _external_provenance(self, ref_id: int) -> dict[str, Any] | None:
        """The design's newest external-provenance run, if any (migration 0084). Non-``None`` means this design mirrors an imported
        dataset entry (OC20/OC22, Materials Project, …) — it must stay a
        faithful, read-only reference; all work branches via ``derive``.

        Returns ``{"method", "descriptor"}``: the method fingerprint plus
        the record-level descriptors (facet/composition/reactants/products)
        which moved to their own column in 0252 — a row that predates the
        column still carries them inside ``method``, so read them back out.

        Queried directly against ``struct_runs`` rather than through
        ``store.structure_runs`` so this guard is correct regardless of
        whether that helper's own column list has caught up with 0084 yet."""
        with self.store.pool.connection() as conn:
            row = conn.execute(
                "SELECT method, descriptor FROM struct_runs "
                "WHERE ref_id = %s AND provenance = 'external' "
                "ORDER BY id DESC LIMIT 1",
                (ref_id,),
            ).fetchone()
        if row is None:
            return None
        method = row[0] or {}
        descriptor = row[1] or {
            k: method[k] for k in self._DESCRIPTOR_KEYS if k in method
        }
        return {"method": method, "descriptor": descriptor}

    def _runs_provenance(
        self, run_ids: list[int]
    ) -> dict[int, tuple[str, dict[str, Any] | None]]:
        """``{run_id: (provenance, method)}`` for a batch of run ids
        (migration 0084) — a direct query for the same reason as
        ``_external_provenance`` above."""
        if not run_ids:
            return {}
        with self.store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT id, provenance, method FROM struct_runs WHERE id = ANY(%s)",
                (run_ids,),
            ).fetchall()
        return {int(rid): (prov, method) for rid, prov, method in rows}

    def _atom_view_calc_row(
        self, ref_id: int, *, run_id: int | None, on_version: int
    ) -> dict[str, Any] | None:
        """The struct_runs row backing view='atom''s ``calc:`` header (gripe
        161576 remainder) — same run selection as ``_resolve_forces`` (a
        pinned ``run_id``, else the latest run at the design's CURRENT
        version, FIX 2), but NOT restricted to force-bearing rows: an
        external import's energy-only row, or a computed run whose per-atom
        forces never landed, still deserves a calculator-identity line. One
        direct ``struct_runs`` query, the same rationale as
        ``_external_provenance`` above — provenance/method (0084) aren't in
        ``structure_run_forces``'s own column list."""
        with self.store.pool.connection() as conn:
            if run_id is not None:
                row = conn.execute(
                    "SELECT provenance, model, params, method FROM struct_runs "
                    "WHERE id = %s AND ref_id = %s",
                    (run_id, ref_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT provenance, model, params, method FROM struct_runs "
                    "WHERE ref_id = %s AND on_version = %s "
                    "ORDER BY id DESC LIMIT 1",
                    (ref_id, on_version),
                ).fetchone()
        if row is None:
            return None
        provenance, model, params, method = row
        return {
            "provenance": provenance,
            "model": model,
            "params": params,
            "method": method,
        }

    def _render_md(self, ref: Any, args: dict[str, Any]) -> Response:
        """``view='md'`` — the MD runs on this design (``struct_md_runs``;
        gr606465). ``args={'run': N}`` opens one run: scalars, the MSD
        series and the RDF peak table; ``args={'run': N,
        'trajectory': true}`` dumps the stored extXYZ frames (the
        trajectory handle the mint ack names)."""
        run_arg = args.get("run")
        if run_arg is not None:
            return self._render_md_run(ref, run_arg, args)
        runs = self.store.struct_md_runs_for(ref.id)
        if not runs:
            return Response(
                body=f"# {ref.slug}: no MD runs\n\n"
                + render_next_section(
                    [
                        (
                            'create {"path": "structure/put", "id": "<slug>", "mode": "md", "fidelity": "ml"}',
                            "queue an NVT run",
                        ),
                    ]
                )
            )
        rows = []
        for r in runs:
            msd = r.get("msd") or {}
            final = msd.get("final_A2")
            rows.append(
                {
                    "run": r["id"],
                    "status": r["status"],
                    "fidelity": r["fidelity"],
                    "model": r["model"] or "—",
                    "T/K": "—"
                    if r["temperature_k"] is None
                    else f"{r['temperature_k']:.0f}",
                    "steps": "—" if r["n_steps"] is None else str(r["n_steps"]),
                    "frames": "—" if r["n_frames"] is None else str(r["n_frames"]),
                    "MSD Å²": "—" if final is None else f"{final:.3f}",
                    "job": f"jo{r['job_ref_id']}" if r["job_ref_id"] else "—",
                }
            )
        return Response(
            body=f"# {ref.slug}: {len(runs)} MD run(s)\n"
            + render_agent_table(
                rows,
                schema=[
                    "run",
                    "status",
                    "fidelity",
                    "model",
                    "T/K",
                    "steps",
                    "frames",
                    "MSD Å²",
                    "job",
                ],
            )
            + f"\n\nOne run: {render_verb('get', 'structure', id=ref.slug, view='md', args={'run': '<N>'})}."
        )

    def _render_md_run(self, ref: Any, run_arg: Any, args: dict[str, Any]) -> Response:
        """``view='md', args={'run': N}`` — one run's scalars, MSD series
        and RDF peaks; ``trajectory: true`` returns the raw extXYZ (the
        trajectory handle). The run must belong to this design."""
        try:
            run_id = int(run_arg)
        except (TypeError, ValueError) as exc:
            raise BadInput(
                f"args 'run' must be a run id, got {run_arg!r}",
                next=f"{render_verb('get', 'structure', id=ref.slug, view='md')} "
                "for the run list",
            ) from exc
        run = self.store.struct_md_get(run_id)
        if run is None or int(run["structure_ref_id"]) != ref.id:
            raise BadInput(
                f"md run {run_id} doesn't belong to {ref.slug}",
                next=f"{render_verb('get', 'structure', id=ref.slug, view='md')} "
                "for the run list",
            )
        if args.get("trajectory"):
            traj = run.get("trajectory")
            if not traj:
                raise BadInput(
                    f"md run {run_id} has no stored trajectory "
                    f"(status {run['status']})",
                    next=f"{render_verb('get', 'structure', id=ref.slug, view='md', run=run_id)}"
                    f" for the summary",
                )
            return Response(body=traj)
        lines = [
            f"# md run {run_id} — st{run['structure_ref_id']} · {run['status']}",
            f"{run['fidelity']}/{run['model']} · version "
            f"{run['on_version']}"
            + (f" · wall {run['wall_s']:.0f} s" if run.get("wall_s") else "")
            + (f" · job jo{run['job_ref_id']}" if run.get("job_ref_id") else ""),
        ]
        if run["status"] == "succeeded":
            lines.append(
                f"thermostat {run['temperature_k']:.0f} K (measured mean "
                f"{run['temp_mean_k']:.1f} K) · {run['n_steps']} steps · "
                f"{run['n_frames']} frames"
            )
            lines.append(
                f"E_pot {run['e_pot_mean_ev']:.4f} ± "
                f"{run['e_pot_std_ev']:.4f} eV (mean ± sd over samples)"
            )
        elif run["status"] == "failed":
            lines.append("failed — see the job's job_event for the reason")
        msd = run.get("msd") or {}
        series = msd.get("msd_A2") or []
        if series:
            t = msd.get("t_ps") or []
            lines.append(
                f"MSD over {msd.get('n_mobile')} mobile atom(s): "
                f"{series[0]:.4f} → {series[-1]:.4f} Å² "
                f"({t[0] if t else 0:g} → {t[-1] if t else 0:g} ps, "
                f"{len(series)} samples)"
            )
        rdf = run.get("rdf") or {}
        pairs = rdf.get("pairs") or {}
        if pairs:
            peaks = []
            for key, p in pairs.items():
                g = p.get("g") or []
                if not g or max(g) <= 0:
                    continue
                i = g.index(max(g))
                peaks.append(
                    {
                        "pair": key,
                        "r_peak Å": f"{p['r'][i]:.2f}",
                        "g(r)": f"{g[i]:.2f}",
                        "n_pairs": p.get("n_pairs"),
                    }
                )
            if peaks:
                lines.append("")
                lines.append(
                    "RDF first peaks "
                    + render_agent_table(
                        peaks,
                        schema=["pair", "r_peak Å", "g(r)", "n_pairs"],
                    )
                )
        if run.get("trajectory"):
            lines.append(
                f"\nTrajectory: {render_verb('get', 'structure', id=ref.slug, view='md', run=run_id, trajectory='<true>')}"
                f" "
                f"— {run['n_frames']} extXYZ frames."
            )
        return Response(body="\n".join(lines))

    def _render_runs(self, ref: Any) -> Response:
        """The design's compute history — the fidelity levels over time (§9),
        each row labeled with its provenance (``computed`` vs ``external``) and, for an imported row, its method fingerprint."""
        runs = self.store.structure_runs(ref.id)
        if not runs:
            return Response(
                body=f"# {ref.slug}: no compute runs yet\n\n"
                f"Next: {render_verb('edit', 'structure', id=str(ref.slug), ops=[{'op': 'relax', 'fidelity': 'clean'}])}"
            )
        prov = self._runs_provenance([r["id"] for r in runs])
        rows = []
        for r in runs:
            provenance, method = prov.get(r["id"], ("computed", None))
            rows.append(
                {
                    "run": f"r{r['id']}",
                    "fidelity": r["fidelity"],
                    "status": r["status"],
                    "conv": "yes" if r["converged"] else "no",
                    "steps": str(r["n_steps"]),
                    "energy": "—" if r["energy"] is None else f"{r['energy']:.4f}",
                    "max_force": "—"
                    if r["max_force"] is None
                    else f"{r['max_force']:.4f}",
                    "v": str(r["on_version"]),
                    "provenance": provenance,
                    "method": _format_method_fingerprint(method)
                    if provenance == "external"
                    else "—",
                    # gripe 161576: which runs carry a per-atom force estimate,
                    # and whether it's a real emt/ml force or the cheap EMT
                    # approximation (rung 0 has no calculator of its own).
                    "forces": _describe_run_forces(r.get("forces")),
                }
            )
        return Response(
            body=f"# {ref.slug}: {len(runs)} compute run(s)\n"
            + render_agent_table(
                rows,
                schema=[
                    "run",
                    "fidelity",
                    "status",
                    "conv",
                    "steps",
                    "energy",
                    "max_force",
                    "v",
                    "provenance",
                    "method",
                    "forces",
                ],
            )
        )

    def _render_pair(self, ref: Any, scene: Scene, args: dict[str, Any]) -> Response:
        """``view='pair'`` — the IS/FS NEB-readiness gate table (gr512126,
        slice 2). This read-only view renders the spec's Validation gates
        and an advisory interpolation contacts row. Each row gives the
        measured input, threshold, and verdict, with a working ``next=``
        for failures and warnings. The partner goes in ``args['other']`` (``fs``/``vs`` also
        accepted), matching ``view='diff'``."""
        from precis.structure import pair_check

        other = str(args.get("other") or args.get("fs") or args.get("vs") or "").strip()
        if not other:
            raise BadInput(
                "pair needs other= (the final-state design slug)",
                next='get {"path": "structure/get", "id": "<is-slug>", "view": "pair", "other": "<fs-slug>"}',
            )
        oref = resolve_live_slug_ref(self.store, kind="structure", id=other)
        oscene, _ = self.store.structure_load(oref.id)
        is_slug = str(ref.slug or ref.id)
        fs_slug = str(oref.slug or other)
        verdict = pair_check.evaluate_pair(
            scene,
            oscene,
            is_version=int((ref.meta or {}).get("version", 0)),
            fs_version=int((oref.meta or {}).get("version", 0)),
            is_runs=self.store.structure_runs(ref.id),
            fs_runs=self.store.structure_runs(oref.id),
            is_slug=is_slug,
            fs_slug=fs_slug,
        )
        n_fail = len(verdict.failed)
        n_warn = sum(1 for g in verdict.gates if g.verdict == pair_check.WARN)
        state = (
            "NEB-ready"
            if verdict.ok and not n_warn
            else "NEB-ready (with warnings)"
            if verdict.ok
            else f"blocked — {n_fail} gate(s) failing"
        )
        rows = [
            {
                "gate": g.gate,
                "input": g.detail,
                "threshold": g.threshold,
                "verdict": g.verdict,
                "next": g.next or "—",
            }
            for g in verdict.gates
        ]
        return Response(
            body=f"# pair {is_slug} ↔ {fs_slug} · {state}\n"
            + render_agent_table(
                rows, schema=["gate", "input", "threshold", "verdict", "next"]
            )
        )

    # ── view='electronic' ────────────────────────────────────────────

    @staticmethod
    def _electronic_cell_map(run: Mapping[str, Any]) -> dict[str, str]:
        """``descriptor -> display value`` for one ``fidelity='electronic'``
        run row — the flat map both the single view and the compare view
        render from, so a descriptor can never drift out of one table."""
        params = run.get("params") or {}
        desc = params.get("descriptors") or {}
        scalars = {
            "E_tot (eV)": params.get("E_tot"),
            "E_Fermi (eV)": params.get("fermi"),
        }
        cells: dict[str, str] = {}
        for name, val in scalars.items():
            if val is not None:
                cells[name] = f"{float(val):+.4f}"
        bader = desc.get("bader") or {}
        bmap = bader.get("charges") or bader.get("counts") or {}
        if bader.get("status") == "computed" and isinstance(bmap, dict):
            suffix = " (counts)" if "counts" in bader else " (e)"
            for label in sorted(bmap, key=str):
                cells[f"bader {label}{suffix}"] = f"{float(bmap[label]):+.3f}"
        elif "bader" in desc:
            cells["bader"] = f"unavailable ({bader.get('reason') or 'no charge map'})"
        dband = desc.get("dband") or {}
        for set_name in ("dopant", "surface"):
            entry = dband.get(set_name) or {}
            if entry.get("status") == "computed":
                if entry.get("center_ev") is not None:
                    cells[f"d-band centre {set_name} (eV)"] = (
                        f"{float(entry['center_ev']):+.3f}"
                    )
                if entry.get("width_ev") is not None:
                    cells[f"d-band width {set_name} (eV)"] = (
                        f"{float(entry['width_ev']):.3f}"
                    )
            elif set_name in dband:
                cells[f"d-band {set_name}"] = (
                    f"unavailable ({entry.get('reason', '?')})"
                )
        pdos = desc.get("pdos") or {}
        for set_name in sorted(pdos, key=str):
            entry = pdos[set_name] or {}
            if entry.get("status") == "computed":
                energies = [float(e) for e in entry.get("energies_ev") or []]
                values = [float(v) for v in entry.get("d") or []]
                channel = str(entry.get("channel") or "d")
                if energies and values:
                    peak_e, _peak_v = max(zip(energies, values), key=lambda p: p[1])
                    cells[f"pdos {set_name} ({channel})"] = (
                        f"{len(energies)} pts over "
                        f"[{energies[0]:+.2f}, {energies[-1]:+.2f}] eV · "
                        f"peak {peak_e:+.2f} eV"
                    )
                else:
                    cells[f"pdos {set_name}"] = (
                        "unavailable (computed entry carried no curve)"
                    )
            else:
                cells[f"pdos {set_name}"] = f"unavailable ({entry.get('reason', '?')})"
        cohp = desc.get("cohp") or {}
        for name in sorted(cohp, key=str):
            entry = cohp[name] or {}
            if entry.get("status") == "computed":
                cells[f"ICOHP {name} (eV)"] = (
                    f"{float(entry.get('icohp_ev') or 0):+.3f}"
                )
            else:
                cells[f"ICOHP {name} (eV)"] = (
                    f"unavailable ({entry.get('reason', '?')})"
                )
        return cells

    @staticmethod
    def _electronic_computed_families(run: Mapping[str, Any]) -> list[str]:
        """The descriptor families an electronic run actually computed —
        the same ``status == 'computed'`` envelope rule as the job_type's
        ``_descriptor_present`` (dband/cohp are dicts-of-entries,
        bader/pdos single envelopes). A converged run that computed
        nothing is not evidence."""
        desc = (run.get("params") or {}).get("descriptors") or {}
        present: list[str] = []
        for key in ("bader", "dband", "pdos", "cohp"):
            block = desc.get(key)
            if not isinstance(block, dict):
                continue
            if block.get("status") == "computed" or any(
                isinstance(v, dict) and v.get("status") == "computed"
                for v in block.values()
            ):
                present.append(key)
        return present

    def _electronic_verdict(self, ref: Any, run: Mapping[str, Any]) -> str:
        """The ``mechanism evidence`` line for one electronic run —
        ``present`` only when the run computed at least one descriptor
        AND describes the current geometry. A run predating the latest
        edit, or one whose every descriptor came back ``unavailable``,
        is honestly absent."""
        if not self._electronic_computed_families(run):
            return (
                f"mechanism evidence: absent — run {run.get('id')} "
                "computed no descriptors (every family reported "
                "unavailable)"
            )
        version = int((ref.meta or {}).get("version", 0))
        on_version = int(run.get("on_version") or -1)
        if on_version != version:
            return (
                f"mechanism evidence: absent — run {run.get('id')} "
                f"describes v{on_version}; the geometry has since changed "
                f"(now v{version}), so its descriptors are stale"
            )
        return "mechanism evidence: present"

    def _render_electronic(self, ref: Any, args: dict[str, Any]) -> Response:
        """``view='electronic'`` — the ``electronic_analysis`` descriptor
        runs on this design (gr592999): Bader charges, d-band centre/
        width per atom set, dopant PDOS summary and named-bond ICOHPs —
        the orbital-level "mechanism evidence" the frontier flags.
        ``args={'other': '<slug>'}`` renders the two designs' descriptors
        side by side (the "A beats B because of an orbital shift" read).
        ``args={'run': N}`` pins an older run; default is newest."""
        other_arg = args.get("other")
        if other_arg is not None:
            return self._render_electronic_compare(ref, str(other_arg), args)
        runs = self.store.structure_electronic_runs(ref.id)
        if not runs:
            return Response(
                body=(
                    f"# {ref.slug}: no electronic-analysis runs\n\n"
                    "mechanism evidence: absent — no DFT single point has "
                    "stamped descriptors on this design.\n"
                    + render_next_section(
                        [
                            (
                                f"{render_verb('put', 'structure', id=ref.slug, mode='analyze', dopant=['<atom>|el:<El>'], bonds=[{'name': 'Pd-N', 'a': 'el:Pd', 'b': 'el:N'}])}",
                                "queue the DFT single point",
                            ),
                        ]
                    )
                )
            )
        run_arg = args.get("run")
        run = runs[0]
        if run_arg is not None:
            try:
                wanted = int(run_arg)
            except (TypeError, ValueError) as exc:
                raise BadInput(
                    f"args 'run' must be a run id, got {run_arg!r}",
                    next=f"{render_verb('get', 'structure', id=ref.slug, view='electronic')}",
                ) from exc
            match = [r for r in runs if int(r["id"]) == wanted]
            if not match:
                raise BadInput(
                    f"no electronic-analysis run {wanted} on this design",
                    next=f"{render_verb('get', 'structure', id=ref.slug, view='electronic')}"
                    " lists them",
                )
            run = match[0]
        cells = self._electronic_cell_map(run)
        rows = [{"descriptor": k, "value": cells[k]} for k in sorted(cells)]
        if len(runs) > 1:
            hist = ", ".join(str(r["id"]) for r in runs)
            hist_line = f'\n\nall descriptor runs (newest first): {hist} — "run": "<N>" pins one.'
        else:
            hist_line = ""
        return Response(
            body=(
                f"# {ref.slug}: electronic descriptors — run {run['id']} "
                f"(v{run['on_version']}, {run.get('model') or 'gpaw'})\n"
                f"{self._electronic_verdict(ref, run)}\n\n"
                + render_agent_table(rows, schema=["descriptor", "value"])
                + hist_line
                + f"\n\nCompare with another design: {render_verb('get', 'structure', id=ref.slug, view='electronic', other='<slug>')}"
                "."
            )
        )

    def _render_electronic_compare(
        self, ref: Any, other_arg: str, args: dict[str, Any]
    ) -> Response:
        """The side-by-side descriptor table for
        ``view='electronic', args={'other': '<slug>'}`` — one column per
        design, one row per descriptor (union, sorted); a descriptor a
        side lacks renders ``—`` so the asymmetry is visible, not
        silently dropped."""
        oref = resolve_live_slug_ref(self.store, kind="structure", id=other_arg.strip())
        runs_a = self.store.structure_electronic_runs(ref.id)
        runs_b = self.store.structure_electronic_runs(oref.id)
        missing = [
            str(r.slug) for r, runs in ((ref, runs_a), (oref, runs_b)) if not runs
        ]
        if missing:
            return Response(
                body=(
                    f"# electronic compare — {ref.slug} vs {oref.slug}\n\n"
                    f"no descriptor runs on: {', '.join(missing)} — "
                    "analysis must land before a compare means anything.\n"
                    + render_next_section(
                        [
                            (
                                f"{render_verb('put', 'structure', id=s, mode='analyze')}",
                                f"queue the single point on {s}",
                            )
                            for s in missing
                        ]
                    )
                )
            )
        cells_a = self._electronic_cell_map(runs_a[0])
        cells_b = self._electronic_cell_map(runs_b[0])
        keys = sorted(set(cells_a) | set(cells_b))
        rows = [
            {
                "descriptor": k,
                str(ref.slug): cells_a.get(k, "—"),
                str(oref.slug): cells_b.get(k, "—"),
            }
            for k in keys
        ]

        def _note(r: Any, run: Mapping[str, Any]) -> str:
            """A run marker for the header: ``— stale`` when the
            descriptors predate the current geometry, ``— no computed
            descriptors`` when the run produced nothing (the same rule
            as the single view's evidence line)."""
            if not self._electronic_computed_families(run):
                return ", no computed descriptors"
            version = int((r.meta or {}).get("version", 0))
            on_version = int(run.get("on_version") or -1)
            if on_version != version:
                return f", stale vs v{version}"
            return ""

        return Response(
            body=(
                f"# electronic compare — {ref.slug} (run "
                f"{runs_a[0]['id']}{_note(ref, runs_a[0])}) "
                f"vs {oref.slug} (run {runs_b[0]['id']}"
                f"{_note(oref, runs_b[0])})\n\n"
                + render_agent_table(
                    rows, schema=["descriptor", str(ref.slug), str(oref.slug)]
                )
            )
        )

    def _render_neb(self, ref: Any, args: dict[str, Any]) -> Response:
        """``view='neb'`` — the NEB edge runs touching this design as IS,
        FS or minted TS (``struct_neb_runs``; gr512126, slice 3).
        ``args={'run': N}`` opens one run: the priced scalars, the trust
        table and the band — image · E−E_IS · max |F| · the distances of
        the bonds that change IS→FS."""
        run_arg = args.get("run")
        if run_arg is not None:
            return self._render_neb_run(ref, run_arg)
        runs = self.store.struct_neb_runs_for(ref.id)
        if not runs:
            return Response(
                body=f"# {ref.slug}: no NEB runs\n\n"
                + render_next_section(
                    [
                        (
                            f"{render_verb('get', 'structure', id=ref.slug, view='pair', other='<fs-slug>')}",
                            "gate the pair first",
                        ),
                        (
                            'create {"path": "structure/put", "id": "<is-slug>", "mode": "neb", "final": "<fs-slug>"}',
                            "queue the CI-NEB edge",
                        ),
                    ]
                )
            )
        ids = {
            int(v)
            for r in runs
            for v in (r["is_ref_id"], r["fs_ref_id"], r["ts_ref_id"])
            if v is not None
        }
        names = {
            rid: (str(rl.slug) if rl.slug else f"st{rid}")
            for rid, rl in self.store.fetch_refs_by_ids(ids).items()
        }
        from precis.structure.neb import neb_engine_token

        current_engine = neb_engine_token()
        rows = []
        for r in runs:
            role = (
                "IS"
                if r["is_ref_id"] == ref.id
                else "FS"
                if r["fs_ref_id"] == ref.id
                else "TS"
            )
            eng = r.get("engine")
            rows.append(
                {
                    "run": r["id"],
                    "edge": f"{names.get(int(r['is_ref_id']), '?')}→"
                    f"{names.get(int(r['fs_ref_id']), '?')}",
                    "role": role,
                    "status": r["status"],
                    "E_a fwd": "—"
                    if r["barrier_fwd_ev"] is None
                    else f"{r['barrier_fwd_ev']:.3f}",
                    "ΔE": "—" if r["delta_e_ev"] is None else f"{r['delta_e_ev']:.3f}",
                    "trusted": "yes" if r["trusted"] else "no",
                    "model": r["model"] or "—",
                    "engine": (
                        "—"
                        if not eng
                        else eng + (" (stale)" if eng != current_engine else "")
                    ),
                    "job": f"jo{r['job_ref_id']}" if r["job_ref_id"] else "—",
                }
            )
        return Response(
            body=f"# {ref.slug}: {len(runs)} NEB run(s)\n"
            + render_agent_table(
                rows,
                schema=[
                    "run",
                    "edge",
                    "role",
                    "status",
                    "E_a fwd",
                    "ΔE",
                    "trusted",
                    "model",
                    "engine",
                    "job",
                ],
            )
            + f"\n\nBand + trust: {render_verb('get', 'structure', id=ref.slug, view='neb', args={'run': '<N>'})}."
        )

    def _render_neb_run(self, ref: Any, run_arg: Any) -> Response:
        """``view='neb', args={'run': N}`` — one run's scalars, trust table
        and band. The run must touch this design (as IS, FS or TS)."""
        try:
            run_id = int(run_arg)
        except (TypeError, ValueError) as exc:
            raise BadInput(
                f"args 'run' must be a run id, got {run_arg!r}",
                next=f"{render_verb('get', 'structure', id=ref.slug, view='neb')} "
                "for the run list",
            ) from exc
        run = self.store.struct_neb_get(run_id)
        if run is None or ref.id not in {
            run["is_ref_id"],
            run["fs_ref_id"],
            run["ts_ref_id"],
        }:
            raise BadInput(
                f"neb run {run_id} doesn't touch {ref.slug}",
                next=f"{render_verb('get', 'structure', id=ref.slug, view='neb')} "
                "for the run list",
            )
        from precis.structure.neb import neb_engine_token

        eng = run.get("engine")
        stale = bool(eng) and eng != neb_engine_token()
        lines = [
            f"# neb run {run_id} — st{run['is_ref_id']} → "
            f"st{run['fs_ref_id']} · {run['status']}",
            self._neb_scalars(run),
            f"{run['fidelity']}/{run['model']} · converged "
            f"{'yes' if run['converged'] else 'no'}"
            + (f" · wall {run['wall_s']:.0f} s" if run.get("wall_s") else "")
            + (f" · job jo{run['job_ref_id']}" if run.get("job_ref_id") else ""),
        ]
        if eng:
            lines.append(
                f"engine {eng}" + (" — stale, rerun on current" if stale else "")
            )
        if run.get("ts_ref_id"):
            lines.append(
                f"TS → st{run['ts_ref_id']} (band image {run['ts_index']}, "
                f"fmax {run['ts_fmax']})"
            )
        if run["status"] == "failed":
            reason, nxt = self._neb_failure(run)
            lines += [f"failed: {reason}", f"next: {nxt}"]
        lines.append("")
        lines.append(self._neb_trust_table(recs=list(run.get("trust") or []), run=run))
        seeds = self._neb_seed_table(run)
        if seeds:
            lines += ["", seeds]
        images = self.store.struct_neb_images(run_id)
        if images:
            lines.append("")
            lines.append(self._neb_band_table(run, images))
        return Response(body="\n".join(lines))

    @staticmethod
    def _neb_failure(run: Mapping[str, Any]) -> tuple[str, str]:
        """Why a failed run failed, and the working ``next=`` (spec: a
        failed run shows its reason and a next — denser band, more seeds,
        or fix the endpoint)."""
        recs = [r for r in (run.get("trust") or []) if r.get("verdict") == "fail"]
        if recs:
            from precis.utils.trust_gate import record_line

            reason = record_line(recs[0])
        else:
            reason = f"failed before pricing — see job jo{run.get('job_ref_id')}"
        return reason, (
            "retry with a denser band (more 'images') or more seeds "
            "('path_seeds'), or fix the endpoint geometry — "
            'create {"path": "structure/put", "id": "<is-slug>", "mode": "neb", "final": "<fs-slug>"}'
        )

    def _neb_trust_table(
        self, *, recs: list[dict[str, Any]], run: Mapping[str, Any]
    ) -> str:
        """The run-trust table: one row per stored record, ``not-run``
        rows for required checks the engine never graded (a check that
        emitted no records is not a passing one — trust_gate's rule),
        plus the slice-5 ``frequency`` slot — ``not checked`` until the
        saddle frequency pass exists. ``measured``/``tol``/``where``
        carry the diagnostic (gr522897): the values the check read, the
        tolerance it was judged against, and which image/seed/endpoint
        failed — so a refused gate names a real disagreement, not noise.
        A record stamped to a different engine than the run's own renders
        ``stale, rerun on current`` (the same-version-seeds ruling,
        gr517804)."""
        from precis.utils.trust_gate import (
            _CHECK_RULE,
            is_stale,
            record_diagnostic,
            record_engine,
        )
        from precis.workers.job_types.struct_neb import _NEB_REQUIRED_CHECKS

        engines = [e for e in (record_engine(r) for r in recs) if e]
        current = max(set(engines), key=engines.count) if engines else None
        n_imag = run.get("n_imag")
        freq_note = (
            ""
            if n_imag is None
            else f"n_imag={n_imag}"
            + (f", {run['imag_cm1']} cm⁻¹" if run.get("imag_cm1") is not None else "")
        )
        rows = []
        for r in recs:
            ev = r.get("evidence") or {}
            note = (
                "stale, rerun on current"
                if is_stale(r, current)
                else str(ev.get("reason") or "")
            )
            if r.get("check") == "frequency" and not note:
                note = freq_note
            diag = record_diagnostic(r)
            rows.append(
                {
                    "check": r.get("check"),
                    "verdict": r.get("verdict"),
                    "severity": r.get("severity"),
                    "engine": record_engine(r) or "—",
                    "measured": diag["measured"] or "—",
                    "tol": diag["tol"] or "—",
                    "where": diag["where"] or "—",
                    "note": note,
                }
            )
        seen = {r.get("check") for r in recs}
        for check in _NEB_REQUIRED_CHECKS:
            if check == "frequency":
                continue  # rendered below from the n_imag column
            if check not in seen:
                rows.append(
                    {
                        "check": check,
                        "verdict": "not-run",
                        "severity": "—",
                        "engine": "—",
                        "measured": "—",
                        "tol": _CHECK_RULE.get(check, "—"),
                        "where": "—",
                        "note": "check emitted no records",
                    }
                )
        if "frequency" not in seen:
            rows.append(
                {
                    "check": "frequency",
                    "verdict": "not checked" if n_imag is None else "checked",
                    "severity": "—",
                    "engine": "—",
                    "measured": "—",
                    "tol": _CHECK_RULE["frequency"],
                    "where": "—",
                    "note": freq_note,
                }
            )
        verdict = "trusted" if run.get("trusted") else "untrusted"
        return f"trust: {verdict}\n" + render_agent_table(
            rows,
            schema=[
                "check",
                "verdict",
                "severity",
                "engine",
                "measured",
                "tol",
                "where",
                "note",
            ],
        )

    @staticmethod
    def _neb_seed_table(run: Mapping[str, Any]) -> str:
        """``## seeds`` — the run's per-init-seed barriers off
        ``multistart.starts`` with the pooled-seed agreement bound
        (gr522897): which seed priced which barrier against the
        ``tol_eV`` the multistart check was judged under, so a spread is
        readable as a real disagreement, not noise. Empty when the run
        carried no multistart block (single-start, or pre-stamp)."""
        ms = run.get("multistart")
        starts = ms.get("starts") if isinstance(ms, Mapping) else None
        if not isinstance(starts, list) or not starts:
            return ""
        recs = [r for r in (run.get("trust") or []) if isinstance(r, dict)]
        tol = next(
            (
                ev["tol_eV"]
                for r in recs
                if r.get("check") == "multistart"
                and isinstance((ev := r.get("evidence")), dict)
                and isinstance(ev.get("tol_eV"), (int, float))
            ),
            None,
        )
        selected = ms.get("selected_seed") if isinstance(ms, Mapping) else None
        barriers = [
            float(st["barrier_eV"])
            for st in starts
            if isinstance(st, dict)
            and st.get("valid")
            and isinstance(st.get("barrier_eV"), (int, float))
            and not isinstance(st.get("barrier_eV"), bool)
        ]
        rows = []
        for st in starts:
            if not isinstance(st, dict):
                continue
            b = st.get("barrier_eV")
            rows.append(
                {
                    "init_seed": st.get("init_seed"),
                    "barrier_eV": f"{b:.3f}" if isinstance(b, (int, float)) else "—",
                    "converged": st.get("converged"),
                    "valid": st.get("valid"),
                    "desorbed": st.get("desorbed_images"),
                    "ts_image": st.get("ts_image"),
                    "picked": "*" if st.get("init_seed") == selected else "",
                }
            )
        spread = (
            f" · seed spread {max(barriers) - min(barriers):.3f} eV vs tol {tol:g} eV"
            if len(barriers) > 1 and tol is not None
            else ""
        )
        return f"seeds (barrier_eV per path init){spread}:\n" + render_agent_table(
            rows,
            schema=[
                "init_seed",
                "barrier_eV",
                "converged",
                "valid",
                "desorbed",
                "ts_image",
                "picked",
            ],
        )

    def _neb_band_table(
        self, run: Mapping[str, Any], images: list[dict[str, Any]]
    ) -> str:
        """The band: per image E−E_IS (eV), max |F| (eV/Å) and the
        distances (Å) of the bonds that change IS→FS — the changed-bond
        set is the stored graphs' symmetric difference, read in the band's
        slab-first atom order (``neb.slab_first_order`` on the IS — the
        same order the job built the images in). Endpoints load at the
        versions the run was minted against (``is_version``/``fs_version``
        on the row) — a later edit must not relabel the band's atoms."""
        from precis.structure.neb import slab_first_order

        is_v = run.get("is_version")
        fs_v = run.get("fs_version")
        is_scene, _ = self.store.structure_load(
            run["is_ref_id"], version=int(is_v) if is_v is not None else None
        )
        fs_scene, _ = self.store.structure_load(
            run["fs_ref_id"], version=int(fs_v) if fs_v is not None else None
        )
        order, _n_slab = slab_first_order(is_scene)
        label_idx = {la: i for i, la in enumerate(order)}
        is_bonds = {frozenset((b.i, b.j)) for b in is_scene.bonds}
        fs_bonds = {frozenset((b.i, b.j)) for b in fs_scene.bonds}
        changed = sorted(
            (tuple(sorted(p)) for p in (is_bonds ^ fs_bonds)),
        )
        e0 = images[0].get("energy_ev")
        rows = []
        for img in images:
            e = img.get("energy_ev")
            row: dict[str, Any] = {
                "idx": img["idx"],
                "E−E_IS": "—" if e is None or e0 is None else f"{e - e0:+.3f}",
                "max|F|": "—"
                if img.get("max_force") is None
                else f"{img['max_force']:.3f}",
            }
            fracs = (img.get("positions") or {}).get("frac") or []
            full = len(fracs) == len(order)
            for la, lb in changed:
                col = f"{la}–{lb}"
                if full and la in label_idx and lb in label_idx:
                    d, _img_off = is_scene.cell.mic(
                        np.asarray(fracs[label_idx[la]], dtype=float),
                        np.asarray(fracs[label_idx[lb]], dtype=float),
                    )
                    row[col] = f"{d:.2f}"
                else:
                    row[col] = "—"
            rows.append(row)
        schema = ["idx", "E−E_IS", "max|F|"] + [f"{la}–{lb}" for la, lb in changed]
        mark = (
            f" · TS at image {run['ts_index']}"
            if run.get("ts_index") is not None
            else ""
        )
        return f"band (E−E_IS eV, max|F| eV/Å, bond Å){mark}:\n" + render_agent_table(
            rows, schema=schema
        )

    def _render_generator(self, ref: Any) -> Response:
        """``view='generator'`` — the stored generator record
        (``refs.meta['generated']``, written by the ``generate`` op's
        :func:`precis_se.atomic.generate.generated_record` or the
        workspace importer): which generator built the design plus its
        authored params/``spec``, so an agent can compare a stored build
        against a local one (gr514060 — the local ``out/`` diff itself is
        deferred). Reads meta only; a design authored by hand, or minted
        before the record existed (2026-09-27), refuses with a next=."""
        rec = (getattr(ref, "meta", None) or {}).get("generated")
        slug = str(ref.slug or ref.id)
        if not isinstance(rec, Mapping) or not rec.get("generator"):
            raise NotFound(
                f"structure {slug!r} carries no generator record (authored "
                "directly, or minted before the record existed)",
                next=f"{render_verb('get', 'structure', id=slug)} for the TOC",
            )
        lines = [f"# {slug}: generator {rec['generator']}"]
        fact_keys = (
            "hexfold",
            "seed_kind",
            "n_atoms",
            "n_bonds",
            "chiral_index",
            "radius_A",
        )
        facts = [f"{k}={rec[k]}" for k in fact_keys if k in rec]
        rings = rec.get("rings")
        if isinstance(rings, Mapping) and rings:
            census = ", ".join(
                f"{k}:{v}" for k, v in sorted(rings.items(), key=lambda kv: int(kv[0]))
            )
            facts.append(f"rings={{{census}}}")
        if facts:
            lines.append("  ".join(facts))
        elided = sorted(k for k in rec if k in _GENERATED_VIEW_ELIDED)
        shown = {*fact_keys, "generator", "spec", "rings"}
        for k in sorted(set(rec) - shown - _GENERATED_VIEW_ELIDED):
            lines.append(f"{k}: {json.dumps(rec[k], sort_keys=True, default=str)}")
        spec = rec.get("spec")
        if isinstance(spec, str) and spec.strip():
            lines.extend(
                ["", "spec (regeneration input):", "```", spec.rstrip("\n"), "```"]
            )
        if elided:
            lines.append(f"(elided verbose record keys: {', '.join(elided)})")
        return Response(body="\n".join(lines))

    def _render_rays(
        self, view: str, ref: Any, scene: Scene, args: dict[str, Any]
    ) -> Response:
        """``view='ray'`` (``args={'name', 'from'?}``) / ``view='rays'`` —
        the design's observation rays (structure-workspaces 2r), events
        recomputed from the live geometry on every read."""
        from precis.handlers._structure_eye import _pi_data
        from precis.structure.rayview import render_structure_ray, structure_ray

        handle = handle_registry.try_format("structure", int(ref.id)) or str(ref.slug)
        scene.number_atoms()
        rays = [m for m in scene.measures if m.kind == "ray"]
        if view == "rays":
            if not rays:
                return Response(
                    body='# no rays yet\n\nNext: create {"path": "structure/edit", "id": "<id>", "ops": [{"op": "ray", "name": "axis", "origin": [0, 0, -5], "direction": [0, 0, 1], "length": 20}]}'
                )
            pi = _pi_data(self.store, int(ref.id), scene)
            lines = [f"# {len(rays)} ray(s)"]
            for m in rays:
                tr = structure_ray(scene, m, pi)
                lines.append(
                    f"  {m.name} · {float((m.spec or {}).get('length') or 0):g} Å · "
                    f"{len(tr.hits)} hits · {handle}~ray:{m.name}"
                )
            return Response(body="\n".join(lines))
        name = str(args.get("name") or "").strip()
        hit = next((x for x in rays if x.name == name), None)
        if hit is None:
            raise NotFound(
                f"no ray {name!r} on {handle} (rays: "
                f"{', '.join(str(x.name) for x in rays) or 'none'})",
                next=f"{render_verb('get', 'structure', id=handle, view='rays')}",
            )
        start = args.get("from")
        lines = render_structure_ray(
            scene,
            hit,
            _pi_data(self.store, int(ref.id), scene),
            handle=handle,
            start=float(start) if start is not None else None,
        )
        return Response(body="\n".join(lines))

    def _render_inspect(self, ref: Any, scene: Scene, args: dict[str, Any]) -> Response:
        """``view='inspect'`` (molecular-workspace-code slice 6): one ad hoc
        probe — ``ray`` / ``section`` / ``overlap`` / ``thickness`` of the
        van der Waals union, optionally of ``target`` atoms only —
        computed on demand, nothing stored (stored rays are
        ``view='ray'``). Lengths are bare Å numbers."""
        from precis.handlers._structure_eye import _pi_data
        from precis.structure import inspectview as iv

        # gr830784: section crossings ride the bond graph — infer it for a
        # stored-graph-empty design (rejected/never relaxed).
        _infer_bonds_for_read(scene)
        handle = handle_registry.try_format("structure", int(ref.id)) or str(ref.slug)

        def inspect_call(**keys: Any) -> str:
            return render_verb("get", "structure", id=handle, view="inspect", **keys)

        try:
            spec = iv.parse_spec(args, length=iv.bare_A, next_base=_INSPECT_NEXT_BASE)
        except BadInput as exc:
            iv.rewrite_next(exc, _INSPECT_NEXT_BASE, inspect_call)
            raise
        needs_pi = spec.probe == "ray" or (spec.target or "").startswith("pi:")
        try:
            res, n = iv.run(
                spec,
                scene,
                pi_data=_pi_data(self.store, int(ref.id), scene) if needs_pi else None,
                next_base=_INSPECT_NEXT_BASE,
            )
        except BadInput as exc:
            iv.rewrite_next(exc, _INSPECT_NEXT_BASE, inspect_call)
            raise
        except ValueError as exc:
            raise BadInput(str(exc), next=inspect_call(probe="<probe>")) from exc
        head = f"{handle} · {n}/{len(scene.atoms)} atoms · vdW union (Å)"
        return Response(body=iv.render(spec.probe, res, head=head))

    def _render_markers(self, scene: Scene) -> Response:
        """The design's eyes + measures (§6.8/§7), each re-evaluated against
        the current geometry so value + verdict are live, never stale."""
        scene.number_atoms()
        if not scene.measures:
            return Response(
                body='# no eyes or measures yet\n\nNext: create {"path": "structure/edit", "id": "<id>", "ops": [{"op": "eye", "name": "active_site", "atoms": ["Pd12"], "reach": 3.0, "for": "the reactive site"}]}'
            )
        rows: list[dict[str, str]] = []
        for m in scene.measures:
            value, verdict = evaluate_measure(scene, m)
            if m.kind == "eye":
                shown = (
                    value["error"]
                    if "error" in value
                    else f"touches {len(value.get('touch', []))}"
                )
            elif "error" in value:
                shown = value["error"]
            elif m.kind == "ray":
                shown = f"{value.get('hits')} hits · view='ray'"
            else:
                unit = value.get("unit") or ""
                shown = f"{value.get('value')}{(' ' + unit) if unit else ''}"
            rows.append(
                {
                    "marker": m.name or m.kind,
                    "kind": m.kind,
                    "atoms": " ".join(_atom_display(scene, la) for la in m.operands),
                    "for": (m.for_ or "")[:40],
                    "value": str(shown),
                    "verdict": verdict or "—",
                }
            )
        return Response(
            body=f"# {len(rows)} eye(s) + measure(s)\n"
            + render_agent_table(
                rows,
                schema=["marker", "kind", "atoms", "for", "value", "verdict"],
            )
        )

    # ── literature (gr161578: structure → paper search) ────────────────

    def _literature_query(self, scene: Scene, ref: Any) -> str:
        """Deterministic paper-search query built from the design's own data
        (gr161578) — **no LLM step**. Assembled, in order:

        1. the author's own ``description`` (meta), when set;
        2. a host-metal/adsorbate/facet phrase over ``scene.composition()``
           — ``surface_composition``/``facet`` from an external-provenance
           record's descriptor when this design was hydrated from a catalyst
           DB (mirroring the catalysis-hub adapter's fields)
           and that string names an actual composition element, else a
           heuristic over :data:`_HOST_METAL_ELEMENTS` — **every** recognised
           host metal, not just the top-count one (a bimetallic/alloy host,
           e.g. Pd/Ag, must not silently lose its minority metal), ordered
           count-desc then alpha for determinism;
        3. the bare formula (``probe.toc(scene)['formula']``) — **only** as
           a last-resort fallback when the design has neither a description
           nor any recognisable elements, so the query is never empty. It's
           otherwise omitted from the searched string on purpose: the glued
           token (e.g. ``O1Pd4``) is just a supercell atom count, not a real
           stoichiometry a paper would ever quote verbatim, and the shared
           paper-search engine's lexical leg is a strict AND
           (``websearch_to_tsquery``) — one unmatchable glued token would
           zero out an otherwise-good hit.

        Same scene + ref meta ⇒ same string (composition/method dicts are
        walked in a fixed sort order)."""
        comp = scene.composition()
        descriptor = (self._external_provenance(ref.id) or {}).get("descriptor") or {}
        ext_host = descriptor.get("surface_composition") or None
        facet = descriptor.get("facet") or None
        # An alloy-formula string (e.g. "Ag3Pd") names no single composition
        # element symbol — using it verbatim as "the host" produces a
        # redundant query ("Ag Pd on Ag3Pd") instead of a useful one; fall
        # back to the composition-derived host-metal list below.
        if ext_host is not None and ext_host not in comp:
            ext_host = None

        if ext_host:
            host_str: str | None = ext_host
            adsorbates = sorted(
                el for el in comp if el != ext_host and el not in _HOST_METAL_ELEMENTS
            )
        else:
            # A bimetallic/alloy host keeps ALL recognised metals, not just
            # the top-count one, so a Pd/Ag surface doesn't silently drop
            # the Ag half of the query.
            host_metals = sorted(
                (el for el in comp if el in _HOST_METAL_ELEMENTS),
                key=lambda el: (-comp[el], el),
            )
            host_str = " ".join(host_metals) if host_metals else None
            adsorbates = sorted(el for el in comp if el not in _HOST_METAL_ELEMENTS)

        parts: list[str] = []
        desc = str((ref.meta or {}).get("description") or "").strip()
        if desc:
            parts.append(desc)
        if host_str:
            phrase = (
                f"{' '.join(adsorbates)} on {host_str}"
                if adsorbates
                else f"{host_str} surface"
            )
            if facet:
                phrase += f"({facet})"
            parts.append(phrase)
        elif adsorbates:
            parts.append(" ".join(adsorbates))
        if not parts:
            parts.append(str(probe.toc(scene)["formula"]))
        return " — ".join(p for p in parts if p)

    def _render_literature(self, scene: Scene, ref: Any) -> Response:
        """``view='literature'`` (gr161578): run the deterministic query above
        against the paper corpus via ``PaperHandler.search_hits`` — the same
        fused block-search engine ``kind='paper'`` search uses, called
        in-process rather than hand-rolling SQL. Returns both the generated
        query (so the caller can see/refine it) and the ranked hits. Pure
        read: no writes, no LLM, no network beyond the existing paper-search
        path."""
        from precis.handlers.paper import PaperHandler

        query = self._literature_query(scene, ref)
        hub = (
            self.hub
            if self.hub is not None
            else Hub(store=self.store, embedder=self.embedder)
        )
        hits = PaperHandler(hub=hub).search_hits(q=query, page_size=10)
        head = f"# literature query for {ref.slug}:\n> {query}"
        if not hits:
            return Response(
                body=f"{head}\n\nno matching papers\n\n"
                "Next: enrich the design's description= for a sharper query, "
                f"or {render_verb('search', 'paper', q=query)} by hand for a wider net."
            )
        rows = [
            {
                "handle": hit.uhandle
                or (f"paper:{hit.slug}" if hit.slug else str(hit.ref_id)),
                "title": hit.title,
                "score": f"{hit.score:.3f}",
            }
            for hit in hits
        ]
        return Response(
            body=f"{head}\n\n"
            + render_agent_table(rows, schema=["handle", "title", "score"])
        )

    # ── link ─────────────────────────────────────────────────────────
    def link(  # type: ignore[override]
        self,
        *,
        id: str | int,
        target: str | None = None,
        mode: str = "add",
        rel: str | None = None,
        note: str | None = None,
        **_kw: Any,
    ) -> Response:
        """Add/remove a link from this design to another ref — e.g. a derived
        design → its parent (``rel='derived-from'``, target ``structure:<slug>``),
        or a paper that motivated it (``rel='cites'``, target ``paper:<slug>``;
        any registered relation works — the TOC's provenance section picks up
        every outbound link whose target is a paper, regardless of ``rel``).

        The reserved virtual ``rel='parent'`` is folder placement
         — a ``refs.parent_id`` write, never a stored link.
        Derivation (``derived-from``) and placement are orthogonal axes.

        ``note=`` (add-only, gr161577) attaches a short "designed because…"
        rationale to the link itself (``links.meta['note']`` — no migration,
        that column already exists) — surfaced in the TOC's provenance
        section and the web detail page. Re-linking the same (target, rel)
        with a fresh ``note=`` updates it in place.
        """
        if rel == RESERVED_PARENT_REL:
            ref = resolve_live_slug_ref(
                self.store, kind="structure", id=str(id).strip()
            )
            return place_ref(
                self.store, kind="structure", ref=ref, target=target, mode=mode
            )
        target = require_link_target("structure", target)
        validate_link_mode(mode)
        ref = resolve_live_slug_ref(self.store, kind="structure", id=str(id).strip())
        link_meta = {"note": note.strip()} if mode == "add" and note else None
        n_added, n_removed, proposals = apply_link_ops(
            self.store,
            ref.id,
            link=target if mode == "add" else None,
            unlink=target if mode == "remove" else None,
            rel=rel,
            meta=link_meta,
            # opt-in: re-linking with a fresh note= updates it in place
            # (Store.add_link's merge_meta, scoped to this call site only).
            merge_meta=link_meta is not None,
            hub=getattr(self, "hub", None),
        )
        return Response(
            body=format_link_tag_ack(
                kind=self.spec.kind,
                ref_label=str(ref.slug),
                n_links_added=n_added,
                n_links_removed=n_removed,
                n_tags_added=0,
                n_tags_removed=0,
                proposals=proposals,
            )
        )

    # ── delete ───────────────────────────────────────────────────────
    def delete(self, *, id: str | int | None = None, **_kw: Any) -> Response:
        if id is None or not str(id).strip():
            raise BadInput(
                'destroy {"path": "structure/delete"} requires id= (the design slug)',
                next='get {"path": "structure/get"} to list designs',
            )
        ref = resolve_live_slug_ref(self.store, kind="structure", id=str(id).strip())
        n = self.store.structure_delete(ref.id)
        return Response(body=f"retired structure {ref.slug} ({n} atom(s))")

    # ── helpers ──────────────────────────────────────────────────────

    @staticmethod
    def _with_echo(resp: Response, echo: str | None) -> Response:
        """Append an ``import_fragment`` label-mapping echo (if any) to an
        already-built response body — used by both the ordinary TOC-response
        path and the relax-dispatch path in ``put``/``edit``."""
        if not echo:
            return resp
        # dataclasses.replace, not a hand-rebuilt Response — a re-listed field
        # set silently drops any field added to Response later.
        return replace(resp, body=resp.body + "\n\n" + echo)

    def _default_import_offset(self, scene: Scene) -> np.ndarray:
        """Default ``import_fragment`` offset (Cartesian, Å): past the
        scene's current max x-coordinate + 5 Å, so an imported fragment
        never lands overlapping the existing atoms. The origin, for an
        empty scene."""
        if not scene.atoms:
            return np.zeros(3)
        max_x = max(
            float(scene.cell.frac_to_cart(a.frac)[0]) for a in scene.atoms.values()
        )
        return np.array([max_x + 5.0, 0.0, 0.0])

    def _import_fragment(self, scene: Scene, op: dict[str, Any]) -> str:
        """Handler-level expansion of ``import_fragment`` — ``ops.py`` has no
        store access, so this hydration + mint lives here, intercepted
        before ``apply_ops`` ever sees the op (:func:`_apply_ops_with_imports`).

        ``{"op": "import_fragment", "design": "<slug>", "offset": [x,y,z]
        (Cartesian, optional — default :meth:`_default_import_offset`)}``.
        Loads the source design via the same load path this handler uses
        for the target, mints one fresh atom per source atom (element,
        cart = source cart + offset, carrying hybridization/magmom/
        oxidation/charge) with freshly minted TARGET-scene labels, then one bond
        per source DECLARED bond (mapped labels, order/kind carried,
        periodic images dropped — the import is geometric only). Measures
        do not import. Importing a design into itself is fine (duplicates
        the fragment with fresh labels) — but note the source is hydrated
        from the store, i.e. the design's last-SAVED state: a self-import
        sharing one edit() call with earlier ops sees the pre-edit
        fragment, not those ops' in-memory mutations. Returns a compact
        echo line naming the label mapping, for the caller's response."""
        design = op.get("design")
        if not design:
            raise BadInput(
                "import_fragment needs 'design' (the source slug)",
                next="ops=[{'op': 'import_fragment', 'design': '<source-slug>'}]",
            )
        src_ref = self.store.get_ref(kind="structure", id=str(design).strip())
        if src_ref is None:
            roster = ", ".join(
                r.slug
                for r in self.store.list_refs(
                    kind="structure", order_by="id_desc", limit=8
                )
                if r.slug
            )
            raise NotFound(
                f"no structure design {design!r}",
                next=(
                    f"known designs: {roster}"
                    if roster
                    else 'create {"path": "structure/put", "id": "<id>"} to create one first'
                ),
            )
        src_scene, _ = self.store.structure_load(src_ref.id)
        offset = _vec(op, "offset")
        if offset is None:
            offset = self._default_import_offset(scene)
        label_map: dict[str, str] = {}
        for label, atom in src_scene.atoms.items():
            new_cart = src_scene.cell.frac_to_cart(atom.frac) + offset
            new_label = scene.next_label(atom.element)
            frac = scene.cell.wrap(scene.cell.cart_to_frac(new_cart))
            scene.atoms[new_label] = Atom(
                label=new_label,
                element=atom.element,
                frac=frac,
                magmom=atom.magmom,
                oxidation=atom.oxidation,
                charge=atom.charge,
                hybridization=atom.hybridization,
            )
            label_map[label] = new_label
        for bond in src_scene.bonds:
            if bond.provenance != "declared":
                continue
            if bond.i not in label_map or bond.j not in label_map:
                continue
            scene.bonds.append(
                Bond(
                    i=label_map[bond.i],
                    j=label_map[bond.j],
                    order=bond.order,
                    kind=bond.kind,
                    provenance="declared",
                )
            )
        mapping = ", ".join(f"{old}→{new}" for old, new in label_map.items())
        return f"imported {len(label_map)} atom(s) from {src_ref.slug}: {mapping}"

    def _apply_ops_with_imports(
        self, scene: Scene, ops: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Walk ``ops`` in order, applying every non-``relax`` op to
        ``scene`` immediately — ``import_fragment`` (store-aware; ``ops.py``
        never sees it) is hydrated + expanded here into real ``add_atom``/
        ``add_bond`` mutations (:meth:`_import_fragment`), and every other
        graph op runs through the ordinary :func:`apply_ops`, one op at a
        time, so an ``import_fragment`` sharing a call with an earlier
        label-minting op sees exactly what that op already placed (the same
        ordering ``apply_ops`` would give a plain op list). Returns the
        (untouched) list of any ``relax`` op(s) for the caller's
        ``_run_ops`` to process as usual, plus an echo string naming every
        import's label mapping (``None`` when there were none)."""
        relax_ops: list[dict[str, Any]] = []
        echoes: list[str] = []
        for op in ops:
            if not isinstance(op, dict) or "op" not in op:
                raise BadInput(
                    f"op missing 'op' key: {op!r}",
                    next="ops=[{'op': 'add_atom_site', 'element': 'O', "
                    "'site': {'type': 'top'}}]",
                )
            name = op["op"]
            if name == "relax":
                relax_ops.append(op)
                continue
            if name != "import_fragment":
                try:
                    apply_ops(scene, [op])
                except OpError as exc:
                    raise _op_bad_input(exc) from exc
                continue
            echoes.append(self._import_fragment(scene, op))
        return relax_ops, ("\n".join(echoes) if echoes else None)

    def _run_ops(
        self,
        scene: Scene,
        ops: list[dict[str, Any]],
        *,
        structure_id: str | int = "new",
    ) -> RelaxResult | _NeedsDispatch | None:
        """Run the relax tail of an op list. Callers apply graph ops via
        :meth:`_apply_ops_with_imports` first and pass only the relax op(s)
        here (the graph-op filter below is defensive, normally a no-op).
        Returns the :class:`RelaxResult` (or None), or a
        :class:`_NeedsDispatch` when an energy rung missed the cache and
        must not compute here — no local backend, or a dispatch-only rung
        (``xtb``, gr496562) — (the caller mints a ``struct_relax`` job). A
        graph edit invalidates any prior relax; the caller persists the run
        (§9 system-of-record)."""
        graph_ops = [o for o in ops if o.get("op") != "relax"]
        relax_ops = [o for o in ops if o.get("op") == "relax"]
        try:
            apply_ops(scene, graph_ops)
        except OpError as exc:
            raise _op_bad_input(exc) from exc
        if not relax_ops:
            return None
        ro = relax_ops[-1]
        fidelity = str(ro.get("fidelity", "clean"))
        steps, model, cell_mode, fmax, dispersion = _relax_options(ro, scene, fidelity)

        # Dispatch-only rungs do no canonical hashing or repair in the
        # request. Inline ML retains its existing cache/backend behavior.
        would_dispatch, dispatch_cause = _relax_would_dispatch(
            fidelity, model, dispersion=dispersion
        )
        if would_dispatch:
            return self._stage_relax_dispatch(
                scene,
                ro,
                fidelity=fidelity,
                model=model,
                steps=steps,
                cell_mode=cell_mode,
                dispersion=dispersion,
                cache_key=None,
                fmax=fmax,
                structure_id=structure_id,
                cause=dispatch_cause,
            )

        # Cache-first for the expensive energy rungs. The rung-0
        # ``clean`` repair is instant + pure + energy-free, so it is never
        # cached — it just runs. ``jiggle`` is uncached too: it is a
        # stochastic test rung whose seed/sigma aren't part of the key,
        # so a cached hit would silently freeze one random draw and let
        # two different jiggles collide. The key is over the *input*
        # geometry (this scene, after graph ops, before relax mutates
        # it), so capture the content address + canonical order now.
        cached_rung = fidelity not in ("clean", "0", "jiggle")
        cache_key = structure_sha = None
        order: list[str] = []
        if cached_rung:
            # Only fold ``cell`` into the key when a variable-cell relax is
            # asked for — an atoms-only relax keeps its historical key so the
            # existing run-cube stays a hit (a bare {"steps"} vs {"steps","cell"}).
            with phase(structure_id, "cache_address"):
                cache_key, structure_sha, order = _relax_cache_address(
                    scene,
                    fidelity=fidelity,
                    model=model,
                    steps=steps,
                    cell_mode=cell_mode,
                    dispersion=dispersion,
                    fmax=fmax,
                )
            hit_result = self._cache_hit_result(
                scene,
                cache_key=cache_key,
                structure_sha=structure_sha,
                fidelity=fidelity,
                dispersion=dispersion,
            )
            if hit_result is not None:
                return hit_result

        try:
            res = run_relax(
                scene,
                fidelity=fidelity,
                steps=steps,
                model=model,
                cell=cell_mode,
                dispersion=dispersion,
                fmax=fmax,
            )
            # Per-atom forces (gripe 161576), label-paired for storage (FIX 1
            # — never canonical-rank-indexed, see serialize_forces) —
            # regardless of ``cached_rung``/convergence, so a 'clean' rung's
            # cheap EMT estimate, and a non-converged emt/ml relax's real
            # forces, both persist (a strain signal is still informative when
            # a run didn't converge).
            if res.forces is not None:
                res.forces_labels, res.forces_vectors = relax_cache.serialize_forces(
                    res.forces
                )
        except RelaxUnsupported as exc:
            # No local backend for this energy rung — stage a
            # ``struct_relax`` job (the dispatch-only rung above takes the
            # same path with no ``cause``).
            return self._stage_relax_dispatch(
                scene,
                ro,
                fidelity=fidelity,
                model=model,
                steps=steps,
                cell_mode=cell_mode,
                dispersion=dispersion,
                cache_key=cache_key,
                fmax=fmax,
                cause=exc,
                structure_id=structure_id,
            )

        # Cache miss: stamp the content address + relaxed geometry so the next
        # identical request — on this design or any other sharing the input —
        # is a zero-compute hit.
        if cached_rung and res.converged:
            res.cache_key = cache_key
            res.structure_sha = structure_sha
            res.final_geometry = relax_cache.serialize_geometry(scene, order)
        return res

    @staticmethod
    def _validate_relax_dispatch(
        scene: Scene,
        ro: dict[str, Any],
        *,
        dispersion: bool,
        structure_id: str | int,
        cause: RelaxUnsupported | None,
    ) -> str:
        """Check dispatch eligibility without building a job snapshot."""
        if dispersion:
            raise Unsupported(
                f"{cause} — dispersion=True runs locally only; the "
                "struct_relax dispatch contract carries no dispersion "
                "flag, so this relax cannot be dispatched",
                next="install the [dft-ml] extra locally, or re-run with "
                "dispersion omitted to use the cluster",
            ) from cause
        with phase(structure_id, "validate"):
            findings = validate(scene)
        if findings:
            raise BadInput(
                _format_gate_rejection(findings),
                next="fix the flagged atoms/bonds or run fidelity='clean' first",
            ) from cause
        preflight_mode = str(ro.get("preflight", "clean"))
        if preflight_mode not in ("clean", "emt"):
            raise BadInput("unknown preflight mode", options=["clean", "emt"])
        return preflight_mode

    def _stage_relax_dispatch(
        self,
        scene: Scene,
        ro: dict[str, Any],
        *,
        fidelity: str,
        model: str,
        steps: int,
        cell_mode: str | None,
        dispersion: bool,
        cache_key: str | None,
        fmax: float | None = None,
        cause: RelaxUnsupported | None = None,
        structure_id: str | int = "new",
    ) -> RelaxResult | _NeedsDispatch:
        """Validate and snapshot a deferred request without expensive work.

        Reject unsupported dispatch arguments before minting; preflight,
        cache lookup and persistence belong to prepare_relax_job (gr524236).
        """
        preflight_mode = self._validate_relax_dispatch(
            scene, ro, dispersion=dispersion, structure_id=structure_id, cause=cause
        )
        snapshot = pack_scene(scene)
        # This linear JSON digest is only a queue identity, never a run-cube
        # address. Canonical hashing and cache lookup happen in the worker.
        request_key = hashlib.sha256(
            json.dumps(
                [snapshot, fidelity, model, steps, cell_mode, fmax, preflight_mode],
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        return _NeedsDispatch(
            fidelity=fidelity,
            model=model,
            steps=steps,
            cell=cell_mode,
            fmax=fmax,
            cache_key=request_key,
            structure_sha="",
            order=[],
            poscar="",
            poscar_labels=[],
            requester_id=_as_int_or_none(ro.get("requested_by", ro.get("parent_id"))),
            input_scene=snapshot,
            preflight=preflight_mode,
        )

    def prepare_relax_job(
        self, params: dict[str, Any], *, job_id: int | None = None
    ) -> dict[str, Any]:
        """Worker-only preparation; preserve the normal save/run audit path.

        Jobs carry immutable input, not a pointer to whatever geometry is
        current when claimed. Check the version again under the write lock
        before committing, since preflight can take minutes. The preparation
        revision carries the job identity and execution parameters in the
        same transaction as the geometry and run evidence. A crash before
        updating job metadata therefore resumes that exact preparation,
        never a second clean/save or an unrelated edit. Legacy jobs
        already carry prepared POSCARs and do not call this method.
        """
        ref_id = int(params["structure_ref_id"])
        version = int(params["on_version"])
        ref = resolve_live_slug_ref(self.store, kind="structure", id=str(ref_id))
        pending_run_id = self.store.structure_queue_preflight(
            ref_id,
            on_version=version,
            request_key=f"{version}:{params['cache_key']}",
            fidelity=params.get("preflight", "clean"),
        )
        if self.store.structure_version(ref_id) != version:
            recovered = self._recover_relax_preparation(params, job_id=job_id)
            if recovered is not None:
                return recovered
            raise BadInput(
                "queued relax input is stale; the structure version changed",
                next="request relax again on the current structure",
            )
        scene = unpack_scene(params["input_scene"])

        def lookup() -> tuple[str, str, list[str], RelaxResult | None]:
            with phase(ref_id, "cache_address"):
                key, sha, order = _relax_cache_address(
                    scene,
                    fidelity=params["fidelity"],
                    model=params["model"],
                    steps=int(params["steps"]),
                    cell_mode=params.get("cell"),
                    fmax=params.get("fmax"),
                )
                hit = self._cache_hit_result(
                    scene, cache_key=key, structure_sha=sha, fidelity=params["fidelity"]
                )
            return key, sha, order, hit

        key, sha, order, hit = lookup()
        pre, note = None, None
        if hit is None:
            with phase(ref_id, "preflight_relax"):
                pre, note = _preflight_relax(
                    scene, params.get("preflight", "clean"), steps=int(params["steps"])
                )
            key, sha, order, hit = lookup()
        rejected = bool(note and "preflight repair rejected" in note)
        with phase(ref_id, "mlip_preflight_gate"):
            caveats = _run_preflight_gate(scene)
        if pre is not None and pre.forces is not None:
            pre.forces_labels, pre.forces_vectors = relax_cache.serialize_forces(
                pre.forces
            )
        # A rejected repair leaves the original design/version alone. Graph
        # ops bundled with relax are still committed as authored in the job.
        save = (
            not rejected
            or hit is not None
            or any(op.get("op") != "relax" for op in params.get("ops", []))
        )
        prepared = {
            **params,
            "on_version": version + int(save),
            "cache_key": key,
            "structure_sha": sha,
            "order": order,
            "poscar": export.to_poscar(scene),
            "poscar_labels": _poscar_row_labels(scene),
            "preflight_warning": "; ".join(filter(None, [note, *caveats])),
        }
        prepared.pop("input_scene", None)
        with phase(ref_id, "structure_save"):
            with self.store.tx() as conn:
                row = conn.execute(
                    "SELECT meta->>'version' FROM refs WHERE ref_id = %s FOR UPDATE",
                    (ref_id,),
                ).fetchone()
                if row is None or int(row[0] or 0) != version:
                    recovered = self._recover_relax_preparation(params, job_id=job_id)
                    if recovered is not None:
                        return recovered
                    raise BadInput(
                        "queued relax input became stale during preflight",
                        next="request relax again on the current structure",
                    )
                if save:
                    version += 1
                    desc = str((ref.meta or {}).get("description") or "")
                    title = ref.title or str(ref.slug)
                    self.store.structure_save(
                        slug=str(ref.slug),
                        title=title,
                        scene=scene,
                        version=version,
                        description=desc,
                        card_text=self._card_text(
                            title,
                            scene,
                            desc,
                            label=self._recipe_label(
                                self._recorded_recipe(ref_id),
                                {"composition": scene.composition()},
                            ),
                        ),
                        relax_summary=self._relax_summary(hit or pre),
                        conn=conn,
                    )
                with phase(ref_id, "record_run"):
                    # Cache coordinates can differ from preflight positions;
                    # never attach preflight forces to cached geometry.
                    if hit is None:
                        self._record_run(
                            ref_id,
                            pre,
                            version,
                            conn=conn,
                            pending_run_id=pending_run_id,
                        )
                    else:
                        # A cache hit skips rather than fabricates a clean
                        # result; retain the pending row as an honest audit.
                        self._record_run(
                            ref_id,
                            RelaxResult(
                                rung=params.get("preflight", "clean"),
                                converged=False,
                                n_steps=0,
                                max_disp=0.0,
                                note=note or "preflight result superseded by cache hit",
                            ),
                            version,
                            conn=conn,
                            pending_run_id=pending_run_id,
                            status="skipped",
                        )
                        if note:
                            hit.note = note
                    cached_run_id = self._record_run(ref_id, hit, version, conn=conn)
                    if cached_run_id is not None:
                        prepared["cached_run_id"] = cached_run_id
                    if not save and pre is not None:
                        self.store.structure_stamp_last_relax(
                            ref_id,
                            on_version=version,
                            summary=self._relax_summary(pre) or {},
                            conn=conn,
                        )
                if save:
                    revision_ops = [dict(op) for op in params.get("ops", [])]
                    if not revision_ops or revision_ops[-1].get("op") != "relax":
                        revision_ops.append(
                            {"op": "relax", "fidelity": params["fidelity"]}
                        )
                    if job_id is not None:
                        # The receipt commits with the geometry and run rows.
                        # Omit ops to avoid nesting an entire revision inside
                        # itself; replay merges the original request's ops.
                        revision_ops[-1]["_relax_preparation"] = {
                            "job_id": job_id,
                            "request_key": params["cache_key"],
                            "prepared": {
                                k: v
                                for k, v in prepared.items()
                                if k not in ("ops", "turn")
                            },
                        }
                    record_revision(
                        self.store,
                        ref_id,
                        rev=version,
                        ops=revision_ops,
                        turn=params.get("turn"),
                        conn=conn,
                    )
        return prepared

    def _recover_relax_preparation(
        self, params: dict[str, Any], *, job_id: int | None
    ) -> dict[str, Any] | None:
        """Recover only this job's immediately following, latest revision.

        Read version and revision together: a later edit or another job's
        preparation must remain a stale-input refusal, even if it has the
        same geometry. The receipt preserves the pre-relax cache address,
        warnings and any cache-hit run id instead of recomputing them.
        """
        if job_id is None:
            return None
        expected_version = int(params["on_version"]) + 1
        with self.store.pool.connection() as conn:
            row = conn.execute(
                "SELECT r.meta->>'version', d.rev, d.ops FROM refs r "
                "LEFT JOIN LATERAL (SELECT rev, ops FROM design_revisions "
                "WHERE ref_id = r.ref_id ORDER BY rev DESC LIMIT 1) d ON TRUE "
                "WHERE r.ref_id = %s",
                (int(params["structure_ref_id"]),),
            ).fetchone()
        if (
            row is None
            or int(row[0] or 0) != expected_version
            or row[1] != expected_version
        ):
            return None
        ops = row[2] or []
        receipt = ops[-1].get("_relax_preparation") if ops else None
        if not isinstance(receipt, dict):
            return None
        if (
            receipt.get("job_id") != job_id
            or receipt.get("request_key") != params["cache_key"]
        ):
            return None
        prepared = {**params, **receipt["prepared"]}
        prepared.pop("input_scene", None)
        return prepared

    def _cache_hit_result(
        self,
        scene: Scene,
        *,
        cache_key: str,
        structure_sha: str,
        fidelity: str,
        dispersion: bool = False,
    ) -> RelaxResult | None:
        """The run-cube lookup, shared by both cache-check sites
        in ``_run_ops``: the early check over the as-authored geometry, and
        the post-preflight re-check over the cleaned geometry (gripe 51393)
        — a design that preflight-cleans onto an already-cached input must
        be a zero-compute hit too, not a fresh cloud dispatch.

        On a hit, applies the cached geometry onto ``scene`` and returns the
        stored envelope as a :class:`RelaxResult`; ``None`` on a miss.

        ``dispersion`` is echoed onto the returned envelope rather than read
        back off the row: it is already folded into ``cache_key``, so a hit
        *is* a run with this setting — echoing it keeps the fresh audit row
        this hit writes labelled with the same calculator identity."""
        hit = self.store.structure_find_cached_run(cache_key)
        if hit is None:
            return None
        geom = hit.get("final_geometry")
        if geom:
            relax_cache.apply_geometry(scene, geom)
        # gripe 161576: a cache hit still records a fresh struct_runs row
        # below (append-only audit truth) — carry the cached run's forces
        # payload through so that row isn't silently force-less.
        forces_blob = hit.get("forces") or {}
        return RelaxResult(
            rung=fidelity,
            converged=bool(hit["converged"]),
            n_steps=int(hit["n_steps"]),
            max_disp=float(hit["max_disp"] or 0.0),
            curve=list(hit.get("curve") or []),
            energy=hit["energy"],
            max_force=hit["max_force"],
            model=hit["model"],
            from_cache=True,
            cache_key=cache_key,
            structure_sha=structure_sha,
            final_geometry=geom,
            forces_labels=forces_blob.get("labels"),
            forces_vectors=forces_blob.get("vectors"),
            forces_approx=bool(forces_blob.get("approx", False)),
            forces_source=forces_blob.get("source"),
            dispersion=dispersion,
        )

    @staticmethod
    def _relax_summary(res: RelaxResult | None) -> dict[str, Any] | None:
        """The compact relax envelope stamped on ``meta.last_relax`` + the TOC."""
        if res is None:
            return None
        out: dict[str, Any] = {
            "rung": res.rung,
            "converged": res.converged,
            "n_steps": res.n_steps,
            "max_disp": res.max_disp,
        }
        if res.energy is not None:
            out["energy"] = res.energy
        if res.max_force is not None:
            out["max_force"] = res.max_force
        if res.model is not None:
            out["model"] = res.model
        if res.note:
            out["note"] = res.note
        if res.dispersion:
            out["dispersion"] = True
        return out

    def _record_run(
        self,
        ref_id: int,
        res: RelaxResult | None,
        version: int,
        *,
        conn: Connection | None = None,
        pending_run_id: int | None = None,
        status: str = "succeeded",
    ) -> int | None:
        """Persist a relax as a ``struct_runs`` row + its convergence curve.

        A cache *hit* still records a row for this design/version (per-design
        audit truth — ``view='runs'`` shows it was relaxed), carrying the same
        cache_key, so the cube stays append-only and internally consistent."""
        if res is None:
            return None
        forces_payload = None
        if res.forces_vectors is not None:
            # gripe 161576: {"vectors", "labels", "approx", "source"} —
            # labels[i] <-> vectors[i] (FIX 1: the read-side join is by
            # label, never a re-derived canonical rank). approx=true is the
            # cheap clean-rung EMT single-point estimate, never confused with
            # a real emt/ml relax force (approx=false).
            forces_payload = {
                "vectors": res.forces_vectors,
                "labels": res.forces_labels,
                "approx": res.forces_approx,
                "source": res.forces_source,
            }
        return self.store.structure_record_run(
            ref_id,
            fidelity=res.rung,
            on_version=version,
            converged=res.converged,
            n_steps=res.n_steps,
            max_disp=res.max_disp,
            energy=res.energy,
            max_force=res.max_force,
            model=res.model,
            curve=res.curve,
            cache_key=res.cache_key,
            structure_sha=res.structure_sha,
            final_geometry=res.final_geometry,
            forces=forces_payload,
            # charges: always None today — no backend produces partial
            # charges yet (never fabricated); the column exists for a future
            # charge-bearing rung (DFT+Bader).
            #
            # ``dispersion`` rides in params (not a column) because it is part
            # of the calculator's identity: format_calc_identity surfaces it in
            # the ``calc:`` header so a D3-corrected energy is never read as a
            # bare-MLIP one.
            params=_run_params(res),
            conn=conn,
            pending_run_id=pending_run_id,
            status=status,
        )

    def _dispatch_relax(
        self,
        ref: Any,
        version: int,
        nd: _NeedsDispatch,
        *,
        ops: list[dict[str, Any]] | None = None,
        turn: str | None = None,
    ) -> Response:
        """Mint a ``struct_relax`` job for an energy rung with no local backend. The relaxed geometry lands in the §23.16
        run-cube on completion, so the next identical relax — on this design or
        any other sharing the input — is a zero-compute cache hit.

        The job is a *derived* compute step: it parents on the **structure**,
        not a todo — the artifact is its owner (cache-fillable, idempotent, no
        human-steering loop). When a caller names ``requested_by=<todo_id>`` it
        also wants to block on the result; we then write a ``requested`` link
        and inject a ``derived_job_succeeded`` auto_check so that todo closes on
        success and gets a ``child-failed`` bubble on failure."""
        slug = str(ref.slug)
        from precis.todo import guards as todo_guards

        # A named requester must be a live todo (fail fast, before the mint).
        if nd.requester_id is not None:
            todo_guards.check_parent_exists(self.store, nd.requester_id)

        # Resolve the node pin before minting. A container rung goes to the one
        # DFT node (image + GPU + the NFS scratch the stager writes into); an
        # in-process MLIP rung needs none of those and spreads over the compute
        # group instead (gr346449) — see struct_relax.target_node_for. Deploy
        # renders both lists from topology (precis_capabilities.dft /
        # .autocatpath) into every minting daemon's env. Deliberately no
        # node-literal fallback — a hardcoded default outlives the node it names
        # (the 2026-08-29 GPU-node retirement left jobs minting against a ghost for
        # days), so unset refuses loudly.
        from precis.workers.job_types.struct_relax import target_node_for

        target = target_node_for(nd.fidelity, key=nd.cache_key)
        if not target:
            raise Internal(
                "no compute node configured: neither PRECIS_DFT_NODE nor "
                "PRECIS_MLIP_NODES is set on this host, so a struct_relax job "
                "would have nowhere to run — deploy renders them from topology "
                "(precis_capabilities.dft / .autocatpath)",
                next="re-run with a locally-computable rung "
                "(ops=[{'op':'relax','fidelity':'clean'}] always works) — "
                "the node lists are deploy env this host lacks",
            )

        # self.hub is set at registration; a hand-constructed handler (tests)
        # leaves it None, so fall back to a minimal hub over the same store —
        # JobHandler only needs hub.store.
        hub = self.hub if self.hub is not None else Hub(store=self.store)
        params = {
            "structure_ref_id": ref.id,
            "on_version": version,
            "fidelity": nd.fidelity,
            "model": nd.model,
            "steps": nd.steps,
            # Variable-cell relax mode (present only when asked for) — the GPU
            # container honours it; absent ⇒ atoms-only, the historical default.
            **({"cell": nd.cell} if nd.cell is not None else {}),
            # Explicit force target, same convention: present only when asked
            # for; absent ⇒ each backend's own fmax default.
            **({"fmax": nd.fmax} if nd.fmax is not None else {}),
            "cache_key": nd.cache_key,
            "structure_sha": nd.structure_sha,
            "order": nd.order,
            "poscar_labels": nd.poscar_labels,
            "poscar": nd.poscar,
            # Pin the job so exactly one host's worker claims it (§23 #3) —
            # for a container rung that means the stager and the container
            # share one host's NFS view.
            "target_node": target,
        }
        if nd.input_scene is not None:
            params.update(
                input_scene=nd.input_scene,
                preflight=nd.preflight,
                ops=ops or [],
                turn=turn,
            )
        with phase(ref.id, "job_put"):
            job_resp = hub.sibling("job").put(
                job_type="struct_relax",
                executor="ssh_node",
                # The build subject owns the job (compute lane).
                parent_id=ref.id,
                params=params,
                # Collapse re-submits of the *same* relax onto one in-flight job.
                idem_key=f"struct_relax:{ref.id}:{version}:{nd.cache_key}",
            )
        if nd.input_scene is not None:
            self.store.structure_queue_preflight(
                ref.id,
                on_version=version,
                request_key=f"{version}:{nd.cache_key}",
                fidelity=nd.preflight,
            )
        note = ""
        if nd.requester_id is not None:
            if job_resp.ref_id is None:  # defensive — put always reports the id
                log.warning(
                    "structure._dispatch_relax: job put returned no ref_id "
                    "for requester #%s; skipping requester wiring",
                    nd.requester_id,
                )
            else:
                self._wire_requester(nd.requester_id, job_resp.ref_id)
            note = f" (todo #{nd.requester_id} will block on it)"
        pre = nd.preflight_result
        preflight_line = (
            f"# pre-relaxed locally (rung {pre.rung!r}, "
            f"{'converged' if pre.converged else 'not converged'}) before staging\n"
            if pre is not None
            else "# preflight and cache lookup run inside the job\n"
        )
        if nd.preflight_note:
            preflight_line += f"# {nd.preflight_note}\n"
        return RelaxResponse(
            ref_id=job_resp.ref_id,
            reused=job_resp.reused,
            on_version=version,
            body=(
                f"# relax[{nd.fidelity}] dispatched to the GPU node{note}\n"
                f"{preflight_line}\n"
                f"{job_resp.body}\n\n"
                f"The run lands in the cache on completion. "
                f"Poll: {render_verb('get', 'structure', id=str(slug), view='runs')}."
            ),
        )

    def _wire_requester(self, requester_id: int, job_id: int) -> None:
        """Link the requesting todo to the just-minted job and arm its wait.

        Writes ``requester --requested--> job`` (the edge the
        ``derived_job_succeeded`` evaluator + the failure bubble follow), then
        injects that evaluator as the todo's ``auto_check`` when it has none —
        mirroring how ``dispatch`` arms ``child_job_succeeded`` for the intent
        lane. A todo that already carries a deliberate auto_check is left
        alone. Idempotent on both writes."""
        with self.store.tx() as conn:
            self.store.add_link(
                src_ref_id=requester_id,
                dst_ref_id=job_id,
                relation="requested",
                set_by="system",
                conn=conn,
            )
            conn.execute(
                """
                UPDATE refs
                   SET meta = meta || jsonb_build_object(
                                'auto_check',
                                jsonb_build_object('type', 'derived_job_succeeded')
                              )
                 WHERE ref_id = %s
                   AND NOT (meta ? 'auto_check')
                """,
                (requester_id,),
            )

    def _render_list(self) -> Response:
        designs = self.store.list_refs(kind="structure", order_by="id_desc", limit=50)
        if not designs:
            return Response(
                body='no structures yet\n\nNext: create {"path": "structure/put", "id": "pd111", "text": "{\\"cell\\":{\\"a\\":8.4,\\"b\\":8.4,\\"c\\":24,\\"pbc\\":[true,true,false]},\\"ops\\":[]}"}'
            )
        rows = [{"design": r.slug, "title": r.title} for r in designs]
        return Response(
            body=f"# {len(designs)} structure(s)\n"
            + render_agent_table(rows, schema=["design", "title"])
        )

    @staticmethod
    def _geometry_tier(ref: Any, relax_summary: dict[str, Any] | None = None) -> str:
        """Tier of the stored coordinates, from the recorded last relax; never invented."""
        lr = relax_summary or (ref.meta or {}).get("last_relax")
        if lr and lr.get("rung") is not None:
            return f"relax[{lr['rung']}]"
        return "unknown"

    def _toc_response(
        self,
        scene: Scene,
        ref: Any,
        handles: dict[str, int],
        *,
        head_verb: str | None = None,
        relax_summary: dict[str, Any] | None = None,
        inline_atoms: bool = False,
        preview: bool = False,
    ) -> Response:
        """The TOC head (+ small-scene atom table). ``preview=True`` is the
        ``edit(dry_run=…)`` echo of a scene the caller has already mutated
        in memory: the relax summary, geometry tier and per-atom ``|F|``
        all describe the *saved* version's coordinates, so a preview
        carries none of them — everything shown is computed from ``scene``
        itself."""
        # gr830784: the validator/advisory findings run on the stored
        # graph first, THEN the missing-graph case gets inferred bonds —
        # injected edges (``provenance='inferred'``) never change the
        # validate tally, but they do let the TOC report the template's
        # real bond/fragment counts instead of a bare "0 bonds".
        findings = validate(scene) + vsepr.advisories(scene)
        inferred_bonds = _infer_bonds_for_read(scene)
        t = probe.toc(scene)
        pbc = "".join("T" if p else "F" for p in scene.cell.pbc)
        handle = handle_registry.try_format("structure", ref.id, chunk=False) or "—"
        verb = f" — {head_verb}" if head_verb else ""
        # gr592665: the title rides the head — a bare slug meant a handle→
        # candidate-name lookup cost a get per row of every table.
        title = (ref.title or "").splitlines()[0].strip() if ref.title else ""
        head = f"# {ref.slug}{verb}"
        if title and title != str(ref.slug or ""):
            head += f" · {title}"
        bonds_txt = f"{t['nbonds']} bonds"
        if inferred_bonds:
            bonds_txt += " (inferred — no stored bond graph)"
        head += (
            f" · {t['formula']} · {t['natoms']} atoms · "
            f"pbc[{pbc}] · {bonds_txt} · {handle}"
        )
        lr = None if preview else (relax_summary or (ref.meta or {}).get("last_relax"))
        if lr:
            state = "converged" if lr.get("converged") else "not converged"
            head += (
                f"\n# relax[{lr.get('rung')}]: {state} in {lr.get('n_steps')} steps "
                f"(last-step max move {lr.get('max_disp')} Å)"
            )
            if lr.get("note"):
                head += f"\n# relax note: {lr['note']}"
        if scene.atoms:
            cart = np.array(
                [
                    scene.cell.frac_to_cart(np.asarray(at.frac))
                    for at in scene.atoms.values()
                ]
            )
            lo, hi = cart.min(axis=0), cart.max(axis=0)
            head += "\n# bbox Å: " + " · ".join(
                f"{ax} {a:.2f}..{b:.2f}" for ax, a, b in zip("xyz", lo, hi, strict=True)
            )
        gstats = geometry_stats.compute(scene)
        gline = geometry_stats.head_line(gstats)
        if gline:
            tier = (
                "" if preview else f" · tier: {self._geometry_tier(ref, relax_summary)}"
            )
            head += f"\n# geometry: {gline}{tier}"
        n_err = sum(1 for f in findings if f.severity == "error")
        n_warn = sum(1 for f in findings if f.severity == "warn")
        head += f"\n# validate: {n_err} error(s), {n_warn} warning(s)"
        # gr592665: the default get is the summary head only — the atom
        # table lives behind view='atoms'. put/edit/derive acks (head_verb
        # set) still inline it for small scenes, the "what you just made"
        # echo.
        show_atoms = inline_atoms or (
            head_verb is not None and len(scene.atoms) <= _TOC_INLINE_ATOMS
        )
        if not show_atoms and scene.atoms:
            head += (
                f"\n# {t['natoms']} atoms not listed — "
                "view='atoms' for coordinates; view='validate' for findings\n"
                '# adjacency: view=\'neighborhood\', "atom": "<label>", "radius": 3.0 '
                "for nearby atom labels, distances and periodic images (Å)"
            )
        body = head
        if show_atoms:
            # gripe 161576: a compact |F| (eV/Å) column — a cheap DB read from
            # a recorded run at the CURRENT design version only (FIX 2); never
            # the live EMT estimate here (FIX 3 — that's view='atom'-only).
            # '—' when no such run exists (never fabricated). A preview
            # carries no |F| column at all: a recorded run describes the
            # saved version's coordinates, never the post-op scene.
            force_mags = {} if preview else self._force_magnitudes(scene, ref)
            rows = []
            coord_all = probe.coordination_all(scene)
            scene.number_atoms()
            schema = ["atom", "address", "element", "frac", "coord", "fixed"]
            if not preview:
                schema.append("|F|")
            for label, atom in scene.atoms.items():
                row = {
                    "atom": scene.atom_name(label),
                    "address": f"{handle}#{scene.atom_numbers[label]}",
                    "element": atom.element,
                    "frac": ",".join(f"{x:.3f}" for x in atom.frac),
                    "coord": coord_all[label],
                    "fixed": "yes" if atom.fixed else "no",
                }
                if not preview:
                    row["|F|"] = force_mags.get(label, "—")
                rows.append(row)
            body += "\n" + render_agent_table(rows, schema=schema)
        prov_rows = paper_provenance_rows(self.store, ref.id)
        if prov_rows:
            body += "\n\nProvenance:\n" + render_agent_table(
                prov_rows, schema=["rel", "paper", "doi", "note"]
            )
        return Response(body=body)

    # ── per-atom forces (gripe 161576) — a qualitative "which atoms are
    # doing the work" signal for the modeling LLM, not physics-grade truth (a
    # real MLIP/DFT relax runs later). Local-only: no cloud/container contract
    # change — the struct_relax cloud writeback leaves these columns NULL.

    def _resolve_forces(
        self,
        scene: Scene,
        ref: Any,
        *,
        run_id: int | None = None,
        allow_estimate: bool = False,
    ) -> dict[str, Any] | None:
        """Per-atom forces for this design, keyed by **label** — from a
        stored run (``run_id`` pins one regardless of design version; omitted,
        the *latest* run recorded at the design's *current* version, FIX 2:
        a superseded version's forces never silently surface as if current),
        or — only when ``allow_estimate`` (view='atom' explicitly, never the
        default TOC/list read, FIX 3) — a cheap on-demand ASE-EMT single-point
        estimate when no current-version run has one. ``None`` when nothing
        is available: a pinned ``run_id`` that doesn't exist (or recorded
        none), or no stored run and either estimation is disallowed here or
        the element set falls outside EMT's coverage — never fabricated.

        The join is by **label** (FIX 1), never a re-derived canonical rank:
        a relax can move an atom across a periodic image boundary, changing
        canonical rank (which sorts on fractional position) between write
        time and this read — re-deriving rank here would then silently
        attribute a force to the wrong atom. The stored ``forces`` payload
        already pairs labels with vectors at write time
        (:func:`precis.structure.cache.serialize_forces`), so this method
        never calls ``canonical_order``.

        Returns ``{"by_label": {label: [fx,fy,fz]}, "approx": bool, "source":
        str|None, "run": str|None}`` (``run`` is ``None`` for an on-demand
        estimate, since it was never persisted). An atom in ``scene`` missing
        from ``by_label`` (added since that run) is simply absent — callers
        check membership, never a bare index."""
        on_version = int((ref.meta or {}).get("version", 0))
        hit = self.store.structure_run_forces(
            ref.id, run_id=run_id, on_version=on_version
        )
        if run_id is not None and hit is None:
            return None  # no such run on this design
        labels = hit.get("labels") if hit else None
        vectors = hit.get("vectors") if hit else None
        approx = bool(hit.get("approx")) if hit else False
        source = hit.get("source") if hit else None
        run_label = f"r{hit['run_id']}" if hit else None
        if labels is None or vectors is None:
            if run_id is not None:
                return None  # the pinned run exists but recorded no forces
            if not allow_estimate:
                return None  # TOC/list path (FIX 3): never run live physics
            est = estimate_forces_emt(scene)
            if est is None:
                return None  # no current-version run, and outside EMT's coverage
            labels, vectors = relax_cache.serialize_forces(est)
            approx, source, run_label = True, "emt", None
        by_label = dict(zip(labels, vectors, strict=True))
        return {
            "by_label": by_label,
            "approx": approx,
            "source": source,
            "run": run_label,
        }

    @staticmethod
    def _parse_run_arg(run_arg: Any) -> int | None:
        """``run=`` accepts a bare id or the ``r<id>`` display form."""
        if run_arg is None:
            return None
        try:
            return int(str(run_arg).lstrip("rR"))
        except ValueError:
            raise BadInput(
                f"run={run_arg!r} is not a run id (try 'r12' or 12)",
                next='get {"path": "structure/get", "id": "<slug>", "view": "runs"} for the run ids',
            ) from None

    def _atom_force_line(
        self, scene: Scene, ref: Any, label: str, args: dict[str, Any]
    ) -> tuple[str | None, str | None]:
        """One ``view='atom'`` line: ``|F|`` + vector for ``label``, joined
        from :meth:`_resolve_forces` (the live EMT estimate IS allowed here —
        an explicit ``view='atom'`` read, FIX 3) — or a ``(None, note)``
        explaining why no estimate is available."""
        run_id = self._parse_run_arg(args.get("run"))
        resolved = self._resolve_forces(scene, ref, run_id=run_id, allow_estimate=True)
        if resolved is None:
            if run_id is not None:
                raise NotFound(
                    f"no run r{run_id} on this structure with forces recorded",
                    next='get {"path": "structure/get", "id": "<slug>", "view": "runs"} '
                    "for the recorded runs",
                )
            return None, (
                "|F|: unavailable (no force-bearing run at the current design "
                "version, and this element set is outside EMT's "
                "cheap-estimate coverage)"
            )
        if label not in resolved["by_label"]:
            return None, "|F|: unavailable (this atom was added since that run)"
        fx, fy, fz = resolved["by_label"][label]
        mag = (fx * fx + fy * fy + fz * fz) ** 0.5
        tag = "approx" if resolved["approx"] else "computed"
        src = f", {resolved['source']}" if resolved["source"] else ""
        run_note = (
            f" [{resolved['run']}]" if resolved["run"] else " [on-demand estimate]"
        )
        return (
            f"|F| = {mag:.4f} eV/Å (vector {fx:.3f},{fy:.3f},{fz:.3f}) "
            f"— {tag}{src}{run_note}",
            None,
        )

    def _force_magnitudes(self, scene: Scene, ref: Any) -> dict[str, str]:
        """Compact ``{label: '|F|'}`` for the TOC atom table's ``|F|`` column
        (gripe 161576) — a cheap DB read only, from a recorded run at the
        current design version; ``allow_estimate`` stays False (FIX 3: the
        live EMT estimate never runs on the default read). ``{}`` when
        nothing is available (renders '—' per atom)."""
        resolved = self._resolve_forces(scene, ref)
        if resolved is None:
            return {}
        out: dict[str, str] = {}
        for label, (fx, fy, fz) in resolved["by_label"].items():
            out[label] = f"{(fx * fx + fy * fy + fz * fz) ** 0.5:.3f}"
        return out

    def _render_probe(
        self, view: str, scene: Scene, args: dict[str, Any], *, ref: Any
    ) -> Response:
        scene.number_atoms()
        if view == "stats":
            _infer_bonds_for_read(scene)
            return Response(
                body=geometry_stats.render(
                    geometry_stats.compute(scene),
                    tier=self._geometry_tier(ref),
                    name=scene.atom_name,
                )
            )
        if view == "atom":
            label = scene.resolve_atom(_atom_arg(args))
            if label not in scene.atoms:
                raise NotFound(
                    f"no atom {label!r} in this structure",
                    next='get {"path": "structure/get", "id": "<slug>", "view": "atoms"} '
                    "for the live labels",
                )
            atom = scene.atoms[label]
            nbrs = probe.neighborhood(scene, label, radius=3.5)
            charge_note = "" if atom.charge == 0 else f" · charge={atom.charge:+d}"
            head = (
                f"# {scene.atom_name(label)} — {atom.element} frac({','.join(f'{x:.3f}' for x in atom.frac)}) "
                f"· coord {probe.coordination(scene, label)} · "
                f"fixed={'yes' if atom.fixed else 'no'}{charge_note}"
            )
            # gripe 161576 remainder: a "calc: …" line naming what produced
            # this design's numbers — the same struct_runs row selection as
            # the force readout below (pinned run=, else latest at the
            # CURRENT design version), but not restricted to force-bearing
            # rows (an external import's energy-only row still gets one).
            run_id = self._parse_run_arg(args.get("run"))
            calc_row = self._atom_view_calc_row(
                ref.id,
                run_id=run_id,
                on_version=int((ref.meta or {}).get("version", 0)),
            )
            calc_line = format_calc_identity(calc_row)
            if calc_line:
                head += "\n" + calc_line
            # gripe 161576: per-atom force readout — |F| + vector, joined from
            # a run's stored ``forces`` BY LABEL (``run=`` pins one), or a
            # cheap on-demand EMT estimate when no current-version run
            # carries one (the live estimate is only ever computed here, an
            # explicit view='atom' — never on the default TOC, FIX 3).
            force_line, force_note = self._atom_force_line(scene, ref, label, args)
            if force_line:
                head += "\n" + force_line
            head += "\nCharges: — (no backend produces partial charges yet)"
            if force_note:
                head += "\n" + force_note
            rows = [
                {
                    "neighbor": scene.atom_name(n.label),
                    "element": n.element,
                    "dist": f"{n.distance:.3f}",
                    "image": ",".join(str(x) for x in n.image),
                }
                for n in nbrs
            ]
            return Response(
                body=head
                + "\n"
                + render_agent_table(
                    rows, schema=["neighbor", "element", "dist", "image"]
                )
            )
        if view == "neighborhood":
            center = scene.resolve_atom(_atom_arg(args, alias="center"))
            if center not in scene.atoms:
                raise NotFound(
                    f"no atom {center!r} in this structure",
                    next='get {"path": "structure/get", "id": "<slug>", "view": "atoms"} '
                    "for the live labels",
                )
            radius = float(args.get("radius", 3.0))
            rows = [
                {
                    "neighbor": scene.atom_name(n.label),
                    "element": n.element,
                    "dist": f"{n.distance:.3f}",
                    "image": ",".join(str(x) for x in n.image),
                    "frac": ",".join(f"{x:.6f}" for x in scene.atoms[n.label].frac),
                    "cart_image_A": ",".join(
                        f"{x:.6f}"
                        for x in scene.cell.frac_to_cart(
                            np.asarray(scene.atoms[n.label].frac) + np.asarray(n.image)
                        )
                    ),
                }
                for n in probe.neighborhood(scene, center, radius)
            ]
            return Response(
                body=f"# neighbourhood of {scene.atom_name(center)} within {radius} Å (minimum image)\n"
                + "# frac: stored fractional coordinates; cart_image_A: neighbor image in Å\n"
                + render_agent_table(
                    rows,
                    schema=[
                        "neighbor",
                        "element",
                        "dist",
                        "image",
                        "frac",
                        "cart_image_A",
                    ],
                )
            )
        if view == "bonds":
            inferred = _infer_bonds_for_read(scene)
            rows = [
                {
                    "i": _atom_display(scene, b.i),
                    "j": _atom_display(scene, b.j),
                    "order": f"{b.order:g}",
                    "kind": b.kind,
                    "provenance": b.provenance,
                    "image": ",".join(str(x) for x in b.image),
                }
                for b in scene.bonds
            ]
            head = f"# {len(rows)} bonds"
            if inferred:
                head += " (inferred from geometry — stored bond graph empty)"
            return Response(
                body=head
                + "\n"
                + render_agent_table(
                    rows, schema=["i", "j", "order", "kind", "provenance", "image"]
                )
            )
        if view == "find":
            labels = probe.find(
                scene,
                element=args.get("element"),
                undercoordinated=bool(args.get("undercoordinated", False)),
            )
            return Response(
                body="# found: "
                + (", ".join(scene.atom_name(la) for la in labels) or "(none)")
            )
        # validate — the hard-reject gate (error) plus the advisory VSEPR/
        # hybridization tier (warn); the latter never blocks anything, it's
        # display-only here (see vsepr.py's module docstring).
        findings = validate(scene) + vsepr.advisories(scene)
        if not findings:
            return Response(body="✓ no validator findings")
        n_error = sum(1 for f in findings if f.severity == "error")
        n_warn = sum(1 for f in findings if f.severity == "warn")
        tally = Counter((f.severity, f.rule) for f in findings)
        tally_rows = [
            {"severity": sev, "rule": rule, "count": n}
            for (sev, rule), n in sorted(
                tally.items(), key=lambda kv: (kv[0][0] != "error", -kv[1], kv[0][1])
            )
        ]
        rows = [
            {
                "severity": f.severity,
                "rule": f.rule,
                "atoms": ",".join(display_atoms(scene, f.atoms)),
                "measured": f"{f.measured}",
                "expected": f"{f.expected}",
                "fix": display_fix(scene, f.atoms, f.suggested_fix),
            }
            for f in findings
        ]
        return Response(
            body=f"# {n_error} error(s), {n_warn} warning(s)\n"
            + render_agent_table(tally_rows, schema=["severity", "rule", "count"])
            + "\n"
            + render_agent_table(
                rows,
                schema=["severity", "rule", "atoms", "measured", "expected", "fix"],
            )
        )

    def _render_nav(self, view: str, scene: Scene, args: dict[str, Any]) -> Response:
        """The §6.2/§6.3/§6.5/§6.6 navigation probes — spatial rays/planes/
        spheres, graph topology (path/rings/fragments), diff, and the uniform
        embodiment readout. All pure reads over the hydrated Scene."""
        scene.number_atoms()
        # gr830784: a stored-graph-empty design (rejected/never relaxed)
        # still gets its inferred adjacency on the bond-graph probes.
        _infer_bonds_for_read(scene)
        if view == "line":
            origin = _vec(args, "origin", default=[0.0, 0.0, 0.0])
            direction = _vec(args, "direction", "dir")
            if direction is None:
                raise BadInput(
                    "line needs direction= (a 3-vector, Cartesian Å)",
                    next='get {"path": "structure/get", "id": "<slug>", "view": "line", "direction": [0, 0, 1]}',
                )
            radius = float(args.get("radius", 1.5))
            hits = probe.line(scene, origin, direction, radius)
            rows = [
                {
                    "atom": scene.atom_name(h.label),
                    "element": h.element,
                    "along": f"{h.along:.3f}",
                    "offset": f"{h.offset:.3f}",
                }
                for h in hits
            ]
            return Response(
                body=f"# {len(rows)} atoms within {radius} Å of the ray\n"
                + render_agent_table(
                    rows, schema=["atom", "element", "along", "offset"]
                )
            )
        if view == "plane":
            point = _vec(args, "point", default=[0.0, 0.0, 0.0])
            normal = _vec(args, "normal", "n")
            if normal is None:
                raise BadInput(
                    "plane needs normal= (a 3-vector, Cartesian)",
                    next='get {"path": "structure/get", "id": "<slug>", "view": "plane", "normal": [0, 0, 1]}',
                )
            thickness = float(args.get("thickness", 1.0))
            phits = probe.plane(scene, point, normal, thickness)
            rows = [
                {
                    "atom": scene.atom_name(h.label),
                    "element": h.element,
                    "off": f"{h.signed:+.3f}",
                    "u": f"{h.u:.3f}",
                    "v": f"{h.v:.3f}",
                }
                for h in phits
            ]
            return Response(
                body=f"# layer slice: {len(rows)} atoms within {thickness} Å of the plane\n"
                + render_agent_table(rows, schema=["atom", "element", "off", "u", "v"])
            )
        if view in ("bonds_through_plane", "bonds_in_sphere"):
            if view == "bonds_through_plane":
                point = _vec(args, "point", default=[0.0, 0.0, 0.0])
                normal = _vec(args, "normal", "n")
                if normal is None:
                    raise BadInput(
                        "bonds_through_plane needs normal=",
                        next='get {"path": "structure/get", "id": "<slug>", "view": "bonds_through_plane", "normal": [0, 0, 1]}',
                    )
                crossing = probe.bonds_through_plane(scene, point, normal)
                head = f"# {len(crossing)} bonds cross the plane"
                acol = "∠normal"
            else:
                center = _vec(args, "center", "point")
                if center is None:
                    raise BadInput(
                        "bonds_in_sphere needs center=",
                        next='get {"path": "structure/get", "id": "<slug>", "view": "bonds_in_sphere", "center": [0, 0, 0], "radius": 3.0}',
                    )
                radius = float(args.get("radius", 3.0))
                crossing = probe.bonds_in_sphere(scene, center, radius)
                head = f"# {len(crossing)} bonds in/crossing the {radius} Å sphere"
                acol = "∠"
            rows = [
                {
                    "i": _atom_display(scene, c.i),
                    "j": _atom_display(scene, c.j),
                    "order": f"{c.order:g}",
                    "length": f"{c.length:.3f}",
                    acol: f"{c.angle_to_normal:.1f}",
                }
                for c in crossing
            ]
            return Response(
                body=head
                + "\n"
                + render_agent_table(rows, schema=["i", "j", "order", "length", acol])
            )
        if view == "path":
            a = scene.resolve_atom(str(args.get("a") or args.get("from") or ""))
            b = scene.resolve_atom(str(args.get("b") or args.get("to") or ""))
            if a not in scene.atoms or b not in scene.atoms:
                raise NotFound(
                    "path needs a= and b= as live atom labels",
                    next='get {"path": "structure/get", "id": "<slug>", "view": "atoms"} '
                    "for the live labels",
                )
            chain = probe.path(scene, a, b)
            if chain is None:
                return Response(
                    body=f"# no bond path {scene.atom_name(a)} → "
                    f"{scene.atom_name(b)} (disconnected)"
                )
            return Response(
                body=f"# path {scene.atom_name(a)} → {scene.atom_name(b)} "
                f"({len(chain) - 1} bonds)\n"
                + " → ".join(scene.atom_name(la) for la in chain)
            )
        if view == "rings":
            max_size = int(args.get("max_size", 8))
            found = probe.rings(scene, max_size)
            if not found:
                return Response(body=f"# no rings ≤ {max_size} atoms")
            lines = [
                f"- {len(r)}-ring: {', '.join(scene.atom_name(la) for la in r)}"
                for r in found
            ]
            return Response(body=f"# {len(found)} ring(s)\n" + "\n".join(lines))
        if view == "fragments":
            comps = probe.fragments(scene)
            rows = [
                {
                    "fragment": f"f{i + 1}",
                    "size": str(len(c)),
                    "formula": self._frag_formula(scene, c),
                    "atoms": ", ".join(scene.atom_name(la) for la in c[:8])
                    + (" …" if len(c) > 8 else ""),
                }
                for i, c in enumerate(comps)
            ]
            return Response(
                body=f"# {len(comps)} fragment(s)\n"
                + render_agent_table(
                    rows, schema=["fragment", "size", "formula", "atoms"]
                )
            )
        if view == "diff":
            other = str(args.get("other") or args.get("vs") or "").strip()
            if not other:
                raise BadInput(
                    "diff needs other= (another structure slug to compare against)",
                    next='get {"path": "structure/get"} to list designs, then '
                    'get {"path": "structure/get", "id": "<slug>", "view": "diff", "other": "<slug>"}',
                )
            oref = resolve_live_slug_ref(self.store, kind="structure", id=other)
            oscene, _ = self.store.structure_load(oref.id)
            _infer_bonds_for_read(oscene)
            d = probe.diff(oscene, scene)
            head = f"# diff {other} → this · RMSD {d.rmsd:.3f} Å · max move {d.max_disp:.3f} Å"
            parts = [head]
            if d.atoms_added:
                parts.append(
                    "added: " + ", ".join(scene.atom_name(la) for la in d.atoms_added)
                )
            if d.atoms_removed:
                parts.append(
                    "removed: "
                    + ", ".join(oscene.atom_name(la) for la in d.atoms_removed)
                )
            if d.bonds_formed:
                parts.append(
                    "bonds formed: "
                    + ", ".join(
                        f"{_atom_display(scene, i)}-{_atom_display(scene, j)}"
                        for i, j in d.bonds_formed
                    )
                )
            if d.bonds_broken:
                parts.append(
                    "bonds broken: "
                    + ", ".join(
                        f"{_atom_display(oscene, i)}-{_atom_display(oscene, j)}"
                        for i, j in d.bonds_broken
                    )
                )
            top = [m for m in d.moved if m[1] > 1e-6][:10]
            if top:
                rows = [
                    {"atom": scene.atom_name(la), "moved": f"{dd:.3f}"}
                    for la, dd in top
                ]
                parts.append(render_agent_table(rows, schema=["atom", "moved"]))
            return Response(body="\n".join(parts))
        # pov — the §6.6 embodiment readout
        support_raw = args.get("support") or args.get("atom")
        if support_raw is None:
            raise BadInput(
                "pov needs support= (an atom label or a list of labels)",
                next='get {"path": "structure/get", "id": "<slug>", "view": "pov", "support": "<label>"}',
            )
        operands = [support_raw] if isinstance(support_raw, (str, int)) else support_raw
        support = [scene.resolve_atom(str(value)) for value in operands]
        missing = [s for s in support if s not in scene.atoms]
        if missing:
            raise NotFound(
                f"no such atom(s) in support: {', '.join(missing)}",
                next='get {"path": "structure/get", "id": "<slug>", "view": "atoms"} '
                "for the live labels",
            )
        reach = float(args.get("reach", 3.0))
        p = probe.pov(scene, support, reach)
        head = (
            f"# pov · i_am={p.i_am} · "
            f"i_include=[{', '.join(scene.atom_name(la) for la in p.i_include)}] · "
            f"reach {reach} Å"
        )
        rows = [
            {
                "touch": scene.atom_name(la),
                "element": scene.atoms[la].element,
                "dist": f"{dist:.3f}",
            }
            for la, dist in p.i_touch
        ]
        return Response(
            body=head
            + "\n"
            + render_agent_table(rows, schema=["touch", "element", "dist"])
        )

    def _frag_formula(self, scene: Scene, labels: list[str]) -> str:
        comp: dict[str, int] = {}
        for la in labels:
            el = scene.atoms[la].element
            comp[el] = comp.get(el, 0) + 1
        return "".join(f"{el}{comp[el]}" for el in sorted(comp))

    def _card_text(
        self,
        title: str,
        scene: Scene,
        description: str = "",
        *,
        label: str | None = None,
    ) -> str:
        """Delegates to the module-level :func:`card_text` (see its
        docstring) — kept as a method so every existing call site here reads
        unchanged."""
        return card_text(title, scene, description, label=label)

    @staticmethod
    def _recipe_label(
        ops: list[dict[str, Any]] | None, meta: dict[str, Any] | None = None
    ) -> str | None:
        """The recipe-derived catalyst label for a card (gr553416) —
        best-effort: a render failure degrades to the title-only card."""
        try:
            return catalyst_label({"ops": ops or [], "meta": meta or {}})
        except Exception:
            return None

    def _recorded_recipe(self, ref_id: int) -> list[dict[str, Any]]:
        """``design_revisions`` + ``derived-from`` parents, for the card's
        catalyst label — ``[]`` on any read failure (the card then falls
        back to its title)."""
        try:
            return recipe_ops(self.store, ref_id)
        except Exception:
            return []

    # ── search ───────────────────────────────────────────────────────
    def search(
        self,
        *,
        q: str | None = None,
        mode: str | None = None,
        page_size: int = 20,
        **_kw: Any,
    ) -> Response:
        """Find structures by intent over each design's one summary card
        (title + composition + description); ``mode=`` is lexical/semantic/hybrid."""
        q = fold_match_all_q(q)
        if q is None or not str(q).strip():
            raise BadInput(
                'search {"t": "structure"} requires q=',
                next='search {"t": "structure", "q": "OH on Pd(111)"}',
            )
        # Resolve once here — ``_card_search`` never embeds, so the vec the
        # store sees is always the one the caller resolved (gr614312).
        query_vec = None
        if (mode or "").strip().lower() != "lexical":
            query_vec = embed_query(self.embedder, str(q))
        triples = self._card_search(
            str(q), query_vec=query_vec, mode=mode, page_size=page_size
        )
        if not triples:
            return Response(
                body=f"no structures match {q!r}\n\n"
                "Next: widen with mode='semantic', or add a 'description' to a "
                "design so it's findable by purpose."
            )
        rows = []
        for _block, ref, _score in triples:
            handle = handle_registry.try_format("structure", ref.id, chunk=False) or "—"
            rows.append(
                {
                    "handle": handle,
                    "design": ref.slug,
                    "title": ref.title,
                    # gr514060: the stored generator record's name + key
                    # params, so a hit like 'hex (hexfold_scene generator)'
                    # shows what it was built from — '—' when absent.
                    "gen": _generator_brief((ref.meta or {}).get("generated")),
                }
            )
        return Response(
            body=f"# {len(triples)} structure(s) for {q!r}\n"
            + render_agent_table(rows, schema=["handle", "design", "title", "gen"])
        )

    def _card_search(
        self,
        q: str,
        *,
        query_vec: list[float] | None,
        mode: str | None,
        page_size: int,
    ) -> list[Any]:
        """Fused search over the per-design ``card_combined`` chunks.

        ``query_vec`` arrives caller-resolved: ``None`` here means the
        lexical leg, never "embed now" — a retry inside this helper would
        hand the store a vector the caller's ``scores_are_distances`` flag
        doesn't know about (gr614312)."""
        if not (q and q.strip()):
            return []
        if (mode or "").strip().lower() == "lexical":
            query_vec = None
        return self.store.chunks.search_chunks(
            q=q,
            query_vec=query_vec,
            mode=mode,
            kind="structure",
            limit=page_size,
            max_distance=SEMANTIC_DISTANCE_FLOOR,
            card_kinds=("card_combined", "card_description"),
        )

    def search_hits(  # type: ignore[override]
        self,
        *,
        q: str,
        page_size: int = 10,
        query_vec: list[float] | None = None,
        mode: str | None = None,
        **_kw: Any,
    ) -> list[SearchHit]:
        """Design-level hits for the cross-kind merge (kind='*')."""
        # Resolve the vector here so the distance flag knows whether
        # the semantic leg ran (gr614312 — distances become similarity).
        if (mode or "").strip().lower() == "lexical":
            query_vec = None
        elif query_vec is None:
            query_vec = embed_query(self.embedder, q)
        triples = self._card_search(
            q, query_vec=query_vec, mode=mode, page_size=page_size
        )
        is_distance = scores_are_distances(mode, query_vec)
        self.store.chunks.bump_salience([b.id for b, _r, _s in triples])
        out: list[SearchHit] = []
        for block, ref, score in triples:
            text = (getattr(block, "text", "") or "").strip()
            preview = text if len(text) <= 200 else text[:199].rstrip() + "…"
            out.append(
                SearchHit(
                    score=(
                        distance_as_similarity(score) if is_distance else float(score)
                    ),
                    kind="structure",
                    title=ref.title or ref.slug or "",
                    preview=preview,
                    slug=ref.slug,
                    ref_id=ref.id,
                    dedupe_key=f"structure:{ref.slug or ref.id}",
                    uhandle=handle_registry.try_format(
                        "structure", ref.id, chunk=False
                    ),
                )
            )
        return out
