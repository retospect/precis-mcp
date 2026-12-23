"""Two executor passes share one node, boot and physical resource budget.

These tests claim synthetic rows through the installed registry lookup. Neither
handler may be invoked. A separate connection verifies committed accounting.
"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import asdict, replace
from threading import Barrier
from time import monotonic
from unittest.mock import Mock

import pytest

from precis import jobapi, jobrun, liveness
from precis.store import _resource_slots_ops as ops
from precis.testing import job_guard
from precis.testing import jobrun as fixtures
from precis.workers import claim_holds, heartbeat, job_types, state_runs
from precis.workers.admission import Footprint
from precis.workers.executors import _common
from precis_worker import holds as physical_holds
from tests import test_claim_gates as gates
from tests import test_jobrun_claim as claim

job_store_connection = fixtures.job_store_connection
HOST = "maple"
CAP = {
    "cpu_milli": 4000,
    "mem_mb": 8192,
    "gpu": 1,
    "vram_mb": 4096,
    "account:synthetic": 1,
    "llm:example": 1,
}
CODE = Footprint(
    mem_mb=3072,
    cpu_milli=2000,
    account={"account:synthetic": 1},
    llm={"llm:example": 1},
)
CHUNK = Footprint(mem_mb=6144, cpu_milli=2500, gpu=1, vram_mb=3072)
SMALL = replace(CHUNK, mem_mb=5120, cpu_milli=2000)
ROLES = {
    "coding": ("synthetic_coding", "job_inproc"),
    "simulation": ("synthetic_simulation_chunk", "ssh_node"),
}


@pytest.fixture
def node(job_store_connection, store, monkeypatch):
    """Advertise a single temporary process with both job types."""
    conn = job_store_connection
    store.sync_host_resource_slots(HOST, CAP)
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setenv("PRECIS_PROCESS", "node")
    monkeypatch.setenv("PRECIS_HOST_NAME", HOST)
    monkeypatch.setattr(heartbeat, "_boot_id", None)
    monkeypatch.setattr(heartbeat, "_boot_process", None)
    epoch = heartbeat.mint_boot_id("node")
    holder = jobrun.Holder(HOST, "node", epoch)
    assert jobapi.on_run() and liveness.worker_identity() == (epoch, "node", HOST)
    gates._advertise(conn, CAP, meta={"boot_ids": {"node": epoch}})
    handler = Mock(side_effect=AssertionError("claim test must not dispatch"))
    specs = {
        name: job_types.JobTypeSpec(
            name=name,
            params_schema={"type": "object"},
            compatible_executors=frozenset({lane}),
            requires=frozenset(),
            description="Synthetic workload",
            dispatch=handler,
        )
        for name, lane in ROLES.values()
    }
    monkeypatch.setattr(
        job_types,
        "_REGISTRY",
        {k: v for k, v in job_types._REGISTRY.items() if k not in specs},
    )
    monkeypatch.setattr(job_types, "_PLUGIN_SPECS", specs)
    monkeypatch.setattr(_common, "installed_job_types", job_types.known_job_types)
    fixtures.seed_actor(conn, "writer")
    fixtures.seed_actor(conn, jobapi.WORKER_ACTOR)
    fixtures.seed_holder_beat(conn, holder)
    job_guard.refuse_job_row_writes(conn)
    conn.commit()
    try:
        yield conn, holder
    finally:
        conn.rollback()
        job_guard.allow_job_row_writes(conn)
        conn.commit()
        handler.assert_not_called()


def _queue(conn, role, fp, requires=None):
    name, lane = ROLES[role]
    number, created = jobrun.put(
        conn,
        name,
        lane,
        "writer",
        params={},
        requires=requires,
        data={"footprint_req": fp},
        due_at=claim.PAST,
        thing=True,
    )
    assert created
    return number


def _claimed(conn, role):
    name, lane = ROLES[role]
    rows = _common.claim_executor_jobs(
        conn,
        executor=lane,
        limit=1,
        node=HOST,
        reserve_host_id=HOST,
        check_job_type_requires=True,
        reclaim_stale_running=True,
        include_job_types=(name,),
    )
    return _grants(rows)


def _grants(rows):
    grants = []
    for number, _, meta in rows:
        grant = claim_holds.captured(meta)
        assert grant is not None and grant.run == number
        grants.append(grant)
    return grants


def _take(conn, role):
    return [grant.run for grant in _claimed(conn, role)]


def _one(conn, role, number):
    [grant] = _claimed(conn, role)
    assert grant.run == number
    return grant


def _check(conn, holder, *expected):
    """Both the counters and the renewable rows must match the granted demand."""
    used: Counter[str] = Counter()
    held = {}
    for number, fp in expected:
        run = claim._get(conn, number)
        assert run.claimed_by == holder and run.state == "running"
        slots = fp.requirements()
        assert run.reserved and run.reserved["host"] == HOST
        assert run.reserved["slots"] == slots
        assert len(run.reserved["hold_ids"]) == len(slots)
        used.update(slots)
        for key in run.reserved["hold_ids"]:
            assert key not in held
            held[key] = number
    assert {k: gates._free(conn, k) for k in CAP} == {
        k: v - used[k] for k, v in CAP.items()
    }
    rows = conn.execute(
        "SELECT id,resource,units,holder_host,holder_process,holder_boot_id,"
        "expires_at > clock_timestamp() FROM resource_slot_holds WHERE host=%s",
        (HOST,),
    ).fetchall()
    assert {row[0] for row in rows} == set(held)
    assert all(
        row[3:] == (holder.host, holder.process, holder.boot, True) for row in rows
    )
    for number, fp in expected:
        assert {
            k: n for key, k, n, *_ in rows if held[key] == number
        } == fp.requirements()


def _end(conn, number, grant):
    assert grant.run == number
    assert state_runs.finish(conn, number, grant, "succeeded") is not None
    assert state_runs.finish(conn, number, grant, "succeeded") is None


@pytest.mark.parametrize("reason", ["suspended", "job", "pass", "idle"])
def test_filtered_assignment_leaves_every_job_queued(node, monkeypatch, reason):
    """Turning the last selected job off cannot fall through to another job."""
    conn, holder = node
    name, lane = ROLES["coding"]
    other_name = "synthetic_other"
    spec = job_types.get_job_type(name)
    assert spec is not None
    monkeypatch.setitem(ROLES, "other", (other_name, lane))
    monkeypatch.setitem(
        job_types._PLUGIN_SPECS,
        other_name,
        replace(spec, name=other_name),
    )
    other = _queue(conn, "other", asdict(CODE))
    wanted = _queue(conn, "coding", asdict(CODE))
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "" if reason == "idle" else name)
    monkeypatch.delenv("PRECIS_INCLUDE_JOB_TYPES", raising=False)
    monkeypatch.delenv("PRECIS_SUSPENDED_JOB_TYPES", raising=False)
    if reason == "suspended":
        monkeypatch.setenv("PRECIS_SUSPENDED_JOB_TYPES", name)
    if reason in {"job", "pass"}:
        conn.execute(
            "INSERT INTO service_config(host,service,prio) VALUES(%s,%s,0) "
            "ON CONFLICT(host,service) DO UPDATE SET prio=0",
            (HOST, lane if reason == "pass" else name),
        )

    def grab():
        return _common.claim_executor_jobs(
            conn,
            executor=lane,
            limit=1,
            node=HOST,
            reserve_host_id=HOST,
            check_job_type_requires=True,
            reclaim_stale_running=True,
        )

    assert not jobrun.runs(conn, jobrun.Where(job_type=[]))
    assert not grab()
    _check(conn, holder)
    assert all(claim._get(conn, n).state == "queued" for n in (other, wanted))
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", name)
    monkeypatch.delenv("PRECIS_SUSPENDED_JOB_TYPES", raising=False)
    conn.execute(
        "UPDATE service_config SET prio=1 WHERE host=%s AND service=ANY(%s)",
        (HOST, [lane, name]),
    )
    [grant] = _grants(grab())
    assert grant.run == wanted
    assert claim._get(conn, other).state == "queued"
    _end(conn, wanted, grant)
    _check(conn, holder)


@pytest.mark.parametrize("first", list(ROLES))
def test_loser_waits_for_release_and_rollback_restores_capacity(node, store, first):
    """Rollback restores all capacity and the other lane is admitted only after the first run ends."""
    c, holder = node
    work = {"coding": CODE, "simulation": CHUNK}
    second = next(k for k in ROLES if k != first)
    ids = {k: _queue(c, k, asdict(fp)) for k, fp in work.items()}
    c.commit()
    assert _take(c, first) == [ids[first]]
    c.rollback()
    _check(c, holder)
    assert all(claim._get(c, k).state == "queued" for k in ids.values())
    first_grant = _one(c, first, ids[first])
    c.commit()
    with store.pool.connection() as peer, peer.transaction():
        assert peer.info.backend_pid != c.info.backend_pid
        assert _take(peer, second) == []
        _check(peer, holder, (ids[first], work[first]))
        assert claim._get(peer, ids[second]).state == "queued"
        _end(peer, ids[first], first_grant)
    second_grant = _one(c, second, ids[second])
    _check(c, holder, (ids[second], work[second]))
    _end(c, ids[second], second_grant)
    _check(c, holder)


def test_tight_fit_and_a_larger_explicit_floor(node):
    """A 3072 MB floor overrides a 2500 MB estimate and both lanes then fit host capacity exactly."""
    c, holder = node
    code = _queue(c, "coding", asdict(replace(CODE, mem_mb=2500)), {"mem_mb": 3072})
    sim = _queue(c, "simulation", asdict(SMALL))
    code_grant = _one(c, "coding", code)
    sim_grant = _one(c, "simulation", sim)
    _check(c, holder, (code, CODE), (sim, SMALL))
    _end(c, code, code_grant)
    _check(c, holder, (sim, SMALL))
    _end(c, sim, sim_grant)
    _check(c, holder)


def test_simultaneous_claims_have_one_winner(node, store):
    """Each of six simultaneous races admits one lane until its work ends."""
    c, holder = node
    work = {"coding": CODE, "simulation": CHUNK}
    with ThreadPoolExecutor(max_workers=2) as pool:
        for i in range(6):
            ids = {k: _queue(c, k, asdict(fp)) for k, fp in work.items()}
            c.commit()
            barrier = Barrier(2, timeout=10)

            def compete(role, sync=barrier):
                with store.pool.connection() as peer, peer.transaction():
                    peer.execute("SET LOCAL lock_timeout='3s'")
                    sync.wait()
                    return peer.info.backend_pid, role, _claimed(peer, role)

            choices = list(pool.map(compete, list(ids)[:: 1 if i % 2 else -1]))
            assert len({pid for pid, _, _ in choices}) == 2
            winners = [(k, picked) for _, k, picked in choices if picked]
            assert len(winners) == 1
            winner, [won_grant] = winners[0]
            _check(c, holder, (ids[winner], work[winner]))
            _end(c, ids[winner], won_grant)
            for k in ids.keys() - {winner}:
                other_grant = _one(c, k, ids[k])
                _end(c, ids[k], other_grant)
            _check(c, holder)
            c.commit()


@pytest.mark.parametrize(
    "change",
    [
        {"cpu_milli": 4001},
        {"mem_mb": 8193},
        {"vram_mb": 4097},
        {"gpu": 2},
        {"account": {"account:synthetic": 2}},
        {"account": {"account:absent": 1}},
        {"llm": {"llm:example": 2}},
        {"llm": {"account:synthetic": 1}},
        {"cpu_milli": True},
        {"cpu_milli": 0},
        {"mem_mb": 0},
        {"gpu": -1},
        {"mem_mb": 0.1},
        {"mem_mb": "12"},
        {"account": {"account:synthetic": False}},
        {"unknown": 2},
        {"off_host": "false"},
        {"wall_s": -1},
        {"rate": ["missing"]},
        {"cost_usd": 1},
    ],
)
def test_bad_unavailable_or_unchecked_demand_fails_closed(node, change):
    """Oversized, malformed or unknown footprint fields leave the run queued with no debit or hold."""
    c, holder = node
    number = _queue(c, "coding", {**asdict(CODE), **change})
    assert _take(c, "coding") == []
    run = claim._get(c, number)
    assert run.state == "queued" and run.reserved is None
    _check(c, holder)


PAIR = {"coding": CODE, "simulation": SMALL}  # cpu_milli and mem_mb fit exactly
_EXPIRE = (
    "UPDATE resource_slot_holds SET expires_at = now() - interval '1 second' "
    "WHERE id = ANY(%s) AND resource = ANY(%s) RETURNING resource, units"
)


def _holds(conn, number):
    """Every hold row the run still owns, including its current deadline."""
    return conn.execute(
        "SELECT id, resource, units, expires_at FROM resource_slot_holds "
        "WHERE host = %s AND holder = %s ORDER BY id",
        (HOST, f"claim:{number}"),
    ).fetchall()


def _owed(conn, *debits):
    """Free counters equal capacity minus exactly the listed outstanding units."""
    used: Counter[str] = Counter()
    for units in debits:
        used.update(units)
    assert {k: gates._free(conn, k) for k in CAP} == {
        k: v - used[k] for k, v in CAP.items()
    }


@pytest.mark.parametrize("actor", ["cleanup", "worker"])
@pytest.mark.parametrize("swept", [True, False], ids=["sweep_first", "settle_first"])
@pytest.mark.parametrize("gone", [list(CAP), ["mem_mb"]], ids=["full", "part"])
@pytest.mark.parametrize("stale", list(ROLES))
def test_lost_holds_refund_once_and_fence_worker_success(
    node, stale, gone, swept, actor
):
    """Expired holds block renewal and success and refund once without affecting a peer."""
    c, holder = node
    ids = {k: _queue(c, k, asdict(fp)) for k, fp in PAIR.items()}
    grants = {k: _one(c, k, ids[k]) for k in PAIR}
    _check(c, holder, *((ids[k], PAIR[k]) for k in PAIR))
    live = next(k for k in PAIR if k != stale)
    bad, good, fp = ids[stale], ids[live], PAIR[live]
    full = PAIR[stale].requirements()
    old = claim._get(c, bad).reserved["hold_ids"]
    lost = dict(c.execute(_EXPIRE, (old, gone)).fetchall())
    assert lost == {k: n for k, n in full.items() if k in gone}
    kept = {k: n for k, n in full.items() if k not in lost}
    peer = claim._get(c, good), _holds(c, good)
    if swept:
        ops.reclaim_expired_slot_holds(c, can_refund=claim_holds.can_refund_expired)
    debit = kept if swept else full
    _owed(c, debit, fp.requirements())
    # An expired hold is never revived, swept or not. The count reports the loss.
    assert ops.renew_slot_holds(c, old, 600.0) == len(kept)
    if actor == "worker":
        # Worker operation. Same identity and a live lease, but the reservation
        # is lost in full or in part, so success must be refused as a no-op.
        before = claim._get(c, bad), _holds(c, bad)
        assert state_runs.finish(c, bad, grants[stale], "succeeded") is None
        assert (claim._get(c, bad), _holds(c, bad)) == before
        assert before[0].state == "running"
        _owed(c, debit, fp.requirements())
    # Admin force-close. No holder is supplied and only rows still owned refund.
    closed = state_runs.close(c, bad, "failed", error="reservation lost", force=True)
    assert closed is not None and closed.state == "failed" and closed.reserved is None
    for _ in range(2):  # a sweep after settlement finds nothing left to refund
        ops.reclaim_expired_slot_holds(c, can_refund=claim_holds.can_refund_expired)
        _check(c, holder, (good, fp))
    assert (claim._get(c, good), _holds(c, good)) == peer
    _end(c, good, grants[live])
    _check(c, holder)


_WAITING = (
    "SELECT pg_blocking_pids(%(pid)s::int), ARRAY(SELECT c.relname::text "
    "FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
    "WHERE l.pid = %(pid)s::int AND l.locktype = 'tuple' AND l.granted)"
)


def _await_slot_wait(watch, waiter, pid, limit_s=10.0):
    """Poll a third backend, bounded, until ``pid`` waits behind a row lock."""
    deadline, seen = monotonic() + limit_s, None
    while monotonic() < deadline:
        seen = watch.execute(_WAITING, {"pid": pid}).fetchone()
        if seen[0] and seen[1]:
            return seen
        done, _ = wait([waiter], timeout=0.05)
        assert not done, f"worker B returned without waiting: {waiter.result()!r}"
    raise AssertionError(f"worker B never waited on a row lock, last saw {seen!r}")


@pytest.mark.parametrize("end", ["commit", "rollback"])
@pytest.mark.parametrize("first", list(ROLES))
def test_overlap_waits_on_a_slot_row_until_first_claim_ends(node, store, first, end):
    """A competing claimant waits for the slot lock and wins only on rollback."""
    c, holder = node
    work = {"coding": CODE, "simulation": CHUNK}
    second = next(k for k in ROLES if k != first)
    ids = {k: _queue(c, k, asdict(fp)) for k, fp in work.items()}
    c.commit()
    first_grant = _one(c, first, ids[first])  # worker A, left uncommitted
    _check(c, holder, (ids[first], work[first]))  # debit, holds and run in one tx
    with (
        store.pool.connection() as peer,
        store.pool.connection() as watch,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        assert len({x.info.backend_pid for x in (c, peer, watch)}) == 3
        _check(watch, holder)  # none of A's debit or hold rows is committed
        assert claim._get(watch, ids[first]).state == "queued"
        peer.execute("SET LOCAL lock_timeout = '10s'")  # bounds B if A never ends
        waiter = pool.submit(_claimed, peer, second)  # worker B, same identity
        blockers, tables = _await_slot_wait(watch, waiter, peer.info.backend_pid)
        assert blockers == [c.info.backend_pid] and tables == ["resource_slots"]
        getattr(c, end)()
        won, lost = (first, second) if end == "commit" else (second, first)
        second_grants = waiter.result(timeout=15)
        assert [x.run for x in second_grants] == (
            [ids[second]] if won == second else []
        )
        peer.commit()
    _check(c, holder, (ids[won], work[won]))
    loser = claim._get(c, ids[lost])
    assert loser.state == "queued" and loser.reserved is None
    _end(c, ids[won], first_grant if won == first else second_grants[0])
    lost_grant = _one(c, lost, ids[lost])
    _check(c, holder, (ids[lost], work[lost]))
    _end(c, ids[lost], lost_grant)
    _check(c, holder)
    c.commit()


def test_held_owner_refuses_a_structured_take_and_refunds_all(node, monkeypatch):
    """A hold set after admission blocks the take and restores all capacity."""
    c, holder = node
    number = _queue(c, "coding", asdict(CODE))
    c.commit()
    record, slots = claim._get(c, number).record, CODE.requirements()
    hold = ("SELECT job.hold(%s::bigint[], %s, %s)", ([record], "pilot", "writer"))
    real, seen = physical_holds.attach, []

    def attach_then_hold(conn, run, reserved, *rest):
        out = real(conn, run, reserved, *rest)  # real debit, now real hold rows
        seen.append((run, out, {k: gates._free(conn, k) for k in CAP}))
        assert conn.execute(*hold).fetchone() == (1,)  # after admit, before take
        return out

    with monkeypatch.context() as patch:
        patch.setattr(physical_holds, "attach", attach_then_hold)
        assert _take(c, "coding") == []
    [(n, out, mid)] = seen  # exactly one structured admission reached the take
    assert (n, out["slots"], len(out["hold_ids"])) == (number, slots, len(slots))
    assert mid == {k: v - slots.get(k, 0) for k, v in CAP.items()}
    _check(c, holder)  # debit and hold rows are both back within the same pass
    run = claim._get(c, number)
    assert run.state == "queued" and run.reserved is None
    c.commit()
    c.execute("SELECT job.release(%s::bigint[])", ([record],))
    grant = _one(c, "coding", number)
    _check(c, holder, (number, CODE))  # exactly one reservation after release
    _end(c, number, grant)
    _check(c, holder)
    c.commit()


_FLOORS = {
    "gpu": {"gpu": 1},
    "cpu": {"cpu_milli": CODE.cpu_milli + 1},
    "ram": {"mem_mb": CODE.mem_mb + 1},
}


@pytest.mark.parametrize("floor", list(_FLOORS.values()), ids=list(_FLOORS))
def test_native_floor_blocks_peer_until_release(node, floor):
    """The floor alone blocks the exact-fit peer, and its refund admits that peer."""
    c, holder = node
    held = replace(CODE, **floor)
    code = _queue(c, "coding", asdict(CODE), floor)
    sim = _queue(c, "simulation", asdict(SMALL))
    code_grant = _one(c, "coding", code)
    _check(c, holder, (code, held))
    assert _take(c, "simulation") == []
    waiting = claim._get(c, sim)
    assert waiting.state == "queued" and waiting.reserved is None
    _check(c, holder, (code, held))
    _end(c, code, code_grant)
    _check(c, holder)
    sim_grant = _one(c, "simulation", sim)
    _check(c, holder, (sim, SMALL))
    _end(c, sim, sim_grant)
    _check(c, holder)


def test_native_floors_below_the_estimate_keep_the_estimate(node):
    """The larger provider estimate still applies when a request sets smaller floors."""
    c, holder = node
    code = _queue(c, "coding", asdict(CODE), {"cpu_milli": 1, "mem_mb": 1})
    sim = _queue(c, "simulation", asdict(SMALL), {"gpu": 1, "vram_mb": 1})
    code_grant = _one(c, "coding", code)
    sim_grant = _one(c, "simulation", sim)
    _check(c, holder, (code, CODE), (sim, SMALL))
    _end(c, code, code_grant)
    _end(c, sim, sim_grant)
    _check(c, holder)


def test_given_back_gpu_floor_is_reserved_once_with_new_holds(node):
    """A give-back frees the GPU and the next take holds it again exactly once."""
    c, holder = node
    held = replace(CODE, gpu=1)
    code = _queue(c, "coding", asdict(CODE), {"gpu": 1})
    first = _one(c, "coding", code)
    old = set(claim._get(c, code).reserved["hold_ids"])
    _check(c, holder, (code, held))
    assert state_runs.give_back(c, code, first, due_at=claim.PAST)
    back = claim._get(c, code)
    assert back.state != "running" and back.reserved is None
    _check(c, holder)
    second = _one(c, "coding", code)
    assert (first, second) == (
        jobrun.Claim(code, holder, 1),
        jobrun.Claim(code, holder, 2),
    )
    _check(c, holder, (code, held))
    assert not old & set(claim._get(c, code).reserved["hold_ids"])
    _end(c, code, second)
    _check(c, holder)
