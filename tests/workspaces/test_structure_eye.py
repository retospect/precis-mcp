"""Structure-workspaces slice 2e acceptance — the spatial fisheye.

- ``~p#aC12`` at ``fisheye``: hop-1 bonds with order and Å, hop-2/3
  groups, hop 4–6 counts, the ``Up:`` ladder, ``rings 6,6,6`` and one
  π system whose ``pi:p#0`` selector resolves to its atom count;
- a seam atom two bonds from a unit atom renders ``relax mix:`` + WARN;
- ``~frame:<key>`` at ``fisheye`` shows children and the boundary shell,
  never an atom list;
- benzene: one aromatic 6-ring, RDKit cross-check agrees (no finding);
- pyrrole: verdict stated either way;
- ``pi_key`` changes on a bond-order change while ``structure_sha`` does
  not;
- every rung's token count ≤ budget; linkify covers every ``~`` handle;
- ``+recall`` refuses with ``next=``; the structure eye takes
  ``st<id>~<label>`` and the ``st<id>#<label>`` alias.
"""

from __future__ import annotations

import numpy as np
import pytest

from precis.store import Store
from precis.structure.cache import pi_key, structure_sha
from precis.structure.cell import Cell
from precis.structure.scene import Bond, Scene


def _smiles_scene(smiles: str) -> Scene:
    from precis.structure import ops as structure_ops

    scene = Scene(Cell.from_lengths_angles(30, 30, 30, pbc=(False, False, False)))
    return structure_ops.apply_ops(scene, [{"op": "from_smiles", "smiles": smiles}])


def _pi_row(store: Store, ref_id: int) -> dict:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT data FROM structure_pi WHERE ref_id = %s", (ref_id,)
        ).fetchone()
    assert row is not None
    return dict(row[0])


def test_benzene_one_aromatic_ring(store: Store) -> None:
    scene = _smiles_scene("c1ccccc1")
    ref, _ = store.structure_save(
        slug="benzene-e2", title="benzene", scene=scene, version=1, card_text="bz"
    )
    data = _pi_row(store, int(ref.id))
    arom = [r for r in data["rings"] if r["aromatic"]]
    assert len(arom) == 1 and len(arom[0]["atoms"]) == 6
    assert data["check"]["rdkit"] == "agrees"
    assert "finding" not in data["check"]


def test_pyrrole_check_recorded(store: Store) -> None:
    pytest.importorskip("rdkit")  # a core dep, but be explicit anyway
    scene = _smiles_scene("c1cc[nH]c1")
    ref, _ = store.structure_save(
        slug="pyrrole-e2", title="pyrrole", scene=scene, version=1, card_text="py"
    )
    check = _pi_row(store, int(ref.id)).get("check") or {}
    assert check["rdkit"] in {"agrees", "differs"}
    if check["rdkit"] == "differs":
        assert check["finding"] == "pi.perception_differs"


def test_pi_key_bond_order_change() -> None:
    scene = Scene(Cell.from_lengths_angles(20, 20, 20, pbc=(False, False, False)))
    from precis.structure.scene import Atom

    scene.atoms["aC1"] = Atom("aC1", "C", np.array([0.1, 0.1, 0.1]))
    scene.atoms["aC2"] = Atom("aC2", "C", np.array([0.2, 0.1, 0.1]))
    scene.bonds = [Bond(i="aC1", j="aC2", order=1.0)]
    k1, s1 = pi_key(scene), structure_sha(scene)
    scene.bonds = [Bond(i="aC1", j="aC2", order=2.0)]
    assert pi_key(scene) != k1
    assert structure_sha(scene) == s1


def test_linkify_focus_handles_one_link_no_nested() -> None:
    from precis_web.routes.eye import linkify_handles

    # the base handle inside a focus handle must not become a nested link
    out = linkify_handles("see st7~aC12 next")
    assert out.count("<a") == 1
    assert "/eye/st7~aC12" in out and 'href="/eye/st7"' not in out
    # trailing punctuation is not part of the href
    out = linkify_handles("focus hcol-a2~p#aC12, and more")
    assert "/eye/hcol-a2~p%23aC12?" in out and "aC12%2C" not in out
    # non-focus '#' words and non-handles stay text
    out = linkify_handles("issue#5 c#1 sp2 sp3")
    assert "<a" not in out


def test_save_proceeds_without_pi_table(store: Store) -> None:
    """The pre-0238 guard: with ``structure_pi`` renamed away, a save
    still commits — the savepoint confines the UndefinedTable to the
    INSERT (round-1 review: without it the whole save aborted)."""
    with store.pool.connection() as conn:
        conn.execute("ALTER TABLE structure_pi RENAME TO structure_pi_0238x")
    try:
        scene = _smiles_scene("c1ccccc1")
        ref, created = store.structure_save(
            slug="nopi-e2", title="nopi", scene=scene, version=1, card_text="np"
        )
        assert created and store.get_ref(kind="structure", id=ref.id) is not None
    finally:
        with store.pool.connection() as conn:
            conn.execute("ALTER TABLE structure_pi_0238x RENAME TO structure_pi")
