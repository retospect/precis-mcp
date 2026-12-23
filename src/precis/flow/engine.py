"""The queue writes of a chain: one transaction per move.

A step finishes its own row and queues its successor, or writes the chain's
last comment, in a single transaction. The queue's claim check is the only
fence: a worker that lost its step writes nothing.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from psycopg import Connection

from precis import jobapi, jobrun
from precis.content import side
from precis.flow import rules
from precis.todocore import read as todo_read
from precis.todocore import write as todo_write
from precis.workers import run_state, state_runs
from precis.workers.executors._common import (
    CANCEL_REQUESTED,
    CANCELLED,
    FAILED,
    SUCCEEDED,
)

if TYPE_CHECKING:
    from precis.jobrun import Claim
    from precis.store.store import Store

EXECUTOR = "job_inproc"
EVENT = "flow:attempt"
#: What one session reserves on its host.
FOOTPRINT = {"cpu_milli": 1000, "mem_mb": 2048}
Q_CANCEL = "The step was cancelled. Run it again?"


class LostClaim(RuntimeError):
    """Another worker holds the step now; this one wrote nothing."""


def key(td: int) -> str:
    """One live step per todo: every row of a chain carries this key."""
    return f"flow:td{td}"


def put(
    conn: Connection[Any], chain: rules.Chain, label: str, job_type: str
) -> tuple[int, bool]:
    """Queue step ``label``. The flag is False while the todo has a live step."""
    return jobrun.put(
        conn,
        job_type,
        EXECUTOR,
        jobapi.WORKER_ACTOR,
        params={"flow": chain.flow, "pc": label},
        idem_key=key(chain.td),
        parent=chain.td,
        thing=False,
        data={**chain.to_data(), "footprint_req": dict(FOOTPRINT)},
    )


def start(conn: Connection[Any], chain: rules.Chain, label: str, job_type: str) -> int:
    """The operator's start or resume; refused while the todo has a live step."""
    run, created = put(conn, chain, label, job_type)
    if not created:
        raise ValueError(f"todo {chain.td} has a live step: run {run}")
    return run


def read(conn: Connection[Any], run: int) -> tuple[str, rules.Chain]:
    """The label and the chain state of a queued or running step."""
    row = jobapi.get(conn, run)
    if row is None or row.parent is None:
        raise ValueError(f"run {run} is not a step of a chain")
    return row.params["pc"], rules.Chain.from_data(
        row.parent, row.params["flow"], row.data
    )


def _end(conn: Connection[Any], move: rules.Move) -> None:
    """The chain's last comment; a block also sets the todo's status."""
    td = move.chain.td
    content = todo_read.reader(conn)
    if move.kind == "done":
        todo_write.append_comment(content, td, rules.done_comment(move))
        return
    todo_write.append_comment(content, td, rules.blocked_comment(move))
    todo_write.put_status(content, td, "blocked", connection=conn)


def write(
    store: Store,
    run: int,
    grant: Claim | None,
    move: rules.Move,
    job_type: str | None,
    *,
    error: str | None = None,
) -> None:
    """Finish the step's row and write ``move``, or nothing at all.

    ``job_type`` is the successor's and is needed when the move queues one.
    A cancel requested meanwhile ends the chain blocked, with its state.
    ``error`` is a runner error: the row then finishes failed.
    """
    with store.tx() as conn:
        cancelled = jobapi.get(conn, run)
        stop = cancelled is not None and cancelled.state == CANCEL_REQUESTED
        if stop:
            owed = move.label or str(move.event.get("step"))
            move = rules.blocked(owed, move.chain, "cancelled", Q_CANCEL, move.event)
        state = CANCELLED if stop else SUCCEEDED if error is None else FAILED
        if not run_state.finish(
            store,
            run,
            state,
            error=error,
            summary=move.summary,
            grant=grant,
            conn=conn,
        ):
            raise LostClaim(f"run {run} is no longer held")
        payload = {**move.event, "run": run}
        side.event(conn, move.chain.td, EVENT, payload, actor=jobapi.WORKER_ACTOR)
        if move.kind in ("done", "blocked"):
            _end(conn, move)
            return
        if move.label is None or job_type is None:
            raise ValueError("a queued move names its step and job type")
        _, created = put(conn, move.chain, move.label, job_type)
        if not created:
            raise RuntimeError(f"the successor of run {run} was not created")


def wait(
    store: Store,
    run: int,
    grant: Claim | None,
    chain: rules.Chain,
    until: datetime,
    now: datetime,
) -> None:
    """Give the step back until ``until``, and note when the wait began."""
    since = chain.wait_since or now.isoformat()
    attempt = replace(chain, wait_since=since).to_data()["attempt"]
    with store.tx() as conn:
        if not state_runs.give_back(conn, run, run_state.proof(grant), due_at=until):
            raise LostClaim(f"run {run} is no longer held")
        jobrun.data_put(conn, run, {"attempt": attempt})
