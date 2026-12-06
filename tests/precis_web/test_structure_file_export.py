"""Coordinate-file downloads from the web viewers: ``/structure/{slug}/export.
{xyz,pdb,cif}`` (docs/backlog/se-viewer-structure-file-export.md).
Round-trips through ``ase.io.read``."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

import numpy as np
import pytest

pytest.importorskip("fastapi")
ase_io = pytest.importorskip("ase.io")

from fastapi.testclient import TestClient
from hexfold.fullerene import C60Data

from precis.handlers.structure import StructureHandler
from precis_web.app import create_app
from precis_web.config import WebConfig

# The C60 cage (60 carbon sites, truncated icosahedron) scaled to a 1.44 A
# bond; hexfold's closed-form table puts the bonds at 2/3 of the icosahedron
# edge.
_C60 = SimpleNamespace(
    coords=np.array([p for p in C60Data().atom_pos.values()]) * (1.44 / (2.0 / 3.0))
)


def _seed_c60_structure(runtime_with_store, slug: str) -> None:
    """A ``structure`` design whose atoms are the C60 coordinates
    (module-level ``_C60``), no declared bonds."""
    StructureHandler(hub=runtime_with_store.hub).put(
        id=slug,
        text=json.dumps(
            {
                "cell": {"a": 40.0, "b": 40.0, "c": 40.0, "pbc": [False, False, False]},
                "ops": [
                    {"op": "add_atom", "element": "C", "cart": [float(x) for x in c]}
                    for c in _C60.coords
                ],
            }
        ),
    )


@pytest.fixture
def web(store, runtime_with_store, tmp_path) -> TestClient:
    return TestClient(
        create_app(
            runtime=runtime_with_store,
            web_config=WebConfig(auth_required=False, corpus_dir=tmp_path),
        )
    )


def _read(text: str, fmt: str):
    return ase_io.read(io.StringIO(text), format=fmt)


def _seed_periodic(runtime_with_store, slug: str) -> None:
    StructureHandler(hub=runtime_with_store.hub).put(
        id=slug,
        text=json.dumps(
            {
                "cell": {"a": 4.0, "b": 4.0, "c": 4.0, "pbc": [True, True, True]},
                "ops": [
                    {"op": "add_atom", "element": "Cu", "cart": [0.0, 0.0, 0.0]},
                    {"op": "add_atom", "element": "Cu", "cart": [2.0, 2.0, 0.0]},
                ],
            }
        ),
    )


def test_structure_export_xyz_and_pdb_round_trip(
    web,
    runtime_with_store,
) -> None:
    _seed_c60_structure(runtime_with_store, "c60exp")
    for fmt, ase_fmt in (("xyz", "extxyz"), ("pdb", "proteindatabank")):
        r = web.get(f"/structure/c60exp/export.{fmt}")
        assert r.status_code == 200
        assert (
            r.headers["content-disposition"] == f'attachment; filename="c60exp.{fmt}"'
        )
        atoms = _read(r.text, ase_fmt)
        assert len(atoms) == 60
        got = np.sort(atoms.get_positions().round(3), axis=0)
        want = np.sort(np.asarray(_C60.coords).round(3), axis=0)
        assert np.allclose(got, want, atol=1e-3)


def test_structure_export_links_follow_periodicity(
    web,
    runtime_with_store,
) -> None:
    _seed_c60_structure(runtime_with_store, "c60links")
    _seed_periodic(runtime_with_store, "cubulk")

    free = web.get("/structure/c60links").text
    assert 'id="sv-export-xyz"' in free
    assert 'id="sv-export-pdb"' in free
    assert 'id="sv-export-cif"' not in free

    bulk = web.get("/structure/cubulk").text
    assert 'id="sv-export-xyz"' in bulk
    assert 'id="sv-export-cif"' in bulk
    assert 'id="sv-export-pdb"' not in bulk

    r = web.get("/structure/cubulk/export.cif")
    assert r.status_code == 200
    atoms = _read(r.text, "cif")
    assert len(atoms) == 2
    assert all(atoms.pbc)


def test_structure_export_404s(web, runtime_with_store) -> None:
    _seed_c60_structure(runtime_with_store, "c60four")
    assert web.get("/structure/nope/export.xyz").status_code == 404
    assert web.get("/structure/c60four/export.mol").status_code == 404
