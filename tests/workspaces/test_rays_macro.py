"""Structure-workspaces slice 2r.2 acceptance — observation rays, macro leg.

The bracket fixture (``data/bracket``, numbers only; ``make_fixture.py``
regenerates it): a 6.2 mm stack (6 mm bracket + 0.2 mm gap) over four
tapped M5 holes 8, 8, 10 (through) and 6 mm deep.

- ``bolt-a1``: clearance hole with ⌀ and creator frame, gap, the threaded
  hole, and no ISO 4762 length fits (12 short by 1.7, 16 bottoms out by
  1.8) — said plainly; ``bolt-a3`` fits M5 × 16, engagement 9.8;
  ``bolt-a4``'s 6 mm hole fails 1.5 d;
- holes are not material: a tool down a hole is clear; a bundle whose
  off-centre rays reach the hole wall is blocked;
- a cad-bound block is probed through its bound cad design, an
  envelope-only block through its envelope;
- port cylinders are intersected in closed form (enter 1.2 / leave 17.2);
- moving ``base.h2`` 1 mm and re-importing is ``ray.changed`` on
  ``bolt-a2`` only (the hole's axis offset), with both lists; imports keep
  the digest ring and ``against='last'`` reads the previous import;
- radial clearance takes the tightest hole; the threaded hole is the
  threaded block's own;
- ``pga.find_holes`` reads ISO metric threads and ISO 273 clearances;
- walls are solid stretches (``min_wall`` flags a thin one); a block
  re-entered along the axis is an undercut.
"""

from __future__ import annotations


def test_find_holes_threads_and_iso273_clearances() -> None:
    from precis_geom import assembly as pga

    src = (
        "component plate\n"
        "plate add box:w90mmd20mmh8mm\n"
        "h1 cut cyl:r2.5mmh10mm @-30mm,0mm,-1mm\n"
        "h2 cut cyl:r2.5mmh10mm @-20mm,0mm,-1mm\n"
        "h3 cut cyl:r2.5mmh10mm @-10mm,0mm,-1mm\n"
        "c5 cut cyl:r2.9mmh10mm @0mm,0mm,-1mm\n"
        "c6 cut cyl:r3.2mmh10mm @10mm,0mm,-1mm\n"
        "tap cut cyl:r2.1mmh10mm @20mm,0mm,-1mm\n"
        "gap cut cyl:r3.1mmh10mm @30mm,0mm,-1mm\n"
        "big cut cyl:r20mmh10mm @0mm,-30mm,-1mm\n"
    )
    ports = pga.find_holes(src)
    by_feature = {p.annotations["feature"]: p for p in ports}
    assert {
        f: p.annotations.get("thread")
        for f, p in by_feature.items()
        if f.startswith("h")
    } == {
        "h1": "M5x0.8",
        "h2": "M5x0.8",
        "h3": "M5x0.8",
    }
    assert by_feature["c5"].annotations["clearance_for"] == "M5"  # ⌀5.8 coarse
    assert by_feature["c6"].annotations["clearance_for"] == "M6"  # ⌀6.4 fine
    # the ⌀4.2 tap drill and ⌀6.2 (between M5 coarse and M6 fine) are no
    # clearance hole; the 40 mm bore no fastener
    assert {"tap", "gap", "big"}.isdisjoint(by_feature)
    threaded = [by_feature[f] for f in ("h1", "h2", "h3")]
    pos = [p.pos for p in threaded if p.pos is not None]
    axes = [p.direction for p in threaded if p.direction is not None]
    assert [round(x, 6) for x, _y, _z in pos] == [-0.03, -0.02, -0.01]
    assert len(axes) == 3 and all(abs(abs(z) - 1.0) < 1e-12 for _x, _y, z in axes)
    assert all(p.roles == ("fastener",) for p in ports)
    assert [p.name for p in ports] == ["h1", "h2", "h3", "h4", "h5"]
