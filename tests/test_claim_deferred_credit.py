"""Outstanding debits limit peer offers before ranking."""

from dataclasses import asdict

import pytest

from precis import jobrun
from tests import test_claim_forecast as forecast
from tests import test_jobrun_claim as claim
from tests import test_unified_worker_admission as cases

node = cases.node
job_store_connection = cases.job_store_connection


@pytest.mark.parametrize("role", list(cases.ROLES))
def test_a_deferred_refund_cannot_block_both_the_owner_and_a_smaller_peer(node, role):
    """Peers cannot budget a later owner's debit before it is returned."""
    c, holder = node
    work = cases.CODE if role == "coding" else cases.CHUNK
    owner = cases._queue(c, role, asdict(work))
    grant = cases._one(c, role, owner)
    blocked = [cases._queue(c, role, asdict(work)) for _ in range(3)]
    good = cases._queue(c, role, asdict(forecast.SMALL))
    assert jobrun.yield_run(c, owner, grant, claim.PAST)
    stale = claim._get(c, owner)
    assert stale.reserved and all(
        claim._get(c, n).queued_at < stale.queued_at for n in blocked
    )
    first = cases._take(c, role)
    assert first in ([owner], [good])
    assert cases._take(c, role) == [good if first == [owner] else owner]
    assert all(claim._get(c, n).claim_generation == 0 for n in blocked)
    assert claim._get(c, owner).claim_generation == 2
    cases._check(c, holder, (owner, work), (good, forecast.SMALL))
    for number in (owner, good):
        cases._end(c, number, claim._get(c, number).claim)
    cases._check(c, holder)
    assert cases._take(c, role) == [blocked[0]]
