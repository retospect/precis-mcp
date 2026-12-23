"""Malformed requests must not block other jobs or spend a prior grant twice."""

from dataclasses import asdict
from datetime import UTC, datetime

import pytest

from precis import jobrun
from precis.store import _resource_slots_ops as ops
from precis.workers import claim_holds, claim_offers, state_runs
from precis.workers.executors import _common
from tests import test_claim_node_capabilities as caps
from tests import test_jobrun_claim as claim
from tests import test_unified_worker_admission as cases
from tests.test_unified_worker_admission import CHUNK, CODE, ROLES

job_store_connection = cases.job_store_connection
node = cases.node
WORK = {"coding": CODE, "simulation": CHUNK}


@pytest.mark.parametrize("role", sorted(ROLES))
@pytest.mark.parametrize("wrong", [17, ["bad"], {"program": ["wrong"]}])
def test_bad_params_return_an_expired_claims_debit_once(
    node, store, monkeypatch, role, wrong
):
    """The peer needs a unit that only the previous reservation can free."""
    c, holder = node
    handler, run_pass = caps._prepare(node, store, monkeypatch, role)
    calls: list[dict[str, object]] = []

    def strict(params):
        calls.append(params)
        if params != {}:
            raise ValueError("unexpected program")
        return frozenset()

    caps._spec(monkeypatch, role, conditional_requires=strict)
    fp = WORK[role]
    bad = cases._queue(c, role, asdict(fp))
    assert cases._take(c, role) == [bad]
    prior = claim._get(c, bad).claim
    holds = cases._holds(c, bad)
    assert len(holds) == len(fp.requirements())
    assert all(row[3] > datetime.now(UTC) for row in holds)
    cases._owed(c, fp.requirements())
    calls.clear()
    cases.fixtures.seed_run_fields(c, bad, params=wrong, lease_until=claim.PAST)
    good = cases._queue(c, role, asdict(fp))
    c.commit()
    try:
        assert run_pass()["claimed"] == 1
        after = claim._get(c, bad)
        assert after.reserved is None and not cases._holds(c, bad)
        cases._check(c, holder, (good, fp))
        assert calls and all(isinstance(p, dict) for p in calls)
        assert (wrong in calls) == isinstance(wrong, dict)
        c.commit()

        assert run_pass()["claimed"] == 0
        ops.reclaim_expired_slot_holds(c, can_refund=claim_holds.can_refund_expired)
        assert ops.renew_slot_holds(c, [row[0] for row in holds], 600.0) == 0
        assert not claim_holds.renew(c, bad, prior, claim.LEASE)
        assert state_runs.finish(c, bad, prior, "succeeded") is None
        assert claim._get(c, bad) == after
        cases._check(c, holder, (good, fp))
        handler.assert_called_once()
    finally:
        c.rollback()
        for number in (bad, good):
            state_runs.close(c, number, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("role", sorted(ROLES))
@pytest.mark.parametrize(
    "field,value", [("data", ["bad"]), ("params", []), ("requires", {"gpu": "bad"})]
)
def test_invalid_input_after_preflight_does_not_starve_peers(
    node, store, monkeypatch, role, field, value
):
    """A later queue read can see different inputs than the initial snapshot."""
    c, holder = node
    handler, run_pass = caps._prepare(node, store, monkeypatch, role)
    bad, good = (cases._queue(c, role, asdict(caps.SMALL)) for _ in range(2))
    c.commit()
    original = claim_offers.unavailable_programs

    def replace_before_rank(*args):
        refused = original(*args)
        assert bad not in refused
        cases.fixtures.seed_run_fields(c, bad, **{field: value})
        c.commit()
        return refused

    monkeypatch.setattr(claim_offers, "unavailable_programs", replace_before_rank)
    try:
        assert run_pass()["claimed"] == 1
        assert claim._get(c, bad).state == "queued"
        cases._check(c, holder, (good, caps.SMALL))
        handler.assert_called_once()
    finally:
        c.rollback()
        for number in (bad, good):
            state_runs.close(c, number, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("role", sorted(ROLES))
def test_dispatch_sees_the_columns_checked_by_admission(node, store, monkeypatch, role):
    """Scratch fields cannot change the approved request between take and dispatch."""
    c, holder = node
    caps._prepare(node, store, monkeypatch, role)
    name, lane = ROLES[role]
    original = {"program": "expected"}
    number, created = jobrun.put(
        c,
        name,
        lane,
        "writer",
        params=original,
        data={
            "footprint_req": asdict(caps.SMALL),
            "params": {"program": "wrong"},
            "job_type": "wrong",
            "executor": "wrong",
            "origin": "human",
            "idem_key": "wrong",
            "requires": {"gpu": 2},
            "note": "keep",
        },
        due_at=claim.PAST,
        thing=True,
    )
    assert created
    c.commit()
    try:
        picked = _common.claim_executor_jobs(
            c, executor=lane, limit=1, node=holder.host, check_job_type_requires=True
        )
        assert [row[0] for row in picked] == [number]
        meta = picked[0][2]
        assert meta["params"] == original
        assert (meta["job_type"], meta["executor"], meta["origin"]) == (
            name,
            lane,
            "background",
        )
        assert meta["idem_key"] is None and meta["requires"] is None
        assert meta["note"] == "keep"
        cases._check(c, holder, (number, caps.SMALL))
    finally:
        c.rollback()
        state_runs.close(c, number, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("role", sorted(ROLES))
@pytest.mark.parametrize("shape", [["bad"], 17, [], False])
def test_bad_data_cannot_stop_a_node_pass(node, store, monkeypatch, role, shape):
    """A non-object must never be treated as an empty resource declaration."""
    c, holder = node
    handler, run_pass = caps._prepare(node, store, monkeypatch, role)
    name, lane = ROLES[role]
    bad, created = jobrun.put(
        c, name, lane, "writer", data=shape, due_at=claim.PAST, thing=True
    )
    assert created
    before = claim._get(c, bad)
    good = cases._queue(c, role, asdict(caps.SMALL))
    c.commit()
    try:
        assert run_pass()["claimed"] == 1
        handler.assert_called_once()
        assert claim._get(c, bad) == before and not cases._holds(c, bad)
        cases._check(c, holder, (good, caps.SMALL))
    finally:
        c.rollback()
        for number in (bad, good):
            state_runs.close(c, number, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("role", sorted(ROLES))
@pytest.mark.parametrize("invalid", [None, 0, -1, "2048", True, [1]])
def test_invalid_footprints_do_not_exhaust_the_lock_window(
    node, store, monkeypatch, role, invalid
):
    """Three bogus requests must not consume the whole one-job search budget."""
    c, holder = node
    handler, run_pass = caps._prepare(node, store, monkeypatch, role)
    refused = [cases._queue(c, role, invalid) for _ in range(3)]
    before = [claim._get(c, n) for n in refused]
    good = cases._queue(c, role, asdict(caps.SMALL))
    c.commit()
    try:
        assert run_pass()["claimed"] == 1
        handler.assert_called_once()
        assert [claim._get(c, n) for n in refused] == before
        assert all(not cases._holds(c, n) for n in refused)
        cases._check(c, holder, (good, caps.SMALL))
    finally:
        c.rollback()
        for n in [*refused, good]:
            state_runs.close(c, n, "failed", force=True)
        c.commit()


@pytest.mark.parametrize(
    "resources,extra",
    [
        ("bad", {}),
        ([1], {}),
        ({"wall_seconds": "soon"}, {}),
        ({"wall_seconds": True}, {}),
        ({"wall_seconds": -1}, {}),
        ({"wall_seconds": 10**20}, {}),
        ({"wall_seconds": 60}, {"extended_s": "soon"}),
        ({"wall_seconds": 60}, {"extended_s": -1}),
    ],
)
def test_unreadable_ssh_bound_leaves_a_peer_eligible(
    node, store, monkeypatch, resources, extra
):
    """A bad wall-clock input must be held before the worker sizes its lease."""
    c, holder = node
    role = "simulation"
    handler, run_pass = caps._prepare(node, store, monkeypatch, role)
    name, lane = ROLES[role]
    bad, created = jobrun.put(
        c,
        name,
        lane,
        "writer",
        params={"resources": resources},
        data={"footprint_req": asdict(caps.SMALL), **extra},
        due_at=claim.PAST,
        thing=True,
    )
    assert created
    before = claim._get(c, bad)
    good = cases._queue(c, role, asdict(caps.SMALL))
    c.commit()
    try:
        assert run_pass()["claimed"] == 1
        handler.assert_called_once()
        assert claim._get(c, bad) == before and not cases._holds(c, bad)
        cases._check(c, holder, (good, caps.SMALL))
    finally:
        c.rollback()
        for n in (bad, good):
            state_runs.close(c, n, "failed", force=True)
        c.commit()
