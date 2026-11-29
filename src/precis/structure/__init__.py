"""The ``structure`` kind — a legible atomistic cell + bond-graph IR.

A periodic cell filled with atoms and an explicit bond graph that the LLM reads
as *structure* (graph + numeric feedback), never pixels — the materials sibling
of ``cad`` (0041) / ``pcb`` (0042). This package is the **pure, numpy-only IR
core** (§1/§20): cell + scene + ops + probes + validator gate (``validate`` =
error tier, gates cloud relax; ``vsepr.advisories`` = warn tier, advisory
except the error-severity ``small_ring_strain``). The relaxer/DFT
(ASE/MLIP/GPAW) and the file I/O are backends added on top — ASE is a core
dependency, MLIP/GPAW rungs remain extras-gated; the store + handler (the DB
layer) wrap this core.

The pair kernels retain JIT compilation when Numba cannot locate their
source or a writable disk cache. Disk caching only saves compilation across
processes and must not block structure validation.

Structure reads use model-wide atom numbers for addresses and derive the
display name from the atom's current element. Existing graph keys remain
aliases for saved recipes, measures and run evidence. The store reserves
numbers for retired atoms and seeds legacy numbers in first-appearance
order across revisions, so reading an old revision cannot shift an address.

Surface endpoint edits use ``move_atom`` to place an existing atom at a
named site while preserving its label for NEB correspondence and retaining
its declared bonds; it also takes ``frac`` (absolute fractional
coordinates) or ``onto`` (another atom's position) — the substitutional
lattice hop aN1→aC7's site a migration-endpoint FS needs (gr791146). A
Cartesian/fractional delta is ``displace`` (also label-preserving) —
target placement vs vector displacement — and a guessed ``move_atom`` +
``vector`` refusal names it. Catalyst cards replay the recorded placement
by label.

Exact completion transport lives in ``completion_codec``: tagged integer IDs
and reduced rational numbers avoid client float rounding. It provides no
receipt trust, classification or compute; those remain separate boundaries.
``completion_types`` is the durable shared read contract. ``completion`` derives
state purely from one coherent store snapshot: request state, verified evidence
and effective policy are independent. Legacy JSON cannot establish producer or
adoption proof, so the v1 reader creates no trusted receipts and never enables
submission. Current geometry remains usable when historic roles are unavailable;
a selected run cannot supply another geometry's cell or force evidence.
Without complete request coverage, automatic selection cannot promote older
evidence merely because no matching request was captured; exact explicit run
selection remains independent of that history bound.

Compute-adjacent seams, each with its own module docstring:

- `relax` — the rented fidelity levels (``clean``/``emt`` ours, always-on;
  higher rungs extras-gated, GPU-dispatched via the compute job lane).
  ``dispersion=True`` adds DFT-D3 on the ``ml`` rung — off by default, but
  load-bearing for van-der-Waals-bound designs, and local-only (the GPU
  container contract has no dispersion flag). With no explicit ``model=``,
  the ``ml`` rung routes by composition (``relax.route_ml_model``): an
  all-organic-element, non-periodic, formally-neutral scene defaults to
  ``mace_off`` (MACE-OFF23); anything else keeps ``mace_mp``.
- `relax_dispatch` — lossless queued Scene snapshots and per-phase timing.
  Dispatched edits validate and mint before repair/cache/save work; the
  worker prepares through the structure handler. This keeps xTB requests
  bounded even when clean/settle/RDKit take minutes. A worse preflight repair
  retains its input and records a warning; stale versions refuse save.
  Preparation revisions atomically carry the originating job/request and
  prepared parameters with geometry and run evidence. Retries recover only
  that job's immediately following, latest revision after a metadata-write
  crash; another job or a later edit remains a stale-input refusal.
  Mint also opens one explicitly queued preflight run and, if no prior
  result exists, a queued last_relax summary for the web polling baseline.
  The worker completes this uncached row with actual evidence; queued rows
  never claim convergence. Completed worker results update last_relax only
  on their computed version, and new requests preserve existing results.
- `preflight` — the tier-0 element-agnostic sanity gate in front of any MLIP
  spend (``PRECIS_STRUCTURE_PREFLIGHT``, default OFF); catches *authoring*
  faults, never physical verdicts. It does not assume a slab: a 3D-periodic
  cell that is not a slab scene is judged as a bulk crystal (covalent-sphere
  packing of the whole cell), never refused as a slab with no vacuum
  (gr736332).
- `check` — the DB-free chemistry check: `validate` + `vsepr.advisories` +
  `probe.fragments` + open valences not declared as a port or radical, with
  the nearest user frame per finding. `Run.finish()` and the workspace
  importer call the same function (molecular-workspace-code slice 4).
- `cache` — content-addressed relax memoisation; forces are stored
  label-paired, never canonical-rank-indexed (see ``serialize_forces``).
- `substitution` — the per-axis substitution query (gr695283 slice 1):
  named axes whose type fixes the distance (categorical table over a
  closed vocabulary, ordinal, unit scalar linear/log, embedding
  cosine/L2; condition and tensor declared, not built — the magnetic
  axis's ``at`` op is the one wired condition case), the
  prototype/occupancy split (:func:`substitution_sites`), and kNN over
  the embedded axes only. Pure in-memory records — no new tables until
  gr695047 lands; numeric values use the measures value shape (me694355).
  Origin filters require candidate property provenance, including
  ordering labels and vectors, so missing provenance cannot satisfy a
  requested origin.
- `georelax` — the shared graph-first geometry core behind the `geo` rung
  (`relax.py`, hybridization-aware VSEPR-angle relax) plus
  `embed_from_graph` (spectral coordinate seeding from a bond graph alone)
  and `register` (canonical post-relax rigid framing); promoted out of
  `precis_se.atomic.generators.sugars`'s original cyclodextrin relax pass.
- `importers` — pure per-source adapters for external DFT DBs;
  the one write path is ``store.structure_import``, keyed on
  ``(dataset, config_id)``; an external run never serves a compute cache hit
  and an external design refuses ``edit`` (derive a variant instead).
- `md` — the molecular-dynamics rung (gr606465): NVT Langevin params, the
  content address, and the pure-numpy RDF/MSD summaries the ``struct_md``
  job stores; the trajectory itself runs in-process on the GPU node
  (MACE-MP-0/CHGNet, or EMT as the always-on smoke rung).
- `invariants` — representation-invariant fingerprint (composition ·
  per-layer · adsorbate site · coordination) powering the round-trip eval;
  ``handlers/structure.py::guard_energy_comparable`` refuses a
  cross-method-fingerprint ΔE.
- `canonical` — periodic-symmetry canonical frame: ``geom_hash_c`` (invariant
  under in-plane lattice translation/rotation/mirror) + ``normalize_scene``;
  quest candidates opt in via ``StructureHandler.put(normalize=True)`` so
  translation twins ("corner" vs "central") collapse to one candidate.
- `pair_check` — the ``view='pair'`` IS/FS NEB-readiness gate table every
  ``mode='neb'`` mint runs first (``fail`` rows block, ``warn`` rows never
  do). Its ``interpolation contacts`` gate (gr739800) is the cheap pre-NEB
  screen — NEBscape's IDPP pre-filter simplified to a straight-path contact
  scan — and stays advisory: the worker's ``align_endpoints`` fragment
  re-imaging can shift the real band off the sampled path.

By-site ops (`set_element`, `vacancy`, the auto-picked
``add_atom_site``/``add_adsorbate`` forms) resolve slab layers as
Cartesian-z clusters that hold **more than half the fullest cluster's
atoms** (``ops._z_layers`` — the layer-eligibility rule): a sparse
partial layer — a lone dopant adatom, a slab layer gutted to a leftover —
is never a layer, so a ``top`` pick slides to the next eligible layer
rather than landing on stragglers, and an element-less pick then draws
that layer's majority metal.

**Unit enclave** (the vocabulary taxonomy (tn559460), `src/precis/utils/units.py` module
docstring): this
package is Å (length) / eV (energy) native throughout, by design — it is
woven through ASE (`Atoms`, EMT, FIRE/BFGS, `neighbor_list`, cell filters),
whose own convention is Å/eV, so forcing SI internals would add a
conversion at every ASE call rather than removing one. Every public
Å-valued function/constant that a sibling package imports carries an
`_A`-suffixed alias (e.g. `elements.covalent_radius_A`) so the unit is
self-naming at the import site; bare (un-suffixed) names stay for backward
compatibility. Dataclass fields (`Atom.frac`, `Cell.lattice`, `Measure.reach`,
...) are NOT renamed — their docstrings/inline comments declare the unit.
Conversion to SI happens only at design-side seams (`precis_se`'s atomic
mode design↔atomistic boundary, owned by the units-policy-cutover chain) and
file serializers (`export.py`'s POSCAR/XYZ/CIF) — never inside this
package.
"""

from __future__ import annotations

from .cell import Cell, ImageOffset
from .measures import anchor_identity_verified
from .measures import evaluate as evaluate_measure
from .ops import OpError, apply_ops
from .relax import RelaxResult, RelaxUnsupported, relax
from .scene import Atom, Bond, Measure, Scene
from .validate import ValidationIssue, validate

__all__ = [
    "Atom",
    "Bond",
    "Cell",
    "ImageOffset",
    "Measure",
    "OpError",
    "RelaxResult",
    "RelaxUnsupported",
    "Scene",
    "ValidationIssue",
    "anchor_identity_verified",
    "apply_ops",
    "evaluate_measure",
    "relax",
    "validate",
]
