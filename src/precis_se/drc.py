"""Graph-tier design DRC over a loaded :class:`~precis_se.ops.SeTree` —
the pre-geometry checks (se-kind.md L4 "Design DRC, graph tier") backing
``view='drc'``, plus the two L2→L4 evaluations that need only envelopes:
tolerance **stack-up** (:mod:`precis_se.measures`) and the
**declared-vs-derived DOF probe** (renting
:func:`precis.cad.relate.translational_dof` as-is).

Like :mod:`precis_se.validate` this is a read-time re-check over stored
data, never the op-time gate restated — a pre-slice-3 free-form joint, a
hand-corrected row, or a relation whose source got removed must surface
as a *finding*, never a crash. And per suggestive-by-contract, absence
stays warn-tier at most; **error** is reserved for declarations that are
structurally unintelligible or self-contradictory (unknown kinematic
class, rigid-vs-moving contradiction, unresolvable/cyclic relation,
measure on a missing block).

The DOF probe is deliberately modest (spec: "the rotational probe is its
missing twin … may slip a slice" — it did): only ``revolute`` (axis travel
expected *bounded* — a pin that can slide out of its bore axially is a
finding) and ``prismatic``/``cylindrical``/``screw`` (axis travel expected
*free* — a slide blocked at zero travel is a finding, and one unbounded in
*both* directions has no end stop, the same slides-off physics), and only
when the declared axis aligns with a principal axis (±x/y/z —
``translational_dof`` probes exactly those; an off-principal axis is
reported as skipped, honestly, rather than approximated). Advisory
warn-tier throughout: envelope geometry legitimately understates a joint
(circlips, shoulders and threads live at L3).

The **atomic mode** (docs/backlog/nm-se-merge.md) adds two rules in the
same posture — the L2 threading graph re-checked over stored data
(``dangling_threading`` error, ``threaded_without_envelope`` warn) — plus
the mode↔binding coupling in :func:`_mode_binding_findings`.

The **nucleic-acid domain** (:mod:`precis_se.chain`) adds its nine
pure ``chain_*`` rules the same way ``fasten`` does — computed by
:func:`precis_se.chain.drc.findings`, folded into the one findings list
here, detailed in that module's docstring.

**Declared-but-unchecked measurands** (``measurand_unchecked``, warn):
a measure naming a taxon measurand that no computer in
:data:`precis_se.properties.COMPUTERS` evaluates — every non-geometric
measurand until the region property layer's slice B lands its first.

**Region datums** (warn, store-free): ``datum_unresolved`` — a measure's
datum resolves to an error (missing block/face, patch centre off its
face, no envelope; a ``sites:``/``atoms:`` selector on an existing block is
declared intent and exempt), subject ``<block>.<measure>``;
``patch_exceeds_face`` — a ``patch:`` rectangle reaching past its face
(usually a units slip). The pin rule ``region_pin_stale`` is store-aware and
lives in the handler (:func:`precis_se.handler._region_pin_findings`).

**Flow chambers** (warn, store-free): ``flow_port_on_envelope`` — a cad-bound
block whose ``flow:`` pocket puts a ``patch:`` port on the block's own
envelope. That solve runs on the envelope, not the bound design, so the
design's floor topography plays no part; ``rect:`` ports solve on the design.

**Connect geometric plausibility** (:mod:`precis_se.geometry_plausibility`,
gr337040 + gr338426) closes the gap the DOF probe and the mechanism-demand
checks (§3/3b above) both leave open: neither ever looks at whether the
two envelopes are SHAPED the way a declared connect claims — a connect
between geometrically disjoint envelopes (``connect_envelope_disjoint``,
the undeclared-interpenetration check's mirror) and mechanism/kinematic-
class implied geometry (``press``/``snap`` demand interference, ``captive``
demands containment, ``bearing``/``revolute``/``cylindrical`` demand
coaxial + radially-nested envelope axes, the ``screw`` class demands
overlap along its axis) were both silently unchecked before. Warn tier
throughout, same posture as the DOF probe.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from precis.cad import bulk as cad_bulk
from precis.cad import relate as cad_relate
from precis.cad.graph import Design as CadDesign
from precis.utils.units import format_quantity
from precis_se import datums as se_datums
from precis_se import fasten as se_fasten
from precis_se import geometry_plausibility as se_geometry
from precis_se import joints as se_joints
from precis_se import modes as se_modes
from precis_se import stability as se_stability
from precis_se.chain import drc as se_chain_drc
from precis_se.measures import (
    MeasureError,
    StackupResult,
    declared_band,
    is_geometric,
    measurand_name,
    stackup,
)
from precis_se.ops import (
    SeBlock,
    SeTree,
    effective_envelope,
    template_names,
)
from precis_se.properties import COMPUTERS, is_checked
from precis_se.springs import solve_joint_springs
from precis_se.validate import (
    _KERNEL_BAND,
    _KERNEL_TARGET,
    ValidationIssue,
    _characteristic_length,
    _posed_component,
    kernel_scale,
)

#: kinematic classes the axis-travel probe covers, with the expectation.
_PROBE_BOUNDED = frozenset({"revolute"})
_PROBE_FREE = frozenset({"prismatic", "cylindrical", "screw"})

#: classes that permit relative motion — a ``rigid`` connect between the
#: same block pair contradicts any of these (the spec's "a block both
#: fixed and revolute to the same partner"). ``compliant`` counts: motion
#: with stiffness is still motion (reviewer finding). ``captive`` is
#: deliberately left out — it states topology (interlocked), not a motion
#: posture; rigid+captive is redundant, not contradictory.
_MOVING_CLASSES = frozenset(
    {"revolute", "prismatic", "cylindrical", "screw", "planar", "ball", "compliant"}
)

#: A measure value this many times the whole design's posed extent is
#: almost certainly a unit slip (15 "metres" of axle on a 0.25 m design =
#: millimetres entered as metres — the single most common agent error).
_MAGNITUDE_FACTOR = 10.0


@dataclass
class DofProbe:
    """One axis-travel probe outcome (or an honest skip), rendered in the
    ``view='drc'`` report next to any finding it produced."""

    subject: str  # 'a.port—b.port'
    klass: str
    outcome: str


@dataclass
class DrcReport:
    findings: list[ValidationIssue]
    stackup: list[StackupResult]
    dof_probes: list[DofProbe]


_BORE_NAMES = ("bore",)
_SHAFT_NAMES = ("od", "shaft", "axle", "outer")
#: nominal mate tolerance as a fraction of the bore diameter (0.05 mm on a
#: 17 mm bore). Relative, not absolute: a fixed 0.05 mm would wave through
#: every mismatch on a micro- or nanoscale design (units policy item 4).
_MATE_TOL_REL = 3e-3


def _declared_dims(tree: SeTree, block: str, tokens: tuple[str, ...]) -> list[Any]:
    """Point-valued metre measures on ``block`` (no relation) whose name has
    one of ``tokens`` as an underscore-separated word."""
    out = []
    for m in tree.measures:
        if m.block != block or m.value is None or m.relation is not None:
            continue
        if m.unit != "m":
            continue
        if set(m.name.lower().split("_")) & set(tokens):
            out.append(m)
    return out


def _resolved_block(tree: SeTree, name: str) -> str:
    """A connect endpoint's *measure-owning* block: itself, or — for an
    instance/array — its template (measures, like ports, live on ordinary
    blocks only)."""
    node = tree.blocks.get(name)
    if node is not None and node.template is not None:
        return node.template
    return name


def _principal_axis(axis: list[float]) -> str | None:
    """``'+z'``-style label when ``axis`` (unit) aligns with a principal
    axis within ~2.5°, else ``None`` (probe skipped)."""
    for i, label in enumerate(("x", "y", "z")):
        if axis[i] >= 0.999:
            return f"+{label}"
        if axis[i] <= -0.999:
            return f"-{label}"
    return None


def _flip(direction: str) -> str:
    return ("-" if direction[0] == "+" else "+") + direction[1]


def _fmt_travel(v: float) -> str:
    """A translational-DOF travel distance through the shared neat
    formatter — ``format_quantity`` rejects non-finite input, but an
    unbounded slide (``float('inf')``) is exactly this probe's own
    FINDING case, so it needs its own legible spelling."""
    return "unbounded" if v == float("inf") else format_quantity(v, "length")


def _design_extent(tree: SeTree) -> float:
    """Diagonal of the union AABB over every posed envelope, metres — the
    design's characteristic size for the unit-slip advisory. 0.0 (callers
    skip the advisory, honestly) when no block has a boundable envelope,
    or when the tree has array nodes — ``_posed_component`` poses an
    array at its single own pose, so the extent would understate an
    array-dominated footprint and turn legitimate measures into
    false unit-slip warnings (reviewer finding)."""
    if any(node.array for node in tree.blocks.values()):
        return 0.0
    design = CadDesign()
    lo: list[float] | None = None
    hi: list[float] | None = None
    # Library parts (gr514241, :func:`precis_se.ops.template_names`) are
    # never placed — a template's stored pose is not a part position and
    # would size the assembly from a phantom.
    templates = template_names(tree)
    # AABBs are exact (no SDF optimizer), so a design-wide normalization
    # needs no cross-scale cap here — key off the smallest block so a
    # nano design's primitives survive construction, divide back below.
    sizes = [
        s
        for node in tree.blocks.values()
        if node.name not in templates
        and (e := effective_envelope(tree, node))
        and (s := _characteristic_length(e)) > 0.0
    ]
    smallest = min(sizes) if sizes else 0.0
    if smallest <= 0.0 or _KERNEL_BAND[0] <= smallest <= _KERNEL_BAND[1]:
        extent_scale = 1.0
    else:
        extent_scale = _KERNEL_TARGET / smallest
    for name, node in sorted(tree.blocks.items()):
        if name in templates:
            continue
        env = effective_envelope(tree, node)
        if not env:
            continue
        expr = _posed_component(design, name, env, node, extent_scale)
        if expr is None:
            continue
        try:
            raw_lo, raw_hi = cad_bulk.expr_aabb(design, expr)
        except ValueError:
            # unbounded envelope (a bare half-space chamfer) — no finite
            # box to contribute; skip it like the sibling AABB consumers
            # (reviewer finding: this must never crash the drc() read).
            continue
        elo = [float(v) for v in raw_lo]
        ehi = [float(v) for v in raw_hi]
        lo = elo if lo is None else [min(a, b) for a, b in zip(lo, elo, strict=True)]
        hi = ehi if hi is None else [max(a, b) for a, b in zip(hi, ehi, strict=True)]
    if lo is None or hi is None:
        return 0.0
    return (
        float(sum((h - x) ** 2 for h, x in zip(hi, lo, strict=True)) ** 0.5)
        / extent_scale
    )


def _mode_binding_findings(
    name: str, block: SeBlock, family: se_modes.ModeFamily | None
) -> list[ValidationIssue]:
    """The **mode↔binding coupling** (nm-se-merge.md's in-scope build
    item), checked both ways for one block.

    A mode is a claim about how the block gets made; its binding is what
    the block's solid actually *is*. Before the merge these two were wired
    independently — ``set_mode('atomic')`` and ``set_binding(kind='nm')``
    each landed without the other, so a design could say "assembled atom
    by atom" about a block realized as a bought bearing and nothing
    noticed. Both directions are findings now:

    * **mode says, binding contradicts** — the family declares
      :attr:`~precis_se.modes.ModeFamily.realization_kinds` and the block
      binds something else. Two explicit declarations that can't both be
      true → error tier (this module's docstring: error is for the
      self-contradictory).
    * **binding says, mode doesn't** — the block binds an atomistic
      design (:data:`~precis_se.modes.ATOMIC_ONLY_BINDING_KINDS`) under a
      non-atomic mode (error, same contradiction) or under *no* mode
      (warn: absence, and se never fails on absence).

    A family with no ``realization_kinds`` (fdm, laser, cnc…) makes no
    claim, so nothing here fires for it — and an *unbound* block is always
    silent: an envelope-only block is the normal mid-thought state, which
    is ``mode_without_item``'s business for the families that demand one,
    not this rule's."""
    bound_kind = block.bound_kind
    if not bound_kind or not block.bound:
        return []
    kinds = family.realization_kinds if family else ()
    mismatched = bool(kinds) and bound_kind not in kinds
    atomistic_orphan = (
        bound_kind in se_modes.ATOMIC_ONLY_BINDING_KINDS and bound_kind not in kinds
    )
    if not mismatched and not atomistic_orphan:
        return []
    severity = "error"
    if family is None:
        severity = "warn"
        detail = (
            f"binds {bound_kind}:{block.bound} — an atomistic realization, "
            "which is atomic mode's (set_mode 'atomic'); no mode is assigned"
        )
    elif mismatched:
        detail = (
            f"mode {block.mode!r} realizes as {' | '.join(kinds)}, but this "
            f"block binds {bound_kind}:{block.bound} — one of the two is "
            "wrong (set_mode, or set_binding)"
        )
    else:
        detail = (
            f"binds {bound_kind}:{block.bound} — an atomistic realization, "
            f"but mode {block.mode!r} is not atomic (set_mode 'atomic', or "
            "bind what this mode actually makes)"
        )
    return [
        ValidationIssue(
            rule="mode_binding_mismatch",
            subject=name,
            detail=detail,
            severity=severity,
        )
    ]


def _cone_count_findings(tree: SeTree) -> list[ValidationIssue]:
    """``pocket_keep_open`` / ``measure_unmet`` / ``measure_uncomputable``
    for every ``count`` measure on an ``mcone:`` region (drc §5a''')."""
    from precis_se.properties.computers import cone_atom_count

    out: list[ValidationIssue] = []
    for m in tree.measures:
        if not m.datum or m.block not in tree.blocks:
            continue
        got = cone_atom_count(tree, m)
        if got is None:
            continue
        realised, reason = got
        subject = f"{m.block}.{m.name}"
        if realised is None:
            out.append(
                ValidationIssue(
                    rule="measure_uncomputable",
                    subject=subject,
                    detail=f"cone count on {m.datum}: {reason or 'no value'}",
                    severity="warn",
                )
            )
            continue
        band = declared_band(m)
        if band is None or band[0] <= realised <= band[1]:
            continue
        pockets = sorted(
            name
            for name, p in tree.blocks[m.block].pockets.items()
            if any(se_datums.same_region(r, m.datum) for r in p.regions)
        )
        where = f" (pocket {', '.join(pockets)})" if pockets else ""
        if band[1] == 0:
            out.append(
                ValidationIssue(
                    rule="pocket_keep_open",
                    subject=subject,
                    detail=(
                        f"keep-open region {m.datum}{where}: {realised:g} wall "
                        "atom(s) inside the cone, required none — the "
                        "vacancy must stay open toward the H source"
                    ),
                    severity="error",
                    measured=float(realised),
                    expected=0.0,
                    unit="count",
                    requirement="eq",
                    threshold_name="keep-open cone",
                )
            )
            continue
        out.append(
            ValidationIssue(
                rule="measure_unmet",
                subject=subject,
                detail=(
                    f"cone count on {m.datum}{where}: realised {realised:g} "
                    f"wall atom(s) outside required band [{band[0]:g}, "
                    f"{band[1]:g}]"
                ),
                severity="warn",
                measured=float(realised),
                expected=band[0],
                expected_hi=band[1],
                unit="count",
                requirement="band",
            )
        )
    return out


def _flow_port_findings(tree: SeTree) -> list[ValidationIssue]:
    """``flow_port_on_envelope`` (module docstring). The flow adapter
    imports scipy, so it loads only for a block that could warn."""
    out: list[ValidationIssue] = []
    for name, node in tree.blocks.items():
        if node.bound_kind != "cad" or not node.bound:
            continue
        for pocket in node.pockets.values():
            shape = (pocket.shape or "").strip()
            if not shape.startswith("flow:"):
                continue
            from precis_se.flow import (
                FlowSpec,
                _port_on_own_envelope,
                parse_flow_shape,
            )

            try:
                spec = parse_flow_shape(shape)
            except ValueError:
                continue
            if isinstance(spec, FlowSpec) and _port_on_own_envelope(
                name, (spec.inlet, spec.outlet)
            ):
                out.append(
                    ValidationIssue(
                        rule="flow_port_on_envelope",
                        subject=f"{name}.{pocket.name}",
                        detail=(
                            f"a port sits on block {name!r}'s envelope, so the "
                            f"solve runs there and bound cad design "
                            f"{node.bound!r} plays no part, floor holes "
                            "included — use rect: ports to solve on the design"
                        ),
                        severity="warn",
                    )
                )
    return out


def _structural_issue(rule: str, cf: se_stability.CheckFinding) -> ValidationIssue:
    """A stability check's ``CheckFinding`` lifted onto a DRC
    ``ValidationIssue`` — the SI figures travel with it (gr551980 r2)."""
    return ValidationIssue(
        rule=rule,
        subject=cf.subject,
        detail=cf.detail,
        severity="warn",
        measured=cf.measured,
        expected=cf.expected,
        expected_hi=cf.expected_hi,
        unit=cf.unit,
        requirement=cf.requirement,
        threshold_name=cf.threshold_name,
    )


def drc(
    tree: SeTree, *, load_cases: list[se_stability.LoadCase] | None = None
) -> DrcReport:
    """Run every graph-tier check + stack-up + the DOF probe. Pure over
    ``tree`` (plus its loaded measures); no store access.

    ``load_cases`` is the view-layer named-load-case argument for the
    sign-aware completeness rule (4e, the complementarity bridge): each
    ``(name, {block: [x, y, z]})`` adds a case on top of the implicit
    ``'declared'`` case the stored ``objectives.force`` field makes."""
    findings: list[ValidationIssue] = []

    # 1. stored joints re-checked through the one schema (op-time gates new
    # writes; pre-slice-3 rows and hand corrections land here).
    classes_by_pair: dict[frozenset[str], set[str]] = {}
    for c in tree.connects:
        subject = f"{c.a_block}.{c.a_port}—{c.b_block}.{c.b_port}"
        if c.joint is None:
            continue
        try:
            joint = se_joints.validate_joint(c.joint)
        except se_joints.JointError as exc:
            findings.append(
                ValidationIssue(
                    rule="malformed_joint",
                    subject=subject,
                    detail=f"stored joint does not fit the schema: {exc} — "
                    "set_joint to repair it",
                    severity="error",
                )
            )
            continue
        classes_by_pair.setdefault(frozenset({c.a_block, c.b_block}), set()).add(
            joint["class"]
        )

    # 2. rigid-vs-moving contradiction between the same block pair.
    for pair, classes in sorted(classes_by_pair.items(), key=lambda kv: sorted(kv[0])):
        moving = sorted(classes & _MOVING_CLASSES)
        if "rigid" in classes and moving:
            a, *rest = sorted(pair)
            b = rest[0] if rest else a
            findings.append(
                ValidationIssue(
                    rule="joint_contradiction",
                    subject=f"{a}—{b}",
                    detail=(
                        f"connect(s) declare both 'rigid' and "
                        f"{'/'.join(moving)} between the same two blocks — "
                        "a joint cannot forbid and permit motion at once"
                    ),
                    severity="error",
                )
            )

    # 3. mechanism-implied demands (joints.MECHANISMS): a mechanism that
    # demands a tolerance relation needs a live measure relation linking
    # the two endpoint blocks (in either direction).
    related_pairs: set[frozenset[str]] = set()
    for m in tree.measures:
        if m.relation is not None:
            src_block = str(m.relation.get("source", "")).rpartition(".")[0]
            if src_block:
                related_pairs.add(frozenset({m.block, src_block}))
    for c in tree.connects:
        if not c.joint:
            continue
        mech = c.joint.get("mechanism")
        spec = se_joints.MECHANISMS.get(mech) if isinstance(mech, str) else None
        if spec is None or spec.get("demands_relation") is None:
            continue
        a_res = _resolved_block(tree, c.a_block)
        b_res = _resolved_block(tree, c.b_block)
        if frozenset({a_res, b_res}) not in related_pairs:
            findings.append(
                ValidationIssue(
                    rule="mechanism_demand",
                    subject=f"{c.a_block}.{c.a_port}—{c.b_block}.{c.b_port}",
                    detail=(
                        f"mechanism {mech!r} implies {spec['demands_relation']} "
                        f"between measures of {a_res!r} and {b_res!r} — none "
                        "declared (add_measure with a relation)"
                    ),
                    severity="warn",
                )
            )

    # 3a. declared-dimension mate check (gr334784): when one endpoint
    # declares a bore and the other an OD/shaft diameter, they must mate.
    # No repo fit data covers shaft/bore pairs (fit_classes is screw
    # clearance holes only), so this is nominal equality within
    # _MATE_TOL_REL of the bore for a `bearing`, and "shaft not smaller
    # than bore" for a `press`. A relation between the two blocks owns the offset: skipped.
    for c in tree.connects:
        mech = c.joint.get("mechanism") if c.joint else None
        if mech not in ("bearing", "press"):
            continue
        a_res = _resolved_block(tree, c.a_block)
        b_res = _resolved_block(tree, c.b_block)
        if frozenset({a_res, b_res}) in related_pairs:
            continue
        for bore_blk, shaft_blk in ((a_res, b_res), (b_res, a_res)):
            for bore in _declared_dims(tree, bore_blk, _BORE_NAMES):
                for shaft in _declared_dims(tree, shaft_blk, _SHAFT_NAMES):
                    delta = float(shaft.value) - float(bore.value)
                    tol = _MATE_TOL_REL * abs(float(bore.value))
                    if mech == "bearing":
                        bad = abs(delta) > tol
                        why = f"differ by {abs(delta):.6g} m"
                    else:
                        bad = delta < -tol
                        why = f"shaft is {-delta:.6g} m smaller than the bore"
                    if bad:
                        findings.append(
                            ValidationIssue(
                                rule="mate_mismatch",
                                subject=f"{c.a_block}.{c.a_port}—{c.b_block}.{c.b_port}",
                                detail=(
                                    f"{bore.block}.{bore.name}={bore.value:g} vs "
                                    f"{shaft.block}.{shaft.name}={shaft.value:g} "
                                    f"({mech}): {why}; nominal check, tol "
                                    f"{tol:.3g} m — fix a dimension or "
                                    "declare a tolerance relation"
                                ),
                                severity="warn",
                                measured=abs(delta),
                                expected=tol,
                                unit="m",
                                requirement="max",
                                threshold_name=(
                                    f"nominal mate tol {_MATE_TOL_REL:g}×bore"
                                ),
                            )
                        )

    # 3b. mechanism-implied BOM demands (live since se_bom): a mechanism
    # realized by a bought thing needs a line saying which one — on the
    # connect itself, or on either endpoint block (a designer may well
    # hang "2 bearings" on the hub rather than on the joint; both state
    # the same purchase, so either satisfies the demand). For a `screw`
    # the fastener is itself an endpoint, so a `component`/`part` binding
    # on either endpoint block already names the bought thing — that is
    # exactly what fastening asks for (set_binding on the screw block).
    # Only for `screw`: on a bearing or cable joint the endpoints are the
    # joined members, and a wheel bound to a bought wheel says nothing
    # about the bearing.
    bom_targets: set[str] = set()
    block_bom_targets: set[str] = set()
    for line in tree.bom:
        if line.block is not None:
            bom_targets.add(line.block)
            block_bom_targets.add(line.block)
        else:
            bom_targets.add(str(line.a_block))
            bom_targets.add(str(line.b_block))
    for c in tree.connects:
        if not c.joint:
            continue
        mech = c.joint.get("mechanism")
        spec = se_joints.MECHANISMS.get(mech) if isinstance(mech, str) else None
        if spec is None or spec.get("demands_bom") is None:
            continue
        if {c.a_block, c.b_block} & bom_targets:
            continue
        endpoints = (tree.blocks.get(c.a_block), tree.blocks.get(c.b_block))
        if mech == "screw" and any(
            b is not None and b.bound_kind in ("component", "part") and bool(b.bound)
            for b in endpoints
        ):
            continue
        findings.append(
            ValidationIssue(
                rule="mechanism_bom",
                subject=f"{c.a_block}.{c.a_port}—{c.b_block}.{c.b_port}",
                detail=(
                    f"mechanism {mech!r} is realized by a bought part "
                    f"({spec['demands_bom']}) — nothing is on the BOM for "
                    "this joint or its blocks (add_bom with the component, "
                    "or set_binding on the fastener block)"
                ),
                severity="warn",
            )
        )

    # 3c. a mode whose realization *is* a bought thing (purchase,
    # stock-cut) needs one: a component/part binding, or a BOM line on the
    # block. Assigning the mode is the claim; this is the receipt.
    for name, block in sorted(tree.blocks.items()):
        family = se_modes.family_of(block.mode)
        if block.mode and family is None:
            findings.append(
                ValidationIssue(
                    rule="unknown_mode",
                    subject=name,
                    detail=(
                        f"stored mode {block.mode!r} has no known family — "
                        f"known: {' | '.join(se_modes.MODE_FAMILIES)} "
                        "(set_mode to repair)"
                    ),
                    severity="error",
                )
            )
            continue
        findings.extend(_mode_binding_findings(name, block, family))
        if family is None or not family.demands_item:
            continue
        # Only a line hung on the block *itself* counts here: a bearing
        # bought for a joint this block happens to sit on says nothing
        # about what the block itself is.
        bound = block.bound_kind in family.realization_kinds and bool(block.bound)
        if bound or name in block_bom_targets:
            continue
        findings.append(
            ValidationIssue(
                rule="mode_without_item",
                subject=name,
                detail=(
                    f"mode {block.mode!r} means this block is bought, not "
                    "made — but it names nothing to buy (set_binding to a "
                    "component/part, or add_bom)"
                ),
                severity="warn",
            )
        )

    # 3c'. pcb bindings (pcb-se-binding v0): a board that did not resolve
    # is a warn, and every prism whose height came from the package table
    # or its fallback (never the part's own height_mm) is named with its
    # source — a guessed keep-out must read as one.
    for name, block in sorted(tree.blocks.items()):
        if block.bound_kind != "pcb" or not block.bound:
            continue
        derived = getattr(block, "derived", None)
        why_not = getattr(derived, "why_not", None)
        if derived is None or why_not:
            findings.append(
                ValidationIssue(
                    rule="pcb_binding_unresolved",
                    subject=name,
                    detail=(
                        f"block binds pcb:{block.bound} — "
                        f"{why_not or 'the board did not resolve at load'}"
                    ),
                    severity="warn",
                )
            )
            continue
        proposed = [
            (p["refdes"], p.get("source") or "?")
            for seg in getattr(derived, "segments", None) or []
            for p in seg.get("prisms", [])
            if p.get("origin") == "proposed"
        ]
        if proposed:
            findings.append(
                ValidationIssue(
                    rule="pcb_height_proposed",
                    subject=name,
                    detail=(
                        f"board {block.bound!r}: heights proposed for "
                        + ", ".join(f"{r} ({s})" for r, s in proposed)
                        + " — own height_mm wins; confirm or set the real heights"
                    ),
                    severity="warn",
                )
            )

    # 3d. connect geometric plausibility (gr337040 + gr338426) — a
    # declared connect whose posed envelopes are geometrically disjoint,
    # or whose mechanism/kinematic class implies an envelope shape
    # (interference, coaxiality, radial containment) the actual geometry
    # doesn't have. Its own module owns the geometry and the reasoning
    # (severity posture, scope decisions); only the findings belong here.
    findings.extend(se_geometry.findings(tree))

    # 4. stored objectives re-checked — an unregistered key is a
    # declared-but-unchecked facet (warn, the annotations contract-class
    # posture; op-time rejects new ones).
    carriers: list[tuple[str, dict]] = [
        (name, node.objectives)
        for name, node in sorted(tree.blocks.items())
        if node.objectives
    ]
    carriers += [
        (f"{c.a_block}.{c.a_port}—{c.b_block}.{c.b_port}", c.objectives)
        for c in tree.connects
        if c.objectives
    ]
    for subject, objectives in carriers:
        strays = sorted(set(objectives) - set(se_joints.OBJECTIVE_KEYS))
        if strays:
            findings.append(
                ValidationIssue(
                    rule="unchecked_objective",
                    subject=subject,
                    detail=(
                        f"objective key(s) {', '.join(strays)} are not in the "
                        "registered loads vocabulary — stored but consumed by "
                        "nothing (set_load rejects new ones; re-set to repair)"
                    ),
                    severity="warn",
                )
            )

    # 4b. axial-member capacity checks (the unilateral rung-1 members —
    # graph-tier only; the whole-structure rigid/mechanism/prestress
    # verdict is view='stability').
    for cf in se_stability.capacity_findings(tree):
        findings.append(_structural_issue("axial_capacity", cf))

    # 4c. prestress: declared preloads must be a self-stress state of the
    # geometry (rung 5's null-space check) — warn tier, like every other
    # structural advisory here; view='stability' has the full state.
    prestress = se_stability.prestress_report(tree)
    if prestress is not None:
        for cf in prestress.findings:
            findings.append(_structural_issue("prestress_state", cf))

    # 4d. preload tensioning consistency (gripe 334782): free_length/rate/
    # preload must cross-check against the installed geometry — warn tier,
    # like every other structural advisory here.
    for cf in se_stability.preload_findings(tree):
        findings.append(_structural_issue("preload_consistency", cf))

    # 4e. sign-aware completeness under each declared load case (the
    # complementarity bridge's slice-2 face): a tie a case drives into
    # compression is a topology error, named by member and case —
    # warn-first like prestress_state, hardening to error once the
    # flagship dogfood exercises it. Paths that cannot run the solve
    # emit the honest "not checked" line at info tier, never a bare
    # verdict and never a warn for an unchecked design.
    for severity, subject, detail in se_stability.completeness_findings(
        tree, load_cases=load_cases
    ):
        findings.append(
            ValidationIssue(
                rule="completeness",
                subject=subject,
                detail=detail,
                severity=severity,
            )
        )

    for spring in solve_joint_springs(tree):
        if spring.issue:
            findings.append(
                ValidationIssue(
                    rule="spring_travel",
                    subject=spring.subject,
                    detail=spring.issue,
                    severity="warn",
                )
            )

    # 5. measures graph: a measure on a block that doesn't exist, and the
    # stack-up problems (dangling/cyclic relation = error; declared-vs-
    # derived mismatch = warn — the numbers disagree, the graph is intact).
    for m in tree.measures:
        if _resolved_block(tree, m.block) not in tree.blocks:
            findings.append(
                ValidationIssue(
                    rule="measure_on_missing_block",
                    subject=f"{m.block}.{m.name}",
                    detail=f"measure names block {m.block!r}, which does not "
                    "exist — remove_measure or restore the block",
                    severity="error",
                )
            )

    # 5a. declared-but-unchecked measurands (se-kind.md's rule; the
    # region property layer's slice A): a measure naming a measurand no
    # registered computer evaluates is stored intent nothing checks —
    # say so on every read rather than let a band look enforced.
    for m in tree.measures:
        if is_checked(m.measurand):
            continue
        band = declared_band(m)
        declared = (
            f"band [{band[0]:g}, {band[1]:g}] {m.unit}".rstrip()
            if band is not None
            else (
                f"value {m.value:g} {m.unit}".rstrip()
                if m.value is not None
                else "relation"
                if m.relation
                else "declaration"
            )
        )
        findings.append(
            ValidationIssue(
                rule="measurand_unchecked",
                subject=f"{m.block}.{m.name}",
                detail=(
                    f"measurand {measurand_name(m)!r} (tn{m.measurand_ref}) has no "
                    f"registered computer — its {declared}"
                    f"{' on ' + m.datum if m.datum else ', with no datum set yet,'} "
                    "is stored but nothing computes a realised value to check it against"
                ),
                severity="warn",
            )
        )

    # 5a''. registered computers actually run (region property layer
    # slice B): the realised value is compared with the measure's
    # declared target/band — outside is ``measure_unmet`` (warn, naming
    # realised and required); a computer returning nothing is
    # ``measure_uncomputable`` (warn, carrying its reason) rather than a
    # silent pass.
    from precis_geom.physics import FLOW_MEASURANDS
    from precis_se.flow import _flow_measure

    flow_memo: dict[Any, Any] = {}
    live_flow: set[str] = set()
    for m in tree.measures:
        if m.measurand is None:
            continue
        computer = COMPUTERS.get(m.measurand)
        if computer is None:
            continue
        subject = f"{m.block}.{m.name}"
        reason: str | None
        try:
            if m.measurand in FLOW_MEASURANDS:
                live_flow.add(subject)
                realised, reason = _flow_measure(tree, m, m.measurand, flow_memo)
            else:
                realised = computer(tree, m)
                reason = getattr(computer, "reason", None)
        except Exception as exc:  # a read-time check never crashes the read
            realised = None
            reason = f"{type(exc).__name__}: {exc}"
        if realised is None:
            findings.append(
                ValidationIssue(
                    rule="measure_uncomputable",
                    subject=subject,
                    detail=(
                        f"measurand {measurand_name(m)!r} (tn{m.measurand_ref}) "
                        f"could not be computed: {reason or 'no value returned'}"
                    ),
                    severity="error"
                    if subject in live_flow and m.strength == "hard"
                    else "warn",
                )
            )
            continue
        band = declared_band(m)
        unmet: str | None = None
        expected: float | None = None
        expected_hi: float | None = None
        requirement: str | None = None
        if band is not None:
            if not (band[0] <= realised <= band[1]):
                unmet = (
                    f"realised {realised:g} {m.unit} outside required band "
                    f"[{band[0]:g}, {band[1]:g}] {m.unit}"
                )
                expected, expected_hi = band[0], band[1]
                requirement = "band"
        elif m.value is not None:
            tol = float((m.relation or {}).get("tol") or 0.0)
            if abs(realised - m.value) > tol:
                unmet = (
                    f"realised {realised:g} {m.unit} vs required "
                    f"{m.value:g} {m.unit}" + (f" (tol {tol:g})" if tol > 0 else "")
                )
                if tol > 0:
                    expected, expected_hi = m.value - tol, m.value + tol
                    requirement = "band"
                else:
                    expected = m.value
                    requirement = "eq"
        if unmet is not None:
            findings.append(
                ValidationIssue(
                    rule="measure_unmet",
                    subject=subject,
                    detail=(
                        f"measurand {measurand_name(m)!r} (tn{m.measurand_ref}) "
                        f"{' on ' + m.datum if m.datum else ''}: {unmet}"
                    ),
                    severity="error"
                    if subject in live_flow and m.strength == "hard"
                    else "warn",
                    measured=realised,
                    expected=expected,
                    expected_hi=expected_hi,
                    unit=m.unit or None,
                    requirement=requirement,
                    threshold_name=measurand_name(m),
                )
            )

    # 5a'''. cone counts (spec me629032): a ``count``
    # measure on an ``mcone:`` region is checked against the wall atoms
    # inside the cone. A keep-open cone (band max 0) with a wall atom in
    # it is an ERROR naming the region and its pocket — the vacancy the
    # held fragment needs open is blocked; any other miss (a hold cone
    # with no wall atom) is ``measure_unmet``.
    findings.extend(_cone_count_findings(tree))
    findings.extend(_flow_port_findings(tree))

    # 5a'. region datums (se_datums.resolve, store-free): a datum that
    # resolves to an error is a reference that points at nothing
    # (``datum_unresolved``) — except the lenient sites:/atoms: kind, which
    # is declared intent until a computer exists, and a stale pin, which
    # the handler reports as ``region_pin_stale``; a patch rectangle
    # reaching past its face is almost always a units slip
    # (``patch_exceeds_face``).
    for m in tree.measures:
        if not m.datum or m.block not in tree.blocks:
            continue
        subject = f"{m.block}.{m.name}"
        try:
            rdat = se_datums.resolve(tree, tree.blocks[m.block], m.datum)
        except MeasureError as exc:
            findings.append(
                ValidationIssue(
                    rule="datum_unresolved",
                    subject=subject,
                    detail=f"datum {m.datum!r}: {exc}",
                    severity="warn",
                )
            )
            continue
        if rdat.error is not None:
            if not rdat.expected:
                findings.append(
                    ValidationIssue(
                        rule="datum_unresolved",
                        subject=subject,
                        detail=f"datum {m.datum!r} does not resolve: {rdat.error}",
                        severity="warn",
                    )
                )
            continue
        if "patch_exceeds_face" in rdat.flags:
            # The worst-offending axis (patch extent vs face extent,
            # metres) is the measured pair; both dims stay in the note.
            m_val = e_val = None
            if rdat.patch_vs_face_m is not None:
                pw, ph, fw, fh = rdat.patch_vs_face_m
                m_val, e_val = (pw, fw) if pw - fw >= ph - fh else (ph, fh)
            findings.append(
                ValidationIssue(
                    rule="patch_exceeds_face",
                    subject=subject,
                    detail=next((n for n in rdat.notes if "extends past" in n), ""),
                    severity="warn",
                    measured=m_val,
                    expected=e_val,
                    unit="m" if m_val is not None else None,
                    requirement="max",
                    threshold_name="patch within face extent",
                )
            )

    # 5b. unit-slip advisory: a declared value dwarfing the whole posed
    # design is millimetres-as-metres until proven otherwise. Honest skip
    # (no finding either way) when nothing has an envelope to scale by.
    extent = _design_extent(tree)
    if extent > 0.0:
        for m in tree.measures:
            if not is_geometric(m):
                # counts/ratios/degrees have no business being compared
                # to a spatial extent (slice 4's unit registry), and
                # neither has a metre-valued measurand that is not a
                # feature distance (an absorption wavelength).
                continue
            if m.value is not None and abs(m.value) > _MAGNITUDE_FACTOR * extent:
                findings.append(
                    ValidationIssue(
                        rule="implausible_magnitude",
                        subject=f"{m.block}.{m.name}",
                        detail=(
                            f"value {m.value:g} m is ~{abs(m.value) / extent:.0f}× "
                            f"the whole design's posed extent ({extent:g} m) — "
                            "millimetres entered as metres? (measures are "
                            "metres; set_measure to repair)"
                        ),
                        severity="warn",
                        measured=abs(m.value),
                        expected=_MAGNITUDE_FACTOR * extent,
                        unit="m",
                        requirement="max",
                        threshold_name=f"{_MAGNITUDE_FACTOR:g}× design extent",
                    )
                )
    # 5c. minimum-constraint advisory (se-kind.md slice 4, set-based
    # design: don't lock what nothing needs locked): a ``hard`` measure
    # gates realization — but if no relation sources it and its own
    # relation satisfies no mechanism demand, nothing consumes the
    # hardness, and the design is overconstrained by exactly one word.
    # The mechanism-pair exemption is DELIBERATELY coarse (reviewer nod):
    # relating across a demanded block pair counts as consumption without
    # checking that the relation satisfies what the mechanism demands —
    # this is a warn-tier nudge toward fewer 'hard's, and judging demand
    # *satisfaction* (axis/ratio/fit) is the step-6 evaluators' job, not
    # a set-membership test's.
    sourced: set[str] = set()
    for m in tree.measures:
        if m.relation is not None:
            src = str(m.relation.get("source", ""))
            if src:
                sourced.add(src)
    demanded_pairs: set[frozenset[str]] = set()
    for c in tree.connects:
        if not c.joint:
            continue
        mech = c.joint.get("mechanism")
        spec = se_joints.MECHANISMS.get(mech) if isinstance(mech, str) else None
        if spec is not None and spec.get("demands_relation") is not None:
            demanded_pairs.add(
                frozenset(
                    {_resolved_block(tree, c.a_block), _resolved_block(tree, c.b_block)}
                )
            )
    for m in tree.measures:
        if m.strength != "hard":
            continue
        if f"{m.block}.{m.name}" in live_flow:
            continue
        if f"{m.block}.{m.name}" in sourced:
            continue
        if m.relation is not None:
            # A toleranced relation IS a consumer: the stack-up below
            # turns a hard measure's mismatch into an error (a target
            # against a substrate pitch is the textbook hard invariant —
            # gr454488 residual 8).
            if m.relation.get("tol") is not None:
                continue
            src_block = str(m.relation.get("source", "")).rpartition(".")[0]
            if src_block and frozenset({m.block, src_block}) in demanded_pairs:
                continue
        findings.append(
            ValidationIssue(
                rule="minimum_constraint",
                subject=f"{m.block}.{m.name}",
                detail=(
                    "'hard' gates realization, but nothing consumes the "
                    "hardness — no relation sources this measure, it "
                    "carries no toleranced relation of its own, and no "
                    "mechanism demands it. Consider 'gauge' (or 'soft' if "
                    "it is an objective): declare invariants, not "
                    "preferences (set_measure)"
                ),
                severity="warn",
            )
        )

    stack = stackup(tree.measures)
    _STACK_RULES = {
        "mismatch": ("tolerance_mismatch", "warn"),
        "malformed": ("malformed_relation", "error"),
        "unit_mismatch": ("unit_mismatch", "error"),
    }
    strength_of = {f"{m.block}.{m.name}": m.strength for m in tree.measures}
    measures_by_key = {f"{m.block}.{m.name}": m for m in tree.measures}
    for res in stack:
        if res.measure in live_flow and res.problem_kind == "mismatch":
            continue
        if res.problem is None:
            continue
        rule, severity = _STACK_RULES.get(
            res.problem_kind or "", ("unresolvable_relation", "error")
        )
        # 'hard' is where the stack-up consumes strength: a hard measure
        # that disagrees with its derivation gates, a gauge one reports.
        if rule == "tolerance_mismatch" and strength_of.get(res.measure) == "hard":
            severity = "error"
        measured_f: float | None = None
        expected_f: float | None = None
        expected_hi_f: float | None = None
        requirement_f: str | None = None
        threshold_name: str | None = None
        if res.problem_kind == "mismatch":
            # The measured-vs-required pair, mirroring
            # ``measures._agreement_problem``'s case order: the declared
            # point is the offender when it misses a band (its own or the
            # derived one); the derived point is the offender against the
            # declared band/point; two disjoint bands report the edge
            # that falls short.
            m_src = measures_by_key.get(res.measure)
            band = declared_band(m_src) if m_src is not None else None
            value = m_src.value if m_src is not None else None
            tol = res.tol_accum
            if (
                band is not None
                and value is not None
                and not (band[0] <= value <= band[1])
            ):
                measured_f = value
                expected_f, expected_hi_f = band[0], band[1]
                requirement_f = "band"
                threshold_name = "own declared band"
            elif res.derived is not None:
                measured_f = res.derived
                if value is not None:
                    expected_f, expected_hi_f = value - tol, value + tol
                    requirement_f = "band"
                    threshold_name = "declared ±tol"
                elif band is not None:
                    expected_f, expected_hi_f = band[0] - tol, band[1] + tol
                    requirement_f = "band"
                    threshold_name = "declared band ±tol"
            elif res.derived_min is not None and res.derived_max is not None:
                if value is not None:
                    measured_f = value
                    expected_f = res.derived_min - tol
                    expected_hi_f = res.derived_max + tol
                    requirement_f = "band"
                    threshold_name = "derived band ±tol"
                elif band is not None:
                    if res.derived_max + tol < band[0]:
                        measured_f, expected_f = res.derived_max + tol, band[0]
                        requirement_f = "min"
                    else:
                        measured_f, expected_f = res.derived_min - tol, band[1]
                        requirement_f = "max"
                    threshold_name = "declared band"
            elif res.declared is not None and band is not None:
                measured_f = res.declared
                expected_f, expected_hi_f = band[0], band[1]
                requirement_f = "band"
                threshold_name = "declared band"
        findings.append(
            ValidationIssue(
                rule=rule,
                subject=res.measure,
                detail=res.problem,
                severity=severity,
                measured=measured_f,
                expected=expected_f,
                expected_hi=expected_hi_f,
                unit=res.unit or None,
                requirement=requirement_f,
                threshold_name=threshold_name,
            )
        )

    # 6. declared-vs-derived DOF probe (module docstring scope).
    probes: list[DofProbe] = []
    for c in tree.connects:
        subject = f"{c.a_block}.{c.a_port}—{c.b_block}.{c.b_port}"
        if not c.joint:
            continue
        try:
            joint = se_joints.validate_joint(c.joint)
        except se_joints.JointError:
            continue  # already a malformed_joint finding above
        klass = joint["class"]
        if klass == "axial":
            # A tie/strut is unilateral — active/inactive depends on the
            # load, so an axis-travel expectation is undefined for it
            # (declared honesty, not a gap). A rod (both capacities > 0)
            # IS bilateral, same reason the axis-travel probe is skipped:
            # the whole-structure answer lives in view='stability' either
            # way, but the label must not claim unilateral for a member
            # that isn't (gripe 334789).
            role = se_stability._member_role(joint.get("params", {}))
            reason = "axial member (rod)" if role == "rod" else "unilateral member"
            probes.append(
                DofProbe(subject, klass, f"skipped — {reason}; see view='stability'")
            )
            continue
        if klass not in (_PROBE_BOUNDED | _PROBE_FREE):
            continue
        axis = joint.get("axis")
        if axis is None:
            probes.append(
                DofProbe(subject, klass, "skipped — no axis declared (set_joint)")
            )
            continue
        if c.a_block == c.b_block:
            probes.append(DofProbe(subject, klass, "skipped — same block"))
            continue
        direction = _principal_axis(axis)
        if direction is None:
            probes.append(
                DofProbe(
                    subject,
                    klass,
                    "skipped — axis is not principal-aligned (±x/y/z); the "
                    "arbitrary-direction probe is a later kernel increment",
                )
            )
            continue
        design = CadDesign()
        enveloped: list[tuple[str, str, SeBlock]] = []
        for name in (c.a_block, c.b_block):
            node = tree.blocks.get(name)
            env = effective_envelope(tree, node) if node is not None else None
            if node is not None and env:
                enveloped.append((name, env, node))
        if len(enveloped) < 2:
            probes.append(
                DofProbe(subject, klass, "skipped — both blocks need envelopes")
            )
            continue
        # Kernel-unit normalization (validate.kernel_scale) — travel comes
        # back in kernel units and divides to metres below.
        scale = kernel_scale(*((env, node) for _, env, node in enveloped))
        if scale is None:
            probes.append(
                DofProbe(
                    subject,
                    klass,
                    "skipped — blocks differ too much in size for one "
                    "SDF query (cross-scale, unverifiable in v1)",
                )
            )
            continue
        posed = [
            _posed_component(design, name, env, node, scale)
            for name, env, node in enveloped
        ]
        if posed[0] is None or posed[1] is None:
            probes.append(
                DofProbe(subject, klass, "skipped — both blocks need envelopes")
            )
            continue
        result = cad_relate.translational_dof(
            design,
            moving=c.b_block,
            fixed=c.a_block,
            tol=1e-4,
            # only the declared axis is read — the other four directions
            # each cost a full contact scan (the 104 s leadscrew tree).
            dirs=(direction, _flip(direction)),
        )
        fwd = result.travel.get(direction, 0.0) / scale
        back = result.travel.get(_flip(direction), 0.0) / scale
        travel_txt = (
            f"travel {direction}={_fmt_travel(fwd)} "
            f"{_flip(direction)}={_fmt_travel(back)}"
        )
        if klass in _PROBE_BOUNDED and (fwd == float("inf") or back == float("inf")):
            probes.append(DofProbe(subject, klass, f"FINDING — {travel_txt}"))
            findings.append(
                ValidationIssue(
                    rule="dof_disagreement",
                    subject=subject,
                    detail=(
                        f"declared {klass!r} but the envelopes leave axis "
                        f"translation unbounded ({travel_txt}) — the geometry "
                        "does not yet constrain what the joint declares "
                        "(advisory: retention features often live at L3)"
                    ),
                    severity="warn",
                    measured=float("inf"),
                    unit="m",
                    expected=f"{klass}: axis travel bounded",
                )
            )
        elif klass in _PROBE_FREE and fwd == 0.0 and back == 0.0:
            probes.append(DofProbe(subject, klass, f"FINDING — {travel_txt}"))
            findings.append(
                ValidationIssue(
                    rule="dof_disagreement",
                    subject=subject,
                    detail=(
                        f"declared {klass!r} but the envelopes block axis "
                        f"translation at zero travel ({travel_txt}) — the "
                        "declared slide cannot move"
                    ),
                    severity="warn",
                    measured=0.0,
                    expected=0.0,
                    unit="m",
                    requirement="gt",
                    threshold_name=f"{klass} axis travel",
                )
            )
        elif klass in _PROBE_FREE and fwd == float("inf") and back == float("inf"):
            # same slides-off-the-end physics the revolute check catches —
            # a slide with no end stop in either direction (the rack
            # carriage that sails off a finite rail).
            probes.append(DofProbe(subject, klass, f"FINDING — {travel_txt}"))
            findings.append(
                ValidationIssue(
                    rule="dof_disagreement",
                    subject=subject,
                    detail=(
                        f"declared {klass!r} but nothing limits the stroke in "
                        f"either direction ({travel_txt}) — the slide can "
                        "leave its rail (advisory: end stops often live at L3)"
                    ),
                    severity="warn",
                    measured=float("inf"),
                    unit="m",
                    expected=f"{klass}: an end stop",
                )
            )
        else:
            probes.append(DofProbe(subject, klass, f"ok — {travel_txt}"))

    # 7. mechanism → geometry (rung 3): a screw joint's grip stack-up,
    # length check and fit-class consequences. Its own module owns the
    # numbers and the full report (``view='fasten'``); only the findings
    # belong in the one DRC list, so a designer running `view='drc'` sees
    # a screw that cannot reach alongside a joint that contradicts
    # itself.
    findings.extend(se_fasten.findings(se_fasten.fasten(tree)))

    # 8. atomic mode's L2 topology (nm-se-merge.md — the rules transferred
    # from ``precis_nm.validate``, names unchanged):
    #
    # * ``dangling_threading`` (error) — a threading pair naming a block
    #   that no longer exists. ``remove_block`` already drops threading
    #   touching the removed subtree (ops.py's vacancy extension), so a
    #   live finding here means the row arrived some other way (a hand
    #   correction, a future bug) — the same defense-in-depth shape as the
    #   measures graph above.
    # * ``threaded_without_envelope`` (warn) — either endpoint has no
    #   effective envelope, so the interlock the pair asserts can never be
    #   checked geometrically (``view='clearance'`` needs both).
    for t in tree.threading:
        subject = f"{t.a}→{t.b}"
        missing = [n for n in (t.a, t.b) if n not in tree.blocks]
        if missing:
            findings.append(
                ValidationIssue(
                    rule="dangling_threading",
                    subject=subject,
                    detail=(
                        f"block(s) {', '.join(missing)} no longer exist — "
                        "remove_threading it, or restore the block"
                    ),
                    severity="error",
                )
            )
            continue
        missing_env = [
            n for n in (t.a, t.b) if not effective_envelope(tree, tree.blocks[n])
        ]
        if missing_env:
            findings.append(
                ValidationIssue(
                    rule="threaded_without_envelope",
                    subject=subject,
                    detail=(
                        f"block(s) {', '.join(missing_env)} have no envelope "
                        "— the interlock can never be verified geometrically "
                        "until one is set"
                    ),
                    severity="warn",
                )
            )

    # 9. the nucleic-acid domain's pure findings
    # (:mod:`precis_se.chain.drc` owns the
    # numbers and the reasoning, the same division ``se_fasten.findings``
    # above has). Pure over the tree, like everything in this function;
    # the handler-side chain rules (the ``material`` Lp row that re-emits
    # ``chain_floppy``, the ViennaRNA fold checks) are appended in
    # ``handler._render_drc`` after this returns, never inside it.
    findings.extend(se_chain_drc.findings(tree))

    return DrcReport(findings=findings, stackup=stack, dof_probes=probes)
