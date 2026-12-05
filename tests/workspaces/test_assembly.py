"""``precis_geom.assembly`` — structure-workspaces slice 2a.1 acceptance.

The row's four claims: ``array_block`` and a packed ``pga.tile`` on one
template mint the same blocktree (same array node, byte-for-byte);
``tile(fused=True, n=3)`` of a 2-period prism equals the 6-period
prism's ``structure_sha``; mirroring a chiral tube flips its chiral
index and emits the ``chirality.flipped`` INFO; a nested assembly
places through its parent's port and ``frame:`` on it selects every
child atom.
"""

from __future__ import annotations

import json
import math
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from precis.structure.cache import structure_sha
from precis.structure.cell import Cell
from precis.structure.scene import Atom, Scene
from precis_geom import assembly as pga
from precis_geom import trace as _trace


def _scene(parts: list[tuple[str, tuple[float, float, float]]]) -> Scene:
    """A Scene at cartesian Å positions (identity 50 Å cell, no bonds)."""
    cell = Cell(np.eye(3) * 50.0, (False, False, False))
    atoms = {}
    for i, (el, cart) in enumerate(parts):
        la = f"a{el}{i + 1}"
        atoms[la] = Atom(label=la, element=el, frac=np.asarray(cart) / 50.0)
    return Scene(cell=cell, atoms=atoms)


def _subtree_ids(doc: dict[str, Any], key: str) -> set[int]:
    """Every run-local frame id ``key``'s subtree covers — the set
    ``frame:<key>`` resolves ``maker`` against (traceview's rule)."""
    kids: dict[str, list[str]] = {}
    by_key = {f["key"]: f for f in doc["frames"]}
    for f in doc["frames"]:
        if f.get("parent") is not None:
            kids.setdefault(f["parent"], []).append(f["key"])
    out: set[int] = set()
    stack = [key]
    while stack:
        k = stack.pop()
        if k in by_key:
            out.add(by_key[k]["id"])
        stack += kids.get(k, [])
    return out


def test_fused_tile_equals_longer_prism() -> None:
    """``tile(fused=True, n=3)`` of a 2-period prism at its own period
    step is the 6-period prism atom-for-atom (guard-column overlap —
    the k2 fuse across each boundary)."""
    from hexfold.lattice import Lattice
    from hexfold.prism import prism_tube

    a = math.sqrt(3.0) * Lattice().sigma_A
    net2, _ = prism_tube(periods=2, rows=4, strip_rows=2, seams="++++++")
    net6, _ = prism_tube(periods=6, rows=4, strip_rows=2, seams="++++++")
    with pytest.warns(UserWarning, match="unrelaxed seed3"):
        g2, g6 = pga.geom(net2), pga.geom(net6)
    with _trace.run():
        fused = pga.tile(g2, 3, period=[0.0, 0.0, 2.0 * a], fused=True)
    flat = fused.flatten()
    assert structure_sha(flat) == structure_sha(g6.scene)
    assert len(flat.bonds) == len(g6.scene.bonds)
    # the Net's sp2 bonds are aromatic 4/3; the fuse keeps order and kind
    want = {(4.0 / 3.0, "aromatic")}
    assert {(b.order, b.kind) for b in g6.scene.bonds} == want
    assert {(b.order, b.kind) for b in flat.bonds} == want


def _carts(scene: Scene) -> np.ndarray:
    return np.asarray([scene.cell.frac_to_cart(a.frac) for a in scene.atoms.values()])


def _bond_lengths(scene: Scene) -> np.ndarray:
    return np.asarray(
        [
            np.linalg.norm(
                scene.cell.frac_to_cart(scene.atoms[b.i].frac)
                - scene.cell.frac_to_cart(scene.atoms[b.j].frac)
            )
            for b in scene.bonds
        ]
    )


def test_geom_net_coords_kwarg() -> None:
    """gr514053 — ``pga.geom(net, coords=xyz)`` exports ``xyz`` in
    ``Net.atoms`` ord order instead of the unrelaxed ``seed3``; a
    wrong-shaped array refuses with the fix; ``meta`` records where the
    positions came from."""
    from hexfold.prism import prism_tube
    from hexfold.stick import stick

    net, _ = prism_tube(4, 4, 2, "++++++")
    xyz = stick(net)
    g = pga.geom(net, coords=xyz)
    assert g.meta["coords"] == "relaxed"
    np.testing.assert_allclose(_carts(g.scene), xyz, atol=1e-6)
    # the relaxed export's bonds spread around 1.42 A; the seed's are
    # all exactly 1.420 (the silent export the gripe hit)
    lengths = _bond_lengths(g.scene)
    assert np.std(lengths) > 1e-3
    with pytest.warns(UserWarning, match="unrelaxed seed3"):
        g_seed = pga.geom(net)
    assert g_seed.meta["coords"] == "seed"
    np.testing.assert_allclose(_bond_lengths(g_seed.scene), 1.420)
    with pytest.raises(ValueError, match=rf"\({len(net.atoms)},3\)"):
        pga.geom(net, coords=xyz[:-1])


def test_geom_net_seed_export_warns() -> None:
    """gr514053 — a bare ``pga.geom(net)`` still exports ``seed3`` but
    warns once per call, naming the unrelaxed seed and the
    ``coords=stick(net)`` fix; ``coords=`` and a ``seed_kind='relaxed'``
    Net stay quiet."""
    from dataclasses import replace

    from hexfold.prism import prism_tube
    from hexfold.stick import stick

    net, _ = prism_tube(4, 4, 2, "++++++")
    with pytest.warns(UserWarning, match="unrelaxed seed3.*coords=stick"):
        pga.geom(net)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        pga.geom(net)
    assert len(caught) == 1
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        pga.geom(net, coords=stick(net))
        pga.geom(replace(net, seed_kind="relaxed"))


def test_seed_warning_points_at_the_script_line() -> None:
    """gr514206 — through ``pga.translate``/``pga.mirror`` (and a live
    tracer, whose ``@traced`` wrapper is another library frame) the
    unrelaxed-seed warning attributes to the caller's own line, not
    the ``geom(obj)`` line inside ``assembly.py``."""
    from hexfold.prism import prism_tube

    net, _ = prism_tube(4, 4, 2, "++++++")
    for call in (
        lambda: pga.geom(net),
        lambda: pga.translate(net, [0.0, 0.0, 1.0]),
        lambda: pga.mirror(net, "yz"),
    ):
        site = call.__code__.co_firstlineno  # the one-line lambda's own line
        for traced in (False, True):
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                if traced:
                    with _trace.run():
                        call()
                else:
                    call()
            hits = [w for w in caught if "unrelaxed seed3" in str(w.message)]
            assert len(hits) == 1
            assert hits[0].filename == __file__
            assert hits[0].lineno == site


def test_net_with_stick_marks_coords_relaxed() -> None:
    """``net.with_stick()`` re-seats ``seed3`` on the relaxed geometry
    and marks it, so ``pga.geom`` exports it without the seed warning."""
    from hexfold.prism import prism_tube
    from hexfold.stick import stick

    net, _ = prism_tube(4, 4, 2, "++++++")
    relaxed = net.with_stick()
    assert relaxed.seed_kind == "relaxed"
    assert relaxed.seed3 is not None
    np.testing.assert_allclose(np.asarray(relaxed.seed3, dtype=np.float64), stick(net))
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        g = pga.geom(relaxed)
    assert g.meta["coords"] == "relaxed"  # seed3 IS the relaxed array now
    assert np.std(_bond_lengths(g.scene)) > 1e-3
    with pytest.raises(ValueError, match="with_stick coords"):
        net.with_stick(np.zeros((3, 3)))


def test_ws_out_block_carries_geom_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr514205 — the sandbox lane (``precis_ws.out.block``) stamps the
    same ``findings`` row on the manifest block."""
    from precis_ws import out as ws_out

    monkeypatch.setenv("PRECIS_WS_OUT_DIR", str(tmp_path / "out"))
    ws_out._reset()
    g = pga.geom(_scene([("C", (0.0, 0.0, 0.0))]))
    with _trace.run():
        mirrored = pga.mirror(g, "yz")
        ws_out.block("m", mirrored)
        od = ws_out.finish()
    manifest = json.loads((od / "manifest.json").read_text(encoding="utf-8"))
    findings = manifest["blocks"][0]["findings"]
    assert any("chirality.flipped" in f for f in findings)
    ws_out._reset()


def test_nested_assembly_places_through_parent_port() -> None:
    """``place`` lands the sub-assembly's ``rim`` port on the parent's
    ``dock`` — through a parent that is itself rotated AND translated,
    with a rim direction that needs a real rotation in the solve
    (dock +x → rim +z mated, not the anti-parallel shortcut that makes
    R a free identity). The flattened world positions are asserted —
    a ``place`` that drops rotation, an ``assembly`` that drops a
    child's pose, or a swapped pose compose each moves atoms visibly;
    ``frame:`` on the sub's ``assembly`` frame selects every child
    atom."""
    from precis.cad.vec import Transform

    # parent: rotated 90° about z, then translated +10 y — its dock
    # port sits at world (0, 15, 0) pointing +y.
    rz = np.array([[0.0, -1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]])
    parent_g = pga.geom(_scene([("C", (0.0, 0.0, 0.0)), ("C", (5.0, 0.0, 0.0))]))
    parent = pga.assembly(
        "p",
        children=[parent_g],
        pose=Transform(R=rz, t=np.array([0.0, 10.0, 0.0])),
        ports={
            "dock": pga.Port(
                name="dock", pos=(5.0, 0.0, 0.0), direction=(1.0, 0.0, 0.0)
            )
        },
    )
    leaf_a = pga.geom(_scene([("C", (0.0, 0.0, 0.0))]))
    leaf_b = pga.geom(_scene([("O", (1.0, 1.0, 0.0))]))
    t_inner = Transform(R=np.eye(3), t=np.array([0.0, 1.0, 0.0]))
    with _trace.run():
        sub = pga.assembly(
            "sub",
            children=[leaf_a, (leaf_b, t_inner)],
            ports={
                "rim": pga.Port(
                    name="rim", pos=(1.0, 0.0, 0.0), direction=(0.0, 0.0, 1.0)
                )
            },
        )
        placed = pga.place(sub, at=parent.port("dock"), align=sub.port("rim"))
        outer = pga.assembly("outer", children=[parent, placed])
        flat = outer.flatten()
        doc = _trace.dump()
    assert doc is not None

    # world positions — parents' atoms, then the sub's placed atoms.
    carts = {tuple(np.round(c, 6)) for c in _carts(flat)}
    assert carts == {
        (0.0, 10.0, 0.0),  # parent C(0,0,0) under the posed parent
        (0.0, 15.0, 0.0),  # parent C(5,0,0) — the dock's world spot
        (-1.0, 15.0, 0.0),  # sub leaf_a, placed
        (0.0, 15.0, 2.0),  # sub leaf_b, inner-offset then placed
    }
    # the rim lands on the dock, mated anti-parallel in world frame
    assert np.allclose(placed.pose.apply(np.array([1.0, 0.0, 0.0])), [0.0, 15.0, 0.0])
    assert np.allclose(
        placed.pose.apply_dir(np.array([0.0, 0.0, 1.0])), [0.0, -1.0, 0.0]
    )

    # frame: on the sub assembly selects its own atoms — 'sub' is the
    # second 'assembly' frame in doc order ('p' was built first,
    # 'outer' last); occ is per call-line, not global.
    asm_frames = [f for f in doc["frames"] if f["qual"] == "assembly"]
    sub_key = asm_frames[1]["key"]
    sub_ids = _subtree_ids(doc, sub_key)
    sub_atoms = [a for a in flat.atoms.values() if a.maker in sub_ids]
    assert len(sub_atoms) == 2  # leaf_a + leaf_b, both under sub's subtree
    assert len(flat.atoms) == 4
    other = [a for a in flat.atoms.values() if a.maker not in sub_ids]
    assert len(other) == 2 and all(a.maker is not None for a in other)


def test_transform_on_a_posed_object_moves_it_in_world_axes() -> None:
    """``translate``/``rotate`` on an object with ``pose`` composes the
    pose — the move is in the parent frame, not the object's local
    axes: a rotated object translated +z ends up shifted along world
    +z, and its local scene is untouched."""
    target = pga.geom(
        _scene([("C", (5.0, 0.0, 0.0))]),
        ports={
            "dock": pga.Port(
                name="dock", pos=(5.0, 0.0, 0.0), direction=(1.0, 0.0, 0.0)
            )
        },
    )
    child = pga.geom(
        _scene([("N", (0.0, 0.0, 0.0))]),
        ports={
            "rim": pga.Port(name="rim", pos=(0.0, 0.0, 0.0), direction=(0.0, 0.0, 1.0))
        },
    )
    posed = pga.place(child, at=target.port("dock"), align=child.port("rim"))
    moved = pga.translate(posed, [0.0, 0.0, 7.0])
    assert posed.pose is not None and moved.pose is not None
    assert np.allclose(np.asarray(moved.pose.t), np.asarray(posed.pose.t) + [0, 0, 7])
    # local geometry is a recipe the pose now composes over — untouched
    assert np.allclose(_carts(moved.scene), _carts(child.scene))
    flat = _carts(moved.flatten())
    assert np.allclose(flat, _carts(posed.flatten()) + [0.0, 0.0, 7.0])


def _ws_chunk(store: Any, ref_id: int, root: str) -> None:
    """A minimal ``ws_trace`` chunk carrying one root frame — stands in
    for a containerless import's run trace."""
    from psycopg.types.json import Jsonb

    from precis_geom import trace_schema as _ts

    doc = {
        "schema": _ts.SCHEMA_VERSION,
        "run": {},
        "frames": [
            {
                "id": 0,
                "key": root,
                "parent": None,
                "qual": "main",
                "file": "x.py",
                "line": 0,
                "line_in_def": 0,
                "src": None,
                "occ": 0,
                "kind": "root",
            },
        ],
    }
    with store.pool.connection() as c:
        row = c.execute(
            "SELECT COALESCE(MAX(ord), -1) + 1 FROM chunks WHERE ref_id = %s",
            (ref_id,),
        ).fetchone()
        c.execute(
            "INSERT INTO chunks (ref_id, ord, text, meta, chunk_kind) "
            "VALUES (%s, %s, %s, %s, 'ws_trace')",
            (ref_id, int(row[0]), _ts.dumps(doc), Jsonb({"chunk_kind": "ws_trace"})),
        )
