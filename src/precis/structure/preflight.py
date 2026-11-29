"""The MLIP preflight gate — a fast, element-agnostic structural sanity check.

Sits between "the LLM proposed a catalyst candidate" and "spend an MLIP relax
on it": a synchronous, dependency-light (ASE + numpy only) gate that catches
the physically-dumb structures a relax would otherwise burn compute silently
failing on — an element the deployed model has never seen, two atoms sitting
on top of each other, an adsorbate floating untethered in the vacuum, a slab
with no headroom, a "slab" that's actually a sponge. Every element in the
catalyst screen (not just the EMT/Pd-Cu-Ni palette, :data:`relax.EMT_ELEMENTS`)
needs this — the box here is the *MLIP's* coverage, not EMT's.

Two phases: (1) an element-coverage check with no relax at all, and (2) a
cheap universal classical "settle" (:class:`_DumbField`, covalent-radii-based
repulsion + a shallow bonding well) followed by geometry judgments on the
settled positions. Every :class:`PreflightReason` collected — this never
short-circuits, so a caller can show every problem the candidate has at once.

Wired into two seams, both gated on :func:`_preflight_enabled` (env
``PRECIS_STRUCTURE_PREFLIGHT``, default OFF so this lands dark): the
structure handler's ``put``/``edit`` (a hard reject + undo — nothing persists
on a failing verdict) and ``quest.compute.dispatch_autocatpath`` (a hard
dispatch gate — no job minted on a failing substrate, plus a dead-end
logbook stamp so the proposer stops re-treading it).

Unit enclave (package docstring): Å/eV-native; ``SETTLE_FMAX`` (eV/Å) and
every length threshold here stay in that convention, never SI.
"""

from __future__ import annotations

import os
from collections import Counter
from dataclasses import dataclass, field

import numpy as np

from . import elements, export
from .relax import ORGANIC_ELEMENTS
from .scene import FIX_ALL, Scene

try:  # pragma: no cover - exercised via the [dft] extra in the test env
    from ase.calculators.calculator import Calculator as _Calculator
    from ase.calculators.calculator import all_changes as _all_changes
except ImportError:  # ASE not installed — module still imports; using the
    # settle (check 2/3) without it fails earlier, in ``_scene_to_ase``.
    _Calculator = object  # type: ignore[assignment, misc]
    _all_changes = []

# ── element-in-box (the box is the *MLIP*, not EMT) ────────────────────────

#: MACE-MP's element coverage — the ``z_table`` the deployed checkpoints
#: actually ship (the mpa-0 / mace-mp-0 family: Z 1-83 + 89-94; Po, At, Rn,
#: Fr and Ra are absent, and a structure carrying one crashes
#: ``z_table.index`` inside the calculator as a bare "Z is not in list" —
#: gr811958). The noble gases the table technically includes (He/Ne/Ar/
#: Kr/Xe) stay out of the box anyway: MACE-MP was never trained on them
#: and they don't bond.
#: TODO: source this from the active backend's actual coverage once the
#: relax rung's model selection is introspectable, rather than hardcoding
#: the palette here.
MACE_MP_ELEMENTS: frozenset[str] = frozenset(
    {
        "H",
        "Li",
        "Be",
        "B",
        "C",
        "N",
        "O",
        "F",
        "Na",
        "Mg",
        "Al",
        "Si",
        "P",
        "S",
        "Cl",
        "K",
        "Ca",
        "Sc",
        "Ti",
        "V",
        "Cr",
        "Mn",
        "Fe",
        "Co",
        "Ni",
        "Cu",
        "Zn",
        "Ga",
        "Ge",
        "As",
        "Se",
        "Br",
        "Rb",
        "Sr",
        "Y",
        "Zr",
        "Nb",
        "Mo",
        "Tc",
        "Ru",
        "Rh",
        "Pd",
        "Ag",
        "Cd",
        "In",
        "Sn",
        "Sb",
        "Te",
        "I",
        "Cs",
        "Ba",
        "La",
        "Ce",
        "Pr",
        "Nd",
        "Pm",
        "Sm",
        "Eu",
        "Gd",
        "Tb",
        "Dy",
        "Ho",
        "Er",
        "Tm",
        "Yb",
        "Lu",
        "Hf",
        "Ta",
        "W",
        "Re",
        "Os",
        "Ir",
        "Pt",
        "Au",
        "Hg",
        "Tl",
        "Pb",
        "Bi",
        "Ac",
        "Th",
        "Pa",
        "U",
        "Np",
        "Pu",
    }
)

# ── the dumb settle field ───────────────────────────────────────────────────

#: Bonded-neighbour search radius, as a multiple of the covalent-radii sum
#: ``r0`` — a pair within this range feels the shallow attractive well; beyond
#: it, nothing (an unbonded atom is free to reveal itself by not moving).
BOND_FACTOR = 1.3

#: Stiff soft-sphere repulsion below ``r0`` (arbitrary internal units — this
#: is a geometry settle, not a real force field, so only the *relative*
#: scale to ``K_BOND`` matters).
K_REP = 50.0

#: Gentle harmonic well pulling a bonded pair back toward ``r0`` — deliberately
#: ``K_REP`` << so a genuinely unbonded atom (outside ``BOND_FACTOR * r0`` of
#: everything) feels nothing at all and just sits where it was placed.
K_BOND = 0.5

#: Force-convergence target for the settle (same arbitrary units as the
#: field above) — loose, because this is "does it visibly relax", not a real
#: minimisation.
SETTLE_FMAX = 0.05

#: Settle step cap — these are ~12-40 atom slabs, keep it fast.
MAX_SETTLE_STEPS = 30

# ── post-relax geometry thresholds ──────────────────────────────────────────

#: Below this, two non-frozen atoms are clashing even after the settle.
MIN_BOND = 0.7

#: An adsorbate atom farther than this from every slab atom, and from every
#: adsorbate atom already anchored, is untethered (:func:`_untethered`).
MAX_ADS_HEIGHT = 3.5

#: Top-of-cell fractional band (along the surface normal) an atom shouldn't
#: sit in — a well-formed slab (thin metal + a tall vacuum) never puts an atom
#: this close to its own periodic image on top. Not spec'd numerically
#: upstream; chosen to be well inside a typical ~10 A vacuum padding without
#: tripping on a legitimately thick slab.
CEILING_FRAC = 0.05

#: Absolute-distance twin of ``CEILING_FRAC`` — catches the case where the
#: fractional band above is too loose (a very tall cell) or too tight (a
#: short one).
MIN_VACUUM_TOP = 2.0

#: The largest contiguous gap along the surface normal must be at least this
#: tall, or the slab reaches too close to its own periodic image.
MIN_VACUUM = 6.0

#: A settled structure below this fraction of ideal close-packed density is a
#: sponge, not a solid slab.
MIN_DENSITY_FRAC = 0.7

#: Fraction of the cell (along the surface normal) an *internal* gap has to
#: exceed before it counts as a void rather than ordinary interatomic spacing.
#: Not spec'd numerically upstream; picked comfortably below a legitimate
#: vacuum band's typical fraction (``MIN_VACUUM`` / a ~20 A cell is ~30%) but
#: well above normal interlayer spacing (a few percent of the cell).
INTERNAL_VOID_FRAC = 0.15

#: A fully periodic cell with no vacuum band is a bulk crystal, judged by
#: the covalent-sphere volume fraction of the whole cell (any compound: MgB2
#: ~0.6, A15 Nb3Sn ~0.7), not by an elemental fcc density. Below this the
#: cell is a gas in a box, not a crystal.
MIN_BULK_PACKING = 0.2

#: fcc close-packing fraction, used as the "ideal bulk" density reference for
#: the porosity check's close-packing estimate.
FCC_PACKING_FRACTION = 0.7405

#: A candidate atom this far (Å) or more under the slab's top metal layer
#: counts as *below the surface* — the same layer tolerance the site ops
#: cluster with (``ops._LAYER_TOL``; fcc(111) interlayer spacing is ~2 Å).
BURIED_DEPTH_TOL = 0.5

#: A below-surface atom closer than this fraction of the covalent-radii
#: sum to a slab atom is jammed into the lattice, not adsorbed on it or
#: seated at a proper interstitial — the validator's own hard-sphere
#: fraction (``validate.OVERLAP_FRACTION``: under 0.6× the sum is a
#: coordinate mistake, not a bond). A real bond/hole distance is ~1.0×,
#: the β-PdH tetrahedral fixture H's sit ~0.66×, while a hand-typed frac
#: z lands a metal adatom at ~0.55× (gr549760 — the quest prompt's ≈0.52
#: recipe put adatoms between slab layers and preflight passed them).
BURIED_OVERLAP_FRACTION = 0.6

#: The floor a DECLARED subsurface/interstitial atom (``add_atom``'s
#: ``site`` marker) is still judged against — the validator's gross
#: band (``validate.GROSS_OVERLAP_FRACTION``): inside half the radii
#: sum the position is a coordinate mistake, not a strained site, and
#: declared intent does not rescue it.
SUBSURFACE_OVERLAP_FRACTION = 0.5


@dataclass
class PreflightReason:
    """One preflight finding — always actionable, always names the atom."""

    code: str  # element_out_of_box | clash | buried | detached | ceiling
    #           | no_vacuum | porous | internal_void; non-gating caveats add
    #           | domain_straddle | domain_charged | subsurface | interstitial
    message: str  # names the atom + element + problem + a fix verb
    atom: str | int | None = None  # the structure atom handle (preferred)
    element: str | None = None


@dataclass
class PreflightVerdict:
    """The gate's verdict — ``ok`` iff no ``reasons`` were collected.

    ``caveats`` is a second, **never-gating** list (gripe 285774): domain
    signals under which either registered MLIP is likely off-distribution
    for the chemistry (a metal-organic straddle, a declared net charge).
    They ride alongside a passing verdict — an ``ok=True`` structure can
    still carry caveats — so a straddling design gets an explicit caveat in
    the output instead of a silent, unqualified "converged"."""

    ok: bool
    reasons: list[PreflightReason] = field(default_factory=list)
    caveats: list[PreflightReason] = field(default_factory=list)


#: Ship-safe dark switch for both preflight seams (structure handler
#: put/edit + quest.compute.dispatch_autocatpath) — default OFF so this lands
#: dark; flip on deliberately once live-tested. Mirrors the existing
#: ``PRECIS_*`` boolean-flag idiom (e.g.
#: :func:`precis.quest.tick.quest_loop_enabled`).
_PREFLIGHT_ENABLED_ENV = "PRECIS_STRUCTURE_PREFLIGHT"


def _preflight_enabled() -> bool:
    """True when the Tier-0 preflight gate is switched on (default OFF)."""
    return os.environ.get(_PREFLIGHT_ENABLED_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def preflight(
    scene: Scene, *, backend_elements: set[str] | None = None
) -> PreflightVerdict:
    """Run every check against ``scene``, collecting ALL reasons (no short-
    circuiting — a caller shows every problem at once).

    ``backend_elements`` overrides :data:`MACE_MP_ELEMENTS` for check 1 when
    the deployed backend's coverage differs. If the scene has no atoms, or
    can't be converted/settled (missing ASE, a conversion error), the geometry
    checks are skipped — "nothing to judge" rather than a crash — but any
    element-coverage reason (and any domain caveat) already collected still
    stands.
    """
    box = backend_elements if backend_elements is not None else MACE_MP_ELEMENTS
    reasons: list[PreflightReason] = list(_check_elements(scene, box))
    # Advisory-only (never folds into ``ok`` / ``reasons``) — cheap element +
    # oxidation-state signals, no settle needed, so this runs unconditionally.
    caveats: list[PreflightReason] = list(_domain_checks(scene))

    if not scene.atoms:
        return PreflightVerdict(ok=not reasons, reasons=reasons, caveats=caveats)

    try:
        atoms, labels = _scene_to_ase(scene)
        # The proposed geometry is what gets persisted and dispatched, so an
        # overlap is judged BEFORE the settle has a chance to hide it.
        proposed = _clash_reasons(scene, atoms, labels, settled=False)
        buried_reasons, buried_notes = _buried_reasons(scene, atoms, labels)
        proposed += buried_reasons
        caveats += buried_notes
        _settle(atoms)
    except Exception:  # any ASE/conversion/settle failure ⇒ nothing to judge
        return PreflightVerdict(ok=not reasons, reasons=reasons, caveats=caveats)

    reasons.extend(proposed)
    seen = {(r.atom, r.message.split(" are ")[0]) for r in proposed}
    reasons.extend(
        r
        for r in _geometry_checks(scene, atoms, labels)
        if not (r.code == "clash" and (r.atom, r.message.split(" are ")[0]) in seen)
    )
    return PreflightVerdict(ok=not reasons, reasons=reasons, caveats=caveats)


# ── check 1: element-in-box (no relax) ──────────────────────────────────────


def _check_elements(
    scene: Scene, box: frozenset[str] | set[str]
) -> list[PreflightReason]:
    reasons: list[PreflightReason] = []
    for label, atom in scene.atoms.items():
        if atom.element not in box:
            reasons.append(
                PreflightReason(
                    code="element_out_of_box",
                    atom=label,
                    element=atom.element,
                    message=(
                        f"atom {label} ({atom.element}) is outside the deployed "
                        f"MLIP's element coverage ({len(box)} elements) — swap "
                        "it for a supported element, or pass backend_elements= "
                        "to widen the box if the backend actually covers it."
                    ),
                )
            )
    return reasons


# ── advisory: chemistry-domain caveats (gripe 285774) ───────────────────────
#
# Check 1 above gates on *elements* — "has the MLIP ever seen this atomic
# number" — which a straddling or charged design passes trivially (C/H/N/O
# are obviously in either model's palette). These checks catch what element
# coverage can't: a design whose *combination* of elements, or whose formal
# charge, puts it off-distribution even though every individual element is
# covered. Never gating — collected into ``PreflightVerdict.caveats``, not
# ``reasons``, so a straddling design still gets a verdict, just with an
# explicit "chemistry may be off-distribution" note instead of a silent,
# unqualified "converged".


def _domain_checks(scene: Scene) -> list[PreflightReason]:
    """Two cheap, ASE-free composition/charge signals (no settle needed):

    * a metal-organic straddle — the scene contains carbon *and* anything
      outside :data:`relax.ORGANIC_ELEMENTS` (a MOF cage, a catalyst-bound
      organic cassette). "Organic" means "contains C" (element-level, not
      bond-based): H/N/O alone with metals (hydrides, oxides, nitrides,
      NO*/H* on a slab) are in mace_mp's Materials Project distribution and
      do not trip it (gr462730). Neither registered MLIP's training
      distribution (mace_mp is materials, mace_off is small organic
      molecules) covers that combination.
    * a nonzero declared net charge — the sum of every atom's ``oxidation``
      (``None`` treated as 0, i.e. "no charge declared") — MLIPs of this
      class assume neutral systems; their short receptive field can't see
      the long-range electrostatics a charged species carries.
    """
    reasons: list[PreflightReason] = []
    if not scene.atoms:
        return reasons

    elements_present = {a.element for a in scene.atoms.values()}
    non_organic = elements_present - ORGANIC_ELEMENTS
    if "C" in elements_present and non_organic:
        reasons.append(
            PreflightReason(
                code="domain_straddle",
                message=(
                    "structure mixes organic elements with "
                    f"{sorted(non_organic)} — neither the materials MLIP "
                    "(mace_mp) nor the organic one (mace_off) was trained on "
                    "this combination; a metal-organic cage/cassette is "
                    "off-distribution for both. Advisory only, not blocking "
                    "— treat any relax energy here as qualitative."
                ),
            )
        )

    net_charge = sum(a.oxidation or 0 for a in scene.atoms.values())
    if net_charge != 0:
        reasons.append(
            PreflightReason(
                code="domain_charged",
                message=(
                    "structure carries a declared net oxidation state of "
                    f"{net_charge:+d} — MLIPs of this class assume neutral "
                    "systems (their receptive field can't see long-range "
                    "electrostatics); energetics between charge states here "
                    "are not trustworthy. Advisory only, not blocking."
                ),
            )
        )
    return reasons


# ── check 2: the dumb universal settle ──────────────────────────────────────


def _scene_to_ase(scene: Scene):
    """Scene → ASE ``Atoms``, honouring the ``fixed`` bitmask as per-axis
    ``FixCartesian`` constraints (mirrors :mod:`relax`'s emt/ml rungs)."""
    from ase.constraints import FixCartesian

    labels = list(scene.atoms)
    atoms = export._to_ase(scene)
    constraints = []
    for idx, la in enumerate(labels):
        fixed = scene.atoms[la].fixed
        if fixed:
            mask = [bool((fixed >> ax) & 1) for ax in range(3)]
            constraints.append(FixCartesian(idx, mask=mask))
    if constraints:
        atoms.set_constraint(constraints)
    return atoms, labels


class _DumbField(_Calculator):
    """A minimal, element-agnostic classical field for the settle.

    Per pair within :data:`BOND_FACTOR` * (covalent-radii sum): stiff soft
    repulsion below the sum, a gentle harmonic well pulling back toward it
    above — so a bonded neighbour (including an adsorbate genuinely resting
    on the slab) stays put, while an atom with no partner in range feels
    nothing at all. PBC-aware (minimum image) via ASE's own neighbor list.
    Analytic forces throughout (no numeric differencing).
    """

    implemented_properties = ["energy", "forces"]

    def calculate(
        self,
        atoms=None,
        properties=("energy", "forces"),
        system_changes=_all_changes,
    ):
        _Calculator.calculate(self, atoms, properties, system_changes)
        from ase.data import covalent_radii
        from ase.neighborlist import neighbor_list

        assert self.atoms is not None  # ASE sets it in Calculator.calculate
        n = len(self.atoms)
        numbers = self.atoms.get_atomic_numbers()
        radii = np.nan_to_num(covalent_radii[numbers], nan=1.5) * BOND_FACTOR
        energy = 0.0
        forces = np.zeros((n, 3))
        if n > 1:
            i_idx, j_idx, d, vec = neighbor_list("ijdD", self.atoms, radii)
            for i, j, dist, dvec in zip(i_idx, j_idx, d, vec):
                if dist < 1e-9:
                    # Coincident atoms: a true singularity — no gradient
                    # direction, so no force. The pair can't settle apart;
                    # it's a genuine clash, not one the settle resolves.
                    continue
                r0 = float(covalent_radii[numbers[i]]) + float(
                    covalent_radii[numbers[j]]
                )
                if dist < r0:
                    de_dd = K_REP * (dist - r0)
                    e_pair = 0.5 * K_REP * (r0 - dist) ** 2
                elif dist <= BOND_FACTOR * r0:
                    de_dd = K_BOND * (dist - r0)
                    e_pair = 0.5 * K_BOND * (dist - r0) ** 2
                else:
                    continue
                unit = dvec / dist
                forces[i] += de_dd * unit
                energy += 0.5 * e_pair
        self.results = {"energy": float(energy), "forces": forces}


def _settle(atoms) -> None:
    """Settle ``atoms`` in place under :class:`_DumbField`, capped + fast."""
    try:
        from ase.optimize import FIRE as _Optimizer
    except ImportError:
        from ase.optimize import BFGS as _Optimizer

    atoms.calc = _DumbField()
    opt = _Optimizer(atoms, logfile=None)
    opt.run(fmax=SETTLE_FMAX, steps=MAX_SETTLE_STEPS)


# ── check 3: post-relax geometry judgments ──────────────────────────────────


def _dominant_element(scene: Scene) -> str | None:
    """The most common element — the assumed slab metal, absent an explicit
    slab/adsorbate split (there is no such metadata on the Scene/Atom IR
    today; this is the pragmatic stand-in, matching how a candidate is built
    here: the ``slab`` op seeds the metal, ``add_atom`` appends adsorbates)."""
    if not scene.atoms:
        return None
    return Counter(a.element for a in scene.atoms.values()).most_common(1)[0][0]


def _slab_adsorbate_indices(
    scene: Scene, atoms, labels: list[str]
) -> tuple[list[int], list[int]]:
    """(slab_indices, adsorbate_indices) — ``atoms.info['n_slab']`` wins if
    the caller already set it; otherwise the dominant-element heuristic.

    TODO: neither of the two current callers (the structure handler's
    put/edit, ``quest.compute.dispatch_autocatpath``) can set ``n_slab`` today —
    the Scene/Atom IR carries no slab-vs-adsorbate provenance (no op records
    "these N atoms came from the `slab` op"). Until that's added at the
    slab-op layer, a doped slab (a Cu/Ag dopant swapped in via
    ``set_element``) risks being miscounted as a floating adsorbate by the
    dominant-element fallback below. See OPEN-ITEMS.md."""
    n_slab = atoms.info.get("n_slab") if hasattr(atoms, "info") else None
    if isinstance(n_slab, int) and 0 <= n_slab <= len(labels):
        return list(range(n_slab)), list(range(n_slab, len(labels)))
    dominant = _dominant_element(scene)
    slab = [i for i, la in enumerate(labels) if scene.atoms[la].element == dominant]
    ads = [i for i, la in enumerate(labels) if scene.atoms[la].element != dominant]
    return slab, ads


def _vacuum_gaps(scaled: np.ndarray, axis: int) -> list[tuple[float, float]]:
    """``(gap_frac, start_frac)`` for every contiguous gap along ``axis``,
    PBC-wrapped (sorted fractional coords, including the wrap-around gap)."""
    coords = np.sort(np.asarray(scaled[:, axis], dtype=float) % 1.0)
    n = len(coords)
    if n == 0:
        return []
    gaps = []
    for k in range(n):
        start = float(coords[k])
        end = float(coords[(k + 1) % n]) + (1.0 if k == n - 1 else 0.0)
        gaps.append((end - start, start))
    return gaps


def _untethered(
    atoms, slab_idx: list[int], ads_idx: list[int]
) -> list[tuple[int, float]]:
    """``(index, distance)`` for every adsorbate atom not anchored to the slab.

    An atom is anchored when it lies within :data:`MAX_ADS_HEIGHT` of a slab
    atom or of an adsorbate atom already anchored, grown to a fixed point. A
    dopant adatom anchors whatever sits on it, and an upright molecule's top
    H is held through its own binding atom. The distance reported is to the
    nearest anchored atom."""
    anchored = list(slab_idx)
    pending = list(ads_idx)
    while pending:
        nearest = {
            i: float(np.min(atoms.get_distances(i, anchored, mic=True)))
            for i in pending
        }
        grown = [i for i in pending if nearest[i] <= MAX_ADS_HEIGHT]
        if not grown:
            return [(i, nearest[i]) for i in pending]
        anchored += grown
        pending = [i for i in pending if nearest[i] > MAX_ADS_HEIGHT]
    return []


def _clash_reasons(
    scene: Scene, atoms, labels: list[str], *, settled: bool
) -> list[PreflightReason]:
    """Every non-frozen pair closer than ``MIN_BOND`` — one reason per pair.

    Runs twice: on the PROPOSED geometry (``settled=False``) and on the
    settled one. The proposed pass is the one that gates: nothing persists
    the settled positions, so an overlap the settle can push apart still
    reaches the MLIP and the NEB as proposed. qu164903 st339059 is the case
    — a "subsurface" H 0.53 Å under a top-layer Pd settled clear, passed,
    and every reconstruction record on the pathway was then graded on a
    0.55 Å lattice scale.
    """
    from ase.neighborlist import neighbor_list

    reasons: list[PreflightReason] = []
    if len(labels) < 2:
        return reasons
    is_frozen = [scene.atoms[la].fixed == FIX_ALL for la in labels]
    when = "even after settling" if settled else "in the proposed geometry"
    i_idx, j_idx, d = neighbor_list("ijd", atoms, MIN_BOND)
    for i, j, dist in zip(i_idx, j_idx, d):
        if i >= j:
            continue  # dedupe the symmetric (i,j)/(j,i) pair
        if is_frozen[i] and is_frozen[j]:
            continue  # both part of the rigid pre-existing lattice
        la, lb = labels[i], labels[j]
        reasons.append(
            PreflightReason(
                code="clash",
                atom=la,
                element=scene.atoms[la].element,
                message=(
                    f"atom {la} ({scene.atoms[la].element}) and {lb} "
                    f"({scene.atoms[lb].element}) are {dist:.2f} Å "
                    f"apart — below the {MIN_BOND:.2f} Å clash floor "
                    f"{when}; separate them (add_atom_site names a real "
                    "site) or remove one."
                ),
            )
        )
    return reasons


def _buried_reasons(
    scene: Scene, atoms, labels: list[str]
) -> tuple[list[PreflightReason], list[PreflightReason]]:
    """Atoms jammed INSIDE a slab — under the top metal layer and closer
    to a slab atom than any real bond or interstitial sits (gr549760).

    Runs only on a true slab scene (:func:`ops._is_slab_scene`: ≥2 dense
    metal layers, in-plane periodic, the vacuum gap along the same axis
    the layers stack on — so a bulk cell, a molecule and a metal cluster
    in a periodic box are all out of scope). The slab set is geometric:
    the dense metal layers :func:`ops._metal_layers` reports. A candidate
    is any non-dominant-element atom, or a dominant-element atom outside
    every dense layer (a ``set_element`` substitution keeps the lattice
    site and stays slab; an adatom/interstitial does not). An unmarked
    candidate is flagged only when *jammed* — a deliberate interstitial
    at a proper hole distance (the β-PdH octahedral H is ~1.1× the radii
    sum) and an atom cleanly below the slab's underside both pass.

    The declared-intent path: an atom placed by ``add_atom`` carrying
    ``site: "subsurface"|"interstitial"`` (:data:`ops._SUBSURFACE_SITE_INTENT`,
    stamped on :attr:`Atom.site`) is *intended* below the surface — the
    buried verdict is waived and the atom is reported as a non-gating
    note instead, unless it is a hard overlap (inside
    :data:`SUBSURFACE_OVERLAP_FRACTION` of the radii sum — a coordinate
    mistake, not a site). Runs on the PROPOSED geometry, same as the
    clash pass — the settle is not what reaches the MLIP.
    """
    from ase.data import covalent_radii

    from .ops import _SUBSURFACE_SITE_INTENT, _is_slab_scene, _metal_layers

    if not _is_slab_scene(scene):
        return [], []
    layers = _metal_layers(scene)
    layer_members = {la for _z, members in layers for la in members}
    member_idx = [i for i, la in enumerate(labels) if la in layer_members]
    if not member_idx:
        return [], []
    dominant = _dominant_element(scene)
    z_top = layers[-1][0]
    numbers = atoms.get_atomic_numbers()
    radii = np.nan_to_num(covalent_radii[numbers], nan=1.5)
    positions = atoms.get_positions()
    reasons: list[PreflightReason] = []
    notes: list[PreflightReason] = []
    for i, la in enumerate(labels):
        if la in layer_members and scene.atoms[la].element == dominant:
            continue  # a lattice atom at its site
        depth = z_top - float(positions[i][2])
        if depth <= BURIED_DEPTH_TOL:
            continue
        others = [k for k in member_idx if k != i]
        dists = atoms.get_distances(i, others, mic=True)
        j = others[int(np.argmin(dists))]
        dist = float(dists.min())
        marked = scene.atoms[la].site in _SUBSURFACE_SITE_INTENT
        floor = (SUBSURFACE_OVERLAP_FRACTION if marked else BURIED_OVERLAP_FRACTION) * (
            radii[i] + radii[j]
        )
        if dist >= floor:
            if marked:
                notes.append(
                    PreflightReason(
                        code=scene.atoms[la].site or "subsurface",
                        atom=la,
                        element=scene.atoms[la].element,
                        message=(
                            f"atom {la} ({scene.atoms[la].element}) is a "
                            f"declared {scene.atoms[la].site!r} atom "
                            f"{depth:.2f} Å below the slab's top layer, "
                            f"{dist:.2f} Å from {labels[j]} — treated as "
                            "intended, not buried."
                        ),
                    )
                )
            continue
        lb = labels[j]
        if marked:
            message = (
                f"atom {la} ({scene.atoms[la].element}) is declared "
                f"{scene.atoms[la].site!r} but sits {dist:.2f} Å from {lb} "
                f"({scene.atoms[lb].element}) — under half the "
                "covalent-radii sum, a coordinate mistake rather than a "
                "subsurface/interstitial site; move it to a real hole."
            )
        else:
            message = (
                f"atom {la} ({scene.atoms[la].element}) sits {depth:.2f} Å "
                f"below the slab's top layer, {dist:.2f} Å from {lb} "
                f"({scene.atoms[lb].element}) — inside the metal, not "
                "adsorbed on it; place it above the surface with "
                "add_atom_site on a named site (top|bridge|hollow|fcc|hcp), "
                "or declare a deliberate below-surface placement with the "
                "add_atom 'site' marker (subsurface|interstitial)."
            )
        reasons.append(
            PreflightReason(
                code="buried",
                atom=la,
                element=scene.atoms[la].element,
                message=message,
            )
        )
    return reasons, notes


def _bulk_porosity(
    scene: Scene, atoms, labels: list[str], cell: np.ndarray
) -> list[PreflightReason]:
    """Refuse a fully periodic cell that is mostly empty space (gas in a box).

    Compares the summed covalent-sphere volume of all atoms to the cell volume,
    so a multi-element crystal is not measured against one element's fcc."""
    from ase.data import atomic_numbers, covalent_radii

    volume = abs(float(np.linalg.det(cell)))
    if volume < 1e-9:
        return []
    sphere_volume = 0.0
    for la in labels:
        el = scene.atoms[la].element
        z = atomic_numbers.get(el)
        if z is not None and 0 <= z < len(covalent_radii) and covalent_radii[z] > 0:
            r = float(covalent_radii[z])
        else:
            r = elements.covalent_radius(el)
        sphere_volume += (4.0 / 3.0) * np.pi * r**3
    packing = sphere_volume / volume
    if packing >= MIN_BULK_PACKING:
        return []
    return [
        PreflightReason(
            code="porous",
            message=(
                f"periodic cell is ~{(1.0 - packing) * 100:.0f}% empty space "
                "(atomic spheres fill "
                f"{packing * 100:.1f}% of it) — not a bulk crystal; shrink "
                "the cell or add the missing atoms."
            ),
        )
    ]


def _geometry_checks(scene: Scene, atoms, labels: list[str]) -> list[PreflightReason]:
    reasons: list[PreflightReason] = []
    n = len(labels)
    if n == 0:
        return reasons

    from ase.data import atomic_numbers, covalent_radii

    # -- clash: any non-frozen-frozen pair still sub-``MIN_BOND`` apart -----
    reasons.extend(_clash_reasons(scene, atoms, labels, settled=True))

    # A non-periodic structure (molecule, cluster, nanobud) has no slab, no
    # surface normal and no periodic image: the slab/adsorbate split, vacuum
    # and density checks below don't apply (gr496330). Clash (above) does.
    if not any(scene.cell.pbc):
        return reasons

    # -- bulk: a 3D-periodic cell that is NOT a slab scene is a bulk crystal
    # (gr736332). It has no surface normal, so the vacuum-headroom, ceiling,
    # internal-void and slab-density checks below don't apply — and its
    # minority-element sites are lattice atoms, not adsorbates, so this must
    # classify before the detached check. Slab-ness is
    # :func:`ops._is_slab_scene`'s call (≥2 dense metal layers + an atom-free
    # span along the stack axis only), NOT vacuum adequacy: the ``slab`` op
    # stamps pbc all-true, so a fully periodic slab with a 4-6 Å gap is still
    # a slab and must still fail ``no_vacuum`` below, not be excused as bulk.
    if all(scene.cell.pbc):
        from .ops import _is_slab_scene

        if not _is_slab_scene(scene):
            reasons.extend(
                _bulk_porosity(scene, atoms, labels, np.asarray(atoms.get_cell()))
            )
            return reasons

    # -- detached: an adsorbate atom too far from the slab and from every
    # adsorbate atom already anchored to it (gr544002: an O or CH4 sitting
    # on a dopant ADATOM is held by the adatom, not by a host atom 4-5 Å
    # below it, so tethering is transitive) ------------------------------
    slab_idx, ads_idx = _slab_adsorbate_indices(scene, atoms, labels)
    if slab_idx and ads_idx:
        for i, min_d in _untethered(atoms, slab_idx, ads_idx):
            la = labels[i]
            reasons.append(
                PreflightReason(
                    code="detached",
                    atom=la,
                    element=scene.atoms[la].element,
                    message=(
                        f"atom {la} ({scene.atoms[la].element}) floats "
                        f"{min_d:.1f} Å from the slab and from every atom "
                        "anchored to it — not bonded to the surface; lower "
                        "it toward a hollow/bridge site (anchor it on an "
                        "adatom's label to bind it there) or remove it."
                    ),
                )
            )

    # -- surface-normal axis: the one with the largest vacuum gap -----------
    scaled = atoms.get_scaled_positions(wrap=True)
    cell = np.asarray(atoms.get_cell())
    candidates = []
    for axis in range(3):
        height = float(np.linalg.norm(cell[axis]))
        if height < 1e-9:
            continue
        gaps = _vacuum_gaps(scaled, axis)
        if not gaps:
            continue
        top_gap_frac = max(g[0] for g in gaps)
        candidates.append((top_gap_frac * height, axis, gaps, height))
    if not candidates:
        return reasons
    _, axis, gaps, height = max(candidates, key=lambda c: c[0])
    top_idx = int(np.argmax([g[0] for g in gaps]))
    top_gap_frac, _top_start_frac = gaps[top_idx]
    top_gap_a = top_gap_frac * height

    # -- no_vacuum: the largest gap (the slab's headroom) isn't tall enough -
    if top_gap_a < MIN_VACUUM:
        reasons.append(
            PreflightReason(
                code="no_vacuum",
                message=(
                    f"the slab's vacuum gap along its surface normal is only "
                    f"{top_gap_a:.1f} Å (need ≥ {MIN_VACUUM:.0f} "
                    "Å) — it reaches too close to its own periodic "
                    "image; enlarge the cell's vacuum padding before adding "
                    "more."
                ),
            )
        )

    # -- ceiling: an atom dangling in the top vacuum band --------------------
    for i, la in enumerate(labels):
        frac_ax = float(scaled[i, axis])
        dist_to_top_a = (1.0 - frac_ax) * height
        if frac_ax > 1.0 - CEILING_FRAC or dist_to_top_a < MIN_VACUUM_TOP:
            reasons.append(
                PreflightReason(
                    code="ceiling",
                    atom=la,
                    element=scene.atoms[la].element,
                    message=(
                        f"atom {la} ({scene.atoms[la].element}) is dangling "
                        f"into the vacuum, {dist_to_top_a:.1f} Å from the "
                        "top of the cell — move it down onto the surface."
                    ),
                )
            )

    # -- internal_void: any OTHER gap as tall as the (expected) top vacuum --
    for k, (gap_frac, _start_frac) in enumerate(gaps):
        if k == top_idx:
            continue
        if gap_frac >= INTERNAL_VOID_FRAC:
            z_height = gap_frac * height
            reasons.append(
                PreflightReason(
                    code="internal_void",
                    message=(
                        f"an internal void {z_height:.1f} Å tall sits "
                        "inside the structure (not the surface vacuum band) "
                        "— close the gap or remove the floating layer."
                    ),
                )
            )

    # -- porous: settled density vs. a close-packing estimate ---------------
    dominant = _dominant_element(scene)
    if dominant is not None:
        occupied_frac = 1.0 - top_gap_frac
        occupied_z_a = occupied_frac * height
        other_axes = [a for a in range(3) if a != axis]
        lateral_area = float(
            np.linalg.norm(np.cross(cell[other_axes[0]], cell[other_axes[1]]))
        )
        if occupied_z_a > 1e-6 and lateral_area > 1e-6:
            occupied_volume = lateral_area * occupied_z_a
            density = n / occupied_volume
            z = atomic_numbers.get(dominant)
            if z is not None and 0 <= z < len(covalent_radii) and covalent_radii[z] > 0:
                r = float(covalent_radii[z])
            else:
                r = elements.covalent_radius(dominant)
            ideal_density = FCC_PACKING_FRACTION / ((4.0 / 3.0) * np.pi * r**3)
            density_frac = density / ideal_density if ideal_density > 0 else 1.0
            if density_frac < MIN_DENSITY_FRAC:
                pct_void = max(0.0, (1.0 - density_frac) * 100.0)
                reasons.append(
                    PreflightReason(
                        code="porous",
                        element=dominant,
                        message=(
                            f"structure is ~{pct_void:.0f}% void — not a solid "
                            f"slab (density is {density_frac * 100:.0f}% of "
                            f"bulk {dominant}); pack the atoms closer or "
                            "shrink the cell footprint."
                        ),
                    )
                )

    return reasons
