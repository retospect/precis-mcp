"""Code-read results survive terminal runs; failed finishes publish nothing."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record

import precis_pathway
from precis import job_results as results
from precis import jobapi, jobrun, liveness
from precis.content import bind
from precis.quest import pourbaix_map, surface_anchors
from precis.store import Store
from precis.testing import jobrun as fixtures
from precis.testing.content import register_type, registry_rows
from precis.workers import job_types
from precis.workers.executors import claude_inproc
from precis.workers.executors._context import DispatchContext
from precis.workers.job_types import JobTypeSpec
from precis_pathway import archive, coverage_job, modes_job, seed_job, surface_pourbaix

job_run_enabled = fixtures.job_run_enabled
job_store_connection = fixtures.job_store_connection
pytestmark = [pytest.mark.db, pytest.mark.usefixtures("job_run_enabled")]
HOLDER = jobrun.Holder("test-worker", "worker", "first")
LEASE = timedelta(minutes=5)
PARTIAL = {"states": {"H*": {"energy": -1.0}}}
STRUCTURES = {"H*": {"extxyz": "stored geometry"}}
CONFIG = {"name": "scan", "slab": {"element": "Pd", "size": [2, 2, 3]}}
COVERAGE = {"conditions": {"T": 298.15}, "warnings": []}
CHE = {"point": {"termination": "H"}}


@pytest.fixture(autouse=True)
def worker_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        liveness, "worker_identity", lambda: (HOLDER.boot, HOLDER.process, HOLDER.host)
    )
    monkeypatch.setattr(claude_inproc.job_footprint, "take", lambda _: {})


@pytest.fixture
def owners(job_store_connection: psycopg.Connection[Any]) -> dict[str, int]:
    conn = job_store_connection
    registered = registry_rows(conn)
    content = bind(conn, actor=jobapi.WORKER_ACTOR)
    owners = {}
    for kind, code in (("design", "de"), ("pathway", "pw"), ("structure", "st")):
        if kind not in registered:
            register_type(conn, type=kind, code=code)
        owners[kind] = content.put(kind, title=kind).id
    conn.commit()
    return owners


def _records(conn: psycopg.Connection[Any], owner: int, kind: str) -> list[Record]:
    rows = bind(conn, actor=jobapi.WORKER_ACTOR).find(
        types="job_result", under=owner, where={"kind": kind}
    )
    assert isinstance(rows, list)
    return rows


def _dispatch(
    store: Store,
    conn: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    spec: JobTypeSpec,
    owner: int,
    params: dict[str, Any],
    *,
    success: bool = True,
    poll: bool = False,
) -> DispatchContext:
    original = spec.dispatch
    assert original is not None

    def dispatch(ctx: DispatchContext, spec: JobTypeSpec) -> None:
        def finish(state: str) -> None:
            assert state == "succeeded"
            assert ctx.pending_results
            for pending in ctx.pending_results:
                assert _records(conn, owner, pending["data"]["kind"]) == []
            ctx.set_status("succeeded" if success else "failed")

        wrapped = replace(ctx, set_status=finish)
        if poll:
            assert seed_job._poll(wrapped, {})
        else:
            original(wrapped, spec)

    monkeypatch.setitem(
        job_types._REGISTRY, spec.name, replace(spec, dispatch=dispatch)
    )
    number, created = jobrun.put(
        conn,
        spec.name,
        "ssh_node",
        jobapi.WORKER_ACTOR,
        parent=owner,
        params=params,
    )
    assert created
    run = jobrun.take(conn, number, HOLDER, LEASE)
    assert run is not None
    conn.commit()
    ctx = claude_inproc._build_dispatch_context(
        store, number, spec.name, jobapi.run_meta(run)
    )
    claude_inproc._run_one(ctx)
    run = jobrun.get(conn, number)
    assert run is not None and run.state == ("succeeded" if success else "failed")
    return ctx


@pytest.mark.parametrize("success", [True, False])
@pytest.mark.parametrize("poll", [True, False])
def test_seed_results_and_readers(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    owners: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
    success: bool,
    poll: bool,
) -> None:
    conn = job_store_connection
    pathway = owners["pathway"]
    evidence = {
        "model": "model-a",
        "partial": PARTIAL,
        "structures": STRUCTURES,
        "lattice": {},
        "weights_sha256": "weights",
        "bands": {},
        "ts": {},
    }
    runner = SimpleNamespace(
        drop_unsupported_spectators=lambda config: config,
        run_seed_partial_subprocess=lambda *args, **kwargs: evidence,
        poll_seed_partial_detached=lambda *args, **kwargs: {
            "state": "done",
            "result": evidence,
        },
        ChildKilledError=RuntimeError,
    )
    monkeypatch.setattr(precis_pathway, "runner", runner, raising=False)
    monkeypatch.setattr(seed_job, "_record_artifacts", lambda *args: 0)
    monkeypatch.setattr(seed_job, "_reap_scratch", lambda *args, **kwargs: None)
    params = {"config": CONFIG, "seed": 7, "model_index": 0, "pathway_ref_id": pathway}
    ctx = _dispatch(
        store,
        conn,
        monkeypatch,
        seed_job.SPEC,
        pathway,
        params,
        success=success,
        poll=poll,
    )
    records = _records(conn, pathway, "pathway.seed")
    expected_meta = {
        "job_type": seed_job.NAME,
        "params": params,
        "content_key": None,
        "seed": 7,
        "model_index": 0,
        "pathway_ref": pathway,
        **evidence,
    }
    expected = [(ctx.ref_id, expected_meta)] if success else []
    assert len(records) == int(success)
    if success:
        assert records[0].data == {
            "kind": "pathway.seed",
            "run": ctx.ref_id,
            **expected_meta,
        }
    assert results.archivable_seed_jobs(conn, pathway_id=pathway) == expected
    assert results.seed_jobs_with_geometry(conn, pathway_id=pathway) == expected
    assert results.pathway_seed_partials(conn, pathway_ref=str(pathway)) == (
        [(ctx.ref_id, PARTIAL)] if success else []
    )
    monkeypatch.setattr(
        store, "tags_for", Mock(side_effect=AssertionError("run tags read"))
    )
    assert archive.seed_jobs_for_pathway(store, pathway) == expected
    assert modes_job.seed_jobs(store, pathway) == expected
    assert surface_anchors._seed_partials(store, pathway) == (
        [PARTIAL] if success else []
    )
    assert results.archivable_seed_jobs(conn, pathway_id=owners["structure"]) == []
    conn.commit()
    assert (
        jobrun.sweep(
            conn, datetime.now(UTC) + timedelta(seconds=1), jobapi.WORKER_ACTOR
        )
        == 1
    )
    conn.commit()
    assert jobrun.get(conn, ctx.ref_id) is None
    assert archive.seed_jobs_for_pathway(store, pathway) == expected
    assert modes_job.seed_jobs(store, pathway) == expected
    assert surface_anchors._seed_partials(store, pathway) == (
        [PARTIAL] if success else []
    )


@pytest.mark.parametrize("success", [True, False])
def test_coverage_and_pourbaix_results_and_readers(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    owners: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
    success: bool,
) -> None:
    conn = job_store_connection
    structure = owners["structure"]
    runner = SimpleNamespace(
        coverage_mixtures_supported=lambda: False,
        coverage_seed_supported=lambda: True,
        run_coverage_scan_subprocess=lambda *args, **kwargs: {
            "model": "model-a",
            "coverage": dict(COVERAGE),
            "engine_version": "test-engine",
            "corrections": None,
        },
        ChildKilledError=RuntimeError,
        __version__="test-engine",
    )
    monkeypatch.setattr(precis_pathway, "runner", runner, raising=False)
    monkeypatch.setattr(
        surface_pourbaix, "drop_uncorrected", lambda payloads: (payloads, [])
    )
    monkeypatch.setattr(surface_pourbaix, "sweep", lambda *args, **kwargs: dict(CHE))
    monkeypatch.setattr(surface_pourbaix, "render_text", lambda *args: "Scan finished")
    params = {
        "config": CONFIG,
        "structure_ref": structure,
        "slab_extxyz": "slab",
        "anchor_key": "anchor",
        "seed": 3,
    }
    ctx = _dispatch(
        store, conn, monkeypatch, coverage_job.SPEC, structure, params, success=success
    )
    expected_meta = {
        "job_type": coverage_job.NAME,
        "anchor_key": "anchor",
        "model": "model-a",
        "model_index": 0,
        "seed": 3,
        "engine_version": "test-engine",
        "corrections": None,
        "slab_source": None,
        "lattice_source": None,
        "coverage": COVERAGE,
        "che_sweep": {**CHE, "footing_key": None},
    }
    for kind in ("pathway.coverage_scan", "structure.pourbaix_scan"):
        records = _records(conn, structure, kind)
        assert len(records) == int(success)
        if success:
            assert records[0].data == {"kind": kind, "run": ctx.ref_id, **expected_meta}
    expected_siblings = (
        [(ctx.ref_id, "model-a", COVERAGE, "test-engine", None)] if success else []
    )
    assert (
        results.sibling_coverage_scans(
            conn,
            job_type=coverage_job.NAME,
            anchor_key="anchor",
            structure_id=structure,
        )
        == expected_siblings
    )
    assert (
        results.sibling_coverage_scans(
            conn, job_type=coverage_job.NAME, anchor_key="other"
        )
        == []
    )
    assert results.pourbaix_scan_jobs(
        conn, job_type=coverage_job.NAME, structure_ids=[structure]
    ) == ([(structure, ctx.ref_id, expected_meta)] if success else [])
    monkeypatch.setattr(
        store, "tags_for", Mock(side_effect=AssertionError("run tags read"))
    )
    assert coverage_job.find_sibling_scans(store, "anchor", structure_id=structure) == (
        {"model-a": COVERAGE} if success else {}
    )
    assert coverage_job.find_sibling_scans(store, "anchor", exclude=ctx.ref_id) == {}
    expected_map = (
        [
            {
                "ref_id": ctx.ref_id,
                "model": "model-a",
                "anchor_key": "anchor",
                "engine_version": "test-engine",
                "corrections": None,
                "conditions": COVERAGE["conditions"],
                "che_sweep": expected_meta["che_sweep"],
            }
        ]
        if success
        else []
    )
    assert pourbaix_map.scan_jobs(store, structure) == expected_map
    assert pourbaix_map.scan_jobs(store, owners["pathway"]) == []
    conn.commit()
    assert (
        jobrun.sweep(
            conn, datetime.now(UTC) + timedelta(seconds=1), jobapi.WORKER_ACTOR
        )
        == 1
    )
    conn.commit()
    assert jobrun.get(conn, ctx.ref_id) is None
    assert coverage_job.find_sibling_scans(store, "anchor") == (
        {"model-a": COVERAGE} if success else {}
    )
    assert pourbaix_map.scan_jobs(store, structure) == expected_map


def test_pcb_run_record_survives_sweep(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    owners: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    design = owners["design"]

    input_digest = "a" * 64
    result_digest = "b" * 64

    def write(ctx: DispatchContext, spec: JobTypeSpec) -> None:
        assert ctx.result is not None
        ctx.result(
            "job_result",
            data={
                "kind": "pcb.run_record",
                "run": ctx.ref_id,
                "input_digest": input_digest,
                "result_digest": result_digest,
                "placement": {"x": 1},
            },
            under=design,
        )
        ctx.set_status("succeeded")

    spec = JobTypeSpec(
        name="placement-result-test",
        params_schema={"type": "object"},
        compatible_executors=frozenset({"ssh_node"}),
        requires=frozenset(),
        description="Placement result",
        dispatch=write,
    )
    ctx = _dispatch(store, conn, monkeypatch, spec, design, {})
    assert (
        jobrun.sweep(
            conn, datetime.now(UTC) + timedelta(seconds=1), jobapi.WORKER_ACTOR
        )
        == 1
    )
    conn.commit()
    assert jobrun.get(conn, ctx.ref_id) is None
    # The lookup precis-pcb's replay makes: by input digest, else by result digest.
    content = bind(conn, actor=jobapi.WORKER_ACTOR)
    expected = {
        "kind": "pcb.run_record",
        "run": ctx.ref_id,
        "input_digest": input_digest,
        "result_digest": result_digest,
        "placement": {"x": 1},
    }
    lookups: list[dict[str, Any]] = [
        {"kind": "pcb.run_record", "input_digest": input_digest},
        {"kind": "pcb.run_record", "result_digest": result_digest},
    ]
    for where in lookups:
        records = content.find(types="job_result", under=design, where=where)
        assert isinstance(records, list)
        assert [record.data for record in records] == [expected]
    missing = content.find(
        types="job_result",
        under=design,
        where={"kind": "pcb.run_record", "input_digest": "c" * 64},
    )
    assert missing == []
    assert Content(conn, actor=jobapi.WORKER_ACTOR).get(design)[0].id == design
