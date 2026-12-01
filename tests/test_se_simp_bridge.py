"""``realize(strategy='simp')`` — the se → structsolve.simp → cad field-leaf
bridge (docs/backlog/structural-solution-space.md "Slice 4 bridge", round
A). The op validates and enqueues an ``se_simp`` job; the job body
(:func:`precis_se.simp_bridge.run_simp`) is run in-process here.

The fixture is the acceptance paragraph's cantilever: a 24 x 12 x 12 mm
box, clamped on its ``x-`` face, a downward load on its ``x+`` face,
solved at a 2 mm pitch (12 x 6 x 6 = 432 elements — a couple of seconds).

Every design slug is unique per test (the shared test-DB rule).
"""

from __future__ import annotations

import json
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import numpy as np
import pytest

from precis.cad import fieldops
from precis.cad.density_export import write_density_3mf
from precis.cad.fieldops import FIELDOPS_VERSION
from precis.cad.mesh_check import package_findings
from precis.cad.primitives import Field
from precis.dispatch import Hub, _try
from precis.errors import BadInput
from precis.handlers.cad import CadHandler
from precis.store import Store
from precis.workers import job_types as jt
from precis.workers.executors._context import DispatchContext
from precis_se import persist, simp_bridge, simp_job
from precis_se import printing as se_printing
from precis_se.handler import SeHandler
from precis_se.ops import SeTree, apply_ops

_PITCH = 0.002
_ENVELOPE = "box:w0.024d0.012h0.012"


def test_density_3mf_binds_infill_bands_to_aligned_modifier_meshes(
    tmp_path: Path,
) -> None:
    density = np.ones((6, 3, 3))
    density[:3] = 0.63
    origin = np.array([0.01, 0.02, 0.03])
    body = fieldops.from_density(density, pitch=_PITCH, origin=origin)
    samples = np.pad((0.5 - density) * _PITCH, 1, constant_values=0.5 * _PITCH)
    carrier = Field(samples, _PITCH, origin - _PITCH)
    path = tmp_path / "bands.3mf"
    write_density_3mf(path, body, carrier, title="Bands & body")
    assert package_findings(path.read_bytes()) == []
    with zipfile.ZipFile(path) as archive:
        model = ElementTree.fromstring(archive.read("3D/3dmodel.model"))
        settings = ElementTree.fromstring(
            archive.read("Metadata/model_settings.config")
        )
    ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
    assert model.attrib["unit"] == "millimeter"
    build = model.findall("m:build/m:item", ns)
    assert [item.attrib["objectid"] for item in build] == ["4"]
    assert [c.attrib["objectid"] for c in model.findall(".//m:component", ns)] == [
        "1",
        "2",
        "3",
    ]
    assert [part.attrib["id"] for part in settings.findall(".//part")] == [
        "1",
        "2",
        "3",
    ]
    for obj_id, percent, bounds in [("2", "60%", (9, 15)), ("3", "100%", (15, 21))]:
        option = settings.find(
            f".//part[@id='{obj_id}']/metadata[@key='sparse_infill_density']"
        )
        assert option is not None and option.attrib["value"] == percent
        vertices = model.findall(f".//m:object[@id='{obj_id}']//m:vertex", ns)
        xs = [float(vertex.attrib["x"]) for vertex in vertices]
        assert (min(xs), max(xs)) == pytest.approx(bounds)


@pytest.fixture
def handler(hub: Hub, store: Store) -> SeHandler:
    # `_try` constructs + registers abilities, so the job handler sees `se`
    # as a can_own_jobs kind (the route/pathway plugin tests' pattern; a
    # bare SeHandler(hub=hub) is invisible to `hub.kinds`)
    h = _try(SeHandler, hub=hub)
    assert h is not None
    return h


@pytest.fixture
def register_se_simp() -> Any:
    """Inject the ``se_simp`` job_type into the registry (no entry-point
    discovery at test time — the ``se_propose_atomic`` test's pattern)."""
    jt._REGISTRY[simp_bridge.JOB_TYPE] = simp_job.SPEC
    yield
    jt._REGISTRY.pop(simp_bridge.JOB_TYPE, None)


def _cantilever_ops(*, load: bool = True, fixed: bool = True) -> list[dict[str, Any]]:
    ops: list[dict[str, Any]] = [
        {"op": "add_block", "name": "beam", "envelope": _ENVELOPE},
    ]
    load_op: dict[str, Any] = {"op": "set_load", "block": "beam"}
    if load:
        load_op["force"] = [0.0, 0.0, -10.0]
    if fixed:
        load_op["fixed"] = True
    if load or fixed:
        ops.append(load_op)
    return ops


def _tree(ops: list[dict[str, Any]]) -> SeTree:
    tree = SeTree()
    apply_ops(tree, ops)
    return tree


def _simp_op(**overrides: Any) -> dict[str, Any]:
    op: dict[str, Any] = {
        "op": "realize",
        "strategy": "simp",
        "block": "beam",
        "mode": "fdm/pla",
        "pitch": _PITCH,
        "volfrac": 0.4,
        "load_at": "x+",
        "fixed_at": "x-",
        "max_iter": 25,
    }
    op.update(overrides)
    return op


def _load(handler: SeHandler, slug: str) -> SeTree:
    ref = handler.store.get_ref(kind="se", id=slug)
    assert ref is not None
    return persist.load_tree(handler.store, ref.id)


def _job_params(store: Store, parent_id: int) -> list[dict[str, Any]]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT meta FROM refs WHERE kind = 'job' AND parent_id = %s "
            "ORDER BY ref_id",
            (parent_id,),
        ).fetchall()
    return [dict((r[0] or {}).get("params") or {}) for r in rows]


# ---------------------------------------------------------------------------
# the acceptance cantilever: op → job → realized block → view='print'
# ---------------------------------------------------------------------------


@pytest.mark.slow  # 47s in the 2026-09-26 gate profile
def test_cantilever_op_enqueues_and_the_job_realizes_a_field_leaf_design(
    handler: SeHandler,
    store: Store,
    register_se_simp: Any,
    hub: Hub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler.put(id="simp-cant", text=json.dumps({"ops": _cantilever_ops()}))
    resp = handler.edit(id="simp-cant", ops=[_simp_op()])
    # the op validated, echoed its choices, and enqueued — nothing solved yet
    assert "queued a se_simp job" in resp.body
    assert "build_dir 'z+' (default: largest face" in resp.body
    assert "12x6x6 grid" in resp.body
    assert "enqueued" in resp.body
    tree = _load(handler, "simp-cant")
    assert tree.blocks["beam"].bound_kind is None
    assert tree.blocks["beam"].mode is None
    ref = store.get_ref(kind="se", id="simp-cant")
    assert ref is not None
    params = _job_params(store, ref.id)
    assert len(params) == 1
    assert params[0]["se_ref_id"] == ref.id and params[0]["block"] == "beam"
    assert params[0]["build_dir"] == "z+" and params[0]["build_dir_source"] == (
        "largest-face"
    )
    # a re-submit of the same problem collapses onto the in-flight job
    again = handler.edit(id="simp-cant", ops=[_simp_op()])
    assert "existing job" in again.body or "idem_key=" in again.body
    assert len(_job_params(store, ref.id)) == 1

    # the job body, in-process
    request = simp_bridge.SimpRequest.from_params(params[0])
    outcome = simp_bridge.run_simp(store, ref.id, request)
    assert outcome.cad_slug == "simp-cant-beam"
    assert "bound to new cad design 'simp-cant-beam'" in outcome.echo

    tree = _load(handler, "simp-cant")
    beam = tree.blocks["beam"]
    assert beam.bound_kind == "cad" and beam.bound == "simp-cant-beam"
    assert beam.mode == "fdm/pla"
    # the solved geometry carries its provenance (design-state-core item 4)
    geometry = beam.provenance["geometry"]
    assert geometry["source"] == "solver" and geometry["fidelity"] == "full_solve"
    assert geometry["solver_id"] == "simp/2"
    assert beam.build_frame == {
        "down": [0.0, 0.0, -1.0],
        "origin": "simp",
        "build_dir": "z+",
    }
    cad_ref = store.get_ref(kind="cad", id="simp-cant-beam")
    assert cad_ref is not None
    spec, _handles = store.cad_load(cad_ref.id)
    assert len(spec.nodes) == 1 and spec.nodes[0].op == "add"
    assert spec.nodes[0].config.startswith("field:")
    sha = spec.nodes[0].config[len("field:") :]
    header, fld = store.get_field(sha)
    assert header["provenance"]["source"] == "se_simp"
    assert header["provenance"]["build_dir"] == "z+"
    assert header["provenance"]["fieldops"] == FIELDOPS_VERSION
    assert fld.pitch == pytest.approx(_PITCH)
    density_path = tmp_path / f"{outcome.cad_slug}-density.3mf"
    with monkeypatch.context() as patch:
        patch.setattr("precis.handlers.cad.tempfile.gettempdir", lambda: str(tmp_path))
        response = CadHandler(hub=hub).get(id=outcome.cad_slug, view="density-3mf")
    assert "OrcaSlicer" in response.body
    assert str(density_path) in response.body
    with zipfile.ZipFile(density_path) as archive:
        settings = ElementTree.fromstring(
            archive.read("Metadata/model_settings.config")
        )
        assert len(settings.findall(".//part[@subtype='modifier_part']")) > 1
    # the run summary, on the se ref's meta under one key
    ref = store.get_ref(kind="se", id="simp-cant")
    assert ref is not None
    summary = ref.meta["simp"]["last"]
    assert summary["cad"] == "simp-cant-beam" and summary["field_sha"] == sha
    assert summary["grid"] == [12, 6, 6] and summary["active_elements"] == 432
    assert summary["engine"] == "simp/2" and len(summary["inputs_sha"]) == 64
    assert summary["fieldops"] == FIELDOPS_VERSION
    assert summary["compliance_last"] < summary["compliance_first"]
    assert summary["volume_fraction"] == pytest.approx(0.4, abs=0.05)
    assert summary["overhang_violation_count"] == 0
    assert summary["overhang_violations_field"] == 0
    assert summary["passive_elements"] > 0 and summary["load_nodes"] == 49
    assert summary["support_nodes"] == 49
    # scored under the design's envelope revision (design-state-core item 5)
    assert summary["envelope_revision"] == 0
    assert any("never a hard DRC" in n for n in summary["notes"])
    assert summary["ran_at"].endswith("+00:00")
    assert len(ref.meta["simp"]["runs"]) == 1
    # lineage: the cad design is derived-from the se design
    links = store.links_for(ref.id, direction="in", relation="derived-from")
    assert [lk.src_ref_id for lk in links] == [cad_ref.id]

    # view='print' verifies the declared frame, skips the search, and has
    # zero overhang findings
    report = se_printing.report_for(tree, "beam", cad_store_reader=store)
    assert report is not None and report.printed is not None
    assert report.candidates == []
    assert report.search_skipped is not None
    assert "build_dir 'z+' was baked in" in report.search_skipped
    assert "0 unsupported voxel(s)" in report.search_skipped
    assert report.chosen_down is not None
    assert np.allclose(report.chosen_down, [0.0, 0.0, -1.0])
    assert [f.rule for f in report.findings if f.rule == "overhang"] == []
    body = handler.get(id="simp-cant", view="print", args={"block": "beam"}).body
    assert "build frame (simp)" in body
    assert "orientation search skipped" in body
    summary_body = handler.get(id="simp-cant", view="print").body
    assert "orientation search skipped" in summary_body


def test_bind_lands_on_a_fresh_tree_and_refuses_when_the_inputs_changed(
    handler: SeHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The solve runs for minutes on a snapshot; the bind must neither
    clobber an edit made meanwhile (retire-all/reinsert-all would) nor
    bind a field solved for a block that has since changed."""
    handler.put(id="simp-race", text=json.dumps({"ops": _cantilever_ops()}))
    ref = store.get_ref(kind="se", id="simp-race")
    assert ref is not None
    snapshot = _load(handler, "simp-race")
    _e, request = simp_bridge.prepare_simp(snapshot, _simp_op())
    solve = simp_bridge.solve_simp(snapshot, request)

    # (a) an unrelated edit between snapshot and bind survives the bind
    handler.edit(
        id="simp-race",
        ops=[{"op": "add_block", "name": "stand", "envelope": "box:w0.01d0.01h0.01"}],
    )
    outcome = simp_bridge.realize_simp(store, ref.id, request, solve)
    tree = _load(handler, "simp-race")
    assert set(tree.blocks) == {"beam", "stand"}
    assert tree.blocks["beam"].bound == outcome.cad_slug == "simp-race-beam"

    # (b) an edit to the solve's inputs makes the bind refuse, bind nothing,
    # retire the minted design and leave a discoverable failure marker
    snapshot = _load(handler, "simp-race")
    _e, request2 = simp_bridge.prepare_simp(snapshot, _simp_op(volfrac=0.3))
    solve2 = simp_bridge.solve_simp(snapshot, request2)
    handler.edit(
        id="simp-race",
        ops=[{"op": "set_load", "block": "beam", "force": [0.0, 0.0, -20.0]}],
    )
    with pytest.raises(simp_bridge.SimpStale, match="design changed while solving"):
        simp_bridge.realize_simp(store, ref.id, request2, solve2)
    tree = _load(handler, "simp-race")
    assert tree.blocks["beam"].bound == "simp-race-beam"  # unchanged
    assert tree.blocks["beam"].objectives["force"] == [0.0, 0.0, -20.0]  # kept
    assert store.get_ref(kind="cad", id="simp-race-beam-2") is None  # no orphan
    ref = store.get_ref(kind="se", id="simp-race")
    assert ref is not None
    assert ref.meta["simp"]["last"]["cad"] == "simp-race-beam"
    assert "failed" not in ref.meta["simp"]  # the pre-mint check caught it
    assert len(ref.meta["simp"]["runs"]) == 1

    # (c) the same, past the pre-mint check: the design changes after the
    # cad design was minted — the locked check refuses, the design is
    # retired and meta.simp.failed names it
    snapshot = _load(handler, "simp-race")
    _e, request3 = simp_bridge.prepare_simp(snapshot, _simp_op(volfrac=0.3))
    solve3 = simp_bridge.solve_simp(snapshot, request3)
    real_slug = simp_bridge._unique_cad_slug

    def _racing_slug(st: Store, base: str) -> tuple[str, str | None]:
        # runs after the pre-mint check and before the lock is taken — the
        # window a concurrent edit can still slip into
        handler.edit(
            id="simp-race",
            ops=[{"op": "set_load", "block": "beam", "force": [0.0, 0.0, -30.0]}],
        )
        return real_slug(st, base)

    monkeypatch.setattr(simp_bridge, "_unique_cad_slug", _racing_slug)
    with pytest.raises(simp_bridge.SimpStale, match="at bind time"):
        simp_bridge.realize_simp(store, ref.id, request3, solve3)
    monkeypatch.setattr(simp_bridge, "_unique_cad_slug", real_slug)
    assert store.get_ref(kind="cad", id="simp-race-beam-2") is None  # retired
    assert store.get_ref(kind="cad", id="simp-race-beam-2", include_deleted=True)
    ref = store.get_ref(kind="se", id="simp-race")
    assert ref is not None
    failed = ref.meta["simp"]["failed"]
    assert failed["cad"] == "simp-race-beam-2" and failed["retired"] is True
    assert "design changed while solving" in failed["reason"]
    assert ref.meta["simp"]["last"]["cad"] == "simp-race-beam"
    assert _load(handler, "simp-race").blocks["beam"].bound == "simp-race-beam"


def test_tree_mutation_holds_the_per_ref_advisory_lock(
    handler: SeHandler, store: Store
) -> None:
    handler.put(id="simp-lock", text=json.dumps({"ops": _cantilever_ops()}))
    ref = store.get_ref(kind="se", id="simp-lock")
    assert ref is not None

    def _try_lock() -> bool:
        with store.pool.connection() as other:
            row = other.execute(
                "SELECT pg_try_advisory_xact_lock(%s, %s)",
                (persist.TREE_LOCK_NAMESPACE, ref.id),
            ).fetchone()
            assert row is not None
            return bool(row[0])

    assert _try_lock() is True
    with persist.tree_mutation(store, ref.id):
        assert _try_lock() is False  # held by the mutation's transaction
    assert _try_lock() is True  # released with the commit


def test_idem_key_follows_a_moved_load_port(
    handler: SeHandler, store: Store, register_se_simp: Any
) -> None:
    ops = [
        *_cantilever_ops(),
        {
            "op": "add_port",
            "block": "beam",
            "name": "tip",
            "pose": "[0.024 0.006 0.006] m",
        },
    ]
    handler.put(id="simp-idem", text=json.dumps({"ops": ops}))
    ref = store.get_ref(kind="se", id="simp-idem")
    assert ref is not None
    tree = _load(handler, "simp-idem")
    _e, req = simp_bridge.prepare_simp(tree, _simp_op(load_at="tip"))
    before = simp_bridge.inputs_sha(tree, req)
    handler.edit(id="simp-idem", ops=[_simp_op(load_at="tip")])
    assert len(_job_params(store, ref.id)) == 1
    # the same problem again dedupes onto the in-flight job
    handler.edit(id="simp-idem", ops=[_simp_op(load_at="tip")])
    assert len(_job_params(store, ref.id)) == 1
    # move the port the load sits on: a different problem, a fresh job
    handler.edit(
        id="simp-idem",
        ops=[
            {
                "op": "set_port_pose",
                "block": "beam",
                "name": "tip",
                "pose": "[0.024 0.006 0.010] m",
            }
        ],
    )
    tree = _load(handler, "simp-idem")
    assert simp_bridge.inputs_sha(tree, req) != before
    handler.edit(id="simp-idem", ops=[_simp_op(load_at="tip")])
    assert len(_job_params(store, ref.id)) == 2
    # a vanished block hashes to nothing (the bind-time "no longer exists")
    assert simp_bridge.inputs_sha(tree, replace(req, block="nope")) is None


def test_enqueue_failure_is_reported_not_raised(
    handler: SeHandler, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """job.put fails (injected — whether ``se_simp`` is registered depends
    on the venv, so the refusal cannot be left to the registry). The tree
    edits in the same call must still land, and the response must say the
    solve was NOT queued."""
    handler.put(id="simp-noq", text=json.dumps({"ops": _cantilever_ops()}))
    job_handler = handler.hub.sibling("job")

    def _refuse(**_: Any) -> None:
        raise BadInput("job_type 'se_simp' refused (injected)")

    monkeypatch.setattr(job_handler, "put", _refuse)
    resp = handler.edit(
        id="simp-noq",
        ops=[
            {"op": "add_block", "name": "extra", "envelope": "box:w0.01d0.01h0.01"},
            _simp_op(),
        ],
    )
    assert "simp solve NOT queued for 'beam'" in resp.body
    assert "tree edits in this call were saved" in resp.body
    tree = _load(handler, "simp-noq")
    assert "extra" in tree.blocks
    assert tree.blocks["beam"].bound_kind is None


def test_re_realize_mints_a_sibling_and_leaves_the_first_in_place(
    handler: SeHandler, store: Store
) -> None:
    handler.put(id="simp-twice", text=json.dumps({"ops": _cantilever_ops()}))
    ref = store.get_ref(kind="se", id="simp-twice")
    assert ref is not None
    tree = _load(handler, "simp-twice")
    _echo, request = simp_bridge.prepare_simp(tree, _simp_op())
    first = simp_bridge.run_simp(store, ref.id, request)
    assert first.cad_slug == "simp-twice-beam"
    # the second realize goes through the op again: a cad-bound block is
    # accepted (a component-bound one would not be), and the job mints a
    # sibling with the collision suffix
    tree = _load(handler, "simp-twice")
    _echo, request2 = simp_bridge.prepare_simp(tree, _simp_op(volfrac=0.3))
    second = simp_bridge.run_simp(store, ref.id, request2)
    assert second.cad_slug == "simp-twice-beam-2"
    assert "previous realization 'simp-twice-beam' left in place" in second.echo
    assert "was already taken" in second.echo

    tree = _load(handler, "simp-twice")
    assert tree.blocks["beam"].bound == "simp-twice-beam-2"
    old = store.get_ref(kind="cad", id="simp-twice-beam")
    new = store.get_ref(kind="cad", id="simp-twice-beam-2")
    assert old is not None and new is not None
    old_spec, _h = store.cad_load(old.id)
    assert old_spec.nodes[0].config.startswith("field:")  # untouched
    ref = store.get_ref(kind="se", id="simp-twice")
    assert ref is not None
    runs = ref.meta["simp"]["runs"]
    assert [r["cad"] for r in runs] == ["simp-twice-beam", "simp-twice-beam-2"]
    assert runs[1]["previous_cad"] == "simp-twice-beam"
    assert ref.meta["simp"]["last"]["volfrac"] == pytest.approx(0.3)
    links = store.links_for(ref.id, direction="in", relation="derived-from")
    assert sorted(lk.src_ref_id for lk in links) == sorted([old.id, new.id])


# ---------------------------------------------------------------------------
# refusals (all at op time, against the in-memory tree)
# ---------------------------------------------------------------------------


def test_refuses_a_block_without_loads_or_supports(handler: SeHandler) -> None:
    handler.put(
        id="simp-noload",
        text=json.dumps({"ops": _cantilever_ops(load=False, fixed=False)}),
    )
    with pytest.raises(BadInput, match="no load .* and no support") as exc:
        handler.edit(id="simp-noload", ops=[_simp_op()])
    assert "set_load(block='beam', force=" in str(exc.value)
    handler.put(id="simp-nofix", text=json.dumps({"ops": _cantilever_ops(fixed=False)}))
    with pytest.raises(BadInput, match="declares no support"):
        handler.edit(id="simp-nofix", ops=[_simp_op()])
    # nothing was enqueued or bound
    assert _load(handler, "simp-noload").blocks["beam"].bound_kind is None


def test_refuses_without_pitch_when_the_house_figure_is_null() -> None:
    tree = _tree(_cantilever_ops())
    op = _simp_op()
    del op["pitch"]
    with pytest.raises(simp_bridge.SimpBridgeError, match="simp_pitch") as exc:
        simp_bridge.prepare_simp(tree, op)
    assert "pass pitch=" in str(exc.value)
    # a per-block override (millimetres, the capability's unit) fills the
    # gap through the ordinary resolver — no default in code
    apply_ops(
        tree,
        [
            {"op": "set_mode", "block": "beam", "mode": "fdm/pla"},
            {
                "op": "set_process_override",
                "block": "beam",
                "field": "simp_pitch",
                "value": 3.0,
            },
        ],
    )
    _echo, request = simp_bridge.prepare_simp(tree, op)
    assert request.pitch == pytest.approx(0.003)


@pytest.mark.parametrize("bad", [None, 0, 1, 1.5, -0.2, "lots"])
def test_volfrac_validation(bad: Any) -> None:
    tree = _tree(_cantilever_ops())
    op = _simp_op()
    if bad is None:
        del op["volfrac"]
    else:
        op["volfrac"] = bad
    with pytest.raises(simp_bridge.SimpBridgeError, match="volfrac"):
        simp_bridge.prepare_simp(tree, op)


def test_token_and_option_refusals() -> None:
    tree = _tree(_cantilever_ops())
    with pytest.raises(simp_bridge.SimpBridgeError, match="build_dir must be one of"):
        simp_bridge.prepare_simp(tree, _simp_op(build_dir="up"))
    with pytest.raises(simp_bridge.SimpBridgeError, match="neither an axis face"):
        simp_bridge.prepare_simp(tree, _simp_op(load_at="tip"))
    with pytest.raises(simp_bridge.SimpBridgeError, match="needs fixed_at="):
        simp_bridge.prepare_simp(tree, _simp_op(fixed_at=None))
    with pytest.raises(simp_bridge.SimpBridgeError, match="both name 'x\\+'"):
        simp_bridge.prepare_simp(tree, _simp_op(fixed_at="x+"))
    with pytest.raises(simp_bridge.SimpBridgeError, match="round= is open\\+close"):
        simp_bridge.prepare_simp(tree, _simp_op(round=0.002, open=0.002))
    with pytest.raises(simp_bridge.SimpBridgeError, match="below half the pitch"):
        simp_bridge.prepare_simp(tree, _simp_op(close=0.0001))
    with pytest.raises(
        simp_bridge.SimpBridgeError, match="max_iter must lie in 1..300"
    ):
        simp_bridge.prepare_simp(tree, _simp_op(max_iter=1000))
    with pytest.raises(simp_bridge.SimpBridgeError, match="above the 500000 budget"):
        simp_bridge.prepare_simp(tree, _simp_op(pitch=1e-5))
    with pytest.raises(simp_bridge.SimpBridgeError, match="no envelope"):
        simp_bridge.prepare_simp(
            _tree([{"op": "add_block", "name": "beam"}]), _simp_op()
        )
    # a port without a pose is refused, never guessed
    apply_ops(tree, [{"op": "add_port", "block": "beam", "name": "tip"}])
    with pytest.raises(simp_bridge.SimpBridgeError, match="has no pose"):
        simp_bridge.prepare_simp(tree, _simp_op(load_at="tip"))
    # a load along an axis the support leaves free is a mechanism
    apply_ops(tree, [{"op": "set_load", "block": "beam", "fixed": ["x", "y"]}])
    with pytest.raises(simp_bridge.SimpBridgeError, match="fixed in xy only"):
        simp_bridge.prepare_simp(tree, _simp_op())


def test_unknown_strategy_and_component_bound_block_are_refused(
    handler: SeHandler,
) -> None:
    handler.put(id="simp-strat", text=json.dumps({"ops": _cantilever_ops()}))
    with pytest.raises(BadInput, match="unknown strategy 'magic'"):
        handler.edit(id="simp-strat", ops=[_simp_op(strategy="magic")])
    handler.edit(
        id="simp-strat",
        ops=[
            {
                "op": "set_binding",
                "block": "beam",
                "kind": "component",
                "design": "some-bought-thing",
            }
        ],
    )
    with pytest.raises(BadInput, match="bound to a component"):
        handler.edit(id="simp-strat", ops=[_simp_op()])


def test_default_strategy_is_the_analytic_seed(handler: SeHandler) -> None:
    """``strategy`` absent → the envelope seed, byte-for-byte the old op."""
    handler.put(id="simp-default", text=json.dumps({"ops": _cantilever_ops()}))
    resp = handler.edit(
        id="simp-default", ops=[{"op": "realize", "block": "beam", "mode": "fdm/pla"}]
    )
    assert "bound to new cad design 'simp-default-beam'" in resp.body
    assert "se_simp" not in resp.body
    tree = _load(handler, "simp-default")
    assert tree.blocks["beam"].bound == "simp-default-beam"
    assert tree.blocks["beam"].build_frame is None


# ---------------------------------------------------------------------------
# the pure solve: morphology, build-direction permutation, port placement
# ---------------------------------------------------------------------------


def _volume(fld: Any) -> float:
    return float(np.count_nonzero(np.asarray(fld.grid) <= 0.0)) * fld.pitch**3


def test_morphology_moves_the_volume_the_expected_way() -> None:
    tree = _tree(_cantilever_ops())
    # volfrac 0.6 so the coarse field has something thicker than 3 voxels
    # left after the open below (at 0.4 a 0.75-pitch open erases the whole
    # body — which is then a refusal, tested separately)
    _e, plain = simp_bridge.prepare_simp(tree, _simp_op(volfrac=0.6))
    _e, closed = simp_bridge.prepare_simp(tree, _simp_op(volfrac=0.6, close=_PITCH))
    _e, opened = simp_bridge.prepare_simp(
        tree, _simp_op(volfrac=0.6, open=0.5 * _PITCH)
    )
    _e, severing = simp_bridge.prepare_simp(
        tree, _simp_op(volfrac=0.6, open=0.75 * _PITCH)
    )
    base = simp_bridge.solve_simp(tree, plain)
    v0 = _volume(base.field)
    assert base.summary["morphology"] == {}
    assert base.summary["fieldops"] == FIELDOPS_VERSION
    res_c = simp_bridge.solve_simp(tree, closed)
    res_o = simp_bridge.solve_simp(tree, opened)
    # closing fills necks/concave steps: never less material
    assert _volume(res_c.field) > v0
    assert res_c.summary["morphology"]["close_m"] == pytest.approx(_PITCH)
    assert res_c.summary["morphology"]["fieldops"] == FIELDOPS_VERSION
    assert (
        res_c.summary["morphology"]["volume_after_m3"]
        > (res_c.summary["morphology"]["volume_before_m3"])
    )
    # an opening never adds material (gr464340: at half a pitch it used to
    # be a pure dilation); at r = pitch/2 nothing on this grid is thinner
    # than 2r, so the body comes back unchanged
    assert _volume(res_o.field) <= v0
    assert res_o.summary["morphology"]["open_m"] == pytest.approx(0.5 * _PITCH)
    # gr464343: a 0.75-pitch open erases the loaded face of this coarse
    # cantilever — refused, not bound with a warning
    with pytest.raises(
        simp_bridge.SimpBridgeError, match="no material is left under load_at"
    ):
        simp_bridge.solve_simp(tree, severing)
    # the same solve underneath (the density is deterministic)
    assert res_c.summary["compliance_last"] == pytest.approx(
        base.summary["compliance_last"]
    )
    # an open that erases the whole body is a refusal, not an empty design
    _e, gone = simp_bridge.prepare_simp(tree, _simp_op(open=0.75 * _PITCH))
    with pytest.raises(simp_bridge.SimpBridgeError, match="erased the whole body"):
        simp_bridge.solve_simp(tree, gone)


def test_a_morphology_that_cuts_the_load_from_the_support_is_refused() -> None:
    """gr464343: on prod an open= erased the loaded tip and the result was
    bound anyway. The check compares the field before and after the
    morphology: losing the material under the load or the support, or the
    connected piece joining them, is a refusal; what the raw solve already
    lacked is not judged."""
    shape = (12, 4, 4)
    load = np.zeros(shape, dtype=bool)
    load[-1] = True
    fixed = np.zeros(shape, dtype=bool)
    fixed[0] = True
    origin = (0.5 * _PITCH,) * 3

    def field(occ: np.ndarray) -> Any:
        return fieldops.from_density(
            occ.astype(float), 0.5, pitch=_PITCH, origin=origin
        )

    whole = field(np.ones(shape, dtype=bool))
    simp_bridge._check_load_path(whole, whole, origin, _PITCH, load, fixed, findings=[])

    occ = np.ones(shape, dtype=bool)
    occ[8:] = False
    tip_gone = field(occ)
    with pytest.raises(
        simp_bridge.SimpBridgeError, match="no material is left under load_at"
    ):
        simp_bridge._check_load_path(
            whole, tip_gone, origin, _PITCH, load, fixed, findings=["a piece vanished"]
        )
    # a raw solve that already had no material under the load is not judged
    simp_bridge._check_load_path(
        tip_gone, tip_gone, origin, _PITCH, load, fixed, findings=[]
    )

    occ = np.ones(shape, dtype=bool)
    occ[6] = False
    with pytest.raises(simp_bridge.SimpBridgeError, match="now separate pieces"):
        simp_bridge._check_load_path(
            whole, field(occ), origin, _PITCH, load, fixed, findings=[]
        )


@pytest.mark.parametrize("build_dir", ["x+", "x-", "y+", "y-", "z-"])
def test_any_build_direction_is_self_supporting_in_its_own_frame(
    build_dir: str,
) -> None:
    tree = _tree(_cantilever_ops())
    _e, req = simp_bridge.prepare_simp(tree, _simp_op(build_dir=build_dir, max_iter=8))
    assert req.build_dir_source == "given"
    solve = simp_bridge.solve_simp(tree, req)
    density = solve.result.density
    # the engine solved in its own +z frame; the field comes back in the
    # block frame with the block's grid shape
    assert solve.field.shape == tuple(n + 4 for n in (12, 6, 6))
    assert solve.summary["grid"] == [12, 6, 6]
    assert solve.summary["overhang_violation_count"] == 0
    assert solve.summary["overhang_violations_field"] == 0
    frame = simp_bridge._BuildFrame.for_dir(build_dir)
    # round trip of the permutation is exact
    back = frame.backward_array(density)
    assert np.array_equal(frame.forward_array(back), density)
    axis = "xyz".index(build_dir[0])
    expected_down = [0.0, 0.0, 0.0]
    expected_down[axis] = 1.0 if build_dir[1] == "-" else -1.0
    assert frame.down_local() == expected_down


def test_port_placed_load_uses_the_nearest_active_element() -> None:
    tree = _tree(
        [
            *_cantilever_ops(),
            {
                "op": "add_port",
                "block": "beam",
                "name": "tip",
                "pose": "[0.024 0.006 0.006] m",
            },
        ]
    )
    _e, req = simp_bridge.prepare_simp(tree, _simp_op(load_at="tip", max_iter=5))
    solve = simp_bridge.solve_simp(tree, req)
    assert solve.summary["load_nodes"] == 8
    assert solve.summary["load_at"] == "tip"
    assert solve.summary["support_nodes"] == 49
    # the summary carries the local-frame force it actually applied
    assert solve.summary["force_local_n"] == [0.0, 0.0, -10.0]


def test_request_round_trips_through_job_params() -> None:
    tree = _tree(_cantilever_ops())
    _e, req = simp_bridge.prepare_simp(tree, _simp_op(close=0.002, build_dir="y+"))
    params = req.to_params()
    assert set(params) <= set(simp_job.PARAMS_SCHEMA["properties"])
    assert simp_bridge.SimpRequest.from_params(params) == req
    assert simp_job.SPEC.name == "se_simp"
    assert simp_job.SPEC.compatible_executors == frozenset({"job_inproc"})
    _e, member = simp_bridge.prepare_simp(tree, _simp_op(min_member=0.009))
    assert simp_bridge.SimpRequest.from_params(member.to_params()) == member


# --------------------------------------------------------------------------
# min_member (se-machine-design O2) and its default rounding (O3)
# --------------------------------------------------------------------------


def test_min_member_guards_the_pitch_and_widens_the_filter() -> None:
    tree = _tree(_cantilever_ops())
    # 2 mm pitch: a 5 mm member is under three elements across
    with pytest.raises(simp_bridge.SimpBridgeError, match="coarser than min_member/3"):
        simp_bridge.prepare_simp(tree, _simp_op(min_member=0.005))
    echo, req = simp_bridge.prepare_simp(tree, _simp_op(min_member=0.009))
    assert req.min_member == pytest.approx(0.009)
    assert req.rmin() == pytest.approx(2.25)  # 9 mm / (2 x 2 mm)
    assert "min_member 0.009 m (filter radius 2.25 elements)" in echo
    # exactly three elements across is allowed; the filter never drops
    # below the engine's own 1.5 elements
    _e, tight = simp_bridge.prepare_simp(tree, _simp_op(min_member=0.006))
    assert tight.rmin() == pytest.approx(simp_bridge.BASE_RMIN)
    # no min_member anywhere: today's 1.5-element filter, no rounding
    _e, plain = simp_bridge.prepare_simp(tree, _simp_op())
    assert plain.min_member is None and plain.round_r is None
    assert plain.rmin() == simp_bridge.BASE_RMIN


def test_min_member_defaults_round_to_a_third_unless_the_caller_chose() -> None:
    tree = _tree(_cantilever_ops())
    echo, req = simp_bridge.prepare_simp(tree, _simp_op(min_member=0.009))
    assert req.round_r == pytest.approx(0.003)
    assert req.round_source == "min_member/3"
    assert "round 0.003 m (default min_member/3; round=0 opts out)" in echo
    _e, off = simp_bridge.prepare_simp(tree, _simp_op(min_member=0.009, round=0))
    assert off.round_r is None and off.round_source == "off"
    _e, given = simp_bridge.prepare_simp(tree, _simp_op(min_member=0.009, round=0.004))
    assert given.round_r == pytest.approx(0.004) and given.round_source == "given"
    _e, closed = simp_bridge.prepare_simp(tree, _simp_op(min_member=0.009, close=0.002))
    assert closed.round_r is None and closed.close_r == pytest.approx(0.002)
    with pytest.raises(simp_bridge.SimpBridgeError, match="not both"):
        simp_bridge.prepare_simp(tree, _simp_op(round=0.003, open=0.002))
    # round=0 only switches the default off; an explicit open still runs
    _e, opened = simp_bridge.prepare_simp(
        tree, _simp_op(min_member=0.009, round=0, open=0.002)
    )
    assert opened.round_r is None and opened.open_r == pytest.approx(0.002)


def test_min_member_reads_the_house_figure_through_the_resolver() -> None:
    tree = _tree(_cantilever_ops())
    apply_ops(
        tree,
        [
            {"op": "set_mode", "block": "beam", "mode": "fdm/pla"},
            {
                "op": "set_process_override",
                "block": "beam",
                "field": "min_member",
                "value": 9.0,
            },
        ],
    )
    _e, req = simp_bridge.prepare_simp(tree, _simp_op())
    assert req.min_member == pytest.approx(0.009)
    assert req.round_source == "min_member/3"


def test_the_solve_uses_the_min_member_filter_radius() -> None:
    tree = _tree(_cantilever_ops())
    _e, req = simp_bridge.prepare_simp(tree, _simp_op(min_member=0.009, round=0))
    solve = simp_bridge.solve_simp(tree, req)
    assert solve.summary["min_member_m"] == pytest.approx(0.009)
    assert solve.summary["rmin_elements"] == pytest.approx(2.25)
    assert solve.summary["morphology"] == {}
    assert any("radius rmin=2.25 elements" in n for n in solve.summary["notes"])


# --------------------------------------------------------------------------
# gr495400: the boundary pitch (pitch == min_member/3), the clamped default
# round, the enqueue-time refusal, and iteration progress
# --------------------------------------------------------------------------

_BPITCH = 0.001
_BENVELOPE = "box:w0.012d0.006h0.006"  # 12 x 6 x 6 = 432 elements at 1 mm


def _boundary_ops() -> list[dict[str, Any]]:
    return [
        {"op": "add_block", "name": "beam", "envelope": _BENVELOPE},
        {
            "op": "set_load",
            "block": "beam",
            "force": [0.0, 0.0, -10.0],
            "fixed": True,
        },
    ]


def _boundary_simp_op(**overrides: Any) -> dict[str, Any]:
    """The gr495400 shape, scaled down: ``pitch == min_member / 3`` exactly
    — the boundary where the filter adds nothing and the default
    ``round = min_member / 3`` costs one voxel."""
    op: dict[str, Any] = {
        "op": "realize",
        "strategy": "simp",
        "block": "beam",
        "mode": "fdm/pla",
        "pitch": _BPITCH,
        "volfrac": 0.3,
        "load_at": "x+",
        "fixed_at": "x-",
        "min_member": 0.003,
        "max_iter": 6,
    }
    op.update(overrides)
    return op


def test_boundary_round_clamps_and_explicit_radii_are_refused_at_enqueue() -> None:
    tree = _tree(_boundary_ops())
    # (b) the defaulted round (min_member/3 == pitch, the prod failure) is
    # clamped to half a pitch — the largest radius a one-voxel member
    # survives — and the echo says so
    echo, req = simp_bridge.prepare_simp(tree, _boundary_simp_op())
    assert req.round_r == pytest.approx(0.5 * _BPITCH)
    assert req.round_source == simp_bridge.ROUND_SOURCE_CLAMPED
    assert f"round {0.5 * _BPITCH:g} m" in echo and "clamped" in echo
    # (a) an explicit round or open above half a pitch is refused at op
    # time — before any solve — naming the value that stays connected
    for morph in ({"round": _BPITCH}, {"open": 0.75 * _BPITCH}):
        with pytest.raises(simp_bridge.SimpBridgeError) as exc:
            simp_bridge.prepare_simp(tree, _boundary_simp_op(**morph))
        assert "one voxel" in str(exc.value)
        assert exc.value.next is not None
        assert f"round={0.5 * _BPITCH:g}" in str(exc.value.next) or (
            f"open={0.5 * _BPITCH:g}" in str(exc.value.next)
        )
    # close is additive — it never erases, so the boundary rule ignores it
    _e, closed = simp_bridge.prepare_simp(tree, _boundary_simp_op(close=_BPITCH))
    assert closed.close_r == pytest.approx(_BPITCH) and closed.round_r is None
    # (d) the named round validates and the echo is explicit about it
    echo2, req2 = simp_bridge.prepare_simp(tree, _boundary_simp_op(round=0.5 * _BPITCH))
    assert req2.round_r == pytest.approx(0.5 * _BPITCH)
    assert f"round {0.5 * _BPITCH:g} m (given)" in echo2
    # a pitch finer than min_member/3 keeps the unclamped default
    echo3, fine = simp_bridge.prepare_simp(tree, _boundary_simp_op(pitch=0.0008))
    assert fine.round_r == pytest.approx(0.001)
    assert fine.round_source == "min_member/3"
    assert "clamped" not in echo3


def test_gr495400_shape_refused_at_put_names_a_working_round(
    handler: SeHandler, store: Store, register_se_simp: Any
) -> None:
    """(a) the prod repro at put: the failing shape is refused where prod
    spent ~30 min to be told; at the named round the same op enqueues,
    and the echo carries the explicit round= value (d)."""
    handler.put(id="simp-gr49", text=json.dumps({"ops": _boundary_ops()}))
    ref = store.get_ref(kind="se", id="simp-gr49")
    assert ref is not None
    with pytest.raises(BadInput, match="one voxel") as exc:
        handler.edit(id="simp-gr49", ops=[_boundary_simp_op(round=_BPITCH)])
    assert exc.value.next is not None
    assert "round=0.0005" in str(exc.value.next)
    assert _job_params(store, ref.id) == []  # nothing enqueued
    # at the named round the op validates, enqueues, and echoes round=
    resp = handler.edit(id="simp-gr49", ops=[_boundary_simp_op(round=0.5 * _BPITCH)])
    assert "round 0.0005 m (given)" in resp.body
    params = _job_params(store, ref.id)
    assert len(params) == 1
    assert params[0]["round"] == pytest.approx(0.5 * _BPITCH)
    assert params[0]["round_source"] == "given"


def test_the_clamped_and_named_rounds_survive_their_own_morphology(
    handler: SeHandler, store: Store
) -> None:
    """(a)+(b) end to end on the small grid: the clamped default and the
    named round both solve, keep the load path through the morphology
    and bind; (c) the per-iteration progress rode along."""
    handler.put(id="simp-gr49r", text=json.dumps({"ops": _boundary_ops()}))
    ref = store.get_ref(kind="se", id="simp-gr49r")
    assert ref is not None
    tree = _load(handler, "simp-gr49r")
    _e, clamped = simp_bridge.prepare_simp(tree, _boundary_simp_op())
    assert clamped.round_source == simp_bridge.ROUND_SOURCE_CLAMPED
    calls: list[tuple[int, int, float]] = []
    outcome = simp_bridge.run_simp(
        store,
        ref.id,
        clamped,
        progress=lambda k, n, c: calls.append((k, n, c)),
    )
    assert _load(handler, "simp-gr49r").blocks["beam"].bound == outcome.cad_slug
    ref = store.get_ref(kind="se", id="simp-gr49r")
    assert ref is not None
    summary = ref.meta["simp"]["last"]
    assert summary["morphology"]["round_source"] == simp_bridge.ROUND_SOURCE_CLAMPED
    assert summary["morphology"]["round_m"] == pytest.approx(0.5 * _BPITCH)
    # (c) one progress call per iteration, each carrying that iteration's
    # compliance (a short OC descent under the AM filter need not fall
    # monotonically — the long prod run's history oscillated too)
    assert [c[0] for c in calls] == list(range(1, len(calls) + 1))
    assert all(c[1] == 6 for c in calls)
    assert all(c[2] > 0.0 for c in calls)
    # the named round is equally safe ... and a re-realize binds a sibling
    tree = _load(handler, "simp-gr49r")
    _e, named = simp_bridge.prepare_simp(tree, _boundary_simp_op(round=0.5 * _BPITCH))
    second = simp_bridge.run_simp(store, ref.id, named)
    assert "bound to new cad design" in second.echo


def test_the_job_reports_bounded_iteration_progress(
    handler: SeHandler, store: Store
) -> None:
    """(c) the dispatch wiring: job_event chunks carry k/max_iter plus
    compliance, bounded to about PROGRESS_EVENT_MAX whatever max_iter."""
    # the throttle, pure
    emitted: list[tuple[str, str]] = []
    hook = simp_job.iteration_progress(lambda k, t: emitted.append((k, t)), "d.b", 150)
    for k in range(1, 151):
        hook(k, 150, float(k))
    assert len(emitted) <= simp_job.PROGRESS_EVENT_MAX + 3
    assert all(k == "job_event" for k, _t in emitted)
    assert "iteration 1/150" in emitted[0][1]
    assert "iteration 150/150" in emitted[-1][1]
    # the wired dispatch, on the small grid
    handler.put(id="simp-prog", text=json.dumps({"ops": _boundary_ops()}))
    ref = store.get_ref(kind="se", id="simp-prog")
    assert ref is not None
    tree = _load(handler, "simp-prog")
    _e, req = simp_bridge.prepare_simp(tree, _boundary_simp_op())
    params = {"se_ref_id": int(ref.id), "slug": str(ref.slug), **req.to_params()}
    events: list[tuple[str, Any]] = []
    ctx = DispatchContext(
        store=store,
        ref_id=999,
        title="simp",
        meta={"params": params},
        set_status=lambda s: events.append(("status", s)),
        append_chunk=lambda k, t: events.append((k, t)),
        set_meta=lambda **kw: None,
        record_failure=lambda r, **kw: events.append(("fail", r)),
        is_cancel_requested=lambda: False,
    )
    dispatch = simp_job.SPEC.dispatch
    assert dispatch is not None
    dispatch(ctx, simp_job.SPEC)
    assert not [t for k, t in events if k == "fail"]
    lines = [t for k, t in events if k == "job_event" and " iteration " in t]
    assert lines and all("simp-prog.beam" in t for t in lines)
    assert "iteration 1/6" in lines[0] and "compliance" in lines[0]
    assert "iteration 6/6" in lines[-1]
    assert ("status", "succeeded") in events


# --------------------------------------------------------------------------
# O5: declared flat faces — annotations={'boss': t} on a load_at/fixed_at
# port pins a passive slab normal to the port's declared axis face
# --------------------------------------------------------------------------

_BOSS_PORT = {
    "op": "add_port",
    "block": "beam",
    "name": "tip",
    "pose": "[0.012 0.0 0.006] m",
    "direction": [1.0, 0.0, 0.0],
    "annotations": {"boss": 0.004},
}

# the 24x12x12 mm box is x/y-centred (x runs -0.012..0.012), so tip sits
# on the x+ face; its nearest element (11, 2, 2) — 8 nodes touching a
# 2x3x3 patch — gives the boss slab x in {10, 11} (two layers for
# boss 0.004 at pitch 0.002) over y/z in {1..3}
_BOSS_CELLS = np.zeros((12, 6, 6), dtype=bool)
_BOSS_CELLS[10:12, 1:4, 1:4] = True
_PAD = 2  # fieldops' REDISTANCE_PAD: element (i,j,k) is field cell (i+2,...)


def _boss_ops(**port_overrides: Any) -> list[dict[str, Any]]:
    port = {**_BOSS_PORT, **port_overrides}
    if "annotations" in port_overrides:
        port["annotations"] = port_overrides["annotations"]
    return [*_cantilever_ops(), port]


def _slab_solid_in_field(fld: Any) -> bool:
    off = _PAD
    region = np.asarray(fld.grid)[off : off + 12, off : off + 6, off : off + 6]
    return bool(np.all(region[_BOSS_CELLS] <= 0.0))


def test_bossed_port_pins_a_solid_slab_at_its_declared_face() -> None:
    tree = _tree(_boss_ops())
    echo, req = simp_bridge.prepare_simp(tree, _simp_op(load_at="tip", max_iter=8))
    assert "boss 0.004 m on load_at port 'tip' (face x+, 2 layer(s))" in echo
    solve = simp_bridge.solve_simp(tree, req)
    # the declared patch is pinned at 1 in the design variables and stays
    # solid (>0.5 → inside the field's zero set) in the printed field
    assert np.all(solve.result.design_density[10:12, 1:4, 1:4] == 1.0)
    assert np.all(solve.result.density[10:12, 1:4, 1:4] > 0.5)
    assert _slab_solid_in_field(solve.field)
    # the run summary records what was pinned, and the slab counts passive
    (boss,) = solve.summary["bosses"]
    assert boss["port"] == "tip" and boss["at"] == "load_at"
    assert boss["face"] == "x+" and boss["layers"] == 2
    assert boss["thickness_m"] == pytest.approx(0.004)
    assert boss["elements"] == int(_BOSS_CELLS.sum())
    # passive = the port's patch (the slab, superset) + the x- face layer
    assert solve.summary["passive_elements"] == 18 + 36
    # the load path is intact — the solve still descends
    assert solve.summary["compliance_last"] < solve.summary["compliance_first"]


def test_boss_on_fixed_at_and_unit_string_form() -> None:
    tree = _tree(_boss_ops(annotations={"boss": "2 mm"}))
    _e, req = simp_bridge.prepare_simp(tree, _simp_op(fixed_at="tip", max_iter=5))
    assert "boss 0.002 m on fixed_at port 'tip' (face x+, 1 layer(s))" in _e
    solve = simp_bridge.solve_simp(tree, req)
    assert np.all(solve.result.design_density[11, 1:4, 1:4] == 1.0)
    assert np.all(solve.result.density[11, 1:4, 1:4] > 0.5)
    assert solve.summary["bosses"][0]["layers"] == 1


def test_boss_refusals_at_op_time() -> None:
    # a boss with no declared face direction is refused, with the fix named
    tree2 = _tree(
        [
            *_cantilever_ops(),
            {
                "op": "add_port",
                "block": "beam",
                "name": "tip",
                "pose": "[0.024 0.006 0.006] m",
                "annotations": {"boss": 0.004},
            },
        ]
    )
    with pytest.raises(simp_bridge.SimpBridgeError, match="no direction") as exc:
        simp_bridge.prepare_simp(tree2, _simp_op(load_at="tip"))
    assert "direction=" in str(exc.value.next)
    # a non-axis-aligned face refuses, never flattens to the nearest axis
    tree = _tree(_boss_ops(direction=[1.0, 1.0, 0.0]))
    with pytest.raises(simp_bridge.SimpBridgeError, match="not axis-aligned") as exc:
        simp_bridge.prepare_simp(tree, _simp_op(load_at="tip"))
    assert exc.value.next is not None
    # bad boss values
    for bad in (0.0, -0.001, "thick", "0.004", True):
        tree = _tree(_boss_ops(annotations={"boss": bad}))
        with pytest.raises(simp_bridge.SimpBridgeError):
            simp_bridge.prepare_simp(tree, _simp_op(load_at="tip"))
    # a boss on a port the op does not name is merely descriptive — no refusal
    tree = _tree(
        [
            *_cantilever_ops(),
            {
                "op": "add_port",
                "block": "beam",
                "name": "unused",
                "pose": "[0.0 0.006 0.006] m",
                "annotations": {"boss": "thick"},
            },
        ]
    )
    simp_bridge.prepare_simp(tree, _simp_op())


def test_boss_refusal_is_a_named_badinput_with_next(handler: SeHandler) -> None:
    ops = [
        *_cantilever_ops(),
        {
            "op": "add_port",
            "block": "beam",
            "name": "tip",
            "pose": "[0.024 0.006 0.006] m",
            "direction": [1.0, 1.0, 0.0],
            "annotations": {"boss": 0.004},
        },
    ]
    handler.put(id="simp-boss-bad", text=json.dumps({"ops": ops}))
    with pytest.raises(BadInput, match="not axis-aligned") as exc:
        handler.edit(id="simp-boss-bad", ops=[_simp_op(load_at="tip")])
    assert exc.value.next is not None


def test_boss_end_to_end_and_overhang_free(handler: SeHandler, store: Store) -> None:
    handler.put(id="simp-boss", text=json.dumps({"ops": _boss_ops()}))
    ref = store.get_ref(kind="se", id="simp-boss")
    assert ref is not None
    tree = _load(handler, "simp-boss")
    _e, req = simp_bridge.prepare_simp(tree, _simp_op(load_at="tip", max_iter=10))
    outcome = simp_bridge.run_simp(store, ref.id, req)
    summary = outcome.summary
    assert summary["bosses"][0]["elements"] == int(_BOSS_CELLS.sum())
    # the bound field is solid over the declared patch
    cad_ref = store.get_ref(kind="cad", id=outcome.cad_slug)
    assert cad_ref is not None
    spec, _h = store.cad_load(cad_ref.id)
    sha = spec.nodes[0].config[len("field:") :]
    _header, fld = store.get_field(sha)
    assert _slab_solid_in_field(fld)
    # zero overhang at the declared build_dir, patch included
    assert summary["overhang_violations_field"] == 0
    tree = _load(handler, "simp-boss")
    report = se_printing.report_for(tree, "beam", cad_store_reader=store)
    assert report is not None
    assert [f.rule for f in report.findings if f.rule == "overhang"] == []


def test_moving_or_rebossing_the_port_changes_the_inputs_hash() -> None:
    tree = _tree(_boss_ops())
    _e, req = simp_bridge.prepare_simp(tree, _simp_op(load_at="tip"))
    before = simp_bridge.inputs_sha(tree, req)
    # same port, same pose, different boss -> a different problem
    apply_ops(
        tree,
        [
            {"op": "remove_port", "block": "beam", "name": "tip"},
            {
                "op": "add_port",
                "block": "beam",
                "name": "tip",
                "pose": "[0.012 0.0 0.006] m",
                "direction": [1.0, 0.0, 0.0],
                "annotations": {"boss": 0.006},
            },
        ],
    )
    assert simp_bridge.inputs_sha(tree, req) != before
    # and moving the bossed port still changes the hash (the moved-load-port
    # rule, unchanged by the boss reading)
    apply_ops(
        tree,
        [
            {
                "op": "set_port_pose",
                "block": "beam",
                "name": "tip",
                "pose": "[0.012 0.0 0.010] m",
            }
        ],
    )
    assert simp_bridge.inputs_sha(tree, req) not in {
        before,
        simp_bridge.inputs_sha(_tree(_boss_ops()), req),
    }


def test_repin_bosses_restores_what_the_morphology_cut() -> None:
    shape = (12, 6, 6)
    pin = _BOSS_CELLS
    occ = np.ones(shape, dtype=bool)
    fld = fieldops.from_density(
        occ.astype(float), 0.5, pitch=_PITCH, origin=(0.5 * _PITCH,) * 3
    )
    # simulate open() having cut the slab's outer layer
    g = np.asarray(fld.grid).copy()
    g[_PAD + 11, _PAD + 1 : _PAD + 4, _PAD + 1 : _PAD + 4] = _PITCH
    cut_fld = fieldops.Field(grid=g, pitch=fld.pitch, origin=fld.origin, exact=False)
    findings: list[str] = []
    out = simp_bridge._repin_bosses(cut_fld, pin, (0.5 * _PITCH,) * 3, _PITCH, findings)
    assert _slab_solid_in_field(out)
    assert findings and "re-pinned" in findings[0]
    # nothing cut -> the field object is returned untouched
    same = simp_bridge._repin_bosses(fld, pin, (0.5 * _PITCH,) * 3, _PITCH, [])
    assert same is fld
