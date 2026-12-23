"""Strict capability hooks see exact original params on a real node pass.

A test worker claims synthetic coding and simulation jobs on its own host.
The handler mock stops at the boundary before dispatch.
"""

import copy
from dataclasses import asdict

import pytest

from precis import jobrun
from precis.workers import claim_holds, state_runs
from precis.workers.executors import _common, ssh_node
from tests import test_claim_gates as gates
from tests import test_claim_node_capabilities as caps
from tests import test_jobrun_claim as claim
from tests import test_unified_worker_admission as cases
from tests.test_unified_worker_admission import CAP, HOST, ROLES

job_store_connection = cases.job_store_connection
node = cases.node
EXTRA = {"keep": [1, {"deep": None}], "flag": False}


def _strict(seen, closed):
    """Record each call, then refuse params outside the closed key set."""

    def hook(params):
        seen.append(copy.deepcopy(params))
        if set(params) != closed:
            raise ValueError("params differ from the closed original keys")
        return frozenset({params["program"]})

    return hook


def _exact(seen, params):
    """Every capability check saw the original params and nothing else."""
    assert seen
    for got in seen:
        assert ("target_node" in got) == ("target_node" in params)
        assert got == params


@pytest.mark.parametrize("role", sorted(ROLES))
@pytest.mark.parametrize("reclaim", [False, True], ids=["fresh", "reclaimed"])
@pytest.mark.parametrize("caller", [None, "caller-node"], ids=["routed", "caller"])
def test_strict_hook_sees_closed_original_params(
    node, store, monkeypatch, role, reclaim, caller
):
    """A routed run keeps its own params and a missing token changes nothing."""
    c, holder = node
    handler, run_pass = caps._prepare(node, store, monkeypatch, role)
    params = {"program": caps.TOKEN, "extra": copy.deepcopy(EXTRA)}
    if caller is not None:
        params["target_node"] = caller
    seen: list[dict[str, object]] = []
    caps._spec(monkeypatch, role, conditional_requires=_strict(seen, set(params)))
    name, lane = ROLES[role]
    n, created = jobrun.put(
        c,
        name,
        lane,
        "writer",
        params=copy.deepcopy(params),
        target_host=HOST,
        data={"footprint_req": asdict(caps.SMALL)},
        due_at=claim.PAST,
        thing=True,
    )
    assert created
    if reclaim:
        assert jobrun.take(c, n, holder, claim.LEASE)
        cases.fixtures.seed_run_fields(c, n, lease_until=claim.PAST)
    before = claim._get(c, n)
    assert before.target_host == HOST and before.params == params
    c.commit()
    try:
        # Only the peer offers the token, so this pass must be a no-op.
        assert run_pass()["claimed"] == 0
        _exact(seen, params)
        handler.assert_not_called()
        assert claim._get(c, n) == before and not cases._holds(c, n)
        cases._owed(c)
        c.commit()
        seen.clear()
        store.sync_host_resource_slots(HOST, {**CAP, caps.TOKEN: 1})
        assert caps.TOKEN in _common.advertised_by_host(c)[HOST]
        c.commit()
        assert run_pass()["claimed"] == 1
        _exact(seen, params)
        handler.assert_called_once()
        run = claim._get(c, n)
        ctx = handler.call_args.args[0]
        assert ctx.ref_id == n and claim_holds.captured(ctx.meta) == run.claim
        assert ctx.meta["params"] == params
        assert run.claimed_by == holder and run.state == "running"
        assert run.reclaims == int(reclaim)
        assert (run.target_host, run.params) == (HOST, params)
        assert run.reserved["host"] == HOST
        assert run.reserved["slots"] == caps.SMALL.requirements()
        cases._owed(c, caps.SMALL.requirements())
        assert gates._free(c, caps.TOKEN) == 1
        assert gates._free(c, caps.TOKEN, caps.PEER) == 1
    finally:
        c.rollback()
        state_runs.close(c, n, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("caller", [None, "caller-node"])
def test_readoption_uses_the_stored_route_and_preserves_input(
    node, caller, monkeypatch
):
    """A parked handle belongs to the pinned host even with no caller pin."""
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    c, _ = node
    params = {} if caller is None else {"target_node": caller}
    name, lane = ROLES["simulation"]
    n, created = jobrun.put(
        c,
        name,
        lane,
        "writer",
        params=params,
        target_host=HOST,
        data={"footprint_req": asdict(caps.SMALL)},
        due_at=claim.PAST,
        thing=True,
    )
    assert created and cases._take(c, "simulation") == [n]
    run = replace(
        claim._get(c, n),
        requires={"gpu": 1},
        handle={"not_before": 1},
        handle_open=True,
        deadline=datetime.now(UTC) + timedelta(minutes=5),
    )
    meta = ssh_node._run_meta(run)
    assert ssh_node._readoptable(meta, HOST)
    assert not ssh_node._readoptable(meta, caller)
    assert meta["params"] == params
    older = ssh_node._run_meta(replace(run, data={}))
    assert older["params"] == {"target_node": HOST}
    assert run.params == params
    c.rollback()


@pytest.mark.parametrize("role", sorted(ROLES))
@pytest.mark.parametrize("wrong", [[], ["program"], 17])
def test_bad_parameter_shape_leaves_the_following_job_eligible(
    node, store, monkeypatch, role, wrong
):
    """Hold only a malformed envelope, even if a hook accepts an empty object."""
    c, _ = node
    handler, run_pass = caps._prepare(node, store, monkeypatch, role)
    caps._spec(monkeypatch, role, conditional_requires=lambda params: frozenset())
    name, lane = ROLES[role]
    bad, created = jobrun.put(
        c,
        name,
        lane,
        "writer",
        params=wrong,
        data={"footprint_req": asdict(caps.SMALL)},
        due_at=claim.PAST,
        thing=True,
    )
    assert created
    good = cases._queue(c, role, asdict(caps.SMALL))
    c.commit()
    try:
        assert run_pass()["claimed"] == 1
        handler.assert_called_once()
        assert claim._get(c, bad).state == "queued" and not cases._holds(c, bad)
        assert claim._get(c, good).state == "running"
        cases._owed(c, caps.SMALL.requirements())
    finally:
        c.rollback()
        for number in [bad, good]:
            state_runs.close(c, number, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("role", sorted(ROLES))
@pytest.mark.parametrize("pinned", [False, True])
def test_service_checks_program_without_a_resource_request(
    node, store, monkeypatch, role, pinned
):
    """The provider's program requirement is independent of CPU and memory."""
    c, _ = node
    handler, run_pass = caps._prepare(node, store, monkeypatch, role)
    name, lane = ROLES[role]
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", name)
    seen: list[dict[str, object]] = []
    params = {"program": caps.TOKEN}
    caps._spec(monkeypatch, role, conditional_requires=_strict(seen, set(params)))
    n, created = jobrun.put(
        c,
        name,
        lane,
        "writer",
        params=params,
        due_at=claim.PAST,
        target_host=HOST if pinned else None,
        thing=True,
    )
    before = claim._get(c, n)
    assert (
        created and not before.requires and "footprint_req" not in (before.data or {})
    )
    c.commit()
    try:
        assert run_pass()["claimed"] == 0
        handler.assert_not_called()
        _exact(seen, params)
        assert claim._get(c, n) == before and not cases._holds(c, n)
        c.commit()
        seen.clear()
        store.sync_host_resource_slots(HOST, {**CAP, caps.TOKEN: 1})
        assert run_pass()["claimed"] == 1
        handler.assert_called_once()
        _exact(seen, params)
        assert claim._get(c, n).params == params
    finally:
        c.rollback()
        state_runs.close(c, n, "failed", force=True)
        c.commit()


def test_selected_service_cannot_take_a_different_nodes_job(node, store, monkeypatch):
    c, _ = node
    handler, run_pass = caps._prepare(node, store, monkeypatch, "simulation")
    name, lane = ROLES["simulation"]
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", name)
    n, created = jobrun.put(
        c,
        name,
        lane,
        "writer",
        params={},
        due_at=claim.PAST,
        target_host=caps.PEER,
        thing=True,
    )
    assert created
    c.commit()
    assert run_pass()["claimed"] == 0
    handler.assert_not_called()
    assert claim._get(c, n).state == "queued" and not cases._holds(c, n)
