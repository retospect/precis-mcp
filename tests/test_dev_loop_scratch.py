"""dev-loop-scratch slice D0 — the scratch dir, the host-run import
surface, and the ``precis_geom.out`` writer
(docs/backlog/dev-loop-scratch.md §D0).

Acceptance: a scratch script on the Mac host writes an ``out/`` tree that
``precis_se.workspace_import`` accepts; the host-run surface (``precis_geom``
+ the atom-tiler path ``precis_se.atomic``) imports with no container-only
dep; ``scratch/`` exists in every worktree and nothing under it is ever
committed.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from precis.structure import Scene, apply_ops
from precis.structure.cell import Cell
from precis.structure.importers.extxyz import bonds_from_json
from precis_geom import out, trace_schema

ROOT = Path(__file__).resolve().parent.parent


def _strip_scene() -> Scene:
    """A 4-carbon strip in a big non-periodic box — the shape of the
    ``two_blocks`` fixture's block ``p``."""
    scene = Scene(cell=Cell.from_lengths_angles(30, 30, 30, pbc=(False, False, False)))
    apply_ops(
        scene,
        [
            {"op": "add_atom", "element": "C", "cart": [float(1.3 * i), 0.0, 0.0]}
            for i in range(4)
        ]
        + [
            {"op": "add_bond", "i": f"aC{i}", "j": f"aC{i + 1}", "order": 1.0}
            for i in range(1, 4)
        ],
    )
    return scene


# -- scratch/ dir ------------------------------------------------------------


def test_scratch_dir_exists_and_is_untracked(tmp_path: Path) -> None:
    """Every worktree carries ``scratch/`` (via the committed ``.keep``);
    everything else under it is ignored — a run never becomes source.

    The ignore rules are exercised in a throwaway repo holding the
    worktree's own ``.gitignore``: the gate container runs on a synced
    copy of the tree, so the worktree itself is not a git repo there."""
    assert (ROOT / "scratch" / ".keep").is_file()
    repo = tmp_path / "rig"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".gitignore").write_text(
        (ROOT / ".gitignore").read_text(encoding="utf-8"), encoding="utf-8"
    )

    def _ignored(path: str) -> bool:
        return (
            subprocess.run(
                ["git", "-C", str(repo), "check-ignore", "-q", path],
                check=False,
            ).returncode
            == 0
        )

    assert _ignored("scratch/probe.py")
    assert _ignored("scratch/out/r1/manifest.json")
    assert not _ignored("scratch/.keep")


# -- host-run import surface ---------------------------------------------------

#: Backends that exist only inside the container extras — a host-run
#: surface that pulls one in at import time has broken the lazy-import
#: rule (see ``precis.structure.relax``'s module docstring).
_CONTAINER_ONLY = {"torch", "mace", "tblite", "gpaw"}

#: The modules a scratch script on the host reaches for. Probed in a
#: fresh subprocess: an earlier test in this session may already have
#: imported (or failed to import) pieces of the surface.
_HOST_RUN_SURFACE = (
    "precis_geom",
    "precis_geom.trace",
    "precis_geom.trace_schema",
    "precis_geom.extxyz",
    "precis_geom.out",
    "precis_se.atomic",
    "precis_se.atomic.apply",
    "precis_se.atomic.bind",
    "precis_se.atomic.generate",
    "precis_se.atomic.generators",
    "precis_se.atomic.join",
    "precis_se.atomic.relax_block",
    "precis.structure.scene",
    "precis.structure.relax",
    "precis.structure.export",
    "precis.structure.importers.extxyz",
    "precis.cad.graph",
    "precis.cad.scene",
    "hexfold.prism",
    "hexfold.build",
    "hexfold.stick",
)


def test_host_run_surface_imports() -> None:
    """The host-run surface imports cleanly *and* drags no container-only
    dep into ``sys.modules`` — the second half matters even where the
    backend happens to be installed (a dev Mac)."""
    # the precis_se modules only where the se kind is installed
    surface = [
        m
        for m in _HOST_RUN_SURFACE
        if not m.startswith("precis_se") or importlib.util.find_spec("precis_se")
    ]
    probe = (
        "import sys\n"
        + "".join(f"import {m}\n" for m in surface)
        + "print(','.join(sorted(sys.modules)))"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    leaked = set(result.stdout.strip().split(",")) & _CONTAINER_ONLY
    assert not leaked, (
        f"importing the host-run surface pulled in {sorted(leaked)} — move the "
        "import inside the function that needs it"
    )


# -- precis_geom.out -----------------------------------------------------------


def test_bonds_to_json_is_the_importers_write_side() -> None:
    """``export.bonds_to_json`` round-trips through ``bonds_from_json``;
    importer defaults (order=1.0, kind='pairwise', no maker) are omitted
    from the JSON."""
    from precis.structure.export import bonds_to_json
    from precis.structure.scene import Bond

    bonds = [
        Bond(i="aC1", j="aC2", order=1.0, kind="pairwise", maker=None),
        Bond(i="aC2", j="aC3", order=1.5, kind="aromatic", maker=7),
    ]
    doc = json.loads(bonds_to_json(bonds))
    assert doc["schema"] == 1
    assert doc["bonds"][0] == {"i": "aC1", "j": "aC2"}
    assert doc["bonds"][1] == {
        "i": "aC2",
        "j": "aC3",
        "order": 1.5,
        "kind": "aromatic",
        "maker": 7,
    }
    back = bonds_from_json(bonds_to_json(bonds))
    assert [(b.i, b.j, b.order, b.kind, b.maker) for b in back] == [
        ("aC1", "aC2", 1.0, "pairwise", None),
        ("aC2", "aC3", 1.5, "aromatic", 7),
    ]


def test_out_run_mints_user_frames_for_script_code(tmp_path: Path) -> None:
    """With ``work_root`` covering this file, the test function mints as a
    ``user`` frame and the ``out.*`` core frames record this file as their
    call site — the same script→call shape the sandbox's /work capture
    produces."""
    out_dir = tmp_path / "out" / "u1"
    with out.run(out_dir, work_root=ROOT) as o:
        o.block("p", _strip_scene())
    doc = trace_schema.loads((out_dir / "trace.json").read_text(encoding="utf-8"))
    frames = doc["frames"]
    assert any(f["kind"] == "user" for f in frames)
    core = [f for f in frames if f["qual"] == "out.block"]
    assert core and core[0]["file"] == "tests/test_dev_loop_scratch.py"


def test_out_run_default_target_is_scratch_out(tmp_path: Path) -> None:
    assert out.default_root("myrun") == Path("scratch") / "out" / "myrun"


def test_out_block_refuses_duplicates_and_bad_names(tmp_path: Path) -> None:
    with out.run(tmp_path / "out" / "v1", work_root=tmp_path) as o:
        o.block("p", _strip_scene())
        with pytest.raises(ValueError, match="duplicate"):
            o.block("p", _strip_scene())
        with pytest.raises(ValueError):
            o.block("../escape", _strip_scene())
        with pytest.raises(ValueError):
            o.block("p2", object())


def test_out_finish_is_idempotent_guarded(tmp_path: Path) -> None:
    o = out.Run(tmp_path / "out" / "f1")
    o.finish()
    with pytest.raises(ValueError, match="finish"):
        o.finish()


# -- importer acceptance (the D0 acceptance line) ------------------------------
