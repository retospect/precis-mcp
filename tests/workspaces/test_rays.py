"""Structure-workspaces slice 2r.1 acceptance — observation rays, atomic leg.

- a ray along the A2 sheet renders ≤ 600 tokens, its ``pass`` hits'
  ``s``/``d`` equal ``view='line'``'s along/offset, ``∠`` the POAV normal;
- a ray through a ``from_smiles`` benzene fires ``pi`` enter/leave once
  each with the ring's ``pi:`` selector;
- a ray across the ``join`` seam fires one ``frame`` hit naming the
  junction; ``relax`` is absent until 4a records per-atom levels;
- without stored charges ``charge`` is absent from the header;
- a mixed envelope + structure design concatenates macro and atomic hits
  in ``s`` order;
- a block-frame ray reports the same hits after ``set_pose``;
- ``observe_ray`` then a relaxed re-save: ``against='last'`` lists moved
  ``pass`` hits with ``Δd`` and folds the unchanged;
- ``out.ray`` imports as a block child with ``made-by:``;
- the A2 atom's eye lists the ray; ``~ray:<name>`` rungs contain each
  other; ``/eye/`` links the handle.
"""

from __future__ import annotations

import json
from typing import Any

import numpy as np
import pytest

from precis.dispatch import Hub
from precis.handlers.structure import StructureHandler
from precis.store import Store
from precis.structure import probe as st_probe


def test_relax_field_fires_on_level_change() -> None:
    """The 4a contract at the kernel: once a relax_of answers levels, one
    hit per change of the nearest atom's value."""
    from precis.structure.cell import Cell
    from precis.structure.scene import Atom, Scene

    scene = Scene(Cell.from_lengths_angles(20, 20, 20, pbc=(False, False, False)))
    for i in range(4):
        scene.atoms[f"aC{i + 1}"] = Atom(
            f"aC{i + 1}", "C", np.array([0.1 + 0.07 * i, 0.5, 0.5])
        )
    # alternating levels: a hit per change, coalesced to one per value
    level = {
        "aC1": "unit gfnff",
        "aC2": "interfaces xtb",
        "aC3": "unit gfnff",
        "aC4": "interfaces xtb",
    }
    o = scene.cell.frac_to_cart(np.array([0.0, 0.5, 0.5]))
    tr = st_probe.ray_hits(
        scene,
        o,
        np.array([1.0, 0, 0]),
        length=10.0,
        fields=["relax"],
        relax_of=level.get,
    )
    assert tr.fields == ["relax"]
    assert [h.subject for h in tr.hits] == ["unit gfnff", "interfaces xtb"]
    none = st_probe.ray_hits(
        scene,
        o,
        np.array([1.0, 0, 0]),
        length=10.0,
        fields=["relax"],
        relax_of=lambda _l: None,
    )
    assert none.fields == [] and none.hits == []


def test_charge_kernel_esp_and_q() -> None:
    """Stored charges (slice 4) feed q on passes and esp hits; without
    them the field is absent."""
    from precis.structure.cell import Cell
    from precis.structure.scene import Atom, Scene

    scene = Scene(Cell.from_lengths_angles(20, 20, 20, pbc=(False, False, False)))
    scene.atoms["aN1"] = Atom("aN1", "N", np.array([0.3, 0.5, 0.5]))
    scene.atoms["aO1"] = Atom("aO1", "O", np.array([0.6, 0.5, 0.5]))
    o = scene.cell.frac_to_cart(np.array([0.0, 0.52, 0.5]))
    with_q = st_probe.ray_hits(
        scene, o, np.array([1.0, 0, 0]), length=18.0, charges={"aN1": -0.4, "aO1": 0.4}
    )
    assert "charge" in with_q.fields
    assert all("q" in h.data for h in with_q.hits if h.field == "pass")
    esp = [h for h in with_q.hits if h.event == "esp"]
    assert any(h.data["tag"] == "sign" for h in esp)
    assert any(h.data["tag"] == "min" for h in esp)
    bare = st_probe.ray_hits(scene, o, np.array([1.0, 0, 0]), length=18.0)
    assert "charge" not in bare.fields


def test_linkify_ray_handle() -> None:
    from precis_web.routes.eye import linkify_handles

    out = linkify_handles("see hcol-a2~ray:axis next")
    assert out.count("<a") == 1 and "/eye/hcol-a2~ray:axis?" in out


#: ``get(kind='cad', view='ray')`` on the flange as it rendered before 2r
#: — the macro kernel was extended (``cad.probe.ray_hits``), not forked,
#: so existing callers read these bytes unchanged.
_CAD_RAY_GOLDEN = (
    "probe ray\n{t_in (mm)\tt_out (mm)\tlen (mm)\tstate\tfeature}\n"
    "5\t9.5\t4.5\tsolid\tplate\n9.5\t14.5\t5\tvoid\tbolts#4\n"
    "14.5\t22\t7.5\tsolid\tplate\n22\t38\t16\tvoid\thub_bore\n"
    "38\t45.5\t7.5\tsolid\tplate\n45.5\t50.5\t5\tvoid\tbolts#1\n"
    "50.5\t55\t4.5\tsolid\tplate"
)


def test_cad_view_ray_bytes_unchanged(store: Store) -> None:
    from precis.handlers.cad import CadHandler

    flange = (
        "component flange\n"
        "plate     add  cyl:r25mmh8mm\n"
        "hub_bore  cut  cyl:r8mmh10mm    @0mm,0mm,-1mm\n"
        "bolts     cut  cyl:r2.5mmh10mm  @18mm,0mm,-1mm  polar:n6r18mm\n"
    )
    cad = CadHandler(hub=Hub(store=store))
    cad.put(id="flange-2r", text=flange)
    body = cad.get(
        id="flange-2r", view="ray", args={"o": ["-30mm", "0mm", "4mm"], "d": [1, 0, 0]}
    ).body
    assert body == _CAD_RAY_GOLDEN


def test_cad_ray_hits_clip_to_length() -> None:
    """The §5.4 wrapper over the same segments: clipped to [0, length],
    solid and void alike, attributed to the same node."""
    from precis.cad.probe import probe_ray, ray_hits
    from precis.cad.scene import build_design, parse_source
    from precis.cad.vec import vec3

    design = build_design(
        parse_source("plate add cyl:r25mmh8mm\nbore cut cyl:r8mmh10mm @0mm,0mm,-1mm")
    )
    o, d = vec3(-0.03, 0, 0.004), vec3(1, 0, 0)
    segs = probe_ray(design, o, d).segments
    hits = ray_hits(design, o, d, length=0.02, block_id="plate")
    assert [h.entry for h in hits] == [s.t_in for s in segs if s.t_in < 0.02]
    assert hits[-1].exit == 0.02 and hits[-1].state == segs[len(hits) - 1].state
    assert all(h.block_id == "plate" for h in hits)


def test_structure_kind_ray(store: Store) -> None:
    from precis.utils import handle_registry

    sh = StructureHandler(hub=Hub(store=store))
    sh.put(
        id="bz-st2r",
        text=json.dumps(
            {
                "cell": {"a": 30, "b": 30, "c": 30, "pbc": [False, False, False]},
                "ops": [{"op": "from_smiles", "smiles": "c1ccccc1"}],
            }
        ),
    )
    ref = store.get_ref(kind="structure", id="bz-st2r")
    assert ref is not None
    scene, _h = store.structure_load(ref.id)
    carts = np.asarray(
        [
            scene.cell.frac_to_cart(a.frac)
            for a in scene.atoms.values()
            if a.element == "C"
        ]
    )
    c = carts.mean(axis=0)
    n = np.linalg.svd(carts - c)[2][2]
    sh.edit(
        id="bz-st2r",
        ops=[
            {
                "op": "ray",
                "name": "up",
                "origin": (c - 4 * n).tolist(),
                "direction": n.tolist(),
                "length": 8,
            }
        ],
    )
    body = sh.get(id="bz-st2r", view="ray", args={"name": "up"}).body
    assert body.count("pi.enter") == 1 and body.count("pi.leave") == 1
    assert "(6, aromatic) · pi:0" in body
    # the ray persisted with its definition and reloads (struct_measures)
    scene2, _h = store.structure_load(ref.id)
    rays = [m for m in scene2.measures if m.kind == "ray"]
    assert len(rays) == 1 and rays[0].spec and rays[0].spec["length"] == 8.0
    st = handle_registry.format_handle("structure", ref.id)
    kwd = sh.eye(id=f"{st}~ray:up", extent="kwd").body
    summary = sh.eye(id=f"{st}~ray:up", extent="summary").body
    assert kwd.startswith("ray up") and summary.startswith(kwd)
    assert "hits: " in summary and "pi 2" in summary
    assert f"{st}~ray:up" in sh.get(id="bz-st2r", view="rays").body
    sh.edit(id="bz-st2r", ops=[{"op": "unmark", "name": "up"}])
    scene3, _h = store.structure_load(ref.id)
    assert not [m for m in scene3.measures if m.kind == "ray"]


def test_viewer_ray_pointer(store: Store, runtime_with_store: Any) -> None:
    """``?ray=<name>`` reaches the structure page as a ``data-ray``
    pointer only when the design has that ray (pointer only — the eye
    text is the contract)."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from precis_web.app import create_app
    from precis_web.config import WebConfig

    sh = StructureHandler(hub=Hub(store=store))
    sh.put(
        id="bz-view2r",
        text=json.dumps(
            {
                "cell": {"a": 30, "b": 30, "c": 30, "pbc": [False, False, False]},
                "ops": [{"op": "from_smiles", "smiles": "c1ccccc1"}],
            }
        ),
    )
    sh.edit(
        id="bz-view2r",
        ops=[{"op": "ray", "name": "up", "direction": [0, 0, 1], "length": 8}],
    )
    client = TestClient(
        create_app(
            runtime=runtime_with_store,
            web_config=WebConfig(auth_required=False, corpus_dir=None),
        )
    )
    page = client.get("/structure/bz-view2r", params={"ray": "up"})
    assert page.status_code == 200, page.text[:400]
    assert 'data-ray="up"' in page.text
    miss = client.get("/structure/bz-view2r", params={"ray": "nope"})
    assert 'data-ray="nope"' not in miss.text


def test_cad_ray_hits_clip_origin_inside_solid() -> None:
    """A ray is a half-line: an origin inside (or past) a solid starts the
    first hit at t = 0, never at the solid's far-side negative entry."""
    from precis.cad.probe import probe_ray, ray_hits
    from precis.cad.scene import build_design, parse_source
    from precis.cad.vec import vec3

    design = build_design(parse_source("plate add cyl:r25mmh8mm"))
    o, d = vec3(0, 0, 0.004), vec3(1, 0, 0)  # the plate's centre
    assert probe_ray(design, o, d).segments[0].t_in < 0  # the bare line
    hits = ray_hits(design, o, d)
    assert len(hits) == 1
    assert hits[0].entry == 0.0 and abs(hits[0].exit - 0.025) < 1e-9
    assert abs(hits[0].length - 0.025) < 1e-9
    # past the solid: nothing behind the origin is a hit
    assert ray_hits(design, vec3(0.03, 0, 0.004), d) == []


def test_pass_clips_atoms_behind_origin() -> None:
    """Atoms within reach but behind the origin (s < 0) are not passed."""
    from precis.structure.cell import Cell
    from precis.structure.scene import Atom, Scene

    scene = Scene(Cell.from_lengths_angles(20, 20, 20, pbc=(False, False, False)))
    for i, x in enumerate((0.2, 0.3, 0.6, 0.7)):
        scene.atoms[f"aC{i + 1}"] = Atom(f"aC{i + 1}", "C", np.array([x, 0.5, 0.5]))
    o = scene.cell.frac_to_cart(np.array([0.5, 0.5, 0.5]))
    tr = st_probe.ray_hits(scene, o, np.array([1.0, 0, 0]), length=8.0, fields=["pass"])
    assert [h.subject for h in tr.hits] == ["aC3", "aC4"]
    assert all(h.s >= 0 for h in tr.hits)
    assert abs(tr.hits[0].s - 2.0) < 1e-9
