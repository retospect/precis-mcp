"""A chain through the real queue: claim, dispatch, finish and successor.

The executor's own claim and run functions drive every step. The vendor
program is scripted and the host is local; git, pytest, ruff, the runner's
checks, the picker on the seeded overlay and every queue write are real.
"""

from __future__ import annotations

import json
import sys

import pytest

from precis import jobapi
from precis.flow import checks, engine, jobs, rules, steps, vendors
from precis.flow.host import LocalHost
from precis.load import overlay_store
from precis.testing.content import register_type, registry_rows
from precis.todocore import comments
from precis.todocore import read as todo_read
from precis.workers import job_types
from precis.workers.executors import _common, job_inproc
from precis.workers.executors._dispatch import _build_dispatch_context
from tests import test_unified_worker_admission as cases
from tests.flow.test_chain_local import (
    DOUBLE,
    NOW,
    PLAN,
    TEST_DOUBLE,
    TODO,
    VENDOR,
    _ok,
    _refs,
    remote,
)
from tests.test_jobrun_claim import _get

job_store_connection = cases.job_store_connection
node = cases.node
__all__ = ["remote"]
FLOW_JOBS = ("llm_code", "llm_ro")


@pytest.fixture
def chain(node, store, tmp_path, monkeypatch, remote):
    """A todo, the seeded overlay, a scripted vendor and one queued first step."""
    c, _ = node
    specs = {**job_types._get_plugin_specs(), "llm_code": jobs.llm_code()}
    monkeypatch.setattr(job_types, "_PLUGIN_SPECS", {**specs, "llm_ro": jobs.llm_ro()})
    known = registry_rows(c)
    for type, code in (("todo", "td"), ("todo_comment", "z2"), ("memory", "me")):
        if type not in known:
            register_type(c, type=type, code=code)
    overlay_store.seed_overlay(c, actor=jobapi.WORKER_ACTOR)
    td = todo_read.reader(c).put("todo", text=TODO, tags=["STATUS:open"]).id
    bare, base = remote
    book = tmp_path / "book" / "turns.json"
    book.parent.mkdir()
    program = tmp_path / "vendor.py"
    program.write_text(
        encoding="utf-8",
        data=VENDOR.replace(
            'print(json.dumps({"is_error": False, "result": '
            '"My answer follows. " + answer}))',
            'reply = "My answer follows. " + answer\n'
            'print(reply if sys.argv[2] == "codex" else '
            'json.dumps({"is_error": False, "result": reply}))',
        ),
    )
    assert "sys.argv[2]" in program.read_text(encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv(steps.REMOTE_ENV, str(bare))
    monkeypatch.setattr(steps, "_host", lambda: LocalHost(root=work))
    python = sys.executable
    monkeypatch.setattr(
        steps,
        "_commands",
        lambda: checks.Commands(
            pytest=(python, "-m", "pytest"), ruff=(python, "-m", "ruff")
        ),
    )
    monkeypatch.setattr(
        vendors,
        "session_argv",
        lambda provider, *a, **k: [python, str(program), str(book), provider],
    )
    monkeypatch.setattr(vendors, "installed", lambda host: frozenset(vendors.PROVIDERS))
    first = rules.start(td, "coding", base, NOW.isoformat())
    engine.start(c, first, "100", "llm_ro")
    c.commit()
    return c, td, book


def _step(c, store) -> str | None:
    """What one worker pass does: claim one flow row and run it."""
    rows = _common.claim_executor_jobs(
        c,
        executor=engine.EXECUTOR,
        limit=1,
        node=cases.HOST,
        reserve_host_id=cases.HOST,
        check_job_type_requires=True,
        reclaim_stale_running=True,
        include_job_types=FLOW_JOBS,
    )
    c.commit()
    if not rows:
        return None
    outcome = job_inproc._run_one(_build_dispatch_context(store, *rows[0]))
    c.commit()
    return outcome


def _events(c, td):
    rows = c.execute(
        "SELECT payload FROM core.event WHERE record = %s AND event = %s ORDER BY id",
        (td, engine.EVENT),
    ).fetchall()
    return [row[0] for row in rows]


def test_a_chain_runs_through_the_queue_to_a_land(chain, store, remote):
    c, td, book = chain
    turns = {
        "100": [_ok("plan", plan=PLAN)],
        "200": [{**_ok("tests"), "write": {"tests/test_calc.py": TEST_DOUBLE}}],
        "300": [{**_ok("code"), "write": {"pkg/calc.py": DOUBLE}}],
        "500": [{"answer": {"outcome": "LAND", "summary": "does what is asked"}}],
    }
    book.write_text(json.dumps(turns), encoding="utf-8")
    outcomes = []
    while (outcome := _step(c, store)) is not None:
        outcomes.append(outcome)
        assert len(outcomes) < 10
    assert outcomes == ["ok"] * 4
    events = _events(c, td)
    assert [(e["step"], e["outcome"]) for e in events] == [
        ("100", "OK"),
        ("200", "OK"),
        ("300", "OK"),
        ("500", "LAND"),
    ]
    assert events[2]["vendor"] != events[3]["vendor"], "another vendor reviews"
    # The default overlay has no claude or codex offering in the code class,
    # so with those two programs the code step starts one class up.
    assert [e["class"] for e in events] == ["plan", "exec", "exec", "plan"]
    states = [_get(c, e["run"]).state for e in events]
    assert states == ["succeeded"] * 4
    refs = _refs(remote[0])
    assert sorted(refs.values()) == sorted([events[1]["commit"], events[2]["commit"]])
    assert events[3]["commit"] == events[2]["commit"]
    pieces = comments.pieces(todo_read.reader(c), td, "todo_comment")
    [comment] = [piece.text or "" for piece in pieces]
    assert comment.startswith("LAND by ") and events[2]["commit"] in comment


def test_a_step_waits_when_the_host_has_no_usable_program(chain, store, monkeypatch):
    c, td, _ = chain
    monkeypatch.setattr(vendors, "installed", lambda host: frozenset())
    assert _step(c, store) == "ok"
    [run] = c.execute(
        "SELECT id FROM job.run WHERE idem_key = %s", (engine.key(td),)
    ).fetchall()
    row = _get(c, run[0])
    assert row.state == "yielded" and row.due_at > row.queued_at
    assert engine.read(c, run[0])[1].wait_since is not None
    assert _events(c, td) == []


def test_a_runner_error_fails_the_row_and_blocks_with_the_state(
    chain, store, monkeypatch
):
    c, td, _ = chain
    monkeypatch.setenv(steps.REMOTE_ENV, "/nonexistent/remote.git")
    assert _step(c, store) == "failed"
    [event] = _events(c, td)
    assert "runner error" in event["failure"]
    assert _get(c, event["run"]).state == "failed"
    pieces = comments.pieces(todo_read.reader(c), td, "todo_comment")
    [comment] = [piece.text or "" for piece in pieces]
    assert rules.read_state(comment)["step"] == "100"
    assert _step(c, store) is None, "nothing is queued after a block"
