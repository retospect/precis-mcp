"""Read-only environment controls, including their standalone browser helpers."""

from __future__ import annotations

import json
import re
import subprocess
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from tests._node import needs_node

from .test_pathway_detail import _GRAPH3, _GRAPH3_NH, _seed_pathway


@pytest.mark.parametrize("graph", [None, _GRAPH3, _GRAPH3_NH])
def test_environment_box_survives_sparse_legacy_pathway(client, runtime, graph) -> None:
    _seed_pathway(
        runtime.store, meta={} if graph is None else {"graph": graph}, body_text=None
    )
    response = client.get("/refs/pathway/171696")
    assert response.status_code == 200
    html = response.text
    assert 'id="pw-environment-box"' in html
    assert ('id="pw-u-slider"' in html) is (graph is _GRAPH3_NH)
    for axis in ("T", "pH", "p_total", "ion_conc_M"):
        assert f'data-env-axis="{axis}"' in html
    for key, label in (
        ("kinetic", "Kinetic map"),
        ("rungs", "Rung lines"),
        ("sensitivity", "Sensitivity"),
        ("pareto", "Pareto"),
    ):
        panel = re.search(
            rf'<div[^>]*id="pw-env-panel-{key}"[^>]*>(.*?)</div>', html, re.S
        )
        assert panel is not None
        assert label in panel[1] and "not built yet" in panel[1]
        assert " hidden" in panel[0].split(">", 1)[0]
    assert "No candidate structure; map not computed." in html
    assert "Stored modes required" in html
    assert not any(args.get("kind") == "pathway" for _, args in runtime.calls)


def test_optimal_environment_copy_reopens_legacy_kinetics_panel(
    client, runtime
) -> None:
    from precis_pathway.environment import Environment
    from precis_web.pathway_environment_box import environment_box

    meta = {
        "config": {"conditions": {"potential_U": "optimal", "temperature": 300}},
        "results": {
            "U_opt": -0.65,
            "kinetics": {"tof": 3.2e-4, "product": "NH3", "coverages": {"*": 1}},
        },
        "graph": _GRAPH3_NH,
    }
    original = deepcopy(meta)
    _seed_pathway(runtime.store, meta=meta, body_text=None)
    box = environment_box(meta, None)
    assert box["lookup"]["status"] == "exact"
    assert box["lookup"]["source"] == "kinetics"
    assert box["record"]["electrochemical"]["U_vs_RHE"] == -0.65

    copied = Environment.from_dict(box["record"])
    before_calls = list(runtime.calls)
    opened = client.get("/refs/pathway/171696")
    reopened = client.get("/refs/pathway/171696?" + copied.to_url())
    for response in (opened, reopened):
        assert response.status_code == 200
        panel = re.search(
            r'<script type="application/json" id="kinetics-data">(.*?)</script>',
            response.text,
            re.S,
        )
        assert panel is not None
        assert json.loads(panel[1])["ml"]["tof"] == pytest.approx(3.2e-4)
    assert runtime.calls == before_calls
    assert meta == original


def test_optimal_link_with_malformed_legacy_block_keeps_page(client, runtime) -> None:
    from precis_pathway.environment import Environment

    meta = {
        "config": {
            "conditions": {"potential_U": "optimal"},
            "electrochemistry": ["legacy"],
        },
        "results": {"U_opt": -0.65, "kinetics": {"tof": 1}},
        "graph": _GRAPH3_NH,
    }
    _seed_pathway(runtime.store, meta=meta, body_text=None)
    point = Environment.from_dict({"T": 300, "electrochemical": {"U_vs_RHE": -0.65}})
    response = client.get("/refs/pathway/171696?" + point.to_url())
    assert response.status_code == 200
    assert 'id="kinetics-data"' not in response.text


@pytest.mark.parametrize(
    "query", ["", "?env=broken", '?env={"T":-1}', '?env={"electrochemical":{"pH":99}}']
)
def test_environment_endpoint_rejects_missing_or_malformed_record(
    client, runtime, query
) -> None:
    _seed_pathway(runtime.store, meta={}, body_text=None)
    before = list(runtime.calls)
    response = client.get("/refs/pathway/171696/environment" + query)
    assert response.status_code == 400
    assert response.json()["error"]
    assert runtime.calls == before


def test_environment_endpoint_missing_pathway(client, runtime) -> None:
    before = list(runtime.calls)
    response = client.get(
        "/refs/pathway/999999/environment", params={"env": '{"T":300}'}
    )
    assert response.status_code == 404
    assert response.json() == {"error": "pathway not found"}
    assert runtime.calls == before


def test_environment_endpoint_uses_shared_product_ph_terms(client, runtime) -> None:
    from precis_pathway.environment import Environment
    from precis_pathway.ph_terms import protonate_graph

    graph: dict[str, Any] = {
        "nodes": [{"id": "NH3", "energy": 0.0}, {"id": "*", "energy": 0.2}],
        "links": [
            {"source": "NH3", "target": "*", "kind": "desorption", "product": "NH3"}
        ],
    }
    results: dict[str, Any] = {}
    environment = Environment.from_dict({"T": 298.15, "electrochemical": {"pH": 2}})
    corrected = protonate_graph(graph, environment, results)
    expected = {
        node["id"]: node["energy"] - graph["nodes"][i]["energy"]
        for i, node in enumerate(corrected["nodes"])
    }
    assert any(abs(shift) > 0.01 for shift in expected.values())
    _seed_pathway(
        runtime.store, meta={"graph": graph, "results": results}, body_text=None
    )
    before = list(runtime.calls)
    response = client.get(
        "/refs/pathway/171696/environment",
        params={"env": json.dumps(environment.to_dict())},
    )
    assert response.status_code == 200
    assert response.json()["profile_shifts"] == pytest.approx(expected)
    assert runtime.calls == before


def _probe(tmp_path: Path, body: str) -> Any:
    source = Path("src/precis_web/static/pathway-environment.js").resolve()
    probe = tmp_path / "environment-probe.js"
    probe.write_text(
        f"require({json.dumps(str(source))});\nconst E = globalThis.PWEnvironment;\n"
        + body,
        encoding="utf-8",
    )
    result = subprocess.run(
        ["node", str(probe)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(result.stdout)


@needs_node
def test_environment_candidate_navigation_keeps_visible_potential() -> None:
    script = Path(__file__).with_name("fixtures") / "pathway-environment-navigation.cjs"
    subprocess.run(
        ["node", str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=60,
    )


def _edit_probe(case: str, record: dict[str, Any] | None = None) -> str:
    script = Path(__file__).with_name("fixtures") / "pathway-environment-edits.cjs"
    return subprocess.run(
        [
            "node",
            str(script),
            case,
            *([json.dumps(record)] if record is not None else []),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=60,
    ).stdout.strip()


@needs_node
@pytest.mark.parametrize("optimal", [False, True])
def test_fallback_copy_reopens_same_stored_kinetics(client, runtime, optimal) -> None:
    meta: dict[str, Any] = {
        "config": {"conditions": {"temperature": 300}},
        "results": {
            "kinetics": {"tof": 3.2e-4, "product": "NH3", "coverages": {"*": 1}},
        },
        "graph": _GRAPH3_NH,
    }
    if optimal:
        meta["results"]["U_opt"] = -0.65
    _seed_pathway(runtime.store, meta=meta, body_text=None)
    query = _edit_probe("copy-optimal" if optimal else "copy")
    from urllib.parse import parse_qsl

    from precis_web.pathway_environment import linked_environment

    environment = linked_environment(dict(parse_qsl(query)))
    assert environment is not None
    assert environment.to_dict() == {"T": 300}
    before = list(runtime.calls)
    for url in ("/refs/pathway/171696", "/refs/pathway/171696?" + query):
        response = client.get(url)
        assert response.status_code == 200
        panel = re.search(
            r'<script type="application/json" id="kinetics-data">(.*?)</script>',
            response.text,
            re.S,
        )
        assert panel is not None
        assert json.loads(panel[1])["ml"]["tof"] == pytest.approx(3.2e-4)
    assert runtime.calls == before


@needs_node
@pytest.mark.parametrize("pressure", [1, 1.5, "1", " 1.5 ", "1e-3", "1_000", "١", "𝟙"])
def test_total_pressure_accepts_python_numeric_gas_composition(
    tmp_path, pressure
) -> None:
    from precis_pathway.environment import Environment

    record = {"T": 300, "gases": {"inputs": {"NO": pressure}}}
    expected = Environment.from_dict({**record, "p_total": 2})
    result = _probe(
        tmp_path,
        f"console.log(JSON.stringify(E.coordinate({json.dumps(record)}, 'p_total', 2)));",
    )
    assert result == {**record, "p_total": 2}
    assert Environment.from_dict(result).basis == expected.basis


@needs_node
def test_environment_snap_without_u_keeps_map_diagram_and_link_in_agreement() -> None:
    _edit_probe("snap")


@needs_node
def test_environment_potential_typing_preserves_sign_and_intermediate_text() -> None:
    _edit_probe("potential")


@needs_node
def test_environment_gas_edits_survive_typing_dragging_and_refresh() -> None:
    _edit_probe("gas")


@needs_node
def test_coordinate_validation_and_partial_record_preservation(tmp_path: Path) -> None:
    out = _probe(
        tmp_path,
        """
const record = {T: 350, gases: {inputs: {NO: 2}}, electrochemical: {U_vs_SHE: -0.2}, provenance: {label: 'saved'}};
const before = JSON.stringify(record);
console.log(JSON.stringify({
  bad: [['T', ''], ['T', NaN], ['U', Infinity], ['T', 0], ['pH', -1], ['pH', 15], ['ion_conc_M', 0], ['unknown', 1]].map(([axis, value]) => E.coordinate(record, axis, value)),
  noComposition: E.coordinate({T: 350}, 'p_total', 3),
  changed: E.coordinate(record, 'T', 400),
  potential: E.coordinate(record, 'U', -0.5),
  unchanged: before === JSON.stringify(record)
}));
""",
    )
    assert out["bad"] == [None] * 8
    assert out["noComposition"] is None
    assert out["changed"] == {
        "T": 400,
        "gases": {"inputs": {"NO": 2}},
        "electrochemical": {"U_vs_SHE": -0.2},
        "provenance": {"label": "saved"},
    }
    assert out["potential"]["electrochemical"] == {"U_vs_RHE": -0.5}
    assert "pH" not in out["potential"]["electrochemical"]
    assert out["unchanged"] is True


@needs_node
def test_gas_edit_uses_absolute_resolved_composition(tmp_path: Path) -> None:
    out = _probe(
        tmp_path,
        """
const record = {T: 350, p_total: 10, gases: {inputs: {NO: 1}, inerts: {Ar: 1}}};
const resolved = {inputs: {NO: 5}, inerts: {Ar: 5}};
const before = JSON.stringify([record, resolved]);
console.log(JSON.stringify({next: E.gasPressure(record, resolved, 'inputs', 'NO', 2),
 missing: E.gasPressure(record, resolved, 'outputs', 'NH3', 1),
 zero: E.gasPressure(record, resolved, 'inputs', 'NO', 0),
 inert: E.gasPressure(record, resolved, 'inerts', 'Ar', 0),
 unchanged: before === JSON.stringify([record, resolved])}));
""",
    )
    assert out["next"] == {
        "T": 350,
        "gases": {"inputs": {"NO": 2}, "inerts": {"Ar": 5}},
    }
    assert out["missing"] is None and out["zero"] is None
    assert out["inert"]["gases"]["inerts"] == {"Ar": 0}
    assert "p_total" not in out["inert"]
    assert out["unchanged"] is True


@needs_node
def test_window_snap_chooses_connected_window_and_map_click_uses_ctm(
    tmp_path: Path,
) -> None:
    out = _probe(
        tmp_path,
        """
let inverted = 0;
const svg = {dataset: {x0: '10', y0: '20', pw: '100', ploth: '50', ulo: '-2', uhi: '0', phlo: '0', phhi: '14'},
 querySelectorAll: () => [[10, 10], [80, 30]].map(([x,width]) => ({getAttribute: key => key === 'x' ? x : width})),
 getScreenCTM: () => ({inverse: () => {inverted++; return {scale: 2};}}),
 createSVGPoint: () => ({matrixTransform(matrix) {return {x: this.x / matrix.scale, y: this.y / matrix.scale};}})};
console.log(JSON.stringify({centre: E.windowCentre(svg),
 point: E.pointFromEvent(svg, {clientX: 120, clientY: 90}),
 outside: E.pointFromEvent(svg, {clientX: 0, clientY: 0}), inverted,
 empty: E.windowCentre({...svg, querySelectorAll: () => []}),
 detached: E.pointFromEvent({...svg, getScreenCTM: () => null}, {})}));
""",
    )
    assert out["centre"] == pytest.approx(-0.3)
    assert out["point"] == pytest.approx([-1, 7])
    assert out["outside"] is None and out["empty"] is None and out["detached"] is None
    assert out["inverted"] == 2


@needs_node
def test_sparse_mount_preserves_record_without_fetching_missing_map(
    tmp_path: Path,
) -> None:
    out = _probe(
        tmp_path,
        """
const elements = {};
const element = id => elements[id] ||= {textContent: '', dataset: {}, addEventListener() {}};
const tabs = ['pourbaix', 'kinetic', 'rungs', 'sensitivity', 'pareto'].map(key => ({
 dataset: {envTab: key}, handlers: {}, setAttribute(key, value) {this[key] = value;},
 addEventListener(key, handler) {this.handlers[key] = handler;}
}));
const host = {dataset: {}, querySelector: selector => element(selector), addEventListener() {},
 querySelectorAll: selector => selector === '[data-env-tab]' ? tabs : []};
let requests = 0;
globalThis.fetch = () => {requests++; throw Error('unexpected request');};
const changes = [];
const controller = E.mount(host, {record: {T: 350}, controls: {}, lookup: {status: 'none'}},
 {u: -0.5, ph: 7, onChange: (...args) => changes.push(args)});
tabs[1].handlers.click();
const query = new URLSearchParams(); controller.write(query);
console.log(JSON.stringify({requests, record: controller.record(), changes,
 tab: host.dataset.tab, panelHidden: elements['#pw-env-panel-pourbaix'].hidden,
 kineticHidden: elements['#pw-env-panel-kinetic'].hidden,
 query: Object.fromEntries(query), availability: elements['#pw-env-availability'].textContent}));
""",
    )
    assert out["requests"] == 0 and out["changes"] == []
    assert out["record"] == {"T": 350}
    assert json.loads(out["query"]["env"]) == {"T": 350}
    assert out["query"]["envtab"] == "kinetic"
    assert out["tab"] == "kinetic"
    assert out["panelHidden"] is True and out["kineticHidden"] is False
    assert "not computed" in out["availability"]


@needs_node
def test_environment_reads_ignore_late_responses_and_keep_failed_selection(
    tmp_path: Path,
) -> None:
    out = _probe(
        tmp_path,
        """
(async () => {
const elements = {};
const element = id => elements[id] ||= {textContent: '', dataset: {}, addEventListener() {}};
const state = element('[data-env-state="T"]');
const row = element('[data-env-control="T"]');
const input = {dataset: {envAxis: 'T'}, type: 'number', value: ''};
const host = {dataset: {readUrl: '/environment'}, querySelector: element, addEventListener() {},
 querySelectorAll: selector => selector === '[data-env-axis]' ? [input]
  : selector === '[data-env-state], [data-gas-state]' ? [state]
  : selector === '[data-env-control], [data-gas-side]' ? [row] : []};
const timers = new Map(); let timerId = 0;
globalThis.setTimeout = callback => {timers.set(++timerId, callback); return timerId;};
globalThis.clearTimeout = id => timers.delete(id);
const fire = () => {const callbacks = [...timers.values()]; timers.clear(); callbacks.forEach(f => f());};
const reads = [];
globalThis.fetch = url => new Promise(resolve => reads.push({url, resolve}));
const changes = [];
const initial = {record: {T: 350, electrochemical: {U_vs_SHE: -0.3, pH: 7}},
 controls: {T: {state: 'stored', text: 'initial'}}, lookup: {status: 'none'}};
const controller = E.mount(host, initial, {u: 0, ph: 7, onChange: (record, data) => changes.push({record, data})});
const settle = async () => {for (let i = 0; i < 8; i++) await Promise.resolve();};
const body = (T, text) => ({record: {T, electrochemical: {U_vs_RHE: 0.12, pH: 7}},
 controls: {T: {state: 'stored', text}}, lookup: {status: 'exact'}, profile_shifts: {'*': -0.2}});
controller.setCoordinate('T', 400); fire();
const pending = {state: state.textContent, data: changes.at(-1).data};
controller.setCoordinate('T', 450); fire();
reads[1].resolve({ok: true, json: async () => body(450, 'latest')}); await settle();
const acknowledged = {record: controller.record(), state: state.textContent, count: changes.length};
reads[0].resolve({ok: true, json: async () => body(400, 'obsolete')}); await settle();
const late = {record: controller.record(), state: state.textContent, count: changes.length};
controller.setCoordinate('T', 500); fire();
reads[2].resolve({ok: false, json: async () => ({error: 'stored lookup failed'})}); await settle();
console.log(JSON.stringify({pending, acknowledged, late, final: controller.record(),
 error: element('#pw-env-error').textContent, state: state.textContent,
 finalChange: changes.at(-1), reads: reads.map(r => JSON.parse(new URL(r.url, 'https://example.test').searchParams.get('env')))}));
})().catch(error => {console.error(error); process.exitCode = 1;});
""",
    )
    assert "not computed" in out["pending"]["state"]
    assert out["pending"]["data"] is None
    assert out["acknowledged"]["record"] == {
        "T": 450,
        "electrochemical": {"U_vs_RHE": 0.12, "pH": 7},
    }
    assert "latest" in out["acknowledged"]["state"]
    assert out["late"] == out["acknowledged"]
    assert out["final"] == {"T": 500, "electrochemical": {"U_vs_RHE": 0.12, "pH": 7}}
    assert out["error"] == "stored lookup failed"
    assert "not computed" in out["state"]
    assert out["finalChange"] == {"record": out["final"], "data": None}
    assert [record["T"] for record in out["reads"]] == [400, 450, 500]
    assert out["reads"][2]["electrochemical"] == {"U_vs_RHE": 0.12, "pH": 7}
