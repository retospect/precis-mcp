"""``/pourbaix/{handle}`` — the resting-state surface-Pourbaix page.

Real-store integration (the route's SQL is real); the sweeps are synthetic
payloads through :func:`precis_pathway.surface_pourbaix.sweep`, the same
shape ``coverage_job._dispatch`` stamps as ``meta.che_sweep``.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from typing import Any

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from precis.handlers.structure import StructureHandler
from precis.store.types import Tag
from precis_pathway import surface_pourbaix as sp
from precis_web.app import create_app
from precis_web.config import WebConfig
from precis_web.pourbaix_svg import map_svg
from tests._node import needs_node
from tests._timing import budget

AREA = 10.0


def _payload(model: str, gammas: dict[str, list[float]]) -> dict[str, Any]:
    ads = {}
    for frag, gs in gammas.items():
        ads[frag] = {
            "mu": -3.0,
            "site": "fcc",
            "c_ads": 0.0,
            "points": [
                {
                    "n": i + 1,
                    "theta": (i + 1) / 4,
                    "energy": -100.0 + g * AREA,
                    "gamma": g,
                    "converged": True,
                    "detached": False,
                }
                for i, g in enumerate(gs)
            ],
            "best": {"theta": 0.25, "n": 1, "gamma": min(gs)},
        }
    return {
        "model": model,
        "facets": [
            {
                "facet": "111",
                "miller": [1, 1, 1],
                "area": AREA,
                "n_top": 4,
                "n_slab": 36,
                "e_slab": -100.0,
                "e_bulk_per_atom": -3.0,
                "gamma_clean": 0.1,
                "adsorbates": ads,
                "winner": {"adsorbate": None, "theta": 0.0, "gamma": 0.0},
            }
        ],
        "warnings": [],
    }


def _sweep() -> dict[str, Any]:
    return sp.sweep(
        {"m": _payload("m", {"H": [-0.02]})},
        u_window=(-0.5, 0.5),
        grid=21,
        sigma_e_ev=0.05,
    )


@pytest.fixture
def pb_client(runtime_with_store, tmp_path) -> TestClient:
    return TestClient(
        create_app(
            runtime=runtime_with_store, web_config=WebConfig(corpus_dir=tmp_path)
        )
    )


def _seed_structure(
    runtime_with_store,
    slug: str = "pd_map",
    *,
    with_scan: bool = True,
    sweep: dict[str, Any] | None = None,
) -> int:
    hub = runtime_with_store.hub
    store = runtime_with_store.store
    StructureHandler(hub=hub).put(
        id=slug,
        text=json.dumps(
            {
                "cell": {
                    "a": 10.0,
                    "b": 10.0,
                    "c": 10.0,
                    "pbc": [True, True, False],
                },
                "ops": [{"op": "add_atom", "element": "Pd", "frac": [0.0, 0.0, 0.0]}],
            }
        ),
    )
    st = store.get_ref(kind="structure", id=slug)
    if with_scan:
        job = store.insert_ref(
            kind="job",
            slug=None,
            title="scan m",
            parent_id=st.id,
            meta={
                "job_type": "surface_coverage_scan",
                "anchor_key": hashlib.sha256(slug.encode("utf-8")).hexdigest(),
                "model": "m",
                "engine_version": "0.24.0",
                "corrections": None,
                "che_sweep": _sweep() if sweep is None else sweep,
            },
        )
        store.add_tag(
            job.id,
            Tag.closed("STATUS", "succeeded"),
            set_by="agent",
            replace_prefix=True,
        )
    return st.id


def test_pourbaix_unknown_handle_404(pb_client: TestClient) -> None:
    r = pb_client.get("/pourbaix/nope")
    assert r.status_code == 404
    # gr488208: the timing stamp rides even the error path.
    assert r.headers.get("server-timing", "").startswith("app;dur=")


def test_pourbaix_structure_page_shows_map_provenance_and_incomplete(
    pb_client: TestClient, runtime_with_store
) -> None:
    sid = _seed_structure(runtime_with_store)
    r = pb_client.get(f"/pourbaix/st{sid}")
    assert r.status_code == 200
    text = r.text
    assert "<svg" in text and "U (V vs RHE)" in text
    # provenance footer: anchor key, model, engine, corrections, scan job
    assert "anchor_key" in text and "0.24.0" in text
    assert "scan jobs:" in text
    # one model → the model-form band is absent and the page says incomplete
    assert "incomplete:" in text and "model-form" in text
    assert "uncorrected anchors" in text


def test_pourbaix_structure_page_names_the_dropped_anchors(
    pb_client: TestClient, runtime_with_store
) -> None:
    """gr491459: a sweep that skipped detached configurations says so on
    the page beside the anchor count; a sweep that dropped nothing shows
    no dropped line."""
    sid = _seed_structure(runtime_with_store)
    r = pb_client.get(f"/pourbaix/st{sid}")
    assert "1 anchor(s)" in r.text and "pbx-dropped" not in r.text
    sweep = _sweep()
    sweep["skipped_detached"] = [
        {"model": "m", "adsorbate": "NOH", "n": 9},
        {"model": "m", "adsorbate": "NH2", "n": 9},
    ]
    sid = _seed_structure(runtime_with_store, "pd_detached", sweep=sweep)
    text = pb_client.get(f"/pourbaix/st{sid}").text
    assert "pbx-dropped" in text
    assert "2 detached configuration(s) dropped" in text
    assert "NOH*(9) on m" in text and "NH2*(9) on m" in text


def test_pourbaix_structure_page_no_anchors(
    pb_client: TestClient, runtime_with_store
) -> None:
    _seed_structure(runtime_with_store, with_scan=False)
    st = runtime_with_store.store.get_ref(kind="structure", id="pd_map")
    r = pb_client.get(f"/pourbaix/st{st.id}")
    assert r.status_code == 200
    assert "no anchors" in r.text


# ── slice 3: the staircase panel on the shared slider bank ───────────────


def _pathway_results() -> dict[str, Any]:
    """A 0.25.0-shape results.json (the ``che_affine`` export + HER)."""
    return {
        "substrate": "NO",
        "target": "NH3",
        "network_digest": "d" * 16,
        "corrections": {"gas": "catsel19"},
        "nodes": {"*": {"mean": 0.0, "std": 0.0}},
        "U_L": -0.15,
        "che_affine": {
            "scale": "RHE",
            "T": 298.15,
            "pH": 0.0,
            "per_route": [
                {
                    "route": "* -> NO -> N+OH -> *~nh3",
                    "steps": [
                        {"edge": "no_ads", "delta_g0": -0.4, "n_e": 0},
                        {"edge": "no_reduce", "delta_g0": 0.3, "n_e": 2},
                        {"edge": "nh3_desorb", "delta_g0": 0.3, "n_e": 0},
                    ],
                    "U_L": -0.15,
                    "U_opt": -0.1,
                    "span_at_UL": 0.7,
                }
            ],
        },
        "her": {
            "U_L_her": -0.2,
            "product": "H2",
            "leaf": "*~h2",
            "dG_H_star": -0.1,
            "edges": [
                {
                    "step": "Volmer",
                    "edge": "*->H",
                    "reactant": "*",
                    "product": "H",
                    "delta_g0": -0.1,
                    "n_e": 1,
                }
            ],
        },
    }


def _pathway(store: Any, slug: str, results: dict[str, Any] | None) -> Any:
    return store.insert_ref(
        kind="pathway",
        slug=slug,
        title="NO → NH3 on Pd",
        meta={
            "status": "ready",
            "autocatpath_version": "0.25.0",
            "results": results or {},
        },
    )


def test_pourbaix_page_shows_map_and_staircase_on_one_bank(
    pb_client: TestClient, runtime_with_store
) -> None:
    store = runtime_with_store.store
    sid = _seed_structure(runtime_with_store)
    pw = _pathway(store, "pw_linked", _pathway_results())
    store.add_link(
        src_ref_id=sid, dst_ref_id=pw.id, relation="related-to", set_by="system"
    )
    r = pb_client.get(f"/pourbaix/st{sid}")
    assert r.status_code == 200
    text = r.text
    # the shared slider bank
    assert 'id="pbx-u"' in text and 'id="pbx-ph"' in text
    # the map carries the U marker + the U_L/U_opt/U_L_her verticals
    assert "pbx-u-marker" in text
    assert "U_L1" in text and "U_opt1" in text and "U_L_her" in text
    # the staircase panel: rungs with affine terms, the pathway link
    assert "pbx-staircase" in text and "no_reduce" in text
    assert 'href="/refs/pathway/' in text
    assert "HER competitor" in text


# ── slice 4: the point picker, rung states, mask overlays (gr489471) ────


def _linked(runtime_with_store) -> tuple[int, Any]:
    store = runtime_with_store.store
    sid = _seed_structure(runtime_with_store)
    pw = _pathway(store, "pw_pick", _pathway_results())
    store.add_link(
        src_ref_id=sid, dst_ref_id=pw.id, relation="related-to", set_by="system"
    )
    return sid, pw


def test_states_json_is_point_states(pb_client: TestClient, runtime_with_store) -> None:
    from precis_pathway import pourbaix_map
    from precis_pathway import staircase_states as ss
    from precis_pathway.staircase_routes import routes_for_pathway

    store = runtime_with_store.store
    sid, pw = _linked(runtime_with_store)
    r = pb_client.get(f"/pourbaix/st{sid}/states?U=0&pH=7&pathway=pw_pick")
    assert r.status_code == 200
    body = r.json()
    st = store.get_ref(kind="structure", id=sid)
    pw = store.get_ref(kind="pathway", id="pw_pick")
    want = ss.point_states(
        routes_for_pathway(store, pw),
        pourbaix_map.maps_for_structure(store, st)[0],
        u_rhe=0.0,
        ph=7.0,
        coads=ss.pathway_coads(store, pw.meta or {}, st.meta or {}),
    ).as_dict()
    got = {k: v for k, v in body.items() if k not in ("pathway", "pathway_notice")}
    assert got == json.loads(json.dumps(want))
    # H* rests at 0 V on this map while the pathway ran on clean Pd: every
    # rung is off-map (it outranks no_reduce being uphill there too)
    assert str(body["termination"]).startswith("H*")
    assert {rs["state"] for rs in body["routes"][0]["rungs"]} == {"off_map"}
    assert body["window"] == "outside"


def test_first_paint_matches_the_states_json(
    pb_client: TestClient, runtime_with_store
) -> None:
    sid, _pw = _linked(runtime_with_store)
    page = pb_client.get(f"/pourbaix/st{sid}?u=0&ph=7").text
    body = pb_client.get(f"/pourbaix/st{sid}/states?U=0&pH=7").json()
    for rs in body["routes"][0]["rungs"]:
        for name in rs["split_children"]:
            row = re.search(rf'<tr class="pbx-rung"[^>]*data-name="{name}"[^>]*>', page)
            assert row is not None
            assert f'data-state="{rs["state"]}"' in row.group(0)
    assert f"window {body['window']}" in page
    assert f"/pourbaix/st{sid}/states?pathway=" in page


def test_states_rejects_bad_input(pb_client: TestClient, runtime_with_store) -> None:
    sid, _pw = _linked(runtime_with_store)
    assert pb_client.get(f"/pourbaix/st{sid}/states?U=nope").status_code == 400
    assert pb_client.get("/pourbaix/nope/states").status_code == 404
    bare = _seed_structure(runtime_with_store, "pd_bare", with_scan=False)
    assert pb_client.get(f"/pourbaix/st{bare}/states").status_code == 404


def _svg_point(svg: ET.Element) -> ET.Element:
    point = svg.find("{*}g[@class='pbx-pt']/{*}circle")
    assert point is not None, "the embed marks both U and pH"
    return point


def test_map_endpoint_dimensions_legend_and_same_origin_headers(
    pb_client: TestClient, runtime_with_store
) -> None:
    sid = _seed_structure(runtime_with_store)
    url = f"/pourbaix/st{sid}/map"
    for params, width, height, legend in (
        ({}, 760, 460, True),
        ({"w": "360", "h": "240", "legend": "0"}, 360, 240, False),
        ({"w": "-1", "h": "0", "legend": "1"}, 240, 180, True),
        ({"w": "99999", "h": "99999"}, 1600, 1200, True),
    ):
        response = pb_client.get(url, params=params)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("image/svg+xml")
        assert response.headers["cross-origin-resource-policy"] == "same-origin"
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-frame-options"] == "SAMEORIGIN"
        assert "frame-ancestors 'self'" in response.headers["content-security-policy"]
        assert "access-control-allow-origin" not in response.headers
        assert "x-pourbaix-pathway" not in response.headers
        svg = ET.fromstring(response.text)
        assert svg.tag == "{http://www.w3.org/2000/svg}svg"
        assert svg.attrib["width"] == str(width)
        assert svg.attrib["height"] == str(height)
        assert svg.attrib["viewBox"] == f"0 0 {width} {height}"
        assert ("propagated band" in response.text) is legend
        assert ("model-form band" in response.text) is legend
        assert "U (V vs RHE)" in response.text


def test_map_endpoint_point_and_coordinate_attributes(
    pb_client: TestClient, runtime_with_store
) -> None:
    sid = _seed_structure(runtime_with_store)
    response = pb_client.get(
        f"/pourbaix/st{sid}/map", params={"w": 400, "h": 300, "u": -0.25, "ph": 3.5}
    )
    assert response.status_code == 200
    svg = ET.fromstring(response.text)
    attrs = {
        name: float(svg.attrib[f"data-{name}"])
        for name in ("ulo", "uhi", "x0", "pw", "phlo", "phhi", "y0", "ploth")
    }
    assert attrs["ulo"] == pytest.approx(-0.5)
    assert attrs["uhi"] == pytest.approx(0.5)
    assert attrs["phlo"] == pytest.approx(0.0)
    assert attrs["phhi"] == pytest.approx(14.0)
    assert attrs["pw"] > 0 and attrs["ploth"] > 0
    point = _svg_point(svg)
    assert float(point.attrib["cx"]) == pytest.approx(attrs["x0"] + attrs["pw"] / 4)
    assert float(point.attrib["cy"]) == pytest.approx(
        attrs["y0"] + attrs["ploth"] * 3 / 4
    )


def test_map_endpoint_defaults_match_page_and_marker_is_clipped(
    pb_client: TestClient, runtime_with_store
) -> None:
    sid, _pw = _linked(runtime_with_store)
    page = pb_client.get(f"/pourbaix/st{sid}").text
    defaults = {
        "u": float(_attr(_input_tag(page, "pbx-u"), "value")),
        "ph": float(_attr(_input_tag(page, "pbx-ph"), "value")),
    }
    url = f"/pourbaix/st{sid}/map"
    implicit = ET.fromstring(pb_client.get(url).text)
    explicit = ET.fromstring(pb_client.get(url, params=defaults).text)
    assert _svg_point(implicit).attrib == _svg_point(explicit).attrib
    for u, ph, right, top in ((99, 99, True, True), (-99, -99, False, False)):
        response = pb_client.get(url, params={"u": u, "ph": ph})
        assert response.status_code == 200
        svg = ET.fromstring(response.text)
        point = _svg_point(svg)
        x = float(svg.attrib["data-x0"])
        y = float(svg.attrib["data-y0"])
        if right:
            x += float(svg.attrib["data-pw"])
        if not top:
            y += float(svg.attrib["data-ploth"])
        assert float(point.attrib["cx"]) == pytest.approx(x)
        assert float(point.attrib["cy"]) == pytest.approx(y)
        label = svg.find('.//{*}g[@class="pbx-pt"]/{*}text')
        assert label is not None
        assert label.attrib["text-anchor"] == ("end" if right else "start")
        assert float(label.attrib["x"]) == pytest.approx(x - 8 if right else x + 8)


def test_map_endpoint_has_unique_pattern_ids_and_resolved_references(
    pb_client: TestClient, runtime_with_store
) -> None:
    sid = _seed_structure(runtime_with_store)
    pattern_sets = []
    for _ in range(2):
        response = pb_client.get(f"/pourbaix/st{sid}/map")
        assert response.status_code == 200
        svg = ET.fromstring(response.text)
        ids = {p.attrib["id"] for p in svg.findall(".//{*}pattern")}
        assert len(ids) == 2
        assert all(name not in ids for name in ("mfHatch", "bulkHatch"))
        references = set(re.findall(r"url\(#([^)]*)\)", response.text))
        assert references and references <= ids
        pattern_sets.append(ids)
    assert pattern_sets[0].isdisjoint(pattern_sets[1])


def test_map_endpoint_missing_nonstructure_and_no_map_are_json_404(
    pb_client: TestClient, runtime_with_store
) -> None:
    qid = _mk_quest(runtime_with_store)
    bare = _seed_structure(runtime_with_store, with_scan=False)
    no_window = _seed_structure(runtime_with_store, "pd_no_window", sweep={})
    for handle in ("nope", f"qu{qid}", f"st{bare}", f"st{no_window}"):
        response = pb_client.get(f"/pourbaix/{handle}/map")
        assert response.status_code == 404
        assert response.headers["content-type"].startswith("application/json")
        assert response.json()["error"]


def test_map_endpoint_refuses_invalid_query_values(
    pb_client: TestClient, runtime_with_store
) -> None:
    sid = _seed_structure(runtime_with_store)
    for name, values in (
        ("w", ("", "nope", "300.5", "3e2", "nan", "inf")),
        ("h", ("", "nope", "300.5", "3e2", "nan", "inf")),
        ("legend", ("", "true", "2", "-1")),
        ("u", ("", "nope", "nan", "inf", "-inf", "1e999", "<script>alert(1)</script>")),
        ("ph", ("", "nope", "nan", "inf", "-inf", "1e999", '" onload="alert(1)')),
    ):
        for value in values:
            response = pb_client.get(f"/pourbaix/st{sid}/map", params={name: value})
            assert response.status_code == 400, (name, value, response.text)
            assert response.headers["content-type"].startswith("application/json")
            assert response.json()["error"]


def test_map_endpoint_explicit_pathway_selects_older_overlays(
    pb_client: TestClient, runtime_with_store
) -> None:
    store = runtime_with_store.store
    sid = _seed_structure(runtime_with_store)
    older_results = _pathway_results()
    # 0.3 eV equals the chemical tolerance and still yields a hysteretic
    # band. Exceed it so this route has neither reset nor hysteretic spans.
    older_results["che_affine"]["per_route"][0]["steps"][-1]["delta_g0"] = 0.4
    older = _pathway(store, "map_older", older_results)
    newer = _pathway(store, "map_newer", _reset_results())
    for pw in (older, newer):
        store.add_link(src_ref_id=sid, dst_ref_id=pw.id, relation="related-to")
    url = f"/pourbaix/st{sid}/map"
    default = pb_client.get(url)
    assert default.status_code == 200
    assert default.headers["x-pourbaix-pathway"] == f"pw{newer.id}"
    assert 'data-rung="e2"' in default.text
    assert 'data-rung="no_reduce"' not in default.text
    assert 'class="pbx-reset"' in default.text
    selected = pb_client.get(url, params={"pathway": f"pw{older.id}"})
    assert selected.status_code == 200
    assert selected.headers["x-pourbaix-pathway"] == f"pw{older.id}"
    assert "x-pourbaix-pathway-fallback" not in selected.headers
    assert 'data-rung="no_reduce"' in selected.text
    assert 'data-rung="e2"' not in selected.text
    assert "U_L1" in selected.text and "U_opt1" in selected.text
    # The older route's potential-independent uphill desorption prevents
    # any viable reset interval, unlike the newer e1/e2 route.
    assert 'class="pbx-reset"' not in selected.text
    assert 'class="pbx-window"' in selected.text
    assert 'class="pbx-mask-her"' in selected.text


def test_map_endpoint_explicit_pathway_without_ready_fallback_is_json_404(
    pb_client: TestClient, runtime_with_store
) -> None:
    sid = _seed_structure(runtime_with_store)
    unrelated = _pathway(runtime_with_store.store, "map_unrelated", _reset_results())
    url = f"/pourbaix/st{sid}/map"
    default = pb_client.get(url)
    assert default.status_code == 200
    assert default.headers["content-type"].startswith("image/svg+xml")
    assert "x-pourbaix-pathway" not in default.headers
    params = {"pathway": f"pw{unrelated.id}"}
    response = pb_client.get(url, params=params)
    states = pb_client.get(f"/pourbaix/st{sid}/states", params=params)
    assert response.status_code == states.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"]


def test_map_endpoint_unlinked_pathway_is_json_404_naming_linked_pathway(
    pb_client: TestClient, runtime_with_store
) -> None:
    sid, linked = _linked(runtime_with_store)
    unrelated = _pathway(runtime_with_store.store, "map_unrelated", _reset_results())
    payload = '"><script>alert("map")</script>'
    for selection in (f"pw{unrelated.id}", payload):
        params = {"pathway": selection}
        states = pb_client.get(f"/pourbaix/st{sid}/states", params=params)
        response = pb_client.get(f"/pourbaix/st{sid}/map", params=params)
        assert states.status_code == 200
        assert states.json()["pathway_notice"]
        assert response.status_code == 404
        assert response.headers["content-type"].startswith("application/json")
        assert selection in response.json()["error"]
        assert f"pw{linked.id}" in response.json()["error"]
        assert "x-pourbaix-pathway" not in response.headers
        assert "x-pourbaix-pathway-fallback" not in response.headers
    for chosen in (None, "", "   "):
        params = {} if chosen is None else {"pathway": chosen}
        response = pb_client.get(f"/pourbaix/st{sid}/map", params=params)
        assert response.status_code == 200
        assert response.headers["x-pourbaix-pathway"] == f"pw{linked.id}"
        assert "x-pourbaix-pathway-fallback" not in response.headers


def test_map_embed_options_leave_the_default_page_svg_unchanged(
    pb_client: TestClient, runtime_with_store
) -> None:
    from precis_pathway import pourbaix_map

    sid = _seed_structure(runtime_with_store)
    ref = runtime_with_store.store.get_ref(kind="structure", id=sid)
    first_map = pourbaix_map.maps_for_structure(runtime_with_store.store, ref)[0]
    legacy = map_svg(first_map, u_marker=0.0)
    assert legacy == map_svg(
        first_map, u_marker=0.0, legend=True, ph_marker=None, id_prefix=""
    )
    assert legacy == map_svg(first_map, u_marker=0.0)
    assert 'width="760" height="460"' in legacy
    assert "propagated band" in legacy and "model-form band" in legacy
    assert 'id="mfHatch"' in legacy and 'id="bulkHatch"' in legacy
    assert 'class="pbx-pt"' not in legacy
    for _ in range(2):
        page = pb_client.get(f"/pourbaix/st{sid}")
        assert page.status_code == 200
        assert legacy in page.text


def test_map_carries_mask_overlays_and_toggles(
    pb_client: TestClient, runtime_with_store
) -> None:
    sid, _pw = _linked(runtime_with_store)
    text = pb_client.get(f"/pourbaix/st{sid}").text
    assert 'class="pbx-mask" data-rung="no_reduce"' in text
    assert 'class="pbx-window"' in text and 'class="pbx-mask-her"' in text
    assert 'class="pbx-tog-rung" data-rung="no_reduce"' in text


def test_pourbaix_page_staircase_only_when_no_anchors(
    pb_client: TestClient, runtime_with_store
) -> None:
    store = runtime_with_store.store
    _seed_structure(runtime_with_store, with_scan=False)
    st = store.get_ref(kind="structure", id="pd_map")
    pw = _pathway(store, "pw_only", _pathway_results())
    store.add_link(
        src_ref_id=st.id, dst_ref_id=pw.id, relation="related-to", set_by="system"
    )
    r = pb_client.get(f"/pourbaix/st{st.id}")
    assert r.status_code == 200
    assert "no anchors" in r.text
    assert "pbx-staircase" in r.text and "no_reduce" in r.text
    assert "unverified" in r.text  # no resting map — starting surface unverified


def test_pourbaix_page_map_only_when_no_pathway(
    pb_client: TestClient, runtime_with_store
) -> None:
    sid = _seed_structure(runtime_with_store)
    r = pb_client.get(f"/pourbaix/st{sid}")
    assert r.status_code == 200
    assert "<svg" in r.text and "pbx-staircase" not in r.text


def _mk_quest(runtime_with_store, text: str = "map quest") -> int:
    from precis.handlers.quest import QuestHandler

    created = QuestHandler(hub=runtime_with_store.hub).put(text=text)
    match = re.search(r"qu(\d+)", created.body)
    assert match is not None
    return int(match.group(1))


def _converged(store: Any, sid: int, *, energy: float) -> None:
    """A converged relax — the measure the default (energy-min) frontier
    ranks the candidate on."""
    store.structure_record_run(
        sid,
        fidelity="ml",
        on_version=1,
        converged=True,
        n_steps=1,
        max_disp=0.0,
        energy=energy,
    )


def test_pourbaix_quest_page_maps_candidates(
    pb_client: TestClient, runtime_with_store
) -> None:
    store = runtime_with_store.store
    sid = _seed_structure(runtime_with_store)
    qid = _mk_quest(runtime_with_store)
    store.add_link(src_ref_id=sid, dst_ref_id=qid, relation="serves")
    r = pb_client.get(f"/pourbaix/qu{qid}")
    assert r.status_code == 200
    assert f"st{sid}" in r.text and "<svg" in r.text
    # one surface → drawn directly; the picker still lists it, selected
    assert r.text.count('class="pbx-entry') == 1
    assert f'<option value="st{sid}" selected>' in r.text


def _quest_with_two_surfaces(runtime_with_store) -> tuple[int, int, int]:
    """``(qid, sid_a, sid_b)`` — two anchored candidates linked in order
    a-then-b, with b the best-ranked (lower converged energy), so the
    default pick proves ranking beats link order."""
    store = runtime_with_store.store
    sid_a = _seed_structure(runtime_with_store, "pd_a")
    sid_b = _seed_structure(runtime_with_store, "pd_b")
    _converged(store, sid_a, energy=-1.0)
    _converged(store, sid_b, energy=-9.0)
    qid = _mk_quest(runtime_with_store)
    store.add_link(src_ref_id=sid_a, dst_ref_id=qid, relation="serves")
    store.add_link(src_ref_id=sid_b, dst_ref_id=qid, relation="serves")
    return qid, sid_a, sid_b


def test_pourbaix_quest_page_draws_one_surface_best_ranked(
    pb_client: TestClient, runtime_with_store
) -> None:
    qid, sid_a, sid_b = _quest_with_two_surfaces(runtime_with_store)
    r = pb_client.get(f"/pourbaix/qu{qid}")
    assert r.status_code == 200
    text = r.text
    # exactly one surface's panel is drawn — the best-ranked one (b),
    # not the first-linked (a)
    assert text.count('class="pbx-entry') == 1
    assert 'href="/structure/pd_b"' in text
    assert 'href="/structure/pd_a"' not in text
    # the picker is ONE <select> in a GET form: one <option> per
    # candidate in leaderboard order, labelled with rank, handle and
    # slug, the drawn one marked selected
    assert text.count('name="surface"') == 1
    opts = re.findall(r'<option value="(st\d+)"([^>]*)>([^<]*)</option>', text)
    assert [o[0] for o in opts] == [f"st{sid_b}", f"st{sid_a}"]
    assert "selected" in opts[0][1] and "selected" not in opts[1][1]
    assert opts[0][2].startswith("#1") and "pd_b" in opts[0][2]
    assert opts[1][2].startswith("#2") and "pd_a" in opts[1][2]
    # the old per-surface link list is gone
    assert 'href="?surface=' not in text
    assert "<ol" not in text


def test_pourbaix_quest_page_surface_param_selects(
    pb_client: TestClient, runtime_with_store
) -> None:
    qid, sid_a, sid_b = _quest_with_two_surfaces(runtime_with_store)
    r = pb_client.get(f"/pourbaix/qu{qid}?surface=st{sid_a}")
    assert r.status_code == 200
    assert r.text.count('class="pbx-entry') == 1
    assert 'href="/structure/pd_a"' in r.text
    assert 'href="/structure/pd_b"' not in r.text
    # the slug and the bare ref_id address the same surface
    r = pb_client.get(f"/pourbaix/qu{qid}?surface=pd_a")
    assert 'href="/structure/pd_a"' in r.text
    r = pb_client.get(f"/pourbaix/qu{qid}?surface={sid_a}")
    assert 'href="/structure/pd_a"' in r.text


def test_pourbaix_quest_page_unknown_surface_falls_back_with_notice(
    pb_client: TestClient, runtime_with_store
) -> None:
    qid, _sid_a, _sid_b = _quest_with_two_surfaces(runtime_with_store)
    r = pb_client.get(f"/pourbaix/qu{qid}?surface=nope123")
    assert r.status_code == 200
    # quotes in the notice are HTML-escaped (repr → &#x27;)
    assert "no surface" in r.text and "nope123" in r.text
    assert "serves this quest" in r.text
    assert r.text.count('class="pbx-entry') == 1
    assert 'href="/structure/pd_b"' in r.text  # the best-ranked surface is drawn


def test_pourbaix_quest_page_surface_param_is_escaped(
    pb_client: TestClient, runtime_with_store
) -> None:
    qid, _sid_a, _sid_b = _quest_with_two_surfaces(runtime_with_store)
    r = pb_client.get(f"/pourbaix/qu{qid}?surface=<img src=x onerror=alert(1)>")
    assert r.status_code == 200
    assert "<img src=x" not in r.text
    assert "&lt;img src=x onerror=alert(1)&gt;" in r.text


def test_pourbaix_quest_page_compare_view_draws_all_labelled(
    pb_client: TestClient, runtime_with_store
) -> None:
    qid, _sid_a, _sid_b = _quest_with_two_surfaces(runtime_with_store)
    r = pb_client.get(f"/pourbaix/qu{qid}?view=compare")
    assert r.status_code == 200
    assert r.text.count('class="pbx-entry') == 2
    assert "comparison view" in r.text


def test_pourbaix_structure_page_has_no_surface_picker(
    pb_client: TestClient, runtime_with_store
) -> None:
    sid = _seed_structure(runtime_with_store)
    r = pb_client.get(f"/pourbaix/st{sid}")
    assert r.status_code == 200
    assert "compare all on one page" not in r.text
    assert "?surface=" not in r.text
    assert 'name="surface"' not in r.text


def test_map_svg_draws_regions_bands_and_bulk_overlay() -> None:
    from precis.quest import pourbaix_map as pm

    m = pm.build_map(
        [
            {
                "ref_id": 9,
                "model": "m",
                "anchor_key": "a" * 64,
                "engine_version": "0.24.0",
                "corrections": None,
                "che_sweep": _sweep(),
            }
        ],
        bulk={
            "present": True,
            "point": {"U_RHE": -0.2, "pH": 7.0, "verdict": "stable", "domain": ["Pd"]},
            "window": None,
            "worst_in_window": "stable",
            "cells": [
                {"U_RHE": -0.4, "pH": 7.0, "verdict": "stable", "domain": ["Pd"]},
                {"U_RHE": 0.0, "pH": 10.0, "verdict": "dissolved", "domain": ["PdO2"]},
            ],
            "job_id": 55,
            "uncertain": True,
            "note": pm.BULK_LAYER_NOTE,
        },
    )
    svg = map_svg(m)
    assert "<svg" in svg and "stroke-dasharray" in svg
    assert "bulk layer (uncertain)" in svg
    assert "H* at 0.25 ML" in svg and "clean" in svg
    assert "mfHatch" in svg, "the model-form band hatch pattern is defined"


def test_map_svg_empty_map_is_an_honest_placeholder() -> None:
    svg = map_svg({"U_RHE_window": [None, None]})
    assert "no sweep window" in svg


def test_map_svg_namespaces_both_hatches_and_escapes_labels_and_prefix() -> None:
    payload = '"><script>alert("map")</script>'
    m = {
        "U_RHE_window": [-0.5, 0.5],
        "pH_window": [0.0, 14.0],
        "regions": [{"U_RHE_range": [-0.5, 0.5], "label": payload}],
        "boundaries": [{"U_RHE": 0.0, "band_model_form": 0.05}],
        "bulk": {"cells": [{"U_RHE": 0.0, "pH": 7.0, "verdict": "stable"}]},
    }
    for prefix in ("embed-one-", "embed-two-", payload):
        rendered = map_svg(m, legend=False, id_prefix=prefix)
        svg = ET.fromstring(rendered)
        ids = {p.attrib["id"] for p in svg.findall(".//{*}pattern")}
        assert ids == {f"{prefix}mfHatch", f"{prefix}bulkHatch"}
        # Decode XML attributes before checking references: both drawing
        # layers must resolve even when the prefix needs escaping.
        fills = {node.attrib["fill"] for node in svg.iter() if "fill" in node.attrib}
        assert {f"url(#{name})" for name in ids} <= fills
        assert payload not in rendered
        assert payload in "".join(svg.itertext())
        assert not svg.findall(".//{*}script")
        assert (
            "propagated band" not in rendered
            and "bulk layer (uncertain)" not in rendered
        )


# ── slice 7: the reset layer on the map ──────────────────────────────────


def _reset_results() -> dict[str, Any]:
    """A route whose reset layer is non-degenerate over the swept
    window: e1 flat-downhill (guaranteed everywhere), e2 electrochemical
    (viable U <= 0, guaranteed U <= -0.2 at η = 0.2)."""
    r = _pathway_results()
    che = r["che_affine"]
    assert isinstance(che, dict)
    route = che["per_route"][0]
    route["route"] = "* -> NO -> *~nh3"
    route["steps"] = [
        {"edge": "e1", "delta_g0": -0.6, "n_e": 0},
        {"edge": "e2", "delta_g0": 0.0, "n_e": 1},
    ]
    return r


def test_map_svg_draws_the_reset_layer_apart_from_the_dft_bands() -> None:
    m = {
        "U_RHE_window": [-0.5, 0.5],
        "pH_window": [0.0, 14.0],
        "regions": [],
        "boundaries": [],
    }
    svg = map_svg(
        m,
        reset=[
            {
                "name": "r1",
                "color": "#7c3aed",
                "ok": [[-0.5, -0.2]],
                "band": [[-0.2, 0.0]],
            }
        ],
    )
    assert 'class="pbx-reset"' in svg
    assert 'stroke-dasharray="3 3"' in svg  # the hysteretic band edge
    assert "r1 reset (dashed = hysteretic)" in svg
    svg_off = map_svg(m)
    assert "pbx-reset" not in svg_off


def test_pourbaix_page_draws_reset_layer_and_ships_rung_margins(
    pb_client: TestClient, runtime_with_store
) -> None:
    store = runtime_with_store.store
    sid = _seed_structure(runtime_with_store)
    pw = _pathway(store, "pw_reset", _reset_results())
    store.add_link(
        src_ref_id=sid, dst_ref_id=pw.id, relation="related-to", set_by="system"
    )
    r = pb_client.get(f"/pourbaix/st{sid}")
    assert r.status_code == 200
    text = r.text
    assert 'id="pbx-reset-toggle"' in text
    assert 'class="pbx-reset"' in text
    assert "hysteretic" in text
    # the client-side verdict needs the per-rung required overdrive
    assert "data-rmargin" in text and "m_e" in text


# ── the page script's re-tilt and mismatch rules, run under node ─────────

_needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not on PATH"
)

#: Loads the served page's DOM-free ``pbx-pure`` block and evaluates the
#: re-tilt per route over ``us`` and the coads mismatch per case.
_NODE_PURE_JS = """
const api = new Function(%(block)s
  + '; return {pbxRetilt, pbxMismatch, regionAt};')();
const c = %(cases)s;
console.log(JSON.stringify({
  retilt: c.routes.map((rungs) => c.us.map((u) => api.pbxRetilt(rungs, u))),
  mismatch: c.mismatch.map(([regs, u, coads]) =>
    api.pbxMismatch(api.regionAt(regs, u), coads)),
}));
"""


def _run_pure(tmp_path: Any, page: str, cases: dict[str, Any]) -> Any:
    block = page[page.index("// pbx-pure:begin") : page.index("// pbx-pure:end")]
    script = tmp_path / "pbx_pure.js"
    script.write_text(
        _NODE_PURE_JS % {"block": json.dumps(block), "cases": json.dumps(cases)},
        encoding="utf-8",
    )
    out = subprocess.run(
        ["node", str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=60,
    )
    return json.loads(out.stdout)


def _served_routes(page: str) -> list[list[dict[str, Any]]]:
    """Each route table's rungs as the page script reads them."""
    out = []
    for table in re.findall(r'<div class="pbx-route mt-2">(.*?)</table>', page, re.S):
        rows = []
        for tag in re.findall(r'<tr class="pbx-rung"[^>]*>', table):
            rm = _attr(tag, "data-rmargin")
            rows.append(
                {
                    "name": _attr(tag, "data-name"),
                    "dg0": float(_attr(tag, "data-dg0")),
                    "ne": float(_attr(tag, "data-ne")),
                    "eps": float(_attr(tag, "data-eps")),
                    "margin": float(rm) if rm else None,
                }
            )
        out.append(rows)
    return out


@_needs_node
@pytest.mark.parametrize("results", [_pathway_results, _reset_results])
def test_page_retilt_matches_reset_contour(
    pb_client: TestClient, runtime_with_store, tmp_path: Any, results: Any
) -> None:
    """The slider's live re-tilt (ΔG(U), limiting rung, reset verdict) on
    the served rungs agrees with ``reset_contour`` at every U. Hysteretic
    needs EVERY rung viable: on ``_pathway_results`` between −0.15 and 0 V
    no_reduce is uphill while the least-slack rung (nh3_desorb) is viable,
    which the script once called hysteretic."""
    import numpy as np

    from precis_pathway import reset_contour
    from precis_pathway import staircase_masks as sm
    from precis_pathway.staircase_routes import routes_for_pathway

    store = runtime_with_store.store
    sid = _seed_structure(runtime_with_store)
    pw = _pathway(store, "pw_js", results())
    store.add_link(
        src_ref_id=sid, dst_ref_id=pw.id, relation="related-to", set_by="system"
    )
    page = pb_client.get(f"/pourbaix/st{sid}").text
    us = [round(-0.495 + 0.03 * k, 3) for k in range(34)]
    served = _served_routes(page)
    got = _run_pure(tmp_path, page, {"routes": served, "us": us, "mismatch": []})
    sr = routes_for_pathway(store, pw)
    assert len(served) == len(sr.routes) > 0
    resting = sm.RestingMap.full(np.array(us), np.array([0.0, 14.0]))
    seen = set()
    for route, per_u in zip(sr.routes, got["retilt"], strict=True):
        c = reset_contour.reset_contour(resting, route)
        for j, (u, v) in enumerate(zip(us, per_u, strict=True)):
            dgs = [float(r.delta_g(u)) for r in route.rungs]
            assert v["dgs"] == pytest.approx(dgs)
            assert v["lim"]["name"] == route.rungs[int(np.argmax(dgs))].name
            want = (
                "guaranteed"
                if c.reset_ok[0, j]
                else "hysteretic"
                if c.hysteretic[0, j]
                else "outside"
            )
            assert v["reset"]["verdict"] == want, (u, v)
            assert v["reset"]["s"] == pytest.approx(float(c.margin[0, j]))
            if want != "outside":
                assert v["reset"]["name"] == c.limiting[0, j]
            else:
                assert not route.rungs[
                    [r.name for r in route.rungs].index(v["reset"]["name"])
                ].viable(u)
            seen.add(want)
    assert seen >= {"hysteretic", "outside"}


@_needs_node
def test_page_mismatch_matches_staircase_mismatch(
    pb_client: TestClient, runtime_with_store, tmp_path: Any
) -> None:
    """The live coads verdict agrees with ``staircase.mismatch`` on the
    served map's regions and on hand-built ones (fractional n truncates
    like the Python ``int``; no region covering U never mismatches)."""
    from precis.quest import staircase as sq
    from precis_pathway import pourbaix_map

    store = runtime_with_store.store
    sid, _pw = _linked(runtime_with_store)
    page = pb_client.get(f"/pourbaix/st{sid}").text
    island = re.search(
        r'<script type="application/json" class="pbx-ejson">(.*?)</script>',
        page,
        re.S,
    )
    assert island is not None
    served = json.loads(island.group(1))["maps"][0]["regions"]
    m = pourbaix_map.maps_for_structure(store, store.get_ref(kind="structure", id=sid))[
        0
    ]
    py_regions = m["regions"]
    assert [r["range"] for r in served] == [r["U_RHE_range"] for r in py_regions]
    coads_cases: list[dict[str, int]] = [{}, {"O": 1}, {"H": 1, "O": 1}]
    coads_cases += [sq.region_coads(r) for r in py_regions if sq.region_coads(r)]
    cases, want = [], []
    for u in (-0.45, -0.2, 0.0, 0.2, 0.45, 2.0):
        for coads in coads_cases:
            cases.append([served, u, coads])
            region = sq.resting_region(m, u)
            hit = sq.mismatch(region, coads, u=u, label=None)
            want.append(None if hit is None else sq.assumed_label(coads))
    hand: list[dict[str, Any]] = [
        {"range": [-1.0, 0.0], "termination": {"adsorbate": "H", "n": 2.6}},
        {"range": [0.0, 1.0], "termination": None},
    ]
    for u, coads, expect in (
        (-0.5, {"H": 2}, None),
        (-0.5, {"H": 3}, "H×3"),
        (0.5, {}, None),
        (0.5, {"H": 1}, "H×1"),
        (2.0, {"H": 1}, None),
    ):
        region = next(
            (
                {"termination": r["termination"]}
                for r in hand
                if r["range"][0] <= u <= r["range"][1]
            ),
            None,
        )
        hit = sq.mismatch(region, coads, u=u, label=None)
        assert (None if hit is None else sq.assumed_label(coads)) == expect
        cases.append([hand, u, coads])
        want.append(expect)
    got = _run_pure(tmp_path, page, {"routes": [], "us": [], "mismatch": cases})
    assert got["mismatch"] == want
    assert any(w is None for w in want) and any(w is not None for w in want)


# ── deep links: panel state in the URL ───────────────────────────────────


def _input_tag(text: str, el_id: str) -> str:
    m = re.search(rf'<input[^>]*id="{el_id}"[^>]*>', text)
    assert m is not None, el_id
    return m.group(0)


def _attr(tag: str, name: str) -> str:
    m = re.search(rf'\s{name}="([^"]*)"', tag)
    assert m is not None, (name, tag)
    return m.group(1)


@needs_node
def test_pathway_fallback_map_link_reopens_displayed_potential(
    pb_client: TestClient, runtime_with_store
) -> None:
    from .test_pathway_environment_ui import _edit_probe

    sid = _seed_structure(runtime_with_store)
    query = _edit_probe("map")
    response = pb_client.get(f"/pourbaix/st{sid}?" + query)
    assert response.status_code == 200
    assert float(_attr(_input_tag(response.text, "pbx-u"), "value")) == -0.5
    assert float(_attr(_input_tag(response.text, "pbx-ph"), "value")) == 7


@needs_node
def test_unedited_pathway_pourbaix_round_trip_preserves_energy_and_kinetics(
    pb_client: TestClient, runtime_with_store, tmp_path
) -> None:
    from html import unescape
    from urllib.parse import parse_qsl, urlencode, urlsplit

    from precis_web.pathway_environment import linked_environment

    from .test_pathway_detail import _extract_json_object
    from .test_pathway_environment_ui import _edit_probe
    from .test_pourbaix_links_js import _HARNESS

    store = runtime_with_store.store
    sid = _seed_structure(runtime_with_store)
    graph = {
        "nodes": [
            {"id": "NH3", "energy": 0, "rel_energy": 0},
            {"id": "*~nh3", "energy": 0.2, "rel_energy": 0.2},
        ],
        "links": [
            {"source": "NH3", "target": "*~nh3", "kind": "desorption", "product": "NH3"}
        ],
    }
    pw = store.insert_ref(
        kind="pathway",
        slug="unchanged-environment",
        title="NH3 desorption",
        meta={
            "status": "ready",
            "config": {"conditions": {"temperature": 300}},
            "graph": graph,
            "results": {**_pathway_results(), "kinetics": {"tof": 1}},
        },
    )
    store.add_link(
        src_ref_id=sid, dst_ref_id=pw.id, relation="related-to", set_by="system"
    )
    original = pb_client.get(f"/refs/pathway/{pw.id}")
    original_bank = _extract_json_object(original.text, "environmentBox: ")
    params = dict(parse_qsl(_edit_probe("map", original_bank["record"])))
    params["pathway"] = str(pw.id)
    environment = linked_environment(params)
    assert environment is not None
    assert environment.to_dict() == original_bank["record"]
    assert environment.electrochemical == {}
    page = pb_client.get(f"/pourbaix/st{sid}?" + urlencode(params))
    assert page.status_code == 200
    assert float(_attr(_input_tag(page.text, "pbx-u"), "value")) == -0.5
    assert float(_attr(_input_tag(page.text, "pbx-ph"), "value")) == 7
    state = pb_client.get(f"/pourbaix/st{sid}/states", params=params).json()
    assert state["environment_view"]["record"] == original_bank["record"]
    assert state["environment_view"]["lookup"]["status"] == "exact"

    # Check both the server-rendered link and the link rewritten by the
    # page's real syncLinks function, with neither control edited.
    link_match = re.search(r'<a[^>]*href="([^"]+)"[^>]*class="pbx-carry-pw', page.text)
    assert link_match is not None
    server_link = unescape(link_match[1])
    start = page.text.index("  function bankParams()")
    end = page.text.index("  // ── slice 4", start)
    script = tmp_path / "unchanged-pourbaix.cjs"
    script.write_text(
        _HARNESS.replace("LINKED_ENVIRONMENT", json.dumps(environment.to_dict()))
        .replace(
            "environmentUDirty = true, environmentPhDirty = true",
            "environmentUDirty = false, environmentPhDirty = false",
        )
        .replace("value: '-0.6'", "value: '-0.5'")
        .replace("value: '8'", "value: '7'")
        .replace("PAGE_FUNCTIONS", page.text[start:end]),
        encoding="utf-8",
    )
    result = subprocess.run(
        ["node", str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=60,
    )
    browser_link = json.loads(result.stdout)[2]
    assert original_bank["lookup"]["status"] == "exact"
    assert original_bank["profile_shifts"] == {"NH3": 0, "*~nh3": 0}
    for link in (server_link, browser_link):
        query = urlsplit(link).query
        restored = linked_environment(dict(parse_qsl(query)))
        assert restored is not None and restored.to_dict() == environment.to_dict()
        reopened = pb_client.get(f"/refs/pathway/{pw.id}?" + query)
        assert reopened.status_code == 200
        bank = _extract_json_object(reopened.text, "environmentBox: ")
        assert bank["record"] == original_bank["record"]
        assert bank["lookup"] == original_bank["lookup"]
        assert bank["profile_shifts"] == original_bank["profile_shifts"]
        assert _extract_json_object(reopened.text, "diagram: ") == _extract_json_object(
            original.text, "diagram: "
        )
        assert 'id="kinetics-data"' in reopened.text


def test_pourbaix_canonical_environment_preserves_point(
    pb_client: TestClient, runtime_with_store
) -> None:
    from precis_pathway.environment import Environment

    sid = _seed_structure(runtime_with_store)
    environment = Environment.from_config(
        {
            "environment": {
                "T": 350,
                "gases": {"inputs": {"NO": 1}, "outputs": "far"},
                "electrochemical": {"U_vs_RHE": -0.3, "pH": 7},
            }
        }
    )
    response = pb_client.get(f"/pourbaix/st{sid}?" + environment.to_url())
    assert response.status_code == 200
    assert float(_attr(_input_tag(response.text, "pbx-u"), "value")) == -0.3
    assert float(_attr(_input_tag(response.text, "pbx-ph"), "value")) == 7
    assert "out.push(['env', JSON.stringify(env)])" in response.text
    assert "350" in response.text
    assert "{{ environment_record" not in response.text
    assert "{{ (2.302585" not in response.text
    assert 'const linkedEnvironment = {"' in response.text


def test_pourbaix_canonical_environment_refuses_bad_values(
    pb_client: TestClient, runtime_with_store
) -> None:
    sid = _seed_structure(runtime_with_store)
    for endpoint in (f"/pourbaix/st{sid}", f"/pourbaix/st{sid}/states"):
        response = pb_client.get(endpoint, params={"env": '{"T": -1}'})
        assert response.status_code == 400
        assert "next" in response.text.lower()


def test_pourbaix_states_reads_shared_environment_encoding(
    pb_client: TestClient, runtime_with_store
) -> None:
    from precis_pathway.environment import Environment

    sid, _pw = _linked(runtime_with_store)
    environment = Environment.from_config(
        {
            "environment": {
                "T": 350,
                "gases": {"inputs": {"NO": 1}, "outputs": "far"},
                "electrochemical": {"U_vs_RHE": -0.3, "pH": 7},
            }
        }
    )
    response = pb_client.get(f"/pourbaix/st{sid}/states?" + environment.to_url())
    assert response.status_code == 200
    view = response.json()["environment_view"]
    assert view["record"]["electrochemical"] == {"U_vs_RHE": -0.3, "pH": 7}
    assert view["lookup"]["status"] == "none"
    assert view["lookup"]["environment_basis"] == environment.basis


@pytest.mark.parametrize("temperature", [298.15, 596.3])
def test_pourbaix_she_environment_resolves_states_and_first_paint(
    pb_client: TestClient, runtime_with_store, temperature: float
) -> None:
    from precis_pathway.environment import Environment

    sid, _pw = _linked(runtime_with_store)
    record = {"T": temperature, "electrochemical": {"U_vs_SHE": -0.3, "pH": 7}}
    environment = Environment.from_dict(record)
    response = pb_client.get(f"/pourbaix/st{sid}/states?" + environment.to_url())
    assert response.status_code == 200
    body = response.json()
    assert body["u_rhe"] == pytest.approx(0.1141, abs=0.001)
    assert body["ph"] == pytest.approx(7)
    normalized = {
        "T": temperature,
        "electrochemical": {"U_vs_RHE": environment.u_rhe, "pH": 7},
    }
    assert body["environment_view"]["record"] == normalized
    equivalent = pb_client.get(
        f"/pourbaix/st{sid}/states", params={"U": environment.u_rhe, "pH": 7}
    )
    assert equivalent.status_code == 200
    assert {
        k: v for k, v in body.items() if k != "environment_view"
    } == equivalent.json()

    page = pb_client.get(f"/pourbaix/st{sid}?" + environment.to_url())
    assert page.status_code == 200
    assert float(_attr(_input_tag(page.text, "pbx-u"), "value")) == pytest.approx(
        0.1141, abs=0.001
    )
    assert float(_attr(_input_tag(page.text, "pbx-ph"), "value")) == pytest.approx(7)
    assert environment.to_dict() == record


def test_pourbaix_link_state_round_trips_u_ph_and_reset(
    pb_client: TestClient, runtime_with_store
) -> None:
    """A link carrying the bank state (?u= ?ph= ?reset=0, the params the
    page script writes with history.replaceState) re-opens on that state,
    the server defaults ride along so the script leaves default sliders
    out of the URL, and re-requesting the rendered values is a fixed
    point."""
    sid = _seed_structure(runtime_with_store)
    base = pb_client.get(f"/pourbaix/st{sid}").text
    assert "const linkedEnvironment = null;" in base
    assert "const PREFAC = 0.0592;" in base
    assert 'id="pbx-reset-toggle" checked' in base
    assert "history.replaceState" in base
    u_def = _attr(_input_tag(base, "pbx-u"), "data-default")
    ph_def = _attr(_input_tag(base, "pbx-ph"), "data-default")

    text = pb_client.get(f"/pourbaix/st{sid}?u=-0.315&ph=7.5&reset=0").text
    u_tag, ph_tag = _input_tag(text, "pbx-u"), _input_tag(text, "pbx-ph")
    assert float(_attr(u_tag, "value")) == -0.315
    assert float(_attr(ph_tag, "value")) == 7.5
    assert 'id="pbx-reset-toggle" class' in text  # unchecked
    # the defaults are the page's own, not the linked values
    assert _attr(u_tag, "data-default") == u_def
    assert _attr(ph_tag, "data-default") == ph_def
    again = pb_client.get(
        f"/pourbaix/st{sid}?u={_attr(u_tag, 'value')}"
        f"&ph={_attr(ph_tag, 'value')}&reset=0"
    ).text
    assert _input_tag(again, "pbx-u") == u_tag
    assert _input_tag(again, "pbx-ph") == ph_tag
    assert "pbx-link-note" not in text


def test_pourbaix_link_state_bad_params_fall_back_with_a_note(
    pb_client: TestClient, runtime_with_store
) -> None:
    sid = _seed_structure(runtime_with_store)
    base = pb_client.get(f"/pourbaix/st{sid}").text
    text = pb_client.get(f"/pourbaix/st{sid}?u=nan&ph=x&reset=maybe").text
    assert 'id="pbx-link-note"' in text and "u, ph, reset" in text
    assert _input_tag(text, "pbx-u") == _input_tag(base, "pbx-u")
    assert _input_tag(text, "pbx-ph") == _input_tag(base, "pbx-ph")
    assert 'id="pbx-reset-toggle" checked' in text
    # pH is clamped to the slider span, U to the sanity bound
    text = pb_client.get(f"/pourbaix/st{sid}?ph=20&u=99").text
    assert float(_attr(_input_tag(text, "pbx-ph"), "value")) == 14.0
    assert float(_attr(_input_tag(text, "pbx-u"), "value")) == 5.0


def test_pourbaix_link_pathway_param_picks_the_staircase(
    pb_client: TestClient, runtime_with_store
) -> None:
    """?pathway= picks which ready linked pathway feeds the staircase;
    the picker lists them best-first with links that keep ?surface=; an
    unknown value falls back to the best-ranked with a notice."""
    store = runtime_with_store.store
    sid = _seed_structure(runtime_with_store)
    older = _pathway(store, "pw_older", _pathway_results())
    newer = _pathway(store, "pw_newer", _reset_results())
    for pw in (older, newer):
        store.add_link(
            src_ref_id=sid, dst_ref_id=pw.id, relation="related-to", set_by="system"
        )
    qid = _mk_quest(runtime_with_store)
    store.add_link(src_ref_id=sid, dst_ref_id=qid, relation="serves")

    text = pb_client.get(f"/pourbaix/qu{qid}").text
    assert "2 ready pathways" in text
    assert f">pw{newer.id}</span>" in text  # the drawn pick, not a link
    assert "no_reduce" not in text  # best-ranked (newest) has e1/e2 rungs
    assert f"?surface=st{sid}&amp;pathway=pw{older.id}" in text

    text = pb_client.get(f"/pourbaix/qu{qid}?surface=st{sid}&pathway=pw{older.id}").text
    assert "no_reduce" in text
    for raw in (str(older.id), "pw_older"):
        assert "no_reduce" in pb_client.get(f"/pourbaix/st{sid}?pathway={raw}").text

    text = pb_client.get(f"/pourbaix/st{sid}?pathway=pw999999999").text
    assert "no ready pathway" in text and "best-ranked" in text
    assert "no_reduce" not in text


def test_pourbaix_picker_form_carries_the_deep_link_state(
    pb_client: TestClient, runtime_with_store
) -> None:
    """The picker's GET form works without JS: its hidden inputs carry
    the u/ph/reset bank state and the ?pathway= pick — the same params
    the per-surface links carried — and ?view=compare stays a link."""
    store = runtime_with_store.store
    qid, sid_a, sid_b = _quest_with_two_surfaces(runtime_with_store)
    pw = _pathway(store, "pw_keep", _pathway_results())
    store.add_link(
        src_ref_id=sid_b, dst_ref_id=pw.id, relation="related-to", set_by="system"
    )
    text = pb_client.get(
        f"/pourbaix/qu{qid}?surface=st{sid_b}&u=-0.315&ph=7.5&reset=0&pathway=pw_keep"
    ).text
    form = re.search(r'<form[^>]*method="get"[^>]*>', text)
    assert form is not None
    assert 'type="submit"' in text
    assert 'name="u" value="-0.315"' in text
    assert 'name="ph" value="7.5"' in text
    assert 'name="reset" value="0"' in text
    assert 'name="pathway" value="pw_keep"' in text
    # the script re-stamps the hidden inputs as the sliders move
    assert 'id="pbx-surface-hidden"' in text
    # ?view=compare stays reachable beside the select
    assert 'href="?view=compare" class="pbx-carry' in text
    # sliders on their defaults keep the params out, same rule the
    # picker links used
    text = pb_client.get(f"/pourbaix/qu{qid}").text
    assert 'name="u"' not in text
    assert 'name="ph"' not in text
    assert 'name="reset"' not in text
    assert 'name="pathway"' not in text
    for params in (
        {"display_u": "-0.5", "display_ph": "7"},
        # Explicitly choosing the defaults still records a selection.
        {
            "u": _attr(_input_tag(text, "pbx-u"), "value"),
            "ph": _attr(_input_tag(text, "pbx-ph"), "value"),
        },
    ):
        page = pb_client.get(f"/pourbaix/qu{qid}", params=params).text
        hidden = dict(
            re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', page)
        )
        for key, value in params.items():
            assert float(hidden[key]) == float(value)
        if "display_u" in params:
            assert "u" not in hidden and "ph" not in hidden


# ── gr488208: cold render — batched reads, identical output ──────────────


def _scan_jobs_oracle(store: Any, sid: int) -> list[dict[str, Any]]:
    """The pre-gr488208 per-structure read (one query plus one ``tags_for``
    per job) — the equality oracle for ``scan_jobs_many``."""
    from precis.quest import pourbaix_map as pm

    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT j.ref_id, j.meta FROM refs j "
            "WHERE j.kind = 'job' AND j.retired_at IS NULL "
            "AND j.meta->>'job_type' = %(jt)s "
            "AND (j.parent_id = %(sid)s OR j.parent_id IN ("
            "      SELECT ref_id FROM refs WHERE parent_id = %(sid)s "
            "        AND kind = 'todo' AND retired_at IS NULL)) "
            "ORDER BY j.ref_id DESC LIMIT 100",
            {"jt": pm.SCAN_JOB_TYPE, "sid": int(sid)},
        ).fetchall()
    out = []
    for ref_id, meta in rows:
        if not any(str(t) == "STATUS:succeeded" for t in store.tags_for(int(ref_id))):
            continue
        m = dict(meta or {})
        coverage = m.get("coverage")
        out.append(
            {
                "ref_id": int(ref_id),
                "model": m.get("model"),
                "anchor_key": m.get("anchor_key"),
                "engine_version": m.get("engine_version"),
                "corrections": m.get("corrections"),
                "conditions": coverage.get("conditions")
                if isinstance(coverage, dict)
                else None,
                "che_sweep": m.get("che_sweep")
                if isinstance(m.get("che_sweep"), dict)
                else None,
            }
        )
    return out


def _scan(store: Any, parent: int, status: str, model: str = "m") -> int:
    job = store.insert_ref(
        kind="job",
        slug=None,
        title=f"scan {model}",
        parent_id=parent,
        meta={
            "job_type": "surface_coverage_scan",
            "anchor_key": "k" * 64,
            "model": model,
            "engine_version": "0.24.0",
            "corrections": None,
            "che_sweep": _sweep(),
        },
    )
    store.add_tag(
        job.id, Tag.closed("STATUS", status), set_by="agent", replace_prefix=True
    )
    return int(job.id)


def test_scan_jobs_many_matches_the_per_structure_read(runtime_with_store) -> None:
    from precis.quest import pourbaix_map as pm

    store = runtime_with_store.store
    sa = _seed_structure(runtime_with_store, "pd_sa", with_scan=False)
    sb = _seed_structure(runtime_with_store, "pd_sb", with_scan=False)
    sc = _seed_structure(runtime_with_store, "pd_sc", with_scan=False)
    todo = store.insert_ref(kind="todo", slug=None, title="t", parent_id=sa)
    gone = store.insert_ref(kind="todo", slug=None, title="g", parent_id=sb)
    _scan(store, sa, "succeeded", "m1")
    _scan(store, int(todo.id), "succeeded", "m2")  # via a todo under sa
    _scan(store, sa, "failed")
    _scan(store, sb, "succeeded")
    _scan(store, int(gone.id), "succeeded")
    store.retire_ref(int(gone.id))  # a retired todo's jobs drop out
    store.insert_ref(
        kind="job", slug=None, title="x", parent_id=sb, meta={"job_type": "other"}
    )
    many = pm.scan_jobs_many(store, [sa, sb, sc])
    for sid in (sa, sb, sc):
        assert many[sid] == _scan_jobs_oracle(store, sid)
    assert [j["model"] for j in many[sa]] == ["m2", "m1"]
    assert len(many[sb]) == 1
    assert many[sc] == []


def test_structure_runs_many_matches_structure_runs(runtime_with_store) -> None:
    store = runtime_with_store.store
    sa = _seed_structure(runtime_with_store, "pd_ra", with_scan=False)
    sb = _seed_structure(runtime_with_store, "pd_rb", with_scan=False)
    for e in (-1.0, -2.0, -3.0):
        _converged(store, sa, energy=e)
    many = store.structure_runs_many([sa, sb], limit=2)
    assert many[sa] == store.structure_runs(sa, limit=2)
    assert many[sb] == store.structure_runs(sb, limit=2)
    assert len(many[sa]) == 2
    assert store.structure_runs_many([]) == {}


def _many_surface_quest(runtime_with_store, n: int) -> tuple[int, list[int]]:
    """A quest served by ``n`` ranked candidates (no geometry, so no scene
    loads) plus two anchored surfaces carrying scan jobs."""
    store = runtime_with_store.store
    qid = _mk_quest(runtime_with_store)
    sids = []
    for i in range(n):
        st = store.insert_ref(
            kind="structure",
            slug=f"pbc_{qid}_{i}",
            title=f"cand {i}",
            meta={"geom_hash_c": f"h{i}", "barrier": 0.5 + i * 0.01},
        )
        _converged(store, int(st.id), energy=-float(i))
        store.add_link(src_ref_id=st.id, dst_ref_id=qid, relation="serves")
        sids.append(int(st.id))
    for k in range(2):
        sid = _seed_structure(runtime_with_store, f"pbc_{qid}_anch_{k}")
        store.add_link(src_ref_id=sid, dst_ref_id=qid, relation="serves")
        sids.append(sid)
    return qid, sids


class _QueryCounter:
    """Counts SQL statements issued through psycopg while installed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import psycopg

        self.n = 0
        cur_exec = psycopg.Cursor.execute
        conn_exec = psycopg.Connection.execute

        def _cur(this: Any, *a: Any, **k: Any) -> Any:
            self.n += 1
            return cur_exec(this, *a, **k)

        def _conn(this: Any, *a: Any, **k: Any) -> Any:
            self.n += 1
            return conn_exec(this, *a, **k)

        monkeypatch.setattr(psycopg.Cursor, "execute", _cur)
        monkeypatch.setattr(psycopg.Connection, "execute", _conn)


def test_pourbaix_quest_page_query_count_is_flat_in_surfaces(
    pb_client: TestClient, runtime_with_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr488208: the render issued ~4 queries per candidate (1,017 on a
    239-surface fixture shaped like qu164903); the reads are batched now,
    so the count does not grow with the surface count."""
    counts = []
    for n in (5, 40):
        qid, _ = _many_surface_quest(runtime_with_store, n)
        pb_client.get(f"/pourbaix/qu{qid}")  # warm template + imports
        counter = _QueryCounter(monkeypatch)
        r = pb_client.get(f"/pourbaix/qu{qid}")
        monkeypatch.undo()
        assert r.status_code == 200
        counts.append(counter.n)
    assert counts[1] == counts[0], counts
    assert counts[0] < 80, counts


def test_pourbaix_quest_page_cold_render_bound(
    runtime_with_store, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh app's first render of a 239-surface quest issues a bounded
    number of SQL statements. This was a 5 s wall bound; wall time flaked on
    loaded runners (gr493799), so it counts statements instead: the pre-
    gr488208 render issued ~4 per candidate (1,017 here), the batched one a
    few dozen regardless of surface count."""
    qid, _ = _many_surface_quest(runtime_with_store, 239)
    client = TestClient(
        create_app(
            runtime=runtime_with_store, web_config=WebConfig(corpus_dir=tmp_path)
        )
    )
    import time

    counter = _QueryCounter(monkeypatch)
    t0 = time.perf_counter()
    r = client.get(f"/pourbaix/qu{qid}")
    elapsed = time.perf_counter() - t0
    monkeypatch.undo()
    assert r.status_code == 200
    assert r.text.count('class="pbx-entry') == 1
    assert counter.n < 150, counter.n
    # Secondary sanity floor, 3x the old 5 s bound: the count above is the
    # regression guard; this only catches a gross slowdown it cannot see.
    assert elapsed < budget(15.0), f"cold render took {elapsed:.2f}s"


def test_pourbaix_quest_page_batched_equals_per_structure(
    pb_client: TestClient, runtime_with_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batched reads render the same page, byte for byte, as the
    per-structure reads they replaced — default pick and compare view."""
    from precis.quest import pourbaix_map as pm
    from precis.store.store import Store

    store = runtime_with_store.store
    qid, sids = _many_surface_quest(runtime_with_store, 12)
    pw = _pathway(store, "pw_eq", _reset_results())
    store.add_link(
        src_ref_id=sids[-1], dst_ref_id=pw.id, relation="related-to", set_by="system"
    )
    urls = [
        f"/pourbaix/qu{qid}?surface=st{sids[-1]}",
        f"/pourbaix/qu{qid}",
        f"/pourbaix/qu{qid}?view=compare",
    ]
    batched = [pb_client.get(u).text for u in urls]
    monkeypatch.setattr(
        pm,
        "scan_jobs_many",
        lambda st, ids: {int(i): _scan_jobs_oracle(st, int(i)) for i in ids},
    )
    monkeypatch.setattr(
        Store,
        "structure_runs_many",
        lambda self, ids, limit=20: {
            int(i): self.structure_runs(int(i), limit=limit) for i in ids
        },
    )
    per_structure = [pb_client.get(u).text for u in urls]
    assert batched == per_structure
    assert "<svg" in batched[0] and "pbx-staircase" in batched[0]
    assert batched[2].count('class="pbx-entry') == len(sids)


def test_pourbaix_quest_page_builds_maps_for_drawn_surfaces_once(
    pb_client: TestClient, runtime_with_store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr488208: the quest page built every candidate's maps for the picker
    (which needs only has-anchors) and then the drawn surface's again, with
    a fresh scan read. Now only drawn surfaces get maps, each built once
    from the batched scan read."""
    from precis.quest import pourbaix_map as pm

    store = runtime_with_store.store
    qid, sids = _many_surface_quest(runtime_with_store, 6)
    extra = _seed_structure(runtime_with_store, f"pbc_{qid}_anch_x")
    store.add_link(src_ref_id=extra, dst_ref_id=qid, relation="serves")
    built: list[int] = []
    real_build = pm.build_map

    def _build(jobs: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
        built.append(len(jobs))
        return real_build(jobs, **kw)

    def _no_per_structure_read(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("per-structure scan read on the quest page")

    monkeypatch.setattr(pm, "build_map", _build)
    monkeypatch.setattr(pm, "scan_jobs", _no_per_structure_read)
    one = pb_client.get(f"/pourbaix/qu{qid}?surface=st{extra}")
    assert one.status_code == 200 and "<svg" in one.text
    assert built == [1]  # 3 anchored surfaces, one drawn, one footing
    built.clear()
    plain = pb_client.get(f"/pourbaix/qu{qid}?surface=st{sids[0]}")
    assert plain.status_code == 200 and "no anchors" in plain.text
    assert built == []
    every = pb_client.get(f"/pourbaix/qu{qid}?view=compare")
    assert every.status_code == 200
    assert built == [1, 1, 1]


def test_pourbaix_quest_page_reflects_a_new_scan_on_the_next_render(
    pb_client: TestClient, runtime_with_store
) -> None:
    """Nothing is cached between renders: a scan job that lands after the
    first render shows on the next one."""
    store = runtime_with_store.store
    sid = _seed_structure(runtime_with_store, "pd_late", with_scan=False)
    qid = _mk_quest(runtime_with_store)
    store.add_link(src_ref_id=sid, dst_ref_id=qid, relation="serves")
    first = pb_client.get(f"/pourbaix/qu{qid}").text
    assert "no anchors" in first
    _scan(store, sid, "succeeded")
    second = pb_client.get(f"/pourbaix/qu{qid}").text
    assert "no anchors" not in second and "U (V vs RHE)" in second
