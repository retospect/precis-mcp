"""Lost dispatch metadata cannot acquire a first-take grant from the process."""

from dataclasses import asdict, replace
from datetime import timedelta
from typing import Any, cast

import pytest
from psycopg import Connection

from precis import jobrun
from precis.workers import claim_holds, run_state, state_runs
from tests import test_unified_worker_admission as cases
from tests.test_claim_callbacks import _dispatch, _snapshot
from tests.test_unified_worker_admission import CODE, _check, _queue

job_store_connection = cases.job_store_connection
node = cases.node


class _NoTransaction:
    def transaction(self):
        raise AssertionError("an invalid grant started a transaction")

    def execute(self, *_args, **_kwargs):
        raise AssertionError("an invalid grant reached SQL")


_OWNER = jobrun.Holder("maple", "node", "current")
_GRANT = jobrun.Claim(1, _OWNER, 1)


@pytest.mark.parametrize(
    "operation", ["current", "renew", "finish", "give_back", "park"]
)
@pytest.mark.parametrize(
    "run, grant",
    [
        (1, _OWNER),
        (1, None),
        (1, {}),
        (1, replace(_GRANT, generation=True)),
        (1, replace(_GRANT, generation=cast(Any, 1.0))),
        (1, replace(_GRANT, generation=2**63)),
        (1, replace(_GRANT, generation=0)),
        (1, replace(_GRANT, run=True)),
        (True, _GRANT),
        (2, _GRANT),
        (1, replace(_GRANT, holder=cast(Any, None))),
        (1, replace(_GRANT, holder=replace(_OWNER, boot=""))),
        (1, replace(_GRANT, holder=replace(_OWNER, process="node\x00other"))),
        (1, replace(_GRANT, holder=replace(_OWNER, host=cast(Any, 123)))),
    ],
)
def test_invalid_worker_grant_is_refused_without_sql(operation, run, grant):
    """Each claim operation refuses a malformed run id or grant before any transaction or SQL."""
    c = cast(Connection[Any], _NoTransaction())
    if operation == "current":
        assert claim_holds.current(c, run, grant) is False
    elif operation == "renew":
        assert claim_holds.renew(c, run, grant, timedelta(minutes=2)) is False
    elif operation == "finish":
        assert state_runs.finish(c, run, grant, "succeeded") is None
    elif operation == "give_back":
        assert state_runs.give_back(c, run, grant) is False
    else:
        assert state_runs.park(c, run, grant, "parked") is False


def _worker_call(operation, store, c, n, grant):
    if operation == "begin":
        return run_state.begin(store, n, grant) != "lost"
    if operation == "current":
        return run_state.current(c, n, grant)
    if operation == "renew":
        return claim_holds.renew(c, n, run_state.proof(grant), timedelta(minutes=20))
    if operation == "finish":
        return run_state.finish(
            store,
            n,
            "succeeded",
            grant=grant,
            conn=c,
            results=[{"type": "job_result", "text": "unowned"}],
        )
    if operation == "yield":
        return run_state.give_back(store, n, grant=grant, conn=c)
    if operation == "park":
        return run_state.park(
            store, n, run_state.Parking("waiting_time"), grant=grant, conn=c
        )
    raise AssertionError(operation)


@pytest.mark.parametrize(
    "operation", ["begin", "current", "renew", "finish", "yield", "park"]
)
@pytest.mark.parametrize("case", ["missing", "copied", "foreign", "stale", "bare"])
def test_worker_claim_must_survive_dispatch(node, store, operation, case):
    """Missing, copied, foreign, stale, or bare grants fail every worker call and change nothing."""
    c, holder = node
    n = _queue(c, "coding", asdict(CODE))
    ctx = _dispatch(c, store, n)
    first = claim_holds.captured(ctx.meta)
    assert first == jobrun.Claim(n, holder, 1)
    if case == "stale":
        assert state_runs.give_back(c, n, first)
        c.commit()
        new = _dispatch(c, store, n)
        assert claim_holds.captured(new.meta) == jobrun.Claim(n, holder, 2)
    wrong = {
        "missing": None,
        "copied": claim_holds.captured(dict(ctx.meta)),
        "foreign": replace(first, holder=replace(holder, boot="other")),
        "stale": first,
        "bare": holder,
    }[case]
    before = _snapshot(c, n)
    c.commit()
    assert not _worker_call(operation, store, c, n, wrong)
    c.commit()
    assert _snapshot(c, n) == before
    _check(c, holder, (n, CODE))


@pytest.mark.parametrize(
    "operation", ["begin", "current", "renew", "finish", "yield", "park"]
)
def test_first_captured_grant_remains_usable(node, store, operation):
    """The first captured grant permits worker operations and releases the debit on completion."""
    c, holder = node
    n = _queue(c, "coding", asdict(CODE))
    ctx = _dispatch(c, store, n)
    one = claim_holds.captured(ctx.meta)
    assert one == jobrun.Claim(n, holder, 1)
    assert _worker_call(operation, store, c, n, one)
    c.commit()
    if operation in {"finish", "yield", "park"}:
        _check(c, holder)
    else:
        _check(c, holder, (n, CODE))
