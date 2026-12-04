"""The se joint vocabulary — kinematic class × mechanism (se-kind.md L2).

A joint is two orthogonal axes of meaning, never conflated (the design
session's correction of the original flat rigid/sliding/rotating list):

- the **kinematic class** says what motion the connection *permits* —
  :data:`KINEMATIC_CLASSES`, with an optional axis (unit 3-vector, world
  frame v1) where the class has one;
- the **mechanism** says how the relation is *physically realized* — a
  separate, optional, suggestive field over :data:`MECHANISMS`, each entry
  carrying its own *implied demands* checked by graph DRC
  (:mod:`precis_se.drc`), never here.

This module owns the stored shape of ``connect.joint`` —
``{"class": ..., "axis"?: ..., "mechanism"?: ..., "params"?: {...}}`` —
and validates it once for both writers (:mod:`precis_se.ops`'s ``connect``/
``set_joint``) and the read-time re-check (:mod:`precis_se.drc` over
whatever is actually stored, including pre-slice-3 free-form joints, which
must surface as findings, never crashes). Unknown top-level keys are
rejected loudly at write time (the ``**_kw`` swallowed-facet lesson);
``params`` is the deliberate open slot for mechanism-specific numbers
(engagement depth, stiffness for ``compliant`` — advisory/descriptive tier
until a real consumer exists, per the annotations contract-class rule).

Four params have since **earned contract class** by acquiring a consumer
(:mod:`precis_se.fasten`, rungs 3 and 3c) and are checked here:
``fit_class``, which picks the clearance hole a `screw` mechanism stamps;
``lead``, the metres-per-revolution of a `screw` *class*; and
``thread_strategy``, which says what the screw threads *into* at the far
end — a printed member has four honest answers (nut, nut trap, heat-set
insert, thread-forming core hole) and a cut thread is the wrong default
in plastic, so the choice is declared rather than assumed; and
``counterbore``, which asks for a cap/pan/button head to be buried in the
first member instead of standing proud (a countersunk head always gets
its cone — that one is physics, not preference). ``range``/``moves``/
``samples`` (:data:`RANGE_CLASSES`) are the declared travel of a
revolute/prismatic joint and the end that travels, consumed by
:mod:`precis_se.kinematics_drc`'s joint sweep. ``leaf`` is the
design-tree leaf the connect realises (gr516958 — the walk's
decision, recorded once), validated against the generated
``design_rules.json`` export, never the live graph. The bolted-joint
load sharing (:mod:`precis_se.bolt_group`, gr827329) consumes
``rate`` (the bolt's own stiffness — it weights each bolt's share of
the group's load), ``member_rate`` (the clamped members' stiffness —
the bolt/member split Φ), ``preload`` (the bolt's installed tension),
``shear_capacity`` and ``tension_capacity`` (the margins each bolt is
checked against). The rest of ``params`` stays open and descriptive —
that is the rule working, not an exception to it.
"""

from __future__ import annotations

import difflib
import math
from typing import Any

from precis import design_tree as core_design_tree
from precis import fit_classes as core_fit_classes
from precis import thread_forming as core_thread_forming
from precis.mcpd.verbcall import render_verb
from precis_se.springs import AXIAL_ROLES, Spring

#: What motion the connection permits. ``compliant`` is a DOF with
#: stiffness rather than freedom (TPU living hinge, flexure); ``captive``
#: is interlocked-without-mechanism (a rotaxane) — checked by clearance +
#: connectivity, not by an axis. ``screw`` (the classical helical lower
#: pair — a leadscrew nut) is NOT the ``screw`` *mechanism* below: the
#: class couples rotation to translation by the thread's lead
#: (``params.lead``, m per revolution — consumed since rung 3 by
#: :mod:`precis_se.fasten`, which cross-checks it against the catalog
#: pitch of the bound fastener); the mechanism means threaded
#: *fastening*.
KINEMATIC_CLASSES: dict[str, str] = {
    "rigid": "no relative motion",
    "revolute": "rotation about the axis only",
    "prismatic": "translation along the axis only",
    "cylindrical": "rotation about + translation along the axis (uncoupled)",
    "screw": "rotation coupled to translation along the axis (lead in params)",
    "planar": "translation in the plane normal to the axis",
    "ball": "rotation about all axes through the joint point",
    "compliant": "motion with stiffness rather than freedom (flexure)",
    "captive": "interlocked, no mechanism (checked by clearance/connectivity)",
    # ONE axial member, not tie/strut primitives (me695531): the capacity pair decides —
    # tension-only (rope/cable), compression-only (prop/contact), or a
    # slender rod that is both, weakly. Pin-ended two-force member; its
    # line of action is the block-to-block segment, DERIVED from the
    # endpoint poses, so it takes no declared 'axis'. Consumed by
    # :mod:`precis_se.stability` (view='stability'), not the DOF probe.
    "axial": "pin-ended axial member — capacity pair decides tie/strut/rod",
}

#: Classes whose meaning includes an axis — for these, a declared ``axis``
#: enables the derived-DOF probe; the others ignore/reject one.
AXIS_CLASSES = frozenset({"revolute", "prismatic", "cylindrical", "screw", "planar"})

#: How the relation is physically realized, each with its implied demand.
#: ``demands_relation`` is the demand graph-DRC can check *today*: a live
#: tolerance relation between measures of the two endpoint blocks (a press
#: fit without an interference relation is folklore, not engineering).
#: ``demands_bom`` is the second checkable demand, live since se_bom
#: (migration 0003): a mechanism realized by a *bought* thing needs a BOM
#: line saying which one — a bearing joint with nothing to buy is a
#: drawing, not a machine. Deferred demands are named in ``deferred`` so
#: they aren't re-derived — reported nowhere until their substrate
#: (flexing-member detection) exists; flagging what a designer cannot yet
#: satisfy is noise.
MECHANISMS: dict[str, dict[str, Any]] = {
    "snap": {
        "demands_relation": "an engagement-depth tolerance relation",
        "deferred": "a flexing member (needs L3 solids)",
    },
    # threaded FASTENING — not the 'screw' kinematic class (helical pair).
    # The fastener is bought; the clearance holes it stamps into the
    # members it passes through, and the grip stack-up that says whether
    # it is long enough, are :mod:`precis_se.fasten` (rung 3).
    "screw": {"demands_relation": None, "demands_bom": "the fastener"},
    "press": {
        "demands_relation": "an interference tolerance relation",
    },
    # adjustable friction clamp (seatpost, collar): held by normal force,
    # releasable — not an interference fit, so no tolerance relation and
    # no press/snap interference rule (no capacity model: advisory only).
    "clamp": {"demands_relation": None},
    "key": {"demands_relation": None},
    "magnet": {"demands_relation": None, "demands_bom": "the magnet(s)"},
    "bearing": {
        "demands_relation": "bore/OD tolerance relations",
        "demands_bom": "the bearing",
    },
    "bond": {"demands_relation": None},  # atomic scale: one covalent bond
    "integral": {"demands_relation": None},  # print-in-place, same body
    # two bodies made ONE at the interface — weld, braze/solder,
    # solvent-weld (gr516957 vocabulary gap). Realizes 'rigid' only: a
    # fused joint permits no motion. The filler is a process consumable
    # (weld wire, flux), not a bought part the joint names — no BOM
    # demand, though a solder/braze alloy can still be declared as one.
    "fuse": {"demands_relation": None},
    # a cured glue film between the members — 'rigid' only (bond's macro
    # counterpart: bond is one covalent bond at the atomic scale). The
    # adhesive IS the bought article — which glue is the joint's
    # decision, so it earns the BOM demand.
    "adhesive": {"demands_relation": None, "demands_bom": "the adhesive"},
    # a set rivet clamps the members — 'rigid' only; a pin meant to
    # articulate is 'pin', not a rivet. Bought fastener.
    "rivet": {"demands_relation": None, "demands_bom": "the rivet(s)"},
    # a dowel/clevis/hinge pin — 'rigid' when it fixes the pair (dowel,
    # cross-pin), 'revolute' when it IS the hinge axis (pin hinge,
    # pin-and-clip). Bought hardware.
    "pin": {"demands_relation": None, "demands_bom": "the pin(s)"},
    # a spring part (compression/extension/torsion/flexure): typed
    # params.spring carries stiffness, preload and travel.
    "spring": {"demands_relation": None},
    # the article realizing an axial tie — a cable joint with nothing to
    # buy is a drawing, not rigging (two-axis rule: the mechanism names
    # the physical article, the class names what it does).
    "cable": {"demands_relation": None, "demands_bom": "the cable / wire rope"},
    # a threaded rod tensioned by a nipple / turnbuckle (spoke, tie-rod):
    # the tensioning part is what creates the preload, so the BOM demand
    # names it rather than a cable (gr334786).
    "tensioner": {
        "demands_relation": None,
        "demands_bom": "the threaded rod and its tensioning nipple / turnbuckle",
    },
}

#: Standard bicycle spoke thread: 2.0 / 2.2 mm (14g / 15g) spokes and their
#: nipples are 56 TPI, so the pitch is 25.4 / 56 = 0.4536 mm per turn. A
#: joint's ``thread_pitch`` param (metres) overrides it for other threads.
SPOKE_THREAD_PITCH_M: float = 0.0254 / 56


def nipple_turns(params: dict[str, Any]) -> dict[str, float] | None:
    """The assembly tensioning instruction for an axial joint's ``params``:
    ``{'extension_m', 'pitch_m', 'turns'}`` where the member is stretched
    ``preload / rate`` metres beyond its free length and one nipple turn
    takes up one thread pitch (``turns = extension / pitch``). ``None``
    when ``preload`` or ``rate`` is missing (no instruction to give)."""
    preload = params.get("preload")
    rate = params.get("rate")
    if preload is None or rate is None or rate <= 0:
        return None
    pitch = params.get("thread_pitch", SPOKE_THREAD_PITCH_M)
    extension = preload / rate
    return {"extension_m": extension, "pitch_m": pitch, "turns": extension / pitch}


_JOINT_KEYS = frozenset({"class", "axis", "mechanism", "params"})


def render_vocabulary() -> str:
    """``view='joints'`` — the legal joint vocabulary generated from
    :data:`KINEMATIC_CLASSES` / :data:`AXIS_CLASSES` /
    :data:`MECHANISMS` / :data:`RANGE_CLASSES` (gr518167): the same
    tables ``connect``/``set_joint`` vet against, so the listing cannot
    drift from what is accepted."""
    out = ["kinematic classes (joint 'class' — what motion is permitted):"]
    for klass in sorted(KINEMATIC_CLASSES):
        axis = " — takes 'axis'" if klass in AXIS_CLASSES else ""
        out.append(f"  {klass}: {KINEMATIC_CLASSES[klass]}{axis}")
    out.append("mechanisms (joint 'mechanism' — how it is realized):")
    for mech in sorted(MECHANISMS):
        m = MECHANISMS[mech]
        demands = []
        if m.get("demands_relation"):
            demands.append(f"needs {m['demands_relation']}")
        if m.get("demands_bom"):
            demands.append(f"needs a BOM line for {m['demands_bom']}")
        out.append(f"  {mech}" + (f" — {'; '.join(demands)}" if demands else ""))
    out.append(
        "contract params: 'range'/'moves'/'samples' declare the travel of "
        f"a {'|'.join(sorted(RANGE_CLASSES))} joint (swept for "
        "collisions); 'fit_class'/'lead'/'thread_strategy'/'counterbore' "
        "shape a screw fastening; 'axial' takes free_length/rate/"
        "tension_capacity/compression_capacity/preload/thread_pitch; "
        "a screw joint's load sharing takes rate/member_rate/preload/"
        "tension_capacity/shear_capacity; "
        "spring mechanism takes params.spring={kind, stiffness, preload?, "
        "travel: [min,max]}; the rest of 'params' is open and descriptive"
    )
    out.append(
        "spring: stiffness in N/m (axial/prismatic) or N·m/rad (revolute); "
        "preload in N or N·m respectively. Travel is measured from the "
        "authored pose in m or rad. Axial preload is tension-positive; "
        "prismatic/revolute preload and joint force/torque use the world-axis sign. "
        "Stability checks the equilibrium travel; the bounds do not add stop reactions."
    )
    out.append(
        "write: connect/set_joint joint={'class': <class>, 'axis'?: "
        "[x,y,z], 'mechanism'?: <mechanism>, 'params'?: {...}}"
    )
    return "\n".join(out)


class JointError(ValueError):
    """A malformed joint payload (bad class/mechanism/axis/keys)."""


def validate_joint(raw: dict[str, Any]) -> dict[str, Any]:
    """Vet a joint dict into its stored shape, raising :class:`JointError`
    with the legal vocabulary on any miss. Axis normalizes to unit length
    (zero rejected); ``axis`` on a non-axis class is rejected — an axis on
    ``rigid`` or ``ball`` would be a silently meaningless facet."""
    unknown = set(raw) - _JOINT_KEYS
    if unknown:
        raise JointError(
            f"unknown joint key(s): {', '.join(sorted(unknown))} — a joint "
            "is {'class', 'axis'?, 'mechanism'?, 'params'?}. NOTE: "
            "couplings between separately-mounted parts (gear/rack/belt "
            "ratios) are not yet representable — a ratio stored under "
            "'params' is kept but consumed by nothing; note the intent in "
            "'desc'/'reason' prose instead of relying on it"
        )
    klass = str(raw.get("class") or "").strip()
    if klass not in KINEMATIC_CLASSES:
        known = " | ".join(sorted(KINEMATIC_CLASSES))
        raise JointError(f"joint 'class' must be one of {known}; got {klass!r}")
    out: dict[str, Any] = {"class": klass}
    axis_raw = raw.get("axis")
    if axis_raw is not None:
        if klass not in AXIS_CLASSES:
            raise JointError(
                f"joint class {klass!r} takes no 'axis' — only "
                f"{' | '.join(sorted(AXIS_CLASSES))} have one"
            )
        try:
            axis = [float(x) for x in axis_raw]
        except (TypeError, ValueError) as exc:
            raise JointError(
                f"joint 'axis' must be a 3-vector [x, y, z], got {axis_raw!r}"
            ) from exc
        if len(axis) != 3:
            raise JointError(
                f"joint 'axis' must be a 3-vector [x, y, z], got {axis_raw!r}"
            )
        norm = math.sqrt(sum(x * x for x in axis))
        if norm == 0.0:
            raise JointError("joint 'axis' must be a nonzero vector")
        out["axis"] = [x / norm for x in axis]
    mech_raw = raw.get("mechanism")
    if mech_raw is not None:
        mech = str(mech_raw).strip()
        if mech not in MECHANISMS:
            known = " | ".join(sorted(MECHANISMS))
            raise JointError(f"joint 'mechanism' must be one of {known}; got {mech!r}")
        out["mechanism"] = mech
    params_raw = raw.get("params")
    if params_raw is not None:
        if not isinstance(params_raw, dict):
            raise JointError(
                f"joint 'params' must be a JSON object, got {params_raw!r}"
            )
        if params_raw:
            out["params"] = _vet_params(dict(params_raw), klass)
    if "range" in out.get("params", {}) and "axis" not in out:
        raise JointError(
            f"joint param 'range' needs the joint's 'axis' — a {klass} joint "
            "with no axis has no direction to sweep along/about"
        )
    params = out.get("params", {})
    if out.get("mechanism") == "spring":
        try:
            spring = Spring.parse(params.get("spring"), klass)
        except ValueError as exc:
            raise JointError(str(exc)) from exc
        for key in ("rate", "preload", "free_length"):
            if key in params:
                raise JointError(
                    f"spring parameters replace the separate joint param {key!r}"
                )
        if klass != "axial" and not all(math.isfinite(x) for x in out.get("axis", ())):
            raise JointError("spring joint needs a finite axis")
        if klass != "axial" and not any(out.get("axis", ())):
            raise JointError("spring joint needs a nonzero axis")
        if spring.kind in AXIAL_ROLES:
            inactive = (
                "tension_capacity"
                if spring.kind == "compression"
                else "compression_capacity"
            )
            active = (
                "compression_capacity"
                if spring.kind == "compression"
                else "tension_capacity"
            )
            if params.get(inactive) not in (0, None) or params.get(active) == 0:
                raise JointError(f"capacity pair conflicts with {spring.kind} spring")
        params["spring"] = spring.payload()
    if klass == "axial":
        tension = params.get("tension_capacity")
        compression = params.get("compression_capacity")
        if tension == 0.0 and compression == 0.0:
            raise JointError(
                "an axial member with tension_capacity 0 AND "
                "compression_capacity 0 carries nothing — a tie has "
                "compression_capacity 0, a strut tension_capacity 0, a "
                "slender rod both > 0"
            )
    return out


#: Classes whose ``params.range`` the joint sweep consumes
#: (:mod:`precis_se.kinematics_drc`): radians for ``revolute``, metres for
#: ``prismatic``. ``cylindrical`` (rotation AND slide) is out of v1.
RANGE_CLASSES: dict[str, str] = {"revolute": "radians", "prismatic": "metres"}

#: ``params.samples`` when a ``range`` names none — evenly spaced over
#: ``[lo, hi]``, endpoints included.
DEFAULT_RANGE_SAMPLES = 9


def _vet_range(params: dict[str, Any], klass: str) -> None:
    """``range: [lo, hi]`` + ``moves`` (the moving end's block) + optional
    ``samples`` (int ≥ 2) — the joint's declared continuous travel, as
    displacements from the authored pose, checked for collisions by
    :mod:`precis_se.kinematics_drc`'s sweep. That ``moves`` names one of
    the connect's two ends is checked by the connect/set_joint ops, which
    know the ends (this schema sees the joint alone)."""
    rng = params.get("range")
    if rng is None:
        for orphan in ("samples", "moves"):
            if orphan in params:
                raise JointError(
                    f"joint param {orphan!r} needs a 'range' — it describes "
                    "the sweep over that range, and means nothing alone"
                )
        return
    if klass not in RANGE_CLASSES:
        raise JointError(
            f"joint param 'range' is only taken by "
            f"{' | '.join(sorted(RANGE_CLASSES))} joints (got class {klass!r}) "
            "— it is the travel the joint sweep checks for collisions"
        )
    unit = RANGE_CLASSES[klass]
    try:
        lo, hi = (float(x) for x in rng)
    except (TypeError, ValueError) as exc:
        raise JointError(
            f"joint param 'range' must be [lo, hi] ({unit}), got {rng!r}"
        ) from exc
    if not (math.isfinite(lo) and math.isfinite(hi)) or lo >= hi:
        raise JointError(
            f"joint param 'range' must be [lo, hi] with lo < hi ({unit}), got {rng!r}"
        )
    params["range"] = [lo, hi]
    moves = params.get("moves")
    if not isinstance(moves, str) or not moves.strip():
        raise JointError(
            "joint param 'range' needs 'moves': the block (one of the "
            "connect's two ends) that turns/slides through the range — a "
            f"connect is an unordered pair, so the sweep cannot guess; got {moves!r}"
        )
    params["moves"] = moves.strip()
    samples = params.get("samples")
    if samples is None:
        return
    is_int = isinstance(samples, int) and not isinstance(samples, bool)
    if isinstance(samples, float) and samples.is_integer():
        samples, is_int = int(samples), True
    if not is_int or samples < 2:
        raise JointError(
            f"joint param 'samples' must be an integer ≥ 2 (default "
            f"{DEFAULT_RANGE_SAMPLES}, endpoints included), got "
            f"{params.get('samples')!r}"
        )
    params["samples"] = samples


def _vet_params(params: dict[str, Any], klass: str) -> dict[str, Any]:
    """Check the contract-classed params (module docstring, plus the
    sweep's ``range``/``samples``) and pass everything else through
    untouched. Absent is always fine — a joint
    that names no fit class gets the house default at read time, which is
    a *decision recorded once* rather than a number every consumer
    guesses."""
    _vet_range(params, klass)
    fit = params.get("fit_class")
    if fit is not None:
        known = core_fit_classes.classes()
        if not isinstance(fit, str) or fit.strip().lower() not in known:
            raise JointError(
                f"joint param 'fit_class' must be one of "
                f"{' | '.join(sorted(known))}; got {fit!r} — it picks the "
                "clearance hole a screw stamps into the members it passes "
                f"through (default: {core_fit_classes.default_class()!r})"
            )
        params["fit_class"] = fit.strip().lower()
    lead = params.get("lead")
    if lead is not None:
        try:
            lead_m = float(lead)
        except (TypeError, ValueError) as exc:
            raise JointError(
                f"joint param 'lead' must be a number > 0 (metres per "
                f"revolution), got {lead!r}"
            ) from exc
        if not math.isfinite(lead_m) or lead_m <= 0.0:
            raise JointError(
                f"joint param 'lead' must be a number > 0 (metres per "
                f"revolution), got {lead!r} — an M6 coarse thread is "
                "0.001, i.e. 1 mm of travel per turn"
            )
        params["lead"] = lead_m
    strategy = params.get("thread_strategy")
    if strategy is not None:
        allowed = core_thread_forming.STRATEGIES
        if not isinstance(strategy, str) or strategy.strip().lower() not in allowed:
            raise JointError(
                f"joint param 'thread_strategy' must be one of "
                f"{' | '.join(allowed)}; got {strategy!r} — it says what the "
                "screw threads INTO at the far end of the stack, which a "
                "printed member cannot be given a hole without"
            )
        params["thread_strategy"] = strategy.strip().lower()
    bore = params.get("counterbore")
    if bore is not None:
        if not isinstance(bore, bool):
            raise JointError(
                f"joint param 'counterbore' must be true or false, got "
                f"{bore!r} — it asks a `screw` joint to bury the head in "
                "the first member rather than leave it standing proud "
                "(a countersunk head always gets its cone; this is for "
                "cap/pan/button heads, where burying it is a choice)"
            )
        params["counterbore"] = bore
    # Stiffness/capacity params (contract-classed): the 'axial' member
    # vocabulary consumed by precis_se.stability, and the bolted-joint
    # load-sharing vocabulary consumed by precis_se.bolt_group on a
    # 'screw'-mechanism joint ('rate' is the bolt's own stiffness,
    # 'member_rate' the clamped stack's, 'shear_capacity' the bolt's
    # shear margin). Sign convention: member force tension-positive,
    # so 'preload' may be negative (a strut is pre-compressed); the
    # capacities are magnitudes ≥ 0.
    for key, unit, allow_zero in (
        ("free_length", "metres", False),
        ("rate", "N/m", False),
        ("member_rate", "N/m", False),
        ("tension_capacity", "newtons", True),
        ("compression_capacity", "newtons", True),
        ("shear_capacity", "newtons", True),
    ):
        val = params.get(key)
        if val is None:
            continue
        try:
            num = float(val)
        except (TypeError, ValueError) as exc:
            raise JointError(
                f"joint param {key!r} must be a number ({unit}), got {val!r}"
            ) from exc
        floor_ok = num >= 0.0 if allow_zero else num > 0.0
        if not math.isfinite(num) or not floor_ok:
            bound = "≥ 0" if allow_zero else "> 0"
            raise JointError(
                f"joint param {key!r} must be a number {bound} ({unit}), got {val!r}"
            )
        params[key] = num
    preload = params.get("preload")
    if preload is not None:
        try:
            preload_n = float(preload)
        except (TypeError, ValueError) as exc:
            raise JointError(
                f"joint param 'preload' must be a number (newtons, "
                f"tension-positive), got {preload!r}"
            ) from exc
        if not math.isfinite(preload_n):
            raise JointError(
                f"joint param 'preload' must be a finite number (newtons, "
                f"tension-positive), got {preload!r}"
            )
        params["preload"] = preload_n
    pitch = params.get("thread_pitch")
    if pitch is not None:
        try:
            pitch_m = float(pitch)
        except (TypeError, ValueError) as exc:
            raise JointError(
                f"joint param 'thread_pitch' must be a number > 0 (metres "
                f"per turn), got {pitch!r}"
            ) from exc
        if not math.isfinite(pitch_m) or pitch_m <= 0.0:
            raise JointError(
                f"joint param 'thread_pitch' must be a number > 0 (metres "
                f"per turn), got {pitch!r} — the default spoke thread "
                "(56 TPI) is 0.0004536, i.e. 0.4536 mm per turn"
            )
        params["thread_pitch"] = pitch_m
    leaf = params.get("leaf")
    if leaf is not None:
        # contract-classed (gr516958 S0): records which design-tree leaf
        # the connect realises — the walk's decision. The vocabulary is
        # the generated design_rules.json export, never the live graph.
        leaves = core_design_tree.leaf_ids()
        if not isinstance(leaf, str) or leaf not in leaves:
            # finding is a numeric kind — a slug can't carry the leaf id,
            # so the lookup hint searches on the imported meta.dtree.id.
            nearest = (
                difflib.get_close_matches(str(leaf), sorted(leaves), n=10, cutoff=0.0)
                if isinstance(leaf, str)
                else sorted(leaves)[:10]
            )
            raise JointError(
                f"joint param 'leaf' must name a design-tree leaf, got "
                f"{leaf!r}; options: "
                f"{', '.join(nearest) or '(none — design_rules.json has no leaves)'}"
                f"; next: the leaf is a finding's meta.dtree.id — "
                f"{render_verb('search', 'finding', q=leaf)} to find the ref the "
                "walk landed on, or omit 'leaf' and let DRC report the "
                "connect as undeclared"
            )
        params["leaf"] = leaf
    return params


#: Registered objective (loads) keys — the kind-neutral vocabulary, real
#: units (se-kind.md L2 "Loads"; the pcb objectives posture: intent as
#: physics). Value shape is checked per key by :func:`validate_objectives`.
OBJECTIVE_KEYS: dict[str, str] = {
    "force": "force vector [x, y, z], newtons",
    "torque": "torque vector [x, y, z], newton-metres",
    "duty": "prose duty description ('pushed around a workshop daily')",
    "cycles": "expected load cycles (number ≥ 0)",
    "role": "atomic mode: the capability both ports of a kind='bond' "
    "connect must afford, overriding the default 'covalent' (connects "
    "only)",
    "fixed": "support: true (x, y, z) or a subset list from "
    "'x'|'y'|'z'|'rx'|'ry'|'rz'; pins the block's point on its rigid body, "
    "x+y+z on a body's only support clamps it (blocks only; read by "
    "view='stability')",
    "pinned": "true keeps the block's rotations free where its 'fixed' "
    "x+y+z would clamp it — a ball joint (blocks only; read by "
    "view='stability')",
}


def _vector_hint(key: str, value: Any) -> str:
    """A copy-pasteable example, appended to the ``must be a 3-vector``
    error, when the offending value is a bare number (gr332020) — the
    common slip is passing the load's magnitude instead of a vector along
    an axis. Empty for anything else; a non-numeric offender's type is
    already named by the surrounding message."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return ""
    mag = abs(value)
    mag_str = str(int(mag)) if float(mag).is_integer() else str(mag)
    if key == "force":
        return f" — a downward {mag_str} N load is [0, 0, -{mag_str}]"
    if key == "torque":
        return f" — an {mag_str} N·m moment about z is [0, 0, {mag_str}]"
    return ""


def validate_objectives(raw: dict[str, Any]) -> dict[str, Any]:
    """Vet a loads/objectives dict into its stored shape. Unknown keys are
    rejected loudly (write time); stored strays surface via DRC instead."""
    unknown = set(raw) - set(OBJECTIVE_KEYS)
    if unknown:
        known = ", ".join(f"{k} ({v})" for k, v in sorted(OBJECTIVE_KEYS.items()))
        raise JointError(
            f"unknown objective key(s): {', '.join(sorted(unknown))} — "
            f"registered keys: {known}"
        )
    out: dict[str, Any] = {}
    for key in ("force", "torque"):
        if raw.get(key) is not None:
            try:
                vec = [float(x) for x in raw[key]]
            except (TypeError, ValueError) as exc:
                raise JointError(
                    f"objective {key!r} must be a 3-vector, got {raw[key]!r}"
                    f"{_vector_hint(key, raw[key])}"
                ) from exc
            if len(vec) != 3:
                raise JointError(
                    f"objective {key!r} must be a 3-vector, got {raw[key]!r}"
                    f"{_vector_hint(key, raw[key])}"
                )
            out[key] = vec
    if raw.get("duty") is not None:
        duty = str(raw["duty"]).strip()
        if duty:
            out["duty"] = duty
    if raw.get("cycles") is not None:
        try:
            cycles = float(raw["cycles"])
        except (TypeError, ValueError) as exc:
            raise JointError(
                f"objective 'cycles' must be a number ≥ 0, got {raw['cycles']!r}"
            ) from exc
        if not math.isfinite(cycles) or cycles < 0:
            raise JointError(
                f"objective 'cycles' must be a number ≥ 0, got {raw['cycles']!r}"
            )
        out["cycles"] = cycles
    if raw.get("fixed") is not None:
        out["fixed"] = _vet_fixed(raw["fixed"])
    if raw.get("pinned") is not None:
        # stored as given, false included, so a set_load merge can unset it
        if not isinstance(raw["pinned"], bool):
            raise JointError(
                f"objective 'pinned' must be true or false, got {raw['pinned']!r}"
            )
        out["pinned"] = raw["pinned"]
    if raw.get("role") is not None:
        role = str(raw["role"]).strip()
        if not role:
            raise JointError(
                "objective 'role' must name a non-empty capability both "
                "ports afford (omit the key for the default 'covalent')"
            )
        out["role"] = role
    return out


def _vet_fixed(raw: Any) -> list[str]:
    """Normalize the ``fixed`` support declaration to an axis list in
    ``x y z rx ry rz`` order. ``True`` means all three translations; a list
    names a subset of the translations and body rotations ``rx/ry/rz``.
    ``False``/empty is rejected — an unsupported block just omits the key."""
    order = ("x", "y", "z", "rx", "ry", "rz")
    if raw is True:
        return ["x", "y", "z"]
    if isinstance(raw, (list, tuple)):
        axes = {str(a).strip().lower() for a in raw}
        if axes and axes <= set(order):
            return [a for a in order if a in axes]
    raise JointError(
        f"objective 'fixed' must be true or a non-empty subset of "
        f"['x','y','z','rx','ry','rz'], got {raw!r} — omit the key for an "
        "unsupported block"
    )
