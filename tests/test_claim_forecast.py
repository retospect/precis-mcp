"""Unavailable demand must not consume the bounded lock window."""

from dataclasses import asdict, replace
from unittest.mock import Mock

import pytest

from precis import jobrun
from precis.content import bind
from precis.workers.admission import Footprint
from tests import test_claim_gates as gates
from tests import test_claim_memory_floor as memory
from tests import test_claim_yield_debit as yielded
from tests import test_jobrun_claim as claim
from tests import test_unified_worker_admission as cases

node = cases.node
job_store_connection = cases.job_store_connection
SMALL = Footprint(cpu_milli=500, mem_mb=512)


@pytest.mark.parametrize("role", list(cases.ROLES))
def test_a_large_measured_peak_cannot_hide_a_different_size(node, role, monkeypatch):
    """A large measured peak leaves a job with a different size eligible."""
    c, holder = node
    memory._predict(c, holder, role, memory.OVERSIZE, monkeypatch)
    work = asdict(SMALL)
    blocked = [cases._queue(c, role, work) for _ in range(5)]
    good = cases._queue(c, role, work)
    assert jobrun.data_put(c, good, {"size": {"name": "n", "value": "small"}})
    key = cases.ROLES[role][0]
    assert jobrun.rss_p95(c, key, "n=small", 3) is None
    grant = cases._one(c, role, good)
    cases._check(c, holder, (good, SMALL))
    cases._end(c, good, grant)
    assert cases._take(c, role) == []
    cases._check(c, holder)
    assert all(claim._get(c, n).claim_generation == 0 for n in blocked)


@pytest.mark.parametrize("renewable", [True, False])
def test_a_fresh_only_pass_cannot_budget_a_waiting_refund(node, renewable):
    """With reclaim disabled, peers can use only capacity outside the yielded debit."""
    c, holder = node
    stale, _ = yielded._yield_held(c, holder, "coding", renewable)
    before = cases._holds(c, stale.id)
    blocked = [cases._queue(c, "coding", asdict(cases.CODE)) for _ in range(5)]
    good = cases._queue(c, "coding", asdict(SMALL))
    assert yielded._poll(c, reclaim=False) == [good]
    assert claim._get(c, stale.id) == stale
    assert cases._holds(c, stale.id) == before
    assert all(claim._get(c, n).claim_generation == 0 for n in blocked)
    cases._owed(c, stale.reserved["slots"], SMALL.requirements())
    cases._end(c, good, claim._get(c, good).claim)
    assert yielded._poll(c, reclaim=True) == [stale.id]
    assert claim._get(c, stale.id).claim_generation == 2


@pytest.mark.parametrize("role", list(cases.ROLES))
def test_pressure_leaves_capacity_free_for_a_run_with_no_charge(node, store, role):
    """Under memory pressure a run with no reservation is granted while sized jobs wait for relief."""
    c, holder = node
    store.sync_soft_signal(cases.HOST, "mem", 0, 2, conn=c)
    blocked = [cases._queue(c, role, asdict(SMALL)) for _ in range(5)]
    name, lane = cases.ROLES[role]
    good, created = jobrun.put(
        c, name, lane, "writer", params={}, due_at=claim.PAST, thing=True
    )
    assert created and all(
        claim._get(c, n).queued_at <= claim._get(c, good).queued_at for n in blocked
    )
    grant = cases._one(c, role, good)
    assert claim._get(c, good).reserved is None
    cases._end(c, good, grant)
    assert all(claim._get(c, n).claim_generation == 0 for n in blocked)
    store.sync_soft_signal(cases.HOST, "mem", 2, 2, conn=c)
    assert cases._take(c, role) == [blocked[0]]


@pytest.mark.parametrize(
    ("slots", "meta", "bad", "fits"),
    [
        ({}, {"mem_free_mb": 512}, replace(SMALL, mem_mb=513), SMALL),
        ({"vram_card_mb": 1536}, {}, cases.CHUNK, replace(cases.CHUNK, vram_mb=1536)),
        ({}, {"vram_free_mb": 1536}, cases.CHUNK, replace(cases.CHUNK, vram_mb=1536)),
        (
            {},
            {
                "vram_free_cards_mb": [1024, 2048],
                "vram_reserve_mb": 512,
                "vram_free_mb": 1,
            },
            cases.CHUNK,
            replace(cases.CHUNK, vram_mb=1536),
        ),
    ],
    ids=["memory", "card-capacity", "scalar-vram", "card-reserve"],
)
def test_competing_work_must_fit_the_current_host_observation(
    node, slots, meta, bad, fits
):
    """Jobs exceeding the advertised memory or VRAM stay queued while a job that fits is granted."""
    c, holder = node
    gates._advertise(c, slots, meta={"boot_ids": {"node": holder.boot}, **meta})
    blocked = [cases._queue(c, "simulation", asdict(bad)) for _ in range(5)]
    good = cases._queue(c, "simulation", asdict(fits))
    grant = cases._one(c, "simulation", good)
    cases._check(c, holder, (good, fits))
    assert all(claim._get(c, n).claim_generation == 0 for n in blocked)
    cases._end(c, good, grant)
    cases._check(c, holder)


def test_pause_excludes_a_credit_without_returning_the_debit(node):
    """A yielded run with a waiting parent keeps its charge and is skipped until the tag is removed."""
    c, holder = node
    stale, _ = yielded._yield_held(c, holder, "coding", True)
    content = bind(c, actor="writer")
    parent = content.put("memory", title="held")
    content.tag(parent.id, add=["waiting-for:test"])
    cases.fixtures.seed_run_fields(c, stale.id, parent=parent.id)
    before = claim._get(c, stale.id)
    blocked = [cases._queue(c, "coding", asdict(cases.CODE)) for _ in range(5)]
    good = cases._queue(c, "coding", asdict(SMALL))
    assert yielded._poll(c, reclaim=True) == [good]
    assert claim._get(c, stale.id) == before
    assert all(claim._get(c, n).claim_generation == 0 for n in blocked)
    cases._owed(c, stale.reserved["slots"], SMALL.requirements())
    cases._end(c, good, claim._get(c, good).claim)
    content.tag(parent.id, remove=["waiting-for:test"])
    assert yielded._poll(c, reclaim=True) == [stale.id]


def test_repeat_candidates_share_the_same_sample_lookup_for_one_poll(node, monkeypatch):
    """A poll shares one memory lookup across six matching jobs."""
    c, _ = node
    pending = [cases._queue(c, "coding", asdict(SMALL)) for _ in range(6)]
    probe = Mock(wraps=jobrun.rss_p95)
    monkeypatch.setattr(jobrun, "rss_p95", probe)
    for i, number in enumerate(pending[:2], 1):
        grant = cases._one(c, "coding", number)
        assert probe.call_count == i
        cases._end(c, number, grant)
