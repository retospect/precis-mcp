"""A chain's moves on the real queue: one transaction, fenced by the claim."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from precis import jobrun
from precis.flow import engine, rules
from precis.testing.content import register_type, registry_rows
from precis.todocore import comments
from precis.todocore import read as todo_read
from precis.workers.executors._dispatch import _finalize_plugin_dispatch
from tests import test_unified_worker_admission as cases
from tests.test_jobrun_claim import _get

job_store_connection = cases.job_store_connection
node = cases.node
#: A job type that the test node serves on the in-process executor.
JOB = cases.ROLES["coding"][0]
NOW = "2026-12-20T12:00:00+00:00"
EVENT = {"step": "100", "class": "plan", "vendor": "claude", "outcome": "OK"}


def _todo(conn) -> int:
    known = registry_rows(conn)
    for type, code in (("todo", "td"), ("todo_comment", "z2")):
        if type not in known:
            register_type(conn, type=type, code=code)
    text = "Task\n\nacceptance:\n1. one."
    return todo_read.reader(conn).put("todo", text=text, tags=["STATUS:open"]).id


def _started(conn, label="100"):
    chain = rules.start(_todo(conn), "coding", "b" * 40, NOW)
    run = engine.start(conn, chain, label, JOB)
    conn.commit()
    return chain, run


def _claimed(conn, label="100"):
    chain, run = _started(conn, label)
    grant = cases._one(conn, "coding", run)
    conn.commit()
    return chain, run, grant


def _move(kind, label, chain, **more):
    return rules.Move(
        kind=kind, label=label, chain=chain, event=EVENT, summary="s", **more
    )


def _live(conn, td):
    rows = conn.execute(
        "SELECT id FROM job.run WHERE idem_key = %s "
        "AND state IN ('queued', 'running', 'yielded') ORDER BY id",
        (engine.key(td),),
    ).fetchall()
    return [row[0] for row in rows]


def _events(conn, td):
    rows = conn.execute(
        "SELECT payload FROM core.event WHERE record = %s AND event = %s ORDER BY id",
        (td, engine.EVENT),
    ).fetchall()
    return [row[0] for row in rows]


def _comments(conn, td):
    pieces = comments.pieces(todo_read.reader(conn), td, "todo_comment")
    return [piece.text or "" for piece in pieces]


def _status(conn, td):
    row = todo_read.one(todo_read.reader(conn), td)
    assert row is not None
    return sorted(t for t in row.tags if t.startswith("STATUS:"))


def test_start_is_refused_while_the_todo_has_a_live_step(node):
    c, _ = node
    chain, run = _started(c)
    with pytest.raises(ValueError, match="live step"):
        engine.start(c, chain, "100", JOB)
    assert engine.read(c, run) == ("100", chain)
    assert _live(c, chain.td) == [run]


def test_a_move_finishes_the_row_and_queues_the_successor(node, store):
    c, _ = node
    chain, run, grant = _claimed(c)
    after = replace(chain, plan={"files": ["a.py"]}, sessions=1)
    engine.write(store, run, grant, _move("next", "200", after), JOB)
    c.commit()
    assert _get(c, run).state == "succeeded"
    [successor] = _live(c, chain.td)
    assert engine.read(c, successor) == ("200", after)
    row = _get(c, successor)
    assert row.parent == chain.td and row.record is None
    assert row.params == {"flow": "coding", "pc": "200"}
    assert _events(c, chain.td) == [{**EVENT, "run": run}]
    assert _comments(c, chain.td) == []
    # The successor is claimable by a worker that serves its job type.
    assert cases._one(c, "coding", successor).run == successor


def test_a_successor_that_is_not_created_rolls_the_finish_back(
    node, store, monkeypatch
):
    c, _ = node
    chain, run, grant = _claimed(c)
    monkeypatch.setattr(engine, "put", lambda *a, **k: (0, False))
    with pytest.raises(RuntimeError, match="not created"):
        engine.write(store, run, grant, _move("next", "200", chain), JOB)
    c.commit()
    assert _get(c, run).state == "running"
    assert _live(c, chain.td) == [run]
    assert _events(c, chain.td) == []


def test_a_lost_claim_writes_nothing(node, store):
    c, _ = node
    chain, run, grant = _claimed(c)
    stale = jobrun.Claim(grant.run, grant.holder, grant.generation + 1)
    for move in (_move("next", "200", chain), _move("done", None, chain)):
        with pytest.raises(engine.LostClaim):
            engine.write(store, run, stale, move, JOB)
    c.commit()
    assert _get(c, run).state == "running"
    assert _live(c, chain.td) == [run]
    assert _events(c, chain.td) == [] and _comments(c, chain.td) == []
    # The holder of the current claim still can.
    engine.write(store, run, grant, _move("done", None, chain), None)
    c.commit()
    assert _get(c, run).state == "succeeded"


def test_done_writes_one_comment_and_leaves_the_status(node, store):
    c, _ = node
    chain, run, grant = _claimed(c, "500")
    chain = replace(chain, head="c" * 40)
    engine.write(store, run, grant, _move("done", None, chain), None)
    c.commit()
    assert _live(c, chain.td) == []
    [comment] = _comments(c, chain.td)
    assert "c" * 40 in comment
    assert _status(c, chain.td) == ["STATUS:open"]


def test_blocked_carries_the_state_and_resume_reuses_the_key(node, store):
    c, _ = node
    chain, run, grant = _claimed(c, "300")
    chain = replace(chain, plan={"files": ["a.py"]}, writer_vendor="claude", floor=2)
    move = rules.blocked("300", chain, "failed twice", rules.Q_FAILED, EVENT)
    engine.write(store, run, grant, move, None)
    c.commit()
    assert _get(c, run).state == "succeeded" and _live(c, chain.td) == []
    assert _status(c, chain.td) == ["STATUS:blocked"]
    [comment] = _comments(c, chain.td)
    state = rules.read_state(comment)
    assert state["step"] == "300"
    resumed = rules.Chain.from_state(chain.td, state, NOW)
    assert (resumed.plan, resumed.writer_vendor, resumed.floor) == (
        {"files": ["a.py"]},
        "claude",
        0,
    )
    again = engine.start(c, resumed, state["step"], JOB)
    c.commit()
    assert _live(c, chain.td) == [again]
    assert engine.read(c, again) == ("300", resumed)


def test_a_cancel_requested_meanwhile_ends_the_chain_with_its_state(node, store):
    c, _ = node
    chain, run, grant = _claimed(c)
    assert jobrun.cancel(c, run) == "cancel_requested"
    c.commit()
    engine.write(store, run, grant, _move("next", "200", chain), JOB)
    c.commit()
    assert _get(c, run).state == "cancelled"
    assert _live(c, chain.td) == []
    [comment] = _comments(c, chain.td)
    assert "cancelled" in comment and rules.read_state(comment)["step"] == "200"
    assert _status(c, chain.td) == ["STATUS:blocked"]


def test_a_wait_gives_the_row_back_and_the_executor_leaves_it(node, store):
    c, _ = node
    chain, run, grant = _claimed(c)
    now = datetime.now(UTC)
    until = now + timedelta(minutes=5)
    engine.wait(store, run, grant, chain, until, now)
    c.commit()
    row = _get(c, run)
    assert row.state == "yielded" and row.due_at == until
    label, waiting = engine.read(c, run)
    assert label == "100" and waiting.wait_since == now.isoformat()
    _finalize_plugin_dispatch(store, run)
    c.commit()
    assert _get(c, run).state == "yielded"
    # A second wait keeps the time the first one began.
    assert _live(c, chain.td) == [run]
    with pytest.raises(engine.LostClaim):
        engine.wait(store, run, grant, waiting, until, now)
