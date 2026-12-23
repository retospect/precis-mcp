"""Shared host budget at claim time.

Synthetic job.run rows go through the real claim pass. Nothing is launched.
Ids starting with "control" pin behaviour the reviewed source appears to have.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from precis import jobrun
from precis.workers import footprint_admission
from tests import test_claim_gates as gate_tests
from tests.test_claim_gates import NOW, _advertise, _free, _gates
from tests.test_jobrun_claim import _claim, _get, _ids

job_database = gate_tests.job_database
job_connection = gate_tests.job_connection
connection = gate_tests.connection

CAPACITY = 100
DUE = NOW - timedelta(days=1)
SIZE = {"name": "atoms", "value": 10}


def _row(connection: Any, executor: str = "lane", **values: Any) -> int:
    number, created = jobrun.put(
        connection, "demo", executor, "writer", due_at=DUE, **values
    )
    assert created
    return number


def _pass(connection: Any, executor: str = "lane", **gate: Any) -> list[int]:
    """Run one claim pass for the single worker identity with the real gates."""
    policy = _gates(connection, executor=executor, **gate)
    result = _claim(
        connection,
        executor=executor,
        now=NOW,
        limit=5,
        types={"demo"},
        admit=policy.admit,
        refund=policy.refund,
        serialize=policy.serialize,
    )
    return _ids(result)


def _assert_unclaimed(connection: Any, number: int) -> None:
    stored = _get(connection, number)
    assert stored.state != "running"
    assert stored.reserved is None
    assert "requires_dropped" not in (stored.data or {})


@pytest.mark.parametrize(
    ("floor", "estimate"),
    [
        pytest.param(80, 16, id="floor-above-estimate"),
        pytest.param(16, 80, id="control-estimate-above-floor"),
    ],
)
def test_an_explicit_memory_floor_is_not_lost_to_a_smaller_footprint(
    connection: Any, floor: int, estimate: int
) -> None:
    """The claim reserves the larger of the mem_mb requirement and the footprint estimate."""
    _advertise(connection, {"mem_mb": CAPACITY})
    number = _row(
        connection, requires={"mem_mb": floor}, data={"footprint_req": estimate}
    )
    assert _pass(connection) == [number]
    stored = _get(connection, number)
    assert stored.reserved == {"host": "maple", "slots": {"mem_mb": 80}}
    assert _free(connection, "mem_mb") == CAPACITY - 80


@pytest.mark.parametrize(
    "need",
    [
        pytest.param({"data": {"footprint_req": 4 * CAPACITY}}, id="footprint"),
        pytest.param({"requires": {"mem_mb": 4 * CAPACITY}}, id="control-requires"),
    ],
)
def test_memory_above_host_capacity_is_not_admitted_on_a_smaller_reservation(
    connection: Any, need: dict[str, Any]
) -> None:
    """A 400 MB footprint or requirement on a 100 MB host stays unclaimed and debits no memory."""
    _advertise(connection, {"mem_mb": CAPACITY})
    number = _row(connection, **need)
    assert _pass(connection) == []
    _assert_unclaimed(connection, number)
    assert _free(connection, "mem_mb") == CAPACITY


@pytest.mark.parametrize("beat", ["never", "stale"])
@pytest.mark.parametrize(
    "need",
    [
        pytest.param({"requires": {"gpu": 1, "mem_mb": 64}}, id="requires"),
        pytest.param({"data": {"footprint_req": 64}}, id="footprint"),
    ],
)
def test_a_dark_host_admits_no_run_with_hardware_or_memory_needs(
    connection: Any, beat: str, need: dict[str, Any]
) -> None:
    """A missing or stale heartbeat blocks jobs requiring GPU or memory capacity."""
    if beat == "stale":
        _advertise(connection, {"gpu": 1, "mem_mb": CAPACITY})
        connection.execute("UPDATE host_heartbeat SET ts = now() - interval '30 days'")
    number = _row(connection, **need)
    assert _pass(connection) == []
    _assert_unclaimed(connection, number)


@pytest.mark.parametrize(
    "coding_need",
    [
        pytest.param({"data": {"size": SIZE}}, id="measured-like-the-chunk"),
        pytest.param({"requires": {"mem_mb": 60}}, id="control-requires"),
    ],
)
def test_coding_and_simulation_lanes_compete_for_one_host_budget(
    connection: Any, monkeypatch: pytest.MonkeyPatch, coding_need: dict[str, Any]
) -> None:
    """After the coding lane reserves 60 of 100 MB, the 60 MB simulation chunk stays unclaimed."""
    monkeypatch.setenv(footprint_admission.RSS_MARGIN_ENV, "1")
    _advertise(connection, {"mem_mb": CAPACITY})
    measured: dict[str, Any] = {"predicted_rss": lambda *key: 60.0}
    coding = _row(connection, "lane", **coding_need)
    chunk = _row(connection, "ssh_node", data={"size": SIZE})
    # Both passes use the claim helper's default holder, one worker identity.
    assert _pass(connection, "lane", **measured) == [coding]
    assert _pass(connection, "ssh_node", **measured) == []
    reserved = {"host": "maple", "slots": {"mem_mb": 60}}
    assert _get(connection, coding).reserved == reserved
    _assert_unclaimed(connection, chunk)
    assert _free(connection, "mem_mb") == CAPACITY - 60
