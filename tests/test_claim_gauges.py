"""The counters keep their meaning across publication and admission."""

from dataclasses import asdict

import pytest

from precis.workers.executors import _common
from precis.workers.registry import ServiceKind, ServiceSpec
from precis_jobrun import slots
from precis_worker import budget
from tests import test_claim_gates as gates
from tests import test_jobrun_claim as claim
from tests import test_unified_worker_admission as cases
from tests.test_claim_order import _run

job_store_connection = cases.job_store_connection
node = cases.node
HOST = cases.HOST


@pytest.mark.parametrize(
    "token", ["  ", "gpu ", "model\nother", "\tx", "gp\x00u", "a\ud800"]
)
def test_invalid_resource_tokens_are_refused_even_when_advertised(token):
    """Whitespace, control or surrogate tokens fail validation and availability even if advertised."""
    units = {token: 1}
    meta = {"requires": units}
    assert not budget.valid_inputs(_run(requires=units))
    assert budget.declared(meta) is None
    assert not budget.available(meta, units, {token})


def test_valid_resource_tokens_keep_their_spelling():
    """Tokens with colons, slashes and Greek letters pass validation and are available as advertised."""
    units = {"llm:cloud/β-8": 1, "gpu:0": 1}
    meta = {"requires": units}
    assert budget.valid_inputs(_run(requires=units))
    assert budget.declared(meta) == {}
    assert budget.available(meta, units, set(units))


@pytest.mark.parametrize("source", ["explicit", "service"])
@pytest.mark.parametrize("shape", ["scalar", "structured"])
def test_coordinator_leaves_gauge_demand_waiting(
    node, store, monkeypatch, source, shape
):
    """A soft memory request leaves the sole coordinator grant available for another type."""
    c, holder = node
    store.sync_soft_signal(HOST, "mem", 2, 2, conn=c)
    name = cases.ROLES["coding"][0]
    other = cases.ROLES["simulation"][0]
    needs = {"mem": 1}
    if source == "service":
        spec = ServiceSpec(
            name, "Synthetic", "local", ServiceKind.JOB, requires=frozenset(needs)
        )
        monkeypatch.setitem(_common.SERVICES_BY_NAME, name, spec)
    lane = "coordinator"
    fp = asdict(cases.CODE) if shape == "structured" else 8
    deferred = [
        claim._put(
            c,
            executor=lane,
            job_type=name,
            data={"footprint_req": fp},
            requires=needs if source == "explicit" else None,
        )
        for _ in range(5)
    ]
    good = claim._put(c, executor=lane, job_type=other)
    rows = _common.claim_executor_jobs(
        c,
        executor=lane,
        limit=1,
        node=HOST,
        reserve_host_id=HOST,
        include_job_types=(name, other),
    )
    [grant] = cases._grants(rows)
    assert grant.run == good
    cases._end(c, good, grant)
    assert gates._free(c, "mem", HOST) == 2
    for n in deferred:
        assert claim._get(c, n).claim_generation == 0 and not cases._holds(c, n)
    cases._check(c, holder)


@pytest.mark.parametrize("role", list(cases.ROLES))
@pytest.mark.parametrize("shape", ["scalar", "structured"])
def test_held_hardware_does_not_hide_work_that_fits(node, role, shape):
    """A held GPU permits unrelated work and becomes available to the first waiter on release."""
    c, holder = node
    gpu = {"gpu": 1}
    assert slots.reserve_resource_slots(c, HOST, gpu)
    fp = asdict(cases.CODE) if shape == "structured" else 8
    deferred = [cases._queue(c, role, fp, gpu) for _ in range(5)]
    good = cases._queue(c, role, asdict(cases.CODE))
    grant = cases._one(c, role, good)
    assert gates._free(c, "gpu", HOST) == 0
    assert all(claim._get(c, n).claim_generation == 0 for n in deferred)
    cases._end(c, good, grant)
    slots.release_resource_slots(c, HOST, gpu)
    next_grant = cases._one(c, role, deferred[0])
    assert gates._free(c, "gpu", HOST) == 0
    cases._end(c, deferred[0], next_grant)
    cases._check(c, holder)


@pytest.mark.parametrize("writer", ["probe", "heartbeat"])
def test_an_advisory_publication_cannot_replace_a_live_debit(store, writer):
    """A soft reading cannot change a hard slot with two of its three units held."""
    store.sync_host_resource_slots(HOST, {"shared": 3})
    with store.pool.connection() as c:
        assert slots.reserve_resource_slots(c, HOST, {"shared": 2})
        if writer == "probe":
            store.sync_host_resource_slots(
                HOST, {"shared": 8}, kinds={"shared": "soft"}, conn=c
            )
        else:
            store.sync_soft_signal(HOST, "shared", 8, 8, conn=c)
        assert c.execute(
            "SELECT free,capacity,kind FROM resource_slots WHERE host=%s AND resource='shared'",
            (HOST,),
        ).fetchone() == (1, 3, "hard")
        slots.release_resource_slots(c, HOST, {"shared": 2})
        assert gates._free(c, "shared", HOST) == 3


def test_a_measurement_is_never_translated_to_a_phantom_debit(store):
    """A hard capacity update replaces a soft gauge with eight free units."""
    store.sync_soft_signal(HOST, "shared", 4, 100)
    store.sync_host_resource_slots(HOST, {"shared": 8})
    [slot] = store.resource_slots_for_host(HOST)
    assert (slot.kind, slot.capacity, slot.free) == ("hard", 8, 8)


@pytest.mark.parametrize("used", [0, 2])
def test_withdrawing_a_gauge_does_not_withdraw_capacity(store, used):
    """A zero soft reading cannot change hard capacity or its free balance."""
    store.sync_host_resource_slots(HOST, {"shared": 3})
    with store.pool.connection() as c:
        if used:
            assert slots.reserve_resource_slots(c, HOST, {"shared": used})
        store.sync_host_resource_slots(
            HOST, {"shared": 0}, kinds={"shared": "soft"}, conn=c
        )
        assert c.execute(
            "SELECT free,capacity,kind FROM resource_slots WHERE host=%s AND resource='shared'",
            (HOST,),
        ).fetchone() == (3 - used, 3, "hard")


@pytest.mark.parametrize("role", list(cases.ROLES))
def test_a_scalar_request_cannot_spend_a_soft_offer(node, store, role):
    """A soft memory reading stays intact when the scheduler admits an eligible peer."""
    c, holder = node
    store.sync_soft_signal(HOST, "mem", 2, 2, conn=c)
    deferred = [cases._queue(c, role, 8, {"mem": 1}) for _ in range(5)]
    good = cases._queue(c, role, asdict(cases.CODE))
    grant = cases._one(c, role, good)
    assert gates._free(c, "mem", HOST) == 2
    assert all(claim._get(c, n).claim_generation == 0 for n in deferred)
    cases._check(c, holder, (good, cases.CODE))
    cases._end(c, good, grant)
    cases._check(c, holder)


@pytest.mark.parametrize("role", list(cases.ROLES))
@pytest.mark.parametrize("token", ["mem", "  ", "gpu ", "model\nother", "\tx"])
def test_unpriced_or_malformed_demand_does_not_hide_a_neighbor(
    node, store, role, token
):
    """Runs needing soft mem or a malformed token stay queued without holds as a neighbor is granted."""
    c, holder = node
    store.sync_soft_signal(HOST, "mem", 2, 2, conn=c)
    malformed = [
        cases._queue(c, role, asdict(cases.CODE), {token: 1}) for _ in range(5)
    ]
    good = cases._queue(c, role, asdict(cases.CODE))
    grant = cases._one(c, role, good)
    assert gates._free(c, "mem", HOST) == 2
    for n in malformed:
        run = claim._get(c, n)
        assert (
            run.state == "queued" and run.claim_generation == 0 and run.reserved is None
        )
        assert not cases._holds(c, n)
    cases._check(c, holder, (good, cases.CODE))
    cases._end(c, good, grant)
    cases._check(c, holder)
