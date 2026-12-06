"""Worker-held run transitions preserve status, metadata and transaction effects."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import ANY, Mock

import pytest
from psycopg import Connection

from precis import jobapi
from precis.plans import lanes
from precis.store import Store
from precis.store._resource_slots_ops import reserve_resource_slots
from precis.store.types import Tag
from precis.workers import run_state
from precis.workers.executors import claude_inproc
from precis.workers.executors._common import (
    _ERROR_META_CAP,
    RUNNING,
    TERMINAL,
    WAITING,
    _error_meta,
    set_status,
)
from tests.test_executors_common import _meta_of

pytestmark = pytest.mark.db


def _job(store: Store, *, state: str = RUNNING, **data: Any) -> int:
    ref = store.insert_ref(kind="job", slug=None, title="run transition", meta=data)
    store.add_tag(
        ref.id, Tag.closed("STATUS", state), set_by="system", replace_prefix=True
    )
    return ref.id


def _run(store: Store, run: int) -> jobapi.Run:
    with store.pool.connection() as conn:
        row = jobapi.get(conn, run)
    assert row is not None
    return row


@pytest.mark.parametrize("state", TERMINAL)
@pytest.mark.parametrize("with_connection", [False, True])
def test_finish_returns_the_reservation_and_wakes_the_oldest_lane_waiter_like_set_status(
    store: Store, state: str, with_connection: bool
) -> None:
    future = int((datetime.now(UTC) + timedelta(minutes=10)).timestamp())
    wake = {
        "kind": "at_time",
        "payload": {"ts": future, "why": f"{lanes.LANE_PARK_WHY}lane full"},
    }
    outcomes = []
    for use_finish in (False, True):
        store.sync_host_resource_slots("maple", {"gpu": 1})
        with store.tx() as conn:
            assert reserve_resource_slots(conn, "maple", {"gpu": 1})
        running = _job(
            store,
            job_type="run_slice",
            lane="devin",
            reserved={"host": "maple", "slots": {"gpu": 1}},
        )
        oldest = _job(
            store,
            state="waiting_time",
            job_type="run_slice",
            lane_wait=["devin"],
            wake_when=wake,
        )
        newer = _job(
            store,
            state="waiting_time",
            job_type="run_slice",
            lane_wait=["devin"],
            wake_when=wake,
        )
        assert (
            next(
                slot.free
                for slot in store.resource_slots_for_host("maple")
                if slot.resource == "gpu"
            )
            == 0
        )

        with store.tx() if with_connection else nullcontext() as conn:
            if use_finish:
                assert run_state.finish(store, running, state, conn=conn) is True
            else:
                set_status(store, running, state, conn=conn)

        finished, first, second = (_run(store, ref) for ref in (running, oldest, newer))
        first_meta, second_meta = (_meta_of(store, ref) for ref in (oldest, newer))
        free = next(
            slot.free
            for slot in store.resource_slots_for_host("maple")
            if slot.resource == "gpu"
        )
        outcomes.append(
            (
                finished.state,
                finished.reserved is not None,
                free,
                first.state,
                first_meta.get("lane_woken"),
                first_meta["wake_when"]["payload"]["ts"]
                <= int(datetime.now(UTC).timestamp()),
                second.state,
                second_meta.get("lane_woken"),
                second_meta["wake_when"] == wake,
            )
        )
        for ref in (running, oldest, newer):
            store.retire_ref(ref)

    assert (
        outcomes
        == [(state, False, 1, "waiting_time", True, True, "waiting_time", None, True)]
        * 2
    )


@pytest.mark.parametrize(
    "reason",
    ["worker failed", "context\n" * _ERROR_META_CAP + "end"],
    ids=["short", "long"],
)
@pytest.mark.parametrize("with_connection", [False, True])
def test_finish_records_the_capped_error_and_terminal_status_together(
    store: Store, reason: str, with_connection: bool
) -> None:
    run = _job(store, marker="kept")

    with store.tx() if with_connection else nullcontext() as conn:
        assert run_state.finish(store, run, "failed", error=reason, conn=conn) is True

    row = _run(store, run)
    assert row.state == "failed"
    assert _meta_of(store, run)["error"] == _error_meta(reason)
    assert row.data["marker"] == "kept"


@pytest.mark.parametrize("state", [*TERMINAL, RUNNING, "queued", *WAITING])
def test_dispatch_context_finishes_terminal_states_and_keeps_nonterminal_writes(
    store: Store, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    store.sync_host_resource_slots("maple", {"gpu": 1})
    with store.tx() as conn:
        assert reserve_resource_slots(conn, "maple", {"gpu": 1})
    reservation = {"host": "maple", "slots": {"gpu": 1}}
    run = _job(store, reserved=reservation, marker="kept")
    ctx = claude_inproc._build_dispatch_context(store, run, "run transition", {})
    finish = Mock(wraps=run_state.finish)
    monkeypatch.setattr(run_state, "finish", finish)

    ctx.set_status(state)

    row = _run(store, run)
    terminal = state in TERMINAL
    assert row.state == state
    assert row.reserved == (None if terminal else reservation)
    assert row.data["marker"] == "kept"
    assert next(
        slot.free
        for slot in store.resource_slots_for_host("maple")
        if slot.resource == "gpu"
    ) == (1 if terminal else 0)
    if terminal:
        finish.assert_called_once_with(store, run, state, conn=ANY)
        assert finish.call_args.kwargs["conn"] is not None
    else:
        finish.assert_not_called()


@pytest.mark.parametrize("with_connection", [False, True])
@pytest.mark.parametrize("state", [RUNNING, "queued", "yielded", *WAITING, "unknown"])
def test_finish_rejects_a_nonterminal_state_before_writing_anything(
    store: Store, state: str, with_connection: bool
) -> None:
    run = _job(store, marker="kept")
    before = (_run(store, run).state, _meta_of(store, run))

    with store.tx() if with_connection else nullcontext() as conn:
        with pytest.raises(ValueError, match="terminal state"):
            run_state.finish(store, run, state, error="must not land", conn=conn)

    after = _run(store, run)
    assert (after.state, _meta_of(store, run)) == before


@pytest.mark.parametrize("state", WAITING)
@pytest.mark.parametrize("with_connection", [False, True])
def test_wake_leaves_a_waiting_run_queued_with_metadata_unchanged(
    store: Store, state: str, with_connection: bool
) -> None:
    run = _job(
        store,
        state=state,
        marker="kept",
        wake_when={"kind": "at_time", "payload": {"ts": 123}},
    )
    before = _meta_of(store, run)

    with store.tx() if with_connection else nullcontext() as conn:
        assert run_state.wake(store, run, conn=conn) is True

    assert _run(store, run).state == "queued"
    assert _meta_of(store, run) == before


@pytest.mark.parametrize("state", TERMINAL)
@pytest.mark.parametrize(
    "reason",
    [None, "run closed", "context\n" * _ERROR_META_CAP + "end"],
    ids=["absent", "short", "long"],
)
@pytest.mark.parametrize("with_connection", [False, True])
def test_close_returns_the_reservation_and_records_the_terminal_state_and_error(
    store: Store, state: str, reason: str | None, with_connection: bool
) -> None:
    store.sync_host_resource_slots("maple", {"gpu": 1})
    with store.tx() as conn:
        assert reserve_resource_slots(conn, "maple", {"gpu": 1})
    run = _job(
        store,
        state="waiting_children",
        marker="kept",
        reserved={"host": "maple", "slots": {"gpu": 1}},
    )
    assert (
        next(
            slot.free
            for slot in store.resource_slots_for_host("maple")
            if slot.resource == "gpu"
        )
        == 0
    )

    with store.tx() if with_connection else nullcontext() as conn:
        assert run_state.close(store, run, state, error=reason, conn=conn) is True

    row = _run(store, run)
    assert row.state == state
    assert row.reserved is None
    assert row.data["marker"] == "kept"
    meta = _meta_of(store, run)
    if reason is None:
        assert "error" not in meta
    else:
        assert meta["error"] == _error_meta(reason)
    assert (
        next(
            slot.free
            for slot in store.resource_slots_for_host("maple")
            if slot.resource == "gpu"
        )
        == 1
    )


@pytest.mark.parametrize("with_connection", [False, True])
@pytest.mark.parametrize(
    "state", [RUNNING, "queued", "yielded", *WAITING, "cancel_requested", "unknown"]
)
def test_close_rejects_a_nonterminal_state_before_writing_anything(
    store: Store, state: str, with_connection: bool
) -> None:
    run = _job(store, state="waiting_children", marker="kept")
    before = (_run(store, run).state, _meta_of(store, run))

    with store.tx() if with_connection else nullcontext() as conn:
        with pytest.raises(ValueError, match="terminal state"):
            run_state.close(store, run, state, error="must not land", conn=conn)

    assert (_run(store, run).state, _meta_of(store, run)) == before


@pytest.mark.parametrize("with_connection", [False, True])
@pytest.mark.parametrize("state", [RUNNING, "queued", "yielded", *TERMINAL, "unknown"])
def test_park_rejects_a_nonwaiting_state_before_writing_anything(
    store: Store, state: str, with_connection: bool
) -> None:
    run = _job(store, marker="kept")
    before = (_run(store, run).state, _meta_of(store, run))

    with store.tx() if with_connection else nullcontext() as conn:
        with pytest.raises(ValueError, match="waiting state"):
            run_state.park(store, run, state, wake={"kind": "manual_kick"}, conn=conn)

    after = _run(store, run)
    assert (after.state, _meta_of(store, run)) == before


@pytest.mark.parametrize("with_connection", [False, True])
def test_give_back_leaves_the_run_yielded(store: Store, with_connection: bool) -> None:
    run = _job(store, marker="kept")
    before = _meta_of(store, run)

    with store.tx() if with_connection else nullcontext() as conn:
        assert run_state.give_back(store, run, conn=conn) is True

    row = _run(store, run)
    assert row.state == "yielded"
    assert _meta_of(store, run) == before


@pytest.mark.parametrize("state", WAITING)
@pytest.mark.parametrize(
    "wake",
    [None, {}, {"kind": "at_time", "payload": {"ts": 123}}],
    ids=["absent", "empty", "at_time"],
)
@pytest.mark.parametrize("with_connection", [False, True])
def test_park_keeps_the_given_state_and_wake_condition(
    store: Store, state: str, wake: dict | None, with_connection: bool
) -> None:
    run = _job(store, marker="kept")
    before = _meta_of(store, run)

    with store.tx() if with_connection else nullcontext() as conn:
        assert run_state.park(store, run, state, wake=wake, conn=conn) is True

    row = _run(store, run)
    assert row.state == state
    assert _meta_of(store, run) == {
        **before,
        **({"wake_when": wake} if wake is not None else {}),
    }


@pytest.mark.parametrize("transition", ["finish", "park"])
def test_an_owned_transaction_rolls_back_metadata_when_the_status_write_fails(
    store: Store, monkeypatch: pytest.MonkeyPatch, transition: str
) -> None:
    run = _job(store, marker="kept")
    before = (_run(store, run).state, _meta_of(store, run))

    def fail_status(
        store: Store, ref_id: int, state: str, *, conn: Connection | None = None
    ) -> None:
        assert conn is not None
        row = jobapi.get(conn, ref_id)
        assert row is not None
        assert row.state == RUNNING
        if transition == "finish":
            assert row.error == "must roll back"
        else:
            assert row.wake == {"kind": "at_time"}
        raise RuntimeError("status write failed")

    monkeypatch.setattr(run_state, "set_status", fail_status)
    with pytest.raises(RuntimeError, match="status write failed"):
        if transition == "finish":
            run_state.finish(store, run, "failed", error="must roll back")
        else:
            run_state.park(store, run, "waiting_time", wake={"kind": "at_time"})

    after = _run(store, run)
    assert (after.state, _meta_of(store, run)) == before


@pytest.mark.parametrize("with_connection", [False, True])
@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("queued", "cancelled"),
        ("yielded", "cancelled"),
        (RUNNING, "cancel_requested"),
        ("submitted", "cancel_requested"),
        *((state, "cancel_requested") for state in WAITING),
    ],
)
def test_cancel_returns_the_resulting_state_and_preserves_metadata(
    store: Store, state: str, expected: str, with_connection: bool
) -> None:
    run = _job(
        store,
        state=state,
        marker="kept",
        wake_when={"kind": "at_time", "payload": {"ts": 123}},
    )
    before = _meta_of(store, run)

    with store.tx() if with_connection else nullcontext() as conn:
        assert run_state.cancel(store, run, conn=conn) == expected

    assert _run(store, run).state == expected
    after = _meta_of(store, run)
    if expected in TERMINAL:
        stamped = {"finished_at", "wall_s", "node", "footprint"}
        assert stamped <= after.keys()
        after = {key: value for key, value in after.items() if key not in stamped}
    assert after == before


@pytest.mark.parametrize("with_connection", [False, True])
@pytest.mark.parametrize("state", [None, "cancel_requested", *TERMINAL])
def test_cancel_without_a_state_or_already_stopping_writes_nothing(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    state: str | None,
    with_connection: bool,
) -> None:
    run = (
        store.insert_ref(
            kind="job", slug=None, title="no state", meta={"marker": "kept"}
        ).id
        if state is None
        else _job(store, state=state, marker="kept")
    )
    before = (set(store.tags_for(run)), _meta_of(store, run))
    add_tag = Mock(wraps=store.add_tag)
    set_status = Mock(wraps=run_state.set_status)
    monkeypatch.setattr(store, "add_tag", add_tag)
    monkeypatch.setattr(run_state, "set_status", set_status)

    with store.tx() if with_connection else nullcontext() as conn:
        assert run_state.cancel(store, run, conn=conn) == state

    add_tag.assert_not_called()
    set_status.assert_not_called()
    assert (set(store.tags_for(run)), _meta_of(store, run)) == before
