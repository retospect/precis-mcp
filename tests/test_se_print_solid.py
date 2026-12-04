"""Rung 2 of docs/backlog/se-print-implementer.md: the printed solid
(:mod:`precis_se.printsolid`), the per-block feature collector and the
abstract-joint list (:mod:`precis_se.fasten`'s new ``features_for``/
``abstract_joints``), and the ``realize`` op that mints a block's first
implementation.

Reuses the seat-clamp fixture's helpers (:mod:`tests.test_se_fasten_seatclamp`)
rather than re-minting the M4 screw + two-part printed assembly by hand —
that fixture IS the worked example se-print-implementer.md names for this
rung's acceptance criteria.

Every design slug in this file is unique **per test** (never a bare
``"seat-clamp"``/``"wheel1"``): the test DB is one shared instance with no
per-test isolation, and `-n auto` runs tests from different files
concurrently — reusing an id another test (in this file or a sibling)
also writes races a `put`/`edit` against a concurrent one on the same row
(the `[[test_db_shared_singleton]]` gotcha)."""

from __future__ import annotations

import json
import math
import re
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from precis.cad import bulk as cad_bulk
from precis.cad import dsl as cad_dsl
from precis.cad.graph import Design as CadDesign
from precis.cad.scene import NodeSpec, SceneSpec, build_design
from precis.cad.vec import identity
from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers.component import ComponentHandler
from precis.mcpd.calls import extract
from precis.store import Store
from precis_se import fasten as se_fasten
from precis_se import persist, printsolid
from precis_se.handler import SeHandler
from precis_se.ops import SeTree, apply_ops
from precis_se.validate import ValidationIssue
from tests.test_se_fasten_seatclamp import _ensure_fastener_specs, _seat_clamp

#: The one call every component mint response ends with, whatever the rest of
#: the body says: a ``get`` of the minted slug, read as the call form
#: (``precis.mcpd.calls.extract``). See :func:`_mint_slug`.
#: Text written before the cutover ended in the legacy spelling of that call, so
#: its ending is matched too (the pattern is the id and the closing parenthesis).
_LEGACY_SLUG_RE = re.compile(r"id='([^']+)'\)\s*$")


def _closing_slug(body: str) -> str | None:
    """The slug in the closing ``get`` call of a mint response, or None."""
    found = extract(body)
    if found and not body[found[-1][0][1] :].strip():
        ident = found[-1][3].get("id")
        if isinstance(ident, str):
            return ident
    legacy = _LEGACY_SLUG_RE.search(body)
    return legacy.group(1) if legacy else None


def _mint_slug(hub: Hub, series: str, size: str) -> str:
    """The real, bare component slug for one series/size mint.

    Deliberately **not** ``test_se_fasten_seatclamp._mint``, whose return
    value is ``resp.body.splitlines()[0]`` — the *first* line, which is
    only ever a bare slug when the component already existed (an
    idempotent re-mint); on a fresh mint (this file's own tests are the
    first in a session to mint ``iso-10642-m4x12`` when run standalone or
    ahead of that sibling file) it is verbose prose ("created component
    iso-10642-m4x12 (M4x12 hexagon socket countersunk head screw (ISO
    10642))"), which `_seat_clamp`'s `set_binding(design=...)` would then
    store *verbatim* as the bound design — a slug that resolves nothing.
    ``_mint``'s own ``assert "iso-10642-m4x12" in slug`` only checks a
    substring, so it never catches this. The response's LAST line is
    unconditionally ``"Next: get(kind='component', id='<slug>')"``
    regardless of created/idempotent, so that is what this parses."""
    resp = ComponentHandler(hub=hub).put(series=series, size=size)
    assert "skipped" not in resp.body, f"incomplete mint: {resp.body}"
    found = _closing_slug(resp.body)
    assert found is not None, f"could not find the minted slug in: {resp.body}"
    return found


@pytest.fixture
def handler(hub: Hub, store: Store) -> SeHandler:
    """Same fixture body as ``test_se_fasten_seatclamp``'s (replaying the
    se + fastener-spec migrations against the test DB) — kept local rather
    than imported as a fixture across modules, so this file's fixture
    graph doesn't depend on cross-module pytest fixture discovery; the
    substantial reuse (the mint helper, the seat-clamp ops builder) is
    the plain-function import above."""
    _ensure_fastener_specs(store)
    return SeHandler(hub=hub)


def _load(handler: SeHandler, slug: str) -> SeTree:
    ref = handler.store.get_ref(kind="se", id=slug)
    assert ref is not None
    return persist.load_tree(handler.store, ref.id)


def _hole_volume(hole: se_fasten.Hole) -> float:
    """The naive, non-deduplicated volume of one stamped hole — the
    reference the boolean-cut ``printed_solid`` result is checked against
    (se-print-implementer.md's acceptance criterion names exactly this
    "within 1%" comparison)."""
    if hole.kind == "nut-pocket" and hole.across_flats_m:
        r = hole.across_flats_m / math.sqrt(3.0)
        area = (3.0 * math.sqrt(3.0) / 2.0) * r * r
        return area * hole.depth_m
    r = hole.diameter_m / 2.0
    return math.pi * r * r * hole.depth_m


class TestRealize:
    def test_realize_binds_a_cad_design_and_sets_mode(
        self, handler: SeHandler, hub: Hub
    ) -> None:
        screw_slug = _mint_slug(hub, "iso-10642", "M4x12")
        handler.put(id="print2-realize-bind", text=_seat_clamp(screw_slug))
        resp = handler.edit(
            id="print2-realize-bind",
            ops=[{"op": "realize", "block": "clamp", "mode": "fdm/pla"}],
        )
        assert "print2-realize-bind-clamp" in resp.body

        cad_ref = handler.store.get_ref(kind="cad", id="print2-realize-bind-clamp")
        assert cad_ref is not None

        tree = _load(handler, "print2-realize-bind")
        node = tree.blocks["clamp"]
        assert node.bound_kind == "cad"
        assert node.bound == "print2-realize-bind-clamp"
        assert node.mode == "fdm/pla"

    def test_realize_twice_is_refused(self, handler: SeHandler, hub: Hub) -> None:
        screw_slug = _mint_slug(hub, "iso-10642", "M4x12")
        handler.put(id="print2-realize-twice", text=_seat_clamp(screw_slug))
        handler.edit(
            id="print2-realize-twice",
            ops=[{"op": "realize", "block": "clamp", "mode": "fdm/pla"}],
        )
        with pytest.raises(BadInput, match="already bound"):
            handler.edit(
                id="print2-realize-twice",
                ops=[{"op": "realize", "block": "clamp", "mode": "fdm/pla"}],
            )

    def test_realize_on_an_array_member_realizes_the_template(
        self, handler: SeHandler
    ) -> None:
        handler.put(
            id="print2-realize-array",
            text=json.dumps(
                {
                    "ops": [
                        {
                            "op": "add_block",
                            "name": "spoke",
                            "envelope": "box:w0.002d0.002h0.05",
                        },
                        {
                            "op": "array_block",
                            "name": "spokes",
                            "template": "spoke",
                            "polar": {"count": 4, "radius": 0.05},
                        },
                    ]
                }
            ),
        )
        handler.edit(
            id="print2-realize-array",
            ops=[{"op": "realize", "block": "spokes", "mode": "fdm/pla"}],
        )
        tree = _load(handler, "print2-realize-array")
        assert tree.blocks["spoke"].bound_kind == "cad"
        assert tree.blocks["spoke"].bound == "print2-realize-array-spoke"
        # the array node itself never owns a binding of its own — it
        # resolves everything from the template, same as envelope/ports.
        assert tree.blocks["spokes"].bound_kind is None

    def test_realize_needs_an_envelope(self, handler: SeHandler) -> None:
        handler.put(
            id="print2-realize-bare",
            text=json.dumps({"ops": [{"op": "add_block", "name": "ghost"}]}),
        )
        with pytest.raises(BadInput, match="no envelope"):
            handler.edit(
                id="print2-realize-bare",
                ops=[{"op": "realize", "block": "ghost", "mode": "fdm/pla"}],
            )


class TestPrintedSolid:
    def test_volume_and_features_match_the_stamped_holes(
        self, handler: SeHandler, hub: Hub
    ) -> None:
        screw_slug = _mint_slug(hub, "iso-10642", "M4x12")
        handler.put(id="print2-solid-volume", text=_seat_clamp(screw_slug))
        handler.edit(
            id="print2-solid-volume",
            ops=[{"op": "realize", "block": "clamp", "mode": "fdm/pla"}],
        )
        tree = _load(handler, "print2-solid-volume")

        result = printsolid.printed_solid(tree, "clamp", cad_store_reader=handler.store)
        assert result is not None
        assert result.block == "clamp"
        assert result.mode == "fdm/pla"

        holes = se_fasten.features_for(tree, "clamp")
        assert {h.kind for h in holes} == {"clearance", "nut-pocket"}
        assert set(result.features) == {h.name for h in holes}
        assert any("clearance" in name for name in result.features)
        assert any("nut-pocket" in name for name in result.features)

        expected_removed = sum(_hole_volume(h) for h in holes)
        expected_after = result.volume_before_m3 - expected_removed
        tol = 0.01 * result.volume_before_m3
        assert abs(result.volume_after_m3 - expected_after) <= tol
        assert not any(f.rule == "net_empty" for f in result.findings)

    def test_unrealized_block_has_no_printed_solid(
        self, handler: SeHandler, hub: Hub
    ) -> None:
        screw_slug = _mint_slug(hub, "iso-10642", "M4x12")
        handler.put(id="print2-solid-unrealized", text=_seat_clamp(screw_slug))
        tree = _load(handler, "print2-solid-unrealized")
        # fdm-mode, never realize()'d — no cad binding yet.
        assert (
            printsolid.printed_solid(tree, "clamp", cad_store_reader=handler.store)
            is None
        )

    def test_purchase_bound_block_has_no_printed_solid(
        self, handler: SeHandler, hub: Hub
    ) -> None:
        screw_slug = _mint_slug(hub, "iso-10642", "M4x12")
        handler.put(id="print2-solid-purchase", text=_seat_clamp(screw_slug))
        tree = _load(handler, "print2-solid-purchase")
        # "bolt" is purchase-mode, bound_kind='component' — bought, not
        # printed, whatever its mode says.
        assert tree.blocks["bolt"].bound_kind == "component"
        assert (
            printsolid.printed_solid(tree, "bolt", cad_store_reader=handler.store)
            is None
        )

    def test_net_empty_when_a_cut_consumes_the_whole_body(
        self, handler: SeHandler, hub: Hub
    ) -> None:
        screw_slug = _mint_slug(hub, "iso-10642", "M4x12")
        payload: dict[str, Any] = json.loads(_seat_clamp(screw_slug))
        for op in payload["ops"]:
            if op.get("op") == "add_block" and op.get("name") == "clamp":
                # Shrunk to well under the M4 clearance-hole diameter (and
                # the M4 nut's across-flats) in x/y, same axis-centred
                # pose as the fixture — the stamped holes consume the
                # whole footprint.
                op["envelope"] = "box:w0.003d0.003h0.012"
        handler.put(id="print2-solid-net-empty", text=json.dumps(payload))
        handler.edit(
            id="print2-solid-net-empty",
            ops=[{"op": "realize", "block": "clamp", "mode": "fdm/pla"}],
        )
        tree = _load(handler, "print2-solid-net-empty")
        result = printsolid.printed_solid(tree, "clamp", cad_store_reader=handler.store)
        assert result is not None
        assert result.volume_after_m3 <= 0.0
        assert any(f.rule == "net_empty" for f in result.findings)

    def test_a_hole_that_cannot_be_cut_is_an_error_finding(
        self, handler: SeHandler, hub: Hub, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stamped hole the solid does not carry is never dropped
        silently — the part would leave without a screw hole (pre-ship
        review finding)."""
        from dataclasses import replace

        screw_slug = _mint_slug(hub, "iso-10642", "M4x12")
        handler.put(id="print2-solid-notcut", text=_seat_clamp(screw_slug))
        handler.edit(
            id="print2-solid-notcut",
            ops=[{"op": "realize", "block": "clamp", "mode": "fdm/pla"}],
        )
        tree = _load(handler, "print2-solid-notcut")
        real = se_fasten.features_for(tree, "clamp")
        assert real
        broken = [replace(real[0], diameter_m=0.0), *real[1:]]
        monkeypatch.setattr(
            printsolid.se_fasten, "features_for", lambda *_a, **_k: broken
        )
        result = printsolid.printed_solid(tree, "clamp", cad_store_reader=handler.store)
        assert result is not None
        not_cut = [f for f in result.findings if f.rule == "feature_not_cut"]
        assert len(not_cut) == 1 and not_cut[0].severity == "error"
        assert real[0].name in not_cut[0].detail
        assert real[0].name not in result.features
        assert len(result.features) == len(real) - 1

    def test_mode_scale_mismatch_on_a_nanoscale_fdm_block(
        self, handler: SeHandler
    ) -> None:
        handler.put(
            id="print2-solid-nano",
            text=json.dumps(
                {
                    "ops": [
                        {
                            "op": "add_block",
                            "name": "nano",
                            "envelope": "box:w5e-9d5e-9h5e-9",
                        }
                    ]
                }
            ),
        )
        handler.edit(
            id="print2-solid-nano",
            ops=[{"op": "realize", "block": "nano", "mode": "fdm/pla"}],
        )
        tree = _load(handler, "print2-solid-nano")
        result = printsolid.printed_solid(tree, "nano", cad_store_reader=handler.store)
        assert result is not None
        assert any(f.rule == "mode_scale_mismatch" for f in result.findings)


class TestAbstractJoints:
    def test_screw_with_no_fastener_named_is_abstract(self) -> None:
        tree = SeTree()
        apply_ops(
            tree,
            [
                {"op": "add_block", "name": "a", "envelope": "box:w0.01d0.01h0.01"},
                {
                    "op": "add_block",
                    "name": "b",
                    "envelope": "box:w0.01d0.01h0.01",
                    "pose": "[0 0 0.01] m",
                },
                {"op": "add_port", "block": "a", "name": "top"},
                {"op": "add_port", "block": "b", "name": "bottom"},
                {
                    "op": "connect",
                    "a": "a.top",
                    "b": "b.bottom",
                    "joint": {"class": "rigid", "mechanism": "screw"},
                },
            ],
        )
        found = se_fasten.abstract_joints(tree)
        assert len(found) == 1
        connect, mechanism = found[0]
        assert mechanism == "screw"
        assert {connect.a_block, connect.b_block} == {"a", "b"}

    def test_unbound_fastener_is_abstract(self, handler: SeHandler, hub: Hub) -> None:
        screw_slug = _mint_slug(hub, "iso-10642", "M4x12")
        payload = json.loads(_seat_clamp(screw_slug))
        unbound_ops = [op for op in payload["ops"] if op.get("op") != "set_binding"]
        handler.put(id="print2-abstract-unbound", text=json.dumps({"ops": unbound_ops}))
        tree_unbound = _load(handler, "print2-abstract-unbound")
        found = se_fasten.abstract_joints(tree_unbound)
        assert len(found) == 1
        assert found[0][1] == "screw"

    def test_naming_the_real_fastener_clears_it(
        self, handler: SeHandler, hub: Hub
    ) -> None:
        screw_slug = _mint_slug(hub, "iso-10642", "M4x12")
        handler.put(id="print2-abstract-bound", text=_seat_clamp(screw_slug))
        tree_bound = _load(handler, "print2-abstract-bound")
        assert se_fasten.abstract_joints(tree_bound) == []


class TestMultiComponentCuts:
    """gr344816: a hole is cut from the component it lands in, and a hole
    that lands in no component is a ``feature_not_cut`` finding — never a
    cut applied to ``components[0]`` that the union then re-fills."""

    @staticmethod
    def _two_boxes() -> CadDesign:
        # Two 20 mm cubes: ``left`` centred on the origin, ``right`` 50 mm
        # along +x — well apart, so a hole can only meet one of them.
        spec = SceneSpec(
            nodes=[
                NodeSpec(
                    name="l", op="add", config="box:w0.02d0.02h0.02", component="left"
                ),
                NodeSpec(
                    name="r",
                    op="add",
                    config="box:w0.02d0.02h0.02",
                    component="right",
                    loc=(0.05, 0.0, 0.0),
                ),
            ],
            components=["left", "right"],
        )
        return build_design(spec)

    @staticmethod
    def _hole(name: str, x: float) -> se_fasten.Hole:
        # 4 mm through hole down -z, entering at the cube's top face (z=h).
        return se_fasten.Hole(
            name=name,
            block="asm",
            kind="clearance",
            diameter_m=0.004,
            depth_m=0.02,
            origin=[x, 0.0, 0.02],
            axis=[0.0, 0.0, -1.0],
            through=True,
        )

    def test_a_hole_in_the_second_component_is_cut_from_it(self) -> None:
        design = self._two_boxes()
        before_right = cad_bulk.volume(design, component="right").volume
        before_left = cad_bulk.volume(design, component="left").volume
        findings: list[ValidationIssue] = []
        nodes, names, cut_any = printsolid._apply_cuts(
            design, "asm", [self._hole("h-right", 0.05)], identity(), findings
        )
        assert cut_any and names == ["h-right"] and findings == []
        assert [n.component for n in nodes] == ["right"]
        removed = before_right - cad_bulk.volume(design, component="right").volume
        assert removed == pytest.approx(math.pi * 0.002**2 * 0.02, rel=0.02)
        assert cad_bulk.volume(design, component="left").volume == pytest.approx(
            before_left
        )

    def test_a_hole_spanning_two_parts_cuts_both_with_unique_node_names(
        self,
    ) -> None:
        """A fastener through two mated parts: the tool removes material
        from both, both get a cut node, and the node names stay unique
        (SceneSpec's parser refuses duplicates)."""
        spec = SceneSpec(
            nodes=[
                NodeSpec(
                    name="l", op="add", config="box:w0.02d0.02h0.02", component="left"
                ),
                NodeSpec(
                    name="r",
                    op="add",
                    config="box:w0.02d0.02h0.02",
                    component="right",
                    loc=(0.02, 0.0, 0.0),  # faces touching at x = 0.01
                ),
            ],
            components=["left", "right"],
        )
        design = build_design(spec)
        before = {
            c: cad_bulk.volume(design, component=c).volume for c in ("left", "right")
        }
        hole = se_fasten.Hole(
            name="bolt-through",
            block="asm",
            kind="clearance",
            diameter_m=0.004,
            depth_m=0.04,
            origin=[-0.01, 0.0, 0.01],
            axis=[1.0, 0.0, 0.0],
            through=True,
        )
        findings: list[ValidationIssue] = []
        nodes, names, cut_any = printsolid._apply_cuts(
            design, "asm", [hole], identity(), findings
        )
        assert cut_any and names == ["bolt-through"] and findings == []
        assert sorted(n.component for n in nodes) == ["left", "right"]
        assert len({n.name for n in nodes}) == 2
        for c in ("left", "right"):
            removed = before[c] - cad_bulk.volume(design, component=c).volume
            assert removed == pytest.approx(math.pi * 0.002**2 * 0.02, rel=0.02)

    def test_a_hole_in_air_is_a_feature_not_cut(self) -> None:
        design = self._two_boxes()
        before = cad_bulk.volume(design).volume
        findings: list[ValidationIssue] = []
        nodes, names, cut_any = printsolid._apply_cuts(
            design, "asm", [self._hole("h-air", 0.025)], identity(), findings
        )
        assert not cut_any and nodes == [] and names == []
        (finding,) = findings
        assert finding.rule == "feature_not_cut"
        assert "cuts air" in finding.detail and "'h-air'" in finding.detail
        assert cad_bulk.volume(design).volume == pytest.approx(before)

    def test_a_hole_the_cad_already_carries_is_an_info_note(self) -> None:
        """gr525812 / fasten-help §5: the authored cad carries the stamped
        holes pre-cut, so the void probe reads ~0 because the hole is
        THERE — material standing just outside the tool's radial wall is
        the witness, and the finding is an info note, not
        ``feature_not_cut``."""
        design = self._two_boxes()
        # A blind hole down -z into `right`'s top face — stamped once, so
        # the bound cad carries the void exactly as §5 prescribes.
        hole = se_fasten.Hole(
            name="h-precut",
            block="asm",
            kind="clearance",
            diameter_m=0.004,
            depth_m=0.010,
            origin=[0.05, 0.0, 0.02],
            axis=[0.0, 0.0, -1.0],
        )
        first: list[ValidationIssue] = []
        printsolid._apply_cuts(design, "asm", [hole], identity(), first)
        assert first == []
        findings: list[ValidationIssue] = []
        nodes, names, cut_any = printsolid._apply_cuts(
            design, "asm", [hole], identity(), findings
        )
        (finding,) = findings
        assert finding.rule == "feature_already_cut"
        assert finding.severity == "info"
        assert names == ["h-precut"] and cut_any
        assert [n.component for n in nodes] == ["right"]

    def test_a_tool_in_air_next_to_a_wall_is_not_already_cut(self) -> None:
        """The review case: a fixed shell plus "any material" let a tool
        standing in air beside an unrelated wall pass as already-cut —
        material on one or two quadrants is a wall nearby, not the wall
        around a void."""
        design = self._two_boxes()
        # Stand diagonally outside right's corner (x=.04, y=.01).
        # The corner is 2.121 mm away: the 2 mm cutter is wholly in air,
        # but the 2.5 mm shell meets one quadrant. The cutter AABB still
        # overlaps right, so this reaches the quadrant gate. Moving far
        # enough along x alone to clear the wall would miss its AABB.
        hole = se_fasten.Hole(
            name="h-beside-wall",
            block="asm",
            kind="clearance",
            diameter_m=0.004,
            depth_m=0.02,
            origin=[0.0385, 0.0115, 0.02],
            axis=[0.0, 0.0, -1.0],
        )
        corner_distance = math.hypot(0.04 - hole.origin[0], hole.origin[1] - 0.01)
        radius = hole.diameter_m / 2.0
        assert radius < corner_distance < radius + printsolid._CUT_SHELL_M
        findings: list[ValidationIssue] = []
        nodes, names, cut_any = printsolid._apply_cuts(
            design, "asm", [hole], identity(), findings
        )
        assert not cut_any and nodes == [] and names == []
        (finding,) = findings
        assert finding.rule == "feature_not_cut"
        assert finding.severity == "error"

    @pytest.mark.parametrize(
        "missing_half",
        ["near", "far", None],
        ids=["far-wall-only", "near-wall-only", "full-wall"],
    )
    def test_a_precut_hole_needs_wall_in_both_depth_halves(
        self, missing_half: str | None
    ) -> None:
        """A zero-volume cutter and a full-depth component bounding box
        do not prove the stamped hole has walls along its whole depth."""
        design = self._two_boxes()
        hole = self._hole("h-precut-depth", 0.05)
        first: list[ValidationIssue] = []
        printsolid._apply_cuts(design, "asm", [hole], identity(), first)
        assert first == []
        if missing_half is not None:
            # Open one depth half to Ø8, well beyond the Ø4 tool's thin
            # wall shell. The outer box still spans the full 20 mm depth;
            # the tool body stays empty in BOTH halves of the feature.
            relief = se_fasten.Hole(
                name="h-depth-relief",
                block="asm",
                kind="clearance",
                diameter_m=0.008,
                depth_m=0.010,
                origin=[0.05, 0.0, 0.02 if missing_half == "near" else 0.01],
                axis=[0.0, 0.0, -1.0],
            )
            relief_findings: list[ValidationIssue] = []
            printsolid._apply_cuts(design, "asm", [relief], identity(), relief_findings)
            assert relief_findings == []
        before = cad_bulk.volume(design, component="right").volume
        findings: list[ValidationIssue] = []
        nodes, names, cut_any = printsolid._apply_cuts(
            design, "asm", [hole], identity(), findings
        )
        (finding,) = findings
        if missing_half is None:
            assert finding.rule == "feature_already_cut"
            assert finding.severity == "info"
            assert cut_any and names == [hole.name]
            assert [node.component for node in nodes] == ["right"]
        else:
            assert finding.rule == "feature_not_cut"
            assert finding.severity == "error"
            assert not cut_any and names == [] and nodes == []
        assert cad_bulk.volume(design, component="right").volume == pytest.approx(
            before
        )

    def test_an_oversized_existing_hole_is_a_diameter_mismatch(self) -> None:
        """A Ø6 void where a Ø4 hole was stamped: the tool sits inside
        the bigger hole, so nothing is removed — but the void is NOT the
        stamped feature, and the error has to say so with both
        diameters."""
        design = self._two_boxes()
        bigger = se_fasten.Hole(
            name="h-oversize",
            block="asm",
            kind="clearance",
            diameter_m=0.006,
            depth_m=0.010,
            origin=[0.05, 0.0, 0.02],
            axis=[0.0, 0.0, -1.0],
        )
        first: list[ValidationIssue] = []
        printsolid._apply_cuts(design, "asm", [bigger], identity(), first)
        assert first == []
        stamped = se_fasten.Hole(
            name="h-stamped",
            block="asm",
            kind="clearance",
            diameter_m=0.004,
            depth_m=0.010,
            origin=[0.05, 0.0, 0.02],
            axis=[0.0, 0.0, -1.0],
        )
        findings: list[ValidationIssue] = []
        nodes, names, cut_any = printsolid._apply_cuts(
            design, "asm", [stamped], identity(), findings
        )
        assert not cut_any and names == []
        (finding,) = findings
        assert finding.rule == "feature_not_cut"
        assert "diameter mismatch" in finding.detail
        assert "Ø6" in finding.detail and "Ø4" in finding.detail

    def test_blocked_axis_skips_wall_probe_construction_and_volume(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        design = self._two_boxes()
        hole = self._hole("h-blocked-axis", 0.05)
        xform, _, _ = printsolid._cut_placement(hole, identity())
        cutter = design.prim("tool", cad_dsl.build_config("cyl:r0.002h0.02"), xform)
        before = set(design.instances)

        def forbidden(*args: Any, **kwargs: Any) -> Any:
            pytest.fail("a blocked axis must reject before building/evaluating probes")

        monkeypatch.setattr(printsolid, "_quadrant_probes", forbidden)
        monkeypatch.setattr(cad_bulk, "volume", forbidden)
        witnessed, why = printsolid._wall_around_void(
            design, hole, cutter, xform, ["right"]
        )
        assert witnessed == []
        assert why is not None and "shallower" in why
        assert set(design.instances) == before

    def test_hex_pocket_mismatch_reports_the_compared_inradius(self) -> None:
        design = self._two_boxes()
        bigger = replace(self._hole("h-hex-oversize", 0.05), diameter_m=0.012)
        first: list[ValidationIssue] = []
        printsolid._apply_cuts(design, "asm", [bigger], identity(), first)
        assert first == []
        stamped = se_fasten.Hole(
            name="h-hex-stamped",
            block="asm",
            kind="nut-pocket",
            diameter_m=0.004,
            across_flats_m=0.006,
            depth_m=0.02,
            origin=[0.05, 0.0, 0.02],
            axis=[0.0, 0.0, -1.0],
        )
        findings: list[ValidationIssue] = []
        nodes, names, cut_any = printsolid._apply_cuts(
            design, "asm", [stamped], identity(), findings
        )
        assert not cut_any and nodes == [] and names == []
        (finding,) = findings
        assert finding.rule == "feature_not_cut"
        assert "sampled void radius is 6.00 mm" in finding.detail
        assert "stamped inradius 3.00 mm" in finding.detail
        assert "radius mismatch" in finding.detail

    @pytest.mark.parametrize(
        "volumes",
        [(0.0, 0.0), (1.0, 0.0, 1.0, 0.0), (1.0, 1.0, 0.0, 0.0)],
        ids=["two-near-misses", "two-far-misses", "wall-then-two-misses"],
    )
    def test_two_missed_quadrants_stop_volume_work(
        self, monkeypatch: pytest.MonkeyPatch, volumes: tuple[float, ...]
    ) -> None:
        design = self._two_boxes()
        hole = self._hole("h-probe-budget", 0.05)
        xform, _, _ = printsolid._cut_placement(hole, identity())
        probes = printsolid._quadrant_probes(design, hole, 0.002, 0.0005, xform)
        calls = 0

        def measured(*args: Any, **kwargs: Any) -> SimpleNamespace:
            nonlocal calls
            assert calls < len(volumes), "evaluated a quadrant after two misses"
            volume = volumes[calls]
            calls += 1
            return SimpleNamespace(volume=volume)

        monkeypatch.setattr(cad_bulk, "volume", measured)
        assert (
            printsolid._quadrant_walls(design, design.components["right"], probes) < 3
        )
        assert calls == len(volumes)

    def test_wall_probe_geometry_is_shared_across_components(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        design = self._two_boxes()
        hole = self._hole("h-shared-probes", 0.05)
        xform, _, _ = printsolid._cut_placement(hole, identity())
        cutter = design.prim("tool", cad_dsl.build_config("cyl:r0.002h0.02"), xform)
        ring = design.subtract(design.components["right"], cutter)
        # Two separately named components carry the same open bore. This
        # checks probe allocation independently of their wall quadrature.
        design.components["right"] = ring
        design.components["right-copy"] = ring
        before = set(design.instances)
        monkeypatch.setattr(
            cad_bulk, "volume", lambda *args, **kwargs: SimpleNamespace(volume=1.0)
        )
        witnessed, why = printsolid._wall_around_void(
            design, hole, cutter, xform, ["right", "right-copy"]
        )
        assert witnessed == ["right", "right-copy"] and why is None
        labels = [
            instance.label
            for iid, instance in design.instances.items()
            if iid not in before
        ]
        # One shell, two depth slabs and four quadrant boxes serve BOTH
        # components; duplicate labels would allocate the probes twice.
        assert len(labels) == len(set(labels)) == 7
