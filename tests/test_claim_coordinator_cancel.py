"""A cancel inside a generation-two coordinator slice settles exactly once.

Generation one parks through a genuine Yield and a real wake requeues it. The
real pass takes generation two on the same boot. An operator cancel then lands
while the plugin runs. The run must reach one terminal state with one refund
and no new checkpoint, and the competing simulation chunk must take the gpu.
"""

from __future__ import annotations

from typing import Any

import pytest

from precis import jobrun
from precis.workers import claim_holds, run_state
from precis.workers.executors import coordinator
from precis.workers.executors._context import DispatchContext
from precis.workers.executors._yield import Done, WakeWhen, Yield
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

GPU = {"requires": {"gpu": 1}}
OK = {"claimed": 1, "ok": 1, "failed": 0}
IDLE = {"claimed": 0, "ok": 0, "failed": 0}


def _parked_and_woken(
    store: Any, conn: Any, monkeypatch: pytest.MonkeyPatch, second: Any
) -> tuple[int, int, list[int | None]]:
    """Generation one yields and refunds, then a real wake requeues it."""
    generations: list[int | None] = []
    waits: list[WakeWhen] = []

    def dispatch(ctx: DispatchContext, spec: Any) -> Any:
        grant = claim_holds.captured(ctx.meta)
        generations.append(None if grant is None else grant.generation)
        if len(generations) == 1:
            return Yield({"slice": 1}, waits[0])
        return second(ctx, waits[0])

    swap._spec(monkeypatch, dispatch=dispatch)
    swap._resources(store)
    chunk = swap._mint(store, conn, "ssh_node", meta_extra=GPU).id
    waits.append(WakeWhen("children_done", {"child_job_ids": [chunk]}))
    n = swap._mint(store, conn, "coordinator", meta_extra=GPU).id
    conn.commit()
    assert coordinator.run_coordinator_pass(store, limit=1) == OK
    parked = swap._get(conn, n)
    conn.commit()
    assert parked.state == "waiting_children" and parked.reserved is None
    assert parked.data["coordinator_state"] == {"slice": 1}
    assert native._free(store) == 1
    assert run_state.wake(store, n)
    return n, chunk, generations


def _settled(store: Any, conn: Any, n: int, chunk: int, state: str) -> Any:
    """One terminal state, no lease or debit, the old checkpoint, a free gpu."""
    ended = swap._get(conn, n)
    conn.commit()
    assert ended.state == state
    assert ended.reserved is None and ended.lease_until is None
    assert ended.data["coordinator_state"] == {"slice": 1}
    assert native._free(store) == 1
    assert native._competitor(conn) == [chunk]
    return ended


@pytest.mark.parametrize(
    ("reply", "state", "counts", "summaries"),
    [
        ("yield", "cancelled", OK, []),
        ("done", "succeeded", OK, ["finished anyway"]),
        ("raise", "failed", {"claimed": 1, "ok": 0, "failed": 1}, []),
    ],
)
def test_cancel_during_generation_two_dispatch_settles_once(
    store: Any,
    job_store_connection: Any,
    monkeypatch: pytest.MonkeyPatch,
    reply: str,
    state: str,
    counts: dict[str, int],
    summaries: list[str],
) -> None:
    """A cancellation during the second slice settles once and refunds one GPU."""
    conn = job_store_connection
    seen: dict[str, Any] = {}

    def second(ctx: DispatchContext, wait: WakeWhen) -> Any:
        # A genuine operator cancel, committed on its own transaction mid-slice.
        seen["cancel"] = run_state.cancel(store, ctx.ref_id)
        seen["noticed"] = ctx.is_cancel_requested()
        # The single gpu is debited once and the chunk cannot book it twice.
        seen["held"] = (native._free(store), native._competitor(conn))
        if reply == "raise":
            raise RuntimeError("plugin failed after the cancel")
        if reply == "done":
            return Done("finished anyway")
        return Yield({"slice": 2}, wait)

    n, chunk, generations = _parked_and_woken(store, conn, monkeypatch, second)
    out = coordinator.run_coordinator_pass(store, limit=1)
    assert generations == [1, 2]
    assert seen == {"cancel": "cancel_requested", "noticed": True, "held": (0, [])}
    ended = _settled(store, conn, n, chunk, state)
    assert out == counts
    assert native._summaries(conn, n) == summaries
    assert reply != "raise" or "plugin failed" in (ended.error or "")
    assert coordinator.run_coordinator_pass(store, limit=1) == IDLE


def test_cancel_before_generation_two_handler_never_dispatches(
    store: Any, job_store_connection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel between the second claim and begin cancels the run and never calls the handler."""
    conn = job_store_connection

    def second(ctx: DispatchContext, wait: WakeWhen) -> Any:
        raise AssertionError("handler reached after a cancel")

    n, chunk, generations = _parked_and_woken(store, conn, monkeypatch, second)
    # The pass's own claim then begin, stepped so the cancel lands between them.
    rows = coordinator._claim_jobs(conn, limit=1)
    conn.commit()
    assert [row[0] for row in rows] == [n] and native._free(store) == 0
    grant = claim_holds.captured(rows[0][2])
    assert grant == jobrun.Claim(n, swap.HOLDER, 2)
    assert run_state.cancel(store, n) == "cancel_requested"
    assert run_state.begin(store, n, grant) == "cancelled"
    assert run_state.begin(store, n, grant) == "lost"
    _settled(store, conn, n, chunk, "cancelled")
    assert coordinator.run_coordinator_pass(store, limit=1) == IDLE
    assert generations == [1]
