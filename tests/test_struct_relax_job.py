"""``struct_relax`` job_type — the cache↔relax seam.

Proves the seam end-to-end *without a cluster*: a stubbed container run (the
:data:`RUNNER` hook writes a fake ``result.json``) drives the dispatch, which
records the **run-cube** — and a subsequent ``StructureHandler`` relax of the
same geometry is then a zero-compute cache hit that writes back the relaxed
positions. Compute happens once, ever; everything after is a lookup.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from precis.dispatch import Hub
from precis.handlers.structure import StructureHandler
from precis.structure import cache as relax_cache
from precis.structure.export import _grouped, to_poscar
from precis.workers.executors._context import DispatchContext
from precis.workers.job_types import struct_relax

_PD = json.dumps(
    {
        "cell": {"a": 10.0, "b": 10.0, "c": 10.0, "pbc": [True, True, True]},
        "ops": [
            {"op": "add_atom", "element": "Pd", "frac": [0.0, 0.0, 0.0]},
            {"op": "add_atom", "element": "Pd", "frac": [0.26, 0.0, 0.0]},
        ],
    }
)


@pytest.fixture
def structure(store):
    return StructureHandler(hub=Hub(store=store))


def _poscar_labels(scene) -> list[str]:
    """Labels in the row order ``to_poscar`` emits (element-grouped)."""
    order, groups = _grouped(scene)
    return [a.label for el in order for a in groups[el]]


def _fake_ctx(
    store, params: dict[str, Any], *, reserved: dict[str, Any] | None = None
) -> tuple[DispatchContext, list]:
    events: list[tuple[str, Any]] = []
    meta: dict[str, Any] = {"params": params}
    if reserved is not None:
        meta["reserved"] = reserved
    ctx = DispatchContext(
        store=store,
        ref_id=999,
        title="relax",
        meta=meta,
        set_status=lambda s: events.append(("status", s)),
        append_chunk=lambda k, t: events.append((k, t)),
        set_meta=lambda **kw: events.append(("meta", kw)),
        record_failure=lambda r, **kw: events.append(("fail", {"reason": r, **kw})),
        is_cancel_requested=lambda: False,
    )
    return ctx, events


def _build_params(
    structure, ident: str = "pd_pair", fidelity: str = "gpaw"
) -> dict[str, Any]:
    """The job params the handler (Part B) will mint — built here directly.

    Defaults to the **container** rung: since gr346449 only a GPAW fidelity
    takes the ``precis-dft-run gpaw-relax`` argv, so a test that stubs
    :data:`RUNNER` must ask for a rung that actually routes there. The ``ml``
    rung runs in-process and is driven through :data:`ML_RUNNER` instead.
    """
    ref = structure.store.get_ref(kind="structure", id=ident)
    scene, _ = structure.store.structure_load(ref.id)
    return {
        "structure_ref_id": ref.id,
        "on_version": structure.store.structure_version(ref.id),
        "fidelity": fidelity,
        "model": "mace_mp",
        "steps": 200,
        "cache_key": relax_cache.run_cache_key(
            scene, fidelity=fidelity, model="mace_mp", params={"steps": 200}
        ),
        "structure_sha": relax_cache.structure_sha(scene),
        "order": relax_cache.canonical_order(scene),
        "poscar_labels": _poscar_labels(scene),
        "poscar": to_poscar(scene),
    }


def _relaxed_poscar(structure, ident: str, moved_to: float) -> str:
    """A POSCAR like the container would emit: aPd2 relaxed along x."""
    scene, _ = structure.store.structure_load(
        structure.store.get_ref(kind="structure", id=ident).id
    )
    scene.atoms["aPd2"].frac = np.array([moved_to, 0.0, 0.0])
    return to_poscar(scene)


def _no_stale_container(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the pre-clean presence check (gripe 310809, defect C) to report
    "nothing there" — so tests that aren't exercising the pre-clean guard
    itself don't pay a real (ssh-hopped) ``docker ps`` subprocess call."""
    monkeypatch.setattr(
        struct_relax, "_container_still_present", lambda *a, **kw: False
    )


def _stub_runner(relaxed_poscar: str, *, ok: bool = True, e_tot: float = -3.21):
    """A RUNNER that writes a fake result.json into out_dir (no cluster)."""

    def runner(argv, *, node, in_dir, out_dir, timeout=None):
        result = {
            "ok": ok,
            "scalars": {
                "E_tot": e_tot,
                "max_force": 0.04,
                "n_steps": 7,
                "converged": True,
            },
            "relaxed_poscar": relaxed_poscar,
            "curve": [0.5, 0.1, 0.04],
        }
        Path(out_dir, "result.json").write_text(json.dumps(result), encoding="utf-8")
        return 0, "SCF converged\n"

    return runner


def _stub_ml_runner(relaxed_poscar: str, *, e_tot: float = -3.21):
    """An ML_RUNNER that returns the container contract's result shape."""
    calls: list[dict[str, Any]] = []

    def runner(*, poscar, fidelity, model, steps, cell, timeout, fmax, device=None):
        calls.append(
            {
                "poscar": poscar,
                "fidelity": fidelity,
                "model": model,
                "steps": steps,
                "cell": cell,
                "timeout": timeout,
                "fmax": fmax,
                "device": device,
            }
        )
        return {
            "ok": True,
            "scalars": {
                "E_tot": e_tot,
                "max_force": 0.04,
                "max_disp": 0.2,
                "n_steps": 7,
                "converged": True,
            },
            "relaxed_poscar": relaxed_poscar,
            "curve": [0.5, 0.1, 0.04],
        }

    runner.calls = calls  # type: ignore[attr-defined]
    return runner


def _exploding_runner(*a: Any, **kw: Any):
    raise AssertionError("the container RUNNER must not be called for this rung")


def test_deferred_preflight_and_save_run_before_xtb(structure, monkeypatch):
    """gr524236: the claimed job owns preparation before any xTB compute."""
    import importlib

    from precis.structure import RelaxResult

    handler = importlib.import_module("precis.handlers.structure")
    monkeypatch.setenv("PRECIS_MLIP_NODES", "alpha")
    payload = json.loads(_PD)
    payload["cell"]["pbc"] = [False, False, False]
    structure.put(id="deferred_xtb", text=json.dumps(payload))
    ref = structure.store.get_ref(kind="structure", id="deferred_xtb")
    version = structure.store.structure_version(ref.id)
    structure.edit(id="deferred_xtb", ops=[{"op": "relax", "fidelity": "xtb"}])
    with structure.store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta FROM refs WHERE kind = 'job' AND parent_id = %s",
            (ref.id,),
        ).fetchone()
    params = row[0]["params"]
    assert params["input_scene"]
    assert structure.store.structure_version(ref.id) == version
    pending = structure.store.structure_runs(ref.id)
    assert len(pending) == 1 and pending[0]["status"] == "queued"
    phases = []

    def preflight(scene, mode, *, steps):
        phases.append("preflight")
        assert mode == "clean" and steps == 200
        scene.atoms["aPd2"].frac[0] = 0.27
        return RelaxResult("clean", True, 1, 0.1), None

    def gate(scene):
        phases.append("gate")
        assert scene.atoms["aPd2"].frac[0] == pytest.approx(0.27)
        return []

    original_save = structure.store.structure_save

    def save(**kwargs):
        phases.append("save")
        return original_save(**kwargs)

    def xtb(**kwargs):
        assert phases == ["preflight", "gate", "save"]
        phases.append("xtb")
        assert kwargs["fidelity"] == "xtb"
        scene, _ = structure.store.structure_load(ref.id)
        assert kwargs["poscar"] == to_poscar(scene)
        assert scene.atoms["aPd2"].frac[0] == pytest.approx(0.27)
        return _stub_ml_runner(kwargs["poscar"])(**kwargs)

    monkeypatch.setattr(handler, "_preflight_relax", preflight)
    monkeypatch.setattr(handler, "_run_preflight_gate", gate)
    monkeypatch.setattr(structure.store, "structure_save", save)
    monkeypatch.setattr(struct_relax, "ML_RUNNER", xtb)
    monkeypatch.setattr(struct_relax, "RUNNER", _exploding_runner)
    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)
    assert phases == ["preflight", "gate", "save", "xtb"]
    assert ("status", "succeeded") in events
    assert structure.store.structure_version(ref.id) == version + 1
    runs = structure.store.structure_runs(ref.id)
    assert {run["fidelity"] for run in runs} == {"clean", "xtb"}
    clean = [run for run in runs if run["fidelity"] == "clean"]
    assert len(clean) == 1 and clean[0]["id"] == pending[0]["id"]
    assert clean[0]["status"] == "succeeded" and clean[0]["n_steps"] == 1
    assert clean[0]["converged"]
    completed = structure.store.get_ref(kind="structure", id=ref.id).meta["last_relax"]
    assert completed["rung"] == "xtb" and completed["converged"]
    assert completed["energy"] == pytest.approx(-3.21)

    structure.edit(id="deferred_xtb", ops=[{"op": "relax", "fidelity": "xtb"}])
    last = structure.store.get_ref(kind="structure", id=ref.id).meta["last_relax"]
    assert last == completed
    queued = [
        run
        for run in structure.store.structure_runs(ref.id)
        if run["status"] == "queued"
    ]
    assert len(queued) == 1 and queued[0]["id"] != pending[0]["id"]
    assert queued[0]["fidelity"] == "clean" and not queued[0]["converged"]


def test_finished_relax_does_not_replace_newer_last_relax(structure, monkeypatch):
    """A late result belongs to its input version, never the current design."""
    import importlib

    from precis.structure import RelaxResult

    handler = importlib.import_module("precis.handlers.structure")
    structure.put(id="late_xtb", text=_PD)
    ref = structure.store.get_ref(kind="structure", id="late_xtb")
    params = _build_params(structure, ident="late_xtb", fidelity="xtb")
    params["model"] = "gfn2-xtb"
    scene, _ = structure.store.structure_load(ref.id)
    params["cache_key"] = relax_cache.run_cache_key(
        scene, fidelity="xtb", model="gfn2-xtb", params={"steps": 200}
    )
    monkeypatch.setattr(
        handler, "run_relax", lambda *args, **kwargs: RelaxResult("clean", True, 2, 0.1)
    )
    structure.edit(id="late_xtb", ops=[{"op": "relax", "fidelity": "clean"}])
    current = structure.store.get_ref(kind="structure", id=ref.id)
    assert current.meta["version"] > params["on_version"]
    latest = current.meta["last_relax"]
    assert latest["rung"] == "clean" and latest["n_steps"] == 2
    monkeypatch.setattr(struct_relax, "ML_RUNNER", _stub_ml_runner(params["poscar"]))
    monkeypatch.setattr(struct_relax, "RUNNER", _exploding_runner)
    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)
    assert ("status", "succeeded") in events
    after = structure.store.get_ref(kind="structure", id=ref.id)
    assert after.meta["last_relax"] == latest
    assert after.meta["version"] == current.meta["version"]
    result = structure.store.structure_runs(ref.id)[0]
    assert result["fidelity"] == "xtb" and result["on_version"] == params["on_version"]


def test_stale_queued_relax_marks_pending_run_failed(structure, monkeypatch):
    """Input refusal closes the queued audit row without claiming a preflight."""
    monkeypatch.setenv("PRECIS_MLIP_NODES", "alpha")
    structure.put(id="stale_queued_xtb", text=_PD)
    ref = structure.store.get_ref(kind="structure", id="stale_queued_xtb")
    structure.edit(id="stale_queued_xtb", ops=[{"op": "relax", "fidelity": "xtb"}])
    pending = structure.store.structure_runs(ref.id)[0]
    assert pending["status"] == "queued"
    with structure.store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta FROM refs WHERE kind = 'job' AND parent_id = %s", (ref.id,)
        ).fetchone()
    params = row[0]["params"]
    structure.edit(
        id="stale_queued_xtb",
        ops=[{"op": "add_atom", "element": "H", "frac": [0.5, 0.5, 0.5]}],
    )
    monkeypatch.setattr(struct_relax, "ML_RUNNER", _exploding_runner)
    monkeypatch.setattr(struct_relax, "RUNNER", _exploding_runner)
    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)
    failures = [event[1] for event in events if event[0] == "fail"]
    assert len(failures) == 1 and failures[0]["failure_class"] == "input"
    runs = structure.store.structure_runs(ref.id)
    assert len(runs) == 1 and runs[0]["id"] == pending["id"]
    assert runs[0]["status"] == "failed"
    assert not runs[0]["converged"] and runs[0]["n_steps"] == 0
    assert runs[0]["energy"] is None and runs[0]["forces"] is None


@pytest.mark.parametrize(
    ("error_type", "failure_class"),
    [("BadInput", "input"), ("Unsupported", "input"), ("RuntimeError", "infra")],
)
def test_deferred_preparation_failure_class(
    store, monkeypatch, error_type, failure_class
):
    """Invalid queued inputs are terminal input failures, not infrastructure."""
    from precis.errors import BadInput, Unsupported

    detail = "preparation rejected the queued structure"
    if error_type == "RuntimeError":
        error: Exception = RuntimeError(detail)
    else:
        cls = {"BadInput": BadInput, "Unsupported": Unsupported}[error_type]
        error = cls(detail, next="repair the structure before requesting relax again")

    def prepare(self, params, *, job_id=None):
        assert job_id == 999
        raise error

    monkeypatch.setattr(StructureHandler, "prepare_relax_job", prepare)
    monkeypatch.setattr(struct_relax, "ML_RUNNER", _exploding_runner)
    monkeypatch.setattr(struct_relax, "RUNNER", _exploding_runner)
    ctx, events = _fake_ctx(store, {"input_scene": {}})
    struct_relax._dispatch(ctx, struct_relax.SPEC)
    failures = [event[1] for event in events if event[0] == "fail"]
    assert len(failures) == 1
    assert failures[0]["failure_class"] == failure_class
    assert detail in failures[0]["reason"]
    assert ("status", "succeeded") not in events


@pytest.mark.parametrize("retry_kind", ["same-job", "different-job", "later-edit"])
def test_deferred_preparation_recovers_only_its_own_committed_revision(
    structure, monkeypatch, retry_kind
):
    """A crash after save resumes once; another job or later edit cannot adopt it."""
    import importlib
    from copy import deepcopy
    from dataclasses import replace

    from precis.structure import RelaxResult

    handler = importlib.import_module("precis.handlers.structure")
    monkeypatch.setenv("PRECIS_MLIP_NODES", "alpha")
    structure.put(id="recover_xtb", text=_PD)
    ref = structure.store.get_ref(kind="structure", id="recover_xtb")
    version = structure.store.structure_version(ref.id)
    structure.edit(id="recover_xtb", ops=[{"op": "relax", "fidelity": "xtb"}])
    with structure.store.pool.connection() as conn:
        row = conn.execute(
            "SELECT ref_id, meta FROM refs WHERE kind = 'job' AND parent_id = %s",
            (ref.id,),
        ).fetchone()
    job_id, params = row[0], row[1]["params"]

    def preflight(scene, mode, *, steps):
        scene.atoms["aPd2"].frac[0] = 0.27
        return RelaxResult("clean", True, 1, 0.1), None

    monkeypatch.setattr(handler, "_preflight_relax", preflight)
    monkeypatch.setattr(handler, "_run_preflight_gate", lambda scene: [])
    monkeypatch.setattr(struct_relax, "ML_RUNNER", _exploding_runner)
    monkeypatch.setattr(struct_relax, "RUNNER", _exploding_runner)

    def crash_after_save(**kwargs):
        assert "params" in kwargs and "input_scene" not in kwargs["params"]
        raise RuntimeError("crash before saving prepared job params")

    first, _ = _fake_ctx(structure.store, deepcopy(params))
    first = replace(first, ref_id=job_id, set_meta=crash_after_save)
    with pytest.raises(RuntimeError, match="crash before saving prepared job params"):
        struct_relax._dispatch(first, struct_relax.SPEC)
    assert structure.store.structure_version(ref.id) == version + 1
    assert "input_scene" in first.meta["params"]
    runs = structure.store.structure_runs(ref.id)
    assert len(runs) == 1 and runs[0]["fidelity"] == "clean"

    if retry_kind == "later-edit":
        structure.edit(
            id="recover_xtb",
            ops=[{"op": "add_atom", "element": "H", "frac": [0.5, 0.5, 0.5]}],
        )
    saved_version = structure.store.structure_version(ref.id)
    saved_scene, _ = structure.store.structure_load(ref.id)
    saved_poscar = to_poscar(saved_scene)

    def no_reprepare(*args, **kwargs):
        pytest.fail("a committed preparation must not run or save again")

    monkeypatch.setattr(handler, "_preflight_relax", no_reprepare)
    monkeypatch.setattr(handler, "_run_preflight_gate", no_reprepare)
    monkeypatch.setattr(structure.store, "structure_save", no_reprepare)
    backend = _stub_ml_runner(saved_poscar)
    monkeypatch.setattr(struct_relax, "ML_RUNNER", backend)
    retry, events = _fake_ctx(structure.store, deepcopy(params))
    retry = replace(retry, ref_id=job_id + (retry_kind == "different-job"))
    struct_relax._dispatch(retry, struct_relax.SPEC)

    if retry_kind == "same-job":
        assert ("status", "succeeded") in events
        assert len(backend.calls) == 1
        assert backend.calls[0]["fidelity"] == "xtb"
        assert backend.calls[0]["poscar"] == saved_poscar
    else:
        assert backend.calls == []
        failures = [event[1] for event in events if event[0] == "fail"]
        assert len(failures) == 1 and failures[0]["failure_class"] == "input"
        assert "stale" in failures[0]["reason"]
    assert structure.store.structure_version(ref.id) == saved_version
    after, _ = structure.store.structure_load(ref.id)
    assert to_poscar(after) == saved_poscar
    runs = structure.store.structure_runs(ref.id)
    assert sum(run["fidelity"] == "clean" for run in runs) == 1


def test_rejected_preflight_retry_preserves_completed_run_and_frames(
    structure, monkeypatch
):
    """A no-save preparation retry must not complete its clean audit row twice."""
    import importlib
    from copy import deepcopy
    from dataclasses import replace

    from precis.structure import RelaxResult

    handler = importlib.import_module("precis.handlers.structure")
    monkeypatch.setenv("PRECIS_MLIP_NODES", "alpha")
    structure.put(id="rejected_retry", text=_PD)
    ref = structure.store.get_ref(kind="structure", id="rejected_retry")
    version = structure.store.structure_version(ref.id)
    scene, _ = structure.store.structure_load(ref.id)
    original_poscar = to_poscar(scene)
    response = structure.edit(
        id="rejected_retry", ops=[{"op": "relax", "fidelity": "xtb"}]
    )
    job_id = response.ref_id
    assert job_id is not None
    job = structure.store.get_ref(kind="job", id=job_id)
    params = deepcopy(job.meta["params"])
    pending_id = structure.store.structure_runs(ref.id)[0]["id"]
    attempts = []

    def rejected_preflight(scene, mode, *, steps):
        attempts.append(mode)
        note = (
            "preflight repair rejected: validator errors increased; kept input geometry"
        )
        curve = [0.4, 0.2] if len(attempts) == 1 else [0.9, 0.8, 0.7]
        return RelaxResult(
            "clean", False, len(curve), 0.0, curve=curve, note=note
        ), note

    def crash_after_preparation(**kwargs):
        assert "params" in kwargs and "input_scene" not in kwargs["params"]
        raise RuntimeError("crash before saving prepared job params")

    monkeypatch.setattr(handler, "_preflight_relax", rejected_preflight)
    monkeypatch.setattr(handler, "_run_preflight_gate", lambda scene: [])
    monkeypatch.setattr(struct_relax, "ML_RUNNER", _exploding_runner)
    monkeypatch.setattr(struct_relax, "RUNNER", _exploding_runner)
    first, _ = _fake_ctx(structure.store, deepcopy(params))
    first = replace(first, ref_id=job_id, set_meta=crash_after_preparation)
    with pytest.raises(RuntimeError, match="crash before saving prepared job params"):
        struct_relax._dispatch(first, struct_relax.SPEC)
    assert structure.store.structure_version(ref.id) == version
    with structure.store.pool.connection() as conn:
        completed = conn.execute(
            "SELECT to_jsonb(r) FROM struct_runs r WHERE id = %s", (pending_id,)
        ).fetchone()[0]
        frames = conn.execute(
            "SELECT step, energy, max_force FROM struct_frames WHERE run_id = %s ORDER BY step",
            (pending_id,),
        ).fetchall()
    assert completed["status"] == "succeeded" and completed["n_steps"] == 2
    assert not completed["converged"] and len(frames) == 2

    backend = _stub_ml_runner(original_poscar)
    monkeypatch.setattr(struct_relax, "ML_RUNNER", backend)
    retry, events = _fake_ctx(structure.store, deepcopy(params))
    retry = replace(retry, ref_id=job_id)
    struct_relax._dispatch(retry, struct_relax.SPEC)
    assert ("status", "succeeded") in events
    assert len(backend.calls) == 1 and backend.calls[0]["poscar"] == original_poscar
    assert attempts == ["clean", "clean"]
    assert structure.store.structure_version(ref.id) == version
    clean = [
        r for r in structure.store.structure_runs(ref.id) if r["fidelity"] == "clean"
    ]
    assert len(clean) == 1 and clean[0]["id"] == pending_id
    with structure.store.pool.connection() as conn:
        after = conn.execute(
            "SELECT to_jsonb(r) FROM struct_runs r WHERE id = %s", (pending_id,)
        ).fetchone()[0]
        after_frames = conn.execute(
            "SELECT step, energy, max_force FROM struct_frames WHERE run_id = %s ORDER BY step",
            (pending_id,),
        ).fetchall()
    assert after == completed and after_frames == frames
    after_scene, _ = structure.store.structure_load(ref.id)
    assert to_poscar(after_scene) == original_poscar


def test_build_run_argv_docker_vs_podman():
    docker = struct_relax.build_run_argv(ref_id=7, in_dir="/i", out_dir="/o")
    assert docker[:5] == ["docker", "run", "--rm", "--name", "precis-job-7"]
    assert "--gpus" in docker and "all" in docker
    podman = struct_relax.build_run_argv(
        ref_id=7, in_dir="/i", out_dir="/o", container_cmd="podman"
    )
    assert "--device" in podman and "nvidia.com/gpu=all" in podman
    assert "--gpus" not in podman
    # CPU fallback omits the GPU flag entirely.
    cpu = struct_relax.build_run_argv(ref_id=7, in_dir="/i", out_dir="/o", gpus=0)
    assert "--gpus" not in cpu and "--device" not in cpu


def test_build_run_argv_binds_the_admitted_card():
    """td655172: a claim bound to card N fences the container to that one
    card — the admitted-card half of per-card headroom enforcement."""
    bound = struct_relax.build_run_argv(ref_id=7, in_dir="/i", out_dir="/o", gpu_card=1)
    assert "--gpus" in bound
    assert "device=1" in bound
    assert "all" not in bound
    podman = struct_relax.build_run_argv(
        ref_id=7, in_dir="/i", out_dir="/o", container_cmd="podman", gpu_card=0
    )
    assert "--device" in podman and "nvidia.com/gpu=0" in podman
    assert "nvidia.com/gpu=all" not in podman


def test_dispatch_binds_the_container_to_the_admitted_card(
    structure, tmp_path, monkeypatch
):
    """``meta.reserved.gpu_card`` from the claim reaches the container
    argv: a bound claim runs on the admitted card, not ``all``."""
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure)
    monkeypatch.setattr(struct_relax, "STAGER", lambda rid: _stage(tmp_path, rid))
    captured: list[list[str]] = []

    def runner(argv, *, node, in_dir, out_dir, timeout=None):
        captured.append(list(argv))
        return _stub_runner(_relaxed_poscar(structure, "pd_pair", 0.24))(
            argv, node=node, in_dir=in_dir, out_dir=out_dir, timeout=timeout
        )

    monkeypatch.setattr(struct_relax, "RUNNER", runner)
    _no_stale_container(monkeypatch)
    ctx, events = _fake_ctx(
        structure.store, params, reserved={"host": "dft-test-node", "gpu_card": 1}
    )
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    assert ("status", "succeeded") in events
    assert len(captured) == 1
    assert "device=1" in captured[0]
    assert "all" not in captured[0]


def test_dispatch_inproc_binds_the_admitted_device(structure, tmp_path, monkeypatch):
    """td655172 review, take two: the card binding rides the run itself —
    ``ML_RUNNER`` gets the admitted card as an explicit ``cuda:<i>``
    device, not a ``CUDA_VISIBLE_DEVICES`` pin that an initialized CUDA
    context or a cached calculator would ignore. Two back-to-back
    dispatches on different cards each see THEIR device — the
    re-dispatch regression the env pin shipped."""
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure, fidelity="ml")
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    seen: list[str | None] = []

    def runner(*, device=None, **kw):
        seen.append(device)
        return _stub_ml_runner(_relaxed_poscar(structure, "pd_pair", 0.24))(
            device=device, **kw
        )

    monkeypatch.setattr(struct_relax, "ML_RUNNER", runner)
    for card in (1, 0):
        ctx, events = _fake_ctx(
            structure.store,
            params,
            reserved={"host": "dft-test-node", "gpu_card": card},
        )
        struct_relax._dispatch(ctx, struct_relax.SPEC)
        assert ("status", "succeeded") in events

    assert seen == ["cuda:1", "cuda:0"]
    # The env pin is gone for good: no write, nothing to restore.
    assert os.environ.get("CUDA_VISIBLE_DEVICES") is None


def test_dispatch_inproc_unbound_leaves_the_device_default(
    structure, tmp_path, monkeypatch
):
    """No ``gpu_card`` stamp (scalar-admitted or token-only claim) →
    ``device=None`` — the backend's own default, the pre-binding
    behaviour."""
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure, fidelity="ml")
    seen: list[Any] = []

    def runner(*, device=None, **kw):
        seen.append(device)
        return _stub_ml_runner(_relaxed_poscar(structure, "pd_pair", 0.24))(
            device=device, **kw
        )

    monkeypatch.setattr(struct_relax, "ML_RUNNER", runner)
    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    assert ("status", "succeeded") in events
    assert seen == [None]


def test_ml_calculator_cache_keys_on_the_admitted_device(
    monkeypatch: pytest.MonkeyPatch,
):
    """``_ml_calculator`` must not re-serve a calculator built for another
    card: the device is part of the build kwargs AND the cache key, so a
    second card-bound claim constructs its own (td655172 review, take
    two — the env pin left ``(family, dispersion)``-keyed calculators
    parked on the first card)."""
    import importlib
    import sys
    import types

    relax_mod = importlib.import_module("precis.structure.relax")

    built: list[dict[str, Any]] = []
    fake_calcs = types.ModuleType("mace.calculators")

    def mace_mp(**kw):
        built.append(kw)
        return object()

    fake_pkg = types.ModuleType("mace")
    monkeypatch.setattr(fake_calcs, "mace_mp", mace_mp, raising=False)
    monkeypatch.setattr(fake_pkg, "calculators", fake_calcs, raising=False)
    monkeypatch.setitem(sys.modules, "mace", fake_pkg)
    monkeypatch.setitem(sys.modules, "mace.calculators", fake_calcs)
    relax_mod._cached_ml_calculator.cache_clear()
    try:
        on_zero = relax_mod._ml_calculator("mace_mp", device="cuda:0")
        on_one = relax_mod._ml_calculator("mace_mp", device="cuda:1")
        on_zero_again = relax_mod._ml_calculator("mace_mp", device="cuda:0")
        unbound = relax_mod._ml_calculator("mace_mp")
    finally:
        relax_mod._cached_ml_calculator.cache_clear()

    assert on_zero is on_zero_again
    assert on_zero is not on_one
    assert unbound is not on_zero and unbound is not on_one
    assert built == [
        {"default_dtype": "float64", "dispersion": False, "device": "cuda:0"},
        {"default_dtype": "float64", "dispersion": False, "device": "cuda:1"},
        {"default_dtype": "float64", "dispersion": False},
    ]


def test_dispatch_populates_the_run_cube(structure, tmp_path, monkeypatch):
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure)

    monkeypatch.setattr(struct_relax, "STAGER", lambda rid: _stage(tmp_path, rid))
    monkeypatch.setattr(
        struct_relax,
        "RUNNER",
        _stub_runner(_relaxed_poscar(structure, "pd_pair", 0.24)),
    )
    _no_stale_container(monkeypatch)
    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    assert ("status", "succeeded") in events
    # the run-cube now carries this cache_key + the relaxed geometry.
    hit = structure.store.structure_find_cached_run(params["cache_key"])
    assert hit is not None
    assert hit["converged"] is True
    assert hit["energy"] == pytest.approx(-3.21)
    assert hit["curve"] == [0.5, 0.1, 0.04]
    # final_geometry is in canonical order; aPd2 moved 0.26 → 0.24.
    fracs = {round(row[0], 4) for row in hit["final_geometry"]["frac"]}
    assert fracs == {0.0, 0.24}


def test_seam_a_later_handler_relax_is_a_zero_compute_hit(
    structure, tmp_path, monkeypatch
):
    """A worker cache hit needs neither a local ML backend nor preflight."""
    import importlib

    from precis.structure import RelaxUnsupported

    handler = importlib.import_module("precis.handlers.structure")
    relax_module = importlib.import_module("precis.structure.relax")
    monkeypatch.setenv("PRECIS_MLIP_NODES", "alpha")
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure, fidelity="ml")
    monkeypatch.setattr(
        struct_relax,
        "ML_RUNNER",
        _stub_ml_runner(_relaxed_poscar(structure, "pd_pair", 0.24)),
    )
    ctx, _ = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    def missing_backend(*args, **kwargs):
        raise RelaxUnsupported("no ML backend on request host")

    def no_preflight(*args, **kwargs):
        pytest.fail("raw input cache hit must not run the clean preflight")

    monkeypatch.setattr(relax_module, "_ml_calculator", missing_backend)
    monkeypatch.setattr(relax_module, "_check_ml_backend", missing_backend)
    monkeypatch.setattr(handler, "_preflight_relax", no_preflight)
    resp = structure.edit(id="pd_pair", ops=[{"op": "relax", "fidelity": "ml"}])
    assert "dispatched" in resp.body
    with structure.store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta FROM refs WHERE kind = 'job' AND parent_id = %s",
            (params["structure_ref_id"],),
        ).fetchone()
    prepared = structure.prepare_relax_job(row[0]["params"])
    assert prepared["cached_run_id"]
    reloaded, _ = structure.store.structure_load(
        structure.store.get_ref(kind="structure", id="pd_pair").id
    )
    assert round(float(reloaded.atoms["aPd2"].frac[0]), 4) == 0.24


def test_dispatch_failure_records_no_cache_row(structure, tmp_path, monkeypatch):
    """``ok: false`` in ``result.json`` is the relax code itself reporting a
    genuine (non-convergence) physical failure — a real verdict on the
    candidate, so ``failure_class="non-convergence"``."""
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure)
    monkeypatch.setattr(struct_relax, "STAGER", lambda rid: _stage(tmp_path, rid))
    monkeypatch.setattr(
        struct_relax,
        "RUNNER",
        _stub_runner(_relaxed_poscar(structure, "pd_pair", 0.24), ok=False),
    )
    _no_stale_container(monkeypatch)
    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    fails = [payload for k, payload in events if k == "fail"]
    assert len(fails) == 1
    assert fails[0]["failure_class"] == "non-convergence"
    assert ("status", "succeeded") not in events
    assert structure.store.structure_find_cached_run(params["cache_key"]) is None


def test_step_capped_relax_records_unconverged(structure, tmp_path, monkeypatch):
    """gr503339: a relax that ran to the step cap (``converged: false`` in
    ``result.json``) records ``converged=False`` — the run-cube still fills
    (the cube caches the *verdict*: a repeat request is a zero-compute hit
    that carries the honest non-convergence rather than recomputing into
    the same cap)."""
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure, fidelity="ml")

    def _capped_runner(**kw):
        return {
            "ok": True,
            "scalars": {
                "E_tot": -3.05,
                "max_force": 0.31,
                "max_disp": 1.4,
                "n_steps": 200,  # ran the full cap — never converged
                "converged": False,
            },
            "relaxed_poscar": _relaxed_poscar(structure, "pd_pair", 0.25),
            "curve": [0.9] * 200,
        }

    monkeypatch.setattr(struct_relax, "ML_RUNNER", _capped_runner)
    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    assert ("status", "succeeded") in events
    runs = structure.store.structure_runs(params["structure_ref_id"])
    assert len(runs) == 1
    assert runs[0]["converged"] is False
    assert runs[0]["energy"] == pytest.approx(-3.05)
    # the cube hit carries the verdict, not a convergence claim.
    hit = structure.store.structure_find_cached_run(params["cache_key"])
    assert hit is not None and hit["converged"] is False
    summaries = [t for k, t in events if k == "job_summary"]
    assert summaries and "did NOT converge" in summaries[0]


def test_result_without_a_converged_flag_records_unconverged(
    structure, tmp_path, monkeypatch
):
    """gr503339: ``scalars`` carrying no ``converged`` key at all (an older
    container build, a hand-assembled result) must record *unconverged* —
    the old ``get(…, True)`` default laundered silence into a convergence
    claim."""
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure, fidelity="ml")

    def _silent_runner(**kw):
        return {
            "ok": True,
            "scalars": {"E_tot": -3.05, "max_force": 0.31, "n_steps": 7},
            "relaxed_poscar": _relaxed_poscar(structure, "pd_pair", 0.25),
            "curve": [0.5, 0.3],
        }

    monkeypatch.setattr(struct_relax, "ML_RUNNER", _silent_runner)
    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    assert ("status", "succeeded") in events
    runs = structure.store.structure_runs(params["structure_ref_id"])
    assert len(runs) == 1
    assert runs[0]["converged"] is False
    hit = structure.store.structure_find_cached_run(params["cache_key"])
    assert hit is not None and hit["converged"] is False


def test_dispatch_self_aborts_on_wall_clock_timeout(structure, tmp_path, monkeypatch):
    """A GPU-driver-wedged relax must self-abort on the wall-clock cap rather
    than hang forever — kill the container, attempt a GPU reset, and record
    an ``infra`` failure (no run-cube row). Gripe 171381."""
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure)
    monkeypatch.setattr(struct_relax, "STAGER", lambda rid: _stage(tmp_path, rid))
    _no_stale_container(monkeypatch)

    def _hanging_runner(
        argv: list[str],
        *,
        node: str,
        in_dir: str,
        out_dir: str,
        timeout: float | None = None,
    ) -> tuple[int, str]:
        raise subprocess.TimeoutExpired(cmd=["docker", "run"], timeout=1)

    monkeypatch.setattr(struct_relax, "RUNNER", _hanging_runner)

    call_order: list[str] = []
    kill_calls: list[tuple[int, str | None]] = []
    reset_calls: list[str | None] = []

    def _fake_kill_container(
        ref_id: int, *, node: str | None = None, **kw: Any
    ) -> bool:
        call_order.append("kill")
        kill_calls.append((ref_id, node))
        return True

    def _fake_reset_gpu(*, node: str | None = None, **kw: Any) -> bool:
        call_order.append("reset")
        reset_calls.append(node)
        return True

    monkeypatch.setattr(struct_relax, "kill_container", _fake_kill_container)
    monkeypatch.setattr(struct_relax, "reset_gpu", _fake_reset_gpu)

    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    assert kill_calls == [(params["structure_ref_id"], struct_relax._NODE)]
    assert reset_calls == [struct_relax._NODE]
    assert call_order == ["kill", "reset"]  # container force-removed before GPU reset

    fails = [payload for k, payload in events if k == "fail"]
    assert len(fails) == 1
    assert fails[0]["failure_class"] == "infra"
    assert ("status", "succeeded") not in events
    assert structure.store.structure_find_cached_run(params["cache_key"]) is None


def test_dispatch_self_abort_is_honest_when_kill_fails(
    structure, tmp_path, monkeypatch
):
    """DEFECT B: when ``kill_container`` can't verify removal, the self-abort
    event/failure text must NOT claim the container was force-removed, and
    MUST name the surviving container (and node) so an operator or the next
    retry knows the truth instead of a false all-clear. Gripe 310809."""
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure)
    monkeypatch.setattr(struct_relax, "STAGER", lambda rid: _stage(tmp_path, rid))
    _no_stale_container(monkeypatch)

    def _hanging_runner(
        argv: list[str],
        *,
        node: str,
        in_dir: str,
        out_dir: str,
        timeout: float | None = None,
    ) -> tuple[int, str]:
        raise subprocess.TimeoutExpired(cmd=["docker", "run"], timeout=1)

    monkeypatch.setattr(struct_relax, "RUNNER", _hanging_runner)
    monkeypatch.setattr(struct_relax, "kill_container", lambda *a, **kw: False)
    monkeypatch.setattr(struct_relax, "reset_gpu", lambda *a, **kw: False)

    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    expected_name = f"precis-job-{params['structure_ref_id']}"
    job_events = [t for k, t in events if k == "job_event"]
    abort_event = job_events[-1]
    assert "force-removed" not in abort_event
    assert expected_name in abort_event
    assert struct_relax._NODE in abort_event

    fails = [payload for k, payload in events if k == "fail"]
    assert len(fails) == 1
    assert fails[0]["failure_class"] == "infra"
    reason = fails[0]["reason"]
    assert "force-removed" not in reason
    assert expected_name in reason
    assert struct_relax._NODE in reason
    assert ("status", "succeeded") not in events
    assert structure.store.structure_find_cached_run(params["cache_key"]) is None


def test_pre_clean_removes_a_stale_container_before_a_healthy_run(
    structure, tmp_path, monkeypatch
):
    """DEFECT C: a stale ``precis-job-<ref_id>`` container left over from a
    prior attempt is verified-killed before dispatch runs — a retry that
    would otherwise die on ``rc=125`` name-conflict now proceeds normally.
    Gripe 310809."""
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure)
    monkeypatch.setattr(struct_relax, "STAGER", lambda rid: _stage(tmp_path, rid))
    monkeypatch.setattr(
        struct_relax,
        "RUNNER",
        _stub_runner(_relaxed_poscar(structure, "pd_pair", 0.24)),
    )
    monkeypatch.setattr(struct_relax, "_container_still_present", lambda *a, **kw: True)
    kill_calls: list[tuple[int, str | None]] = []

    def _fake_kill(ref_id: int, *, node: str | None = None, **kw: Any) -> bool:
        kill_calls.append((ref_id, node))
        return True

    monkeypatch.setattr(struct_relax, "kill_container", _fake_kill)

    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    assert kill_calls == [(params["structure_ref_id"], struct_relax._NODE)]
    assert ("status", "succeeded") in events
    assert structure.store.structure_find_cached_run(params["cache_key"]) is not None


def test_pre_clean_un_removable_stale_container_fails_fast(
    structure, tmp_path, monkeypatch
):
    """DEFECT C: when the verified kill can't clear the stale container, the
    job fails fast with an honest infra event instead of colliding with
    ``docker run`` — the RUNNER must never be invoked. Gripe 310809."""
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure)
    monkeypatch.setattr(struct_relax, "STAGER", lambda rid: _stage(tmp_path, rid))
    runner_calls: list[Any] = []

    def _runner_should_not_run(argv, *, node, in_dir, out_dir, timeout=None):
        runner_calls.append(argv)
        return 0, ""

    monkeypatch.setattr(struct_relax, "RUNNER", _runner_should_not_run)
    monkeypatch.setattr(struct_relax, "_container_still_present", lambda *a, **kw: True)
    monkeypatch.setattr(struct_relax, "kill_container", lambda *a, **kw: False)

    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    assert runner_calls == []
    fails = [payload for k, payload in events if k == "fail"]
    assert len(fails) == 1
    assert fails[0]["failure_class"] == "infra"
    expected_name = f"precis-job-{params['structure_ref_id']}"
    assert expected_name in fails[0]["reason"]
    assert struct_relax._NODE in fails[0]["reason"]
    assert ("status", "succeeded") not in events
    assert structure.store.structure_find_cached_run(params["cache_key"]) is None


def test_pre_clean_healthy_path_pays_one_docker_ps_check(
    structure, tmp_path, monkeypatch
):
    """A retry with no stale container pays exactly one cheap ``docker ps``
    presence check — no kill, no extra subprocess calls. Gripe 310809."""
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure)
    monkeypatch.setattr(struct_relax, "STAGER", lambda rid: _stage(tmp_path, rid))
    monkeypatch.setattr(
        struct_relax,
        "RUNNER",
        _stub_runner(_relaxed_poscar(structure, "pd_pair", 0.24)),
    )
    calls: list[list[str]] = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")  # nothing there

    monkeypatch.setattr(struct_relax.subprocess, "run", fake_run)

    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    assert ("status", "succeeded") in events
    assert len(calls) == 1  # the one pre-clean presence check
    remote_argv = shlex.split(calls[0][2]) if calls[0][0] == "ssh" else calls[0]
    assert remote_argv[1] == "ps"


def test_relax_timeout_s_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PRECIS_DFT_RELAX_TIMEOUT_S", raising=False)
    assert struct_relax._relax_timeout_s() == float(
        struct_relax._RELAX_TIMEOUT_S_DEFAULT
    )

    monkeypatch.setenv("PRECIS_DFT_RELAX_TIMEOUT_S", "7200")
    assert struct_relax._relax_timeout_s() == 7200.0

    monkeypatch.setenv("PRECIS_DFT_RELAX_TIMEOUT_S", "1")  # below the floor
    assert struct_relax._relax_timeout_s() == 60.0

    monkeypatch.setenv("PRECIS_DFT_RELAX_TIMEOUT_S", "not-a-number")
    assert struct_relax._relax_timeout_s() == float(
        struct_relax._RELAX_TIMEOUT_S_DEFAULT
    )


def test_reset_gpu_local_vs_remote(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(struct_relax.subprocess, "run", fake_run)

    monkeypatch.setenv("PRECIS_NODE", "spruce")
    assert struct_relax.reset_gpu(node="spruce") is True
    assert calls[-1] == ["nvidia-smi", "--gpu-reset"]

    monkeypatch.setenv("PRECIS_NODE", "birch")
    assert struct_relax.reset_gpu(node="spruce") is True
    assert calls[-1] == ["ssh", "spruce", "nvidia-smi --gpu-reset"]

    def raising_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        raise OSError("nvidia-smi not found")

    monkeypatch.setattr(struct_relax.subprocess, "run", raising_run)
    assert struct_relax.reset_gpu(node="spruce") is False


def test_no_dft_node_helpers_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    """No node arg + PRECIS_DFT_NODE unset (``_NODE is None``): the container
    helpers no-op instead of ssh-ing a node literal that no longer exists —
    no subprocess is ever spawned."""
    monkeypatch.setattr(struct_relax, "_NODE", None)
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(struct_relax.subprocess, "run", fake_run)
    assert struct_relax.kill_container(123) is False
    assert struct_relax.reset_gpu() is False
    assert struct_relax.reap_stale_containers() == 0
    assert calls == []


def test_dispatch_without_any_target_node_fails_infra(
    structure, tmp_path, monkeypatch
) -> None:
    """Params without ``target_node`` and no PRECIS_DFT_NODE fallback: the
    dispatch records a self-describing infra failure instead of staging a
    relax with nowhere to run."""
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure)
    assert "target_node" not in params

    monkeypatch.setattr(struct_relax, "_NODE", None)
    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    fails = [e for e in events if e[0] == "fail"]
    assert len(fails) == 1
    assert fails[0][1]["failure_class"] == "infra"
    assert "PRECIS_DFT_NODE" in fails[0][1]["reason"]


def test_dispatch_infra_failure_is_classed_infra(structure, tmp_path, monkeypatch):
    """The real bug this pins: a runner that dies (container/docker/executor
    failure — no ``result.json`` at all) must be classed ``"infra"``, NOT
    laundered into the same bucket as a genuine physical non-convergence —
    quest ``harvest_measures`` reads this to decide ruled-out vs retry."""
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure)
    monkeypatch.setattr(struct_relax, "STAGER", lambda rid: _stage(tmp_path, rid))
    _no_stale_container(monkeypatch)

    def _crashing_runner(argv, *, node, in_dir, out_dir, timeout=None):
        return 137, "OOM-killed"  # no result.json written — container died

    monkeypatch.setattr(struct_relax, "RUNNER", _crashing_runner)
    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    fails = [payload for k, payload in events if k == "fail"]
    assert len(fails) == 1
    assert fails[0]["failure_class"] == "infra"
    assert ("status", "succeeded") not in events
    assert structure.store.structure_find_cached_run(params["cache_key"]) is None


# ── container reap (gripe 50905) ──────────────────────────────────────────


def test_kill_container_local_runs_docker_rm(monkeypatch: pytest.MonkeyPatch) -> None:
    """When this worker *is* the DFT node, ``kill_container`` shells out to
    ``docker rm -f precis-job-<ref_id>`` directly (no ssh hop), then verifies
    the container is actually gone (gripe 310809) via an anchored
    ``docker ps -a`` before reporting success."""
    monkeypatch.setenv("PRECIS_NODE", "spruce")
    calls: list[list[str]] = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")  # empty ps ⇒ gone

    monkeypatch.setattr(struct_relax.subprocess, "run", fake_run)
    monkeypatch.setattr(struct_relax, "_NODE", "spruce")

    ok = struct_relax.kill_container(42, node="spruce")

    assert ok is True
    assert calls == [
        ["docker", "rm", "-f", "precis-job-42"],
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            "name=^/precis-job-42$",
            "--format",
            "{{.Names}}",
        ],
    ]


def test_kill_container_remote_hops_via_ssh(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the job's node isn't this worker, the kill (and its verify check)
    are ssh'd to the node — the container runs on the remote GPU box, not
    the sweeper's host. Each remote command is a single shell-quoted argv
    element (not exploded into separate ssh argv items) so the remote
    shell's IFS re-split can't break a token apart."""
    monkeypatch.setenv("PRECIS_NODE", "birch")
    calls: list[list[str]] = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")  # empty ps ⇒ gone

    monkeypatch.setattr(struct_relax.subprocess, "run", fake_run)

    ok = struct_relax.kill_container(42, node="spruce")

    assert ok is True
    assert calls == [
        ["ssh", "spruce", "docker rm -f precis-job-42"],
        [
            "ssh",
            "spruce",
            "docker ps -a --filter 'name=^/precis-job-42$' --format '{{.Names}}'",
        ],
    ]


def test_kill_container_never_raises_on_subprocess_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A docker/ssh failure (binary missing, node unreachable, …) is
    swallowed — the sweeper must never crash on a best-effort kill."""

    def raising_run(argv, **kw):
        raise OSError("no such host")

    monkeypatch.setattr(struct_relax.subprocess, "run", raising_run)

    assert struct_relax.kill_container(42, node="spruce") is False


def test_kill_container_false_on_nonzero_rc_without_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DEFECT A regression pin: ``docker rm -f`` exiting nonzero (a wedged
    dockerd/GPU) must flip ``kill_container`` to ``False`` even though
    ``subprocess.run`` itself never raised — before the fix, only a Python
    exception counted as failure and this rm was logged/returned as a
    success. Gripe 310809."""

    def fake_run(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, "", "device or resource busy")

    monkeypatch.setattr(struct_relax.subprocess, "run", fake_run)

    assert struct_relax.kill_container(42, node="spruce") is False


def test_kill_container_false_when_still_listed_after_rm_rc0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DEFECT A: even an ``rm -f`` that exits 0 must be verified — a wedged
    dockerd can report success while the container still lists. Gripe
    310809."""

    def fake_run(argv, **kw):
        if argv[1] == "rm":
            return subprocess.CompletedProcess(argv, 0, "", "")
        # the verify `docker ps -a` still shows it.
        return subprocess.CompletedProcess(argv, 0, "precis-job-42\n", "")

    monkeypatch.setattr(struct_relax.subprocess, "run", fake_run)

    assert struct_relax.kill_container(42, node="spruce") is False


def test_parse_docker_created_handles_docker_format() -> None:
    dt = struct_relax._parse_docker_created("2026-07-22 10:15:32 +0000 UTC")
    assert dt is not None
    assert dt.year == 2026 and dt.month == 7 and dt.day == 22
    assert struct_relax._parse_docker_created("garbage") is None


def test_reap_stale_containers_kills_old_not_fresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The watchdog force-removes a ``precis-job-*`` container past the age
    threshold and leaves a fresh one alone — never touches anything else."""
    monkeypatch.setenv("PRECIS_NODE", "spruce")
    monkeypatch.setattr(struct_relax, "_NODE", "spruce")

    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    old_ts = (now - timedelta(hours=60)).strftime("%Y-%m-%d %H:%M:%S +0000 UTC")
    fresh_ts = (now - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S +0000 UTC")
    ps_output = f"precis-job-1\t{old_ts}\nprecis-job-2\t{fresh_ts}\n"

    calls: list[list[str]] = []

    def fake_run(argv, **kw):
        calls.append(argv)
        # The initial listing call asks for CreatedAt too; the post-rm verify
        # call (defect A) is a bare name-anchored `docker ps -a` — distinguish
        # them so the verify doesn't re-see the stale listing and undo the
        # reap.
        if argv[1] == "ps" and "CreatedAt" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, ps_output, "")
        return subprocess.CompletedProcess(argv, 0, "", "")  # rm, or verify ⇒ gone

    monkeypatch.setattr(struct_relax.subprocess, "run", fake_run)

    reaped = struct_relax.reap_stale_containers(max_age_hours=6.0)

    assert reaped == 1
    rm_calls = [c for c in calls if c[1] == "rm"]
    assert rm_calls == [["docker", "rm", "-f", "precis-job-1"]]
    verify_calls = [c for c in calls if c[1] == "ps" and "CreatedAt" not in c[-1]]
    assert verify_calls == [
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            "name=^/precis-job-1$",
            "--format",
            "{{.Names}}",
        ]
    ]


def test_remote_argv_quotes_a_token_containing_a_tab() -> None:
    """``ssh host a b c`` re-joins args with a plain space and the remote
    shell re-splits on IFS (which includes tab) — so a raw tab inside a
    ``--format`` token silently breaks it in two once it crosses the ssh
    hop. ``_remote_argv`` must shell-quote so the round trip through the
    remote shell reconstructs the exact original tokens."""
    argv = ["docker", "ps", "--format", "{{.Names}}\t{{.CreatedAt}}"]
    remote = struct_relax._remote_argv("spruce", argv)

    assert remote[:2] == ["ssh", "spruce"]
    assert len(remote) == 3  # the whole remote command is ONE argv element
    # Simulate the remote shell's word-split — it must reconstruct exactly
    # the original tokens, tab and all.
    assert shlex.split(remote[2]) == argv


def test_reap_stale_containers_over_ssh_kills_old_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stale-container watchdog also works over the remote (ssh) branch
    — listing and killing both survive the remote shell's word-split now
    that the command is shell-quoted (gripe 50905 follow-up)."""
    monkeypatch.setenv("PRECIS_NODE", "birch")  # this worker is NOT spruce

    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    old_ts = (now - timedelta(hours=60)).strftime("%Y-%m-%d %H:%M:%S +0000 UTC")
    ps_output = f"precis-job-9\t{old_ts}\n"

    calls: list[list[str]] = []

    def fake_run(argv, **kw):
        calls.append(argv)
        assert argv[0] == "ssh" and argv[1] == "spruce"
        assert len(argv) == 3  # one shell-quoted remote command string
        remote_argv = shlex.split(argv[2])
        if remote_argv[1] == "ps" and "CreatedAt" in remote_argv[-1]:
            return subprocess.CompletedProcess(argv, 0, ps_output, "")
        return subprocess.CompletedProcess(argv, 0, "", "")  # rm, or verify ⇒ gone

    monkeypatch.setattr(struct_relax.subprocess, "run", fake_run)

    reaped = struct_relax.reap_stale_containers(max_age_hours=6.0, node="spruce")

    assert reaped == 1
    assert len(calls) == 3  # listing ps, rm, verify ps (defect A)
    rm_argv = shlex.split(calls[1][2])
    assert rm_argv == ["docker", "rm", "-f", "precis-job-9"]
    verify_argv = shlex.split(calls[2][2])
    assert verify_argv == [
        "docker",
        "ps",
        "-a",
        "--filter",
        "name=^/precis-job-9$",
        "--format",
        "{{.Names}}",
    ]


def test_reap_stale_containers_never_raises_on_listing_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raising_run(argv, **kw):
        raise OSError("docker not found")

    monkeypatch.setattr(struct_relax.subprocess, "run", raising_run)

    assert struct_relax.reap_stale_containers(max_age_hours=6.0, node="spruce") == 0


def test_reap_stale_containers_rc_gated_not_just_no_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DEFECT A regression pin, watchdog side: an ``rm -f`` that exits
    nonzero (no exception) must not be counted as reaped. Gripe 310809."""
    monkeypatch.setenv("PRECIS_NODE", "spruce")
    monkeypatch.setattr(struct_relax, "_NODE", "spruce")

    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    old_ts = (now - timedelta(hours=60)).strftime("%Y-%m-%d %H:%M:%S +0000 UTC")
    ps_output = f"precis-job-3\t{old_ts}\n"

    def fake_run(argv, **kw):
        if argv[1] == "ps" and "CreatedAt" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, ps_output, "")
        if argv[1] == "rm":
            return subprocess.CompletedProcess(argv, 1, "", "device or resource busy")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(struct_relax.subprocess, "run", fake_run)

    assert struct_relax.reap_stale_containers(max_age_hours=6.0) == 0


class TestFidelityRouting:
    """gr346449 — a rung is computed by the backend that implements it, or not
    at all.

    The defect: ``_dispatch`` built one argv regardless of fidelity, and the
    precis-dft image exposes only ``gpaw-relax``. So ``fidelity='ml'`` ran a
    spin-polarized RPBE LCAO DFT relax — ~47h on 37 atoms against a 4h cap, and
    on the rare run that did land, a DFT energy stored in the run-cube under
    ``model='mace_mp'``. Eleven auto-filed gripes over a week blamed the GPU,
    because the timeout text did.
    """

    def test_ml_never_reaches_the_gpaw_container(
        self, structure, tmp_path, monkeypatch
    ):
        structure.put(id="pd_pair", text=_PD)
        params = _build_params(structure, fidelity="ml")
        ml = _stub_ml_runner(_relaxed_poscar(structure, "pd_pair", 0.24))
        monkeypatch.setattr(struct_relax, "ML_RUNNER", ml)
        monkeypatch.setattr(struct_relax, "RUNNER", _exploding_runner)
        ctx, events = _fake_ctx(structure.store, params)
        struct_relax._dispatch(ctx, struct_relax.SPEC)

        assert ("status", "succeeded") in events
        assert ml.calls and ml.calls[0]["model"] == "mace_mp"
        # and it is recorded as the rung that was actually computed
        hit = structure.store.structure_find_cached_run(params["cache_key"])
        assert hit is not None and hit["energy"] == pytest.approx(-3.21)

    def test_unroutable_fidelity_fails_fast_running_nothing(
        self, structure, tmp_path, monkeypatch
    ):
        """No backend implements it ⇒ an honest infra failure, not a
        substitution. Nothing is staged and no container is started."""
        structure.put(id="pd_pair", text=_PD)
        params = _build_params(structure, fidelity="dft-tight-plus-u")
        monkeypatch.setattr(struct_relax, "RUNNER", _exploding_runner)
        monkeypatch.setattr(struct_relax, "ML_RUNNER", _exploding_runner)
        monkeypatch.setattr(
            struct_relax,
            "STAGER",
            lambda rid: pytest.fail("nothing may be staged for an unroutable rung"),
        )
        ctx, events = _fake_ctx(structure.store, params)
        struct_relax._dispatch(ctx, struct_relax.SPEC)

        fails = [e for e in events if e[0] == "fail"]
        assert len(fails) == 1
        assert fails[0][1]["failure_class"] == "infra"
        assert "no backend for fidelity" in fails[0][1]["reason"]
        assert structure.store.structure_find_cached_run(params["cache_key"]) is None

    def test_missing_mlip_wheel_is_infra_not_a_verdict_on_the_candidate(
        self, structure, monkeypatch
    ):
        """An unprovisioned node must not rule a structure out: the quest loop
        reads ``failure_class``, and ``non-convergence`` means "this geometry
        is bad" — which it isn't."""
        from precis.structure.relax import RelaxUnsupported

        structure.put(id="pd_pair", text=_PD)
        params = _build_params(structure, fidelity="ml")

        def _no_backend(**kw: Any):
            raise RelaxUnsupported("needs the [dft-ml] extra")

        monkeypatch.setattr(struct_relax, "ML_RUNNER", _no_backend)
        ctx, events = _fake_ctx(structure.store, params)
        struct_relax._dispatch(ctx, struct_relax.SPEC)

        fails = [e for e in events if e[0] == "fail"]
        assert len(fails) == 1 and fails[0][1]["failure_class"] == "infra"
        assert "dft-ml" in fails[0][1]["reason"]

    def test_inproc_deadline_self_aborts_without_blaming_the_gpu(
        self, structure, monkeypatch
    ):
        structure.put(id="pd_pair", text=_PD)
        params = _build_params(structure, fidelity="ml")

        def _too_slow(**kw: Any):
            raise struct_relax._RelaxDeadline("exceeded 14400s after 17 steps")

        monkeypatch.setattr(struct_relax, "ML_RUNNER", _too_slow)
        ctx, events = _fake_ctx(structure.store, params)
        struct_relax._dispatch(ctx, struct_relax.SPEC)

        reason = [e for e in events if e[0] == "fail"][0][1]["reason"]
        assert "wall-clock cap" in reason and "17 steps" in reason
        # the old text prescribed a GPU reset / nightly reboot for this
        assert "gpu-reset" not in reason.lower() and "reboot" not in reason.lower()

    def test_container_timeout_text_names_the_rung_not_a_gpu_fault(
        self, structure, tmp_path, monkeypatch
    ):
        structure.put(id="pd_pair", text=_PD)
        params = _build_params(structure, fidelity="gpaw")
        params["target_node"] = "spruce"
        monkeypatch.setattr(struct_relax, "STAGER", lambda rid: _stage(tmp_path, rid))
        _no_stale_container(monkeypatch)

        def _timeout(argv, *, node, in_dir, out_dir, timeout=None):
            raise subprocess.TimeoutExpired(argv, timeout or 0)

        monkeypatch.setattr(struct_relax, "RUNNER", _timeout)
        monkeypatch.setattr(struct_relax, "kill_container", lambda *a, **kw: True)
        monkeypatch.setattr(struct_relax, "reset_gpu", lambda *a, **kw: False)
        ctx, events = _fake_ctx(structure.store, params)
        struct_relax._dispatch(ctx, struct_relax.SPEC)

        reason = [e for e in events if e[0] == "fail"][0][1]["reason"]
        assert "relax[gpaw]" in reason and "model=mace_mp" in reason
        assert "not wedged" in reason and "gpaw.txt" in reason

    def test_params_json_carries_the_step_cap_under_the_name_the_container_reads(
        self, structure, tmp_path, monkeypatch
    ):
        """The host wrote ``steps``; the container's driver reads
        ``max_steps``, so every run silently kept the container's own default
        instead of the requested cap."""
        structure.put(id="pd_pair", text=_PD)
        params = _build_params(structure, fidelity="gpaw")
        params["steps"] = 37
        params["target_node"] = "spruce"
        monkeypatch.setattr(struct_relax, "STAGER", lambda rid: _stage(tmp_path, rid))
        monkeypatch.setattr(
            struct_relax,
            "RUNNER",
            _stub_runner(_relaxed_poscar(structure, "pd_pair", 0.24)),
        )
        _no_stale_container(monkeypatch)
        ctx, _ = _fake_ctx(structure.store, params)
        struct_relax._dispatch(ctx, struct_relax.SPEC)

        in_dir, _ = _stage(tmp_path, ctx.ref_id)
        staged = json.loads(Path(in_dir, "params.json").read_text(encoding="utf-8"))
        assert staged["max_steps"] == 37 and staged["steps"] == 37


def _use_emt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Swap the MLIP for ASE's built-in EMT inside the real runner.

    Patched on the module object out of ``sys.modules``, not by dotted path:
    ``precis.structure.__init__`` re-exports the *function* ``relax``, so the
    name ``precis.structure.relax`` resolves to that function rather than the
    module, and an attribute set there would silently land on the wrong object.
    """
    import sys

    from ase.calculators.emt import EMT

    monkeypatch.setattr(
        sys.modules["precis.structure.relax"],
        "_ml_calculator",
        lambda *a, **kw: EMT(),
    )


def test_default_ml_runner_round_trips_a_poscar(structure, monkeypatch):
    """The real in-process runner, driven with ASE's built-in EMT in place of
    the MLIP: POSCAR in → BFGS → POSCAR out, in the row order
    :func:`_final_geometry` maps back onto canonical labels.

    EMT is not the rung's physics, but it is the only calculator guaranteed
    present, and what is under test here is the plumbing the MLIP rides on —
    the parse, the constraint carry-over, the result shape, the write-back.
    """
    from precis.structure import export

    if not export.ase_available():
        pytest.skip("ASE not installed in this environment")
    _use_emt(monkeypatch)
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure, fidelity="ml")

    result = struct_relax._default_ml_runner(
        poscar=params["poscar"],
        fidelity="ml",
        model="mace_mp",
        steps=20,
        cell=None,
        timeout=120.0,
    )
    assert result["ok"] is True
    scalars = result["scalars"]
    assert set(scalars) >= {"E_tot", "max_force", "max_disp", "n_steps", "converged"}
    assert len(result["curve"]) == scalars["n_steps"] + 1
    geom = struct_relax._final_geometry(
        result["relaxed_poscar"], params["poscar_labels"], params["order"]
    )
    assert geom is not None and len(geom["frac"]) == 2


def test_default_ml_runner_honours_the_wall_clock_cap(structure, monkeypatch):
    from precis.structure import export

    if not export.ase_available():
        pytest.skip("ASE not installed in this environment")
    _use_emt(monkeypatch)
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure, fidelity="ml")
    with pytest.raises(struct_relax._RelaxDeadline):
        struct_relax._default_ml_runner(
            poscar=params["poscar"],
            fidelity="ml",
            model="mace_mp",
            steps=200,
            cell=None,
            timeout=-1.0,
        )


def _sleepy_emt(sleep_s: float) -> Any:
    """An EMT calculator whose force call sleeps past a tiny deadline —
    the overrun case (gr518100): the call returns AFTER the cap, so the
    between-steps check records WHICH call and how far over."""
    from ase.calculators.emt import EMT

    class _Calc(EMT):
        def get_forces(self, atoms=None):
            time.sleep(sleep_s)
            return super().get_forces(atoms)

    return _Calc()


def test_default_ml_runner_call_overrun_carries_the_overrun(structure, monkeypatch):
    """A calculator call that returns past the deadline stops the relax
    after that call, and the raised _RelaxDeadline records the overrun —
    which evaluation entry point, how many seconds over (gr518100)."""
    from precis.structure import export

    if not export.ase_available():
        pytest.skip("ASE not installed in this environment")
    import sys

    sleepy = _sleepy_emt(0.05)
    # Same sys.modules patch as _use_emt — the dotted path resolves to
    # the re-exported *function* relax, not the module.
    monkeypatch.setattr(
        sys.modules["precis.structure.relax"],
        "_ml_calculator",
        lambda *a, **kw: sleepy,
    )
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure, fidelity="ml")
    with pytest.raises(struct_relax._RelaxDeadline) as ei:
        struct_relax._default_ml_runner(
            poscar=params["poscar"],
            fidelity="ml",
            model="mace_mp",
            steps=200,
            cell=None,
            timeout=0.01,
        )
    exc = ei.value
    assert exc.call == "get_forces"
    assert exc.overrun_s is not None and exc.overrun_s > 0
    assert "one calculator call" in str(exc)


_RA_POSCAR = (
    "\n".join(
        [
            "Ra1",
            "1.0",
            "  15.0000000000000000  0.0000000000000000  0.0000000000000000",
            "  0.0000000000000000  15.0000000000000000  0.0000000000000000",
            "  0.0000000000000000  0.0000000000000000  15.0000000000000000",
            "  Ra",
            "  1",
            "Direct",
            "  0.5000000000000000  0.5000000000000000  0.5000000000000000",
        ]
    )
    + "\n"
)


def _emt_with_coverage(monkeypatch, zs: list[int]) -> Any:
    """An EMT calculator carrying a MACE-style ``z_table`` stub — the
    published coverage :func:`_calculator_atomic_numbers` reads."""
    import sys
    from types import SimpleNamespace

    from ase.calculators.emt import EMT

    emt = EMT()
    setattr(emt, "z_table", SimpleNamespace(zs=zs))
    # Same sys.modules patch as _use_emt — the dotted path resolves to the
    # re-exported *function* relax, not the module.
    monkeypatch.setattr(
        sys.modules["precis.structure.relax"],
        "_ml_calculator",
        lambda *a, **kw: emt,
    )
    return emt


def test_default_ml_runner_refuses_an_uncovered_element(monkeypatch):
    """gr811958: the coverage pre-check fires before the optimiser.

    The deployed MACE-MP checkpoints cover Z 1-83 + 89-94, so a geometry
    carrying Ra (Z=88) used to die inside the backend's ``z_table.index``
    as a bare "88 is not in list" — indistinguishable from an infra blip.
    The runner now names the uncovered element up front.
    """
    from precis.structure import export

    if not export.ase_available():
        pytest.skip("ASE not installed in this environment")
    _emt_with_coverage(monkeypatch, [46])  # Pd only — Ra is outside
    with pytest.raises(struct_relax._UncoveredElement) as ei:
        struct_relax._default_ml_runner(
            poscar=_RA_POSCAR,
            fidelity="ml",
            model="mace_mp",
            steps=20,
            cell=None,
            timeout=120.0,
        )
    assert "Ra" in str(ei.value) and "Z=88" in str(ei.value)


def test_inproc_uncovered_element_is_an_input_failure(structure, monkeypatch):
    """gr811958: an element outside the calculator's trained coverage is a
    verdict on the candidate's composition (``input`` — the quest rules it
    out), never an infra blip worth a re-dispatch."""
    from precis.structure import export

    if not export.ase_available():
        pytest.skip("ASE not installed in this environment")
    _emt_with_coverage(monkeypatch, [8])  # O only — the Pd pair is outside
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure, fidelity="ml")
    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)
    fails = [e for e in events if e[0] == "fail"]
    assert len(fails) == 1
    assert fails[0][1]["failure_class"] == "input"
    assert "Pd" in fails[0][1]["reason"] and "Z=46" in fails[0][1]["reason"]
    assert ("status", "succeeded") not in events


def test_inproc_call_overrun_stamps_seconds_and_call_on_the_job(structure, monkeypatch):
    """Dispatch-level (gr518100): the call that returns past the
    deadline records ``deadline_overrun_s``/``deadline_overrun_call`` on
    the job meta and names the in-call overrun in the reason — distinct
    from a plain cap-exceeded timeout."""
    from precis.structure import export

    if not export.ase_available():
        pytest.skip("ASE not installed in this environment")
    import sys

    sleepy = _sleepy_emt(0.05)
    monkeypatch.setattr(
        sys.modules["precis.structure.relax"],
        "_ml_calculator",
        lambda *a, **kw: sleepy,
    )
    # A sub-second cap the env reader's 60s floor can't express.
    monkeypatch.setattr(struct_relax, "_relax_timeout_s", lambda: 0.01)
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure, fidelity="ml")
    ctx, events = _fake_ctx(structure.store, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    fails = [e for e in events if e[0] == "fail"]
    assert len(fails) == 1
    assert "one calculator call" in fails[0][1]["reason"]
    metas = [kw for k, kw in events if k == "meta"]
    overrun = next((m for m in metas if "deadline_overrun_s" in m), None)
    assert overrun is not None
    assert overrun["deadline_overrun_call"] == "get_forces"
    assert overrun["deadline_overrun_s"] > 0


def test_omp_threads_env_reaches_the_container_argv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The image bakes ``OMP_NUM_THREADS=1``; its GPAW has no OpenMP, so this
    threads BLAS only — measured ~5x on a 4000^2 dgemm (gr346449)."""
    monkeypatch.delenv("PRECIS_DFT_OMP_THREADS", raising=False)
    argv = struct_relax.build_run_argv(ref_id=7, in_dir="/i", out_dir="/o")
    assert (
        "-e" in argv and f"OMP_NUM_THREADS={struct_relax._OMP_THREADS_DEFAULT}" in argv
    )

    monkeypatch.setenv("PRECIS_DFT_OMP_THREADS", "12")
    assert "OMP_NUM_THREADS=12" in struct_relax.build_run_argv(
        ref_id=7, in_dir="/i", out_dir="/o"
    )
    # 0 opts out entirely — the image default stands.
    monkeypatch.setenv("PRECIS_DFT_OMP_THREADS", "0")
    argv = struct_relax.build_run_argv(ref_id=7, in_dir="/i", out_dir="/o")
    assert not any(a.startswith("OMP_NUM_THREADS") for a in argv)


def test_dft_cpuset_replaces_the_fleet_job_cpuset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PRECIS_DFT_CPUSET pins the DFT container (the GB10's fast cores) and
    replaces, not duplicates, the fleet-wide PRECIS_JOB_CPUSET."""
    monkeypatch.delenv("PRECIS_DFT_CPUSET", raising=False)
    monkeypatch.setenv("PRECIS_JOB_CPUSET", "0-19")
    argv = struct_relax.build_run_argv(ref_id=7, in_dir="/i", out_dir="/o")
    assert argv[argv.index("--cpuset-cpus") + 1] == "0-19"

    monkeypatch.setenv("PRECIS_DFT_CPUSET", "10-17")
    argv = struct_relax.build_run_argv(ref_id=7, in_dir="/i", out_dir="/o")
    assert argv.count("--cpuset-cpus") == 1
    assert argv[argv.index("--cpuset-cpus") + 1] == "10-17"

    monkeypatch.delenv("PRECIS_JOB_CPUSET")
    argv = struct_relax.build_run_argv(ref_id=7, in_dir="/i", out_dir="/o")
    assert argv[argv.index("--cpuset-cpus") + 1] == "10-17"


def test_paw_dir_mounts_read_only_at_the_image_setup_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PRECIS_DFT_PAW_DIR", raising=False)
    argv = struct_relax.build_run_argv(ref_id=7, in_dir="/i", out_dir="/o")
    assert not any("/opt/gpaw-setups" in a for a in argv)

    monkeypatch.setenv("PRECIS_DFT_PAW_DIR", "/var/lib/precis/gpaw-setups")
    argv = struct_relax.build_run_argv(ref_id=7, in_dir="/i", out_dir="/o")
    mount = "/var/lib/precis/gpaw-setups:/opt/gpaw-setups:ro"
    assert argv[argv.index(mount) - 1] == "-v"
    assert argv.index(mount) < argv.index(struct_relax._IMAGE)


def test_dft_mem_limit_caps_the_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr489395: PRECIS_DFT_MEM_LIMIT (rendered by roles/dft, default 40g —
    the compute lane's container_reserve) puts --memory + an equal
    --memory-swap on the gpaw container; unset means no cap."""
    monkeypatch.delenv("PRECIS_DFT_MEM_LIMIT", raising=False)
    argv = struct_relax.build_run_argv(ref_id=7, in_dir="/i", out_dir="/o")
    assert "--memory" not in argv and "--memory-swap" not in argv

    monkeypatch.setenv("PRECIS_DFT_MEM_LIMIT", "40g")
    argv = struct_relax.build_run_argv(ref_id=7, in_dir="/i", out_dir="/o")
    assert argv[argv.index("--memory") + 1] == "40g"
    assert argv[argv.index("--memory-swap") + 1] == "40g"


def test_mpi_ranks_wrap_the_container_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GPAW parallelises over MPI ranks, not threads. Off by default: an image
    built before the OpenMPI rebuild has no ``mpirun``, so switching this on
    early would fail every run instead of speeding one up."""
    monkeypatch.delenv("PRECIS_DFT_MPI_RANKS", raising=False)
    argv = struct_relax.build_run_argv(ref_id=7, in_dir="/i", out_dir="/o")
    assert "mpirun" not in argv
    assert argv[argv.index(struct_relax._IMAGE) + 1] == "precis-dft-run"

    monkeypatch.setenv("PRECIS_DFT_MPI_RANKS", "4")
    argv = struct_relax.build_run_argv(ref_id=7, in_dir="/i", out_dir="/o")
    # mpirun runs INSIDE the container: it must follow the image name, never
    # precede it (that would try to mpirun docker itself).
    assert argv[argv.index(struct_relax._IMAGE) + 1] == "mpirun"
    assert argv[argv.index("mpirun") : argv.index("precis-dft-run")] == [
        "mpirun",
        "--allow-run-as-root",
        "-np",
        "4",
    ]
    assert argv[-4:] == ["--in", "/work/in", "--out", "/work/out"]


class TestNodePin:
    """Which host a rung pins itself to (gr346449 follow-up).

    The container rung has hard ties to one box (image, GPU, the NFS scratch
    the stager writes into). The in-process rung has none of them, so pinning
    it to that same box is a scheduling accident, not a requirement.
    """

    @staticmethod
    def _clear(monkeypatch: pytest.MonkeyPatch) -> None:
        for env in ("PRECIS_MLIP_NODES", "PRECIS_AUTOCATPATH_ROUTE_NODE"):
            monkeypatch.delenv(env, raising=False)

    def test_container_rung_stays_on_the_dft_node(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PRECIS_DFT_NODE", "dft-twin")
        monkeypatch.setenv("PRECIS_MLIP_NODES", "alpha,beta,gamma")
        for key in ("k1", "k2", "k3", "k4"):
            assert struct_relax.target_node_for("gpaw", key=key) == "dft-twin"

    def test_inproc_rung_spreads_over_the_mlip_group(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PRECIS_DFT_NODE", "dft-twin")
        monkeypatch.setenv("PRECIS_MLIP_NODES", "alpha,beta,gamma")
        picks = {
            struct_relax.target_node_for("ml", key=f"cache-{i}") for i in range(40)
        }
        assert picks == {"alpha", "beta", "gamma"}

    def test_the_same_geometry_lands_on_the_same_host(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Deterministic on the cache key so a re-dispatch reuses that host's
        warm model cache instead of bouncing around the group."""
        monkeypatch.setenv("PRECIS_MLIP_NODES", "alpha,beta,gamma")
        first = struct_relax.target_node_for("ml", key="cache-7")
        assert first is not None
        for _ in range(5):
            assert struct_relax.target_node_for("ml", key="cache-7") == first
        # …and independent of how the list was ordered in the env.
        monkeypatch.setenv("PRECIS_MLIP_NODES", "gamma,alpha,beta")
        assert struct_relax.target_node_for("ml", key="cache-7") == first

    def test_falls_back_to_the_autocatpath_group_then_the_dft_node(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No explicit override ⇒ the compute group deploy already renders
        (those hosts run the job_ssh_node lane and carry the MLIP); nothing
        rendered at all ⇒ the historical single-node pin, unchanged."""
        monkeypatch.setenv("PRECIS_DFT_NODE", "dft-twin")
        monkeypatch.delenv("PRECIS_MLIP_NODES", raising=False)
        monkeypatch.setenv("PRECIS_AUTOCATPATH_ROUTE_NODE", "alpha,beta")
        assert struct_relax.target_node_for("ml", key="cache-7") in {"alpha", "beta"}

        self._clear(monkeypatch)
        assert struct_relax.target_node_for("ml", key="cache-7") == "dft-twin"

    def test_nothing_configured_returns_none_so_the_mint_can_refuse(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._clear(monkeypatch)
        monkeypatch.delenv("PRECIS_DFT_NODE", raising=False)
        assert struct_relax.target_node_for("ml", key="k") is None
        assert struct_relax.target_node_for("gpaw", key="k") is None


class TestFmax:
    """An explicit force target rides the whole contract — job params →
    optimiser (in-process) or params.json (container) — and audits onto the
    recorded run. The β-PdH re-runs converge tighter than the 0.05 floor."""

    def test_inproc_runner_gets_the_requested_fmax(
        self, structure, tmp_path, monkeypatch
    ):
        structure.put(id="pd_pair", text=_PD)
        params = _build_params(structure, fidelity="ml")
        params["fmax"] = 0.01
        ml = _stub_ml_runner(_relaxed_poscar(structure, "pd_pair", 0.24))
        monkeypatch.setattr(struct_relax, "ML_RUNNER", ml)
        ctx, _ = _fake_ctx(structure.store, params)
        struct_relax._dispatch(ctx, struct_relax.SPEC)

        assert ml.calls and ml.calls[0]["fmax"] == 0.01
        hit = structure.store.structure_find_cached_run(params["cache_key"])
        assert hit is not None
        with structure.store.pool.connection() as conn:
            row = conn.execute(
                "SELECT params FROM struct_runs WHERE cache_key = %s",
                (params["cache_key"],),
            ).fetchone()
        assert row[0]["fmax"] == 0.01

    def test_default_fmax_when_the_job_names_none(
        self, structure, tmp_path, monkeypatch
    ):
        structure.put(id="pd_pair", text=_PD)
        params = _build_params(structure, fidelity="ml")
        ml = _stub_ml_runner(_relaxed_poscar(structure, "pd_pair", 0.24))
        monkeypatch.setattr(struct_relax, "ML_RUNNER", ml)
        ctx, _ = _fake_ctx(structure.store, params)
        struct_relax._dispatch(ctx, struct_relax.SPEC)

        assert ml.calls[0]["fmax"] == struct_relax._ML_FMAX

    def test_fmax_reaches_the_container_under_the_name_it_reads(
        self, structure, tmp_path, monkeypatch
    ):
        """The container's relax driver reads ``fmax_ev_per_angstrom`` —
        absent the job would silently run its own 0.03 default."""
        structure.put(id="pd_pair", text=_PD)
        params = _build_params(structure, fidelity="gpaw")
        params["fmax"] = 0.01
        params["target_node"] = "spruce"
        monkeypatch.setattr(struct_relax, "STAGER", lambda rid: _stage(tmp_path, rid))
        monkeypatch.setattr(
            struct_relax,
            "RUNNER",
            _stub_runner(_relaxed_poscar(structure, "pd_pair", 0.24)),
        )
        _no_stale_container(monkeypatch)
        ctx, _ = _fake_ctx(structure.store, params)
        struct_relax._dispatch(ctx, struct_relax.SPEC)

        in_dir, _ = _stage(tmp_path, ctx.ref_id)
        staged = json.loads(Path(in_dir, "params.json").read_text(encoding="utf-8"))
        assert staged["fmax_ev_per_angstrom"] == 0.01

    def test_malformed_fmax_fails_infra_running_nothing(
        self, structure, tmp_path, monkeypatch
    ):
        structure.put(id="pd_pair", text=_PD)
        params = _build_params(structure, fidelity="ml")
        params["fmax"] = -0.5
        monkeypatch.setattr(struct_relax, "ML_RUNNER", _exploding_runner)
        ctx, events = _fake_ctx(structure.store, params)
        struct_relax._dispatch(ctx, struct_relax.SPEC)

        fails = [e for e in events if e[0] == "fail"]
        assert len(fails) == 1 and fails[0][1]["failure_class"] == "infra"
        assert "fmax" in fails[0][1]["reason"]


class TestLatticeWriteback:
    """``final_geometry`` keeps the relaxed cell, not just the frac — a
    variable-cell run's expanded lattice is what a cache hit writes back."""

    def test_final_geometry_carries_the_relaxed_lattice(self, structure):
        structure.put(id="pd_pair", text=_PD)
        params = _build_params(structure)
        geom = struct_relax._final_geometry(
            _relaxed_poscar(structure, "pd_pair", 0.24),
            params["poscar_labels"],
            params["order"],
        )
        assert geom is not None
        assert np.allclose(
            geom["lattice"], [[10.0, 0.0, 0.0], [0.0, 10.0, 0.0], [0.0, 0.0, 10.0]]
        )

    def test_a_relaxed_cell_writes_back_on_a_cache_hit(
        self, structure, tmp_path, monkeypatch
    ):
        """The variable-cell case the write-back exists for: the stubbed run
        relaxes the box 10.0 → 11.0; the next identical relax must apply the
        NEW cell, not the input one."""
        structure.put(id="pd_pair", text=_PD)
        params = _build_params(structure, fidelity="ml")
        poscar = _relaxed_poscar(structure, "pd_pair", 0.24)
        lines = poscar.splitlines()
        lines[2:5] = ["11.0 0.0 0.0", "0.0 11.0 0.0", "0.0 0.0 11.0"]
        monkeypatch.setattr(
            struct_relax, "ML_RUNNER", _stub_ml_runner("\n".join(lines))
        )
        ctx, _ = _fake_ctx(structure.store, params)
        struct_relax._dispatch(ctx, struct_relax.SPEC)

        hit = structure.store.structure_find_cached_run(params["cache_key"])
        assert hit["final_geometry"]["lattice"] == [
            [11.0, 0.0, 0.0],
            [0.0, 11.0, 0.0],
            [0.0, 0.0, 11.0],
        ]
        scene, _ = structure.store.structure_load(params["structure_ref_id"])
        relax_cache.apply_geometry(scene, hit["final_geometry"])
        assert float(np.linalg.norm(scene.cell.lattice[0])) == pytest.approx(11.0)

    def test_poscar_lattice_honours_the_scale_factor(self):
        """A non-1.0 positive scale multiplies the vectors; VASP's negative
        scale is a target volume."""
        poscar = "c\n2.0\n1.0 0.0 0.0\n0.0 1.0 0.0\n0.0 0.0 1.0\nX\n1\nDirect\n0 0 0\n"
        assert struct_relax._parse_poscar_lattice(poscar) == [
            [2.0, 0.0, 0.0],
            [0.0, 2.0, 0.0],
            [0.0, 0.0, 2.0],
        ]
        poscar_neg = (
            "c\n-8.0\n1.0 0.0 0.0\n0.0 1.0 0.0\n0.0 0.0 1.0\nX\n1\nDirect\n0 0 0\n"
        )
        assert struct_relax._parse_poscar_lattice(poscar_neg) == [
            [2.0, 0.0, 0.0],
            [0.0, 2.0, 0.0],
            [0.0, 0.0, 2.0],
        ]
        assert struct_relax._parse_poscar_lattice("c\nx\n1 0 0\n") is None


def _stage(tmp_path, ref_id: int) -> tuple[str, str]:
    base = Path(tmp_path) / f"job-{ref_id}"
    (base / "in").mkdir(parents=True, exist_ok=True)
    (base / "out").mkdir(parents=True, exist_ok=True)
    return str(base / "in"), str(base / "out")


def _fake_ctx_for(
    store, ref_id: int, params: dict[str, Any]
) -> tuple[DispatchContext, list]:
    """``_fake_ctx`` with a caller-chosen ref_id — a real refs row, so the
    job-artifact store's ``meta.artifacts`` append actually lands (in
    production ``ctx.ref_id`` is the job ref; a structure's row plays that
    part here)."""
    events: list[tuple[str, Any]] = []
    ctx = DispatchContext(
        store=store,
        ref_id=ref_id,
        title="relax",
        meta={"params": params},
        set_status=lambda s: events.append(("status", s)),
        append_chunk=lambda k, t: events.append((k, t)),
        set_meta=lambda **kw: events.append(("meta", kw)),
        record_failure=lambda r, **kw: events.append(("fail", {"reason": r, **kw})),
        is_cancel_requested=lambda: False,
    )
    return ctx, events


def _artifact_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A sentinel-marked artifact root + empty spool for the job-artifact
    store (the same env shape ops renders on a compute node)."""
    from precis.store import job_artifacts

    root = tmp_path / "artifact-root"
    root.mkdir()
    (root / job_artifacts.SENTINEL).write_text("", encoding="utf-8")
    monkeypatch.setenv("PRECIS_JOB_ARTIFACT_ROOT", str(root))
    monkeypatch.setenv("PRECIS_JOB_ARTIFACT_SPOOL", str(tmp_path / "spool"))
    return root


def _runner_with_projections(structure, *, converged: bool, gpw: bytes):
    """A RUNNER that leaves a container-contract ``projections.gpw``
    dump beside its ``result.json``."""

    def runner(argv, *, node, in_dir, out_dir, timeout=None):
        result = {
            "ok": True,
            "scalars": {
                "E_tot": -3.21,
                "max_force": 0.04,
                "n_steps": 7,
                "converged": converged,
            },
            "relaxed_poscar": _relaxed_poscar(structure, "pd_pair", 0.24),
            "curve": [0.5, 0.1, 0.04],
            "projections": (
                {
                    "status": "written",
                    "file": struct_relax._PROJECTIONS_FILE,
                    "mode": "all",
                    "bytes": len(gpw),
                }
                if converged
                else {"status": "skipped", "reason": "relax did not converge"}
            ),
        }
        Path(out_dir, "result.json").write_text(json.dumps(result), encoding="utf-8")
        if converged:
            Path(out_dir, struct_relax._PROJECTIONS_FILE).write_bytes(gpw)
        return 0, "SCF converged\n"

    return runner


def test_converged_container_run_keeps_the_projections_artifact(
    structure, tmp_path, monkeypatch
):
    """gr739540: a converged relax's projections dump lands in the job
    artifact store, and the run row's ``params.projections`` points at the
    recorded entry — the artifact's provenance is the run itself."""
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure)
    ref = structure.store.get_ref(kind="structure", id="pd_pair")
    root = _artifact_env(tmp_path, monkeypatch)
    monkeypatch.setattr(struct_relax, "STAGER", lambda rid: _stage(tmp_path, rid))
    gpw = b"\x89fake gpaw state dump"
    monkeypatch.setattr(
        struct_relax,
        "RUNNER",
        _runner_with_projections(structure, converged=True, gpw=gpw),
    )
    _no_stale_container(monkeypatch)
    ctx, events = _fake_ctx_for(structure.store, ref.id, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    assert ("status", "succeeded") in events
    kept = root / "job-artifacts" / str(ref.id) / "projections.gpw"
    assert kept.read_bytes() == gpw
    with structure.store.pool.connection() as conn:
        meta = conn.execute(
            "SELECT meta FROM refs WHERE ref_id = %s", (ref.id,)
        ).fetchone()[0]
        run_params = conn.execute(
            "SELECT params FROM struct_runs WHERE ref_id = %s ORDER BY id DESC LIMIT 1",
            (ref.id,),
        ).fetchone()[0]
    entries = [
        a for a in meta.get("artifacts") or [] if a.get("name") == "projections.gpw"
    ]
    assert len(entries) == 1
    proj = run_params.get("projections") or {}
    assert proj["status"] == "kept"
    assert proj["artifact"]["name"] == "projections.gpw"
    assert proj["artifact"]["sha256"] == entries[0]["sha256"]
    assert proj["artifact"]["bytes"] == len(gpw)


def test_unconverged_container_run_keeps_no_projections(
    structure, tmp_path, monkeypatch
):
    """The keep is per *converged* run — a step-cap verdict records its
    envelope on the run row but stores no dump."""
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure)
    ref = structure.store.get_ref(kind="structure", id="pd_pair")
    root = _artifact_env(tmp_path, monkeypatch)
    monkeypatch.setattr(struct_relax, "STAGER", lambda rid: _stage(tmp_path, rid))
    monkeypatch.setattr(
        struct_relax,
        "RUNNER",
        _runner_with_projections(structure, converged=False, gpw=b""),
    )
    _no_stale_container(monkeypatch)
    ctx, events = _fake_ctx_for(structure.store, ref.id, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    assert ("status", "succeeded") in events
    assert not (root / "job-artifacts" / str(ref.id)).exists()
    with structure.store.pool.connection() as conn:
        converged, run_params = conn.execute(
            "SELECT converged, params FROM struct_runs WHERE ref_id = %s "
            "ORDER BY id DESC LIMIT 1",
            (ref.id,),
        ).fetchone()
    assert converged is False
    proj = (run_params or {}).get("projections") or {}
    assert proj.get("status") == "skipped"
    assert "artifact" not in proj


def test_old_image_cannot_attach_stale_projections(
    structure: StructureHandler, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    structure.put(id="pd_pair", text=_PD)
    params = _build_params(structure)
    ref = structure.store.get_ref(kind="structure", id="pd_pair")
    assert ref is not None
    root = _artifact_env(tmp_path, monkeypatch)
    _, out_dir = _stage(tmp_path, ref.id)
    stale_dump = Path(out_dir, "projections.gpw")
    stale_dump.write_bytes(b"previous run")
    Path(out_dir, "result.json").write_text("previous run", encoding="utf-8")
    monkeypatch.setattr(struct_relax, "STAGER", lambda rid: _stage(tmp_path, rid))
    old_runner = _stub_runner(_relaxed_poscar(structure, "pd_pair", 0.24))

    def runner(
        argv: list[str], *, node: str, in_dir: str, out_dir: str, timeout: float
    ) -> tuple[int, str]:
        assert not stale_dump.exists()
        assert not Path(out_dir, "result.json").exists()
        # Even if an unclaimed file shows up in scratch, the old image
        # does not report it as an output of this run.
        stale_dump.write_bytes(b"unclaimed dump")
        return old_runner(
            argv, node=node, in_dir=in_dir, out_dir=out_dir, timeout=timeout
        )

    monkeypatch.setattr(struct_relax, "RUNNER", runner)
    _no_stale_container(monkeypatch)
    ctx, events = _fake_ctx_for(structure.store, ref.id, params)
    struct_relax._dispatch(ctx, struct_relax.SPEC)

    assert ("status", "succeeded") in events
    assert not (root / "job-artifacts" / str(ref.id)).exists()
    with structure.store.pool.connection() as conn:
        row = conn.execute(
            "SELECT converged, params FROM struct_runs WHERE ref_id = %s "
            "ORDER BY id DESC LIMIT 1",
            (ref.id,),
        ).fetchone()
    assert row is not None
    converged, run_params = row
    assert converged is True
    assert "projections" not in run_params
