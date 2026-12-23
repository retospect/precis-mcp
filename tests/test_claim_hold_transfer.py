"""An installed worker owns all its original dimensions or loses the claim."""

from dataclasses import asdict

import pytest

from precis import jobrun
from precis.testing import jobrun as fixtures
from precis.workers import claim_holds, heartbeat, state_runs
from precis.workers.executors import _common, ssh_node
from tests import test_unified_worker_admission as node_tests
from tests.test_jobrun_claim import _get
from tests.test_unified_worker_admission import CHUNK, CODE, HOST, _check, _queue, _take

job_store_connection = fixtures.job_store_connection
node = node_tests.node


def _rows(c):
    return c.execute(
        "SELECT id,resource,units,holder_host,holder_process,holder_boot_id,expires_at "
        "FROM resource_slot_holds WHERE host=%s ORDER BY id",
        (HOST,),
    ).fetchall()


def _start(node, role):
    conn, holder = node
    number = _queue(conn, role, asdict(CODE if role == "coding" else CHUNK))
    assert _take(conn, role) == [number]
    if role == "simulation":
        assert jobrun.pin(conn, number, HOST)
        assert jobrun.handle_set(conn, number, holder, "synthetic")
    conn.commit()
    return _get(conn, number)


def _restart(conn, monkeypatch):
    monkeypatch.setattr(heartbeat, "_boot_id", None)
    epoch = heartbeat.mint_boot_id("node")
    new = jobrun.Holder(HOST, "node", epoch)
    fixtures.seed_holder_beat(conn, new)
    node_tests.gates._advertise(conn, {}, meta={"boot_ids": {"node": epoch}})
    conn.commit()
    return new


def _lose(conn, case):
    id_ = _rows(conn)[-1][0]
    changes = {
        "expired": "UPDATE resource_slot_holds SET expires_at=now()-interval '1 second' WHERE id=%s",
        "foreign": "UPDATE resource_slot_holds SET holder_boot_id='wrong' WHERE id=%s",
        "short": "UPDATE resource_slot_holds SET units=units+1 WHERE id=%s",
        "absent": "DELETE FROM resource_slot_holds WHERE id=%s",
    }
    conn.execute(changes[case], (id_,))
    conn.commit()


def test_renewal_moves_the_hold_deadlines_with_the_claim(node):
    """Renewing a lease pushes every hold expiry past both its old value and the new lease deadline."""
    conn, holder = node
    first = _start(node, "coding")
    old = _rows(conn)
    assert _common.renew_lease_if_mine(
        conn, first.id, claim_holds.metadata(first), 86400
    )
    fresh = _get(conn, first.id)
    assert fresh.lease_until > first.lease_until
    assert all(
        r[-1] > fresh.lease_until and r[-1] > before[-1]
        for r, before in zip(_rows(conn), old, strict=True)
    )
    _check(conn, holder, (first.id, CODE))


@pytest.mark.parametrize("case", ["expired", "absent", "foreign", "short"])
def test_any_lost_dimension_refuses_the_whole_renewal_and_result(node, case):
    """One invalid hold blocks renewal and settlement and prevents a result write."""
    conn, holder = node
    first = _start(node, "coding")
    _lose(conn, case)
    old = _rows(conn)
    assert not _common.renew_lease_if_mine(
        conn, first.id, claim_holds.metadata(first), 86400
    )
    assert _get(conn, first.id) == first and _rows(conn) == old
    assert (
        state_runs.finish(
            conn,
            first.id,
            first.claim,
            "succeeded",
            results=[{"type": "job_result", "text": "late"}],
        )
        is None
    )
    assert not conn.execute(
        "SELECT id FROM core.record WHERE type='job_result' AND root=%s",
        (first.record,),
    ).fetchall()
    assert _get(conn, first.id) == first and _rows(conn) == old


def test_replacement_boot_adopts_exact_holds_without_a_second_debit(
    node, store, monkeypatch
):
    """A new boot adopts the existing holds and rejects completion by the old grant."""
    conn, old = node
    first = _start(node, "simulation")
    new = _restart(conn, monkeypatch)
    assert old != new
    assert [r[0] for r in ssh_node._polling_jobs(store, HOST)] == [first.id]
    current = _get(conn, first.id)
    assert current.reclaims == 1 and current.reserved == first.reserved
    _check(conn, new, (first.id, CHUNK))
    assert all(r[-1] > current.lease_until for r in _rows(conn))
    assert state_runs.finish(conn, first.id, first.claim, "succeeded") is None
    _check(conn, new, (first.id, CHUNK))


@pytest.mark.parametrize("case", ["expired", "absent", "foreign", "short"])
def test_takeover_cannot_revive_a_partial_reservation(node, store, monkeypatch, case):
    """After one hold is lost a new boot cannot adopt or retake the run and its holds stay unchanged."""
    conn, _ = node
    first = _start(node, "simulation")
    _lose(conn, case)
    _restart(conn, monkeypatch)
    rows = _rows(conn)
    assert ssh_node._polling_jobs(store, HOST) == []
    assert _get(conn, first.id) == first and _rows(conn) == rows
    assert _take(conn, "simulation") == []
    assert _get(conn, first.id) == first and _rows(conn) == rows
