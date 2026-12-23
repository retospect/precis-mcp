"""Worker shutdown never refunds the budget of a running job."""

import pytest

from precis.store import _resource_slots_ops as slots
from precis.workers import reaper
from precis.workers.executors import _common, ssh_node
from tests import test_claim_hold_transfer as transfer
from tests.test_jobrun_claim import _get
from tests.test_unified_worker_admission import CHUNK, HOST, _check

job_store_connection = transfer.job_store_connection
node = transfer.node


@pytest.mark.parametrize("arm", ["exit", "locate", "reap", "restart"])
def test_worker_exit_before_takeover_retains_run_debit(node, store, monkeypatch, arm):
    """Old worker cleanup preserves the holds for adoption and renewal after reboot."""
    conn, old = node
    started = transfer._start(node, "simulation")
    rows = transfer._rows(conn)
    conn.commit()
    if arm == "exit":
        assert slots.delete_slot_holds_for_holder(conn, f"{HOST}:42", old.boot) == 0
        conn.commit()
    new = transfer._restart(conn, monkeypatch)
    if arm == "locate":
        found = {c.claim_id for c in reaper._locate_slot_holds(store, 0)}
        assert found.isdisjoint(started.reserved["hold_ids"])
    if arm == "reap":
        for ident in started.reserved["hold_ids"]:
            stale = reaper.DeadHold(ident, old.boot, old.host, old.process, 7200)
            assert not reaper._reap_slot_hold(store, stale)
    assert transfer._rows(conn) == rows
    _check(conn, old, (started.id, CHUNK))
    conn.commit()
    for count in (1, 2):
        jobs = ssh_node._polling_jobs(store, HOST)
        assert [x[0] for x in jobs] == [started.id]
        changed = _get(conn, started.id)
        assert changed.reclaims == count
        assert changed.reserved == started.reserved
        assert _common.renew_lease_if_mine(conn, started.id, jobs[0][2], 3600)
        _check(conn, new, (changed.id, CHUNK))
        conn.commit()
        if count == 1:
            new = transfer._restart(conn, monkeypatch)
