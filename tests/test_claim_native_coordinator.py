"""A native coordinator slice is fenced by the grant its own take captured.

Generation one parks through a genuine Yield and a wake requeues it. The real
claim then takes generation two on the same worker. Late writes from the first
slice must leave the run, its events and the shared budget untouched. The second
slice renews with its own grant, then parks or finishes and refunds once.
"""

from __future__ import annotations

from typing import Any

import pytest

from precis import jobrun
from precis.workers import claim_holds, run_state
from precis.workers.executors import _common as common
from precis.workers.executors import coordinator
from precis.workers.executors._context import DispatchContext
from precis.workers.executors._dispatch import _build_dispatch_context
from precis.workers.executors._yield import Done, WakeWhen, Yield
from tests import test_job_swap_3 as swap

job_run_enabled = swap.job_run_enabled
job_store_connection = swap.job_store_connection
worker_setup = swap.worker_setup
no_legacy = swap.no_legacy
HOST = swap.HOLDER.host

pytestmark = [
    pytest.mark.db,
    pytest.mark.usefixtures("job_run_enabled", "worker_setup", "no_legacy"),
]


def _free(store: Any) -> int:
    return store.resource_slots_for_host(HOST)[0].free


def _snapshot(store: Any, conn: Any, n: int) -> tuple[Any, ...]:
    state = (swap._get(conn, n), jobrun.history(conn, [n]), _free(store))
    conn.commit()
    return state


def _summaries(conn: Any, n: int) -> list[str]:
    events = jobrun.history(conn, [n], names=["job.summary"])
    conn.commit()
    return [event.payload["text"] for event in events]


def _competitor(conn: Any) -> list[int]:
    """The simulation chunk asks the same worker for the same single gpu."""
    rows = common.claim_executor_jobs(conn, executor="ssh_node", limit=1, node=HOST)
    conn.rollback()
    return [row[0] for row in rows]


@pytest.mark.parametrize("fresh", ["park", "finish"])
def test_generation_two_slice_is_fenced_and_settles_once(
    store: Any, job_store_connection: Any, monkeypatch: pytest.MonkeyPatch, fresh: str
) -> None:
    """Only generation two can renew, finish and free the GPU after a retake."""
    conn = job_store_connection
    seen: list[DispatchContext] = []
    replies: list[Any] = []

    def dispatch(ctx: DispatchContext, spec: Any) -> Any:
        seen.append(ctx)
        return replies.pop(0)

    swap._spec(monkeypatch, dispatch=dispatch)
    swap._resources(store)
    gpu = {"requires": {"gpu": 1}}
    chunk = swap._mint(store, conn, "ssh_node", meta_extra=gpu)
    n = swap._mint(store, conn, "coordinator", meta_extra=gpu).id
    conn.commit()
    wait = WakeWhen("children_done", {"child_job_ids": [chunk.id]})

    # Generation one parks through a genuine Yield, refunds, then wakes.
    replies.append(Yield({"slice": 1}, wait))
    assert coordinator.run_coordinator_pass(store, limit=1) == {
        "claimed": 1,
        "ok": 1,
        "failed": 0,
    }
    (old,) = seen
    assert swap._get(conn, n).state == "waiting_children" and _free(store) == 1
    conn.commit()
    assert run_state.wake(store, n)

    # Generation two on the same worker holds the one reservation.
    rows = coordinator._claim_jobs(conn, limit=1)
    conn.commit()
    assert [row[0] for row in rows] == [n]
    new = _build_dispatch_context(store, *rows[0])
    taken = swap._get(conn, n)
    assert taken.claim_generation == 2 and taken.claimed_by == swap.HOLDER
    assert claim_holds.captured(old.meta) == jobrun.Claim(n, swap.HOLDER, 1)
    assert taken.reserved is not None and _free(store) == 0
    conn.commit()
    assert _competitor(conn) == []

    # Late callbacks of the first slice must not settle, park, log or annotate.
    before = _snapshot(store, conn, n)
    for late in (
        Done("late summary", summary_meta={"late": True}),
        Done("late failure", success=False),
        Yield({"slice": "late"}, wait),
        None,
    ):
        coordinator._persist_dispatch_result(store, n, late, ctx=old)
    assert not coordinator._LeaseKeepalive(store, n, old.meta)._renew_once()
    assert _snapshot(store, conn, n) == before

    # One keepalive tick, with no thread and no sleep, spends the captured
    # grant even after the plugin rewrites its scratch copy of claim fields.
    tick = coordinator._LeaseKeepalive(store, n, new.meta)
    new.meta.update(claim_generation=1, lease_boot_id="stale-boot")
    assert tick._renew_once()
    assert swap._get(conn, n).lease_until > before[0].lease_until
    conn.commit()

    # The fresh slice still parks or finishes and refunds its single hold.
    replies.append(
        Yield({"slice": 2}, wait)
        if fresh == "park"
        else Done("fresh", summary_meta={"fresh": True})
    )
    coordinator._run_one(new)
    assert len(seen) == 2 and seen[-1] is new
    ended = swap._get(conn, n)
    conn.commit()
    assert ended.reserved is None and ended.lease_until is None
    assert _free(store) == 1 and "late" not in ended.data
    if fresh == "park":
        assert ended.state == "waiting_children" and ended.claimed_by is None
        assert ended.data["coordinator_state"] == {"slice": 2}
        assert _summaries(conn, n) == []
    else:
        assert ended.state == "succeeded" and ended.data["fresh"] is True
        assert ended.data["coordinator_state"] == {"slice": 1}
        assert _summaries(conn, n) == ["fresh"]
    assert _competitor(conn) == [chunk.id]


@pytest.mark.parametrize(
    "case",
    [
        "before_dispatch",
        "at_yield",
        "provider_failure",
        "unknown_wake",
        "invalid_reply",
    ],
)
def test_coordinator_stops_and_refunds_the_grant(
    store: Any, job_store_connection: Any, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from typing import cast

    conn = job_store_connection
    ran = []

    def dispatch(ctx: DispatchContext, spec: Any) -> Any:
        ran.append(ctx.ref_id)
        if case == "at_yield":
            assert jobrun.cancel(conn, ctx.ref_id) == "cancel_requested"
            conn.commit()
            return Yield({"cursor": 1}, WakeWhen("at_time", {"ts": 0}))
        if case == "provider_failure":
            return Done("validation failed", success=False)
        if case == "unknown_wake":
            return Yield({"cursor": 2}, WakeWhen(cast(Any, "bogus"), {}))
        return object()

    swap._spec(monkeypatch, dispatch=dispatch)
    swap._resources(store)
    n = swap._mint(store, conn, "coordinator", meta_extra={"requires": {"gpu": 1}}).id
    conn.commit()
    if case == "before_dispatch":
        claim = coordinator._claim_jobs

        def claim_then_cancel(connection: Any, *, limit: int) -> Any:
            rows = claim(connection, limit=limit)
            assert jobrun.cancel(connection, n) == "cancel_requested"
            return rows

        monkeypatch.setattr(coordinator, "_claim_jobs", claim_then_cancel)

    result = coordinator.run_coordinator_pass(store, limit=1)
    assert result["claimed"] == 1
    assert ran == ([] if case == "before_dispatch" else [n])
    run = swap._get(conn, n)
    cancelled = case in {"before_dispatch", "at_yield"}
    assert run.state == ("cancelled" if cancelled else "failed")
    assert run.reserved is None and _free(store) == 1
    assert "coordinator_state" not in (run.data or {})
    if case == "provider_failure":
        assert _summaries(conn, n) == ["validation failed"]
    if case in {"unknown_wake", "invalid_reply"}:
        assert result["failed"] == 1 and run.error
