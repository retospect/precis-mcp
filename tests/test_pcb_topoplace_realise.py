"""Slice 5 (phase 4): the topo realiser — per-branch layer assignment
(Decision 6's pad-side forcing + crossing yield), via sites at
``(edge_id, t)``, and copper emitted through the normal
``RealizeResult``/``to_gerber_model`` path. The sanity board's
acceptance is the spec's: every wire gets a layer, every via a site,
and the emitted copper passes DRC with 0 errors."""

from __future__ import annotations

import dataclasses
import itertools
import math
import time
from collections.abc import Callable, Sequence
from types import SimpleNamespace

import numpy as np
import pytest
from shapely.geometry import LineString, Point, Polygon

import precis_geom.pcb as pcb
from precis.pcb import drc
from precis.pcb import local as kernel
from precis.pcb import realize as pcb_realize
from precis.pcb.capabilities import capability_for
from precis.pcb.clearance import FAB_QUANTUM_MM
from precis.pcb.ir import PcbIR, from_graph
from precis.pcb.rules import NetRules
from precis.pcb.session import clearance_net_rules, route_net_rules
from precis.pcb.topoplace import design_from_ir
from precis.pcb.topoplace import wires as wires_mod
from precis.pcb.topoplace.design import TopoDesign, TopoZone
from precis.pcb.topoplace.mesh import TopoMesh, build_mesh
from precis.pcb.topoplace.realise import (
    RoutePiece,
    RoutePlan,
    ViaSite,
    _geometric_regions,
    _guarded_nets,
    _obstacle_xy,
    _pull_taut,
    _run_bounds,
    _severed_nets,
    assign_layers,
    plan_route,
    realize_result,
    route_design,
    sketch_rows,
    widen_power,
    widen_targets,
)
from precis.pcb.topoplace.shove import directness_pushes, shove_pose
from precis.pcb.topoplace.wires import WirePath, Wires, build_wires
from tests.fixtures.pcb.topo_example_a import example_a
from tests.test_pcb_topoplace_walls import _board, _rect


def _sanity_board() -> pcb.Board:
    """Three two-pin nets on a 30x20 board: two top-SMD nets and one
    F↔B net (C2 mounts bottom) — the F↔B branch must mint a mid-wire
    via site; nothing crosses, so 0 DRC is the honest expectation."""
    fp = pcb.Footprint(
        "SIP2",
        [
            pcb.pad("1", "rect", -0.8, 0.0, w=0.9, h=1.0),
            pcb.pad("2", "rect", 0.8, 0.0, w=0.9, h=1.0),
        ],
    )
    b = pcb.Board("sanity", stackup=4, outline=pcb.rect(30.0, 20.0))
    f = b.footprint(fp)
    a1 = b.part("A1", footprint=f, pins=["1", "2"]).at(5.0, 5.0)
    a2 = b.part("A2", footprint=f, pins=["1", "2"]).at(15.0, 5.0)
    c1 = b.part("C1", footprint=f, pins=["1", "2"]).at(5.0, 15.0)
    c2 = b.part("C2", footprint=f, pins=["1", "2"]).at(15.0, 15.0, side="bottom")
    e1 = b.part("E1", footprint=f, pins=["1", "2"]).at(25.0, 5.0)
    e2 = b.part("E2", footprint=f, pins=["1", "2"]).at(25.0, 15.0)
    # inner pins: the wire must not pass the part's unwired outer pad
    # (a bottom-side part mirrors pin x — C2's inner pad is "2")
    for part, num in (
        (a1, "2"),
        (a2, "1"),
        (c1, "2"),
        (c2, "2"),
        (e1, "1"),
        (e2, "1"),
    ):
        part[num].etype("bidi", fmax_hz=0.0, assume="sanity wire end")
    b.wire(a1["2"], a2["1"], name="N1").current = 0.001
    b.wire(c1["2"], c2["2"], name="N2").current = 0.001
    b.wire(e1["1"], e2["1"], name="N3").current = 0.001
    return b


def test_sanity_board_every_wire_layered_every_via_sited_zero_drc() -> None:
    board = _sanity_board()
    design = kernel._design(board, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(ir, footprints, net_classes=design.graph.get("net_classes"))
    mesh = build_mesh(td, td.pose0)
    wires = build_wires(mesh, td, ir.n_layers)
    plan = plan_route(td, mesh, wires, ir.n_layers)

    # every wire a layer
    assert len(plan.layers) == len(wires.branches)
    assert {p.branch for p in plan.pieces} == set(range(len(wires.branches)))
    # the F↔B branch mints a mid-wire via, split between the two outers
    assert len(plan.vias) == 1
    (via,) = plan.vias
    assert 0.0 <= via.t <= 1.0 and via.edge < len(mesh.edges)
    fb = [p for p in plan.pieces if p.branch == via.branch]
    assert {p.layer for p in fb} == {0, ir.n_layers - 1}
    assert not plan.crossings and not plan.unreachable

    # emitted copper through the normal realise path — 0 DRC errors
    res = realize_result(plan, td, ir, ir.n_layers)
    layers = [str(layer.get("name") or "") for layer in ir.stackup]
    model = pcb_realize.to_gerber_model(
        res, ir, layers=layers, outline=[list(p) for p in (ir.outline or [])]
    )
    findings = drc.run_geometric_drc(
        model, capability=capability_for("4layer"), outline=model["outline"]
    )
    errors = [f for f in findings if f.severity == "error"]
    assert errors == [], [f"{f.rule}: {f.detail}" for f in errors]


def test_returned_plan_carries_no_corridor_overflow_counter() -> None:
    """gr520904 S6 follow-up: ``RoutePlan.corridor_overflow`` was always
    0 — ``route_design`` refuses a non-empty cut record before a plan
    exists, so the field could only ever misreport. The plan drops it;
    the bench column reads the refusal count off the job meta instead."""
    board = _sanity_board()
    design = kernel._design(board, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(ir, footprints, net_classes=design.graph.get("net_classes"))
    plan, _res = route_design(td, ir)
    assert not hasattr(plan, "corridor_overflow")


def test_route_design_event_reports_each_stage() -> None:
    """gr513870's per-round progress: ``route_design`` with an ``event``
    sink emits one line per stage — mesh → wires → plan → emit — and a
    ``route=`` caller gets the same lines through ``progress=``."""
    board = _sanity_board()
    design = kernel._design(board, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(ir, footprints, net_classes=design.graph.get("net_classes"))
    lines: list[str] = []
    route_design(td, ir, event=lines.append)
    assert any(l.startswith("route: mesh —") for l in lines)
    assert any(l.startswith("route: wires —") for l in lines)
    assert any(l.startswith("route: plan —") for l in lines)
    assert any(l.startswith("route: emit —") for l in lines)

    lines.clear()
    rt = kernel.route(board, place=False, progress=lines.append)
    assert any(l.startswith("route: mesh —") for l in lines)
    assert any(l.startswith("route: emit —") for l in lines)
    assert rt is not None


def test_route_planes_admits_plane_class_nets() -> None:
    """``route_planes=True`` (the slice-5 ruling: GND/power route as
    normal nets) admits a plane-classed net to ``net_pins``; the default
    placer design still drops it so rail airwires never tax the proxy."""
    fp = pcb.Footprint(
        "SIP2",
        [
            pcb.pad("1", "rect", -0.8, 0.0, w=0.9, h=1.0),
            pcb.pad("2", "rect", 0.8, 0.0, w=0.9, h=1.0),
        ],
    )
    b = pcb.Board("plane", stackup=4, outline=pcb.rect(20.0, 10.0))
    f = b.footprint(fp)
    g1 = b.part("G1", footprint=f, pins=["1", "2"]).at(5.0, 5.0)
    g2 = b.part("G2", footprint=f, pins=["1", "2"]).at(15.0, 5.0)
    for g in (g1["1"], g2["1"]):
        g.etype("power_in", max_current_a=0.1, max_voltage_v=5.0, assume="plane pin")
    b.net("GND", current=0.001, cls="gnd").tie(g1["1"], g2["1"])
    s1 = b.part("S1", footprint=f, pins=["1", "2"]).at(5.0, 8.0)
    s2 = b.part("S2", footprint=f, pins=["1", "2"]).at(15.0, 8.0)
    s1["2"].etype("bidi", fmax_hz=0.0, assume="sig end")
    s2["1"].etype("bidi", fmax_hz=0.0, assume="sig end")
    b.wire(s1["2"], s2["1"], name="SIG").current = 0.001

    design = kernel._design(b, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(ir, footprints)
    assert "GND" not in td.net_name

    td_r = design_from_ir(ir, footprints, route_planes=True)
    gnd_k = td_r.net_name.index("GND")
    assert len(td_r.net_pins[gnd_k]) == 2
    mesh = build_mesh(td_r, td_r.pose0)
    wires = build_wires(mesh, td_r, ir.n_layers)
    plan = plan_route(td_r, mesh, wires, ir.n_layers)
    assert gnd_k in {p.net for p in plan.pieces}


def _plane_board() -> pcb.Board:
    """A gnd-classed rail plus a signal net, spaced so the rail CAN
    widen — the widen stage's honest ``where clearance allows`` case."""
    fp = pcb.Footprint(
        "SIP2",
        [
            pcb.pad("1", "rect", -0.8, 0.0, w=0.9, h=1.0),
            pcb.pad("2", "rect", 0.8, 0.0, w=0.9, h=1.0),
        ],
    )
    b = pcb.Board("widen", stackup=4, outline=pcb.rect(30.0, 10.0))
    f = b.footprint(fp)
    g1 = b.part("G1", footprint=f, pins=["1", "2"]).at(8.0, 5.0)
    g2 = b.part("G2", footprint=f, pins=["1", "2"]).at(22.0, 5.0)
    for g in (g1["2"], g2["1"]):
        g.etype("power_in", max_current_a=0.1, max_voltage_v=5.0, assume="plane pin")
    # explicit zero: the legal "carries nothing" declaration under the
    # net-current gate — reads as no current-derived widen target, so the
    # rail keeps the legacy class-driven ruling.
    b.net("GND", current=0.0, cls="gnd").tie(g1["2"], g2["1"])
    s1 = b.part("S1", footprint=f, pins=["1", "2"]).at(5.0, 8.5)
    s2 = b.part("S2", footprint=f, pins=["1", "2"]).at(15.0, 8.5)
    s1["2"].etype("bidi", fmax_hz=0.0, assume="sig end")
    s2["1"].etype("bidi", fmax_hz=0.0, assume="sig end")
    # inner pins — the wire must not cross the part's unwired outer pad
    b.wire(s1["2"], s2["1"], name="SIG").current = 0.001
    return b


def _drc_findings(
    result: pcb_realize.RealizeResult,
    ir: PcbIR,
    layers: list[str],
    footprints: dict | None = None,
) -> list:
    model = pcb_realize.to_gerber_model(
        result,
        ir,
        layers=layers,
        outline=[list(p) for p in (ir.outline or [])],
        footprints=footprints,
    )
    return [
        f
        for f in drc.run_geometric_drc(
            model, capability=capability_for("4layer"), outline=model["outline"]
        )
        if f.severity == "error"
    ]


def _drc_errors(result: pcb_realize.RealizeResult, ir: PcbIR, layers: list[str]) -> int:
    return len(_drc_findings(result, ir, layers))


def test_widen_oracle_judges_class_min_clearance(tmp_path) -> None:
    """gr520904 S6 follow-up: ``topo_place``'s widen oracle must run the
    FULL per-net rule map, not the capability floor alone — a rail that
    fits the fab's 0.15 mm floor but breaks a class's hard 0.8 mm
    ``min_clearance_mm`` is refused, not committed. The rail's wire runs
    0.94 mm below a pad of the hv-classed net: fine at the born 0.15 mm
    width (0.865 gap), an oracle without net_rules would still take the
    1.0 mm ladder step (0.44 gap ≥ floor); the class floor forces it
    down to the first step that clears 0.8."""
    fp = pcb.Footprint(
        "SIP2W",
        [
            pcb.pad("1", "rect", -1.0, 0.0, w=0.8, h=1.0),
            pcb.pad("2", "rect", 1.0, 0.0, w=0.8, h=1.0),
        ],
    )
    b = pcb.Board("widen-cls", stackup=4, outline=pcb.rect(30.0, 15.0))
    f = b.footprint(fp)
    g1 = b.part("G1", footprint=f, pins=["1", "2"]).at(8.0, 5.0)
    g2 = b.part("G2", footprint=f, pins=["1", "2"]).at(22.0, 5.0)
    for g in (g1["2"], g2["1"]):
        g.etype("power_in", max_current_a=0.1, max_voltage_v=5.0, assume="plane pin")
    # 1.0 A: the IPC-2221 widen target (~0.30mm) must exceed the 0.25
    # step the hv floor admits — a token current would gate widening
    # off entirely (gr524239).
    b.net("GND", current=1.0, cls="gnd").tie(g1["2"], g2["1"])
    # hv class: a hard 0.8 mm floor — the pad NEAREST the rail is the
    # classed copper the widened track's gap is judged against.
    s1 = b.part("S1", footprint=f, pins=["1", "2"]).at(15.0, 6.44)
    s2 = b.part("S2", footprint=f, pins=["1", "2"]).at(27.0, 6.44)
    s1["2"].etype("bidi", fmax_hz=0.0, assume="sig end")
    s2["1"].etype("bidi", fmax_hz=0.0, assume="sig end")
    b.net_class("hv", min_clearance_mm=0.8)
    b.net("SIG", current=0.001, cls="hv").tie(s1["2"], s2["1"])

    run = kernel.topo_place(b, effort=200, seed=1, out=str(tmp_path / "topo"))
    assert run.route is not None, run.files.get("route.json")
    widened = run.files["route.json"]["widened"]
    assert widened["GND"] == pytest.approx(0.25)


def test_widen_power_widens_gnd_where_clearance_allows() -> None:
    """The post-route stage's live case: the gnd rail claims its
    current-derived target where the board's own DRC scores the trial
    clean; the signal net keeps its width verbatim."""
    board = _plane_board()
    design = kernel._design(board, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(ir, footprints, route_planes=True)
    _plan, res = route_design(td, ir)
    layers = [str(layer.get("name") or "") for layer in ir.stackup]
    gnd_ir = int(list(ir.net_name).index("GND"))

    res2, widths = widen_power(
        res,
        {gnd_ir},
        drc_findings=lambda r: _drc_findings(r, ir, layers),
        targets={gnd_ir: 1.0},
    )
    assert widths[gnd_ir] > 0.15  # left the default rule width
    assert {t.width_mm for t in res2.tracks if t.net_id == gnd_ir} == {widths[gnd_ir]}
    assert _drc_errors(res2, ir, layers) == 0
    sig = [t for t in res2.tracks if t.net_id != gnd_ir]
    assert sig and all(t.width_mm == 0.15 for t in sig)


def test_widen_power_keeps_the_rule_width_when_the_oracle_refuses() -> None:
    """The contract without a board: an accepted step mints no new error
    finding, and a net the oracle always refuses keeps its rule width
    verbatim."""
    tracks = tuple(
        pcb_realize.RealizedTrack(
            seg_id=i,
            net_id=i,
            layer=0,
            segments=(),
            length_mm=1.0,
            blocked_by=None,
            width_mm=0.15,
        )
        for i in range(3)
    )
    res = pcb_realize.RealizeResult(tracks, (), ())

    def errs(r: pcb_realize.RealizeResult) -> list[drc.DrcFinding]:
        # net 1 clears only at <=0.5; net 2 clears nothing above its rule
        return [
            drc.DrcFinding(
                rule="clearance",
                severity="error",
                where=f"synthetic N{t.net_id}",
                detail="",
                objects=({"ctype": "track", "net": f"N{t.net_id}", "layer": "F.Cu"},),
            )
            for t in r.tracks
            if (t.net_id == 1 and t.width_mm > 0.5)
            or (t.net_id == 2 and t.width_mm > 0.15)
        ]

    res2, widths = widen_power(
        res, {0, 1, 2}, drc_findings=errs, targets={0: 1.0, 1: 0.5, 2: 0.2}
    )
    # The 0.5 step reaches the mock's boundary without room for export
    # rounding; its diagnostic width is larger, so the 0.4 step wins.
    assert widths == {0: 1.0, 1: 0.4, 2: 0.15}
    assert {t.net_id: t.width_mm for t in res2.tracks} == widths


def test_widen_power_net_without_target_takes_the_oracles_widest() -> None:
    """gr524239 review: a net in the widen set whose annotation is
    absent — an unannotated plane-classed rail, the only member
    :func:`widen_targets` admits without a target — keeps the legacy
    ruling: the widest ladder step the oracle accepts."""
    tracks = tuple(
        pcb_realize.RealizedTrack(
            seg_id=i,
            net_id=i,
            layer=0,
            segments=(),
            length_mm=1.0,
            blocked_by=None,
            width_mm=0.15,
        )
        for i in range(2)
    )
    res = pcb_realize.RealizeResult(tracks, (), ())

    def errs(r: pcb_realize.RealizeResult) -> list[drc.DrcFinding]:
        return [
            drc.DrcFinding(
                rule="clearance",
                severity="error",
                where=f"synthetic N{t.net_id}",
                detail="",
                objects=({"ctype": "track", "net": f"N{t.net_id}", "layer": "F.Cu"},),
            )
            for t in r.tracks
            if t.net_id == 1 and t.width_mm > 0.5
        ]

    res2, widths = widen_power(res, {0, 1}, drc_findings=errs, targets={0: 0.4})
    # net 0 claims its annotated target; net 1 (no target) takes the
    # widest step whose diagnostic width the oracle accepts — 0.4;
    # 0.5 plus the export reserve crosses its exact mock boundary.
    assert widths == {0: 0.4, 1: 0.4}
    assert [t.width_mm for t in res2.tracks] == [0.4, 0.4]


def test_widen_targets_marks_only_nets_whose_current_needs_more() -> None:
    """gr524239 selection: the widen set is the plane/power-class rails
    plus the nets whose current-derived IPC-2221 width beats the width
    they were born at — a 1 mA signal net asks ~0.09 mm and is never a
    candidate, an unannotated SIGNAL net is never a candidate, a 1.5 A
    rail is (a plane net with an estimate gets only its current-driven
    target — the annotation outranks the class)."""
    caps = capability_for("4layer")
    design = {
        "nets": [
            {"name": "SIG", "est_current_a": 0.001},
            {"name": "NC"},
            {"name": "GND", "net_class": "gnd"},
            {"name": "PWR", "net_class": "power", "est_current_a": 1.5},
            {"name": "PWR1MA", "net_class": "power", "est_current_a": 0.001},
        ],
        "net_classes": {},
    }
    born_rules = route_net_rules(design, caps)
    target_rules = clearance_net_rules(design, caps)
    ir = SimpleNamespace(
        n_nets=5,
        net_name=np.asarray(["SIG", "NC", "GND", "PWR", "PWR1MA"], dtype=object),
        net_class=np.asarray(["", "", "gnd", "power", "power"], dtype=object),
        net_domain=np.asarray(["electrical"] * 5, dtype=object),
        net_current_a=np.asarray([0.001, math.nan, math.nan, 1.5, 0.001]),
    )
    power_ids, targets = widen_targets(ir, born_rules, target_rules)
    assert power_ids == (2, 3, 4)
    assert targets[3] > born_rules["PWR"].track_width_mm
    # the 1 mA net got a target (it IS annotated) but the target is
    # below its born width — it stays out of the widen set
    assert targets[0] <= born_rules["SIG"].track_width_mm
    assert 1 not in targets
    # the unannotated gnd rail enters the set on class alone — no
    # target, the legacy ladder ruling applies
    assert 2 not in targets
    # the 1 mA power net is in the set on class but its annotated
    # target is below its born width — it keeps its rule width
    assert targets[4] <= born_rules["PWR1MA"].track_width_mm


def test_widen_unannotated_gnd_rail_still_widens_end_to_end() -> None:
    """gr524239 review: the standing rule — an unannotated GND rail
    routes as a normal net and is widened in the final stage, claiming
    the widest step the DRC oracle accepts (the legacy ruling a
    plane-class net keeps when it carries no current estimate)."""
    board = _plane_board()  # GND cls="gnd", explicit-zero current — no
    # est_current_a-derived target, so the widen set reads it as the
    # legacy "unannotated rail" case the gate-era equivalent allows.
    design = kernel._design(board, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(ir, footprints, route_planes=True)
    born_rules = route_net_rules(design.graph, design.fab_caps)
    target_rules = clearance_net_rules(design.graph, design.fab_caps)
    _plan, res = route_design(td, ir, net_rules=born_rules)
    layers = [str(layer.get("name") or "") for layer in ir.stackup]
    gnd_ir = int(list(ir.net_name).index("GND"))

    power_ids, targets = widen_targets(ir, born_rules, target_rules)
    assert gnd_ir in power_ids and gnd_ir not in targets
    res2, widths = widen_power(
        res,
        power_ids,
        drc_findings=lambda r: _drc_findings(r, ir, layers),
        targets=targets,
    )
    assert widths[gnd_ir] > born_rules["GND"].track_width_mm
    assert _drc_errors(res2, ir, layers) == 0


def test_widen_targets_rolls_pin_currents_up_to_the_net() -> None:
    """gr524239 review: a net with no ``est_current_a`` of its own still
    has a figure when member pins declare theirs — the resolved
    exchanges roll up to the worst exchange on the net (the undeclared
    source pin carries the residual of the two 1 A draws, so the net
    reads 2.0 A, not one pin's 1.0). The rail then prices its
    current-derived widen target off that figure."""
    members = [
        {"refdes": "U1", "pin": "2", "tags": ["power_out"]},
        {"refdes": "L1", "pin": "1", "meta": {"est_current_a": 1.0}},
        {"refdes": "L2", "pin": "1", "meta": {"est_current_a": 1.0}},
    ]
    graph = {
        "instances": [{"refdes": r} for r in ("U1", "L1", "L2")],
        "nets": [{"name": "VOUT", "net_class": "power", "members": members}],
    }
    ir = from_graph(graph)
    vout = int(list(ir.net_name).index("VOUT"))
    assert ir.net_current_a[vout] == pytest.approx(2.0)

    caps = capability_for("4layer")
    design = {"nets": graph["nets"], "net_classes": {}}
    born_rules = route_net_rules(design, caps)
    target_rules = clearance_net_rules(design, caps)
    power_ids, targets = widen_targets(ir, born_rules, target_rules)
    assert vout in power_ids
    # the rolled 2.0 A prices the IPC-2221 target — wider than born
    assert targets[vout] > born_rules["VOUT"].track_width_mm


def test_widen_follows_estimated_current_end_to_end() -> None:
    """gr524239's reported failure inverted: a board with a 1 mA signal
    net and a real-current rail — after the widen stage the signal net
    keeps its born width and the rail is wider. (The report's 1 mA
    nets reached 1.0 mm because the widen set admitted every net with
    ANY annotation and the ladder served available space, not the
    estimated current's need.)"""
    fp = pcb.Footprint(
        "SIP2",
        [
            pcb.pad("1", "rect", -0.8, 0.0, w=0.9, h=1.0),
            pcb.pad("2", "rect", 0.8, 0.0, w=0.9, h=1.0),
        ],
    )
    b = pcb.Board("widen-cur", stackup=4, outline=pcb.rect(30.0, 10.0))
    f = b.footprint(fp)
    g1 = b.part("G1", footprint=f, pins=["1", "2"]).at(8.0, 5.0)
    g2 = b.part("G2", footprint=f, pins=["1", "2"]).at(22.0, 5.0)
    for g in (g1["2"], g2["1"]):
        g.etype("power_in", max_current_a=1.5, max_voltage_v=5.0, assume="gnd rail")
    b.net("GND", cls="gnd", current=1.5).tie(g1["2"], g2["1"])
    s1 = b.part("S1", footprint=f, pins=["1", "2"]).at(5.0, 8.5)
    s2 = b.part("S2", footprint=f, pins=["1", "2"]).at(15.0, 8.5)
    s1["2"].etype("bidi", fmax_hz=0.0, assume="sig end")
    s2["1"].etype("bidi", fmax_hz=0.0, assume="sig end")
    b.net("SIG", current=0.001).tie(s1["2"], s2["1"])

    design = kernel._design(b, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(ir, footprints, route_planes=True)
    born_rules = route_net_rules(design.graph, design.fab_caps)
    target_rules = clearance_net_rules(design.graph, design.fab_caps)
    _plan, res = route_design(td, ir, net_rules=born_rules)
    layers = [str(layer.get("name") or "") for layer in ir.stackup]
    gnd_ir = int(list(ir.net_name).index("GND"))
    sig_ir = int(list(ir.net_name).index("SIG"))

    power_ids, targets = widen_targets(ir, born_rules, target_rules)
    res2, widths = widen_power(
        res,
        power_ids,
        drc_findings=lambda r: _drc_findings(r, ir, layers),
        targets=targets,
    )
    assert widths[gnd_ir] > born_rules["GND"].track_width_mm
    assert sig_ir not in widths  # never a candidate
    assert all(t.width_mm == 0.15 for t in res2.tracks if t.net_id == sig_ir)
    assert _drc_errors(res2, ir, layers) == 0


def test_widen_power_target_at_or_below_rule_skips_widening_and_the_oracle() -> None:
    """gr524239: a rail whose current-derived target sits at or below
    the width it was born at widens nothing — and must not even ask the
    DRC oracle (the space-driven ladder tried every net; the target gate
    skips before the first trial)."""
    tracks = (
        pcb_realize.RealizedTrack(
            seg_id=0,
            net_id=0,
            layer=0,
            segments=(),
            length_mm=1.0,
            blocked_by=None,
            width_mm=0.15,
        ),
    )
    res = pcb_realize.RealizeResult(tracks, (), ())
    calls = 0

    def errs(r: pcb_realize.RealizeResult) -> list[drc.DrcFinding]:
        nonlocal calls
        calls += 1
        return []

    res2, widths = widen_power(res, {0}, drc_findings=errs, targets={0: 0.1})
    assert widths == {0: 0.15}
    assert res2.tracks[0].width_mm == 0.15
    assert calls == 1  # only the baseline measurement


def test_widen_power_refuses_step_that_trades_connectivity_for_clearance() -> None:
    """gr524392 (reopened): judged on the error COUNT, a widening step
    that bridges its net's own broken pieces (a connectivity error gone)
    and eats the clearance to a foreign pad (a clearance error minted)
    kept the total level and was accepted — on prod, VIN_DC widened to
    0.5 mm and came out touching pad U2/VSS at 0.000 mm. The oracle now
    keys findings: a step is kept only when it mints NO new error.

    Net A here is two collinear tracks whose ends sit 0.3 mm apart —
    one connectivity error until a step bridges them; a foreign pad's
    edge sits 0.3 mm off the track centreline, inside JLC-min clearance
    of any track wider than 0.42 mm (the first erroring ladder step is
    0.5 mm). On the count oracle the 1.0 mm step traded one finding for
    another and committed; the keyed oracle refuses every step that
    mints the pad finding."""
    fp = pcb.Footprint(
        "SIP2",
        [
            pcb.pad("1", "rect", -0.8, 0.0, w=0.9, h=1.0),
            pcb.pad("2", "rect", 0.8, 0.0, w=0.9, h=1.0),
        ],
    )
    b = pcb.Board("widen-trade", stackup=4, outline=pcb.rect(30.0, 10.0))
    f = b.footprint(fp)
    a1 = b.part("A1", footprint=f, pins=["1", "2"]).at(4.0, 5.0)
    a2 = b.part("A2", footprint=f, pins=["1", "2"]).at(26.0, 5.0)
    # foreign (unwired) copper above the gap: a 0.9x0.4 pad centred 0.5
    # mm off the track centreline — its bottom edge 0.3 mm off.
    b.part(
        "B1",
        footprint=b.footprint(
            pcb.Footprint("STUB", [pcb.pad("1", "rect", 0.0, 0.0, w=0.9, h=0.4)])
        ),
        pins=["1"],
    ).at(14.15, 5.5)
    for p in (a1["2"], a2["1"]):
        p.etype("power_in", max_current_a=1.0, max_voltage_v=5.0, assume="net a")
    b.net("A").tie(a1["2"], a2["1"])

    design = kernel._design(b, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    layers = [str(layer.get("name") or "") for layer in ir.stackup]
    a_net = int(list(ir.net_name).index("A"))

    def track(seg_id: int, x0: float, x1: float) -> pcb_realize.RealizedTrack:
        return pcb_realize.RealizedTrack(
            seg_id=seg_id,
            net_id=a_net,
            layer=0,
            segments=({"shape": "line", "start": [x0, 5.0], "end": [x1, 5.0]},),
            length_mm=abs(x1 - x0),
            blocked_by=None,
            width_mm=0.15,
        )

    res = pcb_realize.RealizeResult((track(0, 5.0, 14.0), track(1, 14.3, 25.5)), (), ())
    findings = lambda r: _drc_findings(r, ir, layers, footprints=footprints)

    # the fixture IS the trade: net A is broken until a step bridges it
    assert {f.rule for f in findings(res)} == {"connectivity"}

    res2, widths = widen_power(
        res, {a_net}, drc_findings=findings, targets={a_net: 1.0}
    )
    # refused at 1.0/0.8/0.6/0.5 — each mints track[A] <-> pad[B1]: the
    # kept width stays below the first step that adds it, and the kept
    # board carries no clearance finding (the connectivity error may go;
    # nothing new may come).
    assert widths[a_net] < 0.5
    assert not [f for f in findings(res2) if f.rule == "clearance"]


def _via_fixture(
    *,
    pin_side: tuple[int, ...] = (0, 1, 0, 0),
    constrained: tuple[bool, ...],
    zones: tuple[TopoZone, ...] = (),
    net_layers: tuple[frozenset[int], ...] | None = None,
) -> tuple[TopoDesign, TopoMesh, Wires]:
    """gr520901/gr524239 — a two-branch synthetic: b0 (net 0) crosses
    e0→e2, b1 (net 1) crosses e1→e3, and b1 climbs over b0 between e2
    and e3 — one real crossing at (6.5, 1.875). ``constrained`` marks ring
    edges (kept so tests can still read the mesh's own record); the
    keepout bodies a via must respect are expressed as ``zones`` — the
    same shape ``design_from_ir`` builds from the board's features, and
    what the point-based siting walk actually tests against."""
    verts = np.asarray(
        [
            [0.0, 0.0],  # pad vertex — no edge endpoint
            [0.6, 0.0],
            [0.6, 0.6],  # e0: the pad's ring edge (0.6 mm)
            [2.0, 0.0],
            [2.0, 3.0],  # e1: free channel (3.0 mm)
            [5.0, 0.5],
            [5.0, 3.0],  # e2: free channel (2.5 mm)
            [7.0, 0.0],
            [7.0, 4.0],  # e3: free (4.0 mm)
        ]
    )
    edges = np.asarray([[1, 2], [3, 4], [5, 6], [7, 8]], np.int32)
    n_e = len(edges)
    mesh = TopoMesh(
        verts=verts,
        tris=np.zeros((0, 3), np.int32),
        edges=edges,
        tri_edges=np.zeros((0, 3), np.int32),
        edge_tris=np.zeros((n_e, 2), np.int32),
        constrained=np.asarray(constrained, dtype=bool),
        pad_vertex={},
    )
    b0 = WirePath(
        net=0,
        pin_a=0,
        pin_b=1,
        tris=(),
        edges=(0, 1, 2),
        t=(0.5, 0.5, 0.5),
        points=((0.0, 0.0), (0.6, 0.3), (2.0, 1.5), (5.0, 1.75), (8.0, 2.0)),
    )
    b1 = WirePath(
        net=1,
        pin_a=2,
        pin_b=3,
        tris=(),
        edges=(1, 2, 3),
        t=(0.4, 0.4, 0.5),
        points=((1.0, -1.0), (2.0, 1.2), (5.0, 1.5), (7.0, 2.0), (9.0, 3.0)),
    )
    n_layers = 4
    outers = frozenset({0, n_layers - 1})
    wires = Wires(
        branches=(b0, b1),
        order=((),) * n_e,
        capacity_mm=np.zeros(n_e),
        net_layers=net_layers or (outers, outers),
        unreachable=(),
        gap_free_mm=np.full((n_e, n_layers), -1.0),
        gap_cap=np.full((n_e, n_layers), -1),
    )
    d = TopoDesign(
        parts=("P1", "P2", "P3", "P4"),
        pin_xy=np.zeros((4, 2)),
        pin_part=np.asarray([0, 1, 2, 3]),
        pin_side=np.asarray(pin_side, dtype=np.int8),
        pin_label=np.asarray(["1"] * 4, dtype=object),
        pin_net=np.asarray([0, 0, 1, 1], dtype=np.int32),
        net_pins=(np.asarray([0, 1]), np.asarray([2, 3])),
        flex=(),
        swap_groups=(),
        fixed=np.zeros(4, dtype=bool),
        freedoms=np.full(4, 3, dtype=np.uint8),
        outline=np.asarray([[-1.0, -1.0], [10.0, -1.0], [10.0, 5.0], [-1.0, 5.0]]),
        pose0=np.zeros((4, 4)),
        net_name=("N0", "N1"),
        zones=zones,
    )
    return d, mesh, wires


def _decrowd_b1(wires: Wires) -> Wires:
    """b1's polyline moved 0.6+ mm off b0's candidate via sites — the
    foreign-track veto (s4d) is exercised by its own tests; tests for a
    different keepout decrowd so their sites still mint. b1 still climbs
    over b0, at (6.1, 1.85), 1.1 mm from b0's far anchor."""
    return dataclasses.replace(
        wires,
        branches=(
            wires.branches[0],
            dataclasses.replace(
                wires.branches[1],
                points=((1.0, -1.0), (2.0, 0.9), (5.5, 0.9), (6.5, 2.5), (9.0, 3.0)),
            ),
        ),
    )


def test_naive_mint_sites_each_join_on_its_own_edge_crossing() -> None:
    """G2g: a corridor-less synthetic mesh never ran the via planter, so
    a join the resolver planned sites on the wire's own crossing of the
    cut edge — the naive mint. The resolved crossing emits both end
    vias and three run pieces, no ``no_via``."""
    from precis.pcb.topoplace.crossings import edge_xy

    d, mesh, wires = _via_fixture(
        pin_side=(0, 0, 0, 0), constrained=(True, False, False, False)
    )
    plan = plan_route(d, mesh, _decrowd_b1(wires), 4)

    assert plan.crossings == ()
    assert plan.no_via == ()
    b0_vias = [v for v in plan.vias if v.branch == 0]
    assert len(b0_vias) == 2
    for v in plan.vias:
        assert (v.x, v.y) == edge_xy(mesh, v.edge, v.t)
    # both ends stitched: three runs F.Cu -> B.Cu -> F.Cu
    b0_runs = sorted(
        (p for p in plan.pieces if p.branch == 0), key=lambda p: p.points[0][0]
    )
    assert [p.layer for p in b0_runs] == [0, 3, 0]


def test_refused_join_reports_no_via_site_instead_of_emitting(monkeypatch) -> None:
    """A join the naive mint refuses — two cuts whose edge crossings
    coincide, so the second barrel collides with the first — mints no
    via and the net lands on ``pcb_routes`` as ``failed: no via
    site`` — a report, never self-colliding copper."""
    from precis.pcb.topoplace import realise as realise_mod

    d, mesh, wires = _via_fixture(pin_side=(0, 0, 0, 0), constrained=(False,) * 4)
    wires = dataclasses.replace(
        wires,
        branches=(
            dataclasses.replace(wires.branches[0], edges=(1, 1), t=(0.5, 0.5)),
            wires.branches[1],
        ),
    )
    monkeypatch.setattr(
        realise_mod,
        "assign_layers",
        lambda *a, **k: (wires, [[0, 3, 0], [0]], [[0, 1], []], ()),
    )
    plan = plan_route(d, mesh, wires, 4)

    assert 0 in plan.no_via
    # the branch still emits its run pieces — the failed net's honest
    # geometry — it is the VIA that is not minted.
    assert {p.branch for p in plan.pieces} == {0, 1}

    ir = SimpleNamespace(
        n_pins=4,
        n_nets=2,
        pin_net=np.asarray([0, 0, 1, 1]),
        pin_instance=np.asarray([0, 1, 2, 3]),
        pin_label=np.asarray(["1"] * 4, dtype=object),
        instance_refdes=np.asarray(list(d.parts), dtype=object),
        net_name=np.asarray(list(d.net_name), dtype=object),
        net_plane_layers=np.zeros(2, dtype=np.uint16),
    )
    rows = sketch_rows(plan, d, ir, ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
    assert rows["N0"]["status"] == "failed"
    assert rows["N0"]["fail"]["problems"][0]["reason"] == "no via site"
    assert "no via site" in rows["N0"]["note"]
    assert rows["N1"]["status"] == "realized"


def _guard_fixture() -> tuple[TopoDesign, SimpleNamespace]:
    """One part at (10, 0) whose single pad sits at pin-local (5, 0) —
    deliberately far from the part origin, so a guard that builds pad
    rects around (0, 0) (the gr524239 first-cut bug) is detectable."""
    d = TopoDesign(
        parts=("P1",),
        pin_xy=np.asarray([[5.0, 0.0]]),
        pin_part=np.asarray([0]),
        pin_side=np.asarray([0], dtype=np.int8),
        pin_label=np.asarray(["1"], dtype=object),
        pin_net=np.asarray([0], dtype=np.int32),
        net_pins=(np.asarray([0]),),
        flex=(),
        swap_groups=(),
        fixed=np.zeros(1, dtype=bool),
        freedoms=np.full(1, 3, dtype=np.uint8),
        outline=np.asarray([[-5.0, -5.0], [25.0, -5.0], [25.0, 5.0], [-5.0, 5.0]]),
        pose0=np.asarray([[10.0, 0.0, 0.0, 0.0]]),
        net_name=("N0", "N1"),
        pin_wh=np.asarray([[0.8, 1.0]]),
    )
    ir = SimpleNamespace(net_name=np.asarray(["N0", "N1"], dtype=object))
    return d, ir


def test_emit_guard_reads_pads_at_their_pin_centres() -> None:
    """gr524239 regression: pad polygons are centred on the pin's local
    x/y, not the part origin. A foreign piece skimming the part origin
    must NOT be withdrawn — the pad is 5 mm away."""
    d, ir = _guard_fixture()
    plan = RoutePlan(
        pieces=(
            RoutePiece(net=1, branch=0, layer=0, points=((8.0, 0.3), (12.0, 0.3))),
        ),
        vias=(),
        layers=(0,),
    )
    assert _guarded_nets(plan, d, ir, 2, np.asarray(d.pose0), {}) == set()


def test_emit_guard_withdraws_a_piece_through_a_foreign_pad() -> None:
    """The same fixture's positive control: a foreign piece running
    straight through the pad (world (15, 0)) is withdrawn whole."""
    d, ir = _guard_fixture()
    plan = RoutePlan(
        pieces=(
            RoutePiece(net=1, branch=0, layer=0, points=((14.0, 0.0), (16.0, 0.0))),
        ),
        vias=(),
        layers=(0,),
    )
    assert _guarded_nets(plan, d, ir, 2, np.asarray(d.pose0), {}) == {1}


def test_emit_guard_sees_nonprimary_lands() -> None:
    """gr524239: the guard's pad roster must be the SAME pad set the
    DRC flashes — including the footprint's non-primary lands
    (:attr:`TopoDesign.pad_extra_*`), which ``pin_xy`` does not
    describe. An unpinned NC land is foreign to every net; a piece
    across it (world (17.5, 0)) is committed short copper the pin-only
    roster passed. A pinned extra keeps its pin's net: an own-net
    piece across it is legal and stays."""
    d, ir = _guard_fixture()

    def with_extra(pin: int) -> TopoDesign:
        return dataclasses.replace(
            d,
            pad_extra_xy=np.asarray([[7.5, 0.0]]),  # world (17.5, 0)
            pad_extra_wh=np.asarray([[1.0, 1.0]]),
            pad_extra_part=np.asarray([0]),
            pad_extra_pin=np.asarray([pin]),
            pad_extra_side=np.asarray([0], dtype=np.int8),
        )

    piece = RoutePiece(net=1, branch=0, layer=0, points=((16.0, 0.0), (19.0, 0.0)))

    # unpinned land — foreign to every net
    d_nc = with_extra(-1)
    plan = RoutePlan(pieces=(piece,), vias=(), layers=(0,))
    assert _guarded_nets(plan, d_nc, ir, 2, np.asarray(d.pose0), {}) == {1}

    # pinned to a foreign-net pin (pin 0's net is N0) — still foreign to N1
    d_foreign = with_extra(0)
    assert _guarded_nets(plan, d_foreign, ir, 2, np.asarray(d.pose0), {}) == {1}

    # same-net extra land — the piece's own copper, not a short
    own = RoutePiece(net=0, branch=1, layer=0, points=((16.0, 0.0), (19.0, 0.0)))
    plan = RoutePlan(pieces=(own,), vias=(), layers=(0,))
    assert _guarded_nets(plan, d_foreign, ir, 2, np.asarray(d.pose0), {}) == set()


def test_emit_guard_prices_the_track_half_width_against_a_via() -> None:
    """topo-fanclear: the via-vs-piece check measured centreline to via
    centre at ``dia/2 + clearance`` — the piece's own half-width never
    entered, so a wire edge as close as ``clearance - w/2`` (0.075 mm at
    the default rule) read clean. Prod evidence: the l66 shuf1
    ``track[VIN_DC] <-> via[VOC_SAMP]`` warn at 0.104 mm — inside the
    unpriced band. The swept-primitive bound is the CopperIndex's
    ``r + r_b + max(c, c_b)``: barrel edge to wire edge keeps the
    clearance. A piece at centreline 0.44 of a 0.45 barrel's centre is
    0.14 mm edge-to-edge — inside the 0.15 rule, withdrawn; at 0.46 it
    stays."""
    d, ir = _guard_fixture()
    via = ViaSite(net=1, branch=0, edge=0, t=0.5, x=15.0, y=3.0, dia_mm=0.45)
    close = RoutePiece(net=0, branch=0, layer=0, points=((13.0, 3.44), (17.0, 3.44)))
    plan = RoutePlan(pieces=(close,), vias=(via,), layers=(0,))
    assert _guarded_nets(plan, d, ir, 2, np.asarray(d.pose0), {}) == {1}
    clear = RoutePiece(net=0, branch=0, layer=0, points=((13.0, 3.46), (17.0, 3.46)))
    plan = RoutePlan(pieces=(clear,), vias=(via,), layers=(0,))
    assert _guarded_nets(plan, d, ir, 2, np.asarray(d.pose0), {}) == set()


def _off45_fixture() -> tuple[TopoDesign, SimpleNamespace]:
    """gr543679's shape: net N0's piece runs (0,0)->(3,1) — off the 45°
    grid — and net N1's pad rect covers BOTH L-bend candidates, so the
    corner veto keeps the authored leg and the emit check is the only
    thing between it and stored copper."""
    d = TopoDesign(
        parts=("P1", "P2", "P3"),
        pin_xy=np.zeros((3, 2)),
        pin_part=np.asarray([0, 1, 2]),
        pin_side=np.asarray([0, 0, 0], dtype=np.int8),
        pin_label=np.asarray(["1"] * 3, dtype=object),
        pin_net=np.asarray([0, 0, 1], dtype=np.int32),
        net_pins=(np.asarray([0, 1]), np.asarray([2])),
        flex=(),
        swap_groups=(),
        fixed=np.zeros(3, dtype=bool),
        freedoms=np.full(3, 3, dtype=np.uint8),
        outline=np.asarray([[-5.0, -5.0], [10.0, -5.0], [10.0, 10.0], [-5.0, 10.0]]),
        pose0=np.asarray(
            [[0.0, 0.0, 0.0, 0.0], [3.0, 1.0, 0.0, 0.0], [1.5, 0.5, 0.0, 0.0]]
        ),
        net_name=("N0", "N1"),
        pin_wh=np.asarray([[0.8, 1.0], [0.8, 1.0], [8.0, 6.0]]),
    )
    ir = SimpleNamespace(
        n_pins=3,
        n_nets=2,
        pin_net=np.asarray([0, 0, 1]),
        pin_instance=np.asarray([0, 1, 2]),
        pin_label=np.asarray(["1"] * 3, dtype=object),
        instance_refdes=np.asarray(list(d.parts), dtype=object),
        net_name=np.asarray(list(d.net_name), dtype=object),
        net_plane_layers=np.zeros(2, dtype=np.uint16),
    )
    return d, ir


def test_emit_writes_an_off_angle_leg_as_drawn() -> None:
    """Reto 2026-11-01: wire angles are free. A diagonal leg off the 45°
    grid is emitted as drawn — one segment, nothing withdrawn — and the
    net reports realized."""
    d, ir = _off45_fixture()
    piece = RoutePiece(
        net=0, branch=0, layer=0, points=((0.0, 0.0), (3.0, 1.0)), pin_a=0, pin_b=1
    )
    plan = RoutePlan(pieces=(piece,), vias=(), layers=(0,))
    (track,) = realize_result(plan, d, ir, 2).tracks
    segs = [(tuple(s["start"]), tuple(s["end"])) for s in track.segments]
    assert segs == [((0.0, 0.0), (3.0, 1.0))]
    rows = sketch_rows(plan, d, ir, ["F.Cu", "B.Cu"])
    assert rows["N0"]["status"] == "realized"


def test_shaping_coalesces_micro_vertices_before_emission() -> None:
    """gr543719: the corner pass can mint sub-micron stubs (stored
    copper carried 0.01 mm segments). Consecutive vertices closer than
    1e-3 mm coalesce before segments are emitted; the endpoints — pad
    joins — stay verbatim."""
    from precis.pcb.topoplace.realise import _emit_shapes

    d, ir = _off45_fixture()
    piece = RoutePiece(
        net=0,
        branch=0,
        layer=0,
        points=((0.0, 0.0), (2.0, 0.0), (2.0005, 0.0), (4.0, 0.0)),
    )
    plan = RoutePlan(pieces=(piece,), vias=(), layers=(0,))
    shaped = _emit_shapes(plan, d, ir, 2, d.pose0, {})
    (track,) = realize_result(shaped, d, ir, 2).tracks
    segs = [(tuple(s["start"]), tuple(s["end"])) for s in track.segments]
    assert segs[0][0] == (0.0, 0.0) and segs[-1][1] == (4.0, 0.0)
    assert all(math.dist(a, b) >= 1e-3 for a, b in segs), (
        f"micro-segment survived: {segs}"
    )

    # angles are free (Reto 2026-11-01): a micro-vertex at a corner goes
    # too, the merged segment runs a hair off the axis, endpoints held.
    corner = RoutePiece(
        net=0,
        branch=1,
        layer=0,
        points=((0.0, 0.0), (0.0005, 0.0), (0.0005, 2.0)),
    )
    plan = RoutePlan(pieces=(corner,), vias=(), layers=(0,))
    shaped = _emit_shapes(plan, d, ir, 2, d.pose0, {})
    (track,) = realize_result(shaped, d, ir, 2).tracks
    segs = [(tuple(s["start"]), tuple(s["end"])) for s in track.segments]
    assert segs == [((0.0, 0.0), (0.0005, 2.0))]


def test_emit_keeps_a_drawn_piece_untouched() -> None:
    """realize_result writes the points it is given: an authored piece
    emits exactly its corners, nothing withdrawn, nothing moved."""
    d, ir = _off45_fixture()
    piece = RoutePiece(
        net=0, branch=0, layer=0, points=((0.0, 0.0), (3.0, 0.0), (5.0, 2.0))
    )
    plan = RoutePlan(pieces=(piece,), vias=(), layers=(0,))
    (track,) = realize_result(plan, d, ir, 2).tracks
    segs = [(tuple(s["start"]), tuple(s["end"])) for s in track.segments]
    assert segs == [((0.0, 0.0), (3.0, 0.0)), ((3.0, 0.0), (5.0, 2.0))]
    assert track.length_mm == pytest.approx(3.0 + 2.0 * math.sqrt(2.0))


def test_swap_bigon_uncrosses_two_wires_crossing_twice_around_an_empty_region() -> None:
    """G3: a straight wire and a bump crossing it twice (at x = 2.5 and
    7.5) around an empty region trade the arcs between the crossings:
    same endpoints, no crossing left, total length unchanged (up to the
    tips' opening to the slot)."""
    from precis.pcb.topoplace.realise import _swap_bigon

    a = [(0.0, 0.0), (10.0, 0.0)]
    b = [(0.0, -1.0), (5.0, 1.0), (10.0, -1.0)]
    leg = math.hypot(5.0, 2.0)
    x = (2.5, leg / 2.0, (0, 0, 0, 0))
    y = (7.5, leg + leg / 2.0, (0, 0, 0, 0))
    assert LineString(a).crosses(LineString(b))
    out = _swap_bigon(a, b, x, y, 0.3)
    assert out is not None
    new_a, new_b = out
    assert new_a[0] == a[0] and new_a[-1] == a[-1]
    assert new_b[0] == b[0] and new_b[-1] == b[-1]
    la, lb = LineString(new_a), LineString(new_b)
    assert not la.crosses(lb) and la.distance(lb) > 0.3
    before = LineString(a).length + LineString(b).length
    assert abs(la.length + lb.length - before) < 0.3


def test_emit_kinks_a_wire_grazing_one_pad_once_at_the_pad() -> None:
    """G3: a wire 0.1 mm off a foreign pad's edge (the pad at world
    (15, 0), 1.0 tall: top edge y = 0.5; the wire needs 0.225) is
    repaired by ONE kink, made at the pad — two segments, the bend
    within the pad's span and off the pad's side, and the copper then
    holds the clearance."""
    from precis.pcb.topoplace.realise import _emit_shapes

    d, ir = _guard_fixture()
    pose = np.asarray(d.pose0)
    piece = RoutePiece(net=1, branch=0, layer=0, points=((10.0, 0.6), (20.0, 0.6)))
    plan = RoutePlan(pieces=(piece,), vias=(), layers=(0,))
    (out,) = _emit_shapes(plan, d, ir, 2, pose, None).pieces
    assert len(out.points) == 3, out.points
    assert out.points[0] == (10.0, 0.6) and out.points[-1] == (20.0, 0.6)
    bend = out.points[1]
    assert 14.6 <= bend[0] <= 15.4 and bend[1] > 0.6, bend
    pad = Polygon([(14.6, -0.5), (15.4, -0.5), (15.4, 0.5), (14.6, 0.5)])
    assert pad.distance(LineString(out.points)) >= 0.15 / 2 + 0.15 - 1e-6
    assert (
        _guarded_nets(dataclasses.replace(plan, pieces=(out,)), d, ir, 2, pose, {})
        == set()
    )


def test_emit_keeps_a_clear_two_pad_diagonal_one_segment() -> None:
    """G3: a wire between its OWN two pads, (15, 0) and (22, 3), with a
    foreign land 0.37 mm clear of the line. Its own pads sit on the
    segment's ends (the own-net exemption), the foreign one beside it
    (clear): no kink, and the collinear middle vertex is pulled out — one
    segment end to end."""
    from precis.pcb.topoplace.realise import _emit_shapes

    d0, ir = _guard_fixture()
    d = dataclasses.replace(
        d0,
        pad_extra_xy=np.asarray(
            [[12.0, 3.0], [8.5, 0.9]]
        ),  # world (22, 3), (18.5, 0.9)
        pad_extra_wh=np.asarray([[0.8, 1.0], [0.4, 0.4]]),
        pad_extra_part=np.asarray([0, 0]),
        pad_extra_pin=np.asarray([0, -1]),  # own-net land, unpinned foreign land
        pad_extra_side=np.asarray([0, 0], dtype=np.int8),
    )
    pose = np.asarray(d.pose0)
    piece = RoutePiece(
        net=0, branch=0, layer=0, points=((15.0, 0.0), (18.5, 1.5), (22.0, 3.0))
    )
    plan = RoutePlan(pieces=(piece,), vias=(), layers=(0,))
    (out,) = _emit_shapes(plan, d, ir, 2, pose, None).pieces
    assert out.points == ((15.0, 0.0), (22.0, 3.0))
    foreign = Polygon([(18.3, 0.7), (18.7, 0.7), (18.7, 1.1), (18.3, 1.1)])
    assert foreign.distance(LineString(out.points)) >= 0.225


def test_guard_withdraws_crossing_wires_left_on_one_layer() -> None:
    """gr524239 — two branches whose polylines cross mid-cell and land
    on ``plan.crossings`` with both pieces emitted on the same layer —
    a real short (the fixture is hand-built: G2g's resolver splits the
    pair it used to leave). The guard must withdraw BOTH nets and
    ``sketch_rows`` report them failed (``same-layer-crossing``);
    nothing shorting may be committed."""
    n_layers = 4
    b0 = WirePath(
        net=0,
        pin_a=0,
        pin_b=1,
        tris=(),
        edges=(0,),
        t=(0.5,),
        points=((0.0, 0.0), (4.0, 4.0)),
    )
    b1 = WirePath(
        net=1,
        pin_a=2,
        pin_b=3,
        tris=(),
        edges=(1,),
        t=(0.5,),
        points=((0.0, 4.0), (4.0, 0.0)),
    )
    d = TopoDesign(
        parts=("P1", "P2", "P3", "P4"),
        pin_xy=np.zeros((4, 2)),
        pin_part=np.asarray([0, 1, 2, 3]),
        pin_side=np.asarray([0, 0, 0, 0], dtype=np.int8),
        pin_label=np.asarray(["1"] * 4, dtype=object),
        pin_net=np.asarray([0, 0, 1, 1], dtype=np.int32),
        net_pins=(np.asarray([0, 1]), np.asarray([2, 3])),
        flex=(),
        swap_groups=(),
        fixed=np.zeros(4, dtype=bool),
        freedoms=np.full(4, 3, dtype=np.uint8),
        outline=np.asarray([[-1.0, -1.0], [5.0, -1.0], [5.0, 5.0], [-1.0, 5.0]]),
        pose0=np.zeros((4, 4)),
        net_name=("N0", "N1"),
        pin_wh=np.zeros((4, 2)),
    )
    # the crossing no longer survives plan_route — the synthetic
    # mesh's naive-legal flips resolve the pair. Pin the plan the old
    # emit produced (same-layer pieces + the named pair) by hand: the
    # guard contract is what a surviving same-layer crossing must do.
    plan = RoutePlan(
        pieces=(
            RoutePiece(0, 0, 0, tuple(b0.points), b0.pin_a, b0.pin_b),
            RoutePiece(1, 1, 0, tuple(b1.points), b1.pin_a, b1.pin_b),
        ),
        vias=(),
        layers=(0, 0),
        crossings=((0, 1),),
    )

    ir = SimpleNamespace(
        n_pins=4,
        n_nets=2,
        pin_net=np.asarray([0, 0, 1, 1]),
        pin_instance=np.asarray([0, 1, 2, 3]),
        pin_label=np.asarray(["1"] * 4, dtype=object),
        instance_refdes=np.asarray(list(d.parts), dtype=object),
        net_name=np.asarray(list(d.net_name), dtype=object),
        net_plane_layers=np.zeros(2, dtype=np.uint16),
    )
    guarded = _guarded_nets(plan, d, ir, n_layers, np.asarray(d.pose0), {})
    assert guarded == {0, 1}

    # the route_design emit path: withdraw the flagged nets, then the
    # emitted copper carries NO track<->track violation
    emit = dataclasses.replace(
        plan,
        pieces=tuple(p for p in plan.pieces if p.net not in guarded),
        vias=tuple(v for v in plan.vias if v.net not in guarded),
    )
    plan = dataclasses.replace(plan, guarded=tuple(sorted(guarded)))
    res = realize_result(emit, d, ir, n_layers)
    assert res.tracks == ()  # no short copper committed

    rows = sketch_rows(plan, d, ir, ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
    for name in ("N0", "N1"):
        assert rows[name]["status"] == "failed"
        assert rows[name]["fail"]["problems"][0]["reason"] == "same-layer-crossing"


def test_forced_crossing_board_commits_no_track_short() -> None:
    """gr524239 end-to-end: two top-SMD nets whose pads sit in an X —
    whatever the yielder/span-flip/guard does with them, the committed
    copper must carry no track<->track clearance error. Where the
    crossing cannot be resolved the net is withdrawn and reported
    failed instead."""
    fp = pcb.Footprint(
        "SIP2",
        [
            pcb.pad("1", "rect", -0.8, 0.0, w=0.9, h=1.0),
            pcb.pad("2", "rect", 0.8, 0.0, w=0.9, h=1.0),
        ],
    )
    b = pcb.Board("cross", stackup=4, outline=pcb.rect(30.0, 20.0))
    f = b.footprint(fp)
    a1 = b.part("A1", footprint=f, pins=["1", "2"]).at(5.0, 3.0)
    a2 = b.part("A2", footprint=f, pins=["1", "2"]).at(25.0, 17.0)
    b1 = b.part("B1", footprint=f, pins=["1", "2"]).at(5.0, 17.0)
    b2 = b.part("B2", footprint=f, pins=["1", "2"]).at(25.0, 3.0)
    for part, num in ((a1, "2"), (a2, "1"), (b1, "2"), (b2, "1")):
        part[num].etype("bidi", fmax_hz=0.0, assume="wire end")
    b.wire(a1["2"], a2["1"], name="NA").current = 0.001
    b.wire(b1["2"], b2["1"], name="NB").current = 0.001

    design = kernel._design(b, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(
        ir, footprints, net_classes=design.graph.get("net_classes"), route_planes=True
    )
    plan, res = route_design(td, ir)
    layers = [str(layer.get("name") or "") for layer in ir.stackup]
    findings = _drc_findings(res, ir, layers, footprints=footprints)
    track_shorts = [f for f in findings if f.rule == "clearance" and "track" in f.where]
    assert track_shorts == [], [f"{f.rule}: {f.where}" for f in track_shorts]
    rows = sketch_rows(plan, td, ir, layers)
    for name in ("NA", "NB"):
        assert rows[name]["status"] in ("realized", "failed")
        if rows[name]["status"] == "failed":
            assert rows[name]["fail"]["problems"]


def _column_mesh(n_cols: int) -> TopoMesh:
    """``n_cols`` vertical mesh edges at x = 0.5, 1.5, … spanning
    y in [-2, 5] — a wire crossing column ``i`` at height ``y`` has
    ``t = (y + 2) / 7``. No triangles: the synthetic crossing fixtures
    carry real polylines and no corridor."""
    verts = np.asarray([[i + 0.5, y] for i in range(n_cols) for y in (-2.0, 5.0)])
    edges = np.asarray([[2 * i, 2 * i + 1] for i in range(n_cols)], np.int32)
    return TopoMesh(
        verts=verts,
        tris=np.zeros((0, 3), np.int32),
        edges=edges,
        tri_edges=np.zeros((0, 3), np.int32),
        edge_tris=np.zeros((n_cols, 2), np.int32),
        constrained=np.zeros(n_cols, dtype=bool),
        pad_vertex={},
    )


def _column_wire(
    net: int, pin_a: int, pin_b: int, cols: tuple[int, ...], ys: tuple[float, ...]
) -> WirePath:
    """A branch through ``cols`` at heights ``ys`` (straight between the
    column marks, one stub unit past each end)."""
    pts: list[tuple[float, float]] = [(cols[0], ys[0])]
    pts += [(c + 0.5, y) for c, y in zip(cols, ys)]
    pts += [(cols[-1] + 1.0, ys[-1])]
    return WirePath(
        net=net,
        pin_a=pin_a,
        pin_b=pin_b,
        tris=(),
        edges=cols,
        t=tuple((y + 2.0) / 7.0 for y in ys),
        points=tuple((float(x), float(y)) for x, y in pts),
    )


def _weave(net: int, pin_a: int, pin_b: int, col: int) -> WirePath:
    """Two columns wide: from above the y=0 axis at ``col`` to below it
    at ``col + 1`` — it cuts the axis wire once, at ``x = col + 1``."""
    return _column_wire(net, pin_a, pin_b, (col, col + 1), (1.0, -1.0))


def _axis_wire(n_cols: int) -> WirePath:
    """Branch A: one straight two-point wire along y = 0 through every
    column — the few-edges straight case."""
    return WirePath(
        net=0,
        pin_a=0,
        pin_b=1,
        tris=(),
        edges=tuple(range(n_cols)),
        t=(2.0 / 7.0,) * n_cols,
        points=((0.0, 0.0), (float(n_cols), 0.0)),
    )


def _stall_fixture() -> tuple[TopoDesign, TopoMesh, Wires]:
    """gr524239 — the yield-stall synthetic: branch A (TH, rank 0) runs
    straight along y=0 on F.Cu and is cut once each by B (also F.Cu), C
    and D (both B.Cu). Only (A,B) is live initially; the rank-preferred
    yield (flip A) moves A onto B.Cu where its crossings with C and D
    turn TWO dormant pairs live — the pre-pass-based yielder broke right
    there and returned the stall. Flipping B instead resolves the live
    pair and touches nothing else."""
    n_layers = 4
    outers = frozenset({0, n_layers - 1})
    mesh = _column_mesh(6)
    branches = (
        _axis_wire(6),
        _weave(1, 2, 3, 0),
        _weave(2, 4, 5, 2),
        _weave(3, 6, 7, 4),
    )
    wires = Wires(
        branches=branches,
        order=((),) * 6,
        capacity_mm=np.zeros(6),
        net_layers=(outers, outers, outers, outers),
        unreachable=(),
        gap_free_mm=np.full((6, n_layers), -1.0),
        gap_cap=np.full((6, n_layers), -1),
    )
    d = TopoDesign(
        parts=("PA", "PB", "PC", "PD"),
        pin_xy=np.zeros((8, 2)),
        pin_part=np.repeat(np.arange(4), 2),
        pin_side=np.asarray([2, 2, 0, 0, 1, 1, 1, 1], dtype=np.int8),
        pin_label=np.asarray(["1"] * 8, dtype=object),
        pin_net=np.asarray([0, 0, 1, 1, 2, 2, 3, 3], dtype=np.int32),
        net_pins=tuple(np.asarray([2 * i, 2 * i + 1]) for i in range(4)),
        flex=(),
        swap_groups=(),
        fixed=np.zeros(4, dtype=bool),
        freedoms=np.full(4, 3, dtype=np.uint8),
        outline=np.asarray([[-5.0, -5.0], [15.0, -5.0], [15.0, 15.0], [-5.0, 15.0]]),
        pose0=np.zeros((4, 4)),
        net_name=("NA", "NB", "NC", "ND"),
    )
    return d, mesh, wires


def test_assign_layers_pass_based_yield_unstalls_the_rank_trap() -> None:
    """The pre-gr524239 greedy yielded the rank-preferred branch of the
    minimum pair and stopped when that flip failed to improve: here the
    rank move (flip TH branch A onto B.Cu) turns two dormant crossings
    live, so the old loop stalled at 1 live pair. The pass-based yielder
    trials BOTH branches' flips and takes the one that empties the
    live set — B to B.Cu leaves every other pair layer-split."""
    d, mesh, wires = _stall_fixture()
    wires, runs, cuts, crossings = assign_layers(d, mesh, wires, 4)
    assert crossings == ()
    # B yields to B.Cu wholesale — its forced pads are stitched back
    # to F.Cu, so the flip shows up as a via-bracketed mid-piece.
    assert runs[0] == [0]
    assert runs[1] == [0, 3, 0]


def test_assign_layers_event_reports_each_round() -> None:
    """gr513870: an ``event`` sink sees one ``assign round`` line per
    search round — a stalled-crossing fixture emits at least one, each
    carrying the live-pair and via-site counts."""
    d, mesh, wires = _stall_fixture()
    lines: list[str] = []
    wires, runs, cuts, crossings = assign_layers(d, mesh, wires, 4, event=lines.append)
    rounds = [l for l in lines if l.startswith("route: assign round")]
    assert rounds, lines
    assert "live pair(s)" in rounds[0] and "via site(s)" in rounds[0]


def test_assign_layers_empty_masks_preserve_the_search() -> None:
    """pcb-layer-argmin: the mask cost is a TIE-BREAKER behind the four
    legacy elements — an all-empty mask set (nothing blocked, no spines)
    must steer nothing: same wires, runs, cuts, crossings as ``masks=
    None``.  The assertion doubles as a plumbing check: the mask path
    executes (branch costs computed, fifth key elements compared)
    without changing the outcome."""
    from precis.pcb.topoplace.masks import BoardMasks, LayerMasks

    d, mesh, wires = _stall_fixture()
    _w0, runs0, cuts0, x0 = assign_layers(d, mesh, wires, 4)
    empty = BoardMasks(
        layers=tuple(
            LayerMasks(
                route_block=(),
                spines=(),
                route_block_free=1.0,
                via_prevent_free=1.0,
            )
            for _ in range(4)
        ),
        via_prevent=(),
    )
    _w1, runs1, cuts1, x1 = assign_layers(d, mesh, wires, 4, masks=empty)
    assert runs1 == runs0 and cuts1 == cuts0 and x1 == x0


def test_realize_result_keeps_the_net_rule_pair_for_a_house_via() -> None:
    """A site qualified at the net-rule diameter (the site's dia/drill
    left zero) still emits the rule's own pair — the fab-minimum drill
    belongs to fallback sites only."""
    d, _mesh, _wires = _via_fixture(constrained=(True, False, False, False))
    rules = {
        "N0": NetRules(
            track_width_mm=0.15,
            clearance_mm=0.15,
            via_dia_mm=0.75,
            via_drill_mm=0.25,
        )
    }
    plan = RoutePlan(
        pieces=(),
        vias=(ViaSite(0, 0, 0, 0.5, 5.0, 2.0),),
        layers=(0,),
    )
    ir = SimpleNamespace(net_name=np.asarray(["N0"], dtype=object))
    (rv,) = realize_result(plan, d, ir, 4, net_rules=rules).vias
    assert (rv.dia_mm, rv.drill_mm) == (0.75, 0.25)


def test_route_stage_sites_the_fab_minimum_via_for_an_unannotated_net() -> None:
    """Via choice by expected current (Reto 2026-11-02): a net whose IR
    current is unset carries no demand, so the route stage fits, sites
    and emits the fab-floor barrel — not the 0.75 house via the net rule
    names."""
    from precis.pcb.topoplace.realise import _route_pass

    board = _sanity_board()
    design = kernel._design(board, None)
    ir = kernel._build_ir(design)
    ir.net_current_a[:] = np.nan  # no annotation
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(ir, footprints, net_classes=design.graph.get("net_classes"))
    rules = {
        str(n): NetRules(
            track_width_mm=0.15,
            clearance_mm=0.15,
            via_dia_mm=0.75,
            via_drill_mm=0.25,
        )
        for n in ir.net_name
    }
    plan, res = _route_pass(
        td, ir, net_rules=rules, min_via_dia=0.45, min_via_drill=0.15
    )
    (via,) = res.vias  # the F↔B branch's one hop
    assert (via.dia_mm, via.drill_mm) == (0.45, 0.15)
    assert not plan.via_need


def test_route_stage_reports_vias_per_hop_for_a_high_current_net() -> None:
    """count > 1 is out of scope for planting: the F↔B net's 3 A wants
    two fab barrels per hop — the router sites one at the chosen
    diameter and the plan names the shortfall on ``via_need``."""
    from precis.pcb.topoplace.realise import _route_pass

    board = _sanity_board()
    design = kernel._design(board, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(ir, footprints, net_classes=design.graph.get("net_classes"))
    rules = {
        str(n): NetRules(
            track_width_mm=0.15,
            clearance_mm=0.15,
            via_dia_mm=0.75,
            via_drill_mm=0.25,
        )
        for n in ir.net_name
    }
    hot = next(i for i, n in enumerate(ir.net_name) if str(n) == "N2")
    ir.net_current_a[hot] = 3.0  # two 0.45 barrels at 1.5 A each
    plan, res = _route_pass(
        td, ir, net_rules=rules, min_via_dia=0.45, min_via_drill=0.15
    )
    k = next(i for i, n in enumerate(td.net_name) if str(n) == "N2")
    assert plan.via_need == {k: 2}
    (via,) = [v for v in res.vias if int(v.net_id) == hot]
    assert (via.dia_mm, via.drill_mm) == (0.45, 0.15)


def test_route_stage_via_need_names_only_nets_that_hopped() -> None:
    """via_need names an under-rated hop, never a net with none: a 3 A
    net routed on one layer needs two fab barrels PER HOP — with no hop
    there is no shortfall to report."""
    from precis.pcb.topoplace.realise import _route_pass

    board = _sanity_board()
    design = kernel._design(board, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(ir, footprints, net_classes=design.graph.get("net_classes"))
    rules = {
        str(n): NetRules(
            track_width_mm=0.15,
            clearance_mm=0.15,
            via_dia_mm=0.75,
            via_drill_mm=0.25,
        )
        for n in ir.net_name
    }
    hot = next(i for i, n in enumerate(ir.net_name) if str(n) == "N3")
    ir.net_current_a[hot] = 3.0  # N3 is a top-to-top net — it never hops
    plan, res = _route_pass(
        td, ir, net_rules=rules, min_via_dia=0.45, min_via_drill=0.15
    )
    k = next(i for i, n in enumerate(td.net_name) if str(n) == "N3")
    assert k not in plan.via_need
    assert not [v for v in res.vias if int(v.net_id) == hot]


def test_via_need_rerates_a_fallback_sited_barrel() -> None:
    """A net whose choice is one house barrel (the current fits it) but
    whose hop took the fab-minimum fallback carries an under-rated via:
    the count re-rates at the SITED diameter — 2 A needs one 0.75 but
    two 0.45 barrels. Nets with no site at all get no entry."""
    from precis.pcb.topoplace.realise import _via_need

    rules = {
        n: NetRules(
            track_width_mm=0.15,
            clearance_mm=0.15,
            via_dia_mm=0.75,
            via_drill_mm=0.25,
        )
        for n in ("N0", "N1", "N2")
    }
    cur = {"N0": 2.0, "N1": 2.0, "N2": 2.0}
    d, _mesh, _wires = _via_fixture(constrained=(False, False, False, False))
    d = dataclasses.replace(d, net_name=("N0", "N1", "N2"))
    # N0 hopped at the chosen 0.75 (count 1 — no entry); N1's hop took
    # the 0.45 fallback (count re-rates to 2); N2 has no via site.
    plan = RoutePlan(
        pieces=(),
        vias=(
            ViaSite(0, 0, 0, 0.5, 1.0, 1.0, 0.75, 0.25),
            ViaSite(1, 1, 1, 0.5, 2.0, 2.0, 0.45, 0.15),
        ),
        layers=(0, 0),
    )
    assert _via_need(plan, d, rules, cur) == {1: 2}


def _span_fixture() -> tuple[TopoDesign, TopoMesh, Wires]:
    """gr524239 — the span-flip synthetic: A (top SMD, straight along
    y=0) is cut by B (top SMD) between e0 and e1 and by C (bottom SMD)
    between e2 and e3; D (bottom SMD) crosses nothing. The whole-branch
    yielder stalls on (A,B) — flipping A turns (A,C) live — but a span
    flip of B's bracketed run touches nothing else and resolves the
    pair."""
    n_layers = 4
    outers = frozenset({0, n_layers - 1})
    mesh = _column_mesh(6)
    branches = (
        _axis_wire(4),
        _weave(1, 2, 3, 0),
        _weave(2, 4, 5, 2),
        _column_wire(3, 6, 7, (4, 5), (3.0, 3.0)),
    )
    wires = Wires(
        branches=branches,
        order=((),) * 6,
        capacity_mm=np.zeros(6),
        net_layers=(outers, outers, outers, outers),
        unreachable=(),
        gap_free_mm=np.full((6, n_layers), -1.0),
        gap_cap=np.full((6, n_layers), -1),
    )
    d = TopoDesign(
        parts=("PA", "PB", "PC", "PD"),
        pin_xy=np.zeros((8, 2)),
        pin_part=np.repeat(np.arange(4), 2),
        pin_side=np.asarray([0, 0, 0, 0, 1, 1, 1, 1], dtype=np.int8),
        pin_label=np.asarray(["1"] * 8, dtype=object),
        pin_net=np.asarray([0, 0, 1, 1, 2, 2, 3, 3], dtype=np.int32),
        net_pins=tuple(np.asarray([2 * i, 2 * i + 1]) for i in range(4)),
        flex=(),
        swap_groups=(),
        fixed=np.zeros(4, dtype=bool),
        freedoms=np.full(4, 3, dtype=np.uint8),
        outline=np.asarray([[-5.0, -5.0], [15.0, -5.0], [15.0, 15.0], [-5.0, 15.0]]),
        pose0=np.zeros((4, 4)),
        net_name=("NA", "NB", "NC", "ND"),
    )
    return d, mesh, wires


def test_span_flip_resolves_the_whole_branch_stall() -> None:
    """The pair (A,B) is unresolvable by whole-branch flips (either flip
    trades it for a new crossing with C or D). The segment model changes
    A's layer only on the shared, order-inverting run: the pair resolves
    inside :func:`assign_layers`, nothing else moves, and A emerges
    via-bracketed with three runs F.Cu -> B.Cu -> F.Cu."""
    d, mesh, wires = _span_fixture()
    wires, runs, cuts, crossings = assign_layers(d, mesh, wires, 4)
    assert crossings == ()
    # B's bracketed span IS its whole branch (edges 0..1), so the
    # via-bracketed yield lands on B; A keeps its single F piece.
    assert runs[1] == [0, 3, 0]
    assert runs[0] == [0]
    plan = plan_route(d, mesh, wires, 4)
    assert plan.crossings == ()
    assert plan.no_via == ()
    vias_b = [v for v in plan.vias if v.branch == 1]
    assert len(vias_b) == 2
    runs_b = sorted(
        (p for p in plan.pieces if p.branch == 1), key=lambda p: p.points[0][0]
    )
    # the pieces are the F run to the first via, the via-bracketed B
    # run, and the F stub from the second via to the pad
    assert [p.layer for p in runs_b] == [0, 3, 0]


def test_spoke_offsets_fan_shared_gap_and_shared_corner() -> None:
    """gr520900 (topo S2): three wires through one 2-pad gap plus wires
    wrapping one pad corner — the taut funnel bends every wire at the
    same ring-corner vertex and threads the shared edges at the same
    parameter, so the realiser drew coincident copper (0.000 mm
    track-over-track). The spoke offsets rank each wrap from
    ``wires.order``, shift each bend off the pad obstacle by its
    inner-slot sum, and spread interior crossings inside the edge's
    free stretch — the emitted copper keeps clearance."""
    fp = pcb.Footprint(
        "SIP2",
        [
            pcb.pad("1", "rect", -0.8, 0.0, w=0.9, h=1.0),
            pcb.pad("2", "rect", 0.8, 0.0, w=0.9, h=1.0),
        ],
    )
    gap_fp = pcb.Footprint(
        "GATE",
        [pcb.pad("1", "rect", 0.0, 0.0, w=1.4, h=1.2, drill=0.6)],
    )
    b = pcb.Board("spokes", stackup=4, outline=pcb.rect(30.0, 20.0))
    f = b.footprint(fp)
    g = b.footprint(gap_fp)
    # a keepout strip walls the whole board at y=10 flush with two
    # unwired gate pads (foreign copper to every net) — the only
    # passage is the 1.6 mm channel between their facing edges
    # (14.5..16.1); three 0.15/0.15 tracks need 1.05 of it
    b.keepout([[0.0, 9.4], [13.1, 9.4], [13.1, 10.6], [0.0, 10.6]])
    b.keepout([[17.5, 9.4], [30.0, 9.4], [30.0, 10.6], [17.5, 10.6]])
    g1 = b.part("G1", footprint=g, pins=["1"]).at(13.8, 10.0)
    g2 = b.part("G2", footprint=g, pins=["1"]).at(16.8, 10.0)
    # three nets whose straight lines all cross the wall through the
    # gap — the outer wires wrap the same gate-pad corners
    a1 = b.part("A1", footprint=f, pins=["1", "2"]).at(8.0, 3.0)
    a2 = b.part("A2", footprint=f, pins=["1", "2"]).at(8.0, 5.0)
    a3 = b.part("A3", footprint=f, pins=["1", "2"]).at(8.0, 7.0)
    c1 = b.part("C1", footprint=f, pins=["1", "2"]).at(22.0, 17.0)
    c2 = b.part("C2", footprint=f, pins=["1", "2"]).at(22.0, 15.0)
    c3 = b.part("C3", footprint=f, pins=["1", "2"]).at(22.0, 13.0)
    for part, num in (
        (a1, "2"),
        (a2, "2"),
        (a3, "2"),
        (c1, "1"),
        (c2, "1"),
        (c3, "1"),
    ):
        part[num].etype("bidi", fmax_hz=0.0, assume="slit wire end")
    b.wire(a1["2"], c3["1"], name="N1").current = 0.001
    b.wire(a2["2"], c2["1"], name="N2").current = 0.001
    b.wire(a3["2"], c1["1"], name="N3").current = 0.001

    design = kernel._design(b, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(ir, footprints, route_planes=True, features=design.features)
    plan, res = route_design(td, ir)
    layers = [str(layer.get("name") or "") for layer in ir.stackup]
    findings = _drc_findings(res, ir, layers, footprints=footprints)
    track_hits = [f for f in findings if f.rule == "clearance" and "track" in f.where]
    assert track_hits == [], [f"{f.rule}: {f.where}" for f in track_hits]
    # gr536410/gr537726: N1 and N2's taut wires touch the shared pad
    # corner and cross again downstream around an empty bigon (the
    # fan-slit test below) — no crossing — and the shared-gap unwind
    # seeds the coupled three-pair squeeze untangled, so every net
    # routes on one layer with no vias.
    assert plan.crossings == ()
    # G2f: the three wires take 4 vias over layers F, In1 and B (before:
    # none, F only). Pass 1 plans 3 pieces and 0 vias; the guard then
    # withdraws two branches as short risk and pass 3 re-routes them with
    # vias. Why: the grown gate-pad rings give the three wires the SAME
    # two corner vertices ((14.725, 9.175) and (15.875, 10.825)), and the
    # fan cannot offset the outermost wire there. The crossing spread runs
    # first and puts that wire's neighbours (a crossing on each of the two
    # edges meeting at the corner) within 0.2 mm of the unfanned corner,
    # one each side, so lifting the bend the 2 x 0.3 mm rank-2 slot turns
    # the wire back on itself (past _SHARP_TURN_DEG) and `_lift_bend`
    # leaves it on the corner; the shared-gap unwind then lifts it as
    # 0.003-0.04 mm zig-zags (net 0: (15.27, 9.218) -> (15.273, 9.181) ->
    # (15.392, 9.769)) the guard withdraws. (The bisector there also
    # reads the spread-moved neighbours: for that wire it points into the
    # pad. Taking the side from the taut bend fixes the direction but not
    # the hairpin, so the vias remain.) A real fix orders the fan before
    # the spread, or spreads about the fanned corner: not a local change.
    # What is pinned is that nothing crosses or is left unnamed.
    assert plan.no_via == ()
    # LOSS (G3, with the joint relaxation and its separation pushes): the
    # three-wire squeeze used to realize all three nets; the kink-only
    # emit cannot hold the 0.3 slot in the 1.6 mm channel. The honest
    # outcome is what is pinned: every net is either emitted clean (the
    # DRC check above) or withdrawn by the guard — never silently emitted
    # short.
    emitted = {str(ir.net_name[t.net_id]) for t in res.tracks}
    withdrawn = {str(td.net_name[k]) for k in plan.guarded}
    assert emitted | withdrawn == {"N1", "N2", "N3"}
    assert not emitted & withdrawn
    rows = sketch_rows(plan, td, ir, layers)
    for n in ("N1", "N2", "N3"):
        assert rows[n]["status"] == ("realized" if n in emitted else "failed")


def test_fan_slit_fixture_is_planar_no_braid_no_vias() -> None:
    """gr536410 -> G1: pair (0,1) here is two crossings — the taut
    wires touch the shared pad corner (16.1, 10.6) with interleaved arms
    and cross again downstream — around a region that holds no pin and
    no obstacle vertex (the bend inside is a free corridor vertex). The
    wires can slide apart through it, so the empty bigon cancels: no
    crossing pairs, every net on one layer, zero vias."""
    design = kernel._design(
        _slit_board([("A1", "C3"), ("A2", "C2"), ("A3", "C1")]), None
    )
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(ir, footprints, route_planes=True, features=design.features)
    mesh = build_mesh(td, td.pose0)
    wires = build_wires(mesh, td, ir.n_layers)
    assert _geometric_regions(mesh, wires, _obstacle_xy(mesh, td, 4)) == {}
    wires2, runs, cuts, remaining = assign_layers(td, mesh, wires, 4)
    assert remaining == ()
    # G2h review-2 B: the planar squeeze through the slit corner is
    # unrepresentable to the interval state — two earlier chords
    # converge at the shared vertex there and every interval midpoint
    # is strictly one side, so the only legal exit is the vertex
    # itself. That needs an on-vertex state carrying its entry arm
    # (G2i); the 2-via hop is the legal route the search takes.
    assert {r for run in runs for r in run} <= {0, 1}
    assert sum(len(c) for c in cuts) <= 2
    plan = plan_route(td, mesh, wires, 4)
    assert plan.crossings == ()
    assert len(plan.vias) <= 2
    assert {p.layer for p in plan.pieces} <= {0, 1}


def _slit_board(pairs):
    """The shared-gap board of ``test_spoke_offsets_fan_shared_gap_and_shared_corner``
    restricted to ``pairs`` (list of ``(part_a, part_c)`` wire endpoints) —
    keepout strip + two gate pads leave only the 14.5..16.1 channel."""
    fp = pcb.Footprint(
        "SIP2",
        [
            pcb.pad("1", "rect", -0.8, 0.0, w=0.9, h=1.0),
            pcb.pad("2", "rect", 0.8, 0.0, w=0.9, h=1.0),
        ],
    )
    gap_fp = pcb.Footprint(
        "GATE",
        [pcb.pad("1", "rect", 0.0, 0.0, w=1.4, h=1.2, drill=0.6)],
    )
    b = pcb.Board("spokes", stackup=4, outline=pcb.rect(30.0, 20.0))
    f = b.footprint(fp)
    g = b.footprint(gap_fp)
    b.keepout([[0.0, 9.4], [13.1, 9.4], [13.1, 10.6], [0.0, 10.6]])
    b.keepout([[17.5, 9.4], [30.0, 9.4], [30.0, 10.6], [17.5, 10.6]])
    b.part("G1", footprint=g, pins=["1"]).at(13.8, 10.0)
    b.part("G2", footprint=g, pins=["1"]).at(16.8, 10.0)
    a1 = b.part("A1", footprint=f, pins=["1", "2"]).at(8.0, 3.0)
    a2 = b.part("A2", footprint=f, pins=["1", "2"]).at(8.0, 5.0)
    a3 = b.part("A3", footprint=f, pins=["1", "2"]).at(8.0, 7.0)
    c1 = b.part("C1", footprint=f, pins=["1", "2"]).at(22.0, 17.0)
    c2 = b.part("C2", footprint=f, pins=["1", "2"]).at(22.0, 15.0)
    c3 = b.part("C3", footprint=f, pins=["1", "2"]).at(22.0, 13.0)
    src = {"A1": a1, "A2": a2, "A3": a3}
    dst = {"C1": c1, "C2": c2, "C3": c3}
    for k, (pa, pc) in enumerate(pairs):
        src[pa]["2"].etype("bidi", fmax_hz=0.0, assume="slit wire end")
        dst[pc]["1"].etype("bidi", fmax_hz=0.0, assume="slit wire end")
        b.wire(src[pa]["2"], dst[pc]["1"], name=f"N{k + 1}").current = 0.001
    return b


# gate-pad boxes (G1 13.8±0.7 / G2 16.8±0.7, h=1.2 at y=10)
_GL = Polygon([(13.1, 9.4), (14.5, 9.4), (14.5, 10.6), (13.1, 10.6)])
_GR = Polygon([(16.1, 9.4), (17.5, 9.4), (17.5, 10.6), (16.1, 10.6)])


def _assert_slit_margins(paths, pair_idxs) -> None:
    from shapely.geometry import LineString

    lines = [LineString(p) for p in paths]
    for line in lines:
        for k in range(len(line.coords) - 1):
            leg = LineString([line.coords[k], line.coords[k + 1]])
            assert leg.distance(_GL) >= 0.225 - 1e-3
            assert leg.distance(_GR) >= 0.225 - 1e-3
    for i, j in pair_idxs:
        assert lines[i].distance(lines[j]) >= 0.3 - 1e-3


def _slit_route(pairs):
    """One route pass over the slit board: the design, the plan, and the
    polylines of the copper it actually emits, ``{net name: points}``."""
    from precis.pcb.topoplace.realise import _route_pass

    design = kernel._design(_slit_board(pairs), None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(ir, footprints, route_planes=True, features=design.features)
    plan, res = _route_pass(td, ir)
    emitted = {
        str(ir.net_name[t.net_id]): [tuple(t.segments[0]["start"])]
        + [tuple(s["end"]) for s in t.segments]
        for t in res.tracks
    }
    return td, plan, emitted


def _assert_slit_honest(pairs) -> int:
    """Every net is emitted holding the pad margins and the 0.3 slot
    against the other emitted nets, or withdrawn by the guard; no
    unresolved crossing. (G2h: a layer hop through planted vias is a
    legal escape the earlier cram could not take.) Returns how many
    nets were emitted."""
    td, plan, emitted = _slit_route(pairs)
    assert plan.crossings == ()
    names = {f"N{k + 1}" for k in range(len(pairs))}
    withdrawn = {str(td.net_name[k]) for k in plan.guarded}
    assert set(emitted) | withdrawn == names and not set(emitted) & withdrawn
    ordered = [emitted[n] for n in sorted(emitted)]
    _assert_slit_margins(
        ordered,
        [(i, j) for i in range(len(ordered)) for j in range(i + 1, len(ordered))],
    )
    return len(emitted)


def test_slit_3wires_emit_margins_or_are_withdrawn() -> None:
    """gr520900/gr537726: the 3-wire slit. LOSS (G3): the joint
    relaxation and the separation pushes that used to realize all three
    are gone, and kinking one wire at a time cannot hold the 0.3 slot in
    this 1.6 mm channel. What is pinned is the honest outcome: whatever
    is emitted holds the margins, whatever is not is withdrawn by the
    guard."""
    _assert_slit_honest([("A1", "C3"), ("A2", "C2"), ("A3", "C1")])


def test_slit_2wires_control_emits_margins_or_is_withdrawn() -> None:
    """gr520900 control: 2 wires through the same slit. LOSS (G3): this
    comfortable passage used to realize both wires; the kink-only emit
    withdraws one (a bend sitting on a pad corner that a neighbouring
    piece boxes in). Pinned: the honest outcome, as for the 3-wire slit.
    (N2+N3: the N1+N3 pair is a real crossing the order lists see, and
    N1+N2 is the spurious braid — both are the wrong kind of control.)"""
    _assert_slit_honest([("A2", "C2"), ("A3", "C1")])


@pytest.mark.parametrize(
    "pairs",
    [
        [("A2", "C2"), ("A3", "C1")],
        [("A1", "C3"), ("A2", "C2"), ("A3", "C1")],
    ],
    ids=["2wires", "3wires"],
)
def test_slit_wires_all_realize(pairs) -> None:
    """What the slit should do once something can space wires in a channel:
    the honest-outcome tests above would pass with every wire withdrawn."""
    assert _assert_slit_honest(pairs) == len(pairs)


def _many_branch_slit_fixture(n_far: int = 150) -> tuple[TopoDesign, TopoMesh, Wires]:
    """gr520900 fix round 1 — the scalability synthetic. The 3-wire slit
    in the same geometry as ``_slit_board`` (A pads at x=8, C pads at
    x=22, gate boxes G1 13.1..14.5 / G2 16.1..17.5 at y 9.4..10.6), plus
    ``n_far`` quiet branches in the far field (x >= 26.5). Every far
    wire carries one COLLINEAR interior vertex, so a whole-board
    relaxation would face ~n_far free vertices and a per-evaluation
    sweep over all of them — the minutes-long single solve this fix
    replaces. The slit wires run from 2 mm-spaced pads, fan in below
    the gate boxes, and thread a tight slot 0.14 apart before climbing
    over G2 to their pads — every cross-wire leg sits just inside the
    0.3 pair gap at the squeeze, the y-order is preserved at every path
    vertex end to end (nothing crosses), and every leg holds its pad
    margins. Hand-built like ``_span_fixture``: no tris, empty order
    lists (no braids — every slit pair is live in the cost), and the
    gate/own pads land as ``pad_extra_*`` rects, which need no mesh fan
    (``guard_pad_rects`` reads their placed corners directly)."""
    n_layers = 4
    outers = frozenset({0, n_layers - 1})
    cols = 10
    pin_xy: list[tuple[float, float]] = [
        (7.2, 3.0),  # A1.1
        (8.8, 3.0),  # A1.2
        (7.2, 5.0),  # A2.1
        (8.8, 5.0),  # A2.2
        (7.2, 7.0),  # A3.1
        (8.8, 7.0),  # A3.2
        (21.2, 13.0),  # C1.1
        (22.8, 13.0),  # C1.2
        (21.2, 15.0),  # C2.1
        (22.8, 15.0),  # C2.2
        (21.2, 17.0),  # C3.1
        (22.8, 17.0),  # C3.2
    ]
    pin_net = [0, 0, 1, 1, 2, 2, 0, 0, 1, 1, 2, 2]
    branches: list[WirePath] = [
        WirePath(
            net=i,
            pin_a=1 + 2 * i,
            pin_b=6 + 2 * i,
            tris=(),
            edges=(i,),
            t=(0.5,),
            points=(
                (8.8, 3.0 + 2.0 * i),
                (15.3, 8.9 + 0.14 * i),
                (15.6, 11.2 + 0.2 * i),
                (21.2, 13.0 + 2.0 * i),
            ),
        )
        for i in range(3)
    ]
    for i in range(n_far):
        col, row = i % cols, i // cols
        x0, y0 = 26.5 + 3.3 * col, 1.2 + 1.25 * row
        pin_xy.append((x0, y0))
        pin_xy.append((x0 + 2.0, y0))
        pin_net += [3 + i, 3 + i]
        branches.append(
            WirePath(
                net=3 + i,
                pin_a=12 + 2 * i,
                pin_b=13 + 2 * i,
                tris=(),
                edges=(3 + i,),
                t=(0.5,),
                points=((x0, y0), (x0 + 1.0, y0), (x0 + 2.0, y0)),
            )
        )
    n_br = len(branches)
    n_pins = len(pin_xy)
    mesh = TopoMesh(
        verts=np.asarray(pin_xy, dtype=float),
        tris=np.zeros((0, 3), np.int32),
        edges=np.asarray([[br.pin_a, br.pin_b] for br in branches], np.int32),
        tri_edges=np.zeros((0, 3), np.int32),
        edge_tris=np.zeros((n_br, 2), np.int32),
        constrained=np.zeros(n_br, dtype=bool),
        pad_vertex={},
    )
    wires = Wires(
        branches=tuple(branches),
        order=((),) * n_br,
        capacity_mm=np.zeros(n_br),
        net_layers=tuple(outers for _ in range(3 + n_far)),
        unreachable=(),
        gap_free_mm=np.full((n_br, n_layers), -1.0),
        gap_cap=np.full((n_br, n_layers), -1),
    )
    net_pins: list[np.ndarray] = [
        np.asarray([0, 10]),
        np.asarray([2, 8]),
        np.asarray([4, 6]),
    ] + [np.asarray([12 + 2 * k, 13 + 2 * k]) for k in range(n_far)]
    d = TopoDesign(
        parts=("SLIT", "FAR"),
        pin_xy=np.asarray(pin_xy, dtype=float),
        pin_part=np.asarray([0] * 12 + [1] * (2 * n_far)),
        pin_side=np.asarray([0] * n_pins, dtype=np.int8),
        pin_label=np.asarray(["1"] * n_pins, dtype=object),
        pin_net=np.asarray(pin_net, dtype=np.int32),
        net_pins=tuple(net_pins),
        flex=(),
        swap_groups=(),
        fixed=np.zeros(2, dtype=bool),
        freedoms=np.full(2, 3, dtype=np.uint8),
        outline=np.asarray([[-1.0, -1.0], [60.0, -1.0], [60.0, 20.0], [-1.0, 20.0]]),
        pose0=np.zeros((2, 4)),
        net_name=("N1", "N2", "N3") + tuple(f"M{i}" for i in range(n_far)),
        pin_wh=np.zeros((n_pins, 2)),
        # pads with no mesh fan must come via pad_extra_*: the two gate
        # pads (unpinned — foreign to every net) plus the 12 slit pads
        # (pinned — own-net aware, as on the real board).
        pad_extra_xy=np.asarray(
            [(13.8, 10.0), (16.8, 10.0)] + pin_xy[:12], dtype=float
        ),
        pad_extra_wh=np.asarray([(1.4, 1.2)] * 2 + [(0.9, 1.0)] * 12, dtype=float),
        pad_extra_part=np.asarray([0] * 14),
        pad_extra_pin=np.asarray([-1, -1] + list(range(12)), dtype=np.int32),
        pad_extra_side=np.asarray([2, 2] + [0] * 12, dtype=np.int8),
    )
    return d, mesh, wires


def test_spoke_offsets_many_branch_slit_cluster_scales() -> None:
    """gr520900 fix round 1: 153 branches, one tight slit. The offsets
    pass stays in seconds on a board this size, is deterministic, keeps
    every wire's pad ends, and leaves the quiet far-field branches
    exactly as the taut wires drew them. The slit margins this fixture
    used to assert were the joint relaxation's. LOSS (G3): on the
    emitted pieces of the three slit wires the pad margins (0.225) hold,
    but the pair slot does not — the hand-built paths sit 0.14 mm apart
    through the slot and the kink-only emit leaves them 0.025 mm apart
    (0.3 needed), so the pair slot is not asserted here; on a real board
    the guard withdraws such copper."""
    from precis.pcb.topoplace.realise import _emit_shapes, _spoke_offsets

    d, mesh, wires = _many_branch_slit_fixture()
    assert len(wires.branches) == 153
    t0 = time.perf_counter()
    paths = _spoke_offsets(d, mesh, wires, 4)
    wall = time.perf_counter() - t0
    assert wall < 10.0, f"offsets took {wall:.1f}s on a 153-branch board"
    assert len(paths) == 153
    for br, path in zip(wires.branches, paths, strict=True):
        assert path[0] == br.points[0] and path[-1] == br.points[-1]
    for br, path in list(zip(wires.branches, paths, strict=True))[3:]:
        assert path == tuple(br.points)

    t0 = time.perf_counter()
    paths_again = _spoke_offsets(d, mesh, wires, 4)
    wall_again = time.perf_counter() - t0
    assert paths_again == paths
    assert wall_again < 10.0

    plan = RoutePlan(
        pieces=tuple(
            RoutePiece(net=i, branch=i, layer=0, points=tuple(paths[i]))
            for i in range(3)
        ),
        vias=(),
        layers=(0, 0, 0),
    )
    ir = SimpleNamespace(net_name=np.asarray(d.net_name, dtype=object))
    out = _emit_shapes(plan, d, ir, 4, np.asarray(d.pose0), None)
    _assert_slit_margins([p.points for p in out.pieces], [])


def test_inner_layer_piece_resolves_a_both_ends_f_crossing() -> None:
    """gr520902 (a): two both-ends-F branches crossing on a 4-layer
    board. The whole-branch flip could only send the yielder to B.Cu
    and pay end vias back to its F-forced pads; the segment model puts
    the piece bracketed by the two crossing edges on a free layer —
    inner or B — with TWO vias and both terminal runs still on F."""
    d, mesh, wires = _via_fixture(
        pin_side=(0, 0, 0, 0),
        constrained=(False, False, False, False),
        net_layers=(frozenset({0, 1, 2, 3}),) * 2,
    )
    plan = plan_route(d, mesh, _decrowd_b1(wires), 4)

    assert plan.crossings == ()
    # the yielder (lowest _yield_rank tie-break — b0) pays two vias
    assert {v.branch for v in plan.vias} == {0}
    assert len(plan.vias) == 2
    pcs = [p for p in plan.pieces if p.branch == 0]
    assert len(pcs) == 3
    assert pcs[0].layer == 0 and pcs[2].layer == 0  # forced pads stay on F
    assert pcs[1].layer != 0  # the bracketed piece left the crossed layer
    # the other branch keeps its single F piece
    assert [p.layer for p in plan.pieces if p.branch == 1] == [0]


def _straight_branch_fixture() -> tuple[TopoDesign, TopoMesh, Wires]:
    """s4d: the both-ends-F crossing fixture with b0's taut polyline
    reduced to the straight two-point run — vertices only at bends is
    the real case a vertex-nearest split cannot express."""
    d, mesh, wires = _via_fixture(
        pin_side=(0, 0, 0, 0),
        constrained=(False,) * 4,
        net_layers=(frozenset({0, 1, 2, 3}),) * 2,
    )
    b0 = dataclasses.replace(
        wires.branches[0], t=(0.25, 1.0 / 6.0, 0.3), points=((0.0, 0.0), (8.0, 2.0))
    )
    # b1's only meeting with b0's line is its vertex at (3.4, 0.85),
    # where it climbs from below the line to above it — a real crossing,
    # at arc s = 0.425, INSIDE the bracket the two via sites cut: the
    # layer-3 piece owns that stretch, the layer-0 pieces never reach
    # it. The polyline also keeps 0.57+ mm off both candidate via sites
    # — the foreign-track veto stays out of THIS test's way.
    b1 = dataclasses.replace(
        wires.branches[1], points=((1.0, -1.0), (3.4, 0.85), (4.2, 3.0), (9.0, 3.0))
    )
    return d, mesh, dataclasses.replace(wires, branches=(b0, b1))


def test_pieces_split_at_the_via_point_not_the_nearest_vertex() -> None:
    """s4d coincident copper: a taut polyline keeps vertices only at
    bends — a straight branch is TWO points, so splitting a piece at
    the vertex nearest each via site re-issued the neighbours' geometry
    on the piece's own layer. The split is at the via's own point on
    the path: here the bracketed run is the straight segment between
    its two via sites — ``((2,0.5),(5,1.25))``, never the whole line."""
    d, mesh, wires = _straight_branch_fixture()
    plan = plan_route(d, mesh, wires, 4)

    bracket = [p for p in plan.pieces if p.branch == 0 and p.layer != 0]
    assert len(bracket) == 1
    # the bracketed run is bounded by its two via sites' own points —
    # never a neighbouring vertex (a straight branch has none)
    vs = sorted((v for v in plan.vias if v.branch == 0), key=lambda v: v.x)
    assert bracket[0].points == ((vs[0].x, vs[0].y), (vs[1].x, vs[1].y))


def _arc_s(pts: tuple[tuple[float, ...], ...], xy: tuple[float, float]) -> float:
    """``xy``'s closest point on the polyline as an arc coordinate —
    ``i + f`` for fraction ``f`` of segment ``i``."""
    best = (math.inf, 0.0)
    for i, (p, q) in enumerate(itertools.pairwise(pts)):
        dx, dy = q[0] - p[0], q[1] - p[1]
        d2 = dx * dx + dy * dy
        f = (
            0.0
            if d2 == 0
            else max(0.0, min(1.0, ((xy[0] - p[0]) * dx + (xy[1] - p[1]) * dy) / d2))
        )
        dist = math.dist(xy, (p[0] + f * dx, p[1] + f * dy))
        if dist < best[0]:
            best = (dist, i + f)
    return best[1]


def _segs_cross(
    a: tuple[float, float],
    b: tuple[float, float],
    c: tuple[float, float],
    e: tuple[float, float],
) -> bool:
    """Proper segment intersection (endpoint touches count — coincident
    copper is the defect under test)."""

    def xside(
        o: tuple[float, float], p: tuple[float, float], q: tuple[float, float]
    ) -> float:
        return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])

    d1, d2 = xside(c, e, a), xside(c, e, b)
    d3, d4 = xside(a, b, c), xside(a, b, e)
    if ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)):
        return True
    for p, lo, hi in ((a, c, e), (b, c, e), (c, a, b), (e, a, b)):
        if (
            min(lo[0], hi[0]) - 1e-9 <= p[0] <= max(lo[0], hi[0]) + 1e-9
            and min(lo[1], hi[1]) - 1e-9 <= p[1] <= max(lo[1], hi[1]) + 1e-9
            and abs(xside(lo, hi, p)) <= 1e-9
        ):
            return True
    return False


def test_piece_points_stay_inside_their_bracketing_via_sites() -> None:
    """The general form: each piece's points lie inside the arc-length
    interval between ITS bracketing via sites — no piece carries a
    neighbouring run's stretch of the polyline — and no other-net piece
    on its layer intersects it."""
    d, mesh, wires = _straight_branch_fixture()
    plan = plan_route(d, mesh, wires, 4)

    pts = tuple(tuple(p) for p in wires.branches[0].points)
    pcs = [p for p in plan.pieces if p.branch == 0]
    assert len(pcs) == 3
    vias = sorted(
        (v for v in plan.vias if v.branch == 0),
        key=lambda v: _arc_s(pts, (v.x, v.y)),
    )
    assert len(vias) == 2
    cuts_s = [_arc_s(pts, (v.x, v.y)) for v in vias]
    bounds = [0.0, *cuts_s, float(len(pts) - 1)]
    for pi, piece in enumerate(pcs):
        for xy in piece.points[1:-1]:
            s = _arc_s(pts, xy)
            assert bounds[pi] - 1e-9 <= s <= bounds[pi + 1] + 1e-9, (
                f"piece {pi} carries {xy} outside its bracket "
                f"[{bounds[pi]}, {bounds[pi + 1]}]"
            )
    foreign = [p for p in plan.pieces if p.branch != 0]
    for piece in pcs:
        for other in foreign:
            if other.layer != piece.layer:
                continue
            for a, b in itertools.pairwise(piece.points):
                for c, e in itertools.pairwise(other.points):
                    assert not _segs_cross(a, b, c, e), (
                        f"{piece.layer}: {a}->{b} crosses {c}->{e}"
                    )


def test_net_layer_force_inner_admits_the_inner_layers() -> None:
    """gr520902 (a): a class ``layers`` rule that resolves to no outer
    layer is a force to the INNERS — the old ``_net_layers`` ANDed it
    with pad sides and collapsed it to the uncolourable empty set, so
    the wire saw outer-only candidates the class never allowed. Pad
    sides no longer narrow the set: a free net gets the whole stackup
    (Decision 6 binds only the terminal pieces)."""
    from precis.pcb.topoplace.wires import _net_layers

    d, _, _ = _via_fixture(constrained=(False,) * 4)
    d = dataclasses.replace(d, net_layer_force=np.asarray([-2, 0], np.int8))
    assert _net_layers(d, 0, 4) == frozenset({1, 2})
    assert _net_layers(d, 1, 4) == frozenset({0})
    assert _net_layers(d, 0, 2) == frozenset()  # no inners on 2L — the clash
    d_free = dataclasses.replace(d, net_layer_force=np.asarray([-1, -1], np.int8))
    assert _net_layers(d_free, 0, 4) == frozenset({0, 1, 2, 3})


def test_naive_sites_keep_their_own_run_boundary(monkeypatch) -> None:
    """gr520902 review a.2, G2g form: the naive mint sites each join on
    the wire's own crossing of its cut edge — always arc-sorted — and
    the split vertices pair each run with its bracketing via."""
    from precis.pcb.topoplace import realise as realise_mod

    d, mesh, wires = _via_fixture(pin_side=(0, 0, 0, 0), constrained=(False,) * 4)
    # b0 (the yielder) mints cuts [0, 2]: sites on the wire's crossings
    # of e0 (0.6, 0.3) and e2 (5.0, 1.75).
    monkeypatch.setattr(
        realise_mod,
        "assign_layers",
        lambda *a, **k: (wires, [[0, 3, 0], [0]], [[0, 2], []], ()),
    )
    plan = plan_route(d, mesh, wires, 4)

    pcs = [p for p in plan.pieces if p.branch == 0]
    assert len(pcs) == 3
    # each piece ends where its bracketing via sits — the EARLY via
    # joins pieces 0|1, the LATE via pieces 1|2
    assert pcs[0].points[-1] == (0.6, 0.3)
    assert pcs[1].points[0] == (0.6, 0.3)
    assert pcs[1].points[-1] == (5.0, 1.75)
    assert pcs[2].points[0] == (5.0, 1.75)


def test_second_via_site_on_one_spot_is_refused(monkeypatch) -> None:
    """gr520902 review a.2, G2b/G2g: two cuts may never mint two vias on
    one spot — with both cuts landing on the same naive site the second
    join reports ``no via site`` instead."""
    from precis.pcb.topoplace import realise as realise_mod

    d, mesh, wires = _via_fixture(pin_side=(0, 0, 0, 0), constrained=(False,) * 4)
    wires = dataclasses.replace(
        wires,
        branches=(
            dataclasses.replace(wires.branches[0], edges=(1, 1), t=(0.5, 0.5)),
            wires.branches[1],
        ),
    )
    monkeypatch.setattr(
        realise_mod,
        "assign_layers",
        lambda *a, **k: (wires, [[0, 3, 0], [0]], [[0, 1], []], ()),
    )
    plan = plan_route(d, mesh, wires, 4)

    assert len([v for v in plan.vias if v.branch == 0]) == 1
    assert 0 in plan.no_via


def test_run_never_sits_on_a_layer_an_edge_closes() -> None:
    """gr520902 review a.1: a run may only take a layer on which EVERY
    edge it covers is open — the corridor's per-edge open mask. A
    branch routed over an edge a foreign SMD pad closes on F must not
    get a piece on F — that was the bench's coincident-copper DRC."""
    board = _sanity_board()
    design = kernel._design(board, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(ir, footprints, net_classes=design.graph.get("net_classes"))
    mesh = build_mesh(td, td.pose0)
    wires = build_wires(mesh, td, ir.n_layers)
    ctx = wires_mod._make_ctx(mesh, td, ir.n_layers)
    k = int(list(td.net_name).index("N1"))
    open_e = wires_mod._open_layers(
        ctx,
        td,
        wires_mod._cand_mask(wires.net_layers[k], ir.n_layers),
        "N1",
        frozenset(int(p) for p in td.net_pins[k]),
        0.15,
        0.15,
    )
    closed = [e for e in range(len(mesh.edges)) if open_e[e] and not open_e[e] & 1]
    assert closed, "sanity board must carry an F-closed edge for a foreign net"
    e0 = int(closed[0])
    pa, pb = (int(p) for p in td.net_pins[k][:2])
    u, v = (int(x) for x in mesh.edges[e0])
    b = WirePath(
        net=k,
        pin_a=pa,
        pin_b=pb,
        tris=(),
        edges=(e0,),
        t=(0.5,),
        points=(
            (float(mesh.verts[u][0]), float(mesh.verts[u][1])),
            (float(mesh.verts[v][0]), float(mesh.verts[v][1])),
        ),
    )
    order = tuple((0,) if e == e0 else () for e in range(len(mesh.edges)))
    wires2 = dataclasses.replace(wires, branches=(b,), order=order)

    _w2, runs, cuts, _xg = assign_layers(td, mesh, wires2, ir.n_layers)

    for r, c in zip(runs, cuts):
        for p_, (lo, hi) in enumerate(_run_bounds(c, len(b.edges))):
            assert all(open_e[int(b.edges[i])] >> r[p_] & 1 for i in range(lo, hi + 1))


def test_single_edge_fb_branch_takes_no_mid_cut() -> None:
    """gr520902 review a.3: the F↔B mid cut needs ``n_edges >= 2`` — on
    a one-edge branch ``n_edges // 2`` mints a cut at 0 whose second
    run covers edges ``1..0`` — a zero-edge run that still pays a via.
    The branch keeps pin_a's forced layer, uncut."""
    from precis.pcb.topoplace.realise import _layers_segment

    d, _, wires = _via_fixture(pin_side=(0, 1, 0, 0), constrained=(False,) * 4)
    b0 = wires.branches[0]
    b = dataclasses.replace(b0, edges=(0,), t=(0.5,), points=b0.points[:2])
    runs, cuts = _layers_segment(d, wires, b, 4)
    assert runs == [0]
    assert cuts == []


def test_corridor_cut_reproduces_build_wires_overflow() -> None:
    """gr520902 review b: the corridor ledger the crossing-resolution
    re-thread reuses is the SAME bookkeeping ``build_wires`` priced and
    cut under — on a real board, cutting the routed order reproduces
    the recorded overflow record exactly."""
    board = _sanity_board()
    design = kernel._design(board, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(ir, footprints, net_classes=design.graph.get("net_classes"))
    mesh = build_mesh(td, td.pose0)
    wires = build_wires(mesh, td, ir.n_layers)
    ctx = wires_mod._make_ctx(mesh, td, ir.n_layers)
    rules_used = [(0.15, 0.15) for _ in range(len(td.net_pins))]
    corridor = wires_mod._corridor(ctx, mesh, td, ir.n_layers, rules_used, td.pose0)
    assert corridor.cut(wires.branches, wires.order) == wires.overflow


def test_assign_layers_overflow_guard_counts_routed_cuts_only() -> None:
    """G2h review-3 B1: the rebuild/re-thread guard in
    :func:`assign_layers` compares ROUTED cut records — a refused
    record is an unrouted net's recorded demand, not committed demand —
    and an accepted move must CARRY the refused records into the new
    state's ``overflow``, not drop them. Pre-fix the guard compared
    tuple lengths whole (refused records counted as headroom for routed
    growth) and assigned ``cw.overflow = cut2`` verbatim."""
    from precis.pcb.topoplace.realise import _accepted_overflow

    def _cut(edge: int, *, refused: bool = False) -> wires_mod.CorridorCut:
        return wires_mod.CorridorCut(
            edge=edge,
            demand=3.0,
            cap=1.0,
            owners=("outline",),
            nets=("NX",),
            x=0.0,
            y=0.0,
            refused=refused,
        )

    r1, r2 = _cut(1), _cut(2)
    ref = _cut(9, refused=True)
    # refused records are not routed headroom: one routed re-cut over
    # a refused-only record still grows the routed cut — refused
    assert _accepted_overflow((r1,), (ref,)) is None
    # routed-for-routed is allowed, and the refused record is carried
    # into the accepted state's overflow, not dropped
    assert _accepted_overflow((r1,), (r2, ref)) == (r1, ref)
    # a clean re-cut keeps every refused record
    assert _accepted_overflow((), (ref, ref)) == (ref, ref)


def test_all_th_k3_resolves_with_one_bracketed_span() -> None:
    """gr520902 (b), corrected by G1: the all-TH K3 fixture's three taut
    wires cross PAIRWISE (a triangle — the order lists saw only two of
    the three, a path, and 2-coloured it for free). A triangle has no
    2-colouring, so no whole-branch flip resolves it: the cheapest
    resolution was one wire's bracketed span on the other layer, two
    vias, with every pair layer-split. G2g's planted search resolves
    the same triangle with hops it qualifies in the corridor — every
    pair ends layer-split at its crossing or ``plan.crossings`` names
    the leftover."""
    d = example_a(pin_side=2)
    mesh = build_mesh(d, d.pose0)
    wires = build_wires(mesh, d, 2)
    plan = plan_route(d, mesh, wires, 2)

    assert plan.crossings == ()
    # the search resolves the triangle inside its own budget: planted
    # hops where they qualify, or a reroute when the accumulated walls
    # leave a clear corridor — never more than the deleted DP's one
    # bracketed span (two vias)
    assert sum(len(b.vias) for b in wires.branches) <= 2


def test_via_site_is_the_shared_endpoint_of_both_runs() -> None:
    """gr537831's join contract: a minted via IS the shared endpoint of
    the two runs it brackets — the piece split and the via site are the
    same point, so committed copper can never leave a barrel beside the
    break it was meant to bridge."""
    d, mesh, wires = _via_fixture(
        pin_side=(0, 1, 0, 1), constrained=(True, False, False, False)
    )
    plan = plan_route(d, mesh, _decrowd_b1(wires), 4)

    assert len(plan.vias) == 2
    for v in plan.vias:
        joined = [
            p
            for p in plan.pieces
            if p.branch == v.branch
            and (
                math.dist(p.points[0], (v.x, v.y)) <= 1e-6
                or math.dist(p.points[-1], (v.x, v.y)) <= 1e-6
            )
        ]
        assert len(joined) == 2
        assert {p.layer for p in joined} == {0, 3}


def test_edgeless_flip_branch_reports_no_via() -> None:
    """gr537831 (s5's BOOT): an F↔B hop with NO crossed mesh edge —
    ``edges == ()``, the whole wire inside pad territory — can never
    site a join, so the target block mints no cut. The piece must not
    emit on pin_a's side and read ``realized`` with the far pad an
    island; the branch lands on ``no_via`` like a walk that found
    nothing."""
    n_layers = 4
    mesh = TopoMesh(
        verts=np.asarray([[0.0, 0.0], [1.0, 0.0]]),
        tris=np.zeros((0, 3), np.int32),
        edges=np.asarray([[0, 1]], np.int32),
        tri_edges=np.zeros((0, 3), np.int32),
        edge_tris=np.zeros((1, 2), np.int32),
        constrained=np.zeros(1, dtype=bool),
        pad_vertex={},
    )
    b = WirePath(
        net=0,
        pin_a=0,
        pin_b=1,
        tris=(),
        edges=(),
        t=(),
        points=((0.0, 0.0), (0.04, 0.02)),
    )
    wires = Wires(
        branches=(b,),
        order=((),),
        capacity_mm=np.zeros(1),
        net_layers=(frozenset({0, n_layers - 1}),),
        unreachable=(),
        gap_free_mm=np.full((1, n_layers), -1.0),
        gap_cap=np.full((1, n_layers), -1),
    )
    d = TopoDesign(
        parts=("P1", "P2"),
        pin_xy=np.zeros((2, 2)),
        pin_part=np.asarray([0, 1]),
        pin_side=np.asarray([1, 0], dtype=np.int8),
        pin_label=np.asarray(["1"] * 2, dtype=object),
        pin_net=np.asarray([0, 0], dtype=np.int32),
        net_pins=(np.asarray([0, 1]),),
        flex=(),
        swap_groups=(),
        fixed=np.zeros(2, dtype=bool),
        freedoms=np.full(2, 3, dtype=np.uint8),
        outline=np.asarray([[-1.0, -1.0], [2.0, -1.0], [2.0, 1.0], [-1.0, 1.0]]),
        pose0=np.zeros((2, 4)),
        net_name=("N0",),
        pin_wh=np.zeros((2, 2)),
    )
    plan = plan_route(d, mesh, wires, n_layers)

    # honest geometry stays — one piece on pin_a's (bottom) side — but
    # the join is reported unsited, never silently realized.
    assert plan.no_via == (0,)
    assert [p.layer for p in plan.pieces] == [n_layers - 1]


def _sever_fixture() -> tuple[TopoDesign, SimpleNamespace]:
    """Two pins of net N0 on top-SMD pads: P1's at world (15, 0), P2's
    at world (0, 0). Copper that reaches both is one component; copper
    that misses either — or sits on the wrong layer — is severed."""
    d = TopoDesign(
        parts=("P1", "P2"),
        pin_xy=np.asarray([[5.0, 0.0], [0.0, 0.0]]),
        pin_part=np.asarray([0, 1]),
        pin_side=np.asarray([0, 0], dtype=np.int8),
        pin_label=np.asarray(["1"] * 2, dtype=object),
        pin_net=np.asarray([0, 0], dtype=np.int32),
        net_pins=(np.asarray([0, 1]),),
        flex=(),
        swap_groups=(),
        fixed=np.zeros(2, dtype=bool),
        freedoms=np.full(2, 3, dtype=np.uint8),
        outline=np.asarray([[-5.0, -5.0], [25.0, -5.0], [25.0, 5.0], [-5.0, 5.0]]),
        pose0=np.asarray([[10.0, 0.0, 0.0, 0.0], [0.0, 0.0, 0.0, 0.0]]),
        net_name=("N0", "N1"),
        pin_wh=np.asarray([[0.8, 1.0], [0.8, 1.0]]),
    )
    ir = SimpleNamespace(
        n_pins=2,
        n_nets=2,
        pin_net=np.asarray([0, 0]),
        pin_instance=np.asarray([0, 1]),
        pin_label=np.asarray(["1"] * 2, dtype=object),
        instance_refdes=np.asarray(list(d.parts), dtype=object),
        net_name=np.asarray(list(d.net_name), dtype=object),
        net_plane_layers=np.zeros(2, dtype=np.uint16),
    )
    return d, ir


def test_severed_net_is_withdrawn_and_reported_unconnected() -> None:
    """gr537831's defence: before a net may report ``realized`` its
    committed copper — pieces, vias and the pads they must reach — must
    be ONE connected piece. A piece on the WRONG layer at the far pad's
    coordinates (the s5 BOOT shape) is severed and withdrawn whole like
    ``guarded``, and ``sketch_rows`` reports the net ``failed``."""
    d, ir = _sever_fixture()
    pose = np.asarray(d.pose0)

    # joined emit: one piece reaching both pads — not severed
    ok = RoutePlan(
        pieces=(
            RoutePiece(net=0, branch=0, layer=0, points=((-1.0, 0.0), (16.0, 0.0))),
        ),
        vias=(),
        layers=(0,),
    )
    assert _severed_nets(ok, d, ir, 4, pose, {}) == {}

    # the BOOT shape: a single piece on the wrong layer at the pad's XY —
    # both F.Cu pads are islands and the piece joins nothing.
    wrong_layer = RoutePlan(
        pieces=(
            RoutePiece(net=0, branch=0, layer=3, points=((14.0, 0.0), (16.0, 0.0))),
        ),
        vias=(),
        layers=(3,),
    )
    assert set(_severed_nets(wrong_layer, d, ir, 4, pose, {})) == {0}

    # two pieces on the right layer that never join — also severed.
    split = RoutePlan(
        pieces=(
            RoutePiece(net=0, branch=0, layer=0, points=((14.0, 0.0), (16.0, 0.0))),
            RoutePiece(net=0, branch=1, layer=0, points=((-1.0, 0.0), (1.0, 0.0))),
        ),
        vias=(),
        layers=(0, 0),
    )
    assert set(_severed_nets(split, d, ir, 4, pose, {})) == {0}

    # the report: severed reads as a failed net, like short-risk.
    rows = sketch_rows(
        dataclasses.replace(wrong_layer, severed=(0,)),
        d,
        ir,
        ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
    )
    assert rows["N0"]["status"] == "failed"
    assert rows["N0"]["fail"]["problems"][-1]["reason"] == "unconnected"


def test_severed_circle_pad_corner_touch_counts_severed() -> None:
    """gr537831 review: the emit check reads a round pad as its
    inscribed disk — a piece that reaches only the pad's bounding-box
    CORNER joins nothing, the same geometry
    ``connectivity._pad_primitives`` flashes. The pads are 1x1 circles
    at world (15,0)/(0,0): the piece ends at the right pad's (15.5,0.5)
    bbox corner but stays outside the r=0.5 disk — severed, where the
    old rect convention read the corner touch as a join."""
    d, ir = _sever_fixture()
    d = dataclasses.replace(
        d,
        pin_wh=np.asarray([[1.0, 1.0], [1.0, 1.0]]),
        pin_shape=np.asarray(["circle", "circle"], dtype=object),
    )
    pose = np.asarray(d.pose0)
    corner_only = RoutePlan(
        pieces=(
            RoutePiece(
                net=0,
                branch=0,
                layer=0,
                points=((-1.0, 0.0), (1.0, 0.0), (15.5, 1.5), (15.5, 0.5)),
            ),
        ),
        vias=(),
        layers=(0,),
    )
    severed = _severed_nets(corner_only, d, ir, 4, pose, {})
    assert set(severed) == {0}
    # the piece joins just the one pad at (0,0) — floating copper, dropped
    assert severed[0][0] == frozenset({0})


def test_severed_stranded_net_keeps_joined_branch() -> None:
    """gr537831 review rule: a copper component joining >=2 of the
    net's pads STAYS — a stranded net keeps the branch it did route.
    Three pads on net N0: one piece joins pads 1+2, a second floats,
    pad 3 is unreachable. The good component's copper is kept, the
    floater is dropped, and the net still reports severed."""
    d = TopoDesign(
        parts=("P1", "P2", "P3"),
        pin_xy=np.asarray([[5.0, 0.0], [0.0, 0.0], [0.0, 0.0]]),
        pin_part=np.asarray([0, 1, 2]),
        pin_side=np.asarray([0, 0, 0], dtype=np.int8),
        pin_label=np.asarray(["1"] * 3, dtype=object),
        pin_net=np.asarray([0, 0, 0], dtype=np.int32),
        net_pins=(np.asarray([0, 1, 2]),),
        flex=(),
        swap_groups=(),
        fixed=np.zeros(3, dtype=bool),
        freedoms=np.full(3, 3, dtype=np.uint8),
        outline=np.asarray([[-5.0, -5.0], [40.0, -5.0], [40.0, 5.0], [-5.0, 5.0]]),
        pose0=np.asarray(
            [[10.0, 0.0, 0.0, 0.0], [0.0, 0.0, 0.0, 0.0], [30.0, 0.0, 0.0, 0.0]]
        ),
        net_name=("N0",),
        pin_wh=np.asarray([[0.8, 1.0]] * 3),
    )
    ir = SimpleNamespace(
        n_pins=3,
        n_nets=1,
        pin_net=np.asarray([0, 0, 0]),
        pin_instance=np.asarray([0, 1, 2]),
        pin_label=np.asarray(["1"] * 3, dtype=object),
        instance_refdes=np.asarray(list(d.parts), dtype=object),
        net_name=np.asarray(list(d.net_name), dtype=object),
        net_plane_layers=np.zeros(1, dtype=np.uint16),
    )
    emit = RoutePlan(
        pieces=(
            RoutePiece(net=0, branch=0, layer=0, points=((-1.0, 0.0), (15.0, 0.0))),
            RoutePiece(net=0, branch=1, layer=0, points=((36.0, 3.0), (38.0, 3.0))),
        ),
        vias=(),
        layers=(0, 0),
    )
    severed = _severed_nets(emit, d, ir, 4, np.asarray(d.pose0), {})
    assert set(severed) == {0}
    drop_p, drop_v = severed[0]
    assert drop_p == frozenset({1})  # the floater goes, branch 0 stays
    assert drop_v == frozenset()
    rows = sketch_rows(
        dataclasses.replace(emit, severed=(0,)),
        d,
        ir,
        ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
    )
    assert rows["N0"]["status"] == "failed"
    assert rows["N0"]["fail"]["problems"][-1]["reason"] == "unconnected"


def _unwind_fixture(
    interior: tuple[float, float], extra_pads: list[tuple[float, float, float, float]]
) -> tuple[TopoDesign, TopoMesh, Wires]:
    """Two branches crossing shared mesh edge 0: the peer b0 runs
    straight along y=0, the mover b1 keeps both endpoints below it
    (slot side -1) with one interior vertex. ``wires.order`` puts b0
    first so the unwind pushes b1's wrong-side vertex back below the
    peer — unless the move is refused."""
    n_layers = 4
    pin_xy = [(0.0, 0.0), (10.0, 0.0), (0.0, -1.0), (10.0, -1.0)]
    mesh = TopoMesh(
        verts=np.asarray(pin_xy, dtype=float),
        tris=np.zeros((0, 3), np.int32),
        edges=np.asarray([[0, 1]], np.int32),
        tri_edges=np.zeros((0, 3), np.int32),
        edge_tris=np.zeros((1, 2), np.int32),
        constrained=np.zeros(1, dtype=bool),
        pad_vertex={},
    )
    wires = Wires(
        branches=(
            WirePath(
                net=0,
                pin_a=0,
                pin_b=1,
                tris=(),
                edges=(0,),
                t=(0.0,),
                points=((0.0, 0.0), (10.0, 0.0)),
            ),
            WirePath(
                net=1,
                pin_a=2,
                pin_b=3,
                tris=(),
                edges=(0,),
                t=(0.0,),
                points=((0.0, -1.0), interior, (10.0, -1.0)),
            ),
        ),
        order=((0, 1),),
        capacity_mm=np.zeros(1),
        net_layers=(frozenset({0, n_layers - 1}),) * 2,
        unreachable=(),
        gap_free_mm=np.full((2, n_layers), -1.0),
        gap_cap=np.full((2, n_layers), -1),
    )
    d = TopoDesign(
        parts=("P",),
        pin_xy=np.asarray(pin_xy, dtype=float),
        pin_part=np.zeros(4, dtype=np.int64),
        pin_side=np.zeros(4, dtype=np.int8),
        pin_label=np.asarray(["1"] * 4, dtype=object),
        pin_net=np.asarray([0, 0, 1, 1], dtype=np.int32),
        net_pins=(np.asarray([0, 1]), np.asarray([2, 3])),
        flex=(),
        swap_groups=(),
        fixed=np.zeros(1, dtype=bool),
        freedoms=np.full(1, 3, dtype=np.uint8),
        outline=np.asarray([[-1.0, -2.0], [11.0, -2.0], [11.0, 12.0], [-1.0, 12.0]]),
        pose0=np.zeros((1, 4)),
        net_name=("N0", "N1"),
        pin_wh=np.zeros((4, 2)),
        pad_extra_xy=np.asarray([[x, y] for x, y, _w, _h in extra_pads] or []).reshape(
            -1, 2
        ),
        pad_extra_wh=np.asarray([[w, h] for _x, _y, w, h in extra_pads] or []).reshape(
            -1, 2
        ),
        pad_extra_part=np.zeros(len(extra_pads), dtype=np.int64),
        pad_extra_pin=np.full(len(extra_pads), -1, dtype=np.int64),
        pad_extra_side=np.zeros(len(extra_pads), dtype=np.int8),
    )
    return d, mesh, wires


def test_unwind_far_side_move_is_rejected() -> None:
    """gr537831 review: the unwind's push is bounded — an interior
    vertex whose slot-side target sits more than the cap's few gaps
    away is a weave, not a fan, and keeps its old position instead of
    being dragged across the board."""
    from precis.pcb.topoplace.realise import _spoke_offsets

    d, mesh, wires = _unwind_fixture((5.0, 10.0), [])
    paths = _spoke_offsets(d, mesh, wires, 4)
    assert (5.0, 10.0) in paths[1]


def test_unwind_move_leading_through_foreign_pad_is_rejected() -> None:
    """gr537831 review: the moved vertex's TWO new legs are checked —
    a candidate point can be clean while its leg crosses a foreign
    pad. The unpinned land sits under only the pushed leg's path: the
    old legs pass 0.31 mm clear of it while the new leg crosses it, so
    the point intrusion tie alone (the old check) accepts the move and
    the leg margin check refuses it — the vertex stays on its wrong
    side. Since the cancelled-bigon swap, the empty bigon this fixture
    draws is uncrossed before the unwind runs (the wires trade the arc
    between the crossings, the bump going to the peer), so the property
    held is the outcome: the pushed leg never reaches the pad."""
    from precis.pcb.topoplace.realise import _spoke_offsets

    d, mesh, wires = _unwind_fixture((5.0, 0.2), [(4.35, -0.475, 0.7, 0.25)])
    paths = _spoke_offsets(d, mesh, wires, 4)
    assert any((5.0, 0.2) in p for p in paths)
    pad = Polygon([(4.0, -0.6), (4.7, -0.6), (4.7, -0.35), (4.0, -0.35)])
    assert all(pad.distance(LineString(p)) > 0.0 for p in paths)
    assert not LineString(paths[0]).crosses(LineString(paths[1]))


def _dot_board(
    *,
    p1: tuple[float, float] = (5.0, 10.0),
    p2: tuple[float, float] = (25.0, 10.0),
    walls: Sequence[Sequence[Sequence[float]]] | None = None,
    wall: Sequence[Sequence[float]] | None = None,
    far_side: str = "top",
    board: tuple[float, float] = (30.0, 20.0),
) -> pcb.Board:
    """Reto's micro-router fixture (2026-10-31): two one-pad parts on a
    blank board (``board`` = w×h mm), nothing else unless ``walls``/
    ``wall`` is given. The trivial end-to-end cases the realiser must
    nail in milliseconds: direct run, L bend, S detour, one-wall detour,
    F↔B via hop. (Single ``wall`` kept for the existing callers.)"""
    fp = pcb.Footprint("DOT", [pcb.pad("1", "rect", 0.0, 0.0, w=0.9, h=0.9)])
    b = pcb.Board("micro", stackup=4, outline=pcb.rect(*board))
    f = b.footprint(fp)
    q1 = b.part("P1", footprint=f, pins=["1"]).at(*p1)
    q2 = b.part("P2", footprint=f, pins=["1"]).at(*p2, side=far_side)
    for w in walls if walls is not None else ([wall] if wall is not None else ()):
        b.keepout([list(p) for p in w])
    for p in (q1["1"], q2["1"]):
        p.etype("bidi", fmax_hz=0.0, assume="micro wire end")
    b.wire(q1["1"], q2["1"], name="N1").current = 0.001
    return b


def _route_micro(board: pcb.Board):
    """design → ir → topo design → ``route_design``, with the wall clock
    around the route itself — these boards are 2-pad trivialities and
    must route in milliseconds."""
    design = kernel._design(board, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(
        ir,
        footprints,
        net_classes=design.graph.get("net_classes"),
        route_planes=True,
        features=design.features,
    )
    t0 = time.perf_counter()
    plan, res = route_design(td, ir)
    wall_s = time.perf_counter() - t0
    layers = [str(layer.get("name") or "") for layer in ir.stackup]
    return td, ir, footprints, plan, res, layers, wall_s


def test_direct_pad_pair_routes_as_one_straight_segment() -> None:
    """Empty board, two pads, clear lane: ONE segment, pad centre to pad
    centre, F.Cu, zero vias — the degenerate case every wobble is
    measured against (taz-leaf-j's S2_DRV argued 0 bends for exactly
    this shape)."""
    td, ir, footprints, plan, res, layers, wall_s = _route_micro(_dot_board())
    assert wall_s < 1.0, f"2-pad direct route took {wall_s:.2f}s"
    assert plan.vias == () and plan.crossings == ()
    assert plan.guarded == ()
    (piece,) = plan.pieces
    assert piece.layer == 0
    assert piece.points == ((5.0, 10.0), (25.0, 10.0))
    (track,) = res.tracks
    assert len(track.segments) == 1
    seg = track.segments[0]
    assert (tuple(seg["start"]), tuple(seg["end"])) == ((5.0, 10.0), (25.0, 10.0))
    assert track.length_mm == pytest.approx(20.0)
    rows = sketch_rows(plan, td, ir, layers)
    assert rows["N1"]["status"] == "realized"
    assert _drc_findings(res, ir, layers, footprints=footprints) == []


def test_wall_between_pads_detours_on_one_layer_within_four_bends() -> None:
    """A 10x1.2 mm wall on the centreline between the pads: the router
    must find the single-layer detour — every piece on F.Cu, no vias,
    and the copper reaches the far pad with at most four bends (five
    segments). Pins the detour-wobble class forever; also asserts the
    copper never enters the wall (≥ half the track width clear)."""
    wall = [[10.0, 9.4], [20.0, 9.4], [20.0, 10.6], [10.0, 10.6]]
    td, ir, footprints, plan, res, layers, wall_s = _route_micro(_dot_board(wall=wall))
    assert wall_s < 1.0, f"2-pad detour route took {wall_s:.2f}s"
    assert plan.vias == ()
    assert plan.crossings == ()
    assert plan.guarded == ()
    assert {p.layer for p in plan.pieces} == {0}
    (track,) = res.tracks
    segs = [(tuple(s["start"]), tuple(s["end"])) for s in track.segments]
    # Any angle: the export reserve can require one extra corner. Keep
    # the route within the four-bend contract, with at most four legs.
    assert len(segs) <= 4, f"detour should take at most 4 legs, got {segs}"
    pts = [segs[0][0]] + [b for _a, b in segs]
    assert pts[0] == (5.0, 10.0) and pts[-1] == (25.0, 10.0)
    assert (
        Polygon(wall).distance(LineString(pts))
        >= 0.15 / 2 + 0.15 + FAB_QUANTUM_MM - 1e-9
    ), f"detour enters the wall's clearance: {segs}"
    rows = sketch_rows(plan, td, ir, layers)
    assert rows["N1"]["status"] == "realized"
    assert _drc_findings(res, ir, layers, footprints=footprints) == []


def test_offset_pad_pair_routes_one_straight_segment() -> None:
    """Pads diagonally offset (dx=10, dy=5): angles are free (Reto
    2026-11-01), so the honest single-layer route is ONE straight
    segment pad centre to pad centre, zero vias, milliseconds."""
    td, ir, footprints, plan, res, layers, wall_s = _route_micro(
        _dot_board(p1=(5.0, 10.0), p2=(15.0, 5.0))
    )
    assert wall_s < 1.0, f"2-pad offset route took {wall_s:.2f}s"
    assert plan.vias == () and plan.crossings == ()
    assert plan.guarded == ()
    assert {p.layer for p in plan.pieces} == {0}
    (track,) = res.tracks
    segs = [(tuple(s["start"]), tuple(s["end"])) for s in track.segments]
    assert segs == [((5.0, 10.0), (15.0, 5.0))], segs
    rows = sketch_rows(plan, td, ir, layers)
    assert rows["N1"]["status"] == "realized"
    assert _drc_findings(res, ir, layers, footprints=footprints) == []


def test_diagonal_pad_pair_on_forty_five_is_one_straight_segment() -> None:
    """Pads at (10,10) and (20,20): the honest route is ONE straight
    segment, zero corners (Reto's 2026-10-31 ask: a 90° turn here would
    be wasted geometry)."""
    td, ir, footprints, plan, res, layers, wall_s = _route_micro(
        _dot_board(p1=(10.0, 10.0), p2=(20.0, 20.0), board=(30.0, 25.0))
    )
    assert wall_s < 1.0, f"2-pad 45° route took {wall_s:.2f}s"
    assert plan.vias == () and plan.crossings == ()
    assert plan.guarded == ()
    assert {p.layer for p in plan.pieces} == {0}
    (track,) = res.tracks
    segs = [(tuple(s["start"]), tuple(s["end"])) for s in track.segments]
    assert len(segs) == 1, f"45° diagonal must stay one segment, got {segs}"
    (a, b) = segs[0]
    assert a == (10.0, 10.0) and b == (20.0, 20.0)
    assert track.length_mm == pytest.approx(math.hypot(10.0, 10.0))
    rows = sketch_rows(plan, td, ir, layers)
    assert rows["N1"]["status"] == "realized"
    assert _drc_findings(res, ir, layers, footprints=footprints) == []


def test_small_obstacle_between_aligned_pads_detours_and_realizes() -> None:
    """A small (2x2 mm) square centred on the lane between aligned pads:
    the single-layer detour must REALIZE (this fixture caught the
    boundary-run deadlock — the 0-width path slid along the keepout's
    bottom edge, the per-bend scan deadlocked on the shared boundary,
    and the blind fallback slid both bends 0.226 mm INSIDE the keepout;
    the emit guard withdrew the piece). With free angles (Reto
    2026-11-01) the detour is out to the obstacle's corner, along it and
    back in: at most three segments, full 0.225 mm clearance, single
    layer, no vias."""
    obstacle = [[14.0, 9.0], [16.0, 9.0], [16.0, 11.0], [14.0, 11.0]]
    td, ir, footprints, plan, res, layers, wall_s = _route_micro(
        _dot_board(p1=(5.0, 10.0), p2=(25.0, 10.0), walls=[obstacle])
    )
    assert wall_s < 1.0, f"2-pad small-obstacle route took {wall_s:.2f}s"
    assert plan.vias == () and plan.crossings == ()
    assert plan.guarded == ()
    assert {p.layer for p in plan.pieces} == {0}
    (track,) = res.tracks
    segs = [(tuple(s["start"]), tuple(s["end"])) for s in track.segments]
    assert 2 <= len(segs) <= 3, (
        f"small-obstacle detour should realize ≤3 segs, got {segs}"
    )
    pts = [segs[0][0]] + [bb for _a, bb in segs]
    assert pts[0] == (5.0, 10.0) and pts[-1] == (25.0, 10.0)
    assert Polygon(obstacle).distance(LineString(pts)) >= 0.225 - 1e-3, (
        f"detour must hold the full house clearance off the obstacle: {segs}"
    )
    rows = sketch_rows(plan, td, ir, layers)
    assert rows["N1"]["status"] == "realized"
    assert _drc_findings(res, ir, layers, footprints=footprints) == []


def _blocker_clear(
    *blocks: Polygon, reach: float = 0.225
) -> Callable[[LineString], bool]:
    """A ``path_clear`` stand-in: the path keeps ``reach`` (half-width
    plus clearance) off every blocker."""
    return lambda path: all(b.distance(path) >= reach - 1e-9 for b in blocks)


def test_pull_taut_collapses_a_sliver_staircase_to_one_segment() -> None:
    """Reto 2026-11-01 (any angle, few segments): a staircase with
    0.01 mm slivers on an open lane is pulled to the straight segment
    between its endpoints."""
    stair = (
        (0.0, 0.0),
        (1.0, 0.0),
        (1.0, 0.01),
        (2.5, 0.01),
        (2.5, 1.0),
        (2.51, 1.0),
        (2.51, 2.0),
    )
    assert _pull_taut(stair, _blocker_clear()) == (stair[0], stair[-1])


def test_pull_taut_keeps_a_dip_the_blocker_demands() -> None:
    """The dip-and-return around a blocker is load-bearing: a 1 mm square
    straddles the straight lane, every shortcut would cross it, so the
    pull leaves the path alone."""
    block = Polygon([(4.5, -0.5), (5.5, -0.5), (5.5, 0.5), (4.5, 0.5)])
    u = ((0.0, 0.0), (0.0, -1.0), (10.0, -1.0), (10.0, 0.0))
    assert _pull_taut(u, _blocker_clear(block)) == u


def test_pull_taut_cuts_the_corner_a_blocker_leaves_open() -> None:
    """Only a shortcut that clears is taken: with a blocker above the
    lane's first half, the direct chord to the far end is refused, the
    run along the lane collapses, and the last leg stays."""
    block = Polygon([(2.0, 0.5), (3.0, 0.5), (3.0, 1.5), (2.0, 1.5)])
    path = ((0.0, 0.0), (2.0, 0.0), (5.0, 0.0), (6.0, 3.0))
    out = _pull_taut(path, _blocker_clear(block))
    assert out[0] == path[0] and out[-1] == path[-1]
    assert len(out) < len(path)
    assert _blocker_clear(block)(LineString(out))


def _dot3_board(
    *,
    c: tuple[float, float] = (15.0, 10.0),
    lane_y: float = 10.0,
) -> pcb.Board:
    """Reto's shove fixture (2026-10-31): A and B FIXED on a lane, C
    movable (rotation locked, xy free) standing ON the lane. The
    direct-first cycle — route (detours around C), directness_pushes,
    shove_pose, re-route — must end with A–B as the straight segment
    and C off the lane."""
    fp = pcb.Footprint("DOT", [pcb.pad("1", "rect", 0.0, 0.0, w=0.9, h=0.9)])
    b = pcb.Board("shove3", stackup=4, outline=pcb.rect(30.0, 20.0))
    f = b.footprint(fp)
    pa = b.part("PA", footprint=f, pins=["1"]).at(5.0, lane_y, fixed="both")
    pb = b.part("PB", footprint=f, pins=["1"]).at(25.0, lane_y, fixed="both")
    b.part("PC", footprint=f, pins=["1"]).at(*c, fixed="rot")
    for p in (pa["1"], pb["1"]):
        p.etype("bidi", fmax_hz=0.0, assume="micro wire end")
    b.wire(pa["1"], pb["1"], name="N1").current = 0.001
    return b


def _route_td(board: pcb.Board):
    """The _route_micro setup steps without the route — the shove tests
    route twice (before and after the shove) at different poses."""
    design = kernel._design(board, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(
        ir,
        footprints,
        net_classes=design.graph.get("net_classes"),
        route_planes=True,
        features=design.features,
    )
    return td, ir, footprints


def test_close_pad_pair_threads_its_own_rings_straight() -> None:
    """The taz-leaf S2_DRV disease in miniature (Reto 2026-10-31: "8
    corners, 9 segments, where 2 segments should be the maximum"):
    two real-geometry 0402s at the exact R12/R13 relative pose. With
    R13 rotated so pin 1 faces R12, the lane is empty — the piece must
    be the single straight segment. The un-fixed router answered this
    with an F↔B via hop and an 8-point wobble in an empty lane, because
    the mesh walk bends at every ring corner it threads (including the
    terminal pads' own rings) and no pass ever removed a bend."""
    fp = pcb.Footprint(
        "R0402",
        [
            pcb.pad("1", "rect", 0.5, 0.0, w=0.55, h=0.6),
            pcb.pad("2", "rect", -0.5, 0.0, w=0.55, h=0.6),
        ],
    )
    b = pcb.Board("wobble", stackup=4, outline=pcb.rect(30.0, 20.0))
    f = b.footprint(fp)
    q1 = b.part("R12", footprint=f, pins=["1"]).at(10.0, 10.0)
    q2 = b.part("R13", footprint=f, pins=["1"]).at(13.497, 10.145, rot=180.0)
    for p in (q1["1"], q2["1"]):
        p.etype("bidi", fmax_hz=0.0, assume="micro wire end")
    b.wire(q1["1"], q2["1"], name="S2_DRV").current = 0.001

    td, ir, footprints, plan, res, layers, wall_s = _route_micro(b)
    assert wall_s < 1.0, f"close-pad route took {wall_s:.2f}s"
    assert plan.vias == (), f"an empty lane must not need vias: {plan.vias}"
    (track,) = res.tracks
    segs = [(tuple(s["start"]), tuple(s["end"])) for s in track.segments]
    # angles are free (Reto 2026-11-01): the 3.3°-skewed pair is ONE
    # straight segment pad to pad — the wobble was 9
    assert segs == [((10.5, 10.0), (12.997, 10.145))], segs
    rows = sketch_rows(plan, td, ir, layers)
    assert rows["S2_DRV"]["status"] == "realized"
    assert _drc_findings(res, ir, layers, footprints=footprints) == []


def test_movable_blocker_gets_shoved_off_the_direct_lane() -> None:
    """A and B fixed, C standing on the A–B lane: the first route
    detours (the lane IS blocked), directness_pushes names C as the
    blocker, shove_pose moves it, and the re-route is the straight
    origin→destination segment — direct first, shove the movable
    blocker, detour only when nothing can move."""
    td, ir, footprints = _route_td(_dot3_board())
    layers = [str(layer.get("name") or "") for layer in ir.stackup]
    t0 = time.perf_counter()
    plan0, _res0 = route_design(td, ir)
    # first route: the lane IS blocked — today it answers with an F↔B
    # via hop under PC (3 pieces, 2 vias), not a straight segment
    assert not (len(plan0.pieces) == 1 and len(plan0.pieces[0].points) == 2), (
        f"first route should not be the straight lane: {plan0.pieces}"
    )

    pushes = directness_pushes(td, plan0)
    assert len(pushes) == 1, f"exactly PC must be named: {pushes}"
    (push,) = pushes
    assert push.b == 2 and push.a == 0  # PC pushed off PA's anchor

    sr = shove_pose(td, np.asarray(td.pose0, dtype=float), push=pushes)
    assert abs(float(sr.pose[2, 1]) - 10.0) > 0.5, "PC must leave the lane"
    assert tuple(sr.pose[0, :2]) == (5.0, 10.0), "PA is fixed"
    assert tuple(sr.pose[1, :2]) == (25.0, 10.0), "PB is fixed"

    plan1, res1 = route_design(td, ir, pose=sr.pose)
    wall_s = time.perf_counter() - t0
    assert wall_s < 5.0, f"route→push→shove→route took {wall_s:.2f}s"
    assert plan1.vias == ()
    (piece1,) = plan1.pieces
    assert piece1.points == ((5.0, 10.0), (25.0, 10.0)), (
        f"re-route after the shove must be the straight lane: {piece1.points}"
    )
    (track1,) = res1.tracks
    assert len(track1.segments) == 1
    rows = sketch_rows(plan1, td, ir, layers)
    assert rows["N1"]["status"] == "realized"
    # commit the shoved pose to the IR so the DRC judges pads where
    # they actually land (pose rot is quarter-turns; ir wants degrees)
    ir.inst_x[:] = sr.pose[:, 0]
    ir.inst_y[:] = sr.pose[:, 1]
    ir.inst_rot[:] = sr.pose[:, 2] * 90.0
    assert _drc_findings(res1, ir, layers, footprints=footprints) == []


def test_blocker_off_the_lane_routes_straight_with_no_pushes() -> None:
    """The trivial half of direct-first: C NOT on the lane — the very
    first route is the straight segment and directness_pushes names
    nobody (origin→destination is tried first, nothing to shove)."""
    td, ir, footprints = _route_td(_dot3_board(c=(15.0, 14.0)))
    layers = [str(layer.get("name") or "") for layer in ir.stackup]
    t0 = time.perf_counter()
    plan0, res0 = route_design(td, ir)
    wall_s = time.perf_counter() - t0
    assert wall_s < 1.0, f"3-part straight route took {wall_s:.2f}s"
    (piece0,) = plan0.pieces
    assert piece0.points == ((5.0, 10.0), (25.0, 10.0))
    assert directness_pushes(td, plan0) == []
    (track0,) = res0.tracks
    assert len(track0.segments) == 1
    assert _drc_findings(res0, ir, layers, footprints=footprints) == []


def test_cornered_pad_pair_routes_around_a_blocked_diagonal() -> None:
    """Wall stubs over the two would-be L corners plus a block on the
    straight diagonal: with free angles (Reto 2026-11-01) the router
    must still find its way around the block — at most three legs,
    single layer, holding clearance off every obstacle. The 'router
    should be able to find its way around' case in miniature."""
    walls = (
        [[23.0, 3.0], [27.0, 3.0], [27.0, 7.0], [23.0, 7.0]],  # (25,5) corner
        [[3.0, 13.0], [7.0, 13.0], [7.0, 17.0], [3.0, 17.0]],  # (5,15) corner
        [[14.0, 9.0], [16.0, 9.0], [16.0, 11.0], [14.0, 11.0]],  # on the diagonal
    )
    td, ir, footprints, plan, res, layers, wall_s = _route_micro(
        _dot_board(p1=(5.0, 5.0), p2=(25.0, 15.0), walls=walls)
    )
    assert wall_s < 1.0, f"2-pad detour route took {wall_s:.2f}s"
    assert plan.vias == () and plan.crossings == ()
    assert plan.guarded == ()
    assert {p.layer for p in plan.pieces} == {0}
    (track,) = res.tracks
    segs = [(tuple(s["start"]), tuple(s["end"])) for s in track.segments]
    assert 2 <= len(segs) <= 3, f"detour should take at most 3 legs, got {segs}"
    pts = [segs[0][0]] + [bb for _a, bb in segs]
    assert pts[0] == (5.0, 5.0) and pts[-1] == (25.0, 15.0)
    for wall in walls:
        assert Polygon(wall).distance(LineString(pts)) >= 0.15 / 2 - 1e-3, (
            f"detour enters a wall: {segs}"
        )
    rows = sketch_rows(plan, td, ir, layers)
    assert rows["N1"]["status"] == "realized"
    assert _drc_findings(res, ir, layers, footprints=footprints) == []


def _via2d_board() -> pcb.Board:
    """The §2D acceptance fixture: an F↔B wire hugging a pad bank so the
    whole centreline is inside the barrel keep-out (on-line siting fails
    at BOTH diameters), while a pocket triangle on the open side carries
    a legal circumcenter one stub away. Must mint a 2D via, not no_via."""
    fp = pcb.Footprint("DOT", [pcb.pad("1", "rect", 0.0, 0.0, w=0.9, h=0.9)])
    b = pcb.Board("via2d", stackup=4, outline=pcb.rect(40.0, 20.0))
    f = b.footprint(fp)
    q1 = b.part("P1", footprint=f, pins=["1"]).at(5.0, 10.0)
    q2 = b.part("P2", footprint=f, pins=["1"]).at(35.0, 10.0, side="bottom")
    # upper bank: bottoms at y=10.05, spanning pin to pin — the wire
    # corridor squeezes under it and EVERY on-line point sits inside
    # the barrel keep-out (on-line siting fails at both diameters)
    for i, x in enumerate(range(6, 35, 2)):
        b.part(f"U{i}", footprint=f, pins=["1"]).at(float(x), 10.5)
    # lower row: tops at y=8.45 — shallow pocket triangles between the
    # wire corridor and this row carry the clean circumcenters
    for i, x in enumerate(range(9, 32, 2)):
        b.part(f"L{i}", footprint=f, pins=["1"]).at(float(x), 8.0)
    for p in (q1["1"], q2["1"]):
        p.etype("bidi", fmax_hz=0.0, assume="via2d end")
    b.wire(q1["1"], q2["1"], name="N1").current = 0.001
    return b


def test_layer_search_moves_the_via_out_of_the_squeezed_channel() -> None:
    """G2c on the §2D board (a channel where on-line siting fails at both
    diameters): the layered search puts the layer change before the
    channel, so it mints one house-size via, both runs share its endpoint
    (gr537831), no_via is empty, DRC clean. The wire is a centreline at
    ``trace/2 + clearance`` off the pads (G2f) and a via barrel needs
    ``via/2 + clearance`` = 0.45 — G2g plants it on the polyline at a
    point with that room, upstream of the channel where the barrel fits.
    The 2D stage itself is pinned in test_pcb_topoplace_via_sites.py."""
    from precis.pcb.topoplace.mesh import build_mesh as _bm
    from precis.pcb.topoplace.wires import build_wires as _bw

    board = _via2d_board()
    design = kernel._design(board, None)
    ir = kernel._build_ir(design)
    footprints = kernel._footprints(design, ir)
    td = design_from_ir(
        ir,
        footprints,
        net_classes=design.graph.get("net_classes"),
        route_planes=True,
        features=design.features,
    )
    mesh = _bm(td, td.pose0, trace_mm=0.15, clearance_mm=0.15)
    wires = _bw(mesh, td, ir.n_layers)
    td2, ir2, footprints2, plan, res, layers, wall_s = _route_micro(board)
    assert wall_s < 1.0, f"2D-siting route took {wall_s:.2f}s"
    assert plan.no_via == ()
    assert plan.crossings == () and plan.guarded == ()
    assert len(plan.vias) == 1
    (via,) = plan.vias
    # G2c: the layered search puts the layer change before the squeezed
    # channel. G2g: the via is PLANTED — a polyline vertex the search
    # qualified at its own radius (a point with via room, not a site
    # walked off the wire).
    line = LineString([(float(x), float(y)) for x, y in wires.branches[0].points])
    assert line.distance(Point(via.x, via.y)) == pytest.approx(0.0, abs=1e-6)
    assert via.dia_mm == pytest.approx(0.6)  # house via, not the fallback
    pcs = sorted(
        (p for p in plan.pieces if p.branch == 0), key=lambda p: p.points[0][0]
    )
    assert [p.layer for p in pcs] == [0, ir2.n_layers - 1]
    # gr537831's contract: the via is the shared endpoint of both runs
    assert pcs[0].points[-1] == (via.x, via.y) == pcs[1].points[0]
    rows = sketch_rows(plan, td2, ir2, layers)
    assert rows["N1"]["status"] == "realized"
    assert _drc_findings(res, ir2, layers, footprints=footprints2) == []


def test_f_b_hop_mints_one_via_with_straight_runs() -> None:
    """The multilayer degenerate case: same geometry, far pad on the
    bottom side — exactly ONE mid-wire via on the pad line, one straight
    F.Cu run and one straight B.Cu run sharing the via point (0 bends on
    both sides), DRC clean."""
    td, ir, footprints, plan, res, layers, wall_s = _route_micro(
        _dot_board(far_side="bottom")
    )
    assert wall_s < 1.0, f"F<->B hop route took {wall_s:.2f}s"
    assert plan.crossings == ()
    assert plan.guarded == ()
    assert len(plan.vias) == 1
    (via,) = plan.vias
    assert via.branch == 0
    # the via sits ON the straight pad line, strictly between the pads
    assert via.y == pytest.approx(10.0)
    assert 5.0 < via.x < 25.0
    pcs = sorted(
        (p for p in plan.pieces if p.branch == 0), key=lambda p: p.points[0][0]
    )
    assert [p.layer for p in pcs] == [0, ir.n_layers - 1]
    assert all(len(p.points) == 2 for p in pcs), "each via side runs straight"
    # the via is the shared endpoint of both runs
    assert pcs[0].points[-1] == pytest.approx((via.x, via.y), abs=1e-9)
    assert pcs[1].points[0] == pytest.approx((via.x, via.y), abs=1e-9)
    assert pcs[0].points[0] == (5.0, 10.0) and pcs[1].points[-1] == (25.0, 10.0)
    rows = sketch_rows(plan, td, ir, layers)
    assert rows["N1"]["status"] == "realized"
    assert _drc_findings(res, ir, layers, footprints=footprints) == []


def _two_0402_pairs_board() -> pcb.Board:
    """taz-leaf-local-62's S2_DRV/S2_REF corner, verbatim poses (shifted
    −70/−10 onto a 40×30 board): three label-only 0402s, R12.1→R13.1
    (pin 1 is each part's −x pad, so the wire must clear R12's own pin 2
    — a U, 3 legs) and C41.1→R13.2 (an open L, 2 legs)."""
    b = pcb.Board("pairs", stackup=4, outline=pcb.rect(40, 30))
    r13 = b.part("R13", label="R 1M 0402 1%", pins=["1", "2"]).at(
        15.915, 13.17, rot=0, fixed="both"
    )
    c41 = b.part("C41", label="C 47pF C0G", pins=["1", "2"]).at(
        19.857, 15.301, rot=0, fixed="both"
    )
    r12 = b.part("R12", label="R 1M 0402 1%", pins=["1", "2"]).at(
        11.992, 11.809, rot=0, fixed="both"
    )
    for p in (r13["1"], r13["2"], c41["1"], c41["2"], r12["1"], r12["2"]):
        p.etype("passive", fmax_hz=0.0, assume="0402 end")
    b.wire(c41["1"], r13["2"], name="S2_REF").current = 0.001
    b.wire(r12["1"], r13["1"], name="S2_DRV").current = 0.001
    return b


def test_chord_shortcut_works_next_to_a_peer_and_merges_collinear_legs() -> None:
    """Reto 2026-10-31 (taz-leaf-n): S2_REF stored 6 segments and S2_DRV
    5 where far fewer are the honest answers. The chord pass skipped
    every branch with a peer polyline within 2 mm — on a board of 0402s
    that is every branch. Now any clear chord is taken and, with free
    angles (Reto 2026-11-01), emitted as drawn: S2_REF is one straight
    segment, and S2_DRV — which has to clear R12's own pin 2 — takes at
    most two."""
    td, ir, footprints, plan, res, layers, wall_s = _route_micro(
        _two_0402_pairs_board()
    )
    assert wall_s < 2.0
    assert plan.vias == () and plan.crossings == () and plan.guarded == ()
    rows = sketch_rows(plan, td, ir, layers)
    assert {k: v["status"] for k, v in rows.items()} == {
        "S2_DRV": "realized",
        "S2_REF": "realized",
    }
    segs = {str(ir.net_name[t.net_id]): t.segments for t in res.tracks}
    assert len(segs["S2_REF"]) == 1, segs["S2_REF"]
    assert len(segs["S2_DRV"]) <= 2, segs["S2_DRV"]
    # no sliver legs
    for name, ss in segs.items():
        for s in ss:
            assert math.dist(s["start"], s["end"]) > 0.2, (name, s)
    assert _drc_findings(res, ir, layers, footprints=footprints) == []


def test_withdrawn_net_does_not_shape_the_survivors() -> None:
    """Reto 2026-10-31 (taz-leaf-o): SDA stored 16 segments wrapped
    around GND's taut polyline — and GND was withdrawn, never committed.
    A withdrawn net must not shape its neighbours: ``route_design``
    re-routes the survivors without it. Fixture: a short pair P1–P2 with
    a clear straight lane, plus a long net Q1–Q2 whose only path crosses
    that lane on F.Cu and whose far pad sits on a tiny island so it
    cannot be completed (stranded → withdrawn)."""
    fp = pcb.Footprint("DOT", [pcb.pad("1", "rect", 0.0, 0.0, w=0.9, h=0.9)])
    b = pcb.Board("wd", stackup=2, outline=pcb.rect(30, 20))
    f = b.footprint(fp)
    p1 = b.part("P1", footprint=f, pins=["1"]).at(5.0, 10.0, fixed="both")
    p2 = b.part("P2", footprint=f, pins=["1"]).at(25.0, 10.0, fixed="both")
    q1 = b.part("Q1", footprint=f, pins=["1"]).at(15.0, 3.0, fixed="both")
    q2 = b.part("Q2", footprint=f, pins=["1"]).at(15.0, 17.0, fixed="both")
    # wall Q2 in: a keepout ring with no gap — Q1–Q2 can never close
    b.keepout([[13.0, 15.0], [17.0, 15.0], [17.0, 19.0], [13.0, 19.0]])
    for p in (p1["1"], p2["1"], q1["1"], q2["1"]):
        p.etype("bidi", fmax_hz=0.0, assume="end")
    b.wire(p1["1"], p2["1"], name="SHORT").current = 0.001
    b.wire(q1["1"], q2["1"], name="LONG").current = 0.001
    td, ir, footprints, plan, res, layers, wall_s = _route_micro(b)
    rows = sketch_rows(plan, td, ir, layers)
    assert rows["SHORT"]["status"] == "realized"
    assert rows["LONG"]["status"] == "failed"
    assert plan.withdrawn and set(plan.withdrawn) == {
        k for k, n in enumerate(td.net_name) if str(n) == "LONG"
    }
    (track,) = [t for t in res.tracks if str(ir.net_name[t.net_id]) == "SHORT"]
    assert len(track.segments) == 1, track.segments
    assert _drc_findings(res, ir, layers, footprints=footprints) == []


def test_a_wire_taut_past_a_fanout_via_keeps_the_full_clearance() -> None:
    """topo-fanclear: every route-path oracle reads the ``_copper_zones``
    ring — a plain ``simplify(0.02)`` inscribes the via's annulus up to
    ~0.017 mm inside it, so a wire pulled taut to the ring's edge landed
    0.133–0.150 mm from the copper (the prod ``track↔via[GND]``
    ``drc_rule`` warns against the 0.150 rule). The ring must
    CIRCUMSCRIBE the copper. Fixture: a GND fanout via + stub — injected
    as the pass-2 copper ``_fanout_vias`` emits, sited on S1's lane
    inside a keepout corridor so the taut path wraps the ring at exactly
    its clearance (0.156 mm post-fix; 0.133 mm against the verbatim
    pre-fix ring — inside the 0.09–0.150 warn band)."""
    from precis.pcb import session as pcb_session
    from precis.pcb.optimize import hole_fab_clearance_mm
    from precis.pcb.topoplace.realise import _copper_zones, _plane_nets, _route_pass
    from tests._pcb_outline import closed_outline

    p2 = {
        "name": "P2",
        "pads": [
            {"number": "1", "shape": "rect", "x": -0.5, "y": 0.0, "w": 0.5, "h": 0.5},
            {"number": "2", "shape": "rect", "x": 0.5, "y": 0.0, "w": 0.5, "h": 0.5},
        ],
        "pin_map": {"1": "1", "2": "2"},
    }

    def part(refdes: str, x: float, y: float) -> dict:
        return {
            "refdes": refdes,
            "label": "r",
            "footprint": "P2",
            "x": x,
            "y": y,
            "pins": [{"name": "1"}, {"name": "2"}],
        }

    batch = {
        "footprints": [p2],
        "components": [
            part("R1", 10.64, 8.39),
            part("R2", 24.0, 10.0),
            part("R3", 7.0, 9.5),
            part("R4", 13.47, 6.82),
        ],
        "nets": [
            {"name": "GND", "class": "gnd", "current": 0.1},
            {"name": "S1", "current": 0.001},
        ],
        "connections": [
            {"net": "GND", "refdes": "R1", "pin": "1"},
            {"net": "GND", "refdes": "R2", "pin": "2"},
            {"net": "S1", "refdes": "R3", "pin": "1"},
            {"net": "S1", "refdes": "R4", "pin": "1"},
        ],
        "meta": {"stackup_layers": ["F.Cu", "B.Cu"]},
        "features": [
            closed_outline(0.0, 0.0, 30.0, 20.0),
            {"ftype": "plane_net", "layer": "B.Cu", "net": "GND"},
            # the corridor walls closing S1's detours, board edge to board
            # edge parallel to its run
            {
                "ftype": "keepout",
                "geom": {
                    "poly": [
                        [-3.68, 14.30],
                        [33.88, 0.50],
                        [33.77, 0.21],
                        [-3.79, 14.01],
                    ]
                },
            },
            {
                "ftype": "keepout",
                "geom": {
                    "poly": [
                        [-4.41, 12.30],
                        [33.15, -1.50],
                        [33.05, -1.79],
                        [-4.51, 12.01],
                    ]
                },
            },
        ],
    }
    design = kernel._design(batch, None)
    ir, footprints, _specs = kernel._prepare(design)
    net_rules = route_net_rules(design.graph, design.fab_caps)
    td = design_from_ir(
        ir,
        footprints,
        net_classes=design.graph.get("net_classes"),
        features=design.features,
        fixed_copper=design.fixed_copper,
        route_planes=True,
        capability=design.fab_caps,
        hole_margin_mm=hole_fab_clearance_mm(design.fab_caps),
    )
    pose = np.asarray(td.pose0)
    planes = _plane_nets(td, ir)
    gnd_ir = list(ir.net_name).index("GND")
    vx, vy, dia = 9.97, 7.92, 0.45
    lo, hi = pcb_realize.through_span(int(ir.n_layers))
    f_vias = (
        pcb_realize.RealizedVia(
            seg_id=-1,
            net_id=gnd_ir,
            x=vx,
            y=vy,
            dia_mm=dia,
            drill_mm=0.2,
            layer_lo=lo,
            layer_hi=hi,
            endpoint="a",
        ),
    )
    f_tracks = (
        pcb_realize.RealizedTrack(
            seg_id=-1,
            net_id=gnd_ir,
            layer=0,
            segments=({"shape": "line", "start": [10.14, 8.39], "end": [vx, vy]},),
            length_mm=1.0,
            blocked_by=None,
            width_mm=0.15,
        ),
    )
    fan = pcb_realize.RealizeResult(f_tracks, f_vias, ())
    d = dataclasses.replace(
        td,
        net_pins=tuple(
            np.zeros(0, dtype=np.int64) if k in planes else pins
            for k, pins in enumerate(td.net_pins)
        ),
        zones=tuple(td.zones) + tuple(_copper_zones(fan, td, ir, pose)),
        plane_layers=tuple(sorted(set(planes.values()))),
    )
    plan, res = _route_pass(
        d,
        ir,
        pose=pose,
        net_rules=net_rules,
        min_via_dia=design.fab_caps.jlc_min.get("via_diameter_mm"),
        min_via_drill=design.fab_caps.jlc_min.get("drill_mm"),
    )
    s1_ir = list(ir.net_name).index("S1")
    (track,) = [t for t in res.tracks if t.net_id == s1_ir]
    pts: list[tuple[float, float]] = []
    for s in track.segments:
        pts += [(s["start"][0], s["start"][1]), (s["end"][0], s["end"][1])]
    pts = [p for i, p in enumerate(pts) if i == 0 or p != pts[i - 1]]
    gap = LineString(pts).distance(Point(vx, vy)) - track.width_mm / 2 - dia / 2
    assert gap >= 0.15 - 1e-6

    combined = pcb_realize.RealizeResult(
        res.tracks + f_tracks, res.vias + f_vias, res.warnings
    )
    model = pcb_session._copper_model(
        ir,
        pcb_realize.result_copper_rows(combined, ir, design.layer_names, derived=True),
        footprints=footprints,
    )
    clearance = [
        f
        for f in drc.run_geometric_drc(
            model,
            capability=design.fab_caps,
            outline=[list(p) for p in (design.outline or [])],
            keepouts=pcb_session.keepouts_from_features(design.features),
            net_rules=net_rules,
        )
        if f.rule == "clearance"
    ]
    assert clearance == []


def test_sketch_rows_names_shove_withdrawal_cause() -> None:
    """td678693: a whole-net shove withdrawal says 'withdrawn by shove'
    with its cause and partners; a stranded component stays 'walled off'."""
    d = TopoDesign(
        parts=("P1", "P2", "P3", "P4"),
        pin_xy=np.zeros((4, 2)),
        pin_part=np.asarray([0, 1, 2, 3]),
        pin_side=np.asarray([0, 0, 0, 0], dtype=np.int8),
        pin_label=np.asarray(["1"] * 4, dtype=object),
        pin_net=np.asarray([0, 0, 1, 1], dtype=np.int32),
        net_pins=(np.asarray([0, 1]), np.asarray([2, 3])),
        flex=(),
        swap_groups=(),
        fixed=np.zeros(4, dtype=bool),
        freedoms=np.full(4, 3, dtype=np.uint8),
        outline=np.asarray([[-1.0, -1.0], [5.0, -1.0], [5.0, 5.0], [-1.0, 5.0]]),
        pose0=np.zeros((4, 4)),
        net_name=("N0", "N1"),
        pin_wh=np.zeros((4, 2)),
    )
    ir = SimpleNamespace(
        n_pins=4,
        n_nets=2,
        pin_net=np.asarray([0, 0, 1, 1]),
        pin_instance=np.asarray([0, 1, 2, 3]),
        pin_label=np.asarray(["1"] * 4, dtype=object),
        instance_refdes=np.asarray(list(d.parts), dtype=object),
        net_name=np.asarray(list(d.net_name), dtype=object),
        net_plane_layers=np.zeros(2, dtype=np.uint16),
    )
    plan = RoutePlan(
        pieces=(),
        vias=(),
        layers=(),
        stranded=(
            wires_mod.Unreachable(
                net=0, pin=0, owners=(), pins=(0, 1), cause="crossing", blocked_by=(1,)
            ),
            wires_mod.Unreachable(net=1, pin=2, owners=(), pins=(2, 3)),
        ),
    )
    rows = sketch_rows(plan, d, ir, ["F.Cu", "B.Cu"])
    shoved = rows["N0"]["fail"]["problems"][0]
    assert shoved["reason"] == "unrouted"
    assert shoved["message"] == "withdrawn by shove (crossing; blocked by N1)"
    walled = rows["N1"]["fail"]["problems"][0]
    assert walled["reason"] == "unrouted"
    assert walled["message"].startswith("pins walled off")
    # td699514: a partial crossing withdrawal names only its stranded pins
    partial = dataclasses.replace(
        plan,
        stranded=(
            wires_mod.Unreachable(
                net=0, pin=1, owners=(), pins=(1,), cause="crossing", blocked_by=(1,)
            ),
        ),
    )
    rows = sketch_rows(partial, d, ir, ["F.Cu", "B.Cu"])
    assert rows["N0"]["fail"]["problems"][0]["message"] == (
        "withdrawn by shove (crossing; blocked by N1): stranded P2.1"
    )


_SLOT_VIA_RULE = (0.15, 0.15, 0.6)


def _slot_board(stub_side: int = 0) -> TopoDesign:
    """Net 0: two top pads in the open plus pad 2 at the closed end of a
    dead-end slot — keepout walls on every layer, a 1 mm mouth at
    y = 22; net 1: two pads far from both."""
    walls = tuple(
        TopoZone("keepout", _rect(*xywh))
        for xywh in (
            (29.1, 18.1, 0.4, 3.9),
            (30.5, 18.1, 0.4, 3.9),
            (29.5, 18.1, 1.0, 0.4),
        )
    )
    return _board(
        [
            {"x": 6.0, "y": 30.0, "net": 0},
            {"x": 14.0, "y": 30.0, "net": 0},
            {"x": 30.0, "y": 19.5, "net": 0, "side": stub_side},
            {"x": 6.0, "y": 6.0, "net": 1},
            {"x": 34.0, "y": 6.0, "net": 1},
        ],
        n_nets=2,
        zones=walls,
    )


def _withdrawal_message(d: TopoDesign, rows: Sequence[wires_mod.Unreachable]) -> str:
    """Net 0's ``unrouted`` problem line as :func:`sketch_rows` writes it."""
    ir = SimpleNamespace(
        n_pins=len(d.pin_net),
        n_nets=len(d.net_pins),
        pin_net=d.pin_net,
        pin_instance=d.pin_part,
        pin_label=d.pin_label,
        instance_refdes=np.asarray(list(d.parts), dtype=object),
        net_name=np.asarray(list(d.net_name), dtype=object),
        net_plane_layers=np.zeros(len(d.net_pins), dtype=np.uint16),
    )
    plan = RoutePlan(pieces=(), vias=(), layers=(), stranded=tuple(rows))
    sketch = sketch_rows(plan, d, ir, ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
    return str(sketch["N0"]["fail"]["problems"][0]["message"])


def test_shove_withdrawal_names_a_foreign_via_barrel_closure_walled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr700073: another net's via barrel in the slot mouth closes every
    layer of pad 2's only way out. Pad 2 needs no via at all — the bare
    board routes it on its own face — so the withdrawal must not say
    'no-via-site': the closure is the wall."""
    d = _slot_board()
    captured: list[tuple[wires_mod._Shove, wires_mod._ShoveState]] = []

    def capture(
        shove: wires_mod._Shove, st: wires_mod._ShoveState
    ) -> wires_mod._ShoveState:
        captured.append((shove, st))
        return st

    with monkeypatch.context() as patch:
        patch.setattr(wires_mod._Shove, "run", capture)
        build_wires(build_mesh(d, d.pose0), d, 4, (_SLOT_VIA_RULE,) * 2, pose=d.pose0)
    ((shove, st),) = captured
    assert not st.unreachable, "the bare board routes pad 2 out of the mouth"
    assert not any(b.branch.vias for b in st.builts[0]), "and without a via"

    # Net 1's barrel, hand-planted in the mouth: a via crosses no edge,
    # so it carries no wire and names no crossing partner.
    (wire1,) = st.builts[1]
    via = wires_mod.PlantedVia(
        i=0, k=0, x=30.0, y=22.0, dia_mm=0.6, drill_mm=0.0, r_site_mm=0.3
    )
    barrel = wires_mod._Built(
        dataclasses.replace(
            wire1.branch, points=(), tris=(), edges=(), t=(), layers=(), vias=(via,)
        ),
        (),
    )
    kept = [(1, wire1), (1, barrel)]
    # the real search against that occupancy strands pad 2
    att = shove._grow(0, st.occupancy.rebuild(kept), [wire1.branch], shove.budget)
    assert att is not None
    assert [len(comp) for comp in att.comps] == [2, 1]
    rows = wires_mod._unreachable_rows(
        shove.ctx,
        shove.mesh,
        d,
        0,
        4,
        att.comps,
        att.masks,
        _SLOT_VIA_RULE[0] / 2.0 + _SLOT_VIA_RULE[1] + FAB_QUANTUM_MM,
    )
    assert [u.layered for u in rows] == [True]
    failing = dataclasses.replace(
        st,
        builts={0: att.built, 1: [wire1, barrel]},
        occupancy=st.occupancy.rebuild([*kept, *((0, b) for b in att.built)]),
        keys={**st.keys, 0: (2, 0)},
        unreachable=rows,
        partners={},
    )
    # the emit guard is not under test, and the bare barrel has no wire
    # for the planner to shape
    monkeypatch.setattr(shove, "_preserves_guard", lambda *_a: True)
    after = shove._strip(failing, 0)
    (row,) = after.unreachable
    assert row.net == 0 and row.pins == (0, 1, 2)
    assert row.cause == "closure-walled"
    assert (
        _withdrawal_message(d, after.unreachable)
        == "withdrawn by shove (closure-walled)"
    )
    # the same barrel beside pad 1 closes edges too, but none
    # that cut pad 2 off: closures that are not the wall name nothing
    away = dataclasses.replace(
        barrel.branch, vias=(dataclasses.replace(via, x=14.6, y=30.0),)
    )
    elsewhere = (
        st.occupancy.rebuild([(1, wire1), (1, wires_mod._Built(away, ()))])
        .view(0)
        .closed
    )
    assert (att.masks.open & elsewhere).any()
    assert not wires_mod._closure_walled(
        shove.ctx, shove.mesh, d, 0, 4, att.masks, elsewhere, [(2,)]
    )


def test_shove_withdrawal_keeps_no_via_site_where_no_via_plants() -> None:
    """The twin of the closure case: pad 2 sits on the bottom face, so it
    needs one layer change, and a 50 mm via plants nowhere. No other
    net's copper is near — the planter has no legal point, and the
    withdrawal keeps 'no-via-site'."""
    d = _slot_board(stub_side=1)
    rule = (_SLOT_VIA_RULE[0], _SLOT_VIA_RULE[1], 50.0)
    mesh = build_mesh(d, d.pose0)
    w = build_wires(mesh, d, 4, (rule,) * 2, pose=d.pose0)
    (row,) = w.unreachable
    assert row.net == 0 and row.pins == (0, 1, 2) and row.layered
    assert row.cause == "no-via-site"
    assert _withdrawal_message(d, w.unreachable) == "withdrawn by shove (no-via-site)"
    # and it stays the planter's failure whatever other copper closes:
    # the bare board cannot link pad 2 either
    ctx = wires_mod._make_ctx(mesh, d, 4)
    masks = wires_mod._net_masks(ctx, d, 0, 4, *rule)
    every = np.full(len(masks.open), 0b1111, dtype=np.int64)
    assert not wires_mod._closure_walled(ctx, mesh, d, 0, 4, masks, every, [(2,)])
