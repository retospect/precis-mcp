"""Confirm mutable admission facts again on the row selected for spending."""

from dataclasses import asdict

import pytest

import precis_jobrun as native
from precis.content import bind
from precis.store._todo_sql import SERVES_PARENT_WAIT_KEY
from precis.workers.admission import Footprint
from tests import test_jobrun_claim as claim
from tests import test_unified_worker_admission as cases
from tests.test_claim_yield_debit import _poll
from tests.test_unified_worker_admission import CODE

job_store_connection = cases.job_store_connection
node = cases.node
job_database = claim.job_database


@pytest.mark.parametrize("name", ["not-selected", "beta"])
def test_locked_type_must_match_selection_and_the_cap_lock(
    job_database, monkeypatch, name
):
    """A change to an unselected or capped type at lock time leaves a peer eligible."""
    with job_database.connect() as c:
        n = claim._put(c)
        peer = claim._put(c)
    calls = claim._Calls()
    limits = claim.Limits({"beta": 0}, None, {})
    original = native.lock
    changed = []

    def switch(connection, ids, *args, **kwargs):
        if n in ids:
            with job_database.connect() as other:
                cases.fixtures.seed_run_fields(other, n, job_type=name)
            changed.append(n)
        return original(connection, ids, *args, **kwargs)

    monkeypatch.setattr(native, "lock", switch)
    with job_database.connect() as c:
        result = claim._claim(c, calls, types={"alpha", "beta"}, limits=limits)
        assert changed == [n]
        assert claim._ids(result) == [peer]
        assert [(run.id, run.job_type) for run, _ in calls.admitted] == [
            (peer, "alpha")
        ]
        assert claim._get(c, n).state == "queued"


def _raced_job(c, dead):
    owner = bind(c, actor="writer").put("memory", title="synthetic parent")
    n = cases._queue(c, "coding", asdict(CODE))
    cases.fixtures.seed_run_fields(c, n, parent=owner.id)
    if dead:
        assert _poll(c, reclaim=True) == [n]
        cases.fixtures.seed_run_fields(c, n, lease_until=claim.PAST)
    c.commit()
    run = claim._get(c, n)
    return run, cases._holds(c, n)


@pytest.mark.parametrize("dead", [False, True])
@pytest.mark.parametrize("subject", ["record", "parent", "served", "other-wait"])
def test_a_pause_committed_before_the_run_lock_applies_to_that_pass(
    node, store, monkeypatch, dead, subject
):
    """A pause tag committed just before locking blocks that take unless the run serves that wait."""
    c, holder = node
    before, rows = _raced_job(c, dead)
    target = before.record if subject == "record" else before.parent
    assert target is not None
    match = "waiting-for:delivered"
    if subject in {"served", "other-wait"}:
        assert native.data_put(c, before.id, {SERVES_PARENT_WAIT_KEY: match})
        c.commit()
        before = claim._get(c, before.id)
    tag = "waiting-for:additional" if subject == "other-wait" else match
    action = "reclaimable" if dead else "lock"
    original = getattr(native, action)
    entered: list[int] = []

    def update(connection, *args, **kwargs):
        if not entered:
            with store.pool.connection() as peer:
                assert peer.info.backend_pid != c.info.backend_pid
                bind(peer, actor="writer").tag(target, add=[tag])
                peer.commit()
            entered.append(target)
        return original(connection, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(native, action, update)
        taken = _poll(c, reclaim=True)
    assert entered == [target]
    if subject == "served":
        assert taken == [before.id]
    else:
        assert taken == []
        assert claim._get(c, before.id) == before
        assert cases._holds(c, before.id) == rows
        if dead:
            cases._owed(c, CODE.requirements())
        else:
            cases._check(c, holder)
        bind(c, actor="writer").tag(target, remove=[tag])
        assert _poll(c, reclaim=True) == [before.id]
    cases._check(c, holder, (before.id, CODE))
    assert claim._get(c, before.id).claim_generation == before.claim_generation + 1


@pytest.mark.parametrize("malformed", [False, True])
def test_parent_paused_during_a_yielded_pass_keeps_its_original_debit(
    node, store, monkeypatch, malformed
):
    """A yielded run whose parent pauses at lock time keeps its row, holds and debit unchanged."""
    c, holder = node
    initial, _ = _raced_job(c, False)
    assert _poll(c, reclaim=True) == [initial.id]
    active = claim._get(c, initial.id)
    assert native.yield_run(c, active.id, active.claim, claim.PAST)
    if malformed:
        cases.fixtures.seed_run_fields(c, active.id, params=[])
    c.commit()
    before = claim._get(c, active.id)
    parent = before.parent
    assert parent is not None
    holds = cases._holds(c, before.id)
    original = native.lock
    locked: list[int] = []

    def pause(connection, ids, *args, **kwargs):
        if before.id in ids and not locked:
            with store.pool.connection() as peer:
                bind(peer, actor="writer").tag(parent, add=["waiting-for:delivered"])
                peer.commit()
            locked.append(before.id)
        return original(connection, ids, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(native, "lock", pause)
        assert _poll(c, reclaim=True) == []
    assert locked == [before.id]
    assert claim._get(c, before.id) == before
    assert holds and cases._holds(c, before.id) == holds
    cases._owed(c, CODE.requirements())
    bind(c, actor="writer").tag(parent, remove=["waiting-for:delivered"])
    if malformed:
        assert _poll(c, reclaim=True) == []
        assert claim._get(c, before.id).reserved is None
        cases._check(c, holder)
    else:
        assert _poll(c, reclaim=True) == [before.id]
        cases._check(c, holder, (before.id, CODE))


def test_a_withdrawn_served_wait_declaration_does_not_authorize_a_take(
    node, store, monkeypatch
):
    """A served-wait declaration withdrawn before the lock blocks the take until it is restored."""
    c, holder = node
    run, _ = _raced_job(c, False)
    tag = "waiting-for:delivered"
    bind(c, actor="writer").tag(run.parent, add=[tag])
    assert native.data_put(c, run.id, {SERVES_PARENT_WAIT_KEY: tag})
    c.commit()
    original = native.lock

    def withdraw(connection, ids, *args, **kwargs):
        with store.pool.connection() as peer:
            assert native.data_put(peer, run.id, {SERVES_PARENT_WAIT_KEY: None})
            peer.commit()
        return original(connection, ids, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(native, "lock", withdraw)
        assert _poll(c, reclaim=True) == []
    assert SERVES_PARENT_WAIT_KEY not in claim._get(c, run.id).data
    cases._check(c, holder)
    assert native.data_put(c, run.id, {SERVES_PARENT_WAIT_KEY: tag})
    assert _poll(c, reclaim=True) == [run.id]
    cases._check(c, holder, (run.id, CODE))


LIGHT = Footprint(mem_mb=1024, cpu_milli=500)


@pytest.mark.parametrize("cause", ["withdrawn", "record"])
def test_a_paused_dead_prefix_cannot_hide_a_restartable_peer(node, store, cause):
    """At limit 1 the restart scan reads one row. A paused lower id must not fill it."""
    c, _ = node
    wait = "waiting-for:delivered"
    content = bind(c, actor="writer")
    owner = content.put("memory", title="synthetic parent")
    content.tag(owner.id, add=[wait])
    taken = []
    for _index in range(2):
        n = cases._queue(c, "coding", asdict(LIGHT))
        cases.fixtures.seed_run_fields(c, n, parent=owner.id)
        assert native.data_put(c, n, {SERVES_PARENT_WAIT_KEY: wait})
        assert _poll(c, reclaim=True) == [n]
        taken.append(n)
    first, peer = taken
    for n in taken:
        cases.fixtures.seed_run_fields(c, n, lease_until=claim.PAST)
    c.commit()
    with store.pool.connection() as other:
        assert other.info.backend_pid != c.info.backend_pid
        if cause == "withdrawn":
            assert native.data_put(other, first, {SERVES_PARENT_WAIT_KEY: None})
        else:
            record = claim._get(c, first).record
            assert record is not None
            bind(other, actor="writer").tag(record, add=["halt"])
        other.commit()
    stopped = claim._get(c, first)
    holds = cases._holds(c, first)
    generation = claim._get(c, peer).claim_generation

    assert _poll(c, reclaim=True) == [peer]

    assert claim._get(c, first) == stopped
    assert holds and cases._holds(c, first) == holds
    assert claim._get(c, peer).claim_generation == generation + 1
    cases._owed(c, LIGHT.requirements(), LIGHT.requirements())
