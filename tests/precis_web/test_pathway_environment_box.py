"""Environment reader and linked-page checks without engine or job dispatch."""

import json
import re
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import pytest

from precis_pathway.environment import Environment
from precis_pathway.ph_terms import product_protonation
from precis_web.pathway_environment_box import environment_box


def _point(t: float = 300, p: float = 1) -> Environment:
    return Environment.from_dict({"T": t, "p_total": p, "gases": {"inputs": {"NO": 1}}})


def test_sparse_and_invalid_legacy_config() -> None:
    for meta in ({}, {"config": {"conditions": {"T": float("nan")}}}):
        box = environment_box(meta, None)
        json.dumps(box, allow_nan=False)
        assert box["lookup"]["status"] == "none"
        assert box["controls"]["U"]["state"] == "not-computed"
        assert "electrochemical" not in box["record"]
        assert box["snaps"] == []


def test_temperature_profile_never_borrows_kinetic_result() -> None:
    run = _point()
    selected = _point(400)
    meta = {"config": {"environment": run.to_dict()}}
    box = environment_box(meta, selected)
    assert box["controls"]["T"]["state"] == "not-computed"
    assert box["controls"]["T"]["job"] == "measure_modes"
    assert "Profile not computed" in box["controls"]["T"]["text"]
    assert environment_box(meta, run)["controls"]["T"]["state"] == "stored"


def test_bracketed_lookup_has_bounds_without_interpolating_or_extrapolating() -> None:
    base = _point()
    sweep = {
        "environment": base.to_dict(),
        "points": [
            {"T": t, "p_total": p, "tof_mf": 2.0} for t in (300, 400) for p in (1, 2)
        ],
    }
    meta = {
        "config": {"environment": base.to_dict()},
        "results": {"kinetics_sweep": sweep},
    }
    box = environment_box(meta, _point(350, 1.5))
    assert box["lookup"]["status"] == "bracketed"
    assert "corners" not in box["lookup"]
    assert "bracketed between 300 and 400 K" in box["controls"]["T"]["text"]
    assert "no interpolated rate displayed" in box["controls"]["T"]["text"]
    assert box["controls"]["p_total"]["state"] == "stored"
    assert box["controls"]["T"]["state"] == "stored"
    assert (
        "Pressure profile repricing not computed" in box["controls"]["p_total"]["text"]
    )
    assert box["profile_available"] is False
    assert box["controls"]["p_total"]["job"] == "recompute_kinetics"
    assert environment_box(meta, _point(450))["lookup"]["status"] == "none"
    changed = Environment.from_dict(
        {**_point(350, 1.5).to_dict(), "electrochemical": {"pH": 7}}
    )
    assert environment_box(meta, changed)["lookup"]["status"] == "none"


def test_product_shift_is_relative_to_stored_graph_without_mutation() -> None:
    graph = {
        "nodes": [{"id": "NH3", "rel_energy": 1.0}, {"id": "*~nh3", "rel_energy": 2.0}],
        "links": [{"source": "NH3", "target": "*~nh3", "delta_e": 1.0}],
    }
    meta: dict[str, Any] = {
        "graph": graph,
        "results": {"speciation": {"species": {"NH3": {"dG": -0.1}}}},
    }
    original = deepcopy(meta)
    selected = Environment.from_dict(
        {**_point().to_dict(), "electrochemical": {"pH": 7}}
    )
    box = environment_box(meta, selected)
    assert box["profile_shifts"]["NH3"] == 0
    shift = product_protonation("NH3", selected)
    assert shift is not None
    assert box["profile_shifts"]["*~nh3"] == pytest.approx(shift + 0.1)
    assert meta == original
    assert environment_box(meta, _point())["profile_shifts"]["*~nh3"] == 0
    meta["config"] = {"environment": selected.to_dict()}
    assert environment_box(meta, None)["profile_shifts"]["*~nh3"] == pytest.approx(
        shift + 0.1
    )
    meta["results"]["speciation"]["species"]["NH3"]["dG"] = None
    invalid = environment_box(meta, selected)
    assert invalid["profile_note"]
    assert invalid["controls"]["pH"]["state"] == "not-computed"


@pytest.mark.parametrize("outputs", [{}, "far"])
@pytest.mark.parametrize("with_composition", [False, True])
def test_optional_snaps_require_actual_sweep_point(
    outputs: dict | str, with_composition: bool
) -> None:
    base = Environment.from_dict(
        {"T": 300, "gases": {"inputs": {"NO": 1}, "outputs": outputs}}
    )
    sweep = {
        "environment": base.to_dict(),
        "optimum": {
            "T": 400,
            "p_total": 2,
            "value": 3,
            **({"composition": {"NO": 1}} if with_composition else {}),
        },
        "points": [{"T": 400, "p_total": 2, "tof_mf": 3}],
    }
    meta = {"results": {"kinetics_sweep": sweep}}
    snaps = environment_box(meta, None, operating_conditions={"T": 350, "U_RHE": -0.2})[
        "snaps"
    ]
    assert [snap["label"] for snap in snaps] == [
        "Quest operating point",
        "Sweep optimum",
    ]
    assert snaps[0]["record"]["electrochemical"] == {"U_vs_RHE": -0.2}
    assert snaps[1]["record"]["T"] == 400
    sweep["points"] = []
    assert environment_box(meta, None)["snaps"] == []


def test_sweep_fixture_optimum_matches_resolved_pressures() -> None:
    sweep = json.loads(
        Path("tests/fixtures/kinetics_sweep.json").read_text(encoding="utf-8")
    )
    original = deepcopy(sweep)
    meta = {"results": {"kinetics_sweep": sweep}}
    snaps = environment_box(meta, None)["snaps"]
    assert [snap["label"] for snap in snaps] == ["Sweep optimum"]
    optimum = sweep["optimum"]
    row = next(
        row
        for row in sweep["points"]
        if row["T"] == optimum["T"] and row["p_total"] == optimum["p_total"]
    )
    point = Environment.from_dict(snaps[0]["record"])
    assert optimum["T"] == point.T
    assert point.p_total == pytest.approx(30)
    assert point.to_dict()["gases"]["inputs"] == row["pressures"]
    assert environment_box(meta, point)["lookup"]["status"] == "exact"
    assert sweep == original

    # The summary weights and stored pressures differ only by their scale;
    # a genuinely different mixture must still refuse the optimum snap.
    sweep["optimum"]["composition"]["NO"] = 0.2
    assert environment_box(meta, None)["snaps"] == []


def test_stored_she_point_and_quest_snap_use_rhe_bank() -> None:
    stored = Environment.from_dict(
        {"T": 300, "electrochemical": {"U_vs_SHE": -0.2, "pH": 7}}
    )
    box = environment_box(
        {"config": {"environment": stored.to_dict()}},
        None,
        operating_conditions={"U_vs_SHE": -0.2, "pH": 7},
    )
    for record in (box["record"], box["run_record"], box["snaps"][0]["record"]):
        assert "U_vs_SHE" not in record["electrochemical"]
        assert record["electrochemical"]["U_vs_RHE"] == pytest.approx(stored.u_rhe)
        assert record["electrochemical"]["pH"] == 7


def test_snap_does_not_replace_recorded_composition() -> None:
    base = _point()
    sweep = {
        "environment": base.to_dict(),
        "optimum": {"T": 400, "p_total": 2, "value": 3, "composition": {"H2": 1}},
        "points": [{"T": 400, "p_total": 2, "tof_mf": 3}],
    }
    assert environment_box({"results": {"kinetics_sweep": sweep}}, None)["snaps"] == []


def test_resolved_gases_preserve_all_partial_pressures_on_gas_edit() -> None:
    selected = Environment.from_dict(
        {
            "T": 300,
            "p_total": 10,
            "gases": {
                "inputs": {"NO": 1, "H2": 3},
                "outputs": {"NH3": 1},
                "inerts": {"Ar": 5},
            },
        }
    )
    box = environment_box({}, selected)
    values = {(gas["side"], gas["name"]): gas["value"] for gas in box["gases"]}
    assert values == {
        ("inputs", "NO"): 1,
        ("inputs", "H2"): 3,
        ("outputs", "NH3"): 1,
        ("inerts", "Ar"): 5,
    }
    # Non-unit sum distinguishes resolved partial pressures from raw weights.
    scaled = Environment.from_dict({**selected.to_dict(), "p_total": 20})
    scaled_box = environment_box({}, scaled)
    assert scaled_box["resolved_gases"] == {
        "inputs": {"NO": 2, "H2": 6},
        "outputs": {"NH3": 2},
        "inerts": {"Ar": 10},
    }
    edited = Environment.from_dict(
        {"T": scaled.T, "gases": scaled_box["resolved_gases"]}
    )
    assert edited.matches(scaled)


def test_profile_baseline_uses_legacy_result_temperature_and_preserves_ph() -> None:
    graph = {"nodes": [{"id": "*", "rel_energy": 0}], "links": []}
    meta = {"results": {"T": 300}, "graph": graph}
    box = environment_box(meta, None)
    assert box["run_record"]["T"] == 300
    assert box["record"]["T"] == 300
    assert box["profile_available"] is True
    assert box["controls"]["pH"]["state"] == "stored"
    assert "Stored reservoir footing" in box["controls"]["pH"]["text"]
    assert (
        environment_box(meta, Environment.from_dict({"T": 298.15}))["profile_available"]
        is False
    )


@pytest.mark.parametrize(
    ("config", "temperature"),
    [
        ({}, 300),
        ({"conditions": {"temperature": 350}}, 350),
        ({"electrochemistry": {"T": 400}}, 400),
        ({"environment": {"T": 450}}, 450),
    ],
)
def test_result_temperature_link_reopens_stored_kinetics(
    client, runtime, config: dict, temperature: float
) -> None:
    from .test_pathway_detail import _GRAPH3_NH, _seed_pathway

    meta = {
        "config": config,
        "results": {
            "T": 300,
            "kinetics": {"tof": 1, "product": "NH3", "coverages": {"*": 1}},
        },
        "graph": _GRAPH3_NH,
    }
    original = deepcopy(meta)
    _seed_pathway(runtime.store, meta=meta, body_text=None)
    box = environment_box(meta, None)
    copied = Environment.from_dict(box["record"])
    assert temperature == copied.T
    before_calls = list(runtime.calls)
    for url in ("/refs/pathway/171696", "/refs/pathway/171696?" + copied.to_url()):
        response = client.get(url)
        assert response.status_code == 200
        panel = re.search(
            r'<script type="application/json" id="kinetics-data">(.*?)</script>',
            response.text,
            re.S,
        )
        assert panel is not None
        assert json.loads(panel[1])["ml"]["tof"] == 1
    reopened = environment_box(
        meta, Environment.from_url(dict(parse_qsl(copied.to_url())))
    )
    assert reopened["lookup"]["status"] == "exact"
    assert reopened["lookup"]["source"] == "kinetics"
    assert reopened["record"] == box["record"]
    assert reopened["profile_available"] is True
    assert runtime.calls == before_calls
    assert meta == original


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"conditions": {"potential_U": "optimal"}}, -0.65),
        ({"electrochemistry": {"U_vs_RHE": "optimal"}}, -0.65),
        (
            {
                "conditions": {"potential_U": -0.2},
                "electrochemistry": {"U_vs_RHE": "optimal"},
            },
            -0.2,
        ),
        ({"conditions": {"potential_U": "-0.3"}}, -0.3),
        (
            {
                "conditions": {"potential_U": "-0.3"},
                "electrochemistry": {"U_vs_RHE": "optimal"},
            },
            -0.3,
        ),
    ],
)
def test_legacy_operating_potential_keeps_profile(
    config: dict, expected: float
) -> None:
    meta = {
        "config": config,
        "results": {"U_opt": -0.65, "T": 300},
        "graph": {"nodes": [{"id": "*", "rel_energy": 0}], "links": []},
    }
    original = deepcopy(meta)
    box = environment_box(meta, None)
    assert box["record"]["electrochemical"]["U_vs_RHE"] == pytest.approx(expected)
    assert box["record"]["T"] == 300
    assert box["profile_available"] is True
    assert box["controls"]["T"]["state"] == "stored"
    reopened = environment_box(meta, Environment.from_dict(box["record"]))
    assert reopened["profile_available"] is True
    assert meta == original


@pytest.mark.parametrize(
    "metadata",
    [
        {"config": {"conditions": {"temperature": None}}},
        {"config": {"conditions": {"pH": 99}}},
        {"config": {"conditions": {"pressures": {"NO": 0}}}},
        {"config": {"kinetics": {"sticking": {"NO": 0}}}},
        {"config": {"conditions": ["legacy"]}},
        {"config": {"electrochemistry": ["legacy"]}},
        {
            "config": {
                "conditions": {"potential_U": "optimal"},
                "electrochemistry": ["legacy"],
            }
        },
        {"results": {"T": float("inf")}},
    ],
)
def test_unprojectable_metadata_does_not_hide_stored_graph(metadata: dict) -> None:
    meta = {
        **metadata,
        "graph": {"nodes": [{"id": "*", "rel_energy": 0}], "links": []},
    }
    box = environment_box(meta, None)
    assert box["profile_available"] is True
    assert box["stored_view"] is True
    assert box["controls"]["T"]["state"] == "not-computed"
    # Links retain the original entry; fallback controls are not a solve.
    selected = Environment.from_dict(box["record"])
    assert environment_box(meta, selected)["profile_available"] is False


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("stored_shift", [None, -0.1])
def test_copy_link_reopens_identical_product_energies(
    legacy: bool, stored_shift: float | None
) -> None:
    graph = {
        "nodes": [{"id": "NH3", "energy": 0.0}, {"id": "*~nh3", "energy": 0.2}],
        "links": [{"source": "NH3", "target": "*~nh3", "delta_e": 0.2}],
    }
    config = (
        {"conditions": {"temperature": 298.15, "pH": 7}}
        if legacy
        else {"environment": {"T": 298.15, "electrochemical": {"pH": 7}}}
    )
    results = (
        {}
        if stored_shift is None
        else {"speciation": {"species": {"NH3": {"dG": stored_shift}}}}
    )
    meta = {"config": config, "graph": graph, "results": results}
    opened = environment_box(meta, None)
    copied = Environment.from_dict(opened["record"])
    reopened = environment_box(
        meta, Environment.from_url(dict(parse_qsl(copied.to_url())))
    )
    assert opened["profile_available"] is True
    assert reopened["profile_available"] is True
    expected = product_protonation("NH3", copied)
    assert expected is not None
    assert opened["profile_shifts"]["*~nh3"] == pytest.approx(
        expected - (stored_shift or 0)
    )
    for node in graph["nodes"]:
        first_energy = node["energy"] + opened["profile_shifts"][node["id"]]
        linked_energy = node["energy"] + reopened["profile_shifts"][node["id"]]
        assert linked_energy == pytest.approx(first_energy)
    assert reopened["record"] == opened["record"]
    assert reopened["controls"]["pH"] == opened["controls"]["pH"]


def test_unreadable_protonation_keeps_stored_view_without_serializing_a_point() -> None:
    meta = {
        "config": {"conditions": {"pH": 7}},
        "results": {"speciation": {"species": {"NH3": {"dG": None}}}},
        "graph": {
            "nodes": [{"id": "NH3", "energy": 0.0}, {"id": "*~nh3", "energy": 0.2}],
            "links": [{"source": "NH3", "target": "*~nh3", "delta_e": 0.2}],
        },
    }
    box = environment_box(meta, None)
    assert box["profile_available"] is True
    assert box["stored_view"] is True
    assert box["profile_shifts"] == {}
    assert box["profile_note"]


@pytest.mark.parametrize("extra_node", [{}, {"id": None}])
@pytest.mark.parametrize("extra_link", [{}, {"source": "NH3", "target": None}])
def test_incomplete_legacy_rows_preserve_renderable_graph(
    extra_node: dict, extra_link: dict
) -> None:
    meta = {
        "config": {"conditions": {"pH": 7}},
        "graph": {
            "nodes": [
                {"id": "NH3", "energy": 0.0},
                {"id": "*~nh3", "energy": 0.2},
                extra_node,
            ],
            "links": [
                {"source": "NH3", "target": "*~nh3", "delta_e": 0.2},
                extra_link,
            ],
        },
    }
    original = deepcopy(meta)
    box = environment_box(meta, None)
    assert box["profile_available"] is True
    assert box["profile_note"] is None
    assert set(box["profile_shifts"]) == {"NH3", "*~nh3"}
    assert abs(box["profile_shifts"]["*~nh3"]) > 0.1
    assert environment_box(meta, Environment.from_dict(box["record"])) == box
    assert meta == original


def test_malformed_optional_blocks_and_modes_do_not_break_sparse_reader() -> None:
    meta: dict[str, Any]
    for meta in (
        {"graph": []},
        {"results": []},
        {"results": {"thermo": []}},
        {"graph": {"nodes": [None]}},
    ):
        box = environment_box(meta, None)
        assert box["profile_available"] is False
        json.dumps(box, allow_nan=False)
    meta = {"results": {"thermo": {"state_modes": {"*": [{"frequencies": [100]}]}}}}
    box = environment_box(meta, _point(400))
    assert "Stored modes available" in box["controls"]["T"]["text"]
    assert box["controls"]["T"]["state"] == "not-computed"
