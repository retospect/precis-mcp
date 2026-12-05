"""Molecular-workspace-code slice 6 acceptance — one inspect family at Å.

- the field-provider seam leaves ``cad.inspect`` untouched (its own tests,
  ``tests/test_cad_inspect.py``, are the golden) and the cad provider is
  the same marcher the atomic one plugs into;
- on a (10, 10) tube the axis profile minimum equals tube radius − C vdW
  within 0.05 Å and names the wall frame (the atom when it has no maker);
- a C60 in a too-narrow tube reports ``overlap.volume_m3 > 0`` naming both
  frames; in a wide one, none;
- a benzene ring-plane ``section`` is one loop (the ring centre is inside
  the carbon vdW union, 1.39 Å < 1.70 Å — no hole); shrink the radii and
  the same code reports ``hole_count`` 1; a tube cross-section has the
  outer and inner loop, ``hole_count`` 1;
- ``view='inspect'`` ``probe='section'`` renders ≤ 400 tokens on both
  kinds, and refuses with ``next=``/``options=``.
"""

from __future__ import annotations

import json
from typing import Any

import numpy as np
import pytest

import precis.cad.inspect as ci
from precis.cad.dsl import build_config
from precis.cad.graph import Design
from precis.cad.inspect import (
    cad_field,
    ray,
    ray_field,
    thickness,
)
from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers.structure import StructureHandler
from precis.store import Store
from precis.structure import inspectview as iv
from precis.structure.cell import Cell
from precis.structure.ops import apply_ops
from precis.structure.scene import Scene
from precis.utils.llm.admit import estimate_tokens
from precis_geom import inspect as pgi

A = 1e-10  # Å in metres


def _benzene() -> Scene:
    scene = Scene(Cell.from_lengths_angles(20, 20, 20, pbc=(False, False, False)))
    apply_ops(scene, [{"op": "from_smiles", "smiles": "c1ccccc1"}])
    return scene


def _ring_plane(scene: Scene) -> tuple[np.ndarray, np.ndarray]:
    carts = np.asarray(
        [
            scene.cell.frac_to_cart(a.frac)
            for a in scene.atoms.values()
            if a.element == "C"
        ]
    )
    c = carts.mean(axis=0)
    return c, np.linalg.svd(carts - c)[2][2]


def test_benzene_ring_plane_section_is_one_loop() -> None:
    scene = _benzene()
    c, n = _ring_plane(scene)
    res = pgi.section(scene, origin=tuple(c * A), normal=tuple(n), pitch=0.04e-10)
    assert len(res.loops) == 1
    # the ring centre is 1.39 Å from each C — inside the 1.70 Å vdW union
    assert res.hole_count == 0
    assert res.loops[0].area_m2 > 0.0
    # the carbon rim: outer diameter ≈ 2 × (1.39 + 1.70) ≈ 6.2 Å
    pts = np.asarray(res.loops[0].points_m) / A
    assert 5.5 < np.ptp(pts, axis=0).max() < 8.0
    assert res.crossings == ()  # a planar ring: no bond crosses its own plane


def test_benzene_with_shrunk_radii_has_a_ring_hole() -> None:
    scene = _benzene()
    c, n = _ring_plane(scene)
    res = iv.atomic_section(
        scene, origin=c, normal=n, pitch=0.04, radii={"C": 0.9, "H": 0.5}
    )
    assert len(res.loops) == 2 and res.hole_count == 1
    assert sorted(lp.area_m2 > 0 for lp in res.loops) == [False, True]


# ── atomic events + thickness ────────────────────────────────────────────


def test_atomic_events_merge_beside_the_runs() -> None:
    scene = _benzene()
    c, n = _ring_plane(scene)
    res = pgi.ray(
        scene,
        origin=tuple((c - 4.0 * n) * A),
        axis=tuple(n),
        t_max=8e-10,
        events=("pi",),
    )
    kinds = [(e.field, e.event) for e in res.events]
    assert kinds == [("pi", "enter"), ("pi", "leave")]
    # the π cylinder is the ring plane ± 1.7 Å, s in metres
    assert res.events[0].s / A == pytest.approx(4.0 - 1.7, abs=0.05)
    assert res.hits  # the vdW material run is there too
    assert pgi.ray(scene, origin=(0, 0, 0), axis=(0, 0, 1), events=()).events == ()


def test_thickness_map_reads_vdw_columns() -> None:
    scene = _benzene()
    c, n = _ring_plane(scene)
    res = pgi.thickness(
        scene, origin=tuple((c + 4.0 * n) * A), normal=tuple(n), pitch=0.5e-10
    )
    assert res.samples
    # viewed face-on a carbon is a 2 × 1.70 Å column; the 0.5 Å grid
    # lands within ~0.4 Å of an atom centre, so the thickest column is
    # most of that, never more
    top = max(s.thickness_m for s in res.samples) / A
    assert 2.5 < top <= 3.4 + 1e-6, top


# ── the seam: cad provider == the public cad probes ──────────────────────


def test_cad_provider_is_the_public_cad_ray() -> None:
    design = Design()
    expr = design.prim("plate", build_config("box:w20d20h10"))
    kw: dict[str, Any] = dict(
        origin_m=(0.0, 0.0, -5.0), axis_m=(0.0, 0.0, 1.0), profile_samples=9
    )
    a = ray(design, expr, **kw)
    b = ray_field(cad_field(design, expr), **kw)
    assert a == b
    assert a.hits and a.pinch_m is not None
    assert [f.label for f in a.hits[0].entry_features] == ["plate"]


# ── view='inspect' ───────────────────────────────────────────────────────


def _put_structure(store: Store, slug: str, ops: list[dict]) -> StructureHandler:
    sh = StructureHandler(hub=Hub(store=store))
    sh.put(
        id=slug,
        text=json.dumps(
            {
                "cell": {"a": 30, "b": 30, "c": 30, "pbc": [False, False, False]},
                "ops": ops,
            }
        ),
    )
    return sh


def test_structure_view_inspect_section_is_compact(store: Store) -> None:
    sh = _put_structure(store, "bz-insp", [{"op": "from_smiles", "smiles": "c1ccccc1"}])
    ref = store.get_ref(kind="structure", id="bz-insp")
    assert ref is not None
    scene, _h = store.structure_load(ref.id)
    c, n = _ring_plane(scene)
    body = sh.get(
        id="bz-insp",
        view="inspect",
        args={"probe": "section", "origin": c.tolist(), "normal": n.tolist()},
    ).body
    assert estimate_tokens(len(body)) <= 400, estimate_tokens(len(body))
    assert body.startswith("inspect section")
    assert "loops 1 · holes 0" in body, body
    # computed on demand: the design's measures are untouched
    scene2, _h2 = store.structure_load(ref.id)
    assert not scene2.measures

    ray_body = sh.get(
        id="bz-insp",
        view="inspect",
        args={"probe": "ray", "origin": (c - 4.0 * n).tolist(), "axis": n.tolist()},
    ).body
    assert "pi.enter" in ray_body and "pi.leave" in ray_body, ray_body


def test_structure_view_inspect_refuses_with_next_and_options(store: Store) -> None:
    sh = _put_structure(
        store, "bz-insp2", [{"op": "from_smiles", "smiles": "c1ccccc1"}]
    )
    with pytest.raises(BadInput) as e:
        sh.get(id="bz-insp2", view="inspect", args={"probe": "slice"})
    assert e.value.options == list(iv.PROBES) and e.value.next
    with pytest.raises(BadInput) as e2:
        sh.get(id="bz-insp2", view="inspect", args={"probe": "overlap"})
    assert "second solid" in str(e2.value) and e2.value.next
    with pytest.raises(BadInput) as e3:
        sh.get(
            id="bz-insp2",
            view="inspect",
            args={"probe": "section", "target": "frame:abc"},
        )
    assert "trace" in str(e3.value) and e3.value.next


def test_thickness_render_reports_nudged_and_refused_nodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stall retry's bookkeeping renders beside the column count —
    ``N nudged, M refused`` plus the refused nodes' coordinates, so a
    node dropped by an unrecoverable stall is never silent."""
    d = Design()
    wall = d.prim("wall", build_config("box:w50d98h10"))
    kw: dict[str, Any] = {
        "origin_m": (0, 0, 10),
        "normal_m": (0, 0, 1),
        "pitch_m": 4.0,
    }
    ok = thickness(d, wall, **kw)
    assert ok.nudged_m and ok.refused_m == ()
    body = iv.render("thickness", ok, head="wall")
    assert f"{len(ok.nudged_m)} nudged, 0 refused" in body, body
    # a one-step retry budget leaves the stall unrecovered → refused
    monkeypatch.setattr(ci, "_STALL_RETRY_MAX_STEPS", 1)
    t = thickness(d, wall, **kw)
    assert t.refused_m and t.nudged_m == ()
    body = iv.render("thickness", t, head="wall")
    assert f"0 nudged, {len(t.refused_m)} refused" in body, body
    assert "refused nodes" in body and iv._v(t.refused_m[0]) in body, body
    # the coordinate list caps at four with a "+N more" overflow
    many = ci.ThicknessInspection(
        plane_origin_m=(0.0, 0.0, 0.0),
        plane_normal_m=(0.0, 0.0, 1.0),
        frame_u_m=(0.0, 1.0, 0.0),
        frame_v_m=(-1.0, 0.0, 0.0),
        pitch_m=1.0,
        nominal_m=None,
        ratio=1.5,
        samples=(),
        refused_m=tuple((float(i), 0.0, 0.0) for i in range(6)),
        nudged_m=((9.0, 0.0, 0.0),),
    )
    body = iv.render("thickness", many, head="x")
    assert "1 nudged, 6 refused" in body and "+2 more" in body, body


def test_structure_view_inspect_refusal_next_is_a_call_that_resolves(
    store: Store,
) -> None:
    """Every ``next=`` hint the inspect grammar builds (the missing probe, an
    unknown key, the overlap without a second solid) names the design in a
    finished call of the new form, one the host binds to ``structure/get``;
    the messages name flat keys, not an ``args`` dict."""
    from mcp_dispatch import Bound

    from precis.mcpd import calls
    from precis.mcpd.host import get_host

    sh = _put_structure(
        store, "bz-insp3", [{"op": "from_smiles", "smiles": "c1ccccc1"}]
    )
    for args, expected in (
        ({"probe": "slice"}, {"probe": "section", "normal": [0, 0, 1]}),
        ({"probe": "section", "bogus": 1}, {"probe": "section"}),
        (
            {"probe": "overlap"},
            {"probe": "overlap", "target": "frame:<tube>", "with_": "frame:<guest>"},
        ),
    ):
        with pytest.raises(BadInput) as e:
            sh.get(id="bz-insp3", view="inspect", args=args)
        assert "args={" not in str(e.value) and "args={" not in str(e.value.next)
        hint = e.value.next
        assert isinstance(hint, str)
        tool, path, params = calls.parse(hint)
        assert (tool, path) == ("get", "structure/get")
        handle = params.pop("id")
        assert params == {"view": "inspect", **expected}
        found = get_host().registry.resolve(
            tool, {"path": path, "id": handle, **params}
        )
        assert isinstance(found, Bound)
        assert found.action.path == "structure/get"
