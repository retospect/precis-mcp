"""Exercise post-pilot flows against the actual queue and event ledger."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from precis import jobrun
from precis.flow import engine, jobs, workflow
from precis.flow.archetypes import TEMPLATES
from precis.flow.runners import Outcome
from precis.workers import job_types
from precis.workers.executors import _common
from tests.flow import test_engine_pg as case
from tests.flow.test_chain_local import remote as remote

job_store_connection = case.job_store_connection
node = case.node
STEP = TEMPLATES["coding"][100]


@pytest.fixture(autouse=True)
def _installed(node, monkeypatch):
    specs = {
        **job_types._get_plugin_specs(),
        "llm_ro": jobs.llm_ro(),
        "llm_code": jobs.llm_code(),
    }
    monkeypatch.setattr(job_types, "_PLUGIN_SPECS", specs)


def _claim(node):
    conn, _ = node
    td = case._todo(conn)
    run = workflow.start(conn, td, "coding", base="d" * 40)
    taken = _common.claim_executor_jobs(
        conn,
        executor=engine.EXECUTOR,
        limit=1,
        node=case.cases.HOST,
        reserve_host_id=case.cases.HOST,
        check_job_type_requires=True,
        reclaim_stale_running=True,
        include_job_types=("llm_ro",),
    )
    assert case.cases._grants(taken)[0].run == run
    row = jobrun.get(conn, run)
    assert row is not None
    conn.commit()
    return conn, td, row


def test_atomic_successor_survives_sweep(node):
    conn, td, row = _claim(node)
    assert row.record is None and row.parent == td
    assert row.data["visits"] == {"100": 1}
    with pytest.raises(ValueError, match="live step"):
        workflow.start(conn, td, "coding", base="d" * 40)
    assert (
        workflow.finish(
            conn, row, row.claim, STEP, Outcome("OK", "triaged", {"proof": 1})
        )
        == 200
    )
    [child] = case._live(conn, td)
    jobrun.sweep(conn, datetime.now(UTC) + timedelta(days=1), "writer")
    assert jobrun.get(conn, row.id) is None
    queued = jobrun.get(conn, child)
    assert queued and queued.params == {"flow": "coding", "pc": "200"}
    assert queued.data["visits"] == {"100": 1, "200": 1}
    assert (
        queued.data["prev"] == {"proof": 1, "outcome": "OK", "summary": "triaged"}
        and queued.data["budget_left"] == 19
    )
    assert case._events(conn, td)[0]["run"] == row.id
    assert not case._comments(conn, td)


def test_wrong_grant_and_reclaimed_attempt_cannot_finish(node):
    conn, td, row = _claim(node)
    for grant, prior in [
        (replace(row.claim, generation=row.claim_generation + 1), row),
        (row.claim, replace(row, reclaims=1)),
    ]:
        with pytest.raises(engine.LostClaim):
            workflow.finish(conn, prior, grant, STEP, Outcome("BLOCK", "fail"))
    assert case._live(conn, td) == [row.id] and not case._comments(conn, td)


def test_successor_failure_rolls_back_everything(node, monkeypatch):
    conn, td, row = _claim(node)
    monkeypatch.setattr(workflow, "put", lambda *a, **kw: (2, False))
    with pytest.raises(RuntimeError, match="not created"), conn.transaction():
        workflow.finish(conn, row, row.claim, STEP, Outcome("OK", "ok"))
    assert case._live(conn, td) == [row.id] and not case._events(conn, td)
    live = jobrun.get(conn, row.id)
    assert live and "receipt" not in live.data


def test_cancel_requests_block_the_terminal_step(node):
    conn, td, row = _claim(node)
    assert jobrun.cancel(conn, row.id) == "cancel_requested"
    workflow.finish(conn, row, row.claim, STEP, Outcome("OK", "triaged"))
    live = jobrun.get(conn, row.id)
    assert live and live.state == "cancelled"
    assert case._status(conn, td) == ["STATUS:blocked"]
    assert len(case._comments(conn, td)) == 1 and not case._live(conn, td)


def test_delay_clamps_and_parks_without_spending_another_visit(node):
    conn, td, row = _claim(node)
    now = datetime.now(UTC)
    assert workflow.defer(conn, row, row.claim, STEP, now + timedelta(days=1), "key")
    queued = jobrun.get(conn, row.id)
    assert (
        queued
        and queued.state in ("yielded", "queued")
        and "key" in queued.data["set_aside"]
    )
    assert timedelta(minutes=14) < queued.due_at - now < timedelta(minutes=16)
    assert queued.data["visits"] == {"100": 1}
    assert case._live(conn, td) == [row.id]


def test_queued_cancel_is_audited(node):
    conn, _ = node
    td = case._todo(conn)
    run = workflow.start(conn, td, "coding", base="d" * 40)
    workflow.cancel_queued(conn, run)
    assert not case._live(conn, td)
    assert len(case._comments(conn, td)) == 1


def test_new_coding_flow_uses_actual_gates_and_independent_review(
    node, store, remote, tmp_path, monkeypatch
):
    import sys

    from precis.flow import checks, steps, vendors, verification
    from precis.flow.host import LocalHost
    from precis.load.overlay_store import seed_overlay
    from precis.testing.content import register_type, registry_rows
    from precis.todocore import read
    from tests.flow import test_chain_local as sample
    from tests.flow.test_dispatch_pg import _step

    conn, _ = node
    td = case._todo(conn)
    if "memory" not in registry_rows(conn):
        register_type(conn, type="memory", code="me")
    content = read.reader(conn)
    note = content.put("memory", text="A model note.")
    content.put("memory", text="1. Be accurate.", names=(("config", "axioms"),))
    content.put(
        "memory",
        text=f"1. Claude [{note.handle}]\n2. Codex [{note.handle}]",
        names=(("config", "model-notes"),),
    )
    seed_overlay(conn, actor="worker")
    bare, base = remote
    monkeypatch.setenv(steps.REMOTE_ENV, str(bare))
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(steps, "_host", lambda: LocalHost(root=work))
    monkeypatch.setattr(
        steps,
        "_commands",
        lambda: checks.Commands(
            pytest=(sys.executable, "-m", "pytest"), ruff=(sys.executable, "-m", "ruff")
        ),
    )
    monkeypatch.setattr(vendors, "installed", lambda host: frozenset(vendors.PROVIDERS))
    used = []

    def answer(host, cwd, pick, prompt, outcomes, **kwargs):
        assert "A model note." in prompt
        used.append(pick.vendor)
        if len(used) == 1:
            return dict(
                outcome="OK",
                summary="triaged",
                code_anchor="python:pkg",
                target_plan="td123",
            )
        if len(used) == 2:
            (cwd / "tests/test_calc.py").write_text(
                sample.TEST_DOUBLE, encoding="utf-8"
            )
            return dict(
                outcome="OK",
                summary="test",
                files_changed=["tests/test_calc.py"],
                test_cmd="pytest tests/test_calc.py",
            )
        if len(used) == 3:
            (cwd / "pkg/calc.py").write_text(sample.DOUBLE, encoding="utf-8")
            return dict(
                outcome="OK",
                summary="code",
                files_changed=["pkg/calc.py"],
                gate_cmds=["pytest tests/test_calc.py", "ruff check pkg/calc.py"],
            )
        assert (
            "Full file pkg/calc.py" in prompt
            and "Full file tests/test_calc.py" in prompt
        )
        assert sample.DOUBLE.strip() in prompt
        return dict(outcome="LAND", summary="reviewed", findings=[])

    monkeypatch.setattr(verification, "ask", answer)
    workflow.start(conn, td, "coding", base=base)
    conn.commit()
    results = [_step(conn, store) for _ in range(4)]
    assert results == ["ok"] * 4, case._events(conn, td)
    assert case._status(conn, td) == ["STATUS:done"]
    assert len(used) == 4 and used[2] != used[3]
    assert len(case._comments(conn, td)) == 1
    assert sample._git(bare, "rev-parse", "main") == base
    assert len(sample._refs(bare)) == 2
