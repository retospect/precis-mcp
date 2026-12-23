"""Model and document jobs use installed providers and the existing job lane."""

from unittest.mock import Mock

import pytest

from precis import jobrun
from precis.workers import (
    capability_probe,
    job_types,
    llm_task,
    registry,
    services,
    state_runs,
)
from precis.workers.executors import _common
from tests import test_unified_worker_admission as cases

node = cases.node
job_store_connection = cases.job_store_connection


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    services._resolve.cache_clear()
    monkeypatch.delenv("PRECIS_INCLUDE_JOB_TYPES", raising=False)
    monkeypatch.delenv("PRECIS_SUSPENDED_JOB_TYPES", raising=False)
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setenv("PRECIS_HOST_NAME", cases.HOST)
    monkeypatch.setenv("PRECIS_NODE", cases.HOST)
    yield
    services._resolve.cache_clear()


def _providers(monkeypatch, pandoc):
    """Mirror Drafts' registration without adding the optional package to the host."""
    specs = {"llm_task": llm_task.spec()}
    for name, token in (("draft_turn", "llm_task"), ("draft_docx", "draft_docx")):
        resources = frozenset({token})
        specs[name] = job_types.JobTypeSpec(
            name=name,
            params_schema={"type": "object"},
            compatible_executors=frozenset({"job_inproc"}),
            requires=frozenset(),
            description="Test provider",
            dispatch=lambda *_: pytest.fail("unexpected dispatch"),
            service=registry.ServiceSpec(
                name=name,
                label=name,
                category="drafts",
                kind=registry.ServiceKind.JOB,
                requires=resources,
                placement=resources,
                probe=pandoc if name == "draft_docx" else None,
            ),
        )
    monkeypatch.setattr(job_types, "_PLUGIN_SPECS", specs)
    monkeypatch.setattr(registry, "_PLUGIN_ROWS_FINAL", True)
    monkeypatch.setattr(
        registry, "_PLUGIN_ROWS", tuple(s.service for s in specs.values())
    )
    for spec in specs.values():
        monkeypatch.setitem(registry.SERVICES_BY_NAME, spec.name, spec.service)


def test_missing_drafts_plugin_is_optional(monkeypatch):
    monkeypatch.setattr(job_types, "_PLUGIN_SPECS", {"llm_task": llm_task.spec()})
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "llm_task")
    selected = services.selected()
    assert selected is not None and selected.jobs == {"llm_task"}
    for job in ("draft_turn", "draft_docx"):
        monkeypatch.setenv("PRECIS_WORKER_SERVICES", job)
        with pytest.raises(ValueError, match="unknown job"):
            services.selected()


def test_export_probe_is_scoped_and_withdraws_on_failure(monkeypatch):
    pandoc = Mock(return_value=1)
    _providers(monkeypatch, pandoc)
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "draft_docx")
    monkeypatch.setattr(llm_task, "ready", lambda: pytest.fail("model probe"))
    selected = services.selected()
    assert selected is not None
    services.validate(selected.passes, selected)
    assert selected.jobs_for("job_inproc") == {"draft_docx"}
    probe = capability_probe.probe_host_resources
    assert probe()["draft_docx"] == 1
    pandoc.side_effect = [0, -1, None, 2**31, OSError()]
    for _ in range(5):
        assert probe()["draft_docx"] == 0
    monkeypatch.setenv("PRECIS_SUSPENDED_JOB_TYPES", "draft_docx")
    assert probe()["draft_docx"] == 0
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "")
    assert probe()["draft_docx"] == 0
    assert pandoc.call_count == 6


def test_turn_alone_requires_the_local_model_and_shares_its_probe(monkeypatch):
    _providers(monkeypatch, lambda: pytest.fail("unselected exporter"))
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "draft_turn")
    monkeypatch.setenv("PRECIS_LLM_TASK_MODEL", "tiny")
    monkeypatch.delenv("PRECIS_LLM_TASK_PORT", raising=False)
    selected = services.selected()
    assert selected is not None
    assert selected.jobs_for("job_inproc") == {"draft_turn"}
    with pytest.raises(ValueError, match="PRECIS_LLM_TASK_PORT"):
        services.validate(selected.passes, selected)
    monkeypatch.setenv("PRECIS_LLM_TASK_PORT", "8123")
    services.validate(selected.passes, selected)
    ready = Mock(side_effect=[False, True, True])
    monkeypatch.setattr(llm_task, "ready", ready)
    probe = capability_probe.probe_host_resources
    assert probe()["llm_task"] == 0
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "llm_task,draft_turn")
    assert probe()["llm_task"] == 1
    monkeypatch.setenv("PRECIS_SUSPENDED_JOB_TYPES", "llm_task")
    assert probe()["llm_task"] == 1
    monkeypatch.setenv("PRECIS_SUSPENDED_JOB_TYPES", "llm_task,draft_turn")
    assert probe()["llm_task"] == 0
    assert ready.call_count == 3


@pytest.mark.db
def test_shared_inference_slot_and_independent_export_placement(
    node, store, monkeypatch
):
    conn, holder = node
    _providers(monkeypatch, lambda: 1)
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "llm_task,draft_turn,draft_docx")
    monkeypatch.setattr(llm_task, "ready", lambda: True)

    def claim(name):
        rows = _common.claim_executor_jobs(
            conn,
            executor="job_inproc",
            limit=1,
            node=holder.host,
            reserve_host_id=holder.host,
            check_job_type_requires=True,
            include_job_types=(name,),
        )
        return cases._grants(rows)

    runs = {}
    for name in ("draft_turn", "llm_task", "draft_docx"):
        runs[name], _ = jobrun.put(conn, name, "job_inproc", "writer", origin="human")
    conn.commit()
    assert not claim("draft_turn") and not claim("draft_docx")
    conn.commit()
    offers = capability_probe.probe_host_resources()
    store.sync_host_resource_slots(holder.host, {**cases.CAP, **offers})
    [turn] = claim("draft_turn")
    assert turn.run == runs["draft_turn"] and not claim("llm_task")
    [export] = claim("draft_docx")
    assert export.run == runs["draft_docx"]
    assert (
        cases.gates._free(conn, "llm_task")
        == cases.gates._free(conn, "draft_docx")
        == 0
    )
    assert state_runs.give_back(conn, turn.run, turn)
    [short] = claim("llm_task")
    for grant in (short, export):
        assert state_runs.finish(conn, grant.run, grant, "succeeded")
    assert (
        cases.gates._free(conn, "llm_task")
        == cases.gates._free(conn, "draft_docx")
        == 1
    )
