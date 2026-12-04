"""pcb-intent-api slice 2: lazy geometry refs resolve against poses."""

from __future__ import annotations

import pytest

from precis.pcb import pose
from precis_geom import pcb, pcb_region

pytest.importorskip("shapely")


def _board() -> tuple[pcb.Board, pcb.Part, pcb.Part]:
    b = pcb.Board("t")
    b.outline(pcb.rect(40, 30))
    fp = b.footprint(
        pcb.Footprint(
            "F",
            [
                pcb.pad("1", "rect", -1, 0, w=1, h=1),
                pcb.pad("2", "rect", 1, 0, w=1, h=1),
            ],
            courtyard={"bbox": [-2, -1, 2, 1]},
        )
    )
    u = b.part("U1", footprint=fp).at(10, 10)
    r = b.part("R1", footprint=fp).at(20, 10, rot=90)
    return b, u, r


def test_refs_resolve_and_follow_poses() -> None:
    b, u, r = _board()
    snap = b.region_snapshot()
    g = u.courtyard.resolve(snap)
    assert g.bounds == (8.0, 9.0, 12.0, 11.0)
    # rotated 90°: courtyard 4x2 becomes 2x4
    assert r.courtyard.resolve(snap).bounds == pytest.approx((19.0, 8.0, 21.0, 12.0))
    # a solver iterate overrides the authored pose
    moved = u.courtyard.resolve(snap, {"U1": (0.0, 0.0, 0.0, "top")})
    assert moved.bounds == (-2.0, -1.0, 2.0, 1.0)
    pin = u["2"].center.resolve(snap)
    assert (pin.x, pin.y) == (11.0, 10.0)


def test_algebra_and_ast() -> None:
    b, u, r = _board()
    corridor = pcb.between(u.center, r.center).buffer(1.0)
    e = (corridor | pcb.box(0, 0, 5, 5)) - u.courtyard
    assert e.refs() == {"U1", "R1"}
    assert e.ast()["op"] == "diff"
    assert e.resolve(b.region_snapshot()).area > 0
    assert pcb.box(1, 2, 3).get("w") == 1  # 3-D box unchanged


def test_between_accepts_polygons() -> None:
    """``between`` of two courtyards is their joint hull, and a board
    region built from it checks clean (it used to raise a TypeError)."""
    b, u, r = _board()
    g = pcb.between(u.courtyard, r.courtyard).resolve(b.region_snapshot())
    assert g.bounds == pytest.approx((8.0, 8.0, 21.0, 12.0))
    b.region(pcb.between(u.courtyard, r.center).buffer(0.5), name="lane")
    assert not [f for f in b.check().findings if f.code == "region.unresolved"]


def test_check_flags_unresolvable_regions() -> None:
    b, u, r = _board()
    b.region(u.courtyard.buffer(1), name="ok")
    assert not [f for f in b.check().findings if f.code == "region.unresolved"]
    b.region(u.courtyard & pcb.box(30, 20, 35, 25), name="empty")
    b.region(pcb.Region("part", "NOPE", "center"), name="ghost")
    codes = [f.message for f in b.check().findings if f.code == "region.unresolved"]
    assert len(codes) == 2
    assert any("empty" in m for m in codes) and any("NOPE" in m for m in codes)


@pytest.mark.parametrize("side", ["top", "bottom", "bot", "b"])
@pytest.mark.parametrize("rot", [0.0, 37.0, 90.0, 270.0])
def test_region_transform_matches_pose_module(side: str, rot: float) -> None:
    """The wheel cannot import ``precis.pcb``, so the mirror is pinned here."""
    got = pcb_region._to_world((10.0, 20.0, rot, side), 3.0, 0.5)
    want = pose.point_to_world(
        3.0, 0.5, 10.0, 20.0, rot, mirrored=pose.is_bottom({"layer": side})
    )
    assert got == pytest.approx(want)


@pytest.mark.parametrize("side", ["top", "bottom"])
def test_pins_and_outline_follow_the_pad_transform(side: str) -> None:
    """Refs must land where :mod:`precis.pcb.pose` puts the real pads:
    mirrored in x first on the bottom side, then rotated clockwise."""
    b = pcb.Board("t")
    fp = b.footprint(
        pcb.Footprint(
            "F",
            [
                pcb.pad("1", "rect", -1, 0, w=1, h=1),
                pcb.pad("2", "rect", 3, 0.5, w=1, h=1),
            ],
            pin_map={"2": {"name": "VCC"}},
        )
    )
    u = b.part("U1", footprint=fp).at(10, 10, rot=90, side=side)
    snap = b.region_snapshot()
    want = pose.point_to_world(3, 0.5, 10, 10, 90, mirrored=side == "bottom")
    for pin in (u["2"], u["VCC"]):
        got = pin.center.resolve(snap)
        assert (got.x, got.y) == pytest.approx(want)
    # the asymmetric pad bbox moves to the same side as the pad
    assert u.outline.resolve(snap).contains(u["VCC"].center.resolve(snap))


def test_check_names_the_script_line_and_separates_unknown_from_wrong() -> None:
    b, u, _ = _board()
    j = b.part("J1", footprint="never-authored").at(0, 0)
    b.region(pcb.poly([(0, 0), (2, 2), (2, 0), (0, 2)]) & u.courtyard, name="bowtie")
    b.region(u["99"].center, name="nopad")
    b.region(j.courtyard, name="unknown-extent")
    b.region(j["1"].center, name="unknown-pads")
    found = [f for f in b.check().findings if f.code == "region.unresolved"]
    assert all(f.site and "test_pcb_region.py:" in f.site for f in found)
    assert sorted((f.message.split("'")[1], f.not_checked) for f in found) == [
        ("bowtie", False),
        ("nopad", False),
        ("unknown-extent", True),
        ("unknown-pads", True),
    ]
