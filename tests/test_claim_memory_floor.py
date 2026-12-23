"""A prediction never lowers a memory floor, and an oversize requirement waits.

The real queue, claim pass, slot counters and hold rows are used. The host
offers 8192 MiB. No handler runs. The queue fixture rolls back these examples.
"""

from dataclasses import asdict, replace

import pytest

from precis import jobrun
from precis.workers import footprint_admission
from precis.workers.admission import Footprint
from tests import test_claim_gates as gates
from tests import test_jobrun_claim as claim
from tests import test_unified_worker_admission as cases
from tests.test_unified_worker_admission import CAP, CHUNK, CODE, ROLES

job_store_connection = cases.job_store_connection
node = cases.node

AVAILABLE = CAP["mem_mb"]
DECLARED = 2500  # the job's own footprint_req estimate
PREDICTED = 3072  # p95 of retained samples with margin 1
FLOOR = 3322  # the reservation must never fall below this
OVERSIZE = 9092  # above host capacity, so the run must wait


def _predict(c, holder, role, mb, monkeypatch):
    """Seed retained samples and prove the real read returns the prediction."""
    monkeypatch.setenv(footprint_admission.RSS_MARGIN_ENV, "1")
    monkeypatch.setenv(footprint_admission.MIN_SAMPLES_ENV, "3")
    name, lane = ROLES[role]
    n = footprint_admission.min_samples()
    for _ in range(n):
        seed, created = jobrun.put(c, name, lane, "writer", due_at=claim.PAST)
        assert created and jobrun.take(c, seed, holder, claim.LEASE)
        assert jobrun.finish(
            c,
            seed,
            claim._get(c, seed).claim,
            "succeeded",
            footprint={"ru_maxrss_mb": mb},
        )
    assert jobrun.rss_p95(c, name, "", n) == float(mb)


def _waiting(c, number):
    run = claim._get(c, number)
    assert run.state == "queued" and run.reserved is None
    assert not cases._holds(c, number)


# Floor source -> (declared footprint, explicit requires)
FLOORS = {
    "explicit": (replace(CODE, mem_mb=DECLARED), {"mem_mb": FLOOR}),
    "declared": (replace(CODE, mem_mb=FLOOR), None),
}


@pytest.mark.parametrize("source", list(FLOORS))
def test_a_lower_prediction_keeps_the_floor_and_the_next_fit_is_admitted(
    node, monkeypatch, source
):
    """A 3072 MiB prediction reserves the 3322 MiB floor and admits only a job fitting what remains."""
    c, holder = node
    assert AVAILABLE == 8192
    declared, requires = FLOORS[source]
    held = replace(CODE, mem_mb=FLOOR)
    _predict(c, holder, "coding", PREDICTED, monkeypatch)

    code = cases._queue(c, "coding", asdict(declared), requires)
    code_grant = cases._one(c, "coding", code)
    cases._check(c, holder, (code, held))
    assert gates._free(c, "mem_mb") == AVAILABLE - FLOOR
    # Admission reserves the floor and leaves the declaration as written.
    assert claim._get(c, code).data["footprint_req"]["mem_mb"] == declared.mem_mb

    rest = AVAILABLE - FLOOR
    over = cases._queue(
        c, "simulation", asdict(Footprint(mem_mb=rest + 1, cpu_milli=1000))
    )
    assert cases._take(c, "simulation") == []
    _waiting(c, over)

    fit_fp = Footprint(mem_mb=rest, cpu_milli=CAP["cpu_milli"] - CODE.cpu_milli)
    fit = cases._queue(c, "simulation", asdict(fit_fp))
    fit_grant = cases._one(c, "simulation", fit)
    _waiting(c, over)
    cases._check(c, holder, (code, held), (fit, fit_fp))
    assert gates._free(c, "mem_mb") == 0

    cases._end(c, code, code_grant)
    cases._end(c, fit, fit_grant)
    cases._check(c, holder)


# Oversize source -> (declared footprint, explicit requires, predicted p95)
OVERSIZED = {
    "declared": (replace(CODE, mem_mb=OVERSIZE), None, None),
    "explicit": (replace(CODE, mem_mb=DECLARED), {"mem_mb": OVERSIZE}, None),
    "predicted": (replace(CODE, mem_mb=FLOOR), None, OVERSIZE),
}


@pytest.mark.parametrize("source", list(OVERSIZED))
def test_a_requirement_above_capacity_waits_and_a_whole_host_fit_follows(
    node, monkeypatch, source
):
    """A 9092 MiB job waits through two passes while an 8192 MiB job fills the host."""
    c, holder = node
    declared, requires, predicted = OVERSIZED[source]
    if predicted is not None:
        _predict(c, holder, "coding", predicted, monkeypatch)

    big = cases._queue(c, "coding", asdict(declared), requires)
    for _ in range(2):  # a repeated pass neither clamps nor wears the refusal down
        assert cases._take(c, "coding") == []
        _waiting(c, big)
        cases._check(c, holder)

    whole = replace(CHUNK, mem_mb=AVAILABLE)
    sim = cases._queue(c, "simulation", asdict(whole))
    sim_grant = cases._one(c, "simulation", sim)
    cases._check(c, holder, (sim, whole))
    _waiting(c, big)
    cases._end(c, sim, sim_grant)
    cases._check(c, holder)
