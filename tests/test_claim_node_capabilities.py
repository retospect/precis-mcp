"""Offer a run to a real worker pass while only a peer has its capability.

Keep the registry and both claim paths real. The two synthetic handlers stop
at the boundary before dispatch. The separate install checks use real hooks.
"""

from dataclasses import asdict, replace
from unittest.mock import Mock

import pytest

from precis import jobrun
from precis.workers import claim_gates, job_types, state_runs
from precis.workers.admission import Footprint
from precis.workers.executors import _common, job_inproc, ssh_node
from tests import test_claim_gates as gates
from tests import test_jobrun_claim as claim
from tests import test_unified_worker_admission as cases
from tests.test_unified_worker_admission import CAP, HOST, ROLES

job_store_connection = cases.job_store_connection
node = cases.node
TOKEN = "synthetic_program"
SMALL = Footprint(cpu_milli=1000, mem_mb=1024)
PEER = "birch"


def _prepare(node, store, monkeypatch, role):
    c, holder = node
    monkeypatch.setenv("PRECIS_NODE", HOST)
    monkeypatch.setattr(ssh_node, "_watch_in_flight", lambda store, node: (0, 0))
    monkeypatch.setattr(
        job_inproc, "process_unclaimable_job_types", lambda: frozenset()
    )
    monkeypatch.setattr(
        _common, "installed_job_types", lambda: sorted(x[0] for x in ROLES.values())
    )
    gates._advertise(
        c, {**CAP, TOKEN: 1}, host=PEER, meta={"boot_ids": {"node": "other"}}
    )
    seen = _common.advertised_by_host(c)
    assert TOKEN in seen[PEER] and TOKEN not in seen[HOST]
    c.commit()
    handler = Mock(return_value=False if role == "simulation" else "succeeded")
    if role == "simulation":
        monkeypatch.setattr(ssh_node, "_run_one", handler)
        return handler, lambda: ssh_node.run_ssh_node_pass(store)
    monkeypatch.setattr(job_inproc, "_run_one", handler)
    return handler, lambda: job_inproc.run_job_inproc_pass(store)


def _spec(monkeypatch, role, **changes):
    name, _ = ROLES[role]
    original = job_types.get_job_type(name)
    assert original is not None
    changed = replace(original, **changes)
    monkeypatch.setitem(job_types._PLUGIN_SPECS, name, changed)
    monkeypatch.delitem(job_types._REGISTRY, name, raising=False)
    assert job_types.get_job_type(name) is changed


@pytest.mark.parametrize("role", list(ROLES))
@pytest.mark.parametrize("reclaim", [False, True])
@pytest.mark.parametrize("counted", [False, True])
def test_each_pass_honours_the_offering_and_the_full_reservation(
    node, store, monkeypatch, role, reclaim, counted
):
    """The program probe grants eligibility only. A counted requirement debits."""
    c, holder = node
    handler, run_pass = _prepare(node, store, monkeypatch, role)
    if not counted:
        _spec(monkeypatch, role, conditional_requires=lambda params: frozenset({TOKEN}))
    n = cases._queue(c, role, asdict(SMALL), requires={TOKEN: 1} if counted else None)
    if reclaim:
        assert jobrun.take(c, n, holder, claim.LEASE)
        cases.fixtures.seed_run_fields(c, n, lease_until=claim.PAST)
    before = claim._get(c, n)
    c.commit()
    try:
        assert run_pass()["claimed"] == 0
        assert claim._get(c, n) == before
        handler.assert_not_called()
        assert not cases._holds(c, n)
        cases._owed(c)
        c.commit()
        store.sync_host_resource_slots(HOST, {**CAP, TOKEN: 1})
        assert TOKEN in _common.advertised_by_host(c)[HOST]
        c.commit()
        assert run_pass()["claimed"] == 1
        handler.assert_called_once()
        run = claim._get(c, n)
        assert run.claimed_by == holder and run.state == "running"
        assert run.reclaims == int(reclaim)
        expected = SMALL.requirements()
        if counted:
            expected[TOKEN] = 1
        assert run.reserved["slots"] == expected
        assert gates._free(c, TOKEN) == int(not counted)
        assert gates._free(c, TOKEN, PEER) == 1
    finally:
        c.rollback()
        state_runs.close(c, n, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("role", list(ROLES))
def test_worker_holds_structured_job_registered_for_a_different_lane(
    node, store, monkeypatch, role
):
    """A pass leaves a job queued without holds when its type lists only another executor."""
    c, _ = node
    handler, run_pass = _prepare(node, store, monkeypatch, role)
    _spec(monkeypatch, role, compatible_executors=frozenset({"other"}))
    n = cases._queue(c, role, asdict(SMALL))
    c.commit()
    try:
        assert run_pass()["claimed"] == 0
        handler.assert_not_called()
        assert claim._get(c, n).state == "queued" and not cases._holds(c, n)
    finally:
        c.rollback()
        state_runs.close(c, n, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("role", list(ROLES))
@pytest.mark.parametrize("issue", ["missing", "no-hook", "unsupported"])
def test_worker_holds_structured_job_without_a_usable_executor(
    node, store, monkeypatch, role, issue
):
    """A missing or incompatible handler leaves the job queued without holds."""
    c, _ = node
    name, _ = ROLES[role]
    handler, run_pass = _prepare(node, store, monkeypatch, role)
    if issue == "missing":
        # A stale inventory listed the type. The current process cannot resolve it.
        monkeypatch.delitem(job_types._REGISTRY, name, raising=False)
        monkeypatch.delitem(job_types._PLUGIN_SPECS, name)
    elif issue == "unsupported":
        _spec(monkeypatch, role, requires=frozenset({TOKEN}))
        store.sync_host_resource_slots(HOST, {**CAP, TOKEN: 1})
    else:
        _spec(monkeypatch, role, dispatch=None, run=Mock())
    n = cases._queue(c, role, asdict(SMALL))
    c.commit()
    try:
        assert run_pass()["claimed"] == 0
        handler.assert_not_called()
        assert claim._get(c, n).state == "queued" and not cases._holds(c, n)
    finally:
        c.rollback()
        state_runs.close(c, n, "failed", force=True)
        c.commit()


def test_a_fixed_executor_capability_needs_no_counted_host_slot(
    node, store, monkeypatch
):
    """The executor provides this token. No host publishes a slot by this name."""
    c, _ = node
    handler, run_pass = _prepare(node, store, monkeypatch, "simulation")
    _spec(monkeypatch, "simulation", requires=frozenset({"has_gpaw"}))
    assert "has_gpaw" not in _common.advertised_by_host(c)[HOST]
    n = cases._queue(c, "simulation", asdict(SMALL))
    c.commit()
    try:
        assert run_pass()["claimed"] == 1
        handler.assert_called_once()
        assert claim._get(c, n).reserved["slots"] == SMALL.requirements()
    finally:
        c.rollback()
        state_runs.close(c, n, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("role", list(ROLES))
@pytest.mark.parametrize("broken", ["raise", "malformed"])
def test_failed_program_check_does_not_block_the_next_valid_run(
    node, store, monkeypatch, caplog, role, broken
):
    """Reject the bad offering only. The next valid run can still dispatch."""
    c, _ = node
    handler, run_pass = _prepare(node, store, monkeypatch, role)
    private = "private capability input"

    def program(params):
        if "program" in params:
            return frozenset({params["program"]})
        if broken == "raise":
            raise ValueError(private)
        return None

    caplog.set_level("DEBUG", logger="precis.workers.claim_offers")
    _spec(monkeypatch, role, conditional_requires=program)
    name, lane = ROLES[role]
    store.sync_host_resource_slots(HOST, {**CAP, TOKEN: 1})
    n = cases._queue(c, role, asdict(SMALL))
    good, created = jobrun.put(
        c,
        name,
        lane,
        "writer",
        params={"program": TOKEN},
        data={"footprint_req": asdict(SMALL)},
        due_at=claim.PAST,
        thing=True,
    )
    assert created
    c.commit()
    try:
        assert run_pass()["claimed"] == 1
        assert claim._get(c, n).state == "queued" and not cases._holds(c, n)
        assert claim._get(c, good).state == "running" and cases._holds(c, good)
        handler.assert_called_once()
        if broken == "raise":
            assert "ValueError" in caplog.text and private not in caplog.text
        assert any(
            str(n) in r.getMessage() and "capability" in r.getMessage()
            for r in caplog.records
        )
    finally:
        c.rollback()
        for number in [n, good]:
            state_runs.close(c, number, "failed", force=True)
        c.commit()


def test_matching_static_and_dynamic_requirements_still_need_the_host(
    node, store, monkeypatch
):
    """A fixed executor token can also be requested as a real host check."""
    c, _ = node
    handler, run_pass = _prepare(node, store, monkeypatch, "simulation")
    names = frozenset({"has_gpaw"})
    _spec(
        monkeypatch, "simulation", requires=names, conditional_requires=lambda _: names
    )
    n = cases._queue(c, "simulation", asdict(SMALL))
    c.commit()
    try:
        assert run_pass()["claimed"] == 0
        assert claim._get(c, n).state == "queued" and not cases._holds(c, n)
        handler.assert_not_called()
        c.commit()
        store.sync_host_resource_slots(HOST, {**CAP, "has_gpaw": 1})
        assert run_pass()["claimed"] == 1
        handler.assert_called_once()
        assert gates._free(c, "has_gpaw") == 1
    finally:
        c.rollback()
        state_runs.close(c, n, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("default", [True, False, None])
@pytest.mark.parametrize("needs_checkout", [True, False])
def test_probe_with_empty_params_does_not_decide_a_specific_program(
    node, store, monkeypatch, needs_checkout, default
):
    """A sibling advertises a tool that this process cannot use."""
    from precis.workers import capability_probe

    c, _ = node
    real_probe = job_inproc.process_unclaimable_job_types
    handler, run_pass = _prepare(node, store, monkeypatch, "coding")
    monkeypatch.setattr(job_inproc, "process_unclaimable_job_types", real_probe)
    monkeypatch.setattr(capability_probe, "_probe_uv_bin", lambda: 0)
    monkeypatch.setattr(capability_probe, "_probe_git", lambda: 1)
    name, lane = ROLES["coding"]
    monkeypatch.setattr(job_inproc, "known_job_types", lambda: [name])

    def program(params):
        need = (
            params["checkout"] if default is None else params.get("checkout", default)
        )
        return frozenset({"uv_bin"}) if need else frozenset()

    _spec(monkeypatch, "coding", conditional_requires=program)
    store.sync_host_resource_slots(HOST, {**CAP, "uv_bin": 1})
    n, created = jobrun.put(
        c,
        name,
        lane,
        "writer",
        params={"checkout": needs_checkout},
        data={"footprint_req": asdict(SMALL)},
        due_at=claim.PAST,
        thing=True,
    )
    assert created
    c.commit()
    job_inproc.process_capabilities.cache_clear()
    try:
        assert not real_probe()
        assert run_pass()["claimed"] == int(not needs_checkout)
        if needs_checkout:
            handler.assert_not_called()
            assert claim._get(c, n).state == "queued" and not cases._holds(c, n)
            cases._owed(c)
        else:
            handler.assert_called_once()
            assert claim._get(c, n).reserved["slots"] == SMALL.requirements()
        assert gates._free(c, "uv_bin") == 1
    finally:
        job_inproc.process_capabilities.cache_clear()
        c.rollback()
        state_runs.close(c, n, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("role", list(ROLES))
@pytest.mark.parametrize("dead_second", [False, True])
@pytest.mark.parametrize("cap", [None, 1])
def test_refused_dead_run_does_not_block_the_next_valid_run(
    node, store, monkeypatch, role, dead_second, cap
):
    """An expired run whose program check raises stays untouched and the next valid run is claimed."""
    c, holder = node
    handler, run_pass = _prepare(node, store, monkeypatch, role)

    def program(params):
        if "program" in params:
            return frozenset({params["program"]})
        raise ValueError("unspecified offering")

    _spec(monkeypatch, role, conditional_requires=program)
    name, lane = ROLES[role]
    if cap is not None:
        monkeypatch.setitem(_common._MAX_RUNNING_DEFAULTS, name, cap)
    store.sync_host_resource_slots(HOST, {**CAP, TOKEN: 1})
    dead = cases._queue(c, role, asdict(SMALL))
    assert jobrun.take(c, dead, holder, claim.LEASE)
    cases.fixtures.seed_run_fields(c, dead, lease_until=claim.PAST)
    before = claim._get(c, dead)
    good, created = jobrun.put(
        c,
        name,
        lane,
        "writer",
        params={"program": TOKEN},
        data={"footprint_req": asdict(SMALL)},
        due_at=claim.PAST,
        thing=True,
    )
    assert created
    if dead_second:
        assert jobrun.take(c, good, holder, claim.LEASE)
        cases.fixtures.seed_run_fields(c, good, lease_until=claim.PAST)
    c.commit()
    try:
        assert run_pass()["claimed"] == 1
        assert claim._get(c, dead) == before and not cases._holds(c, dead)
        assert claim._get(c, good).state == "running" and cases._holds(c, good)
        assert claim._get(c, good).reclaims == int(dead_second)
        handler.assert_called_once()
    finally:
        c.rollback()
        for number in [dead, good]:
            state_runs.close(c, number, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("first", list(ROLES))
def test_lanes_start_their_own_budget_transaction(node, store, monkeypatch, first):
    """The per-pass wait order starts fresh before any slot row is locked."""
    from precis.workers import pass_runs

    c, _ = node
    other = next(r for r in ROLES if r != first)
    steps = []
    original = pass_runs.claim_for_pass

    def observe(conn, **settings):
        xid, locks = conn.execute(
            "SELECT pg_current_xact_id()::text, "
            "ARRAY(SELECT mode FROM pg_locks WHERE pid=pg_backend_pid() "
            "AND relation='resource_slots'::regclass AND mode <> 'AccessShareLock')"
        ).fetchone()
        assert not locks
        assert settings["host"] == settings["holder"].host == HOST
        result = original(conn, **settings)
        assert len(result.runs) == 1
        steps.append((xid, settings["executor"], result.runs[0].id))
        return result

    monkeypatch.setattr(pass_runs, "claim_for_pass", observe)
    jobs = []
    try:
        for index, role in enumerate([first, other], start=1):
            handler, run_pass = _prepare(node, store, monkeypatch, role)
            number = cases._queue(c, role, asdict(SMALL))
            jobs.append(number)
            c.commit()
            assert run_pass()["claimed"] == 1
            handler.assert_called_once()
            assert len(steps) == index and steps[-1][1:] == (ROLES[role][1], number)
            # A different backend sees a committed debit before the next lane.
            assert claim._get(c, number).reserved["slots"] == SMALL.requirements()
            assert len(cases._holds(c, number)) == 2
            cases._owed(c, *([SMALL.requirements()] * index))
            c.commit()
        assert steps[0][0] != steps[1][0]
    finally:
        c.rollback()
        for number in jobs:
            state_runs.close(c, number, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("role", list(ROLES))
@pytest.mark.parametrize("dead", [False, True])
def test_late_eligible_run_keeps_the_take_limit(node, store, monkeypatch, role, dead):
    """Several refusals are not takes. The next eligible run keeps its turn."""
    c, holder = node
    handler, run_pass = _prepare(node, store, monkeypatch, role)
    _spec(
        monkeypatch,
        role,
        conditional_requires=lambda p: (
            frozenset() if p.get("ok") else frozenset({TOKEN})
        ),
    )
    name, lane = ROLES[role]
    numbers = []
    for ok in [False] * 7 + [True, True]:
        n, created = jobrun.put(
            c,
            name,
            lane,
            "writer",
            params={"ok": ok},
            data={"footprint_req": asdict(SMALL)},
            due_at=claim.PAST,
            thing=True,
        )
        assert created
        if dead:
            assert jobrun.take(c, n, holder, claim.LEASE)
            cases.fixtures.seed_run_fields(c, n, lease_until=claim.PAST)
        numbers.append(n)
    before = [claim._get(c, n) for n in numbers]
    c.commit()
    try:
        assert run_pass()["claimed"] == 1
        handler.assert_called_once()
        for prior in before:
            now = claim._get(c, prior.id)
            if prior.id == numbers[-2]:
                assert now.reclaims == int(dead) and now.claim_generation == 1 + int(
                    dead
                )
                assert now.reserved["slots"] == SMALL.requirements()
            else:
                assert prior == now and not cases._holds(c, now.id)
        cases._owed(c, SMALL.requirements())
    finally:
        c.rollback()
        for number in numbers:
            state_runs.close(c, number, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("status", ["live", "handle", "submitting", "blocked"])
def test_a_potentially_active_job_still_counts_toward_the_type_limit(
    node, store, monkeypatch, status
):
    """A missing program or expired lease alone cannot clear an active slot."""
    c, holder = node
    role = "simulation"
    handler, run_pass = _prepare(node, store, monkeypatch, role)
    name, _ = ROLES[role]
    monkeypatch.setitem(_common._MAX_RUNNING_DEFAULTS, name, 1)
    n = cases._queue(c, role, asdict(SMALL))
    assert cases._take(c, role) == [n]
    if status == "handle":
        assert jobrun.handle_set(c, n, holder, "synthetic")
    if status == "submitting":
        assert jobrun.data_put(c, n, {"submit_attempt": "opaque"})
    if status == "blocked":
        record = claim._get(c, n).record
        assert record is not None
        assert c.execute(
            "SELECT job.hold(%s::bigint[], %s, %s)", ([record], "paused", "writer")
        ).fetchone() == (1,)
    if status != "live":
        cases.fixtures.seed_run_fields(c, n, lease_until=claim.PAST)
    original, debit = claim._get(c, n), cases._holds(c, n)
    good = cases._queue(c, role, asdict(SMALL))
    c.commit()
    try:
        assert run_pass()["claimed"] == 0
        handler.assert_not_called()
        assert (claim._get(c, n), cases._holds(c, n)) == (original, debit)
        assert claim._get(c, good).state == "queued" and not cases._holds(c, good)
        cases._owed(c, SMALL.requirements())
    finally:
        c.rollback()
        for number in [n, good]:
            state_runs.close(c, number, "failed", force=True)
        c.commit()


def _cap(monkeypatch, role, cap):
    name, executor = ROLES[role]
    if cap == "type":
        monkeypatch.setitem(_common._MAX_RUNNING_DEFAULTS, name, 1)
        return f"claim-cap:{name}:{HOST}"
    limits = (1, {}) if cap == "executor" else (2, {"other": 1})
    monkeypatch.setattr(_common, "executor_lane_limits", lambda *a, **k: limits)
    return f"claim-exec-cap:{executor}:{HOST}"


@pytest.mark.parametrize("role", list(ROLES))
@pytest.mark.parametrize("cap", ["type", "executor", "reserve"])
def test_idle_restarts_take_cap_locks_and_cannot_block_each_other(
    node, store, monkeypatch, role, cap
):
    """Two expired, unreserved claims compete for one restart under a peer's lock."""
    c, holder = node
    handler, run_pass = _prepare(node, store, monkeypatch, role)
    lock = _cap(monkeypatch, role, cap)
    ids = [cases._queue(c, role, asdict(SMALL)) for _ in range(2)]
    for n in ids:
        assert jobrun.take(c, n, holder, claim.LEASE)
        cases.fixtures.seed_run_fields(c, n, lease_until=claim.PAST)
    c.commit()
    try:
        assert claim_gates.serialize(c, lock)
        assert run_pass()["claimed"] == 0
        handler.assert_not_called()
        cases._owed(c)
        c.commit()
        assert run_pass()["claimed"] == 1
        assert run_pass()["claimed"] == 0
        handler.assert_called_once()
        (active,) = [n for n in ids if claim._get(c, n).reclaims]
        cases._owed(c, SMALL.requirements())
        state_runs.close(c, active, "failed", force=True)
        c.commit()
        assert run_pass()["claimed"] == 1
        assert handler.call_count == 2
        assert [claim._get(c, n).reclaims for n in ids] == [1, 1]
        cases._owed(c, SMALL.requirements())
    finally:
        c.rollback()
        for n in ids:
            state_runs.close(c, n, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("role", list(ROLES))
@pytest.mark.parametrize("cap", ["type", "executor", "reserve"])
def test_debit_returned_only_once_before_skipping_the_dead_program(
    node, store, monkeypatch, role, cap
):
    """The failed offering must give back its old debit before capacity is reused."""
    c, _ = node
    handler, run_pass = _prepare(node, store, monkeypatch, role)
    name, lane = ROLES[role]
    _cap(monkeypatch, role, cap)
    n = cases._queue(c, role, asdict(SMALL))
    assert cases._take(c, role) == [n]
    cases.fixtures.seed_run_fields(c, n, lease_until=claim.PAST)
    assert cases._holds(c, n)
    _spec(
        monkeypatch,
        role,
        conditional_requires=lambda p: (
            frozenset() if p.get("ok") else frozenset({TOKEN})
        ),
    )
    good, created = jobrun.put(
        c,
        name,
        lane,
        "writer",
        params={"ok": True},
        data={"footprint_req": asdict(SMALL)},
        due_at=claim.PAST,
        thing=True,
    )
    assert created
    c.commit()
    try:
        assert run_pass()["claimed"] == 1
        handler.assert_called_once()
        bad = claim._get(c, n)
        assert (
            bad.state == "running" and bad.reserved is None and not cases._holds(c, n)
        )
        assert claim._get(c, good).reserved["slots"] == SMALL.requirements()
        assert cases._holds(c, good)
        cases._owed(c, SMALL.requirements())
        c.commit()
        assert run_pass()["claimed"] == 0
        assert claim._get(c, n) == bad
        cases._owed(c, SMALL.requirements())
        c.commit()
        store.sync_host_resource_slots(HOST, {**CAP, TOKEN: 1})
        c.commit()
        assert run_pass()["claimed"] == 0
        handler.assert_called_once()
        assert claim._get(c, n) == bad
        cases._owed(c, SMALL.requirements())
        state_runs.close(c, good, "failed", force=True)
        c.commit()
        assert run_pass()["claimed"] == 1
        assert handler.call_count == 2
        assert claim._get(c, n).reclaims == 1
        cases._owed(c, SMALL.requirements())
    finally:
        c.rollback()
        for number in [n, good]:
            state_runs.close(c, number, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("role", list(ROLES))
def test_decreased_cap_allows_only_one_old_debit_to_return_at_a_time(
    node, store, monkeypatch, role
):
    """Two expired claims retain real debits as the operator lowers the cap."""
    c, _ = node
    handler, run_pass = _prepare(node, store, monkeypatch, role)
    ids = [cases._queue(c, role, asdict(SMALL)) for _ in range(2)]
    for n in ids:
        assert cases._take(c, role) == [n]
    cases._owed(c, SMALL.requirements(), SMALL.requirements())
    _cap(monkeypatch, role, "type")
    for n in ids:
        cases.fixtures.seed_run_fields(c, n, lease_until=claim.PAST)
    c.commit()
    try:
        # The first short window refunds one job. Its peer must also get a turn.
        starts = sum(run_pass()["claimed"] for _ in range(3))
        assert starts == 1
        handler.assert_called_once()
        (active,) = [n for n in ids if claim._get(c, n).reclaims]
        cases._owed(c, SMALL.requirements())
        state_runs.close(c, active, "failed", force=True)
        c.commit()
        assert run_pass()["claimed"] == 1
        assert handler.call_count == 2
        cases._owed(c, SMALL.requirements())
    finally:
        c.rollback()
        for n in ids:
            state_runs.close(c, n, "failed", force=True)
        c.commit()


def test_broken_process_declaration_does_not_block_others(node, monkeypatch):
    """A malformed provider cannot block another provider's capability check."""
    from precis.workers import capability_probe

    name, _ = ROLES["coding"]
    other, _ = ROLES["simulation"]
    monkeypatch.setattr(job_inproc, "known_job_types", lambda: [name, other])
    monkeypatch.setattr(capability_probe, "_probe_uv_bin", lambda: 0)
    monkeypatch.setattr(capability_probe, "_probe_git", lambda: 1)
    _spec(monkeypatch, "coding", requires=None)
    _spec(monkeypatch, "simulation", requires=frozenset({"uv_bin"}))
    job_inproc.process_capabilities.cache_clear()
    try:
        assert job_inproc.process_unclaimable_job_types() == {name, other}
    finally:
        job_inproc.process_capabilities.cache_clear()


@pytest.mark.parametrize("reason", ["disabled", "unsupported"])
@pytest.mark.parametrize("expired", [False, True])
def test_unavailable_guard_leaves_a_detached_job_for_other_workers(
    node, store, monkeypatch, expired, reason
):
    """Refuse before consumption. Keep coding available for this host."""
    from precis.utils import container_limits

    c, holder = node
    handler, run_pass = _prepare(node, store, monkeypatch, "simulation")
    _spec(monkeypatch, "simulation", dispatch=None, submit=Mock(), poll=Mock())
    sim = cases._queue(c, "simulation", asdict(SMALL))
    if expired:
        assert jobrun.take(c, sim, holder, claim.LEASE)
        cases.fixtures.seed_run_fields(c, sim, lease_until=claim.PAST)
    before = claim._get(c, sim)
    c.commit()
    coding = cases._queue(c, "coding", asdict(SMALL))
    c.commit()
    try:
        with monkeypatch.context() as context:
            if reason == "unsupported":
                context.setattr(container_limits.sys, "platform", "darwin")
            else:
                context.setenv("PRECIS_JOB_MEM_LIMIT", "off")
            assert run_pass()["claimed"] == 0
            handler.assert_not_called()
            assert before == claim._get(c, sim)
            assert not cases._holds(c, sim)
            cases._owed(c)
            assert cases._take(c, "coding") == [coding]
            cases._owed(c, SMALL.requirements())
            state_runs.close(c, coding, "failed", force=True)
            c.commit()
        assert run_pass()["claimed"] == 1
        handler.assert_called_once()
        run = claim._get(c, sim)
        assert run.claim_generation == 1 + int(expired)
        assert run.reserved["slots"] == SMALL.requirements()
        cases._owed(c, SMALL.requirements())
    finally:
        c.rollback()
        for number in [sim, coding]:
            state_runs.close(c, number, "failed", force=True)
        c.commit()
