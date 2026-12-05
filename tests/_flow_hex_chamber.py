"""The cfdtest hex chamber as a cad solid, for the flow-kernel tests.

The geometry the slice-2 flow tests share (it used to live in
``tests/test_se_flow.py``, which went with the se kind): an L x W elongated
hexagon with tip end-caps and gap H, drilled with floor holes. Everything here
is core: ``precis.cad`` for the solid, ``precis_geom.flow`` for the domain.
"""

from __future__ import annotations

import numpy as np

from precis.cad.fold import Expr
from precis.cad.graph import Design
from precis.cad.primitives import CircularFrustum, PolyFrustum
from precis.cad.vec import pose as cad_pose
from precis.cad.vec import vec3
from precis_geom.flow import GapDomain, PortPatch, domain_from_solid

# cfdtest geometry (metres): L x W hexagon, tip end-caps, gap H.
L, W, TIP, H = 0.1, 0.03, 0.015, 1e-3
HOLE_R = 2.5e-3
PORT_W = 0.006
HOLES = np.array(
    [
        [0.030, 0.015, 2.5e-3],
        [0.045, 0.008, 2.0e-3],
        [0.045, 0.022, 2.0e-3],
        [0.060, 0.015, 3.0e-3],
        [0.075, 0.009, 1.5e-3],
        [0.075, 0.021, 1.5e-3],
    ]
)


def _hex_design() -> tuple[Design, Expr]:
    """The cfdtest chamber void as a cad solid: the elongated-hex prism
    (ring in metres) union the deeper hole cylinders."""
    ring = [
        (TIP, 0.0),
        (L - TIP, 0.0),
        (L, W / 2),
        (L - TIP, W),
        (TIP, W),
        (0.0, W / 2),
    ]
    d = Design()
    parts = [d.prim("chamber", PolyFrustum(ring, ring, H))]
    for i, (hx, hy, hd) in enumerate(HOLES):
        parts.append(
            d.prim(
                f"hole{i}",
                CircularFrustum(HOLE_R, HOLE_R, hd + 5e-4),
                cad_pose(vec3(hx, hy, -hd), vec3(0, 0, 0)),
            )
        )
    return d, d.merge(*parts)


def _tip_patch(x: float, sign: float) -> PortPatch:
    """A port rectangle standing on the chamber's tip (normal +-x)."""
    return PortPatch(
        point=np.array([x, W / 2, H / 2]),
        normal=np.array([sign, 0.0, 0.0]),
        u=np.array([0.0, 1.0, 0.0]),
        v=np.array([0.0, 0.0, 1.0]),
        half_u=PORT_W / 2,
        half_v=H / 2,
    )


def _hex_domain(nx: int = 200) -> GapDomain:
    design, expr = _hex_design()
    return domain_from_solid(
        (design, expr), _tip_patch(0.0, -1.0), _tip_patch(L, 1.0), nx=nx
    )
