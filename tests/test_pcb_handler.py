"""PcbHandler end-to-end against a live store.

Exercises the batch authoring path (put with components/nets/connections),
the netlist TOC, the graph-traversal reads (instance neighbourhood, net
members), re-runnability, and soft-delete. Uses the shared ``store`` fixture.
"""

from __future__ import annotations

import zipfile
from types import SimpleNamespace as NS
from typing import Any

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput, NotFound
from precis.handlers.pcb import PcbHandler
from precis.pcb import catalog
from precis.pcb import drc as pcb_drc
from precis.pcb import session as pcb_session
from precis.store import Store
from tests._pcb_outline import closed_outline

# A tiny but real board: an MCU + a bypass cap + a pull-up, on an I2C net.
_DESIGN: dict[str, Any] = {
    "components": [
        {
            "refdes": "U1",
            "label": "ESP32-C3",
            "part": "C2838500",
            "footprint": "QFN-32",
            "roles": ["noisy"],
            "x": 10.0,
            "y": 10.0,
            "pins": [
                {"name": "VDD", "pad": "1", "tags": ["power", "3v3"]},
                {"name": "GND", "pad": "2", "tags": ["gnd"]},
                {"name": "SCL", "pad": "8", "tags": ["bidir", "i2c"]},
            ],
        },
        {
            "refdes": "C1",
            "label": "100nF 0402",
            "part": "C1525",
            "footprint": "0402",
            "x": 11.5,
            "y": 10.0,
            "pins": [{"name": "1"}, {"name": "2"}],
            "note": "VDD bypass for U1",
        },
        {
            "refdes": "R1",
            "label": "4.7k 0402",
            "part": "C25900",
            "footprint": "0402",
            "x": 13.0,
            "y": 10.0,
            "pins": [{"name": "1"}, {"name": "2"}],
        },
    ],
    "nets": [
        {"name": "VCC3V3", "class": "power", "current": 0.5},
        {"current": 0.5, "name": "GND", "class": "gnd"},
        {"current": 0.001, "name": "I2C_SCL", "class": "i2c"},
    ],
    "connections": [
        {"net": "VCC3V3", "refdes": "U1", "pin": "VDD"},
        {"net": "VCC3V3", "refdes": "C1", "pin": "1", "note": "bypass hi side"},
        {"net": "GND", "refdes": "U1", "pin": "GND"},
        {"net": "GND", "refdes": "C1", "pin": "2"},
        {"net": "I2C_SCL", "refdes": "U1", "pin": "SCL"},
        {"net": "I2C_SCL", "refdes": "R1", "pin": "1"},
    ],
}


@pytest.fixture
def pcb(store):
    return PcbHandler(hub=Hub(store=store))


def test_put_creates_and_lists(pcb):
    resp = pcb.put(id="sensor-node", args=_DESIGN)
    assert "created" in resp.body
    assert "+3 part(s)" in resp.body and "+3 net(s)" in resp.body
    # the TOC shows parts + nets
    assert "U1" in resp.body and "ESP32-C3" in resp.body
    assert "I2C_SCL" in resp.body
    # listing shows it
    lst = pcb.get()
    assert "sensor-node" in lst.body


def test_pcb_graph_carries_part_lcsc_per_instance(pcb, store):
    """The join :func:`precis.pcb.session.footprints_by_refdes` needs:
    ``Store.pcb_graph``'s instance rows must carry the SAME ``part_lcsc``
    the store already joins (``pcb_components.part_lcsc``) for
    ``pcb_load`` — before this it was selected there and nowhere else, so
    nothing built off ``pcb_graph`` (every ``PcbIR``) had a C-number to
    remap a cached footprint onto."""
    pcb.put(id="sensor-node", args=_DESIGN)
    ref = store.get_ref(kind="pcb", id="sensor-node")
    assert ref is not None
    graph = store.pcb_graph(ref.id)
    by_refdes = {i["refdes"]: i["part_lcsc"] for i in graph["instances"]}
    assert by_refdes == {"U1": "C2838500", "C1": "C1525", "R1": "C25900"}


def test_pcb_graph_part_lcsc_is_none_for_a_part_less_component(pcb, store):
    pcb.put(
        id="part-less",
        args={
            "components": [
                {"refdes": "MH1", "label": "mounting hole", "pins": [{"name": "1"}]}
            ]
        },
    )
    ref = store.get_ref(kind="pcb", id="part-less")
    assert ref is not None
    graph = store.pcb_graph(ref.id)
    assert graph["instances"][0]["part_lcsc"] is None


def test_pcb_graph_carries_extended_part_per_instance(pcb, store):
    """``Store.pcb_graph`` must join the Basic-vs-Extended signal
    (``parts.basic``, populated by ``pcb.catalog.normalize_jlcparts_row``)
    into the instance rows it hands to ``PcbIR.inst_extended_part`` — before
    this it was never selected, so ``cost.py``'s ``extended_part_fees``
    always priced every board's JLC Extended-part surcharge at $0, real or
    not (the third instance of the same gap ``rot``/``part_lcsc`` document
    in ``pcb_graph``'s own comments)."""
    store.parts_import(
        [
            catalog.normalize_jlcparts_row(
                {"lcsc": "C2838500", "description": "MCU", "basic": 0}
            ),  # Extended
            catalog.normalize_jlcparts_row(
                {"lcsc": "C1525", "description": "cap", "basic": 1}
            ),  # Basic
            # C25900 (R1) deliberately absent from the catalog: a part
            # with no resolvable Basic/Extended signal must read as "not
            # (known) Extended", never guessed either way.
        ]
    )
    pcb.put(id="sensor-node", args=_DESIGN)
    ref = store.get_ref(kind="pcb", id="sensor-node")
    assert ref is not None
    graph = store.pcb_graph(ref.id)
    by_refdes = {i["refdes"]: i["extended_part"] for i in graph["instances"]}
    assert by_refdes == {"U1": True, "C1": False, "R1": False}


def test_pcb_graph_netconns_members_are_sorted(pcb, store):
    """gr296327: ``Store.pcb_graph``'s netconns SELECT (src/precis/store/
    _pcb_ops.py) had no ``ORDER BY``, so a net's ``members`` list order
    tracked Postgres scan order — not insertion order — a trap for any
    consumer reading ``graph["nets"]`` directly instead of through
    ``pcb_session.sorted_graph``. Insert one net's connections in shuffled
    (non-alphabetical) refdes order and confirm ``pcb_graph`` hands back
    members sorted by ``(refdes, pin)`` straight off the SELECT."""
    design = {
        "components": [
            {"refdes": "Z1", "label": "r", "pins": [{"name": "1"}]},
            {"refdes": "A1", "label": "r", "pins": [{"name": "1"}]},
            {"refdes": "M1", "label": "r", "pins": [{"name": "1"}]},
        ],
        "nets": [{"name": "BUS"}],
        "connections": [
            {"net": "BUS", "refdes": "Z1", "pin": "1"},
            {"net": "BUS", "refdes": "A1", "pin": "1"},
            {"net": "BUS", "refdes": "M1", "pin": "1"},
        ],
    }
    pcb.put(id="shuffled-net", args=design)
    ref = store.get_ref(kind="pcb", id="shuffled-net")
    assert ref is not None
    graph = store.pcb_graph(ref.id)
    (bus,) = [n for n in graph["nets"] if n["name"] == "BUS"]
    assert [m["refdes"] for m in bus["members"]] == ["A1", "M1", "Z1"]


def test_schematic_pin_numbers_inverts_the_footprint_pin_map() -> None:
    """gr520803: ``pcb_pins.pad`` is usually NULL — the physical numbers
    live in the footprint's ``pin_map`` (pad number → pin). So
    ``_schematic_pin_numbers`` inverts the map pad-by-pad through
    ``padplace.pad_label``: a pin named in the map gets its pad's number,
    an unmapped pad labels by its own number, and a member's declared
    ``pad`` still wins over the map's answer."""
    from precis.handlers.pcb import _schematic_pin_numbers

    fp = {
        "pin_map": {"1": {"name": "VDD"}, "2": {"name": "GND"}},
        "pads": [{"number": "1"}, {"number": "2"}, {"number": "3"}],
    }
    stub = NS(
        pcb_local_footprints_for=lambda ref_id: {},
        pcb_footprints_for=lambda ref_id: {"C123": fp},
    )
    graph: dict[str, Any] = {
        "instances": [{"refdes": "U1", "part_lcsc": "C123", "footprint": None}],
        "nets": [
            {"name": "SIG", "members": [{"refdes": "U1", "pin": "SCL", "pad": "7"}]}
        ],
        "unconnected": [],
    }
    got = _schematic_pin_numbers(stub, 1, graph)
    assert got["U1"] == {"VDD": "1", "GND": "2", "3": "3", "SCL": "7"}
    # a member's declared pad overrides the footprint map's answer
    graph["nets"][0]["members"].append({"refdes": "U1", "pin": "VDD", "pad": "9"})
    got = _schematic_pin_numbers(stub, 1, graph)
    assert got["U1"]["VDD"] == "9"


def test_schematic_pin_numbers_prefers_local_and_skips_unknown() -> None:
    """gr520803: a design-local footprint (``inst.footprint`` name) beats
    the catalog cache keyed by ``part_lcsc``; an instance with neither is
    skipped, and an ``unconnected`` member's declared pad lands too."""
    from precis.handlers.pcb import _schematic_pin_numbers

    local_fp = {"pin_map": {}, "pads": [{"number": "A1"}, {"number": "A2"}]}
    cat_fp = {
        "pin_map": {"1": {"name": "X"}},
        "pads": [{"number": "1"}],
    }
    stub = NS(
        pcb_local_footprints_for=lambda ref_id: {"boardconn": local_fp},
        pcb_footprints_for=lambda ref_id: {"C123": cat_fp},
    )
    graph = {
        "instances": [
            {"refdes": "J1", "footprint": "boardconn", "part_lcsc": None},
            {"refdes": "U1", "footprint": "C123", "part_lcsc": "C123"},
            {"refdes": "Q9", "footprint": None, "part_lcsc": None},
        ],
        "nets": [],
        "unconnected": [{"refdes": "U1", "pin": "EP", "pad": "9"}],
    }
    got = _schematic_pin_numbers(stub, 1, graph)
    # the local name wins: A1/A2 pads, not the catalog row's X
    assert got["J1"] == {"A1": "A1", "A2": "A2"}
    assert got["U1"] == {"X": "1", "EP": "9"}
    assert "Q9" not in got


def test_pcb_graph_round_trips_group_and_pattern_fields(pcb, store):
    """The placement-constraint fields (rigid super-footprint ``group`` +
    ``group_offset``, repeated-tile ``pattern`` + ``pattern_instance``)
    ride ``pcb_instances.meta`` through create and come back HOISTED onto
    the instance dict — the exact top-level shape
    ``precis.pcb.ir.from_graph`` parses. A component without them must
    come back without the keys at all (no ``None`` placeholders), so a
    group-less design's graph is unchanged."""
    design = {
        "components": [
            {
                "refdes": "J1",
                "label": "HDR-1x2",
                "pins": [{"name": "1"}, {"name": "2"}],
                "group": "hdr_pair",
                "group_offset": {"x": 0.0, "y": 0.0, "rot": 0.0},
            },
            {
                "refdes": "J2",
                "label": "HDR-1x2",
                "pins": [{"name": "1"}, {"name": "2"}],
                "group": "hdr_pair",
                "group_offset": {"x": 15.24, "y": 0.0, "rot": 0.0},
            },
            {
                "refdes": "Q1",
                "label": "TO-220",
                "pins": [{"name": "1"}, {"name": "2"}, {"name": "3"}],
                "pattern": "channel",
                "pattern_instance": 0,
            },
            {
                "refdes": "R1",
                "label": "RES-0402",
                "pins": [{"name": "1"}, {"name": "2"}],
            },
        ],
        "nets": [{"name": "GND"}],
        "connections": [
            {"net": "GND", "refdes": "Q1", "pin": "3"},
            {"net": "GND", "refdes": "R1", "pin": "2"},
        ],
    }
    pcb.put(id="grouped-node", args=design)
    ref = store.get_ref(kind="pcb", id="grouped-node")
    assert ref is not None
    graph = store.pcb_graph(ref.id)
    by_refdes = {i["refdes"]: i for i in graph["instances"]}
    assert by_refdes["J1"]["group"] == "hdr_pair"
    assert by_refdes["J1"]["group_offset"] == {"x": 0.0, "y": 0.0, "rot": 0.0}
    assert by_refdes["J2"]["group_offset"] == {"x": 15.24, "y": 0.0, "rot": 0.0}
    assert by_refdes["Q1"]["pattern"] == "channel"
    assert by_refdes["Q1"]["pattern_instance"] == 0
    for key in ("group", "group_offset", "pattern", "pattern_instance"):
        assert key not in by_refdes["R1"]


def test_toc_shows_placement_and_fanout(pcb):
    pcb.put(id="sensor-node", args=_DESIGN)
    toc = pcb.get(id="sensor-node")
    assert "@10,10" in toc.body  # U1 placement (centroid)
    assert "noisy" in toc.body  # role tag rendered
    # GND + VCC each have fanout 2; the nets section lists them
    assert "GND" in toc.body and "VCC3V3" in toc.body


def test_toc_lists_the_fixed_state(pcb):
    """A source-locked (or hand-locked) part must be visible where the
    parts are listed — pcb-datasheet-review.md in-scope 1 ("the TOC has
    no column for it yet — add one")."""
    pcb.put(
        id="sensor-node",
        args={
            **_DESIGN,
            "components": [
                {**c, "fixed": "both"} if c["refdes"] == "U1" else c
                for c in _DESIGN["components"]
            ],
        },
    )
    toc = pcb.get(id="sensor-node")
    parts = toc.body.split("## parts")[1].split("## nets")[0]
    assert "fixed" in parts and "both" in parts


def test_instance_neighbourhood_hop(pcb):
    pcb.put(id="sensor-node", args=_DESIGN)
    u1 = pcb.get(id="sensor-node#U1")
    # U1's VDD pin is on VCC3V3 and its neighbour there is C1
    assert "VDD" in u1.body and "VCC3V3" in u1.body
    assert "C1" in u1.body  # neighbour on the power net
    # SCL pin is on I2C_SCL with R1 as a neighbour
    assert "SCL" in u1.body and "R1" in u1.body


def test_net_members(pcb):
    pcb.put(id="sensor-node", args=_DESIGN)
    net = pcb.get(id="sensor-node@VCC3V3")
    assert "U1" in net.body and "C1" in net.body
    assert "class power" in net.body


def test_put_is_rerunnable_and_extends(pcb):
    pcb.put(id="sensor-node", args=_DESIGN)
    # re-applying the same design adds nothing (refdes/net names reused)
    again = pcb.put(id="sensor-node", args=_DESIGN)
    assert "+0 part(s)" in again.body and "+0 net(s)" in again.body
    # extending with a new part works
    ext = pcb.put(
        id="sensor-node",
        args={
            "components": [
                {"refdes": "R2", "label": "10k 0402", "pins": [{"name": "1"}]}
            ],
            "connections": [{"net": "I2C_SCL", "refdes": "R2", "pin": "1"}],
        },
    )
    assert "+1 part(s)" in ext.body
    assert "now 4 part(s)" in ext.body


def test_one_net_per_physical_pin(pcb):
    """The UNIQUE(instance,pin) invariant: re-connecting a pin moves it."""
    pcb.put(id="sensor-node", args=_DESIGN)
    # move U1.SCL from I2C_SCL to GND (a re-wire)
    pcb.put(
        id="sensor-node",
        args={"connections": [{"net": "GND", "refdes": "U1", "pin": "SCL"}]},
    )
    scl = pcb.get(id="sensor-node@I2C_SCL")
    assert "U1" not in scl.body  # U1.SCL left I2C_SCL
    gnd = pcb.get(id="sensor-node@GND")
    assert "U1" in gnd.body


def test_put_requires_id(pcb):
    with pytest.raises(BadInput):
        pcb.put(args=_DESIGN)


def test_get_unknown_design_raises(pcb):
    with pytest.raises(NotFound):
        pcb.get(id="does-not-exist")


def test_delete_soft_retires(pcb):
    pcb.put(id="sensor-node", args=_DESIGN)
    resp = pcb.delete(id="sensor-node")
    assert "retired" in resp.body
    with pytest.raises(NotFound):
        pcb.get(id="sensor-node")


# ── the eyes ───────────────────────────────────────────
# A board with a guaranteed crossing: two signal nets whose airwires form an X.
_CROSSED = {
    "components": [
        {"refdes": "A", "label": "ic", "x": 0.0, "y": 0.0, "pins": [{"name": "1"}]},
        {"refdes": "B", "label": "ic", "x": 2.0, "y": 2.0, "pins": [{"name": "1"}]},
        {"refdes": "C", "label": "ic", "x": 0.0, "y": 2.0, "pins": [{"name": "1"}]},
        {"refdes": "D", "label": "ic", "x": 2.0, "y": 0.0, "pins": [{"name": "1"}]},
    ],
    "nets": [
        {"current": 0.001, "name": "N1", "class": "signal"},
        {"current": 0.001, "name": "N2", "class": "signal"},
    ],
    "connections": [
        {"net": "N1", "refdes": "A", "pin": "1"},
        {"net": "N1", "refdes": "B", "pin": "1"},
        {"net": "N2", "refdes": "C", "pin": "1"},
        {"net": "N2", "refdes": "D", "pin": "1"},
    ],
}

#: ``_CROSSED`` on a board with a closed outline — what a route needs.
_CROSSED_OUTLINED = {**_CROSSED, "features": [closed_outline()]}


def test_crossings_view(pcb):
    pcb.put(id="x", args=_CROSSED)
    resp = pcb.get(id="x", view="crossings")
    assert "crossings — 1" in resp.body
    assert "N1" in resp.body and "N2" in resp.body


def test_ratsnest_view_excludes_plane_nets(pcb):
    pcb.put(id="sensor-node", args=_DESIGN)
    rn = pcb.get(id="sensor-node", view="ratsnest")
    # I2C_SCL is a signal net → an airwire; GND/VCC3V3 are plane → excluded
    assert "I2C_SCL" in rn.body
    assert "GND" not in rn.body and "VCC3V3" not in rn.body


# A 3-member signal net on a line, member order chosen so Prim's MST
# (precis.pcb.ratsnest._mst_edges, rooted at members[0]) picks a different
# root — and thus different from/to edge directions — depending on which
# end of the (refdes, pin)-sorted member list the store happens to hand
# back first.
_MST_LINE = {
    "components": [
        {"refdes": "A1", "label": "r", "x": 0.0, "y": 0.0, "pins": [{"name": "1"}]},
        {"refdes": "B1", "label": "r", "x": 5.0, "y": 0.0, "pins": [{"name": "1"}]},
        {"refdes": "C1", "label": "r", "x": 12.0, "y": 0.0, "pins": [{"name": "1"}]},
    ],
    "nets": [{"name": "BUS", "class": "signal"}],
    "connections": [
        {"net": "BUS", "refdes": "A1", "pin": "1"},
        {"net": "BUS", "refdes": "B1", "pin": "1"},
        {"net": "BUS", "refdes": "C1", "pin": "1"},
    ],
}


def test_ratsnest_view_stable_despite_unsorted_store_member_order(
    pcb, store, monkeypatch
):
    """gr296327: ``PcbHandler.get(view='ratsnest'/'crossings'/'feasibility')``
    (handlers/pcb.py ``_render_view``) reads ``graph["nets"]`` straight off
    ``Store.pcb_graph`` — before the fix this bypassed the ``(refdes, pin)``
    normalization ``pcb_session.sorted_graph``/``build_ir`` applies, so a
    differently-ordered store read (Postgres scan-order nondeterminism)
    could flip which airwire direction the ratsnest MST reports. Simulate
    an out-of-order store read by monkeypatching ``pcb_graph`` to reverse
    every net's members, and confirm the rendered view is byte-identical
    to the natural-order call — i.e. the handler is normalizing via
    ``sorted_graph`` regardless of what the store hands back."""
    pcb.put(id="mst-line", args=_MST_LINE)
    forward = pcb.get(id="mst-line", view="ratsnest").body
    real_pcb_graph = store.pcb_graph

    def reversed_pcb_graph(ref_id: int) -> dict:
        graph = real_pcb_graph(ref_id)
        graph["nets"] = [
            {**n, "members": list(reversed(n["members"]))} for n in graph["nets"]
        ]
        return graph

    monkeypatch.setattr(store, "pcb_graph", reversed_pcb_graph)
    reversed_body = pcb.get(id="mst-line", view="ratsnest").body
    assert reversed_body == forward

    # Twice in a row through the (now-monkeypatched) unsorted store must
    # also agree with itself — the view is stable across calls, not just
    # against the natural-order baseline.
    assert pcb.get(id="mst-line", view="ratsnest").body == reversed_body


def test_drc_view_before_any_route_run_and_with_no_cached_footprint_bails(pcb, store):
    # Geometric DRC (pcb-guided-place-route Slice 8) checks REALIZED copper
    # (pcb_copper) — before op='route' has ever run there is none. Round 4
    # (docs/backlog/pcb-ewod-multitile.md's decisions log) widened this
    # view to still run a pads-only pass whenever REAL (non-synthesized)
    # pad geometry exists (see the next test) — and Slice 2 of
    # docs/backlog/pcb-lazy-netlist-and-checks.md ended the blanket bail:
    # a board with nothing real to check geometrically still gets the
    # NETLIST-level rules, because they need no geometry. _DESIGN's parts
    # are real LCSC numbers with NO `part_footprints` row seeded in this
    # store, so `undeclared_pad` cannot be checked at all — the run says
    # exactly that (a check that cannot fire reports NOT-CHECKED, never a
    # clean pass) instead of "no realized copper yet" pretending the board
    # has nothing to say.
    pcb.put(id="sensor-node", args=_DESIGN)
    drc = _drc_view_recorded(pcb, store, "sensor-node")
    assert "undeclared_pad" in drc.body
    assert "CANNOT be checked" in drc.body
    # …and the only findings are flag-based ones (synthesized bound,
    # uncached footprint, netlist) — no geometric rule was fabricated
    # over the guessed bounds:
    ref = store.get_ref(kind="pcb", id="sensor-node")
    assert ref is not None
    _run_id, findings = store.pcb_drc_findings_latest(ref.id)
    assert {f["rule"] for f in findings} <= {
        "undeclared_pad",
        "unconnected_pin",
        "synthesized_footprint",
    }


def test_drc_view_runs_pads_only_before_any_route_when_pads_are_real(pcb):
    """Round-4 contract (docs/backlog/pcb-ewod-multitile.md's decisions
    log): a board with REAL (authored-local or cached) pad geometry but
    no realized copper yet — every net here is fanout-1, so a router
    would never touch it either way, exactly the ``ewod_pad_array``
    motivating case — now gets a full pads-only DRC pass instead of "no
    realized copper yet". The response states the reduced scope
    explicitly so a clean pads-only pass is never mistaken for a full
    one."""
    design = {
        "footprints": [
            {
                "name": "pad1",
                "pads": [
                    {
                        "pin": "1",
                        "shape": "rect",
                        "x": 0.0,
                        "y": 0.0,
                        "w": 1.0,
                        "h": 1.0,
                    }
                ],
            }
        ],
        "components": [
            {
                "refdes": "E1",
                "label": "electrode",
                "footprint": "pad1",
                "x": 0.0,
                "y": 0.0,
                "pins": [{"name": "1"}],
            }
        ],
        "nets": [{"name": "N1"}],
        "connections": [{"net": "N1", "refdes": "E1", "pin": "1"}],
    }
    pcb.put(id="real-pads-no-route", args=design)
    drc = pcb.get(id="real-pads-no-route", view="drc")
    assert "no realized copper yet" not in drc.body
    assert "pads-only DRC" in drc.body


def test_drc_view_via_caveat_shown_even_on_a_clean_board(pcb):
    # No production caller emits `ctype='via'` copper yet (Finding 2) —
    # the caveat must be visible on the "clean" path too, not just
    # alongside real findings. Components sit far apart (unlike _DESIGN's
    # tight 0402 spacing) so the generic courtyard fallback radius doesn't
    # itself manufacture a courtyard-overlap finding here.
    clean_design = {
        "components": [
            {
                "refdes": "U1",
                "label": "mcu",
                "x": 10.0,
                "y": 10.0,
                "pins": [{"name": "1"}],
            },
            {
                "refdes": "R1",
                "label": "r",
                "x": 30.0,
                "y": 10.0,
                "pins": [{"name": "1"}],
            },
        ],
        "nets": [{"name": "N1"}],
        "connections": [
            {"net": "N1", "refdes": "U1", "pin": "1"},
            {"net": "N1", "refdes": "R1", "pin": "1"},
        ],
    }
    # Positive-quadrant outline: a "clean board" is clean of board_origin's
    # negative-coordinates warn too.
    clean_design["features"] = [closed_outline(0.0, 0.0)]
    pcb.put(id="drc-clean", args=clean_design)
    ref = pcb.store.get_ref(kind="pcb", id="drc-clean")
    board_id = pcb.store.pcb_ensure_board(ref.id)
    net_ids = pcb.store.pcb_net_ids(ref.id)
    pcb.store.pcb_copper_replace(
        board_id,
        [
            {
                "ctype": "track",
                "layer": "F.Cu",
                "net_id": net_ids["N1"],
                "route_id": None,
                "geom": {
                    # Pad to pad. This used to stop at (1,0) — a 1mm stub
                    # hanging off U1 that reached R1's pad not at all — and
                    # the board still read "no findings", because every
                    # rule then in the module asks how CLOSE copper is and
                    # none asked whether a net's copper is one piece. A
                    # board this test calls clean has to actually be clean.
                    "segments": [
                        {"shape": "line", "start": [10.0, 10.0], "end": [30.0, 10.0]}
                    ],
                    "width_mm": 0.5,
                },
            },
        ],
    )
    # ...and a routed board says it is routed. Copper in the table with no
    # `pcb_routes` row is a half-finished design, which check_unrouted is
    # right to flag; seeding both is what makes this a clean-board case.
    pcb.store.pcb_routes_write(ref.id, board_id, {"N1": {"status": "realized"}})
    drc = pcb.get(id="drc-clean", view="drc")
    assert "no findings" in drc.body, drc.body


def test_drc_view_reports_a_clearance_violation_on_realized_copper(pcb):
    # Seed pcb_copper directly (stored copper is pre-deletion board
    # state — no router writes it any more) rather than running a job —
    # this test is only exercising the store->drc.py
    # ->handler wiring, not the router itself (see test_pcb_drc.py for the
    # engine's own rule/oracle coverage).
    pcb.put(id="sensor-node", args=_DESIGN)
    ref = pcb.store.get_ref(kind="pcb", id="sensor-node")
    board_id = pcb.store.pcb_ensure_board(ref.id)
    net_ids = pcb.store.pcb_net_ids(ref.id)
    pcb.store.pcb_copper_replace(
        board_id,
        [
            {
                "ctype": "track",
                "layer": "F.Cu",
                "net_id": net_ids["I2C_SCL"],
                "route_id": None,
                "geom": {
                    "segments": [
                        {"shape": "line", "start": [0.0, 0.0], "end": [1.0, 0.0]}
                    ],
                    "width_mm": 0.2,
                },
            },
            {
                "ctype": "track",
                "layer": "F.Cu",
                "net_id": net_ids["GND"],
                "route_id": None,
                # 0.02mm edge-to-edge gap -- well under any process's
                # jlc_min trace_spacing_mm.
                "geom": {
                    "segments": [
                        {"shape": "line", "start": [0.0, 0.22], "end": [1.0, 0.22]}
                    ],
                    "width_mm": 0.2,
                },
            },
        ],
    )
    drc = pcb.get(id="sensor-node", view="drc")
    assert "error" in drc.body
    assert "clearance" in drc.body


def test_drc_view_warns_on_a_pcb_net_classes_elevated_clearance_requirement(pcb):
    """Gap B (pcb-usb-c-pd-nano-testboard.md): a `pcb_net_classes.rules`
    override must actually change ``view='drc'``'s output, not just
    round-trip — a gap that comfortably clears the GENERIC house default
    but falls short of an authored per-class requirement (e.g. a 20V PD
    rail wanting more room) must WARN."""
    design = {
        "components": [
            {
                "refdes": "U1",
                "label": "buck",
                "x": 0.0,
                "y": 0.0,
                "pins": [{"name": "1"}],
            },
            {
                "refdes": "U2",
                "label": "load",
                "x": 20.0,
                "y": 0.0,
                "pins": [{"name": "1"}],
            },
            {
                "refdes": "U3",
                "label": "gnd",
                "x": 0.0,
                "y": 5.0,
                "pins": [{"name": "1"}],
            },
            {
                "refdes": "U4",
                "label": "gnd2",
                "x": 20.0,
                "y": 5.0,
                "pins": [{"name": "1"}],
            },
        ],
        "nets": [
            {"name": "VBUS_20V", "class": "power"},
            {"name": "SIG", "class": "signal"},
        ],
        "connections": [
            {"net": "VBUS_20V", "refdes": "U1", "pin": "1"},
            {"net": "VBUS_20V", "refdes": "U2", "pin": "1"},
            {"net": "SIG", "refdes": "U3", "pin": "1"},
            {"net": "SIG", "refdes": "U4", "pin": "1"},
        ],
        "net_classes": {"power": {"clearance_mm": 0.5}},
    }
    pcb.put(id="pd-board", args=design)
    ref = pcb.store.get_ref(kind="pcb", id="pd-board")
    board_id = pcb.store.pcb_ensure_board(ref.id)
    net_ids = pcb.store.pcb_net_ids(ref.id)
    # 0.3mm edge-to-edge gap: clears the generic 4-layer house default
    # (0.15mm) but falls short of the authored power-class 0.5mm rule.
    pcb.store.pcb_copper_replace(
        board_id,
        [
            {
                "ctype": "track",
                "layer": "F.Cu",
                "net_id": net_ids["VBUS_20V"],
                "route_id": None,
                "geom": {
                    "segments": [
                        {"shape": "line", "start": [0.0, 0.0], "end": [1.0, 0.0]}
                    ],
                    "width_mm": 0.2,
                },
            },
            {
                "ctype": "track",
                "layer": "F.Cu",
                "net_id": net_ids["SIG"],
                "route_id": None,
                "geom": {
                    "segments": [
                        {"shape": "line", "start": [0.0, 0.5], "end": [1.0, 0.5]}
                    ],
                    "width_mm": 0.2,
                },
            },
        ],
    )
    drc = pcb.get(id="pd-board", view="drc")
    assert "warn" in drc.body
    assert "clearance" in drc.body


def test_drc_view_reports_npth_clearance_near_a_mounting_hole(pcb):
    """Defect: ``_render_drc`` built its ``check_npth_clearance`` model
    with no ``drills`` key at all, ever -- so the rule (wired into
    ``run_geometric_drc`` and reading ``model.get('drills')``) was
    structurally incapable of firing regardless of design content, on
    every board, every seed. A mounting hole feature sitting right under
    a realized GND track must now trip it."""
    design = {
        "components": [
            {
                "refdes": "U1",
                "label": "ic",
                "x": 0.0,
                "y": 0.0,
                "pins": [{"name": "1"}],
            },
            {
                "refdes": "U2",
                "label": "ic",
                "x": 10.0,
                "y": 0.0,
                "pins": [{"name": "1"}],
            },
        ],
        "nets": [{"name": "GND"}],
        "connections": [
            {"net": "GND", "refdes": "U1", "pin": "1"},
            {"net": "GND", "refdes": "U2", "pin": "1"},
        ],
        "features": [
            {"ftype": "mounting_hole", "x": 5.0, "y": 0.0, "geom": {"diameter": 3.2}},
        ],
    }
    pcb.put(id="npth-board", args=design)
    ref = pcb.store.get_ref(kind="pcb", id="npth-board")
    board_id = pcb.store.pcb_ensure_board(ref.id)
    net_ids = pcb.store.pcb_net_ids(ref.id)
    # A track runs straight over (5, 0) -- exactly where the mounting hole
    # sits -- so the copper-to-NPTH gap is unambiguously negative.
    pcb.store.pcb_copper_replace(
        board_id,
        [
            {
                "ctype": "track",
                "layer": "F.Cu",
                "net_id": net_ids["GND"],
                "route_id": None,
                "geom": {
                    "segments": [
                        {"shape": "line", "start": [0.0, 0.0], "end": [10.0, 0.0]}
                    ],
                    "width_mm": 0.2,
                },
            },
        ],
    )
    pcb.store.pcb_routes_write(ref.id, board_id, {"GND": {"status": "realized"}})
    drc = pcb.get(id="npth-board", view="drc")
    assert "npth_clearance" in drc.body, drc.body


def test_outline_corner_radius_mm_rounds_the_parsed_outline(pcb):
    """``_outline_from_features`` is the single authoritative outline
    parse point every view/export reads -- a ``corner_radius_mm`` on the
    outline feature's ``geom`` must round every corner there, once, so
    every consumer (pours, DRC, silk, gerber/SVG render) inherits it for
    free without any of them special-casing a radius."""
    design: dict[str, Any] = {
        "components": [],
        "nets": [],
        "connections": [],
        "features": [
            {
                "ftype": "outline",
                "geom": {
                    "path": [[0, 0], [62, 0], [62, 46], [0, 46], [0, 0]],
                    "corner_radius_mm": 3.0,
                },
            },
        ],
    }
    pcb.put(id="rounded-board", args=design)
    ref = pcb.store.get_ref(kind="pcb", id="rounded-board")
    outline = pcb._outline_from_features(ref.id)
    assert outline is not None
    assert len(outline) > 5
    for x, y in outline:
        assert -1e-9 <= x <= 62.0 + 1e-9
        assert -1e-9 <= y <= 46.0 + 1e-9


def test_outline_without_corner_radius_mm_is_unchanged(pcb):
    """Absent ``corner_radius_mm`` -- today's behaviour, byte for byte."""
    path = [[0, 0], [62, 0], [62, 46], [0, 46], [0, 0]]
    design: dict[str, Any] = {
        "components": [],
        "nets": [],
        "connections": [],
        "features": [{"ftype": "outline", "geom": {"path": path}}],
    }
    pcb.put(id="sharp-board", args=design)
    ref = pcb.store.get_ref(kind="pcb", id="sharp-board")
    outline = pcb._outline_from_features(ref.id)
    assert outline == [[float(x), float(y)] for x, y in path]


def test_reputting_an_outline_replaces_the_existing_one(pcb):
    """gr464529: a board has one outline; the second put's geometry wins and
    the response says it replaced one."""
    first = [[0, 0], [62, 0], [62, 46], [0, 46], [0, 0]]
    second = [[0, 0], [40, 0], [40, 30], [0, 30], [0, 0]]

    def put(path):
        return pcb.put(
            id="reoutline",
            args={
                "components": [],
                "nets": [],
                "connections": [],
                "features": [{"ftype": "outline", "geom": {"path": path}}],
            },
        )

    assert "replaced" not in put(first).body
    resp = put(second)
    assert "replaced the existing outline" in resp.body
    ref = pcb.store.get_ref(kind="pcb", id="reoutline")
    outlines = [
        f for f in pcb.store.pcb_features_list(ref.id) if f["ftype"] == "outline"
    ]
    assert len(outlines) == 1
    assert outlines[0]["geom"]["path"] == second
    assert pcb._outline_from_features(ref.id) == [
        [float(x), float(y)] for x, y in second
    ]


def _many_pins(n: int) -> list[dict[str, Any]]:
    return [{"name": str(i)} for i in range(1, n + 1)]


def test_drc_view_reports_courtyard_overlap_with_real_derived_geometry(pcb):
    """Defect: the DRC courtyard check read a flat 1.0mm radius
    (``DEFAULT_COURTYARD_RADIUS_MM``) for EVERY instance regardless of
    its actual size -- smaller than any real multi-pin part's derived
    keep-out, so placement (which uses the real, pad-geometry-derived
    shape) always separated parts further apart than the flat DRC check
    would ever flag. The rule was dormant by construction, on both
    reference fixtures, on every seed.

    Two 12-pin ("dual" package family) parts, offset along the axis their
    footprint is LONG in. Each one's real courtyard
    (:func:`precis.pcb.ir.instance_courtyard_polygon`) measures 2.84 x
    4.18mm -- a tall dual column, not a disc -- so at 3.0mm apart in y
    they overlap by ~1.2mm, while their flat 1.0mm nominal courtyards do
    not even touch (sum 2.0mm < 3.0mm). That gap between the two answers
    is exactly how the defect stayed invisible.

    **Offset in y, not x, and that is the point of the fixture.** The
    same two parts 3.0mm apart in X do not overlap at all (half-width
    1.42mm each), so a radius -- any radius -- gets one of the two
    directions wrong. Only a shape can be right about both."""
    design = {
        "components": [
            {
                "refdes": "U1",
                "label": "big1",
                "x": 0.0,
                "y": 0.0,
                "pins": _many_pins(12),
            },
            {
                "refdes": "U2",
                "label": "big2",
                "x": 0.0,
                "y": 3.0,
                "pins": _many_pins(12),
            },
        ],
        "nets": [{"name": "N1"}],
        "connections": [
            {"net": "N1", "refdes": "U1", "pin": "1"},
            {"net": "N1", "refdes": "U2", "pin": "1"},
        ],
    }
    pcb.put(id="big-parts", args=design)
    ref = pcb.store.get_ref(kind="pcb", id="big-parts")
    board_id = pcb.store.pcb_ensure_board(ref.id)
    net_ids = pcb.store.pcb_net_ids(ref.id)
    pcb.store.pcb_copper_replace(
        board_id,
        [
            {
                "ctype": "track",
                "layer": "F.Cu",
                "net_id": net_ids["N1"],
                "route_id": None,
                "geom": {
                    "segments": [
                        {"shape": "line", "start": [0.0, 0.0], "end": [0.0, 3.0]}
                    ],
                    "width_mm": 0.2,
                },
            },
        ],
    )
    pcb.store.pcb_routes_write(ref.id, board_id, {"N1": {"status": "realized"}})
    drc = pcb.get(id="big-parts", view="drc")
    assert "courtyard_overlap" in drc.body, drc.body
    # The counterfactual, stated rather than implied: a flat nominal
    # courtyard on both parts would not have reached across this gap,
    # so a passing assertion above really is the derived geometry
    # talking and not the fallback constant.
    assert 2 * pcb_drc.DEFAULT_COURTYARD_RADIUS_MM < 3.0


def test_proximity_view(pcb):
    pcb.put(id="sensor-node", args=_DESIGN)
    # U1@(10,10), C1 unplaced in _DESIGN → proximity needs both placed
    pcb.put(
        id="sensor-node",
        args={
            "components": [
                {
                    "refdes": "C9",
                    "label": "100nF",
                    "x": 13.0,
                    "y": 14.0,
                    "pins": [{"name": "1"}],
                }
            ]
        },
    )
    pr = pcb.get(id="sensor-node", view="proximity", args={"a": "U1", "b": "C9"})
    assert "5 mm" in pr.body  # 3-4-5 triangle from (10,10)→(13,14)


def test_measures_view(pcb):
    pcb.put(
        id="m",
        args={
            "components": [
                {
                    "refdes": "U1",
                    "label": "opamp",
                    "x": 0.0,
                    "y": 0.0,
                    "roles": ["sensitive"],
                    "pins": [{"name": "1"}],
                },
                {
                    "refdes": "Q1",
                    "label": "FET",
                    "x": 4.0,
                    "y": 0.0,
                    "roles": ["noisy"],
                    "pins": [{"name": "1"}],
                },
            ],
            "measures": [
                {
                    "metric": "separation",
                    "goal": 10.0,
                    "strength": "soft",
                    "operands": [{"role": "sensitive"}, {"role": "noisy"}],
                    "reason": "keep opamp off the FET",
                },
            ],
        },
    )
    mv = pcb.get(id="m", view="measures")
    assert "separation" in mv.body
    assert "VIOLATED" in mv.body  # 4mm < 10mm goal


def test_trace_view(pcb):
    pcb.put(
        id="t",
        args={
            "components": [
                {
                    "refdes": "R1",
                    "label": "4.7k",
                    "pins": [{"name": "1"}, {"name": "2"}],
                },
                {
                    "refdes": "U1",
                    "label": "MCU",
                    "pins": [{"name": "1"}, {"name": "2"}, {"name": "3"}],
                },
            ],
            "nets": [
                {"name": "NET_A", "class": "signal"},
                {"name": "NET_B", "class": "signal"},
            ],
            "connections": [
                {"net": "NET_A", "refdes": "R1", "pin": "1"},
                {"net": "NET_B", "refdes": "R1", "pin": "2"},
                {"net": "NET_B", "refdes": "U1", "pin": "3"},
            ],
        },
    )
    tr = pcb.get(id="t", view="trace", args={"net": "NET_A"})
    assert "NET_A" in tr.body and "NET_B" in tr.body
    assert "via R1" in tr.body


def test_unknown_view_raises(pcb):
    pcb.put(id="sensor-node", args=_DESIGN)
    with pytest.raises(BadInput):
        pcb.get(id="sensor-node", view="bogus")


# ── auto-place (retired inline alias — pcb-guided-place-route Slice 10) ──
def test_autoplace_alias_enqueues_a_place_job_with_deprecation_note(pcb, store):
    """``args={'autoplace':...}`` no longer computes anything itself — it
    now enqueues the SAME ``pcb_place`` job ``op='place'`` does, and the
    crossing count is UNCHANGED right after (nothing ran inline). See
    ``tests/workers/test_pcb_place.py`` for the job's own placement-quality
    coverage."""
    pcb.put(id="x", args=_CROSSED)  # the X — 1 crossing
    before = pcb.get(id="x", view="crossings")
    assert "crossings — 1" in before.body

    resp = pcb.put(id="x", args={"autoplace": {"iters": 2000, "seed": 1}})
    assert "DEPRECATED" in resp.body
    assert '"op": "place"' in resp.body
    assert "enqueued" in resp.body

    ref = store.get_ref(kind="pcb", id="x")
    assert ref is not None
    with store.pool.connection() as conn:
        job_row = conn.execute(
            "SELECT meta->>'job_type', meta->'params'->>'pcb_ref_id' "
            "FROM refs WHERE kind = 'job' AND parent_id = %s",
            (ref.id,),
        ).fetchone()
    assert job_row == ("pcb_place", str(ref.id))

    # no heavy compute ran in the request path — crossings are unchanged.
    after = pcb.get(id="x", view="crossings")
    assert "crossings — 1" in after.body


@pytest.mark.parametrize("placer", [None, "topo"])
def test_op_place_refuses_unset_current_before_enqueue(pcb, store, placer):
    design = {**_CROSSED, "nets": [{"name": "N1", "current": 0}, {"name": "N2"}]}
    pcb.put(id="missing-current", args=design)
    with pytest.raises(BadInput) as exc:
        pcb.put(id="missing-current", args={"op": "place", "placer": placer})
    hint = str(exc.value.next)
    assert "N2" in hint and "1 net(s)" in hint
    assert 'create {"path": "pcb/put"' in hint and '"current": 0.01' in hint
    ref = store.get_ref(kind="pcb", id="missing-current")
    assert ref is not None
    with store.pool.connection() as conn:
        count = conn.execute(
            "SELECT count(*) FROM refs WHERE kind = 'job' AND parent_id = %s",
            (ref.id,),
        ).fetchone()
    assert count == (0,)


def test_op_place_enqueues_and_is_idempotent_per_content_hash(pcb, store):
    pcb.put(id="idem-place", args=_CROSSED)
    ref = store.get_ref(kind="pcb", id="idem-place")
    assert ref is not None

    first = pcb.put(id="idem-place", args={"op": "place"})
    assert "enqueued" in first.body
    second = pcb.put(id="idem-place", args={"op": "place"})
    # same design state + same params -> the SAME job (dedupe), not a
    # second one — the (design, op, content-hash) idempotency contract.
    assert "existing job" in second.body or "for idem_key=" in second.body

    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM refs WHERE kind = 'job' AND parent_id = %s",
            (ref.id,),
        ).fetchone()
        assert row is not None
        n = row[0]
    assert n == 1


def test_op_place_never_computes_inline(pcb, store, monkeypatch):
    """The serve thread-pool starvation lesson (backlog, verbatim): heavy
    compute must never run in the MCP request path. Patches the optimizer
    entry point to explode if called — ``op='place'`` must still succeed by
    only ever enqueuing a job."""
    from precis.pcb import optimize as pcb_optimize

    # Import the job module BEFORE patching: the registry imports it lazily
    # and it binds `optimize` into its own globals at import time — if the
    # first import happens while the patch is live (this test's enqueue),
    # _boom is captured into pcb_place's namespace permanently, outliving
    # monkeypatch teardown and exploding every later pcb_place drain in
    # this worker. Patch both bindings so teardown restores both.
    from precis.workers.job_types import pcb_place as pcb_place_job

    def _boom(*_a, **_k):
        raise AssertionError("optimize() must never run inline from the pcb put method")

    monkeypatch.setattr(pcb_optimize, "optimize", _boom)
    monkeypatch.setattr(pcb_place_job, "optimize", _boom)
    pcb.put(id="op-place-noinline", args=_CROSSED)
    resp = pcb.put(id="op-place-noinline", args={"op": "place"})
    assert "enqueued" in resp.body

    # This test only asserts optimize() never runs inline — the enqueued
    # job itself is doomed (the patched optimize() explodes the moment
    # anything actually drains it) and this test never drains it. Left
    # queued, it strands in the shared per-worker test DB for the next
    # test file's drain helper to claim and misread as ITS OWN failure
    # (gr295496) — delete it rather than leave an orphan behind.
    ref = store.get_ref(kind="pcb", id="op-place-noinline")
    assert ref is not None
    with store.pool.connection() as conn:
        conn.execute(
            "DELETE FROM refs WHERE kind = 'job' AND parent_id = %s", (ref.id,)
        )
        conn.commit()


def test_enqueue_note_names_inproc_drain_when_no_worker_is_live(pcb, store):
    """gr513874: on a local/test store no cluster worker heartbeats into
    it, so the job can ONLY ever be drained in-process — the 'cluster
    worker's code' caveat is wrong there and must not print. The job's
    numeric id is a local row nothing else can poll (a
    ``get(kind='job', id=N)`` hint would point at the session's own
    store), so the ack names it a ``ref_id`` on this store instead. The
    job row is deleted afterwards (gr295496's stranded-orphan rule)."""
    pcb.put(id="no-worker", args=_CROSSED)
    try:
        resp = pcb.put(id="no-worker", args={"op": "place"})
        assert "enqueued" in resp.body
        assert "cluster worker's code" not in resp.body
        assert "in-process" in resp.body
        assert "job ref_id=" in resp.body
        assert 'poll: get {"path": "job/get"' not in resp.body
        ref = store.get_ref(kind="pcb", id="no-worker")
        assert ref is not None
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT ref_id FROM refs WHERE kind = 'job' AND parent_id = %s",
                (ref.id,),
            ).fetchone()
        assert f"job ref_id={row[0]} " in resp.body
    finally:
        ref = store.get_ref(kind="pcb", id="no-worker")
        assert ref is not None
        with store.pool.connection() as conn:
            conn.execute(
                "DELETE FROM refs WHERE kind = 'job' AND parent_id = %s",
                (ref.id,),
            )
            conn.commit()


def test_enqueue_note_keeps_cluster_caveat_when_a_worker_is_live(pcb, store):
    """The prod shape: a fresh ``host_heartbeat`` row advertising a
    minted ``boot_ids`` entry means a real claiming worker is alive —
    keep the 'cluster worker's code' caveat (its build may differ)."""
    pcb.put(id="live-worker", args=_CROSSED)
    store.record_heartbeat("testhost", meta={"boot_ids": {"worker": "ab" * 16}})
    try:
        resp = pcb.put(id="live-worker", args={"op": "place"})
        assert "enqueued" in resp.body
        assert "cluster worker's code" in resp.body
        assert "ran_on:" in resp.body
        assert "created job id=" in resp.body  # prod keeps the pollable id
    finally:
        ref = store.get_ref(kind="pcb", id="live-worker")
        assert ref is not None
        with store.pool.connection() as conn:
            conn.execute(
                "DELETE FROM refs WHERE kind = 'job' AND parent_id = %s",
                (ref.id,),
            )
            conn.commit()


def test_op_route_refuses_before_any_enqueue(pcb, store):
    """gr515107 — ``op='route'`` is retired (vroute deleted 2026-10-25,
    tag ``vroute-final``; topo route rides ``op='place'`` with
    ``placer='topo'``, ``route=True``). ``op='route'`` refuses with the
    retired message and ``next=``, minting no job —
    workers/test_pcb_route.py pins the same refusal one level down."""
    pcb.put(id="retired-route", args=_CROSSED_OUTLINED)
    ref = store.get_ref(kind="pcb", id="retired-route")
    assert ref is not None
    with pytest.raises(BadInput, match="routing is retired") as exc:
        pcb.put(id="retired-route", args={"op": "route", "seed": 0})
    assert '"op": "place"' in str(exc.value.next)
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM refs WHERE kind = 'job' AND parent_id = %s",
            (ref.id,),
        ).fetchone()
    assert row is not None and row[0] == 0


def test_op_place_warns_but_enqueues_a_stale_generator_expansion(
    pcb, store, monkeypatch
):
    """gr480010 — job 479998 routed ewod-dogfood-6 over an ARR1 expansion
    stored at v3 while the code emitted v4: warned, routed anyway,
    committed the degraded result. The route arm died with the op
    (routing is retired, gr515107) — ``op='route'`` now refuses retired
    before the stale check is ever reached; ``op='place'`` keeps the
    warn-and-enqueue behavior and names the refresh."""
    from precis.pcb import generators as pcb_generators
    from precis.pcb.generators import GeneratorExpansion

    def _expand(generator: str, name: str, params: dict[str, Any]) -> Any:
        return GeneratorExpansion(
            refdes=name,
            generator=generator,
            version=1,
            canonical_params=dict(params),
            components=[{"refdes": name, "pins": [{"name": "1"}, {"name": "2"}]}],
            nets=[{"name": "NG", "current": 0.001}],
            connections=[{"net": "NG", "refdes": name, "pin": "1"}],
            footprints=[],
            features=[],
            ledger={},
        )

    monkeypatch.setattr("precis.pcb.generators.expand", _expand)
    # Code "moved on" to v2 after the board stored the v1 expansion —
    # stored 1 < current 2 reads stale.
    monkeypatch.setitem(pcb_generators.VERSIONS, "fake_stale_gen", 2)
    pcb.put(
        id="stale-gen-route",
        args={
            "generators": [{"name": "G1", "generator": "fake_stale_gen", "params": {}}],
            "features": [closed_outline()],
        },
    )
    ref = store.get_ref(kind="pcb", id="stale-gen-route")
    assert ref is not None
    assert pcb_generators.stale_generators(store.pcb_generators_for(ref.id))

    with pytest.raises(BadInput, match="routing is retired"):
        pcb.put(id="stale-gen-route", args={"op": "route"})
    # Nothing was enqueued.
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM refs WHERE kind = 'job' AND parent_id = %s",
            (ref.id,),
        ).fetchone()
    assert row is not None and row[0] == 0

    # op='place' keeps the warn-and-enqueue behavior; the note still names
    # the refresh.
    resp = pcb.put(id="stale-gen-route", args={"op": "place"})
    assert "enqueued" in resp.body
    assert "stale" in resp.body
    with store.pool.connection() as conn:
        conn.execute(
            "DELETE FROM refs WHERE kind = 'job' AND parent_id = %s", (ref.id,)
        )
        conn.commit()


def test_op_place_rejects_non_4_layer_stackup(pcb, store):
    """v1 place/route only supports the default 4-layer board (backlog,
    verbatim decision) — a differently-sized stackup is rejected with a
    clear message rather than silently mis-routing a 2-layer board."""
    pcb.put(id="op-2layer", args=_CROSSED)
    ref = store.get_ref(kind="pcb", id="op-2layer")
    assert ref is not None
    board_id = store.pcb_ensure_board(ref.id)
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE pcb_boards SET stackup = "
            '\'[{"name":"F.Cu","role":"signal"},'
            '{"name":"B.Cu","role":"signal"}]\'::jsonb '
            "WHERE board_id = %s",
            (board_id,),
        )
        conn.commit()
    with pytest.raises(BadInput, match="4-layer"):
        pcb.put(id="op-2layer", args={"op": "place"})


def test_op_place_force_must_be_boolean(pcb):
    pcb.put(id="op-force-bad", args=_CROSSED_OUTLINED)
    with pytest.raises(BadInput, match="force"):
        pcb.put(id="op-force-bad", args={"op": "place", "force": "yes"})


# ── gr520794: the board outline must sit in +x/+y before place ─────────
#: Board whose outline dips below the origin — the datum gate must refuse
#: before a job is minted.
_NEG_OUTLINE_BOARD: dict[str, Any] = {
    **_CROSSED,
    "features": [closed_outline(-10.0, -5.0, 50.0, 40.0)],
}


def _delete_jobs(store, ref_id):
    with store.pool.connection() as conn:
        conn.execute(
            "DELETE FROM refs WHERE kind = 'job' AND parent_id = %s", (ref_id,)
        )
        conn.commit()


def test_op_place_refuses_an_outline_outside_the_positive_quadrant(pcb, store):
    """gr520794 (Reto 2026-10-28) — the board datum is the outline's
    positive-quadrant origin: an outline with negative coordinates has no
    shared frame with the fab outputs, so place refuses (BadInput)
    showing how to set the datum instead of enqueueing."""
    pcb.put(id="neg-outline", args=_NEG_OUTLINE_BOARD)
    with pytest.raises(BadInput, match="negative") as exc:
        pcb.put(id="neg-outline", args={"op": "place"})
    assert "minimum at x=-10" in str(exc.value)
    assert '"ftype": "outline"' in str(exc.value.next)
    # mints no job.
    ref = store.get_ref(kind="pcb", id="neg-outline")
    assert ref is not None
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM refs WHERE kind = 'job' AND parent_id = %s",
            (ref.id,),
        ).fetchone()
    assert row is not None and row[0] == 0


def test_op_route_refuses_retired_before_the_datum_gate(pcb, store):
    """gr520794 + gr515107 — retired routing entry points keep their
    unconditional refusal: ``op='route'`` on a negative-outline board
    answers retired, never reaching the datum gate."""
    pcb.put(id="neg-outline-route", args=_NEG_OUTLINE_BOARD)
    with pytest.raises(BadInput, match="routing is retired"):
        pcb.put(id="neg-outline-route", args={"op": "route"})


def test_op_place_passes_with_the_outline_in_the_positive_quadrant(pcb, store):
    """gr520794 — the same board with its outline at (0,0) enqueues."""
    pcb.put(id="pos-outline", args=_CROSSED_OUTLINED)
    resp = pcb.put(id="pos-outline", args={"op": "place"})
    assert "enqueued" in resp.body
    ref = store.get_ref(kind="pcb", id="pos-outline")
    assert ref is not None
    _delete_jobs(store, ref.id)


def test_op_place_route_must_be_boolean(pcb):
    pcb.put(id="op-route-bad", args=_CROSSED_OUTLINED)
    with pytest.raises(BadInput, match="route"):
        pcb.put(
            id="op-route-bad",
            args={"op": "place", "placer": "topo", "route": "yes"},
        )


def test_op_place_force_true_lands_in_job_params(pcb, store):
    pcb.put(id="op-force-ok", args=_CROSSED_OUTLINED)
    ref = store.get_ref(kind="pcb", id="op-force-ok")
    assert ref is not None
    pcb.put(id="op-force-ok", args={"op": "place", "seed": 0, "force": True})
    pcb.put(id="op-force-ok", args={"op": "place", "seed": 0, "force": False})
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT meta->'params' FROM refs WHERE kind='job' AND parent_id=%s",
            (ref.id,),
        ).fetchall()
    # force=True is a distinct job (dedup key); False is the omitted default.
    assert sorted("force" in r[0] for r in rows) == [False, True]
    assert [r[0]["force"] for r in rows if "force" in r[0]] == [True]


def test_op_unknown_rejected(pcb):
    pcb.put(id="op-bad", args=_CROSSED)
    with pytest.raises(BadInput, match="unknown op"):
        pcb.put(id="op-bad", args={"op": "levitate"})


def test_op_move_sets_position_and_lock(pcb, store):
    pcb.put(id="op-move", args=_CROSSED)
    resp = pcb.put(
        id="op-move",
        args={"op": "move", "refdes": "A", "x": 10.0, "y": 12.0, "fixed": "xy"},
    )
    assert "moved" in resp.body
    ref = store.get_ref(kind="pcb", id="op-move")
    assert ref is not None
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT x, y, fixed FROM pcb_instances WHERE ref_id = %s AND refdes = 'A'",
            (ref.id,),
        ).fetchone()
    assert row == (10.0, 12.0, "xy")


@pytest.mark.parametrize(
    ("key", "value", "expect"),
    [
        ("rot", 90.0, 90.0),
        ("rot", "90deg", 90.0),
        ("rot", "90°", 90.0),
        ("rot", "1.5707963267948966 rad", 90.0),
        ("rot_deg", 90, 90.0),
    ],
)
def test_op_move_rot_takes_degrees_or_explicit_unit(pcb, store, key, value, expect):
    """gr336352: pcb ``rot`` is degrees as a bare number (declared enclave
    convention) and also accepts an explicit unit; ``rot_deg`` self-names."""
    pcb.put(id="op-move-rot", args=_CROSSED)
    pcb.put(id="op-move-rot", args={"op": "move", "refdes": "A", key: value})
    ref = store.get_ref(kind="pcb", id="op-move-rot")
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT rot FROM pcb_instances WHERE ref_id = %s AND refdes = 'A'",
            (ref.id,),
        ).fetchone()
    assert row[0] == pytest.approx(expect)


def test_op_move_rot_bad_unit_rejected(pcb):
    pcb.put(id="op-move-rot2", args=_CROSSED)
    with pytest.raises(BadInput):
        pcb.put(id="op-move-rot2", args={"op": "move", "refdes": "A", "rot": "3 mm"})


def test_op_move_max_travel_mm_sets_and_clears_the_soft_pin(pcb, store):
    """The soft pin lives on instance ``meta`` (Reto 2026-10-14): op='move'
    authors it, ``pcb_graph`` hoists it for ``from_graph``, null clears."""
    pcb.put(id="op-move-pin", args=_CROSSED)
    resp = pcb.put(
        id="op-move-pin",
        args={"op": "move", "refdes": "A", "max_travel_mm": 0.5},
    )
    assert "moved" in resp.body
    ref = store.get_ref(kind="pcb", id="op-move-pin")
    assert ref is not None
    inst = next(i for i in store.pcb_graph(ref.id)["instances"] if i["refdes"] == "A")
    assert inst["max_travel_mm"] == 0.5

    pcb.put(
        id="op-move-pin",
        args={"op": "move", "refdes": "A", "max_travel_mm": None},
    )
    inst = next(i for i in store.pcb_graph(ref.id)["instances"] if i["refdes"] == "A")
    assert "max_travel_mm" not in inst


def test_op_move_max_travel_mm_rejects_a_negative(pcb):
    pcb.put(id="op-move-pin-neg", args=_CROSSED)
    with pytest.raises(BadInput, match="max_travel_mm"):
        pcb.put(
            id="op-move-pin-neg",
            args={"op": "move", "refdes": "A", "max_travel_mm": -1.0},
        )


def test_op_move_label_spot_sets_and_clears_the_refdes_override(pcb, store):
    """gr496552 ("we can move it"): ``label_spot`` writes the per-part
    refdes label override onto instance ``meta``, ``pcb_load`` hoists it
    for ``session.label_spots``, and null clears it."""
    pcb.put(id="op-move-spot", args=_CROSSED)
    resp = pcb.put(
        id="op-move-spot",
        args={"op": "move", "refdes": "A", "label_spot": "top-right"},
    )
    assert "moved" in resp.body
    ref = store.get_ref(kind="pcb", id="op-move-spot")
    inst = next(i for i in store.pcb_load(ref.id)["instances"] if i["refdes"] == "A")
    assert inst["label_spot"] == "top-right"
    assert pcb_session.label_spots(store.pcb_load(ref.id)) == {"A": "top-right"}

    pcb.put(
        id="op-move-spot",
        args={"op": "move", "refdes": "A", "label_spot": None},
    )
    inst = next(i for i in store.pcb_load(ref.id)["instances"] if i["refdes"] == "A")
    assert "label_spot" not in inst


def test_op_move_label_spot_rejects_an_unknown_spot_name(pcb):
    pcb.put(id="op-move-spot-bad", args=_CROSSED)
    with pytest.raises(BadInput, match="label_spot"):
        pcb.put(
            id="op-move-spot-bad",
            args={"op": "move", "refdes": "A", "label_spot": "diagonal"},
        )


def test_op_move_onto_another_part_is_refused_naming_the_rule_and_part(pcb, store):
    """docs/backlog/pcb-always-valid-board-invariant.md acceptance: a move
    that would overlap another part's courtyard is refused, and the board
    keeps the old pose."""
    pcb.put(id="op-move-bad", args=_CROSSED)
    with pytest.raises(BadInput, match="courtyard_overlap with B"):
        pcb.put(
            id="op-move-bad", args={"op": "move", "refdes": "A", "x": 2.0, "y": 2.0}
        )
    ref = store.get_ref(kind="pcb", id="op-move-bad")
    assert ref is not None
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT x, y FROM pcb_instances WHERE ref_id = %s AND refdes = 'A'",
            (ref.id,),
        ).fetchone()
    assert row == (0.0, 0.0)


def test_op_move_to_a_clear_spot_is_not_refused(pcb):
    """The negative control: without it the refusal could be vacuous."""
    pcb.put(id="op-move-ok", args=_CROSSED)
    resp = pcb.put(
        id="op-move-ok", args={"op": "move", "refdes": "A", "x": 20.0, "y": 20.0}
    )
    assert "moved" in resp.body


def test_op_move_onto_a_mounting_hole_is_refused(pcb):
    pcb.put(id="op-move-hole", args=_CROSSED)
    pcb.put(
        id="op-move-hole",
        args={
            "features": [
                {
                    "ftype": "mounting_hole",
                    "x": 30.0,
                    "y": 30.0,
                    "geom": {"diameter": 3.2},
                }
            ]
        },
    )
    with pytest.raises(BadInput, match="courtyard_hole with hole @ \\(30, 30\\)"):
        pcb.put(
            id="op-move-hole", args={"op": "move", "refdes": "A", "x": 30.5, "y": 30.0}
        )


def _two_parts(ax: float, ay: float, bx: float = 10.0, by: float = 10.0):
    return {
        "components": [
            {"refdes": "A", "label": "ic", "x": ax, "y": ay, "pins": [{"name": "1"}]},
            {"refdes": "B", "label": "ic", "x": bx, "y": by, "pins": [{"name": "1"}]},
        ],
        "nets": [],
        "connections": [],
    }


def _put_standing(pcb, store, slug, design):
    """Author ``design`` unplaced, then write its poses straight to the store.
    ``put`` refuses to create a violation, so this is how a test builds a
    board that already carries one."""
    poses = {
        c["refdes"]: (c["x"], c["y"], float(c.get("rot") or 0.0))
        for c in design["components"]
        if "x" in c
    }
    bare = {
        **design,
        "components": [
            {k: v for k, v in c.items() if k not in ("x", "y")}
            for c in design["components"]
        ],
    }
    pcb.put(id=slug, args=bare)
    ref = store.get_ref(kind="pcb", id=slug)
    assert ref is not None
    store.pcb_set_pose(ref.id, poses)


def _move_a(pcb, slug, x, y, **extra):
    return pcb.put(id=slug, args={"op": "move", "refdes": "A", "x": x, "y": y, **extra})


_STANDING = "pre-existing DRC error"


def test_op_move_delta_courtyard_overlap_standing_may_shrink_never_grow(pcb, store):
    """A standing courtyard overlap is repairable: a move that shrinks it
    passes and is reported, one that grows it is refused with the depth,
    one that clears it passes with no report."""
    slug = "mv-delta-pair"
    _put_standing(pcb, store, slug, _two_parts(0.0, 0.0, 0.3, 0.0))
    with pytest.raises(BadInput, match=r"courtyard_overlap with B \(worse: "):
        _move_a(pcb, slug, 0.2, 0.0)
    assert _xy(store, slug, "A") == (0.0, 0.0)
    resp = _move_a(pcb, slug, -0.1, 0.0)
    assert _STANDING in resp.body and "courtyard_overlap with B" in resp.body
    resp = _move_a(pcb, slug, 20.0, 20.0)
    assert "moved" in resp.body and _STANDING not in resp.body


def test_op_move_delta_list_form_reports_standing_overlap(pcb, store):
    slug = "mv-delta-pair-list"
    _put_standing(pcb, store, slug, _two_parts(0.0, 0.0, 0.3, 0.0))
    resp = pcb.put(
        id=slug,
        args={"op": "move", "moves": [{"refdes": "A", "x": -0.1, "y": 0.0}]},
    )
    assert _STANDING in resp.body and "courtyard_overlap: A with B" in resp.body
    with pytest.raises(BadInput, match="worse"):
        pcb.put(
            id=slug,
            args={"op": "move", "moves": [{"refdes": "A", "x": 0.1, "y": 0.0}]},
        )


def test_op_move_delta_outline_part_outside_may_move_in_never_further_out(pcb, store):
    slug = "mv-delta-outline"
    design = _two_parts(0.2, 20.0)
    design["features"] = [
        {
            "ftype": "outline",
            "geom": {"path": [[0, 0], [40, 0], [40, 40], [0, 40], [0, 0]]},
        }
    ]
    _put_standing(pcb, store, slug, design)
    with pytest.raises(BadInput, match=r"outline with board outline \(worse: "):
        _move_a(pcb, slug, -0.3, 20.0)
    resp = _move_a(pcb, slug, 0.35, 20.0)
    assert _STANDING in resp.body and "outline with board outline" in resp.body
    resp = _move_a(pcb, slug, 20.0, 20.0)
    assert "moved" in resp.body and _STANDING not in resp.body
    # negative control: from fully inside, a move partly out is NEW, refused
    with pytest.raises(BadInput, match="outline with board outline"):
        _move_a(pcb, slug, 0.2, 20.0)


def test_op_move_delta_mounting_hole_standing_may_shrink_never_grow(pcb, store):
    slug = "mv-delta-hole"
    pcb.put(id=slug, args=_two_parts(31.5, 30.0))
    # put would refuse a hole under a placed part; plant it in the store.
    store.pcb_apply(
        slug=slug,
        title=slug,
        components=[],
        nets=[],
        connections=[],
        features=[
            {
                "ftype": "mounting_hole",
                "x": 30.0,
                "y": 30.0,
                "geom": {"diameter": 3.2},
            }
        ],
    )
    with pytest.raises(
        BadInput, match=r"courtyard_hole with hole @ \(30, 30\) \(worse: "
    ):
        _move_a(pcb, slug, 31.0, 30.0)
    resp = _move_a(pcb, slug, 31.8, 30.0)
    assert _STANDING in resp.body and "courtyard_hole with hole @ (30, 30)" in resp.body
    resp = _move_a(pcb, slug, 20.0, 20.0)
    assert "moved" in resp.body and _STANDING not in resp.body


def test_op_move_delta_new_overlap_with_an_untouched_part_still_refused(pcb, store):
    """Negative control: a standing overlap A/B does not excuse a NEW one
    with C."""
    slug = "mv-delta-new"
    design = _two_parts(0.0, 0.0, 0.3, 0.0)
    design["components"].append(
        {"refdes": "C", "label": "ic", "x": -6.0, "y": 0.0, "pins": [{"name": "1"}]}
    )
    _put_standing(pcb, store, slug, design)
    with pytest.raises(BadInput, match="courtyard_overlap with C"):
        _move_a(pcb, slug, -6.1, 0.0)


def test_op_move_unknown_instance_not_found(pcb):
    pcb.put(id="op-move-404", args=_CROSSED)
    with pytest.raises(NotFound):
        pcb.put(id="op-move-404", args={"op": "move", "refdes": "NOPE", "x": 1.0})


def _xy(store, slug, refdes):
    ref = store.get_ref(kind="pcb", id=slug)
    assert ref is not None
    return _poses(store, ref.id)[refdes][:2]


def test_op_move_list_swaps_two_parts_neither_can_reach_alone(pcb, store):
    """Reto's ruling 2 (pcb-always-valid-board-invariant.md): a swap needs no
    parking spot. A and B sit 2.0 mm apart; each single move onto the
    other's slot overlaps the other, the joint move is legal."""
    pcb.put(id="mv-swap", args=_CROSSED)
    for rd, x, y in (("A", 2.0, 2.0), ("B", 0.0, 0.0)):
        with pytest.raises(BadInput, match="courtyard_overlap"):
            pcb.put(id="mv-swap", args={"op": "move", "refdes": rd, "x": x, "y": y})
    resp = pcb.put(
        id="mv-swap",
        args={
            "op": "move",
            "moves": [
                {"refdes": "A", "x": 2.0, "y": 2.0},
                {"refdes": "B", "x": 0.0, "y": 0.0},
            ],
        },
    )
    assert "A" in resp.body and "B" in resp.body
    assert _xy(store, "mv-swap", "A") == (2.0, 2.0)
    assert _xy(store, "mv-swap", "B") == (0.0, 0.0)


def test_op_move_list_with_one_illegal_target_moves_nothing(pcb, store):
    """Negative control: A's target is clear, B's lands on C; the whole list
    is refused naming B and C, and A did not move either."""
    pcb.put(id="mv-swap-bad", args=_CROSSED)
    with pytest.raises(BadInput, match="courtyard_overlap: B with C"):
        pcb.put(
            id="mv-swap-bad",
            args={
                "op": "move",
                "moves": [
                    {"refdes": "A", "x": 20.0, "y": 20.0},
                    {"refdes": "B", "x": 0.0, "y": 2.0},
                ],
            },
        )
    assert _xy(store, "mv-swap-bad", "A") == (0.0, 0.0)
    assert _xy(store, "mv-swap-bad", "B") == (2.0, 2.0)


def test_op_move_list_with_a_generator_member_moves_its_group_and_copper(pcb, store):
    ref, board_id = _gen_board(pcb, "mv-list-grp")
    poses0 = _poses(store, ref.id)
    fixed0 = _fixed_snapshot(store, board_id)
    resp = pcb.put(
        id="mv-list-grp",
        args={
            "op": "move",
            "moves": [
                {"refdes": "ARR1", "x": 20.0, "y": 15.0},
                {"refdes": "P2", "x": 330.0, "y": 300.0},
            ],
        },
    )
    poses1 = _poses(store, ref.id)
    sinks = [r for r in poses0 if r.startswith("ARR1_SINK_")]
    assert len(sinks) == 4
    for name in ["ARR1", *sinks]:
        assert name in resp.body
        assert (
            poses1[name][0] - poses0[name][0],
            poses1[name][1] - poses0[name][1],
        ) == (pytest.approx((20.0, 15.0), abs=1e-9))
    assert poses1["P2"][:2] == (330.0, 300.0)
    assert poses1["P1"] == poses0["P1"]
    assert _fixed_snapshot(store, board_id) == _shifted(fixed0, 20.0, 15.0)


def test_op_move_list_refuses_a_part_twice_and_two_entries_of_one_group(pcb, store):
    ref, board_id = _gen_board(pcb, "mv-list-dup")
    poses0 = _poses(store, ref.id)
    fixed0 = _fixed_snapshot(store, board_id)
    with pytest.raises(BadInput, match="P2 is listed twice"):
        pcb.put(
            id="mv-list-dup",
            args={
                "op": "move",
                "moves": [
                    {"refdes": "P2", "x": 330.0, "y": 300.0},
                    {"refdes": "P2", "x": 340.0, "y": 300.0},
                ],
            },
        )
    with pytest.raises(BadInput, match="ARR1_SINK_0 and ARR1 .*share a generator"):
        pcb.put(
            id="mv-list-dup",
            args={
                "op": "move",
                "moves": [
                    {"refdes": "ARR1", "x": 20.0, "y": 15.0},
                    {"refdes": "ARR1_SINK_0", "x": 5.0, "y": 5.0, "rot": 90.0},
                ],
            },
        )
    assert _poses(store, ref.id) == poses0
    assert _fixed_snapshot(store, board_id) == fixed0


def test_op_class_rules_sets_rules(pcb, store):
    pcb.put(id="op-classrules", args=_CROSSED)
    pcb.put(
        id="op-classrules",
        args={"op": "class_rules", "name": "power", "rules": {"clearance_mm": 0.3}},
    )
    ref = store.get_ref(kind="pcb", id="op-classrules")
    assert ref is not None
    graph = store.pcb_graph(ref.id)
    assert graph["net_classes"]["power"] == {"clearance_mm": 0.3}


def test_op_class_rules_refuses_a_layer_the_stackup_does_not_route_on(pcb, store):
    """gr472108: on the v1 stackup In2.Cu is a plane; naming it beside
    B.Cu used to be silently narrowed to B.Cu at route time."""
    from tests.fixtures.pcb.stackups import LEGACY_V1_STACKUP

    pcb.put(id="op-classrules-layers", args=_CROSSED)
    board_ref = store.get_ref(kind="pcb", id="op-classrules-layers")
    store.pcb_set_stackup(
        store.pcb_graph(board_ref.id)["board"]["board_id"], LEGACY_V1_STACKUP
    )
    with pytest.raises(BadInput, match=r"In2\.Cu.*routable.*B\.Cu"):
        pcb.put(
            id="op-classrules-layers",
            args={
                "op": "class_rules",
                "name": "esc",
                "rules": {"layers": ["In2.Cu", "B.Cu"]},
            },
        )
    ref = store.get_ref(kind="pcb", id="op-classrules-layers")
    assert "esc" not in store.pcb_graph(ref.id)["net_classes"]
    # A routable-only layer list is still accepted.
    pcb.put(
        id="op-classrules-layers",
        args={"op": "class_rules", "name": "esc", "rules": {"layers": ["B.Cu"]}},
    )
    assert store.pcb_graph(ref.id)["net_classes"]["esc"] == {"layers": ["B.Cu"]}


def test_class_rules_reraises_badinput_from_the_judged_mutation(pcb, monkeypatch):
    """gr515473: BadInput is a ValueError — the ``except ValueError`` wrap
    that reports a rules-table refusal must not swallow a judged-mutation
    BadInput and drop its next=."""
    bomb = BadInput("judged refusal", next="the way out")

    def _boom(ref_id: int, fn: Any) -> Any:
        raise bomb

    monkeypatch.setattr(pcb, "_judged_mutation", _boom)
    ref = NS(id=1)  # clearance_mm-only rules never reach the store
    with pytest.raises(BadInput) as exc:
        pcb._op_class_rules(
            ref,
            {"op": "class_rules", "name": "i2c", "rules": {"clearance_mm": 0.2}},
        )
    assert exc.value is bomb


def test_op_plane_net_rejects_unknown_layer(pcb):
    pcb.put(id="op-plane-bad", args=_CROSSED)
    with pytest.raises(BadInput, match="not in this board's stackup"):
        pcb.put(
            id="op-plane-bad",
            args={"op": "plane_net", "layer": "Nope.Cu", "net": "N1"},
        )


def test_op_rip_no_route_is_a_noop_response(pcb):
    pcb.put(id="op-rip", args=_CROSSED)
    resp = pcb.put(id="op-rip", args={"op": "rip", "net": "N1"})
    assert "already unrouted" in resp.body


def test_feasibility_view(pcb):
    pcb.put(id="x", args=_CROSSED)
    f = pcb.get(id="x", view="feasibility")
    assert "route feasibility" in f.body
    assert "vias needed" in f.body
    # Negative control: no class names "layers", so no layer-lock section.
    assert "layer lock" not in f.body


# ── boards / net_classes / domain / route-status (pcb-guided-place-route
#    Slice 1, retired spec — git history) ──────────────────────────────


def test_put_creates_default_board(pcb):
    resp = pcb.put(id="sensor-node", args=_DESIGN)
    # the netlist TOC surfaces the board name + stackup layer summary;
    # since the 2026-10-23 no-flood-fill ruling the default stackup
    # declares no plane_net/fill, so the summary is layer names only
    summary = "4 layers: F.Cu/In1.Cu/In2.Cu/B.Cu"
    assert "board: main" in resp.body
    assert summary in resp.body
    toc = pcb.get(id="sensor-node")
    assert "board: main" in toc.body
    assert summary in toc.body


def test_stackup_default_content(pcb, store):
    from precis.pcb import DEFAULT_STACKUP

    pcb.put(id="sensor-node", args=_DESIGN)
    ref = store.get_ref(kind="pcb", id="sensor-node")
    assert ref is not None
    design = store.pcb_load(ref.id)
    assert design["board"]["stackup"] == DEFAULT_STACKUP
    assert design["board"]["fold_lines"] == []


def test_pcb_ensure_board_is_idempotent(pcb, store):
    """Simulates the backfill semantics: a design's rows (any created
    before this call) resolve to the SAME default board on repeated calls,
    and the graph/TOC hydration picks it up."""
    pcb.put(id="sensor-node", args=_DESIGN)
    ref = store.get_ref(kind="pcb", id="sensor-node")
    assert ref is not None
    board_id_1 = store.pcb_ensure_board(ref.id)
    board_id_2 = store.pcb_ensure_board(ref.id)
    assert board_id_1 == board_id_2

    graph = store.pcb_graph(ref.id)
    assert graph["board"] is not None
    assert graph["board"]["board_id"] == board_id_1
    assert graph["board"]["name"] == "main"


def test_pcb_ensure_board_already_exists_returns_same_id(pcb, store):
    """Calling ensure twice for a design that already has a board (the
    common get-or-create path) returns the SAME id both times."""
    pcb.put(id="sensor-node", args=_DESIGN)
    ref = store.get_ref(kind="pcb", id="sensor-node")
    assert ref is not None
    first = store.pcb_ensure_board(ref.id)
    second = store.pcb_ensure_board(ref.id)
    assert first == second


def test_pcb_ensure_board_conflict_path_returns_existing(pcb, store, monkeypatch):
    """Simulates the concurrent-insert race pcb_boards_ref_name_key guards
    against: between our SELECT-miss and our INSERT, a concurrent session
    wins and commits the 'main' board first. Our INSERT ... ON CONFLICT
    DO NOTHING must absorb that (not raise UniqueViolation) and the
    get-or-create fallback must resolve to the concurrent winner's row
    (gr — Fix 2 of the pcb-guided-place-route Slice 1 review)."""
    from psycopg.types.json import Jsonb

    from precis.pcb import DEFAULT_STACKUP

    pcb.put(id="race-node", args=_DESIGN)
    ref = store.get_ref(kind="pcb", id="race-node")
    assert ref is not None
    with store.pool.connection() as conn:
        conn.execute("DELETE FROM pcb_boards WHERE ref_id = %s", (ref.id,))
        conn.commit()

    winner: dict[str, int] = {}

    with store.pool.connection() as our_conn:
        real_execute = our_conn.execute
        calls = {"n": 0}

        def spy_execute(query, params=None, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                # our own SELECT (call 1) already came back empty; before
                # our INSERT (this call) runs, a concurrent session wins
                # the race and commits the board first.
                with store.pool.connection() as winner_conn:
                    row = winner_conn.execute(
                        "INSERT INTO pcb_boards (ref_id, name, stackup) "
                        "VALUES (%s, 'main', %s) RETURNING board_id",
                        (ref.id, Jsonb(DEFAULT_STACKUP)),
                    ).fetchone()
                    winner_conn.commit()
                    assert row is not None
                    winner["id"] = int(row[0])
            return real_execute(query, params, **kw)

        monkeypatch.setattr(our_conn, "execute", spy_execute)
        board_id = store._pcb_ensure_board(our_conn, ref.id)

    assert calls["n"] == 3  # SELECT (miss), INSERT ON CONFLICT (absorbed), re-SELECT
    assert board_id == winner["id"]


def test_domain_rejects_non_electrical(pcb):
    with pytest.raises(BadInput, match="electrical nets only"):
        pcb.put(
            id="fluidic-board",
            args={
                "components": [
                    {"refdes": "V1", "label": "valve", "pins": [{"name": "1"}]}
                ],
                "nets": [{"name": "COOLANT_IN", "domain": "fluidic"}],
            },
        )


def test_domain_defaults_electrical_and_accepts_explicit(pcb, store):
    resp = pcb.put(
        id="explicit-electrical",
        args={
            "components": [{"refdes": "U1", "label": "mcu", "pins": [{"name": "1"}]}],
            "nets": [
                {"name": "N1"},
                {"name": "N2", "domain": "electrical"},
            ],
        },
    )
    assert "created" in resp.body
    ref = store.get_ref(kind="pcb", id="explicit-electrical")
    assert ref is not None
    graph = store.pcb_graph(ref.id)
    domains = {n["name"]: n["domain"] for n in graph["nets"]}
    assert domains == {"N1": "electrical", "N2": "electrical"}
    # the column itself, not just the read-path default (gr — Fix 3: the
    # write path used to silently drop `domain`, and the DB DEFAULT was
    # indistinguishable from an explicit 'electrical' at this level).
    with store.pool.connection() as conn:
        rows = dict(
            conn.execute(
                "SELECT name, domain FROM pcb_nets WHERE ref_id = %s", (ref.id,)
            ).fetchall()
        )
    assert rows == {"N1": "electrical", "N2": "electrical"}


def test_domain_round_trips_non_default_value(pcb, store):
    """Proves the read path carries the REAL `domain` column value rather
    than a hardcoded 'electrical' — insert a net with domain='fluidic'
    directly via SQL (the handler rejects it at put(), so this is the only
    way to seed one pre-Slice-2) and confirm both domain-projecting reads
    (:meth:`pcb_graph`, :meth:`pcb_route_status`) hydrate it (gr — Fix 3 of
    the pcb-guided-place-route Slice 1 review)."""
    pcb.put(
        id="fluidic-seed",
        args={
            "components": [{"refdes": "V1", "label": "valve", "pins": [{"name": "1"}]}]
        },
    )
    ref = store.get_ref(kind="pcb", id="fluidic-seed")
    assert ref is not None
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO pcb_nets (ref_id, name, domain) VALUES (%s, %s, %s)",
            (ref.id, "COOLANT_IN", "fluidic"),
        )
        conn.commit()

    graph = store.pcb_graph(ref.id)
    domains = {n["name"]: n["domain"] for n in graph["nets"]}
    assert domains["COOLANT_IN"] == "fluidic"

    status_rows = {r["name"]: r["domain"] for r in store.pcb_route_status(ref.id)}
    assert status_rows["COOLANT_IN"] == "fluidic"


def test_net_classes_upsert_and_toc_visibility(pcb, store):
    resp = pcb.put(
        id="sensor-node",
        args={
            **_DESIGN,
            "net_classes": {
                "i2c": {"clearance_mm": 0.2, "track_width_mm": 0.25},
            },
        },
    )
    assert "+1 net_class(es)" in resp.body
    assert "net classes" in resp.body
    assert "i2c" in resp.body

    toc = pcb.get(id="sensor-node")
    assert "i2c" in toc.body

    # re-put with different rules upserts (does not duplicate the class)
    again = pcb.put(
        id="sensor-node",
        args={"net_classes": {"i2c": {"clearance_mm": 0.3}}},
    )
    assert "+1 net_class(es)" in again.body
    ref = store.get_ref(kind="pcb", id="sensor-node")
    assert ref is not None
    graph = store.pcb_graph(ref.id)
    assert graph["net_classes"] == {"i2c": {"clearance_mm": 0.3}}


def test_put_net_classes_atomic_with_design_write(pcb, store):
    """A blank net_class name errors out of pcb_upsert_net_classes — but the
    design write from pcb_apply in the SAME put() must not have been
    committed either. Before the fix, pcb_apply ran in its own tx (already
    committed) and pcb_upsert_net_classes ran in a second tx that then
    raised BadInput, leaving a design behind despite the error (gr — Fix 1
    of the pcb-guided-place-route Slice 1 review)."""
    with pytest.raises(BadInput):
        pcb.put(
            id="atomic-fail",
            args={**_DESIGN, "net_classes": {"  ": {"clearance_mm": 0.2}}},
        )
    assert store.get_ref(kind="pcb", id="atomic-fail") is None


def test_route_status_view_all_unrouted(pcb):
    pcb.put(id="sensor-node", args=_DESIGN)
    resp = pcb.get(id="sensor-node", view="route-status")
    assert "route status" in resp.body
    assert "unrouted" in resp.body
    # every net in _DESIGN shows up
    assert "I2C_SCL" in resp.body and "GND" in resp.body and "VCC3V3" in resp.body


def test_route_status_view_reflects_seeded_routes(pcb, store):
    """Seeds a pcb_routes row directly via SQL (no route-writing op ships in
    this slice) and confirms the view reads real status, not just the
    all-unrouted default."""
    pcb.put(id="sensor-node", args=_DESIGN)
    ref = store.get_ref(kind="pcb", id="sensor-node")
    assert ref is not None
    board_id = store.pcb_ensure_board(ref.id)
    with store.pool.connection() as conn:
        net_id = conn.execute(
            "SELECT net_id FROM pcb_nets WHERE ref_id = %s AND name = 'I2C_SCL'",
            (ref.id,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO pcb_routes (board_id, net_id, status) VALUES (%s, %s, %s)",
            (board_id, net_id, "sketched"),
        )
        conn.commit()
    resp = pcb.get(id="sensor-node", view="route-status")
    assert "sketched" in resp.body
    assert "1 sketched" in resp.body


def test_pcb_copper_list_excludes_a_retired_net(pcb, store):
    """A copper row on a retired net must not leak into ``view='drc'``'s
    input model (gr — Finding 3: ``pcb_copper_list`` was missing the same
    ``n.retired_at IS NULL`` filter every sibling method in this file
    applies)."""
    pcb.put(id="sensor-node", args=_DESIGN)
    ref = store.get_ref(kind="pcb", id="sensor-node")
    assert ref is not None
    board_id = store.pcb_ensure_board(ref.id)
    net_id = store.pcb_net_ids(ref.id)["I2C_SCL"]
    store.pcb_copper_replace(
        board_id,
        [
            {
                "ctype": "track",
                "layer": "F.Cu",
                "net_id": net_id,
                "route_id": None,
                "geom": {
                    "segments": [
                        {"shape": "line", "start": [0.0, 0.0], "end": [1.0, 0.0]}
                    ],
                    "width_mm": 0.25,
                },
            }
        ],
    )
    assert store.pcb_copper_list(board_id)  # present while the net is live
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE pcb_nets SET retired_at = now() WHERE net_id = %s", (net_id,)
        )
        conn.commit()
    assert store.pcb_copper_list(board_id) == []


def test_pcb_rip_route_ignores_a_retired_net(pcb, store):
    """A retired net's stale ``pcb_routes`` row must not be rippable by
    name — a later live net that reuses that name (rename/merge) could
    otherwise have ITS route ripped by a rip-up call meant for the retired
    one (gr — Finding 3: ``pcb_rip_route`` was missing the same
    ``n.retired_at IS NULL`` filter every sibling method in this file
    applies)."""
    pcb.put(id="sensor-node", args=_DESIGN)
    ref = store.get_ref(kind="pcb", id="sensor-node")
    assert ref is not None
    board_id = store.pcb_ensure_board(ref.id)
    net_id = store.pcb_net_ids(ref.id)["I2C_SCL"]
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO pcb_routes (board_id, net_id, status) VALUES (%s, %s, %s)",
            (board_id, net_id, "realized"),
        )
        conn.execute(
            "UPDATE pcb_nets SET retired_at = now() WHERE net_id = %s", (net_id,)
        )
        conn.commit()
    assert store.pcb_rip_route(ref.id, "I2C_SCL") is False


# ── congestion / planes views (pcb-guided-place-route Slice 10) ─────────


def test_congestion_and_planes_views_are_discoverable():
    assert "congestion" in PcbHandler.spec.views
    assert "planes" in PcbHandler.spec.views


def test_congestion_view_before_any_route_run(pcb):
    pcb.put(id="cong-none", args=_CROSSED)
    resp = pcb.get(id="cong-none", view="congestion")
    assert "no route run yet" in resp.body


def test_congestion_view_reads_last_route_meta(pcb, store):
    from psycopg.types.json import Jsonb

    pcb.put(id="cong-seeded", args=_CROSSED)
    ref = store.get_ref(kind="pcb", id="cong-seeded")
    assert ref is not None
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET meta = meta || %s WHERE ref_id = %s",
            (
                Jsonb(
                    {
                        "last_route": {
                            "realized": 1,
                            "failed": 1,
                            "warnings": ["gap 0.20 mm between A/B needs 0.30 mm"],
                        }
                    }
                ),
                ref.id,
            ),
        )
        conn.commit()
    resp = pcb.get(id="cong-seeded", view="congestion")
    assert "1 realized" in resp.body
    assert "1 failed" in resp.body
    assert "needs 0.30 mm" in resp.body


def _set_last_route(store, slug: str, last_route: dict) -> None:
    from psycopg.types.json import Jsonb

    ref = store.get_ref(kind="pcb", id=slug)
    assert ref is not None
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET meta = meta || %s WHERE ref_id = %s",
            (Jsonb({"last_route": last_route}), ref.id),
        )
        conn.commit()


def test_congestion_view_gives_no_tick_when_nets_failed(pcb, store):
    """ewod-dogfood-6 printed "(no over-capacity gaps ✓)" under 40 failed."""
    pcb.put(id="cong-failed", args=_CROSSED)
    _set_last_route(store, "cong-failed", {"realized": 15, "failed": 40})
    resp = pcb.get(id="cong-failed", view="congestion")
    assert "✓" not in resp.body
    assert "another cause" in resp.body
    _set_last_route(store, "cong-failed", {"realized": 55, "failed": 0})
    assert "✓" in pcb.get(id="cong-failed", view="congestion").body


def test_congestion_view_appends_the_capacity_map(pcb):
    """The capacity map renders under every congestion verdict, including
    no-run-yet — since the grid router's removal it is the CDT portal
    model (docs/backlog/pcb-vector-router.md slice 5)."""
    pcb.put(id="cong-map", args=_CROSSED)
    body = pcb.get(id="cong-map", view="congestion").body
    assert "no route run yet" in body
    assert "# capacity map" in body
    assert "portal" in body


def test_congestion_view_appends_the_portal_map(pcb):
    """Slice 5 of pcb-vector-router: the CDT portal map renders under the
    tile map, one line per signal layer with portal counts."""
    pcb.put(id="cong-portals", args=_CROSSED)
    body = pcb.get(id="cong-portals", view="congestion").body
    assert "# portal map" in body
    assert "unavailable" not in body
    portal_lines = [
        ln for ln in body.splitlines() if ln.startswith("- ") and "portals" in ln
    ]
    assert portal_lines and all("triangles" in ln for ln in portal_lines)


def test_congestion_view_flags_a_digest_whose_nets_were_ripped_since(pcb, store):
    """heater-base-test: every net was ripped after a 66-realized route and
    view='congestion' still reported the 66 with no hint the copper was
    gone."""
    pcb.put(id="cong-ripped", args=_CROSSED)
    ref = store.get_ref(kind="pcb", id="cong-ripped")
    assert ref is not None
    assert store.pcb_pin_topology(ref.id, "N1", "A.1", "B.1", 1)
    _set_last_route(store, "cong-ripped", {"realized": 2, "failed": 0})
    assert "✓" in pcb.get(id="cong-ripped", view="congestion").body

    pcb.put(id="cong-ripped", args={"op": "rip", "net": "N1"})
    body = pcb.get(id="cong-ripped", view="congestion").body
    assert "STALE — 1 net(s) ripped since that run" in body
    assert "stored now: 0 realized, 2 unrouted" in body
    assert "✓" not in body

    # A fresh route run overwrites the digest, clearing the stale mark.
    _set_last_route(store, "cong-ripped", {"realized": 2, "failed": 0})
    assert "STALE" not in pcb.get(id="cong-ripped", view="congestion").body


def test_rip_leaves_meta_alone_when_no_route_ran(pcb, store):
    pcb.put(id="rip-nometa", args=_CROSSED)
    ref = store.get_ref(kind="pcb", id="rip-nometa")
    assert ref is not None
    assert store.pcb_pin_topology(ref.id, "N1", "A.1", "B.1", 1)
    pcb.put(id="rip-nometa", args={"op": "rip", "net": "N1"})
    after = store.get_ref(kind="pcb", id="rip-nometa")
    assert after is not None
    assert "last_route" not in (after.meta or {})


def test_planes_view_empty_then_assigned(pcb, store):
    pcb.put(id="planes-x", args=_CROSSED)
    empty = pcb.get(id="planes-x", view="planes")
    assert "no plane assignments" in empty.body

    pcb.put(id="planes-x", args={"op": "plane_net", "layer": "In1.Cu", "net": "N1"})
    resp = pcb.get(id="planes-x", view="planes")
    assert "In1.Cu" in resp.body
    assert "N1" in resp.body


# ── stackup view (gr486893) ──────────────────────────────────────────


def test_stackup_view_is_discoverable():
    assert "stackup" in PcbHandler.spec.views


def test_stackup_view_default_4_layer(pcb):
    """The board every put() is born on: DEFAULT_STACKUP declares no
    plane_net/fill at all (the 2026-10-23 no-flood-fill ruling), so the
    skip line honestly reports every net routes as traces."""
    pcb.put(id="stackup-4", args=_CROSSED)
    resp = pcb.get(id="stackup-4", view="stackup")
    assert "4 layer(s)" in resp.body
    for layer in ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu"):
        assert layer in resp.body
    assert "router skips: none" in resp.body
    assert "will not pour" not in resp.body
    assert "fill" not in resp.body


def test_stackup_view_preset_board_pours_every_layer(pcb):
    """gr495395: on the hybrid preset every copper layer pours — In1.Cu's
    GND plane and a GND fill on the rest are what the router skips."""
    pcb.put(id="stackup-gnd", args=_DESIGN)
    pcb.put(id="stackup-gnd", args={"op": "stackup", "preset": "4l-two-sided"})
    body = pcb.get(id="stackup-gnd", view="stackup").body
    assert "GND (In1.Cu, authored)" in body
    for layer in ("F.Cu", "In2.Cu", "B.Cu"):
        assert f"GND ({layer}, fill)" in body
    planes = pcb.get(id="stackup-gnd", view="planes").body
    assert "fill" in planes and "In2.Cu" in planes


def test_stackup_view_4_layer_with_planes(pcb):
    """op='stackup' with declared plane_nets mirrors them into pcb_planes,
    so the skip line names exactly the nets the router will not route
    end-to-end — authored source kept."""
    pcb.put(id="stackup-pwr", args=_DESIGN)
    pcb.put(
        id="stackup-pwr",
        args={
            "op": "stackup",
            "layers": [
                {"name": "F.Cu", "role": "signal"},
                {"name": "In1.Cu", "role": "plane", "plane_net": "GND"},
                {"name": "In2.Cu", "role": "plane", "plane_net": "VCC3V3"},
                {"name": "B.Cu", "role": "signal"},
            ],
        },
    )
    resp = pcb.get(id="stackup-pwr", view="stackup")
    assert "4 layer(s)" in resp.body
    assert "GND (In1.Cu, authored)" in resp.body
    assert "VCC3V3 (In2.Cu, authored)" in resp.body
    assert "I2C_SCL" not in resp.body


def test_stackup_view_2_layer(pcb):
    pcb.put(id="stackup-2", args=_CROSSED)
    pcb.put(
        id="stackup-2",
        args={
            "op": "stackup",
            "layers": [
                {"name": "F.Cu", "role": "signal"},
                {"name": "B.Cu", "role": "signal"},
            ],
        },
    )
    resp = pcb.get(id="stackup-2", view="stackup")
    assert "2 layer(s)" in resp.body
    assert "F.Cu" in resp.body and "B.Cu" in resp.body
    assert "In1.Cu" not in resp.body
    assert "router skips: none" in resp.body


def test_stackup_view_routable_plane_reads_mixed(pcb):
    """A plane layer with routable: true carries traces AND a pour —
    role alone can't say that, so the view renders 'mixed' (gr486893's
    'whether the inner planes are routable' question)."""
    pcb.put(id="stackup-mixed", args=_DESIGN)
    pcb.put(
        id="stackup-mixed",
        args={
            "op": "stackup",
            "layers": [
                {"name": "F.Cu", "role": "signal"},
                {
                    "name": "In1.Cu",
                    "role": "plane",
                    "plane_net": "GND",
                    "routable": True,
                },
                {"name": "In2.Cu", "role": "signal"},
                {"name": "B.Cu", "role": "signal"},
            ],
        },
    )
    body = pcb.get(id="stackup-mixed", view="stackup").body
    assert "mixed" in body
    in1 = next(line for line in body.splitlines() if "In1.Cu" in line)
    assert "yes" in in1


_POUR_DESIGN: dict[str, Any] = {
    "components": [
        {
            "refdes": "U1",
            "label": "MCU",
            "x": 10.0,
            "y": 10.0,
            "pins": [{"name": "A"}, {"name": "B"}, {"name": "C"}, {"name": "D"}],
        },
    ],
    "nets": [
        {"name": "GND"},
        {"name": "3V3"},
        {"name": "PV+"},
        {"name": "12V_POWER"},
    ],
    "connections": [
        {"net": "GND", "refdes": "U1", "pin": "A"},
        {"net": "3V3", "refdes": "U1", "pin": "B"},
        {"net": "PV+", "refdes": "U1", "pin": "C"},
        {"net": "12V_POWER", "refdes": "U1", "pin": "D"},
    ],
}


def test_stackup_view_shows_the_taz15_outer_pours(pcb):
    """r37 review — the taz15 shape gr486958 produces: B.Cu carries GND
    and F.Cu carries 3V3 as pour-carried nets on still-signal layers
    (pour_nets + authored pcb_planes rows), In1/In2 are planes. Every
    fill-carried net must show on its own row and in the skip line —
    `pour_nets` is a known stackup key, so `extra` columns never surface
    it."""
    pcb.put(id="stackup-taz", args=_POUR_DESIGN)
    pcb.put(
        id="stackup-taz",
        args={
            "op": "stackup",
            "layers": [
                {"name": "F.Cu", "role": "signal", "pour_nets": ["3V3"]},
                {"name": "In1.Cu", "role": "plane", "plane_net": "PV+"},
                {"name": "In2.Cu", "role": "plane", "plane_net": "12V_POWER"},
                {"name": "B.Cu", "role": "signal", "pour_nets": ["GND"]},
            ],
        },
    )
    body = pcb.get(id="stackup-taz", view="stackup").body
    f_cu = next(line for line in body.splitlines() if "F.Cu" in line)
    b_cu = next(line for line in body.splitlines() if "B.Cu" in line)
    assert "3V3" in f_cu and "GND" in b_cu
    # and the rows they became are what the router skips
    assert "3V3 (F.Cu, authored)" in body
    assert "GND (B.Cu, authored)" in body
    assert "PV+ (In1.Cu, authored)" in body
    assert "12V_POWER (In2.Cu, authored)" in body
    # assigned pour nets need no "still routes" note
    assert "pour_nets" not in body.splitlines()[-1]


def test_stackup_view_shows_a_multi_pour_layer(pcb):
    """Several pour nets on one layer are recorded but assigned to none —
    the view shows them in `pours` and says plainly the router still
    routes them, instead of the plane column reading '—' and the fill
    disappearing."""
    pcb.put(id="stackup-mp", args=_POUR_DESIGN)
    pcb.put(
        id="stackup-mp",
        args={
            "op": "stackup",
            "layers": [
                {"name": "F.Cu", "role": "signal"},
                {"name": "In1.Cu", "role": "plane", "plane_net": "PV+"},
                {"name": "In2.Cu", "role": "signal"},
                {"name": "B.Cu", "role": "signal", "pour_nets": ["GND", "3V3"]},
            ],
        },
    )
    body = pcb.get(id="stackup-mp", view="stackup").body
    b_cu = next(line for line in body.splitlines() if "B.Cu" in line)
    assert "GND,3V3" in b_cu
    # recorded but unassigned — NOT in the skip line...
    assert "GND (B.Cu" not in body and "3V3 (B.Cu" not in body
    # ...but named so the record is not silent
    assert "B.Cu pour_nets=GND,3V3" in body
    assert "router still routes" in body


def test_stackup_view_no_board_says_so(pcb, store):
    """A design with no pcb_boards row (pre-0138 import, or a board row
    gone) must say so, not 500 — the gripe's original dead end."""
    pcb.put(id="stackup-none", args=_CROSSED)
    ref = store.get_ref(kind="pcb", id="stackup-none")
    assert ref is not None
    with store.pool.connection() as conn:
        conn.execute("DELETE FROM pcb_boards WHERE ref_id = %s", (ref.id,))
        conn.commit()
    resp = pcb.get(id="stackup-none", view="stackup")
    assert "no stackup stored" in resp.body


# ── svg view (pcb-svg-render) ────────────────────────────────────────


def test_svg_view_is_discoverable():
    assert "svg" in PcbHandler.spec.views


def test_svg_view_sketch_level_with_no_parts_yet(pcb):
    # Every put() makes a default board, so "no board yet" isn't reachable
    # here — this exercises the emptier "no parts to sketch" guard.
    pcb.put(id="empty-sketch", args={"components": [], "nets": []})
    resp = pcb.get(id="empty-sketch", view="svg", args={"level": "sketch"})
    assert "nothing to sketch" in resp.body


def test_svg_view_board_level_renders_outline_only_before_any_route(pcb):
    pcb.put(id="x", args=_CROSSED)
    resp = pcb.get(id="x", view="svg")
    assert resp.body.strip().startswith("<?xml")
    assert "<svg" in resp.body and "</svg>" in resp.body
    assert "viewBox" in resp.body
    # no op='route' has run yet -> pcb_copper is empty, board render is
    # outline + scale bar only, never an error.
    assert 'class="scale-bar"' in resp.body


def test_svg_view_sketch_level_renders_placed_components(pcb):
    pcb.put(id="x2", args=_CROSSED)
    resp = pcb.get(id="x2", view="svg", args={"level": "sketch"})
    assert "<svg" in resp.body
    assert "A" in resp.body and "B" in resp.body  # refdes labels


def test_svg_view_layers_and_include_args_accepted(pcb):
    pcb.put(id="x3", args=_CROSSED)
    resp = pcb.get(
        id="x3",
        view="svg",
        args={"layers": ["F.Cu"], "include": ["outline"]},
    )
    assert "<svg" in resp.body


def test_svg_view_bad_level_is_bad_input(pcb):
    pcb.put(id="x4", args=_CROSSED)
    with pytest.raises(BadInput):
        pcb.get(id="x4", view="svg", args={"level": "nonsense"})


# ── fiducials span the whole stack (all copper layers + both mask films) ──


def test_gerber_bundle_fiducial_flashes_span_inner_and_bottom_copper(pcb, tmp_path):
    """A fiducial is a fab-wide registration mark: on the DEFAULT_STACKUP
    4-layer board (F.Cu/In1.Cu/In2.Cu/B.Cu) the gerber bundle must carry a
    copper flash for it on EVERY layer, not just F.Cu -- an inner layer
    (In1.Cu) and B.Cu each get a ``D03`` flash the same way F.Cu always
    did, or a fab has nothing to register those films against."""
    design: dict[str, Any] = {
        "components": [],
        "nets": [],
        "connections": [],
        "features": [
            {
                "ftype": "outline",
                "geom": {"path": [[0, 0], [60, 0], [60, 40], [0, 40]]},
            },
        ],
    }
    pcb.put(id="fidspan", args=design)
    resp = pcb.get(id="fidspan", view="gerber", args={"dir": str(tmp_path)})
    assert "exported fidspan" in resp.body
    with zipfile.ZipFile(tmp_path / "fidspan-fab.zip") as zf:
        in1_cu = zf.read("fidspan-In1_Cu.gbr").decode("utf-8")
        b_cu = zf.read("fidspan-B_Cu.gbr").decode("utf-8")
    assert "D03*" in in1_cu  # a fiducial flash on an INNER copper layer
    assert "D03*" in b_cu  # ... and on the bottom copper layer


def test_gerber_bundle_b_mask_gains_the_fiducial_opening(pcb, tmp_path):
    """The bottom soldermask film must open over each fiducial too --
    ``soldermask_gerber`` derives a film's openings from ``model["pads"]``
    entries on that side's OUTER copper layer, so a B.Cu fiducial pad
    (the test above) is what makes this true, the same existing mechanism
    the top film has always used, never a second one invented for the
    bottom side."""
    design: dict[str, Any] = {
        "components": [],
        "nets": [],
        "connections": [],
        "features": [
            {
                "ftype": "outline",
                "geom": {"path": [[0, 0], [60, 0], [60, 40], [0, 40]]},
            },
        ],
    }
    pcb.put(id="fidmask", args=design)
    pcb.get(id="fidmask", view="gerber", args={"dir": str(tmp_path)})
    with zipfile.ZipFile(tmp_path / "fidmask-fab.zip") as zf:
        f_mask = zf.read("fidmask-F_Mask.gbr").decode("utf-8")
        b_mask = zf.read("fidmask-B_Mask.gbr").decode("utf-8")
    assert "D03*" in f_mask  # unchanged: the top opening always existed
    assert "D03*" in b_mask  # new: the bottom opening this task adds


# ── authored meta.process errors reach the caller as BadInput ────────────
# ``pcb_session.stackup_capability`` deliberately propagates the ValueError
# for a declared-but-wrong process (an authored fact to fix, not an absent
# figure); the handler boundary owes the caller BadInput with the valid
# process names — not a raw ValueError out of the export/preview paths.

_BAD_PROCESS = ["flex-9layer", "flex-2layer-18um"]  # typo'd / 2L-on-4L-board


def _put_board_with_process(pcb, store, slug: str, process: str) -> None:
    pcb.put(
        id=slug,
        args={
            "components": [],
            "nets": [],
            "connections": [],
            "features": [
                {
                    "ftype": "outline",
                    "geom": {"path": [[0, 0], [60, 0], [60, 40], [0, 40]]},
                },
            ],
        },
    )
    ref = store.get_ref(kind="pcb", id=slug)
    store.pcb_merge_board_meta(ref.id, {"process": process})


@pytest.mark.parametrize("process", _BAD_PROCESS)
def test_gerber_export_bad_meta_process_is_bad_input(pcb, store, tmp_path, process):
    """``view='gerber'``'s ``_fab_model`` reads the declared process — a
    mistyped or layer-count-contradicting ``meta.process`` must refuse
    with BadInput naming the valid processes (gr520549 follow-up)."""
    _put_board_with_process(pcb, store, f"badproc-ger-{process}", process)
    with pytest.raises(BadInput, match="process"):
        pcb.get(id=f"badproc-ger-{process}", view="gerber", args={"dir": str(tmp_path)})


@pytest.mark.parametrize("process", _BAD_PROCESS)
def test_fab_svg_preview_bad_meta_process_is_bad_input(pcb, store, process):
    """``view='svg' level='fab'``'s ``_fab_svg_model`` is the same read on
    the preview path — same BadInput contract (gr520549 follow-up)."""
    _put_board_with_process(pcb, store, f"badproc-svg-{process}", process)
    with pytest.raises(BadInput, match="process"):
        pcb.get(id=f"badproc-svg-{process}", view="svg", args={"level": "fab"})


# ── `_polarized_refdes` -- the polarity determination behind the R/C/L/FB
# pin-1 policy (precis.pcb.silk's own "Not every part needs one"). The IR
# `build_silk` works from has refdes but no labels, so this has to happen
# here, off the raw design's `instances` list.
def test_polarized_refdes_infers_from_an_electrolytic_label(pcb):
    """The live case: a label carrying "ELEC" (the nano fixture's C1,
    ``"CAP-ELEC-16V-100uF-THT"``) is inferred polarized with no explicit
    flag at all."""
    design = {"instances": [{"refdes": "C1", "label": "CAP-ELEC-16V-100uF-THT"}]}
    assert pcb._polarized_refdes(design) == frozenset({"C1"})


def test_polarized_refdes_a_generic_passive_label_is_not_polarized(pcb):
    """A plain 0603 cap label carries no ELEC/TANT/POL abbreviation --
    not polarized, so its pin-1 mark is subject to the R/C/L/FB policy."""
    design = {"instances": [{"refdes": "C2", "label": "CAP-0603-100nF"}]}
    assert pcb._polarized_refdes(design) == frozenset()


def test_polarized_refdes_honors_an_explicit_flag_even_with_no_matching_label(pcb):
    """``"polarized": true`` on the instance is authoritative on its own,
    independent of what the label says."""
    design = {
        "instances": [
            {"refdes": "L3", "label": "INDUCTOR-SHIELDED-4.7uH", "polarized": True}
        ]
    }
    assert pcb._polarized_refdes(design) == frozenset({"L3"})


def test_polarized_refdes_matches_tant_and_pol_case_insensitively(pcb):
    design = {
        "instances": [
            {"refdes": "C9", "label": "cap-tant-10v-22uf"},
            {"refdes": "C10", "label": "CAP-POL-radial"},
            {"refdes": "R7", "label": "RES-0402"},
        ]
    }
    assert pcb._polarized_refdes(design) == frozenset({"C9", "C10"})


# ── op='move' of a generator member: the group moves rigidly ─────────────
# Reto's ruling 2026-10-02 (docs/backlog/pcb-always-valid-board-invariant.md,
# "Reto's rulings" item 1): a part's own footprint copper always moves with
# it; routed copper on a moved pad is ripped, never kept dangling.


def _gen_board(pcb, slug, *, p1_from_via=None):
    """ARR1 (6x6 + 4 bottom sinks, at the origin: the generator emits its
    fixed copper in the array-local frame, so only x=y=0 is self-consistent)
    plus two plain parts P1/P2 on their own net NX, authored in a second put
    so P1 can be placed relative to the array's own first via
    (``p1_from_via`` = an offset from it; default: far away)."""
    pcb.put(
        id=slug,
        args={
            "generators": [
                {
                    "name": "ARR1",
                    "generator": "ewod_pad_array",
                    "params": {
                        "grid": [6, 6],
                        "sink_grid": {
                            "part": "C639448",
                            "channels_per_sink": 8,
                            "channel_pins": [f"OUT{i}" for i in range(16)],
                            "top_plate_pin": "CPLT",
                            "power": {"VDD": "VCC_HV", "GND": "GND"},
                        },
                    },
                }
            ]
        },
    )
    ref = pcb.store.get_ref(kind="pcb", id=slug)
    assert ref is not None
    board_id = int(pcb.store.pcb_graph(ref.id)["board"]["board_id"])
    p1_xy = (300.0, 300.0)
    pcb.put(
        id=slug,
        args={
            "footprints": [
                {
                    "name": "padp",
                    "pads": [
                        {
                            "pin": "1",
                            "shape": "rect",
                            "x": 0.0,
                            "y": 0.0,
                            "w": 1.0,
                            "h": 1.0,
                        }
                    ],
                }
            ],
            "components": [
                {
                    "refdes": "P1",
                    "label": "p",
                    "footprint": "padp",
                    "x": p1_xy[0],
                    "y": p1_xy[1],
                    "pins": [{"name": "1"}],
                },
                {
                    "refdes": "P2",
                    "label": "p",
                    "footprint": "padp",
                    "x": 320.0,
                    "y": 300.0,
                    "pins": [{"name": "1"}],
                },
            ],
            "nets": [{"name": "NX", "class": "signal"}],
            "connections": [
                {"net": "NX", "refdes": "P1", "pin": "1"},
                {"net": "NX", "refdes": "P2", "pin": "1"},
            ],
        },
    )
    if p1_from_via is not None:
        # put refuses to create a violation, so the standing one is planted
        # straight in the store.
        via = next(
            r for r in pcb.store.pcb_fixed_copper_list(board_id) if r["ctype"] == "via"
        )
        pcb.store.pcb_set_pose(
            ref.id,
            {"P1": (via["x"] + p1_from_via[0], via["y"] + p1_from_via[1], 0.0)},
        )
    return ref, board_id


def _poses(store, ref_id):
    with store.pool.connection() as conn:
        return {
            r[0]: (r[1], r[2], r[3])
            for r in conn.execute(
                "SELECT refdes, x, y, rot FROM pcb_instances "
                "WHERE ref_id = %s AND retired_at IS NULL",
                (ref_id,),
            ).fetchall()
        }


def _fixed_snapshot(store, board_id):
    """Every active fixed-copper row as (kind, net, flat rounded coords),
    sorted — order-free, so an UPDATE that reshuffles the heap is fine."""
    out = []
    for r in store.pcb_fixed_copper_list(board_id):
        if r["ctype"] == "via":
            coords = (round(r["x"], 4), round(r["y"], 4))
        else:
            coords = tuple(
                round(v, 4)
                for s in r["segments"]
                for p in (s["start"], s["end"])
                for v in p
            )
        out.append((r["ctype"], r["net"], coords))
    return sorted(out, key=repr)


def _shifted(rows, dx, dy):
    out = []
    for kind, net, coords in rows:
        out.append(
            (
                kind,
                net,
                tuple(
                    round(v + (dx if i % 2 == 0 else dy), 4)
                    for i, v in enumerate(coords)
                ),
            )
        )
    return sorted(out, key=repr)


def test_op_move_generator_member_carries_the_whole_group_and_its_copper(pcb, store):
    ref, board_id = _gen_board(pcb, "mv-grp")
    poses0 = _poses(store, ref.id)
    fixed0 = _fixed_snapshot(store, board_id)
    assert any(k == "via" for k, _, _ in fixed0)  # the control is not vacuous
    assert any(k == "track" for k, _, _ in fixed0)
    sinks = [r for r in poses0 if r.startswith("ARR1_SINK_")]
    assert len(sinks) == 4

    resp = pcb.put(
        id="mv-grp", args={"op": "move", "refdes": "ARR1", "x": 20.0, "y": 15.0}
    )

    for name in ["ARR1", *sinks]:
        assert name in resp.body  # the response names every member that moved
    poses1 = _poses(store, ref.id)
    for name in ["ARR1", *sinks]:
        x0, y0, _ = poses0[name]
        x1, y1, _ = poses1[name]
        assert (x1 - x0, y1 - y0) == pytest.approx((20.0, 15.0), abs=1e-9)
    assert poses1["P1"] == poses0["P1"] and poses1["P2"] == poses0["P2"]
    assert _fixed_snapshot(store, board_id) == _shifted(fixed0, 20.0, 15.0)


def test_op_move_generator_member_rotation_turns_copper_about_the_moved_origin(
    pcb, store
):
    ref, board_id = _gen_board(pcb, "mv-rot")
    vias0 = {
        r["net"]: (r["x"], r["y"])
        for r in store.pcb_fixed_copper_list(board_id)
        if r["ctype"] == "via"
    }
    pcb.put(id="mv-rot", args={"op": "move", "refdes": "ARR1", "rot": 90.0})
    vias1 = {
        r["net"]: (r["x"], r["y"])
        for r in store.pcb_fixed_copper_list(board_id)
        if r["ctype"] == "via"
    }
    assert vias1.keys() == vias0.keys() and vias0
    # Board rot is clockwise: 90 deg takes the offset (dx, dy) to (dy, -dx).
    for net, (x0, y0) in vias0.items():
        dx, dy = x0, y0
        assert vias1[net] == pytest.approx((dy, -dx), abs=1e-6)
    poses = _poses(store, ref.id)
    assert poses["ARR1"][2] == 90.0
    assert all(poses[f"ARR1_SINK_{i}"][2] == 90.0 for i in range(4))


def test_op_move_a_sink_moves_the_array_it_belongs_to(pcb, store):
    ref, _board_id = _gen_board(pcb, "mv-sink")
    before = _poses(store, ref.id)
    pcb.put(
        id="mv-sink",
        args={
            "op": "move",
            "refdes": "ARR1_SINK_0",
            "x": before["ARR1_SINK_0"][0] + 10.0,
            "y": before["ARR1_SINK_0"][1],
        },
    )
    after = _poses(store, ref.id)
    assert after["ARR1"][0] == pytest.approx(before["ARR1"][0] + 10.0)
    assert after["ARR1"][1] == pytest.approx(before["ARR1"][1])


def test_op_move_a_non_generator_part_leaves_fixed_copper_untouched(pcb, store):
    """Negative control: P2 has no generator, so only P2 moves."""
    ref, board_id = _gen_board(pcb, "mv-plain")
    poses0 = _poses(store, ref.id)
    fixed0 = _fixed_snapshot(store, board_id)
    resp = pcb.put(
        id="mv-plain", args={"op": "move", "refdes": "P2", "x": 330.0, "y": 310.0}
    )
    assert "moved" in resp.body and "generator group" not in resp.body
    poses1 = _poses(store, ref.id)
    assert poses1["P2"][:2] == (330.0, 310.0)
    assert {k: v for k, v in poses1.items() if k != "P2"} == {
        k: v for k, v in poses0.items() if k != "P2"
    }
    assert _fixed_snapshot(store, board_id) == fixed0


def test_op_move_group_whose_via_lands_on_another_parts_pad_is_refused(pcb, store):
    # P1's land sits exactly where a carried via will be after a +30 mm move.
    ref, board_id = _gen_board(pcb, "mv-bad", p1_from_via=(30.0, 0.0))
    poses0 = _poses(store, ref.id)
    fixed0 = _fixed_snapshot(store, board_id)
    with pytest.raises(BadInput, match=r"clearance: via\[.*pad\[P1/1"):
        pcb.put(
            id="mv-bad",
            args={"op": "move", "refdes": "ARR1", "x": 30.0, "y": 0.0},
        )
    assert _poses(store, ref.id) == poses0
    assert _fixed_snapshot(store, board_id) == fixed0


def test_op_move_rips_the_nets_on_a_moved_pad_and_keeps_routed_copper_elsewhere(
    pcb, store
):
    ref, board_id = _gen_board(pcb, "mv-rip")
    nets = store.pcb_net_ids(ref.id)
    arr_net = next(
        r["net"] for r in store.pcb_fixed_copper_list(board_id) if r["ctype"] == "via"
    )
    store.pcb_routes_write(
        ref.id,
        board_id,
        {arr_net: {"status": "realized"}, "NX": {"status": "realized"}},
    )
    track = {
        "segments": [{"shape": "line", "start": [400.0, 400.0], "end": [405.0, 400.0]}],
        "width_mm": 0.2,
    }
    store.pcb_copper_replace(
        board_id,
        [
            {"ctype": "track", "layer": "B.Cu", "net_id": nets[arr_net], "geom": track},
            {"ctype": "track", "layer": "B.Cu", "net_id": nets["NX"], "geom": track},
        ],
    )
    assert store.pcb_nets_with_router_copper(board_id) == {arr_net, "NX"}

    resp = pcb.put(
        id="mv-rip", args={"op": "move", "refdes": "ARR1", "x": 20.0, "y": 15.0}
    )

    assert f"ripped 1 net(s): {arr_net}" in resp.body
    assert "re-route via op='place', placer='topo', route=True" in resp.body
    assert store.pcb_nets_with_router_copper(board_id) == {"NX"}
    status = {r["name"]: r["status"] for r in store.pcb_route_status(ref.id)}
    assert status[arr_net] == "unrouted"
    assert status["NX"] == "realized"


def test_op_move_rips_a_router_net_whose_copper_the_moved_group_lands_on(pcb, store):
    """Not on a moved pad, but a carried via now sits on its track: it
    yields (ripped) instead of leaving a short on the board."""
    ref, board_id = _gen_board(pcb, "mv-rip2")
    nets = store.pcb_net_ids(ref.id)
    via = next(r for r in store.pcb_fixed_copper_list(board_id) if r["ctype"] == "via")
    vx, vy = via["x"] + 20.0, via["y"] + 15.0  # where that via lands
    store.pcb_routes_write(ref.id, board_id, {"NX": {"status": "realized"}})
    store.pcb_copper_replace(
        board_id,
        [
            {
                "ctype": "track",
                "layer": "B.Cu",
                "net_id": nets["NX"],
                "geom": {
                    "segments": [
                        {
                            "shape": "line",
                            "start": [vx - 2.0, vy],
                            "end": [vx + 2.0, vy],
                        }
                    ],
                    "width_mm": 0.2,
                },
            }
        ],
    )
    resp = pcb.put(
        id="mv-rip2", args={"op": "move", "refdes": "ARR1", "x": 20.0, "y": 15.0}
    )
    assert "ripped 1 net(s): NX (collides with the moved group" in resp.body
    assert store.pcb_nets_with_router_copper(board_id) == set()


# ── group move: the delta rule keys findings by object identity ──────────


def _vias(store, board_id):
    return [r for r in store.pcb_fixed_copper_list(board_id) if r["ctype"] == "via"]


def _via_geom(via):
    skip = ("ctype", "layer", "net", "fixed", "generator_name", "envelope", "fixed_id")
    return {k: v for k, v in via.items() if k not in skip}


def _plant_via_on(store, ref, board_id, via, net):
    """A second ARR1-owned via of ``net`` exactly on ``via`` — a standing
    violation between two members of the generator group."""
    geom = _via_geom(via)
    store.pcb_fixed_copper_put(
        ref.id,
        board_id,
        "ARR1",
        "ewod_pad_array",
        "t",
        [{"ctype": "via", "layer": via["layer"], "net": net, "geom": geom}],
    )


def test_op_move_group_with_an_internal_standing_violation_moves_and_reports_it(
    pcb, store
):
    ref, board_id = _gen_board(pcb, "mv-int")
    vias = _vias(store, board_id)
    other_net = next(v["net"] for v in vias if v["net"] != vias[0]["net"])
    _plant_via_on(store, ref, board_id, vias[0], other_net)
    poses0 = _poses(store, ref.id)

    resp = pcb.put(
        id="mv-int", args={"op": "move", "refdes": "ARR1", "x": 20.0, "y": 15.0}
    )

    assert _poses(store, ref.id)["ARR1"][:2] == (20.0, 15.0) != poses0["ARR1"][:2]
    assert "board still has" in resp.body
    assert "pre-existing DRC error(s) the move did not add" in resp.body
    assert "clearance: via[" in resp.body


def test_op_move_group_creating_a_second_collision_of_the_same_rule_is_refused(
    pcb, store
):
    """P1's land sits on via V1 (standing). The move takes V1 off it but
    lands a DIFFERENT via on it: same rule, same part, a new pair."""
    ref, board_id = _gen_board(pcb, "mv-rep", p1_from_via=(0.0, 0.0))
    vias = _vias(store, board_id)
    v1 = vias[0]
    v2 = next(v for v in vias if (v["x"], v["y"]) != (v1["x"], v1["y"]))
    poses0 = _poses(store, ref.id)
    with pytest.raises(BadInput, match=r"pad\[P1/1"):
        pcb.put(
            id="mv-rep",
            args={
                "op": "move",
                "refdes": "ARR1",
                "x": v1["x"] - v2["x"],
                "y": v1["y"] - v2["y"],
            },
        )
    assert _poses(store, ref.id) == poses0


def test_op_move_group_deepening_a_standing_overlap_is_refused_shallower_passes(
    pcb, store
):
    """A group via planted 0.6 mm left of P1's centre, far from every
    courtyard, so only the carried-copper rule is in play."""
    ref, board_id = _gen_board(pcb, "mv-deep")
    via = _vias(store, board_id)[0]
    store.pcb_fixed_copper_put(
        ref.id,
        board_id,
        "ARR1",
        "ewod_pad_array",
        "t",
        [
            {
                "ctype": "via",
                "layer": via["layer"],
                "net": via["net"],
                "geom": {**_via_geom(via), "x": 299.4, "y": 300.0},
            }
        ],
    )
    poses0 = _poses(store, ref.id)
    # Closer by 0.2 mm: same via/pad pair, more negative margin.
    with pytest.raises(BadInput, match=r"worse: .* before the move"):
        pcb.put(id="mv-deep", args={"op": "move", "refdes": "ARR1", "x": 0.2, "y": 0.0})
    assert _poses(store, ref.id) == poses0
    # Same pose: equal margin passes, and the standing error is reported.
    resp = pcb.put(
        id="mv-deep", args={"op": "move", "refdes": "ARR1", "x": 0.0, "y": 0.0}
    )
    assert "pre-existing DRC error(s)" in resp.body
    # Away by 0.2 mm: shallower passes.
    pcb.put(id="mv-deep", args={"op": "move", "refdes": "ARR1", "x": -0.2, "y": 0.0})
    assert _poses(store, ref.id)["ARR1"][:2] == (-0.2, 0.0)


def test_route_status_headers_split_dangling_from_routed(pcb, store):
    """A dangling net is stored 'realized' (so route_complete is never
    wedged) but both summaries -- the route-status view header and the
    board's default `## route status:` line -- count it as dangling, not
    routed, and say 'routed' for the stored 'realized'."""
    from precis.pcb import DANGLING_NET_NOTE

    pcb.put(id="sensor-node", args=_DESIGN)
    ref = store.get_ref(kind="pcb", id="sensor-node")
    assert ref is not None
    board_id = store.pcb_ensure_board(ref.id)
    store.pcb_routes_write(
        ref.id,
        board_id,
        {
            "VCC3V3": {"status": "realized"},
            "GND": {"status": "failed"},
            "I2C_SCL": {"status": "realized", "note": DANGLING_NET_NOTE},
        },
    )
    want = (
        "3 net(s): 1 routed, 1 failed, 1 dangling (fewer than 2 pins, nothing to route)"
    )
    status_view = pcb.get(id="sensor-node", view="route-status").body
    assert f"# route status — {want}" in status_view
    # the per-net table keeps the stored status column
    assert "realized (dangling net" in status_view
    board_view = pcb.get(id="sensor-node").body
    assert f"## route status: {want}" in board_view


# ── always-valid board: batch put and class_rules are judged ─────────────
_PADP = {
    "name": "padp",
    "pads": [
        {"pin": "1", "shape": "rect", "x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0},
    ],
}


def _judge_board(pcb, store, slug, *, p2_x=10.0, routed=False):
    """P1 (net A) at the origin and P2 (net B) at ``(p2_x, 0)``, both 1 mm
    pads of an authored footprint, both nets in class ``sig``. ``routed``
    stores a realized router track of net A 0.4 mm clear of P2's pad."""
    pcb.put(
        id=slug,
        args={
            "footprints": [_PADP],
            "components": [
                {
                    "refdes": "P1",
                    "label": "p",
                    "footprint": "padp",
                    "x": 0.0,
                    "y": 0.0,
                    "pins": [{"name": "1"}],
                },
                {
                    "refdes": "P2",
                    "label": "p",
                    "footprint": "padp",
                    "x": p2_x,
                    "y": 0.0,
                    "pins": [{"name": "1"}],
                },
            ],
            "nets": [{"name": "A", "class": "sig"}, {"name": "B", "class": "sig"}],
            "connections": [
                {"net": "A", "refdes": "P1", "pin": "1"},
                {"net": "B", "refdes": "P2", "pin": "1"},
            ],
        },
    )
    ref = store.get_ref(kind="pcb", id=slug)
    assert ref is not None
    board_id = int(store.pcb_graph(ref.id)["board"]["board_id"])
    if routed:
        nets = store.pcb_net_ids(ref.id)
        store.pcb_routes_write(ref.id, board_id, {"A": {"status": "realized"}})
        x = p2_x + 0.5 + 0.4 + 0.1  # pad edge + 0.4 mm gap + half the width
        store.pcb_copper_replace(
            board_id,
            [
                {
                    "ctype": "track",
                    "layer": "F.Cu",
                    "net_id": nets["A"],
                    "geom": {
                        "segments": [
                            {"shape": "line", "start": [x, -3.0], "end": [x, 3.0]}
                        ],
                        "width_mm": 0.2,
                    },
                }
            ],
        )
    return ref, board_id


def _class_rules(pcb, slug, **rules):
    return pcb.put(
        id=slug, args={"op": "class_rules", "name": "sig", "rules": dict(rules)}
    )


def _stored_rules(store, ref_id):
    return store.pcb_graph(ref_id)["net_classes"]


def test_class_rules_tightening_rips_the_router_net_it_violates(pcb, store):
    ref, board_id = _judge_board(pcb, store, "jr-rip", routed=True)
    assert store.pcb_nets_with_router_copper(board_id) == {"A"}
    resp = _class_rules(pcb, "jr-rip", clearance_mm=0.8)
    assert "A ripped: clearance after this change" in resp.body
    assert store.pcb_nets_with_router_copper(board_id) == set()
    status = {r["name"]: r["status"] for r in store.pcb_route_status(ref.id)}
    assert status["A"] != "realized"
    assert _stored_rules(store, ref.id)["sig"] == {"clearance_mm": 0.8}


def test_class_rules_tightening_between_two_pads_is_a_margin_not_a_refusal(pcb, store):
    """Pads never yield, but a net class only sets the HOUSE margin: a pad
    pair short of it is a warning (the fab floor is the error), so tightening
    a class over two pads is not refused, but the new shortfall is listed."""
    ref, _ = _judge_board(pcb, store, "jr-pads", p2_x=2.0)
    resp = _class_rules(pcb, "jr-pads", clearance_mm=2.0)
    assert "now visible (class requirement, not refused): clearance" in resp.body
    assert "ripped" not in resp.body
    assert _stored_rules(store, ref.id)["sig"] == {"clearance_mm": 2.0}


def test_batch_put_hole_under_a_placed_part_is_refused(pcb, store):
    ref, _ = _judge_board(pcb, store, "jr-hole")
    with pytest.raises(BadInput, match="courtyard_hole") as exc:
        pcb.put(
            id="jr-hole",
            args={
                "features": [
                    {
                        "ftype": "mounting_hole",
                        "x": 0.0,
                        "y": 0.0,
                        "geom": {"diameter": 3.2},
                    }
                ]
            },
        )
    assert "Nothing was changed" in (exc.value.next or "")
    assert '"op": "place"' in (exc.value.next or "")
    assert store.pcb_features_list(ref.id) == []


_SNS_COMB = {
    "name": "sns-comb",
    # Two teeth sharing an edge — the union is one 1.0 x 1.6 mm body.
    "pads": [
        {"pin": "1", "shape": "rect", "x": 0.0, "y": -0.4, "w": 1.0, "h": 0.8},
        {"pin": "2", "shape": "rect", "x": 0.0, "y": 0.4, "w": 1.0, "h": 0.8},
    ],
}
#: Hole at (10, 0), drill 3.2 mm -> keep-out radius 1.6 + 0.4 = 2.0 mm,
#: circumscribed ~2.04 mm. At x=12.7 the comb's BODY (a 1.0 mm-wide pad
#: union, near edge at 12.2) sits ~0.16 mm clear of it while the
#: 0.4 mm-margined courtyard (near edge 11.8) bites it — the
#: taz-leaf-g geometry (gr537717).
_SNS_HOLE = {"ftype": "mounting_hole", "x": 10.0, "y": 0.0, "geom": {"diameter": 3.2}}


def _sns_board_args(x: float) -> dict[str, Any]:
    return {
        "footprints": [_SNS_COMB],
        "components": [
            {
                "refdes": "SNS1",
                "label": "comb",
                "footprint": "sns-comb",
                "x": x,
                "y": 0.0,
                "pins": [{"name": "1"}, {"name": "2"}],
            }
        ],
        "features": [dict(_SNS_HOLE)],
        "nets": [],
        "connections": [],
    }


def test_create_and_move_judge_the_hole_rule_on_the_body(pcb, store):
    """gr537717: the keep-out polygon already carries the hole's single
    margin claim, so the part is measured by its zero-clearance BODY —
    the 0.4 mm courtyard margin must not stack on top (gr529963). The
    create-time pose seam measured courtyards: the SNS bodies cleared
    the keep-out yet put reported ``courtyard_hole`` and a later
    op='move' called it a pre-existing DRC error the move did not add,
    while ``_validity_findings`` on the same board found nothing."""
    resp = pcb.put(id="sns-hole", args=_sns_board_args(12.7))
    assert "created" in resp.body and "courtyard_hole" not in resp.body
    # A move that stays courtyard-overlapping but body-clear is legal,
    # and has no standing hole finding to report — there is none.
    resp = pcb.put(id="sns-hole", args={"op": "move", "refdes": "SNS1", "x": 12.75})
    assert "moved" in resp.body
    assert _STANDING not in resp.body and "courtyard_hole" not in resp.body


def test_create_and_move_still_refuse_a_body_on_the_hole_keepout(pcb, store):
    """The other half of gr537717: a BODY that truly bites the keep-out
    is an error on both judged seams — the creating put refuses it and
    a move onto it refuses, the same rule ``_validity_findings`` and
    DRC report."""
    with pytest.raises(BadInput, match="courtyard_hole"):
        pcb.put(id="sns-hole-bad", args=_sns_board_args(12.0))
    ref = store.get_ref(kind="pcb", id="sns-hole-bad")
    assert ref is None or store.pcb_features_list(ref.id) == []
    pcb.put(id="sns-hole-ok", args=_sns_board_args(12.7))
    with pytest.raises(BadInput, match=r"courtyard_hole with hole @ \(10, 0\)"):
        pcb.put(id="sns-hole-ok", args={"op": "move", "refdes": "SNS1", "x": 12.0})


def test_legal_class_rules_and_batch_put_are_not_refused_or_ripped(pcb, store):
    """Negative control: without it the refusal and the rip could both be
    vacuously always-on."""
    ref, board_id = _judge_board(pcb, store, "jr-ok", routed=True)
    resp = _class_rules(pcb, "jr-ok", clearance_mm=0.2)
    assert "ripped" not in resp.body and "standing" not in resp.body
    resp = pcb.put(id="jr-ok", args={"nets": [{"name": "C", "class": "sig"}]})
    assert "ripped" not in resp.body and "standing" not in resp.body
    assert store.pcb_nets_with_router_copper(board_id) == {"A"}
    assert _stored_rules(store, ref.id)["sig"] == {"clearance_mm": 0.2}
    assert "C" in store.pcb_net_ids(ref.id)


def test_standing_overlap_does_not_refuse_an_unrelated_legal_put(pcb, store):
    ref, _ = _judge_board(pcb, store, "jr-stand")
    store.pcb_set_pose(ref.id, {"P2": (0.3, 0.0, 0.0)})  # planted: overlaps P1
    resp = pcb.put(id="jr-stand", args={"nets": [{"name": "C", "class": "sig"}]})
    assert "standing finding(s) not caused by this change" in resp.body
    n = int(resp.body.split(" standing finding(s)")[0].split()[-1])
    assert n >= 1


def test_judged_tx_reads_its_own_writes_and_rolls_back(pcb, store):
    ref, _ = _judge_board(pcb, store, "jr-tx")
    with pytest.raises(RuntimeError, match="boom"):
        with store.pcb_judged_tx() as conn:
            store.pcb_upsert_net_classes(
                ref.id, {"zz": {"clearance_mm": 0.3}}, conn=conn
            )
            assert "zz" in store.pcb_graph(ref.id)["net_classes"]
            # a plain pool connection (what a read outside the tx opens)
            # cannot see the uncommitted row
            with store.pool.connection() as other:
                (n,) = other.execute(
                    "SELECT count(*) FROM pcb_net_classes WHERE ref_id = %s "
                    "AND name = 'zz'",
                    (ref.id,),
                ).fetchone()
            assert n == 0
            raise RuntimeError("boom")
    assert "zz" not in store.pcb_graph(ref.id)["net_classes"]


def test_unplaced_netlist_is_never_judged(pcb, store):
    """Netlist-first authoring must stay storable: no x/y, no geometry."""
    resp = pcb.put(
        id="jr-unplaced",
        args={
            "components": [
                {"refdes": "U1", "label": "ic", "pins": [{"name": "1"}]},
                {"refdes": "U2", "label": "ic", "pins": [{"name": "1"}]},
            ],
            "nets": [{"name": "N"}],
            "connections": [
                {"net": "N", "refdes": "U1", "pin": "1"},
                {"net": "N", "refdes": "U2", "pin": "1"},
            ],
        },
    )
    assert "created" in resp.body
    assert "standing" not in resp.body and "ripped" not in resp.body


def test_validity_findings_wall_time(pcb, store, capsys):
    import time

    ref, _ = _judge_board(pcb, store, "jr-time", routed=True)
    t0 = time.perf_counter()
    for _ in range(5):
        pcb._validity_findings(ref.id)
    per = (time.perf_counter() - t0) / 5
    with capsys.disabled():
        print(f"\n_validity_findings: {per * 1000:.0f} ms/call (2 parts, 1 track)")


# ── always-valid board: op='footprint' (ruling ewod-pcb-4) ───────────────
_FP_P1, _FP_P2 = "C990001", "C990002"


def _fp_small(**extra):
    return {
        "pads": [{"pin": "1", "shape": "rect", "x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}],
        **extra,
    }


def _author_fp(pcb, slug, lcsc, footprint):
    return pcb.put(
        id=slug,
        args={"op": "footprint", "part": lcsc, "footprint": footprint},
    )


def _fp_board(pcb, store, slug, *, routed=False):
    """P1/P2 are catalog parts whose cached footprints are 1 mm pads; P2 sits
    10 mm from P1. ``routed`` stores a router track of net A at x=11, 0.4 mm
    right of P2's pad edge."""
    pcb.put(id="fp-scratch", args={"nets": [{"name": "S"}]})
    for lcsc in (_FP_P1, _FP_P2):
        _author_fp(pcb, "fp-scratch", lcsc, _fp_small())
    comps = [
        {
            "refdes": r,
            "label": "p",
            "part": lcsc,
            "x": x,
            "y": 0.0,
            "pins": [{"name": "1"}],
        }
        for r, lcsc, x in (("P1", _FP_P1, 0.0), ("P2", _FP_P2, 10.0))
    ]
    pcb.put(
        id=slug,
        args={
            "components": comps,
            "nets": [{"name": "A"}, {"name": "B"}],
            "connections": [
                {"net": "A", "refdes": "P1", "pin": "1"},
                {"net": "B", "refdes": "P2", "pin": "1"},
            ],
        },
    )
    ref = store.get_ref(kind="pcb", id=slug)
    assert ref is not None
    board_id = int(store.pcb_graph(ref.id)["board"]["board_id"])
    if routed:
        nets = store.pcb_net_ids(ref.id)
        store.pcb_routes_write(ref.id, board_id, {"A": {"status": "realized"}})
        store.pcb_copper_replace(
            board_id,
            [
                {
                    "ctype": "track",
                    "layer": "F.Cu",
                    "net_id": nets["A"],
                    "geom": {
                        "segments": [
                            {"shape": "line", "start": [11.0, -3.0], "end": [11.0, 3.0]}
                        ],
                        "width_mm": 0.2,
                    },
                }
            ],
        )
    return ref, board_id


def test_footprint_bigger_pads_rip_router_copper_and_store_the_footprint(pcb, store):
    ref, board_id = _fp_board(pcb, store, "fpj-rip", routed=True)
    assert store.pcb_nets_with_router_copper(board_id) == {"A"}
    resp = _author_fp(
        pcb,
        "fpj-rip",
        _FP_P2,
        {"pads": [{"pin": "1", "shape": "rect", "x": 0, "y": 0, "w": 3.0, "h": 1.0}]},
    )
    assert (
        "A ripped: clearance after this footprint change — its stored copper "
        "stays cleared" in resp.body
    )
    assert store.pcb_nets_with_router_copper(board_id) == set()
    row = store.part_footprint_get(_FP_P2)
    assert row is not None and row["pads"][0]["w"] == 3.0
    assert "now visible" not in resp.body


def test_footprint_bigger_courtyard_is_not_refused_and_is_listed(pcb, store):
    """The courtyard is the hull of the pads + 0.4 mm, so the new pad sits
    0.4 mm clear of P1's pad (legal) while the courtyards now overlap."""
    _fp_board(pcb, store, "fpj-court")
    resp = _author_fp(
        pcb,
        "fpj-court",
        _FP_P2,
        {"pads": [{"pin": "1", "shape": "rect", "x": -8.6, "y": 0, "w": 1, "h": 1}]},
    )
    assert "now visible (real footprint): courtyard_overlap" in resp.body
    assert "standing until a re-place" in resp.body
    assert "ripped" not in resp.body
    row = store.part_footprint_get(_FP_P2)
    assert row is not None and row["pads"][0]["x"] == -8.6


def test_footprint_that_changes_nothing_illegal_is_silent(pcb, store):
    _, board_id = _fp_board(pcb, store, "fpj-ok", routed=True)
    resp = _author_fp(pcb, "fpj-ok", _FP_P2, _fp_small(note="same pads"))
    assert "ripped" not in resp.body
    assert "now visible" not in resp.body
    assert store.pcb_nets_with_router_copper(board_id) == {"A"}


def test_footprint_fetch_runs_outside_the_transaction(pcb, store, monkeypatch):
    from precis.pcb import footprint as pcb_footprint_mod
    from precis.store._pcb_ops import _AMBIENT_CONN

    _fp_board(pcb, store, "fpj-fetch")
    events: list[str] = []

    def fake_fetch(lcsc):
        events.append(f"fetch:{'in-tx' if _AMBIENT_CONN.get() else 'no-tx'}")
        return {
            "pads": [
                {
                    "number": "1",
                    "shape": "RECT",
                    "x": 0.0,
                    "y": 0.0,
                    "w": 1.0,
                    "h": 1.0,
                    "rot": 0.0,
                    "layer": "F.Cu",
                    "drill": None,
                }
            ],
            "pin_map": {"1": {"name": "1", "tags": []}},
            "courtyard": {"bbox": [-0.5, -0.5, 0.5, 0.5]},
            "centroid": {"x": 0.0, "y": 0.0},
            "source": "easyeda:test",
            "raw": {},
        }

    real_put = store.part_footprint_put

    def spy_put(lcsc, data):
        events.append(f"put:{'in-tx' if _AMBIENT_CONN.get() else 'no-tx'}")
        return real_put(lcsc, data)

    monkeypatch.setattr(pcb_footprint_mod, "_easyeda_fetch", fake_fetch)
    monkeypatch.setattr(store, "part_footprint_put", spy_put)
    pcb.put(id="fpj-fetch", args={"op": "footprint", "part": _FP_P2, "force": True})
    assert events == ["fetch:no-tx", "put:in-tx"]
    row = store.part_footprint_get(_FP_P2)
    assert row is not None and row["source"] == "easyeda:test"


def test_footprint_names_other_designs_using_the_part(pcb, store):
    _fp_board(pcb, store, "fpj-a")
    _fp_board(pcb, store, "fpj-b")
    resp = _author_fp(pcb, "fpj-a", _FP_P2, _fp_small())
    assert (
        f"1 other design(s) use {_FP_P2}: fpj-b — check view='drc' there" in resp.body
    )


# ── always-valid board: outline containment is a delta with real identity ──
_OUTLINE_FEATURE = {
    "ftype": "outline",
    "geom": {"path": [[-5.0, -3.0], [8.0, -3.0], [8.0, 3.0], [-5.0, 3.0]]},
}
_SMALL_PATH = [[-5.0, -5.0], [10.0, -5.0], [10.0, 2.0], [-5.0, 2.0]]
_SMALL_OUTLINE = {"ftype": "outline", "geom": {"path": _SMALL_PATH}}


def _outline_board(pcb, store, slug, *, poses):
    """P1/P2 (1 mm pads) inside an outline of x -5..8, y -3..3; ``poses`` is
    then planted straight into the store (a put refuses to create a violation)."""
    ref, board_id = _judge_board(pcb, store, slug, p2_x=3.0)
    pcb.put(id=slug, args={"features": [_OUTLINE_FEATURE]})
    store.pcb_set_pose(ref.id, {k: (x, y, 0.0) for k, (x, y) in poses.items()})
    return ref, board_id


def _put_poses(pcb, store, slug, **poses):
    """Move parts through the judge (a batch put never re-poses an existing
    part, so the pose write is the mutation handed to ``_judged_mutation``)."""
    ref = store.get_ref(kind="pcb", id=slug)

    def apply(conn):
        for refdes, (x, y) in poses.items():
            store.pcb_move_instance(ref.id, refdes, x=x, y=y, conn=conn)

    return pcb._judged_mutation(ref.id, apply)[1]


def test_keepout_layers_survive_feature_storage(pcb, store):
    """A keepout authored with ``layers=["F.Cu"]`` keeps its scope
    through the store: ``_pcb_insert_feature`` folds ``layers`` into
    ``geom`` (the table has no layers column) and
    ``keepouts_from_features`` reads it back — an F.Cu-scoped keepout
    must not bleed onto B.Cu."""
    from precis.pcb.session import keepouts_from_features

    pcb.put(
        id="ko-layers",
        args={
            "components": [
                {
                    "refdes": "P1",
                    "label": "p",
                    "x": 0.0,
                    "y": 0.0,
                    "pins": [{"name": "1"}],
                }
            ],
            "features": [
                {
                    "ftype": "keepout",
                    "layers": ["F.Cu"],
                    "reason": "crystal keep-out",
                    "geom": {"poly": [[1.0, 1.0], [3.0, 1.0], [3.0, 3.0]]},
                }
            ],
        },
    )
    ref = store.get_ref(kind="pcb", id="ko-layers")
    assert ref is not None
    stored = [f for f in store.pcb_features_list(ref.id) if f["ftype"] == "keepout"]
    (keepout,) = keepouts_from_features(stored)
    assert keepout.layers == ("F.Cu",)
    assert keepout.reason == "crystal keep-out"


def test_outline_shrunk_under_router_track_rips_the_net(pcb, store):
    _, board_id = _judge_board(pcb, store, "oc-rip", p2_x=3.0, routed=True)
    # the track sits at x = 3 + 0.5 + 0.4 + 0.1 = 4.0, y -3..3
    resp = pcb.put(id="oc-rip", args={"features": [_SMALL_OUTLINE]})
    assert "A ripped: " in resp.body  # edge clearance may name it first
    assert store.pcb_nets_with_router_copper(board_id) == set()
    # the outline finding alone carries the router tag (the fixed defect)
    from precis.pcb import drc

    (f,) = drc.check_outline_containment(
        {
            "copper": [
                {
                    "ctype": "track",
                    "layer": "F.Cu",
                    "net": "A",
                    "derived": True,
                    "segments": [
                        {"shape": "line", "start": [4.0, -3.0], "end": [4.0, 3.0]}
                    ],
                    "width_mm": 0.2,
                }
            ]
        },
        outline=_SMALL_PATH,
    )
    assert f.objects[0]["derived"] is True


def test_outline_shrunk_under_authored_copper_is_refused(pcb, store):
    ref, board_id = _judge_board(pcb, store, "oc-fixed", p2_x=3.0)
    store.pcb_fixed_copper_put(
        ref.id,
        board_id,
        "g",
        "g",
        "1",
        [
            {
                "ctype": "track",
                "layer": "F.Cu",
                "net": "A",
                "geom": {
                    "segments": [
                        {"shape": "line", "start": [4.0, -3.0], "end": [4.0, 3.0]}
                    ],
                    "width_mm": 0.2,
                },
            }
        ],
    )
    with pytest.raises(BadInput, match="outline_containment"):
        pcb.put(id="oc-fixed", args={"features": [_SMALL_OUTLINE]})


def test_outline_swap_of_which_part_overhangs_is_refused_naming_the_new_one(pcb, store):
    _outline_board(pcb, store, "oc-swap", poses={"P1": (-5.0, 0.0), "P2": (3.0, 0.0)})
    with pytest.raises(BadInput, match=r"outline_containment: part P2"):
        _put_poses(pcb, store, "oc-swap", P1=(0.0, 0.0), P2=(8.0, 0.0))


def test_outline_overhang_deepening_is_refused_as_worse(pcb, store):
    _outline_board(pcb, store, "oc-deep", poses={"P1": (-5.0, 0.0), "P2": (3.0, 0.0)})
    with pytest.raises(BadInput, match=r"outline_containment: part P1.*worse"):
        _put_poses(pcb, store, "oc-deep", P1=(-5.5, 0.0))


def test_outline_overhang_shrinking_is_standing_not_refused(pcb, store):
    _outline_board(pcb, store, "oc-less", poses={"P1": (-5.0, 0.0), "P2": (3.0, 0.0)})
    report = _put_poses(pcb, store, "oc-less", P1=(-4.8, 0.0))
    assert report.standing >= 1 and not report.visible
    assert _xy(store, "oc-less", "P1")[0] == -4.8


def test_outline_partial_overhang_margin_is_a_negative_depth_in_mm():
    from precis.pcb import drc

    model = {
        "pads": [
            {
                "refdes": "U1",
                "pin": "1",
                "net": "N",
                "layer": "F.Cu",
                "shape": "rect",
                "x": 0.0,
                "y": 0.0,
                "w": 2.0,
                "h": 2.0,
            }
        ]
    }
    (f,) = drc.check_outline_containment(
        model, outline=[[-5, -5], [0.5, -5], [0.5, 5], [-5, 5]]
    )
    assert f.margin_mm == pytest.approx(-0.5)
    assert f.objects[0]["refdes"] == "U1" and f.objects[0]["pin"] == "1"


def test_footprint_judge_crash_still_stores_the_footprint(pcb, store, monkeypatch):
    _fp_board(pcb, store, "fpj-crash")

    def boom(_ref_id):
        raise RuntimeError("judge exploded")

    monkeypatch.setattr(pcb, "_validity_findings", boom)
    resp = _author_fp(
        pcb,
        "fpj-crash",
        _FP_P2,
        {"pads": [{"pin": "1", "shape": "rect", "x": 0, "y": 0, "w": 3.0, "h": 1.0}]},
    )
    assert (
        "could not judge this design after the footprint change: "
        "RuntimeError: judge exploded" in resp.body
    )
    row = store.part_footprint_get(_FP_P2)
    assert row is not None and row["pads"][0]["w"] == 3.0


# ── finding identity: new / still / gone (docs/backlog/finding-stable-identity.md)


def _two_real_pads(ax: float, ay: float, bx: float, by: float) -> dict[str, Any]:
    """Two parts with REAL (authored-local) 1x1 pad geometry on one shared
    net, so ``view='drc'`` runs its pads-only pass instead of bailing on
    synthesized bounds. The net is never routed here, so every run also
    carries one standing ``unrouted`` finding — a useful control: it must
    read ``still`` through every move below."""
    fp = {
        "name": "pad1",
        "pads": [{"pin": "1", "shape": "rect", "x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}],
    }
    part = {"label": "e", "footprint": "pad1", "pins": [{"name": "1"}]}
    return {
        "footprints": [fp],
        "components": [
            {"refdes": "A", "x": ax, "y": ay, **part},
            {"refdes": "B", "x": bx, "y": by, **part},
        ],
        "nets": [{"name": "N1"}],
        "connections": [
            {"net": "N1", "refdes": "A", "pin": "1"},
            {"net": "N1", "refdes": "B", "pin": "1"},
        ],
    }


def _drc_rows(store, slug):
    ref = store.get_ref(kind="pcb", id=slug)
    assert ref is not None
    return store.pcb_drc_findings_latest(ref.id)


def _drc_view_recorded(pcb, store, slug, args=None):
    """``get(view='drc')`` is read-only (gr491591): read it first (the delta
    is against the last RECORDED run), then record the same run so the
    persisted rows exist. Returns the view's response."""
    resp = pcb.get(id=slug, view="drc", args=args)
    ref = store.get_ref(kind="pcb", id=slug)
    assert ref is not None
    pcb._drc_run(ref.id, store.pcb_load(ref.id), record=True)
    return resp


def _by_rule(rows):
    return {r["rule"]: r for r in rows}


def test_drc_view_findings_carry_stable_ids_and_report_new_still_gone(pcb, store):
    """The spec's acceptance, end to end on the persisted surface: two runs
    over an unchanged board produce identical key sets and read 'still';
    a nudge that changes a margin is 'still, better (was …)', never gone +
    new; moving clear lists the overlap as GONE while the untouched
    ``unrouted`` finding stays 'still'; re-breaking it reads 'new' (broken
    AGAIN, not still broken) while the finding's lifetime
    (``first_seen_at``) still starts at the first run."""
    slug = "finding-ids"
    # 1.2mm apart: the two 1x1 lands clear by 0.2mm inside each other's
    # 0.4mm routing margin, so the courtyard finding is a WARNING
    # (gr489912) — identity, not severity, is what this test pins.
    # A starts at x=0.1 so the -0.1 nudge below lands ON the x=0 boundary:
    # board_origin fires only below 0, so the run stays free of the
    # positive-quadrant convention warn.
    _put_standing(pcb, store, slug, _two_real_pads(0.1, 0.0, 1.3, 0.0))

    first = _drc_view_recorded(pcb, store, slug).body
    assert "error(s)" in first and "none to compare against" in first
    run1, rows1 = _drc_rows(store, slug)
    assert run1 is not None
    # One overlap plus the fixture's standing per-net findings (unrouted,
    # connectivity) — those are the control group that must read 'still'.
    assert "courtyard_overlap" in {r["rule"] for r in rows1}
    n_standing = len(rows1) - 1
    assert n_standing >= 1
    assert all(r["finding_key"] and r["first_seen_at"] and r["location"] for r in rows1)
    overlap_key = _by_rule(rows1)["courtyard_overlap"]["finding_key"]
    unrouted_key = _by_rule(rows1)["unrouted"]["finding_key"]
    assert _by_rule(rows1)["courtyard_overlap"]["margin_mm"] < 0
    keys1 = sorted(r["finding_key"] for r in rows1)
    # The id column is the key; it is rendered, and there is no delta column yet.
    assert all(r["finding_key"] in first for r in rows1)
    assert "{id\tseverity\trule\twhere\tmargin_mm\tdetail}" in first

    second = _drc_view_recorded(pcb, store, slug).body
    run2, rows2 = _drc_rows(store, slug)
    assert run2 != run1
    assert sorted(r["finding_key"] for r in rows2) == keys1
    assert f"vs run {run1[:8]}: 0 new, {len(rows1)} still, 0 gone" in second
    assert "## gone" not in second
    first_seen = {r["finding_key"]: r["first_seen_at"] for r in rows1}
    assert {r["finding_key"]: r["first_seen_at"] for r in rows2} == first_seen

    # Nudge A away from B: same participants, better margin -> still.
    # (Lands at x=0, the most negative a pad may go before board_origin's
    # convention warn joins the run's findings and breaks these counts.)
    _move_a(pcb, slug, 0.0, 0.0)
    third = _drc_view_recorded(pcb, store, slug).body
    assert "{id\tseverity\trule\twhere\tmargin_mm\tdelta\tdetail}" in third
    assert f"vs run {run2[:8]}: 0 new, {len(rows1)} still, 0 gone" in third
    overlap_line = next(ln for ln in third.splitlines() if ln.startswith(overlap_key))
    m1 = _by_rule(rows1)["courtyard_overlap"]["margin_mm"]
    assert f"still, better (was {m1:+.3f})" in overlap_line
    unrouted_line = next(ln for ln in third.splitlines() if ln.startswith(unrouted_key))
    assert "\tstill\t" in unrouted_line
    run3, rows3 = _drc_rows(store, slug)
    assert sorted(r["finding_key"] for r in rows3) == keys1

    # Move clear: the overlap is GONE and named by id; unrouted is still.
    _move_a(pcb, slug, 20.0, 20.0)
    fourth = _drc_view_recorded(pcb, store, slug).body
    assert f"vs run {run3[:8]}: 0 new, {n_standing} still, 1 gone" in fourth
    assert f"## gone since run {run3[:8]} (1)" in fourth
    m3 = _by_rule(rows3)["courtyard_overlap"]["margin_mm"]
    assert m3 > m1
    assert f"- {overlap_key}  warn  courtyard_overlap: A <-> B  ({m3:+.3f}mm)" in fourth
    run4, rows4 = _drc_rows(store, slug)
    assert overlap_key not in {r["finding_key"] for r in rows4}
    assert len(rows4) == n_standing

    # Break it again (plant the pose; `put` would refuse a new violation):
    # the overlap is NEW relative to the previous run, with its original
    # first_seen_at — broken again, not still broken.
    ref = store.get_ref(kind="pcb", id=slug)
    store.pcb_set_pose(ref.id, {"A": (0.0, 0.0, 0.0)})
    fifth = _drc_view_recorded(pcb, store, slug).body
    assert f"vs run {run4[:8]}: 1 new, {n_standing} still, 0 gone" in fifth
    overlap_line = next(ln for ln in fifth.splitlines() if ln.startswith(overlap_key))
    assert "\tnew\t" in overlap_line
    _run5, rows5 = _drc_rows(store, slug)
    assert sorted(r["finding_key"] for r in rows5) == keys1
    assert {r["finding_key"]: r["first_seen_at"] for r in rows5} == first_seen


def test_drc_view_counts_new_and_gone_separately_never_netted(pcb, store):
    """The honest-count rule: a change that removes one finding and adds
    another must not read as 'no change'. Here A moves off B and onto C —
    the A<->B overlap goes, an A<->C overlap comes, the unrouted finding
    stands — and the head says so even though the totals match."""
    slug = "finding-ids-netted"
    design = _two_real_pads(0.0, 0.0, 1.2, 0.0)
    design["components"].append({**design["components"][0], "refdes": "C", "x": 10.0})
    design["connections"].append({"net": "N1", "refdes": "C", "pin": "1"})
    _put_standing(pcb, store, slug, design)
    _drc_view_recorded(pcb, store, slug)
    run1, rows1 = _drc_rows(store, slug)
    assert "courtyard_overlap" in {r["rule"] for r in rows1}
    ref = store.get_ref(kind="pcb", id=slug)
    store.pcb_set_pose(ref.id, {"A": (8.8, 0.0, 0.0)})
    body = _drc_view_recorded(pcb, store, slug).body
    _run2, rows2 = _drc_rows(store, slug)
    assert len(rows2) == len(rows1)
    assert f"vs run {run1[:8]}: 1 new, {len(rows1) - 1} still, 1 gone" in body
    assert (
        _by_rule(rows2)["courtyard_overlap"]["finding_key"]
        != (_by_rule(rows1)["courtyard_overlap"]["finding_key"])
    )
    assert "courtyard_overlap: A <-> B" in body.partition("## gone since run")[2]


def test_drc_clean_run_is_recorded_as_a_verdict_not_an_absence(pcb, store):
    """0191's ``pcb_drc_runs``: a run with no findings used to leave no
    trace, so ``pcb_drc_findings_latest`` (the ``netlist_drc_clean`` gate)
    read a clean board as 'no run yet'. Now a clean run is ``(run_id, [])``
    and the next run diffs against it."""
    slug = "finding-ids-clean"
    pcb.put(id=slug, args=_two_real_pads(0.0, 0.0, 20.0, 20.0))
    ref = store.get_ref(kind="pcb", id=slug)
    assert store.pcb_drc_findings_latest(ref.id) == (None, [])
    board_id = store.pcb_ensure_board(ref.id)
    store.pcb_write_drc_findings(board_id, "clean-run", [])
    assert store.pcb_drc_findings_latest(ref.id) == ("clean-run", [])
    assert store.pcb_drc_previous_run(board_id) == ("clean-run", [])
    # gr496242: the unchanged board would serve ``clean-run`` back —
    # ``fresh`` forces the run this test exercises, diffing against it.
    body = _drc_view_recorded(pcb, store, slug, args={"fresh": True}).body
    _run, rows = store.pcb_drc_findings_latest(ref.id)
    assert rows
    assert f"vs run clean-ru: {len(rows)} new, 0 still, 0 gone" in body


def _stub_drc_run(pcb, monkeypatch, findings):
    from precis.handlers import pcb as pcb_handler

    pcb.put(id="sensor-node", args=_DESIGN)
    run = pcb_handler._DrcRun(
        "abcdef0123", findings, False, pcb_drc.FindingDelta(previous_run_id=None)
    )
    monkeypatch.setattr(pcb, "_drc_run", lambda ref_id, design, **_kw: run)


def _tsv_rows(body):
    return [ln.split("\t") for ln in body.splitlines() if "\t" in ln][1:]


def test_drc_view_filters_by_severity_and_rule_and_sorts_errors_first(pcb, monkeypatch):
    """gr477797: errors sort before warnings; ``args.severity`` / ``args.rule``
    narrow the table while the header keeps board-wide counts."""
    F = pcb_drc.DrcFinding
    findings = [
        F("courtyard_overlap", "warn", "a", "w1"),
        F("clearance", "error", "b", "e1"),
        F("courtyard_overlap", "warn", "c", "w2"),
        F("unrouted", "error", "d", "e2"),
        *[F("silk_clip", "warn", f"s{i}", "x") for i in range(8)],
    ]
    _stub_drc_run(pcb, monkeypatch, findings)
    full = pcb.get(id="sensor-node", view="drc").body
    sev = [r[1] for r in _tsv_rows(full)]
    assert sev == ["error"] * 2 + ["warn"] * 10, sev
    assert "# DRC — run abcdef01 — 2 error(s), 10 warn(s)" in full.splitlines()[0]
    assert "by rule: " in full and "silk_clip 8 warn" in full

    only_err = pcb.get(id="sensor-node", view="drc", args={"severity": "error"}).body
    assert only_err.splitlines()[0] == full.splitlines()[0]  # counts unchanged
    assert "filtered: showing 2 of 12" in only_err
    assert [r[1] for r in _tsv_rows(only_err)] == ["error", "error"]

    by_rule = pcb.get(id="sensor-node", view="drc", args={"rule": "clearance,unrouted"})
    assert sorted(r[2] for r in _tsv_rows(by_rule.body)) == ["clearance", "unrouted"]
    both = pcb.get(
        id="sensor-node", view="drc", args={"rule": "silk_clip", "severity": "error"}
    )
    assert "no findings match the filter" in both.body

    with pytest.raises(BadInput):
        pcb.get(id="sensor-node", view="drc", args={"severity": "fatal"})
    with pytest.raises(BadInput):
        pcb.get(id="sensor-node", view="drc", args={"rule": "no_such_rule"})


# ── gr485159: link / unlink ────────────────────────────────────────────


def _quest_ref_id(store) -> int:
    """Mint a quest the design can ``serve`` (gr485159's own pair:
    pcb → quest, the edge the quest side could only write backwards)."""
    import re

    from precis.handlers.quest import QuestHandler

    resp = QuestHandler(hub=Hub(store=store)).put(text="Own the board build")
    m = re.search(r"\bqu(\d+)\b", resp.body)
    assert m is not None, resp.body
    return int(m.group(1))


def test_pcb_link_serves_round_trip(pcb, store):
    """``link(kind='pcb', rel='serves')`` writes the edge through the
    shared link door; it reads back on ``view='links'`` and from the
    target's side (``served-by`` auto-mirrors), and ``mode='remove'``
    takes it out."""
    from precis.handlers.quest import QuestHandler

    pcb.put(id="taz-link", args=_DESIGN)
    ref = store.get_ref(kind="pcb", id="taz-link")
    assert ref is not None
    qid = _quest_ref_id(store)

    resp = pcb.link(id="taz-link", target=f"quest:{qid}", rel="serves")
    assert "+1 link" in resp.body
    out_edges = store.links_for(ref.id, direction="out", relation="serves")
    assert [e.dst_ref_id for e in out_edges] == [qid]

    # The design's own links view shows the outbound edge…
    body = pcb.get(id="taz-link", view="links").body
    assert "serves" in body
    # …and the quest's neighbourhood shows the mirrored inbound edge.
    quest_body = QuestHandler(hub=Hub(store=store)).get(id=qid).body
    assert "serves" in quest_body and "taz-link" in quest_body

    resp = pcb.link(id="taz-link", target=f"quest:{qid}", rel="serves", mode="remove")
    assert "-1 link" in resp.body
    assert store.links_for(ref.id, direction="out") == []
    assert "(no links)" in pcb.get(id="taz-link", view="links").body


def test_pcb_link_defaults_to_related_to(pcb, store):
    """No ``rel=`` adds ``related-to`` (the vocabulary default)."""
    pcb.put(id="taz-rt", args=_DESIGN)
    ref = store.get_ref(kind="pcb", id="taz-rt")
    assert ref is not None
    qid = _quest_ref_id(store)
    pcb.link(id="taz-rt", target=f"quest:{qid}")
    out_edges = store.links_for(ref.id, direction="out", relation="related-to")
    assert [e.dst_ref_id for e in out_edges] == [qid]


def test_pcb_link_refused_rel_lists_vocabulary(pcb):
    """An unknown ``rel=`` is refused with the relation vocabulary —
    the same ``BadInput`` every other link door gives."""
    pcb.put(id="taz-badrel", args=_DESIGN)
    with pytest.raises(BadInput, match="unknown relation") as exc:
        pcb.link(id="taz-badrel", target="quest:1", rel="befriends")
    options = exc.value.options or []
    assert "serves" in options and "related-to" in options


def test_pcb_link_missing_target_and_bad_mode(pcb):
    pcb.put(id="taz-arg", args=_DESIGN)
    with pytest.raises(BadInput, match="requires target="):
        pcb.link(id="taz-arg")
    with pytest.raises(BadInput, match="must be 'add' or 'remove'"):
        pcb.link(id="taz-arg", target="quest:1", mode="detach")


def test_every_enqueue_op_option_is_an_accepted_put_key():
    """gr488206: an option ``_enqueue_op`` reads must also be in
    ``ARGS_KEYS['put']``, or dispatch refuses it before it reaches the
    job (``groups`` shipped unreachable through ``put`` this way)."""
    import inspect
    import re

    src = inspect.getsource(PcbHandler._enqueue_op)
    read = set(re.findall(r'opts(?:\.get\(|\[)"([a-z_]+)"', src))
    assert "groups" in read
    assert read <= PcbHandler.ARGS_KEYS["put"], read - PcbHandler.ARGS_KEYS["put"]


def test_every_get_path_args_key_is_an_accepted_get_key():
    """gr531204: every ``args=`` key the get-path subtree reads must be
    declared in ``ARGS_KEYS['get']`` — undeclared reads die as
    ``UndeclaredArgsKey`` on the slim/tools path even though the handler
    implements them (``flip`` for view='svg' fab, ``focus``/``sheet``/
    ``only`` for view='schematic' shipped exactly this way). AST walk
    from ``get`` through the self-method call graph, so ``(args or
    {}).get(...)`` and nested-in-arguments calls are seen too."""
    import ast
    import inspect

    def _is_args(expr: ast.expr) -> bool:
        if isinstance(expr, ast.Name):
            return expr.id == "args"
        if isinstance(expr, ast.BoolOp):  # args or {}
            return any(_is_args(v) for v in expr.values)
        return False

    tree = ast.parse(inspect.getsource(PcbHandler))
    cls = tree.body[0]
    assert isinstance(cls, ast.ClassDef)
    methods = {
        node.name: node
        for node in cls.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    read: set[str] = set()
    visited: set[str] = set()
    stack = ["get"]
    while stack:
        name = stack.pop()
        if name in visited or name not in methods:
            continue
        visited.add(name)
        for sub in ast.walk(methods[name]):
            key = None
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr in ("get", "pop")
                and sub.args
                and isinstance(sub.args[0], ast.Constant)
                and _is_args(sub.func.value)
            ):
                key = sub.args[0].value
            elif (
                isinstance(sub, ast.Subscript)
                and _is_args(sub.value)
                and isinstance(sub.slice, ast.Constant)
            ):
                key = sub.slice.value
            if isinstance(key, str):
                read.add(key)
            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                receiver = sub.func.value
                if isinstance(receiver, ast.Name) and receiver.id == "self":
                    stack.append(sub.func.attr)
    assert read, "the audit must see at least the args keys the views read"
    assert read <= PcbHandler.ARGS_KEYS["get"], read - PcbHandler.ARGS_KEYS["get"]


def test_roles_supplies_client_of_round_trip(pcb, store):
    """§1b: top-level ``roles`` upserts ``pcb_roles``; ``supplies`` rides
    the instance dict; ``client_of`` rides the pin's member meta."""
    pcb.put(
        id="roles-rt",
        args={
            "roles": [{"name": "pad_driver", "voltage_v": 300, "fanout": None}],
            "components": [
                {
                    "refdes": "U1",
                    "label": "drv",
                    "pins": [{"name": "A"}, {"name": "B"}],
                    "supplies": {"role": "pad_driver", "blocks": [["A"], ["B"]]},
                },
                {
                    "refdes": "P1",
                    "label": "pad",
                    "pins": [
                        {"name": "1", "client_of": "pad_driver"},
                        {
                            "name": "2",
                            "client_of": {"role": "pad_driver", "min_voltage_v": 250},
                        },
                    ],
                },
            ],
            "nets": [{"name": "N1"}, {"name": "N2"}],
            "connections": [
                {"net": "N1", "refdes": "U1", "pin": "A"},
                {"net": "N1", "refdes": "P1", "pin": "1"},
                {"net": "N2", "refdes": "P1", "pin": "2"},
            ],
        },
    )
    ref = store.get_ref(kind="pcb", id="roles-rt")
    assert ref is not None
    g = store.pcb_graph(ref.id)
    assert g["roles"] == {"pad_driver": {"voltage_v": 300.0, "fanout": None}}
    inst = {i["refdes"]: i for i in g["instances"]}
    assert inst["U1"]["supplies"] == [{"role": "pad_driver", "blocks": [["A"], ["B"]]}]
    metas = {
        (m["refdes"], m["pin"]): m["meta"] for n in g["nets"] for m in n["members"]
    }
    assert metas[("P1", "1")]["client_of"] == {"role": "pad_driver"}
    assert metas[("P1", "2")]["client_of"] == {
        "role": "pad_driver",
        "min_voltage_v": 250.0,
    }


def test_put_echoes_supply_roles_and_netlist_summary(pcb):
    """gr491374: the put response shows the stored roles, each part's
    supplies, the client count per role and a netlist summary."""
    body = pcb.put(
        id="roles-echo",
        args={
            "roles": [{"name": "pad_driver", "voltage_v": 300, "fanout": 4}],
            "components": [
                {
                    "refdes": "U1",
                    "label": "drv",
                    "pins": [{"name": "A"}, {"name": "B"}, {"name": "C"}],
                    "supplies": {"role": "pad_driver", "blocks": [["A"], ["B"]]},
                },
                {
                    "refdes": "P1",
                    "label": "pad",
                    "pins": [
                        {"name": "1", "client_of": "pad_driver"},
                        {"name": "2", "client_of": "pad_driver"},
                        {"name": "3", "client_of": "hv_bias"},
                        {"name": "4", "nc": True},
                    ],
                },
            ],
            "nets": [{"name": "N1", "net_class": "hv"}, {"name": "N2"}],
            "connections": [
                {"net": "N1", "refdes": "U1", "pin": "A"},
                {"net": "N1", "refdes": "P1", "pin": "1"},
                {"net": "N2", "refdes": "U1", "pin": "B"},
                {"net": "N2", "refdes": "P1", "pin": "2"},
            ],
        },
    ).body
    assert "## supply roles" in body
    rows = {
        line.split("\t")[0]: line.split("\t")
        for line in body.split("## supply roles\n", 1)[1].splitlines()[1:3]
    }
    # P1.3 is netless, so the client count reads unconnected pins too.
    assert rows["pad_driver"] == ["pad_driver", "300", "4", "U1(2 block(s))", "2"]
    assert rows["hv_bias"] == ["hv_bias", "undeclared", "—", "—", "1"]
    assert (
        "## netlist: 2 net(s) (by class hv:1, —:1), "
        "3 netless pin(s) (1 marked nc/unused)"
    ) in body


def test_tuple_client_of_reaches_the_matching_model(pcb, store):
    """§1c: ``client_of.members`` on the head pin makes a tuple client;
    ``_matching_model`` builds ``Client.members`` and the solve binds the
    pair to a same-size block member-for-member."""
    from precis.pcb import matching

    pcb.put(
        id="tuple-rt",
        args={
            "roles": [{"name": "usb", "fanout": 1}],
            "components": [
                {
                    "refdes": "U1",
                    "label": "bridge",
                    "pins": [{"name": "D+"}, {"name": "D-"}],
                    "supplies": {"role": "usb", "blocks": [["D+", "D-"]]},
                },
                {
                    "refdes": "J1",
                    "label": "conn",
                    "pins": [
                        {
                            "name": "DP",
                            "client_of": {"role": "usb", "members": ["DP", "DM"]},
                        },
                        {"name": "DM"},
                        {"name": "SOLO", "client_of": "usb"},
                    ],
                },
            ],
            "nets": [{"name": "USB_P"}, {"name": "USB_N"}],
            "connections": [
                {"net": "USB_P", "refdes": "J1", "pin": "DP"},
                {"net": "USB_N", "refdes": "J1", "pin": "DM"},
            ],
        },
    )
    ref = store.get_ref(kind="pcb", id="tuple-rt")
    assert ref is not None
    g = store.pcb_graph(ref.id)
    metas = {
        (m["refdes"], m["pin"]): m["meta"] for n in g["nets"] for m in n["members"]
    }
    assert metas[("J1", "DP")]["client_of"] == {"role": "usb", "members": ["DP", "DM"]}
    assert "client_of" not in metas[("J1", "DM")]
    clients, supplies, roles = matching._matching_model(g, [])
    by_head = {(c.instance, c.pin): c for c in clients}
    assert set(by_head) == {("J1", "DP"), ("J1", "SOLO")}
    assert by_head[("J1", "DP")].members == ("DP", "DM")
    assert by_head[("J1", "SOLO")].members is None
    res = matching.solve(clients, supplies, roles, lambda _r, _p: (0.0, 0.0))
    assert res.assignment[("J1", "DP")] == ("U1", "D+")
    assert res.assignment[("J1", "DM")] == ("U1", "D-")
    # the lone single-pin client has no 1-pin block to take
    assert res.unsupplied == (("J1", "SOLO"),)


@pytest.mark.parametrize(
    ("pins", "match"),
    [
        (
            [
                {"name": "A", "client_of": {"role": "r", "members": ["B", "A"]}},
                {"name": "B"},
            ],
            "headed by 'A'",
        ),
        (
            [{"name": "A", "client_of": {"role": "r", "members": ["A", "Z"]}}],
            "undeclared pin",
        ),
        (
            [
                {"name": "A", "client_of": {"role": "r", "members": ["A", "B"]}},
                {"name": "B", "client_of": "r"},
            ],
            "head pin only",
        ),
        (
            [
                {"name": "A", "client_of": {"role": "r", "members": ["A", "C"]}},
                {"name": "B", "client_of": {"role": "r", "members": ["B", "C"]}},
                {"name": "C"},
            ],
            "member of both",
        ),
    ],
)
def test_tuple_client_of_refuses_bad_members(pcb, pins, match):
    with pytest.raises(BadInput, match=match):
        pcb.put(
            id="tuple-bad",
            args={"components": [{"refdes": "J1", "label": "c", "pins": pins}]},
        )


def test_channel_map_view(pcb):
    def comp(refdes, pins, **kw):
        return {"refdes": refdes, "label": "x", "pins": pins, **kw}

    pcb.put(
        id="chmap",
        args={
            "roles": [{"name": "drv", "fanout": 1}],
            "components": [
                comp(
                    "U1",
                    [{"name": "A"}, {"name": "B"}],
                    supplies={"role": "drv", "blocks": [["A"], ["B"]]},
                ),
                comp("P1", [{"name": "1", "client_of": "drv"}]),
                comp("P2", [{"name": "1", "client_of": "drv"}]),
            ],
            "nets": [{"name": "N1"}, {"name": "N2"}],
            "connections": [
                {"net": "N1", "refdes": "U1", "pin": "A"},
                {"net": "N1", "refdes": "P1", "pin": "1"},
                {"net": "N2", "refdes": "P2", "pin": "1"},
            ],
        },
    )
    a = pcb.get(id="chmap", view="channel-map").body
    assert pcb.get(id="chmap", view="channel-map").body == a
    assert "2 clients, 1 bound, 1 unbound" in a
    assert "role,client,net,supplier\ndrv,P1/1,N1,U1/A\ndrv,P2/1,N2,\n" in a
    j = pcb.get(id="chmap", view="channel-map", args={"format": "json"}).body
    assert '"supplier": "U1/A"' in j


def test_channel_map_two_suppliers_one_net(pcb):
    """Two same-role supply pins on the client's net (paralleled
    channels) bind deterministically instead of reading unbound."""

    def comp(refdes, pins, **kw):
        return {"refdes": refdes, "label": "x", "pins": pins, **kw}

    pcb.put(
        id="chmap-par",
        args={
            "roles": [{"name": "drv", "fanout": 1}],
            "components": [
                comp(
                    "U1",
                    [{"name": "A"}, {"name": "B"}],
                    supplies={"role": "drv", "blocks": [["A"], ["B"]]},
                ),
                comp("P1", [{"name": "1", "client_of": "drv"}]),
            ],
            "nets": [{"name": "N1"}],
            "connections": [
                {"net": "N1", "refdes": "U1", "pin": "A"},
                {"net": "N1", "refdes": "U1", "pin": "B"},
                {"net": "N1", "refdes": "P1", "pin": "1"},
            ],
        },
    )
    a = pcb.get(id="chmap-par", view="channel-map").body
    assert "1 clients, 1 bound, 0 unbound" in a
    assert "drv,P1/1,N1,U1/A" in a


def _client_state_design(*, with_unmatched: bool) -> dict:
    def comp(refdes, pins, **kw):
        return {"refdes": refdes, "label": "x", "pins": pins, **kw}

    comps = [
        comp(
            "U1",
            [{"name": "A"}, {"name": "B"}],
            supplies={"role": "drv", "blocks": [["A"], ["B"]]},
        ),
        comp("P1", [{"name": "1", "client_of": "drv"}]),
        comp("P2", [{"name": "1", "client_of": "drv"}]),
    ]
    conns = [
        {"net": "N1", "refdes": "U1", "pin": "A"},
        {"net": "N1", "refdes": "P1", "pin": "1"},
        {"net": "N2", "refdes": "P2", "pin": "1"},
    ]
    if with_unmatched:
        comps.append(comp("P3", [{"name": "1", "client_of": "drv"}]))
        conns.append({"net": "N3", "refdes": "P3", "pin": "1"})
    return {
        "roles": [{"name": "drv", "fanout": 1}],
        "components": comps,
        "nets": [{"name": "N1"}, {"name": "N2"}, {"name": "N3"}],
        "connections": conns,
    }


def test_route_status_client_states(pcb):
    # 3 clients, 2 terminals: P1 bound, P2 unresolved (its net has no
    # supplier), P3 is the 3rd client past capacity -> unmatched.
    pcb.put(id="rs-clients", args=_client_state_design(with_unmatched=True))
    body = pcb.get(id="rs-clients", view="route-status").body
    assert "clients: 3 (1 bound, 1 unresolved, 1 unmatched)" in body
    assert "unmatched (error: no admissible supplier terminal): P3/1" in body
    assert "unresolved (no supplier terminal on its net yet): P2/1" in body


def test_route_status_no_clients_unchanged(pcb):
    pcb.put(id="rs-noclients", args=_DESIGN)
    body = pcb.get(id="rs-noclients", view="route-status").body
    assert "clients:" not in body
    assert "unmatched" not in body and "unresolved" not in body


def test_channel_map_view_no_clients(pcb):
    pcb.put(id="chmap0", args=_DESIGN)
    body = pcb.get(id="chmap0", view="channel-map").body
    assert "client_of" in body and "supplies" in body


def test_roles_and_supplies_validation(pcb):
    with pytest.raises((BadInput, ValueError)):
        pcb.put(id="roles-bad", args={"roles": [{"name": "r", "fanout": 0}]})
    with pytest.raises((BadInput, ValueError)):
        pcb.put(
            id="roles-bad2",
            args={
                "components": [
                    {
                        "refdes": "U1",
                        "label": "d",
                        "pins": [{"name": "A"}],
                        "supplies": {"role": "r", "blocks": [["Z"]]},
                    }
                ]
            },
        )


# ── view='topo' (topo-place spec §1c, Decision 20) ─────────────────────


def _topo_files(crossings: int, pose: list[list[float]] | None = None) -> dict:
    """A minimal ``meta.topo_run.files`` payload — the shape
    ``runstore.run_files`` emits (manifest/elites/pairs/summary/svg)."""
    return {
        "manifest.json": {
            "schema": "precis.topo-run/4",
            "seed": 1,
            "effort": 20000,
            "result": {"crossings": crossings, "length": 12.3},
            "parts": [{"refdes": r} for r in ("A", "B", "C", "D")],
        },
        "elites.json": {
            "elites": [
                {
                    "cost": 0.2,
                    "pose": pose
                    or [
                        [1.0, 2.0, 0.0, 0.0],
                        [3.0, 4.0, 0.0, 0.0],
                        [1.0, 4.0, 0.0, 0.0],
                        [3.0, 2.0, 0.0, 0.0],
                    ],
                }
            ]
        },
        "pairs.json": {
            "stats": {"pairs": 2, "mean": 1.0, "p95": 2.0},
            "pairs": [
                {
                    "a": "A",
                    "b": "B",
                    "strength": 1.0,
                    "best_rot": [0, 0],
                    "best_crossings": 0,
                }
            ],
        },
        "summary.txt": "topo-place — topo-view\nverdict: routable on 2 layers\n",
        "placement.svg": "<svg><rect/></svg>",
    }


def _topo_job(store, pcb_ref_id: int, files: dict, route: dict | None = None) -> int:
    topo_run: dict[str, Any] = {"files": files}
    if route is not None:
        topo_run["route"] = route
    ref = store.insert_ref(
        kind="job",
        slug=None,
        title="pcb_place topo test",
        parent_id=pcb_ref_id,
        meta={
            "executor": "job_inproc",
            "job_type": "pcb_place",
            "topo_run": topo_run,
        },
    )
    return int(ref.id)


def _topo_route_meta(**kw: Any) -> dict:
    """A minimal ``meta.topo_run.route`` payload — the shape
    ``_topo_route`` stamps on the job (gr513871's route fisheye)."""
    meta = {
        "nets": 4,
        "realized": 3,
        "failed": 1,
        "tracks": 7,
        "vias": 2,
        "crossings": 0,
        "unreachable": 0,
        "route_shove_rounds": 1,
        "route_shove_mm": 1.5,
        "shove_committed": 2,
        "corridor_overflow": 0,
        "widened": {"VDD": 0.5},
        "persisted": True,
        "digest": {
            "failed": ["OUT1"],
            "constraints": [
                {
                    "reason": "same-layer-crossing",
                    "count": 3,
                    "nets": ["OUT1"],
                    "target": "CC1 on F.Cu",
                    "hint": "the crossed net owns the channel",
                }
            ],
        },
    }
    meta.update(kw)
    return meta


def test_topo_view_no_runs_points_at_the_enqueue(pcb):
    pcb.put(id="topo-none", args=_CROSSED)
    body = pcb.get(id="topo-none", view="topo").body
    assert "no topo-place runs" in body
    assert '"placer": "topo"' in body


def test_topo_view_reads_the_stored_run(pcb, store):
    """``view='topo'`` reads a ``placer='topo'`` job's ``meta.topo_run``
    files — summary by default, pairs/elites/svg on ``part=`` — and
    refuses an unknown part or run selector."""
    pcb.put(id="topo-view", args=_CROSSED)
    ref = store.get_ref(kind="pcb", id="topo-view")
    assert ref is not None
    job_id = _topo_job(store, int(ref.id), _topo_files(crossings=0))

    body = pcb.get(id="topo-view", view="topo").body
    assert "verdict: routable on 2 layers" in body  # part='summary'

    pairs = pcb.get(id="topo-view", view="topo", args={"part": "pairs"}).body
    assert "2 connected pair(s)" in pairs and "best_crossings" in pairs

    elites = pcb.get(id="topo-view", view="topo", args={"part": "elites"}).body
    assert "elite" in elites and "0.2" in elites

    svg = pcb.get(id="topo-view", view="topo", args={"part": "svg"}).body
    assert svg.startswith("<svg")

    picked = pcb.get(id="topo-view", view="topo", args={"run": job_id}).body
    assert "verdict: routable on 2 layers" in picked

    with pytest.raises(BadInput, match="part"):
        pcb.get(id="topo-view", view="topo", args={"part": "bogus"})
    with pytest.raises(BadInput, match="run"):
        pcb.get(id="topo-view", view="topo", args={"run": "bogus"})
    with pytest.raises(BadInput, match="no topo-place run"):
        pcb.get(id="topo-view", view="topo", args={"run": 999999})


def test_topo_view_against_diffs_two_runs(pcb, store):
    """``args={'run': a, 'against': b}`` reports the crossing delta off
    ``manifest.result`` and the poses that changed between the two runs'
    best elites (Decision 20's ``diff runA runB``)."""
    pcb.put(id="topo-diff", args=_CROSSED)
    ref = store.get_ref(kind="pcb", id="topo-diff")
    assert ref is not None
    pose_a = [
        [1.0, 2.0, 0.0, 0.0],
        [3.0, 4.0, 0.0, 0.0],
        [1.0, 4.0, 0.0, 0.0],
        [3.0, 2.0, 0.0, 0.0],
    ]
    pose_b = [
        [1.0, 2.0, 0.0, 0.0],
        [9.0, 9.0, 1.0, 1.0],
        [1.0, 4.0, 0.0, 0.0],
        [3.0, 2.0, 0.0, 0.0],
    ]
    job_a = _topo_job(store, int(ref.id), _topo_files(crossings=0, pose=pose_a))
    job_b = _topo_job(store, int(ref.id), _topo_files(crossings=2, pose=pose_b))

    body = pcb.get(
        id="topo-diff",
        view="topo",
        args={"run": job_a, "against": job_b},
    ).body
    assert f"run {job_a} vs run {job_b}" in body
    assert "crossings: 0 -> 2 (+2)" in body
    assert "changed poses: 1" in body
    # B rotated a quarter turn and flipped to the bottom side.
    assert "B:" in body and "rot 90 side B" in body


@pytest.mark.parametrize("legalise_rounds", [None, 2])
def test_topo_view_route_renders_the_run_fisheye(
    pcb: PcbHandler, store: Store, legalise_rounds: int | None
) -> None:
    """gr513871: ``part='route'`` renders a run's route stage in fisheye —
    the run's counts centered, rings for the failed nets and the binding
    constraints off the digest, and the previous run with its diff."""
    pcb.put(id="topo-route", args=_CROSSED)
    ref = store.get_ref(kind="pcb", id="topo-route")
    assert ref is not None
    meta = _topo_route_meta()
    if legalise_rounds is not None:
        meta.update(route_legalise_rounds=legalise_rounds, route_legalise_mm=0.75)
    job_id = _topo_job(store, int(ref.id), _topo_files(crossings=0), route=meta)

    body = pcb.get(
        id="topo-route", view="topo", args={"run": job_id, "part": "route"}
    ).body
    assert f"route run — job {job_id}" in body
    assert "3 realized, 1 failed" in body
    assert "7 track(s), 2 via(s)" in body
    assert "shove 1 round(s) +1.5 mm" in body
    assert ("legalise 2 round(s) +0.75 mm" in body) == (legalise_rounds is not None)
    assert "2 shoved pose(s) committed" in body
    assert "widened: VDD→0.5mm" in body
    # ring: the digest's failed nets
    assert "ring failed nets (1): OUT1" in body
    # ring: the binding constraints, via digest_lines
    assert "ring binding constraints:" in body
    assert "same-layer-crossing ×3" in body
    assert "CC1 on F.Cu" in body
    # ring: no older routed run exists
    assert "ring previous run: none" in body


def test_topo_view_route_fisheye_diffs_the_previous_run(pcb, store):
    """The previous-run ring diffs the focused run against the next older
    run that routed — place-only runs are skipped over."""
    pcb.put(id="topo-route-prev", args=_CROSSED)
    ref = store.get_ref(kind="pcb", id="topo-route-prev")
    assert ref is not None
    old_job = _topo_job(
        store,
        int(ref.id),
        _topo_files(crossings=0),
        route=_topo_route_meta(
            realized=1,
            failed=3,
            tracks=4,
            digest={
                "failed": ["OUT1", "GND", "VDD"],
                "constraints": [
                    {"reason": "same-layer-crossing", "count": 5, "nets": ["OUT1"]},
                    {"reason": "no via site", "count": 2, "nets": ["GND"]},
                ],
            },
        ),
    )
    # A place-only run sits between them — it has no route stage and is
    # NOT the "previous routed run".
    _topo_job(store, int(ref.id), _topo_files(crossings=0))
    new_job = _topo_job(
        store,
        int(ref.id),
        _topo_files(crossings=0),
        route=_topo_route_meta(
            realized=3,
            failed=1,
            tracks=7,
            digest={"failed": ["OUT1"], "constraints": []},
        ),
    )

    body = pcb.get(id="topo-route-prev", view="topo", args={"part": "route"}).body
    assert f"route run — job {new_job}" in body
    assert f"ring previous run {old_job} — diff:" in body
    assert "realized 3 -> 1" in body
    # GND and VDD failed only in the older run.
    assert f"failed only in run {old_job}: GND, VDD" in body
    # no via site disappeared; same-layer-crossing shrank.
    assert "same-layer-crossing: ×0 -> ×5" in body
    assert "no via site: ×0 -> ×2" in body


def test_topo_view_route_against_diffs_two_runs(pcb, store):
    """``args={'run': a, 'against': b, 'part': 'route'}`` diffs the two
    runs' route digests — the run-to-run diff of gr513871."""
    pcb.put(id="topo-route-diff", args=_CROSSED)
    ref = store.get_ref(kind="pcb", id="topo-route-diff")
    assert ref is not None
    job_a = _topo_job(
        store,
        int(ref.id),
        _topo_files(crossings=0),
        route=_topo_route_meta(digest={"failed": ["GND"], "constraints": []}),
    )
    job_b = _topo_job(
        store,
        int(ref.id),
        _topo_files(crossings=0),
        route=_topo_route_meta(),
    )

    body = pcb.get(
        id="topo-route-diff",
        view="topo",
        args={"run": job_b, "against": job_a, "part": "route"},
    ).body
    assert f"route diff — run {job_b} vs run {job_a}" in body
    assert "tracks 7 -> 7 (+0)" in body
    assert f"failed only in run {job_b}: OUT1" in body
    assert f"failed only in run {job_a}: GND" in body


def test_topo_view_route_on_a_place_only_run_says_so(pcb, store):
    """``part='route'`` on a run that never routed explains the missing
    stage instead of fabricating counts."""
    pcb.put(id="topo-route-none", args=_CROSSED)
    ref = store.get_ref(kind="pcb", id="topo-route-none")
    assert ref is not None
    job_id = _topo_job(store, int(ref.id), _topo_files(crossings=0))

    body = pcb.get(id="topo-route-none", view="topo", args={"part": "route"}).body
    assert f"run {job_id} has no route stage" in body
    assert "route=True" in body


def test_op_place_placer_topo_forwards_and_validates(pcb, store, monkeypatch):
    """``placer='topo'`` reaches the job params and the idem key; any
    other value is refused at enqueue naming 'topo'."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    hub = Hub(store=store)
    PcbHandler(hub=hub).put(id="place-topo-opts", args=_CROSSED)
    ref = store.get_ref(kind="pcb", id="place-topo-opts")
    assert ref is not None
    job = Mock()
    job.put.return_value = SimpleNamespace(body="job captured", ref_id=0, reused=False)
    monkeypatch.setattr(hub, "sibling", lambda kind: job)
    handler = PcbHandler(hub=hub)

    handler._enqueue_op(ref, "place", {"placer": "topo"})
    assert job.put.call_args.kwargs["params"]["placer"] == "topo"
    topo_key = job.put.call_args.kwargs["idem_key"]

    handler._enqueue_op(ref, "place", {})
    assert "placer" not in job.put.call_args.kwargs["params"]
    assert job.put.call_args.kwargs["idem_key"] != topo_key

    with pytest.raises(BadInput, match="placer"):
        handler._enqueue_op(ref, "place", {"placer": "bogus"})


def test_op_place_placer_reaches_the_job_row(pcb, store):
    """The put-level arg must reach the enqueued job's params — a bug
    class the ``_enqueue_op`` tests can't see (they enter below the
    dispatch validation). The job row is deleted afterwards
    (gr295496)."""
    pcb.put(id="place-topo-put", args=_CROSSED)
    ref = store.get_ref(kind="pcb", id="place-topo-put")
    assert ref is not None
    try:
        resp = pcb.put(id="place-topo-put", args={"op": "place", "placer": "topo"})
        assert "enqueued" in resp.body
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT meta->'params'->>'placer' FROM refs "
                "WHERE kind = 'job' AND parent_id = %s "
                "ORDER BY ref_id DESC LIMIT 1",
                (ref.id,),
            ).fetchone()
        assert row is not None and row[0] == "topo"
        with pytest.raises(BadInput, match="placer"):
            pcb.put(id="place-topo-put", args={"op": "place", "placer": "bogus"})
    finally:
        with store.pool.connection() as conn:
            conn.execute(
                "DELETE FROM refs WHERE kind = 'job' AND parent_id = %s",
                (ref.id,),
            )
            conn.commit()


# ── gr520369 -- a re-put reports the authored fields it dropped ────────
def test_reput_reports_ignored_fields_per_existing_component(pcb, store):
    """gr520369 (taz-leaf dogfood): a batch re-put on an existing refdes
    used to silently drop every authored change -- pose, fixed, pin
    intent, pin_decls -- while the reply read as a clean "extended". The
    reply now lists, per existing component, each field it ignored and
    the op that applies it; only CHANGED fields are named, so an
    idempotent re-put stays quiet."""
    pcb.put(
        id="reput-drop",
        args={
            "components": [
                {
                    "refdes": "U1",
                    "label": "MCU",
                    "x": 5.0,
                    "y": 5.0,
                    "pins": [{"name": "VDD"}, {"name": "IO1"}],
                },
                {
                    "refdes": "R1",
                    "label": "1k",
                    "x": 9.0,
                    "y": 5.0,
                    "pins": [{"name": "1"}, {"name": "2"}],
                },
            ],
            "nets": [{"name": "SIG"}],
            "connections": [{"net": "SIG", "refdes": "R1", "pin": "1"}],
        },
    )
    resp = pcb.put(
        id="reput-drop",
        args={
            "components": [
                {
                    "refdes": "U1",
                    "x": 8.0,
                    "y": 6.5,
                    "rot": 90,
                    "layer": "bottom",
                    "fixed": "both",
                    "label": "MCU v2",
                    "pin_decls": {"slots": {"S1_M": ["IO1"]}},
                    "pins": [{"name": "VDD", "nc": True}, {"name": "IO1"}],
                },
                # R1 re-supplied identically -- nothing of it was dropped,
                # so it must not be listed.
                {
                    "refdes": "R1",
                    "label": "1k",
                    "x": 9.0,
                    "y": 5.0,
                    "pins": [{"name": "1"}, {"name": "2"}],
                },
            ],
        },
    )
    assert "## ignored on re-put" in resp.body
    block = resp.body.split("## ignored on re-put", 1)[1]
    line = next(l for l in block.splitlines() if l.startswith("- U1:"))
    for field in ("x", "y", "rot", "layer", "fixed"):
        assert field in line, line
    # U1 is already placed, so its pose diff is phrased as a reversion
    # note, not a bare move instruction.
    assert (
        "x, y, rot → stored placement kept; op='move' only to revert "
        "to the authored seed" in line
    )
    assert "op='move'" in line
    assert "op='pins'" in line
    assert "label" in line and "pin_decls" in line and "insert-only" in line
    assert not any(l.startswith("- R1:") for l in block.splitlines())
    # The dropped changes really did not land -- create-or-extend kept
    # the stored component and instance.
    ref = store.get_ref(kind="pcb", id="reput-drop")
    inst = {i["refdes"]: i for i in store.pcb_load(ref.id)["instances"]}["U1"]
    assert inst["x"] == 5.0 and inst["y"] == 5.0
    assert inst["rot"] == 0.0 and inst["layer"] == "top"
    assert inst["fixed"] is None
    # And the nc pin intent is indeed absent from the stored pin.
    pins = store.pcb_instance_neighbors(ref.id, "U1")["pins"]
    assert "nc" not in {p["pin"]: p["tags"] for p in pins}["VDD"]


def test_reput_reports_a_new_pin_name_the_existing_part_never_got(pcb):
    """An authored pin the stored component does not have is dropped too
    (a re-put never adds pins -- declare-all completion only fills names
    the footprint owns); the reply names it under ``pins (new name)``
    with the step that actually creates it, NOT ``op='pins'`` alone —
    that op annotates real pins only and refuses a name the component
    lacks."""
    pcb.put(
        id="reput-pin",
        args={
            "components": [
                {"refdes": "U1", "x": 1.0, "y": 1.0, "pins": [{"name": "A"}]}
            ]
        },
    )
    resp = pcb.put(
        id="reput-pin",
        args={
            "components": [
                {
                    "refdes": "U1",
                    "pins": [{"name": "A"}, {"name": "RST", "nc": True}],
                }
            ]
        },
    )
    line = next(
        l for l in resp.body.splitlines() if l.startswith("- U1:") and "pins" in l
    )
    assert "pins (new name)" in line
    assert "connect to it in a re-put to mint it" in line


def test_reput_pin_minted_by_this_batchs_own_connection_is_not_dropped(pcb, store):
    """The ignored-fields diff runs AFTER the connections loop: a bare
    pin name this batch's own connection mints is a legal extension, not
    a dropped declaration -- a re-put that declares AND wires a new name
    must not report it. And when the declaration carries semantics the
    minted pin lacks, the report is ``pins -> op='pins'`` (correct: the
    pin exists now), never ``pins (new name)``."""
    pcb.put(
        id="reput-mint",
        args={
            "components": [
                {"refdes": "U1", "x": 1.0, "y": 1.0, "pins": [{"name": "A"}]}
            ]
        },
    )
    resp = pcb.put(
        id="reput-mint",
        args={
            "components": [{"refdes": "U1", "pins": [{"name": "A"}, {"name": "RST"}]}],
            "connections": [{"net": "N1", "refdes": "U1", "pin": "RST"}],
        },
    )
    assert "## ignored on re-put" not in resp.body
    # The connection really minted the pin.
    ref = store.get_ref(kind="pcb", id="reput-mint")
    assert "RST" in {
        p["pin"] for p in store.pcb_instance_neighbors(ref.id, "U1")["pins"]
    }

    # Same shape, now with semantics the minted pin does not carry: the
    # dropped piece is the SEMANTICS on a pin that exists, so the reply
    # names the ordinary op='pins' edit.
    resp2 = pcb.put(
        id="reput-mint",
        args={
            "components": [
                {
                    "refdes": "U1",
                    "pins": [{"name": "A"}, {"name": "RST", "nc": True}],
                }
            ],
        },
    )
    line = next(
        l for l in resp2.body.splitlines() if l.startswith("- U1:") and "pins" in l
    )
    assert "pins (new name)" not in line
    assert "op='pins'" in line


def test_reput_reports_an_authored_pad_the_stored_pin_does_not_carry(pcb, store):
    """A re-put declaring ``pins:[{name, pad}]`` where the pin exists but
    holds a different binding drops the pad — it is written once at
    insert and NO op revisits it (op='pins' refuses 'pad'; a connection
    mints the pin padless). The reply must name it ``pins (pad)`` and
    say so, rather than report nothing. Covers both a pin this batch's
    own connection just minted (pad NULL) and one bound at insert."""
    pcb.put(
        id="reput-pad",
        args={
            "components": [
                {
                    "refdes": "U1",
                    "x": 1.0,
                    "y": 1.0,
                    "pins": [{"name": "A", "pad": "1"}],
                }
            ]
        },
    )
    resp = pcb.put(
        id="reput-pad",
        args={
            "components": [
                {
                    "refdes": "U1",
                    "pins": [
                        {"name": "A", "pad": "9"},
                        {"name": "RST", "pad": "7"},
                    ],
                }
            ],
            "connections": [{"net": "N1", "refdes": "U1", "pin": "RST"}],
        },
    )
    line = next(
        l for l in resp.body.splitlines() if l.startswith("- U1:") and "pins" in l
    )
    assert "pins (pad)" in line
    assert "no op sets a pin's pad" in line
    assert "pins (new name)" not in line
    # The pads really did not land: RST was minted padless and A kept '1'.
    ref = store.get_ref(kind="pcb", id="reput-pad")
    pins = {
        p["pin"]: p["pad"] for p in store.pcb_instance_neighbors(ref.id, "U1")["pins"]
    }
    assert pins == {"A": "1", "RST": None}
    # Re-supplying the STORED bindings is idempotent — nothing reported.
    resp2 = pcb.put(
        id="reput-pad",
        args={
            "components": [{"refdes": "U1", "pins": [{"name": "A", "pad": "1"}]}],
        },
    )
    assert "## ignored on re-put" not in resp2.body


def test_reput_applies_a_changed_polarized_flag(pcb, store):
    """gr520373 ruling: ``polarized`` is component metadata, not geometry
    -- a re-put that changes it on an existing refdes APPLIES it (the
    taz-leaf boards opt their SNS parts out of the pin-1 mark without
    recreating them), reported under 'applied', never 'ignored'."""
    pcb.put(
        id="reput-pol",
        args={
            "components": [
                {
                    "refdes": "SNS1",
                    "label": "wetness comb",
                    "polarized": True,
                    "pins": [{"name": "1"}, {"name": "2"}],
                }
            ]
        },
    )
    resp = pcb.put(
        id="reput-pol",
        args={
            "components": [
                {
                    "refdes": "SNS1",
                    "label": "wetness comb",
                    "polarized": False,
                    "pins": [{"name": "1"}, {"name": "2"}],
                }
            ]
        },
    )
    assert "## applied on re-put" in resp.body
    assert "- SNS1: polarized" in resp.body
    assert "## ignored on re-put" not in resp.body
    ref = store.get_ref(kind="pcb", id="reput-pol")
    inst = {i["refdes"]: i for i in store.pcb_load(ref.id)["instances"]}["SNS1"]
    assert inst["polarized"] is False

    # Back to True the same way -- and an idempotent re-put stays quiet.
    resp2 = pcb.put(
        id="reput-pol",
        args={"components": [{"refdes": "SNS1", "polarized": True}]},
    )
    assert "- SNS1: polarized" in resp2.body
    inst = {i["refdes"]: i for i in store.pcb_load(ref.id)["instances"]}["SNS1"]
    assert inst["polarized"] is True
    resp3 = pcb.put(
        id="reput-pol",
        args={"components": [{"refdes": "SNS1", "polarized": True}]},
    )
    assert "## applied on re-put" not in resp3.body
    assert "## ignored on re-put" not in resp3.body


def test_put_refuses_a_non_boolean_polarized(pcb):
    """'polarized' is a flag: 'false' (string) is truthy and would read
    as POLARIZED while `unpolarized_refdes`'s ``is False`` never opts it
    out -- a non-bool value refuses the whole put instead of storing a
    corrupt declaration."""
    with pytest.raises(BadInput, match="polarized") as exc_info:
        pcb.put(
            id="reput-polstr",
            args={
                "components": [
                    {
                        "refdes": "SNS1",
                        "polarized": "false",
                        "pins": [{"name": "1"}, {"name": "2"}],
                    }
                ]
            },
        )
    assert exc_info.value.next == "polarized: true|false (JSON bool, not a string)"


def test_instance_lists_selection_decisions_before_rejections(pcb, store):
    store.parts_import(
        [catalog.normalize_jlcparts_row({"lcsc": "C1525", "description": "100nF cap"})]
    )
    pcb.put(id="selection-board", args=_DESIGN)
    part = store.ensure_part_ref("C1525")
    # Create the rejection first to catch accidental insertion-order rendering.
    rejected = store.insert_ref(kind="memory", slug=None, title="reject high leakage")
    selected = store.insert_ref(kind="memory", slug=None, title="choose low ESR")
    unrelated = store.insert_ref(kind="memory", slug=None, title="an unrelated note")
    store.add_link(
        src_ref_id=rejected.id,
        dst_ref_id=part,
        relation="rejects",
        meta={"reason": "leakage exceeds the night budget"},
    )
    store.add_link(src_ref_id=selected.id, dst_ref_id=part, relation="selects")
    store.add_link(src_ref_id=unrelated.id, dst_ref_id=part, relation="related-to")

    body = pcb.get(id="selection-board#C1").body
    assert body.index("choose low ESR") < body.index("reject high leakage")
    assert f"me{selected.id}" in body and f"me{rejected.id}" in body
    assert "selects" in body and "rejects" in body
    assert "leakage exceeds the night budget" in body
    assert "an unrelated note" not in body
    assert "choose low ESR" not in pcb.get(id="selection-board#U1").body


@pytest.mark.parametrize("supersession_relation", ["supersedes", "superseded-by"])
def test_instance_selection_hides_superseded_and_retired_records(
    pcb, store, supersession_relation
):
    store.parts_import(
        [catalog.normalize_jlcparts_row({"lcsc": "C1525", "description": "100nF cap"})]
    )
    pcb.put(id="selection-board", args=_DESIGN)
    part = store.ensure_part_ref("C1525")
    old = store.insert_ref(kind="memory", slug=None, title="old selection")
    new = store.insert_ref(kind="memory", slug=None, title="current selection")
    retired = store.insert_ref(kind="memory", slug=None, title="retired selection")
    for decision in (old, new, retired):
        store.add_link(src_ref_id=decision.id, dst_ref_id=part, relation="selects")
    src, dst = (new, old) if supersession_relation == "supersedes" else (old, new)
    store.add_link(src_ref_id=src.id, dst_ref_id=dst.id, relation=supersession_relation)
    store.retire_ref(retired.id)

    body = pcb.get(id="selection-board#C1").body
    assert "current selection" in body
    assert "old selection" not in body
    assert "retired selection" not in body
    # The old choice and its evidence stay graph-reachable one hop back.
    assert any(
        old.id in (link.src_ref_id, link.dst_ref_id)
        for link in store.links_for(new.id, direction="out", relation="supersedes")
    )
    assert store.links_for(old.id, direction="out", relation="selects")


def test_instance_without_linked_part_ref_reads_without_minting(pcb, store):
    pcb.put(id="selection-board", args=_DESIGN)
    assert store.part_ref_id("C1525") is None
    body = pcb.get(id="selection-board#C1").body
    assert "C1525" in body and "GND" in body
    assert store.part_ref_id("C1525") is None
