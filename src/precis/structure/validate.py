"""The validator gate — cheap rules run before any compute.

A microsecond pre-commit check that catches the LLM's physically-impossible
proposals before a relax spends time on them: sub-covalent atomic overlap,
over-coordination, an implausibly-long declared bond, and declared bond
orders an element can't support (single-bond and per-atom summed budget).
Each finding names
the rule, the offending value, and a ``suggested_fix`` in the op vocabulary
(considerata §22-B). This is the DRC-lite read run as a *gate*; it is also the
hard-reject step ahead of a cloud relax dispatch (gripe 51393) — a design with
any finding here never reaches the GPU node. The advisory (never-gating) warn
tier — hybridization/VSEPR/ring strain — is :mod:`vsepr`, not this module.

Unit enclave (package docstring): Å-native; overlap/bond-length thresholds
here are Å (derived from :mod:`elements`'s covalent radii), never SI.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass

from . import elements, probe
from .scene import Scene

#: Hard-sphere floor: atoms closer than this fraction of the covalent-radii sum
#: are treated as overlapping (unphysical).
OVERLAP_FRACTION = 0.6

#: Gross-overlap band, as a fraction of the covalent-radii sum (gr524426):
#: below half the sum the pair is not a strained bond but a coordinate
#: mistake. A hand-typed fractional z lands well inside the hard-sphere
#: floor — the incident: O at 0.746 Å from Cu, 0.63× of the 1.188 Å floor
#: (= 0.38× of the 1.98 Å radii sum; the floor is OVERLAP_FRACTION × the
#: sum, so this 0.5× band reaches 0.5/0.6 ≈ 0.83× of the floor). The fix
#: hint names the site-anchor ops for this band instead of the generic
#: displace advice.
GROSS_OVERLAP_FRACTION = 0.5

#: Declared-bond length ceiling: a bond longer than this multiple of the
#: element-pair covalent-radii sum is implausible as an order-1 bond. Looser
#: than :func:`elements.bond_cutoff`'s 1.2× auto-detection slack (which only
#: has to catch a *stretched* bond, not reject one outright) — 1.3× leaves
#: room for a legitimately elongated bond mid-pathway (a dissociating
#: transition state) while still catching the LLM's actual mistakes: wrong
#: atom, wrong periodic image, a fractional-coordinate typo.
BOND_LENGTH_FACTOR = 1.3

#: Per-atom valence-budget tolerance (gripe 279306): declared bond orders
#: round-trip through the ``real`` (float32) ``struct_bonds.bond_order``
#: storage column, so an exact fractional order like the Pauling estimate
#: 4/3 comes back as ``1.3333334...`` (float32's nearest representable
#: value), not float64's ``1.3333333333333333`` — three of those sum to
#: ``4.0000001192...``, a ``~1.19e-7`` excess over an atom's max valence of
#: 4 (measured: ``3 * float(np.float32(4/3)) - 4.0``). Without this slack,
#: a legitimately exact-valence all-sp² network (every generated fullerene/
#: nanotube atom) false-flags on nothing but storage round-off.
#: ``1e-5`` keeps ~100x headroom over that measured excess while staying
#: tight enough that a genuine (if small) overage still flags — a genuine
#: over-valence bond (e.g. 3 × 1.5 = 4.5) flags outright either way.
VALENCE_BUDGET_EPSILON = 1e-5


def overlap_floor(a: str, b: str) -> float:
    """Hard-sphere floor (Å) for an element pair: ``OVERLAP_FRACTION`` times
    the covalent-radii sum. Unknown elements use ``elements.DEFAULT_RADIUS``."""
    return OVERLAP_FRACTION * (
        elements.covalent_radius(a) + elements.covalent_radius(b)
    )


@dataclass
class ValidationIssue:
    """One validator finding."""

    rule: str
    atoms: list[str]
    measured: float
    expected: float
    suggested_fix: str
    #: 'error' (this module's hard-reject gate) or 'warn' (:mod:`vsepr`'s
    #: advisory tier). Defaults to 'error' so every existing construction
    #: here stays valid without naming it.
    severity: str = "error"


def display_atoms(scene: Scene, atoms: Iterable[str]) -> list[str]:
    """Display names for a finding's atom keys — the stored key when the
    atom no longer resolves (a retired atom's number stays reserved, but
    its element is gone with it)."""
    return [scene.atom_name(la) if la in scene.atoms else la for la in atoms]


def display_fix(scene: Scene, atoms: Iterable[str], text: str) -> str:
    """``text`` with each atom key of ``atoms`` swapped for its display
    name — the ``suggested_fix`` render for the live scene."""
    names = {la: scene.atom_name(la) for la in atoms if la in scene.atoms}
    if not names:
        return text
    keys = "|".join(map(re.escape, sorted(names, key=len, reverse=True)))
    return re.sub(rf"(?<!\w)(?:{keys})(?!\w)", lambda m: names[m[0]], text)


def validate(scene: Scene) -> list[ValidationIssue]:
    """Return all gate findings (empty = clean). Pure read over the Scene."""
    findings: list[ValidationIssue] = []
    labels = list(scene.atoms)

    # 1. atomic overlap (sub-covalent distance)
    from . import _pair_kernel

    _labels, frac, lat, pbc = _pair_kernel.pack_scene(scene)
    radii = _pair_kernel.radii_of(scene, _labels)
    oi, oj, od, _oimg = _pair_kernel.pairs_within(
        frac, lat, pbc, radii, OVERLAP_FRACTION, False
    )
    for ai, bj, dist in zip(oi.tolist(), oj.tolist(), od.tolist(), strict=True):
        a = scene.atoms[labels[ai]]
        b = scene.atoms[labels[bj]]
        radii_sum = elements.covalent_radius(a.element) + elements.covalent_radius(
            b.element
        )
        floor = overlap_floor(a.element, b.element)
        if dist < GROSS_OVERLAP_FRACTION * radii_sum:
            # Gross band (gr524426): closer than half the covalent-radii sum,
            # this is a guessed position, not a strained bond — point at the
            # site-anchor ops. A dopant belongs ON an existing site via
            # substitution, never added on top of another atom.
            fix = (
                f"{a.label}/{b.label} are {dist:.2f} Å apart — under half the "
                f"{radii_sum:.2f} Å covalent-radii sum (the {floor:.2f} Å "
                "hard-sphere floor is 0.6× that) — so one was likely placed "
                "at a guessed position. Place it with add_atom_site on a "
                "named site ({'type': 'top'|'bridge'|'fcc'|'hcp'} — with no "
                "'anchors' precis picks a free one; 'near': <label> puts it "
                "beside that atom) instead of hand-typed fractional "
                "coordinates; a dopant substitutes for an existing atom "
                "({'op': 'set_element', 'element': <el>, 'site': {'type': "
                "'top'}} or 'atom': <label>), it is not added on top of one."
            )
        else:
            fix = (
                f"{a.label}/{b.label} are {dist:.2f} Å apart, below the "
                f"{floor:.2f} Å hard-sphere floor — displace one, or check "
                f"the fractional coordinates (a 0.05 vs 0.5 typo?)."
            )
        findings.append(
            ValidationIssue(
                rule="atom_overlap",
                atoms=[a.label, b.label],
                measured=round(dist, 3),
                expected=round(floor, 3),
                suggested_fix=fix,
            )
        )

    # 2. over-coordination (covalent valence exceeded). Uses
    # ``covalent_coordination``, not the raw ``coordination`` count: a metal
    # neighbour doesn't consume covalent valence, so an adsorbate sitting in
    # a hollow/bridge site — within bond cutoff of 3-4 slab metal atoms, the
    # chemically preferred geometry — must not trip this. The rule still
    # fires on genuine over-valence between covalent elements. The budget is
    # charge-aware (gr285775): a declared N+ gets N+'s own budget (4), not
    # neutral N's — no more "passes only by numeric coincidence".
    cov_cn = probe.covalent_coordination_all(scene)
    for label, atom in scene.atoms.items():
        mv, _known = elements.effective_valence(atom.element, atom.charge)
        if mv is None:
            continue  # metals are not valence-bounded
        cn = cov_cn[label]
        if cn > mv:
            charge_note = "" if atom.charge == 0 else f", charge {atom.charge:+d}"
            findings.append(
                ValidationIssue(
                    rule="over_valence",
                    atoms=[label],
                    measured=cn,
                    expected=mv,
                    suggested_fix=(
                        f"{label} ({atom.element}{charge_note}) has {cn} neighbours "
                        f"but max valence is {mv} — remove a bond or a neighbour; if the "
                        "extras are non-bonded atoms pressed into contact "
                        "(interpenetrating parts), relax fidelity='geo' pulls "
                        "them apart (fidelity='clean' cannot)."
                    ),
                )
            )

    # 3. implausibly-long declared bond (MIC, same distance path as #1).
    # ``inferred``/auto-detected bonds can't fail this — they're only ever
    # emitted within the (looser) detection cutoff — so this only fires on a
    # bond the LLM actually declared via ``add_bond``.
    for bond in scene.bonds:
        if bond.provenance != "declared":
            continue
        if bond.i not in scene.atoms or bond.j not in scene.atoms:
            continue
        a, c = scene.atoms[bond.i], scene.atoms[bond.j]
        dist, _ = scene.cell.mic(a.frac, c.frac)
        expected = elements.covalent_radius(a.element) + elements.covalent_radius(
            c.element
        )
        ceiling = expected * BOND_LENGTH_FACTOR
        if dist > ceiling:
            findings.append(
                ValidationIssue(
                    rule="bond_too_long",
                    atoms=[a.label, c.label],
                    measured=round(dist, 3),
                    expected=round(ceiling, 3),
                    suggested_fix=(
                        f"bond {a.label}-{c.label}: length {dist:.2f} Å is "
                        f"{dist / expected:.1f}× the expected {a.element}-{c.element} "
                        f"covalent range (~{expected:.2f} Å) — impossible as declared; "
                        "move the atoms closer, fix the periodic image, or remove the bond."
                    ),
                )
            )

    # 4. declared bond order the atom's element can't support (cheap check —
    # order vs. nominal max valence only; a real hybridization/aromaticity
    # model is a later increment).
    for bond in scene.bonds:
        if bond.provenance != "declared":
            continue
        # One finding per bond, even when *both* endpoints' elements can't
        # support the declared order — report the first offender and stop.
        for label in (bond.i, bond.j):
            bond_atom = scene.atoms.get(label)
            if bond_atom is None:
                continue
            mv = elements.max_valence(bond_atom.element)
            if mv is not None and bond.order > mv:
                findings.append(
                    ValidationIssue(
                        rule="bond_order_exceeds_valence",
                        atoms=[bond.i, bond.j],
                        measured=bond.order,
                        expected=mv,
                        suggested_fix=(
                            f"bond {bond.i}-{bond.j} declares order {bond.order:g}, but "
                            f"{label} ({bond_atom.element}) has max valence {mv} — "
                            "lower the bond order or check the element."
                        ),
                    )
                )
                break

    # 5. per-atom valence budget: the SUM of an atom's declared bond orders
    # exceeds its element's max valence even though no single bond does
    # (that case is #4's). Declared-only keeps it conservative — inferred
    # bonds carry a nominal order-1 the detector guessed, and counting them
    # would false-flag a crowded-but-legal geometry #2 already polices.
    # Fractional (aromatic) orders sum honestly: benzene C = 1.5+1.5+1 = 4.
    budgets: dict[str, float] = {}
    for bond in scene.bonds:
        if bond.provenance != "declared":
            continue
        for label in (bond.i, bond.j):
            if label in scene.atoms:
                budgets[label] = budgets.get(label, 0.0) + bond.order
    for label, total in budgets.items():
        atom = scene.atoms[label]
        # charge-aware (gr285775) — same effective_valence lookup as rule 2.
        mv, _known = elements.effective_valence(atom.element, atom.charge)
        if mv is None or total <= mv + VALENCE_BUDGET_EPSILON:
            continue
        incident = [
            b for b in scene.bonds if b.provenance == "declared" and label in (b.i, b.j)
        ]
        if any(b.order > mv for b in incident):
            continue  # each offending bond is already a #4 finding
        partners = ", ".join(
            f"{b.j if b.i == label else b.i}({b.order:g})" for b in incident
        )
        charge_note = "" if atom.charge == 0 else f", charge {atom.charge:+d}"
        findings.append(
            ValidationIssue(
                rule="valence_budget_exceeded",
                atoms=[label],
                measured=total,
                expected=mv,
                suggested_fix=(
                    f"{label} ({atom.element}{charge_note}) carries declared "
                    f"bonds totalling order {total:g} [{partners}], but max "
                    f"valence is {mv} — lower an order or remove a bond."
                ),
            )
        )
    return findings


#: Bump when ``validate``'s rules or :mod:`vsepr`'s advisory tier change
#: such that a memoised result could differ from a fresh run — the same
#: roll-forward contract as ``cache.RELAX_CODE_VERSION``.
VALIDATE_CODE_VERSION = "2"

#: ``findings_cached`` LRU bound — far beyond any realistic working set of
#: distinct structures one process re-renders.
_FINDINGS_CACHE_MAX = 512

_findings_cache: OrderedDict[str, tuple[ValidationIssue, ...]] = OrderedDict()

#: Float rounding for the content hash — same tolerance as
#: ``cache.structure_sha`` (below any physical displacement, absorbs float
#: jitter).
_HASH_NDIGITS = 6


def scene_content_hash(scene: Scene) -> str:
    """Full-content hash of ``scene`` for :func:`findings_cached`.

    Unlike ``cache.structure_sha`` (a relax-input address that deliberately
    excludes labels and bonds), this covers everything the validator reads:
    atom labels, elements, fractional positions and the declared-intent
    fields (fixed mask, charge, hybridization), every bond's endpoints and
    order/kind/image/provenance, and the cell. Two scenes that differ only
    in ways the validator ignores hash alike; any findings-relevant change
    re-keys.
    """
    payload = {
        "lattice": [
            [round(float(x), _HASH_NDIGITS) for x in row] for row in scene.cell.lattice
        ],
        "pbc": [bool(p) for p in scene.cell.pbc],
        "atoms": [
            [
                atom.label,
                atom.element,
                [round(float(x), _HASH_NDIGITS) for x in atom.frac],
                int(atom.fixed),
                atom.magmom,
                atom.oxidation,
                atom.charge,
                atom.hybridization,
            ]
            for atom in scene.atoms.values()
        ],
        "bonds": sorted(
            [
                bond.i,
                bond.j,
                round(float(bond.order), _HASH_NDIGITS),
                bond.kind,
                list(bond.image),
                bond.provenance,
            ]
            for bond in scene.bonds
        ),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def findings_cached(scene: Scene) -> list[ValidationIssue]:
    """``validate(scene) + vsepr.advisories(scene)`` — the same list
    ``view='validate'`` renders — memoised on :func:`scene_content_hash` so
    a repeat reader (an se design view, the web validate panel) does not
    re-run the pair kernel over an unchanged structure."""
    key = f"{VALIDATE_CODE_VERSION}:{scene_content_hash(scene)}"
    hit = _findings_cache.get(key)
    if hit is not None:
        _findings_cache.move_to_end(key)
        return list(hit)
    from . import vsepr  # lazy: vsepr imports this module for ValidationIssue

    findings = tuple(validate(scene) + vsepr.advisories(scene))
    _findings_cache[key] = findings
    _findings_cache.move_to_end(key)
    while len(_findings_cache) > _FINDINGS_CACHE_MAX:
        _findings_cache.popitem(last=False)
    return list(findings)
