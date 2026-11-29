"""The in-memory working object — a cell filled with atoms + a bond graph.

The structure atomistic IR evaluation model: a design is *kilobytes*, so it is hydrated once
into this small object and **all probes run against it in memory** — PG is the
system-of-record, never the per-probe compute path. The Scene is the
``(ref, version)`` working object; the store layer (increment 2) loads/saves it
from the ``struct_*`` tables.

Atoms carry *intent + current position* (the declared layer), including a
declared formal/net ``charge`` (gr285775 — quaternary N+, a carboxylate O-);
per-atom DERIVED values (force/partial charge from a compute run) are
run-scoped and live elsewhere (§12) — a different thing from the declared
``Atom.charge`` here. Bonds are the editable graph (order + provenance +
periodic image), not a DFT input (§8.1).

Unit enclave (package docstring): Å-native. ``Atom.frac`` is fractional
(unitless); ``Measure.reach``/``goal`` values and any Cartesian length this
module touches are Å — dataclass fields are not ``_A``-suffixed, per the
enclave rule (class docstrings/inline comments declare the unit instead).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .cell import Cell, ImageOffset

# fixed-axis bitmask
FIX_X, FIX_Y, FIX_Z = 1, 2, 4
FIX_ALL = FIX_X | FIX_Y | FIX_Z

_LABEL_RE = re.compile(r"^a([A-Z][a-z]?)(\d+)$")


@dataclass
class Atom:
    """One atom: a design-scoped label + element + fractional position + intent."""

    label: str  # 'aPd123' — unique within the design
    element: str
    frac: np.ndarray  # (3,) fractional
    fixed: int = 0  # bitmask: FIX_X|FIX_Y|FIX_Z
    magmom: float | None = None
    oxidation: int | None = None
    #: Declared formal/net charge (intent, gr285775) — e.g. a quaternary
    #: ammonium N+ (charge=1) or a carboxylate O- (charge=-1). Feeds
    #: validate.py's charge-aware valence budget. Distinct from a run-scoped
    #: DERIVED partial charge (a DFT/ML output, not stored on the Scene).
    charge: int = 0
    hybridization: str | None = None  # declared intent only
    #: Construction-trace provenance (structure workspaces): the run-local
    #: id of the trace frame that made this atom — the index into the run's
    #: stored ``trace.json`` frames. ``None`` for hand-authored and
    #: generator-built atoms. Persisted on ``struct_atoms.maker`` so it
    #: rides relax versions like ``label`` does.
    maker: int | None = None
    #: Declared below-surface intent (gr549760): ``"subsurface"`` or
    #: ``"interstitial"`` when the atom was placed by ``add_atom``'s
    #: ``site`` marker — preflight reads it to treat a deliberate
    #: below-top-layer atom as intended rather than buried. Persisted
    #: off-row as a label→intent map on ``refs.meta`` (``struct_atoms``
    #: has no intent column); ``structure_load`` re-applies it.
    site: str | None = None


@dataclass
class Bond:
    """A graph edge. Pairwise by default; ``image`` crosses a wall (§4.1)."""

    i: str
    j: str
    order: float = 1.0
    kind: str = "pairwise"  # pairwise | aromatic | eta-n | 3c2e
    provenance: str = "declared"  # declared | inferred | dft
    image: ImageOffset = (0, 0, 0)
    #: Construction-trace provenance — same contract as ``Atom.maker``.
    maker: int | None = None


@dataclass
class Measure:
    """A persisted eye or measure, re-evaluated on read.

    Two shapes over one row (``struct_measures``), discriminated by ``kind``:

    * ``kind='eye'`` — a **named embodiment** (``@active_site``): ``name`` +
      an ``operands`` support set of atom labels + an optional ``reach`` Å, with
      a ``for_`` purpose. The "you are here / this is the reactive site" handle.
    * ``kind`` in ``{distance, angle, coordination, bond_length}`` — a **measure**
      over ``operands`` (atom labels) with an optional graded ``goal`` +
      ``direction`` (min|max|target) + ``strength`` (hard|soft|gauge).
    * ``kind='ray'`` — an **observation ray** (structure-workspaces 2r):
      ``name`` + a ``spec`` definition (``origin``/``direction``/``length``
      Å, ``fields``, ``step``, ``reach``), no operands — events are
      recomputed on every read (:mod:`precis.structure.rayview`), never
      stored. The ``st<id>~ray:<name>`` handle.
    * ``kind='min_distance'`` — an **identity-free** measure: a single labeled
      anchor in ``operands`` to the nearest atom of ``element`` (the target
      side names no atom, so it needs no cross-state identity guarantee).
      Ad-hoc, evaluator-only (§ pathway-measure reuse layer) — never built by
      the ``measure`` op / ``struct_measures`` persistence path.

    Anchors are held as **atom labels** (stable, never-recycled — §12), never
    row ids, so a marker survives the retire-and-reinsert of an edit.
    """

    kind: str
    operands: list[str] = field(default_factory=list)  # atom labels
    name: str | None = None  # eye name (@active_site)
    reach: float | None = None  # eye embodiment reach (Å)
    direction: str | None = None  # min | max | target
    goal: dict[str, float] | None = None  # e.g. {'target': 2.4, 'tol': 0.1}
    strength: str = "gauge"  # hard | soft | gauge
    for_: str | None = None  # purpose / reason ("for")
    element: str | None = None  # min_distance target element (e.g. 'Pd')
    spec: dict[str, Any] | None = None  # kind='ray' definition (Å)


@dataclass
class Scene:
    """A cell + atoms (by label) + bonds. The hydrated, in-memory design."""

    cell: Cell
    atoms: dict[str, Atom] = field(default_factory=dict)
    bonds: list[Bond] = field(default_factory=list)
    #: Persisted eyes + measures, re-evaluated on read.
    measures: list[Measure] = field(default_factory=list)
    #: Per-element never-recycled high-water mark, seeded from the store on load
    #: so a label survives a vacancy (no-recycle). The store
    #: persists it on ``refs.meta`` (the dedicated counter table is a forward
    #: optimisation).
    label_hi: dict[str, int] = field(default_factory=dict)
    #: Atom numbers in allocation order, including retired aliases. Keep the
    #: old graph keys as aliases for recipes and run evidence written before
    #: numeric addressing. A display label is computed from the live atom.
    atom_numbers: dict[str, int] = field(default_factory=dict)

    def number_atoms(self, labels: Iterable[str] | None = None) -> None:
        """Reserve sequential numbers in creation order, including on legacy load."""
        next_number = max(self.atom_numbers.values(), default=0) + 1
        for label in self.atoms if labels is None else labels:
            if label not in self.atom_numbers:
                self.atom_numbers[label] = next_number
                next_number += 1

    def atom_name(self, label: str) -> str:
        """Derive a display name from the live element and reserved number."""
        return f"{self.atoms[label].element}{self.atom_numbers[label]}"

    def resolve_atom(self, selector: str) -> str:
        """Resolve a number or current display name to the graph's atom key."""
        selector = selector.rsplit("#", 1)[-1]
        if selector in self.atoms:
            return selector
        for label, atom in self.atoms.items():
            number = self.atom_numbers.get(label)
            if number is not None and selector in (
                str(number),
                f"{atom.element}{number}",
            ):
                return label
        return selector

    # -- composition / labels ------------------------------------------------

    def composition(self) -> dict[str, int]:
        """Element → count over the live atoms."""
        out: dict[str, int] = {}
        for atom in self.atoms.values():
            out[atom.element] = out.get(atom.element, 0) + 1
        return out

    def next_label(self, element: str) -> str:
        """Mint the next never-recycled label for ``element`` (``aPd124``).

        The high-water mark is the max of the live atoms *and* the persisted
        ``label_hi`` seed, so a label is never reissued after a vacancy.
        """
        hi = self.label_hi.get(element, 0)
        for label in self.atoms:
            m = _LABEL_RE.match(label)
            if m and m.group(1) == element:
                hi = max(hi, int(m.group(2)))
        while f"a{element}{hi + 1}" in self.atom_numbers:
            hi += 1
        return f"a{element}{hi + 1}"

    # -- geometry ------------------------------------------------------------

    def neighbors(
        self, label: str, radius: float
    ) -> list[tuple[str, ImageOffset, float]]:
        """Atoms within ``radius`` Å of ``label`` (MIC), nearest first.

        O(N) over the design's atoms — the small-in-memory regime (§12); a
        cell-list is the optimisation when cells get big.
        """
        from . import _pair_kernel

        if label not in self.atoms:
            raise KeyError(label)

        labels, frac, lat, pbc = _pair_kernel.pack_scene(self)
        dists, imgs = _pair_kernel.row_mic(frac, labels.index(label), lat, pbc)
        out: list[tuple[str, ImageOffset, float]] = []
        for k, other in enumerate(self.atoms.values()):
            dist = float(dists[k])
            if other.label == label and dist < 1e-9:
                continue  # skip self (true self-image bonds are declared, not auto)
            if dist <= radius:
                g = imgs[k]
                out.append((other.label, (int(g[0]), int(g[1]), int(g[2])), dist))
        out.sort(key=lambda t: t[2])
        return out

    def bonds_of(self, label: str) -> list[Bond]:
        """Every bond (pairwise or N-ary endpoint) touching ``label``."""
        return [b for b in self.bonds if label in (b.i, b.j)]
