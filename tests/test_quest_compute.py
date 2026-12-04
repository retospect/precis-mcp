"""Tests for quest compute dispatch + the Pareto frontier — slice 4b.

Covers the pure Pareto logic (:mod:`precis.quest.frontier`), candidate
`structure` creation + content-addressing + `serves`/`candidate` wiring, the
harvest path (converged runs → `result` entries, idempotent; failed relax job →
`ruled-out`), and the tick's proposal handling (logged as hypotheses; compute
opt-in). Real relax dispatch is monkeypatched so no GPU compute runs. Runs
against real PG (the ``store`` fixture).
"""

from __future__ import annotations

import importlib.metadata
import json
import math
import re
from types import SimpleNamespace
from typing import Any, Self
from uuid import uuid4

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers.quest import QuestHandler
from precis.handlers.structure import StructureHandler
from precis.quest import atomcost as atomcost_mod
from precis.quest import compute as compute_mod
from precis.quest.correction_policy import correction_policy
from precis.quest.frontier import (
    Candidate,
    ProvisionalCandidate,
    _apply_rubric_composite,
    _candidate_from_structure,
    _provisional_reasons,
    _rubric_composite_for,
    apply_network_demotion,
    better_arrow_for,
    build_frontier_scatter,
    current_network_basis,
    pareto_split,
    quest_frontier,
    render_frontier_tree,
    viridis_color,
)
from precis.quest.tick import run_quest_tick
from precis.store import Tag
from precis.structure import preflight as preflight_mod
from tests._autocatpath import needs_engine
from tests.test_pathway_correction_basis import valid_corrections


def _mk_quest(store: Any, text: str) -> int:
    resp = QuestHandler(hub=Hub(store=store)).put(text=text)
    m = re.search(r"\bqu(\d+)\b", resp.body)
    assert m is not None, resp.body
    return int(m.group(1))


def _fake_dispatch(payload: dict[str, Any]) -> Any:
    def _d(_req: Any) -> Any:
        return SimpleNamespace(data=payload, text="", error=None, cost_usd=0.01)

    return _d


#: What dispatch_autocatpath returns when every route node's ssh_node lane is
#: retired (gr495691); built from the module's own marker so the two can't drift.
_NO_LIVE_LANE_NOTE = (
    f"autocatpath refused for st-x: {compute_mod._NO_LIVE_LANE} (node-a: "
    "retired). next: other gpu hosts advertised in resource_slots: node-b"
)

_SPEC = {
    "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
    "ops": [{"op": "add_atom", "element": "Fe", "frac": [0.0, 0.0, 0.5]}],
}


# ── pure Pareto ───────────────────────────────────────────────────────


_SURFACE_CTX: dict[str, Any] = {
    "bep_flux_share": 0.8,
    "q_over_k": 0.01,
    "mari": "NO@fcc",
    "poisoned": "yes",
    "surface_holders": "CO, H",
    "kinetics_method": "chain",
}


class TestPareto:
    def test_lower_energy_dominates(self) -> None:
        a = Candidate(1, "st1", "A", {"energy": -10.0}, True)
        b = Candidate(2, "st2", "B", {"energy": -5.0}, True)
        fr = pareto_split([a, b], [("energy", "min")])
        assert [c.ref_id for c in fr.frontier] == [1]
        assert [c.ref_id for c in fr.dominated] == [2]

    def test_two_objectives_tradeoff_both_on_front(self) -> None:
        # a: lower energy, higher force; b: higher energy, lower force → neither
        # dominates (a trade-off), both on the frontier.
        a = Candidate(1, "st1", "A", {"energy": -10.0, "max_force": 0.9}, True)
        b = Candidate(2, "st2", "B", {"energy": -5.0, "max_force": 0.1}, True)
        fr = pareto_split([a, b], [("energy", "min"), ("max_force", "min")])
        assert len(fr.frontier) == 2 and not fr.dominated

    def test_unconverged_is_unevaluated(self) -> None:
        a = Candidate(1, "st1", "A", {}, False)
        fr = pareto_split([a], [("energy", "min")])
        assert fr.unevaluated and not fr.frontier


class TestParetoOptionalAxes:
    """``pareto_split(..., optional={...})`` — an axis only a later ladder
    tier can measure (``P_side`` at neb: pruned competitor barriers) must not
    keep every candidate unevaluated; a missing optional value scores worst
    on that axis and the candidate still competes on the rest."""

    _OBJ = [("span", "min"), ("P_side", "min")]

    def test_missing_optional_axis_is_still_evaluated(self) -> None:
        a = Candidate(1, "st1", "A", {"span": 1.0}, True)
        fr = pareto_split([a], self._OBJ, optional=frozenset({"P_side"}))
        assert [c.ref_id for c in fr.frontier] == [1]
        assert not fr.unevaluated

    def test_missing_required_axis_stays_unevaluated(self) -> None:
        a = Candidate(1, "st1", "A", {"span": 1.0}, True)
        fr = pareto_split([a], self._OBJ)  # strict: P_side required
        assert fr.unevaluated and not fr.frontier

    def test_real_value_beats_missing_optional_on_that_axis(self) -> None:
        # equal span; b has a measured P_side, a has none → b dominates a
        a = Candidate(1, "st1", "A", {"span": 1.0}, True)
        b = Candidate(2, "st2", "B", {"span": 1.0, "P_side": 0.2}, True)
        fr = pareto_split([a, b], self._OBJ, optional=frozenset({"P_side"}))
        assert [c.ref_id for c in fr.frontier] == [2]
        assert [c.ref_id for c in fr.dominated] == [1]

    def test_better_span_without_optional_still_makes_the_frontier(self) -> None:
        # a wins on span, b wins on P_side (a has none) → a genuine tradeoff
        a = Candidate(1, "st1", "A", {"span": 0.5}, True)
        b = Candidate(2, "st2", "B", {"span": 1.0, "P_side": 0.2}, True)
        fr = pareto_split([a, b], self._OBJ, optional=frozenset({"P_side"}))
        assert {c.ref_id for c in fr.frontier} == {1, 2}

    def test_two_missing_optional_tie_on_that_axis(self) -> None:
        a = Candidate(1, "st1", "A", {"span": 0.5}, True)
        b = Candidate(2, "st2", "B", {"span": 1.0}, True)
        fr = pareto_split([a, b], self._OBJ, optional=frozenset({"P_side"}))
        assert [c.ref_id for c in fr.frontier] == [1]
        assert [c.ref_id for c in fr.dominated] == [2]

    def test_max_sense_missing_optional_scores_minus_inf(self) -> None:
        obj = [("span", "min"), ("margin", "max")]
        a = Candidate(1, "st1", "A", {"span": 1.0}, True)
        b = Candidate(2, "st2", "B", {"span": 1.0, "margin": -3.0}, True)
        fr = pareto_split([a, b], obj, optional=frozenset({"margin"}))
        assert [c.ref_id for c in fr.frontier] == [2]

    def test_quest_frontier_reads_optional_flag_from_rubric(self, store: Any) -> None:
        from precis.quest.frontier import quest_frontier

        qid = _mk_quest(store, "A striving")
        store.stamp_ref_meta(
            qid,
            {
                "rubric_objectives": [
                    {"key": "energy", "sense": "min"},
                    {"key": "P_side", "sense": "min", "optional": True},
                ]
            },
        )
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=5,
            max_disp=0.0,
            energy=-5.0,
        )
        fr = quest_frontier(store, qid)
        assert [c.ref_id for c in fr.frontier] == [sid]
        # flip the flag off → the same candidate is unevaluated (P_side required)
        store.stamp_ref_meta(
            qid,
            {
                "rubric_objectives": [
                    {"key": "energy", "sense": "min"},
                    {"key": "P_side", "sense": "min"},
                ]
            },
        )
        fr = quest_frontier(store, qid)
        # not confirmed: it lands in the provisional bucket (measured on one
        # declared axis, missing another), never on the confirmed frontier
        assert fr.frontier == []
        assert fr.dominated == []
        assert sid not in {c.ref_id for c in fr.frontier}


# ── frontier scatter — Cycle C J4 (quest hub v2) ────────────────────────


class TestFrontierScatter:
    def test_points_map_to_expected_coords(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9, "energy": -10.0}, True)
        scatter = build_frontier_scatter([a, b])
        assert scatter is not None
        assert len(scatter.points) == 2
        by_id = {p["ref_id"]: p for p in scatter.points}
        assert by_id[1]["cx"] == 93.33
        assert by_id[1]["cy"] == 373.33
        assert by_id[2]["cx"] == 666.67
        assert by_id[2]["cy"] == 66.67
        assert scatter.x_min == 0.3 and scatter.x_max == 0.9
        assert scatter.y_min == -20.0 and scatter.y_max == -10.0

    def test_zero_candidates_is_none(self) -> None:
        assert build_frontier_scatter([]) is None

    def test_one_plottable_candidate_is_none(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        assert build_frontier_scatter([a]) is None

    def test_missing_measure_candidate_excluded(self) -> None:
        # b is missing the y measure (`energy`) — not comparable ⇒ not
        # plottable, mirroring `_dominates`'s own "missing ⇒ not comparable"
        # rule. Only 1 remains plottable ⇒ below the 2-point floor ⇒ None.
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9}, True)
        assert build_frontier_scatter([a, b]) is None

    def test_missing_measure_candidate_excluded_but_others_plot(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9, "energy": -10.0}, True)
        c = Candidate(3, "st3", "C", {"barrier": 0.5}, True)  # no `energy`
        scatter = build_frontier_scatter([a, b, c])
        assert scatter is not None
        assert {p["ref_id"] for p in scatter.points} == {1, 2}

    def test_all_equal_x_axis_no_divide_by_zero(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.5, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.5, "energy": -10.0}, True)
        scatter = build_frontier_scatter([a, b])
        assert scatter is not None
        cxs = {p["cx"] for p in scatter.points}
        # Both share x=0.5 → both land at the same, finite x pixel.
        assert len(cxs) == 1
        assert all(0.0 <= p["cx"] <= scatter.width for p in scatter.points)

    def test_all_equal_y_axis_no_divide_by_zero(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -15.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9, "energy": -15.0}, True)
        scatter = build_frontier_scatter([a, b])
        assert scatter is not None
        cys = {p["cy"] for p in scatter.points}
        assert len(cys) == 1
        assert all(0.0 <= p["cy"] <= scatter.height for p in scatter.points)

    def test_open_url_for_stamps_per_point(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9, "energy": -10.0}, True)
        scatter = build_frontier_scatter(
            [a, b], open_url_for=lambda c: f"/refs/structure/{c.ref_id}"
        )
        assert scatter is not None
        urls = {p["ref_id"]: p["open_url"] for p in scatter.points}
        assert urls == {1: "/refs/structure/1", 2: "/refs/structure/2"}

    def test_converged_flag_carried(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9, "energy": -10.0}, False)
        scatter = build_frontier_scatter([a, b])
        assert scatter is not None
        conv = {p["ref_id"]: p["converged"] for p in scatter.points}
        assert conv == {1: True, 2: False}

    def test_provisional_points_plot_alongside_confirmed_marked_distinctly(
        self,
    ) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        untrusted_cand = Candidate(
            2, "st2", "B", {}, True, flags={"barrier_trusted": False}
        )
        pc = ProvisionalCandidate(
            candidate=untrusted_cand,
            measures={"barrier": 0.5, "energy": -12.0},
            untrusted_keys=frozenset({"barrier"}),
            reasons=["barrier untrusted: adsorbate detached"],
            on_frontier=True,
        )
        scatter = build_frontier_scatter([a], provisional=[pc])
        assert scatter is not None
        by_id = {p["ref_id"]: p for p in scatter.points}
        assert by_id[1]["band"] == "confirmed"
        assert by_id[2]["band"] == "provisional"
        assert by_id[2]["untrusted"] is True
        assert by_id[2]["on_frontier"] is True
        assert by_id[2]["reasons"] == ["barrier untrusted: adsorbate detached"]
        # the shared axis range spans BOTH confirmed and provisional points
        assert scatter.x_max == 0.5
        assert scatter.y_min == -20.0

    def test_viewport_widens_axis_range(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9, "energy": -10.0}, True)
        plain = build_frontier_scatter([a, b])
        widened = build_frontier_scatter([a, b], viewport={"barrier": (0.0, 2.0)})
        assert plain is not None and widened is not None
        # only the x axis (barrier) was pinned — the y (energy) pixel
        # positions are unaffected by a viewport naming the other axis.
        assert {p["cx"] for p in widened.points} != {p["cx"] for p in plain.points}
        assert {p["cy"] for p in widened.points} == {p["cy"] for p in plain.points}
        assert all(0.0 <= p["cx"] <= widened.width for p in widened.points)

    def test_viewport_malformed_entry_ignored(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9, "energy": -10.0}, True)
        plain = build_frontier_scatter([a, b])
        with_bad = build_frontier_scatter(
            [a, b],
            viewport={"barrier": "not-a-tuple"},  # type: ignore[dict-item]
        )
        assert plain is not None and with_bad is not None
        assert {p["cx"] for p in with_bad.points} == {p["cx"] for p in plain.points}

    def test_viewport_missing_measure_key_leaves_range_untouched(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9, "energy": -10.0}, True)
        plain = build_frontier_scatter([a, b])
        with_vp = build_frontier_scatter([a, b], viewport={})
        assert plain is not None and with_vp is not None
        assert {p["cx"] for p in with_vp.points} == {p["cx"] for p in plain.points}
        assert {p["cy"] for p in with_vp.points} == {p["cy"] for p in plain.points}

    def test_extra_measures_and_rate_readout_in_point_dict(self) -> None:
        a = Candidate(
            1,
            "st1",
            "A",
            {"log_tof": 2.0, "atom_cost": 1.0, "selectivity_margin": 0.4},
            True,
        )
        b = Candidate(
            2,
            "st2",
            "B",
            {"log_tof": 1.0, "atom_cost": 0.5, "selectivity_margin": 0.1},
            True,
        )
        scatter = build_frontier_scatter(
            [a, b],
            x_measure="log_tof",
            y_measure="atom_cost",
            objectives=[
                ("log_tof", "max"),
                ("atom_cost", "min"),
                ("selectivity_margin", "max"),
            ],
        )
        assert scatter is not None
        by_id = {p["ref_id"]: p for p in scatter.points}
        assert by_id[1]["extra_measures"] == [
            {
                "key": "selectivity_margin",
                "label": "Selectivity margin (eV)",
                "value": "0.4",
            }
        ]
        # atom_cost(1.0) - log_tof(2.0)
        assert by_id[1]["rate_readout"] == "-1"

    def test_extra_measures_and_rate_readout_default_empty(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9, "energy": -10.0}, True)
        scatter = build_frontier_scatter([a, b])
        assert scatter is not None
        assert all(p["rate_readout"] is None for p in scatter.points)
        assert all(p["extra_measures"] == [] for p in scatter.points)

    def test_x_y_better_set_from_objective_senses(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9, "energy": -10.0}, True)
        scatter = build_frontier_scatter(
            [a, b], objectives=[("barrier", "min"), ("energy", "max")]
        )
        assert scatter is not None
        assert scatter.x_better == "← better"  # barrier plotted on x, sense=min
        assert scatter.y_better == "↑ better"  # energy plotted on y, sense=max

    def test_x_y_better_empty_when_axis_not_a_declared_objective(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9, "energy": -10.0}, True)
        # neither plotted axis (barrier/energy) is a declared objective here
        scatter = build_frontier_scatter([a, b], objectives=[("log_tof", "max")])
        assert scatter is not None
        assert scatter.x_better == "" and scatter.y_better == ""

    def test_x_y_better_default_empty_no_objectives(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9, "energy": -10.0}, True)
        scatter = build_frontier_scatter([a, b])
        assert scatter is not None
        assert scatter.x_better == "" and scatter.y_better == ""

    def test_params_stamped_on_confirmed_and_provisional_points(self) -> None:
        a = Candidate(
            1,
            "st1",
            "A",
            {"barrier": 0.3, "energy": -20.0},
            True,
            params={"temp": 450.5, "metal": "Fe"},
        )
        untrusted_cand = Candidate(
            2,
            "st2",
            "B",
            {},
            True,
            flags={"barrier_trusted": False},
            params={"temp": 600.0},
        )
        pc = ProvisionalCandidate(
            candidate=untrusted_cand,
            measures={"barrier": 0.5, "energy": -12.0},
            untrusted_keys=frozenset({"barrier"}),
            reasons=["barrier untrusted"],
        )
        scatter = build_frontier_scatter([a], provisional=[pc])
        assert scatter is not None
        by_id = {p["ref_id"]: p for p in scatter.points}
        assert by_id[1]["params"] == [
            {"key": "temp", "value": "450.5"},
            {"key": "metal", "value": "Fe"},
        ]
        assert by_id[2]["params"] == [{"key": "temp", "value": "600"}]

    def test_params_empty_list_when_no_params(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9, "energy": -10.0}, True)
        scatter = build_frontier_scatter([a, b])
        assert scatter is not None
        assert all(p["params"] == [] for p in scatter.points)

    def test_z_coloring_stamps_z_and_color_only_on_points_with_a_value(
        self,
    ) -> None:
        a = Candidate(
            1, "st1", "A", {"barrier": 0.3, "energy": -20.0, "log_tof": 1.0}, True
        )
        b = Candidate(
            2, "st2", "B", {"barrier": 0.9, "energy": -10.0, "log_tof": 3.0}, True
        )
        c = Candidate(3, "st3", "C", {"barrier": 0.5, "energy": -15.0}, True)
        scatter = build_frontier_scatter(
            [a, b, c], z_measure="log_tof", z_label="log TOF"
        )
        assert scatter is not None
        by_id = {p["ref_id"]: p for p in scatter.points}
        assert by_id[1]["z"] == 1.0 and "color" in by_id[1]
        assert by_id[2]["z"] == 3.0 and "color" in by_id[2]
        # candidate C has no log_tof measure — neither key stamped
        assert "z" not in by_id[3] and "color" not in by_id[3]
        # min z (a) gets the first Viridis stop, max z (b) the last
        assert by_id[1]["color"] == "#440154"
        assert by_id[2]["color"] == "#fde725"
        assert scatter.z_key == "log_tof"
        assert scatter.z_label == "log TOF"
        assert scatter.z_min == 1.0 and scatter.z_max == 3.0
        assert scatter.z_stops[0] == "#440154" and scatter.z_stops[-1] == "#fde725"

    def test_no_z_measure_leaves_fields_default_and_no_color_key(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9, "energy": -10.0}, True)
        scatter = build_frontier_scatter([a, b])
        assert scatter is not None
        assert scatter.z_key is None
        assert scatter.z_label == ""
        assert scatter.z_min is None and scatter.z_max is None
        assert scatter.z_stops == []
        assert all("color" not in p and "z" not in p for p in scatter.points)


class TestFrontierContour:
    """Filled-contour underlay (optunacy-style) — bands + iso-lines."""

    @staticmethod
    def _cands(n: int = 8) -> list[Candidate]:
        # deterministic non-collinear spread carrying a smooth z field
        out = []
        for i in range(n):
            x = (i * 37 % 10) / 10.0
            y = (i * 61 % 10) / 10.0
            out.append(
                Candidate(
                    i + 1,
                    f"st{i}",
                    f"C{i}",
                    {"barrier": x, "energy": y, "log_tof": x + 2 * y},
                    True,
                )
            )
        return out

    def test_bands_and_lines_built_inside_the_viewbox(self) -> None:
        scatter = build_frontier_scatter(
            self._cands(), z_measure="log_tof", z_label="log TOF"
        )
        assert scatter is not None
        assert scatter.contour_bands and scatter.contour_lines
        for band in scatter.contour_bands:
            assert re.fullmatch(r"#[0-9a-f]{6}", band["color"])
            assert band["path"].startswith("M ")
        for path in (
            *(b["path"] for b in scatter.contour_bands),
            *scatter.contour_lines,
        ):
            nums = [float(v) for v in re.findall(r"-?\d+\.?\d*", path)]
            assert nums, path
            xs, ys = nums[0::2], nums[1::2]
            assert all(0.0 <= v <= scatter.width for v in xs)
            assert all(0.0 <= v <= scatter.height for v in ys)

    def test_idw_field_exact_values(self) -> None:
        """Pin the interpolation itself with hand-computed values — the
        contoured SVG output alone can't distinguish a mirrored, axis-swapped,
        or mis-weighted field from a correct one (mutation-pass finding on
        the original ship: those mutants survived every structural test)."""
        import numpy as np

        from precis.quest.frontier import _idw_field

        pts = [(0.0, 0.2, 0.0), (1.0, 0.4, 1.0)]
        grid_x = np.array([[0.5, 0.25, 0.0]])
        grid_y = np.array([[0.3, 0.2, 0.2]])
        out = _idw_field(pts, grid_x, grid_y, x_range=1.0, y_range=1.0)
        # (0.5, 0.3) is equidistant from both points → the exact mean
        assert out[0, 0] == pytest.approx(0.5)
        # (0.25, 0.2): d² = 0.25² vs 0.75² + 0.2² — hand-computed IDW weights
        w_far = 1 / 0.6025
        assert out[0, 1] == pytest.approx(w_far / (16.0 + w_far))
        # (0.0, 0.2) sits exactly on the first point → its own z
        assert out[0, 2] == pytest.approx(0.0, abs=1e-6)
        # per-axis normalisation: doubling x_range halves every dx
        out2 = _idw_field(pts, grid_x, grid_y, x_range=2.0, y_range=1.0)
        w_near = 1 / 0.125**2
        w_far2 = 1 / (0.375**2 + 0.04)
        assert out2[0, 1] == pytest.approx(w_far2 / (w_near + w_far2))

    def test_field_orientation_tracks_the_data(self) -> None:
        """End-to-end orientation pin: with z increasing in x only, the
        lowest-z band's ink must sit left of the highest-z band's (a flipped
        pixel projection would invert it). All axis/z spans are < 1, which
        also pins the degenerate-span guards at exactly 0 (a ``<= 1`` guard
        would wrongly suppress this field)."""
        cands = [
            Candidate(
                i + 1,
                f"st{i}",
                f"C{i}",
                {
                    "barrier": 0.1 + 0.07 * i,
                    "energy": 0.1 + 0.08 * ((i * 3) % 7),
                    "log_tof": 0.1 + 0.09 * i,
                },
                True,
            )
            for i in range(8)
        ]
        scatter = build_frontier_scatter(cands, z_measure="log_tof")
        assert scatter is not None
        assert scatter.contour_bands and scatter.contour_lines

        def mean_x(path: str) -> float:
            xs = [float(v) for v in re.findall(r"-?\d+\.?\d*", path)][0::2]
            return sum(xs) / len(xs)

        # bands are emitted in ascending z order — low-z ink left of high-z
        assert mean_x(scatter.contour_bands[0]["path"]) < mean_x(
            scatter.contour_bands[-1]["path"]
        )

    def test_contour_off_switch(self) -> None:
        scatter = build_frontier_scatter(
            self._cands(), z_measure="log_tof", contour=False
        )
        assert scatter is not None
        assert scatter.z_key == "log_tof"  # z coloring itself unaffected
        assert scatter.contour_bands == [] and scatter.contour_lines == []

    def test_no_z_means_no_contour(self) -> None:
        scatter = build_frontier_scatter(self._cands())
        assert scatter is not None
        assert scatter.contour_bands == [] and scatter.contour_lines == []

    def test_below_min_points_floor_omits_contour_but_keeps_z(self) -> None:
        scatter = build_frontier_scatter(self._cands(4), z_measure="log_tof")
        assert scatter is not None
        assert scatter.z_key == "log_tof"
        assert all("color" in p for p in scatter.points)
        assert scatter.contour_bands == [] and scatter.contour_lines == []

    def test_untrusted_provisional_z_excluded_from_interpolation(self) -> None:
        # 4 trusted + 1 untrusted-z provisional = 5 total z carriers, but
        # only 4 trusted inputs — below the floor, so no field is built,
        # while the provisional point still gets its z color stamped.
        pc = ProvisionalCandidate(
            candidate=Candidate(99, "st99", "P", {}, True),
            measures={"barrier": 0.5, "energy": 0.5, "log_tof": 9.0},
            untrusted_keys=frozenset({"log_tof"}),
            reasons=["barrier untrusted"],
        )
        scatter = build_frontier_scatter(
            self._cands(4), provisional=[pc], z_measure="log_tof"
        )
        assert scatter is not None
        by_id = {p["ref_id"]: p for p in scatter.points}
        assert "color" in by_id[99]
        assert scatter.contour_bands == [] and scatter.contour_lines == []

    def test_trusted_provisional_z_feeds_interpolation(self) -> None:
        pc = ProvisionalCandidate(
            candidate=Candidate(99, "st99", "P", {}, True),
            measures={"barrier": 0.5, "energy": 0.5, "log_tof": 1.5},
            untrusted_keys=frozenset({"max_force"}),  # not a plotted/z key
            reasons=["no converged relax yet"],
        )
        scatter = build_frontier_scatter(
            self._cands(4), provisional=[pc], z_measure="log_tof"
        )
        assert scatter is not None
        assert scatter.contour_bands and scatter.contour_lines

    def test_flat_z_span_omits_contour(self) -> None:
        cands = [
            Candidate(c.ref_id, c.handle, c.name, {**c.measures, "log_tof": 2.0}, True)
            for c in self._cands()
        ]
        scatter = build_frontier_scatter(cands, z_measure="log_tof")
        assert scatter is not None
        assert scatter.contour_bands == [] and scatter.contour_lines == []


class TestFrontierVisualFilters:
    """gr636179 — the pathway explorer's barrier-threshold/turnover-floor
    pair applied to the quest Pareto scatter: violating points are marked
    ``filtered`` (the template dims, never hides) and missing measures
    stay visible, explorer-parity."""

    def test_barrier_max_marks_only_over_threshold_points(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 1.9, "energy": -10.0}, True)
        scatter = build_frontier_scatter([a, b], barrier_max=1.0)
        assert scatter is not None
        by_id = {p["ref_id"]: p for p in scatter.points}
        assert by_id[1]["filtered"] is False
        assert by_id[1]["filter_reasons"] == []
        assert by_id[2]["filtered"] is True
        assert by_id[2]["filter_reasons"] == ["barrier 1.9 eV > 1 eV"]

    def test_log_tof_min_marks_only_below_floor_points(self) -> None:
        a = Candidate(
            1, "st1", "A", {"barrier": 0.3, "energy": -20.0, "log_tof": 1.0}, True
        )
        b = Candidate(
            2, "st2", "B", {"barrier": 0.9, "energy": -10.0, "log_tof": -3.0}, True
        )
        scatter = build_frontier_scatter([a, b], log_tof_min=-2.0)
        assert scatter is not None
        by_id = {p["ref_id"]: p for p in scatter.points}
        assert by_id[1]["filtered"] is False
        assert by_id[2]["filtered"] is True
        assert by_id[2]["filter_reasons"] == ["log₁₀ TOF -3 < -2"]

    def test_both_filters_combine_in_one_reason_list(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(
            2, "st2", "B", {"barrier": 1.9, "energy": -10.0, "log_tof": -3.0}, True
        )
        scatter = build_frontier_scatter([a, b], barrier_max=1.0, log_tof_min=0.0)
        assert scatter is not None
        by_id = {p["ref_id"]: p for p in scatter.points}
        assert by_id[2]["filter_reasons"] == [
            "barrier 1.9 eV > 1 eV",
            "log₁₀ TOF -3 < 0",
        ]

    def test_missing_filtered_measure_stays_visible(self) -> None:
        # b has no log_tof measure — the turnover floor alone must not cut
        # it (explorer: "missing rates leave steps visible"), though its
        # real barrier can still be caught by the barrier filter.
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9, "energy": -10.0}, True)
        scatter = build_frontier_scatter([a, b], log_tof_min=0.0)
        assert scatter is not None
        assert all(p["filtered"] is False for p in scatter.points)
        scatter = build_frontier_scatter([a, b], log_tof_min=0.0, barrier_max=0.5)
        assert scatter is not None
        by_id = {p["ref_id"]: p for p in scatter.points}
        assert by_id[1]["filtered"] is False
        assert by_id[2]["filter_reasons"] == ["barrier 0.9 eV > 0.5 eV"]

    def test_no_filters_marks_nothing(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 0.9, "energy": -10.0}, True)
        scatter = build_frontier_scatter([a, b])
        assert scatter is not None
        assert all(p["filtered"] is False for p in scatter.points)
        assert scatter.filter_lines == []

    def test_provisional_point_filtered_on_its_merged_view(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        pc = ProvisionalCandidate(
            candidate=Candidate(2, "st2", "B", {}, True),
            measures={"barrier": 1.9, "energy": -12.0},
            untrusted_keys=frozenset({"barrier"}),
            reasons=["barrier untrusted"],
        )
        scatter = build_frontier_scatter([a], provisional=[pc], barrier_max=1.0)
        assert scatter is not None
        by_id = {p["ref_id"]: p for p in scatter.points}
        assert by_id[2]["filtered"] is True
        assert by_id[2]["filter_reasons"] == ["barrier 1.9 eV > 1 eV"]

    def test_filter_line_drawn_where_bound_lands_on_plotted_axis(self) -> None:
        a = Candidate(1, "st1", "A", {"barrier": 0.0, "energy": -20.0}, True)
        b = Candidate(2, "st2", "B", {"barrier": 1.0, "energy": -10.0}, True)
        scatter = build_frontier_scatter([a, b], barrier_max=0.5, log_tof_min=2.0)
        assert scatter is not None
        # barrier is the default x axis — a vertical guide at x=0.5; log_tof
        # is not plotted, so the floor gets no line.
        assert len(scatter.filter_lines) == 1
        line = scatter.filter_lines[0]
        assert line["x1"] == line["x2"]
        assert line["y1"] == scatter.pad and line["y2"] == scatter.height - scatter.pad
        assert scatter.pad < line["x1"] < scatter.width - scatter.pad
        assert "Barrier" in line["label"] and "0.5" in line["label"]

    def test_filter_line_on_y_axis_and_out_of_range_bound(self) -> None:
        a = Candidate(
            1, "st1", "A", {"barrier": 0.3, "log_tof": 0.0, "energy": -20.0}, True
        )
        b = Candidate(
            2, "st2", "B", {"barrier": 0.9, "log_tof": 2.0, "energy": -10.0}, True
        )
        scatter = build_frontier_scatter(
            [a, b],
            x_measure="energy",
            y_measure="log_tof",
            barrier_max=0.5,  # not a plotted axis → no line
            log_tof_min=1.0,  # plotted on y → horizontal guide
        )
        assert scatter is not None
        assert len(scatter.filter_lines) == 1
        line = scatter.filter_lines[0]
        assert line["y1"] == line["y2"]
        assert line["x1"] == scatter.pad and line["x2"] == scatter.width - scatter.pad
        out = build_frontier_scatter(
            [a, b],
            x_measure="energy",
            y_measure="log_tof",
            log_tof_min=9.0,  # plotted but outside the range → still no line
        )
        assert out is not None
        assert out.filter_lines == []

    def test_indicators_surface_barrier_and_log_tof_not_otherwise_shown(
        self,
    ) -> None:
        a = Candidate(
            1, "st1", "A", {"barrier": 0.3, "energy": -20.0, "log_tof": 1.5}, True
        )
        b = Candidate(
            2, "st2", "B", {"barrier": 0.9, "energy": -10.0, "log_tof": 0.5}, True
        )
        # default axes barrier×energy — barrier already displays, only
        # log_tof needs an indicator.
        scatter = build_frontier_scatter([a, b])
        assert scatter is not None
        by_id = {p["ref_id"]: p for p in scatter.points}
        assert by_id[1]["indicators"] == [
            {"key": "log_tof", "label": "log₁₀ TOF (site⁻¹ s⁻¹)", "value": "1.5"}
        ]

    def test_indicators_skip_plotted_axes_and_declared_objectives(self) -> None:
        a = Candidate(
            1,
            "st1",
            "A",
            {"barrier": 0.3, "energy": -20.0, "log_tof": 1.5, "atom_cost": 1.0},
            True,
        )
        b = Candidate(
            2,
            "st2",
            "B",
            {"barrier": 0.9, "energy": -10.0, "log_tof": 0.5, "atom_cost": 0.5},
            True,
        )
        scatter = build_frontier_scatter(
            [a, b],
            x_measure="energy",
            y_measure="atom_cost",
            objectives=[("energy", "min"), ("atom_cost", "min"), ("barrier", "min")],
            z_measure="log_tof",
        )
        assert scatter is not None
        # barrier is a declared objective (extra_measures carries it),
        # log_tof is the colour axis — nothing left to indicate.
        assert all(p["indicators"] == [] for p in scatter.points)


class TestBetterArrowFor:
    def test_x_axis_min_sense(self) -> None:
        assert better_arrow_for("x", "min") == "← better"

    def test_x_axis_max_sense(self) -> None:
        assert better_arrow_for("x", "max") == "better →"

    def test_y_axis_min_sense(self) -> None:
        assert better_arrow_for("y", "min") == "↓ better"

    def test_y_axis_max_sense(self) -> None:
        assert better_arrow_for("y", "max") == "↑ better"

    def test_none_or_unknown_sense_is_empty(self) -> None:
        assert better_arrow_for("x", None) == ""
        assert better_arrow_for("y", None) == ""
        assert better_arrow_for("x", "bogus") == ""


class TestViridisColor:
    def test_endpoints_are_the_first_last_stops(self) -> None:
        assert viridis_color(0.0) == "#440154"
        assert viridis_color(1.0) == "#fde725"

    def test_clamps_out_of_range(self) -> None:
        assert viridis_color(-5.0) == viridis_color(0.0)
        assert viridis_color(5.0) == viridis_color(1.0)


class TestAxisDescriptionFor:
    def test_every_labelled_axis_has_a_description(self) -> None:
        from precis.quest.frontier import _AXIS_LABELS, axis_description_for

        for key in _AXIS_LABELS:
            assert axis_description_for(key) != "", key

    def test_family_exact_keys_and_prefix_rules(self) -> None:
        from precis.quest.frontier import axis_family_for

        assert axis_family_for("bep_flux_share") == "Kinetics"
        assert axis_family_for("order_NO") == "Kinetics"
        assert axis_family_for("optimum_T") == "Kinetics"
        assert axis_family_for("U_L_abs") == "Thermodynamics / electrochem"
        assert axis_family_for("window_area_VpH") == "Thermodynamics / electrochem"
        assert axis_family_for("adsorption_barrier") == "Barriers"
        assert axis_family_for("P_side") == "Selectivity"
        assert axis_family_for("n_steps") == "Structure / cost"
        assert axis_family_for("shapley_ipr") == "Diagnostics"
        assert axis_family_for("seed_retries") == "Diagnostics"
        assert axis_family_for("mystery") == "Other"

    def test_grouped_axis_keys_order_and_categoricals_apart(self) -> None:
        from precis.quest.frontier import categorical_axis_keys, grouped_axis_keys

        counts = {
            "mystery": 1,
            "atom_cost": 2,
            "log_tof": 3,
            "barrier": 4,
            "poisoned": 5,
            "mari": 0,
        }
        groups = grouped_axis_keys(counts)
        assert [f for f, _ in groups] == [
            "Kinetics",
            "Barriers",
            "Structure / cost",
            "Other",
        ]
        flat = {k for _f, rows in groups for k, _l, _n in rows}
        assert "poisoned" not in flat and "mari" not in flat
        assert groups[0][1] == [("log_tof", "log₁₀ TOF (site⁻¹ s⁻¹)", 3)]
        assert categorical_axis_keys(counts) == [("poisoned", "Poisoned surface", 5)]

    def test_every_family_key_with_a_label_is_described(self) -> None:
        from precis.quest.frontier import _AXIS_LABELS, CATEGORICAL_KEYS

        for key in CATEGORICAL_KEYS:
            assert key in _AXIS_LABELS, key

    def test_unknown_key_returns_empty(self) -> None:
        from precis.quest.frontier import axis_description_for

        assert axis_description_for("bogus") == ""

    def test_barrier_text_names_single_step(self) -> None:
        from precis.quest.frontier import axis_description_for

        assert "single-step" in axis_description_for("barrier")

    def test_span_text_names_kozuch(self) -> None:
        from precis.quest.frontier import axis_description_for

        assert "Kozuch" in axis_description_for("span")

    def test_conditions_note_mentions_298_15(self) -> None:
        from precis.quest.frontier import AXIS_CONDITIONS_NOTE

        assert "298.15" in AXIS_CONDITIONS_NOTE


# ── per-quest scatter axes (kinetics cutover) ──────────────────────────


class TestPlotAxesFor:
    def test_defaults_to_first_two_declared_objectives(self) -> None:
        from precis.quest.frontier import plot_axes_for

        meta = {
            "rubric_objectives": [
                {"key": "log_tof", "sense": "max"},
                {"key": "atom_cost", "sense": "min"},
                {"key": "selectivity_margin", "sense": "max"},
            ]
        }
        objectives = [
            ("log_tof", "max"),
            ("atom_cost", "min"),
            ("selectivity_margin", "max"),
        ]
        x, y, x_label, y_label = plot_axes_for(meta, objectives)
        assert (x, y) == ("log_tof", "atom_cost")
        assert x_label == "log₁₀ TOF (site⁻¹ s⁻¹)"
        assert y_label == "log₁₀ atom cost ($/kg)"

    def test_falls_back_below_two_declared_objectives(self) -> None:
        from precis.quest.frontier import (
            PARETO_X_MEASURE,
            PARETO_Y_MEASURE,
            plot_axes_for,
        )

        meta = {"rubric_objectives": [{"key": "energy", "sense": "min"}]}
        x, y, _xl, _yl = plot_axes_for(meta, [("energy", "min")])
        assert (x, y) == (PARETO_X_MEASURE, PARETO_Y_MEASURE)

    def test_falls_back_when_no_meta_at_all(self) -> None:
        from precis.quest.frontier import (
            PARETO_X_MEASURE,
            PARETO_Y_MEASURE,
            plot_axes_for,
        )

        x, y, _xl, _yl = plot_axes_for(None, [])
        assert (x, y) == (PARETO_X_MEASURE, PARETO_Y_MEASURE)

    def test_unknown_key_label_falls_back_to_bare_key(self) -> None:
        from precis.quest.frontier import plot_axes_for

        meta = {
            "rubric_objectives": [
                {"key": "custom_x", "sense": "max"},
                {"key": "custom_y", "sense": "min"},
            ]
        }
        objectives = [("custom_x", "max"), ("custom_y", "min")]
        x, y, x_label, y_label = plot_axes_for(meta, objectives)
        assert (x, y) == ("custom_x", "custom_y")
        assert x_label == "custom_x" and y_label == "custom_y"


# ── candidate creation ────────────────────────────────────────────────


class TestEnsureCandidate:
    def test_creates_structure_serving_the_quest(self, store: Any) -> None:
        qid = _mk_quest(store, "A NO→NH₃ catalyst")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe slab", "structure": _SPEC}
        )
        assert sid is not None
        # it is a structure, serving the quest, tagged candidate
        assert store.fetch_refs_by_ids({sid})[sid].kind == "structure"
        servers = store.links_for(qid, direction="in", relation="serves")
        assert sid in [ln.src_ref_id for ln in servers]
        assert any(str(t) == "candidate" for t in store.tags_for(sid))

    def test_content_addressed_dedup(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        s1 = compute_mod.ensure_candidate(store, qid, {"name": "x", "structure": _SPEC})
        s2 = compute_mod.ensure_candidate(store, qid, {"name": "x", "structure": _SPEC})
        assert s1 == s2  # same spec → same structure, a cache hit

    def test_interrupted_fresh_attempt_finishes_wiring(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        qid = _mk_quest(store, "A striving")
        proposal = {"structure": _SPEC, "fresh_attempt": "corrected-input"}
        slug = compute_mod._candidate_slug(qid, _SPEC, fresh_attempt="corrected-input")

        def fail_stamp(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("interrupted candidate wiring")

        with monkeypatch.context() as patch:
            patch.setattr(store, "stamp_ref_meta", fail_stamp)
            with pytest.raises(RuntimeError, match="interrupted candidate wiring"):
                compute_mod.ensure_candidate(store, qid, proposal)

        saved = store.get_ref(kind="structure", id=slug)
        assert saved is not None
        fresh, duplicate, _ = compute_mod._ensure_candidate_detail(store, qid, proposal)
        assert fresh == saved.id and duplicate is False
        assert fresh in {
            link.src_ref_id
            for link in store.links_for(qid, direction="in", relation="serves")
        }
        assert store.get_ref(kind="structure", id=slug).meta["fresh_attempt"] == (
            "corrected-input"
        )

    def test_no_structure_spec_returns_none(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        assert compute_mod.ensure_candidate(store, qid, {"name": "vague idea"}) is None


class TestRejectedProposalFeedback:
    """A refused proposal must tell the proposer *why*, or it re-emits the same
    malformed spec every tick (prod: one `slab` arg-shape mistake, 13×)."""

    @staticmethod
    def _observations(store: Any, qid: int) -> list[str]:
        return [
            b.text
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log" and b.text.startswith("rejected proposal:")
        ]

    def test_bad_op_args_logged_with_the_reason(self, store: Any) -> None:
        pytest.importorskip("ase.build")
        qid = _mk_quest(store, "A NO→NH₃ catalyst")
        # `size` as a scalar, not [nx, ny, nz] — the exact shape prod emitted.
        spec = {"ops": [{"op": "slab", "element": "Pd", "size": 3}]}
        step = compute_mod.run_compute_step(
            store, qid, [{"name": "Pd(111)", "structure": spec}], dispatch=False
        )
        assert step.candidates_created == 0
        notes = self._observations(store, qid)
        assert len(notes) == 1
        assert "Pd(111)" in notes[0]
        assert "size" in notes[0]  # the actionable part of the OpError
        assert notes[0] in step.notes  # and it reaches the tick's own notes

    def test_unknown_op_logged(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        spec = {"cell": _SPEC["cell"], "ops": [{"op": "substitute", "element": "Cu"}]}
        assert (
            compute_mod.ensure_candidate(store, qid, {"name": "x", "structure": spec})
            is None
        )
        notes = self._observations(store, qid)
        assert len(notes) == 1
        assert "substitute" in notes[0]

    def test_missing_cell_logged(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        step = compute_mod.run_compute_step(
            store,
            qid,
            [{"name": "floating atoms", "structure": {"ops": []}}],
            dispatch=False,
        )
        assert step.candidates_created == 0
        notes = self._observations(store, qid)
        assert len(notes) == 1
        assert "cell" in notes[0]

    def test_reason_is_capped_and_single_line(self) -> None:
        reason = compute_mod._reject_reason(ValueError("a\nb  c " + "x" * 500))
        assert "\n" not in reason
        assert "a b c" in reason
        assert len(reason) <= compute_mod._REJECT_REASON_CAP

    def test_slab_op_spec_materialises_without_a_top_level_cell(
        self, store: Any
    ) -> None:
        """A catalyst candidate is a `slab` op (no hand-enumerated cell) — the op
        builds the fcc(111) surface, so ensure_candidate must accept it."""
        pytest.importorskip("ase.build")
        qid = _mk_quest(store, "A NO→NH₃ catalyst")
        spec = {
            "ops": [{"op": "slab", "element": "Pd", "size": [2, 2, 3], "fix_layers": 1}]
        }
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd(111)", "structure": spec}
        )
        assert sid is not None
        scene, _ = store.structure_load(sid)
        assert len(scene.atoms) == 12
        assert {a.element for a in scene.atoms.values()} == {"Pd"}

    def test_null_cell_with_slab_op_materialises(self, store: Any) -> None:
        """gr681307: a proposal spec carrying ``"cell": null`` used to crash
        inside ``_build_cell(None)``, so the logbook's ``rejected proposal``
        note carried the raw ``'NoneType' object has no attribute 'get'``
        instead of a reason. An explicit null cell is "absent" — the slab
        op establishes it."""
        pytest.importorskip("ase.build")
        qid = _mk_quest(store, "A NO→NH₃ catalyst")
        spec = {
            "cell": None,
            "ops": [{"op": "slab", "element": "Pd", "size": [2, 2, 3]}],
        }
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd(111)", "structure": spec}
        )
        assert sid is not None
        scene, _ = store.structure_load(sid)
        assert len(scene.atoms) == 12
        # a null-cell proposal is never a silent crash — no rejection note
        assert self._observations(store, qid) == []

    def test_null_cell_without_a_cell_op_rejects_with_a_reason(
        self, store: Any
    ) -> None:
        qid = _mk_quest(store, "A striving")
        step = compute_mod.run_compute_step(
            store,
            qid,
            [{"name": "x", "structure": {"cell": None, "ops": []}}],
            dispatch=False,
        )
        assert step.candidates_created == 0
        notes = self._observations(store, qid)
        assert len(notes) == 1
        assert "cell" in notes[0]
        assert "NoneType" not in notes[0]


class TestDeriveFromSpec:
    """``spec.derive_from`` (gr552641): a candidate cloned off an existing
    structure — the dopant-substitution series off a baseline never
    re-enumerates the baseline's atoms by hand."""

    _PARENT_SLUG = "base-pd-mn"

    @classmethod
    def _parent(cls, store: Any) -> int:
        """The Mn baseline: a Pd(111) slab with one surface Mn dopant
        (labels aPd1..aPd12 ascending-z, so aPd10 is a top-layer atom —
        transmuted labels stay stable)."""
        StructureHandler(hub=Hub(store=store)).put(
            id=cls._PARENT_SLUG,
            text=json.dumps(
                {
                    "ops": [
                        {
                            "op": "slab",
                            "element": "Pd",
                            "size": [2, 2, 3],
                            "fix_layers": 1,
                        },
                        {"op": "set_element", "atom": "aPd10", "element": "Mn"},
                    ]
                }
            ),
        )
        ref = store.get_ref(kind="structure", id=cls._PARENT_SLUG)
        assert ref is not None
        return int(ref.id)

    def test_clone_substitutes_one_element_and_links_lineage(self, store: Any) -> None:
        pytest.importorskip("ase.build")
        import numpy as np

        qid = _mk_quest(store, "A dopant series")
        parent_id = self._parent(store)
        parent_scene, _ = store.structure_load(parent_id)
        spec = {
            "derive_from": self._PARENT_SLUG,
            "ops": [{"op": "set_element", "atom": "aPd10", "element": "Co"}],
        }
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd-Co", "structure": spec}
        )
        assert sid is not None and sid != parent_id
        scene, _ = store.structure_load(sid)
        # same atom set and positions; only aPd10's element changed
        assert set(scene.atoms) == set(parent_scene.atoms)
        for label, atom in scene.atoms.items():
            src = parent_scene.atoms[label]
            assert np.allclose(atom.frac, src.frac)
            assert atom.element == ("Co" if label == "aPd10" else src.element)
        # provenance: child --derived-from--> parent
        derived = store.links_for(sid, direction="out", relation="derived-from")
        assert parent_id in [ln.dst_ref_id for ln in derived]
        # ordinary candidate wiring still lands
        servers = store.links_for(qid, direction="in", relation="serves")
        assert sid in [ln.src_ref_id for ln in servers]
        # the same Tier-0 preflight a fresh put runs passes on the clone
        assert preflight_mod.preflight(scene).ok
        # the substitution lands in the param-space stamp
        ref = store.fetch_refs_by_ids({sid})[sid]
        assert (ref.meta or {}).get("params", {}).get("dopant") == "Co"

    def test_derive_from_resolves_a_handle(self, store: Any) -> None:
        pytest.importorskip("ase.build")
        from precis.utils import handle_registry

        qid = _mk_quest(store, "A dopant series")
        # own parent: a subsurface-marked atom pins site-intent carry-over
        # (gr549760 — the marker persists on the clone's hydrated scene).
        StructureHandler(hub=Hub(store=store)).put(
            id="base-pd-marked",
            text=json.dumps(
                {
                    "ops": [
                        {"op": "slab", "element": "Pd", "size": [2, 2, 3]},
                        {
                            "op": "add_atom",
                            "element": "B",
                            "frac": [0.5, 0.5, 0.1],
                            "site": "subsurface",
                        },
                    ]
                }
            ),
        )
        parent = store.get_ref(kind="structure", id="base-pd-marked")
        assert parent is not None
        parent_id = int(parent.id)
        handle = handle_registry.try_format("structure", parent_id)
        assert handle is not None
        spec = {"derive_from": handle, "ops": []}
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd-Mn clone", "structure": spec}
        )
        assert sid is not None
        derived = store.links_for(sid, direction="out", relation="derived-from")
        assert parent_id in [ln.dst_ref_id for ln in derived]
        scene, _ = store.structure_load(sid)
        assert scene.atoms["aB1"].site == "subsurface"

    def test_substituting_an_absent_atom_is_rejected_with_a_note(
        self, store: Any
    ) -> None:
        pytest.importorskip("ase.build")
        qid = _mk_quest(store, "A dopant series")
        self._parent(store)
        spec = {
            "derive_from": self._PARENT_SLUG,
            "ops": [{"op": "set_element", "atom": "aFe99", "element": "Co"}],
        }
        assert (
            compute_mod.ensure_candidate(store, qid, {"name": "x", "structure": spec})
            is None
        )
        notes = [
            b.text
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log" and b.text.startswith("rejected proposal:")
        ]
        assert len(notes) == 1
        assert "aFe99" in notes[0]

    def test_derive_from_with_a_cell_is_rejected_with_a_note(self, store: Any) -> None:
        pytest.importorskip("ase.build")
        qid = _mk_quest(store, "A dopant series")
        self._parent(store)
        spec = {
            "derive_from": self._PARENT_SLUG,
            "cell": _SPEC["cell"],
            "ops": [],
        }
        assert (
            compute_mod.ensure_candidate(store, qid, {"name": "x", "structure": spec})
            is None
        )
        notes = [
            b.text
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log" and b.text.startswith("rejected proposal:")
        ]
        assert len(notes) == 1
        assert "derive_from" in notes[0]

    def test_two_site_substitution_in_one_clone(self, store: Any) -> None:
        """A baseline with TWO dopant sites varies both in one clone —
        the 33-atom-per-dopant rebuild the gripe was filed against."""
        pytest.importorskip("ase.build")
        qid = _mk_quest(store, "A dopant series")
        StructureHandler(hub=Hub(store=store)).put(
            id="base-pd-2mn",
            text=json.dumps(
                {
                    "ops": [
                        {
                            "op": "slab",
                            "element": "Pd",
                            "size": [2, 2, 3],
                            "fix_layers": 1,
                        },
                        {"op": "set_element", "atom": "aPd10", "element": "Mn"},
                        {"op": "set_element", "atom": "aPd11", "element": "Mn"},
                    ]
                }
            ),
        )
        spec = {
            "derive_from": "base-pd-2mn",
            "ops": [
                {"op": "set_element", "atom": "aPd10", "element": "Co"},
                {"op": "set_element", "atom": "aPd11", "element": "Fe"},
            ],
        }
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd-CoFe", "structure": spec}
        )
        assert sid is not None
        scene, _ = store.structure_load(sid)
        assert len(scene.atoms) == 12
        assert scene.atoms["aPd10"].element == "Co"
        assert scene.atoms["aPd11"].element == "Fe"
        rest = {
            a.element for la, a in scene.atoms.items() if la not in ("aPd10", "aPd11")
        }
        assert rest == {"Pd"}
        # both substitutions land in the param stamp
        ref = store.fetch_refs_by_ids({sid})[sid]
        assert (ref.meta or {}).get("params", {}).get("n_dopant") == 2

    def test_source_is_byte_identical_after_the_clone(self, store: Any) -> None:
        """Deriving touches only the child — the parent's stored atoms,
        bonds and cell come back unchanged."""
        pytest.importorskip("ase.build")
        import numpy as np

        qid = _mk_quest(store, "A dopant series")
        parent_id = self._parent(store)
        before, _ = store.structure_load(parent_id)
        atoms_before = {
            la: (a.element, tuple(float(x) for x in a.frac), a.fixed, a.site)
            for la, a in before.atoms.items()
        }
        bonds_before = [(b.i, b.j, b.order, b.kind, b.image) for b in before.bonds]
        cell_before = np.asarray(before.cell.lattice, dtype=float)
        spec = {
            "derive_from": self._PARENT_SLUG,
            "ops": [{"op": "set_element", "atom": "aPd10", "element": "Co"}],
        }
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd-Co", "structure": spec}
        )
        assert sid is not None
        after, _ = store.structure_load(parent_id)
        assert {
            la: (a.element, tuple(float(x) for x in a.frac), a.fixed, a.site)
            for la, a in after.atoms.items()
        } == atoms_before
        assert [(b.i, b.j, b.order, b.kind, b.image) for b in after.bonds] == (
            bonds_before
        )
        assert np.array_equal(np.asarray(after.cell.lattice, dtype=float), cell_before)
        # and the stored version didn't advance
        assert store.structure_version(parent_id) == 1

    def test_unknown_derive_from_is_rejected_with_a_note(self, store: Any) -> None:
        qid = _mk_quest(store, "A dopant series")
        spec = {"derive_from": "no-such-design", "ops": []}
        assert (
            compute_mod.ensure_candidate(store, qid, {"name": "x", "structure": spec})
            is None
        )
        notes = [
            b.text
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log" and b.text.startswith("rejected proposal:")
        ]
        assert len(notes) == 1
        assert "no-such-design" in notes[0]

    def test_null_op_entry_is_rejected_with_a_note(self, store: Any) -> None:
        """gr681307's other ``'NoneType' … 'get'`` site: ``derive``'s relax
        pre-check called ``o.get('op')`` on a ``null`` ops entry before the
        malformed-op validation ran — the proposal must be refused with a
        reason, not a raw AttributeError."""
        pytest.importorskip("ase.build")
        qid = _mk_quest(store, "A dopant series")
        self._parent(store)
        spec = {
            "derive_from": self._PARENT_SLUG,
            "ops": [
                {"op": "set_element", "atom": "aPd10", "element": "Co"},
                None,
            ],
        }
        assert (
            compute_mod.ensure_candidate(store, qid, {"name": "x", "structure": spec})
            is None
        )
        notes = [
            b.text
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log" and b.text.startswith("rejected proposal:")
        ]
        assert len(notes) == 1
        assert "NoneType" not in notes[0]
        assert "op" in notes[0]

    def test_retired_derive_from_is_rejected_with_a_note(self, store: Any) -> None:
        pytest.importorskip("ase.build")
        qid = _mk_quest(store, "A dopant series")
        parent_id = self._parent(store)
        store.retire_ref(parent_id)
        spec = {"derive_from": self._PARENT_SLUG, "ops": []}
        assert (
            compute_mod.ensure_candidate(store, qid, {"name": "x", "structure": spec})
            is None
        )
        notes = [
            b.text
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log" and b.text.startswith("rejected proposal:")
        ]
        assert len(notes) == 1
        assert self._PARENT_SLUG in notes[0]

    def test_structure_spec_quoted_as_a_json_string_is_parsed(self, store: Any) -> None:
        """A model copying the prompt's `structure: {...}` shape one quote
        too far emits a STRING spec — parsed, not dropped (gr552641)."""
        pytest.importorskip("ase.build")
        qid = _mk_quest(store, "A dopant series")
        parent_id = self._parent(store)
        spec = json.dumps(
            {
                "derive_from": self._PARENT_SLUG,
                "ops": [{"op": "set_element", "atom": "aPd10", "element": "Co"}],
            }
        )
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd-Co", "structure": spec}
        )
        assert sid is not None
        scene, _ = store.structure_load(sid)
        assert scene.atoms["aPd10"].element == "Co"
        derived = store.links_for(sid, direction="out", relation="derived-from")
        assert parent_id in [ln.dst_ref_id for ln in derived]


# ── harvest ───────────────────────────────────────────────────────────


class TestHarvest:
    def test_converged_run_becomes_result_entry_idempotently(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=42,
            max_disp=0.01,
            energy=-12.5,
            max_force=0.02,
        )
        step = compute_mod.harvest_measures(store, qid)
        assert step.results_harvested == 1
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        assert any("E=-12.5 eV" in b.text for b in logs)
        # gr-linkify: the candidate's handle is BRACKETED (a bare handle only
        # linkifies inside `[...]` — see BARE_BRACKET_REF_PATTERN in
        # precis.utils.mentions) while the candidate name ("Fe") stays in
        # plain parens right after it.
        from precis.utils import handle_registry

        handle = handle_registry.try_format("structure", sid)
        assert handle is not None
        result_entry = next(b for b in logs if f"relax result for [{handle}]" in b.text)
        assert f"relax result for [{handle}] (Fe): E=-12.5 eV" in result_entry.text
        # idempotent: a second harvest of the same run adds nothing
        step2 = compute_mod.harvest_measures(store, qid)
        assert step2.results_harvested == 0

    def test_harvest_measures_isolates_spso_hook_errors(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A raising SPSO hook (Pourbaix / surface anchors / window
        measures) is logged and skipped per candidate — it must not abort
        the tick's real work for the other candidates."""
        qid = _mk_quest(store, "SPSO flagged")
        store.stamp_ref_meta(
            qid,
            {
                "surface_anchors": True,
                "reaction_config": {"name": "x"},
                "rubric_objectives": [{"key": "window_area_VpH", "sense": "max"}],
            },
        )
        spec2 = dict(_SPEC)
        spec2["ops"] = [{"op": "add_atom", "element": "Ni", "frac": [0.0, 0.0, 0.5]}]
        sids = [
            compute_mod.ensure_candidate(store, qid, {"name": n, "structure": s})
            for n, s in (("Fe", _SPEC), ("Ni", spec2))
        ]
        assert all(sids)
        for sid in sids:
            store.structure_record_run(
                sid,
                fidelity="ml",
                on_version=1,
                converged=True,
                n_steps=5,
                max_disp=0.0,
                energy=-5.0,
            )

        def boom(*_a: Any, **_k: Any) -> None:
            raise RuntimeError("hook exploded")

        monkeypatch.setattr("precis.quest.pourbaix.harvest_pourbaix_candidate", boom)
        monkeypatch.setattr(
            "precis.quest.surface_anchors.harvest_surface_anchors", boom
        )
        monkeypatch.setattr(
            "precis.quest.window_objectives.stamp_window_measures", boom
        )
        step = compute_mod.harvest_measures(store, qid)
        assert step.results_harvested == 2
        for sid in sids:
            meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
            assert "anchors_job_id" not in meta
            assert "window_area_VpH" not in meta

    def test_relax_result_entry_stamped_by_system_not_the_caller_by(
        self, store: Any
    ) -> None:
        # gripes 171148/171149: a system-measured fact must be distinguishable
        # from model narration in the logbook, so it is ALWAYS stamped
        # by="system" — regardless of the caller's own `by` (the model's
        # "agent" attribution passed down from run_quest_tick).
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-5.0,
        )
        compute_mod.harvest_measures(store, qid, by="agent")
        blocks = store.chunks.list_chunks_for_ref(qid)
        logs = [
            b
            for b in blocks
            if b.chunk_kind == "quest_log"
            and (b.meta or {}).get("entry_type") == "result"
        ]
        assert logs and all(b.meta["by"] == "system" for b in logs)

    def test_failed_relax_job_rules_out_candidate(self, store: Any) -> None:
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        # seed a failed struct_relax job under the candidate
        job = store.insert_ref(
            kind="job",
            slug=None,
            title="struct_relax",
            meta={"job_type": "struct_relax"},
            parent_id=sid,
        )
        store.add_tag(job.id, Tag.closed("STATUS", "failed"), set_by="system")
        step = compute_mod.harvest_measures(store, qid)
        assert step.ruled_out == 1
        assert any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))
        dead_ends = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
            and (b.meta or {}).get("entry_type") == "dead-end"
        ]
        assert dead_ends and all(b.meta["by"] == "system" for b in dead_ends)
        # gr-linkify: bracketed handle, name still in parens right after it.
        from precis.utils import handle_registry

        handle = handle_registry.try_format("structure", sid)
        assert handle is not None
        assert any(
            f"ruled out [{handle}] (Fe): relax failed to converge" in b.text
            for b in dead_ends
        )
        assert f"ruled-out [{handle}]" in step.notes

    def test_non_convergence_relax_failure_rules_out_candidate(
        self, store: Any
    ) -> None:
        """A relax job that ran to completion and reported a genuine physical
        failure (``failure_class="non-convergence"``) is a real verdict on the
        candidate — it still rules out, same as the untagged legacy case
        above."""
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        job = store.insert_ref(
            kind="job",
            slug=None,
            title="struct_relax",
            meta={"job_type": "struct_relax", "failure_class": "non-convergence"},
            parent_id=sid,
        )
        store.add_tag(job.id, Tag.closed("STATUS", "failed"), set_by="system")
        step = compute_mod.harvest_measures(store, qid)
        assert step.ruled_out == 1
        assert any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))

    def test_input_relax_failure_dead_end_keeps_the_refusal(self, store: Any) -> None:
        """gr811958: ``failure_class="input"`` means the job was refused
        before the optimiser ran (an element outside the backend's trained
        coverage, a preparation ``BadInput``). It still rules out — a
        composition verdict, not an infra blip — but the dead-end entry
        must carry the recorded refusal, not "failed to converge"."""
        from precis.store import Tag
        from precis.utils import handle_registry

        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Ra", "structure": _SPEC}
        )
        assert sid is not None
        job = store.insert_ref(
            kind="job",
            slug=None,
            title="struct_relax",
            meta={
                "job_type": "struct_relax",
                "failure_class": "input",
                "error": (
                    "struct_relax: relax[ml] cannot evaluate this candidate: "
                    "element(s) Ra (Z=88) outside the mace_mp calculator's "
                    "trained coverage"
                ),
            },
            parent_id=sid,
        )
        store.add_tag(job.id, Tag.closed("STATUS", "failed"), set_by="system")
        step = compute_mod.harvest_measures(store, qid)
        assert step.ruled_out == 1
        assert any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))
        handle = handle_registry.try_format("structure", sid)
        assert handle is not None
        dead_ends = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
            and (b.meta or {}).get("entry_type") == "dead-end"
        ]
        assert any(
            f"ruled out [{handle}] (Ra): relax input refused — "
            "struct_relax: relax[ml] cannot evaluate this candidate" in b.text
            for b in dead_ends
        )
        assert not any("failed to converge" in b.text for b in dead_ends)

    def test_stale_input_relax_failure_does_not_rule_out(self, store: Any) -> None:
        """td812079 review / gr811958: a relax refusal is only a verdict on
        the geometry it ran on. Dispatch stamps ``params.on_version``; when
        an edit has since bumped the structure's ``meta.version`` (e.g. Ra
        swapped for a covered element), the stale refusal must NOT rule the
        edited candidate out — the live atoms carry no verdict yet."""
        from precis.store import Tag
        from precis.utils import handle_registry

        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Ra", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(sid, {"version": 3})  # a later edit bumped the design
        job = store.insert_ref(
            kind="job",
            slug=None,
            title="struct_relax",
            meta={
                "job_type": "struct_relax",
                "failure_class": "input",
                "params": {"on_version": 1},
                "error": (
                    "struct_relax: relax[ml] cannot evaluate this candidate: "
                    "element(s) Ra (Z=88) outside the mace_mp calculator's "
                    "trained coverage"
                ),
            },
            parent_id=sid,
        )
        store.add_tag(job.id, Tag.closed("STATUS", "failed"), set_by="system")
        step = compute_mod.harvest_measures(store, qid)
        assert step.ruled_out == 0
        assert not any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))
        handle = handle_registry.try_format("structure", sid)
        assert handle is not None
        assert any(f"stale relax verdict for [{handle}]" in n for n in step.notes)
        dead_ends = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
            and (b.meta or {}).get("entry_type") == "dead-end"
        ]
        assert not dead_ends

    @pytest.mark.parametrize("cell", [None, "full"])
    def test_stale_relax_replays_gpaw_request_on_live_geometry(
        self, store: Any, monkeypatch: pytest.MonkeyPatch, cell: str | None
    ) -> None:
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        ref = store.fetch_refs_by_ids({sid})[sid]
        hub = Hub(store=store)
        settings: dict[str, Any] = {
            "fidelity": "gpaw",
            "model": "rpbe",
            "steps": 37,
            "fmax": 0.02,
            "preflight": "emt",
        }
        if cell is not None:
            settings["cell"] = cell
        job = store.insert_ref(
            kind="job",
            slug=None,
            title="struct_relax",
            meta={
                "job_type": "struct_relax",
                "failure_class": "input",
                "params": {
                    **settings,
                    "on_version": 1,
                    "input_scene": {},
                    "target_node": "old-node",
                },
            },
            parent_id=sid,
        )
        store.add_tag(job.id, Tag.closed("STATUS", "failed"), set_by="system")
        StructureHandler(hub=hub).edit(
            id=ref.slug,
            ops=[{"op": "add_atom", "element": "Fe", "frac": [0.5, 0.5, 0.5]}],
        )
        version = store.structure_version(sid)

        monkeypatch.delenv("PRECIS_DFT_NODE", raising=False)
        step = compute_mod.harvest_measures(store, qid, hub=hub, relax_cell="inplane")
        assert step.ruled_out == 0
        assert any("relax dispatch failed" in note for note in step.notes)
        assert (
            "quest_relax_stale_dispatch_v"
            not in store.fetch_refs_by_ids({sid})[sid].meta
        )

        monkeypatch.setenv("PRECIS_DFT_NODE", "maple")
        step = compute_mod.harvest_measures(store, qid, hub=hub, relax_cell="inplane")
        assert step.ruled_out == 0
        assert any("relax[gpaw] queued" in note for note in step.notes)
        latest = compute_mod._latest_relax_job(store, sid)
        assert latest is not None
        status, job_meta = latest
        assert status == "queued"
        params = job_meta["params"]
        assert {key: params[key] for key in settings} == settings
        assert params.get("cell") == cell
        assert params["on_version"] == version
        assert params["target_node"] == "maple"
        assert len(params["input_scene"]["atoms"]) == 2
        assert (
            store.fetch_refs_by_ids({sid})[sid].meta["quest_relax_stale_dispatch_v"]
            == version
        )

        result = compute_mod.dispatch_relax(store, sid, hub=hub, **settings)
        assert result.outcome == "reused"
        assert result.on_version == version

    @pytest.mark.parametrize("cached", [False, True])
    def test_stale_relax_saved_result_stamps_output_version(
        self, store: Any, monkeypatch: pytest.MonkeyPatch, cached: bool
    ) -> None:
        from precis.structure.relax import RelaxResult

        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store,
            qid,
            {
                "name": "Pd",
                "structure": {
                    **_SPEC,
                    "ops": [
                        {"op": "add_atom", "element": "Pd", "frac": [0.0, 0.0, 0.5]}
                    ],
                },
            },
        )
        assert sid is not None
        version = store.structure_version(sid)
        job = store.insert_ref(
            kind="job",
            slug=None,
            title="struct_relax",
            meta={
                "job_type": "struct_relax",
                "failure_class": "non-convergence",
                "params": {"on_version": version - 1, "fidelity": "emt"},
            },
            parent_id=sid,
        )
        store.add_tag(job.id, Tag.closed("STATUS", "failed"), set_by="system")
        if cached:

            def cache_hit(*args: Any, **kwargs: Any) -> RelaxResult:
                return RelaxResult(
                    rung="emt",
                    converged=True,
                    n_steps=0,
                    max_disp=0.0,
                    from_cache=True,
                )

            monkeypatch.setattr(StructureHandler, "_cache_hit_result", cache_hit)

        hub = Hub(store=store)
        step = compute_mod.harvest_measures(store, qid, hub=hub)
        assert step.ruled_out == 0
        assert any("relax[emt] result available" in note for note in step.notes)
        assert store.structure_version(sid) == version + 1
        assert (
            store.fetch_refs_by_ids({sid})[sid].meta["quest_relax_stale_dispatch_v"]
            == version + 1
        )
        step = compute_mod.harvest_measures(store, qid, hub=hub)
        assert step.ruled_out == 0
        assert store.structure_version(sid) == version + 1

    def test_current_version_input_relax_failure_still_rules_out(
        self, store: Any
    ) -> None:
        """The staleness guard must not shield a CURRENT-version refusal:
        ``params.on_version`` matching ``meta.version`` rules out exactly as
        before — the guard only rescues verdicts on superseded geometry."""
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Ra", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(sid, {"version": 3})
        job = store.insert_ref(
            kind="job",
            slug=None,
            title="struct_relax",
            meta={
                "job_type": "struct_relax",
                "failure_class": "input",
                "params": {"on_version": 3},
            },
            parent_id=sid,
        )
        store.add_tag(job.id, Tag.closed("STATUS", "failed"), set_by="system")
        step = compute_mod.harvest_measures(store, qid)
        assert step.ruled_out == 1
        assert any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))

    def test_infra_relax_failure_does_not_rule_out_candidate(self, store: Any) -> None:
        """The real bug this pins: a `struct_relax` job that failed for an
        INFRA reason (container/docker/executor died — ``failure_class=
        "infra"``) must NOT be laundered into a dead-end verdict on the
        candidate's stability. It stays eligible for retry."""
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        job = store.insert_ref(
            kind="job",
            slug=None,
            title="struct_relax",
            meta={"job_type": "struct_relax", "failure_class": "infra"},
            parent_id=sid,
        )
        store.add_tag(job.id, Tag.closed("STATUS", "failed"), set_by="system")
        step = compute_mod.harvest_measures(store, qid)
        assert step.ruled_out == 0
        assert not any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))

    def test_infra_relax_failure_with_hub_retries_once(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Dossier-owned-by-process: given a hub, a candidate's first infra failure gets its
        relax re-dispatched (via ``dispatch_relax``, same cell), the retry
        counter set to 1, and it is NOT ruled out — this is the actual fix for
        "infra failure laundered into dry"."""
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        job = store.insert_ref(
            kind="job",
            slug=None,
            title="struct_relax",
            meta={"job_type": "struct_relax", "failure_class": "infra"},
            parent_id=sid,
        )
        store.add_tag(job.id, Tag.closed("STATUS", "failed"), set_by="system")

        calls: list[dict[str, Any]] = []

        def _fake_relax(
            _s: Any, structure_ref_id: int, *, hub: Any = None, cell: Any = None
        ) -> str:
            calls.append(
                {"structure_ref_id": structure_ref_id, "hub": hub, "cell": cell}
            )
            return f"relax[ml] dispatched for {structure_ref_id}"

        monkeypatch.setattr(compute_mod, "dispatch_relax", _fake_relax)

        hub = object()
        step = compute_mod.harvest_measures(store, qid, hub=hub, relax_cell="inplane")
        assert step.ruled_out == 0
        assert not any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))
        assert len(calls) == 1
        assert calls[0] == {"structure_ref_id": sid, "hub": hub, "cell": "inplane"}
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_infra_retries") == 1
        # gr-linkify: bracketed handle in the retry note.
        from precis.utils import handle_registry

        handle = handle_registry.try_format("structure", sid)
        assert handle is not None
        assert any(
            f"infra failure for [{handle}] → re-dispatched" in n for n in step.notes
        )

    def test_infra_relax_failure_second_time_files_a_gripe_not_a_third_dispatch(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A second consecutive infra failure (retry already used) files a
        bounded gripe instead of retrying again — never rules the candidate
        out (still no physical verdict), and a subsequent harvest doesn't
        re-file (dedup on the structure id)."""
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(sid, {"quest_infra_retries": 1})  # already retried once
        job = store.insert_ref(
            kind="job",
            slug=None,
            title="struct_relax",
            meta={"job_type": "struct_relax", "failure_class": "infra"},
            parent_id=sid,
        )
        store.add_tag(job.id, Tag.closed("STATUS", "failed"), set_by="system")

        dispatch_calls: list[int] = []

        def _fake_dispatch_relax(_s: Any, sid: int, **_kw: Any) -> str:
            dispatch_calls.append(sid)
            return "relax[ml]"

        monkeypatch.setattr(compute_mod, "dispatch_relax", _fake_dispatch_relax)

        gripe_calls: list[dict[str, Any]] = []

        class _FakeGripeHandler:
            def __init__(self, *, hub: Any) -> None:
                self.hub = hub

            def put(self, *, text: str, tags: list[str] | None = None) -> None:
                gripe_calls.append({"text": text, "tags": tags})

        monkeypatch.setattr("precis.handlers.gripe.GripeHandler", _FakeGripeHandler)

        hub = object()
        step = compute_mod.harvest_measures(store, qid, hub=hub)
        assert step.ruled_out == 0
        assert not any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))
        assert dispatch_calls == []  # no third dispatch
        assert len(gripe_calls) == 1
        assert f"quest {qid}" in gripe_calls[0]["text"]
        # gr-linkify: bracketed handle in the gripe-filed note.
        from precis.utils import handle_registry

        handle = handle_registry.try_format("structure", sid)
        assert handle is not None
        assert any(
            f"infra failure persists for [{handle}] → gripe filed" in n
            for n in step.notes
        )
        assert (
            f"structure:{sid}" in gripe_calls[0]["text"]
            or str(sid) in gripe_calls[0]["text"]
        )
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_infra_retries") == 2

        # a re-harvest while still failed does not re-file (dedup)
        step2 = compute_mod.harvest_measures(store, qid, hub=hub)
        assert step2.ruled_out == 0
        assert len(gripe_calls) == 1  # unchanged

    def test_infra_gripe_names_the_real_executor_and_carries_the_error(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr309200: the auto-filed gripe must name the job's actual
        ``lease_host`` (not a hardcoded "spruce/executor"), and its detail
        must carry the failure ``error`` text that ``record_failure`` now
        mirrors onto ``refs.meta`` alongside ``failure_class``."""
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(sid, {"quest_infra_retries": 1})  # already retried once
        job = store.insert_ref(
            kind="job",
            slug=None,
            title="struct_relax",
            meta={
                "job_type": "struct_relax",
                "failure_class": "infra",
                "error": "container exited 137",
                "lease_host": "poplar",
            },
            parent_id=sid,
        )
        store.add_tag(job.id, Tag.closed("STATUS", "failed"), set_by="system")

        monkeypatch.setattr(
            compute_mod, "dispatch_relax", lambda *_a, **_kw: "relax[ml]"
        )

        gripe_calls: list[dict[str, Any]] = []

        class _FakeGripeHandler:
            def __init__(self, *, hub: Any) -> None:
                self.hub = hub

            def put(self, *, text: str, tags: list[str] | None = None) -> None:
                gripe_calls.append({"text": text, "tags": tags})

        monkeypatch.setattr("precis.handlers.gripe.GripeHandler", _FakeGripeHandler)

        compute_mod.harvest_measures(store, qid, hub=object())
        assert len(gripe_calls) == 1
        text = gripe_calls[0]["text"]
        assert "poplar" in text
        assert "spruce/executor" not in text
        assert "container exited 137" in text

    def test_infra_gripe_falls_back_to_generic_executor_when_no_lease_host(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A job that never made it to a claim never got ``lease_host``
        stamped — the gripe should still file cleanly, naming the generic
        "executor" fallback rather than crashing or leaving a blank."""
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(sid, {"quest_infra_retries": 1})  # already retried once
        job = store.insert_ref(
            kind="job",
            slug=None,
            title="struct_relax",
            meta={"job_type": "struct_relax", "failure_class": "infra"},
            parent_id=sid,
        )
        store.add_tag(job.id, Tag.closed("STATUS", "failed"), set_by="system")

        monkeypatch.setattr(
            compute_mod, "dispatch_relax", lambda *_a, **_kw: "relax[ml]"
        )

        gripe_calls: list[dict[str, Any]] = []

        class _FakeGripeHandler:
            def __init__(self, *, hub: Any) -> None:
                self.hub = hub

            def put(self, *, text: str, tags: list[str] | None = None) -> None:
                gripe_calls.append({"text": text, "tags": tags})

        monkeypatch.setattr("precis.handlers.gripe.GripeHandler", _FakeGripeHandler)

        compute_mod.harvest_measures(store, qid, hub=object())
        assert len(gripe_calls) == 1
        assert "— executor." in gripe_calls[0]["text"]

    # ── autocatpath (barrier lane) — §C mirror; a crashed NEB never rules out ──

    def _reaction_quest(self, store: Any) -> int:
        """A quest with a reaction config so the autocatpath (barrier) lane is live."""
        qid = _mk_quest(store, "A NO→NH₃ catalyst")
        store.stamp_ref_meta(
            qid, {"reaction_config": {"substrate": "NO", "target": "NH3"}}
        )
        return qid

    def _failed_autocatpath(self, store: Any, sid: int) -> None:
        """Legacy flat shape: a failed ``autocatpath_explore`` job directly on
        the candidate — retired by the seed/aggregate fan-out (47332ad3);
        nothing mints these anymore, so a failure here is always stale-era
        (gr191615 amnesty)."""
        from precis.store import Tag

        job = store.insert_ref(
            kind="job",
            slug=None,
            title="autocatpath_explore",
            meta={"job_type": "autocatpath_explore"},
            parent_id=sid,
        )
        store.add_tag(job.id, Tag.closed("STATUS", "failed"), set_by="system")

    def _failed_autocatpath_aggregate(
        self, store: Any, sid: int, job_meta: dict[str, Any] | None = None
    ) -> None:
        """Current fan-out shape: a failed ``autocatpath_aggregate`` job one
        level down, under the aggregate todo (``T_agg``, a direct child of the
        candidate) — mirrors what :func:`dispatch_autocatpath` mints (loosely,
        per ``_ensure_autocatpath_todo``'s shape)."""
        from precis.store import Tag

        agg_todo = store.insert_ref(
            kind="todo",
            slug=None,
            title="autocatpath aggregate",
            meta={"executor": "ssh_node", "job_type": "autocatpath_aggregate"},
            parent_id=sid,
        )
        job = store.insert_ref(
            kind="job",
            slug=None,
            title="autocatpath_aggregate",
            meta={"job_type": "autocatpath_aggregate", **(job_meta or {})},
            parent_id=agg_todo.id,
        )
        store.add_tag(job.id, Tag.closed("STATUS", "failed"), set_by="system")

    _OFF_LANE_ERR = (
        "unclaimable: pinned to target_node=cedar, which has left the "
        "ssh_node lane: no job_ssh_node pass has run there since "
        "2026-10-16T10:58Z (62.2h, budget 4.0h) and every claim path "
        "node-gates on the pin. Failed as infra so the bounded retry "
        "re-derives the pin (gr493226)."
    )

    def _off_lane_harness(
        self,
        store: Any,
        monkeypatch: pytest.MonkeyPatch,
        job_meta: dict[str, Any],
        *,
        dispatch_note: str = "autocatpath[ml]",
    ) -> tuple[int, int, list[int]]:
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(sid, {"quest_autocatpath_infra_retries": 2})
        self._failed_autocatpath_aggregate(store, sid, job_meta)
        calls: list[int] = []

        def _fake_dispatch(_s: Any, structure_ref_id: int, _c: Any, **_kw: Any) -> str:
            calls.append(structure_ref_id)
            return dispatch_note

        monkeypatch.setattr(compute_mod, "dispatch_autocatpath", _fake_dispatch)
        return qid, sid, calls

    def test_off_lane_reaped_aggregate_gets_amnesty(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr497193: an aggregate reaped for a pin to a retired-lane node is
        re-dispatched even with the retry budget spent, and the counter
        resets once the dispatch lands."""
        qid, sid, calls = self._off_lane_harness(
            store,
            monkeypatch,
            {"failure_class": "infra", "error": self._OFF_LANE_ERR},
        )
        step = compute_mod.harvest_measures(store, qid, hub=object())
        assert calls == [sid]
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_autocatpath_infra_retries") == 0
        assert any("amnesty re-dispatch" in n for n in step.notes)
        assert step.ruled_out == 0

    def test_off_lane_amnesty_keeps_counter_when_no_live_lane(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        qid, sid, calls = self._off_lane_harness(
            store,
            monkeypatch,
            {"failure_class": "infra", "error": self._OFF_LANE_ERR},
            dispatch_note=f"autocatpath refused for x: {compute_mod._NO_LIVE_LANE}",
        )
        compute_mod.harvest_measures(store, qid, hub=object())
        assert calls == [sid]
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_autocatpath_infra_retries") == 2

    def test_ordinary_infra_aggregate_failure_gets_no_amnesty(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An ordinary infra failure obeys the mechanical budget."""
        qid, sid, calls = self._off_lane_harness(
            store,
            monkeypatch,
            {"failure_class": "infra", "error": "OOM: killed by the kernel"},
        )
        store.stamp_ref_meta(qid, {"fidelity_mechanical_gpu_h_budget": 0})
        step = compute_mod.harvest_measures(store, qid, hub=object())
        assert calls == []
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_autocatpath_infra_retries") == 2
        assert any("GPU-h budget" in n for n in step.notes)

    def test_failed_autocatpath_never_rules_out_candidate(self, store: Any) -> None:
        """A failed legacy ``autocatpath_explore`` (retired pre-fan-out shape,
        47332ad3) exercises the gr191615 amnesty's note-only path (no hub —
        dry preview): it must NOT rule out, same as any autocatpath failure —
        a barrier crash is never a physical verdict on the material, unlike a
        relax non-convergence."""
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        self._failed_autocatpath(store, sid)

        step = compute_mod.harvest_measures(store, qid)  # no hub → note-only
        assert step.ruled_out == 0
        assert not any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))

    def test_failed_autocatpath_with_hub_retries_once(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Given a hub, a candidate's first autocatpath failure (current-path
        ``autocatpath_aggregate``) gets its barrier re-dispatched (via
        ``dispatch_autocatpath`` against the quest's reaction config), the
        per-lane counter set to 1, and it is NOT ruled out — the re-dispatch is
        what keeps the loop awaiting instead of reading the crash as a dry
        tick."""
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        self._failed_autocatpath_aggregate(store, sid)

        calls: list[dict[str, Any]] = []

        def _fake_autocatpath(
            _s: Any,
            structure_ref_id: int,
            config: Any,
            *,
            hub: Any = None,
            force_backend: Any = None,
            tier: str = compute_mod._TIER_NEB,
            **_kw: Any,
        ) -> str:
            calls.append(
                {
                    "structure_ref_id": structure_ref_id,
                    "hub": hub,
                    "config": config,
                    "tier": tier,
                }
            )
            return f"autocatpath[ml] dispatched for {structure_ref_id}"

        monkeypatch.setattr(compute_mod, "dispatch_autocatpath", _fake_autocatpath)

        hub = object()
        step = compute_mod.harvest_measures(store, qid, hub=hub)
        assert step.ruled_out == 0
        assert not any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))
        assert len(calls) == 1
        assert calls[0]["structure_ref_id"] == sid
        assert calls[0]["hub"] is hub
        assert calls[0]["config"] == {"substrate": "NO", "target": "NH3"}
        # the fixture's aggregate job carries no stamped pathway → neb
        assert calls[0]["tier"] == compute_mod._TIER_NEB
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_autocatpath_infra_retries") == 1

    def test_autocatpath_redispatch_held_by_restale_cap_zero(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr543908: ``fidelity_restale_cap=0`` holds the harvest's automatic
        re-dispatches too — a failed aggregate is noted as held, nothing is
        minted and the retry counter is untouched."""
        qid = self._reaction_quest(store)
        store.stamp_ref_meta(qid, {"fidelity_restale_cap": 0})
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        self._failed_autocatpath_aggregate(store, sid)

        calls: list[int] = []
        monkeypatch.setattr(
            compute_mod, "dispatch_autocatpath", lambda *a, **k: calls.append(1)
        )

        step = compute_mod.harvest_measures(store, qid, hub=object())
        assert calls == []
        assert step.ruled_out == 0
        assert any("fidelity_restale_cap=0" in n for n in step.notes)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "quest_autocatpath_infra_retries" not in meta

    def test_failed_autocatpath_second_time_files_a_gripe_not_a_third_dispatch(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A second consecutive autocatpath failure (retry already used, current
        path ``autocatpath_aggregate``) files a bounded ``autocatpath``-lane
        gripe instead of retrying again — never rules out, and a subsequent
        harvest doesn't re-file (dedup)."""
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid, {"quest_autocatpath_infra_retries": 1}
        )  # retried once
        self._failed_autocatpath_aggregate(store, sid)

        dispatch_calls: list[int] = []

        def _fake_dispatch_autocatpath(
            _s: Any, sid: int, _config: Any, **_kw: Any
        ) -> str:
            dispatch_calls.append(sid)
            return "autocatpath[ml]"

        monkeypatch.setattr(
            compute_mod, "dispatch_autocatpath", _fake_dispatch_autocatpath
        )

        gripe_calls: list[dict[str, Any]] = []

        class _FakeGripeHandler:
            def __init__(self, *, hub: Any) -> None:
                self.hub = hub

            def put(self, *, text: str, tags: list[str] | None = None) -> None:
                gripe_calls.append({"text": text, "tags": tags})

        monkeypatch.setattr("precis.handlers.gripe.GripeHandler", _FakeGripeHandler)

        hub = object()
        step = compute_mod.harvest_measures(store, qid, hub=hub)
        assert step.ruled_out == 0
        assert not any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))
        assert dispatch_calls == []  # no third dispatch
        assert len(gripe_calls) == 1
        assert "autocatpath" in gripe_calls[0]["text"]
        assert f"quest {qid}" in gripe_calls[0]["text"]
        assert gripe_calls[0]["tags"] == ["quest-infra-failure"]
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_autocatpath_infra_retries") == 2

        # a re-harvest while still failed does not re-file (dedup)
        step2 = compute_mod.harvest_measures(store, qid, hub=hub)
        assert step2.ruled_out == 0
        assert len(gripe_calls) == 1  # unchanged

    @staticmethod
    def _refuse_no_live_lane(monkeypatch: pytest.MonkeyPatch) -> list[int]:
        """Dispatch stub returning the gr495691 refusal (nothing minted)."""
        calls: list[int] = []

        def _fake(_s: Any, sid: int, _config: Any, **_kw: Any) -> str:
            calls.append(sid)
            return _NO_LIVE_LANE_NOTE

        monkeypatch.setattr(compute_mod, "dispatch_autocatpath", _fake)
        return calls

    @staticmethod
    def _gripe_spy(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
        gripes: list[dict[str, Any]] = []

        class _FakeGripeHandler:
            def __init__(self, *, hub: Any) -> None:
                self.hub = hub

            def put(self, *, text: str, tags: list[str] | None = None) -> None:
                gripes.append({"text": text, "tags": tags})

        monkeypatch.setattr("precis.handlers.gripe.GripeHandler", _FakeGripeHandler)
        return gripes

    def test_aggregate_retry_held_when_no_live_lane_counter_survives(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr495691: a refused re-dispatch minted nothing, so the infra-retry
        counter neither bumps nor resets, no gripe is filed, and the refusal's
        ``next:`` reaches the notes once. Repeated harvests loop on nothing."""
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        # _MAX_INFRA_RETRIES is 1: counter 0 is the retry rung (1 = gripe rung).
        store.stamp_ref_meta(sid, {"quest_autocatpath_infra_retries": 0})
        self._failed_autocatpath_aggregate(store, sid)
        calls = self._refuse_no_live_lane(monkeypatch)
        gripes = self._gripe_spy(monkeypatch)
        for _ in range(3):
            step = compute_mod.harvest_measures(store, qid, hub=object())
            meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
            assert meta.get("quest_autocatpath_infra_retries") == 0
            held = [n for n in step.notes if "no live lane" in n]
            assert len(held) == 1 and "next:" in held[0]
            assert not any("→ re-dispatched" in n for n in step.notes)
        assert len(calls) == 3  # one refused attempt per harvest, no more
        assert gripes == []
        assert not any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))

    def test_amnesty_held_when_no_live_lane_keeps_counter(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(sid, {"quest_autocatpath_infra_retries": 2})
        self._failed_autocatpath(store, sid)  # legacy explore job
        self._refuse_no_live_lane(monkeypatch)
        gripes = self._gripe_spy(monkeypatch)
        step = compute_mod.harvest_measures(store, qid, hub=object())
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_autocatpath_infra_retries") == 2  # not reset to 0
        assert any("no live lane" in n and "next:" in n for n in step.notes)
        assert not any("amnesty re-dispatch via" in n for n in step.notes)
        assert gripes == []

    def test_stuck_seed_retry_held_when_no_live_lane_keeps_counter(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        self._stuck_seed(store, sid)
        self._refuse_no_live_lane(monkeypatch)
        gripes = self._gripe_spy(monkeypatch)
        for _ in range(3):
            step = compute_mod.harvest_measures(store, qid, hub=object())
            meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
            assert "quest_seed_infra_retries" not in meta  # never burned
            assert any("no live lane" in n and "next:" in n for n in step.notes)
        assert gripes == []

    @pytest.mark.parametrize(
        "note",
        [
            "autocatpath skipped: compute lane suspended via "
            "PRECIS_SUSPENDED_JOB_TYPES (structure 1)",
            "autocatpath dispatch failed for fe-slab: export (boom)",
        ],
    )
    def test_stuck_seed_non_mint_dispatch_is_not_an_attempt(
        self, store: Any, monkeypatch: pytest.MonkeyPatch, note: str
    ) -> None:
        """gr521073: a dispatch that skipped/failed (suspended lane, export
        error, mint exception — anything but the ``autocatpath[…]
        dispatched`` success shape) minted nothing, so it must not spend
        the seed lane's retry budget. Before the gate, every non-refusal
        note counted as a landed retry: the next harvest reached the gripe
        rung and re-filed the SAME stale failed seed job, again each 6h
        window — the "re-files from stale failure counts" pattern the
        cluster's gripes showed."""
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        self._stuck_seed(store, sid)
        calls: list[int] = []

        def _fake(_s: Any, structure_ref_id: int, _config: Any, **_kw: Any) -> str:
            calls.append(structure_ref_id)
            return note

        monkeypatch.setattr(compute_mod, "dispatch_autocatpath", _fake)
        gripes = self._gripe_spy(monkeypatch)
        for _ in range(3):
            step = compute_mod.harvest_measures(store, qid, hub=object())
            meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
            assert "quest_seed_infra_retries" not in meta  # never burned
            held = [n for n in step.notes if "minted nothing" in n]
            assert len(held) == 1 and note in held[0]
            assert not any("→ re-dispatched" in n for n in step.notes)
        assert len(calls) == 3  # still tries to repair each pass
        assert gripes == []
        assert not any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))

    def test_aggregate_retry_non_mint_dispatch_keeps_counter(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The aggregate lane's own counter has the same defect shape: a
        non-minting retry note must leave ``quest_autocatpath_infra_retries``
        where it is, so the gripe rung never fires on the stale aggregate."""
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(sid, {"quest_autocatpath_infra_retries": 0})
        self._failed_autocatpath_aggregate(store, sid)
        monkeypatch.setattr(
            compute_mod,
            "dispatch_autocatpath",
            lambda *_a, **_k: "autocatpath skipped: compute lane suspended",
        )
        gripes = self._gripe_spy(monkeypatch)
        for _ in range(3):
            step = compute_mod.harvest_measures(store, qid, hub=object())
            meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
            assert meta.get("quest_autocatpath_infra_retries") == 0
            assert any("minted nothing" in n for n in step.notes)
            assert not any("→ re-dispatched" in n for n in step.notes)
        assert gripes == []

    def test_stale_explore_amnesty_non_mint_keeps_counter(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The amnesty reset, too, waits for a dispatch that LANDS: a
        skip/failure note leaves the counter untouched and claims no
        re-dispatch."""
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(sid, {"quest_autocatpath_infra_retries": 2})
        self._failed_autocatpath(store, sid)  # legacy explore job
        monkeypatch.setattr(
            compute_mod,
            "dispatch_autocatpath",
            lambda *_a, **_k: "autocatpath skipped: compute lane suspended",
        )
        gripes = self._gripe_spy(monkeypatch)
        step = compute_mod.harvest_measures(store, qid, hub=object())
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_autocatpath_infra_retries") == 2  # not reset
        assert any("minted nothing" in n for n in step.notes)
        assert not any("amnesty re-dispatch via" in n for n in step.notes)
        assert gripes == []

    def test_stale_explore_failure_amnesty_redispatches_and_resets_counter(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr191615: a failed legacy ``autocatpath_explore`` job is always
        stale pre-fan-out signal, so it gets a one-shot amnesty even when the
        §C counter is already exhausted — bypasses the ladder (no gripe),
        re-dispatches via the current seed/aggregate path, and resets the
        counter to 0 for the fresh run's own full retry-once-then-gripe."""
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid, {"quest_autocatpath_infra_retries": 2}
        )  # already exhausted by the dead poison-fail era
        self._failed_autocatpath(store, sid)

        dispatch_calls: list[dict[str, Any]] = []

        def _fake_dispatch_autocatpath(
            _s: Any, structure_ref_id: int, _config: Any, **_kw: Any
        ) -> str:
            dispatch_calls.append({"structure_ref_id": structure_ref_id})
            return "autocatpath[ml]"

        monkeypatch.setattr(
            compute_mod, "dispatch_autocatpath", _fake_dispatch_autocatpath
        )

        gripe_calls: list[dict[str, Any]] = []

        class _FakeGripeHandler:
            def __init__(self, *, hub: Any) -> None:
                self.hub = hub

            def put(self, *, text: str, tags: list[str] | None = None) -> None:
                gripe_calls.append({"text": text, "tags": tags})

        monkeypatch.setattr("precis.handlers.gripe.GripeHandler", _FakeGripeHandler)

        hub = object()
        step = compute_mod.harvest_measures(store, qid, hub=hub)
        assert step.ruled_out == 0
        assert not any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))
        assert len(dispatch_calls) == 1
        assert dispatch_calls[0]["structure_ref_id"] == sid
        assert gripe_calls == []
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_autocatpath_infra_retries") == 0

    def test_latest_autocatpath_job_prefers_newer_aggregate_over_stale_explore(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A candidate with an older failed legacy ``autocatpath_explore`` AND
        a newer failed ``autocatpath_aggregate`` must be seen via the newer
        aggregate (``_latest_autocatpath_job``'s cross-shape ORDER BY) —
        harvest takes the counter-ladder path (dispatch + counter → 1), NOT
        the stale-era amnesty (which would reset the counter to 0)."""
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        self._failed_autocatpath(store, sid)  # older, legacy shape
        self._failed_autocatpath_aggregate(store, sid)  # newer, current shape

        dispatch_calls: list[dict[str, Any]] = []

        def _fake_dispatch_autocatpath(
            _s: Any, structure_ref_id: int, _config: Any, **_kw: Any
        ) -> str:
            dispatch_calls.append({"structure_ref_id": structure_ref_id})
            return "autocatpath[ml]"

        monkeypatch.setattr(
            compute_mod, "dispatch_autocatpath", _fake_dispatch_autocatpath
        )

        hub = object()
        step = compute_mod.harvest_measures(store, qid, hub=hub)
        assert step.ruled_out == 0
        assert len(dispatch_calls) == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_autocatpath_infra_retries") == 1

    # ── stuck-seed repair (qu164903) — the seed-level fallback ─────────

    def _stuck_seed(
        self,
        store: Any,
        sid: int,
        *,
        todo_status: str | None = None,
        job_meta: dict[str, Any] | None = None,
    ) -> tuple[int, int]:
        """The state ``_stuck_seed_failure`` exists to see: a failed
        ``autocatpath_seed`` job under a still-open seed todo, with NO
        ``autocatpath_aggregate`` job minted anywhere under the candidate
        (the aggregate only mints once every seed todo resolves — so this IS
        the "wedged" shape, not an approximation of it). One level deeper
        than :meth:`_failed_autocatpath_aggregate` above."""
        from precis.store import Tag

        agg_todo = store.insert_ref(
            kind="todo",
            slug=None,
            title="autocatpath aggregate",
            meta={"executor": "ssh_node", "job_type": "autocatpath_aggregate"},
            parent_id=sid,
        )
        seed_todo = store.insert_ref(
            kind="todo",
            slug=None,
            title="autocatpath seed",
            meta={"auto_check": {"type": "child_job_succeeded"}},
            parent_id=agg_todo.id,
        )
        if todo_status:
            store.add_tag(
                seed_todo.id, Tag.closed("STATUS", todo_status), set_by="system"
            )
        job = store.insert_ref(
            kind="job",
            slug=None,
            title="autocatpath_seed",
            meta={"job_type": "autocatpath_seed", **(job_meta or {})},
            parent_id=seed_todo.id,
        )
        store.add_tag(job.id, Tag.closed("STATUS", "failed"), set_by="system")
        return agg_todo.id, seed_todo.id

    def _timeout_harness(
        self, store: Any, monkeypatch: pytest.MonkeyPatch, *, ran_wall: int | None
    ) -> tuple[int, int, list[int], list[dict[str, Any]]]:
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        jm: dict[str, Any] = {"failure_class": "timeout"}
        if ran_wall is not None:
            jm["params"] = {"resources": {"wall_seconds": ran_wall}}
        self._stuck_seed(store, sid, job_meta=jm)
        calls: list[int] = []
        gripes: list[dict[str, Any]] = []

        def _fake_dispatch(_s: Any, structure_ref_id: int, _c: Any, **_kw: Any) -> str:
            calls.append(structure_ref_id)
            _kw["minted_by_node"]["gpu"] = 1
            return "autocatpath[ml]"

        class _FakeGripeHandler:
            def __init__(self, *, hub: Any) -> None:
                pass

            def put(self, *, text: str, tags: list[str] | None = None) -> None:
                gripes.append({"text": text})

        monkeypatch.setattr(compute_mod, "dispatch_autocatpath", _fake_dispatch)
        monkeypatch.setattr("precis.handlers.gripe.GripeHandler", _FakeGripeHandler)
        monkeypatch.delenv(compute_mod._AUTOCATPATH_WALL_SECONDS_ENV, raising=False)
        monkeypatch.delenv(
            compute_mod._AUTOCATPATH_VERIFY_WALL_SECONDS_ENV, raising=False
        )
        return qid, sid, calls, gripes

    def test_timeout_seed_at_same_wall_is_held_and_noted_once(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        qid, sid, calls, gripes = self._timeout_harness(
            store,
            monkeypatch,
            ran_wall=None,  # missing → general default
        )
        hub = object()
        step1 = compute_mod.harvest_measures(store, qid, hub=hub)
        step2 = compute_mod.harvest_measures(store, qid, hub=hub)
        assert calls == []
        assert gripes == []
        assert step1.ruled_out == 0
        assert not any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "quest_seed_infra_retries" not in meta
        assert meta.get("quest_seed_timeout_noted")
        held = [n for n in step1.notes if "timed out at the neb wall (86400s)" in n]
        assert len(held) == 1 and "not an infra fault" in held[0]
        assert not any("timed out" in n for n in step2.notes)  # noted once

    def test_invalid_geometry_seed_is_held_not_retried_or_gripe_filed(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr497198/gr497203: a seed the candidate's own geometry validation
        rejected fails identically on every node, so the infra ladder must
        neither re-dispatch it nor file a quest-infra-failure gripe."""
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        self._stuck_seed(
            store,
            sid,
            job_meta={
                "failure_class": "invalid-geometry",
                "error": "ValueError: placement {'symbol': 'H'} puts H 1.10 A "
                "from Pd33 in the slab -- inside it, not on it.",
            },
        )
        calls: list[int] = []
        gripes: list[dict[str, Any]] = []

        class _FakeGripeHandler:
            def __init__(self, *, hub: Any) -> None:
                pass

            def put(self, *, text: str, tags: list[str] | None = None) -> None:
                gripes.append({"text": text})

        monkeypatch.setattr(
            compute_mod,
            "dispatch_autocatpath",
            lambda _s, structure_ref_id, _c, **_kw: calls.append(structure_ref_id),
        )
        monkeypatch.setattr("precis.handlers.gripe.GripeHandler", _FakeGripeHandler)
        hub = object()
        step1 = compute_mod.harvest_measures(store, qid, hub=hub)
        step2 = compute_mod.harvest_measures(store, qid, hub=hub)
        assert calls == []
        assert gripes == []
        assert step1.ruled_out == 0
        assert not any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "quest_seed_infra_retries" not in meta
        assert meta.get("quest_seed_geometry_noted")
        held = [n for n in step1.notes if "rejected the candidate geometry" in n]
        assert len(held) == 1 and "inside it, not on it" in held[0]
        assert not any("rejected the candidate geometry" in n for n in step2.notes)

    def _geometry_release_harness(
        self, store: Any, monkeypatch: pytest.MonkeyPatch, job_meta: dict[str, Any]
    ) -> tuple[int, int, list[int], list[dict[str, Any]]]:
        """A candidate wedged on an invalid-geometry seed, with dispatch and
        the gripe handler faked — the shape st497185 sat in (gr498293)."""
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        self._stuck_seed(store, sid, job_meta=job_meta)
        calls: list[int] = []
        gripes: list[dict[str, Any]] = []

        def _fake_dispatch(_s: Any, structure_ref_id: int, _c: Any, **_kw: Any) -> str:
            calls.append(structure_ref_id)
            return "autocatpath[ml]"

        class _FakeGripeHandler:
            def __init__(self, *, hub: Any) -> None:
                pass

            def put(self, *, text: str, tags: list[str] | None = None) -> None:
                gripes.append({"text": text})

        monkeypatch.setattr(compute_mod, "dispatch_autocatpath", _fake_dispatch)
        monkeypatch.setattr("precis.handlers.gripe.GripeHandler", _FakeGripeHandler)
        return qid, sid, calls, gripes

    def test_geometry_hold_releases_when_seed_was_minted_on_old_engine(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr498293/st497185: a seed stamped ``params.engine_token`` under an
        engine that has since moved must NOT be held — the rejection was a
        pre-fix engine bug, so the retry ladder gets a fresh dispatch."""
        qid, sid, calls, gripes = self._geometry_release_harness(
            store,
            monkeypatch,
            job_meta={
                "failure_class": "invalid-geometry",
                "params": {"engine_token": "0.0.0-definitely-retired"},
            },
        )
        step = compute_mod.harvest_measures(store, qid, hub=object())
        assert calls == [sid]
        assert gripes == []
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_seed_infra_retries") == 1
        assert not meta.get("quest_seed_geometry_noted")
        assert any("geometry hold released" in n for n in step.notes)

    def test_geometry_hold_stays_for_same_engine_stamp(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        qid, sid, calls, gripes = self._geometry_release_harness(
            store,
            monkeypatch,
            job_meta={
                "failure_class": "invalid-geometry",
                "params": {"engine_token": compute_mod._autocatpath_engine_token()},
            },
        )
        compute_mod.harvest_measures(store, qid, hub=object())
        assert calls == []
        assert gripes == []
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_seed_geometry_noted")

    def test_geometry_hold_prestamp_releases_on_moved_content_key(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pre-stamp jobs (no ``params.engine_token``): the hold releases
        when the stored ``params.content_key`` no longer recomputes under
        the current engine token — the same "engine moved" evidence,
        recovered from the idem key itself."""
        qid, sid, calls, gripes = self._geometry_release_harness(
            store,
            monkeypatch,
            job_meta={
                "failure_class": "invalid-geometry",
                "params": {
                    "config": {"name": "rx", "slab": {"element": "Pd"}},
                    "slab_extxyz": "1\nx\nH 0 0 0\n",
                    "seed": 0,
                    "model_index": 0,
                    # A key minted under a DIFFERENT engine token.
                    "content_key": "0" * 64,
                },
            },
        )
        compute_mod.harvest_measures(store, qid, hub=object())
        assert calls == [sid]
        assert gripes == []

    def test_geometry_hold_prestamp_stays_on_matching_content_key(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pre-stamp job whose stored key still recomputes under the current
        engine → the rejection is current-engine evidence → keep the hold."""
        config = {"name": "rx", "slab": {"element": "Pd"}}
        slab = "1\nx\nH 0 0 0\n"
        qid, sid, calls, gripes = self._geometry_release_harness(
            store,
            monkeypatch,
            job_meta={
                "failure_class": "invalid-geometry",
                "params": {
                    "config": config,
                    "slab_extxyz": slab,
                    "seed": 0,
                    "model_index": 0,
                    "content_key": compute_mod._autocatpath_seed_content_key(
                        config, slab, 0, 0
                    ),
                },
            },
        )
        compute_mod.harvest_measures(store, qid, hub=object())
        assert calls == []
        assert gripes == []
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_seed_geometry_noted")

    def test_timeout_seed_with_raised_retry_wall_is_redispatched(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        qid, sid, calls, gripes = self._timeout_harness(
            store, monkeypatch, ran_wall=5400
        )
        monkeypatch.setattr(compute_mod, "_retry_tier", lambda *_a: "verify")
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERIFY_WALL_SECONDS_ENV, "20000")
        step = compute_mod.harvest_measures(store, qid, hub=object())
        assert calls == [sid]
        assert gripes == []
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("barrier_mechanical_reruns") == 1
        assert not any("timed out" in n for n in step.notes)

    @pytest.mark.parametrize(
        ("ran_wall", "redispatched"), [(64800, True), (86400, True), (172800, False)]
    )
    def test_verify_seed_killed_at_old_floor_is_released_by_default(
        self,
        store: Any,
        monkeypatch: pytest.MonkeyPatch,
        ran_wall: int,
        redispatched: bool,
    ) -> None:
        """Older 64800 s/86400 s verify timeouts are eligible under the
        existing bounded retry policy once the default grows to 172800 s.
        A seed killed at the new wall stays held."""
        qid, sid, calls, gripes = self._timeout_harness(
            store, monkeypatch, ran_wall=ran_wall
        )
        monkeypatch.setattr(compute_mod, "_retry_tier", lambda *_a: "verify")
        step = compute_mod.harvest_measures(store, qid, hub=object())
        assert gripes == []
        assert calls == ([sid] if redispatched else [])
        held = [n for n in step.notes if "timed out at the verify wall" in n]
        assert bool(held) is not redispatched

    def test_timeout_seed_that_ran_unreserved_retries_at_same_wall(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr491098: a deadline kill on a job that claimed with its
        ``requires`` dropped (``meta.requires_dropped`` — the slot gate
        vanished in a heartbeat-dark window and co-claimed siblings ran it
        contended) says nothing about the seed's solo cost, so the same-wall
        hold doesn't apply — it re-dispatches like an infra retry."""
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        self._stuck_seed(
            store,
            sid,
            job_meta={
                "failure_class": "timeout",
                "requires_dropped": ["gpu"],
                "params": {"resources": {"wall_seconds": 5400}},
            },
        )
        calls: list[int] = []
        gripes: list[dict[str, Any]] = []

        def _fake_dispatch(_s: Any, structure_ref_id: int, _c: Any, **_kw: Any) -> str:
            calls.append(structure_ref_id)
            _kw["minted_by_node"]["gpu"] = 1
            return "autocatpath[ml]"

        class _FakeGripeHandler:
            def __init__(self, *, hub: Any) -> None:
                pass

            def put(self, *, text: str, tags: list[str] | None = None) -> None:
                gripes.append({"text": text})

        monkeypatch.setattr(compute_mod, "dispatch_autocatpath", _fake_dispatch)
        monkeypatch.setattr("precis.handlers.gripe.GripeHandler", _FakeGripeHandler)
        monkeypatch.delenv(compute_mod._AUTOCATPATH_WALL_SECONDS_ENV, raising=False)
        monkeypatch.delenv(
            compute_mod._AUTOCATPATH_VERIFY_WALL_SECONDS_ENV, raising=False
        )
        step = compute_mod.harvest_measures(store, qid, hub=object())
        assert calls == [sid]
        assert gripes == []
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("barrier_mechanical_reruns") == 1
        assert "quest_seed_timeout_noted" not in meta
        assert not any("timed out" in n for n in step.notes)

    def test_non_timeout_failed_seed_still_retries_with_pinned_wall(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """failure_class='infra' at an unraised wall: the bounded mechanical retry path."""
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        self._stuck_seed(store, sid, job_meta={"failure_class": "infra"})
        calls: list[int] = []

        def _fake_dispatch(_s: Any, structure_ref_id: int, _c: Any, **_kw: Any) -> str:
            calls.append(structure_ref_id)
            _kw["minted_by_node"]["gpu"] = 1
            return "autocatpath[ml]"

        monkeypatch.setattr(compute_mod, "dispatch_autocatpath", _fake_dispatch)
        compute_mod.harvest_measures(store, qid, hub=object())
        assert calls == [sid]
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("barrier_mechanical_reruns") == 1
        assert "quest_seed_timeout_noted" not in meta

    def test_stuck_seed_with_hub_retries_once_then_gripes_on_recurrence(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The full seed-lane ladder progression on its OWN windowed counter
        (``quest_seed_infra_retries``, independent of
        ``quest_autocatpath_infra_retries``): first stuck-seed harvest
        re-dispatches (no gripe); the seed job is still failed and no
        aggregate has minted (the fake dispatch is a no-op stub, same as the
        aggregate-lane tests above), so a second harvest — still within the
        6h window — gripes instead of dispatching a third time; a third
        harvest dedups (no re-file)."""
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        self._stuck_seed(store, sid)

        dispatch_calls: list[dict[str, Any]] = []

        def _fake_dispatch_autocatpath(
            _s: Any, structure_ref_id: int, config: Any, **_kw: Any
        ) -> str:
            dispatch_calls.append(
                {"structure_ref_id": structure_ref_id, "config": config}
            )
            return f"autocatpath[ml] dispatched for {structure_ref_id}"

        monkeypatch.setattr(
            compute_mod, "dispatch_autocatpath", _fake_dispatch_autocatpath
        )

        gripe_calls: list[dict[str, Any]] = []

        class _FakeGripeHandler:
            def __init__(self, *, hub: Any) -> None:
                self.hub = hub

            def put(self, *, text: str, tags: list[str] | None = None) -> None:
                gripe_calls.append({"text": text, "tags": tags})

        monkeypatch.setattr("precis.handlers.gripe.GripeHandler", _FakeGripeHandler)

        hub = object()

        step1 = compute_mod.harvest_measures(store, qid, hub=hub)
        assert step1.ruled_out == 0
        assert not any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))
        assert len(dispatch_calls) == 1
        assert dispatch_calls[0]["structure_ref_id"] == sid
        assert gripe_calls == []
        meta1 = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta1.get("quest_seed_infra_retries") == 1
        # the aggregate/explore-lane counter is untouched — separate budget.
        assert "quest_autocatpath_infra_retries" not in meta1
        # gr-linkify: bracketed handle in the seed-lane retry note.
        from precis.utils import handle_registry

        handle = handle_registry.try_format("structure", sid)
        assert handle is not None
        assert any(
            f"stuck seed for [{handle}] → re-dispatched" in n for n in step1.notes
        )

        step2 = compute_mod.harvest_measures(store, qid, hub=hub)
        assert step2.ruled_out == 0
        assert len(dispatch_calls) == 1  # no third dispatch
        assert len(gripe_calls) == 1
        assert "autocatpath-seed" in gripe_calls[0]["text"]
        assert f"quest {qid}" in gripe_calls[0]["text"]
        meta2 = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta2.get("quest_seed_infra_retries") == 2
        assert any(
            f"stuck seed persists for [{handle}] → gripe filed" in n
            for n in step2.notes
        )

        # a third harvest while still stuck does not re-file (dedup).
        step3 = compute_mod.harvest_measures(store, qid, hub=hub)
        assert step3.ruled_out == 0
        assert len(gripe_calls) == 1  # unchanged
        meta3 = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta3.get("quest_seed_infra_retries") == 2  # not bumped further

    def test_aggregate_failure_takes_precedence_over_older_stuck_seed(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A candidate with an OLDER stuck seed (no aggregate minted for that
        tree) plus a NEWER tree whose aggregate already failed — the ladder
        must act on the aggregate branch only (``_latest_autocatpath_job``
        wins the ``or``), never double-retrying via the seed fallback too."""
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        self._stuck_seed(store, sid)  # older tree, wedged behind a dead seed
        self._failed_autocatpath_aggregate(store, sid)  # newer tree, aggregate failed

        dispatch_calls: list[dict[str, Any]] = []

        def _fake_dispatch_autocatpath(
            _s: Any, structure_ref_id: int, _config: Any, **_kw: Any
        ) -> str:
            dispatch_calls.append({"structure_ref_id": structure_ref_id})
            return "autocatpath[ml]"

        monkeypatch.setattr(
            compute_mod, "dispatch_autocatpath", _fake_dispatch_autocatpath
        )

        hub = object()
        step = compute_mod.harvest_measures(store, qid, hub=hub)
        assert step.ruled_out == 0
        assert len(dispatch_calls) == 1  # ONE dispatch, not two
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_autocatpath_infra_retries") == 1
        assert "quest_seed_infra_retries" not in meta  # seed lane never touched

    def _tree(
        self,
        store: Any,
        sid: int,
        *,
        seed_ok: bool,
        n_seeds: int,
        agg_status: str | None,
    ) -> None:
        """One T_agg tree: ``n_seeds`` seed todos each with one seed job
        (succeeded + todo done when ``seed_ok``, else failed on an open
        todo with a 5400s wall), and an aggregate job iff ``agg_status``."""
        from precis.store import Tag

        agg_todo = store.insert_ref(
            kind="todo",
            slug=None,
            title="autocatpath aggregate",
            meta={"executor": "ssh_node", "job_type": "autocatpath_aggregate"},
            parent_id=sid,
        )
        for _ in range(n_seeds):
            seed_todo = store.insert_ref(
                kind="todo",
                slug=None,
                title="autocatpath seed",
                meta={"auto_check": {"type": "child_job_succeeded"}},
                parent_id=agg_todo.id,
            )
            if seed_ok:
                store.add_tag(
                    seed_todo.id, Tag.closed("STATUS", "done"), set_by="system"
                )
            job = store.insert_ref(
                kind="job",
                slug=None,
                title="autocatpath_seed",
                meta={
                    "job_type": "autocatpath_seed",
                    "params": {"resources": {"wall_seconds": 5400}},
                },
                parent_id=seed_todo.id,
            )
            store.add_tag(
                job.id,
                Tag.closed("STATUS", "succeeded" if seed_ok else "failed"),
                set_by="system",
            )
        if agg_status:
            agg = store.insert_ref(
                kind="job",
                slug=None,
                title="autocatpath_aggregate",
                meta={"job_type": "autocatpath_aggregate"},
                parent_id=agg_todo.id,
            )
            store.add_tag(agg.id, Tag.closed("STATUS", agg_status), set_by="system")

    def _capture_dispatch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> list[dict[str, Any]]:
        calls: list[dict[str, Any]] = []

        def _fake(_s: Any, structure_ref_id: int, _c: Any, **kw: Any) -> str:
            calls.append({"sid": structure_ref_id, **kw})
            return "autocatpath[ml]"

        monkeypatch.setattr(compute_mod, "dispatch_autocatpath", _fake)
        return calls

    def test_newer_stuck_verify_tree_repaired_despite_older_succeeded_neb(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """qu164903 2026-10-04: older neb tree's aggregate succeeded, newer
        verify tree's 3 seeds all failed (no aggregate minted) — the newest
        tree is the truth, so the stuck seeds are re-dispatched."""
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        self._tree(store, sid, seed_ok=True, n_seeds=1, agg_status="succeeded")
        self._tree(store, sid, seed_ok=False, n_seeds=3, agg_status=None)
        calls = self._capture_dispatch(monkeypatch)
        monkeypatch.setattr(compute_mod, "_retry_tier", lambda *_a: "verify")
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERIFY_WALL_SECONDS_ENV, "28800")

        step = compute_mod.harvest_measures(store, qid, hub=object())

        assert [c["sid"] for c in calls] == [sid]
        assert calls[0]["tier"] == "verify"
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_seed_infra_retries") == 1
        from precis.utils import handle_registry

        handle = handle_registry.try_format("structure", sid)
        assert any(
            f"stuck seed for [{handle}] → re-dispatched" in n for n in step.notes
        )

    def test_older_stalled_tree_stays_dormant_when_newer_aggregate_succeeded(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        self._tree(store, sid, seed_ok=False, n_seeds=3, agg_status=None)
        self._tree(store, sid, seed_ok=True, n_seeds=1, agg_status="succeeded")
        calls = self._capture_dispatch(monkeypatch)

        compute_mod.harvest_measures(store, qid, hub=object())

        assert calls == []
        assert compute_mod._stuck_seed_failure(store, sid) is None
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "quest_seed_infra_retries" not in meta

    def test_stuck_seed_latched_child_failed_final_still_repaired(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A seed todo latched ``child-failed-final`` (the todo-tree
        sweeper's OWN, unrelated terminal park — an exhausted lease-expiry
        orphan-retry budget, see ``utils/job_bubble.py``) must still be
        repaired here: this ladder keys off the seed JOB's own ``STATUS``,
        never that tag."""
        from precis.store import Tag

        qid = self._reaction_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        _agg_todo_id, seed_todo_id = self._stuck_seed(store, sid)
        store.add_tag(seed_todo_id, Tag.open("child-failed-final"), set_by="system")

        calls: list[int] = []

        def _fake_dispatch_autocatpath(
            _s: Any, structure_ref_id: int, _config: Any, **_kw: Any
        ) -> str:
            calls.append(structure_ref_id)
            return "autocatpath[ml]"

        monkeypatch.setattr(
            compute_mod, "dispatch_autocatpath", _fake_dispatch_autocatpath
        )

        hub = object()
        step = compute_mod.harvest_measures(store, qid, hub=hub)
        assert step.ruled_out == 0
        assert calls == [sid]
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("quest_seed_infra_retries") == 1


# ── _stuck_seed_failure — direct unit coverage ──────────────────────────


class TestStuckSeedFailure:
    """Direct coverage of :func:`compute_mod._stuck_seed_failure` — a pure
    ``refs``/``tags`` query, so the §B-1 fan-out tree (candidate -> T_agg ->
    seed todo -> seed job) is built by hand here rather than through a real
    :func:`compute_mod.dispatch_autocatpath` call (no autocatpath plugin /
    ``pathway`` schema needed)."""

    def _candidate(self, store: Any, qid: int) -> int:
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        return sid

    def _agg_todo(self, store: Any, sid: int) -> int:
        return int(
            store.insert_ref(
                kind="todo",
                slug=None,
                title="autocatpath aggregate",
                meta={"executor": "ssh_node", "job_type": "autocatpath_aggregate"},
                parent_id=sid,
            ).id
        )

    def _seed(
        self,
        store: Any,
        agg_todo_id: int,
        *,
        job_statuses: list[str],
        todo_status: str | None = None,
    ) -> tuple[int, list[int]]:
        """One seed todo under ``agg_todo_id`` with one ``autocatpath_seed``
        job per entry in ``job_statuses`` (insertion order — the last
        inserted is the "newest")."""
        from precis.store import Tag

        seed_todo = store.insert_ref(
            kind="todo",
            slug=None,
            title="autocatpath seed",
            meta={"auto_check": {"type": "child_job_succeeded"}},
            parent_id=agg_todo_id,
        )
        if todo_status:
            store.add_tag(
                seed_todo.id, Tag.closed("STATUS", todo_status), set_by="system"
            )
        job_ids = []
        for status in job_statuses:
            job = store.insert_ref(
                kind="job",
                slug=None,
                title="autocatpath_seed",
                meta={"job_type": "autocatpath_seed"},
                parent_id=seed_todo.id,
            )
            store.add_tag(job.id, Tag.closed("STATUS", status), set_by="system")
            job_ids.append(int(job.id))
        return int(seed_todo.id), job_ids

    def _agg_job(self, store: Any, agg_todo_id: int, status: str = "failed") -> int:
        from precis.store import Tag

        job = store.insert_ref(
            kind="job",
            slug=None,
            title="autocatpath_aggregate",
            meta={"job_type": "autocatpath_aggregate"},
            parent_id=agg_todo_id,
        )
        store.add_tag(job.id, Tag.closed("STATUS", status), set_by="system")
        return int(job.id)

    def test_failed_with_no_aggregate_returns_failed(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        agg = self._agg_todo(store, sid)
        self._seed(store, agg, job_statuses=["failed"])
        result = compute_mod._stuck_seed_failure(store, sid)
        assert result is not None
        status, meta = result
        assert status == "failed"
        assert meta.get("job_type") == "autocatpath_seed"

    def test_failed_with_aggregate_present_returns_none(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        agg = self._agg_todo(store, sid)
        self._seed(store, agg, job_statuses=["failed"])
        self._agg_job(store, agg, status="failed")
        assert compute_mod._stuck_seed_failure(store, sid) is None

    def test_succeeded_but_open_returns_none(self, store: Any) -> None:
        """auto_check lag: the job succeeded but the todo hasn't flipped to
        ``done`` yet — not a failure, so not stuck."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        agg = self._agg_todo(store, sid)
        self._seed(store, agg, job_statuses=["succeeded"])
        assert compute_mod._stuck_seed_failure(store, sid) is None

    def test_mix_succeeded_and_failed_returns_the_failed_one(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        agg = self._agg_todo(store, sid)
        self._seed(store, agg, job_statuses=["succeeded"])
        _bad_todo, (bad_job,) = self._seed(store, agg, job_statuses=["failed"])
        result = compute_mod._stuck_seed_failure(store, sid)
        assert result is not None
        status, _meta = result
        assert status == "failed"

    def test_live_reminted_seed_returns_none(self, store: Any) -> None:
        """A failed seed job PLUS a fresh non-terminal re-mint under the
        SAME todo (the repair already fired) — no longer stuck."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        agg = self._agg_todo(store, sid)
        self._seed(store, agg, job_statuses=["failed", "queued"])
        assert compute_mod._stuck_seed_failure(store, sid) is None

    def test_done_seed_todo_excluded_even_with_a_failed_job(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        agg = self._agg_todo(store, sid)
        self._seed(store, agg, job_statuses=["failed"], todo_status="done")
        assert compute_mod._stuck_seed_failure(store, sid) is None

    def test_no_seed_dispatched_yet_returns_none(self, store: Any) -> None:
        """T_agg minted but no seed todo/job under it yet (mid-dispatch, or
        a candidate with no reaction config at all) — never false-fires."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._agg_todo(store, sid)
        assert compute_mod._stuck_seed_failure(store, sid) is None

    def test_seed_todo_with_zero_jobs_returns_none(self, store: Any) -> None:
        """A seed todo exists (``_ensure_autocatpath_todo`` committed) but
        carries NO ``autocatpath_seed`` job row at all — the "crash between
        minting the todo and reaching ``jobs.put``" state the docstring
        calls out. Distinct from :meth:`test_no_seed_dispatched_yet_returns_none`
        (zero seed TODOS under T_agg): here the todo exists but is job-less.
        The failed-job match is an inner JOIN, so no job row ⇒ no result —
        this pins that SQL-join semantic directly rather than leaving it
        implicit."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        agg = self._agg_todo(store, sid)
        self._seed(store, agg, job_statuses=[])  # todo minted, no job ever landed
        assert compute_mod._stuck_seed_failure(store, sid) is None


# ── frontier over the store ───────────────────────────────────────────


class TestQuestFrontier:
    def test_frontier_picks_lowest_energy_candidate(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        specs = [
            {
                "cell": {"a": 8.4, "b": 8.4, "c": 24.0},
                "ops": [{"op": "add_atom", "element": "Fe", "frac": [0.0, 0.0, 0.5]}],
            },
            {
                "cell": {"a": 8.4, "b": 8.4, "c": 24.0},
                "ops": [{"op": "add_atom", "element": "Co", "frac": [0.0, 0.0, 0.5]}],
            },
        ]
        ids = []
        for i, sp in enumerate(specs):
            sid = compute_mod.ensure_candidate(
                store, qid, {"name": f"c{i}", "structure": sp}
            )
            assert sid is not None
            ids.append(sid)
        store.structure_record_run(
            ids[0],
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-20.0,
        )
        store.structure_record_run(
            ids[1],
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-8.0,
        )
        fr = quest_frontier(store, qid)
        assert [c.ref_id for c in fr.frontier] == [ids[0]]
        assert [c.ref_id for c in fr.dominated] == [ids[1]]


# ── generalised frontier: arbitrary named measures (Slice 1) ──────────


def _cand(store: Any, sid: int) -> Candidate:
    ref = store.fetch_refs_by_ids({sid})[sid]
    return _candidate_from_structure(store, ref)


#: The kinetics v2 environment basis every legacy test config (no
#: ``conditions``) projects to: the reference block at 298.15 K with no
#: stated pressures, via the engine-free mirror
#: (``precis.quest.environment_basis``) — always a non-null hash.
_LEGACY_ENV_BASIS = compute_mod._environment_basis({})


class TestNetworkBasis:
    """``compute._network_basis`` — which reaction network a pathway's
    competitor-set measures were taken on."""

    def test_explicit_template_wins(self) -> None:
        config = {"network": "ammonia", "template": "parked"}
        b = compute_mod._network_basis(
            {"config": config, "autocatpath_version": "0.22.0"}
        )
        assert b == {
            "digest": None,
            "template": "parked",
            "version": "0.22.0",
            "environment_basis": compute_mod._environment_basis(config),
            "tpd_basis": "none",
        }

    def test_pre_field_stamp_is_compatible_with_a_keyed_stamp(self) -> None:
        """Review of kin-s1 (option b): a stamp stored before
        ``environment_basis`` existed (no key) compares equal to an
        otherwise-equal keyed one, both directions — a partial re-harvest
        after deploy must not demote the un-restamped margins. A present
        null, or two present and different values, still fail."""
        from precis.quest.frontier import same_network_basis

        pre = {"digest": "d1", "template": "coadsorbed", "version": "0.32.0"}
        keyed = {**pre, "environment_basis": _LEGACY_ENV_BASIS}
        assert _LEGACY_ENV_BASIS is not None
        assert same_network_basis(pre, keyed)
        assert same_network_basis(keyed, pre)
        assert same_network_basis(pre, dict(pre))
        null = {**pre, "environment_basis": None}
        assert not same_network_basis(null, keyed)
        assert not same_network_basis(keyed, null)
        assert not same_network_basis(null, dict(null))
        other = {**pre, "environment_basis": "b" * 64}
        assert not same_network_basis(keyed, other)
        # the version gate still comes first
        assert not same_network_basis(pre, {**keyed, "version": "0.31.1"})

    def test_unset_template_on_ammonia_resolves_to_coadsorbed(self) -> None:
        b = compute_mod._network_basis({"config": {"network": "ammonia"}})
        assert b is not None
        assert b["template"] == "coadsorbed"
        assert b["version"] is None

    def test_unset_template_elsewhere_resolves_to_parked(self) -> None:
        b = compute_mod._network_basis({"config": {"network": "other"}})
        assert b is not None and b["template"] == "parked"

    def test_missing_config_or_non_dict_is_none(self) -> None:
        assert compute_mod._network_basis({"autocatpath_version": "0.22.0"}) is None
        assert compute_mod._network_basis({"config": {}}) is None
        assert compute_mod._network_basis(None) is None

    def test_digest_carried_from_results(self) -> None:
        b = compute_mod._network_basis(
            {"config": {"network": "ammonia"}, "results": {"network_digest": "d1"}}
        )
        assert b is not None and b["digest"] == "d1"


class TestNetworkLikeWithLike:
    """Competitor-set measures from an older reaction network never rank
    against the current network's (``apply_network_demotion``)."""

    _OLD = {"digest": None, "template": "parked", "version": "0.22.0"}
    _NEW = {"digest": None, "template": "coadsorbed", "version": "0.22.0"}

    @staticmethod
    def _by_key(basis: Any, *keys: str) -> dict[str, Any]:
        return dict.fromkeys(keys, basis)

    def _cands(self, store: Any) -> tuple[int, list[int]]:
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        ids = []
        for i, elem in enumerate(("Fe", "Co", "Ni")):
            sid = compute_mod.ensure_candidate(
                store,
                qid,
                {
                    "name": f"c{i}",
                    "structure": {
                        "cell": {"a": 8.4, "b": 8.4, "c": 24.0},
                        "ops": [
                            {"op": "add_atom", "element": elem, "frac": [0.0, 0.0, 0.5]}
                        ],
                    },
                },
            )
            assert sid is not None
            ids.append(sid)
        return qid, ids

    def test_older_network_margins_leave_measures_barrier_untouched(
        self, store: Any
    ) -> None:
        _qid, ids = self._cands(store)
        store.stamp_ref_meta(
            ids[0],
            {
                "selectivity_margin": 0.5,
                "trap_margin": 0.4,
                "P_side": 0.1,
                "barrier": 0.6,
                "network_basis": self._OLD,
                "network_basis_by_key": self._by_key(
                    self._OLD,
                    "selectivity_margin",
                    "trap_margin",
                    "P_side",
                    "barrier",
                ),
            },
        )
        store.stamp_ref_meta(
            ids[1],
            {
                "selectivity_margin": 0.1,
                "barrier": 0.7,
                "network_basis": self._NEW,
                "network_basis_by_key": self._by_key(
                    self._NEW, "selectivity_margin", "barrier"
                ),
            },
        )
        legacy = ids[2]  # no basis at all
        store.stamp_ref_meta(legacy, {"selectivity_margin": 0.9, "barrier": 0.8})
        cands = [_cand(store, i) for i in ids]
        used = apply_network_demotion(cands)
        assert used == self._NEW
        old, new, leg = cands
        for k in ("selectivity_margin", "trap_margin", "P_side"):
            assert k not in old.measures
        assert old.flags["selectivity_margin_untrusted_value"] == 0.5
        assert old.flags["trap_margin_untrusted_value"] == 0.4
        assert old.flags["P_side_untrusted_value"] == 0.1
        assert old.flags["network_stale"] is True
        assert old.measures["barrier"] == 0.6  # main-route quantity stays
        assert new.measures["selectivity_margin"] == 0.1
        assert "network_stale" not in new.flags
        assert leg.measures["selectivity_margin"] == 0.9  # legacy untouched
        assert "network_stale" not in leg.flags

    def test_demotion_is_per_key_not_per_candidate(self, store: Any) -> None:
        """A candidate's selectivity margin came from the old network but its
        trap margin was re-measured on the current one: only the former
        moves; a key with no stamp at all is left alone."""
        _qid, ids = self._cands(store)
        store.stamp_ref_meta(
            ids[0],
            {
                "selectivity_margin": 0.5,
                "trap_margin": 0.3,
                "P_side": 0.2,
                "network_basis_by_key": {
                    "selectivity_margin": self._OLD,
                    "trap_margin": self._NEW,
                },
            },
        )
        store.stamp_ref_meta(
            ids[1],
            {
                "selectivity_margin": 0.1,
                "network_basis_by_key": self._by_key(self._NEW, "selectivity_margin"),
            },
        )
        cands = [_cand(store, i) for i in ids[:2]]
        apply_network_demotion(cands)
        mixed = cands[0]
        assert "selectivity_margin" not in mixed.measures
        assert mixed.measures["trap_margin"] == 0.3
        assert mixed.measures["P_side"] == 0.2  # no stamp -> legacy, untouched
        assert mixed.flags["network_stale"] is True
        assert mixed.flags["network_stale_basis"] == self._OLD

    def test_engine_version_mismatch_demotes_main_route_keys_too(
        self, store: Any
    ) -> None:
        """gr510764: a U_L/barrier measured by a DIFFERENT engine version
        than the current basis is pending re-measurement — demoted like a
        margin, not kept as an upper bound. The same-engine rule (an older
        network can only widen, so a main-route value stays an upper bound)
        does not extend across engine versions."""
        _qid, ids = self._cands(store)
        store.stamp_ref_meta(
            ids[0],
            {
                "U_L": -0.2,
                "barrier": 0.6,
                "selectivity_margin": 0.5,
                "network_basis_by_key": self._by_key(
                    self._OLD, "U_L", "barrier", "selectivity_margin"
                ),
            },
        )
        cands = [_cand(store, ids[0])]
        current = {"digest": None, "template": "parked", "version": "0.39.0"}
        apply_network_demotion(cands, current)
        c = cands[0]
        for k in ("U_L", "barrier", "selectivity_margin"):
            assert k not in c.measures
            assert c.flags[f"{k}_untrusted_value"] is not None
        assert c.flags["network_stale"] is True
        assert c.flags["network_stale_keys"] == [
            "U_L",
            "barrier",
            "selectivity_margin",
        ]

    def test_unstamped_barrier_on_a_stamped_candidate_demotes(self, store: Any) -> None:
        """gr592668: a barrier harvested before the stamp era rides with
        NO basis — on a candidate whose ``network_basis_by_key`` exists
        (a stamping-era harvest re-measured other keys but never the
        barrier) it is stale whenever the pin is newer, exactly like a
        stamped-old one, instead of riding un-demoted into the frontier.
        A fully-unstamped candidate stays untouched legacy, and a
        ``struct_neb`` barrier is exempt (its staleness is the neb lane's
        own engine token, never a pathway's network)."""
        _qid, ids = self._cands(store)
        pin = {"digest": None, "template": "coadsorbed", "version": "0.50.0"}
        # stamped-era candidate: a screening harvest wrote by_key for the
        # CHE scalars but the stored barrier was never re-measured.
        store.stamp_ref_meta(
            ids[0],
            {
                "barrier": 0.6,
                "U_L": -0.3,
                "network_basis_by_key": {"U_L": pin},
            },
        )
        # fully legacy: no stamp map at all — left alone like every key.
        store.stamp_ref_meta(ids[1], {"barrier": 0.7})
        # direct-NEB barrier on a stamped candidate: no network basis BY
        # DESIGN — exempt from the missing-basis rule.
        store.stamp_ref_meta(
            ids[2],
            {
                "barrier": 0.4,
                "barrier_source": "struct_neb",
                "barrier_fidelity": "struct_neb",
                "network_basis_by_key": {"U_L": pin},
            },
        )
        cands = [_cand(store, i) for i in ids]
        apply_network_demotion(cands, pin)
        stamped, legacy, neb = cands
        assert "barrier" not in stamped.measures
        assert stamped.flags["barrier_untrusted_value"] == 0.6
        assert stamped.flags["network_stale"] is True
        assert stamped.flags["network_stale_keys"] == ["barrier"]
        assert stamped.measures["U_L"] == -0.3  # pin-stamped: stays
        assert legacy.measures["barrier"] == 0.7
        assert "network_stale" not in legacy.flags
        assert neb.measures["barrier"] == 0.4
        assert "network_stale" not in neb.flags
        # a current basis with no version cannot be "newer" — kept.
        again = [_cand(store, ids[0])]
        apply_network_demotion(again, {"digest": None, "template": "coadsorbed"})
        assert again[0].measures["barrier"] == 0.6

    def test_quest_frontier_never_ranks_the_older_margin(self, store: Any) -> None:
        qid, ids = self._cands(store)
        store.stamp_ref_meta(
            qid,
            {"rubric_objectives": [{"key": "selectivity_margin", "sense": "max"}]},
        )
        store.stamp_ref_meta(
            ids[0],
            {
                "selectivity_margin": 0.5,
                "network_basis_by_key": self._by_key(self._OLD, "selectivity_margin"),
            },
        )
        store.stamp_ref_meta(
            ids[1],
            {
                "selectivity_margin": 0.1,
                "network_basis_by_key": self._by_key(self._NEW, "selectivity_margin"),
            },
        )
        for sid in ids[:2]:  # a frontier member needs a converged relax
            store.structure_record_run(
                sid,
                fidelity="ml",
                on_version=1,
                converged=True,
                n_steps=5,
                max_disp=0.0,
                energy=-1.0,
            )
        fr = quest_frontier(store, qid)
        # the optimistic parked 0.5 does NOT out-rank the coadsorbed 0.1
        assert [c.ref_id for c in fr.frontier] == [ids[1]]
        prov = {p.candidate.ref_id: p for p in fr.provisional}
        assert ids[0] in prov
        assert any(
            "older reaction network (parked@0.22.0)" in r for r in prov[ids[0]].reasons
        )

    def test_two_slabs_on_one_template_and_version_are_one_network(self) -> None:
        """The basis carries nothing candidate-specific: two pathways on
        different slabs (and different best_first pruning) with the same
        template, version and template-level ``network_digest`` name one
        network — with and without the digest. The digest must therefore be
        computed over the template's species/step set before pruning (catpath
        Part B brief §2b)."""
        from precis.quest.frontier import same_network_basis

        def _pw(slab: str, n_structures: int, digest: str | None) -> dict[str, Any]:
            return {
                "config": {"network": "ammonia", "slab": slab},
                "autocatpath_version": "0.23.0",
                "results": {"network_digest": digest, "n_structures": n_structures},
            }

        for digest in ("abc123", None):
            a = compute_mod._network_basis(_pw("Pd(111)", 50, digest))
            b = compute_mod._network_basis(_pw("Cu3P(001)", 31, digest))
            assert a is not None and b is not None
            assert a == b
            assert same_network_basis(a, b)

    def test_same_digest_is_the_same_network_despite_template(self, store: Any) -> None:
        _qid, ids = self._cands(store)
        store.stamp_ref_meta(
            ids[0],
            {
                "selectivity_margin": 0.5,
                "network_basis_by_key": {
                    "selectivity_margin": {
                        "digest": "d",
                        "template": "parked",
                        "version": "0.22.0",
                    }
                },
            },
        )
        store.stamp_ref_meta(
            ids[1],
            {
                "selectivity_margin": 0.1,
                "network_basis_by_key": {
                    "selectivity_margin": {
                        "digest": "d",
                        "template": "coadsorbed",
                        "version": "0.22.0",
                    }
                },
            },
        )
        cands = [_cand(store, i) for i in ids[:2]]
        apply_network_demotion(cands)
        assert all("network_stale" not in c.flags for c in cands)

    def test_same_digest_on_another_engine_version_is_not_like_with_like(
        self,
    ) -> None:
        """catalysis-selectivity-24: the digest hashes topology only, so a
        release that changes energies on the same steps keeps the digest.
        Equal digests on two engine versions must not compare."""
        from precis.quest.frontier import same_network_basis

        old = {"digest": "d", "template": "coadsorbed", "version": "0.22.0"}
        new = {"digest": "d", "template": "coadsorbed", "version": "0.23.0"}
        assert not same_network_basis(old, new)
        assert same_network_basis(old, dict(old))
        # a digest-less stamp still needs template and version both
        bare = {"digest": None, "template": "coadsorbed", "version": "0.22.0"}
        assert same_network_basis(bare, old)
        assert not same_network_basis(bare, {**bare, "template": "parked"})
        assert not same_network_basis(bare, {**bare, "version": None})

    def test_current_basis_prefers_reference_template_then_version_then_digest(
        self,
    ) -> None:
        def _c(basis: Any) -> Candidate:
            return Candidate(
                ref_id=1,
                handle="h",
                name="n",
                measures={},
                converged=True,
                params={},
                flags={"network_basis_by_key": {"selectivity_margin": basis}},
            )

        # a catpath bump seen first on parked screening runs does not make
        # parked the reference while any coadsorbed margin exists
        newer_parked = {"digest": None, "template": "parked", "version": "0.23.0"}
        assert current_network_basis([_c(self._NEW), _c(newer_parked)]) == self._NEW
        newer = {"digest": None, "template": "coadsorbed", "version": "0.23.0"}
        assert current_network_basis([_c(self._NEW), _c(newer)]) == newer
        junk = {"digest": "x", "template": "coadsorbed", "version": "not-a-version"}
        assert current_network_basis([_c(junk), _c(self._NEW)]) == self._NEW
        assert current_network_basis([_c(self._OLD), _c(newer_parked)]) == newer_parked
        assert current_network_basis([_c(self._OLD), _c(self._NEW)]) == self._NEW
        with_digest = {"digest": "d", "template": "coadsorbed", "version": "0.22.0"}
        assert current_network_basis([_c(self._NEW), _c(with_digest)]) == with_digest
        assert current_network_basis([]) is None


class TestGeneralizedFrontier:
    """The candidate's measures come from the run *and* ``structure.meta``, so a
    quest can rank on any named objective (e.g. a autocatpath ``barrier`` harvested
    onto the candidate) — not just the four relax columns."""

    def _two_candidates(self, store: Any) -> tuple[int, list[int]]:
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        ids = []
        for i, elem in enumerate(("Fe", "Co")):
            sid = compute_mod.ensure_candidate(
                store,
                qid,
                {
                    "name": f"c{i}",
                    "structure": {
                        "cell": {"a": 8.4, "b": 8.4, "c": 24.0},
                        "ops": [
                            {"op": "add_atom", "element": elem, "frac": [0.0, 0.0, 0.5]}
                        ],
                    },
                },
            )
            assert sid is not None
            ids.append(sid)
        return qid, ids

    def test_ranks_on_barrier_from_meta_plus_energy_from_run(self, store: Any) -> None:
        # energy from the relax run, barrier stamped on structure.meta (the way a
        # harvested autocatpath result reaches the frontier). c0 wins on BOTH → sole
        # frontier; c1 dominated.
        qid, ids = self._two_candidates(store)
        store.stamp_ref_meta(
            qid,
            {
                "rubric_objectives": [
                    {"key": "energy", "sense": "min"},
                    {"key": "barrier", "sense": "min"},
                ]
            },
        )
        store.structure_record_run(
            ids[0],
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-20.0,
        )
        store.structure_record_run(
            ids[1],
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-8.0,
        )
        store.stamp_ref_meta(ids[0], {"barrier": 0.5})
        store.stamp_ref_meta(ids[1], {"barrier": 0.8})

        fr = quest_frontier(store, qid)
        assert fr.objectives == [("energy", "min"), ("barrier", "min")]
        assert [c.ref_id for c in fr.frontier] == [ids[0]]
        assert [c.ref_id for c in fr.dominated] == [ids[1]]

    def test_bookkeeping_meta_keys_excluded_from_measures(self, store: Any) -> None:
        # `version`/`quest_harvested_upto`/`quest_autocatpath_harvested_upto` are
        # structure_save/harvest bookkeeping, not ranking measures — they must
        # not pollute Candidate.measures alongside a real stamped measure.
        qid, ids = self._two_candidates(store)
        store.stamp_ref_meta(
            ids[0],
            {
                "barrier": 0.5,
                "version": 3,
                "quest_harvested_upto": 7,
                "quest_autocatpath_harvested_upto": 12,
            },
        )
        c = _candidate_from_structure(store, store.fetch_refs_by_ids({ids[0]})[ids[0]])
        assert c.measures.get("barrier") == 0.5
        assert "version" not in c.measures
        assert "quest_harvested_upto" not in c.measures
        assert "quest_autocatpath_harvested_upto" not in c.measures

    def test_substrate_variant_provenance_is_not_a_measure(self, store: Any) -> None:
        """A hydride twin's ``bare_twin_ref`` (a ref id) and ``substrate_level``
        never rank (docs/backlog/pd-hydride-substrate.md)."""
        _qid, ids = self._two_candidates(store)
        store.stamp_ref_meta(
            ids[0],
            {
                "barrier": 0.5,
                "bare_twin_ref": ids[1],
                "substrate_level": {"phase": "beta", "x": 0.63, "a": 4.0908},
            },
        )
        c = _candidate_from_structure(store, store.fetch_refs_by_ids({ids[0]})[ids[0]])
        assert c.measures.get("barrier") == 0.5
        assert "bare_twin_ref" not in c.measures
        assert "substrate_level" not in c.measures

    def test_barrier_tradeoff_puts_both_on_front(self, store: Any) -> None:
        # c0 lower energy but higher barrier; c1 the reverse → neither dominates.
        qid, ids = self._two_candidates(store)
        store.stamp_ref_meta(
            qid,
            {
                "rubric_objectives": [
                    {"key": "energy", "sense": "min"},
                    {"key": "barrier", "sense": "min"},
                ]
            },
        )
        store.structure_record_run(
            ids[0],
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-20.0,
        )
        store.structure_record_run(
            ids[1],
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-8.0,
        )
        store.stamp_ref_meta(ids[0], {"barrier": 0.9})
        store.stamp_ref_meta(ids[1], {"barrier": 0.3})

        fr = quest_frontier(store, qid)
        assert {c.ref_id for c in fr.frontier} == {ids[0], ids[1]}
        assert not fr.dominated

    def test_missing_declared_objective_stays_unevaluated(self, store: Any) -> None:
        # A candidate with a converged relax but no barrier is NOT ranked when
        # the quest declares barrier — a catalyst isn't ranked until it's measured.
        qid, ids = self._two_candidates(store)
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        store.structure_record_run(
            ids[0],
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-20.0,
        )
        store.stamp_ref_meta(ids[0], {"barrier": 0.5})
        # ids[1]: relax converged but no barrier stamped
        store.structure_record_run(
            ids[1],
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-8.0,
        )
        fr = quest_frontier(store, qid)
        assert [c.ref_id for c in fr.frontier] == [ids[0]]
        assert ids[1] in [c.ref_id for c in fr.unevaluated]

    def test_meta_measure_does_not_clobber_run_measure(self, store: Any) -> None:
        # Fill-only: a stray numeric meta key never overrides a real relax measure.
        qid, ids = self._two_candidates(store)
        store.structure_record_run(
            ids[0],
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-20.0,
        )
        store.stamp_ref_meta(ids[0], {"energy": 999.0, "barrier": 0.5})
        c = _cand(store, ids[0])
        assert c.measures["energy"] == -20.0  # run wins
        assert c.measures["barrier"] == 0.5  # meta fills the gap

    def test_params_ride_along_but_are_not_measures(self, store: Any) -> None:
        qid, ids = self._two_candidates(store)
        store.stamp_ref_meta(ids[0], {"params": {"n_cu": 2, "facet": "111"}})
        c = _cand(store, ids[0])
        assert c.params == {"n_cu": 2, "facet": "111"}
        assert "params" not in c.measures  # the dict itself is never a measure

    def test_untrusted_barrier_excluded_from_ranking_even_though_it_would_dominate(
        self, store: Any
    ) -> None:
        # ids[1]'s raw barrier (0.1) is far better than ids[0]'s (0.5) — if it
        # ranked, it would dominate. But its pathway didn't converge, so it must
        # be excluded from ranking entirely (Reto: "noise should be excluded
        # from ranking") — NOT dominated, NOT frontier. It IS visible+marked
        # in `provisional` (untrusted-barrier visibility), just never in
        # `unevaluated` (which means genuinely never measured).
        qid, ids = self._two_candidates(store)
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        for sid, energy in zip(ids, (-20.0, -8.0)):
            store.structure_record_run(
                sid,
                fidelity="ml",
                on_version=1,
                converged=True,
                n_steps=10,
                max_disp=0.0,
                energy=energy,
            )
        store.stamp_ref_meta(ids[0], {"barrier": 0.5, "barrier_trusted": True})
        store.stamp_ref_meta(
            ids[1], {"barrier": 0.1, "barrier_trusted": False, "barrier_neb_failed": 2}
        )
        fr = quest_frontier(store, qid)
        assert [c.ref_id for c in fr.frontier] == [ids[0]]
        assert not fr.dominated
        assert fr.unevaluated == []
        assert [pc.candidate.ref_id for pc in fr.provisional] == [ids[1]]
        untrusted = fr.provisional[0]
        assert "barrier" not in untrusted.candidate.measures
        assert untrusted.candidate.flags["barrier_untrusted_value"] == 0.1
        assert untrusted.measures["barrier"] == 0.1
        assert "barrier" in untrusted.untrusted_keys
        assert any("untrusted" in r for r in untrusted.reasons)
        assert untrusted.candidate.flags["barrier_trusted"] is False

    def test_untrusted_barrier_also_excludes_selectivity_scalars_from_ranking(
        self, store: Any
    ) -> None:
        """The barrier's untrusted-value preservation (``flags[f"{k}_
        untrusted_value"]``) extends to the three selectivity/poisoning
        scalars — measured over the SAME untrusted pathway as the barrier, so
        `selectivity_margin`/`trap_margin`/`poison_margin` are popped out of
        `measures` and their raw value preserved as a flag, exactly like
        `barrier`."""
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.4,
                "barrier_trusted": False,
                "selectivity_margin": 0.35,
                "trap_margin": 0.7,
                "poison_margin": -0.42,
            },
        )
        c = _cand(store, sid)
        for k in ("selectivity_margin", "trap_margin", "poison_margin"):
            assert k not in c.measures
        assert c.flags["selectivity_margin_untrusted_value"] == 0.35
        assert c.flags["trap_margin_untrusted_value"] == 0.7
        assert c.flags["poison_margin_untrusted_value"] == -0.42

    def test_untrusted_barrier_also_excludes_legacy_selectivity_measure(
        self, store: Any
    ) -> None:
        """A candidate measured pre-swap can still carry the legacy
        `side_span_margin` key — it must be excluded from ranking on an
        untrusted pathway exactly like the current-name scalars."""
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid,
            {"barrier": 0.4, "barrier_trusted": False, "side_span_margin": 0.35},
        )
        c = _cand(store, sid)
        assert "side_span_margin" not in c.measures
        assert c.flags["side_span_margin_untrusted_value"] == 0.35

    def test_selectivity_naming_context_is_flags_only_never_a_measure(
        self, store: Any
    ) -> None:
        """``side_worst``/``trap_worst``/``poison_verdicts`` are naming
        context (a string or dict), never a ranking measure — they land in
        `Candidate.flags` and are excluded from `measures` by the `_numeric`
        filter, independent of the pathway's trust state."""
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid,
            {
                "side_worst": "N2O*",
                "trap_worst": "O*",
                "poison_verdicts": {"CO": "blocks", "H2O": "weak"},
            },
        )
        c = _cand(store, sid)
        assert c.flags["side_worst"] == "N2O*"
        assert c.flags["trap_worst"] == "O*"
        assert c.flags["poison_verdicts"] == {"CO": "blocks", "H2O": "weak"}
        for k in ("side_worst", "trap_worst", "poison_verdicts"):
            assert k not in c.measures

    def test_all_untrusted_leaves_frontier_empty(self, store: Any) -> None:
        # Neither candidate's barrier is trustworthy → the CONFIRMED frontier
        # stays empty (unchanged behaviour). Both are now visible as
        # `provisional` (measured, unconfirmed) rather than `unevaluated`, and
        # the lower (better, "min") raw barrier wins the provisional frontier.
        qid, ids = self._two_candidates(store)
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        for sid, barrier in zip(ids, (0.5, 0.9)):
            store.structure_record_run(
                sid,
                fidelity="ml",
                on_version=1,
                converged=True,
                n_steps=10,
                max_disp=0.0,
                energy=-10.0,
            )
            store.stamp_ref_meta(sid, {"barrier": barrier, "barrier_trusted": False})
        fr = quest_frontier(store, qid)
        assert fr.frontier == []
        assert fr.dominated == []
        assert fr.unevaluated == []
        assert {pc.candidate.ref_id for pc in fr.provisional} == set(ids)
        on_frontier = {pc.candidate.ref_id: pc.on_frontier for pc in fr.provisional}
        assert on_frontier[ids[0]] is True  # barrier=0.5, the lower (better)
        assert on_frontier[ids[1]] is False  # barrier=0.9, dominated by ids[0]


# ── structured trust-records split: barrier-trust vs selectivity-trust ──


class TestSelectivityTrustSplit:
    """The v1 trust-records path (compute._pathway_quality_v1) stamps
    ``selectivity_trusted`` SEPARATELY from ``barrier_trusted`` — the pop
    logic here (:func:`_candidate_from_structure`'s collapse) must exclude
    barrier-derived and selectivity-derived measures independently, not as
    one all-or-nothing bundle."""

    def test_selectivity_untrusted_only_keeps_barrier_pops_selectivity_scalars(
        self, store: Any
    ) -> None:
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        blocked_by = [
            {
                "fork": "M",
                "competitor": "S",
                "on_route": False,
                "reasons": ["M->S#s0#detachment"],
            }
        ]
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.5,
                "span": 1.1,
                "U_L": -0.9,
                "U_opt": -0.7,
                "span_at_Uopt": 1.0,
                "P_side": 0.4,
                "selectivity_margin": 0.2,
                "trap_margin": 0.3,
                "poison_margin": -0.1,
                "barrier_trusted": True,
                "selectivity_trusted": False,
                "selectivity_blocked_by": blocked_by,
            },
        )
        c = _cand(store, sid)
        for k in ("barrier", "span", "U_L", "U_opt", "span_at_Uopt"):
            assert k in c.measures, k
        for k in ("P_side", "selectivity_margin", "trap_margin", "poison_margin"):
            assert k not in c.measures, k
            assert f"{k}_untrusted_value" in c.flags
        assert c.flags["barrier_trusted"] is True
        assert c.flags["selectivity_trusted"] is False
        assert c.flags["selectivity_blocked_by"] == blocked_by

    def test_barrier_untrusted_only_keeps_selectivity_scalars(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.5,
                "U_L": -0.9,
                "P_side": 0.4,
                "selectivity_margin": 0.2,
                "barrier_trusted": False,
                "barrier_blocked_by": ["R->M#s0#detachment"],
                "selectivity_trusted": True,
            },
        )
        c = _cand(store, sid)
        assert "barrier" not in c.measures
        assert "U_L" not in c.measures
        assert "P_side" in c.measures
        assert "selectivity_margin" in c.measures
        assert c.flags["barrier_untrusted_value"] == 0.5

    def test_selectivity_key_absent_falls_back_to_barrier_gate(
        self, store: Any
    ) -> None:
        """A candidate harvested under the regex fallback never gets
        ``selectivity_trusted`` on its meta at all — the pop logic must fall
        back to the SAME ``barrier_trusted`` gate the collapse always used,
        byte-for-byte, for every pre-trust-records pathway."""
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.5,
                "U_L": -0.9,
                "P_side": 0.4,
                "selectivity_margin": 0.2,
                "barrier_trusted": False,
            },
        )
        c = _cand(store, sid)
        assert "selectivity_trusted" not in c.flags
        for k in ("barrier", "U_L", "P_side", "selectivity_margin"):
            assert k not in c.measures, k

    def test_no_key_absurd_magnitude_is_untrusted_preguard(self, store: Any) -> None:
        """gr356741: a row that predates :func:`compute._flag_absurd_barrier`
        ever running carries a ``barrier``/``span`` value but no
        ``barrier_trusted`` key at all. When that value is physically
        impossible (qu164903: a ~73.7 eV span, here rounded up to pin
        against the SAME ceiling the harvest guard uses), the read path
        must apply the ceiling itself rather than let a no-key row ride
        onto the frontier as trusted."""
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 7462.0,
                "span": 73.7,
                "U_L": -0.9,
                "P_side": 0.4,
                "selectivity_margin": 0.2,
            },
        )
        c = _cand(store, sid)
        assert c.flags["barrier_trusted"] is False
        assert c.flags["barrier_trust_note"] == "absurd-magnitude-preguard"
        for k in ("barrier", "span", "U_L", "P_side", "selectivity_margin"):
            assert k not in c.measures, k
        assert c.flags["barrier_untrusted_value"] == 7462.0

    def test_no_key_plausible_magnitude_still_rides_through_trusted(
        self, store: Any
    ) -> None:
        """The preserved contract: a no-key row with a physically plausible
        barrier is "unknown", not "untrusted" — it must keep ranking exactly
        as it does today (compute.py's own "defensive: treated as unknown"
        comment; mirrors `TestAutocatpathHarvest::
        test_missing_pathway_ref_stamps_no_trust_flags`, which pins the
        harvest side of the same contract)."""
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(sid, {"barrier": 0.8, "span": 1.1})
        c = _cand(store, sid)
        assert "barrier_trusted" not in c.flags
        assert "barrier_trust_note" not in c.flags
        assert c.measures["barrier"] == 0.8
        assert c.measures["span"] == 1.1


class TestBarrierVerdictConsistency:
    """gr592573: rows stamped while a barrierless harvest could re-write
    the canonical barrier's verdict carry contradictory evidence — the
    read side demotes on it the same way the preguard magnitude ceiling
    demotes a physically impossible no-key row."""

    def test_live_seed_blocker_demotes_an_overwritten_true(self, store: Any) -> None:
        """``barrier_seed_blocker`` is cleared ONLY by a barrier-carrying
        pass — a live blocker beside ``barrier_trusted=True`` is the
        corrupted shape (a later barrierless harvest flipped the verdict);
        the blocker is the truth."""
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 2.83,
                "barrier_trusted": True,
                "barrier_seed_blocker": "engine:stale",
                "barrier_independent_seeds": 1,
            },
        )
        c = _cand(store, sid)
        assert c.flags["barrier_trusted"] is False
        assert "barrier" not in c.measures
        assert c.flags["barrier_untrusted_value"] == 2.83

    def test_sub_floor_neb_anchor_demotes(self, store: Any) -> None:
        """A ``barrier_fidelity``/"tier" neb barrier's credit anchor can
        never name fewer than the two independent seeds its own gate
        requires — a sub-floor ``seeds`` set on a dict anchor is a
        borrowed anchor (e.g. a 1-seed screening pathway's), not credit."""
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 2.83,
                "barrier_trusted": True,
                "barrier_fidelity": "neb",
                "barrier_anchor": {
                    "pathway": "pw5",
                    "gates": ["neb_convergence"],
                    "not_run": ["endpoint_agreement"],
                    "over": [],
                    "seeds": [0],
                },
            },
        )
        c = _cand(store, sid)
        assert c.flags["barrier_trusted"] is False
        assert c.flags["barrier_untrusted_value"] == 2.83

    def test_two_seed_neb_anchor_still_rides_trusted(self, store: Any) -> None:
        """The consistent state is untouched: a neb-fidelity barrier with
        a ≥2-seed anchor and no live blocker keeps ranking."""
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.8,
                "barrier_trusted": True,
                "barrier_fidelity": "neb",
                "barrier_anchor": {
                    "pathway": "pw5",
                    "gates": ["neb_convergence"],
                    "not_run": [],
                    "over": [],
                    "seeds": [0, 1],
                },
            },
        )
        c = _cand(store, sid)
        assert c.flags["barrier_trusted"] is True
        assert c.measures["barrier"] == 0.8

    def test_explicit_null_autocatpath_anchor_demotes(self, store: Any) -> None:
        """An explicit-null ``barrier_anchor`` on the autocatpath lane is
        a refused credit — the anchor-era harvest only writes null on
        refusal, so a trusted verdict beside it is contradictory (the
        struct_neb lane's own null is scoped out)."""
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 2.83,
                "barrier_trusted": True,
                "barrier_source": "autocatpath",
                "barrier_anchor": None,
            },
        )
        c = _cand(store, sid)
        assert c.flags["barrier_trusted"] is False
        assert c.flags["barrier_untrusted_value"] == 2.83

    def test_absent_anchor_key_still_rides_through(self, store: Any) -> None:
        """A pre-anchor row carries no ``barrier_anchor`` key at all —
        that is "unknown", not a refusal, and keeps ranking."""
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid,
            {"barrier": 0.8, "barrier_trusted": True, "barrier_source": "autocatpath"},
        )
        c = _cand(store, sid)
        assert c.flags["barrier_trusted"] is True
        assert c.measures["barrier"] == 0.8

    def test_sub_floor_anchor_is_neb_only(self, store: Any) -> None:
        """The seed floor is the neb tier's own rule — a verify-fidelity
        barrier legitimately anchors on one seed (the rule is neb-tier
        only), so a sub-floor anchor set there stays trusted."""
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.8,
                "barrier_trusted": True,
                "barrier_fidelity": "verify",
                "barrier_anchor": {
                    "pathway": "pw9",
                    "gates": ["neb_convergence"],
                    "not_run": ["seed independence (precis)"],
                    "over": [],
                    "seeds": [0],
                },
            },
        )
        c = _cand(store, sid)
        assert c.flags["barrier_trusted"] is True
        assert c.measures["barrier"] == 0.8

    def test_anchor_pathway_mismatch_demotes(self, store: Any) -> None:
        """gr592670 (S4): the credit anchor must name the pathway the
        barrier VALUE came from — ``barrier_pathway_ref_id`` (gr592668).
        A barrier harvested from pwA beside an anchor crediting pwB (a
        manual stamp, a partial harvest) is not that anchor's credit; it
        demotes to untrusted with the ``anchor/source mismatch`` note and
        renders ≈-marked with the reason."""
        from precis.quest.frontier import leaderboard

        qid = _mk_quest(store, "A striving")
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        pw_a = store.insert_ref(
            kind="pathway", slug="pw-a", title="pw", meta={}, parent_id=sid
        ).id
        pw_b = store.insert_ref(
            kind="pathway", slug="pw-b", title="pw", meta={}, parent_id=sid
        ).id
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=5,
            max_disp=0.0,
            energy=-12.0,
        )
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.648,
                "barrier_trusted": True,
                "barrier_source": "autocatpath",
                "barrier_pathway_ref_id": pw_a,
                "barrier_anchor": {
                    "pathway": f"pw{pw_b}",
                    "gates": ["neb_convergence"],
                    "not_run": [],
                    "over": [],
                    "seeds": [0, 1],
                },
            },
        )
        c = _cand(store, sid)
        assert c.flags["barrier_trusted"] is False
        assert c.flags["barrier_trust_note"] == "anchor/source mismatch"
        assert "barrier" not in c.measures
        assert c.flags["barrier_untrusted_value"] == 0.648
        assert _provisional_reasons(c, ["barrier"], {"barrier": 0.648}) == [
            "barrier untrusted: anchor/source mismatch"
        ]
        fr = quest_frontier(store, qid)
        assert [pc.candidate.ref_id for pc in fr.provisional] == [sid]
        rows, _schema = leaderboard(fr)
        assert rows[0]["band"] == "provisional"
        # the stored value rides the row raw; the ≈ mark is display state
        assert rows[0]["barrier"] == 0.648
        assert "barrier" in rows[0]["_untrusted"]
        assert "anchor/source mismatch" in rows[0]["quality"]

    def test_anchor_pathway_match_still_rides_trusted(self, store: Any) -> None:
        """The consistent stamp is untouched: the anchor names the same
        pathway ``barrier_pathway_ref_id`` does — keeps ranking."""
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        pw_a = store.insert_ref(
            kind="pathway", slug="pw-a", title="pw", meta={}, parent_id=sid
        ).id
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.8,
                "barrier_trusted": True,
                "barrier_source": "autocatpath",
                "barrier_pathway_ref_id": pw_a,
                "barrier_anchor": {
                    "pathway": f"pw{pw_a}",
                    "gates": ["neb_convergence"],
                    "not_run": [],
                    "over": [],
                    "seeds": [0, 1],
                },
            },
        )
        c = _cand(store, sid)
        assert c.flags["barrier_trusted"] is True
        assert "barrier_trust_note" not in c.flags
        assert c.measures["barrier"] == 0.8

    def test_anchor_without_source_ref_rides_through(self, store: Any) -> None:
        """A pre-provenance (pre-gr592668) row carries no
        ``barrier_pathway_ref_id`` — nothing to cross-check, so an anchor
        dict beside a trusted barrier stays "unknown, rides through"."""
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.8,
                "barrier_trusted": True,
                "barrier_source": "autocatpath",
                "barrier_anchor": {
                    "pathway": "pw5",
                    "gates": ["neb_convergence"],
                    "not_run": [],
                    "over": [],
                    "seeds": [0, 1],
                },
            },
        )
        c = _cand(store, sid)
        assert c.flags["barrier_trusted"] is True
        assert c.measures["barrier"] == 0.8

    def test_mismatch_note_lands_when_stamp_already_false(self, store: Any) -> None:
        """The cross-check must run even when ``barrier_trusted`` is
        ALREADY False: a harvest that distrusted the barrier on its own
        counters can still carry a provenance-mismatched anchor, and
        without the ``anchor/source mismatch`` note the provisional
        reason never names it (td594066)."""
        qid = _mk_quest(store, "A striving")
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        pw_a = store.insert_ref(
            kind="pathway", slug="pw-a", title="pw", meta={}, parent_id=sid
        ).id
        pw_b = store.insert_ref(
            kind="pathway", slug="pw-b", title="pw", meta={}, parent_id=sid
        ).id
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=5,
            max_disp=0.0,
            energy=-12.0,
        )
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.648,
                "barrier_trusted": False,
                "barrier_neb_failed": 1,
                "barrier_source": "autocatpath",
                "barrier_pathway_ref_id": pw_a,
                "barrier_anchor": {
                    "pathway": f"pw{pw_b}",
                    "gates": ["neb_convergence"],
                    "not_run": [],
                    "over": [],
                    "seeds": [0, 1],
                },
            },
        )
        c = _cand(store, sid)
        assert c.flags["barrier_trusted"] is False
        assert c.flags["barrier_trust_note"] == "anchor/source mismatch"
        assert "barrier" not in c.measures
        assert c.flags["barrier_untrusted_value"] == 0.648
        assert _provisional_reasons(c, ["barrier"], {"barrier": 0.648}) == [
            "barrier untrusted: NEB not converged",
            "barrier untrusted: anchor/source mismatch",
        ]


class TestProvisionalReasonsSelectivityBlockers:
    def test_selectivity_blocker_prose_names_competitor_fork_and_record(
        self,
    ) -> None:
        blocked_by = [
            {
                "fork": "M",
                "competitor": "S",
                "on_route": False,
                "reasons": ["M->S#s0#detachment"],
            }
        ]
        c = Candidate(
            1,
            "st1",
            "A",
            {},
            True,
            flags={
                "barrier_trusted": True,
                "selectivity_trusted": False,
                "selectivity_blocked_by": blocked_by,
            },
        )
        reasons = _provisional_reasons(c, [], {})
        assert reasons == [
            "selectivity unavailable: competitor S at fork M, off-route "
            "(M->S#s0#detachment)"
        ]

    def test_selectivity_blocker_prose_capped_at_three(self) -> None:
        blocked_by = [
            {
                "fork": "M",
                "competitor": f"S{i}",
                "on_route": False,
                "reasons": [f"M->S{i}#s0#detachment"],
            }
            for i in range(5)
        ]
        c = Candidate(
            1,
            "st1",
            "A",
            {},
            True,
            flags={"selectivity_trusted": False, "selectivity_blocked_by": blocked_by},
        )
        reasons = _provisional_reasons(c, [], {})
        assert len(reasons) == 3

    def test_barrier_untrusted_prose_unchanged_when_selectivity_also_unavailable(
        self,
    ) -> None:
        # Both untrusted: barrier prose (existing) + selectivity prose (new)
        # both surface, independently.
        c = Candidate(
            1,
            "st1",
            "A",
            {},
            True,
            flags={
                "barrier_trusted": False,
                "barrier_neb_failed": 1,
                "selectivity_trusted": False,
                "selectivity_blocked_by": [
                    {
                        "fork": "M",
                        "competitor": "S",
                        "on_route": True,
                        "reasons": ["M->S#s0#detachment"],
                    }
                ],
            },
        )
        reasons = _provisional_reasons(c, [], {})
        assert "barrier untrusted: NEB not converged" in reasons
        assert any("selectivity unavailable" in r and "on-route" in r for r in reasons)

    def test_barrier_untrusted_names_seed_blocker_and_blocked_by(self) -> None:
        """gr522897: the provisional reason names the refusing checks —
        the seed-independence synthetic plus each blocked-by record id
        (``{state|step}#s{seed}#{check}``, capped at 3) — and points at
        the run's ``view='neb'`` readout."""
        c = Candidate(
            1,
            "st1",
            "A",
            {},
            True,
            flags={
                "barrier_trusted": False,
                "barrier_seed_blocker": "seeds:1-independent",
                "barrier_blocked_by": [
                    "R->M#s0#detachment",
                    "endpoint:union-disagree",
                    "no_route",
                    "M->P#s1#endpoint_agreement",
                ],
                "neb_run_id": 42,
            },
        )
        reasons = _provisional_reasons(c, [], {})
        assert reasons == [
            "barrier untrusted: seeds:1-independent, detachment on R->M, "
            "endpoint:union-disagree, no_route — see view='neb' args={'run': 42}"
        ]

    def test_barrier_untrusted_without_neb_run_points_at_trust_view(self) -> None:
        c = Candidate(
            1,
            "st1",
            "A",
            {},
            True,
            flags={
                "barrier_trusted": False,
                "barrier_blocked_by": ["R->M#s0#endpoint_agreement"],
            },
        )
        reasons = _provisional_reasons(c, [], {})
        assert reasons == [
            "barrier untrusted: endpoint_agreement on R->M — see view='trust'"
        ]

    def test_barrier_untrusted_no_blockers_stays_bare(self) -> None:
        """No blocker stamps → the pre-gr522897 bare reason, unchanged."""
        c = Candidate(1, "st1", "A", {}, True, flags={"barrier_trusted": False})
        assert _provisional_reasons(c, [], {}) == ["barrier untrusted"]


# ── kinetics cutover: kinetics_trusted/kinetics_note/drc_top/atom_cost_dearest ──


class TestKineticsFlags:
    def test_kinetics_context_flags_copied(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid,
            {
                "kinetics_trusted": True,
                "kinetics_note": "converged",
                "drc_top": "N-N coupling",
                "atom_cost_dearest": "Ru",
            },
        )
        c = _cand(store, sid)
        assert c.flags["kinetics_trusted"] is True
        assert c.flags["kinetics_note"] == "converged"
        assert c.flags["drc_top"] == "N-N coupling"
        assert c.flags["atom_cost_dearest"] == "Ru"

    def test_kinetics_untrusted_stash_recovered_as_provisional(
        self, store: Any
    ) -> None:
        # A directly-stamped `log_tof_untrusted_value` (the kinetics
        # contract's own trust-gate stash, mirroring the barrier-exclusion
        # `*_untrusted_value` suffix) must land as a flag, never a bogus
        # literal-named measure, and must backfill `log_tof` in the
        # provisional band's merged view — exactly like an untrusted barrier.
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "log_tof", "sense": "max"}]}
        )
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=5,
            max_disp=0.0,
            energy=-9.0,
        )
        store.stamp_ref_meta(
            sid,
            {
                "kinetics_trusted": False,
                "kinetics_note": "guard-bracket excluded a step",
                "log_tof_untrusted_value": 1.2,
            },
        )
        c = _cand(store, sid)
        assert "log_tof" not in c.measures
        assert "log_tof_untrusted_value" not in c.measures
        assert c.flags["log_tof_untrusted_value"] == 1.2
        assert c.flags["kinetics_trusted"] is False
        assert c.flags["kinetics_note"] == "guard-bracket excluded a step"

        fr = quest_frontier(store, qid)
        assert fr.frontier == [] and fr.dominated == []
        assert [pc.candidate.ref_id for pc in fr.provisional] == [sid]
        assert fr.provisional[0].measures["log_tof"] == 1.2
        assert "log_tof" in fr.provisional[0].untrusted_keys


# ── provisional bucket — measured-but-unconfirmed candidates ──────────


class TestProvisionalFrontier:
    """A candidate with SOME objective value measured — an untrusted barrier,
    or a barrier with no converged relax yet — must be visible+marked
    (`provisional`), not silently indistinguishable from "never tried"
    (`unevaluated`); see :class:`precis.quest.frontier.ProvisionalCandidate`.
    """

    def test_barrier_without_converged_relax_is_provisional(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        store.stamp_ref_meta(sid, {"barrier": 0.4})  # no relax run at all

        fr = quest_frontier(store, qid)
        assert fr.frontier == []
        assert fr.dominated == []
        assert fr.unevaluated == []
        assert [pc.candidate.ref_id for pc in fr.provisional] == [sid]
        pc = fr.provisional[0]
        assert pc.candidate.converged is False
        assert pc.measures["barrier"] == 0.4
        assert "barrier" not in pc.untrusted_keys  # a trusted value, just no relax yet
        assert pc.reasons == ["no converged relax"]

    def test_view_leaderboard_shows_provisional_row_through_real_pipeline(
        self, store: Any
    ) -> None:
        # End-to-end through quest_frontier: a measured-but-unconfirmed
        # candidate must appear in view='leaderboard' as a provisional row —
        # the regression mode was these rows silently vanishing (and a
        # provisional-only quest claiming "no candidate structures").
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        store.stamp_ref_meta(sid, {"barrier": 0.4})  # no relax run at all

        body = QuestHandler(hub=Hub(store=store)).get(id=qid, view="leaderboard").body
        assert "no candidate structures" not in body
        assert "provisional" in body
        assert "0.4" in body

    def test_truly_unmeasured_candidate_stays_unevaluated(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None

        fr = quest_frontier(store, qid)
        assert fr.frontier == []
        assert fr.dominated == []
        assert fr.provisional == []
        assert [c.ref_id for c in fr.unevaluated] == [sid]

    def test_confirmed_split_unchanged_alongside_a_provisional_and_an_unmeasured_candidate(
        self, store: Any
    ) -> None:
        # A three-candidate quest: c0 trusted+converged (best barrier, wins
        # the CONFIRMED frontier), c1 trusted+converged but worse (CONFIRMED
        # dominated), c2 never measured at all (stays unevaluated). None of
        # this involves an untrusted value — the confirmed split must be
        # byte-for-byte what it was before the provisional bucket existed.
        qid = _mk_quest(store, "A striving")
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        ids = []
        for i, elem in enumerate(("Fe", "Co", "Ni")):
            sid = compute_mod.ensure_candidate(
                store,
                qid,
                {
                    "name": f"c{i}",
                    "structure": {
                        "cell": {"a": 8.4, "b": 8.4, "c": 24.0},
                        "ops": [
                            {"op": "add_atom", "element": elem, "frac": [0.0, 0.0, 0.5]}
                        ],
                    },
                },
            )
            assert sid is not None
            ids.append(sid)
        for sid in ids[:2]:
            store.structure_record_run(
                sid,
                fidelity="ml",
                on_version=1,
                converged=True,
                n_steps=10,
                max_disp=0.0,
                energy=-10.0,
            )
        store.stamp_ref_meta(ids[0], {"barrier": 0.3, "barrier_trusted": True})
        store.stamp_ref_meta(ids[1], {"barrier": 0.7, "barrier_trusted": True})

        fr = quest_frontier(store, qid)
        assert [c.ref_id for c in fr.frontier] == [ids[0]]
        assert [c.ref_id for c in fr.dominated] == [ids[1]]
        assert fr.provisional == []
        assert [c.ref_id for c in fr.unevaluated] == [ids[2]]

    def test_render_frontier_shows_provisional_section_with_reason_and_marker(
        self, store: Any
    ) -> None:
        # `view='frontier'` renders a dedicated provisional section between
        # confirmed + awaiting, marking the untrusted value + a star for the
        # provisional-frontier winner — and the untrusted candidate must NOT
        # show up under "awaiting a sim" any more.
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-10.0,
        )
        store.stamp_ref_meta(
            sid, {"barrier": 0.42, "barrier_trusted": False, "barrier_desorbed": 1}
        )

        body = QuestHandler(hub=Hub(store=store)).get(id=qid, view="frontier").body
        assert "provisional (measured, unconfirmed) (1)" in body
        assert "0.42" in body and "⚠untrusted" in body
        assert "★ provisional-frontier" in body
        assert "barrier untrusted: adsorbate detached" in body
        assert "── awaiting a sim" not in body


class TestFrontierViewInquiryBody:
    """docs/backlog/quest-bodies-inquiry.md AC3: ``view='frontier'`` on an
    ``inquiry`` quest says the body has no frontier, distinct from today's
    "(none converged yet)" — which reads as "nothing has converged" when the
    truth is "nothing ever will"."""

    def test_says_no_frontier_instead_of_none_converged_yet(self, store: Any) -> None:
        qid = _mk_quest(store, "A literature-synthesis striving")
        store.stamp_ref_meta(qid, {"quest_body": "inquiry"})
        # Even with a live (unconverged) candidate serving the quest — the
        # exact shape that renders "(none converged yet)" on the materials
        # body — the inquiry override must win, checked before the frontier
        # is even computed.
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None

        body = QuestHandler(hub=Hub(store=store)).get(id=qid, view="frontier").body
        assert "none converged yet" not in body
        assert "no proposals and no Pareto frontier" in body

    def test_materials_default_unaffected(self, store: Any) -> None:
        # A quest with no quest_body marker keeps today's behaviour — the
        # same unconverged-candidate shape still renders "(none converged
        # yet)", not the inquiry message.
        qid = _mk_quest(store, "A materials striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None

        body = QuestHandler(hub=Hub(store=store)).get(id=qid, view="frontier").body
        assert "none converged yet" in body


# ── frontier qualifies on the quest's CURRENT objective axes (gr263257) ─
# The trusted split (`pareto_split`, via `_objectives_for`'s per-quest
# `rubric_objectives` read) is generic over ANY declared axis vector — a
# candidate qualifies for `fr.frontier`/`fr.dominated` when it covers
# whatever the quest currently declares, never a hardcoded `log_tof`. These
# lock that in for a non-kinetics (electro) objective vector, the
# missing-axis provisional path, and a still-live log_tof-era quest.


class TestFrontierQualifiesOnCurrentObjective:
    def _electro_quest(self, store: Any) -> int:
        qid = _mk_quest(store, "An electro-catalysis striving")
        store.stamp_ref_meta(
            qid,
            {
                "rubric_objectives": [
                    {"key": "span_at_Uopt", "sense": "min"},
                    {"key": "U_L", "sense": "min"},
                    {"key": "energy", "sense": "min"},
                    {"key": "P_side", "sense": "min"},
                ]
            },
        )
        return qid

    def test_candidate_covering_non_log_tof_axes_qualifies_trusted(
        self, store: Any
    ) -> None:
        # gr263257: an operator switching a quest's objective off log_tof
        # (e.g. onto span_at_Uopt/U_L/energy/P_side) must not empty the
        # trusted frontier — a candidate that covers the CURRENT axes and
        # has a converged relax qualifies exactly as a log_tof-era one did.
        qid = self._electro_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-9.0,
        )
        store.stamp_ref_meta(sid, {"span_at_Uopt": 0.5, "U_L": -0.3, "P_side": 0.1})

        fr = quest_frontier(store, qid)
        assert [c.ref_id for c in fr.frontier] == [sid]
        assert fr.provisional == []
        assert fr.unevaluated == []

    def test_candidate_missing_one_axis_is_provisional_naming_that_axis(
        self, store: Any
    ) -> None:
        # Same objective vector, but `P_side` never got measured — the
        # candidate is visible (provisional), not silently unevaluated, and
        # the reason names the missing axis generically (not "missing
        # log_tof" — whatever axis the CURRENT rubric actually declares).
        qid = self._electro_quest(store)
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-9.0,
        )
        store.stamp_ref_meta(sid, {"span_at_Uopt": 0.5, "U_L": -0.3})  # no P_side

        fr = quest_frontier(store, qid)
        assert fr.frontier == [] and fr.dominated == []
        assert [pc.candidate.ref_id for pc in fr.provisional] == [sid]
        assert fr.provisional[0].reasons == ["missing P_side"]

    def test_legacy_log_tof_objective_still_qualifies_trusted(self, store: Any) -> None:
        # A still-live log_tof-era quest is unaffected — log_tof is just
        # another axis, not special-cased away, when it IS the objective.
        qid = _mk_quest(store, "A catalyst striving")
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "log_tof", "sense": "max"}]}
        )
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-9.0,
        )
        store.stamp_ref_meta(sid, {"kinetics_trusted": True, "log_tof": 0.42})

        fr = quest_frontier(store, qid)
        assert [c.ref_id for c in fr.frontier] == [sid]
        assert fr.provisional == []


# ── by-total leaderboard view (§7.3) ──────────────────────────────────


class TestLeaderboard:
    def test_rows_ordered_banded_and_flagged(self) -> None:
        from precis.quest.frontier import FrontierResult, leaderboard

        f1 = Candidate(1, "st1", "A", {"barrier": 0.3, "energy": -20.0}, True)
        f2 = Candidate(
            2, "st2", "B", {"barrier": 0.9, "energy": -25.0}, True
        )  # tradeoff
        dom = Candidate(3, "st3", "C", {"barrier": 1.2, "energy": -5.0}, True)
        une = Candidate(4, "st4", "D", {}, False)
        fr = FrontierResult(
            objectives=[("barrier", "min"), ("energy", "min")],
            frontier=[f2, f1],  # deliberately unsorted input
            dominated=[dom],
            unevaluated=[une],
        )
        rows, schema = leaderboard(fr, graduated={1})
        assert schema == [
            "design",
            "name",
            "tier",
            "barrier",
            "energy",
            "$/rate",
            "band",
            "trusted",
            "graduated",
            "quality",
        ]
        # within the frontier, sorted by the primary objective (barrier, min)
        assert [r["design"] for r in rows] == ["st1", "st2", "st3", "st4"]
        assert [r["band"] for r in rows] == [
            "frontier",
            "frontier",
            "dominated",
            "awaiting",
        ]
        assert rows[0]["graduated"] == "★"  # st1 crossed the ceiling
        assert rows[1]["graduated"] == ""
        assert rows[3]["barrier"] is None  # unevaluated: no measure
        assert rows[0]["quality"] == ""  # no flags stamped → unknown, not flagged
        # neither candidate carries atom_cost/log_tof → $/rate is a dash
        assert all(r["$/rate"] is None for r in rows)

    def test_engine_column_exposes_stamped_version(self) -> None:
        from precis.quest.frontier import (
            FrontierResult,
            apply_network_demotion,
            leaderboard,
        )

        old = Candidate(
            1,
            "st1",
            "A",
            {"barrier": 0.3},
            True,
            flags={
                "network_basis_by_key": {"barrier": {"version": "0.9.2"}},
                # A barrierless re-harvest refreshes the display basis only.
                "network_basis": {"version": "0.10.1"},
            },
        )
        new = Candidate(
            2,
            "st2",
            "B",
            {"barrier": 0.4},
            True,
            flags={"network_basis": {"version": "0.10.1"}, "network_stale": True},
        )
        bare = Candidate(3, "st3", "C", {"barrier": 0.5}, True)
        fr = FrontierResult(
            objectives=[("barrier", "min")],
            frontier=[old],
            dominated=[new, bare],
            unevaluated=[],
        )
        rows, schema = leaderboard(fr)
        assert "engine" in schema
        assert [r["engine"] for r in rows] == ["0.9.2", "0.10.1 (stale)", ""]

        apply_network_demotion([old], {"version": "0.10.1"})
        assert "barrier" not in old.measures
        rows, _ = leaderboard(fr)
        assert rows[0]["engine"] == "0.9.2 (stale)"

    def test_engine_column_absent_without_stamps(self) -> None:
        from precis.quest.frontier import FrontierResult, leaderboard

        c = Candidate(1, "st1", "A", {"barrier": 0.3}, True)
        fr = FrontierResult(
            objectives=[("barrier", "min")], frontier=[c], dominated=[], unevaluated=[]
        )
        rows, schema = leaderboard(fr)
        assert "engine" not in schema
        assert "engine" not in rows[0]

    def test_untrusted_barrier_flagged_in_leaderboard(self) -> None:
        from precis.quest.frontier import FrontierResult, leaderboard

        f1 = Candidate(
            1,
            "st1",
            "A",
            {"barrier": 0.3},
            True,
            flags={"barrier_trusted": False},
        )
        fr = FrontierResult(
            objectives=[("barrier", "min")], frontier=[f1], dominated=[], unevaluated=[]
        )
        rows, _schema = leaderboard(fr)
        assert rows[0]["quality"] == "⚠ non-converged"

    def test_untrusted_barrier_shows_provisional_value_not_a_bare_dash(self) -> None:
        # An untrusted candidate has NO "barrier" in measures (excluded from
        # ranking at build time) — quest_frontier reclassifies it into the
        # provisional band, where the leaderboard surfaces its recovered
        # value as "≈0.648" with the reason, not a bare "—" (and never a
        # silent drop: the pre-provisional regression was these rows
        # vanishing from view='leaderboard' entirely).
        from precis.quest.frontier import (
            FrontierResult,
            ProvisionalCandidate,
            leaderboard,
        )

        f1 = Candidate(
            1,
            "st1",
            "A",
            {},  # barrier excluded from measures
            True,
            flags={"barrier_trusted": False, "barrier_untrusted_value": 0.648},
        )
        pc = ProvisionalCandidate(
            candidate=f1,
            measures={"barrier": 0.648},
            untrusted_keys=frozenset({"barrier"}),
            reasons=["barrier untrusted: adsorbate detached"],
            on_frontier=True,
        )
        fr = FrontierResult(
            objectives=[("barrier", "min")],
            frontier=[],
            dominated=[],
            unevaluated=[],
            provisional=[pc],
        )
        rows, _schema = leaderboard(fr)
        assert rows[0]["band"] == "provisional"
        assert rows[0]["barrier"] == 0.648  # stored value, ≈ state below
        assert "barrier" in rows[0]["_untrusted"]
        assert rows[0]["graduated"] == ""
        assert rows[0]["quality"] == (
            "⚠ ★ would lead — barrier untrusted: adsorbate detached"
        )

    def test_leaderboard_orders_provisional_between_dominated_and_awaiting(
        self,
    ) -> None:
        from precis.quest.frontier import (
            FrontierResult,
            ProvisionalCandidate,
            leaderboard,
        )

        front = Candidate(1, "st1", "A", {"barrier": 0.3}, True)
        prov_cand = Candidate(2, "st2", "B", {}, True, flags={"barrier_trusted": False})
        pc = ProvisionalCandidate(
            candidate=prov_cand,
            measures={"barrier": 0.2},
            untrusted_keys=frozenset({"barrier"}),
            reasons=["x"],
            on_frontier=True,
        )
        awaiting = Candidate(3, "st3", "C", {}, False)
        fr = FrontierResult(
            objectives=[("barrier", "min")],
            frontier=[front],
            dominated=[],
            unevaluated=[awaiting],
            provisional=[pc],
        )
        rows, _schema = leaderboard(fr)
        assert [r["band"] for r in rows] == ["frontier", "provisional", "awaiting"]
        # a provisional 0.2 does NOT displace the confirmed 0.3 from the top
        assert rows[0]["design"] == "st1"

    def test_tier_glyph_column_reads_candidate_flag(self) -> None:
        """Tier-ladder UX item 4: the glyph column is ``TIER_GLYPH[flags['tier']]``
        — one char per rung, blank (not a fabricated glyph) for a candidate
        that never stamped a tier at all (pre-ladder / opted-out quest)."""
        from precis.quest.frontier import FrontierResult, leaderboard

        screening = Candidate(1, "st1", "A", {}, False, flags={"tier": "screening"})
        neb = Candidate(2, "st2", "B", {}, False, flags={"tier": "neb"})
        verify = Candidate(3, "st3", "C", {}, False, flags={"tier": "verify"})
        untiered = Candidate(4, "st4", "D", {}, False)
        fr = FrontierResult(
            objectives=[("energy", "min")],
            frontier=[],
            dominated=[],
            unevaluated=[screening, neb, verify, untiered],
        )
        rows, schema = leaderboard(fr)
        assert "tier" in schema
        by_design = {r["design"]: r["tier"] for r in rows}
        assert by_design == {"st1": "○", "st2": "◐", "st3": "●", "st4": ""}

    def test_view_leaderboard_renders_toon_table(self, store: Any) -> None:
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe slab", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=5,
            max_disp=0.0,
            energy=-12.0,
        )
        store.stamp_ref_meta(sid, {"barrier": 0.42})

        body = QuestHandler(hub=Hub(store=store)).get(id=qid, view="leaderboard").body
        assert "leaderboard — quest" in body
        assert "barrier" in body and "band" in body  # TOON header columns
        assert "0.42" in body  # the measure cell
        assert "frontier" in body  # the Pareto band cell
        # Tier-glyph legend — a TOON cell has no title-attribute equivalent
        # for the glyph's own word, so it's spelled out once in the header.
        assert "○ screening" in body
        assert "◐ neb" in body
        assert "● verify" in body

    def test_view_leaderboard_empty_quest(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving with no candidates yet")
        body = QuestHandler(hub=Hub(store=store)).get(id=qid, view="leaderboard").body
        assert "no candidate structures serve this quest yet" in body

    def test_dollar_per_rate_computed_when_both_components_present(self) -> None:
        from precis.quest.frontier import FrontierResult, leaderboard

        f1 = Candidate(1, "st1", "A", {"log_tof": 2.0, "atom_cost": 1.0}, True)
        fr = FrontierResult(
            objectives=[("log_tof", "max"), ("atom_cost", "min")], frontier=[f1]
        )
        rows, schema = leaderboard(fr)
        assert "$/rate" in schema
        assert rows[0]["$/rate"] == -1  # atom_cost(1.0) - log_tof(2.0)

    def test_dollar_per_rate_dash_when_a_component_is_missing(self) -> None:
        from precis.quest.frontier import FrontierResult, leaderboard

        f1 = Candidate(1, "st1", "A", {"barrier": 0.3}, True)
        fr = FrontierResult(objectives=[("barrier", "min")], frontier=[f1])
        rows, _schema = leaderboard(fr)
        assert rows[0]["$/rate"] is None

    def test_dollar_per_rate_approx_marker_on_untrusted_component(self) -> None:
        from precis.quest.frontier import (
            FrontierResult,
            ProvisionalCandidate,
            leaderboard,
        )

        cand = Candidate(1, "st1", "A", {}, True, flags={"kinetics_trusted": False})
        pc = ProvisionalCandidate(
            candidate=cand,
            measures={"log_tof": 1.5, "atom_cost": 0.5},
            untrusted_keys=frozenset({"log_tof"}),
            reasons=["kinetics untrusted"],
            on_frontier=True,
        )
        fr = FrontierResult(
            objectives=[("log_tof", "max")],
            frontier=[],
            dominated=[],
            unevaluated=[],
            provisional=[pc],
        )
        rows, _schema = leaderboard(fr)
        assert rows[0]["$/rate"] == -1  # atom_cost(0.5) - log_tof(1.5)
        assert "$/rate" in rows[0]["_untrusted"]  # log_tof unconfirmed


# ── composite rubric objective (the potential lever's weighted-sum rubric) ─


class TestRubricComposite:
    """``meta.rubric_composite`` = a human-set weighted-sum objective, computed
    at frontier-assembly time onto each candidate that has every weighted
    component present — referenceable from ``rubric_objectives`` like any
    other measure."""

    def test_composite_computed_when_all_components_present(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        store.stamp_ref_meta(
            qid,
            {
                "rubric_composite": {
                    "key": "score",
                    "weights": {"barrier": 1.0, "U_L_abs": 0.5},
                }
            },
        )
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(sid, {"barrier": 0.4, "U_L_abs": 0.6})
        fr = quest_frontier(store, qid)
        c = next(
            x for x in fr.frontier + fr.dominated + fr.unevaluated if x.ref_id == sid
        )
        assert c.measures["score"] == pytest.approx(0.4 * 1.0 + 0.6 * 0.5)

    def test_composite_absent_when_a_component_is_missing(self, store: Any) -> None:
        """No partial sum, no fabrication: a candidate missing one weighted
        component gets no composite measure at all."""
        qid = _mk_quest(store, "A striving")
        store.stamp_ref_meta(
            qid,
            {
                "rubric_composite": {
                    "key": "score",
                    "weights": {"barrier": 1.0, "U_L_abs": 0.5},
                }
            },
        )
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(sid, {"barrier": 0.4})  # no U_L_abs
        fr = quest_frontier(store, qid)
        c = next(
            x for x in fr.frontier + fr.dominated + fr.unevaluated if x.ref_id == sid
        )
        assert "score" not in c.measures

    def test_composite_referenceable_from_rubric_objectives_and_ranked(
        self, store: Any
    ) -> None:
        qid = _mk_quest(store, "A striving")
        store.stamp_ref_meta(
            qid,
            {
                "rubric_composite": {"key": "score", "weights": {"barrier": 1.0}},
                "rubric_objectives": [{"key": "score", "sense": "min"}],
            },
        )
        sid_lo = compute_mod.ensure_candidate(
            store, qid, {"name": "lo", "structure": _SPEC}
        )
        sid_hi = compute_mod.ensure_candidate(
            store, qid, {"name": "hi", "structure": _SPEC}
        )
        assert sid_lo is not None and sid_hi is not None
        # a converged relax is what makes a candidate "evaluated" for pareto_split
        for sid in (sid_lo, sid_hi):
            store.structure_record_run(
                sid,
                fidelity="ml",
                on_version=1,
                converged=True,
                n_steps=5,
                max_disp=0.0,
                energy=-10.0,
            )
        store.stamp_ref_meta(sid_lo, {"barrier": 0.2})
        store.stamp_ref_meta(sid_hi, {"barrier": 0.9})
        fr = quest_frontier(store, qid)
        assert [c.ref_id for c in fr.frontier] == [sid_lo]  # minimises the composite

    def test_no_composite_declared_is_a_no_op(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(sid, {"barrier": 0.4})
        fr = quest_frontier(store, qid)
        c = next(
            x for x in fr.frontier + fr.dominated + fr.unevaluated if x.ref_id == sid
        )
        assert "score" not in c.measures

    def test_render_frontier_tree_call_site_also_applies_composite(
        self, store: Any
    ) -> None:
        """The composite rides both frontier-assembly call sites. Verified
        via the private assembly helpers directly, since
        ``render_frontier_tree``'s printed line only ever shows the
        barrier/energy headline measure, never the composite key by name."""
        qid = _mk_quest(store, "A striving")
        store.stamp_ref_meta(
            qid,
            {"rubric_composite": {"key": "score", "weights": {"barrier": 2.0}}},
        )
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(sid, {"barrier": 0.3})
        render_frontier_tree(store, qid)  # exercises the call site, must not raise

        c = _cand(store, sid)
        _apply_rubric_composite([c], _rubric_composite_for(store, qid))
        assert c.measures["score"] == pytest.approx(0.6)


def test_measures_from_job_lifts_selectivity_scalars_and_context_uncoerced() -> None:
    """`_autocatpath_measures_from_job` (the pure job-meta -> measures step
    `harvest_measures` calls) lifts the three selectivity/poisoning ranking
    scalars (numeric) alongside barrier, PLUS their naming context
    (side_worst/trap_worst/poison_verdicts) verbatim — strings/dicts, never
    coerced to a number."""
    meta = {
        "result": {
            "barrier": 0.4,
            "selectivity_margin": 0.35,
            "trap_margin": -0.7,
            "poison_margin": -0.42,
            "side_worst": "N2O*",
            "trap_worst": "O*",
            "poison_verdicts": {"CO": "blocks", "H2O": "weak"},
            "limiting_factor": "poison",
            "worst_problem": "CO binds within -0.42 eV of the substrate",
        }
    }
    out = compute_mod._autocatpath_measures_from_job(meta)
    assert out["barrier"] == 0.4
    assert out["selectivity_margin"] == 0.35
    assert out["trap_margin"] == -0.7
    assert out["poison_margin"] == -0.42
    assert out["side_worst"] == "N2O*"
    assert isinstance(out["side_worst"], str)
    assert out["trap_worst"] == "O*"
    assert out["poison_verdicts"] == {"CO": "blocks", "H2O": "weak"}
    assert isinstance(out["poison_verdicts"], dict)
    assert out["limiting_factor"] == "poison"
    assert out["worst_problem"].startswith("CO binds")
    # legacy 0.5.2-era keys are NOT lifted as measures anymore
    assert "side_span_margin" not in out
    assert "trap_depth" not in out


# ── autocatpath harvest: barrier → candidate meta → frontier (Slice 3) ────


class TestAutocatpathHarvest:
    @pytest.fixture(autouse=True)
    def _pin_engine_version(self, monkeypatch: Any) -> None:
        """gr518351: the harvest demotes a pathway minted on an engine
        older than the current pin to ``engine:stale``. These fixtures
        stamp ``0.39.0`` — pin the env override to match so the
        seed-independence blockers under test stay reachable (the real
        dist pin sits above every fixture stamp here)."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.39.0")

    def _candidate(self, store: Any, qid: int, name: str = "Pd") -> int:
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": name, "structure": _SPEC}
        )
        assert sid is not None
        return sid

    def _autocatpath_job(self, store: Any, sid: int, meta: dict[str, Any]) -> int:
        return store.insert_ref(
            kind="job",
            slug=None,
            title="autocatpath_explore",
            meta={"job_type": "autocatpath_explore", **meta},
            parent_id=sid,
        ).id

    def test_barrier_lands_on_meta_and_logs_result_idempotently(
        self, store: Any
    ) -> None:
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        sid = self._candidate(store, qid)
        self._autocatpath_job(store, sid, {"result": {"barrier": 0.7, "span": 1.2}})
        step = compute_mod.harvest_measures(store, qid)
        assert step.results_harvested == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta
        assert meta["barrier"] == 0.7 and meta["span"] == 1.2
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        assert any("barrier=0.7" in b.text for b in logs)
        assert any(
            b.meta["by"] == "system"
            for b in logs
            if (b.meta or {}).get("entry_type") == "result"
        )
        # gr-linkify: bracketed handle, name ("Pd") still in parens after it.
        from precis.utils import handle_registry

        handle = handle_registry.try_format("structure", sid)
        assert handle is not None
        assert any(
            f"autocatpath result for [{handle}] (Pd): barrier=0.7 eV" in b.text
            for b in logs
        )
        # idempotent: the same job is not re-harvested
        assert compute_mod.harvest_measures(store, qid).results_harvested == 0

    def test_barrier_feeds_the_frontier(self, store: Any) -> None:
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        sid = self._candidate(store, qid)
        # a converged relax makes it evaluable; autocatpath supplies the barrier
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=5,
            max_disp=0.0,
            energy=-10.0,
        )
        self._autocatpath_job(store, sid, {"result": {"barrier": 0.5}})
        compute_mod.harvest_measures(store, qid)
        fr = quest_frontier(store, qid)
        assert [c.ref_id for c in fr.frontier] == [sid]  # ranked on the barrier

    def test_unfinished_job_contributes_nothing(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(store, sid, {})  # no barrier scalar yet → still running
        step = compute_mod.harvest_measures(store, qid)
        assert step.results_harvested == 0
        assert "barrier" not in (store.fetch_refs_by_ids({sid})[sid].meta or {})

    def test_unfinished_job_is_retried_once_it_completes(self, store: Any) -> None:
        # The idempotency bookmark (quest_autocatpath_harvested_upto) used to
        # advance past a still-running job the moment it was scanned, so its
        # barrier was permanently lost once the job later finished.
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        job_id = self._autocatpath_job(store, sid, {})  # no scalar yet
        step = compute_mod.harvest_measures(store, qid)
        assert step.results_harvested == 0
        assert "barrier" not in (store.fetch_refs_by_ids({sid})[sid].meta or {})
        # the job now completes with a scalar barrier
        store.stamp_ref_meta(job_id, {"result": {"barrier": 0.5}})
        step2 = compute_mod.harvest_measures(store, qid)
        assert step2.results_harvested == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.5

    def test_older_unfinished_job_holds_the_bookmark(self, store: Any) -> None:
        # gr695327: with two jobs under one candidate the bookmark jumped to
        # the newer, complete one; the older job then sat below it and its
        # barrier was skipped for good once it finished.
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        older = self._autocatpath_job(store, sid, {})  # no scalar yet
        newer = self._autocatpath_job(store, sid, {"result": {"barrier": 0.7}})
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert int(meta.get("quest_autocatpath_harvested_upto", 0) or 0) < older
        # the older job now completes — the next harvest lifts its barrier
        store.stamp_ref_meta(older, {"result": {"barrier": 0.5, "span": 0.9}})
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["span"] == 0.9  # only the older job carries a span
        assert meta["barrier"] == 0.7  # oldest-first: the newer job lands last
        assert meta["quest_autocatpath_harvested_upto"] == newer
        logs = [
            b.text
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        # each job is logged exactly once — holding the bookmark must not
        # re-harvest the newer job on every pass
        assert sum("barrier=0.5 eV" in t for t in logs) == 1
        assert sum("barrier=0.7 eV" in t for t in logs) == 1
        assert compute_mod.harvest_measures(store, qid).results_harvested == 0

    def test_older_failed_job_does_not_hold_the_bookmark(self, store: Any) -> None:
        # Only a job that can still finish holds the bookmark (gr695327). A
        # failed job never yields measures: holding on it would strand the
        # retry that replaced it.
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        failed = self._autocatpath_job(store, sid, {})
        store.add_tag(failed, Tag.closed("STATUS", "failed"), set_by="system")
        retry = self._autocatpath_job(store, sid, {"result": {"barrier": 0.7}})
        step = compute_mod.harvest_measures(store, qid)
        assert step.results_harvested == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.7
        assert meta["quest_autocatpath_harvested_upto"] == retry

    def test_pathway_link_created_when_ref_present(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        target = store.insert_ref(
            kind="job", slug=None, title="pw", meta={}, parent_id=sid
        ).id
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": target}
        )
        compute_mod.harvest_measures(store, qid)
        links = store.links_for(sid, direction="both", relation="related-to")
        linked = [ln.dst_ref_id for ln in links] + [ln.src_ref_id for ln in links]
        assert target in linked

    def test_untrusted_barrier_flags_pathway_warnings(self, store: Any) -> None:
        """A pathway with a non-converged NEB + a desorbed adsorbate stamps
        ``barrier_trusted=False`` (+ counts) onto the candidate, so a garbage
        barrier never silently ranks as trustworthy."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        target = store.insert_ref(
            kind="job",
            slug=None,
            title="pw",
            meta={
                "warnings": [
                    "NO->N+O seed=0 NEB not converged",
                    "NH3 seed=0 geometry: adsorbate atom 41 detached from "
                    "slab (3.89 A)",
                ],
                "low_confidence": True,
            },
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": target}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_neb_failed"] == 1
        assert meta["barrier_desorbed"] == 1
        assert meta["barrier_low_confidence"] is True

    def test_clean_pathway_is_trusted(self, store: Any) -> None:
        """A pathway with no warnings + the gr543165 credit anchor —
        ≥2 independent seeds whose gate rows passed — is trusted."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        target = store.insert_ref(
            kind="pathway",
            slug="pw-clean",
            title="pw",
            meta={
                "warnings": [],
                "low_confidence": True,
                "autocatpath_version": "0.39.0",
                "candidate_ref": sid,
                "results": {
                    "seeds": [0, 1],
                    "route_steps": ["R->A"],
                    "trust": [
                        {
                            "id": f"R->A#s{s}#neb_convergence",
                            "check": "neb_convergence",
                            "verdict": "pass",
                            "severity": "fatal",
                            "seed": s,
                            "step": "R->A",
                            "evidence": {},
                        }
                        for s in (0, 1)
                    ],
                },
            },
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": target}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True
        assert meta["barrier_neb_failed"] == 0
        assert meta["barrier_desorbed"] == 0
        assert meta["barrier_wrong_site"] == 0

    def test_non_pathway_ref_keeps_verdict_and_gets_no_anchor(self, store: Any) -> None:
        """gr543165 follow-up: the credit-anchor demotion binds the
        pathway lane only. A clean barrier whose ``pathway_ref`` is not
        ``kind='pathway'`` never had an anchor computed, so it keeps its
        ``_pathway_quality`` verdict (trusted, no ``anchor:none`` block)
        and gets no ``barrier_anchor`` key."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        target = store.insert_ref(
            kind="job",
            slug=None,
            title="pw",
            meta={"warnings": [], "low_confidence": False},
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": target}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.4
        assert meta["barrier_trusted"] is True
        assert "anchor:none" not in (meta.get("barrier_blocked_by") or [])
        assert "barrier_anchor" not in meta

    def test_wrong_site_pathway_is_untrusted(self, store: Any) -> None:
        """A bound-but-mis-bound endpoint (the ``*`` designates a different atom)
        flips ``barrier_trusted=False`` with a ``barrier_wrong_site`` count, so a
        barrier off a flipped geometry never ranks as trustworthy."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        target = store.insert_ref(
            kind="job",
            slug=None,
            title="pw",
            meta={
                "warnings": [
                    "NO seed=0 fragment NO (atoms 36-37) binds through O but the "
                    "* designates N — wrong-site",
                ],
                "low_confidence": False,
            },
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.3}, "pathway_ref": target}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_wrong_site"] == 1
        assert meta["barrier_neb_failed"] == 0
        assert meta["barrier_desorbed"] == 0

    _pw_seq = 0

    def _trust_pathway(
        self,
        store: Any,
        sid: int,
        *,
        seeds: list[int],
        engine: str = "0.39.0",
        status: str = "ready",
        reaction_key: str = "rk-shared",
        slab_sha: str = "slabsha",
        tier: str = "neb",
        endpoints: dict[str, dict[int, float]] | None = None,
    ) -> int:
        """A computed ``pathway`` ref in the trust-records shape — clean
        records (the engine gate passes), so only the seed-independence
        count decides (gr517804). Carries the full sibling-key stamps
        (status/reaction_key/slab sha) so same-key pathways pool.
        ``endpoints`` adds ``endpoint_identity`` records —
        ``{state: {seed: e_eV}}`` — the material the union agreement
        replay (round-2 R1) compares across seeds."""
        type(self)._pw_seq += 1
        recs: list[dict[str, Any]] = [
            {
                "check": "neb_convergence",
                "verdict": "pass",
                "severity": "fatal",
                "seed": s,
                "step": "R->A",
                "evidence": {},
                "id": f"R->A#s{s}#neb_convergence",
            }
            for s in seeds
        ]
        for state, per_seed in (endpoints or {}).items():
            for s, e_ev in per_seed.items():
                recs.append(
                    {
                        "check": "endpoint_identity",
                        "verdict": "pass",
                        "severity": "warn",
                        "seed": s,
                        "state": state,
                        "evidence": {"e_eV": e_ev, "fingerprint": "fp"},
                        "id": f"{state}#s{s}#endpoint_identity",
                    }
                )
        return store.insert_ref(
            kind="pathway",
            slug=f"pw-seed-{type(self)._pw_seq}",
            title="pw",
            meta={
                "status": status,
                "candidate_ref": sid,
                "autocatpath_version": engine,
                "tier": tier,
                "reaction_key": reaction_key,
                "validation_manifest": {"inputs": {"slab_extxyz_sha256": slab_sha}},
                "results": {
                    "trust_schema": 2,
                    "trust": recs,
                    "seeds": seeds,
                    "route_steps": ["R->A"],
                    "trust_summary": {"barrier": {"available": True, "blocked_by": []}},
                },
            },
            parent_id=sid,
        ).id

    def test_single_seed_neb_pathway_is_untrusted(self, store: Any) -> None:
        """gr517804: one seed leaves ``endpoint_agreement`` silent — a
        neb-tier barrier needs ≥2 independent same-engine seeds, so the
        harvest untrusts it and names the synthetic blocker."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = self._trust_pathway(store, sid, seeds=[0])
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "seeds:1-independent"
        assert meta["barrier_independent_seeds"] == 1
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        assert any("seed-independence gate" in b.text for b in logs)

    def test_seed_gate_log_reports_requested_and_executed_seeds(
        self, store: Any
    ) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = self._trust_pathway(store, sid, seeds=[1])
        store.stamp_ref_meta(pw, {"requested_seeds": [2, 3], "executed_seeds": [1]})
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )

        compute_mod.harvest_measures(store, qid)

        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "seeds:1-independent"
        assert meta["barrier_independent_seeds"] == 1
        logs = [
            b.text
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        assert any(
            "seeds:1-independent (requested [2,3], executed [1]); "
            "dispatch dropped or substituted seeds" in text
            for text in logs
        )

    def test_gate_refused_logbook_names_check_measured_tol_and_subject(
        self, store: Any
    ) -> None:
        """gr522897: a refused gate's logbook entry resolves the blocker
        ids back to the pathway's stored records — the check, its
        measured value vs tolerance, and which state/seed failed."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = store.insert_ref(
            kind="pathway",
            slug="pw-refused",
            title="pw",
            meta={
                "status": "ready",
                "candidate_ref": sid,
                "autocatpath_version": "0.39.0",
                "tier": "neb",
                "results": {
                    "trust_schema": 2,
                    "route_steps": ["R->A"],
                    "trust": [
                        {
                            "id": "R->A#s0#neb_convergence",
                            "check": "neb_convergence",
                            "verdict": "pass",
                            "severity": "fatal",
                            "seed": 0,
                            "step": "R->A",
                            "evidence": {},
                        },
                        {
                            "id": "R#s1#endpoint_agreement",
                            "check": "endpoint_agreement",
                            "verdict": "fail",
                            "severity": "fatal",
                            "seed": 1,
                            "state": "R",
                            "evidence": {
                                "delta_meV": 317,
                                "tol_eV": 0.05,
                                "reason": "endpoints disagree across seeds",
                            },
                        },
                    ],
                    "trust_summary": {
                        "barrier": {
                            "available": False,
                            "blocked_by": ["R#s1#endpoint_agreement"],
                        },
                        "selectivity": {"available": True, "blocked_by": []},
                    },
                },
            },
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_blocked_by"] == ["R#s1#endpoint_agreement"]
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        refused = next(b for b in logs if "trust gate refused" in b.text)
        assert "endpoint_agreement fail" in refused.text
        assert "delta_meV=317" in refused.text
        assert "tol 0.05 eV" in refused.text
        assert "R; s1" in refused.text
        assert "endpoints disagree across seeds" in refused.text

    def test_two_seed_neb_pathway_stays_trusted(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = self._trust_pathway(store, sid, seeds=[0, 1])
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True
        assert meta["barrier_independent_seeds"] == 2
        assert meta.get("barrier_seed_blocker") is None

    def test_sibling_seed_reuse_pools_into_union(self, store: Any) -> None:
        """gr517804 R6: union semantics replace the claim model — a
        sibling re-running seeds {0,1} re-verified them rather than
        adding nothing, so the pooled union is 2 distinct seeds and the
        candidate stays trusted."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._trust_pathway(store, sid, seeds=[0, 1])  # ready sibling
        pw = self._trust_pathway(store, sid, seeds=[0, 1])
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True
        assert meta["barrier_independent_seeds"] == 2
        assert meta.get("barrier_seed_blocker") is None

    def test_disjoint_sibling_seeds_agree_over_union(self, store: Any) -> None:
        """Sibling ran seed {1}, this run seed {0} — the union is {0,1}
        AND the merged endpoint_identity evidence agrees on both route
        states (round-2 R1) → 2 independent, trusted."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        same = {"R": {1: -10.0}, "A": {1: -10.0}}
        self._trust_pathway(store, sid, seeds=[1], endpoints=same)
        pw = self._trust_pathway(
            store, sid, seeds=[0], endpoints={"R": {0: -10.0}, "A": {0: -10.0}}
        )
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True
        assert meta["barrier_independent_seeds"] == 2
        assert meta.get("barrier_seed_blocker") is None

    def test_disjoint_sibling_seeds_disagree_is_untrusted(self, store: Any) -> None:
        """R1: union {0,1} but the sibling's seed-1 endpoints land in a
        different basin on state A — endpoint:union-disagree."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._trust_pathway(
            store, sid, seeds=[1], endpoints={"R": {1: -10.0}, "A": {1: -9.1}}
        )
        pw = self._trust_pathway(
            store, sid, seeds=[0], endpoints={"R": {0: -10.0}, "A": {0: -10.0}}
        )
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "endpoint:union-disagree"
        assert meta["barrier_independent_seeds"] == 2

    def test_disjoint_sibling_seeds_no_endpoint_evidence_is_untrusted(
        self, store: Any
    ) -> None:
        """R1: union {0,1} via pooling but NO endpoint_identity records
        anywhere — agreement is unprovable → endpoint:union-not-run,
        the two-vacuous-passes shape the ruling killed."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._trust_pathway(store, sid, seeds=[1])
        pw = self._trust_pathway(store, sid, seeds=[0])
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "endpoint:union-not-run"
        assert meta["barrier_independent_seeds"] == 2

    def test_barrierless_non_neb_harvest_keeps_seed_blocker(self, store: Any) -> None:
        """Round-2 recheck item 8: a later screening-tier harvest that
        carries no barrier must NOT wipe the untrusted neb verdict — the
        canonical barrier is still the seed-blocked neb one. gr592573:
        that includes the verdict itself — the screening pathway's own
        ``_pathway_quality``/anchor must not reannotate a barrier its
        pathway never produced."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw1 = self._trust_pathway(store, sid, seeds=[0])
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw1}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_seed_blocker"] == "seeds:1-independent"
        assert meta["barrier_independent_seeds"] == 1
        pw2 = self._trust_pathway(store, sid, seeds=[0], tier="screening")
        self._autocatpath_job(store, sid, {"result": {"span": 0.9}, "pathway_ref": pw2})
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_seed_blocker"] == "seeds:1-independent"
        assert meta["barrier_independent_seeds"] == 1
        assert meta["barrier"] == 0.4
        assert meta["barrier_trusted"] is False
        assert meta["barrier_anchor"] is None

    def test_barrierless_harvest_neither_credits_nor_refuses(self, store: Any) -> None:
        """gr592573, both directions: a barrierless harvest carries no
        barrier to judge, so it must not stamp a verdict at all — a stored
        TRUSTED barrier keeps its verdict AND its own anchor (a screening
        pathway's anchor must not replace them, and a pathway that would
        itself refuse credit must not ``anchor:none`` the stored one)."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw1 = self._trust_pathway(store, sid, seeds=[0, 1])
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw1}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True
        kept_anchor = meta["barrier_anchor"]
        assert kept_anchor["pathway"] and kept_anchor["seeds"] == [0, 1]
        # a stale screening-tier harvest whose own gate would refuse credit
        pw2 = self._trust_pathway(
            store, sid, seeds=[0], engine="0.37.0", tier="screening"
        )
        self._autocatpath_job(store, sid, {"result": {"span": 0.9}, "pathway_ref": pw2})
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.4
        assert meta["barrier_trusted"] is True
        assert meta["barrier_anchor"] == kept_anchor
        assert "anchor:none" not in (meta.get("barrier_blocked_by") or [])

    def _wrong_binder_refused_pathway(self, store: Any, sid: int) -> int:
        """gr592667's pw339066 shape: a neb-tier pathway whose own
        ``trust_summary`` refuses the barrier (fatal ``wrong_binder``
        fails on both seeds — an endpoint bound the wrong atom). Two
        clean seeds keep the precis-side seed gate out of the way so the
        only verdict under test is the engine's own refusal."""
        return store.insert_ref(
            kind="pathway",
            slug="pw-wrong-binder",
            title="pw",
            meta={
                "status": "ready",
                "candidate_ref": sid,
                "autocatpath_version": "0.39.0",
                "tier": "neb",
                "reaction_key": "rk-shared",
                "validation_manifest": {"inputs": {"slab_extxyz_sha256": "slabsha"}},
                "results": {
                    "trust_schema": 2,
                    "route_steps": ["R->A"],
                    "seeds": [0, 1],
                    "trust": [
                        {
                            "id": f"R->A#s{s}#neb_convergence",
                            "check": "neb_convergence",
                            "verdict": "pass",
                            "severity": "fatal",
                            "seed": s,
                            "step": "R->A",
                            "evidence": {},
                        }
                        for s in (0, 1)
                    ]
                    + [
                        {
                            "id": f"R->A#s{s}#wrong_binder",
                            "check": "wrong_binder",
                            "verdict": "fail",
                            "severity": "fatal",
                            "seed": s,
                            "step": "R->A",
                            "state": "R",
                            "evidence": {},
                        }
                        for s in (0, 1)
                    ],
                    "trust_summary": {
                        "barrier": {
                            "available": False,
                            "blocked_by": [
                                "R->A#s0#wrong_binder",
                                "R->A#s1#wrong_binder",
                            ],
                        },
                    },
                },
            },
            parent_id=sid,
        ).id

    def test_barrierless_screening_keeps_a_refused_neb_verdict(
        self, store: Any
    ) -> None:
        """gr592667 (blocked neb lands first): a screening pathway's
        barrier verdict is vacuously ``available`` — its barrierless
        harvest must not overwrite the refused verdict, the blocker list
        or the anchor of the canonical barrier it never measured."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw1 = self._wrong_binder_refused_pathway(store, sid)
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 2.83}, "pathway_ref": pw1}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_blocked_by"] == [
            "R->A#s0#wrong_binder",
            "R->A#s1#wrong_binder",
        ]
        assert meta["barrier_anchor"] is None

        pw2 = self._trust_pathway(store, sid, seeds=[0], tier="screening")
        self._autocatpath_job(store, sid, {"result": {"span": 0.9}, "pathway_ref": pw2})
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 2.83
        assert meta["barrier_trusted"] is False
        assert meta["barrier_blocked_by"] == [
            "R->A#s0#wrong_binder",
            "R->A#s1#wrong_binder",
        ]
        assert meta["barrier_anchor"] is None

    def test_barrierless_screening_first_leaves_no_barrier_stamp(
        self, store: Any
    ) -> None:
        """gr592667 (screening lands first): a barrierless harvest writes
        no barrier-scoped stamp at all — whichever job lands last, the
        verdict belongs to the pathway that produced the barrier."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw1 = self._trust_pathway(store, sid, seeds=[0], tier="screening")
        self._autocatpath_job(store, sid, {"result": {"span": 0.9}, "pathway_ref": pw1})
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "barrier" not in meta
        assert "barrier_trusted" not in meta
        assert "barrier_anchor" not in meta

        pw2 = self._wrong_binder_refused_pathway(store, sid)
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 2.83}, "pathway_ref": pw2}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 2.83
        assert meta["barrier_trusted"] is False
        assert meta["barrier_blocked_by"] == [
            "R->A#s0#wrong_binder",
            "R->A#s1#wrong_binder",
        ]
        assert meta["barrier_anchor"] is None

    def test_stale_screening_tier_barrier_demotes_engine_stale(
        self, store: Any
    ) -> None:
        """gr518351 (stale wherever trust is read): a screening-tier
        pathway minted on an engine OLDER than the env-or-pin demotes
        with ``engine:stale`` exactly like a neb-tier one — and a NEWER
        stamp is not stale, so ordering decides, never bare equality."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = self._trust_pathway(
            store, sid, seeds=[0, 1], engine="0.37.0", tier="screening"
        )
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "engine:stale"
        assert meta["barrier_independent_seeds"] is None
        # a newer-engine barrier clears the blocker and stands
        pw2 = self._trust_pathway(
            store, sid, seeds=[0, 1], engine="0.40.0", tier="screening"
        )
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.5}, "pathway_ref": pw2}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.5
        assert meta["barrier_trusted"] is True
        assert meta.get("barrier_seed_blocker") is None

    def test_same_seed_union_shortfall_is_untrusted(self, store: Any) -> None:
        """Sibling and run both sampled only seed 0 — the union is one
        seed → seeds:1-independent."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._trust_pathway(store, sid, seeds=[0])
        pw = self._trust_pathway(store, sid, seeds=[0])
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "seeds:1-independent"
        assert meta["barrier_independent_seeds"] == 1

    def test_different_engine_sibling_never_pools(self, store: Any) -> None:
        """Through the real store query: a sibling stamped to a different
        engine is a different computation — its seeds never pool."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._trust_pathway(store, sid, seeds=[0, 1], engine="0.37.0")
        pw = self._trust_pathway(store, sid, seeds=[0])
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "seeds:1-independent"

    def test_different_route_sibling_never_pools(self, store: Any) -> None:
        """Same candidate/engine/tier/geometry but a different
        reaction_key — a different computation, seeds never pool."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._trust_pathway(store, sid, seeds=[0, 1], reaction_key="rk-other")
        pw = self._trust_pathway(store, sid, seeds=[0])
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "seeds:1-independent"

    def test_unready_sibling_contributes_nothing(self, store: Any) -> None:
        """A sibling run that failed (or is still computing) does not
        claim or pool seeds — R6."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._trust_pathway(store, sid, seeds=[0, 1], status="failed")
        self._trust_pathway(store, sid, seeds=[0, 1], status="computing")
        pw = self._trust_pathway(store, sid, seeds=[0])
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "seeds:1-independent"
        assert meta["barrier_independent_seeds"] == 1

    def test_unknowable_seed_set_is_untrusted(self, store: Any) -> None:
        """R7: no record seed fields and no declared seeds — unprovable
        is untrusted, stamped seeds:unknown."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = store.insert_ref(
            kind="pathway",
            slug="pw-noseed",
            title="pw",
            meta={
                "status": "ready",
                "candidate_ref": sid,
                "autocatpath_version": "0.39.0",
                "tier": "neb",
                "results": {
                    "trust_schema": 2,
                    "trust": [
                        {
                            "check": "neb_convergence",
                            "verdict": "pass",
                            "severity": "fatal",
                            "step": "R->A",
                            "evidence": {},
                            "id": "R->A#neb_convergence",
                        }
                    ],
                    "route_steps": ["R->A"],
                    "trust_summary": {"barrier": {"available": True, "blocked_by": []}},
                },
            },
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "seeds:unknown"
        assert meta.get("barrier_independent_seeds") is None

    def test_later_trusted_harvest_clears_seed_blocker(self, store: Any) -> None:
        """Item 8: a first 1-seed harvest stamps the blocker; a later
        same-key run pooling to ≥2 clears both blocker keys."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw1 = self._trust_pathway(store, sid, seeds=[0])
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw1}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_seed_blocker"] == "seeds:1-independent"
        pw2 = self._trust_pathway(store, sid, seeds=[0, 1])
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.42}, "pathway_ref": pw2}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True
        assert meta.get("barrier_seed_blocker") is None
        assert meta["barrier_independent_seeds"] == 2

    def test_stale_engine_pathway_is_untrusted(self, store: Any) -> None:
        """gr518351: a pathway minted on an engine older than the
        env-or-pin is untrusted wherever trust is read — the blocker is
        ``engine:stale`` even with a full seed union (the dominant
        reason, never a seed count)."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = self._trust_pathway(store, sid, seeds=[0, 1], engine="0.37.0")
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "engine:stale"

    def test_adsorption_barrier_harvested_as_diagnostic(self, store: Any) -> None:
        """The tether's reseat adsorption barrier is harvested onto the candidate
        meta as an annotation (not a Pareto objective)."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        target = store.insert_ref(
            kind="job",
            slug=None,
            title="pw",
            meta={"warnings": [], "low_confidence": False},
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store,
            sid,
            {
                "result": {"barrier": 0.4, "adsorption_barrier": 0.22},
                "pathway_ref": target,
            },
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["adsorption_barrier"] == 0.22
        assert meta["barrier"] == 0.4  # still the ranked measure

    def test_che_electro_scalars_harvested_onto_candidate_meta(
        self, store: Any
    ) -> None:
        """The four CHE electro scalars (U_L, U_opt, span_at_Uopt, P_side)
        ride the same job-meta -> candidate-meta harvest path as barrier/
        span, plus a derived U_L_abs; span_at_UL is NOT lifted (job-meta-only
        diagnostic)."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(
            store,
            sid,
            {
                "result": {
                    "barrier": 0.4,
                    "U_L": -0.9,
                    "U_opt": -0.7,
                    "span_at_UL": 1.3,
                    "span_at_Uopt": 1.1,
                    "P_side": 0.05,
                }
            },
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["U_L"] == -0.9
        assert meta["U_L_abs"] == 0.9
        assert meta["U_opt"] == -0.7
        assert meta["span_at_Uopt"] == 1.1
        assert meta["P_side"] == 0.05
        assert "span_at_UL" not in meta

    def test_untrusted_pathway_excludes_electro_scalars_from_ranking(
        self, store: Any
    ) -> None:
        """The SAME trust gate that excludes an untrusted barrier from
        ranking also excludes U_L/U_L_abs/U_opt/span_at_Uopt/P_side — raw
        values preserved on the candidate's flags, never on `measures`."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        target = store.insert_ref(
            kind="job",
            slug=None,
            title="pw",
            meta={
                "warnings": ["NO->N+O seed=0 NEB not converged"],
                "low_confidence": False,
            },
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store,
            sid,
            {
                "result": {
                    "barrier": 0.4,
                    "U_L": -0.9,
                    "U_opt": -0.7,
                    "span_at_Uopt": 1.1,
                    "P_side": 0.05,
                },
                "pathway_ref": target,
            },
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        # still stamped onto the candidate's raw meta (harvest is unconditional)
        assert meta["U_L"] == -0.9 and meta["barrier_trusted"] is False

        c = _cand(store, sid)
        for k in (
            "barrier",
            "span",
            "U_L",
            "U_L_abs",
            "U_opt",
            "span_at_Uopt",
            "P_side",
        ):
            assert k not in c.measures
        assert c.flags["barrier_untrusted_value"] == 0.4
        assert c.flags["U_L_untrusted_value"] == -0.9
        assert c.flags["U_opt_untrusted_value"] == -0.7
        assert c.flags["span_at_Uopt_untrusted_value"] == 1.1
        assert c.flags["P_side_untrusted_value"] == 0.05

    def test_missing_pathway_ref_stamps_no_trust_flags(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}}
        )  # no pathway_ref
        step = compute_mod.harvest_measures(store, qid)
        assert step.results_harvested == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.4
        assert "barrier_trusted" not in meta
        assert "barrier_neb_failed" not in meta

    def test_u_opt_outside_the_swept_window_ranks_at_the_edge(self, store: Any) -> None:
        """gr489166 (Reto 2026-10-15: "bound"): pw483780's engine U_opt of
        -4.24 V is deep in hydrogen evolution. It ranks at the window's
        lower edge, flagged, with the raw value kept; span_at_Uopt was
        taken at the raw point, so it leaves the measures too."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(
            store,
            sid,
            {"result": {"barrier": 0.4, "U_opt": -4.24, "span_at_Uopt": 1.96}},
        )
        compute_mod.harvest_measures(store, qid)
        c = _cand(store, sid)
        assert c.measures["U_opt"] == -1.0
        assert "span_at_Uopt" not in c.measures
        assert c.flags["U_opt_bounded"] is True
        assert c.flags["U_opt_unbounded"] == -4.24
        assert c.flags["span_at_Uopt_unbounded"] == 1.96
        assert c.measures["barrier"] == 0.4

    def test_u_opt_inside_the_swept_window_is_untouched(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(
            store,
            sid,
            {"result": {"barrier": 0.4, "U_opt": -0.3, "span_at_Uopt": 0.9}},
        )
        compute_mod.harvest_measures(store, qid)
        c = _cand(store, sid)
        assert c.measures["U_opt"] == -0.3
        assert c.measures["span_at_Uopt"] == 0.9
        assert "U_opt_bounded" not in c.flags

    def test_kinetics_trusted_lifts_tof_and_log_tof_as_measures(
        self, store: Any
    ) -> None:
        """A trusted solve (`_dispatch_common._kinetics_scalars`' own trust
        gate already applied at job-meta-stamp time) rides straight onto
        the candidate's ranked measures — `tof`/`log_tof`/`log_tof_p5`/
        `log_tof_p95`, plus the `kinetics_trusted`/`drc_top` context."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(
            store,
            sid,
            {
                "result": {
                    "barrier": 0.4,
                    "kinetics_trusted": True,
                    "tof": 12.5,
                    "log_tof": 1.0969,
                    "log_tof_p5": 0.9,
                    "log_tof_p95": 1.2,
                    "drc_top": "NO->N+O",
                }
            },
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["kinetics_trusted"] is True
        assert meta["tof"] == 12.5
        assert meta["log_tof"] == 1.0969
        assert meta["log_tof_p5"] == 0.9
        assert meta["log_tof_p95"] == 1.2
        assert meta["drc_top"] == "NO->N+O"

        c = _cand(store, sid)
        assert c.measures["tof"] == 12.5
        assert c.measures["log_tof"] == 1.0969
        assert c.flags["kinetics_trusted"] is True
        assert c.flags["drc_top"] == "NO->N+O"

    def test_untrusted_solve_still_lands_bep_share_and_surface_context(
        self, store: Any
    ) -> None:
        """bep_flux_share is the gate that makes a solve untrusted, so it
        (and q_over_k) is not trust-gated; the categorical context lands
        as candidate flags and never as measures."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(
            store,
            sid,
            {
                "result": {
                    "barrier": 0.4,
                    "kinetics_trusted": False,
                    "tof": 1e-3,
                    "kinetics_note": "bep_flux_share=0.80",
                    **_SURFACE_CTX,
                }
            },
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["bep_flux_share"] == 0.8
        assert meta["q_over_k"] == 0.01
        assert "bep_flux_share_untrusted_value" not in meta
        assert meta["tof_untrusted_value"] == 1e-3
        for k in ("mari", "poisoned", "surface_holders", "kinetics_method"):
            assert meta[k] == _SURFACE_CTX[k]
        c = _cand(store, sid)
        assert c.measures["bep_flux_share"] == 0.8
        assert c.measures["q_over_k"] == 0.01
        for k in ("mari", "poisoned", "surface_holders", "kinetics_method"):
            assert k not in c.measures
            assert c.flags[k] == _SURFACE_CTX[k]

    def test_clean_solve_clears_stale_surface_context(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(
            store,
            sid,
            {"result": {"barrier": 0.4, "kinetics_trusted": True, **_SURFACE_CTX}},
        )
        compute_mod.harvest_measures(store, qid)
        # a later clean, vacancy-only solve: no MARI, holders; poisoned=no
        self._autocatpath_job(
            store,
            sid,
            {
                "result": {
                    "barrier": 0.4,
                    "kinetics_trusted": True,
                    "kinetics_method": "chain",
                    "poisoned": "no",
                }
            },
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["poisoned"] == "no"
        assert meta.get("mari") is None
        assert meta.get("surface_holders") is None
        assert (
            "mari" not in _cand(store, sid).flags or not _cand(store, sid).flags["mari"]
        )

    def test_reset_clears_surface_context(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(store, sid, {"result": {"barrier": 0.4, **_SURFACE_CTX}})
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["mari"] == "NO@fcc"
        compute_mod.reset_compute(store, qid, keep_dossier=True)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        for k in _SURFACE_CTX:
            assert meta.get(k) is None, k

    def test_kinetics_error_clears_previous_picker_values(self, store: Any) -> None:
        from precis_pathway._dispatch_common import _kinetics_scalars

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(
            store,
            sid,
            {"result": {"barrier": 0.4, "kinetics_trusted": True, **_SURFACE_CTX}},
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert {k: meta[k] for k in _SURFACE_CTX} == _SURFACE_CTX

        error = _kinetics_scalars({"kinetics_error": "solver failed"})
        self._autocatpath_job(store, sid, {"result": {"barrier": 0.4, **error}})
        compute_mod.harvest_measures(store, qid)

        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["kinetics_note"] == "solver failed"
        candidate = _cand(store, sid)
        for k in _SURFACE_CTX:
            assert meta.get(k) is None, k
            assert k not in candidate.measures
            assert candidate.flags.get(k) is None, k

    @pytest.mark.parametrize("nested", [False, True])
    def test_harvest_keeps_unrecorded_drc_source_note(
        self, store: Any, nested: bool
    ) -> None:
        from precis_pathway._dispatch_common import _kinetics_scalars

        summary = _kinetics_scalars({"kinetics_v2": {"tof_mf": 1, "drc": {"A->B": 1}}})
        note = "Rate control source was not recorded; the values are unreliable."
        assert summary["drc_top"] == "A->B"
        assert summary["drc_note"] == note
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(store, sid, {"result": summary} if nested else summary)

        step = compute_mod.harvest_measures(store, qid)

        assert step.results_harvested == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["drc_top"] == "A->B"
        assert meta["drc_note"] == note
        candidate = _cand(store, sid)
        assert candidate.flags["drc_top"] == "A->B"
        assert candidate.flags["drc_note"] == note
        assert "drc_note" not in candidate.measures
        assert "drc_top" not in candidate.measures

    def test_harvest_clears_a_previous_top_when_control_is_unusable(self) -> None:
        from precis_pathway._dispatch_common import _kinetics_scalars

        summary = _kinetics_scalars({"kinetics_v2": {"tof_mf": 1, "drc": {"C->D": 0}}})
        assert "drc_top" not in summary
        measures = compute_mod._autocatpath_measures_from_job(summary)
        assert measures["drc_note"] == "No usable rate control."
        assert "drc_top" in measures and measures["drc_top"] is None

    def test_kinetics_untrusted_stashes_tof_as_untrusted_value(
        self, store: Any
    ) -> None:
        """An untrusted solve (guard-bracket disagreement, or a non-finite
        TOF) must NOT land `tof`/`log_tof` as numeric candidate measures —
        the harvest itself stashes them as `{key}_untrusted_value` up front
        (unlike `barrier_trusted`, whose gate runs at frontier read-time:
        `kinetics_trusted` already lives on the SAME job meta, no separate
        pathway-ref fetch needed), plus a `kinetics_note` reason string."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(
            store,
            sid,
            {
                "result": {
                    "barrier": 0.4,
                    "kinetics_trusted": False,
                    "kinetics_note": "guard bracket: excluded steps load-bearing",
                    "tof": 3.2,
                }
            },
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["kinetics_trusted"] is False
        assert meta["kinetics_note"] == "guard bracket: excluded steps load-bearing"
        assert meta["tof_untrusted_value"] == 3.2
        assert "tof" not in meta
        assert "log_tof" not in meta

        c = _cand(store, sid)
        assert "tof" not in c.measures
        assert "log_tof" not in c.measures
        # the frontier's generic `_untrusted_value` suffix pickup (same
        # mechanism `barrier_untrusted_value` rides) recovers the raw value
        # for provisional display — never as a ranked measure.
        assert c.flags["kinetics_trusted"] is False
        assert c.flags["kinetics_note"] == "guard bracket: excluded steps load-bearing"
        assert c.flags["tof_untrusted_value"] == 3.2

    def test_kinetics_error_stamps_trust_false_and_note_no_tof(
        self, store: Any
    ) -> None:
        """When the engine predates `kinetics` (or the solve itself blew up),
        `_dispatch_common._kinetics_scalars` stamps only `kinetics_trusted`
        + `kinetics_note` (the error text) onto the job meta — no `tof` at
        all, so the harvest lifts nothing beyond the two context keys."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(
            store,
            sid,
            {
                "result": {
                    "barrier": 0.4,
                    "kinetics_trusted": False,
                    "kinetics_note": "engine 0.13.0 lacks kinetics",
                }
            },
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["kinetics_trusted"] is False
        assert meta["kinetics_note"] == "engine 0.13.0 lacks kinetics"
        assert "tof" not in meta
        assert "tof_untrusted_value" not in meta


# ── struct_neb harvest: one edge's barrier → candidate meta (slice 4,     ──
# ── neb-structure-builder / gr512126)                                     ──


class TestStructNebHarvest:
    """A succeeded ``struct_neb`` run whose IS is a quest candidate lifts its
    forward barrier onto the same meta keys the autocatpath lane writes
    (``barrier``/``barrier_trusted``/warning counters), tagged
    ``barrier_source='struct_neb'`` + ``neb_run_id`` +
    ``barrier_fidelity='struct_neb'`` (own fidelity stamp: the twin guard
    only compares like-with-like, and graduate's verify gate can't read a
    single edge as a ladder rung). The contiguous-terminal watermark means
    a still-live run holds the bookmark rather than stranding a slow edge;
    a failed run is never a candidate verdict."""

    def _candidate(self, store: Any, qid: int, name: str = "Pd") -> int:
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": name, "structure": _SPEC}
        )
        assert sid is not None
        return sid

    _seq = 0

    @staticmethod
    def _ms_starts(valid: dict[int, float], invalid: dict[int, float]) -> dict:
        """The REAL ``multistart`` dict autocatpath ``neb_barrier``
        writes for ``path_seeds=k`` (engine pin ca54d7e,
        ``src/autocatpath/neb.py``): summary counters plus ``starts`` —
        one ``{init_seed, barrier_eV, converged, valid, ...}`` per path
        init. ``valid``/``invalid`` map init_seed → barrier_eV."""
        starts = []
        for seed, b in sorted({**invalid, **valid}.items()):
            ok = seed in valid
            starts.append(
                {
                    "init_seed": seed,
                    "barrier_eV": b,
                    "converged": ok,
                    "valid": ok,
                    "desorbed_images": 0 if ok else 1,
                    "ts_image": 4 if ok else None,
                }
            )
        vbars = sorted(valid.values())
        return {
            "n_seeds": len(starts),
            "n_valid": len(valid),
            "n_distinct_paths": len(vbars),
            "n_at_min": len(vbars),
            "selected_seed": min(valid) if valid else 0,
            "init": "idpp+jitter",
            "jitter_A": 0.05,
            "starts": starts,
        }

    def _neb_run(
        self,
        store: Any,
        sid: int,
        *,
        status: str = "succeeded",
        barrier_fwd_ev: float | None = 0.8,
        trusted: bool = True,
        trust: list[dict[str, Any]] | None = None,
        engine: str | None = None,
        fs_ref_id: int | None = None,
        multistart: Any = ...,
        dead_job: bool = False,
    ) -> tuple[int, int | None]:
        """One ``struct_neb_runs`` row whose IS is this candidate — minted
        ``queued`` then flipped through :meth:`Store.struct_neb_update_run`
        the way the job writes it. Returns ``(run_id, ts_ref_id)``; the TS
        design exists only on a priced terminal write. ``dead_job`` hangs
        the row on a job already ``STATUS:failed`` — the zombie shape a
        worker kill leaves (the row still reads ``queued``/``running``).
        ``fs_ref_id`` pins the edge (omit for a fresh FS design);
        ``engine`` defaults to the current token like a real mint;
        ``multistart`` defaults to a 2-seed agreeing record (pass ``None``
        for a run with no seed evidence — the ``seeds:unknown`` shape)."""
        from precis.structure.neb import neb_engine_token

        type(self)._seq += 1
        n = type(self)._seq
        fs_id = (
            fs_ref_id
            if fs_ref_id is not None
            else int(
                store.insert_ref(kind="structure", slug=f"neb-fs-{n}", title="fs").id
            )
        )
        job_id: int | None = None
        if dead_job:
            job = store.insert_ref(
                kind="job",
                slug=None,
                title="struct_neb",
                meta={"job_type": "struct_neb"},
                parent_id=sid,
            )
            store.add_tag(job.id, Tag.closed("STATUS", "failed"), set_by="system")
            job_id = int(job.id)
        run_id = store.struct_neb_record_run(
            is_ref_id=sid,
            fs_ref_id=fs_id,
            fidelity="ml",
            model="mace",
            params=None,
            cache_key=f"ck-{n}",
            job_ref_id=job_id,
            engine=engine if engine is not None else neb_engine_token(),
        )
        if status in ("queued", "running"):
            store.struct_neb_update_run(run_id, status=status)
            return run_id, None
        ts_id = int(
            store.insert_ref(kind="structure", slug=f"neb-ts-{n}", title="ts").id
        )
        if multistart is ...:
            b = barrier_fwd_ev or 0.0
            multistart = self._ms_starts({0: b, 1: b + 0.01}, {})
        store.struct_neb_update_run(
            run_id,
            status=status,
            barrier_fwd_ev=barrier_fwd_ev,
            ts_ref_id=ts_id,
            trust=trust
            or [
                {"check": "saddle", "verdict": "pass"},
                {"check": "frequency", "verdict": "pass"},
            ],
            trusted=trusted,
            multistart=multistart,
        )
        return run_id, ts_id

    def test_succeeded_run_lifts_barrier_and_logs_result_idempotently(
        self, store: Any
    ) -> None:
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        sid = self._candidate(store, qid)
        fs_id = int(store.insert_ref(kind="structure", slug="neb-fs-pd", title="fs").id)
        run_id, ts_id = self._neb_run(store, sid, barrier_fwd_ev=0.8, fs_ref_id=fs_id)
        step = compute_mod.harvest_measures(store, qid)
        assert step.results_harvested == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.8
        assert meta["barrier_trusted"] is True
        assert meta["barrier_source"] == "struct_neb"
        assert meta["barrier_fidelity"] == "struct_neb"
        assert meta["neb_run_id"] == run_id
        assert meta["neb_edge_fs_ref_id"] == fs_id
        assert meta["neb_edges"][str(fs_id)]["trusted"] is True
        assert meta["quest_neb_harvested_upto"] == run_id
        assert meta["warnings"] == []
        assert meta["barrier_neb_failed"] == 0
        assert meta["barrier_desorbed"] == 0
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        from precis.utils import handle_registry

        handle = handle_registry.try_format("structure", sid)
        assert handle is not None and ts_id is not None
        assert any(
            f"struct_neb result for [{handle}] (Pd): barrier=0.8 eV (trusted), "
            f"run {run_id}, edge [st{fs_id}], TS [st{ts_id}]" in b.text
            for b in logs
        )
        assert any(
            b.meta["by"] == "system"
            for b in logs
            if (b.meta or {}).get("entry_type") == "result"
        )
        # idempotent: the same run is not re-harvested
        assert compute_mod.harvest_measures(store, qid).results_harvested == 0

    def test_failed_run_is_skipped_and_never_ruled_out(self, store: Any) -> None:
        """A crashed NEB is an infra outcome, not a "no viable edge" verdict
        on the material — the same rule the autocatpath lane applies: the
        watermark advances past the terminal row but nothing is stamped and
        no ``ruled-out:*`` tag lands."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        run_id, _ = self._neb_run(store, sid, status="failed", barrier_fwd_ev=None)
        step = compute_mod.harvest_measures(store, qid)
        assert step.results_harvested == 0
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "barrier" not in meta
        assert meta["quest_neb_harvested_upto"] == run_id
        assert not any(str(t).startswith("ruled-out:") for t in store.tags_for(sid))

    def test_live_run_holds_the_watermark_then_harvests(self, store: Any) -> None:
        """Independent edges complete out of order: a still-running older run
        must block the bookmark (a plain max-id watermark would strand it
        forever once a younger sibling lands)."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        live_id, _ = self._neb_run(store, sid, status="running")
        done_id, _ = self._neb_run(store, sid, barrier_fwd_ev=0.6)
        step = compute_mod.harvest_measures(store, qid)
        assert step.results_harvested == 0
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "barrier" not in meta
        assert "quest_neb_harvested_upto" not in meta
        # the held run now completes — both harvest on the next pass
        store.struct_neb_update_run(
            live_id,
            status="succeeded",
            barrier_fwd_ev=0.4,
            trust=[
                {"check": "saddle", "verdict": "pass"},
                {"check": "frequency", "verdict": "pass"},
            ],
            trusted=True,
            multistart=self._ms_starts({0: 0.4, 1: 0.41}, {}),
        )
        step2 = compute_mod.harvest_measures(store, qid)
        assert step2.results_harvested == 2
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.6  # two trusted edges — the max wins
        assert meta["neb_run_id"] == done_id
        assert meta["quest_neb_harvested_upto"] == done_id

    def test_untrusted_run_lands_provisional_with_warnings(self, store: Any) -> None:
        """Non-``pass`` trust records keep the barrier but flip
        ``barrier_trusted=False`` — the frontier excludes it from ranking
        (provisional), exactly the autocatpath lane's contract."""
        qid = _mk_quest(store, "A striving")
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        sid = self._candidate(store, qid)
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=5,
            max_disp=0.0,
            energy=-10.0,
        )
        # consume the relax run's own result entry so the count below is
        # exactly the neb lane's
        assert compute_mod.harvest_measures(store, qid).results_harvested == 1
        trust = [
            {
                "check": "neb_convergence",
                "verdict": "fail",
                "evidence": {"reason": "band did not converge"},
            },
            {
                "check": "detachment",
                "verdict": "fail",
                "evidence": {"reason": "adsorbate atom 41 detached"},
            },
        ]
        self._neb_run(store, sid, barrier_fwd_ev=0.5, trusted=False, trust=trust)
        step = compute_mod.harvest_measures(store, qid)
        assert step.results_harvested == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.5
        assert meta["barrier_trusted"] is False
        assert meta["barrier_neb_failed"] == 1
        assert meta["barrier_desorbed"] == 1
        assert meta["barrier_wrong_site"] == 0
        assert len(meta["warnings"]) == 2
        assert meta["warnings"][0].startswith("neb_convergence: fail")
        assert meta["warnings"][1].startswith("detachment: fail")
        fr = quest_frontier(store, qid)
        assert not any(c.ref_id == sid for c in fr.frontier)
        pc = next(p for p in fr.provisional if p.candidate.ref_id == sid)
        assert pc.measures["barrier"] == 0.5
        assert "barrier" in pc.untrusted_keys

    def test_untrusted_warnings_carry_measured_tol_and_subject(
        self, store: Any
    ) -> None:
        """gr522897: the harvested warnings and the logbook result entry
        name each refusing check with its measured value vs tolerance and
        which seed/image failed — a bare ``check: fail`` can't tell a
        real disagreement from tolerance noise."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=5,
            max_disp=0.0,
            energy=-10.0,
        )
        # consume the relax run's own result entry so the logbook scan
        # below reads only the neb lane's
        assert compute_mod.harvest_measures(store, qid).results_harvested == 1
        trust: list[dict[str, Any]] = [
            {
                "check": "detachment",
                "verdict": "fail",
                "severity": "fatal",
                "seed": 1,
                "evidence": {
                    "events": [{"image": 6, "fragment": "CH2", "closest_A": 4.69}],
                    "reason": "mid-band fragment desorbed",
                },
            },
            {
                "check": "multistart",
                "verdict": "marginal",
                "severity": "warn",
                "evidence": {"n_valid": 1, "n_at_min": 1, "tol_eV": 0.05},
            },
        ]
        self._neb_run(store, sid, barrier_fwd_ev=0.5, trusted=False, trust=trust)
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["warnings"][0].startswith("detachment: fail")
        assert "s1" in meta["warnings"][0]
        assert "img6 CH2 4.69 Å" in meta["warnings"][0]
        assert "mid-band fragment desorbed" in meta["warnings"][0]
        assert meta["warnings"][1].startswith("multistart: marginal")
        assert "n_valid=1" in meta["warnings"][1]
        assert "tol 0.05 eV" in meta["warnings"][1]
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        neb_log = next(b for b in logs if "struct_neb result" in b.text)
        assert "; untrusted: detachment: fail" in neb_log.text
        assert "img6 CH2 4.69 Å" in neb_log.text
        assert "multistart: marginal" in neb_log.text

    def test_stale_engine_run_harvests_untrusted(self, store: Any) -> None:
        """gr517804's strict-engine ruling: a run minted on another engine
        token keeps its number but harvests untrusted, with a stale-engine
        warning naming both tokens."""
        from precis.structure.neb import neb_engine_token

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._neb_run(store, sid, barrier_fwd_ev=0.5, engine="stale-token")
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.5
        assert meta["barrier_trusted"] is False
        assert any(
            "stale" in w and "stale-token" in w and neb_engine_token() in w
            for w in meta["warnings"]
        )

    def test_no_frequency_record_harvests_untrusted(self, store: Any) -> None:
        """no_freq_check ruling: a stored ``trusted`` run with NO
        frequency record (a pre-slice-5 mint) keeps its number but never
        harvests as trusted."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._neb_run(
            store,
            sid,
            barrier_fwd_ev=0.5,
            trust=[{"check": "saddle", "verdict": "pass"}],
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.5
        assert meta["barrier_trusted"] is False
        assert any("no_freq_check" in w for w in meta["warnings"])

    def test_untrusted_rerun_never_replaces_a_trusted_edge(self, store: Any) -> None:
        """The barrier-selection ruling: on ONE edge (same fs_ref_id) an
        untrusted re-run never overwrites the trusted value."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        fs_id = int(store.insert_ref(kind="structure", slug="neb-fs-e", title="fs").id)
        first_id, _ = self._neb_run(store, sid, barrier_fwd_ev=0.9, fs_ref_id=fs_id)
        self._neb_run(
            store,
            sid,
            barrier_fwd_ev=0.4,
            fs_ref_id=fs_id,
            trusted=False,
            trust=[{"check": "neb_convergence", "verdict": "fail"}],
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        edge = meta["neb_edges"][str(fs_id)]
        assert edge["neb_run_id"] == first_id
        assert edge["barrier"] == 0.9 and edge["trusted"] is True
        assert meta["barrier"] == 0.9
        assert meta["barrier_trusted"] is True
        assert meta["neb_run_id"] == first_id

    def test_trusted_rerun_replaces_an_older_trusted_edge(self, store: Any) -> None:
        """Same edge, same rule's other half: a newer trusted
        current-engine run replaces an older trusted one."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        fs_id = int(store.insert_ref(kind="structure", slug="neb-fs-e2", title="fs").id)
        self._neb_run(store, sid, barrier_fwd_ev=0.9, fs_ref_id=fs_id)
        newer_id, _ = self._neb_run(store, sid, barrier_fwd_ev=0.6, fs_ref_id=fs_id)
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["neb_edges"][str(fs_id)]["neb_run_id"] == newer_id
        assert meta["barrier"] == 0.6
        assert meta["neb_run_id"] == newer_id

    def test_two_trusted_edges_the_max_wins_and_names_the_edge(
        self, store: Any
    ) -> None:
        """Across edges the candidate barrier is the HIGHEST trusted
        current-engine one — the rate-limiting step — and the stamp
        names the edge + run it came from."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        fs_lo = int(store.insert_ref(kind="structure", slug="neb-fs-lo", title="fs").id)
        fs_hi = int(store.insert_ref(kind="structure", slug="neb-fs-hi", title="fs").id)
        self._neb_run(store, sid, barrier_fwd_ev=0.5, fs_ref_id=fs_lo)
        hi_id, _ = self._neb_run(store, sid, barrier_fwd_ev=0.9, fs_ref_id=fs_hi)
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.9
        assert meta["barrier_trusted"] is True
        assert meta["neb_run_id"] == hi_id
        assert meta["neb_edge_fs_ref_id"] == fs_hi
        assert set(meta["neb_edges"]) == {str(fs_lo), str(fs_hi)}

    def test_trusted_autocatpath_barrier_stands_over_an_untrusted_neb(
        self, store: Any
    ) -> None:
        """No trusted NEB edge → the trusted non-neb barrier already on
        the candidate stands; the untrusted edge is stored per-edge but
        never overwrites it."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        store.stamp_ref_meta(sid, {"barrier": 0.3, "barrier_trusted": True})
        self._neb_run(
            store,
            sid,
            barrier_fwd_ev=0.1,
            trusted=False,
            trust=[{"check": "neb_convergence", "verdict": "fail"}],
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.3
        assert meta["barrier_trusted"] is True
        assert meta.get("barrier_source") != "struct_neb"
        assert len(meta["neb_edges"]) == 1

    def test_trusted_neb_beats_the_autocatpath_barrier(self, store: Any) -> None:
        """A trusted current-engine NEB edge is the frontier barrier —
        the trusted autocatpath value is only the fallback."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        store.stamp_ref_meta(sid, {"barrier": 0.3, "barrier_trusted": True})
        run_id, _ = self._neb_run(store, sid, barrier_fwd_ev=0.9)
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.9
        assert meta["barrier_trusted"] is True
        assert meta["barrier_source"] == "struct_neb"
        assert meta["neb_run_id"] == run_id

    # ── cross-lane precedence (neb-s5 review): trust first, then source ──

    @staticmethod
    def _autocatpath_job(store: Any, sid: int, meta: dict[str, Any]) -> int:
        return store.insert_ref(
            kind="job",
            slug=None,
            title="autocatpath_explore",
            meta={"job_type": "autocatpath_explore", **meta},
            parent_id=sid,
        ).id

    _pw_seq = 0

    @staticmethod
    def _pathway_ref(store: Any, sid: int, *, trusted: bool) -> int:
        """A pathway-ish ref whose meta drives ``_pathway_quality`` —
        warnings make the harvested barrier untrusted. The trusted shape
        must be a real ``pathway`` ref: the gr543165 credit anchor needs
        ≥2 independent seeds whose gate rows passed, and a job-kind stub
        can never anchor credit (``anchor:none`` auto-untrusts)."""
        if not trusted:
            return store.insert_ref(
                kind="job",
                slug=None,
                title="pw",
                meta={
                    "warnings": ["NO->N+O seed=0 NEB not converged"],
                    "low_confidence": False,
                },
                parent_id=sid,
            ).id
        from precis.structure.neb import neb_engine_token

        TestStructNebHarvest._pw_seq += 1
        return store.insert_ref(
            kind="pathway",
            slug=f"pw-trusted-{TestStructNebHarvest._pw_seq}",
            title="pw",
            meta={
                "warnings": [],
                "low_confidence": False,
                "autocatpath_version": neb_engine_token(),
                "candidate_ref": sid,
                "results": {
                    "seeds": [0, 1],
                    "route_steps": ["R->A"],
                    "trust": [
                        {
                            "id": f"R->A#s{s}#neb_convergence",
                            "check": "neb_convergence",
                            "verdict": "pass",
                            "severity": "fatal",
                            "seed": s,
                            "step": "R->A",
                            "evidence": {},
                        }
                        for s in (0, 1)
                    ],
                },
            },
            parent_id=sid,
        ).id

    def test_autocatpath_lane_writes_its_own_provenance(self, store: Any) -> None:
        """Every barrier the autocatpath lane lands names
        ``barrier_source='autocatpath'`` and clears the struct_neb
        provenance ids — the three keys always describe the same value."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = self._pathway_ref(store, sid, trusted=True)
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.4
        assert meta["barrier_trusted"] is True
        assert meta["barrier_source"] == "autocatpath"
        assert meta["neb_run_id"] is None
        assert meta["neb_edge_fs_ref_id"] is None

    def test_untrusted_autocatpath_never_overwrites_a_trusted_neb(
        self, store: Any
    ) -> None:
        """Review scenario (a): a trusted NEB edge landed first — an
        untrusted autocatpath barrier stashes under
        ``barrier_untrusted_value`` and neither the value nor its
        verdict displaces the trusted one."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        run_id, _ = self._neb_run(store, sid, barrier_fwd_ev=0.9)
        compute_mod.harvest_measures(store, qid)
        pw = self._pathway_ref(store, sid, trusted=False)
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.2}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.9
        assert meta["barrier_trusted"] is True
        assert meta["barrier_source"] == "struct_neb"
        assert meta["neb_run_id"] == run_id
        assert meta["barrier_untrusted_value"] == 0.2

    def test_stashed_job_stamps_no_surface_context(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._neb_run(store, sid, barrier_fwd_ev=0.6)
        compute_mod.harvest_measures(store, qid)
        pw = self._pathway_ref(store, sid, trusted=False)
        self._autocatpath_job(
            store,
            sid,
            {
                "result": {"barrier": 0.2, **_SURFACE_CTX},
                "pathway_ref": pw,
            },
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        for k in _SURFACE_CTX:
            assert meta.get(k) is None, k

    def test_stashed_job_stamps_no_derived_keys(self, store: Any) -> None:
        """Must-fix 1: the whole losing job stashes — an untrusted
        job's span/electro/selectivity keys may not land over the kept
        trusted barrier; each barrier-gated measure survives under its
        ``_untrusted_value`` suffix for the provisional read, and its
        per-run flags never reannotate the kept value."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._neb_run(store, sid, barrier_fwd_ev=0.6)
        compute_mod.harvest_measures(store, qid)
        pw = self._pathway_ref(store, sid, trusted=False)
        self._autocatpath_job(
            store,
            sid,
            {
                "result": {
                    "barrier": 0.2,
                    "span": 0.3,
                    "U_L": -0.2,
                    "U_opt": -0.4,
                    "span_at_Uopt": 0.5,
                    "adsorption_barrier": 0.7,
                    "selectivity_margin": 1.1,
                    "side_worst": "NH2",
                    # kinetics solved on the losing pathway — stashed too
                    # (neb-s7): the solve is only as trustworthy as the
                    # pathway it ran on
                    "tof": 12.5,
                    "log_tof": 1.1,
                    "kinetics_trusted": True,
                    "kinetics_note": "clean solve",
                    "drc_top": "R->A",
                    "drc_note": "Rate control: chain estimate.",
                },
                "pathway_ref": pw,
            },
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.6
        assert meta["barrier_trusted"] is True
        assert meta["barrier_source"] == "struct_neb"
        # every gated measure stashes, none stamps over the kept value
        assert meta["barrier_untrusted_value"] == 0.2
        assert meta["span_untrusted_value"] == 0.3
        assert meta["U_L_untrusted_value"] == -0.2
        assert meta["U_L_abs_untrusted_value"] == 0.2
        assert meta["U_opt_untrusted_value"] == -0.4
        assert meta["span_at_Uopt_untrusted_value"] == 0.5
        assert meta["adsorption_barrier_untrusted_value"] == 0.7
        assert meta["selectivity_margin_untrusted_value"] == 1.1
        assert meta["tof_untrusted_value"] == 12.5
        assert meta["log_tof_untrusted_value"] == 1.1
        assert meta["kinetics_trusted_untrusted_value"] is True
        assert meta["kinetics_note_untrusted_value"] == "clean solve"
        assert meta["drc_top_untrusted_value"] == "R->A"
        assert meta["drc_note_untrusted_value"] == "Rate control: chain estimate."
        for k in (
            "span",
            "U_L",
            "U_L_abs",
            "U_opt",
            "span_at_Uopt",
            "adsorption_barrier",
            "selectivity_margin",
            "side_worst",
            "tof",
            "log_tof",
            "kinetics_trusted",
            "kinetics_note",
            "drc_top",
            "drc_note",
            "barrier_absurd",
            "barrier_seed_blocker",
        ):
            assert meta.get(k) is None, k
        # a stashed losing job earns no ladder rung (neb-s7)
        assert meta.get("tier") is None
        # the kept edge's own bookkeeping re-stamps from its pick
        assert meta["warnings"] == []
        assert meta["barrier_independent_seeds"] == 2
        # the frontier ranking ignores every stashed value — the
        # provisional display still recovers them from flags
        cand = _candidate_from_structure(store, store.fetch_refs_by_ids({sid})[sid])
        assert cand.measures.get("barrier") == 0.6
        assert not any(
            k.endswith("_untrusted_value") or k in ("span", "tof", "U_L")
            for k in cand.measures
        )
        assert cand.flags.get("barrier_untrusted_value") == 0.2

    def test_stale_engine_run_demotes_with_named_blocker(self, store: Any) -> None:
        """gr518351: a trusted edge minted on an old engine demotes at
        harvest with the named ``engine:stale`` blocker — never a silent
        untrusted."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._neb_run(store, sid, barrier_fwd_ev=0.9, engine="0.0.0-old")
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "engine:stale"
        assert "engine:stale" in (meta["barrier_blocked_by"] or [])
        assert any("engine:stale" in w for w in meta["warnings"])

    def test_stale_engine_outranks_a_seed_shortfall(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._neb_run(
            store,
            sid,
            barrier_fwd_ev=0.9,
            engine="0.0.0-old",
            trust=list(self._POOL_TRUST),
            multistart=self._ms_starts({0: 0.9}, {}),
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        (edge,) = meta["neb_edges"].values()
        assert edge["trusted"] is False
        assert edge["barrier_independent_seeds"] == 1
        assert edge["barrier_seed_blocker"] == "engine:stale"
        assert meta["barrier_seed_blocker"] == "engine:stale"

    def test_missing_engine_stamp_demotes_engine_unknown(self, store: Any) -> None:
        """neb-s7: a pre-stamp trusted edge carries no engine at all —
        the re-selection names ``engine:unknown``, never demotes
        silently."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        fs_id = int(
            store.insert_ref(kind="structure", slug="neb-fs-nostamp", title="fs").id
        )
        run_id = store.struct_neb_record_run(
            is_ref_id=sid,
            fs_ref_id=fs_id,
            fidelity="ml",
            model="mace",
            params=None,
            cache_key="ck-nostamp",
            job_ref_id=None,
            engine=None,
        )
        ts_id = int(
            store.insert_ref(kind="structure", slug="neb-ts-nostamp", title="ts").id
        )
        store.struct_neb_update_run(
            run_id,
            status="succeeded",
            barrier_fwd_ev=0.9,
            ts_ref_id=ts_id,
            trust=[
                {"check": "saddle", "verdict": "pass"},
                {"check": "frequency", "verdict": "pass"},
            ],
            trusted=True,
            multistart=self._ms_starts({0: 0.9, 1: 0.91}, {}),
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert "engine:unknown" in (meta["barrier_blocked_by"] or [])
        assert any("engine:unknown" in w for w in meta["warnings"])

    def test_stale_edge_enqueues_a_rerun_on_the_current_engine(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """gr518351: the harvest re-queues a stale edge itself — the mint
        is the handler's (stubbed here); under test is the edge filter
        (old token + trusted-or-``engine:stale`` blocker), the logbook
        note, and the no-rerun rule for a genuinely-failed edge."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        run_id, _ = self._neb_run(store, sid, barrier_fwd_ev=0.9, engine="0.0.0-old")
        calls: list[int] = []

        def _fake_enqueue(self: Any, *, run: Any, quest_ref_id: Any) -> str:
            calls.append(run["id"])
            return "queued x"

        monkeypatch.setattr(StructureHandler, "enqueue_stale_neb_rerun", _fake_enqueue)
        compute_mod.harvest_measures(store, qid, hub=Hub(store=store))
        assert calls == [run_id]
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        assert any("re-queued on the current engine" in b.text for b in logs)
        # a genuinely-failed stale edge does not re-run — the engine is
        # new, the measurement verdict is not in question. The stale
        # trusted edge IS re-offered every pass (the mint's own probes
        # dedupe a queued rerun), the failed one never is.
        run2_id, _ = self._neb_run(
            store,
            sid,
            barrier_fwd_ev=0.5,
            engine="0.0.0-old",
            trusted=False,
            trust=[{"check": "neb_convergence", "verdict": "fail"}],
        )
        compute_mod.harvest_measures(store, qid, hub=Hub(store=store))
        assert run2_id not in calls

    def test_stale_edge_rerun_is_at_most_once_per_engine(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """gr518351 MUST-1: once a rerun attempt settles the edge carries
        ``rerun_attempted_engine=<token>`` and later passes skip it
        before the mint is even probed — a failed rerun used to re-mint
        every daily pass and burn the whole quest NEB cap. Bumping the
        engine token re-keys the edge: exactly one more attempt, then
        the same at-most-once rule on the new stamp."""
        from precis.structure.neb import neb_engine_token

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        run_id, _ = self._neb_run(store, sid, barrier_fwd_ev=0.9, engine="0.0.0-old")
        calls: list[int] = []

        def _fake_enqueue(self: Any, *, run: Any, quest_ref_id: Any) -> str:
            calls.append(run["id"])
            return "queued x"

        monkeypatch.setattr(StructureHandler, "enqueue_stale_neb_rerun", _fake_enqueue)
        hub = Hub(store=store)
        compute_mod.harvest_measures(store, qid, hub=hub)
        assert calls == [run_id]
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        edge = next(iter(meta["neb_edges"].values()))
        assert edge["rerun_attempted_engine"] == neb_engine_token()
        # second pass on the same token: the stamp skips the edge
        compute_mod.harvest_measures(store, qid, hub=hub)
        assert calls == [run_id]
        # engine bump: one more attempt, restamped on the new token —
        # then at-most-once again
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "9.9.9")
        compute_mod.harvest_measures(store, qid, hub=hub)
        assert calls == [run_id, run_id]
        compute_mod.harvest_measures(store, qid, hub=hub)
        assert calls == [run_id, run_id]
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        edge = next(iter(meta["neb_edges"].values()))
        assert edge["rerun_attempted_engine"] == "9.9.9"

    def test_unknown_engine_edge_requeues_once(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """gr518351 ruling 8: a pre-stamp edge (``engine`` NULL →
        ``engine:unknown``) re-queues ONCE under the same at-most-once
        rule — it does not stay untrusted forever with no path out."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        fs_id = int(store.insert_ref(kind="structure", slug="neb-fs-un", title="fs").id)
        run_id = store.struct_neb_record_run(
            is_ref_id=sid,
            fs_ref_id=fs_id,
            fidelity="ml",
            model="mace",
            params=None,
            cache_key="ck-un",
            job_ref_id=None,
            engine=None,
        )
        ts_id = int(store.insert_ref(kind="structure", slug="neb-ts-un", title="ts").id)
        store.struct_neb_update_run(
            run_id,
            status="succeeded",
            barrier_fwd_ev=0.9,
            ts_ref_id=ts_id,
            trust=[
                {"check": "saddle", "verdict": "pass"},
                {"check": "frequency", "verdict": "pass"},
            ],
            trusted=True,
            multistart=self._ms_starts({0: 0.9, 1: 0.91}, {}),
        )
        calls: list[int] = []

        def _fake_enqueue(self: Any, *, run: Any, quest_ref_id: Any) -> str:
            calls.append(run["id"])
            return "queued x"

        monkeypatch.setattr(StructureHandler, "enqueue_stale_neb_rerun", _fake_enqueue)
        hub = Hub(store=store)
        compute_mod.harvest_measures(store, qid, hub=hub)
        assert calls == [run_id]
        compute_mod.harvest_measures(store, qid, hub=hub)
        assert calls == [run_id]
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        assert any("an unstamped engine" in b.text for b in logs)

    def test_transient_rerun_refusal_keeps_the_one_attempt(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """gr518351 ruling (fix r2): a ``not queued:`` refusal minted
        nothing, so it must not consume the edge's one attempt — no
        ``rerun_attempted_engine`` stamp — and a later pass with capacity
        still gets exactly one attempt (which does stamp)."""
        from precis.structure.neb import neb_engine_token

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        run_id, _ = self._neb_run(store, sid, barrier_fwd_ev=0.9, engine="0.0.0-old")
        calls: list[int] = []
        lane_open = {"ok": False}

        def _fake_enqueue(self: Any, *, run: Any, quest_ref_id: Any) -> str:
            calls.append(run["id"])
            if lane_open["ok"]:
                return "queued struct_neb jo1 run 1"
            return (
                "not queued: IS endpoint fs has no converged mace ml run "
                "on its current version"
            )

        def _edge() -> dict[str, Any]:
            meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
            return next(iter(meta["neb_edges"].values()))

        monkeypatch.setattr(StructureHandler, "enqueue_stale_neb_rerun", _fake_enqueue)
        hub = Hub(store=store)
        # transient refusal: offered, refused, still unstamped
        compute_mod.harvest_measures(store, qid, hub=hub)
        assert calls == [run_id]
        assert "rerun_attempted_engine" not in _edge()
        # capacity arrives: the edge's one attempt happens — and stamps
        lane_open["ok"] = True
        compute_mod.harvest_measures(store, qid, hub=hub)
        assert calls == [run_id, run_id]
        assert _edge()["rerun_attempted_engine"] == neb_engine_token()
        compute_mod.harvest_measures(store, qid, hub=hub)
        assert calls == [run_id, run_id]

    def test_rerun_refusal_that_is_not_the_cap_does_not_stop_the_lane(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """Only a real cap refusal (``cap reached``) stops the edge loop —
        a refusal whose text merely contains ``capable``/``capacity``
        (a node-refusal shape) must not break before later eligible edges
        are offered."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        r1, _ = self._neb_run(store, sid, barrier_fwd_ev=0.9, engine="0.0.0-old")
        r2, _ = self._neb_run(store, sid, barrier_fwd_ev=0.8, engine="0.0.0-old")
        calls: list[int] = []

        def _fake_enqueue(self: Any, *, run: Any, quest_ref_id: Any) -> str:
            calls.append(run["id"])
            return "not queued: no capable compute node has capacity now"

        monkeypatch.setattr(StructureHandler, "enqueue_stale_neb_rerun", _fake_enqueue)
        compute_mod.harvest_measures(store, qid, hub=Hub(store=store))
        assert sorted(calls) == sorted([r1, r2])
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert all(
            "rerun_attempted_engine" not in e for e in meta["neb_edges"].values()
        )

    def test_untrusted_autocatpath_overwrites_without_neb_evidence(
        self, store: Any
    ) -> None:
        """Note D: trust-first precedence is neb-evidence-gated — a
        quest with no NEB lane keeps the old newest-wins behaviour: an
        untrusted result replaces the stored trusted one outright."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw_t = self._pathway_ref(store, sid, trusted=True)
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw_t}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.4
        assert meta["barrier_trusted"] is True
        pw_u = self._pathway_ref(store, sid, trusted=False)
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.15}, "pathway_ref": pw_u}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.15
        assert meta["barrier_trusted"] is False
        assert meta["barrier_source"] == "autocatpath"

    def test_untrusted_neb_never_overwrites_trusted_autocatpath(
        self, store: Any
    ) -> None:
        """Review scenario (b): trusted autocatpath on the candidate —
        a later untrusted NEB edge lands on the per-edge table but the
        candidate-level stamp stays the trusted autocatpath value,
        named ``autocatpath`` with no neb provenance."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = self._pathway_ref(store, sid, trusted=True)
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        self._neb_run(
            store,
            sid,
            barrier_fwd_ev=0.1,
            trusted=False,
            trust=[{"check": "neb_convergence", "verdict": "fail"}],
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.4
        assert meta["barrier_trusted"] is True
        assert meta["barrier_source"] == "autocatpath"
        assert meta["neb_run_id"] is None
        assert len(meta["neb_edges"]) == 1
        # …and a SECOND untrusted edge still can't sneak past it —
        # provenance is what the selection guard reads.
        self._neb_run(
            store,
            sid,
            barrier_fwd_ev=0.05,
            trusted=False,
            trust=[{"check": "neb_convergence", "verdict": "fail"}],
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.4
        assert meta["barrier_trusted"] is True
        assert meta["barrier_source"] == "autocatpath"

    def test_trusted_legacy_barrier_without_source_still_stands(
        self, store: Any
    ) -> None:
        """Stale barrier_source: a candidate stamped trusted before the
        provenance key existed is still a trusted barrier — on a quest
        with neb evidence (the gate for trust-first precedence), an
        untrusted autocatpath landing stashes, never displaces it."""
        from precis.structure.neb import neb_engine_token

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.3,
                "barrier_trusted": True,
                "neb_edges": {
                    "1": {
                        "fs_ref_id": 1,
                        "neb_run_id": 1,
                        "engine": neb_engine_token(),
                        "barrier": 0.3,
                        "trusted": True,
                        "barrier_independent_seeds": 2,
                    }
                },
            },
        )
        pw = self._pathway_ref(store, sid, trusted=False)
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.15}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.3
        assert meta["barrier_trusted"] is True
        assert meta["barrier_untrusted_value"] == 0.15

    _POOL_TRUST = [
        {"check": "neb_convergence", "verdict": "pass"},
        {"check": "collapsed_band", "verdict": "pass"},
        {"check": "saddle_verified", "verdict": "pass"},
        {"check": "detachment", "verdict": "pass"},
        {"check": "frequency", "verdict": "pass"},
        {"check": "multistart", "verdict": "marginal"},
    ]

    def _one_seed_run(
        self, store: Any, sid: int, fs_id: int, seed: float, **kw: Any
    ) -> int:
        """A stored-untrusted run whose own k-start priced ONE valid
        seed — the shape a ``path_seeds=2`` job writes when one start
        fails (init_seed kwarg picks which of the two starts is valid;
        multistart ``marginal``, ``trusted=False``), ready for the
        union to rescue or not."""
        init_seed = int(kw.pop("init_seed", 0))
        valid = {init_seed: seed}
        invalid = {1 - init_seed: seed + 0.5}
        run_id, _ = self._neb_run(
            store,
            sid,
            barrier_fwd_ev=seed,
            fs_ref_id=fs_id,
            trusted=False,
            trust=list(self._POOL_TRUST),
            multistart=self._ms_starts(valid, invalid),
            **kw,
        )
        return run_id

    def test_union_two_one_seed_runs_agreeing_harvests_trusted(
        self, store: Any
    ) -> None:
        """Union ruling: two current-engine runs of one edge, each
        holding a DIFFERENT valid init_seed, agreeing within 0.05 eV —
        pooled, the union reaches ≥ 2 independent seeds and trusts."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        fs_id = int(store.insert_ref(kind="structure", slug="neb-fs-u", title="fs").id)
        self._one_seed_run(store, sid, fs_id, 0.90, init_seed=0)
        self._one_seed_run(store, sid, fs_id, 0.92, init_seed=1)
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        edge = meta["neb_edges"][str(fs_id)]
        assert edge["trusted"] is True
        assert meta["barrier_trusted"] is True
        assert meta["barrier_independent_seeds"] == 2
        assert meta["barrier_seed_blocker"] is None

    def test_union_repeated_init_seed_counts_once(self, store: Any) -> None:
        """init_seed dedupe: two runs whose only valid start is the SAME
        seed 0 (the deterministic IDPP init — identical paths, not
        independent seeds) pool to a union of one → untrusted."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        fs_id = int(store.insert_ref(kind="structure", slug="neb-fs-dd", title="fs").id)
        self._one_seed_run(store, sid, fs_id, 0.90, init_seed=0)
        self._one_seed_run(store, sid, fs_id, 0.91, init_seed=0)
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "seeds:1-independent"
        assert meta["barrier_independent_seeds"] == 1

    def test_union_disagreeing_seeds_stay_untrusted(self, store: Any) -> None:
        """Same union, seeds > 0.05 eV apart: the pooled endpoints
        disagree — untrusted, blocker endpoint:union-disagree."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        fs_id = int(store.insert_ref(kind="structure", slug="neb-fs-d", title="fs").id)
        self._one_seed_run(store, sid, fs_id, 0.90, init_seed=0)
        self._one_seed_run(store, sid, fs_id, 1.40, init_seed=1)
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "endpoint:union-disagree"
        assert meta["barrier_independent_seeds"] == 2

    def test_old_engine_run_never_pools_with_current(self, store: Any) -> None:
        """A stale-engine sibling contributes no seed: one current 1-seed
        run + one old-engine run = a union of one → untrusted."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        fs_id = int(store.insert_ref(kind="structure", slug="neb-fs-o", title="fs").id)
        self._one_seed_run(store, sid, fs_id, 0.90, engine="old-token", init_seed=1)
        self._one_seed_run(store, sid, fs_id, 0.91, init_seed=0)
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "seeds:1-independent"

    def test_missing_multistart_is_seeds_unknown(self, store: Any) -> None:
        """No multistart record on the harvested run at all — unknown
        seed set, never trusted even with a poolable sibling."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        fs_id = int(store.insert_ref(kind="structure", slug="neb-fs-x", title="fs").id)
        self._one_seed_run(store, sid, fs_id, 0.90, init_seed=1)
        self._neb_run(
            store,
            sid,
            barrier_fwd_ev=0.91,
            fs_ref_id=fs_id,
            trusted=False,
            trust=list(self._POOL_TRUST),
            multistart=None,
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "seeds:unknown"
        assert any("seeds:unknown" in w for w in meta["warnings"])

    def test_trusted_run_with_no_recorded_starts_demotes_at_harvest(
        self, store: Any
    ) -> None:
        """An empty start set is a known zero-seed shortfall."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        run_id, _ = self._neb_run(
            store,
            sid,
            barrier_fwd_ev=0.7,
            trust=[{**record, "verdict": "pass"} for record in self._POOL_TRUST],
            multistart={"n_valid": 2, "n_at_min": 2},
        )
        compute_mod.harvest_measures(store, qid)
        assert store.struct_neb_get(run_id)["trusted"] is True
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        (edge,) = meta["neb_edges"].values()
        assert edge["trusted"] is False
        assert edge["barrier_independent_seeds"] == 0
        assert edge["barrier_seed_blocker"] == "seeds:0-independent"
        assert edge["barrier_assurance"] == "FAIL"
        assert meta["barrier_trusted"] is False
        assert meta["barrier_seed_blocker"] == "seeds:0-independent"
        assert "seeds:0-independent" in (meta["barrier_blocked_by"] or [])
        assert meta["barrier_assurance"] == "FAIL"
        neb_log = next(
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log" and "struct_neb result" in b.text
        )
        assert "0.7 eV (untrusted)" in neb_log.text

    def test_tightened_magnitude_bound_disqualifies_stored_edges(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        fs_hi = int(store.insert_ref(kind="structure", slug="neb-fs-hi", title="fs").id)
        low_id, _ = self._neb_run(store, sid, barrier_fwd_ev=0.5)
        high_id, _ = self._neb_run(store, sid, barrier_fwd_ev=0.9, fs_ref_id=fs_hi)
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["neb_run_id"] == high_id

        from precis import settings

        original_resolve = settings.resolve

        def resolve(key: str, **kwargs: Any) -> tuple[Any, str]:
            if key == "trust.gate.absurd_barrier_ev":
                return 0.7, "db"
            return original_resolve(key, **kwargs)

        monkeypatch.setattr(settings, "resolve", resolve)
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["neb_run_id"] == low_id
        assert meta["barrier_trusted"] is True

        replacement_id, _ = self._neb_run(
            store,
            sid,
            barrier_fwd_ev=0.6,
            fs_ref_id=fs_hi,
            trusted=False,
            trust=[{"check": "neb_convergence", "verdict": "fail"}],
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["neb_run_id"] == low_id
        assert meta["neb_edges"][str(fs_hi)]["neb_run_id"] == replacement_id
        assert meta["neb_edges"][str(fs_hi)]["trusted"] is False

    def test_dead_job_zombie_does_not_wedge_the_watermark(self, store: Any) -> None:
        """A run whose job died without the write-back reads ``running``
        forever — its row status lies (gr512126 slice-4 review): liveness
        follows the JOB's status, so the zombie is terminal for the
        watermark and every later sibling still harvests. The harvest
        also reaps the row so ``view='neb'`` stops listing it."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        dead_id, _ = self._neb_run(store, sid, status="running", dead_job=True)
        done_ids = [
            self._neb_run(store, sid, barrier_fwd_ev=0.5 + i / 100)[0] for i in range(4)
        ]
        step = compute_mod.harvest_measures(store, qid)
        assert step.results_harvested == 4
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["quest_neb_harvested_upto"] == done_ids[-1]
        assert store.struct_neb_get(dead_id)["status"] == "failed"
        # ...and the same zombie never wedges a re-read either.
        assert compute_mod.harvest_measures(store, qid).results_harvested == 0

    def test_succeeded_unpriced_run_advances_without_a_measure(
        self, store: Any
    ) -> None:
        """A collapsed band stores NULL barriers — the row is terminal, the
        bookmark still advances (re-reading it every tick would pin the
        lane), but no measure is lifted."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        run_id, _ = self._neb_run(store, sid, barrier_fwd_ev=None)
        step = compute_mod.harvest_measures(store, qid)
        assert step.results_harvested == 0
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "barrier" not in meta
        assert meta["quest_neb_harvested_upto"] == run_id

    def test_stamp_harvest_merges_edges_per_key(self, store: Any) -> None:
        """``struct_neb_stamp_harvest`` is a jsonb key-level merge, never
        a whole-object replace: two writes carrying disjoint edge keys
        BOTH survive, and the watermark + selection keys ride the same
        UPDATE (a replace would leave only the second edge)."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        store.struct_neb_stamp_harvest(
            sid,
            {"11": {"barrier": 0.5, "trusted": True}},
            harvested_upto=3,
            extra={"barrier": 0.5},
        )
        store.struct_neb_stamp_harvest(
            sid,
            {"22": {"barrier": 0.7, "trusted": False}},
            harvested_upto=7,
        )
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert set(meta["neb_edges"]) == {"11", "22"}
        assert meta["quest_neb_harvested_upto"] == 7
        assert meta["barrier"] == 0.5

    def test_two_harvests_on_different_edges_both_survive(self, store: Any) -> None:
        """The concurrency scenario at the harvest level: two passes each
        land a different edge — the per-key merge keeps both on
        ``meta.neb_edges`` (a whole-object write of the second pass's
        stale snapshot would have wiped the first edge)."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        fs_x = int(store.insert_ref(kind="structure", slug="neb-fs-mx", title="fs").id)
        fs_y = int(store.insert_ref(kind="structure", slug="neb-fs-my", title="fs").id)
        self._neb_run(store, sid, barrier_fwd_ev=0.8, fs_ref_id=fs_x)
        compute_mod.harvest_measures(store, qid)
        second_id, _ = self._neb_run(store, sid, barrier_fwd_ev=0.6, fs_ref_id=fs_y)
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert set(meta["neb_edges"]) == {str(fs_x), str(fs_y)}
        assert meta["quest_neb_harvested_upto"] == second_id

    def test_engine_bump_demotes_the_stamp_without_a_new_run(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Strict-engine ruling at read time (neb-s5): after the engine
        token moves, the stored trusted stamp demotes on the NEXT pass
        with no fresh run — the trusted-edge filter keys on the current
        token, so old-engine edges are candidates no longer."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._neb_run(store, sid, barrier_fwd_ev=0.8)
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.8
        assert meta["barrier_trusted"] is True
        monkeypatch.setattr(
            "precis.structure.neb.neb_engine_token", lambda: "engine-v-next"
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier"] == 0.8  # newest value still shows, flagged
        assert meta["barrier_source"] == "struct_neb"
        # …and the demotion is named — the pick's own warnings predate
        # the bump, so a stale-only demotion must say engine:stale
        # itself (neb-s6 note B).
        assert any("engine:stale" in str(w) for w in meta["warnings"])

    def test_absurd_flag_clears_when_the_pick_changes(self, store: Any) -> None:
        """Must-fix 3: the fail flags are recomputed per pick — a
        candidate showing an absurd untrusted edge drops
        ``barrier_absurd`` when a sane trusted edge takes over."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._neb_run(
            store,
            sid,
            barrier_fwd_ev=12.0,
            trusted=False,
            trust=[{"check": "neb_convergence", "verdict": "fail"}],
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 12.0
        assert meta["barrier_absurd"] is True
        assert meta["barrier_trusted"] is False
        self._neb_run(store, sid, barrier_fwd_ev=0.5)  # trusted, new edge
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.5
        assert meta["barrier_trusted"] is True
        assert meta.get("barrier_absurd") is None
        assert meta.get("barrier_unrelaxed_geometry") is None

    def test_twin_disagreement_survives_reselection(self, store: Any) -> None:
        """Must-fix 2: the twin guard's untrust is sticky — re-selection
        on every later pass must not re-trust a ruled-out pair (it
        flapped trusted→untrusted→trusted every tick before)."""
        spec_a = {
            "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
            "ops": [{"op": "add_atom", "element": "Fe", "frac": [0.0, 0.0, 0.5]}],
        }
        spec_b = {
            "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
            "ops": [{"op": "add_atom", "element": "Fe", "frac": [0.0, 0.0, 0.62]}],
        }
        qid = _mk_quest(store, "A striving")
        sid_a = compute_mod.ensure_candidate(
            store, qid, {"name": "a", "structure": spec_a}
        )
        sid_b = compute_mod.ensure_candidate(
            store, qid, {"name": "b", "structure": spec_b}
        )
        assert sid_a is not None and sid_b is not None and sid_a != sid_b
        store.stamp_ref_meta(sid_a, {"geom_hash_c": "twin-hash"})
        store.stamp_ref_meta(sid_b, {"geom_hash_c": "twin-hash"})
        self._neb_run(store, sid_a, barrier_fwd_ev=0.5)
        self._neb_run(store, sid_b, barrier_fwd_ev=1.5)
        for _ in range(3):  # landing pass, then two re-selection passes
            compute_mod.harvest_measures(store, qid)
            meta_a = store.fetch_refs_by_ids({sid_a})[sid_a].meta or {}
            meta_b = store.fetch_refs_by_ids({sid_b})[sid_b].meta or {}
            assert meta_a["barrier"] == 0.5
            assert meta_b["barrier"] == 1.5
            assert meta_a["barrier_trusted"] is False
            assert meta_b["barrier_trusted"] is False
            assert meta_a["barrier_twin_disagreement"]
            assert meta_b["barrier_twin_disagreement"]

    def test_reset_keeps_neb_edges_and_restamps(self, store: Any) -> None:
        """neb-s6 ruling: ``reset_compute`` clears every DERIVED stamp —
        the barrier, provenance ids, untrusted stashes, flags — but KEEPS
        ``meta.neb_edges`` (harvested evidence, expensive to redo), and
        the next pass re-derives the candidate stamp off it."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        run_id, _ = self._neb_run(store, sid, barrier_fwd_ev=0.6)
        compute_mod.harvest_measures(store, qid)
        pw = self._pathway_ref(store, sid, trusted=False)
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.2}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_untrusted_value"] == 0.2

        compute_mod.reset_compute(store, qid, keep_dossier=True)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        for k in (
            "barrier",
            "barrier_trusted",
            "barrier_source",
            "neb_run_id",
            "neb_edge_fs_ref_id",
            "barrier_untrusted_value",
            "barrier_independent_seeds",
            "warnings",
        ):
            assert meta.get(k) is None, k
        assert meta["neb_edges"]  # the harvested evidence stays

        compute_mod.harvest_measures(store, qid)  # re-derives off the edges
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.6
        assert meta["barrier_trusted"] is True
        assert meta["barrier_source"] == "struct_neb"
        assert meta["neb_run_id"] == run_id

    def test_neb_provenance_ids_never_rank_as_measures(self, store: Any) -> None:
        """``neb_edge_fs_ref_id`` and ``barrier_independent_seeds`` are
        numeric bookkeeping — ``_META_NON_MEASURE`` keeps them out of
        the frontier's measure vector (the same reason ``bare_twin_ref``
        is listed there)."""
        qid = _mk_quest(store, "A striving")
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        sid = self._candidate(store, qid)
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=5,
            max_disp=0.0,
            energy=-10.0,
        )
        self._neb_run(store, sid, barrier_fwd_ev=0.8)
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["neb_edge_fs_ref_id"] is not None
        fr = quest_frontier(store, qid)
        for c in fr.frontier:
            assert "neb_edge_fs_ref_id" not in c.measures
            assert "barrier_independent_seeds" not in c.measures


# ── structured per-step trust records (catpath trust_schema == 1,          ──
# ── docs/backlog/per-step-trust-records.md upstream) — _pathway_quality's  ──
# ── version-gated v1 path, separating barrier trust from selectivity       ──
# ── trust so an off-route competitor's flag never poisons the barrier      ──
# ── verdict (the qu164903 collapse: 192/192 candidates untrusted from ONE  ──
# ── flagged off-route edge).                                               ──


def _trust_rec(**kw: Any) -> dict[str, Any]:
    """A per-step trust record shaped like catpath's contract (docs/handoff/
    precis-trust-consumer.md, pinned against catpath's own
    tests/test_trust_records.py) — only the fields ``_pathway_quality_v1``
    reads, not the full ``autocatpath.trust.record()`` computation."""
    rec: dict[str, Any] = {
        "seed": 0,
        "check": "detachment",
        "verdict": "pass",
        "severity": "fatal",
        "evidence": {},
        "attempt": 1,
    }
    rec.update(kw)
    return rec


class TestPathwayQualityTrustRecords:
    def test_offroute_competitor_leaves_barrier_trusted_selectivity_unavailable(
        self,
    ) -> None:
        """The qu164903 acceptance case (catpath
        test_offroute_competitor_blocks_selectivity_not_barrier): a clean
        on-route barrier plus an OFF-route fork competitor's fatal fail —
        selectivity is (legitimately) withheld, blockers named verbatim, but
        the barrier stays trusted so the candidate reaches the Pareto set."""
        blocked_by = [
            {
                "fork": "M",
                "competitor": "S",
                "on_route": False,
                "reasons": ["M->S#s0#detachment"],
            }
        ]
        results = {
            "trust_schema": 1,
            "route_steps": ["R->M", "M->P"],
            "trust_summary": {
                "barrier": {"available": True, "blocked_by": []},
                "selectivity": {"available": False, "blocked_by": blocked_by},
            },
            "trust": [
                _trust_rec(
                    step="R->M",
                    check="neb_convergence",
                    verdict="pass",
                    id="R->M#s0#neb_convergence",
                ),
                _trust_rec(step="M->S", verdict="fail", id="M->S#s0#detachment"),
            ],
            "P_side": None,
            "P_side_blockers": [
                {"fork": "M", "competitor": "S", "reasons": ["M->S#s0#detachment"]}
            ],
        }
        meta = {"results": results, "warnings": [], "low_confidence": False}
        out = compute_mod._pathway_quality(meta)
        assert out["barrier_trusted"] is True
        assert out["barrier_blocked_by"] == []
        assert out["selectivity_trusted"] is False
        assert out["selectivity_blocked_by"] == blocked_by
        assert out["selectivity_blocked_by"][0]["reasons"] == ["M->S#s0#detachment"]
        assert out["barrier_low_confidence"] is False

    def test_onroute_fatal_fail_untrusts_barrier_no_regression(self) -> None:
        results = {
            "trust_schema": 1,
            "route_steps": ["R->M", "M->P"],
            "trust_summary": {
                "barrier": {
                    "available": False,
                    "blocked_by": ["R->M#s0#detachment"],
                },
                "selectivity": {"available": True, "blocked_by": []},
            },
            "trust": [
                _trust_rec(step="R->M", verdict="fail", id="R->M#s0#detachment"),
            ],
        }
        meta = {"results": results}
        out = compute_mod._pathway_quality(meta)
        assert out["barrier_trusted"] is False
        assert out["barrier_blocked_by"] == ["R->M#s0#detachment"]
        assert out["selectivity_trusted"] is True

    def test_trust_schema_absent_falls_back_to_regex_path_unchanged(self) -> None:
        meta = {
            "warnings": [
                "NO->N+O seed=0 NEB not converged",
                "NH3 seed=0 geometry: adsorbate atom 41 detached from slab (3.89 A)",
            ],
            "low_confidence": True,
        }
        out = compute_mod._pathway_quality(meta)
        assert out == {
            "barrier_trusted": False,
            "barrier_neb_failed": 1,
            "barrier_desorbed": 1,
            "barrier_wrong_site": 0,
            "barrier_low_confidence": True,
        }
        assert "selectivity_trusted" not in out
        assert "barrier_trust_note" not in out

    def test_trust_schema_2_delegates_to_the_v1_reader(self) -> None:
        """Schema 2 (engine 0.20.0) is additive over 1 — same record shape,
        new checks (endpoint_identity/agreement, saddle_verified,
        multistart) — so the v1 reader handles it verbatim."""
        results = {
            "trust_schema": 2,
            "route_steps": ["R->M"],
            "trust_summary": {
                "barrier": {
                    "available": False,
                    "blocked_by": ["R->M#s0#saddle_verified"],
                },
                "selectivity": {"available": True, "blocked_by": []},
            },
            "trust": [
                _trust_rec(step="R->M", verdict="fail", id="R->M#s0#saddle_verified"),
            ],
        }
        out = compute_mod._pathway_quality({"results": results})
        assert out["barrier_trusted"] is False
        assert out["barrier_blocked_by"] == ["R->M#s0#saddle_verified"]
        assert "barrier_trust_note" not in out

    def test_trust_schema_newer_than_understood_falls_back_with_note(self) -> None:
        meta = {
            "results": {
                "trust_schema": 3,
                "trust_summary": {"barrier": {"available": True, "blocked_by": []}},
            },
            "warnings": [],
            "low_confidence": False,
        }
        out = compute_mod._pathway_quality(meta)
        # no warnings -> the regex path (which is what ran) says trusted
        assert out["barrier_trusted"] is True
        assert "selectivity_trusted" not in out
        assert "barrier_trust_note" in out
        assert "trust_schema=3" in out["barrier_trust_note"]

    def test_marginal_only_artifact_stays_trusted_with_count(self) -> None:
        """``marginal``/``severity: warn`` never untrust anything — surfaced
        as a count only."""
        results = {
            "trust_schema": 1,
            "route_steps": ["R->M"],
            "trust_summary": {
                "barrier": {"available": True, "blocked_by": []},
                "selectivity": {"available": True, "blocked_by": []},
            },
            "trust": [
                _trust_rec(
                    state="M",
                    step="R->M",
                    check="relax_convergence",
                    verdict="marginal",
                    severity="warn",
                    id="M@R->M#s0#relax_convergence",
                ),
                _trust_rec(
                    step="R->M",
                    check="neb_convergence",
                    verdict="pass",
                    id="R->M#s0#neb_convergence",
                ),
            ],
        }
        meta = {"results": results}
        out = compute_mod._pathway_quality(meta)
        assert out["barrier_trusted"] is True
        assert out["barrier_marginal_count"] == 1


# ── barrier sanity guards (qu164903 dossier-audit residuals, slice B) ──


class TestBarrierAbsurdMagnitudeGuard:
    """Guard 2: a barrier past `_BARRIER_ABSURD_EV` is nonphysical, not just
    large — auto-untrusted with a machine-readable flag + logbook note."""

    def _candidate(self, store: Any, qid: int, name: str = "Pd") -> int:
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": name, "structure": _SPEC}
        )
        assert sid is not None
        return sid

    def _autocatpath_job(self, store: Any, sid: int, meta: dict[str, Any]) -> int:
        return store.insert_ref(
            kind="job",
            slug=None,
            title="autocatpath_explore",
            meta={"job_type": "autocatpath_explore", **meta},
            parent_id=sid,
        ).id

    def test_12ev_barrier_untrusted_and_flagged_absurd(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(store, sid, {"result": {"barrier": 12.0}})
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_absurd"] is True
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        assert any("nonphysical barrier" in b.text for b in logs)
        assert any("auto-untrusted" in b.text for b in logs)

    def test_clean_pathway_but_absurd_magnitude_overrides_trust(
        self, store: Any
    ) -> None:
        """`_pathway_quality` would have said trusted (no warnings) — the
        absurd-magnitude guard must still override True → False."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        target = store.insert_ref(
            kind="job",
            slug=None,
            title="pw",
            meta={"warnings": [], "low_confidence": False},
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 14.0}, "pathway_ref": target}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_absurd"] is True

    def test_normal_barrier_not_flagged_absurd(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(store, sid, {"result": {"barrier": 0.7}})
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "barrier_absurd" not in meta
        # The guard's return value drives the logbook note — a normal barrier
        # must produce NO nonphysical-barrier entry (mutation survivor: the
        # early-exit `return False` flipped to True went unnoticed).
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        assert not any("nonphysical barrier" in b.text for b in logs)

    def test_large_negative_barrier_flagged_absurd(self, store: Any) -> None:
        """The guard checks MAGNITUDE: a -50 eV reading (sign/unit bug
        upstream) is as nonphysical as +50 and must not slip past a signed
        ``<=`` comparison."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(store, sid, {"result": {"barrier": -50.0}})
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_absurd"] is True


class TestBarrierUnrelaxedGeometryGuard:
    """Guard 3: a barrier measured off a candidate whose latest converged
    relax "converged" in 0 steps is a WARNING (not an untrust) — the
    ranking still uses it, but the flag tells a reviewer to check it."""

    def _candidate(self, store: Any, qid: int, name: str = "Pd") -> int:
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": name, "structure": _SPEC}
        )
        assert sid is not None
        return sid

    def _autocatpath_job(self, store: Any, sid: int, meta: dict[str, Any]) -> int:
        return store.insert_ref(
            kind="job",
            slug=None,
            title="autocatpath_explore",
            meta={"job_type": "autocatpath_explore", **meta},
            parent_id=sid,
        ).id

    def test_zero_step_relax_flags_unrelaxed_geometry(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=0,
            max_disp=0.0,
            energy=-10.0,
        )
        self._autocatpath_job(store, sid, {"result": {"barrier": 0.355}})
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_unrelaxed_geometry"] is True
        # this guard only ever WARNS — never touches barrier_trusted itself
        assert "barrier_trusted" not in meta
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        assert any("converged in 0 steps" in b.text for b in logs)

    def test_normal_relax_not_flagged(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=12,
            max_disp=0.0,
            energy=-10.0,
        )
        self._autocatpath_job(store, sid, {"result": {"barrier": 0.5}})
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "barrier_unrelaxed_geometry" not in meta

    def test_no_relax_runs_does_not_flag(self, store: Any) -> None:
        """No runs at all = unknown, not zero-step — must not false-positive
        a legacy candidate that never had a relax recorded."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        self._autocatpath_job(store, sid, {"result": {"barrier": 0.5}})
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "barrier_unrelaxed_geometry" not in meta


class TestBarrierTwinDisagreementGuard:
    """Guard 1: two candidates that are the SAME crystal (matching
    ``geom_hash_c``) whose barriers disagree beyond `_TWIN_BARRIER_TOL_EV`
    at the same ladder tier both get untrusted — qu164903's corner saga
    (0.479 eV vs 4.99 eV for translation twins, narrated as chemistry)."""

    def _candidate(self, store: Any, qid: int, name: str, frac: list[float]) -> int:
        spec = {
            "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
            "ops": [{"op": "add_atom", "element": "Fe", "frac": frac}],
        }
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": name, "structure": spec}
        )
        assert sid is not None
        return sid

    def _autocatpath_job(self, store: Any, sid: int, barrier: float) -> int:
        return store.insert_ref(
            kind="job",
            slug=None,
            title="autocatpath_explore",
            meta={"job_type": "autocatpath_explore", "result": {"barrier": barrier}},
            parent_id=sid,
        ).id

    def test_disagreeing_twins_both_untrusted_with_one_note(self, store: Any) -> None:
        from precis.utils import handle_registry

        qid = _mk_quest(store, "A striving")
        sid_a = self._candidate(store, qid, "a", [0.0, 0.0, 0.5])
        sid_b = self._candidate(store, qid, "b", [0.0, 0.0, 0.62])
        store.stamp_ref_meta(sid_a, {"geom_hash_c": "twin-hash"})
        store.stamp_ref_meta(sid_b, {"geom_hash_c": "twin-hash"})

        self._autocatpath_job(store, sid_a, 0.5)
        compute_mod.harvest_measures(store, qid)  # A lands first — no twin yet
        self._autocatpath_job(store, sid_b, 4.99)
        compute_mod.harvest_measures(store, qid)  # B lands — twin disagreement fires

        meta_a = store.fetch_refs_by_ids({sid_a})[sid_a].meta or {}
        meta_b = store.fetch_refs_by_ids({sid_b})[sid_b].meta or {}
        assert meta_a["barrier_trusted"] is False
        assert meta_b["barrier_trusted"] is False
        handle_a = handle_registry.try_format("structure", sid_a)
        handle_b = handle_registry.try_format("structure", sid_b)
        assert meta_a["barrier_twin_disagreement"] == handle_b
        assert meta_b["barrier_twin_disagreement"] == handle_a

        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        disagree_logs = [
            b for b in logs if "symmetry-identical structures disagree" in b.text
        ]
        assert len(disagree_logs) == 1
        assert handle_a in disagree_logs[0].text
        assert handle_b in disagree_logs[0].text
        assert "0.5" in disagree_logs[0].text
        assert "4.99" in disagree_logs[0].text

    def test_missing_geom_hash_c_on_one_side_skips(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid_a = self._candidate(store, qid, "a", [0.0, 0.0, 0.5])
        sid_b = self._candidate(store, qid, "b", [0.0, 0.0, 0.62])
        store.stamp_ref_meta(sid_a, {"geom_hash_c": "twin-hash"})
        # sid_b deliberately left without geom_hash_c — lazy backfill not run.

        self._autocatpath_job(store, sid_a, 0.5)
        compute_mod.harvest_measures(store, qid)
        self._autocatpath_job(store, sid_b, 4.99)
        compute_mod.harvest_measures(store, qid)

        meta_a = store.fetch_refs_by_ids({sid_a})[sid_a].meta or {}
        meta_b = store.fetch_refs_by_ids({sid_b})[sid_b].meta or {}
        assert "barrier_twin_disagreement" not in meta_a
        assert "barrier_twin_disagreement" not in meta_b
        assert "barrier_trusted" not in meta_a
        assert "barrier_trusted" not in meta_b

    def test_agreeing_twins_not_flagged(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid_a = self._candidate(store, qid, "a", [0.0, 0.0, 0.5])
        sid_b = self._candidate(store, qid, "b", [0.0, 0.0, 0.62])
        store.stamp_ref_meta(sid_a, {"geom_hash_c": "twin-hash"})
        store.stamp_ref_meta(sid_b, {"geom_hash_c": "twin-hash"})

        self._autocatpath_job(store, sid_a, 0.5)
        compute_mod.harvest_measures(store, qid)
        self._autocatpath_job(store, sid_b, 0.52)
        compute_mod.harvest_measures(store, qid)

        meta_a = store.fetch_refs_by_ids({sid_a})[sid_a].meta or {}
        meta_b = store.fetch_refs_by_ids({sid_b})[sid_b].meta or {}
        assert "barrier_twin_disagreement" not in meta_a
        assert "barrier_twin_disagreement" not in meta_b

    def test_second_harvest_is_idempotent_no_duplicate_note(self, store: Any) -> None:
        from precis.utils import handle_registry

        qid = _mk_quest(store, "A striving")
        sid_a = self._candidate(store, qid, "a", [0.0, 0.0, 0.5])
        sid_b = self._candidate(store, qid, "b", [0.0, 0.0, 0.62])
        store.stamp_ref_meta(sid_a, {"geom_hash_c": "twin-hash"})
        store.stamp_ref_meta(sid_b, {"geom_hash_c": "twin-hash"})

        self._autocatpath_job(store, sid_a, 0.5)
        compute_mod.harvest_measures(store, qid)
        self._autocatpath_job(store, sid_b, 4.99)
        compute_mod.harvest_measures(store, qid)  # first disagreement fires here

        # A different, later autocatpath job lands on A again — still
        # disagrees with B's barrier, but against the SAME twin — must not
        # re-file the disagreement note a second time.
        self._autocatpath_job(store, sid_a, 0.55)
        compute_mod.harvest_measures(store, qid)

        handle_b = handle_registry.try_format("structure", sid_b)
        meta_a = store.fetch_refs_by_ids({sid_a})[sid_a].meta or {}
        assert meta_a["barrier_twin_disagreement"] == handle_b

        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        disagree_logs = [
            b for b in logs if "symmetry-identical structures disagree" in b.text
        ]
        assert len(disagree_logs) == 1

    def test_both_twins_fresh_in_one_pass_single_note(self, store: Any) -> None:
        """Both twins land fresh barriers in the SAME harvest call (one of
        them already carrying a prior-pass barrier): the twin processed first
        stamps both sides, and the second twin's guard must see the FRESH
        reverse stamp on the other side — its own ``candidate_meta`` snapshot
        predates that write. One note, not two."""
        from precis.utils import handle_registry

        qid = _mk_quest(store, "A striving")
        sid_a = self._candidate(store, qid, "a", [0.0, 0.0, 0.5])
        sid_b = self._candidate(store, qid, "b", [0.0, 0.0, 0.62])
        store.stamp_ref_meta(sid_a, {"geom_hash_c": "twin-hash"})
        store.stamp_ref_meta(sid_b, {"geom_hash_c": "twin-hash"})

        # B's first barrier lands alone — A has none yet, no twin to check.
        self._autocatpath_job(store, sid_b, 4.99)
        compute_mod.harvest_measures(store, qid)
        # Now BOTH get a fresh job, harvested in ONE pass: A's iteration
        # fires the disagreement (vs B's on-disk 4.99) and stamps both; B's
        # iteration still holds a pre-stamp snapshot of its own meta and a
        # fresh disagreeing barrier — the reverse stamp on A must stop a
        # second note.
        self._autocatpath_job(store, sid_a, 0.5)
        self._autocatpath_job(store, sid_b, 5.1)
        compute_mod.harvest_measures(store, qid)

        handle_a = handle_registry.try_format("structure", sid_a)
        handle_b = handle_registry.try_format("structure", sid_b)
        meta_a = store.fetch_refs_by_ids({sid_a})[sid_a].meta or {}
        meta_b = store.fetch_refs_by_ids({sid_b})[sid_b].meta or {}
        assert meta_a["barrier_trusted"] is False
        assert meta_b["barrier_trusted"] is False
        assert meta_a["barrier_twin_disagreement"] == handle_b
        assert meta_b["barrier_twin_disagreement"] == handle_a

        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        disagree_logs = [
            b for b in logs if "symmetry-identical structures disagree" in b.text
        ]
        assert len(disagree_logs) == 1


class TestTierLadderHarvest:
    """The tier-ladder half of harvest: a completed screening run stamps
    ``tier`` with no barrier at all (catpath omits it — nothing here
    special-cases the absence); a neb→verify supersession preserves the
    outgoing parked barrier as ``barrier_screen`` and tracks
    ``barrier_fidelity``; a landed verify pathway wires ``refines`` back to
    its parked sibling."""

    def _candidate(self, store: Any, qid: int) -> int:
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        return sid

    def _autocatpath_job(self, store: Any, sid: int, meta: dict[str, Any]) -> int:
        return store.insert_ref(
            kind="job",
            slug=None,
            title="autocatpath_explore",
            meta={"job_type": "autocatpath_explore", **meta},
            parent_id=sid,
        ).id

    def _harvest_policy(self, store: Any, config: dict[str, Any]) -> dict[str, Any]:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = store.insert_ref(
            kind="job",
            slug=None,
            title="pw-policy",
            meta={
                "tier": "neb",
                "warnings": [],
                "low_confidence": False,
                "config": config,
                "autocatpath_version": "0.24.0",
                "results": {
                    "network_digest": "d1",
                    "corrections": valid_corrections(),
                },
            },
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.5}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        return store.fetch_refs_by_ids({sid})[sid].meta or {}

    def test_policy_is_stamped_on_every_basis(self, store: Any) -> None:
        meta = self._harvest_policy(store, {"network": "ammonia"})
        policy = meta["network_basis"]["correction_policy"]
        assert policy is not None and policy["gas_enabled"] is True
        assert meta["network_basis_by_key"]
        for basis in meta["network_basis_by_key"].values():
            assert basis["correction_policy"] == policy
        assert not meta.get("correction_policy_issues")

    def test_contradicting_config_stamps_issues_and_names_the_first(
        self, store: Any
    ) -> None:
        meta = self._harvest_policy(
            store, {"network": "ammonia", "corrections": {"gas": False}}
        )
        issues = meta["correction_policy_issues"]
        assert len(issues) == 1 and "config.corrections.gas=False" in issues[0]
        assert meta["network_basis"]["correction_policy"] is not None
        c = Candidate(
            1, "st1", "A", {}, True, flags={"correction_policy_issues": issues}
        )
        assert f"correction provenance: {issues[0]}" in _provisional_reasons(c, [], {})

    def test_screening_completion_stamps_tier_with_no_barrier(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = store.insert_ref(
            kind="job",
            slug=None,
            title="pw-screening",
            meta={"tier": "screening", "warnings": [], "low_confidence": False},
            parent_id=sid,
        ).id
        # a screening (relax-only) run: no `ea`/`barrier`, but catpath's own
        # CHE electrochemistry scalars still land (see compute.py's
        # `_AUTOCATPATH_ELECTRO_KEYS` docstring — computed independent of
        # any NEB).
        self._autocatpath_job(store, sid, {"result": {"U_L": -0.6}, "pathway_ref": pw})
        step = compute_mod.harvest_measures(store, qid)
        assert step.results_harvested == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "barrier" not in meta
        assert meta["tier"] == "screening"

    def test_neb_barrier_stamps_barrier_fidelity_neb(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = store.insert_ref(
            kind="job",
            slug=None,
            title="pw",
            meta={"tier": "neb", "warnings": [], "low_confidence": False},
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.5}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.5
        assert meta["barrier_fidelity"] == "neb"
        assert meta["tier"] == "neb"
        assert "barrier_screen" not in meta

    def test_harvest_stamps_network_basis_from_the_pathway(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = store.insert_ref(
            kind="job",
            slug=None,
            title="pw",
            meta={
                "tier": "neb",
                "warnings": [],
                "low_confidence": False,
                "config": {"network": "ammonia"},  # template unset
                "results": {"network_digest": "abc123"},
                "autocatpath_version": "0.22.0",
            },
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.5}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        basis = {
            "digest": "abc123",
            "template": "coadsorbed",
            "version": "0.22.0",
            "environment_basis": _LEGACY_ENV_BASIS,
            "tpd_basis": "none",
        }
        assert meta["network_basis"] == basis
        # stamped per network-dependent measure actually present
        assert meta["network_basis_by_key"] == {"barrier": basis}
        # a dict is never a measure
        c = _cand(store, sid)
        assert "network_basis" not in c.measures
        assert "network_basis_by_key" not in c.measures

    def test_unremeasured_key_keeps_the_basis_it_was_measured_on(
        self, store: Any
    ) -> None:
        """A later harvest on another network only re-stamps the keys it
        carries: the earlier selectivity margin stays on the OLD basis."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)

        def _pw(template: str, version: str) -> int:
            return store.insert_ref(
                kind="job",
                slug=None,
                title="pw",
                meta={
                    "tier": "neb",
                    "warnings": [],
                    "low_confidence": False,
                    "config": {"network": "ammonia", "template": template},
                    "autocatpath_version": version,
                },
                parent_id=sid,
            ).id

        self._autocatpath_job(
            store,
            sid,
            {
                "result": {
                    "barrier": 0.5,
                    "selectivity_margin": 0.4,
                    "poison_margin": 0.2,
                },
                "pathway_ref": _pw("parked", "0.21.0"),
            },
        )
        compute_mod.harvest_measures(store, qid)
        self._autocatpath_job(
            store,
            sid,
            {"result": {"barrier": 0.3}, "pathway_ref": _pw("coadsorbed", "0.22.0")},
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        env = {"environment_basis": _LEGACY_ENV_BASIS, "tpd_basis": "none"}
        old = {"digest": None, "template": "parked", "version": "0.21.0", **env}
        new = {"digest": None, "template": "coadsorbed", "version": "0.22.0", **env}
        assert meta["network_basis"] == new  # latest harvest
        by_key = meta["network_basis_by_key"]
        assert by_key["barrier"] == new
        assert by_key["selectivity_margin"] == old
        assert "poison_margin" not in by_key  # adsorption-only: no network
        assert meta["selectivity_margin"] == 0.4

    def test_barrierless_harvest_restamps_barrier_basis_from_its_source(
        self, store: Any
    ) -> None:
        """gr592668: the kept barrier's basis names the pathway IT came
        from (``meta.barrier_pathway_ref_id``), never a barrierless
        harvest's own — a screening run stamps its CHE scalars with its
        parked basis but re-asserts the neb pathway's basis on the kept
        barrier, so engine-staleness demotion sees the kept value's own
        engine."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)

        def _pw(template: str, version: str, tier: str) -> int:
            return store.insert_ref(
                kind="job",
                slug=None,
                title="pw",
                meta={
                    "tier": tier,
                    "warnings": [],
                    "low_confidence": False,
                    "config": {"network": "ammonia", "template": template},
                    "autocatpath_version": version,
                    "results": {"corrections": valid_corrections()},
                },
                parent_id=sid,
            ).id

        neb_pw = _pw("coadsorbed", "0.42.0", "neb")
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.5}, "pathway_ref": neb_pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        neb_basis = {
            "digest": None,
            "template": "coadsorbed",
            "version": "0.42.0",
            "environment_basis": _LEGACY_ENV_BASIS,
            "tpd_basis": "none",
            "correction_policy": correction_policy(
                {
                    "autocatpath_version": "0.42.0",
                    "config": {"network": "ammonia"},
                    "results": {"corrections": valid_corrections()},
                }
            )[0],
        }
        # basis names the neb pathway's engine and template
        assert meta["network_basis_by_key"]["barrier"] == neb_basis
        assert meta["barrier_pathway_ref_id"] == neb_pw

        # the stamp lost (pre-stamp row shape), then a barrierless
        # screening harvest on a DIFFERENT pathway+engine lands.
        store.stamp_ref_meta(sid, {"network_basis_by_key": {}})
        scr_pw = _pw("parked", "0.50.0", "screening")
        self._autocatpath_job(
            store, sid, {"result": {"U_L": -0.4}, "pathway_ref": scr_pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        by_key = meta["network_basis_by_key"]
        assert by_key["barrier"] == neb_basis  # the kept barrier's own pathway
        assert by_key["U_L"]["template"] == "parked"  # this harvest's
        assert by_key["U_L"]["version"] == "0.50.0"
        assert meta["barrier_pathway_ref_id"] == neb_pw  # kept, untouched

    def test_harvest_without_pathway_config_stamps_no_basis(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = store.insert_ref(
            kind="job",
            slug=None,
            title="pw",
            meta={"tier": "neb", "warnings": [], "low_confidence": False},
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.5}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "network_basis" not in meta

    def test_reset_compute_clears_network_basis(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        store.stamp_ref_meta(
            sid, {"network_basis": {"digest": None, "template": "parked"}}
        )
        compute_mod.reset_compute(store, qid, keep_dossier=True)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("network_basis") is None

    def test_backfill_stamps_only_value_matched_keys(self, store: Any) -> None:
        """Pre-stamp candidate (catalysis-selectivity-14): a key is stamped
        only when the pathways reproducing its stored value name one network;
        no match and a match on two networks both stay unstamped. Dry run
        writes nothing; a second run finds nothing left to stamp."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)

        def _pw(template: str, version: str) -> int:
            return store.insert_ref(
                kind="job",
                slug=None,
                title="pw",
                meta={
                    "tier": "neb",
                    "config": {"network": "ammonia", "template": template},
                    "autocatpath_version": version,
                },
                parent_id=sid,
            ).id

        self._autocatpath_job(
            store,
            sid,
            {
                "result": {"barrier": 0.5, "selectivity_margin": 0.4, "U_L": -0.5},
                "pathway_ref": _pw("parked", "0.21.0"),
            },
        )
        self._autocatpath_job(
            store,
            sid,
            {
                "result": {"barrier": 0.3, "U_L": -0.5},
                "pathway_ref": _pw("coadsorbed", "0.22.0"),
            },
        )
        # legacy candidate: values harvested before stamping existed
        store.stamp_ref_meta(
            sid,
            {
                "selectivity_margin": 0.4,  # only the parked run reproduces it
                "barrier": 0.3,  # only the coadsorbed run reproduces it
                "span": 9.9,  # no run reproduces it
                "U_L": -0.5,  # both runs: ambiguous
                "U_L_abs": 0.5,  # both runs: ambiguous
            },
        )
        dry = compute_mod.backfill_network_basis(store, qid)
        assert dry["keys_unstamped"] == 5
        assert dry["stamped"] == 2
        assert dry["stamped_by_key"] == {"barrier": 1, "selectivity_margin": 1}
        assert dry["no_match"] == 1
        assert dry["ambiguous"] == 2
        assert dry["candidates_written"] == 0
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "network_basis_by_key" not in meta

        applied = compute_mod.backfill_network_basis(store, qid, apply=True)
        assert applied["stamped"] == 2
        assert applied["candidates_written"] == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["network_basis_by_key"] == {
            "selectivity_margin": {
                "digest": None,
                "template": "parked",
                "version": "0.21.0",
                "environment_basis": _LEGACY_ENV_BASIS,
                "tpd_basis": "none",
            },
            "barrier": {
                "digest": None,
                "template": "coadsorbed",
                "version": "0.22.0",
                "environment_basis": _LEGACY_ENV_BASIS,
                "tpd_basis": "none",
            },
        }
        again = compute_mod.backfill_network_basis(store, qid)
        assert again["keys_unstamped"] == 3
        assert again["stamped"] == 0

    def test_backfill_cli_dry_run_prints_counts_and_apply_writes(
        self, store: Any, capsys: Any
    ) -> None:
        """``precis quest backfill-network-basis``: the default is a dry run
        that prints the counts and writes nothing; ``--apply`` writes."""
        import argparse

        from precis.cli.quest import _cmd_backfill_network_basis

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = store.insert_ref(
            kind="job",
            slug=None,
            title="pw",
            meta={
                "tier": "screening",
                "config": {"network": "ammonia", "template": "parked"},
                "autocatpath_version": "0.22.0",
            },
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store, sid, {"result": {"selectivity_margin": 0.4}, "pathway_ref": pw}
        )
        store.stamp_ref_meta(sid, {"selectivity_margin": 0.4, "span": 9.9})

        _cmd_backfill_network_basis(store, argparse.Namespace(id=qid, apply=False))
        out = capsys.readouterr().out
        assert f"quest {qid}: DRY RUN" in out
        assert "would stamp 1 (selectivity_margin=1)" in out
        assert "1 no reproducing pathway" in out
        assert "candidates written: 0" in out
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "network_basis_by_key" not in meta

        _cmd_backfill_network_basis(store, argparse.Namespace(id=qid, apply=True))
        out = capsys.readouterr().out
        assert f"quest {qid}: APPLIED" in out
        assert "stamped 1 (selectivity_margin=1)" in out
        assert "candidates written: 1" in out
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["network_basis_by_key"]["selectivity_margin"]["template"] == (
            "parked"
        )

    def test_backfill_keeps_existing_stamps(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        mine = {"digest": "d", "template": "coadsorbed", "version": "0.23.0"}
        store.stamp_ref_meta(
            sid,
            {"barrier": 0.3, "network_basis_by_key": {"barrier": mine}},
        )
        out = compute_mod.backfill_network_basis(store, qid, apply=True)
        assert out["keys_unstamped"] == 0
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["network_basis_by_key"] == {"barrier": mine}

    def test_backfill_barrier_falls_back_to_the_source_job(self, store: Any) -> None:
        """gr592668: when the value match cannot name ONE network for
        ``barrier``, the stamp falls back to the job that sourced it —
        ``meta.barrier_pathway_ref_id`` first (it names the source even
        with NO reproducing job), else the newest reproducing job (the
        harvest overwrites: newest wins)."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)

        def _pw(template: str, version: str) -> int:
            return store.insert_ref(
                kind="job",
                slug=None,
                title="pw",
                meta={
                    "tier": "neb",
                    "config": {"network": "ammonia", "template": template},
                    "autocatpath_version": version,
                },
                parent_id=sid,
            ).id

        parked_pw = _pw("parked", "0.20.0")
        coads_pw = _pw("coadsorbed", "0.22.0")
        # Two jobs produced the SAME barrier (and the same U_L) on
        # different networks — ambiguous by value alone.
        self._autocatpath_job(
            store,
            sid,
            {
                "result": {"barrier": 0.5, "U_L": -0.5},
                "pathway_ref": parked_pw,
            },
        )
        self._autocatpath_job(
            store,
            sid,
            {
                "result": {"barrier": 0.5, "U_L": -0.5},
                "pathway_ref": coads_pw,
            },
        )
        env = {"environment_basis": _LEGACY_ENV_BASIS, "tpd_basis": "none"}

        # provenance names the parked pathway — resolves the ambiguity.
        store.stamp_ref_meta(sid, {"barrier": 0.5, "barrier_pathway_ref_id": parked_pw})
        out = compute_mod.backfill_network_basis(store, qid, apply=True)
        assert out["stamped"] == 1 and out["ambiguous"] == 0
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["network_basis_by_key"]["barrier"] == {
            "digest": None,
            "template": "parked",
            "version": "0.20.0",
            **env,
        }

        # no provenance: the NEWEST reproducing job sourced it.
        store.stamp_ref_meta(
            sid, {"network_basis_by_key": {}, "barrier_pathway_ref_id": None}
        )
        out = compute_mod.backfill_network_basis(store, qid, apply=True)
        assert out["stamped"] == 1 and out["ambiguous"] == 0
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["network_basis_by_key"]["barrier"]["template"] == "coadsorbed"

        # provenance names a pathway NO job reproduces — still stamps.
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.9,  # no job produced this value
                "network_basis_by_key": {},
                "barrier_pathway_ref_id": parked_pw,
            },
        )
        out = compute_mod.backfill_network_basis(store, qid, apply=True)
        assert out["stamped"] == 1 and out["no_match"] == 0
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["network_basis_by_key"]["barrier"]["template"] == "parked"

        # other keys keep the strict rule: still ambiguous, never guessed.
        store.stamp_ref_meta(
            sid,
            {
                "U_L": -0.5,  # both jobs carry it on different networks
                "network_basis_by_key": {},
                "barrier_pathway_ref_id": None,
            },
        )
        out = compute_mod.backfill_network_basis(store, qid, apply=True)
        assert out["ambiguous"] == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "U_L" not in meta["network_basis_by_key"]

    def test_backfill_barrier_provenance_beats_a_unique_match(self, store: Any) -> None:
        """A unique value match is not a source: ``barrier_pathway_ref_id``
        wins even when ONE surviving job reproduces the stored barrier on
        another network — whether the source's own job is gone entirely or
        reports a different value."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)

        def _pw(template: str, version: str) -> int:
            return store.insert_ref(
                kind="job",
                slug=None,
                title="pw",
                meta={
                    "tier": "neb",
                    "config": {"network": "ammonia", "template": template},
                    "autocatpath_version": version,
                },
                parent_id=sid,
            ).id

        parked_pw = _pw("parked", "0.20.0")
        coads_pw = _pw("coadsorbed", "0.22.0")

        # The recorded source's job is GONE; a job on another network is
        # the only reproducing one — provenance still names parked.
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.5}, "pathway_ref": coads_pw}
        )
        store.stamp_ref_meta(sid, {"barrier": 0.5, "barrier_pathway_ref_id": parked_pw})
        out = compute_mod.backfill_network_basis(store, qid, apply=True)
        assert out["stamped"] == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["network_basis_by_key"]["barrier"]["template"] == "parked"
        assert meta["network_basis_by_key"]["barrier"]["version"] == "0.20.0"

        # The source's job survives but reports a DIFFERENT value — the
        # foreign job still uniquely matches, provenance still wins.
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.9}, "pathway_ref": parked_pw}
        )
        store.stamp_ref_meta(sid, {"network_basis_by_key": {}})
        out = compute_mod.backfill_network_basis(store, qid, apply=True)
        assert out["stamped"] == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["network_basis_by_key"]["barrier"]["template"] == "parked"

    def test_backfill_never_stamps_a_struct_neb_barrier(self, store: Any) -> None:
        """A ``struct_neb`` barrier came from no pathway — stamping it a
        pathway basis would restore the foreign-network stamp
        ``_neb_candidate_stamp`` prunes on purpose, and
        ``apply_network_demotion`` would then demote direct-NEB evidence.
        Other keys on the same candidate still stamp."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = store.insert_ref(
            kind="job",
            slug=None,
            title="pw",
            meta={
                "tier": "neb",
                "config": {"network": "ammonia", "template": "parked"},
                "autocatpath_version": "0.22.0",
            },
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store,
            sid,
            {
                "result": {"barrier": 0.5, "selectivity_margin": 0.4},
                "pathway_ref": pw,
            },
        )
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.5,  # the pathway job happens to reproduce it
                "selectivity_margin": 0.4,
                "barrier_source": "struct_neb",
                "barrier_fidelity": "struct_neb",
                "barrier_pathway_ref_id": None,
            },
        )
        out = compute_mod.backfill_network_basis(store, qid, apply=True)
        assert out["keys_unstamped"] == 1  # selectivity_margin, never the neb barrier
        assert out["stamped_by_key"] == {"selectivity_margin": 1}
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["network_basis_by_key"] == {
            "selectivity_margin": {
                "digest": None,
                "template": "parked",
                "version": "0.22.0",
                "environment_basis": _LEGACY_ENV_BASIS,
                "tpd_basis": "none",
            }
        }
        # Not a skip-once: a re-run still finds nothing to stamp.
        again = compute_mod.backfill_network_basis(store, qid)
        assert again["keys_unstamped"] == 0
        assert again["stamped"] == 0

    def test_struct_neb_pick_drops_the_foreign_pathway_basis(
        self, monkeypatch: Any
    ) -> None:
        """gr592668: a struct_neb barrier came from no pathway — the
        selection stamp clears ``barrier_pathway_ref_id`` and prunes the
        superseded autocatpath barrier's basis so engine-staleness
        demotion can't fire on a foreign network."""
        monkeypatch.setattr(
            "precis.structure.neb.neb_engine_token", lambda: "neb-eng-1"
        )
        sel = compute_mod._neb_candidate_stamp(
            {
                "7": {
                    "fs_ref_id": 7,
                    "neb_run_id": 3,
                    "engine": "neb-eng-1",
                    "barrier": 0.4,
                    "trusted": True,
                    "barrier_independent_seeds": 2,
                }
            },
            {
                "barrier": 0.6,
                "barrier_pathway_ref_id": 55,
                "network_basis_by_key": {
                    "barrier": {"version": "0.20.0"},
                    "U_L": {"version": "0.20.0"},
                },
            },
        )
        assert sel is not None
        assert sel["barrier_source"] == "struct_neb"
        assert sel["barrier_trusted"] is True
        assert sel["barrier_pathway_ref_id"] is None
        assert sel["network_basis_by_key"] == {"U_L": {"version": "0.20.0"}}

    def test_verify_supersedes_neb_moves_parked_value_to_barrier_screen(
        self, store: Any
    ) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        parked_pw = store.insert_ref(
            kind="job",
            slug=None,
            title="pw-neb",
            meta={"tier": "neb", "warnings": [], "low_confidence": False},
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.5}, "pathway_ref": parked_pw}
        )
        compute_mod.harvest_measures(store, qid)  # neb barrier lands first

        verify_pw = store.insert_ref(
            kind="job",
            slug=None,
            title="pw-verify",
            meta={"tier": "verify", "warnings": [], "low_confidence": False},
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.3}, "pathway_ref": verify_pw}
        )
        compute_mod.harvest_measures(store, qid)  # verify supersedes

        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.3  # canonical = highest fidelity
        assert meta["barrier_screen"] == 0.5  # superseded parked value kept
        assert meta["barrier_fidelity"] == "verify"
        assert meta["tier"] == "verify"

    def test_barrier_screen_excluded_from_ranking_measures(self, store: Any) -> None:
        """`barrier_screen` is calibration data, never a Pareto objective —
        mirrors `adsorption_barrier`'s existing treatment."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        store.stamp_ref_meta(
            sid, {"barrier": 0.3, "barrier_screen": 0.5, "barrier_fidelity": "verify"}
        )
        c = _cand(store, sid)
        assert "barrier_screen" not in c.measures
        assert c.flags["barrier_screen"] == 0.5
        assert c.flags["barrier_fidelity"] == "verify"


class TestBarrierTrustRestamp:
    """gr592669 (S3): ``restamp_barrier_trust`` re-evaluates a stored
    barrier verdict against the ref that sourced the stored barrier —
    repairing rows a pre-gr592573 barrierless harvest overwrote with a
    foreign pathway's evidence. Dry run diffs only; ``apply=True``
    restamps + logs each change to the quest logbook."""

    @pytest.fixture(autouse=True)
    def _pin_engine_version(self, monkeypatch: Any) -> None:
        """Same pin as ``TestAutocatpathHarvest``: fixtures stamp
        ``0.39.0`` and the real dist pin sits above it (gr518351's
        stale-engine demotion would otherwise fire on the fixtures)."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.39.0")

    def _candidate(self, store: Any, qid: int, name: str = "Pd") -> int:
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": name, "structure": _SPEC}
        )
        assert sid is not None
        return sid

    def _autocatpath_job(self, store: Any, sid: int, meta: dict[str, Any]) -> int:
        return store.insert_ref(
            kind="job",
            slug=None,
            title="autocatpath_explore",
            meta={"job_type": "autocatpath_explore", **meta},
            parent_id=sid,
        ).id

    _pw_seq = 0

    def _trust_pathway(
        self,
        store: Any,
        sid: int,
        *,
        seeds: list[int],
        engine: str = "0.39.0",
        status: str = "ready",
        reaction_key: str = "rk-shared",
        slab_sha: str = "slabsha",
        tier: str = "neb",
        endpoints: dict[str, dict[int, float]] | None = None,
    ) -> int:
        """Same shape as ``TestAutocatpathHarvest._trust_pathway``: clean
        records so only the seed-independence count decides."""
        type(self)._pw_seq += 1
        recs: list[dict[str, Any]] = [
            {
                "check": "neb_convergence",
                "verdict": "pass",
                "severity": "fatal",
                "seed": s,
                "step": "R->A",
                "evidence": {},
                "id": f"R->A#s{s}#neb_convergence",
            }
            for s in seeds
        ]
        for state, per_seed in (endpoints or {}).items():
            for s, e_ev in per_seed.items():
                recs.append(
                    {
                        "check": "endpoint_identity",
                        "verdict": "pass",
                        "severity": "warn",
                        "seed": s,
                        "state": state,
                        "evidence": {"e_eV": e_ev, "fingerprint": "fp"},
                        "id": f"{state}#s{s}#endpoint_identity",
                    }
                )
        return store.insert_ref(
            kind="pathway",
            slug=f"pw-restamp-{type(self)._pw_seq}",
            title="pw",
            meta={
                "status": status,
                "candidate_ref": sid,
                "autocatpath_version": engine,
                "tier": tier,
                "reaction_key": reaction_key,
                "config": {"network": "ammonia", "template": "coadsorbed"},
                "validation_manifest": {"inputs": {"slab_extxyz_sha256": slab_sha}},
                "results": {
                    "trust_schema": 2,
                    "trust": recs,
                    "seeds": seeds,
                    "route_steps": ["R->A"],
                    "trust_summary": {"barrier": {"available": True, "blocked_by": []}},
                },
            },
            parent_id=sid,
        ).id

    def _refused_pathway(self, store: Any, sid: int) -> int:
        """A neb-tier pathway whose own ``trust_summary`` refuses the
        barrier — two clean seeds keep the precis-side seed gate out of
        the way (same shape as the wrong-binder fixture)."""
        return store.insert_ref(
            kind="pathway",
            slug="pw-restamp-refused",
            title="pw",
            meta={
                "status": "ready",
                "candidate_ref": sid,
                "autocatpath_version": "0.39.0",
                "tier": "neb",
                "reaction_key": "rk-shared",
                "config": {"network": "ammonia", "template": "coadsorbed"},
                "validation_manifest": {"inputs": {"slab_extxyz_sha256": "slabsha"}},
                "results": {
                    "trust_schema": 2,
                    "route_steps": ["R->A"],
                    "seeds": [0, 1],
                    "trust": [
                        {
                            "id": f"R->A#s{s}#neb_convergence",
                            "check": "neb_convergence",
                            "verdict": "pass",
                            "severity": "fatal",
                            "seed": s,
                            "step": "R->A",
                            "evidence": {},
                        }
                        for s in (0, 1)
                    ]
                    + [
                        {
                            "id": f"R->A#s{s}#wrong_binder",
                            "check": "wrong_binder",
                            "verdict": "fail",
                            "severity": "fatal",
                            "seed": s,
                            "step": "R->A",
                            "state": "R",
                            "evidence": {},
                        }
                        for s in (0, 1)
                    ],
                    "trust_summary": {
                        "barrier": {
                            "available": False,
                            "blocked_by": [
                                "R->A#s0#wrong_binder",
                                "R->A#s1#wrong_binder",
                            ],
                        },
                    },
                },
            },
            parent_id=sid,
        ).id

    def test_restamps_a_foreign_verdict_over_a_refused_barrier(
        self, store: Any
    ) -> None:
        """The qu164903 shape: a refused neb barrier whose stored stamps
        say TRUSTED — a later barrierless harvest's verdict. The restamp
        replays the source pathway's own verdict: refused, blockers
        named, no credit anchor, source's network basis."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = self._refused_pathway(store, sid)
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 2.83}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False
        assert meta["barrier_blocked_by"] == [
            "R->A#s0#wrong_binder",
            "R->A#s1#wrong_binder",
        ]
        # The corruption: foreign trusted verdict + anchor + basis.
        store.stamp_ref_meta(
            sid,
            {
                "barrier_trusted": True,
                "barrier_blocked_by": [],
                "barrier_anchor": {
                    "pathway": "pw_foreign",
                    "gates": ["x"],
                    "not_run": [],
                    "over": [],
                    "seeds": [0, 1],
                },
                "barrier_assurance": "PASS",
                "network_basis_by_key": {
                    "barrier": {"digest": "f", "template": "parked", "version": "9.9.9"}
                },
            },
        )
        dry = compute_mod.restamp_barrier_trust(store, qid)
        assert dry["with_barrier"] == 1
        assert dry["changed"] == 1
        assert dry["flips"] == 1
        assert dry["written"] == 0
        assert dry["diffs"][0]["sid"] == sid
        assert dry["diffs"][0]["changes"]["barrier_trusted"] == (True, False)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True  # dry run wrote nothing

        out = compute_mod.restamp_barrier_trust(store, qid, apply=True)
        assert out["changed"] == 1
        assert out["flips"] == 1
        assert out["written"] == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 2.83  # the kept value is untouched
        assert meta["barrier_trusted"] is False
        assert meta["barrier_blocked_by"] == [
            "R->A#s0#wrong_binder",
            "R->A#s1#wrong_binder",
        ]
        assert meta["barrier_anchor"] is None
        assert meta["barrier_assurance"] == "FAIL"
        assert meta["network_basis_by_key"]["barrier"]["version"] == "0.39.0"
        logs = [
            b.text
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        assert any(
            f"barrier trust restamp for [st{sid}]" in t
            and "barrier_trusted: True -> False" in t
            for t in logs
        )
        assert any("barrier trust restamp (gr592669)" in t for t in logs)
        # Idempotent: nothing left to restamp.
        again = compute_mod.restamp_barrier_trust(store, qid)
        assert again["changed"] == 0
        assert again["unchanged"] == 1

    def test_restamps_a_foreign_untrusted_over_a_credited_barrier(
        self, store: Any
    ) -> None:
        """The other direction: a credited two-seed barrier whose stamps
        were flipped untrusted with a foreign anchor — restored to
        trusted with its own anchor back."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = self._trust_pathway(store, sid, seeds=[0, 1])
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True
        kept_anchor = meta["barrier_anchor"]
        assert kept_anchor["seeds"] == [0, 1]

        store.stamp_ref_meta(
            sid,
            {
                "barrier_trusted": False,
                "barrier_blocked_by": ["foreign:blocker"],
                "barrier_anchor": {
                    "pathway": "pw_foreign",
                    "gates": ["x"],
                    "not_run": [],
                    "over": [],
                    "seeds": [9],
                },
                "barrier_seed_blocker": "seeds:1-independent",
                "barrier_assurance": "FAIL",
            },
        )
        out = compute_mod.restamp_barrier_trust(store, qid, apply=True)
        assert out["flips"] == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True
        assert meta["barrier_blocked_by"] == []
        assert meta["barrier_anchor"] == kept_anchor
        assert meta["barrier_seed_blocker"] is None
        assert meta["barrier_independent_seeds"] == 2

    def test_job_lane_source_deletes_the_foreign_anchor(self, store: Any) -> None:
        """A job-kind ``pathway_ref`` (the pre-anchor warnings lane) never
        minted a credit anchor — a stored one is foreign and is DELETED,
        never nulled: an explicit null would read as a refused credit to
        the frontier's demotion."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        job_pw = store.insert_ref(
            kind="job",
            slug=None,
            title="pw",
            meta={
                "warnings": [],
                "low_confidence": False,
                "config": {"network": "ammonia", "template": "parked"},
                "autocatpath_version": "0.22.0",
            },
            parent_id=sid,
        ).id
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.5}, "pathway_ref": job_pw}
        )
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.5,
                "barrier_pathway_ref_id": job_pw,
                "barrier_trusted": False,
                "barrier_blocked_by": ["foreign"],
                "barrier_anchor": {"pathway": "pw_foreign", "seeds": [9]},
                "barrier_seed_blocker": "seeds:1-independent",
                "barrier_assurance": "FAIL",
            },
        )
        out = compute_mod.restamp_barrier_trust(store, qid, apply=True)
        assert out["flips"] == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True
        assert "barrier_anchor" not in meta
        assert meta["barrier_blocked_by"] is None
        assert meta["barrier_seed_blocker"] is None
        assert meta["barrier_assurance"] is None
        assert meta["network_basis_by_key"]["barrier"]["template"] == "parked"

    def test_struct_neb_lane_reselects_and_drops_the_basis(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """A ``struct_neb`` barrier's verdict comes from the stored
        ``neb_edges`` table — the restamp re-runs the selection ruling
        and drops the foreign pathway basis, as the selection does."""
        monkeypatch.setattr(
            "precis.structure.neb.neb_engine_token", lambda: "neb-eng-1"
        )
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        anchor = {"pathway": "struct_neb:3", "gates": ["x"], "seeds": [0, 1]}
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.4,
                "barrier_source": "struct_neb",
                "barrier_fidelity": "struct_neb",
                "neb_run_id": 3,
                "neb_edge_fs_ref_id": 7,
                "barrier_trusted": False,
                "barrier_blocked_by": ["foreign"],
                "barrier_anchor": None,
                "network_basis_by_key": {
                    "barrier": {"version": "9.9.9"},
                    "U_L": {"version": "9.9.9"},
                },
                "neb_edges": {
                    "7": {
                        "fs_ref_id": 7,
                        "neb_run_id": 3,
                        "engine": "neb-eng-1",
                        "barrier": 0.4,
                        "trusted": True,
                        "barrier_independent_seeds": 2,
                        "barrier_anchor": anchor,
                    }
                },
            },
        )
        out = compute_mod.restamp_barrier_trust(store, qid, apply=True)
        assert out["flips"] == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True
        assert meta["barrier_blocked_by"] is None
        assert meta["barrier_anchor"] == anchor
        assert meta["network_basis_by_key"] == {"U_L": {"version": "9.9.9"}}

    def test_stale_stamp_flags_cannot_veto_the_anchor(self, store: Any) -> None:
        """td763343 review: the replay reads CLEAN barrier evidence — a
        stored ``barrier_absurd``/``barrier_desorbed`` a foreign pathway
        stamped must not ride the candidate meta into the anchor's guard
        rows or the failure class. It would veto a valid anchor, get
        cleared by the same apply, and flip the verdict back on a rerun."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = self._trust_pathway(store, sid, seeds=[0, 1])
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.4,
                "barrier_pathway_ref_id": pw,
                "barrier_trusted": False,
                "barrier_absurd": True,
                "barrier_desorbed": 1,
                "barrier_blocked_by": ["foreign"],
                "barrier_anchor": None,
                "barrier_assurance": "FAIL",
            },
        )
        out = compute_mod.restamp_barrier_trust(store, qid, apply=True)
        assert out["flips"] == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True
        assert meta["barrier_anchor"]["seeds"] == [0, 1]
        assert meta["barrier_absurd"] is None
        assert meta["barrier_desorbed"] is None
        # And it STAYS flipped — the first apply left nothing half-clean.
        again = compute_mod.restamp_barrier_trust(store, qid)
        assert again["changed"] == 0
        assert again["unchanged"] == 1

    def test_struct_neb_replays_the_recorded_edge(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """td763343 review: the evidence must describe the stored value.
        The stored barrier came from the UNTRUSTED edge — re-selecting
        across the whole table would pick the trusted edge and stamp ITS
        verdict and anchor over the untrusted run's value."""
        monkeypatch.setattr(
            "precis.structure.neb.neb_engine_token", lambda: "neb-eng-1"
        )
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.4,
                "barrier_source": "struct_neb",
                "barrier_fidelity": "struct_neb",
                "neb_run_id": 3,
                "neb_edge_fs_ref_id": 7,
                "barrier_trusted": True,  # the foreign corruption
                "barrier_blocked_by": [],
                "barrier_anchor": {"pathway": "struct_neb:5", "seeds": [0, 1]},
                "neb_edges": {
                    "7": {
                        "fs_ref_id": 7,
                        "neb_run_id": 3,
                        "engine": "neb-eng-1",
                        "barrier": 0.4,
                        "trusted": False,
                        "warnings": [
                            "multistart: 1 independent same-engine seed(s) "
                            "across the edge — fewer than 2 (gr517804)"
                        ],
                        "barrier_seed_blocker": "seeds:1-independent",
                        "barrier_assurance": "FAIL",
                        "barrier_assurance_reasons": ["seeds"],
                        "barrier_anchor": None,
                    },
                    "9": {
                        "fs_ref_id": 9,
                        "neb_run_id": 5,
                        "engine": "neb-eng-1",
                        "barrier": 0.9,
                        "trusted": True,
                        "barrier_independent_seeds": 2,
                        "barrier_anchor": {
                            "pathway": "struct_neb:5",
                            "seeds": [0, 1],
                        },
                    },
                },
            },
        )
        out = compute_mod.restamp_barrier_trust(store, qid, apply=True)
        assert out["flips"] == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier"] == 0.4
        assert meta["neb_run_id"] == 3
        assert meta["neb_edge_fs_ref_id"] == 7
        assert meta["barrier_trusted"] is False
        assert meta["barrier_blocked_by"] == ["seeds:1-independent"]
        assert meta["barrier_anchor"] is None
        assert meta["barrier_failure_class"] is not None

    def test_struct_neb_superseded_edge_is_no_source(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """The recorded slot was rewritten by a newer run — the stored
        value's evidence is gone. Honest ``no_source``, never a guess at
        a different edge's verdict."""
        monkeypatch.setattr(
            "precis.structure.neb.neb_engine_token", lambda: "neb-eng-1"
        )
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.4,
                "barrier_source": "struct_neb",
                "barrier_fidelity": "struct_neb",
                "neb_run_id": 3,
                "neb_edge_fs_ref_id": 7,
                "barrier_trusted": True,
                "neb_edges": {
                    "7": {
                        "fs_ref_id": 7,
                        "neb_run_id": 5,  # rewritten by a newer run
                        "engine": "neb-eng-1",
                        "barrier": 0.9,
                        "trusted": True,
                        "barrier_independent_seeds": 2,
                    }
                },
            },
        )
        out = compute_mod.restamp_barrier_trust(store, qid, apply=True)
        assert out["with_barrier"] == 1
        assert out["no_source"] == 1
        assert out["changed"] == 0
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True  # untouched

    def test_apply_rolls_back_when_the_audit_append_fails(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """td763343 review: patch, anchor delete and logbook entry commit
        in ONE transaction — a failed append rolls the repair back, and
        a retry still finds the diff."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = self._refused_pathway(store, sid)
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 2.83}, "pathway_ref": pw}
        )
        store.stamp_ref_meta(
            sid,
            {"barrier": 2.83, "barrier_pathway_ref_id": pw, "barrier_trusted": True},
        )

        def boom(*a: Any, **k: Any) -> Any:
            raise RuntimeError("logbook write failed")

        monkeypatch.setattr(store.chunks, "insert_chunks", boom)
        with pytest.raises(RuntimeError):
            compute_mod.restamp_barrier_trust(store, qid, apply=True)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True  # the repair rolled back
        monkeypatch.undo()
        out = compute_mod.restamp_barrier_trust(store, qid, apply=True)
        assert out["changed"] == 1  # the retry still found the diff
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False

    def test_no_resolvable_source_is_counted_not_touched(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.5,
                "barrier_pathway_ref_id": 99999999,
                "barrier_trusted": True,
            },
        )
        out = compute_mod.restamp_barrier_trust(store, qid, apply=True)
        assert out["with_barrier"] == 1
        assert out["no_source"] == 1
        assert out["changed"] == 0
        assert out["written"] == 0
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True

    def test_legacy_source_respects_the_watermark_and_barrier_tier(
        self, store: Any
    ) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        old_pw = self._refused_pathway(store, sid)
        source = self._trust_pathway(store, sid, seeds=[0, 1])
        other_tier = self._trust_pathway(store, sid, seeds=[0, 1], tier="verify")
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": old_pw}
        )
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": source}
        )
        self._autocatpath_job(
            store, sid, {"result": {"U_L": -0.2}, "pathway_ref": other_tier}
        )
        compute_mod.harvest_measures(store, qid)
        store.clear_ref_meta_keys(
            sid, ["barrier_pathway_ref_id"], source="test_legacy_source"
        )
        self._autocatpath_job(store, sid, {})  # Holds the watermark.
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": old_pw}
        )
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_fidelity"] == "neb"
        assert meta["tier"] == "verify"
        store.stamp_ref_meta(sid, {"barrier_trusted": False})
        out = compute_mod.restamp_barrier_trust(store, qid, apply=True)
        assert out["flips"] == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True
        assert meta["barrier_anchor"]["pathway"] == f"pw{source}"

    def test_legacy_source_rejects_a_value_match_from_another_tier(
        self, store: Any
    ) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = self._trust_pathway(store, sid, seeds=[0, 1], tier="verify")
        upto = self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.4,
                "barrier_fidelity": "neb",
                "quest_autocatpath_harvested_upto": upto,
            },
        )
        assert compute_mod.restamp_barrier_trust(store, qid)["no_source"] == 1

    def test_legacy_equal_value_stash_is_unresolved(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        source = self._trust_pathway(store, sid, seeds=[0, 1])
        refused = self._refused_pathway(store, sid)
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": source}
        )
        upto = self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": refused}
        )
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.4,
                "barrier_fidelity": "neb",
                "quest_autocatpath_harvested_upto": upto,
                "barrier_trusted": True,
                "barrier_untrusted_value": 0.4,
            },
        )
        out = compute_mod.restamp_barrier_trust(store, qid, apply=True)
        assert out["no_source"] == 1
        assert out["written"] == 0
        assert store.fetch_refs_by_ids({sid})[sid].meta["barrier_trusted"] is True

    def test_legacy_match_without_harvest_evidence_is_unresolved(
        self, store: Any
    ) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = self._refused_pathway(store, sid)
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": pw}
        )
        store.stamp_ref_meta(sid, {"barrier": 0.4, "barrier_fidelity": "neb"})
        out = compute_mod.restamp_barrier_trust(store, qid)
        assert out["no_source"] == 1
        assert out["diffs"] == []

    def test_apply_reuses_one_connection_for_source_and_siblings(
        self, store: Any
    ) -> None:
        from precis.store import Store
        from tests.conftest import _active_dsn

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        source = self._trust_pathway(store, sid, seeds=[0, 1])
        self._trust_pathway(store, sid, seeds=[2])
        upto = self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.4}, "pathway_ref": source}
        )
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.4,
                "barrier_fidelity": "neb",
                "quest_autocatpath_harvested_upto": upto,
                "barrier_trusted": False,
            },
        )
        single = Store.connect(_active_dsn(), min_size=1, max_size=1)
        try:
            dry = compute_mod.restamp_barrier_trust(single, qid)
            applied = compute_mod.restamp_barrier_trust(single, qid, apply=True)
        finally:
            single.close()

        assert applied["diffs"] == dry["diffs"]
        assert applied["written"] == 1
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is True
        assert meta["barrier_independent_seeds"] == 3
        assert meta["barrier_anchor"]["seeds"] == [0, 1, 2]

    def test_cli_dry_run_prints_the_diff_and_apply_writes(
        self, store: Any, capsys: Any
    ) -> None:
        import argparse

        from precis.cli.quest import _cmd_restamp_barrier_trust

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        pw = self._refused_pathway(store, sid)
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 2.83}, "pathway_ref": pw}
        )
        store.stamp_ref_meta(
            sid,
            {"barrier": 2.83, "barrier_pathway_ref_id": pw, "barrier_trusted": True},
        )

        _cmd_restamp_barrier_trust(store, argparse.Namespace(id=qid, apply=False))
        out = capsys.readouterr().out
        assert f"quest {qid}: DRY RUN" in out
        assert "would restamp 1 (1 verdict flips)" in out
        assert "barrier_trusted: True -> False" in out

        _cmd_restamp_barrier_trust(store, argparse.Namespace(id=qid, apply=True))
        out = capsys.readouterr().out
        assert f"quest {qid}: APPLIED" in out
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta["barrier_trusted"] is False


class TestTierLadderRefinesLink:
    """A landed verify(coadsorbed)-tier pathway wires `refines` back to its
    parked(neb)-tier sibling on the same candidate — a higher-fidelity
    treatment of the same object."""

    @pytest.fixture(autouse=True)
    def _pathway_schema(self, store: Any) -> None:
        """`_find_tier_pathway` queries ``kind='pathway'`` — needs the
        autocatpath plugin's `pathway` kind registered (its migration, not
        the ``autocatpath`` compute package itself — precis_pathway is glue
        code that always ships with this repo)."""
        from precis.store import Migrator
        from tests.conftest import MIGRATIONS_DIR, _active_dsn

        Migrator(_active_dsn(), Migrator.discover_sources(MIGRATIONS_DIR)).apply_all()

    def _candidate(self, store: Any, qid: int) -> int:
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        return sid

    def _pathway(self, store: Any, sid: int, tier: str) -> int:
        return store.insert_ref(
            kind="pathway",
            slug=f"pw-{tier}-{sid}",
            title=f"pw-{tier}",
            meta={
                "candidate_ref": sid,
                "tier": tier,
                "warnings": [],
                "low_confidence": False,
            },
            parent_id=sid,
        ).id

    def _autocatpath_job(self, store: Any, sid: int, meta: dict[str, Any]) -> int:
        return store.insert_ref(
            kind="job",
            slug=None,
            title="autocatpath_explore",
            meta={"job_type": "autocatpath_explore", **meta},
            parent_id=sid,
        ).id

    def test_verify_links_refines_to_parked_sibling(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        parked_pw = self._pathway(store, sid, "neb")
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.5}, "pathway_ref": parked_pw}
        )
        compute_mod.harvest_measures(store, qid)

        verify_pw = self._pathway(store, sid, "verify")
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.3}, "pathway_ref": verify_pw}
        )
        compute_mod.harvest_measures(store, qid)

        links = store.links_for(verify_pw, direction="out", relation="refines")
        assert [ln.dst_ref_id for ln in links] == [parked_pw]

    def test_no_parked_sibling_is_a_silent_noop(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        verify_pw = self._pathway(store, sid, "verify")
        self._autocatpath_job(
            store, sid, {"result": {"barrier": 0.3}, "pathway_ref": verify_pw}
        )
        step = compute_mod.harvest_measures(store, qid)
        assert step.results_harvested == 1  # harvest still succeeds
        assert store.links_for(verify_pw, direction="out", relation="refines") == []


def _autocatpath_registered() -> bool:
    """The `autocatpath_explore` job_type (and `pathway` kind) come from the autocatpath
    plugin — present in the dev container, absent on the torch-free host."""
    from precis.workers.job_types import get_job_type

    return get_job_type("autocatpath_explore") is not None


@pytest.mark.skipif(
    not _autocatpath_registered(), reason="autocatpath plugin not installed (host venv)"
)
class TestAutocatpathContentKey:
    """The idem key folds an engine-version token so a redeployed autocatpath
    build re-keys (and re-scores) instead of reusing stale completed jobs."""

    _RX = {"substrate": "NO", "target": "NH3", "network": "ammonia"}
    _SLAB = 'Lattice="1 0 0 0 1 0 0 0 1"\nPd 0 0 0\n'

    @pytest.fixture(autouse=True)
    def _reset_pin_cache(self) -> Any:
        compute_mod._autocatpath_pinned_version.cache_clear()
        yield
        compute_mod._autocatpath_pinned_version.cache_clear()

    def test_engine_token_derives_from_dist_pin(self, monkeypatch: Any) -> None:
        """With no env override the token is the ``autocatpath`` floor pin from
        precis's own dist metadata — the same-commit pin bump every engine
        adoption already makes is the ONE re-key lever (no hand-bumped epoch)."""
        monkeypatch.delenv(compute_mod._AUTOCATPATH_VERSION_ENV, raising=False)
        derived = compute_mod._autocatpath_pinned_version()
        assert derived is not None, "test venv should carry the autocatpath pin"
        assert len(derived.split(".")) >= 3  # normalized to >= 3 components
        assert compute_mod._autocatpath_engine_token() == derived

    def test_pinned_version_normalizes_two_component_floor(
        self, monkeypatch: Any
    ) -> None:
        """``>=0.7`` normalizes to ``0.7.0`` — byte-identical to the hand-bumped
        epoch it replaced, so shipping the derivation re-keyed nothing."""
        monkeypatch.setattr(
            importlib.metadata,
            "requires",
            lambda name: ['autocatpath>=0.7; extra == "catalyst"'],
        )
        assert compute_mod._autocatpath_pinned_version() == "0.7.0"

    def test_pinned_version_reads_extras_form(self, monkeypatch: Any) -> None:
        monkeypatch.setattr(
            importlib.metadata,
            "requires",
            lambda name: ['autocatpath[mace]>=0.8.1; extra == "catalyst-gpu"'],
        )
        assert compute_mod._autocatpath_pinned_version() == "0.8.1"

    def test_pinned_version_takes_highest_of_divergent_floors(
        self, monkeypatch: Any
    ) -> None:
        """The pin appears once per extra; if the floors ever diverge the
        HIGHEST must win — first-match-wins would silently under-key (the
        dedup-pin trap this derivation exists to close)."""
        monkeypatch.setattr(
            importlib.metadata,
            "requires",
            lambda name: [
                'autocatpath>=0.7; extra == "catalyst"',
                'autocatpath[mace]>=0.8; extra == "catalyst-gpu"',
            ],
        )
        assert compute_mod._autocatpath_pinned_version() == "0.8.0"

    def test_engine_token_falls_back_to_cache_epoch(self, monkeypatch: Any) -> None:
        """No dist metadata (e.g. a source tree run outside any install) →
        the code-constant fallback, never a crash."""
        monkeypatch.delenv(compute_mod._AUTOCATPATH_VERSION_ENV, raising=False)

        def _missing(name: str) -> list[str]:
            raise importlib.metadata.PackageNotFoundError(name)

        monkeypatch.setattr(importlib.metadata, "requires", _missing)
        assert (
            compute_mod._autocatpath_engine_token()
            == compute_mod._AUTOCATPATH_CACHE_EPOCH
        )

    def test_engine_token_prefers_env(self, monkeypatch: Any) -> None:
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "deadbeef")
        assert compute_mod._autocatpath_engine_token() == "deadbeef"

    def test_env_override_is_reread_past_the_pin_cache(self, monkeypatch: Any) -> None:
        """gr513858: the env override is re-read on every call — it is NOT
        folded into the ``functools.cache`` on the dist pin, so
        ``monkeypatch.setenv`` is the safe seam (no ``cache_clear``)."""
        compute_mod._autocatpath_pinned_version()  # warm the pin cache
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "9.9.9")
        assert compute_mod._autocatpath_engine_token() == "9.9.9"
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "9.9.10")
        assert compute_mod._autocatpath_engine_token() == "9.9.10"

    def test_key_stable_for_same_engine(self, monkeypatch: Any) -> None:
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.4.0")
        k1 = compute_mod._autocatpath_content_key(self._RX, self._SLAB)
        k2 = compute_mod._autocatpath_content_key(self._RX, self._SLAB)
        assert k1 == k2

    def test_key_changes_with_engine_token(self, monkeypatch: Any) -> None:
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.1.1")
        old = compute_mod._autocatpath_content_key(self._RX, self._SLAB)
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.4.0")
        new = compute_mod._autocatpath_content_key(self._RX, self._SLAB)
        assert old != new

    def test_key_changes_with_summary_rev(self, monkeypatch: Any) -> None:
        """A precis-side summary-contract revision bump (:data:`compute_mod.
        _AUTOCATPATH_SUMMARY_REV`) re-keys both the base and per-seed idem
        keys even with the engine token held fixed — a completed job's
        artifact reflects the OLD summarize() output shape and must not
        dedupe onto a fresh dispatch under the new contract."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.7.0")
        monkeypatch.setattr(compute_mod, "_AUTOCATPATH_SUMMARY_REV", "s2")
        old_base = compute_mod._autocatpath_content_key(self._RX, self._SLAB)
        old_seed = compute_mod._autocatpath_seed_content_key(
            self._RX, self._SLAB, seed=0, model_index=0
        )
        monkeypatch.setattr(compute_mod, "_AUTOCATPATH_SUMMARY_REV", "s3")
        new_base = compute_mod._autocatpath_content_key(self._RX, self._SLAB)
        new_seed = compute_mod._autocatpath_seed_content_key(
            self._RX, self._SLAB, seed=0, model_index=0
        )
        assert old_base != new_base
        assert old_seed != new_seed


class TestTierConfigMapping:
    """:func:`compute._apply_tier_config` — the tier→catpath-config overlay
    (pure, no store): screening = relax-only ranking (``search.screening``
    + ``template=parked``), verify = the same NEB search over
    ``template=coadsorbed``, neb = the fast-screening NEB stack overlay
    (``neb_schedule=best_first`` + ``neb_optimizer=neb-ode`` + ``neb_batched``)
    unless the caller pinned a schedule."""

    _CFG = {"substrate": "NO", "target": "NH3", "search": {"seeds": [0, 1, 2]}}

    def test_screening_sets_search_screening_and_parked_template(self) -> None:
        out = compute_mod._apply_tier_config(self._CFG, compute_mod._TIER_SCREENING)
        assert out["search"]["screening"] is True
        assert out["template"] == "parked"
        # other search keys survive the overlay
        assert out["search"]["seeds"] == [0, 1, 2]
        assert out["substrate"] == "NO"

    def test_screening_does_not_mutate_the_caller_dict(self) -> None:
        cfg = {"search": {"seeds": [0]}}
        compute_mod._apply_tier_config(cfg, compute_mod._TIER_SCREENING)
        assert cfg == {"search": {"seeds": [0]}}

    def test_verify_sets_coadsorbed_template_leaves_search_untouched(self) -> None:
        out = compute_mod._apply_tier_config(self._CFG, compute_mod._TIER_VERIFY)
        assert out["template"] == "coadsorbed"
        assert out["search"] == self._CFG["search"]

    def test_verify_widens_a_single_seed_to_three(self) -> None:
        # qu164903's reaction config pins seeds [0]; a single-seed verify run
        # leaves every Estimate `insufficient_samples` and P_side blocked.
        cfg = {"search": {"seeds": [0], "fmax": 0.1}}
        out = compute_mod._apply_tier_config(cfg, compute_mod._TIER_VERIFY)
        assert out["search"]["seeds"] == [0, 1, 2]
        assert out["search"]["fmax"] == 0.1  # other search keys survive
        assert cfg == {"search": {"seeds": [0], "fmax": 0.1}}  # no mutation

    def test_verify_adds_seeds_when_absent(self) -> None:
        out = compute_mod._apply_tier_config(
            {"substrate": "NO"}, compute_mod._TIER_VERIFY
        )
        assert out["search"]["seeds"] == [0, 1, 2]

    def test_verify_honours_an_explicit_wide_seed_list(self) -> None:
        cfg = {"search": {"seeds": [3, 4, 5, 6]}}
        out = compute_mod._apply_tier_config(cfg, compute_mod._TIER_VERIFY)
        assert out["search"]["seeds"] == [3, 4, 5, 6]

    def test_neb_tier_keeps_a_single_seed(self) -> None:
        # only the authoritative pass widens; neb stays the cheap rung
        out = compute_mod._apply_tier_config(
            {"search": {"seeds": [0]}}, compute_mod._TIER_NEB
        )
        assert out["search"]["seeds"] == [0]

    def test_neb_tier_overlays_fast_screening_stack(self) -> None:
        out = compute_mod._apply_tier_config(self._CFG, compute_mod._TIER_NEB)
        # the fast-screening NEB stack: frontier-first scheduling + neb-ode
        # optimizer + intra-band batching (autocatpath 0.7/0.8/0.9)
        assert out["search"]["neb_schedule"] == "best_first"
        assert out["search"]["neb_optimizer"] == "neb-ode"
        assert out["search"]["neb_batched"] is True
        # k-start min-over-valid barriers (engine 0.20.0, trust schema 2)
        assert out["search"]["neb_multistart"] == 3
        # other search keys survive the overlay; no template pinned
        assert out["search"]["seeds"] == [0, 1, 2]
        assert "template" not in out

    def test_neb_tier_does_not_mutate_the_caller_dict(self) -> None:
        cfg = {"search": {"seeds": [0]}}
        compute_mod._apply_tier_config(cfg, compute_mod._TIER_NEB)
        assert cfg == {"search": {"seeds": [0]}}

    def test_explicit_neb_schedule_wins_over_the_tier_default(self) -> None:
        cfg = {"search": {"neb_schedule": "all", "seeds": [0]}}
        out = compute_mod._apply_tier_config(cfg, compute_mod._TIER_NEB)
        assert out is cfg  # caller pinned a schedule — no overlay, no copy

    def test_unrecognized_tier_also_overlays_best_first(self) -> None:
        out = compute_mod._apply_tier_config(self._CFG, "bogus-tier")
        assert out["search"]["neb_schedule"] == "best_first"


class TestPathwayTierFallback:
    """:func:`compute._pathway_tier` — the dispatch-time ``meta.tier`` stamp
    wins; the results-based fallback must NOT read ``template=coadsorbed``
    alone as verify, since catpath >= 0.10 runs coadsorbed at both NEB tiers.
    The per-step ``results.neb_schedule`` dict (emitted only when best_first
    ran) is the disambiguator."""

    def test_explicit_stamp_wins_over_results(self) -> None:
        meta = {"tier": "neb", "results": {"template": "coadsorbed"}}
        assert compute_mod._pathway_tier(meta) == compute_mod._TIER_NEB

    def test_screening_flag_wins(self) -> None:
        meta = {"results": {"screening": True, "template": "parked"}}
        assert compute_mod._pathway_tier(meta) == compute_mod._TIER_SCREENING

    def test_coadsorbed_with_best_first_schedule_is_neb(self) -> None:
        meta = {
            "results": {
                "template": "coadsorbed",
                "neb_schedule": {"NO->N+O": "refined"},
            }
        }
        assert compute_mod._pathway_tier(meta) == compute_mod._TIER_NEB

    def test_coadsorbed_exhaustive_is_verify(self) -> None:
        meta = {"results": {"template": "coadsorbed"}}
        assert compute_mod._pathway_tier(meta) == compute_mod._TIER_VERIFY

    def test_parked_results_default_to_neb(self) -> None:
        meta = {"results": {"template": "parked"}}
        assert compute_mod._pathway_tier(meta) == compute_mod._TIER_NEB

    def test_no_signal_defaults_to_neb(self) -> None:
        assert compute_mod._pathway_tier(None) == compute_mod._TIER_NEB
        assert compute_mod._pathway_tier({}) == compute_mod._TIER_NEB


class TestDispatchAutocatpath:
    """The candidate→autocatpath dispatch: mints a `autocatpath_explore` job pinned on
    the candidate (so :func:`harvest_measures` finds it) carrying the exported
    slab, plus the `pathway` write-back ref. The round-trip test closes the loop
    with the harvest half."""

    _RX = {"substrate": "NO", "target": "NH3", "network": "ammonia"}

    @pytest.fixture(autouse=True)
    def _autocatpath_schema(self, store: Any) -> None:
        """Guarantee the autocatpath plugin's `pathway` kind is registered on this
        worker's clone. A `fresh_db`-based migration test elsewhere in the suite
        rebuilds the clone with the plugin entry points monkeypatched out, which
        drops `pathway` — so ``insert_ref(kind='pathway')`` would then raise
        'unknown kind'. Re-applying migrations *through the plugin sources* is
        idempotent and restores the kind (a no-op when already present). Passing
        the bare dir would only load precis-core — ``discover_sources`` is what
        pulls in the autocatpath plugin migration."""
        from precis.store import Migrator
        from tests.conftest import MIGRATIONS_DIR, _active_dsn

        Migrator(_active_dsn(), Migrator.discover_sources(MIGRATIONS_DIR)).apply_all()

    @pytest.fixture(autouse=True)
    def _autocatpath_seed_job_types(self, monkeypatch: Any) -> None:
        """Inject the §B-1 ``autocatpath_seed`` / ``autocatpath_aggregate``
        job_types into the registry for the test — same reason
        ``test_pathway_plugin.py``'s ``register_autocatpath_explore`` fixture
        does this for ``autocatpath_explore``: the dev container's installed
        entry_points.txt is a snapshot from image build time, so a pyproject
        entry-point added mid-worktree isn't live without a reinstall.
        ``monkeypatch.setitem`` auto-reverts, so this doesn't leak into other
        test modules."""
        needs_engine()
        from precis.workers import job_types as jt
        from precis_pathway import aggregate_job, seed_job

        monkeypatch.setitem(jt._REGISTRY, "autocatpath_seed", seed_job.SPEC)
        monkeypatch.setitem(jt._REGISTRY, "autocatpath_aggregate", aggregate_job.SPEC)

    def _candidate(self, store: Any, qid: int) -> int:
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        return sid

    def _seed_jobs(self, store: Any, sid: int) -> list[tuple[int, dict]]:
        """``(job_id, meta)`` for every ``autocatpath_seed`` job under EVERY
        aggregate tree :func:`dispatch_autocatpath` minted under candidate
        ``sid`` (oldest first) — the seed level of the §B-1 fan-out tree
        (candidate -> T_agg -> per-seed todo -> seed job)."""
        with store.pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT j.ref_id, j.meta FROM refs seed_todo
                  JOIN refs j ON j.parent_id = seed_todo.ref_id
                              AND j.kind = 'job' AND j.retired_at IS NULL
                 WHERE seed_todo.kind = 'todo' AND seed_todo.retired_at IS NULL
                   AND seed_todo.parent_id IN (
                         SELECT ref_id FROM refs
                          WHERE parent_id = %s AND kind = 'todo'
                            AND retired_at IS NULL
                       )
                   AND j.meta->>'job_type' = 'autocatpath_seed'
                 ORDER BY j.ref_id
                """,
                (sid,),
            ).fetchall()
        return [(int(r[0]), dict(r[1] or {})) for r in rows]

    def _agg_todo_ids(self, store: Any, sid: int) -> list[int]:
        """Every T_agg (aggregate todo) minted directly under candidate
        ``sid`` — one per distinct :func:`dispatch_autocatpath` tree
        (a repeat dispatch with a bumped engine token mints a second)."""
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT ref_id FROM refs WHERE parent_id = %s AND kind = 'todo' "
                "AND retired_at IS NULL ORDER BY ref_id",
                (sid,),
            ).fetchall()
        return [int(r[0]) for r in rows]

    def _seed_todo_ids(self, store: Any, sid: int) -> list[int]:
        """Every per-seed todo under EVERY aggregate tree — distinct from
        :meth:`_seed_jobs`'s job count: a re-mint reuses the SAME todo, so
        this count stays flat across a repair even as the job count grows."""
        with store.pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT seed_todo.ref_id FROM refs seed_todo
                 WHERE seed_todo.kind = 'todo' AND seed_todo.retired_at IS NULL
                   AND seed_todo.parent_id IN (
                         SELECT ref_id FROM refs
                          WHERE parent_id = %s AND kind = 'todo'
                            AND retired_at IS NULL
                       )
                 ORDER BY seed_todo.ref_id
                """,
                (sid,),
            ).fetchall()
        return [int(r[0]) for r in rows]

    def _seed_job_for(
        self, store: Any, sid: int, seed: int
    ) -> tuple[int, dict[str, Any]]:
        """The (first, oldest) seed job for a given ``seed`` number — the
        one to fail/succeed/soft-delete to drive a repair scenario."""
        return next(
            (jid, m)
            for jid, m in self._seed_jobs(store, sid)
            if (m.get("params") or {}).get("seed") == seed
        )

    def _promote_aggregate(self, store: Any, sid: int) -> int:
        """Drive the async half of ONE tree to completion: stamp every seed
        job succeeded, run the auto_check pass (closes each per-seed todo),
        then the dispatch pass (mints T_agg's own ``autocatpath_aggregate``
        job now that no seed todo is live under it). Returns that job's ref
        id — callers stamp a scalar barrier onto it to simulate its own
        (ssh_node) dispatch, same as the harvest tests always have."""
        from precis.store import Tag
        from precis.workers.auto_check import run_auto_check_pass
        from precis.workers.dispatch import run_dispatch_pass

        for job_id, _m in self._seed_jobs(store, sid):
            store.stamp_ref_meta(
                job_id,
                {"partial": {"seed": 0, "states": {}, "steps": {}, "warnings": []}},
            )
            store.add_tag(
                job_id,
                Tag.closed("STATUS", "succeeded"),
                set_by="system",
                replace_prefix=True,
            )
        run_auto_check_pass(store)  # per-seed todos -> STATUS:done
        run_dispatch_pass(store)  # T_agg now eligible -> mints its own job
        jobs = compute_mod._fresh_autocatpath_jobs(store, sid, 0)
        assert jobs, "autocatpath_aggregate job did not mint"
        return jobs[0][0]

    def test_mints_job_on_candidate_with_slab_and_pathway(self, store: Any) -> None:
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        sid = self._candidate(store, qid)
        note = compute_mod.dispatch_autocatpath(store, sid, self._RX)
        assert note.startswith("autocatpath[")
        # default search.seeds=[0,1,2], one mlip spec -> 3 seed jobs
        seed_jobs = self._seed_jobs(store, sid)
        assert len(seed_jobs) == 3
        for _job_id, jmeta in seed_jobs:
            params = jmeta.get("params") or {}
            # the exported slab rides along and the reaction config (neb tier,
            # fast-screening NEB stack overlay) is carried on every seed unit
            assert params["config"] == {
                **self._RX,
                "search": {
                    "neb_schedule": "best_first",
                    "neb_optimizer": "neb-ode",
                    "neb_batched": True,
                    "neb_multistart": 3,
                },
            }
            assert (
                isinstance(params["slab_extxyz"], str)
                and "Lattice=" in (params["slab_extxyz"])
            )
            assert params["model_index"] == 0
        assert {jmeta["params"]["seed"] for _jid, jmeta in seed_jobs} == {0, 1, 2}
        # a pathway write-back ref was minted (status=computing), addressed
        # off the aggregate todo's own params (not any individual seed's).
        (agg_id,) = self._agg_todo_ids(store, sid)
        agg_params = (store.fetch_refs_by_ids({agg_id})[agg_id].meta or {}).get(
            "params"
        ) or {}
        pw = store.get_ref(kind="pathway", id=agg_params["pathway_slug"])
        assert pw is not None and pw.meta.get("candidate_ref") == sid

    def test_mint_stamps_created_by(self, store: Any) -> None:
        """gr543908: a minted pathway carries ``meta.created_by`` naming the
        dispatching path; a bare call falls back to the function's own name."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(
            store, sid, self._RX, created_by="promote_tiers:restale"
        )
        pid = compute_mod._find_tier_pathway(store, sid, compute_mod._TIER_NEB)
        assert pid is not None
        meta = store.fetch_refs_by_ids({pid})[pid].meta
        assert meta["created_by"] == "promote_tiers:restale"

    def test_dispatch_is_idempotent(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)  # same geometry+config
        # retry skips seeds whose todo already exists — still 3, not 6
        assert len(self._seed_jobs(store, sid)) == 3
        assert len(self._agg_todo_ids(store, sid)) == 1  # one tree, not two

    def test_fresh_attempt_has_its_own_seed_jobs(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        original = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, original, self._RX)
        fresh = compute_mod.ensure_candidate(
            store, qid, {"structure": _SPEC, "fresh_attempt": "corrected-input"}
        )
        assert fresh is not None and fresh != original
        compute_mod.dispatch_autocatpath(store, fresh, self._RX)
        compute_mod.dispatch_autocatpath(store, fresh, self._RX)

        original_jobs = {job_id for job_id, _ in self._seed_jobs(store, original)}
        fresh_jobs = {job_id for job_id, _ in self._seed_jobs(store, fresh)}
        assert len(original_jobs) == len(fresh_jobs) == 3
        assert original_jobs.isdisjoint(fresh_jobs)
        assert len(self._agg_todo_ids(store, fresh)) == 1

    # ── status-aware seed skip: the automatic repair path (qu164903) ───

    def test_failed_seed_reminted_under_the_same_todo(self, store: Any) -> None:
        """A terminal-failed seed's todo is reused (get-or-create) and gets
        exactly ONE fresh job — not a duplicate tree, not a duplicate todo."""
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        job0_id, _m = self._seed_job_for(store, sid, 0)
        store.add_tag(
            job0_id,
            Tag.closed("STATUS", "failed"),
            set_by="system",
            replace_prefix=True,
        )

        note = compute_mod.dispatch_autocatpath(store, sid, self._RX)
        assert "(1 new)" in note
        seed_jobs = self._seed_jobs(store, sid)
        assert len(seed_jobs) == 4  # 3 original + 1 fresh for seed 0
        assert sorted(m["params"]["seed"] for _jid, m in seed_jobs) == [0, 0, 1, 2]
        assert len(self._agg_todo_ids(store, sid)) == 1  # same tree, not a new one
        assert len(self._seed_todo_ids(store, sid)) == 3  # same todo reused, not 4

    def test_failed_seed_under_child_failed_todo_not_reminted(self, store: Any) -> None:
        """gr497891: a seed leaf bubbled ``child-failed:<job>`` is paused for
        the ssh_node claim gate, so a re-mint would queue unclaimable. The
        dispatch holds it; once the tag clears (sweeper unpark) it re-mints."""
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        job0_id, _m = self._seed_job_for(store, sid, 0)
        store.add_tag(
            job0_id,
            Tag.closed("STATUS", "failed"),
            set_by="system",
            replace_prefix=True,
        )
        with store.pool.connection() as conn:
            seed_todo_id = conn.execute(
                "SELECT parent_id FROM refs WHERE ref_id = %s", (job0_id,)
            ).fetchone()[0]
        store.add_tag(
            seed_todo_id, Tag.open(f"child-failed:{job0_id}"), set_by="system"
        )

        note = compute_mod.dispatch_autocatpath(store, sid, self._RX)
        assert "(0 new, 1 held under a paused seed todo)" in note
        assert len(self._seed_jobs(store, sid)) == 3  # no unclaimable re-mint

        store.remove_tag(seed_todo_id, Tag.open(f"child-failed:{job0_id}"))
        note = compute_mod.dispatch_autocatpath(store, sid, self._RX)
        assert "(1 new)" in note
        assert len(self._seed_jobs(store, sid)) == 4

    def test_all_seeds_held_is_a_refusal_that_spends_no_retry(self, store: Any) -> None:
        """gr497891: a pass where EVERY seed is held minted nothing, so it must
        read as a refusal (``is_no_live_lane``) — the retry/amnesty callers then
        stand down instead of bumping ``quest_*_infra_retries``."""
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        for seed in (0, 1, 2):
            job_id, _m = self._seed_job_for(store, sid, seed)
            store.add_tag(
                job_id,
                Tag.closed("STATUS", "failed"),
                set_by="system",
                replace_prefix=True,
            )
            with store.pool.connection() as conn:
                todo_id = conn.execute(
                    "SELECT parent_id FROM refs WHERE ref_id = %s", (job_id,)
                ).fetchone()[0]
            store.add_tag(todo_id, Tag.open(f"child-failed:{job_id}"), set_by="system")

        note = compute_mod.dispatch_autocatpath(store, sid, self._RX)
        assert compute_mod.is_no_live_lane(note)
        assert "dispatched" not in note
        assert len(self._seed_jobs(store, sid)) == 3  # nothing minted

    def test_done_seed_todo_not_reminted_even_with_a_failed_job(
        self, store: Any
    ) -> None:
        """Regression: a seed todo manually closed ``done`` (an operator/
        edge override) must never be re-minted, even though its only job is
        ``failed`` — the todo's own status wins."""
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        job0_id, _m = self._seed_job_for(store, sid, 0)
        store.add_tag(
            job0_id,
            Tag.closed("STATUS", "failed"),
            set_by="system",
            replace_prefix=True,
        )
        with store.pool.connection() as conn:
            seed_todo_id = conn.execute(
                "SELECT parent_id FROM refs WHERE ref_id = %s", (job0_id,)
            ).fetchone()[0]
        store.add_tag(seed_todo_id, Tag.closed("STATUS", "done"), set_by="system")

        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        assert len(self._seed_jobs(store, sid)) == 3  # no re-mint

    def test_succeeded_but_open_seed_not_reminted(self, store: Any) -> None:
        """Regression: auto_check lag — the job succeeded but the todo
        hasn't flipped to ``done`` yet (auto_check runs a tick behind
        dispatch) — must NOT be re-minted out from under the pending flip."""
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        job0_id, _m = self._seed_job_for(store, sid, 0)
        store.add_tag(
            job0_id,
            Tag.closed("STATUS", "succeeded"),
            set_by="system",
            replace_prefix=True,
        )
        # deliberately no auto_check pass — the seed todo stays 'open'

        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        assert len(self._seed_jobs(store, sid)) == 3  # no re-mint

    def test_live_running_seed_not_reminted(self, store: Any) -> None:
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        job0_id, _m = self._seed_job_for(store, sid, 0)
        store.add_tag(
            job0_id,
            Tag.closed("STATUS", "running"),
            set_by="system",
            replace_prefix=True,
        )

        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        assert len(self._seed_jobs(store, sid)) == 3  # no re-mint

    def test_zero_job_seed_todo_mints_its_first_job(self, store: Any) -> None:
        """A seed todo whose only job vanished (e.g. a dispatch that crashed
        between ``_ensure_autocatpath_todo`` and ``jobs.put`` on a prior
        attempt, simulated here via soft-delete) mints a fresh first job
        under the SAME todo rather than being skipped as "already handled"."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        job0_id, _m = self._seed_job_for(store, sid, 0)
        store.retire_ref(job0_id)

        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        seed_jobs = self._seed_jobs(store, sid)
        assert len(seed_jobs) == 3  # 2 surviving originals + 1 fresh for seed 0
        assert sorted(m["params"]["seed"] for _jid, m in seed_jobs) == [0, 1, 2]
        assert len(self._seed_todo_ids(store, sid)) == 3  # same todo reused

    def test_two_calls_after_a_failed_seed_mint_exactly_one_new_job(
        self, store: Any
    ) -> None:
        """Idem holds: once the repair mints a fresh (non-terminal) job, a
        SECOND ``dispatch_autocatpath`` call right after must not mint yet
        another one — the fresh job itself now reads as "handled"."""
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        job0_id, _m = self._seed_job_for(store, sid, 0)
        store.add_tag(
            job0_id,
            Tag.closed("STATUS", "failed"),
            set_by="system",
            replace_prefix=True,
        )

        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        assert len(self._seed_jobs(store, sid)) == 4  # not 5

    def test_default_tier_is_neb_config_and_pathway_meta_unchanged(
        self, store: Any
    ) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)  # no tier= given
        seed_jobs = self._seed_jobs(store, sid)
        assert seed_jobs
        # the neb tier overlays the fast-screening NEB stack; the rest of the
        # reaction config is carried through untouched.
        expected = {
            **self._RX,
            "search": {
                "neb_schedule": "best_first",
                "neb_optimizer": "neb-ode",
                "neb_batched": True,
                "neb_multistart": 3,
            },
        }
        for _jid, jmeta in seed_jobs:
            assert jmeta["params"]["config"] == expected
        (agg_id,) = self._agg_todo_ids(store, sid)
        agg_params = (store.fetch_refs_by_ids({agg_id})[agg_id].meta or {}).get(
            "params"
        ) or {}
        pw = store.get_ref(kind="pathway", id=agg_params["pathway_slug"])
        assert pw is not None and pw.meta.get("tier") == "neb"

    def test_screening_tier_overlays_config_and_stamps_the_pathway(
        self, store: Any
    ) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(
            store, sid, self._RX, tier=compute_mod._TIER_SCREENING
        )
        seed_jobs = self._seed_jobs(store, sid)
        assert seed_jobs
        for _jid, jmeta in seed_jobs:
            cfg = jmeta["params"]["config"]
            assert cfg["search"]["screening"] is True
            assert cfg["template"] == "parked"
        (agg_id,) = self._agg_todo_ids(store, sid)
        agg_params = (store.fetch_refs_by_ids({agg_id})[agg_id].meta or {}).get(
            "params"
        ) or {}
        pw = store.get_ref(kind="pathway", id=agg_params["pathway_slug"])
        assert pw is not None and pw.meta.get("tier") == "screening"

    def test_screening_and_neb_tiers_content_address_onto_distinct_pathways(
        self, store: Any
    ) -> None:
        """The tier overlay folds into the content key, so a promotion (a
        fresh dispatch at a different tier) mints its OWN job/pathway tree
        rather than clobbering the prior tier's."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(
            store, sid, self._RX, tier=compute_mod._TIER_SCREENING
        )
        compute_mod.dispatch_autocatpath(
            store, sid, self._RX, tier=compute_mod._TIER_NEB
        )
        assert len(self._agg_todo_ids(store, sid)) == 2

    def test_engine_bump_forces_fresh_dispatch(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """A new autocatpath build (a changed engine token) must re-key so the
        candidate is re-scored instead of deduping onto the stale job — the fix
        for the qu164903 empty-frontier trap (21 candidates pinned on 0.1.1)."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.1.1")
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        # Same geometry + config, but the engine was redeployed → new token.
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.4.0")
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        # Two distinct trees (2 aggregate todos, 3 seeds each) — the second
        # tree did NOT collapse onto the stale one.
        assert len(self._agg_todo_ids(store, sid)) == 2
        assert len(self._seed_jobs(store, sid)) == 6

    def test_content_key_change_supersedes_stale_computing_pathway(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """gr197692: an engine bump (or any content-key change) for the SAME
        (candidate, tier) mints a fresh content-addressed pathway rather than
        reusing the old one — the prior still-"computing" pathway must be
        stamped superseded in the same mint, or it's stranded forever
        (nothing else ever writes it to a terminal state)."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.1.1")
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        first_id = compute_mod._find_tier_pathway(store, sid, compute_mod._TIER_NEB)
        assert first_id is not None

        # Same geometry + config, but the engine was redeployed → new token.
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.4.0")
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        second_id = compute_mod._find_tier_pathway(store, sid, compute_mod._TIER_NEB)
        assert second_id is not None and second_id != first_id

        first_meta = store.fetch_refs_by_ids({first_id})[first_id].meta or {}
        assert first_meta.get("status") == "superseded"
        assert first_meta.get("superseded_by") == second_id

        second_meta = store.fetch_refs_by_ids({second_id})[second_id].meta or {}
        assert second_meta.get("status") == "computing"

    def test_ready_prior_same_reaction_is_superseded(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """A re-dispatch that mints a new pathway (content-key change)
        IS the fresher evaluation of the same reaction — the pinned
        ``ready`` pathway's own content_key never moves, so the mint
        stamps it superseded for the read-side stale check to see."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.1.1")
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        first_id = compute_mod._find_tier_pathway(store, sid, compute_mod._TIER_NEB)
        assert first_id is not None
        store.stamp_ref_meta(first_id, {"status": "ready"})

        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.4.0")
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        second_id = compute_mod._find_tier_pathway(store, sid, compute_mod._TIER_NEB)
        assert second_id is not None and second_id != first_id

        first_meta = store.fetch_refs_by_ids({first_id})[first_id].meta or {}
        assert first_meta.get("status") == "superseded"
        assert first_meta.get("superseded_by") == second_id

    def test_ready_prior_different_reaction_is_never_touched(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """A "ready" prior for a DIFFERENT reaction under the same
        candidate keeps standing: the supersede compares the reaction
        part of the content-key inputs (``meta.reaction_key``), not the
        slug — two reactions under one candidate hold independent
        pathways."""
        other_rx = {"substrate": "CO", "target": "CH3OH", "network": "co2r"}
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.1.1")
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        first_id = compute_mod._find_tier_pathway(store, sid, compute_mod._TIER_NEB)
        assert first_id is not None
        store.stamp_ref_meta(first_id, {"status": "ready"})

        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.4.0")
        compute_mod.dispatch_autocatpath(store, sid, other_rx)

        first_meta = store.fetch_refs_by_ids({first_id})[first_id].meta or {}
        assert first_meta.get("status") == "ready"
        assert "superseded_by" not in first_meta

    def test_ready_prior_without_reaction_key_is_never_touched(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """A "ready" prior that predates the reaction_key stamp (null in
        meta) can't be proven same-reaction — conservative: untouched."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.1.1")
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        first_id = compute_mod._find_tier_pathway(store, sid, compute_mod._TIER_NEB)
        assert first_id is not None
        store.stamp_ref_meta(first_id, {"status": "ready", "reaction_key": None})

        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.4.0")
        compute_mod.dispatch_autocatpath(store, sid, self._RX)

        first_meta = store.fetch_refs_by_ids({first_id})[first_id].meta or {}
        assert first_meta.get("status") == "ready"
        assert "superseded_by" not in first_meta

    def test_pathway_mint_stamps_the_reaction_key(self, store: Any) -> None:
        """``meta.reaction_key`` lands on the minted pathway — the dispatch
        spec's canonical hash (tier overlay folded, no engine token, no
        slab), readable by the supersede check above."""
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        pw_id = compute_mod._find_tier_pathway(store, sid, compute_mod._TIER_NEB)
        assert pw_id is not None
        meta = store.fetch_refs_by_ids({pw_id})[pw_id].meta or {}
        assert meta.get("reaction_key") == compute_mod._autocatpath_reaction_key(
            compute_mod._apply_tier_config(self._RX, compute_mod._TIER_NEB)
        )

    def test_redispatch_candidates_reevaluates_all_non_ruled_out(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """P0: after an engine bump, redispatch_candidates mints fresh jobs for
        every candidate (skipping ruled-out ones) instead of deduping onto the
        stale completed jobs."""
        from precis.store import Tag

        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        store.stamp_ref_meta(qid, {"reaction_config": self._RX})
        # two DISTINCT candidates serving the quest; one gets ruled out
        spec2 = {
            "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
            "ops": [{"op": "add_atom", "element": "Ni", "frac": [0.0, 0.0, 0.5]}],
        }
        good = compute_mod.ensure_candidate(
            store, qid, {"name": "good", "structure": _SPEC}
        )
        bad = compute_mod.ensure_candidate(
            store, qid, {"name": "bad", "structure": spec2}
        )
        assert good is not None and bad is not None and good != bad
        store.add_tag(bad, Tag.open("ruled-out:preflight"), set_by="system")
        # initial dispatch under the old engine
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.1.1")
        compute_mod.dispatch_autocatpath(store, good, self._RX)
        # engine redeployed → re-dispatch re-keys and re-scores the good one only
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.4.0")
        note = compute_mod.redispatch_candidates(store, qid)
        assert "re-dispatched 1 candidate" in note
        assert len(self._agg_todo_ids(store, good)) == 2
        assert len(self._seed_jobs(store, good)) == 6
        assert self._agg_todo_ids(store, bad) == []

    def test_redispatch_candidates_rescores_at_each_candidates_own_rung(
        self, store: Any
    ) -> None:
        """A re-score re-runs each candidate at its highest completed rung: a
        verify-rung candidate at verify (not one rung down), a screening-only
        candidate on a ladder quest at screening (not an unearned neb)."""
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        store.stamp_ref_meta(
            qid, {"reaction_config": self._RX, "fidelity_levels": True}
        )
        spec2 = {
            "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
            "ops": [{"op": "add_atom", "element": "Ni", "frac": [0.0, 0.0, 0.5]}],
        }
        verified = compute_mod.ensure_candidate(
            store, qid, {"name": "verified", "structure": _SPEC}
        )
        screened = compute_mod.ensure_candidate(
            store, qid, {"name": "screened", "structure": spec2}
        )
        assert verified is not None and screened is not None
        store.stamp_ref_meta(verified, {"tier": compute_mod._TIER_VERIFY})
        store.stamp_ref_meta(screened, {"tier": compute_mod._TIER_SCREENING})

        tp = compute_mod._find_tier_pathway
        dry = compute_mod.redispatch_candidates(store, qid, dry_run=True)
        assert dry == "would re-dispatch 2 candidate(s): screening 1, verify 1"
        assert tp(store, verified, compute_mod._TIER_VERIFY) is None

        note = compute_mod.redispatch_candidates(store, qid)
        assert note.endswith("(screening 1, verify 1)")

        assert tp(store, verified, compute_mod._TIER_VERIFY) is not None
        assert tp(store, verified, compute_mod._TIER_NEB) is None
        assert tp(store, screened, compute_mod._TIER_SCREENING) is not None
        assert tp(store, screened, compute_mod._TIER_NEB) is None

    def test_redispatch_only_restricts_to_named_candidates(self, store: Any) -> None:
        """`only=` re-runs just the named candidates (a ranked batch); the dry
        run lists each st<id> -> rung; a non-candidate id is refused by name."""
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        store.stamp_ref_meta(qid, {"reaction_config": self._RX})
        spec2 = {
            "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
            "ops": [{"op": "add_atom", "element": "Ni", "frac": [0.0, 0.0, 0.5]}],
        }
        first = compute_mod.ensure_candidate(
            store, qid, {"name": "first", "structure": _SPEC}
        )
        second = compute_mod.ensure_candidate(
            store, qid, {"name": "second", "structure": spec2}
        )
        assert first is not None and second is not None

        dry = compute_mod.redispatch_candidates(store, qid, dry_run=True, only=[first])
        assert dry.splitlines() == [
            "would re-dispatch 1 candidate(s): neb 1",
            f"  st{first} → neb",
        ]
        assert self._agg_todo_ids(store, first) == []

        both = compute_mod.redispatch_candidates(
            store, qid, dry_run=True, only=[second, first]
        )
        assert both.splitlines()[1:] == [f"  st{second} → neb", f"  st{first} → neb"]

        from precis.store import Tag

        store.add_tag(second, Tag.open("ruled-out:preflight"), set_by="system")
        skipped = compute_mod.redispatch_candidates(
            store, qid, dry_run=True, only=[first, second]
        )
        assert skipped.splitlines()[0].endswith(f"; skipped (ruled out): st{second}")
        store.remove_tag(second, Tag.open("ruled-out:preflight"))

        refused = compute_mod.redispatch_candidates(store, qid, only=[first, 999999])
        assert "refused" in refused and "st999999" in refused
        assert self._agg_todo_ids(store, first) == []

        note = compute_mod.redispatch_candidates(store, qid, only=[first])
        assert "re-dispatched 1 candidate" in note
        assert len(self._agg_todo_ids(store, first)) == 1
        assert self._agg_todo_ids(store, second) == []

    def test_redispatch_ack_reports_minted_seeds_per_node_and_warns_on_zero(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """gr496163: the ack counts seeds newly minted per target node, not
        the ``autocatpath[`` prefix (which a ``(0 new)`` dispatch also has)."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, "node-a,node-b")
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        store.stamp_ref_meta(qid, {"reaction_config": self._RX})
        sid = self._candidate(store, qid)

        first = compute_mod.redispatch_candidates(store, qid, only=[sid])
        assert "3 new seed(s) minted [node-a 2, node-b 1]" in first, first
        assert "WARNING" not in first

        again = compute_mod.redispatch_candidates(store, qid, only=[sid])
        assert "WARNING 0 new seeds minted" in again, again
        assert "re-dispatched 1 candidate(s)" in again

    def _two_candidates(self, store: Any) -> tuple[int, int, int]:
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        store.stamp_ref_meta(qid, {"reaction_config": self._RX})
        spec2 = {
            "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
            "ops": [{"op": "add_atom", "element": "Ni", "frac": [0.0, 0.0, 0.5]}],
        }
        first = compute_mod.ensure_candidate(
            store, qid, {"name": "first", "structure": _SPEC}
        )
        second = compute_mod.ensure_candidate(
            store, qid, {"name": "second", "structure": spec2}
        )
        assert first is not None and second is not None
        return qid, first, second

    def test_redispatch_node_pins_every_new_seed(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """gr496506: --node overrides the env round-robin for the new seeds."""
        a, b = f"na-{uuid4().hex[:6]}", f"nb-{uuid4().hex[:6]}"
        monkeypatch.setenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, f"{a},{b}")
        qid, first, _second = self._two_candidates(store)
        note = compute_mod.redispatch_candidates(store, qid, only=[first], node=b)
        assert f"3 new seed(s) minted [{b} 3]" in note, note
        targets = {
            (j.get("params") or {})["target_node"]
            for _id, j in self._seed_jobs(store, first)
        }
        assert targets == {b}

    def test_redispatch_node_refuses_a_retired_lane_and_mints_nothing(
        self, store: Any, monkeypatch: Any
    ) -> None:
        live, retired = f"live-{uuid4().hex[:6]}", f"gone-{uuid4().hex[:6]}"
        self._ssh_node_pass_log(store, live, age_hours=0.01)
        self._ssh_node_pass_log(store, retired, age_hours=30)
        monkeypatch.setenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, f"{live},{retired}")
        qid, first, _second = self._two_candidates(store)
        for dry in (True, False):
            note = compute_mod.redispatch_candidates(
                store, qid, only=[first], node=retired, dry_run=dry
            )
            assert note.startswith("redispatch refused"), note
            assert retired in note
        assert self._agg_todo_ids(store, first) == []

    def test_redispatch_node_refuses_an_unknown_host(self, store: Any) -> None:
        store.sync_host_resource_slots("spruce-x", {"gpu": 1})
        qid, first, _second = self._two_candidates(store)
        note = compute_mod.redispatch_candidates(store, qid, node="typo-node")
        assert note.startswith("redispatch refused")
        assert "typo-node" in note and "spruce-x" in note
        assert self._agg_todo_ids(store, first) == []

    def test_redispatch_node_and_spread_are_alternatives(self, store: Any) -> None:
        qid, first, _second = self._two_candidates(store)
        note = compute_mod.redispatch_candidates(store, qid, node="x", spread=True)
        assert note.startswith("redispatch refused") and "one" in note
        assert self._agg_todo_ids(store, first) == []

    def test_redispatch_spread_balances_an_idle_pair_deterministically(
        self, store: Any, monkeypatch: Any
    ) -> None:
        a, b = f"na-{uuid4().hex[:6]}", f"nb-{uuid4().hex[:6]}"
        monkeypatch.setenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, f"{b},{a}")
        qid, first, _second = self._two_candidates(store)
        note = compute_mod.redispatch_candidates(store, qid, only=[first], spread=True)
        assert f"3 new seed(s) minted [{a} 2, {b} 1]" in note, note
        assert f"[{a} 0, {b} 0]" in note, note

    def test_redispatch_spread_sends_new_seeds_to_the_idle_node(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """gr496506: the queued seeds already on one node count as its load,
        so the next batch goes to the free node, and the ack names both."""
        busy, idle = f"na-{uuid4().hex[:6]}", f"nb-{uuid4().hex[:6]}"
        monkeypatch.setenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, f"{busy},{idle}")
        qid, first, second = self._two_candidates(store)
        compute_mod.redispatch_candidates(store, qid, only=[first], node=busy)
        assert compute_mod._gpu_node_load(store, [busy, idle]) == {busy: 3, idle: 0}
        dry = compute_mod.redispatch_candidates(
            store, qid, only=[second], spread=True, dry_run=True
        )
        assert f"[{busy} 3, {idle} 0]" in dry, dry
        note = compute_mod.redispatch_candidates(store, qid, only=[second], spread=True)
        assert f"3 new seed(s) minted [{idle} 3]" in note, note
        assert f"spread over live nodes by load [{busy} 3, {idle} 0]" in note

    def test_redispatch_spread_skips_a_retired_lane_node(
        self, store: Any, monkeypatch: Any
    ) -> None:
        live, retired = f"live-{uuid4().hex[:6]}", f"gone-{uuid4().hex[:6]}"
        self._ssh_node_pass_log(store, live, age_hours=0.01)
        self._ssh_node_pass_log(store, retired, age_hours=30)
        monkeypatch.setenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, f"{retired},{live}")
        qid, first, _second = self._two_candidates(store)
        note = compute_mod.redispatch_candidates(store, qid, only=[first], spread=True)
        assert f"3 new seed(s) minted [{live} 3]" in note, note
        assert retired not in note

    def test_redispatch_tier_without_a_completed_rung_uses_the_entry_rung(
        self, store: Any
    ) -> None:
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        sid = self._candidate(store, qid)
        ref = store.fetch_refs_by_ids({sid})[sid]
        assert compute_mod._redispatch_tier(store, qid, ref) == compute_mod._TIER_NEB
        store.stamp_ref_meta(qid, {"fidelity_levels": True})
        assert (
            compute_mod._redispatch_tier(store, qid, ref) == compute_mod._TIER_SCREENING
        )
        # pre-ladder stamp alone counts as a completed rung
        store.stamp_ref_meta(sid, {"barrier_fidelity": compute_mod._TIER_NEB})
        ref = store.fetch_refs_by_ids({sid})[sid]
        assert compute_mod._redispatch_tier(store, qid, ref) == compute_mod._TIER_NEB

    def test_retry_tier_reads_the_failed_runs_pathway(self, store: Any) -> None:
        """An infra retry re-runs the failed run's rung: a failed screening
        seed retries at screening, not neb."""
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(
            store, sid, self._RX, tier=compute_mod._TIER_SCREENING
        )
        pid = compute_mod._find_tier_pathway(store, sid, compute_mod._TIER_SCREENING)
        assert pid is not None
        job_meta = {"job_type": "autocatpath_seed", "params": {"pathway_ref_id": pid}}
        assert compute_mod._retry_tier(store, job_meta) == compute_mod._TIER_SCREENING
        # a legacy job with no pathway id retries at neb, even on a candidate
        # since promoted to verify (orchestrator review 2026-10-02)
        store.stamp_ref_meta(sid, {"tier": compute_mod._TIER_VERIFY})
        assert compute_mod._retry_tier(store, {}) == compute_mod._TIER_NEB

    def test_candidate_ids_ignore_non_structure_serves_links(self, store: Any) -> None:
        """A quest's `serves` in-links mix structures with papers/dossier/todos;
        redispatch + reset act on structures only (a paper has no slab to export)."""
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        sid = self._candidate(store, qid)
        other = _mk_quest(store, "some other ref")  # a non-structure serves-link
        with store.tx() as conn:
            store.add_link(
                src_ref_id=other, dst_ref_id=qid, relation="serves", conn=conn
            )
        assert compute_mod._candidate_struct_ids(store, qid) == [sid]

    def test_reset_compute_wipes_stale_history_keeps_designs(self, store: Any) -> None:
        """reset_compute nulls stale barrier measures + drops ruled-out and
        graduation tags for a clean re-run, without deleting the candidate."""
        from precis.store import Tag

        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        store.stamp_ref_meta(qid, {"reaction_config": self._RX})
        sid = self._candidate(store, qid)
        # simulate a stale, untrusted, graduated candidate
        store.stamp_ref_meta(
            sid,
            {
                "barrier": 0.64,
                "barrier_trusted": False,
                "barrier_neb_failed": 3,
                "energy": -179.6,
                "quest_autocatpath_harvested_upto": 42,
                # legacy 0.5.2-era selectivity key — may still sit on a
                # candidate measured before the scorecard swap
                "side_span_margin": 0.35,
            },
        )
        store.add_tag(sid, Tag.open("ruled-out:preflight"), set_by="system")
        store.add_tag(sid, Tag.open("needs-experiment"), set_by="system")

        note = compute_mod.reset_compute(store, qid)
        assert "reset 1 candidate" in note

        meta = store.fetch_refs_by_ids({sid})[sid].meta
        assert meta.get("barrier") is None  # stale barrier nulled
        assert meta.get("barrier_trusted") is None
        assert meta.get("side_span_margin") is None  # legacy key nulled too
        assert meta.get("energy") == -179.6  # relax lane untouched
        # bookmark PRESERVED — nulling it to 0 would re-harvest the stale
        # completed job and re-stamp the barrier this reset just cleared.
        assert meta.get("quest_autocatpath_harvested_upto") == 42
        tags = {str(t) for t in store.tags_for(sid)}
        assert not any(t.startswith("ruled-out:") for t in tags)  # rule-out dropped
        assert "needs-experiment" not in tags  # false graduation dropped

    def test_roundtrip_dispatch_then_harvest(self, store: Any) -> None:
        """Dispatch mints a tree the harvest can read back once the seed fan-
        out resolves — the two halves wire together (the parent_id contract,
        now via the aggregate todo). Simulate every seed succeeding (auto_check
        + dispatch pass promote the aggregate job) and the ssh_node worker's
        aggregate dispatch emitting a barrier onto ITS meta, then harvest lifts
        it onto the candidate."""
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        sid = self._candidate(store, qid)
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=5,
            max_disp=0.0,
            energy=-10.0,
        )
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        job_id = self._promote_aggregate(store, sid)
        # the ssh_node worker's aggregate dispatch emits the scalar summary
        # onto the job meta
        store.stamp_ref_meta(job_id, {"barrier": 0.33, "span": 0.9})
        compute_mod.harvest_measures(store, qid)
        assert store.fetch_refs_by_ids({sid})[sid].meta["barrier"] == 0.33
        fr = quest_frontier(store, qid)
        assert [c.ref_id for c in fr.frontier] == [sid]  # ranked on the barrier

    def test_missing_structure_degrades(self, store: Any) -> None:
        note = compute_mod.dispatch_autocatpath(store, 999_999, self._RX)
        assert "skipped" in note and "not found" in note

    def test_empty_config_skipped(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        note = compute_mod.dispatch_autocatpath(store, sid, {})
        assert "skipped" in note
        assert compute_mod._fresh_autocatpath_jobs(store, sid, 0) == []

    def test_routed_job_pins_cuda_device(self, store: Any, monkeypatch: Any) -> None:
        """A GPU-routed autocatpath job gets ``mlip.device=cuda`` and
        ``mlip.dtype=mixed`` injected (autocatpath defaults to cpu/float64 → the
        GPU sits idle and every eval runs full float64 otherwise); the caller's
        config dict is not mutated and its other keys are preserved."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, "spruce")
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        _job_id, jmeta = self._seed_jobs(store, sid)[0]
        cfg = (jmeta.get("params") or {})["config"]
        assert cfg["mlip"]["device"] == "cuda"
        assert cfg["mlip"]["dtype"] == "mixed"
        assert cfg["substrate"] == "NO"  # original keys ride along
        assert "mlip" not in self._RX  # caller's dict untouched

    # ── gr491506: GB10 unified-memory guard — fixed neb_pool_size ────────

    _RX_MACE = {
        "substrate": "NO",
        "target": "NH3",
        "network": "ammonia",
        "mlip": {"backend": "mace", "model": "medium"},
    }

    def test_routed_mace_run_pins_neb_pool_size(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """gr491506: a GPU-routed MACE run carries a fixed
        ``search.neb_pool_size`` — 'auto' pooled 37 bands into one MACE
        forward on jo489257 and OOM-killed the GB10 host."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, "spruce")
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX_MACE)
        _job_id, jmeta = self._seed_jobs(store, sid)[0]
        cfg = (jmeta.get("params") or {})["config"]
        assert cfg["search"]["neb_pool_size"] == (compute_mod._GB10_MACE_NEB_POOL_SIZE)
        assert "search" not in self._RX_MACE  # caller's dict untouched

    def test_routed_non_mace_run_carries_no_neb_pool_size(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """Non-MACE backends keep the engine default — EMT allocates no
        driver memory, so the GB10 guard must not touch it."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, "spruce")
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)  # no mlip → emt
        _job_id, jmeta = self._seed_jobs(store, sid)[0]
        cfg = (jmeta.get("params") or {})["config"]
        assert "neb_pool_size" not in cfg["search"]

    def test_unrouted_mace_run_carries_no_neb_pool_size(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """The unrouted (CPU, in-process) path is untouched — no
        ``search.neb_pool_size`` is stamped."""
        monkeypatch.delenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, raising=False)
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX_MACE)
        _job_id, jmeta = self._seed_jobs(store, sid)[0]
        cfg = (jmeta.get("params") or {})["config"]
        assert "neb_pool_size" not in cfg["search"]

    def test_explicit_neb_pool_size_override_wins(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """A per-quest ``search.neb_pool_size`` is a hand-tuned choice —
        the guard fills a default, it never overwrites one."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, "spruce")
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        cfg_in = {**self._RX_MACE, "search": {"neb_pool_size": 8}}
        compute_mod.dispatch_autocatpath(store, sid, cfg_in)
        _job_id, jmeta = self._seed_jobs(store, sid)[0]
        cfg = (jmeta.get("params") or {})["config"]
        assert cfg["search"]["neb_pool_size"] == 8

    @pytest.mark.parametrize(
        ("wall_pin", "wall_seconds"),
        [
            (None, 86400),
            ("x", 86400),
            ("129600", 129600),
            ("999999", 172800),
            ("0", 60),
        ],
    )
    def test_wall_seconds_env_reaches_the_job_and_the_ssh_node_lease(
        self, store: Any, monkeypatch: Any, wall_pin: str | None, wall_seconds: int
    ) -> None:
        """``PRECIS_AUTOCATPATH_WALL_SECONDS`` must reach the dispatched job's
        ``resources.wall_seconds`` (the field ``ssh_node``'s ``_lease_seconds``
        reads to size the lease) — a wiring regression, not just a unit check
        of either side in isolation."""
        from precis.workers.executors import ssh_node

        if wall_pin is None:
            monkeypatch.delenv(compute_mod._AUTOCATPATH_WALL_SECONDS_ENV, raising=False)
        else:
            monkeypatch.setenv(compute_mod._AUTOCATPATH_WALL_SECONDS_ENV, wall_pin)
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        _job_id, jmeta = self._seed_jobs(store, sid)[0]
        params = jmeta.get("params") or {}
        assert params["resources"]["wall_seconds"] == wall_seconds
        # The stored job meta drives the lease and detached deadline.
        full_meta = {"params": params}
        assert ssh_node._wall_bound_seconds(full_meta) == wall_seconds + 3600
        assert ssh_node._lease_seconds(full_meta) == max(7200, wall_seconds + 3600)

    def _aggregate_params(self, store: Any, sid: int) -> list[dict]:
        with store.pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT meta FROM refs
                 WHERE kind = 'todo' AND retired_at IS NULL
                   AND parent_id = %s
                   AND meta->>'job_type' = 'autocatpath_aggregate'
                """,
                (sid,),
            ).fetchall()
        return [(r[0] or {}).get("params") or {} for r in rows]

    def test_seed_cpuset_env_stamps_seed_jobs_only(
        self, store: Any, monkeypatch: Any
    ) -> None:
        monkeypatch.setenv(compute_mod._AUTOCATPATH_SEED_CPUSET_ENV, "0-4,10-14")
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        seeds = self._seed_jobs(store, sid)
        assert seeds
        for _jid, jmeta in seeds:
            assert jmeta["params"]["resources"]["cpuset"] == "0-4,10-14"
        aggs = self._aggregate_params(store, sid)
        assert aggs
        for agg in aggs:
            assert "cpuset" not in agg["resources"]

    @pytest.mark.parametrize("value", [None, "", "  ", "0-4;10", "abc", "0-"])
    def test_seed_cpuset_unset_or_malformed_is_absent(
        self, store: Any, monkeypatch: Any, value: str | None
    ) -> None:
        if value is None:
            monkeypatch.delenv(compute_mod._AUTOCATPATH_SEED_CPUSET_ENV, raising=False)
        else:
            monkeypatch.setenv(compute_mod._AUTOCATPATH_SEED_CPUSET_ENV, value)
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        seeds = self._seed_jobs(store, sid)
        assert seeds
        for _jid, jmeta in seeds:
            assert "cpuset" not in jmeta["params"]["resources"]
        for agg in self._aggregate_params(store, sid):
            assert "cpuset" not in agg["resources"]

    @pytest.mark.parametrize(
        ("wall_pin", "wall_seconds"),
        [
            (None, 172800),
            ("x", 172800),
            ("129600", 129600),
            ("999999", 172800),
            ("0", 60),
        ],
    )
    def test_verify_wall_pin_reaches_verify_job_and_lease_only(
        self, store: Any, monkeypatch: Any, wall_pin: str | None, wall_seconds: int
    ) -> None:
        """``PRECIS_AUTOCATPATH_VERIFY_WALL_SECONDS`` sizes the verify tier's
        job + lease; the general value still governs other tiers."""
        from precis.workers.executors import ssh_node

        monkeypatch.setenv(compute_mod._AUTOCATPATH_WALL_SECONDS_ENV, "9000")
        if wall_pin is None:
            monkeypatch.delenv(
                compute_mod._AUTOCATPATH_VERIFY_WALL_SECONDS_ENV, raising=False
            )
        else:
            monkeypatch.setenv(
                compute_mod._AUTOCATPATH_VERIFY_WALL_SECONDS_ENV, wall_pin
            )
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(
            store, sid, self._RX, tier=compute_mod._TIER_VERIFY
        )
        _job_id, jmeta = self._seed_jobs(store, sid)[0]
        params = jmeta.get("params") or {}
        assert params["resources"]["wall_seconds"] == wall_seconds
        full_meta = {"params": params}
        assert ssh_node._wall_bound_seconds(full_meta) == wall_seconds + 3600
        assert ssh_node._lease_seconds(full_meta) == max(7200, wall_seconds + 3600)
        assert compute_mod._autocatpath_wall_seconds("neb") == 9000
        assert compute_mod._autocatpath_wall_seconds() == 9000

    def test_unset_verify_pin_falls_back_to_verify_floor(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """Verify pin unset → ``max(general, _DEFAULT_VERIFY_WALL_SECONDS)``:
        exhaustive verify retains its longer budget even with a shorter
        general pin."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_WALL_SECONDS_ENV, "9000")
        monkeypatch.delenv(
            compute_mod._AUTOCATPATH_VERIFY_WALL_SECONDS_ENV, raising=False
        )
        assert compute_mod._autocatpath_wall_seconds("verify") == (
            compute_mod._DEFAULT_VERIFY_WALL_SECONDS
        )
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(
            store, sid, self._RX, tier=compute_mod._TIER_VERIFY
        )
        _job_id, jmeta = self._seed_jobs(store, sid)[0]
        assert jmeta["params"]["resources"]["wall_seconds"] == (
            compute_mod._DEFAULT_VERIFY_WALL_SECONDS
        )
        # The verify floor is the clamp ceiling: a larger general pin
        # cannot push past it, and a shorter pin cannot pull verify below it.
        monkeypatch.setenv(compute_mod._AUTOCATPATH_WALL_SECONDS_ENV, "999999")
        assert compute_mod._autocatpath_wall_seconds() == 172_800
        assert compute_mod._autocatpath_wall_seconds("verify") == 172_800
        # clamp; a malformed verify pin falls back to the floor
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERIFY_WALL_SECONDS_ENV, "999999")
        assert compute_mod._autocatpath_wall_seconds("verify") == 172_800
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERIFY_WALL_SECONDS_ENV, "x")
        assert compute_mod._autocatpath_wall_seconds("verify") == 172_800

    def test_verify_floor_clears_the_censored_seed_tail(self) -> None:
        """gr614723: verify exhausted the previous 25 h runner deadline.
        Its 48 h default plus the unchanged one-hour margin gives 49 h."""
        from precis.workers.executors import ssh_node

        assert compute_mod._DEFAULT_VERIFY_WALL_SECONDS == 172_800
        params = {
            "resources": {"wall_seconds": compute_mod._DEFAULT_VERIFY_WALL_SECONDS}
        }
        assert ssh_node._wall_bound_seconds({"params": params}) == 176_400
        assert ssh_node._lease_seconds({"params": params}) == 176_400

    def test_unrouted_job_leaves_device_unset(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """Without a route node there's no GPU to pin — no mlip.device/dtype is
        added (in-process EMT demo path). The neb-tier best_first overlay is
        node-independent, so it's still present."""
        monkeypatch.delenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, raising=False)
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        _job_id, jmeta = self._seed_jobs(store, sid)[0]
        cfg = (jmeta.get("params") or {})["config"]
        assert "mlip" not in cfg  # no GPU pin
        assert cfg["search"]["neb_schedule"] == "best_first"

    # ── gr172886: capability-map route resolution + null-route guard ───────

    def test_capability_default_routes_to_gpu_host(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """With the env unset, a GPU-advertising host in resource_slots is
        picked as the route node (deterministic, lowest-sorted GPU host) —
        the out-of-daemon caller (e.g. ``precis quest redispatch`` from a
        plain shell) no longer null-routes onto random EMT."""
        monkeypatch.delenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, raising=False)
        store.sync_host_resource_slots("spruce", {"gpu": 1})
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        sid = self._candidate(store, qid)
        note = compute_mod.dispatch_autocatpath(store, sid, self._RX)
        assert note.startswith("autocatpath[")
        _job_id, jmeta = self._seed_jobs(store, sid)[0]
        params = jmeta.get("params") or {}
        assert params["target_node"] == "spruce"
        assert params["force_backend"] != "emt"  # routed → the config's own backend
        assert params["config"]["mlip"]["device"] == "cuda"

    def test_multi_gpu_hosts_fan_seeds_round_robin(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """Every host advertising a live ``gpu`` slot participates: the seed
        fan-out round-robins across the sorted host list instead of pinning
        the whole tree to the first-sorted host, and the (cheap) aggregate
        pins to that first host."""
        monkeypatch.delenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, raising=False)
        store.sync_host_resource_slots("cedar", {"gpu": 1})
        store.sync_host_resource_slots("poplar", {"gpu": 1})
        store.sync_host_resource_slots("spruce", {"gpu": 1})
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        seed_jobs = self._seed_jobs(store, sid)
        targets = [(j.get("params") or {})["target_node"] for _id, j in seed_jobs]
        # default fan-out: 3 seeds × 1 model — one per host, sorted order
        assert targets == ["cedar", "poplar", "spruce"]
        for _id, jmeta in seed_jobs:
            params = jmeta.get("params") or {}
            assert params["force_backend"] != "emt"  # every seed stays routed
            assert params["config"]["mlip"]["device"] == "cuda"
        # the aggregate todo pins to the first routed host
        with store.pool.connection() as conn:
            row = conn.execute(
                """
                SELECT meta FROM refs
                 WHERE parent_id = %s AND kind = 'todo' AND retired_at IS NULL
                """,
                (sid,),
            ).fetchone()
        assert (row[0]["params"] or {})["target_node"] == "cedar"

    def test_env_pin_accepts_comma_separated_node_list(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """The env pin accepts a comma-separated list and round-robins the
        fan-out across it in the operator's order, without consulting
        resource_slots."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, "spruce, cedar")
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        targets = [
            (j.get("params") or {})["target_node"]
            for _id, j in self._seed_jobs(store, sid)
        ]
        assert targets == ["spruce", "cedar", "spruce"]

    @staticmethod
    def _ssh_node_pass_log(store: Any, node: str, *, age_hours: float) -> None:
        """One ``job_ssh_node`` cycle row, as ``runner.run_loop`` logs it."""
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO worker_logs (ts, host, process, level, message, payload) "
                "VALUES (now() - make_interval(secs => %s), %s, "
                "'precis-worker-compute', 'INFO', 'cycle', %s::jsonb)",
                (age_hours * 3600, node, json.dumps({"handler": "job_ssh_node"})),
            )
            conn.commit()

    def test_retired_lane_node_gets_no_seeds(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """gr495691: a node that ran job_ssh_node within the week and went
        silent (lane retired) is skipped; seeds round-robin over the rest."""
        live, retired = f"live-{uuid4().hex[:6]}", f"gone-{uuid4().hex[:6]}"
        self._ssh_node_pass_log(store, live, age_hours=0.01)
        self._ssh_node_pass_log(store, retired, age_hours=30)
        monkeypatch.setenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, f"{retired},{live}")
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        sid = self._candidate(store, qid)
        note = compute_mod.dispatch_autocatpath(store, sid, self._RX)
        assert note.startswith("autocatpath[")
        targets = {
            (j.get("params") or {})["target_node"]
            for _id, j in self._seed_jobs(store, sid)
        }
        assert targets == {live}

    def test_no_live_lane_refuses_with_next_and_mints_nothing(
        self, store: Any, monkeypatch: Any
    ) -> None:
        retired = f"gone-{uuid4().hex[:6]}"
        self._ssh_node_pass_log(store, retired, age_hours=30)
        monkeypatch.setenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, retired)
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        sid = self._candidate(store, qid)
        note = compute_mod.dispatch_autocatpath(store, sid, self._RX)
        assert note.startswith("autocatpath refused")
        assert compute_mod.is_no_live_lane(note)  # the callers' real marker
        assert retired in note
        assert compute_mod._AUTOCATPATH_ROUTE_NODE_ENV in note
        assert self._seed_jobs(store, sid) == []

    def test_service_config_off_lane_is_retired(
        self, store: Any, monkeypatch: Any
    ) -> None:
        node = f"off-{uuid4().hex[:6]}"
        with store.pool.connection() as conn:
            conn.execute(
                "INSERT INTO service_config (host, service, prio) "
                "VALUES (%s, 'job_ssh_node', 0)",
                (node,),
            )
            conn.commit()
        try:
            monkeypatch.setenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, node)
            qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
            sid = self._candidate(store, qid)
            note = compute_mod.dispatch_autocatpath(store, sid, self._RX)
            assert "switched off in service_config" in note
        finally:
            with store.pool.connection() as conn:
                conn.execute("DELETE FROM service_config WHERE host = %s", (node,))
                conn.commit()

    def test_redispatch_refuses_when_no_live_lane_even_on_dry_run(
        self, store: Any, monkeypatch: Any
    ) -> None:
        retired = f"gone-{uuid4().hex[:6]}"
        self._ssh_node_pass_log(store, retired, age_hours=30)
        monkeypatch.setenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, retired)
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        self._candidate(store, qid)
        store.stamp_ref_meta(qid, {"reaction_config": self._RX})
        for dry in (True, False):
            note = compute_mod.redispatch_candidates(store, qid, dry_run=dry)
            assert note.startswith("redispatch refused"), note
            assert retired in note

    def test_null_route_raises_on_multihost_cluster_without_gpu(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """gr172886: env unset AND no host advertises `gpu`, but resource_slots
        spans a real multi-node cluster — this is a prod misconfiguration, not
        dev. Refuse loudly instead of silently minting an unrouted EMT job."""
        monkeypatch.delenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, raising=False)
        store.sync_host_resource_slots("birch", {"cpu": 4})
        store.sync_host_resource_slots("maple", {"cpu": 4})
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        sid = self._candidate(store, qid)
        with pytest.raises(RuntimeError, match="gr172886"):
            compute_mod.dispatch_autocatpath(store, sid, self._RX)
        assert compute_mod._fresh_autocatpath_jobs(store, sid, 0) == []

    def test_dev_emt_path_preserved_when_resource_slots_empty(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """Env unset AND resource_slots empty (dev/CI, no cluster to misroute
        onto) — falls through to the pre-existing unrouted EMT dispatch, no
        raise."""
        monkeypatch.delenv(compute_mod._AUTOCATPATH_ROUTE_NODE_ENV, raising=False)
        assert store.all_resource_slots() == []
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        _job_id, jmeta = self._seed_jobs(store, sid)[0]
        params = jmeta.get("params") or {}
        assert params["target_node"] is None
        assert params["force_backend"] == "emt"

    # ── preflight hard gate (PRECIS_STRUCTURE_PREFLIGHT, default off) ──────

    _BAD_SPEC = {
        "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
        # He is a noble gas — outside MACE_MP_ELEMENTS (element_out_of_box).
        "ops": [{"op": "add_atom", "element": "He", "frac": [0.0, 0.0, 0.5]}],
    }

    def _bad_candidate(self, store: Any, qid: int) -> int:
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "He", "structure": self._BAD_SPEC}
        )
        assert sid is not None
        return sid

    def test_preflight_flag_off_dispatches_bad_candidate_regardless(
        self, store: Any, monkeypatch: Any
    ) -> None:
        monkeypatch.delenv(preflight_mod._PREFLIGHT_ENABLED_ENV, raising=False)
        qid = _mk_quest(store, "A striving")
        sid = self._bad_candidate(store, qid)
        note = compute_mod.dispatch_autocatpath(store, sid, self._RX)
        assert note.startswith(
            "autocatpath["
        )  # current behaviour: dispatches regardless

    def test_preflight_flag_on_skips_bad_candidate_and_stamps_dead_end(
        self, store: Any, monkeypatch: Any
    ) -> None:
        # Create the candidate with the gate OFF — `ensure_candidate` itself
        # calls `StructureHandler.put()` (seam 1), which would otherwise
        # reject this same bad geometry before it ever became a candidate.
        monkeypatch.delenv(preflight_mod._PREFLIGHT_ENABLED_ENV, raising=False)
        qid = _mk_quest(store, "A striving")
        sid = self._bad_candidate(store, qid)
        monkeypatch.setenv(preflight_mod._PREFLIGHT_ENABLED_ENV, "1")
        note = compute_mod.dispatch_autocatpath(store, sid, self._RX)
        assert "failed substrate preflight" in note
        assert compute_mod._fresh_autocatpath_jobs(store, sid, 0) == []  # no job minted
        tags = {str(t) for t in store.tags_for(sid)}
        assert any(t.startswith("ruled-out:preflight") for t in tags)
        # gr-linkify: the logbook's dead-end entry brackets the handle so it
        # linkifies on the web-rendered logbook (BARE_BRACKET_REF_PATTERN
        # only fires inside `[...]`); the candidate slug stays in parens.
        from precis.utils import handle_registry

        handle = handle_registry.try_format("structure", sid)
        assert handle is not None
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        dead_end = next(b for b in logs if f"ruled out [{handle}]" in b.text)
        assert "failed substrate preflight" in dead_end.text

    def test_preflight_flag_on_dispatches_clean_candidate(
        self, store: Any, monkeypatch: Any
    ) -> None:
        monkeypatch.setenv(preflight_mod._PREFLIGHT_ENABLED_ENV, "1")
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        sid = self._candidate(store, qid)  # _SPEC — a single, in-box Fe atom
        note = compute_mod.dispatch_autocatpath(store, sid, self._RX)
        assert note.startswith("autocatpath[")
        assert len(self._seed_jobs(store, sid)) == 3


class TestRequestRerun(TestDispatchAutocatpath):
    """``request_rerun`` — the deliberate same-config replay door
    (gr499904): a fresh nonce-salted job tree next to the earlier result,
    linked ``derived-from`` it, never deduped onto it, bounded to one
    in-flight evaluation per candidate."""

    def _quest_with_rx(self, store: Any) -> int:
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        store.stamp_ref_meta(qid, {"reaction_config": self._RX})
        return qid

    def _settle(self, store: Any, sid: int) -> int:
        """Land the candidate's first eval: mint it, succeed its seeds,
        mint+succeed the aggregate, stamp the pathway ready. Returns the
        prior pathway ref id."""
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        agg_job = self._promote_aggregate(store, sid)
        store.add_tag(
            agg_job,
            Tag.closed("STATUS", "succeeded"),
            set_by="system",
            replace_prefix=True,
        )
        pid = compute_mod._find_tier_pathway(store, sid, compute_mod._TIER_NEB)
        assert pid is not None
        store.stamp_ref_meta(pid, {"status": "ready"})
        return pid

    def test_mint_fresh_tree_linked_to_prior(self, store: Any) -> None:
        qid = self._quest_with_rx(store)
        sid = self._candidate(store, qid)
        prior = self._settle(store, sid)
        note = compute_mod.request_rerun(store, sid)
        assert note.startswith("autocatpath[")
        # A rerun mints a SECOND tree: 3 more seeds, a second T_agg, a new
        # pathway — nothing deduped onto the earlier result.
        assert len(self._seed_jobs(store, sid)) == 6
        assert len(self._agg_todo_ids(store, sid)) == 2
        new_pid = compute_mod._find_tier_pathway(store, sid, compute_mod._TIER_NEB)
        assert new_pid is not None and new_pid != prior
        pw = store.fetch_refs_by_ids({new_pid})[new_pid]
        assert pw.meta["status"] == "computing"
        assert pw.meta["rerun_of"] == prior
        assert pw.meta["rerun_nonce"].startswith(f"rerun:{sid}:neb:")
        links = store.links_for(new_pid, direction="out", relation="derived-from")
        assert [int(l.dst_ref_id) for l in links] == [prior]
        # The earlier result is NOT superseded — it still ranks while the
        # replay runs; comparing the two is the point.
        old = store.fetch_refs_by_ids({prior})[prior]
        assert old.meta["status"] == "ready"

    def test_refuses_while_a_run_is_in_flight(self, store: Any) -> None:
        qid = self._quest_with_rx(store)
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        with pytest.raises(BadInput, match="in flight"):
            compute_mod.request_rerun(store, sid)
        assert len(self._seed_jobs(store, sid)) == 3  # nothing extra minted
        # Same bound once the in-flight run is the rerun itself.
        self._settle(store, sid)
        compute_mod.request_rerun(store, sid)
        with pytest.raises(BadInput, match="in flight"):
            compute_mod.request_rerun(store, sid)
        assert len(self._seed_jobs(store, sid)) == 6

    def test_second_rerun_after_landing(self, store: Any) -> None:
        qid = self._quest_with_rx(store)
        sid = self._candidate(store, qid)
        self._settle(store, sid)
        compute_mod.request_rerun(store, sid)
        # Land the rerun too (succeed every queued seed + its aggregate).
        for job_id, _m in self._seed_jobs(store, sid):
            store.add_tag(
                job_id,
                Tag.closed("STATUS", "succeeded"),
                set_by="system",
                replace_prefix=True,
            )
        from precis.workers.auto_check import run_auto_check_pass
        from precis.workers.dispatch import run_dispatch_pass

        run_auto_check_pass(store)
        run_dispatch_pass(store)
        for _jid, jm in compute_mod._fresh_autocatpath_jobs(store, sid, 0):
            store.add_tag(
                _jid,
                Tag.closed("STATUS", "succeeded"),
                set_by="system",
                replace_prefix=True,
            )
        for pid in compute_mod._computing_pathways(store, sid):
            store.stamp_ref_meta(pid, {"status": "ready"})
        compute_mod.request_rerun(store, sid)  # a second replay is allowed
        assert len(self._seed_jobs(store, sid)) == 9

    def test_refuses_unknown_and_non_candidate(self, store: Any) -> None:
        from precis.errors import NotFound

        with pytest.raises(NotFound):
            compute_mod.request_rerun(store, 99999999)
        qid = self._quest_with_rx(store)
        sid = self._candidate(store, qid)
        other = _mk_quest(store, "A second striving")
        # A structure that serves no quest has no sim lane to rerun.
        lone = self._candidate(store, other)
        store.stamp_ref_meta(other, {"reaction_config": self._RX})
        compute_mod.request_rerun(store, lone)  # fine: it IS a candidate
        sidless = store.insert_ref(
            kind="structure", slug=f"free-{uuid4().hex[:6]}", title="free", meta={}
        )
        with pytest.raises(BadInput, match="not a quest compute candidate"):
            compute_mod.request_rerun(store, int(sidless.id))
        # Compute lane off refuses too.
        store.stamp_ref_meta(qid, {"compute_lane": "off"})
        with pytest.raises(BadInput, match="compute lane is off"):
            compute_mod.request_rerun(store, sid)

    def test_handler_mode_wires_to_request_rerun(self, store: Any) -> None:
        qid = self._quest_with_rx(store)
        sid = self._candidate(store, qid)
        self._settle(store, sid)
        ref = store.fetch_refs_by_ids({sid})[sid]
        resp = StructureHandler(hub=Hub(store=store)).put(id=ref.slug, mode="rerun")
        assert "autocatpath[" in resp.body
        assert len(self._seed_jobs(store, sid)) == 6
        with pytest.raises(BadInput):
            StructureHandler(hub=Hub(store=store)).put(mode="rerun")

    def test_tick_reruns_apply(self, store: Any) -> None:
        qid = self._quest_with_rx(store)
        sid = self._candidate(store, qid)
        self._settle(store, sid)
        ref = store.fetch_refs_by_ids({sid})[sid]
        queued = compute_mod.apply_reruns(
            store, qid, [{"structure": ref.slug, "why": "check"}, {"structure": "nope"}]
        )
        assert queued == 1
        assert len(self._seed_jobs(store, sid)) == 6
        logs = [
            b.text
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        assert any("rerun requested" in t for t in logs)
        assert any("rerun refused" in t and "nope" in t for t in logs)

    def test_seeds_override_mints_the_requested_set(self, store: Any) -> None:
        """gr508948 — multi-seed at dispatch time: ``seeds=[3, 4]`` replaces
        the reaction config's pinned ``[0, 1, 2]`` for this evaluation."""
        qid = self._quest_with_rx(store)
        sid = self._candidate(store, qid)
        self._settle(store, sid)
        note = compute_mod.request_rerun(store, sid, seeds=[3, 4])
        assert note.startswith("autocatpath[") and "seeds=[3, 4]" in note
        jobs = self._seed_jobs(store, sid)
        assert len(jobs) == 3 + 2  # the settled tree's 3 + the rerun's 2
        new = {m["params"]["seed"] for _jid, m in jobs[3:]}
        assert new == {3, 4}
        # The aggregate's recorded config carries the dispatch-time seeds —
        # the same effective config the engine will see.
        (agg_id,) = [t for t in self._agg_todo_ids(store, sid)][1:]
        agg = store.fetch_refs_by_ids({agg_id})[agg_id]
        assert agg.meta["params"]["config"]["search"]["seeds"] == [3, 4]

    def test_rerun_records_requested_seeds_before_any_launch(self, store: Any) -> None:
        """gr525725: queuing a rerun records intent, never fabricated executions."""
        qid = self._quest_with_rx(store)
        sid = self._candidate(store, qid)
        prior = self._settle(store, sid)
        store.stamp_ref_meta(
            prior, {"requested_seeds": [0, 1, 2], "executed_seeds": [0]}
        )

        compute_mod.request_rerun(store, sid, seeds=[2, 3])

        new_pid = compute_mod._find_tier_pathway(store, sid, compute_mod._TIER_NEB)
        assert new_pid is not None and new_pid != prior
        new_meta = store.fetch_refs_by_ids({new_pid})[new_pid].meta
        assert new_meta["requested_seeds"] == [2, 3]
        assert new_meta["executed_seeds"] == []
        assert {
            meta["params"]["seed"] for _, meta in self._seed_jobs(store, sid)[3:]
        } == {2, 3}
        prior_meta = store.fetch_refs_by_ids({prior})[prior].meta
        assert prior_meta["requested_seeds"] == [0, 1, 2]
        assert prior_meta["executed_seeds"] == [0]

    def test_reused_pathway_preserves_seed_execution_metadata(self, store: Any) -> None:
        qid = self._quest_with_rx(store)
        sid = self._candidate(store, qid)
        compute_mod.dispatch_autocatpath(store, sid, self._RX)
        pid = compute_mod._find_tier_pathway(store, sid, compute_mod._TIER_NEB)
        assert pid is not None
        store.stamp_ref_meta(pid, {"requested_seeds": [0, 1, 2], "executed_seeds": [0]})

        compute_mod.dispatch_autocatpath(store, sid, self._RX)

        assert compute_mod._find_tier_pathway(store, sid, compute_mod._TIER_NEB) == pid
        meta = store.fetch_refs_by_ids({pid})[pid].meta
        assert meta["requested_seeds"] == [0, 1, 2]
        assert meta["executed_seeds"] == [0]
        assert len(self._seed_jobs(store, sid)) == 3

    def test_seeds_validation_refuses_bad_lists(self, store: Any) -> None:
        qid = self._quest_with_rx(store)
        sid = self._candidate(store, qid)
        self._settle(store, sid)
        bad: Any
        for bad in ([], [-1], [0, True], list(range(9)), "3", 3):
            with pytest.raises(BadInput):
                compute_mod.request_rerun(store, sid, seeds=bad)
        assert len(self._seed_jobs(store, sid)) == 3  # nothing minted

    def test_seeds_deduped(self, store: Any) -> None:
        qid = self._quest_with_rx(store)
        sid = self._candidate(store, qid)
        self._settle(store, sid)
        compute_mod.request_rerun(store, sid, seeds=[7, 7, 7])
        jobs = self._seed_jobs(store, sid)
        assert len(jobs) == 3 + 1
        assert jobs[-1][1]["params"]["seed"] == 7

    def test_apply_reruns_seeds_passthrough_and_refusal(self, store: Any) -> None:
        qid = self._quest_with_rx(store)
        sid = self._candidate(store, qid)
        self._settle(store, sid)
        ref = store.fetch_refs_by_ids({sid})[sid]
        queued = compute_mod.apply_reruns(
            store,
            qid,
            [
                {"structure": ref.slug, "why": "fresh basin", "seeds": [5]},
                {"structure": ref.slug, "why": "bad", "seeds": ["x"]},
            ],
        )
        assert queued == 1
        jobs = self._seed_jobs(store, sid)
        assert len(jobs) == 3 + 1
        assert jobs[-1][1]["params"]["seed"] == 5
        logs = [
            b.text
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        assert any("rerun refused" in t and "non-negative ints" in t for t in logs)

    def test_apply_reruns_held_by_restale_cap_zero(self, store: Any) -> None:
        """gr543908: the tick's ``reruns`` channel is automatic —
        ``fidelity_restale_cap=0`` drops the whole payload (noted, never
        silent) while the deliberate ``request_rerun`` door stays open."""
        qid = self._quest_with_rx(store)
        store.stamp_ref_meta(qid, {"fidelity_restale_cap": 0})
        sid = self._candidate(store, qid)
        self._settle(store, sid)
        ref = store.fetch_refs_by_ids({sid})[sid]
        queued = compute_mod.apply_reruns(store, qid, [{"structure": ref.slug}])
        assert queued == 0
        assert len(self._seed_jobs(store, sid)) == 3  # nothing new minted
        logs = [
            b.text
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        assert any("rerun refused" in t and "fidelity_restale_cap" in t for t in logs)
        # The deliberate door is not automatic — the hold does not reach it.
        assert compute_mod.request_rerun(store, sid).startswith("autocatpath[")

    def test_rerun_mint_stamps_created_by(self, store: Any) -> None:
        """gr543908: a rerun pathway names the door + actor in
        ``meta.created_by`` — 'who made this' is one meta read."""
        qid = self._quest_with_rx(store)
        sid = self._candidate(store, qid)
        self._settle(store, sid)
        compute_mod.request_rerun(store, sid, by="tester")
        new_pid = compute_mod._find_tier_pathway(store, sid, compute_mod._TIER_NEB)
        assert new_pid is not None
        meta = store.fetch_refs_by_ids({new_pid})[new_pid].meta
        assert meta["created_by"] == "request_rerun by=tester"

    def test_handler_mode_rerun_seeds_arg(self, store: Any) -> None:
        qid = self._quest_with_rx(store)
        sid = self._candidate(store, qid)
        self._settle(store, sid)
        ref = store.fetch_refs_by_ids({sid})[sid]
        resp = StructureHandler(hub=Hub(store=store)).put(
            id=ref.slug, mode="rerun", args={"seeds": [2]}
        )
        assert "autocatpath[" in resp.body
        jobs = self._seed_jobs(store, sid)
        assert len(jobs) == 3 + 1
        assert jobs[-1][1]["params"]["seed"] == 2


class TestReactionCoDispatch:
    """A barrier quest (``meta.reaction_config`` set) co-dispatches autocatpath with
    the relax for each new candidate; a plain quest dispatches relax only. Both
    dispatch fns are stubbed — no real compute, no `pathway` kind needed."""

    def _stub_both(self, monkeypatch: Any) -> tuple[list[int], list[tuple[int, dict]]]:
        relax_calls: list[int] = []
        autocatpath_calls: list[tuple[int, dict]] = []

        def _fake_relax(_store: Any, sid: int, **_kw: Any) -> compute_mod.RelaxDispatch:
            relax_calls.append(sid)
            return compute_mod.RelaxDispatch(f"relax[ml] queued for {sid}", "queued")

        def _fake_autocatpath(_store: Any, sid: int, cfg: dict, **_kw: Any) -> str:
            autocatpath_calls.append((sid, cfg))
            return f"autocatpath[emt] dispatched for {sid} → pathway p"

        monkeypatch.setattr(compute_mod, "dispatch_relax", _fake_relax)
        monkeypatch.setattr(compute_mod, "dispatch_autocatpath", _fake_autocatpath)
        return relax_calls, autocatpath_calls

    _RX = {"substrate": "NO", "target": "NH3", "network": "ammonia"}

    def test_reaction_quest_codispatches_autocatpath(
        self, store: Any, monkeypatch: Any
    ) -> None:
        relax_calls, autocatpath_calls = self._stub_both(monkeypatch)
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst for NO→NH₃")
        store.stamp_ref_meta(qid, {"reaction_config": self._RX})
        step = compute_mod.run_compute_step(
            store, qid, [{"name": "Pd", "structure": _SPEC}]
        )
        assert step.candidates_created == 1
        assert len(relax_calls) == 1
        # autocatpath fired for the same candidate, carrying the reaction config
        assert len(autocatpath_calls) == 1
        assert autocatpath_calls[0][0] == relax_calls[0]
        assert autocatpath_calls[0][1] == self._RX
        assert step.sims_dispatched == 2  # relax + autocatpath

    def test_tick_notes_no_live_lane_refusal_once(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """gr495691: the tick surfaces the refusal (with its ``next:``) once,
        however many proposals it carried, and counts no barrier dispatch."""
        self._stub_both(monkeypatch)
        monkeypatch.setattr(
            compute_mod,
            "dispatch_autocatpath",
            lambda *_a, **_k: _NO_LIVE_LANE_NOTE,
        )
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst for NO→NH₃")
        store.stamp_ref_meta(qid, {"reaction_config": self._RX})
        spec2 = {
            **_SPEC,
            "ops": [{"op": "add_atom", "element": "Pd", "frac": [0, 0, 0.3]}],
        }
        step = compute_mod.run_compute_step(
            store,
            qid,
            [{"name": "Pd", "structure": _SPEC}, {"name": "Pd2", "structure": spec2}],
        )
        held = [n for n in step.notes if "no live lane" in n]
        assert len(held) == 1 and "next:" in held[0]
        assert not any(n.startswith("autocatpath refused") for n in step.notes)
        assert step.sims_dispatched == step.candidates_created  # relax only

    def test_ladder_on_quest_dispatches_screening_tier_first(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """``meta.fidelity_levels=True`` steers a NEW candidate's first
        autocatpath run to the cheap screening rung, not straight to neb."""
        tier_calls: list[Any] = []

        def _fake_autocatpath(_store: Any, sid: int, cfg: dict, **kw: Any) -> str:
            tier_calls.append(kw.get("tier"))
            return f"autocatpath[emt] dispatched for {sid} → pathway p"

        monkeypatch.setattr(
            compute_mod,
            "dispatch_relax",
            lambda *a, **k: compute_mod.RelaxDispatch("relax[ml] queued", "queued"),
        )
        monkeypatch.setattr(compute_mod, "dispatch_autocatpath", _fake_autocatpath)
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst for NO→NH₃")
        store.stamp_ref_meta(
            qid, {"reaction_config": self._RX, "fidelity_levels": True}
        )
        compute_mod.run_compute_step(store, qid, [{"name": "Pd", "structure": _SPEC}])
        assert tier_calls == [compute_mod._TIER_SCREENING]

    def test_ladder_off_quest_dispatches_neb_tier_by_default(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """No ``meta.fidelity_levels`` (the pre-ladder default, and every
        existing quest/test) keeps today's straight-to-NEB dispatch."""
        tier_calls: list[Any] = []

        def _fake_autocatpath(_store: Any, sid: int, cfg: dict, **kw: Any) -> str:
            tier_calls.append(kw.get("tier"))
            return f"autocatpath[emt] dispatched for {sid} → pathway p"

        monkeypatch.setattr(
            compute_mod,
            "dispatch_relax",
            lambda *a, **k: compute_mod.RelaxDispatch("relax[ml] queued", "queued"),
        )
        monkeypatch.setattr(compute_mod, "dispatch_autocatpath", _fake_autocatpath)
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst for NO→NH₃")
        store.stamp_ref_meta(qid, {"reaction_config": self._RX})  # ladder unset
        compute_mod.run_compute_step(store, qid, [{"name": "Pd", "structure": _SPEC}])
        assert tier_calls == [compute_mod._TIER_NEB]

    def test_plain_quest_dispatches_relax_only(
        self, store: Any, monkeypatch: Any
    ) -> None:
        relax_calls, autocatpath_calls = self._stub_both(monkeypatch)
        qid = _mk_quest(store, "A striving")  # no reaction_config
        step = compute_mod.run_compute_step(
            store, qid, [{"name": "Fe", "structure": _SPEC}]
        )
        assert len(relax_calls) == 1
        assert autocatpath_calls == []  # no reaction → no barrier lane
        assert step.sims_dispatched == 1

    def test_no_autocatpath_when_dispatch_off(
        self, store: Any, monkeypatch: Any
    ) -> None:
        relax_calls, autocatpath_calls = self._stub_both(monkeypatch)
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        store.stamp_ref_meta(qid, {"reaction_config": self._RX})
        compute_mod.run_compute_step(
            store, qid, [{"name": "Pd", "structure": _SPEC}], dispatch=False
        )
        assert relax_calls == [] and autocatpath_calls == []  # preview: no compute

    def _stub_relax_cell(self, monkeypatch: Any) -> list[str | None]:
        """Capture the ``cell`` mode each relax dispatch is asked for."""
        seen: list[str | None] = []

        def _fake_relax(
            _s: Any, sid: int, *, cell: str | None = None, **_k: Any
        ) -> compute_mod.RelaxDispatch:
            seen.append(cell)
            return compute_mod.RelaxDispatch(f"relax[ml] queued for {sid}", "queued")

        monkeypatch.setattr(compute_mod, "dispatch_relax", _fake_relax)
        monkeypatch.setattr(
            compute_mod, "dispatch_autocatpath", lambda *a, **k: "autocatpath[emt] → p"
        )
        return seen

    def test_reaction_quest_relaxes_the_slab_box_inplane(
        self, store: Any, monkeypatch: Any
    ) -> None:
        # A barrier (slab) quest evaluates a *relaxed* slab: the relax frees the
        # box in-plane (vacuum pinned) rather than an atoms-only relax.
        seen = self._stub_relax_cell(monkeypatch)
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst for NO→NH₃")
        store.stamp_ref_meta(qid, {"reaction_config": self._RX})
        compute_mod.run_compute_step(store, qid, [{"name": "Pd", "structure": _SPEC}])
        assert seen == ["inplane"]

    def test_plain_quest_relax_stays_atoms_only(
        self, store: Any, monkeypatch: Any
    ) -> None:
        seen = self._stub_relax_cell(monkeypatch)
        qid = _mk_quest(store, "A striving")  # no reaction_config → no slab
        compute_mod.run_compute_step(store, qid, [{"name": "Fe", "structure": _SPEC}])
        assert seen == [None]


class TestTierPromotion:
    """`promote_tiers` — code-driven, no LLM surface: screening→neb and
    neb→verify, each capped + ranked by the quest's rubric, skipping a
    candidate that already has that next-tier pathway dispatched. Real
    ``dispatch_autocatpath`` is stubbed (mirrors `TestReactionCoDispatch`) —
    only the *selection* logic is under test here."""

    _RX = {"substrate": "NO", "target": "NH3", "network": "ammonia"}

    @pytest.fixture(autouse=True)
    def _pathway_schema(self, store: Any) -> None:
        """The promotion-eligibility filter (`_find_tier_pathway`) queries
        ``kind='pathway'`` — needs the plugin's `pathway` kind registered
        (its migration, not the ``autocatpath`` compute package)."""
        from precis.store import Migrator
        from tests.conftest import MIGRATIONS_DIR, _active_dsn

        Migrator(_active_dsn(), Migrator.discover_sources(MIGRATIONS_DIR)).apply_all()

    @pytest.fixture(autouse=True)
    def _pin_engine_version(self, monkeypatch: Any) -> None:
        """Pin the dispatch engine token so the fixtures' ``_NEW`` basis
        (0.23.0) is "current" — the demotion and the restale pass compare
        stamps against the PINNED version
        (:func:`compute._pinned_network_basis`, gr510764), and the real
        dist pin sits above every fixture stamp here."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.23.0")

    def _quest(self, store: Any, **extra_meta: Any) -> int:
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst for NO→NH₃")
        store.stamp_ref_meta(
            qid, {"reaction_config": self._RX, "fidelity_levels": True, **extra_meta}
        )
        return qid

    @staticmethod
    def _spec_for(name: str) -> dict[str, Any]:
        """A candidate spec content-addressed uniquely per `name` — distinct
        candidates need distinct specs (:func:`compute._candidate_slug`
        hashes the spec alone, not the proposal's `name`)."""
        z = 0.01 * len(name)
        return {
            "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
            "ops": [{"op": "add_atom", "element": "Fe", "frac": [0.0, 0.0, z]}],
        }

    def _screening_candidate(
        self, store: Any, qid: int, name: str, u_l_abs: float
    ) -> int:
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": name, "structure": self._spec_for(name)}
        )
        assert sid is not None
        store.stamp_ref_meta(sid, {"tier": "screening", "U_L_abs": u_l_abs})
        return sid

    def _neb_frontier_candidate(
        self, store: Any, qid: int, name: str, barrier: float, energy: float
    ) -> int:
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": name, "structure": self._spec_for(name)}
        )
        assert sid is not None
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=5,
            max_disp=0.0,
            energy=energy,
        )
        store.stamp_ref_meta(
            sid,
            {"barrier": barrier, "barrier_trusted": True, "barrier_fidelity": "neb"},
        )
        return sid

    def _stub_dispatch(self, monkeypatch: Any) -> list[tuple[int, Any]]:
        calls: list[tuple[int, Any]] = []

        def _fake(_store: Any, sid: int, _cfg: dict, **kw: Any) -> str:
            calls.append((sid, kw.get("tier")))
            return f"autocatpath[emt] dispatched for {sid} → pathway p"

        monkeypatch.setattr(compute_mod, "dispatch_autocatpath", _fake)
        return calls

    # -- restale pass (network-basis re-dispatch) ---------------------------

    # A catpath bump changes the coadsorbed network neb/verify build; the
    # screening tier builds parked by decision and is never re-dispatched.
    # stamps as a harvest on engine >= 0.32 writes them (environment basis
    # projected from the pathway config — a legacy one here)
    _OLD = {
        "digest": None,
        "template": "coadsorbed",
        "version": "0.22.0",
        "environment_basis": _LEGACY_ENV_BASIS,
    }
    _NEW = {
        "digest": None,
        "template": "coadsorbed",
        "version": "0.23.0",
        "environment_basis": _LEGACY_ENV_BASIS,
    }
    _PARKED = {"digest": None, "template": "parked", "version": "0.23.0"}

    def _stub_minting_dispatch(
        self, monkeypatch: Any, *, mint: bool = True
    ) -> list[tuple[int, Any]]:
        """Dispatch stub that (like the real one on a changed content key)
        inserts a fresh computing pathway for the (candidate, tier)."""
        calls: list[tuple[int, Any]] = []

        def _fake(store: Any, sid: int, _cfg: dict, **kw: Any) -> str:
            calls.append((sid, kw.get("tier")))
            if mint:
                store.insert_ref(
                    kind="pathway",
                    slug=f"pw-new-{sid}-{len(calls)}",
                    title="pw",
                    meta={
                        "candidate_ref": sid,
                        "tier": kw.get("tier"),
                        "status": "computing",
                    },
                    parent_id=sid,
                )
            return f"autocatpath[emt] dispatched for {sid}"

        monkeypatch.setattr(compute_mod, "dispatch_autocatpath", _fake)
        return calls

    def _restale_quest(self, store: Any, **extra: Any) -> int:
        qid = self._quest(
            store, fidelity_promote_neb=0, fidelity_promote_verify=0, **extra
        )
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "U_L_abs", "sense": "min"}]}
        )
        return qid

    def _stale_candidate(
        self,
        store: Any,
        qid: int,
        name: str,
        u_l_abs: float,
        basis: Any = None,
        tier: str = "neb",
    ) -> int:
        sid = self._screening_candidate(store, qid, name, u_l_abs)
        b = basis or self._OLD
        store.stamp_ref_meta(
            sid,
            {
                "tier": tier,
                "network_basis": b,
                "network_basis_by_key": {"selectivity_margin": b},
            },
        )
        return sid

    def test_restale_honours_cap_best_first(self, store: Any, monkeypatch: Any) -> None:
        calls = self._stub_minting_dispatch(monkeypatch)
        qid = self._restale_quest(store, fidelity_restale_cap=2)
        self._stale_candidate(store, qid, "a", 0.9)
        best = self._stale_candidate(store, qid, "bb", 0.1)
        second = self._stale_candidate(store, qid, "ccc", 0.3)
        current = self._stale_candidate(store, qid, "dddd", 0.0, basis=self._NEW)
        notes = compute_mod.promote_tiers(store, qid)
        assert [sid for sid, _t in calls] == [best, second]  # cap 2, best-first
        assert all(t == compute_mod._TIER_NEB for _s, t in calls)
        assert current not in {sid for sid, _t in calls}
        assert len(notes) == 2

    def test_restale_default_cap_is_two(self, store: Any, monkeypatch: Any) -> None:
        calls = self._stub_minting_dispatch(monkeypatch)
        qid = self._restale_quest(store)  # no fidelity_restale_cap
        for i, name in enumerate(("a", "bb", "ccc", "dddd")):
            self._stale_candidate(store, qid, name, 0.1 * i)
        self._stale_candidate(store, qid, "eeeee", 0.0, basis=self._NEW)
        compute_mod.promote_tiers(store, qid)
        assert len(calls) == 2

    def test_restale_cap_zero_disables(self, store: Any, monkeypatch: Any) -> None:
        calls = self._stub_minting_dispatch(monkeypatch)
        qid = self._restale_quest(store, fidelity_restale_cap=0)
        self._stale_candidate(store, qid, "a", 0.1)
        self._stale_candidate(store, qid, "bb", 0.2, basis=self._NEW)
        assert compute_mod.promote_tiers(store, qid) == []
        assert calls == []

    def test_restale_cap_zero_holds_promote_passes_too(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """gr543908: ``fidelity_restale_cap=0`` is the master hold on every
        automatic re-mint — the promote passes honour it as well, not just
        the restale pass, no matter what their own caps say."""
        calls = self._stub_minting_dispatch(monkeypatch)
        qid = self._quest(
            store,
            fidelity_promote_neb=3,
            fidelity_promote_verify=3,
            fidelity_restale_cap=0,
        )
        self._screening_candidate(store, qid, "a", 0.1)  # screening→neb eligible
        neb = self._neb_frontier_candidate(store, qid, "bb", 0.5, -1.0)
        store.stamp_ref_meta(neb, {"tier": "neb"})  # neb→verify eligible
        self._stale_candidate(store, qid, "ccc", 0.3)  # restale eligible
        assert compute_mod.promote_tiers(store, qid) == []
        assert calls == []

    def test_restale_skips_in_flight_and_current_basis_pathways(
        self, store: Any, monkeypatch: Any
    ) -> None:
        calls = self._stub_minting_dispatch(monkeypatch)
        qid = self._restale_quest(store, fidelity_restale_cap=5)
        self._stale_candidate(store, qid, "bb", 0.0, basis=self._NEW)  # sets current
        in_flight = self._stale_candidate(store, qid, "a", 0.1)
        store.insert_ref(
            kind="pathway",
            slug=f"pw-fl-{in_flight}",
            title="pw",
            meta={
                "candidate_ref": in_flight,
                "tier": "neb",
                "status": "computing",
            },
            parent_id=in_flight,
        )
        landed = self._stale_candidate(store, qid, "ccc", 0.2)
        store.insert_ref(
            kind="pathway",
            slug=f"pw-ok-{landed}",
            title="pw",
            meta={
                "candidate_ref": landed,
                "tier": "neb",
                "status": "ready",
                "config": {"network": "ammonia"},
                "autocatpath_version": "0.23.0",
            },
            parent_id=landed,
        )
        eligible = self._stale_candidate(store, qid, "dddd", 0.3)
        compute_mod.promote_tiers(store, qid)
        assert {sid for sid, _t in calls} == {eligible}

    def test_restale_skips_ruled_out_candidates(
        self, store: Any, monkeypatch: Any
    ) -> None:
        from precis.store import Tag

        calls = self._stub_minting_dispatch(monkeypatch)
        qid = self._restale_quest(store, fidelity_restale_cap=5)
        self._stale_candidate(store, qid, "bb", 0.0, basis=self._NEW)
        out = self._stale_candidate(store, qid, "a", 0.1)
        store.add_tag(out, Tag.open("ruled-out:relax-failed"), set_by="system")
        keep = self._stale_candidate(store, qid, "ccc", 0.2)
        compute_mod.promote_tiers(store, qid)
        assert {sid for sid, _t in calls} == {keep}

    def test_restale_scope_is_merged_frontier_plus_band_top_n(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """A bump re-measures what can change a decision: the merged frontier
        plus the best ``fidelity_restale_band`` of the provisional band, not
        every stale candidate."""
        calls = self._stub_minting_dispatch(monkeypatch)
        qid = self._restale_quest(
            store, fidelity_restale_cap=10, fidelity_restale_band=2
        )
        on_front = self._stale_candidate(store, qid, "a", -1.0)  # best: frontier
        # current basis, ranked below the stale band so it takes no band slot
        self._stale_candidate(store, qid, "bb", 0.9, basis=self._NEW)
        band = [
            self._stale_candidate(store, qid, "c" * (i + 3), 0.1 * (i + 1))
            for i in range(5)
        ]
        compute_mod.promote_tiers(store, qid)
        assert [sid for sid, _t in calls] == [on_front, band[0], band[1]]

    def test_restale_band_zero_keeps_only_the_merged_frontier(
        self, store: Any, monkeypatch: Any
    ) -> None:
        calls = self._stub_minting_dispatch(monkeypatch)
        qid = self._restale_quest(
            store, fidelity_restale_cap=10, fidelity_restale_band=0
        )
        on_front = self._stale_candidate(store, qid, "a", -1.0)
        self._stale_candidate(store, qid, "bb", 0.0, basis=self._NEW)
        self._stale_candidate(store, qid, "ccc", 0.3)
        compute_mod.promote_tiers(store, qid)
        assert [sid for sid, _t in calls] == [on_front]

    def test_verify_promotion_ranks_stale_margins_on_merged_measures(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """After a bump, neb candidates whose margin went stale still order
        the verify pass by that margin (and a stale margin on the provisional
        frontier counts as frontier), instead of sinking to the bottom and
        handing verify to whoever was re-measured first."""
        calls = self._stub_dispatch(monkeypatch)
        qid = self._quest(
            store,
            fidelity_promote_neb=0,
            fidelity_promote_verify=2,
            # restale stays live (cap > 0 — gr543908: cap=0 now holds the
            # promote passes too); the stale candidates also draw a restale
            # call, so the assert filters to the verify pass this test pins.
            fidelity_restale_cap=2,
        )
        store.stamp_ref_meta(
            qid,
            {"rubric_objectives": [{"key": "selectivity_margin", "sense": "max"}]},
        )
        sids = {}
        for name, margin, basis in (
            ("cur", 0.1, self._NEW),
            ("stale_mid", 0.5, self._OLD),
            ("stale_best", 0.9, self._OLD),
        ):
            sid = self._neb_frontier_candidate(store, qid, name, 0.5, -1.0)
            store.stamp_ref_meta(
                sid,
                {
                    "tier": "neb",
                    "selectivity_margin": margin,
                    # the barrier itself rides on the pin — this test orders
                    # by margin staleness; an unstamped barrier would demote
                    # out of measures too (gr592668) and block verify.
                    "network_basis_by_key": {
                        "selectivity_margin": basis,
                        "barrier": self._NEW,
                    },
                },
            )
            sids[name] = sid
        compute_mod.promote_tiers(store, qid)
        # merged frontier = {cur (confirmed), stale_best (provisional
        # frontier)}, best-first on merged margins; stale_mid is dominated
        verify = [sid for sid, t in calls if t == compute_mod._TIER_VERIFY]
        assert verify == [sids["stale_best"], sids["cur"]]

    def test_restale_never_redispatches_parked_screening(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """Screening builds parked by decision: re-dispatching it cannot reach
        the coadsorbed reference, so its demoted margin waits for neb."""
        calls = self._stub_minting_dispatch(monkeypatch)
        qid = self._restale_quest(store, fidelity_restale_cap=5)
        self._stale_candidate(store, qid, "bb", 0.0, basis=self._NEW)
        self._stale_candidate(
            store, qid, "a", 0.1, basis=self._PARKED, tier="screening"
        )
        stale_neb = self._stale_candidate(store, qid, "ccc", 0.2)
        compute_mod.promote_tiers(store, qid)
        assert calls == [(stale_neb, compute_mod._TIER_NEB)]

    def test_screening_promotion_ranks_stale_margins_like_with_like(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """Screened-only candidates whose selectivity margin is all stale
        (provisional) still promote exactly ``fidelity_promote_neb`` of them,
        best MERGED margin first — not arbitrary order off an absent key."""
        calls = self._stub_dispatch(monkeypatch)
        qid = self._quest(store, fidelity_promote_neb=2, fidelity_promote_verify=0)
        store.stamp_ref_meta(
            qid,
            {"rubric_objectives": [{"key": "selectivity_margin", "sense": "max"}]},
        )
        # the quest's current network is set by one non-screening candidate
        cur = compute_mod.ensure_candidate(
            store, qid, {"name": "cur", "structure": self._spec_for("cur")}
        )
        assert cur is not None
        store.stamp_ref_meta(
            cur,
            {
                "tier": "neb",
                "selectivity_margin": 0.05,
                "network_basis_by_key": {"selectivity_margin": self._NEW},
            },
        )
        margins = {"worst": 0.1, "best": 0.9, "second": 0.5}
        sids = {}
        for name in margins:  # creation order != margin order
            sid = self._screening_candidate(store, qid, name, 0.0)
            store.stamp_ref_meta(
                sid,
                {
                    "selectivity_margin": margins[name],
                    "network_basis_by_key": {"selectivity_margin": self._PARKED},
                },
            )
            sids[name] = sid
        # sanity: every screened margin really is demoted out of `measures`
        from precis.quest.frontier import apply_network_demotion as _demote

        probe = [_cand(store, s) for s in (*sids.values(), cur)]
        _demote(probe)
        assert all("selectivity_margin" not in c.measures for c in probe[:3])

        compute_mod.promote_tiers(store, qid)
        promoted = [sid for sid, _t in calls]
        assert promoted == [sids["best"], sids["second"]]  # exactly the cap
        assert all(t == compute_mod._TIER_NEB for _s, t in calls)

    def test_screening_promotion_sorts_a_candidate_with_no_measure_last(
        self, store: Any, monkeypatch: Any
    ) -> None:
        calls = self._stub_dispatch(monkeypatch)
        qid = self._quest(store, fidelity_promote_neb=1, fidelity_promote_verify=0)
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "U_L_abs", "sense": "min"}]}
        )
        bare = compute_mod.ensure_candidate(
            store, qid, {"name": "bare", "structure": self._spec_for("bare")}
        )
        assert bare is not None
        store.stamp_ref_meta(bare, {"tier": "screening"})  # no rankable measure
        measured = self._screening_candidate(store, qid, "measured", 0.9)
        compute_mod.promote_tiers(store, qid)
        assert [sid for sid, _t in calls] == [measured]

    def test_restale_collapsed_dispatch_spends_no_cap_and_is_noted(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """Same content key (engine pin unchanged) -> dispatch mints no new
        pathway: logged + skipped, never spends a cap slot, never loops."""
        calls = self._stub_minting_dispatch(monkeypatch, mint=False)
        qid = self._restale_quest(store, fidelity_restale_cap=1)
        self._stale_candidate(store, qid, "bb", 0.0, basis=self._NEW)
        for i, name in enumerate(("a", "ccc", "dddd")):
            self._stale_candidate(store, qid, name, 0.1 * (i + 1))
        notes = compute_mod.promote_tiers(store, qid)
        assert len(calls) == 3  # every stale candidate tried; none minted
        assert len(notes) == 1
        assert "3 candidate(s) skipped" in notes[0]
        assert "same content key" in notes[0]

    def test_ladder_off_is_a_noop(self, store: Any, monkeypatch: Any) -> None:
        calls = self._stub_dispatch(monkeypatch)
        qid = _mk_quest(store, "A striving")
        store.stamp_ref_meta(qid, {"reaction_config": self._RX})  # no fidelity_levels
        self._screening_candidate(store, qid, "A", 0.5)
        assert compute_mod.promote_tiers(store, qid) == []
        assert calls == []

    def test_no_reaction_config_is_a_noop(self, store: Any, monkeypatch: Any) -> None:
        calls = self._stub_dispatch(monkeypatch)
        qid = _mk_quest(store, "A striving")
        store.stamp_ref_meta(qid, {"fidelity_levels": True})  # no reaction_config
        assert compute_mod.promote_tiers(store, qid) == []
        assert calls == []

    def test_promotion_stops_quietly_when_no_live_lane(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """gr495691: a refused promotion is not a promotion: one note with the
        ``next:``, the loop stops (no per-candidate spam), nothing counted."""
        calls: list[int] = []

        def _refuse(_store: Any, sid: int, _cfg: dict, **_kw: Any) -> str:
            calls.append(sid)
            return _NO_LIVE_LANE_NOTE

        monkeypatch.setattr(compute_mod, "dispatch_autocatpath", _refuse)
        qid = self._quest(store, fidelity_promote_neb=3, fidelity_promote_verify=0)
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "U_L_abs", "sense": "min"}]}
        )
        for i, name in enumerate(("a", "bb", "ccc")):
            self._screening_candidate(store, qid, name, 0.1 * i)
        notes = compute_mod.promote_tiers(store, qid)
        assert len(calls) == 1
        assert len(notes) == 1
        assert "no live lane" in notes[0] and "next:" in notes[0]
        assert not any("promoted [" in n for n in notes)

    def test_restale_stops_quietly_when_no_live_lane(
        self, store: Any, monkeypatch: Any
    ) -> None:
        calls: list[int] = []

        def _refuse(_store: Any, sid: int, _cfg: dict, **_kw: Any) -> str:
            calls.append(sid)
            return _NO_LIVE_LANE_NOTE

        monkeypatch.setattr(compute_mod, "dispatch_autocatpath", _refuse)
        qid = self._restale_quest(store, fidelity_restale_cap=5)
        self._stale_candidate(store, qid, "bb", 0.0, basis=self._NEW)
        self._stale_candidate(store, qid, "a", 0.1)
        self._stale_candidate(store, qid, "ccc", 0.2)
        notes = compute_mod.promote_tiers(store, qid)
        assert len(calls) == 1
        assert len(notes) == 1 and "no live lane" in notes[0]

    def _mixed_basis_candidate(
        self, store: Any, qid: int, name: str, u_l_abs: float
    ) -> int:
        """st497185's shape (gr510764): CHE scalars parked on an old engine,
        the rest on the observed-newest one — both below the pin."""
        old = {"digest": None, "template": "parked", "version": "0.32.0"}
        mid = {"digest": None, "template": "coadsorbed", "version": "0.35.0"}
        sid = self._screening_candidate(store, qid, name, u_l_abs)
        store.stamp_ref_meta(
            sid,
            {
                "tier": "neb",
                "U_L": -0.2,
                "barrier": 0.5,
                "selectivity_margin": 0.4,
                "network_basis": mid,
                "network_basis_by_key": {
                    "U_L": old,
                    "U_opt": old,
                    "U_L_abs": old,
                    "span_at_Uopt": old,
                    "barrier": mid,
                    "span": mid,
                    "trap_margin": mid,
                    "selectivity_margin": mid,
                },
            },
        )
        return sid

    def _neb_pathway(self, store: Any, sid: int, *, status: str, version: str) -> None:
        store.insert_ref(
            kind="pathway",
            slug=f"pw-{status}-{version}-{sid}",
            title="pw",
            meta={
                "candidate_ref": sid,
                "tier": "neb",
                "status": status,
                "config": {"network": "ammonia"},
                "autocatpath_version": version,
            },
            parent_id=sid,
        )

    def test_restale_redispatches_keys_stale_against_the_pin(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """gr510764: a mixed-basis candidate re-dispatches at its own tier on
        the PINNED engine even though its latest pathway already carries the
        observed-newest basis — the observed-current rule counted that
        pathway as fresh and left the older keys parked forever."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.39.0")
        calls = self._stub_minting_dispatch(monkeypatch)
        qid = self._restale_quest(store, fidelity_restale_cap=5)
        stale = self._mixed_basis_candidate(store, qid, "mixed", 0.1)
        self._neb_pathway(store, stale, status="ready", version="0.35.0")
        notes = compute_mod.promote_tiers(store, qid)
        assert calls == [(stale, compute_mod._TIER_NEB)]
        assert "U_L" in notes[0] and "U_opt" in notes[0]

    def test_restale_same_version_different_basis_still_redispatches(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """gr518351 fix-r2: a pathway minted on the SAME engine version as
        the pin but a different network basis (the quest's network config
        moved under it — another template/digest/environment_basis) is
        network-stale, not engine-stale, and still re-dispatches. The
        newer-engine guard must skip only when the versions DIFFER;
        equality used to swallow this case and park the candidate
        forever."""
        calls = self._stub_minting_dispatch(monkeypatch)
        qid = self._restale_quest(store, fidelity_restale_cap=5)
        stale = self._stale_candidate(store, qid, "a", 0.1)
        # minted on the pinned engine (0.23.0) against the quest's
        # PREVIOUS network config — resolves another template, so its
        # basis is not the current one even though the versions equal
        store.insert_ref(
            kind="pathway",
            slug=f"pw-samev-{stale}",
            title="pw",
            meta={
                "candidate_ref": stale,
                "tier": "neb",
                "status": "ready",
                "config": {"network": "pre-change"},
                "autocatpath_version": "0.23.0",
            },
            parent_id=stale,
        )
        notes = compute_mod.promote_tiers(store, qid)
        assert calls == [(stale, compute_mod._TIER_NEB)]
        assert len(notes) == 1 and "re-dispatched" in notes[0]

    def test_restale_pinned_rerun_while_in_flight_does_nothing(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """Idempotent: a second pass sees the pathway the first minted
        (status ``computing``) and re-dispatches nothing; a pre-seeded
        in-flight pathway is left alone from the start."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.39.0")
        calls = self._stub_minting_dispatch(monkeypatch)
        qid = self._restale_quest(store, fidelity_restale_cap=5)
        stale = self._mixed_basis_candidate(store, qid, "mixed", 0.1)
        notes = compute_mod.promote_tiers(store, qid)
        assert calls == [(stale, compute_mod._TIER_NEB)]
        assert len(notes) == 1
        # re-run while the minted pathway is still computing: nothing new
        assert compute_mod.promote_tiers(store, qid) == []
        assert calls == [(stale, compute_mod._TIER_NEB)]

    def test_restale_pinned_all_current_does_nothing(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """Every stamped key already on the pinned engine → nothing is
        stale, nothing dispatches."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.39.0")
        calls = self._stub_minting_dispatch(monkeypatch)
        qid = self._restale_quest(store, fidelity_restale_cap=5)
        cur = {"digest": None, "template": "coadsorbed", "version": "0.39.0"}
        sid = self._screening_candidate(store, qid, "cur", 0.1)
        store.stamp_ref_meta(
            sid,
            {
                "tier": "neb",
                "U_L": -0.2,
                "barrier": 0.5,
                "selectivity_margin": 0.4,
                "network_basis": cur,
                "network_basis_by_key": {
                    "U_L": cur,
                    "U_L_abs": cur,
                    "barrier": cur,
                    "selectivity_margin": cur,
                    "trap_margin": cur,
                },
            },
        )
        assert compute_mod.promote_tiers(store, qid) == []
        assert calls == []

    def test_quest_frontier_marks_pin_stale_keys_pending(self, store: Any) -> None:
        """The pinned engine defines "current" for ranking too: a measure
        stamped on an older engine is demoted to the provisional band
        (pending re-measurement), never reported on the confirmed frontier —
        even while NO candidate has landed on the pin yet."""
        from precis.quest.frontier import quest_frontier

        qid = self._restale_quest(store)  # env pin = 0.23.0 via fixture
        stale = self._screening_candidate(store, qid, "stale", 0.1)
        store.stamp_ref_meta(stale, {"network_basis_by_key": {"U_L_abs": self._OLD}})
        store.structure_record_run(
            stale,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=5,
            max_disp=0.0,
            energy=-1.0,
        )
        fr = quest_frontier(store, qid)
        assert fr.frontier == []  # the stale measure never confirms
        prov = {pc.candidate.ref_id for pc in fr.provisional}
        assert stale in prov
        assert (
            "U_L_abs"
            in next(
                pc for pc in fr.provisional if pc.candidate.ref_id == stale
            ).untrusted_keys
        )

    def test_promotes_up_to_cap_ranked_best_first(
        self, store: Any, monkeypatch: Any
    ) -> None:
        calls = self._stub_dispatch(monkeypatch)
        qid = self._quest(store, fidelity_promote_neb=2, fidelity_promote_verify=0)
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "U_L_abs", "sense": "min"}]}
        )
        sid_best = self._screening_candidate(store, qid, "best", 0.1)
        sid_mid = self._screening_candidate(store, qid, "mid", 0.5)
        sid_worst = self._screening_candidate(store, qid, "worst", 0.9)
        notes = compute_mod.promote_tiers(store, qid)
        assert len(notes) == 2
        promoted = {sid for sid, _tier in calls}
        assert promoted == {sid_best, sid_mid}
        assert sid_worst not in promoted
        assert all(tier == compute_mod._TIER_NEB for _sid, tier in calls)
        # gr-linkify: bracketed handle in the promotion note.
        from precis.utils import handle_registry

        best_handle = handle_registry.try_format("structure", sid_best)
        assert best_handle is not None
        assert any(f"promoted [{best_handle}] screening→neb:" in n for n in notes)

    def test_skips_a_candidate_that_already_has_a_neb_pathway(
        self, store: Any, monkeypatch: Any
    ) -> None:
        calls = self._stub_dispatch(monkeypatch)
        qid = self._quest(store, fidelity_promote_neb=5, fidelity_promote_verify=0)
        eligible = self._screening_candidate(store, qid, "eligible", 0.3)
        already = self._screening_candidate(store, qid, "already", 0.1)
        store.insert_ref(
            kind="pathway",
            slug=f"pw-neb-{already}",
            title="pw",
            meta={"candidate_ref": already, "tier": "neb"},
            parent_id=already,
        )
        compute_mod.promote_tiers(store, qid)
        promoted = {sid for sid, _tier in calls}
        assert promoted == {eligible}
        assert already not in promoted

    def test_neb_to_verify_promotes_frontier_candidate_with_trusted_barrier(
        self, store: Any, monkeypatch: Any
    ) -> None:
        calls = self._stub_dispatch(monkeypatch)
        qid = self._quest(store, fidelity_promote_neb=0, fidelity_promote_verify=1)
        store.stamp_ref_meta(
            qid,
            {
                "rubric_objectives": [
                    {"key": "barrier", "sense": "min"},
                    {"key": "energy", "sense": "min"},
                ]
            },
        )
        # a genuine tradeoff — both land on the Pareto frontier
        lower_barrier = self._neb_frontier_candidate(
            store, qid, "low-barrier", 0.3, -5.0
        )
        self._neb_frontier_candidate(store, qid, "low-energy", 0.6, -20.0)
        notes = compute_mod.promote_tiers(store, qid)
        assert len(notes) == 1
        promoted = {sid for sid, _tier in calls}
        assert promoted == {lower_barrier}  # ranked best-first on `barrier`
        assert calls[0][1] == compute_mod._TIER_VERIFY
        # gr-linkify: bracketed handle in the promotion note.
        from precis.utils import handle_registry

        lower_handle = handle_registry.try_format("structure", lower_barrier)
        assert lower_handle is not None
        assert any(f"promoted [{lower_handle}] neb→verify:" in n for n in notes)

    def test_neb_to_verify_promotes_trusted_barrier_off_an_empty_frontier(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """qu164903 deadlock: a rubric axis only verify can measure (P_side,
        NOT flagged optional here) keeps every candidate unevaluated, so a
        frontier-only rule promoted nobody and no verify run ever landed.
        A trusted neb-tier barrier is enough to earn the authoritative pass."""
        calls = self._stub_dispatch(monkeypatch)
        qid = self._quest(store, fidelity_promote_neb=0, fidelity_promote_verify=1)
        store.stamp_ref_meta(
            qid,
            {
                "rubric_objectives": [
                    {"key": "barrier", "sense": "min"},
                    {"key": "P_side", "sense": "min"},
                ]
            },
        )
        worse = self._neb_frontier_candidate(store, qid, "worse", 0.9, -5.0)
        better = self._neb_frontier_candidate(store, qid, "better", 0.3, -5.0)
        store.stamp_ref_meta(worse, {"tier": compute_mod._TIER_NEB})
        store.stamp_ref_meta(better, {"tier": compute_mod._TIER_NEB})
        from precis.quest.frontier import quest_frontier

        assert quest_frontier(store, qid).frontier == []  # the deadlock shape
        notes = compute_mod.promote_tiers(store, qid)
        assert len(notes) == 1
        assert calls == [(better, compute_mod._TIER_VERIFY)]  # best-first

    def test_neb_to_verify_ranks_frontier_members_before_the_rest(
        self, store: Any, monkeypatch: Any
    ) -> None:
        calls = self._stub_dispatch(monkeypatch)
        qid = self._quest(store, fidelity_promote_neb=0, fidelity_promote_verify=1)
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        on_front = self._neb_frontier_candidate(store, qid, "front", 0.3, -5.0)
        dominated = self._neb_frontier_candidate(store, qid, "dominated", 0.6, -5.0)
        store.stamp_ref_meta(on_front, {"tier": compute_mod._TIER_NEB})
        store.stamp_ref_meta(dominated, {"tier": compute_mod._TIER_NEB})
        compute_mod.promote_tiers(store, qid)
        assert calls == [(on_front, compute_mod._TIER_VERIFY)]

    def test_neb_to_verify_skips_screening_tier_candidates(
        self, store: Any, monkeypatch: Any
    ) -> None:
        calls = self._stub_dispatch(monkeypatch)
        qid = self._quest(store, fidelity_promote_neb=0, fidelity_promote_verify=2)
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        neb = self._neb_frontier_candidate(store, qid, "neb", 0.3, -5.0)
        screening = self._neb_frontier_candidate(store, qid, "screen", 0.2, -5.0)
        store.stamp_ref_meta(neb, {"tier": compute_mod._TIER_NEB})
        # highest completed rung is screening — its "barrier" is not a neb one
        store.stamp_ref_meta(
            screening,
            {"tier": compute_mod._TIER_SCREENING, "barrier_fidelity": "screening"},
        )
        compute_mod.promote_tiers(store, qid)
        assert calls == [(neb, compute_mod._TIER_VERIFY)]

    def test_neb_to_verify_skips_untrusted_barrier(
        self, store: Any, monkeypatch: Any
    ) -> None:
        calls = self._stub_dispatch(monkeypatch)
        qid = self._quest(store, fidelity_promote_neb=0, fidelity_promote_verify=1)
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "untrusted", "structure": _SPEC}
        )
        assert sid is not None
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=5,
            max_disp=0.0,
            energy=-5.0,
        )
        store.stamp_ref_meta(
            sid, {"barrier": 0.2, "barrier_trusted": False, "barrier_fidelity": "neb"}
        )
        assert compute_mod.promote_tiers(store, qid) == []
        assert calls == []

    def test_skips_a_candidate_that_already_has_a_verify_pathway(
        self, store: Any, monkeypatch: Any
    ) -> None:
        calls = self._stub_dispatch(monkeypatch)
        qid = self._quest(store, fidelity_promote_neb=0, fidelity_promote_verify=5)
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        already = self._neb_frontier_candidate(store, qid, "already", 0.2, -5.0)
        store.insert_ref(
            kind="pathway",
            slug=f"pw-verify-{already}",
            title="pw",
            meta={"candidate_ref": already, "tier": "verify"},
            parent_id=already,
        )
        compute_mod.promote_tiers(store, qid)
        assert calls == []


# ── tick integration ──────────────────────────────────────────────────


class TestTickProposals:
    def test_proposals_logged_as_hypotheses_without_compute(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        payload = {
            "logbook": [],
            "dossier_markdown": "",
            "proposals": [
                {"name": "Fe-N4", "rationale": "known active site", "structure": _SPEC},
                {"name": "vague", "rationale": "no structure"},
            ],
        }
        out = run_quest_tick(store, qid, dispatch_fn=_fake_dispatch(payload))
        assert out.proposals == 2
        assert out.candidates_created == 0  # compute off
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        assert any("Fe-N4" in b.text and "buildable" in b.text for b in logs)

    def test_compute_materialises_and_dispatches(
        self, store: Any, monkeypatch: Any
    ) -> None:
        calls: list[int] = []

        def _fake_relax(_store: Any, sid: int, **_kw: Any) -> compute_mod.RelaxDispatch:
            calls.append(sid)
            return compute_mod.RelaxDispatch(f"relax[ml] queued for {sid}", "queued")

        monkeypatch.setattr(compute_mod, "dispatch_relax", _fake_relax)
        qid = _mk_quest(store, "A striving")
        payload = {
            "logbook": [],
            "dossier_markdown": "",
            "proposals": [{"name": "Fe", "rationale": "x", "structure": _SPEC}],
        }
        out = run_quest_tick(
            store, qid, dispatch_fn=_fake_dispatch(payload), compute=True
        )
        assert out.candidates_created == 1
        assert out.sims_dispatched == 1
        assert len(calls) == 1  # relax was dispatched (stubbed)

    def test_compute_step_raise_never_crashes_the_tick(
        self, store: Any, monkeypatch: Any, caplog: Any
    ) -> None:
        """gr172886: run_compute_step's dispatch lane (dispatch_autocatpath)
        raises loudly on the no-GPU null-route misconfiguration. That raise must
        NOT propagate out of run_quest_tick — otherwise it reaches the
        coordinator's blanket except and terminalizes the whole coordinator job,
        losing the mid-slice checkpoint. The tick honors its documented
        'a raise here must never crash the tick' contract: log it loudly, then
        degrade to a zero-dispatch (backed-off) outcome so the stall/escalation
        ladder takes over."""

        def _boom(*_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("autocatpath dispatch: no GPU route node (gr172886)")

        monkeypatch.setattr(compute_mod, "run_compute_step", _boom)
        qid = _mk_quest(store, "A striving")
        payload = {
            "logbook": [],
            "dossier_markdown": "",
            "proposals": [{"name": "Fe", "rationale": "x", "structure": _SPEC}],
        }
        with caplog.at_level("ERROR", logger="precis.quest.tick"):
            out = run_quest_tick(
                store, qid, dispatch_fn=_fake_dispatch(payload), compute=True
            )
        # did not crash; degraded to a zero-dispatch backed-off outcome
        assert out.sims_dispatched == 0
        assert out.candidates_created == 0
        # the misconfig stayed loud in the logs (not silently swallowed)
        assert any("compute step raised" in r.getMessage() for r in caplog.records)


# ── candidate lineage — `parent` field → `derived-from` link (Slice 4c-1) ──

_CHILD_SPEC = {
    "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
    "ops": [{"op": "add_atom", "element": "Co", "frac": [0.0, 0.0, 0.5]}],
}


class TestCandidateLineage:
    def test_parent_field_creates_derived_from_link(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        parent_id = compute_mod.ensure_candidate(
            store, qid, {"name": "parent", "structure": _SPEC}
        )
        assert parent_id is not None
        parent_ref = store.fetch_refs_by_ids({parent_id})[parent_id]
        child_id = compute_mod.ensure_candidate(
            store,
            qid,
            {"name": "child", "structure": _CHILD_SPEC, "parent": parent_ref.slug},
        )
        assert child_id is not None
        links = store.links_for(child_id, direction="out", relation="derived-from")
        assert parent_id in {ln.dst_ref_id for ln in links}

    def test_unresolvable_parent_is_tolerated_not_failed(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid, was_dup, note = compute_mod._ensure_candidate_detail(
            store, qid, {"name": "x", "structure": _SPEC, "parent": "not-a-real-slug"}
        )
        assert sid is not None  # never fails the proposal
        assert was_dup is False
        assert note is not None and "lineage skipped" in note
        assert (
            store.fetch_refs_by_ids({sid})[sid].kind == "structure"
        )  # candidate still created
        # no derived-from link was written for the unresolvable parent
        links = store.links_for(sid, direction="out", relation="derived-from")
        assert links == []

    def test_self_referential_parent_is_a_silent_noop(self, store: Any) -> None:
        # A proposal's own (not-yet-existing) slug can't be its own parent in
        # practice, but a proposer echoing its own candidate back must not
        # explode or self-link.
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "x", "structure": _SPEC}
        )
        assert sid is not None
        slug = store.fetch_refs_by_ids({sid})[sid].slug
        note = compute_mod._link_parent_if_present(store, qid, {"parent": slug}, sid)
        assert note is None
        assert store.links_for(sid, direction="out", relation="derived-from") == []


# ── duplicate-proposal feedback (Slice 4c-2) ────────────────────────────


class TestDuplicateProposalFeedback:
    def test_duplicate_spec_logs_observation_with_pending_status(
        self, store: Any
    ) -> None:
        qid = _mk_quest(store, "A striving")
        slug_first = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert slug_first is not None
        sid2, was_dup, _note = compute_mod._ensure_candidate_detail(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid2 == slug_first
        assert was_dup is True
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        dup_logs = [b for b in logs if "duplicate proposal" in b.text]
        assert dup_logs, logs
        assert "status: pending" in dup_logs[0].text
        assert (dup_logs[0].meta or {}).get("by") == "system"

    def test_duplicate_spec_status_reflects_ruled_out_tag(self, store: Any) -> None:
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        store.add_tag(sid, Tag.open("ruled-out:relax-failed"), set_by="system")
        _sid2, was_dup, _note = compute_mod._ensure_candidate_detail(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert was_dup is True
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        dup_logs = [b for b in logs if "duplicate proposal" in b.text]
        assert dup_logs and "status: ruled-out:relax-failed" in dup_logs[-1].text

    def test_run_compute_step_counts_and_surfaces_duplicates(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        proposals = [{"name": "Fe", "rationale": "x", "structure": _SPEC}]
        step1 = compute_mod.run_compute_step(store, qid, proposals, dispatch=False)
        assert step1.candidates_created == 1
        assert step1.duplicate_proposals == 0
        step2 = compute_mod.run_compute_step(store, qid, proposals, dispatch=False)
        assert step2.candidates_created == 1
        assert step2.duplicate_proposals == 1

    def test_run_compute_step_surfaces_unresolvable_parent_note(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from precis.quest.tick import build_tick_prompt
        from precis.store import Tag

        def queue_relax(
            store: Any, sid: int, **_kwargs: Any
        ) -> compute_mod.RelaxDispatch:
            job = store.insert_ref(
                kind="job",
                title="struct_relax",
                slug=None,
                parent_id=sid,
                meta={"job_type": "struct_relax"},
            )
            store.add_tag(job.id, Tag.closed("STATUS", "queued"), set_by="system")
            return compute_mod.RelaxDispatch("relax queued", "queued")

        qid = _mk_quest(store, "A striving")
        proposals = [
            {
                "name": "Fe",
                "rationale": "x",
                "structure": _SPEC,
                "parent": "not-a-real-slug",
            }
        ]
        step = compute_mod.run_compute_step(store, qid, proposals, dispatch=False)
        assert step.sims_dispatched == 0
        assert any("Compute eligibility is unchanged" in n for n in step.notes)
        sid = store.links_for(qid, direction="in", relation="serves")[0].src_ref_id
        prompt = build_tick_prompt(store, store.get_ref(kind="quest", id=qid))
        assert f"lineage skipped for st{sid}" in prompt
        assert "A parent result triggers neither a lineage-link retry" in prompt
        assert f"st{sid}: no recorded relax or barrier jobs" in prompt
        assert "Dispatch may reuse existing work or queue a job" in prompt

        parent_id = compute_mod.ensure_candidate(
            store, qid, {"name": "parent", "structure": _CHILD_SPEC}
        )
        assert parent_id is not None
        parent = store.fetch_refs_by_ids({parent_id})[parent_id]
        monkeypatch.setattr(compute_mod, "dispatch_relax", queue_relax)
        retry = compute_mod.run_compute_step(
            store, qid, [{**proposals[0], "parent": parent.slug}], dispatch=True
        )
        assert retry.duplicate_proposals == retry.sims_dispatched == 1
        assert parent_id in {
            link.dst_ref_id
            for link in store.links_for(sid, direction="out", relation="derived-from")
        }
        prompt = build_tick_prompt(store, store.get_ref(kind="quest", id=qid))
        assert f"st{sid}: relax queued" in prompt

    @pytest.fixture
    def succeeded_relax(self, store: Any) -> tuple[int, int, int]:
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        job = store.insert_ref(
            kind="job",
            title="struct_relax",
            slug=None,
            parent_id=sid,
            meta={"job_type": "struct_relax"},
        )
        store.add_tag(job.id, Tag.closed("STATUS", "succeeded"), set_by="system")
        return qid, sid, job.id

    @staticmethod
    def _record_relax_run(store: Any, sid: int, *, converged: bool) -> int:
        run_id: int = store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=converged,
            n_steps=42,
            max_disp=0.01,
            energy=-12.6,
            max_force=0.01,
        )
        return run_id

    def test_tick_explains_succeeded_relax_without_result(
        self, store: Any, succeeded_relax: tuple[int, int, int]
    ) -> None:
        from precis.quest.tick import build_tick_prompt

        qid, sid, job_id = succeeded_relax
        store.update_ref(job_id, meta_patch={"finished_at": None})
        prompt = build_tick_prompt(
            store, store.get_ref(kind="quest", id=qid), dry_run=True
        )
        assert f"st{sid}: relax succeeded" in prompt
        assert f"st{sid}: jo{job_id} succeeded (success status recorded" in prompt
        assert "finish time unavailable" in prompt
        assert "job recorded no result run ID" in prompt

    def test_tick_explains_succeeded_relax_with_unavailable_result(
        self, store: Any, succeeded_relax: tuple[int, int, int]
    ) -> None:
        from precis.quest.tick import build_tick_prompt

        qid, _, job_id = succeeded_relax
        store.update_ref(
            job_id,
            meta_patch={
                "finished_at": "2026-01-01T01:00:00+01:00",
                "struct_run_id": -1,
            },
        )
        prompt = build_tick_prompt(
            store, store.get_ref(kind="quest", id=qid), dry_run=True
        )
        assert "2026-01-01 00:00:00Z" in prompt
        assert "result run #-1 is unavailable on this candidate" in prompt
        assert "There is no one-tick reconciliation deadline." in prompt

    def test_tick_explains_succeeded_relax_with_unconverged_result(
        self, store: Any, succeeded_relax: tuple[int, int, int]
    ) -> None:
        from precis.quest.tick import build_tick_prompt

        qid, sid, job_id = succeeded_relax
        run_id = self._record_relax_run(store, sid, converged=False)
        store.update_ref(job_id, meta_patch={"struct_run_id": run_id})
        prompt = build_tick_prompt(
            store, store.get_ref(kind="quest", id=qid), dry_run=True
        )
        assert f"result run #{run_id} did not converge" in prompt
        assert "awaiting a sim (1)" in prompt

    @pytest.fixture
    def relax_with_newer_converged_run(
        self, store: Any, succeeded_relax: tuple[int, int, int]
    ) -> tuple[int, int]:
        qid, sid, job_id = succeeded_relax
        run_id = self._record_relax_run(store, sid, converged=False)
        store.update_ref(job_id, meta_patch={"struct_run_id": run_id})
        self._record_relax_run(store, sid, converged=True)
        return qid, sid

    def test_tick_shows_relaxed_candidate_on_frontier(
        self, store: Any, relax_with_newer_converged_run: tuple[int, int]
    ) -> None:
        from precis.quest.tick import build_tick_prompt

        qid, sid = relax_with_newer_converged_run
        prompt = build_tick_prompt(
            store, store.get_ref(kind="quest", id=qid), dry_run=True
        )
        assert f"FRONTIER st{sid}" in prompt
        assert "energy=-12.6" in prompt
        assert "Relax results and frontier visibility" not in prompt

    def test_tick_explains_relaxed_candidate_missing_objective_measurement(
        self, store: Any, relax_with_newer_converged_run: tuple[int, int]
    ) -> None:
        from precis.quest.tick import build_tick_prompt

        qid, _ = relax_with_newer_converged_run
        quest = store.update_ref(
            qid, meta_patch={"rubric_objectives": [{"key": "barrier", "sense": "min"}]}
        )
        prompt = build_tick_prompt(store, quest, dry_run=True)
        assert "awaiting a sim (1)" in prompt
        assert "converged energy=-12.6 eV is available" in prompt
        assert "still needs a measurement on the quest objectives" in prompt

    def test_tick_explains_succeeded_relax_with_stale_frontier_snapshot(
        self,
        store: Any,
        succeeded_relax: tuple[int, int, int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from precis.quest import frontier as frontier_mod
        from precis.quest.tick import build_tick_prompt

        qid, sid, job_id = succeeded_relax
        snapshot = quest_frontier(store, qid, dry_run=True)
        assert [candidate.ref_id for candidate in snapshot.unevaluated] == [sid]
        run_id = self._record_relax_run(store, sid, converged=True)
        store.update_ref(job_id, meta_patch={"struct_run_id": run_id})
        monkeypatch.setattr(
            frontier_mod, "quest_frontier", lambda *args, **kwargs: snapshot
        )

        prompt = build_tick_prompt(
            store, store.get_ref(kind="quest", id=qid), dry_run=True
        )

        assert "awaiting a sim (1)" in prompt
        assert f"st{sid}: jo{job_id} succeeded" in prompt
        assert (
            f"converged result run #{run_id} has energy. Recheck the frontier snapshot."
            in prompt
        )

    def test_tick_relax_fallback_reads_the_latest_status_tag(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import UTC, datetime, timedelta, tzinfo

        from precis.quest.tick import build_tick_prompt

        now = datetime(2026, 12, 1, 12, tzinfo=UTC)

        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> Self:
                return cls.fromtimestamp(now.timestamp(), tz)

        monkeypatch.setattr("precis.quest.tick.datetime", FrozenDatetime)

        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        job = store.insert_ref(
            kind="job",
            title="struct_relax",
            slug=None,
            parent_id=sid,
            meta={"job_type": "struct_relax"},
        )
        # Two STATUS rows on one job (a writer that skipped replace_prefix):
        # an old `queued` and a newer `succeeded`. The terminal tag stamps
        # meta.finished_at — clear it so the relax diagnostic ages from the
        # status row's created_at, which must be the newest row's, not an
        # arbitrary one (gr841080).
        store.add_tag(job.id, Tag.closed("STATUS", "queued"), set_by="system")
        store.add_tag(job.id, Tag.closed("STATUS", "succeeded"), set_by="system")
        store.update_ref(job.id, meta_patch={"finished_at": None})
        with store.pool.connection() as conn:
            for value, at in (
                ("queued", now - timedelta(hours=2)),
                ("succeeded", now - timedelta(seconds=30)),
            ):
                conn.execute(
                    "UPDATE ref_tags rt SET created_at = %s FROM tags t "
                    "WHERE rt.tag_id = t.tag_id AND rt.ref_id = %s "
                    "AND t.namespace = 'STATUS' AND t.value = %s",
                    (at, job.id, value),
                )
        prompt = build_tick_prompt(
            store, store.get_ref(kind="quest", id=qid), dry_run=True
        )
        assert f"st{sid}: relax succeeded" in prompt
        assert "(success status recorded 30s ago; finish time unavailable)" in prompt

    def test_tick_explains_retry_policy_without_historical_skip_note(
        self, store: Any
    ) -> None:
        from precis.quest.tick import build_tick_prompt
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        aggregate = store.insert_ref(
            kind="todo",
            title="aggregate",
            slug=None,
            parent_id=sid,
            meta={"job_type": "autocatpath_aggregate"},
        )
        seed = store.insert_ref(
            kind="todo",
            title="seed",
            slug=None,
            parent_id=aggregate.id,
        )
        job = store.insert_ref(
            kind="job",
            title="seed attempt",
            slug=None,
            parent_id=seed.id,
            meta={"job_type": "autocatpath_seed"},
        )
        store.add_tag(job.id, Tag.closed("STATUS", "running"), set_by="system")
        prompt = build_tick_prompt(store, store.get_ref(kind="quest", id=qid))
        assert f"st{sid} Fe" in prompt
        assert f"lineage skipped for st{sid}" not in prompt
        assert f"st{sid}: barrier seed running" in prompt
        assert "A parent result triggers neither a lineage-link retry" in prompt


# ── geometry hash + frontier dup flag (Slice 4c-3) ──────────────────────

_GEOM_A = {
    "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
    "ops": [{"op": "add_atom", "element": "Fe", "frac": [0.0, 0.0, 0.5]}],
}
_GEOM_B = {
    # A different cell (not part of either geometry hash — only species +
    # frac positions are) and the SAME atom position as `_GEOM_A`, so this
    # is a distinct content-addressed spec that resolves to the identical
    # crystal — caught by the canonical (geom_hash_c) dedup at creation,
    # same as the legacy geom_hash always caught it.
    "cell": {"a": 8.4, "b": 8.4, "c": 25.0, "pbc": [True, True, False]},
    "ops": [{"op": "add_atom", "element": "Fe", "frac": [0.0, 0.0, 0.5]}],
}
#: A genuine periodic-symmetry translation twin of `_GEOM_A` — same lone
#: dopant, a different absolute in-plane position (0,0) vs (1/3,1/3) — the
#: legacy absolute-position `geom_hash` does NOT match this pair; only the
#: canonical `geom_hash_c` does (qu164903's corner saga).
_TWIN_A = {
    "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
    "ops": [{"op": "add_atom", "element": "Fe", "frac": [0.0, 0.0, 0.5]}],
}
_TWIN_B = {
    "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
    "ops": [{"op": "add_atom", "element": "Fe", "frac": [1.0 / 3, 1.0 / 3, 0.5]}],
}


class TestGeomHash:
    @pytest.mark.parametrize(
        "spec", [_TWIN_A, _TWIN_B], ids=["same-spec", "symmetry-twin"]
    )
    def test_fresh_attempt_bypasses_candidate_dedup(
        self, store: Any, spec: dict[str, Any]
    ) -> None:
        qid = _mk_quest(store, "A striving")
        original = compute_mod.ensure_candidate(store, qid, {"structure": _TWIN_A})
        assert original is not None
        proposal = {"name": "corrected input", "structure": spec}
        assert compute_mod.ensure_candidate(store, qid, proposal) == original

        attempt = {**proposal, "fresh_attempt": "corrected-input"}
        fresh, duplicate, _ = compute_mod._ensure_candidate_detail(store, qid, attempt)
        assert fresh is not None and fresh != original
        assert duplicate is False
        assert compute_mod.ensure_candidate(store, qid, attempt) == fresh
        next_attempt = compute_mod.ensure_candidate(
            store, qid, {**attempt, "fresh_attempt": "second-correction"}
        )
        assert next_attempt is not None and next_attempt not in (original, fresh)
        assert compute_mod.ensure_candidate(store, qid, proposal) == original

    def test_geom_hash_stamped_at_creation(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        ref = store.fetch_refs_by_ids({sid})[sid]
        meta = ref.meta or {}
        gh = meta.get("geom_hash")
        ghc = meta.get("geom_hash_c")
        assert isinstance(gh, str) and len(gh) == 12
        assert isinstance(ghc, str) and len(ghc) == 12

    def test_identical_geometry_different_spec_dedupes_at_creation(
        self, store: Any
    ) -> None:
        # `_GEOM_A`/`_GEOM_B` resolve to the same atom at the same absolute
        # position (only an irrelevant cell dimension differs) — a
        # periodic-symmetry duplicate of itself, so the second proposal is
        # never wired in as a new live candidate; `ensure_candidate` hands
        # back the first one.
        qid = _mk_quest(store, "A striving")
        sid_a = compute_mod.ensure_candidate(
            store, qid, {"name": "a", "structure": _GEOM_A}
        )
        assert sid_a is not None
        sid_b, was_dup, _note = compute_mod._ensure_candidate_detail(
            store, qid, {"name": "b", "structure": _GEOM_B}
        )
        assert sid_b == sid_a
        assert was_dup is True
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        assert any("symmetry-duplicate proposal" in b.text for b in logs)


class TestCanonicalSymmetryDedup:
    """Slice: candidates created at different absolute positions but the
    SAME crystal under lattice translation/rotation/mirror must dedupe at
    creation time, not just display a flag later (qu164903's corner saga)."""

    def test_translation_twin_returns_existing_candidate_id(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid_a = compute_mod.ensure_candidate(
            store, qid, {"name": "corner", "structure": _TWIN_A}
        )
        assert sid_a is not None
        sid_b, was_dup, note = compute_mod._ensure_candidate_detail(
            store, qid, {"name": "center", "structure": _TWIN_B}
        )
        assert sid_b == sid_a
        assert was_dup is True
        # the fresh (translation-twin) structure was never wired `serves`
        # this quest, and never tagged `candidate` — only the original is.
        servers = {
            ln.src_ref_id
            for ln in store.links_for(qid, direction="in", relation="serves")
        }
        assert servers == {sid_a}

    def test_writes_symmetry_duplicate_note_naming_the_existing_candidate(
        self, store: Any
    ) -> None:
        from precis.utils import handle_registry

        qid = _mk_quest(store, "A striving")
        sid_a = compute_mod.ensure_candidate(
            store, qid, {"name": "corner", "structure": _TWIN_A}
        )
        assert sid_a is not None
        compute_mod._ensure_candidate_detail(
            store, qid, {"name": "center", "structure": _TWIN_B}
        )
        handle_a = (
            handle_registry.try_format("structure", sid_a) or f"structure:{sid_a}"
        )
        logs = [
            b
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]
        dup_logs = [b for b in logs if "symmetry-duplicate proposal" in b.text]
        assert dup_logs
        assert handle_a in dup_logs[-1].text
        assert "translation" in dup_logs[-1].text

    def test_fresh_duplicate_structure_is_soft_deleted_and_stamped(
        self, store: Any
    ) -> None:
        from precis.utils import handle_registry

        qid = _mk_quest(store, "A striving")
        sid_a = compute_mod.ensure_candidate(
            store, qid, {"name": "corner", "structure": _TWIN_A}
        )
        assert sid_a is not None
        compute_mod._ensure_candidate_detail(
            store, qid, {"name": "center", "structure": _TWIN_B}
        )
        b_slug = compute_mod._candidate_slug(qid, _TWIN_B)
        fresh = store.get_ref(kind="structure", id=b_slug, include_deleted=True)
        assert fresh is not None
        assert fresh.retired_at is not None
        handle_a = (
            handle_registry.try_format("structure", sid_a) or f"structure:{sid_a}"
        )
        assert (fresh.meta or {}).get("symmetry_duplicate_of") == handle_a
        # never resolves as live going forward
        assert store.get_ref(kind="structure", id=b_slug) is None


def _mk_legacy_candidate(
    store: Any, quest_id: int, slug: str, spec: dict[str, Any], name: str
) -> int:
    """Build a candidate `structure` the way candidate-creation worked
    BEFORE the canonical hash existed: `put` with no ``normalize=True``, the
    `serves`/`candidate` wiring, and only the legacy absolute-position
    `geom_hash` stamped — no `geom_hash_c` — so
    :func:`precis.quest.frontier._flag_geom_duplicates`'s lazy backfill has
    something to do."""
    import json

    from precis.handlers.structure import StructureHandler
    from precis.store import Tag

    StructureHandler(hub=Hub(store=store)).put(
        id=slug, text=json.dumps(spec), title=name
    )
    ref = store.get_ref(kind="structure", id=slug)
    assert ref is not None
    with store.tx() as conn:
        store.add_link(
            src_ref_id=ref.id, dst_ref_id=quest_id, relation="serves", conn=conn
        )
        store.add_tag(ref.id, Tag.open("candidate"), set_by="system", conn=conn)
    scene, _handles = store.structure_load(ref.id)
    store.stamp_ref_meta(ref.id, {"geom_hash": compute_mod._geom_hash(scene)})
    return int(ref.id)


class TestFrontierGeomDuplicateFlag:
    """:func:`precis.quest.frontier._flag_geom_duplicates` over LEGACY
    candidates (minted before the canonical hash existed, `geom_hash` only)
    — the lazy-backfill path: it loads the scene, computes `geom_hash_c`,
    stamps it back, and only THEN can it see a translation twin the legacy
    absolute-position hash missed."""

    def test_translation_twin_flagged_after_lazy_backfill(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        slug_a = compute_mod._candidate_slug(qid, _TWIN_A)
        slug_b = compute_mod._candidate_slug(qid, _TWIN_B)
        sid_a = _mk_legacy_candidate(store, qid, slug_a, _TWIN_A, "a")
        sid_b = _mk_legacy_candidate(store, qid, slug_b, _TWIN_B, "b")

        # Legacy hash does NOT match this translation twin — confirms the
        # fixture actually exercises the backfill, not a pre-existing match.
        refs = store.fetch_refs_by_ids({sid_a, sid_b})
        assert refs[sid_a].meta["geom_hash"] != refs[sid_b].meta["geom_hash"]
        assert "geom_hash_c" not in refs[sid_a].meta
        assert "geom_hash_c" not in refs[sid_b].meta

        fr = quest_frontier(store, qid)
        by_id = {c.ref_id: c for c in (fr.frontier + fr.dominated + fr.unevaluated)}
        assert "duplicate_of" not in by_id[sid_a].flags
        assert by_id[sid_b].flags.get("duplicate_of") == by_id[sid_a].handle

        # the backfill happened — both structures now carry a stamped
        # geom_hash_c, and it's the SAME value (the whole point).
        refs_after = store.fetch_refs_by_ids({sid_a, sid_b})
        chc_a = refs_after[sid_a].meta.get("geom_hash_c")
        chc_b = refs_after[sid_b].meta.get("geom_hash_c")
        assert isinstance(chc_a, str) and chc_a == chc_b

    def test_render_frontier_tree_also_backfills_and_flags(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        slug_a = compute_mod._candidate_slug(qid, _TWIN_A)
        slug_b = compute_mod._candidate_slug(qid, _TWIN_B)
        _mk_legacy_candidate(store, qid, slug_a, _TWIN_A, "a")
        _mk_legacy_candidate(store, qid, slug_b, _TWIN_B, "b")

        tree = render_frontier_tree(store, qid)
        assert "dup-of" in tree


# ── energy-degeneracy tripwire (post-relax convergence, distinct hashes) ──


class TestEnergyTwinFlag:
    def test_sub_2mev_pair_flagged_energy_twin(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        # Same element, different z — genuinely different geom_hash_c, but
        # (by construction) the same composition → same atom_cost, so the
        # tripwire's grouping key matches.
        spec_a = {
            "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
            "ops": [{"op": "add_atom", "element": "Fe", "frac": [0.0, 0.0, 0.5]}],
        }
        spec_b = {
            "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
            "ops": [{"op": "add_atom", "element": "Fe", "frac": [0.0, 0.0, 0.62]}],
        }
        sid_a = compute_mod.ensure_candidate(
            store, qid, {"name": "a", "structure": spec_a}
        )
        sid_b = compute_mod.ensure_candidate(
            store, qid, {"name": "b", "structure": spec_b}
        )
        assert sid_a is not None and sid_b is not None and sid_a != sid_b
        refs = store.fetch_refs_by_ids({sid_a, sid_b})
        assert refs[sid_a].meta["geom_hash_c"] != refs[sid_b].meta["geom_hash_c"]
        store.structure_record_run(
            sid_a,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-10.0000,
        )
        store.structure_record_run(
            sid_b,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-10.0015,
        )
        fr = quest_frontier(store, qid)
        by_id = {c.ref_id: c for c in (fr.frontier + fr.dominated + fr.unevaluated)}
        assert by_id[sid_b].flags.get("energy_twin_of") == by_id[sid_a].handle
        assert "energy_twin_of" not in by_id[sid_a].flags

    def test_skips_same_hash_pair(self, store: Any) -> None:
        # A true geom_hash_c duplicate is already `duplicate_of`-flagged —
        # the energy tripwire must NOT also fire for it (the "AND different
        # geom_hash_c" gate).
        qid = _mk_quest(store, "A striving")
        slug_a = compute_mod._candidate_slug(qid, _TWIN_A)
        slug_b = compute_mod._candidate_slug(qid, _TWIN_B)
        sid_a = _mk_legacy_candidate(store, qid, slug_a, _TWIN_A, "a")
        sid_b = _mk_legacy_candidate(store, qid, slug_b, _TWIN_B, "b")
        # Same composition on both (single Fe atom each) → same atom_cost.
        for sid in (sid_a, sid_b):
            scene, _ = store.structure_load(sid)
            composition = compute_mod._candidate_composition(scene, None)
            assert composition is not None
            compute_mod._stamp_atom_cost(store, sid, composition)
        store.structure_record_run(
            sid_a,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-10.0000,
        )
        store.structure_record_run(
            sid_b,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-10.0005,
        )
        fr = quest_frontier(store, qid)  # backfills geom_hash_c -> same value
        by_id = {c.ref_id: c for c in (fr.frontier + fr.dominated + fr.unevaluated)}
        assert by_id[sid_b].flags.get("duplicate_of") == by_id[sid_a].handle
        assert "energy_twin_of" not in by_id[sid_b].flags
        assert "energy_twin_of" not in by_id[sid_a].flags


# ── frontier-tree pinned dossier chunk (Slice 4c-4) ─────────────────────


class TestFrontierTreeDossierChunk:
    def test_seed_text_distinct_from_rendered_empty_frontier(self, store: Any) -> None:
        """The unwritten seed (``_ensure_frontier_tree_chunk_for_ref``, before
        any tick has run ``update_frontier_tree``) must not be byte-identical to
        ``render_frontier_tree``'s own no-candidates output — otherwise a
        pinned chunk still holding the seed is indistinguishable from one that
        was correctly regenerated on a genuinely candidate-less quest
        (docs/backlog/quest-frontier-tree-seed-indistinguishable-from-empty.md)."""
        from precis.quest import dossier as dossier_mod

        qid = _mk_quest(store, "A striving")
        assert render_frontier_tree(store, qid) != dossier_mod._FRONTIER_TREE_SEED

        did = dossier_mod.ensure_dossier(store, qid)
        handle = dossier_mod._ensure_frontier_tree_chunk_for_ref(store, did)
        chunks = store.drafts.reading_order(did)
        seeded = next(c for c in chunks if c.handle == handle)
        assert seeded.text == dossier_mod._FRONTIER_TREE_SEED
        assert seeded.text != render_frontier_tree(store, qid)

    def test_creates_pinned_chunk_with_lineage_and_measure(self, store: Any) -> None:
        from precis.quest import dossier as dossier_mod

        qid = _mk_quest(store, "A striving")
        parent_id = compute_mod.ensure_candidate(
            store, qid, {"name": "parent-mat", "structure": _SPEC}
        )
        assert parent_id is not None
        parent_ref = store.fetch_refs_by_ids({parent_id})[parent_id]
        child_id = compute_mod.ensure_candidate(
            store,
            qid,
            {
                "name": "child-mat",
                "structure": _CHILD_SPEC,
                "parent": parent_ref.slug,
            },
        )
        assert child_id is not None
        store.structure_record_run(
            parent_id,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=10,
            max_disp=0.0,
            energy=-12.5,
        )

        handle1 = dossier_mod.update_frontier_tree(store, qid)
        did, _h, _text = dossier_mod.read_dossier(store, qid)
        assert did is not None
        chunks = store.drafts.reading_order(did)
        tree_chunk = next(
            c for c in chunks if (c.meta or {}).get("pinned") == "frontier-tree"
        )
        assert tree_chunk.handle == handle1
        assert "parent-mat" in tree_chunk.text
        assert "child-mat" in tree_chunk.text
        lines = [ln for ln in tree_chunk.text.splitlines() if ln.strip()]
        parent_line = next(ln for ln in lines if "parent-mat" in ln)
        child_line = next(ln for ln in lines if "child-mat" in ln)
        assert not parent_line.startswith(" ")  # root: no indent
        assert child_line.startswith(" ")  # nested under its parent

        # regenerating (e.g. a second tick) rewrites the SAME chunk in place.
        handle2 = dossier_mod.update_frontier_tree(store, qid)
        assert handle2 == handle1

    def test_candidate_handle_emitted_in_brackets_not_parens(self, store: Any) -> None:
        """The candidate handle must be ``[handle]`` (square brackets), not
        ``(handle)`` — the draft inline-reference grammar
        (:data:`precis.utils.mentions.BARE_BRACKET_REF_PATTERN`) only
        linkifies a bracketed handle, so a parenthesised one renders as dead
        text in the smartdraft web view."""
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        text = render_frontier_tree(store, qid)
        c = _cand(store, sid)
        line = next(ln for ln in text.splitlines() if "Pd" in ln)
        assert f"[{c.handle}]" in line
        assert f"({c.handle})" not in line
        # name immediately followed by the bracketed handle, no stray parens
        assert f"Pd [{c.handle}]:" in line

    def test_ruled_out_and_dup_markers_render(self, store: Any) -> None:
        # `_TWIN_A`/`_TWIN_B` via `ensure_candidate` would now dedupe at
        # CREATION time (the canonical hash catches this translation twin) —
        # build them the LEGACY way (`_mk_legacy_candidate`, pre-dating the
        # canonical hash) so two live candidates exist for the display-only
        # `_flag_geom_duplicates` lazy-backfill path to mark "dup-of".
        from precis.store import Tag

        qid = _mk_quest(store, "A striving")
        slug_a = compute_mod._candidate_slug(qid, _TWIN_A)
        slug_b = compute_mod._candidate_slug(qid, _TWIN_B)
        sid_a = _mk_legacy_candidate(store, qid, slug_a, _TWIN_A, "a")
        sid_b = _mk_legacy_candidate(store, qid, slug_b, _TWIN_B, "b")
        assert sid_a is not None and sid_b is not None
        store.add_tag(sid_a, Tag.open("ruled-out:relax-failed"), set_by="system")

        text = render_frontier_tree(store, qid)
        assert "ruled-out:relax-failed" in text
        assert "dup-of" in text

    def test_screen_to_verify_delta_line_when_barrier_superseded(
        self, store: Any
    ) -> None:
        """Tier-ladder UX item 4: once a candidate's canonical ``barrier``
        was superseded by a verify-tier run (``barrier_fidelity == 'verify'`` +
        a kept ``barrier_screen`` — :func:`compute._canonicalize_barrier`'s
        own contract), the frontier-tree line shows the delta itself
        (``"screen 0.84 → verified 0.96"``) rather than a single figure."""
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd-ladder", "structure": _SPEC}
        )
        assert sid is not None
        store.stamp_ref_meta(
            sid,
            {"barrier": 0.96, "barrier_screen": 0.84, "barrier_fidelity": "verify"},
        )
        text = render_frontier_tree(store, qid)
        line = next(ln for ln in text.splitlines() if "Pd-ladder" in ln)
        assert "screen 0.84 → verified 0.96" in line

    def test_survives_narrative_rewrite(self, store: Any) -> None:
        from precis.quest import dossier as dossier_mod

        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        dossier_mod.update_frontier_tree(store, qid)
        did, _h, _text = dossier_mod.read_dossier(store, qid)
        assert did is not None
        before = next(
            c
            for c in store.drafts.reading_order(did)
            if (c.meta or {}).get("pinned") == "frontier-tree"
        ).text

        dossier_mod.rewrite_dossier(store, qid, "# fresh narrative\n\nsomething new")

        after_tree = next(
            c
            for c in store.drafts.reading_order(did)
            if (c.meta or {}).get("pinned") == "frontier-tree"
        ).text
        assert after_tree == before  # untouched by the whole-rewrite
        # the narrative itself carries only the model's rewrite — no pinned
        # chunk (ledger or frontier-tree) leaks into it.
        assert dossier_mod.read_narrative(store, qid) == (
            "# fresh narrative\n\nsomething new"
        )

    @pytest.mark.slow  # 130s in the 2026-09-26 gate profile
    def test_regenerated_at_end_of_tick_after_harvest(self, store: Any) -> None:
        from precis.quest import dossier as dossier_mod

        qid = _mk_quest(store, "A striving")
        payload = {
            "logbook": [],
            "dossier_markdown": "",
            "proposals": [{"name": "Fe", "rationale": "x", "structure": _SPEC}],
        }
        out = run_quest_tick(
            store, qid, dispatch_fn=_fake_dispatch(payload), compute=True
        )
        assert out.candidates_created == 1
        did, _h, _text = dossier_mod.read_dossier(store, qid)
        assert did is not None
        tree_chunk = next(
            c
            for c in store.drafts.reading_order(did)
            if (c.meta or {}).get("pinned") == "frontier-tree"
        )
        assert "Fe" in tree_chunk.text


# ── graph synthesis figures (gr692320) ───────────────────────────────────


class TestQuestGraphSynthesis:
    def _two_frontier_candidates(self, store: Any) -> tuple[int, list[int]]:
        """A quest whose two candidates trade off energy/barrier, so BOTH
        sit on the frontier (mat-0 low energy/high barrier, mat-1 the
        reverse — neither dominates)."""
        qid = _mk_quest(store, "A striving")
        store.stamp_ref_meta(
            qid,
            {
                "rubric_objectives": [
                    {"key": "energy", "sense": "min"},
                    {"key": "barrier", "sense": "min"},
                ]
            },
        )
        ids = []
        for i, (elem, energy, barrier) in enumerate(
            (("Fe", -20.0, 0.8), ("Co", -8.0, 0.3))
        ):
            sid = compute_mod.ensure_candidate(
                store,
                qid,
                {
                    "name": f"mat-{i}",
                    "structure": {
                        "cell": {"a": 8.4, "b": 8.4, "c": 24.0},
                        "ops": [
                            {
                                "op": "add_atom",
                                "element": elem,
                                "frac": [0.0, 0.0, 0.5],
                            }
                        ],
                    },
                },
            )
            assert sid is not None
            store.structure_record_run(
                sid,
                fidelity="ml",
                on_version=1,
                converged=True,
                n_steps=10,
                max_disp=0.0,
                energy=energy,
            )
            store.stamp_ref_meta(sid, {"barrier": barrier})
            ids.append(sid)
        return qid, ids

    def test_synthesis_embeds_figures_without_a_dossier(self, store: Any) -> None:
        from precis.quest.directions import add_direction
        from precis.quest.dossier import dossier_ref_id

        qid, ids = self._two_frontier_candidates(store)
        add_direction(store, qid, "Compare NO adsorption sites")
        pw = store.insert_ref(
            kind="pathway",
            slug="pw-nh3",
            title="NO to NH3",
            meta={
                "structure_refs": {"NO": ids[0]},
                "graph": {
                    "nodes": [
                        {"id": "NO", "energy": -10.0, "rel_energy": 0.0},
                        {"id": "NH3", "energy": -9.6, "rel_energy": 0.4},
                    ],
                    "links": [
                        {
                            "source": "NO",
                            "target": "NH3",
                            "kind": "reaction",
                            "barrier": 0.55,
                            "delta_e": 0.4,
                        }
                    ],
                },
            },
        ).id
        for sid in ids:
            store.stamp_ref_meta(sid, {"barrier_pathway_ref_id": pw})

        handler = QuestHandler(hub=Hub(store=store))
        response = handler.get(id=qid, view="synthesis")

        assert dossier_ref_id(store, qid) is None
        assert "Compare NO adsorption sites" in response.body
        assert "Figure 1. Pareto frontier" in response.body
        assert response.body.count("Slab for frontier case") == 2
        assert response.body.count(f"— NO [st{ids[0]}]") == 2
        assert response.body.count("Energy profile for") == 1
        assert f"[pw{pw}]" in response.body
        assert len(response.images) == 4
        assert all(img.mime == "image/png" for img in response.images)
        assert all(img.data.startswith(b"\x89PNG\r\n\x1a\n") for img in response.images)

        store.stamp_ref_meta(ids[1], {"barrier": 0.9})
        refreshed = handler.get(id=qid, view="synthesis")
        assert len(refreshed.images) == 3
        assert all(
            f"[st{ids[1]}]" not in line
            for line in refreshed.body.splitlines()
            if "Slab for frontier case" in line
        )

    def test_no_candidates_produces_no_figures(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        response = QuestHandler(hub=Hub(store=store)).get(id=qid, view="synthesis")
        assert "A striving" in response.body
        assert "Frontier figures" not in response.body
        assert response.images == ()


# ── atom cost (slice B, kinetics cutover) ───────────────────────────────


class TestAtomCostPricing:
    def test_pure_element_is_log10_of_its_price(self) -> None:
        v = atomcost_mod.atom_cost({"Fe": 100})
        assert v == pytest.approx(math.log10(atomcost_mod.ELEMENT_USD_PER_KG["Fe"]))

    def test_matches_the_specified_formula_exactly(self) -> None:
        # log10( Σ(n_i·m_i·p_i) / Σ(n_i·m_i) ) — the mass-weighted average
        # USD/kg, log10'd. A 2%-Ru-on-Fe doping level (a realistic
        # substitutional dopant count on a small slab).
        counts = {"Fe": 98, "Ru": 2}
        mass_fe = 98 * atomcost_mod._ATOMIC_MASS["Fe"]
        mass_ru = 2 * atomcost_mod._ATOMIC_MASS["Ru"]
        expected = math.log10(
            (
                mass_fe * atomcost_mod.ELEMENT_USD_PER_KG["Fe"]
                + mass_ru * atomcost_mod.ELEMENT_USD_PER_KG["Ru"]
            )
            / (mass_fe + mass_ru)
        )
        assert atomcost_mod.atom_cost(counts) == pytest.approx(expected)

    def test_trace_precious_dopant_moves_price_toward_it_but_short_of_pure(
        self,
    ) -> None:
        # Ru is ~150,000x pricier than Fe per kg, so even a 2%-by-count
        # dopant swings the mass-weighted $/kg well above pure Fe's own
        # price — the SAME economics as a real Pt/Al2O3 catalyst costing far
        # more per kg than plain alumina at a few wt% loading. The doped
        # value must still land strictly BETWEEN the two pure endpoints,
        # never snapping to (or past) either one.
        fe_only = atomcost_mod.atom_cost({"Fe": 100})
        doped = atomcost_mod.atom_cost({"Fe": 98, "Ru": 2})
        ru_only = atomcost_mod.atom_cost({"Ru": 100})
        assert fe_only is not None and doped is not None and ru_only is not None
        assert fe_only < doped < ru_only

    def test_unpriced_trace_element_skipped_not_fabricated(self) -> None:
        # "Xx" is in neither table — a trace of it must not block pricing
        # the rest of a composition that IS mostly priced.
        v = atomcost_mod.atom_cost({"Fe": 99, "Xx": 1})
        assert v == pytest.approx(math.log10(atomcost_mod.ELEMENT_USD_PER_KG["Fe"]))

    def test_majority_unpriced_mass_returns_none(self) -> None:
        # He has a known atomic mass (so it counts toward total mass) but no
        # price — with almost all the mass unpriced, the >=50% coverage gate
        # must refuse rather than price off a sliver of Fe.
        assert atomcost_mod.atom_cost({"He": 99, "Fe": 1}) is None

    def test_wholly_unpriced_returns_none(self) -> None:
        assert atomcost_mod.atom_cost({"He": 10}) is None

    def test_empty_composition_returns_none(self) -> None:
        assert atomcost_mod.atom_cost({}) is None

    def test_zero_and_negative_counts_ignored(self) -> None:
        assert atomcost_mod.atom_cost({"Fe": 0, "Ru": -1}) is None

    def test_boolean_count_ignored(self) -> None:
        # bool is an int subclass — must never be treated as a real count.
        assert atomcost_mod.atom_cost({"Fe": True}) is None


class TestAtomCostDearest:
    def test_priciest_present_element_named_regardless_of_share(self) -> None:
        assert atomcost_mod.dearest({"Fe": 98, "Ru": 2}) == "Ru ≈ $15000/kg"

    def test_pure_element(self) -> None:
        assert atomcost_mod.dearest({"Fe": 1}) == "Fe ≈ $0.1/kg"

    def test_no_priced_element_present_is_none(self) -> None:
        assert atomcost_mod.dearest({"He": 5}) is None

    def test_empty_composition_is_none(self) -> None:
        assert atomcost_mod.dearest({}) is None


class TestCandidateComposition:
    def test_prefers_materialised_scene_over_spec(self, store: Any) -> None:
        pytest.importorskip("ase.build")
        qid = _mk_quest(store, "A striving")
        spec = {
            "ops": [{"op": "slab", "element": "Pd", "size": [2, 2, 3], "fix_layers": 1}]
        }
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd(111)", "structure": spec}
        )
        assert sid is not None
        scene, _handles = store.structure_load(sid)
        composition = compute_mod._candidate_composition(scene, spec)
        assert composition == {"Pd": 12}

    def test_falls_back_to_spec_ops_when_scene_unavailable(self) -> None:
        spec = {
            "ops": [
                {"op": "slab", "element": "Fe", "size": [2, 2, 2]},
                {"op": "set_element", "atom": "a1", "element": "Ru"},
            ]
        }
        assert compute_mod._candidate_composition(None, spec) == {"Fe": 8, "Ru": 1}

    def test_no_scene_no_ops_is_none(self) -> None:
        assert compute_mod._candidate_composition(None, {"cell": {}}) is None
        assert compute_mod._candidate_composition(None, None) is None

    def test_add_atom_site_counts_in_spec_fallback(self) -> None:
        # add_atom_site (site-symbolic placement) must be counted the same
        # as add_atom in the un-materialised spec-ops fallback.
        spec = {
            "ops": [
                {"op": "slab", "element": "Pd", "size": [2, 2, 2]},
                {
                    "op": "add_atom_site",
                    "element": "H",
                    "site": {"type": "top", "anchors": ["aPd1"]},
                },
            ]
        }
        assert compute_mod._candidate_composition(None, spec) == {"Pd": 8, "H": 1}

    def test_add_atom_site_candidate_counts_element_from_materialised_scene(
        self, store: Any
    ) -> None:
        pytest.importorskip("ase.build")
        qid = _mk_quest(store, "A striving")
        spec = {
            "ops": [
                {"op": "slab", "element": "Pd", "size": [2, 2, 3], "fix_layers": 1},
                {
                    "op": "add_atom_site",
                    "element": "H",
                    "site": {
                        "type": "hollow",
                        "anchors": ["aPd10", "aPd11", "aPd12"],
                    },
                },
            ]
        }
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd(111)+H", "structure": spec}
        )
        assert sid is not None
        scene, _handles = store.structure_load(sid)
        composition = compute_mod._candidate_composition(scene, spec)
        assert composition == {"Pd": 12, "H": 1}


class TestAtomCostStampedAtCandidateCreation:
    def test_ensure_candidate_stamps_atom_cost_and_dearest(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        meta = store.fetch_refs_by_ids({sid})[sid].meta
        assert meta.get("atom_cost") == pytest.approx(
            math.log10(atomcost_mod.ELEMENT_USD_PER_KG["Fe"])
        )
        assert meta.get("atom_cost_dearest") == "Fe ≈ $0.1/kg"


class TestAtomCostHarvestBackfill:
    def _strip_atom_cost(self, store: Any, sid: int) -> None:
        """Simulate a pre-slice-B candidate: the key is wholly ABSENT (not
        merely null — ``stamp_ref_meta(..., {"atom_cost": None})`` would
        leave a JSON ``null`` present, which is not what an old candidate
        looks like), same shape :func:`compute._candidate_composition`'s
        harvest backfill checks for with ``"atom_cost" not in meta``."""
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET meta = meta - 'atom_cost' - 'atom_cost_dearest' "
                "WHERE ref_id = %s",
                (sid,),
            )
            conn.commit()

    def test_missing_atom_cost_backfilled_on_harvest(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        self._strip_atom_cost(store, sid)
        assert "atom_cost" not in (store.fetch_refs_by_ids({sid})[sid].meta or {})

        compute_mod.harvest_measures(store, qid)

        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("atom_cost") == pytest.approx(
            math.log10(atomcost_mod.ELEMENT_USD_PER_KG["Fe"])
        )
        assert meta.get("atom_cost_dearest") == "Fe ≈ $0.1/kg"

    def test_existing_atom_cost_left_untouched_on_harvest(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Fe", "structure": _SPEC}
        )
        assert sid is not None
        # A sentinel value that harvest would never recompute — proves the
        # backfill is skipped once the key is already present.
        store.stamp_ref_meta(sid, {"atom_cost": -99.0})

        compute_mod.harvest_measures(store, qid)

        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("atom_cost") == -99.0


class TestAtomCostSurvivesResetCompute:
    def test_reset_compute_does_not_null_atom_cost(self, store: Any) -> None:
        qid = _mk_quest(store, "Lowest-barrier Pd catalyst")
        store.stamp_ref_meta(
            qid, {"reaction_config": {"substrate": "NO", "target": "NH3"}}
        )
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        stamped = store.fetch_refs_by_ids({sid})[sid].meta.get("atom_cost")
        assert stamped is not None
        store.stamp_ref_meta(sid, {"barrier": 0.5, "barrier_trusted": True})

        compute_mod.reset_compute(store, qid)

        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert meta.get("barrier") is None  # the barrier lane WAS reset
        assert meta.get("atom_cost") == stamped  # composition-derived — untouched
        assert "atom_cost" not in compute_mod._AUTOCATPATH_MEASURE_KEYS


class TestFrontierViewportRatchet:
    def test_creates_viewport_when_absent(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        compute_mod._ratchet_frontier_viewport(store, qid, {"atom_cost": (-1.0, 2.0)})
        meta = store.fetch_refs_by_ids({qid})[qid].meta or {}
        assert meta.get("frontier_viewport") == {"atom_cost": [-1.0, 2.0]}

    def test_widens_but_never_shrinks(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        compute_mod._ratchet_frontier_viewport(store, qid, {"atom_cost": (-1.0, 2.0)})
        # A narrower fresh span must not shrink the pinned range.
        compute_mod._ratchet_frontier_viewport(store, qid, {"atom_cost": (0.0, 1.0)})
        meta = store.fetch_refs_by_ids({qid})[qid].meta or {}
        assert meta.get("frontier_viewport") == {"atom_cost": [-1.0, 2.0]}
        # A span that's wider on ONE side unions in only that side.
        compute_mod._ratchet_frontier_viewport(store, qid, {"atom_cost": (-3.0, 1.5)})
        meta = store.fetch_refs_by_ids({qid})[qid].meta or {}
        assert meta.get("frontier_viewport") == {"atom_cost": [-3.0, 2.0]}

    def test_malformed_existing_entry_is_replaced_outright(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        store.stamp_ref_meta(qid, {"frontier_viewport": {"atom_cost": "garbage"}})
        compute_mod._ratchet_frontier_viewport(store, qid, {"atom_cost": (0.0, 1.0)})
        meta = store.fetch_refs_by_ids({qid})[qid].meta or {}
        assert meta.get("frontier_viewport") == {"atom_cost": [0.0, 1.0]}

    def test_second_measure_key_added_alongside_first(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        compute_mod._ratchet_frontier_viewport(store, qid, {"atom_cost": (-1.0, 2.0)})
        compute_mod._ratchet_frontier_viewport(store, qid, {"barrier": (0.1, 0.9)})
        meta = store.fetch_refs_by_ids({qid})[qid].meta or {}
        assert meta.get("frontier_viewport") == {
            "atom_cost": [-1.0, 2.0],
            "barrier": [0.1, 0.9],
        }

    def test_empty_updates_is_a_noop(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        compute_mod._ratchet_frontier_viewport(store, qid, {})
        meta = store.fetch_refs_by_ids({qid})[qid].meta or {}
        assert "frontier_viewport" not in meta

    def test_harvest_ratchets_viewport_from_a_fresh_barrier(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": "Pd", "structure": _SPEC}
        )
        assert sid is not None
        store.insert_ref(
            kind="job",
            slug=None,
            title="autocatpath_explore",
            meta={"job_type": "autocatpath_explore", "result": {"barrier": 0.7}},
            parent_id=sid,
        )
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({qid})[qid].meta or {}
        viewport = meta.get("frontier_viewport") or {}
        assert viewport.get("barrier") == [0.7, 0.7]
        # the same-pass atom_cost backfill widens it too (a fresh candidate,
        # stamped at creation — this harvest doesn't need to backfill it,
        # but the creation-time stamp still contributes no viewport entry;
        # only a HARVEST-stamped measure does, per the docstring contract).
        assert "atom_cost" not in viewport


class TestFoldViewportUpdates:
    def test_widens_across_calls(self) -> None:
        updates: dict[str, tuple[float, float]] = {}
        compute_mod._fold_viewport_updates(updates, {"barrier": 0.5})
        compute_mod._fold_viewport_updates(updates, {"barrier": 0.2})
        compute_mod._fold_viewport_updates(updates, {"barrier": 0.9})
        assert updates == {"barrier": (0.2, 0.9)}

    def test_ignores_non_numeric_and_bool(self) -> None:
        updates: dict[str, tuple[float, float]] = {}
        compute_mod._fold_viewport_updates(
            updates,
            {
                "barrier_trusted": True,
                "kinetics_note": "excluded step",
                "barrier": 0.4,
            },
        )
        assert updates == {"barrier": (0.4, 0.4)}


class TestCleanRungRunsAreNotMeasurements:
    """gr343666: a rung-0 ``clean``/``geo`` pass (no calculator, energy None
    by design) is recorded by EVERY structure put/edit. The quest must never
    read it as a relax result (the tick model built a phantom
    "converged-but-no-energy infra fault" out of those log lines), as the
    "latest relax" behind the 0-step guard, or as a frontier convergence."""

    def _candidate(self, store: Any, qid: int, name: str = "Pd") -> int:
        sid = compute_mod.ensure_candidate(
            store, qid, {"name": name, "structure": _SPEC}
        )
        assert sid is not None
        return sid

    def _autocatpath_job(self, store: Any, sid: int, meta: dict[str, Any]) -> int:
        return store.insert_ref(
            kind="job",
            slug=None,
            title="autocatpath_explore",
            meta={"job_type": "autocatpath_explore", **meta},
            parent_id=sid,
        ).id

    @staticmethod
    def _quest_logs(store: Any, qid: int) -> list[str]:
        return [
            b.text
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]

    def test_clean_run_is_not_harvested_as_a_relax_result(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        store.structure_record_run(
            sid,
            fidelity="clean",
            on_version=1,
            converged=True,
            n_steps=19,
            max_disp=0.3,
        )
        res = compute_mod.harvest_measures(store, qid)
        assert res.results_harvested == 0
        logs = self._quest_logs(store, qid)
        assert not any("relax result for" in t for t in logs)
        assert not any("no energy" in t for t in logs)

    def test_ml_run_still_harvested_when_a_clean_pass_follows(self, store: Any) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        ml_id = store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=12,
            max_disp=0.1,
            energy=-10.0,
        )
        store.structure_record_run(
            sid, fidelity="clean", on_version=2, converged=True, n_steps=1, max_disp=0.0
        )
        res = compute_mod.harvest_measures(store, qid)
        assert res.results_harvested == 1
        relax_logs = [
            t for t in self._quest_logs(store, qid) if "relax result for" in t
        ]
        assert len(relax_logs) == 1
        assert "E=-10 eV" in relax_logs[0]
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert int(meta["quest_harvested_upto"]) >= int(ml_id)

    def test_clean_pass_after_relax_does_not_trip_unrelaxed_guard(
        self, store: Any
    ) -> None:
        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=12,
            max_disp=0.1,
            energy=-10.0,
        )
        # the "degenerate n_steps=0 / max_disp=0" signature: a clean pass over
        # an already-clean geometry — NOT a 0-step ML relax
        store.structure_record_run(
            sid, fidelity="clean", on_version=2, converged=True, n_steps=0, max_disp=0.0
        )
        self._autocatpath_job(store, sid, {"result": {"barrier": 0.5}})
        compute_mod.harvest_measures(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        assert "barrier_unrelaxed_geometry" not in meta

    def test_clean_pass_after_relax_keeps_candidate_on_frontier(
        self, store: Any
    ) -> None:
        from precis.quest.frontier import quest_frontier

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        store.structure_record_run(
            sid,
            fidelity="ml",
            on_version=1,
            converged=True,
            n_steps=12,
            max_disp=0.1,
            energy=-10.0,
        )
        store.structure_record_run(
            sid, fidelity="clean", on_version=2, converged=True, n_steps=3, max_disp=0.2
        )
        fr = quest_frontier(store, qid, objectives=[("energy", "min")])
        assert [c.ref_id for c in fr.frontier] == [sid]
        assert fr.frontier[0].converged is True
        assert fr.frontier[0].measures["energy"] == -10.0

    def test_only_a_clean_pass_is_not_a_converged_candidate(self, store: Any) -> None:
        from precis.quest.frontier import quest_frontier

        qid = _mk_quest(store, "A striving")
        sid = self._candidate(store, qid)
        store.structure_record_run(
            sid,
            fidelity="clean",
            on_version=1,
            converged=True,
            n_steps=19,
            max_disp=0.3,
        )
        fr = quest_frontier(store, qid, objectives=[("energy", "min")])
        assert fr.frontier == []
        assert [c.ref_id for c in fr.unevaluated] == [sid]
        assert fr.unevaluated[0].converged is False


# ── the tick's `neb` field → apply_neb → queue_neb_edge (gr573265) ─────


class TestApplyNeb:
    """``apply_neb`` — the tool-less tick's channel onto ``mode='neb'``:
    named endpoints resolve, the IS must serve the quest, the pair gates
    run at mint, every refusal lands as a logbook observation."""

    @staticmethod
    def _structure(store: Any) -> StructureHandler:
        return StructureHandler(hub=Hub(store=store))

    @staticmethod
    def _relaxed_pair(store: Any, structure: StructureHandler) -> Any:
        """The pair-check fixture pair (ch_is + transfer-derived ch_fs)
        with a converged ml run stubbed on each current version."""
        from tests.test_structure_pair_check import _put_is_fs

        _put_is_fs(structure)
        refs = []
        for slug in ("ch_is", "ch_fs"):
            ref = store.get_ref(kind="structure", id=slug)
            assert ref is not None, slug
            store.structure_record_run(
                ref.id,
                fidelity="ml",
                on_version=store.structure_version(ref.id),
                converged=True,
                n_steps=120,
                max_disp=0.0,
                model="mace_mp",
                energy=-12.3,
            )
            refs.append(ref)
        return refs[0], refs[1]

    @staticmethod
    def _pin_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PRECIS_MLIP_NODES", "alpha,beta")
        for env in ("PRECIS_AUTOCATPATH_ROUTE_NODE", "PRECIS_DFT_NODE"):
            monkeypatch.delenv(env, raising=False)

    @staticmethod
    def _logs(store: Any, qid: int) -> list[str]:
        return [
            b.text
            for b in store.chunks.list_chunks_for_ref(qid)
            if b.chunk_kind == "quest_log"
        ]

    def test_queues_the_edge_and_charges_the_quest(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._pin_nodes(monkeypatch)
        structure = self._structure(store)
        is_ref, _fs_ref = self._relaxed_pair(store, structure)
        qid = _mk_quest(store, "A barrier striving")
        store.add_link(src_ref_id=is_ref.id, dst_ref_id=qid, relation="serves")
        queued = compute_mod.apply_neb(
            store,
            qid,
            [{"is": is_ref.slug, "fs": "ch_fs", "why": "C-H scission"}],
        )
        assert queued == 1
        runs = store.struct_neb_runs_for(is_ref.id)
        assert len(runs) == 1 and runs[0]["status"] == "queued"
        # quest_ref_id stamps the stored row only — the quest's daily lane.
        assert runs[0]["params"]["quest_ref_id"] == str(qid)
        logs = self._logs(store, qid)
        assert any("neb queued" in t and "C-H scission" in t for t in logs)

    def test_is_must_serve_the_quest(self, store: Any) -> None:
        """A barrier minted on a non-serving structure harvests nowhere —
        refuse with a note rather than burning GPU."""
        structure = self._structure(store)
        is_ref, _fs_ref = self._relaxed_pair(store, structure)
        qid = _mk_quest(store, "A barrier striving")
        queued = compute_mod.apply_neb(store, qid, [{"is": "ch_is", "fs": "ch_fs"}])
        assert queued == 0
        assert store.struct_neb_runs_for(is_ref.id) == []
        logs = self._logs(store, qid)
        assert any("neb refused" in t and "does not resolve" in t for t in logs)

    def test_pair_gate_refusal_names_the_fix(self, store: Any) -> None:
        """No converged ml runs → the 'relaxed' gate's refusal surfaces
        the relax op in the logbook note (the gate table's own next=)."""
        from tests.test_structure_pair_check import _put_is_fs

        structure = self._structure(store)
        _put_is_fs(structure)
        is_ref = store.get_ref(kind="structure", id="ch_is")
        assert is_ref is not None
        qid = _mk_quest(store, "A barrier striving")
        store.add_link(src_ref_id=is_ref.id, dst_ref_id=qid, relation="serves")
        queued = compute_mod.apply_neb(store, qid, [{"is": "ch_is", "fs": "ch_fs"}])
        assert queued == 0
        assert store.struct_neb_runs_for(is_ref.id) == []
        logs = self._logs(store, qid)
        assert any("neb refused" in t and "relax" in t for t in logs)

    def test_malformed_missing_fs_and_cap_notes(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._pin_nodes(monkeypatch)
        structure = self._structure(store)
        is_ref, _fs_ref = self._relaxed_pair(store, structure)
        qid = _mk_quest(store, "A barrier striving")
        store.add_link(src_ref_id=is_ref.id, dst_ref_id=qid, relation="serves")
        queued = compute_mod.apply_neb(
            store,
            qid,
            [
                {"is": "ch_is"},  # no `fs`
                {"is": "ch_is", "fs": "ch_fs"},  # over the cap of 1
            ],
        )
        assert queued == 0
        assert store.struct_neb_runs_for(is_ref.id) == []
        logs = self._logs(store, qid)
        assert any("needs both `is` and `fs`" in t for t in logs)
        assert any("per-tick cap" in t for t in logs)

    def test_compute_lane_off_holds_the_payload(self, store: Any) -> None:
        structure = self._structure(store)
        is_ref, _fs_ref = self._relaxed_pair(store, structure)
        qid = _mk_quest(store, "A barrier striving")
        store.stamp_ref_meta(qid, {"compute_lane": "off"})
        store.add_link(src_ref_id=is_ref.id, dst_ref_id=qid, relation="serves")
        queued = compute_mod.apply_neb(store, qid, [{"is": "ch_is", "fs": "ch_fs"}])
        assert queued == 0
        assert store.struct_neb_runs_for(is_ref.id) == []
        assert any("compute_lane" in t for t in self._logs(store, qid))

    def test_identical_request_collapses_onto_inflight(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A repeat `neb` entry for the same edge collapses onto the
        in-flight run — counted (the measurement exists), not refused."""
        self._pin_nodes(monkeypatch)
        structure = self._structure(store)
        is_ref, _fs_ref = self._relaxed_pair(store, structure)
        qid = _mk_quest(store, "A barrier striving")
        store.add_link(src_ref_id=is_ref.id, dst_ref_id=qid, relation="serves")
        entry = {"is": "ch_is", "fs": "ch_fs"}
        assert compute_mod.apply_neb(store, qid, [entry]) == 1
        assert compute_mod.apply_neb(store, qid, [entry]) == 1
        assert len(store.struct_neb_runs_for(is_ref.id)) == 1
        assert any("neb queued" in t for t in self._logs(store, qid))

    def test_tick_neb_field_dispatches(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End to end: a tick payload's `neb` entry mints the edge and
        counts as a real dispatch (the stall counter resets)."""
        self._pin_nodes(monkeypatch)
        structure = self._structure(store)
        is_ref, _fs_ref = self._relaxed_pair(store, structure)
        qid = _mk_quest(store, "A barrier striving")
        store.add_link(src_ref_id=is_ref.id, dst_ref_id=qid, relation="serves")
        payload = {
            "logbook": [],
            "dossier_markdown": "",
            "neb": [{"is": "ch_is", "fs": "ch_fs", "why": "the step"}],
        }
        out = run_quest_tick(
            store, qid, dispatch_fn=_fake_dispatch(payload), compute=True
        )
        assert out.sims_dispatched >= 1
        assert len(store.struct_neb_runs_for(is_ref.id)) == 1

    def test_tick_neb_field_is_clamped_on_the_inquiry_body(
        self, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The inquiry backstop: a payload `neb` entry on an inquiry-body
        tick mints nothing (same clamp as `proposals`)."""
        from precis.quest.weave_tick import QUEST_BODY_INQUIRY

        self._pin_nodes(monkeypatch)
        structure = self._structure(store)
        is_ref, _fs_ref = self._relaxed_pair(store, structure)
        qid = _mk_quest(store, "A barrier striving")
        store.add_link(src_ref_id=is_ref.id, dst_ref_id=qid, relation="serves")
        payload = {
            "logbook": [],
            "dossier_markdown": "",
            "neb": [{"is": "ch_is", "fs": "ch_fs"}],
        }
        run_quest_tick(
            store,
            qid,
            dispatch_fn=_fake_dispatch(payload),
            compute=True,
            quest_body=QUEST_BODY_INQUIRY,
        )
        assert store.struct_neb_runs_for(is_ref.id) == []


# ── environment-space ranking at env_best (td568641) ──────────────────

_ENV_SPACE: dict[str, Any] = {"axes": {"T": [350, 900]}, "TOF_floor": 0.001}

#: The network/environment basis an env measure must carry to rank — an
#: unstamped env value is unprovenanced and demotes to the run-point
#: cohort (review td659951), so every env-ranked fixture stamps it under
#: ``network_basis_by_key``.
_ENV_BASIS: dict[str, Any] = {
    "digest": "d1",
    "template": "coadsorbed",
    "version": "0.25.0",
    "environment_basis": "env-a",
    "tpd_basis": "none",
}

_SPEC_B: dict[str, Any] = {
    "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
    "ops": [{"op": "add_atom", "element": "Ni", "frac": [0.0, 0.0, 0.5]}],
}

_SPEC_C: dict[str, Any] = {
    "cell": {"a": 8.4, "b": 8.4, "c": 24.0, "pbc": [True, True, False]},
    "ops": [{"op": "add_atom", "element": "Cu", "frac": [0.0, 0.0, 0.5]}],
}


def _env_candidate(
    store: Any, qid: int, spec: dict[str, Any], name: str, energy: float
) -> int:
    sid = compute_mod.ensure_candidate(store, qid, {"name": name, "structure": spec})
    assert sid is not None
    store.structure_record_run(
        sid,
        fidelity="ml",
        on_version=1,
        converged=True,
        n_steps=5,
        max_disp=0.0,
        energy=energy,
    )
    return sid


def _env_best(j: float, footing: str = "computed") -> dict[str, Any]:
    return {
        "point": {"U": -0.1, "pH": 7.0, "T": 600.0},
        "J": j,
        "terms": {"m_kin": {"value": j, "reason": ""}},
        "limiting": "m_kin",
        "footing": footing,
    }


class TestEnvFrontierDeclarations:
    """env_best_J / env_pareto_fraction are declared measures; the
    structured stamps never rank."""

    def test_senses_optional_label_description(self) -> None:
        from precis.quest import frontier as frontier_mod

        assert frontier_mod._DEFAULT_SENSE["env_best_J"] == "max"
        assert frontier_mod._DEFAULT_SENSE["env_pareto_fraction"] == "max"
        assert "env_pareto_fraction" in frontier_mod._DEFAULT_OPTIONAL
        for key in ("env_best_J", "env_pareto_fraction"):
            assert frontier_mod._AXIS_LABELS[key]
            assert frontier_mod._AXIS_DESCRIPTIONS[key]
        assert frontier_mod.ENV_OBJECTIVES == (
            ("env_best_J", "max"),
            ("env_pareto_fraction", "max"),
        )
        assert frozenset({"env_pareto_fraction"}) == frontier_mod._ENV_OPTIONAL
        for key in ("env_best", "env_pareto", "env_next"):
            assert key in frontier_mod._META_NON_MEASURE

    def test_structured_stamps_never_become_measures(self, store: Any) -> None:
        qid = _mk_quest(store, "An env striving")
        store.stamp_ref_meta(qid, {"environment_space": dict(_ENV_SPACE)})
        sid = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        store.stamp_ref_meta(
            sid,
            {
                "env_best": _env_best(1.2),
                "env_best_J": 1.2,
                "env_pareto": [{"point": {"U": -0.1}, "J": 1.2}],
                "env_next": {
                    "point": {"U": 0.4},
                    "reason": "outside the sweep box",
                    "cart_items": ["coverage_scan"],
                },
            },
        )
        c = _cand(store, sid)
        # structured stamps are flags/provenance, never ranking measures
        assert c.measures.get("env_best_J") == 1.2
        for key in ("env_best", "env_pareto", "env_next"):
            assert key not in c.measures
        assert c.flags["env_best"]["J"] == 1.2


class TestEnvFrontier:
    def _quest(self, store: Any) -> int:
        qid = _mk_quest(store, "An env striving")
        store.stamp_ref_meta(qid, {"environment_space": dict(_ENV_SPACE)})
        return qid

    def test_no_env_space_is_unchanged(self, store: Any) -> None:
        """Ruling me568770: a quest whose meta lists no environment_space
        ranks exactly as before — same objectives, same bands, no
        rank_basis flag."""
        qid = _mk_quest(store, "A plain striving")
        sid = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        fr = quest_frontier(store, qid)
        assert fr.objectives == [("energy", "min")]
        assert fr.run_point_objectives == []
        assert [c.ref_id for c in fr.frontier] == [sid]
        assert "rank_basis" not in fr.frontier[0].flags
        _rows, schema = __import__(
            "precis.quest.frontier", fromlist=["leaderboard"]
        ).leaderboard(fr)
        assert "env_limiting" not in schema
        assert "env_footing" not in schema

    def test_legacy_ranking_ignores_stale_env_basis(self, store: Any) -> None:
        from precis.quest.frontier import leaderboard

        qid = _mk_quest(store, "A plain striving")
        store.stamp_ref_meta(
            qid, {"rubric_objectives": [{"key": "P_side", "sense": "min"}]}
        )
        run = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        stale = _env_candidate(store, qid, _SPEC_B, "Ni", -5.0)
        assert compute_mod._pinned_network_basis(store, qid) is None
        store.stamp_ref_meta(
            run, {"P_side": 0.1, "network_basis_by_key": {"P_side": dict(_ENV_BASIS)}}
        )
        before = quest_frontier(store, qid)
        assert [c.ref_id for c in before.frontier] == [run]
        store.stamp_ref_meta(
            stale,
            {
                "env_best": _env_best(1.2),
                "env_best_J": 1.2,
                "network_basis_by_key": {
                    "env_best_J": {**_ENV_BASIS, "version": "999.0.0"}
                },
            },
        )
        after = quest_frontier(store, qid)
        assert [c.ref_id for c in after.frontier] == [run]
        assert leaderboard(after) == leaderboard(before)

    def test_env_space_no_env_ranked_ranks_at_run_point(self, store: Any) -> None:
        """No env_best yet anywhere → today's split, every row run_point."""
        qid = self._quest(store)
        a = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        b = _env_candidate(store, qid, _SPEC_B, "Ni", -8.0)
        fr = quest_frontier(store, qid)
        assert fr.objectives == [("energy", "min")]
        assert fr.run_point_objectives == [("energy", "min")]
        assert [c.ref_id for c in fr.frontier] == [b]
        assert [c.ref_id for c in fr.dominated] == [a]
        for c in [*fr.frontier, *fr.dominated]:
            assert c.flags["rank_basis"] == "run_point"

    def test_one_env_ranked_splits_the_cohorts(self, store: Any) -> None:
        """The env-ranked slab owns the frontier; the run-point slab —
        which would dominate it on the old objectives — sits in
        provisional with the reason, never compared across cohorts."""
        qid = self._quest(store)
        env_slab = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        run_slab = _env_candidate(store, qid, _SPEC_B, "Ni", -20.0)
        store.stamp_ref_meta(
            env_slab,
            {
                "env_best": _env_best(1.2),
                "env_best_J": 1.2,
                "network_basis_by_key": {"env_best_J": dict(_ENV_BASIS)},
            },
        )
        fr = quest_frontier(store, qid)
        assert list(fr.objectives) == list(
            [("env_best_J", "max"), ("env_pareto_fraction", "max")]
        )
        assert [c.ref_id for c in fr.frontier] == [env_slab]
        assert fr.frontier[0].flags["rank_basis"] == "env_best"
        # Ni (energy -20) would dominate Fe (-5) on the old objectives —
        # the cohorts are never compared, so it is provisional instead.
        prov = {pc.candidate.ref_id: pc for pc in fr.provisional}
        assert run_slab in prov
        assert "no env_best yet: ranked at its run point" in prov[run_slab].reasons
        assert prov[run_slab].candidate.flags["rank_basis"] == "run_point"
        assert prov[run_slab].on_frontier  # leads the run-point cohort
        assert env_slab not in prov
        assert not fr.dominated

    def test_candidate_order_changes_nothing(
        self, store: Any, monkeypatch: Any
    ) -> None:
        from precis.quest import gaps

        qid = self._quest(store)
        env_slab = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        run_slab = _env_candidate(store, qid, _SPEC_B, "Ni", -20.0)
        store.stamp_ref_meta(
            env_slab,
            {
                "env_best": _env_best(1.2),
                "env_best_J": 1.2,
                "network_basis_by_key": {"env_best_J": dict(_ENV_BASIS)},
            },
        )
        first = quest_frontier(store, qid)
        live = gaps._live_servers(store, qid)
        monkeypatch.setattr(gaps, "_live_servers", lambda *_: list(reversed(live)))
        second = quest_frontier(store, qid)
        for a, b in zip(first.frontier, second.frontier, strict=True):
            assert a.ref_id == b.ref_id
        assert {pc.candidate.ref_id for pc in first.provisional} == {
            pc.candidate.ref_id for pc in second.provisional
        }
        assert run_slab in {pc.candidate.ref_id for pc in second.provisional}

    def test_j_vs_fraction_both_on_the_front(self, store: Any) -> None:
        """One slab wins J, the other the fraction — neither dominates."""
        qid = self._quest(store)
        peak = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        broad = _env_candidate(store, qid, _SPEC_B, "Ni", -5.0)
        store.stamp_ref_meta(
            peak,
            {
                "env_best": _env_best(2.0),
                "env_best_J": 2.0,
                "env_pareto_fraction": 0.1,
                "network_basis_by_key": {
                    "env_best_J": dict(_ENV_BASIS),
                    "env_pareto_fraction": dict(_ENV_BASIS),
                },
            },
        )
        store.stamp_ref_meta(
            broad,
            {
                "env_best": _env_best(1.0),
                "env_best_J": 1.0,
                "env_pareto_fraction": 0.9,
                "network_basis_by_key": {
                    "env_best_J": dict(_ENV_BASIS),
                    "env_pareto_fraction": dict(_ENV_BASIS),
                },
            },
        )
        fr = quest_frontier(store, qid)
        assert {c.ref_id for c in fr.frontier} == {peak, broad}
        assert not fr.dominated

    def test_missing_fraction_still_ranks_worst(self, store: Any) -> None:
        """env_pareto_fraction is optional: a slab without it still ranks
        but loses the axis to one that has it."""
        qid = self._quest(store)
        bare = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        full = _env_candidate(store, qid, _SPEC_B, "Ni", -5.0)
        store.stamp_ref_meta(
            bare,
            {
                "env_best": _env_best(1.0),
                "env_best_J": 1.0,
                "network_basis_by_key": {"env_best_J": dict(_ENV_BASIS)},
            },
        )
        store.stamp_ref_meta(
            full,
            {
                "env_best": _env_best(1.0),
                "env_best_J": 1.0,
                "env_pareto_fraction": 0.5,
                "network_basis_by_key": {
                    "env_best_J": dict(_ENV_BASIS),
                    "env_pareto_fraction": dict(_ENV_BASIS),
                },
            },
        )
        fr = quest_frontier(store, qid)
        assert [c.ref_id for c in fr.frontier] == [full]
        assert [c.ref_id for c in fr.dominated] == [bare]

    def test_strict_automatic_ranking_keeps_fraction_optional(self, store: Any) -> None:
        from precis.quest.frontier import leaderboard

        qid = self._quest(store)
        bare = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        full = _env_candidate(store, qid, _SPEC_B, "Ni", -5.0)
        fallback = _env_candidate(store, qid, _SPEC_C, "Cu", -100.0)
        store.stamp_ref_meta(
            bare,
            {
                "env_best": _env_best(2.0),
                "env_best_J": 2.0,
                "network_basis_by_key": {"env_best_J": dict(_ENV_BASIS)},
            },
        )
        store.stamp_ref_meta(
            full,
            {
                "env_best": _env_best(1.0),
                "env_best_J": 1.0,
                "env_pareto_fraction": 0.5,
                "network_basis_by_key": {
                    "env_best_J": dict(_ENV_BASIS),
                    "env_pareto_fraction": dict(_ENV_BASIS),
                },
            },
        )
        fr = quest_frontier(store, qid, strict=True)
        assert {c.ref_id for c in fr.frontier} == {bare, full}
        assert not fr.dominated
        assert {pc.candidate.ref_id for pc in fr.provisional} == {fallback}
        assert fr.optional == {"env_pareto_fraction"}
        rows, _ = leaderboard(fr)
        assert [row["name"] for row in rows if row["band"] == "provisional"] == [
            "Cu",
        ]

    def test_ranked_fractions_have_mutually_compatible_bases(self, store: Any) -> None:
        qid = self._quest(store)
        j_basis = {k: v for k, v in _ENV_BASIS.items() if k != "digest"}
        slabs = [
            _env_candidate(store, qid, _SPEC, "Fe", -5.0),
            _env_candidate(store, qid, _SPEC_B, "Ni", -5.0),
        ]
        for sid, digest in zip(slabs, ("dA", "dB"), strict=True):
            store.stamp_ref_meta(
                sid,
                {
                    "env_best": _env_best(1.0),
                    "env_best_J": 1.0,
                    "env_pareto_fraction": 0.5,
                    "network_basis_by_key": {
                        "env_best_J": j_basis,
                        "env_pareto_fraction": {**j_basis, "digest": digest},
                    },
                },
            )
        fr = quest_frontier(store, qid)
        ranked = [*fr.frontier, *fr.dominated]
        assert {c.ref_id for c in ranked} == set(slabs)
        assert sum("env_pareto_fraction" in c.measures for c in ranked) == 1

    def test_basis_mismatch_drops_to_run_point(self, store: Any) -> None:
        """A stale network/environment basis demotes env_best_J off the
        measures — the slab falls back to the run-point cohort."""
        qid = self._quest(store)
        fresh = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        stale = _env_candidate(store, qid, _SPEC_B, "Ni", -5.0)
        new_basis = {
            "digest": "d1",
            "template": "coadsorbed",
            "version": "0.25.0",
            "environment_basis": "env-a",
            "tpd_basis": "none",
        }
        old_basis = {
            "digest": "d0",
            "template": "parked",
            "version": "0.24.0",
            "environment_basis": "env-a",
            "tpd_basis": "none",
        }
        store.stamp_ref_meta(
            fresh,
            {
                "env_best": _env_best(1.0),
                "env_best_J": 1.0,
                "network_basis_by_key": {"env_best_J": new_basis},
            },
        )
        store.stamp_ref_meta(
            stale,
            {
                "env_best": _env_best(2.0),
                "env_best_J": 2.0,
                "network_basis_by_key": {"env_best_J": old_basis},
            },
        )
        fr = quest_frontier(store, qid)
        # `stale`'s higher J must NOT win — its basis predates the current
        # network, so it demotes and joins the run-point cohort.
        assert [c.ref_id for c in fr.frontier] == [fresh]
        prov = {pc.candidate.ref_id: pc for pc in fr.provisional}
        assert stale in prov
        assert prov[stale].candidate.flags["rank_basis"] == "run_point"
        assert prov[stale].candidate.flags["network_stale"]
        assert "env_best_J_untrusted_value" in prov[stale].candidate.flags

    def test_env_footing_mismatch_cannot_rank_together(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """The pin is a version+template pair only — it carries no
        ``environment_basis``, so two env evaluations stamped under
        different environment bases both survive
        ``apply_network_demotion`` and would rank together. The footing
        check demotes the off-footing slab to the run-point cohort before
        the env values ever compare; the plurality basis is the
        reference."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.25.0")
        qid = self._quest(store)
        store.stamp_ref_meta(qid, {"reaction_config": {"network": "ammonia"}})
        a1 = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        a2 = _env_candidate(store, qid, _SPEC_B, "Ni", -5.0)
        odd = _env_candidate(store, qid, _SPEC_C, "Cu", -5.0)
        base = {
            "digest": "d1",
            "template": "coadsorbed",
            "version": "0.25.0",
            "tpd_basis": "none",
        }
        env_a = {**base, "environment_basis": "env-a"}
        env_b = {**base, "environment_basis": "env-b"}
        for sid, j in ((a1, 2.0), (a2, 1.0)):
            store.stamp_ref_meta(
                sid,
                {
                    "env_best": _env_best(j),
                    "env_best_J": j,
                    "network_basis_by_key": {"env_best_J": env_a},
                },
            )
        # The odd slab's J is the highest of all — it must NOT win: its
        # env basis is incommensurate, so it demotes to the run-point
        # cohort before any env comparison happens.
        store.stamp_ref_meta(
            odd,
            {
                "env_best": _env_best(99.0),
                "env_best_J": 99.0,
                "network_basis_by_key": {"env_best_J": env_b},
            },
        )
        fr = quest_frontier(store, qid)
        # The two env-a slabs still compare among themselves (a1 wins J,
        # a2 is dominated); the env-b slab never enters the env split.
        assert {c.ref_id for c in fr.frontier} == {a1}
        assert {c.ref_id for c in fr.dominated} == {a2}
        prov = {pc.candidate.ref_id: pc for pc in fr.provisional}
        assert odd in prov
        assert "no env_best yet: ranked at its run point" in prov[odd].reasons
        assert prov[odd].candidate.flags["rank_basis"] == "run_point"
        assert prov[odd].candidate.flags["network_stale"]
        assert "env_best_J_untrusted_value" in prov[odd].candidate.flags

    def test_env_footing_unstamped_measure_demotes(self, store: Any) -> None:
        """An env_best_J with no stamped basis is unprovenanced — env
        values have no legacy (the stamp machinery shipped with the
        measures), so it demotes to the run-point cohort even while a
        stamped slab ranks (review td659951)."""
        qid = self._quest(store)
        bare = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        stamped = _env_candidate(store, qid, _SPEC_B, "Ni", -5.0)
        # bare's J is the higher one — it must NOT win: without a basis
        # it can never be shown to share the cohort's footing.
        store.stamp_ref_meta(bare, {"env_best": _env_best(9.0), "env_best_J": 9.0})
        store.stamp_ref_meta(
            stamped,
            {
                "env_best": _env_best(1.0),
                "env_best_J": 1.0,
                "network_basis_by_key": {"env_best_J": dict(_ENV_BASIS)},
            },
        )
        fr = quest_frontier(store, qid)
        assert [c.ref_id for c in fr.frontier] == [stamped]
        assert not fr.dominated
        prov = {pc.candidate.ref_id: pc for pc in fr.provisional}
        assert bare in prov
        assert "no env_best yet: ranked at its run point" in prov[bare].reasons
        assert prov[bare].candidate.flags["rank_basis"] == "run_point"
        assert prov[bare].candidate.flags["network_stale"]
        assert prov[bare].candidate.flags["env_best_J_untrusted_value"] == 9.0

    def test_env_footing_entirely_unstamped_cohort(self, store: Any) -> None:
        """Every env value unprovenanced → no slab is env-ranked at all:
        the footing check demotes them all even with no reference basis,
        and the result is exactly today's run-point split (review
        td659951)."""
        qid = self._quest(store)
        a = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        b = _env_candidate(store, qid, _SPEC_B, "Ni", -8.0)
        for sid, j in ((a, 9.0), (b, 1.0)):
            store.stamp_ref_meta(sid, {"env_best": _env_best(j), "env_best_J": j})
        fr = quest_frontier(store, qid)
        assert fr.objectives == [("energy", "min")]
        assert fr.run_point_objectives == [("energy", "min")]
        assert [c.ref_id for c in fr.frontier] == [b]
        assert [c.ref_id for c in fr.dominated] == [a]
        for c in [*fr.frontier, *fr.dominated]:
            assert c.flags["rank_basis"] == "run_point"
            assert c.flags["network_stale"]
            assert c.flags["network_stale_basis"] == {
                "template": "unstamped",
                "version": None,
            }
        assert fr.frontier[0].flags["env_best_J_untrusted_value"] == 1.0
        assert fr.dominated[0].flags["env_best_J_untrusted_value"] == 9.0

    def test_env_footing_cohort_is_mutually_compatible(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """A digestless basis matches two different digests by template,
        but the two digests never match each other: the plurality
        (digestless) reference must not let both enter one Pareto split
        (review td659951)."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.25.0")
        qid = self._quest(store)
        bare = {"template": "coadsorbed", "version": "0.25.0"}
        da = {**bare, "digest": "dA"}
        db = {**bare, "digest": "dB"}
        specs = (_SPEC, _SPEC_B, _SPEC_C)
        sids = [
            _env_candidate(store, qid, spec, name, -5.0)
            for spec, name in zip(specs, ("Fe", "Ni", "Cu"), strict=True)
        ]
        more = _env_candidate(
            store,
            qid,
            {
                "cell": _SPEC["cell"],
                "ops": [{"op": "add_atom", "element": "Co", "frac": [0, 0, 0.5]}],
            },
            "Co",
            -5.0,
        )
        for sid, basis, j in (
            (sids[0], da, 3.0),
            (sids[1], db, 2.0),
            (sids[2], bare, 1.0),
            (more, bare, 1.5),
        ):
            store.stamp_ref_meta(
                sid,
                {
                    "env_best": _env_best(j),
                    "env_best_J": j,
                    "network_basis_by_key": {"env_best_J": basis},
                },
            )
        fr = quest_frontier(store, qid)
        ranked = {c.ref_id for c in [*fr.frontier, *fr.dominated]}
        assert not {sids[0], sids[1]} <= ranked
        assert len({sids[0], sids[1]} & ranked) == 1
        assert {sids[2], more} <= ranked

    @pytest.mark.parametrize("pinned", [False, True])
    def test_fractions_do_not_vote_on_the_footing(
        self, store: Any, monkeypatch: Any, pinned: bool
    ) -> None:
        """The footing reference is the plurality of live env_best_J
        stamps — the measure that alone defines the env cohort. Two
        fraction-only slabs on basis B must not out-vote the quest's only
        valid J on incompatible basis A into demotion, reverting the
        quest to run-point ranking (review td659951)."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.25.0")
        qid = self._quest(store)
        if pinned:
            store.stamp_ref_meta(qid, {"reaction_config": {"network": "ammonia"}})
        else:
            assert compute_mod._pinned_network_basis(store, qid) is None
        j_slab = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        f1 = _env_candidate(store, qid, _SPEC_B, "Ni", -5.0)
        f2 = _env_candidate(store, qid, _SPEC_C, "Cu", -5.0)
        base = {
            "digest": "d1",
            "template": "coadsorbed",
            "version": "0.25.0",
            "tpd_basis": "none",
        }
        env_a = {**base, "environment_basis": "env-a"}
        env_b = {
            **base,
            "environment_basis": "env-b",
            "version": "0.25.0" if pinned else "0.26.0",
        }
        store.stamp_ref_meta(
            j_slab,
            {
                "env_best": _env_best(1.0),
                "env_best_J": 1.0,
                "env_pareto_fraction": 0.8,
                "network_basis_by_key": {
                    "env_best_J": env_a,
                    "env_pareto_fraction": env_b,
                },
            },
        )
        for sid in (f1, f2):
            store.stamp_ref_meta(
                sid,
                {
                    "env_pareto_fraction": 0.9,
                    "network_basis_by_key": {"env_pareto_fraction": env_b},
                },
            )
        fr = quest_frontier(store, qid)
        # The valid J survives: the quest ranks on the env pair and the
        # J-carrying slab owns the frontier.
        assert list(fr.objectives) == [
            ("env_best_J", "max"),
            ("env_pareto_fraction", "max"),
        ]
        assert [c.ref_id for c in fr.frontier] == [j_slab]
        assert fr.frontier[0].flags["rank_basis"] == "env_best"
        assert "env_pareto_fraction" not in fr.frontier[0].measures
        # The fraction-only slabs never entered the env split; their
        # env-b fraction is validated against the J-derived reference and
        # demotes, so they sit in the run-point cohort with the reason.
        prov = {pc.candidate.ref_id: pc for pc in fr.provisional}
        assert {f1, f2} <= set(prov)
        for sid in (f1, f2):
            assert "no env_best yet: ranked at its run point" in prov[sid].reasons
            assert prov[sid].candidate.flags["rank_basis"] == "run_point"
            assert "env_pareto_fraction" not in prov[sid].candidate.measures

    def test_run_point_unevaluated_row_carries_the_reason(self, store: Any) -> None:
        """A run-point cohort slab with nothing measured on the run-point
        objectives stays in ``unevaluated`` but still carries the
        fallback reason — on its flags, since a plain Candidate has no
        reasons list (review td659951)."""
        from precis.quest.frontier import leaderboard

        qid = self._quest(store)
        env_slab = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        # A candidate with no recorded run at all: nothing measured on
        # the run-point objectives either.
        blank = compute_mod.ensure_candidate(
            store, qid, {"name": "blank", "structure": _SPEC_B}
        )
        assert blank is not None
        store.stamp_ref_meta(
            env_slab,
            {
                "env_best": _env_best(1.2),
                "env_best_J": 1.2,
                "network_basis_by_key": {"env_best_J": dict(_ENV_BASIS)},
            },
        )
        fr = quest_frontier(store, qid)
        unev = {c.ref_id: c for c in fr.unevaluated}
        assert blank in unev
        assert unev[blank].flags["rank_basis"] == "run_point"
        assert unev[blank].flags["run_point_reason"] == (
            "no env_best yet: ranked at its run point"
        )
        # The awaiting-band leaderboard row renders the reason.
        unev[blank].flags["barrier_assurance"] = "PASS"
        rows, _schema = leaderboard(fr)
        row = next(r for r in rows if r["band"] == "awaiting")
        assert row["env_footing"] == "run-point"
        assert "no env_best yet: ranked at its run point" in row["quality"]
        assert "PASS" in row["quality"]

    def test_dropped_environment_space_hides_stale_stamps(self, store: Any) -> None:
        """A quest that dropped ``environment_space`` but whose candidates
        keep env stamps shows no env columns and no env text."""
        from precis.quest.frontier import (
            _env_footing_text,
            _env_limiting_text,
            leaderboard,
        )

        qid = _mk_quest(store, "No env striving")
        sid = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        store.stamp_ref_meta(sid, {"env_best": _env_best(1.2), "env_best_J": 1.2})
        fr = quest_frontier(store, qid)
        c = fr.frontier[0] if fr.frontier else fr.provisional[0].candidate
        assert c.flags["env_best"]["J"] == 1.2
        assert _env_limiting_text(c) == ""
        assert _env_footing_text(c) == ""
        _rows, schema = leaderboard(fr)
        assert "env_limiting" not in schema
        assert "env_footing" not in schema

    def test_explicit_objectives_bypass_env_rule(self, store: Any) -> None:
        """An explicit objective override is exactly that — the env rule
        only applies when the caller passed no objectives."""
        qid = self._quest(store)
        env_slab = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        store.stamp_ref_meta(env_slab, {"env_best": _env_best(1.2), "env_best_J": 1.2})
        fr = quest_frontier(store, qid, objectives=[("energy", "min")])
        assert fr.objectives == [("energy", "min")]
        assert [c.ref_id for c in fr.frontier] == [env_slab]
        assert "rank_basis" not in fr.frontier[0].flags

    def test_env_best_reaches_flags(self, store: Any) -> None:
        qid = self._quest(store)
        sid = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        store.stamp_ref_meta(sid, {"env_best": _env_best(1.2)})
        c = _cand(store, sid)
        assert c.flags["env_best"]["limiting"] == "m_kin"
        assert c.flags["env_best"]["footing"] == "computed"

    def test_reset_compute_clears_the_five_keys(self, store: Any) -> None:
        qid = self._quest(store)
        sid = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        store.stamp_ref_meta(
            sid,
            {
                "env_best": _env_best(1.2),
                "env_best_J": 1.2,
                "env_pareto": [{"J": 1.2}],
                "env_next": {"point": {}, "reason": "r", "cart_items": []},
                "env_pareto_fraction": 0.5,
            },
        )
        compute_mod.reset_compute(store, qid)
        meta = store.fetch_refs_by_ids({sid})[sid].meta or {}
        for key in (
            "env_best",
            "env_pareto",
            "env_next",
            "env_best_J",
            "env_pareto_fraction",
        ):
            assert meta.get(key) is None, key


class TestEnvRunPointCohortGuards:
    """Review td659951: the run-point cohort obeys the same assurance
    rules as every other provisional split, and env stamps never act as
    barrier staleness evidence."""

    def _env_quest(self, store: Any) -> int:
        qid = _mk_quest(store, "An env striving")
        store.stamp_ref_meta(qid, {"environment_space": dict(_ENV_SPACE)})
        return qid

    def _ranked_slab(self, store: Any, qid: int) -> int:
        sid = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        store.stamp_ref_meta(
            sid,
            {
                "env_best": _env_best(1.2),
                "env_best_J": 1.2,
                "network_basis_by_key": {"env_best_J": dict(_ENV_BASIS)},
            },
        )
        return sid

    def test_failed_assurance_cannot_lead_the_run_point_cohort(
        self, store: Any
    ) -> None:
        """Both FAIL checks from ``_provisional_split`` apply to the
        run-point cohort: a failed-assurance slab is excluded from the
        domination pool (its untrusted values must not knock eligible
        slabs off the front) and can never read "would lead" itself."""
        qid = self._env_quest(store)
        self._ranked_slab(store, qid)
        failed = _env_candidate(store, qid, _SPEC_B, "Ni", -20.0)
        eligible = _env_candidate(store, qid, _SPEC_C, "Cu", -5.0)
        store.stamp_ref_meta(failed, {"barrier_assurance": "FAIL"})
        fr = quest_frontier(store, qid)
        prov = {pc.candidate.ref_id: pc for pc in fr.provisional}
        assert set(prov) == {failed, eligible}
        # Ni's -20 energy dominates Cu's -5 — but a FAIL slab cannot lead
        # or dominate: Cu leads the run-point cohort, Ni sits below it.
        assert prov[eligible].on_frontier
        assert not prov[failed].on_frontier
        # The failed slab's value still surfaces, marked unconfirmed.
        assert prov[failed].measures["energy"] == -20.0

    def test_env_only_basis_map_leaves_legacy_barrier_untouched(
        self, store: Any, monkeypatch: Any
    ) -> None:
        """A fraction-only stamp's basis map says nothing about whether
        the run-point barrier was re-measured: with no env-ranked slab
        at all, the quest must rank exactly as it does without the env
        stamp — the legacy barrier stays on the frontier, not demoted to
        provisional (review td659951)."""
        monkeypatch.setenv(compute_mod._AUTOCATPATH_VERSION_ENV, "0.25.0")
        qid = self._env_quest(store)
        store.stamp_ref_meta(
            qid,
            {
                "reaction_config": {"network": "ammonia"},
                "rubric_objectives": [{"key": "barrier", "sense": "min"}],
            },
        )
        legacy = _env_candidate(store, qid, _SPEC, "Fe", -5.0)
        store.stamp_ref_meta(legacy, {"barrier": 0.8})
        before = quest_frontier(store, qid)
        assert [c.ref_id for c in before.frontier] == [legacy]
        # A fraction-only env stamp lands — the basis map carries ONLY
        # the env key, no barrier basis.
        store.stamp_ref_meta(
            legacy,
            {
                "env_pareto_fraction": 0.9,
                "network_basis_by_key": {"env_pareto_fraction": dict(_ENV_BASIS)},
            },
        )
        after = quest_frontier(store, qid)
        # The pre-stamp barrier rule reads env keys as no evidence at
        # all: the barrier is not demoted, so the slab still ranks on
        # the run-point objective — frontier, not provisional.
        assert [c.ref_id for c in after.frontier] == [legacy]
        assert after.frontier[0].flags["rank_basis"] == "run_point"
        assert after.frontier[0].measures["barrier"] == 0.8
        assert "barrier_untrusted_value" not in after.frontier[0].flags
        assert not after.provisional
