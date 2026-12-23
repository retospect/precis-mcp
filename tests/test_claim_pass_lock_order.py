"""A claim pass must take ``resource_slots`` rows in ``lock_order`` across candidates.

One pass admits several candidates in rank order inside one transaction, and a
taken or refused candidate keeps its row locks. A CPU and memory request ranked
ahead of an account request reaches the account row last, while every refund
reaches it first. Some passes wait behind ``peer1``, which holds only
the account row and never asks for another, so no deadlock can form. A third
backend reads ``pg_blocking_pids`` and probes the later rows with NOWAIT.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace

import pytest

from precis.jobrun import Claim
from precis.store import _resource_slots_ops as ops
from precis.workers.admission import Footprint
from precis.workers.executors import _common
from tests import test_jobrun_claim as claim
from tests import test_unified_worker_admission as unified
from tests.test_claim_refund_order import _ROW, _held
from tests.test_unified_worker_admission import (
    CAP,
    HOST,
    _await_slot_wait,
    _check,
    _end,
    _queue,
)

job_store_connection = unified.job_store_connection
node = unified.node

NAME, LANE = unified.ROLES["simulation"]
ACCOUNT = "account:synthetic"
SIM = Footprint(mem_mb=2048, cpu_milli=1000)  # CPU and memory only
ACCT = replace(SIM, account={ACCOUNT: 1})  # the account sorts before both
OVER = replace(SIM, mem_mb=CAP["mem_mb"] + 1)  # CPU debits, memory refuses, CPU refunds
ORDER = [resource for resource, _ in ops.lock_order(ACCT.requirements())]
# first request, account also in requires, limit, type cap, pass waits, claimed in order
CASES = {
    "taken": (SIM, False, 2, None, False, "a"),
    "refused": (OVER, False, 2, None, True, "b"),
    "refused_at_limit_one_and_cap_one": (OVER, False, 1, 1, True, "b"),
    "limit_type_cap_one_skips_second": (SIM, False, 2, 1, False, "a"),
    "limit_requires_ranks_account_first": (SIM, True, 2, None, True, "ba"),
}


def _pass(conn, limit, grants):
    """One real claim pass for the simulation lane, as the node worker makes it."""
    rows = _common.claim_executor_jobs(
        conn,
        executor=LANE,
        limit=limit,
        node=HOST,
        reserve_host_id=HOST,
        check_job_type_requires=True,
        reclaim_stale_running=True,
        include_job_types=(NAME,),
    )
    for grant in unified._grants(rows):
        assert grant.run not in grants
        grants[grant.run] = grant
    return [row[0] for row in rows]


def _queued(conn, first, named=False):
    """Queue the CPU and memory request first so it ranks ahead on a tie."""
    requires = {ACCOUNT: 1} if named else None
    return {
        "a": _queue(conn, "simulation", asdict(first)),
        "b": _queue(conn, "simulation", asdict(ACCT), requires),
    }


def _settle(conn, holder, ids, work, claimed, grants):
    """Only the claimed runs hold units. Ending them restores every counter."""
    _check(conn, holder, *((ids[k], work[k]) for k in claimed))
    for k in work.keys() - set(claimed):
        run = claim._get(conn, ids[k])
        assert run.state == "queued" and run.reserved is None
    for k in claimed:
        _end(conn, ids[k], grants[ids[k]])
    _check(conn, holder)


def test_control_uncontended_pass_takes_both_in_queue_order(node):
    """An uncontended pass with limit two claims the CPU and memory run before the account run."""
    c, holder = node
    grants: dict[int, Claim] = {}
    ids = _queued(c, SIM)
    assert _pass(c, 2, grants) == [ids["a"], ids["b"]]
    _settle(c, holder, ids, {"a": SIM, "b": ACCT}, "ab", grants)


@pytest.mark.parametrize("case", list(CASES))
def test_claim_waits_on_account_before_holding_cpu(node, store, monkeypatch, case):
    """A pass waiting for the account row leaves CPU and memory rows unlocked."""
    first, named, limit, cap, waits, claimed = CASES[case]
    c, holder = node
    grants: dict[int, Claim] = {}
    assert ORDER == [ACCOUNT, "cpu_milli", "mem_mb"]
    if cap is not None:
        monkeypatch.setitem(_common._MAX_RUNNING_DEFAULTS, NAME, cap)
    ids = _queued(c, first, named)
    with (
        store.pool.connection() as peer1,
        store.pool.connection() as watch,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        pids = [x.info.backend_pid for x in (c, peer1, watch)]
        assert len(set(pids)) == 3
        # Stand-in for a refund that has taken its first row in lock_order.
        assert peer1.execute(_ROW, (HOST, ACCOUNT)).fetchone() == (1,)
        c.execute("SET LOCAL lock_timeout = '10s'")  # bounds a stuck claim
        waiter, held = pool.submit(_pass, c, limit, grants), []
        try:
            if waits:
                blockers, tables = _await_slot_wait(watch, waiter, pids[0])
                assert blockers == [pids[1]] and tables == ["resource_slots"]
                held = [r for r in ORDER[1:] if _held(watch, r)]
            else:
                waiter.result(timeout=15)  # returns while peer1 still holds the row
        finally:
            peer1.rollback()  # free the account row whatever the verdict
        got = waiter.result(timeout=15)
    assert held == [], f"claim waited on {ACCOUNT} while holding {held}"
    assert got == [ids[k] for k in claimed]
    if case == "taken":
        _check(c, holder, (ids["a"], first))
        second = claim._get(c, ids["b"])
        assert second.state == "queued" and second.reserved is None
        c.commit()
        assert _pass(c, 2, grants) == [ids["b"]]
        claimed += "b"
    _settle(c, holder, ids, {"a": first, "b": ACCT}, claimed, grants)


def test_wait_is_still_allowed_on_a_later_key(node, store):
    """A later key cannot be the far end of an inverted lock cycle."""
    c, holder = node
    grants: dict[int, Claim] = {}
    work = {"a": SIM, "b": replace(SIM, vram_mb=1024)}
    ids = {key: _queue(c, "simulation", asdict(fp)) for key, fp in work.items()}
    with (
        store.pool.connection() as peer,
        store.pool.connection() as watch,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        assert peer.execute(_ROW, (HOST, "vram_mb")).fetchone() == (1,)
        c.execute("SET LOCAL lock_timeout = '10s'")
        waiter = pool.submit(_pass, c, 2, grants)
        try:
            blockers, tables = _await_slot_wait(watch, waiter, c.info.backend_pid)
            assert blockers == [peer.info.backend_pid] and tables == ["resource_slots"]
            assert _held(watch, "cpu_milli") and _held(watch, "mem_mb")
            assert not _held(watch, ACCOUNT)
        finally:
            peer.rollback()
        assert waiter.result(timeout=15) == [ids["a"], ids["b"]]
    _settle(c, holder, ids, work, "ab", grants)


def test_waiting_run_keeps_old_debit_if_the_refund_would_invert(node, store):
    """With the account row locked, the pass claims only the other run and keeps the old debit."""
    c, holder = node
    grants: dict[int, Claim] = {}
    ids = _queued(c, SIM)
    slots = {ACCOUNT: 1}
    old = {"host": HOST, "slots": slots}
    assert ops.reserve_resource_slots(c, HOST, slots)
    unified.fixtures.seed_run_fields(c, ids["b"], reserved=old)
    before = claim._get(c, ids["b"])
    c.commit()
    with store.pool.connection() as peer:
        assert peer.execute(_ROW, (HOST, ACCOUNT)).fetchone() == (1,)
        c.execute("SET LOCAL lock_timeout = '2s'")
        assert _pass(c, 2, grants) == [ids["a"]]
        assert claim._get(c, ids["b"]) == before
        unified._owed(c, SIM.requirements(), old["slots"])
        c.commit()
    assert _pass(c, 2, grants) == [ids["b"]]
    _settle(c, holder, ids, {"a": SIM, "b": ACCT}, "ab", grants)


@pytest.mark.parametrize("old_host", ["aspen", "spruce"])
def test_a_recreated_slot_never_inherits_the_old_refund(
    node, store, monkeypatch, old_host
):
    """The wait-order probe saw no original row. A new one has no credit due."""
    import precis_jobrun as jobrun

    c, holder = node
    grants: dict[int, Claim] = {}
    ids = _queued(c, SIM)
    old = {"host": old_host, "slots": {ACCOUNT: 1}}
    unified.fixtures.seed_run_fields(c, ids["b"], reserved=old)
    c.commit()
    original = jobrun.unreserve

    def reappears(connection, number):
        if number == ids["b"]:
            with store.pool.connection() as peer:
                unified.gates._advertise(peer, {ACCOUNT: 1}, host=old_host)
                assert ops.reserve_resource_slots(peer, old_host, {ACCOUNT: 1})
        return original(connection, number)

    with monkeypatch.context() as patch:
        patch.setattr(jobrun, "unreserve", reappears)
        assert _pass(c, 2, grants) == [ids["a"], ids["b"]]
    assert unified.gates._free(c, ACCOUNT, old_host) == 0
    _settle(c, holder, ids, {"a": SIM, "b": ACCT}, "ab", grants)
