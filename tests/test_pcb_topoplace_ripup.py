"""td699513 — the failure-driven rip-up in ``realise._route_signals``.

A net still failing after the post-ladder rounds, with a stranded pin,
may be walled by a kept net's copper: the shape nano's VBUS fails on,
where EN15's via takes U_B15.VIN's one-via escape pocket. The board
here is that shape in miniature: net A's top pad sits in a top-layer
pocket with room for one via, and net B's bottom track runs straight
under it, so the via does not fit. B has a detour; A has none."""

from __future__ import annotations

import dataclasses
from typing import Any

import numpy as np
import pytest

import precis_geom.pcb as pcb
from precis.pcb import local as kernel
from precis.pcb.rules import NetRules
from precis.pcb.topoplace import design_from_ir, realise
from precis.pcb.topoplace.design import TopoDesign, TopoZone

_RULES = {n: NetRules(track_width_mm=0.15, clearance_mm=0.15) for n in "AB"}
# the pocket's inner box on F.Cu: A's 0.6 mm pad at x=9.8 leaves room
# for exactly one 0.6 mm via column to its right
_LO, _HI, _LEFT, _RIGHT = 9.4, 10.6, 9.4, 11.5


def _box(x0: float, y0: float, x1: float, y1: float, name: str) -> TopoZone:
    ring = np.asarray(
        [[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]], dtype=np.float64
    )
    return TopoZone(kind="keepout", ring=ring, layers=(0,), name=name)


def _pocket_board(*, closed: bool = True) -> tuple[TopoDesign, Any]:
    """Net A: a top pad inside the pocket to a bottom pad far right, so
    it must change layer in the pocket. Net B: two bottom pads whose
    straight line runs under the pocket. ``closed=False`` drops the
    pocket's east wall — A then escapes on F.Cu."""
    fp = pcb.Footprint("TP", [pcb.pad("1", "rect", 0.0, 0.0, w=0.6, h=0.6)])
    b = pcb.Board("ripup-pocket", stackup=2, outline=pcb.rect(30.0, 20.0))
    f = b.footprint(fp)
    ends = {
        "A": ((9.8, 10.0, "top"), (25.0, 10.0, "bottom")),
        "B": ((10.7, 3.0, "bottom"), (10.7, 17.0, "bottom")),
    }
    for name, ((x1, y1, s1), (x2, y2, s2)) in ends.items():
        p1 = b.part(f"{name}1", footprint=f, pins=["1"]).at(x1, y1, side=s1)
        p2 = b.part(f"{name}2", footprint=f, pins=["1"]).at(x2, y2, side=s2)
        p1["1"].etype("bidi", fmax_hz=0.0, assume="wire end")
        p2["1"].etype("bidi", fmax_hz=0.0, assume="wire end")
        b.wire(p1["1"], p2["1"], name=name).current = 0.001
    design = kernel._design(b, None)
    ir = kernel._build_ir(design)
    fps = kernel._footprints(design, ir)
    td = design_from_ir(
        ir, fps, net_classes=design.graph.get("net_classes"), route_planes=True
    )
    walls = [
        _box(_LEFT - 1.0, _LO - 1.0, _RIGHT + 1.0, _LO, "s"),
        _box(_LEFT - 1.0, _HI, _RIGHT + 1.0, _HI + 1.0, "n"),
        _box(_LEFT - 1.0, _LO, _LEFT, _HI, "w"),
    ]
    if closed:
        walls.append(_box(_RIGHT, _LO, _RIGHT + 1.0, _HI, "e"))
    return dataclasses.replace(td, zones=tuple(td.zones) + tuple(walls)), ir


def _k(td: TopoDesign, name: str) -> int:
    return [str(n) for n in td.net_name].index(name)


def _no_ripup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(realise, "_ripup_partners", lambda *a, **kw: [])


def test_ripup_lands_net_whose_escape_kept_copper_takes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the rip-up A is withdrawn and B runs straight under the
    pocket (the route before td699513); with it A's via sits in the
    pocket and B lands on its detour."""
    td, ir = _pocket_board()
    with monkeypatch.context() as m:
        _no_ripup(m)
        before, before_r = realise._route_signals(td, ir, net_rules=_RULES)
    assert [str(td.net_name[k]) for k in before.withdrawn] == ["A"]
    assert {str(ir.net_name[v.net_id]) for v in before_r.vias} == set()

    plan, rres = realise._route_signals(td, ir, net_rules=_RULES)
    assert list(plan.withdrawn) == []
    assert not realise._route_failed_nets(plan)
    a_vias = [v for v in rres.vias if str(ir.net_name[v.net_id]) == "A"]
    assert len(a_vias) == 1
    assert _LEFT < a_vias[0].x < _RIGHT and _LO < a_vias[0].y < _HI
    assert {str(ir.net_name[t.net_id]) for t in rres.tracks} == {"A", "B"}


def test_partners_name_the_net_walling_the_pocket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ranking reads what blocks the pocket's via sites: B alone,
    though A's far pad is open and nothing else is near."""
    td, ir = _pocket_board()
    with monkeypatch.context() as m:
        _no_ripup(m)
        _plan, rres = realise._route_signals(td, ir, net_rules=_RULES)
    a, b = _k(td, "A"), _k(td, "B")
    sets = realise._ripup_partners(
        td,
        ir,
        np.asarray(td.pose0),
        rres,
        _RULES,
        a,
        [int(p) for p in td.net_pins[a]],
        {b},
    )
    assert sets[0] == frozenset({b})


def test_open_pocket_names_no_partner(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pin whose flood reaches the reach edge has a local escape:
    whatever copper sits near it walls nothing, so it is no partner."""
    td, ir = _pocket_board()
    with monkeypatch.context() as m:
        _no_ripup(m)
        _plan, rres = realise._route_signals(td, ir, net_rules=_RULES)
    open_td, _ir = _pocket_board(closed=False)
    a, b = _k(open_td, "A"), _k(open_td, "B")
    sets = realise._ripup_partners(
        open_td,
        ir,
        np.asarray(open_td.pose0),
        rres,
        _RULES,
        a,
        [int(p) for p in open_td.net_pins[a]],
        {b},
    )
    assert sets == []


def test_ripup_refused_when_merged_copper_fails_a_new_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The swap stands only when the merged copper fails no guard it
    passed before: a guard that newly names B once A's copper is in
    keeps the pre-rip-up board — A withdrawn, B's straight track."""
    td, ir = _pocket_board()
    with monkeypatch.context() as m:
        _no_ripup(m)
        _before, before_r = realise._route_signals(td, ir, net_rules=_RULES)
    a, b = _k(td, "A"), _k(td, "B")
    real_guard = realise._guarded_nets

    def guard(emit: Any, *args: Any, **kw: Any) -> set[int]:
        out = set(real_guard(emit, *args, **kw))
        if any(p.net == a for p in emit.pieces):
            out.add(b)
        return out

    monkeypatch.setattr(realise, "_guarded_nets", guard)
    plan, rres = realise._route_signals(td, ir, net_rules=_RULES)
    assert [str(td.net_name[k]) for k in plan.withdrawn] == ["A"]
    b_tracks = [t for t in rres.tracks if str(ir.net_name[t.net_id]) == "B"]
    assert b_tracks == [t for t in before_r.tracks if str(ir.net_name[t.net_id]) == "B"]
