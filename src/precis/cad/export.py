"""CAD export. Export is the *only* place geometry leaves
the analytic IR. Three routes, in order of fidelity vs weight:

1. :func:`to_openscad` — pure text, **zero dependencies**. The agent- and
   human-readable form; drop it into the OpenSCAD GUI. Always available.
   Honours both prim payloads analytically: a drafted ``box``/``cyl``
   renders through ``linear_extrude(scale=…)``/``cylinder(r1≠r2)``, and a
   rounded leaf renders as ``minkowski()`` of its shrunk body with a
   sphere (the exact SDF offset; a non-convex roundable keeps its sharp
   leaf under a ``// WARNING:`` header line instead of lying).
2. :func:`export_mesh` — **printable** STL / 3MF. Tessellates each
   primitive (:mod:`precis.cad.tessellate`), folds the boolean DAG with
   ``manifold3d`` (the same robust CSG kernel OpenSCAD uses, in-process —
   no external binary), then precis hand-writes the mesh. Gated on the
   ``[cad-export]`` extra (:func:`manifold_available`). A design with a
   rounded leaf (``rd``) or a blended union (``blend:``) has no analytic
   tessellation, so :func:`needs_field_backend` routes it through the
   **field backend** instead (:mod:`precis.cad.fieldmesh`: narrow-band
   marching cubes over the exact folded SDF, at ``pitch=``); a design
   without either takes the analytic route byte-for-byte as before. A
   sampled-field leaf (``field:<sha>``, slice 2) takes the same backend —
   it has no tessellation at all.
3. :func:`export_step` — **exact** STEP (ISO 10303) B-rep interchange for
   mechanical CAD. A mesh kernel fundamentally cannot emit STEP, so this
   delegates to the OpenCASCADE backend (:mod:`precis.cad._occt`), gated
   on the heavy ``[cad-step]`` extra (:func:`step_available`).

The design / probe loop needs none of this — meshing happens here and
nowhere else.

A written 3MF carries model-level ``Title`` / ``Application`` /
``CreationDate`` metadata, plus ``precis:scale_factor`` when the private
writer is explicitly scaled. Plain exports omit ``Metadata/`` and slicer
project settings. The ``density-3mf`` view adds
``Metadata/model_settings.config`` for OrcaSlicer sparse-infill modifiers.
:func:`precis.cad.mesh_check.package_findings` checks the core 3MF parts.
"""

from __future__ import annotations

import math
import struct
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape, quoteattr

import numpy as np

from precis.cad.dsl import (
    DRAFT_KEY,
    FIELD_ALIAS,
    PULL_KEYS,
    RELIEF_ALIAS,
    ROUND_KEY,
    ROUNDABLE,
    ShapeSpec,
    draft_cyl_ends,
    format_spec,
    parse,
    shrunk,
)
from precis.cad.fieldmesh import FieldMeshError, field_mesh, snap_lo
from precis.cad.fold import Diff, Expr, Inter, Union
from precis.cad.graph import Design
from precis.cad.relate import _bounds, _positive_bounds, component_sdf_np
from precis.cad.scene import (
    LinearPattern,
    NodeSpec,
    PolarPattern,
    SceneSpec,
    _node_xform,
    _pattern_transforms,
    build_design,
)
from precis.cad.tessellate import design_aabb, halfspace_clamp_params, node_meshes
from precis.cad.vec import Transform, Vec3, as_vec3

#: Facet resolution for curved primitives in the exported mesh.
_FN = 64

#: Internal storage/geometry is SI metres (the cad kernel is unit-agnostic
#: float64 — see ``dsl``/``scene`` module docstrings); every export format
#: below (OpenSCAD, STL, 3MF, STEP) declares millimetres by convention —
#: downstream slicers/CAM tooling assume it. This is the *one* place that
#: conversion happens, right at the outbound boundary.
_MM_PER_M = 1000.0

#: Shape-DSL param keys that are never a length — never rescaled.
#: ``relief:``'s ``s`` (sign), ``k`` (slide count) and ``a``/``p``/``t``
#: (radians) join ``n``, the prim draft payload (``draft`` radians,
#: ``pull*`` axis signs) and chamfer's ``angle``.
_NON_LENGTH_KEYS = frozenset(
    {"n", "angle", "s", "k", "a", "p", "t", DRAFT_KEY, *PULL_KEYS}
)

#: Field-backend pitch when the caller passes none: this fraction of the
#: design's AABB diagonal (≈ 0.27 mm on a 40×20×10 mm part). Callers with
#: a real process resolution pass ``pitch=`` explicitly — the cad handler
#: from ``args.pitch``/``layer_height``, se from the house layer height.
FIELD_PITCH_DIAG_FRACTION = 1.0 / 256.0


def _scaled_for_export(spec: SceneSpec) -> SceneSpec:
    """A copy of ``spec`` with every length rescaled metres → millimetres.

    ``spec`` here is always a fully expanded design (``use:``/``part:``
    nodes already resolved to plain shape nodes by the handler's
    ``_expand``), so every node's ``config`` is a canonical/storage-mode
    mini-DSL string — bare SI-metre numbers. Counts (``n``) and angles
    (``rot``, chamfer's ``angle``) are dimensionless/angular and pass
    through unchanged; only lengths scale.
    """
    scaled_nodes = []
    for node in spec.nodes:
        node_spec = parse(node.config)
        mm_params = {
            key: (value * _MM_PER_M if key not in _NON_LENGTH_KEYS else value)
            for key, value in node_spec.params.items()
        }
        mm_config = format_spec(replace(node_spec, params=mm_params))
        loc = (
            node.loc[0] * _MM_PER_M,
            node.loc[1] * _MM_PER_M,
            node.loc[2] * _MM_PER_M,
        )
        pattern = node.pattern
        if pattern is not None:
            if pattern["kind"] == "polar":
                pattern = PolarPattern(
                    kind="polar", n=pattern["n"], r=pattern["r"] * _MM_PER_M
                )
            else:
                pattern = LinearPattern(
                    kind="linear",
                    n=pattern["n"],
                    dx=pattern["dx"] * _MM_PER_M,
                    dy=pattern["dy"] * _MM_PER_M,
                    dz=pattern["dz"] * _MM_PER_M,
                )
        scaled_nodes.append(
            replace(
                node,
                config=mm_config,
                loc=loc,
                pattern=pattern,
                blend=node.blend * _MM_PER_M,
            )
        )
    # A field leaf's config is a content address — unit-free — but the grid
    # it names is in metres: scale it on the way through the loader.
    loader = spec.field_loader
    mm_loader = None if loader is None else (lambda ref: loader(ref).scaled(_MM_PER_M))
    return SceneSpec(
        nodes=scaled_nodes,
        components=list(spec.components),
        meta=dict(spec.meta),
        field_loader=mm_loader,
        # a relief map is normalized — no unit scaling on the loader
        hmap_loader=spec.hmap_loader,
    )


class ExportError(RuntimeError):
    """Export failed (missing backend extra, or the kernel errored)."""


# ===========================================================================
# 1. OpenSCAD source — pure, zero-dependency
# ===========================================================================


def _g(x: float) -> str:
    return f"{x:.6g}"


def _cube_scad(w: float, d: float, h: float) -> str:
    """OpenSCAD ``cube`` centred in x/y, base at local ``z=0`` — matches
    :func:`precis.cad.tessellate._box_mesh`'s convention."""
    return f"translate([{_g(-w / 2)},{_g(-d / 2)},0]) cube([{_g(w)},{_g(d)},{_g(h)}]);"


def _drafted_box_scad(p: dict[str, float]) -> str:
    """OpenSCAD for a drafted box: ``linear_extrude`` scales the square
    section from full size at the pull-far end to ``w − 2·h·tan(draft)``
    at the pull-near end (``pullz-1`` extrudes the small square up to
    full size instead — the same solid, no mirror needed)."""
    w, d, h = p["w"], p["d"], p["h"]
    ins = p["h"] * math.tan(p[DRAFT_KEY])
    if p.get("pullz", 1.0) > 0.0:
        return (
            f"linear_extrude(height={_g(h)}, scale=[{_g((w - 2 * ins) / w)},"
            f"{_g((d - 2 * ins) / d)}]) square([{_g(w)},{_g(d)}], center=true);"
        )
    sw, sd = w - 2.0 * ins, d - 2.0 * ins
    return (
        f"linear_extrude(height={_g(h)}, scale=[{_g(w / sw)},{_g(d / sd)}]) "
        f"square([{_g(sw)},{_g(sd)}], center=true);"
    )


def _scad_primitive(config: str) -> str:
    """OpenSCAD primitive for a ``config`` string, in its local frame."""
    spec = parse(config)
    a, p = spec.alias, spec.params
    if a == "box":
        if DRAFT_KEY in p:
            return _drafted_box_scad(p)
        return _cube_scad(p["w"], p["d"], p["h"])
    if a == "cyl":
        if DRAFT_KEY in p:
            rb, rt = draft_cyl_ends(p)
            return f"cylinder(h={_g(p['h'])}, r1={_g(rb)}, r2={_g(rt)}, $fn={_FN});"
        return f"cylinder(h={_g(p['h'])}, r={_g(p['r'])}, $fn={_FN});"
    if a == "cone":
        return f"cylinder(h={_g(p['h'])}, r1={_g(p['r'])}, r2=0, $fn={_FN});"
    if a == "tcone":
        return (
            f"cylinder(h={_g(p['h'])}, r1={_g(p['rb'])}, r2={_g(p['rt'])}, $fn={_FN});"
        )
    if a == "sphere":
        return f"sphere(r={_g(p['r'])}, $fn={_FN});"
    if a == "hex":
        return f"cylinder(h={_g(p['h'])}, r={_g(p['r'])}, $fn=6);"
    if a == "ngon":
        return f"cylinder(h={_g(p['h'])}, r={_g(p['r'])}, $fn={int(p['n'])});"
    if a == "frustum":
        return (
            f"cylinder(h={_g(p['h'])}, r1={_g(p['rb'])}, r2={_g(p['rt'])}, "
            f"$fn={int(p['n'])});"
        )
    if a == "pyramid":
        return f"cylinder(h={_g(p['h'])}, r1={_g(p['r'])}, r2=0, $fn={int(p['n'])});"
    if a == "torus":
        return (
            f"rotate_extrude($fn={_FN}) translate([{_g(p['R'])},0,0]) "
            f"circle(r={_g(p['r'])}, $fn={_FN});"
        )
    if a == FIELD_ALIAS:
        raise ExportError(
            "a sampled field leaf has no OpenSCAD form — export stl/3mf (the "
            "field backend meshes it) instead"
        )
    if a == RELIEF_ALIAS:
        raise ExportError(
            "a relief leaf has no OpenSCAD form — export stl/3mf (the field "
            "backend meshes it) instead"
        )
    raise ExportError(f"shape {a!r} has no OpenSCAD export")


def _leaf_scad(node: NodeSpec, shape: ShapeSpec, warnings: list[str]) -> str:
    """OpenSCAD for one leaf, honouring ``rd``.

    The kernel rounds by shrinking the shape by ``rd`` on every side and
    offsetting the field back out by ``rd`` (``Rounded`` — see
    :func:`precis.cad.dsl.build`); for a convex leaf that offset is exactly
    the Minkowski sum with a ball of radius ``rd``, which OpenSCAD spells
    ``minkowski()``. The shrunk body is lifted by ``rd`` on local ``+z``
    (``Rounded.lift``) so the rounded solid's base stays at ``z=0``.

    A leaf that is not convex can't take the Minkowski shortcut — the sum
    with a ball over-fills concavities. Today every ``rd``-accepting alias
    (:data:`~precis.cad.dsl.ROUNDABLE`) is convex, so the fallback is
    defensive: keep the sharp leaf and record a warning rather than emit
    a silently wrong solid.
    """
    rd = shape.params.get(ROUND_KEY)
    if rd is None:
        return _scad_primitive(node.config)
    if shape.alias in ROUNDABLE:
        inner = _scad_primitive(
            format_spec(ShapeSpec(shape.alias, shrunk(shape.alias, shape.params)))
        )
        return (
            "minkowski() {\n"
            f"  translate([0,0,{_g(rd)}]) {inner}\n"
            f"  sphere(r={_g(rd)}, $fn={_FN});\n"
            "}"
        )
    warnings.append(
        f"{node.name} ({node.config}): rd={_g(rd)} dropped — {shape.alias} "
        "is not convex, so this .scad shows the SHARP solid; stl/3mf "
        "(the field backend) renders the true round"
    )
    sharp = ShapeSpec(
        shape.alias, {k: v for k, v in shape.params.items() if k != ROUND_KEY}
    )
    return _scad_primitive(format_spec(sharp))


def _multmatrix(xf: Transform) -> str:
    rows = []
    for i in range(3):
        rows.append(
            f"[{_g(float(xf.R[i, 0]))},{_g(float(xf.R[i, 1]))},"
            f"{_g(float(xf.R[i, 2]))},{_g(float(xf.t[i]))}]"
        )
    rows.append("[0,0,0,1]")
    return "multmatrix([" + ",".join(rows) + "])"


def _node_scad(
    node: NodeSpec, aabb: tuple[Vec3, Vec3] | None, warnings: list[str]
) -> str:
    shape = parse(node.config)
    if shape.alias == "chamfer":
        # unbounded half-space — clamp to a box covering the design (see
        # tessellate.halfspace_clamp_params); `aabb` is always present here
        # because `to_openscad` only computes it when the design has a
        # chamfer node in the first place.
        assert aabb is not None
        placements = [
            f"{_multmatrix(xf)} {_cube_scad(w, d, h)}"
            for w, d, h, xf in halfspace_clamp_params(node, aabb)
        ]
        if len(placements) == 1:
            return placements[0]
        return "union() {\n  " + "\n  ".join(placements) + "\n}"
    prim = _leaf_scad(node, shape, warnings)
    if node.pattern is not None:
        placements = [f"{_multmatrix(xf)} {prim}" for xf in _pattern_transforms(node)]
        return "union() {\n  " + "\n  ".join(placements) + "\n}"
    return f"{_multmatrix(_node_xform(node.loc, node.rot))} {prim}"


def _indent(text: str, n: int = 2) -> str:
    pad = " " * n
    return "\n".join(pad + line for line in text.splitlines())


def _component_scad(
    nodes: list[NodeSpec], aabb: tuple[Vec3, Vec3] | None, warnings: list[str]
) -> str:
    cur: str | None = None
    for node in nodes:
        snippet = _node_scad(node, aabb, warnings)
        if cur is None:
            cur = snippet
        elif node.op == "add":
            cur = "union() {\n" + _indent(cur) + "\n" + _indent(snippet) + "\n}"
        elif node.op == "cut":
            cur = "difference() {\n" + _indent(cur) + "\n" + _indent(snippet) + "\n}"
        elif node.op == "intersect":
            cur = "intersection() {\n" + _indent(cur) + "\n" + _indent(snippet) + "\n}"
    return cur or ""


def _by_component(spec: SceneSpec) -> dict[str, list[NodeSpec]]:
    by_comp: dict[str, list[NodeSpec]] = {}
    for node in spec.nodes:
        by_comp.setdefault(node.component, []).append(node)
    return by_comp


def to_openscad(spec: SceneSpec, *, name: str = "design") -> str:
    """Render a :class:`SceneSpec` to OpenSCAD source (assembly = union of
    each component's folded solid).

    A rounded leaf (``rd``) exports as ``minkowski() { <shrunk leaf>;
    sphere(r=rd) }`` — the exact SDF offset for a convex solid. A rounded
    leaf that is not convex keeps its sharp solid and adds a
    ``// WARNING:`` comment under the header (the scad text is the only
    channel both callers return). A drafted ``box``/``cyl`` exports through
    ``linear_extrude(scale=…)``/``cylinder(r1≠r2)`` — exact, analytic."""
    spec = _scaled_for_export(spec)
    warnings: list[str] = []
    # A chamfer node needs the design's AABB to clamp its unbounded
    # half-space to a finite cube (see tessellate.halfspace_clamp_params);
    # only pay for building the kernel Design when one is actually present.
    has_chamfer = any(parse(n.config).alias == "chamfer" for n in spec.nodes)
    aabb = design_aabb(spec) if has_chamfer else None
    by_comp = _by_component(spec)
    blocks = []
    for comp in spec.components:
        if comp not in by_comp:
            continue
        body = _component_scad(by_comp[comp], aabb, warnings)
        if body:
            blocks.append(f"// component {comp}\n{body}")

    head = f"// {name} — generated by precis cad; units = mm\n$fn = {_FN};\n"
    for warning in warnings:
        head += f"// WARNING: {warning}\n"
    if not blocks:
        return head + "// (empty design)\n"
    if len(blocks) == 1:
        return head + blocks[0] + "\n"
    joined = "\n".join(_indent(b) for b in blocks)
    return head + "union() {\n" + joined + "\n}\n"


# ===========================================================================
# 2. Printable mesh — manifold3d CSG + hand-written STL / 3MF
# ===========================================================================


def manifold_available() -> bool:
    """True iff the ``manifold3d`` CSG backend (``[cad-export]``) is installed."""
    try:
        import manifold3d  # noqa: F401
    except Exception:
        return False
    return True


def _to_manifold(verts: np.ndarray, tris: np.ndarray) -> Any:
    import manifold3d as m3d

    mesh = m3d.Mesh(
        vert_properties=verts.astype(np.float32),
        tri_verts=tris.astype(np.uint32),
    )
    return m3d.Manifold(mesh)


def _node_solid(node: NodeSpec, aabb: tuple[Vec3, Vec3] | None) -> Any:
    """A node's solid — the union of its pattern instances (or the one)."""
    parts = [_to_manifold(v, t) for v, t in node_meshes(node, aabb)]
    cur = parts[0]
    for p in parts[1:]:
        cur = cur + p  # manifold3d: + is union
    return cur


def _component_solids(spec: SceneSpec) -> list[tuple[str, Any]]:
    """Fold each component into its own ``manifold3d`` solid (per-component
    boolean DAG), **without** unioning across components — so an assembly
    keeps its parts distinct for the formats that can carry them (3MF)."""
    if not manifold_available():
        raise ExportError(
            "manifold3d not installed — mesh export needs it (core dep; "
            "broken venv?):  pip install --force-reinstall 'precis-mcp'"
        )
    has_chamfer = any(parse(n.config).alias == "chamfer" for n in spec.nodes)
    aabb = design_aabb(spec) if has_chamfer else None
    by_comp = _by_component(spec)
    out: list[tuple[str, Any]] = []
    for comp in spec.components:
        cur: Any | None = None
        for node in by_comp.get(comp, []):
            man = _node_solid(node, aabb)
            if cur is None:
                cur = man
            elif node.op == "add":
                cur = cur + man
            elif node.op == "cut":
                cur = cur - man
            elif node.op == "intersect":
                cur = cur ^ man  # manifold3d: ^ is intersection
        if cur is not None:
            out.append((comp, cur))
    if not out:
        raise ExportError("design has no solid geometry to export")
    return out


def _design_solid(spec: SceneSpec) -> Any:
    """The whole design as one welded ``manifold3d`` solid (union of every
    component) — used for STL, which has no concept of separate parts."""
    solids = _component_solids(spec)
    result = solids[0][1]
    for _name, c in solids[1:]:
        result = result + c
    return result


def _mesh_of(solid: object) -> tuple[np.ndarray, np.ndarray]:
    mesh = solid.to_mesh()  # type: ignore[attr-defined]
    verts = np.asarray(mesh.vert_properties, dtype=np.float64)[:, :3]
    tris = np.asarray(mesh.tri_verts, dtype=np.int64)
    if tris.size == 0:
        raise ExportError("the folded design produced an empty mesh")
    return verts, tris


# --- field backend: rd / blend designs -----------------------------------


def needs_field_backend(spec: SceneSpec) -> bool:
    """True iff ``spec`` (fully expanded — shape nodes only) carries a
    rounded leaf (``rd`` in a config), a blended union (``blend > 0``) or
    a sampled-field leaf (``field:``): the analytic tessellate + manifold3d
    fold cannot represent any of them, so :func:`export_mesh` and the
    shared mesh helpers take the sampled-field route
    (:mod:`precis.cad.fieldmesh`) instead."""
    for node in spec.nodes:
        if node.blend > 0.0:
            return True
        shape = parse(node.config)
        if shape.alias in (FIELD_ALIAS, RELIEF_ALIAS) or ROUND_KEY in shape.params:
            return True
    return False


def _field_pitch(design: Design, pitch: float | None) -> float:
    """The export pitch: the caller's, else :data:`FIELD_PITCH_DIAG_FRACTION`
    of the whole design's **positive-material** AABB diagonal (in the
    spec's own unit) — :func:`_positive_bounds`, not :func:`_bounds`, so an
    oversized subtractive tool (a huge cutting cylinder on a small part)
    can't inflate the box and starve a round of resolution."""
    if pitch is not None:
        if not pitch > 0.0:
            raise ExportError(f"pitch must be a positive length, got {pitch}")
        return float(pitch)
    box = _positive_bounds(design, design.whole())
    if box is None:
        raise ExportError("design has no bounded geometry to size a pitch from")
    return float(np.linalg.norm(box[1] - box[0])) * FIELD_PITCH_DIAG_FRACTION


def _field_grid_box(
    design: Design, spec: SceneSpec, comps: list[str]
) -> tuple[Vec3, Vec3] | None:
    """The ``(lo, hi)`` box :func:`_field_mesh_of` samples for ``comps``:
    the fold's full :func:`_bounds` — Diff cutters and Inter parts
    included, because the field IS evaluated out to the cutter's extent —
    grown by half the widest blend among the comps' nodes (a smooth-min
    adds material only inside the seam, never more than k/4 beyond the
    hard union; pad by k/2 so the band sees all of it). ``None`` when no
    named component resolves or the fold is unbounded — the cases
    :func:`_field_mesh_of` refuses; a caller sizing a grid ahead of
    meshing (the se viewer's cell cap) just gets no box."""
    exprs = [design.components[c] for c in comps if c in design.components]
    if not exprs:
        return None
    expr = exprs[0] if len(exprs) == 1 else Union(parts=tuple(exprs))
    box = _bounds(design, expr)
    if box is None:
        return None
    pad = 0.5 * max((n.blend for n in spec.nodes if n.component in comps), default=0.0)
    return box[0] - pad, box[1] + pad


def _field_mesh_of(
    design: Design,
    spec: SceneSpec,
    comps: list[str],
    pitch: float,
    name: str,
    lattice: tuple[int, float] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Mesh the (min-)union of components ``comps`` from the folded field.
    ``lattice = (axis, coord)`` puts a sample plane at ``axis = coord`` (the
    box's low corner snaps onto ``coord + k * pitch`` along that axis, the
    other axes keep the box corner) — how a flat cut at a known plane lands
    its first sample plane beside it instead of at a random phase."""
    exprs = [design.components[c] for c in comps if c in design.components]
    if not exprs:
        raise ExportError(f"{name}: no solid geometry to export")
    expr = exprs[0] if len(exprs) == 1 else Union(parts=tuple(exprs))
    box = _field_grid_box(design, spec, comps)
    if box is None:
        raise ExportError(f"{name}: unbounded — nothing finite to mesh")
    lo, hi = box
    if lattice is not None:
        origin = lo.copy()
        origin[lattice[0]] = lattice[1]
        lo = snap_lo(lo, origin, pitch)

    def sdf(pts: np.ndarray) -> np.ndarray:
        return component_sdf_np(design, expr, pts)

    try:
        return field_mesh(sdf, lo, hi, pitch, name=name)
    except FieldMeshError as exc:
        raise ExportError(str(exc)) from exc


#: ``spec.meta`` key: ``{"<object name>": ["<component>", ...]}`` — which
#: components print as ONE object (a fused print-in-place part whose
#: members kept their own components). 3MF export writes one object per
#: entry (:func:`object_meshes`); STL, which has no objects, refuses a
#: design with more than one. Rides on ``refs.meta`` like ``blends``.
EXPORT_OBJECTS_KEY = "export_objects"
#: ``spec.meta`` key: ``{"origin": [x, y, z], "pitch": p}`` (metres) — the
#: lattice the objects were built on; when present, 3MF export snaps each
#: object's box onto it (:func:`~precis.cad.fieldmesh.snap_lo`) and uses
#: its pitch by default, so the file's vertices are the very samples a
#: stored ``field:`` leaf holds.
EXPORT_LATTICE_KEY = "export_lattice"


def _max_blend(expr: Expr) -> float:
    """The widest smooth-min in ``expr`` (0 for hard folds)."""
    if isinstance(expr, Union):
        return max([expr.blend, *(_max_blend(p) for p in expr.parts)])
    if isinstance(expr, Inter):
        return max((_max_blend(p) for p in expr.parts), default=0.0)
    if isinstance(expr, Diff):
        return max([_max_blend(expr.base), *(_max_blend(c) for c in expr.cutters)])
    return 0.0


def object_meshes(
    design: Design,
    objects: Mapping[str, Sequence[str]],
    pitch: float,
    *,
    origin: Vec3 | None = None,
) -> list[tuple[str, np.ndarray, np.ndarray]]:
    """One ``(name, verts, tris)`` per object — each the **exact fold of
    its own components** (their min-union, every cut inside them applied)
    meshed from that fold's field on the object's own box (+ half its
    widest blend) at ``pitch``. Nothing is masked or re-sampled: every
    vertex is the object's own SDF evaluated there, so two objects that
    are disjoint in the design come out disjoint in the file, at the
    distance the design holds. ``origin`` snaps each box onto the lattice
    ``origin + k · pitch`` (:func:`~precis.cad.fieldmesh.snap_lo`). Units
    are the design's own."""
    out: list[tuple[str, np.ndarray, np.ndarray]] = []
    for name, comps in objects.items():
        exprs = [design.components[c] for c in comps if c in design.components]
        if not exprs:
            raise ExportError(
                f"object {name!r}: none of its components {list(comps)} exist in "
                "the design"
            )
        expr = exprs[0] if len(exprs) == 1 else Union(parts=tuple(exprs))
        box = _positive_bounds(design, expr) or _bounds(design, expr)
        if box is None:
            raise ExportError(f"object {name!r}: unbounded — nothing finite to mesh")
        pad = 0.5 * _max_blend(expr)
        lo, hi = box[0] - pad, box[1] + pad
        if origin is not None:
            lo = snap_lo(lo, as_vec3(origin), pitch)

        def sdf(pts: np.ndarray, expr: Expr = expr) -> np.ndarray:
            return component_sdf_np(design, expr, pts)

        try:
            verts, tris = field_mesh(sdf, lo, hi, pitch, name=f"object {name!r}")
        except FieldMeshError as exc:
            raise ExportError(str(exc)) from exc
        out.append((name, verts, tris))
    return out


def export_objects_of(spec: SceneSpec) -> dict[str, list[str]] | None:
    """``spec.meta[EXPORT_OBJECTS_KEY]`` validated, else ``None``."""
    raw = spec.meta.get(EXPORT_OBJECTS_KEY)
    if not isinstance(raw, dict) or not raw:
        return None
    out: dict[str, list[str]] = {}
    for name, comps in raw.items():
        if not isinstance(comps, list | tuple) or not all(
            isinstance(c, str) for c in comps
        ):
            raise ExportError(
                f"meta.{EXPORT_OBJECTS_KEY}[{name!r}] must be a list of component "
                f"names, got {comps!r}"
            )
        out[str(name)] = [str(c) for c in comps]
    return out


def _export_lattice_mm(spec: SceneSpec) -> tuple[Vec3, float] | None:
    """``(origin, pitch)`` of ``meta.export_lattice`` in millimetres (the
    meta is stored in metres; ``_scaled_for_export`` leaves meta alone)."""
    raw = spec.meta.get(EXPORT_LATTICE_KEY)
    if not isinstance(raw, dict):
        return None
    try:
        origin = as_vec3([float(x) for x in raw["origin"]]) * _MM_PER_M
        pitch = float(raw["pitch"]) * _MM_PER_M
    except (KeyError, TypeError, ValueError) as exc:
        raise ExportError(f"meta.{EXPORT_LATTICE_KEY} is malformed: {exc}") from exc
    return origin, pitch


def _object_meshes_of(
    spec: SceneSpec, objects: dict[str, list[str]], pitch: float | None
) -> list[tuple[str, np.ndarray, np.ndarray]]:
    """:func:`object_meshes` for an mm-scaled spec carrying
    ``meta.export_objects`` — the lattice's pitch when none is given."""
    design = build_design(spec)
    lattice = _export_lattice_mm(spec)
    origin = lattice[0] if lattice is not None else None
    if pitch is None and lattice is not None:
        p = lattice[1]
    else:
        p = _field_pitch(design, pitch)
    return object_meshes(design, objects, p, origin=origin)


def _solid_mesh(
    spec: SceneSpec,
    *,
    pitch: float | None = None,
    lattice: tuple[int, float] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Fold the design and return its final welded ``(verts, tris)`` mesh.

    ``pitch`` (the spec's own length unit) only matters when
    :func:`needs_field_backend`: it is the field sample spacing; ``None``
    takes the :data:`FIELD_PITCH_DIAG_FRACTION` default. The analytic
    route ignores it."""
    if needs_field_backend(spec):
        design = build_design(spec)
        p = _field_pitch(design, pitch)
        return _field_mesh_of(design, spec, list(spec.components), p, "design", lattice)
    return _mesh_of(_design_solid(spec))


def _component_meshes(
    spec: SceneSpec,
    *,
    pitch: float | None = None,
    lattice: tuple[int, float] | None = None,
) -> list[tuple[str, np.ndarray, np.ndarray]]:
    """One ``(name, verts, tris)`` per component (parts kept separate).
    ``pitch`` as in :func:`_solid_mesh`."""
    if needs_field_backend(spec):
        design = build_design(spec)
        p = _field_pitch(design, pitch)
        return [
            (
                comp,
                *_field_mesh_of(
                    design, spec, [comp], p, f"component {comp!r}", lattice
                ),
            )
            for comp in spec.components
            if comp in design.components
        ]
    return [(name, *_mesh_of(solid)) for name, solid in _component_solids(spec)]


def _write_binary_stl(path: Path, verts: np.ndarray, tris: np.ndarray) -> None:
    tv = verts[tris]  # (M, 3, 3)
    normals = np.cross(tv[:, 1] - tv[:, 0], tv[:, 2] - tv[:, 0])
    lengths = np.linalg.norm(normals, axis=1, keepdims=True)
    normals = np.divide(normals, lengths, out=np.zeros_like(normals), where=lengths > 0)
    with open(path, "wb") as fh:
        fh.write(b"precis cad STL".ljust(80, b"\0"))
        fh.write(struct.pack("<I", len(tris)))
        for i in range(len(tris)):
            fh.write(struct.pack("<3f", *normals[i]))
            fh.write(struct.pack("<3f", *tv[i, 0]))
            fh.write(struct.pack("<3f", *tv[i, 1]))
            fh.write(struct.pack("<3f", *tv[i, 2]))
            fh.write(struct.pack("<H", 0))


_3MF_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" '
    'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="model" '
    'ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
    "</Types>"
)
_3MF_RELS = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    "<Relationships "
    'xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Target="/3D/3dmodel.model" Id="rel0" '
    'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
    "</Relationships>"
)


def _3mf_object(obj_id: int, name: str, verts: np.ndarray, tris: np.ndarray) -> str:
    # ``.9g`` round-trips the float32-grade coordinates marching cubes and
    # manifold3d produce, so a slicer reads the very mesh
    # :mod:`precis.cad.mesh_check` judged (``.6g`` quantised a 100 mm
    # coordinate to 1 um and could collapse neighbouring vertices).
    vs = "".join(f'<vertex x="{x:.9g}" y="{y:.9g}" z="{z:.9g}"/>' for x, y, z in verts)
    ts = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tris)
    return (
        f'<object id="{obj_id}" name={quoteattr(name)} type="model"><mesh>'
        f"<vertices>{vs}</vertices><triangles>{ts}</triangles>"
        "</mesh></object>"
    )


def format_scale_factor(scale: float) -> str:
    """The one spelling of a print scale factor — ``precis:scale_factor``
    metadata and the scaled download file name share it. Whole numbers
    with four or more trailing zeros go compact (``2e7``, ``12e6``), other
    whole numbers stay plain (``100``), the rest take the shortest
    round-tripping float repr."""
    if scale == int(scale) and scale >= 1:
        digits = str(int(scale))
        stripped = digits.rstrip("0")
        zeros = len(digits) - len(stripped)
        return f"{stripped}e{zeros}" if zeros >= 4 else digits
    return repr(float(scale))


def _write_3mf(
    path: Path,
    parts: list[tuple[str, np.ndarray, np.ndarray]],
    *,
    title: str | None = None,
    scale: float = 1.0,
    recorded_scale: float | None = None,
    modifier_infill: list[int] | None = None,
) -> None:
    """Write a 3MF package. By default each part is its own object referenced
    by the ``<build>`` — so a multi-component assembly stays separable in
    the slicer (3MF natively carries multiple objects). Model-level
    ``Title`` (``title``, else ``"precis export"``), ``Application`` and
    ``CreationDate`` (UTC) metadata ride in the core namespace. With
    ``modifier_infill``, the first part is the printable body and each
    subsequent part gets the corresponding OrcaSlicer infill percentage
    in ``Metadata/model_settings.config``.

    Input vertices are already millimetres. ``scale`` multiplies those
    coordinates without modifying the input arrays. This is a private
    writer prerequisite, not a checked-print scale API: SE callers must
    judge the scaled mesh before exposing it, rather than rescale a mesh
    whose print findings describe a different size. A caller whose parts
    are ALREADY at printed size (the checked-print path) passes
    ``recorded_scale`` instead: the factor is written as metadata only and
    no coordinate is touched.
    """
    if not math.isfinite(scale) or scale <= 0:
        raise ValueError("scale must be finite and positive")
    if recorded_scale is not None:
        if not math.isfinite(recorded_scale) or recorded_scale <= 0:
            raise ValueError("recorded_scale must be finite and positive")
        if scale != 1:
            raise ValueError("pass scale or recorded_scale, not both")
    objects = "".join(
        _3mf_object(i, name, v if scale == 1 else v * scale, t)
        for i, (name, v, t) in enumerate(parts, start=1)
    )
    items = "".join(f'<item objectid="{i}"/>' for i in range(1, len(parts) + 1))
    settings = None
    content_types = _3MF_CONTENT_TYPES
    if modifier_infill is not None:
        # OrcaSlicer reads settings by parent object ID and component ID.
        # A single build item keeps the modifiers attached to the body.
        parent = len(parts) + 1
        components = "".join(f'<component objectid="{i}"/>' for i in range(1, parent))
        objects += (
            f'<object id="{parent}" type="model" name={quoteattr(title or "SIMP")}>'
            f"<components>{components}</components></object>"
        )
        items = f'<item objectid="{parent}"/>'
        modifiers = "".join(
            f'<part id="{i}" subtype="modifier_part">'
            f'<metadata key="name" value="SIMP {percent}% infill"/>'
            f'<metadata key="sparse_infill_density" value="{percent}%"/></part>'
            for i, percent in enumerate(modifier_infill, start=2)
        )
        settings = (
            f'<?xml version="1.0" encoding="UTF-8"?><config><object id="{parent}">'
            f'<metadata key="name" value={quoteattr(title or "SIMP")}/>'
            '<metadata key="sparse_infill_density" value="0%"/>'
            '<part id="1" subtype="normal_part"/>'
            f"{modifiers}</object></config>"
        )
        content_types = content_types.replace(
            "</Types>",
            '<Default Extension="config" ContentType="application/xml"/></Types>',
        )
    meta = (
        f'<metadata name="Title">{escape(title or "precis export")}</metadata>'
        '<metadata name="Application">precis</metadata>'
        f'<metadata name="CreationDate">{datetime.now(UTC).date().isoformat()}'
        "</metadata>"
    )
    scale_namespace = ""
    factor = scale if recorded_scale is None else recorded_scale
    if factor != 1:
        scale_namespace = ' xmlns:precis="urn:precis:metadata"'
        meta += (
            '<metadata name="precis:scale_factor">'
            f"{format_scale_factor(factor)}</metadata>"
        )
    model = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xml:lang="en-US" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'
        f"{scale_namespace}>"
        f"{meta}<resources>{objects}</resources>"
        f"<build>{items}</build></model>"
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", _3MF_RELS)
        zf.writestr("3D/3dmodel.model", model)
        if settings is not None:
            zf.writestr("Metadata/model_settings.config", settings)


_MESH_FORMATS = ("stl", "3mf")


def export_mesh(
    spec: SceneSpec,
    out_path: str | Path,
    *,
    fmt: str | None = None,
    pitch: float | None = None,
    title: str | None = None,
) -> Path:
    """Fold ``spec`` to a watertight mesh and write it as STL or 3MF.

    ``fmt`` defaults to the ``out_path`` suffix. **STL** has no notion of
    parts, so a multi-component assembly is welded into one body. **3MF**
    carries each component as its own object, so the assembly stays
    separable in the slicer. Raises :class:`ExportError` if ``manifold3d``
    is missing or the format is unknown.

    ``pitch`` (**metres**) is the field-backend sample spacing, used only
    when :func:`needs_field_backend` (an ``rd``, ``blend:`` or ``field:``
    in the design); ``None`` takes :data:`FIELD_PITCH_DIAG_FRACTION` of
    the design's diagonal. A pitch whose narrow band would exceed
    :data:`precis.cad.fieldmesh.MAX_BAND_CELLS` is refused with
    :class:`ExportError` (never coarsened silently). Designs without any
    of the three ignore it and take the analytic route unchanged.

    A design carrying ``meta.export_objects`` (:data:`EXPORT_OBJECTS_KEY`
    — components that print as one object) exports 3MF as one object per
    entry through :func:`object_meshes` (the field route, at ``pitch`` or
    the design's ``meta.export_lattice`` pitch), and refuses STL when it
    names more than one object. ``title`` is the 3MF ``Title`` metadata
    (the design's name when the caller has one)."""
    objects = export_objects_of(spec)
    spec = _scaled_for_export(spec)
    mm_pitch = None if pitch is None else pitch * _MM_PER_M
    out = Path(out_path)
    f = (fmt or out.suffix.lstrip(".")).lower()
    if f == "stl":
        if objects and len(objects) > 1:
            raise ExportError(
                f"this design prints as {len(objects)} separate objects "
                f"({', '.join(objects)}) — meta.{EXPORT_OBJECTS_KEY}; STL has no "
                "objects and would weld them into one body — export 3MF"
            )
        if objects:
            (_name, verts, tris), *_rest = _object_meshes_of(spec, objects, mm_pitch)
        else:
            verts, tris = _solid_mesh(spec, pitch=mm_pitch)
        _write_binary_stl(out, verts, tris)
    elif f == "3mf":
        _write_3mf(
            out,
            _object_meshes_of(spec, objects, mm_pitch)
            if objects
            else _component_meshes(spec, pitch=mm_pitch),
            title=title,
        )
    else:
        raise ExportError(
            f"unknown mesh format {f!r}; supported: {list(_MESH_FORMATS)}"
        )
    return out


# ===========================================================================
# 3. Exact STEP B-rep — OpenCASCADE (delegated, heavy extra)
# ===========================================================================


def step_available() -> bool:
    """True iff the OpenCASCADE STEP backend (``[cad-step]``) is installed."""
    from precis.cad import _occt

    return _occt.available()


def export_step(spec: SceneSpec, out_path: str | Path) -> Path:
    """Export ``spec`` to an exact STEP (ISO 10303) B-rep via OpenCASCADE.

    Raises :class:`ExportError` if the ``[cad-step]`` extra is not
    installed (a mesh kernel cannot produce STEP — this path is the only
    one that can)."""
    from precis.cad import _occt

    if needs_field_backend(spec):
        # The OCCT builder reads the sharp parameters only — it would
        # silently drop every rd/blend and has no field leaf at all. Refuse
        # rather than ship the wrong solid (installed or not — the design
        # is the reason); the field backend (stl/3mf) is the route.
        raise ExportError(
            "STEP export of a design with rd/blend/field is not available — "
            "the OpenCASCADE route has no rounded, blended or sampled-field "
            "leaves; export stl/3mf (field backend) instead"
        )
    if not _occt.available():
        raise ExportError(
            "OpenCASCADE not installed — exact STEP export needs it. "
            "Install the extra:  pip install 'precis-mcp[cad-step]'"
        )
    return _occt.export_step(_scaled_for_export(spec), Path(out_path))


#: Format → which backend extra is required (for handler error messages).
EXPORT_FORMATS = {
    "scad": "always",
    "stl": "cad-export",
    "3mf": "cad-export",
    "step": "cad-step",
}
