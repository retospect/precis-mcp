"""Stale coordinator slices cannot compare-and-set metadata or mint children.

Synthetic workloads only. A coordinator run with a real record competes with a
gpu simulation chunk for one gpu on the single test holder. Generation one parks
through a genuine Yield. The genuine claim then takes generation two on the same
boot. Calls from the generation-one context must raise before any write.
"""

from __future__ import annotations

from typing import Any

import pytest

from precis import jobapi, jobrun
from precis.handlers.job import JobHandler
from precis.runtime.dispatch import request_actor
from precis.testing.jobrun import seed_actor
from precis.workers import claim_holds, run_state
from precis.workers.executors import coordinator
from precis.workers.executors._context import DispatchContext
from precis.workers.executors._dispatch import _build_dispatch_context
from precis.workers.executors._yield import WakeWhen, Yield
from tests import test_claim_native_coordinator as native
from tests import test_job_swap_3 as swap

job_run_enabled = swap.job_run_enabled
job_store_connection = swap.job_store_connection
worker_setup = swap.worker_setup
no_legacy = swap.no_legacy

pytestmark = [
    pytest.mark.db,
    pytest.mark.usefixtures("job_run_enabled", "worker_setup", "no_legacy"),
]
LOST = "lost its claim"


def _state(store: Any, conn: Any, n: int, record: int) -> tuple[Any, ...]:
    """The run, its events, runs under its record, run totals and the free gpu."""
    state = (
        swap._get(conn, n),
        jobrun.history(conn, [n]),
        jobapi.runs(conn, jobapi.Where(parent=record)),
        jobapi.count(conn, jobapi.Where()),
        native._free(store),
    )
    conn.commit()
    return state


@pytest.mark.parametrize("operation", ["cas", "spawn", "during", "current"])
def test_stale_slice_cannot_cas_or_spawn_and_current_slice_can(
    store: Any,
    job_store_connection: Any,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """Only a current grant can compare the inputs and create a child."""
    conn = job_store_connection
    seen: list[DispatchContext] = []
    replies: list[Any] = []

    def dispatch(ctx: DispatchContext, spec: Any) -> Any:
        seen.append(ctx)
        return replies.pop(0)

    swap._spec(monkeypatch, dispatch=dispatch)
    swap._resources(store)
    seed_actor(conn, request_actor())
    chunk = swap._mint(store, conn, "ssh_node", meta_extra={"requires": {"gpu": 1}})
    n, created = jobrun.put(
        conn,
        "swap-three",
        "coordinator",
        actor=jobapi.WORKER_ACTOR,
        thing=True,
        title="synthetic coordinator",
        requires={"gpu": 1},
    )
    conn.commit()
    assert created

    # Count calls to the genuine JobHandler.put without changing its behavior.
    parents: list[Any] = []
    real_put = JobHandler.put

    def observed_put(self: JobHandler, **kw: Any) -> Any:
        parents.append(kw.get("parent_id"))
        if operation == "during":
            # The dispatch passed its first check. Lose the grant immediately
            # before the real handler opens the child's insertion transaction.
            assert run_state.give_back(store, n, grant=taken.claim)
            again = coordinator._claim_jobs(conn, limit=1)
            conn.commit()
            assert [row[0] for row in again] == [n]
            assert swap._get(conn, n).claim_generation == 3
            conn.commit()
        return real_put(self, **kw)

    monkeypatch.setattr(JobHandler, "put", observed_put)

    # Generation one parks through a genuine Yield, refunds and is woken.
    wait = WakeWhen("children_done", {"child_job_ids": [chunk.id]})
    replies.append(Yield({"slice": 1}, wait))
    assert coordinator.run_coordinator_pass(store, limit=1) == {
        "claimed": 1,
        "ok": 1,
        "failed": 0,
    }
    (old,) = seen
    conn.commit()
    assert run_state.wake(store, n)

    # Generation two on the same boot holds the single gpu reservation.
    rows = coordinator._claim_jobs(conn, limit=1)
    conn.commit()
    assert [row[0] for row in rows] == [n]
    new = _build_dispatch_context(store, *rows[0])
    taken = swap._get(conn, n)
    conn.commit()
    record = taken.record
    assert record is not None and taken.claim_generation == 2
    assert claim_holds.captured(old.meta) == jobrun.Claim(n, swap.HOLDER, 1)
    assert claim_holds.captured(new.meta) == jobrun.Claim(n, swap.HOLDER, 2)
    assert native._free(store) == 0 and native._competitor(conn) == []

    # Stale calls raise the way set_meta does and change nothing anywhere.
    before = _state(store, conn, n, record)
    with pytest.raises(RuntimeError, match=LOST):
        old.set_meta(probe="stale")  # existing reference behaviour
    if operation == "cas":
        with pytest.raises(RuntimeError, match=LOST):
            old.cas_meta("cursor", None, "stale")
    if operation == "spawn":
        with pytest.raises(RuntimeError, match=LOST):
            old.spawn_child("swap-three", {}, executor="ssh_node", idem_key="stale")
    assert parents == []
    assert _state(store, conn, n, record) == before

    if operation == "during":
        with pytest.raises(RuntimeError, match=LOST):
            new.spawn_child("swap-three", {}, executor="ssh_node", idem_key="late")
        assert parents == [record]
        assert jobapi.runs(conn, jobapi.Where(parent=record)) == []
        assert swap._get(conn, n).claim_generation == 3 and native._free(store) == 0
        return

    # The current grant compares as normal.
    assert new.cas_meta("cursor", None, 1) is True
    assert new.cas_meta("cursor", None, 2) is False
    assert new.cas_meta("cursor", 1, 3) is True
    if operation == "cas":
        with pytest.raises(RuntimeError, match=LOST):
            old.cas_meta("cursor", 3, "stale")  # a matching value is still fenced
    assert (new.meta_now() or {})["cursor"] == 3

    # The current grant mints one child under the coordinator's record.
    child_id = new.spawn_child("swap-three", {}, executor="ssh_node", idem_key="fresh")
    child = swap._get(conn, child_id)
    held = swap._get(conn, n)
    under = [r.id for r in jobapi.runs(conn, jobapi.Where(parent=record))]
    conn.commit()
    assert len(parents) == 1 and under == [child_id]
    assert child.parent == record and child.executor == "ssh_node"
    assert child.state == "queued" and child.reserved is None
    assert held.reserved == taken.reserved and held.claim_generation == 2
    assert native._free(store) == 0
