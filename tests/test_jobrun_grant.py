"""Queue writers need the caller's exact, typed grant even on the first take."""

from dataclasses import replace
from typing import Any

import pytest

import precis_jobrun as native
from precis import jobrun
from precis.testing import jobrun as fixtures
from tests.test_claim_expiry import HOLDER, LEASE, _claimed, _get, _results
from tests.test_jobrun_claim import PAST

job_database = fixtures.job_database
job_connection = fixtures.job_connection

OPERATIONS: dict[str, Any] = {
    "owns": native.owns,
    "renew": lambda c, n, h: native.renew(c, n, h, 2 * LEASE),
    "deadline": lambda c, n, h: native.deadline(c, n, PAST, h),
    "handle": lambda c, n, h: native.handle_set(c, n, h, {"pid": 7}),
    "result": lambda c, n, h: native.result(
        c, n, h, native.Output(type="job_result", actor="writer")
    ),
    "finish": lambda c, n, h: native.finish(
        c, n, h, native.Completion(state="succeeded")
    ),
    "yield": native.yield_run,
    "wait": lambda c, n, h: native.wait(c, n, h, native.Wait(state="waiting_time")),
}


class NoStatements:
    """A malformed identity must be refused before a query reaches PostgreSQL."""

    def execute(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("an invalid grant reached SQL")


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize(
    "grant",
    [
        HOLDER,
        None,
        jobrun.Claim(True, HOLDER, 1),
        jobrun.Claim(1, HOLDER, True),
        jobrun.Claim(1, HOLDER, 0),
        jobrun.Claim(1, HOLDER, -1),
        jobrun.Claim(1, HOLDER, 2**63),
        jobrun.Claim(0, HOLDER, 1),
        jobrun.Claim(1, replace(HOLDER, boot=""), 1),
    ],
)
def test_native_writes_refuse_a_bare_or_malformed_grant(operation, grant):
    """Every native write raises on a holder, None or malformed claim before issuing any SQL."""
    with pytest.raises((ValueError, TypeError)):
        OPERATIONS[operation](NoStatements(), 1, grant)


@pytest.mark.parametrize("operation", OPERATIONS)
def test_native_writes_use_one_captured_generation(job_connection, operation):
    """Only the second generation can write after a retake."""
    c = job_connection
    first = _claimed(c, LEASE)
    peer = _claimed(c, LEASE, "other")
    call = OPERATIONS[operation]
    with pytest.raises(TypeError):
        call(c, first.id, HOLDER)
    assert not call(c, first.id, peer.claim)
    assert _get(c, first.id) == first
    assert jobrun.yield_run(c, first.id, HOLDER)
    second = jobrun.take(c, first.id, HOLDER, LEASE)
    assert second is not None and second.claim_generation == 2
    assert not call(c, first.id, first.claim)
    assert not call(c, first.id, peer.claim)
    assert _get(c, first.id) == second and _get(c, peer.id) == peer
    assert _results(c) == 0
    assert call(c, first.id, second.claim)


def test_native_deadline_always_needs_a_grant(job_connection):
    """The native deadline requires a grant while the application deadline still applies."""
    c = job_connection
    first = _claimed(c, LEASE)
    operation: Any = native.deadline
    with pytest.raises(TypeError):
        operation(c, first.id, PAST)
    assert _get(c, first.id) == first
    assert jobrun.deadline(c, first.id, PAST)
    assert _get(c, first.id).deadline == PAST
