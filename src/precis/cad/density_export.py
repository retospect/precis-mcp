"""Export an SE SIMP realization with OrcaSlicer infill modifiers."""

from pathlib import Path

import numpy as np

from precis.cad.export import _write_3mf
from precis.cad.fieldmesh import field_mesh, snap_lo
from precis.cad.fieldops import redistance
from precis.cad.primitives import Field


def _mesh_mm(field: Field, name: str) -> tuple[str, np.ndarray, np.ndarray]:
    lo, hi = field.aabb_local()
    vertices, triangles = field_mesh(
        field.distance_local_np,
        snap_lo(lo, field.origin, field.pitch),
        hi,
        field.pitch,
        name=name,
    )
    return name, vertices * 1000, triangles


def write_density_3mf(path: Path, body: Field, density: Field, *, title: str) -> None:
    """Keep the realized body and set sparse infill in 10-point bands.

    Both fields use metres in the block frame. The density carrier uses
    signed samples (0.5 - rho) * pitch and a one-cell exterior halo.
    The slicer clips the modifier volumes to the printed body.
    """
    samples = density.grid[1:-1, 1:-1, 1:-1].astype(np.float64)
    bands = np.floor(10 * (0.5 - samples / density.pitch) + 0.5).astype(np.int8)
    parts = [_mesh_mm(body, title)]
    percentages: list[int] = []
    for band in range(1, 11):
        mask = bands == band
        cells = np.nonzero(mask)
        if not cells[0].size:
            continue
        lo = np.array([axis.min() for axis in cells])
        hi = [int(axis.max()) + 1 for axis in cells]
        region = mask[lo[0] : hi[0], lo[1] : hi[1], lo[2] : hi[2]]
        field = redistance(
            region, density.pitch, density.origin + (lo + 1) * density.pitch
        )
        percent = band * 10
        parts.append(_mesh_mm(field, f"SIMP {percent}% infill"))
        percentages.append(percent)
    _write_3mf(path, parts, title=title, modifier_infill=percentages)
