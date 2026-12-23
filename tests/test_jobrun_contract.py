"""Verify the supported application calls and exact PG module."""

from __future__ import annotations

import hashlib
import inspect
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from precis import jobrun
from precis.jobrun import lease, owner_hold

# Read from the installed application at 45a25609ffeb77230e4426ab854e04f91d366653.
# Restart scanning moved entirely to precis_jobrun with its last caller.
SIGNATURES = {
    "Claim": "(run: 'int', holder: 'Holder', generation: 'int') -> None",
    "Count": "(key: 'tuple[Any, ...]', n: 'int', oldest_queued: 'datetime | None', newest_claimed: 'datetime | None', newest_finished: 'datetime | None') -> None",
    "Event": "(id: 'int', run: 'int', record: 'int | None', event: 'str', actor: 'str', at: 'datetime', payload: 'Any') -> None",
    "Footprint": "(job_type: 'str', size: 'str', n: 'int', kept: 'int', p50: 'float | None', p95: 'float | None') -> None",
    "Run": "(id: 'int', record: 'int | None', attempt: 'int', retry_of: 'int | None', parent: 'int | None', job_type: 'str', executor: 'str', target_host: 'str | None', params: 'Any', requires: 'Any', origin: 'str', share_key: 'str | None', prio: 'int', score: 'float | None', idem_key: 'str | None', state: 'str', queued_at: 'datetime', due_at: 'datetime', wake: 'Any', claimed_by: 'Holder | None', claimed_at: 'datetime | None', lease_until: 'datetime | None', code: 'str | None', reclaims: 'int', reserved: 'Any', handle: 'Any', handle_open: 'bool', deadline: 'datetime | None', started_at: 'datetime | None', finished_at: 'datetime | None', error: 'str | None', footprint: 'Any', summary: 'str | None', data: 'Any', created_at: 'datetime', created_by: 'str', served_host: 'str | None' = None, served_until: 'datetime | None' = None, apply: 'str | None' = None, apply_why: 'str | None' = None, applied_at: 'datetime | None' = None, claim_generation: 'int' = 0) -> None",
    "Where": "(ids: 'Sequence[int] | None' = None, record: 'int | Sequence[int] | None' = None, parent: 'int | Sequence[int] | None' = None, job_type: 'str | Sequence[str] | None' = None, executor: 'str | None' = None, target_host: 'str | None' = None, for_host: 'str | None' = None, states: 'Sequence[str] | None' = None, idem_key: 'str | None' = None, idem_prefix: 'str | None' = None, origin: 'str | None' = None, share_key: 'str | None' = None, holder_host: 'str | Sequence[str] | None' = None, holder_process: 'str | None' = None, lease: \"Literal['live', 'dead'] | None\" = None, handle_open: 'bool | None' = None, reserved_host: 'str | None' = None, wake_kind: 'str | None' = None, params: 'Mapping[str, Any] | None' = None, data: 'Mapping[str, Any] | None' = None, time: 'Time' = 'created_at', since: 'datetime | None' = None, until: 'datetime | None' = None, after: 'int | None' = None, before: 'int | None' = None, skip_inactive: 'Sequence[int]' = ()) -> None",
    "adopt_cancel": "(connection: 'Connection[Any]', run: 'int', h: 'Holder', lease: 'timedelta') -> 'Run | None'",
    "attach": "(connection: 'Connection[Any]', run: 'int', name: 'str', media: 'str', bytes: 'bytes') -> 'None'",
    "cancel": "(connection: 'Connection[Any]', run: 'int') -> 'str | None'",
    "candidates": "(connection: 'Connection[Any]', executor: 'str', host: 'str', n: 'int', only_types: 'list[str] | None' = None, not_types: 'list[str] | None' = None, reclaim: 'bool' = True) -> 'list[Run]'",
    "close": "(connection: 'Connection[Any]', run: 'int', state: 'str', error: 'str | None' = None, expect: 'list[str] | None' = None, force: 'bool' = False) -> 'bool'",
    "count": "(connection: 'Connection[Any]', where: 'Where', *, by: 'Sequence[By]' = ()) -> 'list[Count]'",
    "data_cas": "(connection: 'Connection[Any]', run: 'int', key: 'str', expected: 'Any', new: 'Any') -> 'bool'",
    "data_put": "(connection: 'Connection[Any]', run: 'int', patch: 'dict[str, Any]') -> 'bool'",
    "deadline": "(connection: 'Connection[Any]', run: 'int', at: 'datetime', h: 'Holder | Claim | None' = None) -> 'bool'",
    "event": "(connection: 'Connection[Any]', run: 'int', event: 'str', actor: 'str', payload: 'Any' = None, *, record: 'int | None' = None) -> 'int'",
    "finish": "(connection: 'Connection[Any]', run: 'int', h: 'Holder | Claim', state: 'str', error: 'str | None' = None, summary: 'str | None' = None, footprint: 'Any' = None) -> 'bool'",
    "footprints": "(connection: 'Connection[Any]', job_type: 'str | None' = None) -> 'list[Footprint]'",
    "get": "(connection: 'Connection[Any]', run: 'int') -> 'Run | None'",
    "handle_close": "(connection: 'Connection[Any]', run: 'int') -> 'bool'",
    "handle_set": "(connection: 'Connection[Any]', run: 'int', h: 'Holder | Claim', handle: 'Any') -> 'bool'",
    "history": "(connection: 'Connection[Any]', runs: 'Sequence[int]', *, names: 'Sequence[str] | None' = None, newest: 'int | None' = None) -> 'list[Event]'",
    "hold": "(connection: 'Connection[Any]', run: 'int') -> 'Run | None'",
    "holder_beat": "(connection: 'Connection[Any]', h: 'Holder') -> 'bool'",
    "holder_current": "(connection: 'Connection[Any]', h: 'Holder') -> 'bool'",
    "identity": "(h: 'Holder | Claim') -> 'Holder'",
    "lane_seconds": "(connection: 'Connection[Any]', executor: 'str', host: 'str', window: 'timedelta') -> 'dict[str, float]'",
    "lease.Lease": "(record: 'int', kind: 'str', run: 'int | None', holder: 'str', until: 'datetime | None', why: 'str | None', taken_at: 'datetime', created_by: 'str') -> None",
    "lease.Taken": "(ok: 'bool', lease: 'Lease') -> None",
    "lease.drop": "(connection: 'Connection[Any]', record: 'int', run: 'int | None' = None, holder: 'str | None' = None) -> 'bool'",
    "lease.live": "(connection: 'Connection[Any]', records: 'Sequence[int]') -> 'dict[int, Lease]'",
    "lease.take": "(connection: 'Connection[Any]', record: 'int', kind: 'Kind', holder: 'str', actor: 'str', *, run: 'int | None' = None, until: 'datetime | None' = None, why: 'str | None' = None, force: 'bool' = False) -> 'Taken'",
    "lock": "(connection: 'Connection[Any]', runs: 'list[int]', executor: 'str', host: 'str', n: 'int', reclaim: 'bool' = True) -> 'list[Run]'",
    "owner_hold.Hold": "(owner: 'int', reason: 'str', wait: 'str | None', at: 'datetime', created_by: 'str') -> None",
    "owner_hold.cancel_queued": "(connection: 'Connection[Any]', owners: 'Sequence[int]', why: 'str') -> 'list[int]'",
    "owner_hold.held": "(connection: 'Connection[Any]', runs: 'Sequence[int]') -> 'set[int]'",
    "owner_hold.hold": "(connection: 'Connection[Any]', owners: 'Sequence[int]', reason: 'str', actor: 'str', wait: 'str | None' = None) -> 'int'",
    "owner_hold.holds": "(connection: 'Connection[Any]', owners: 'Sequence[int]') -> 'dict[int, Hold]'",
    "owner_hold.release": "(connection: 'Connection[Any]', owners: 'Sequence[int]') -> 'int'",
    "owns": "(connection: 'Connection[Any]', run: 'int', h: 'Holder | Claim') -> 'bool'",
    "pick": "(connection: 'Connection[Any]', where: 'Where', *, limit: 'int') -> 'list[Run]'",
    "pin": "(connection: 'Connection[Any]', run: 'int', host: 'str | None', was: 'str | None' = None) -> 'bool'",
    "prio": "(connection: 'Connection[Any]', runs: 'Sequence[int]', prio: 'int') -> 'int'",
    "put": "(connection: 'Connection[Any]', job_type: 'str', executor: 'str', actor: 'str', params: 'Any' = None, origin: 'str' = 'background', prio: 'int' = 5, idem_key: 'str | None' = None, parent: 'int | None' = None, due_at: 'datetime | None' = None, thing: 'bool' = False, title: 'str | None' = None, text: 'str | None' = None, target_host: 'str | None' = None, requires: 'Any' = None, share_key: 'str | None' = None, score: 'float | None' = None, deadline: 'datetime | None' = None, data: 'Any' = None) -> 'tuple[int, bool]'",
    "renew": "(connection: 'Connection[Any]', run: 'int', h: 'Holder | Claim', lease: 'timedelta') -> 'bool'",
    "result": "(connection: 'Connection[Any]', run: 'int', h: 'Holder | Claim', type: 'str', actor: 'str', title: 'str | None' = None, text: 'str | None' = None, data: 'Any' = None, under: 'int | None' = None) -> 'int | None'",
    "retry": "(connection: 'Connection[Any]', run: 'int', actor: 'str', due_at: 'datetime | None' = None) -> 'int'",
    "rss_p95": "(connection: 'Connection[Any]', job_type: 'str', size: 'str' = '', min_samples: 'int' = 1) -> 'float | None'",
    "runs": "(connection: 'Connection[Any]', where: 'Where', *, order: 'Order' = 'newest', limit: 'int | None' = None) -> 'list[Run]'",
    "sweep": "(connection: 'Connection[Any]', before: 'datetime', actor: 'str', n: 'int' = 1000) -> 'int'",
    "take": "(connection: 'Connection[Any]', run: 'int', h: 'Holder', lease: 'timedelta', reserved: 'Any' = None, code: 'str | None' = None) -> 'Run | None'",
    "try_hold": "(connection: 'Connection[Any]', run: 'int') -> 'Run | None'",
    "unreserve": "(connection: 'Connection[Any]', run: 'int') -> 'Any'",
    "wait": "(connection: 'Connection[Any]', run: 'int', h: 'Holder | Claim', state: 'str', wake: 'Any' = None, due_at: 'datetime | None' = None) -> 'bool'",
    "wake": "(connection: 'Connection[Any]', run: 'int', due_at: 'datetime | None' = None) -> 'bool'",
    "yield_run": "(connection: 'Connection[Any]', run: 'int', h: 'Holder | Claim', due_at: 'datetime | None' = None) -> 'bool'",
}

MIGRATIONS = {
    "0001_tables.sql": "1f0b6bd04d7c0c76da081019d6014d8c64c1c8e24e06b2da787cafa083d169ad",
    "0002_claim.sql": "84308156904762d0eec6d149871ec6b2661cfbe77fc00b6a00db5d4712b21c36",
    "0003_transitions.sql": "9d5f17149e49de0a904669a507ea44756c581eb80b6df2a8fa54fd8fa4db6f09",
    "0004_artifacts.sql": "7b77bc6a3c395573b137085c737de6d0b0fe4fe6f4170d7dce1e0e87b383b86d",
    "0005_prio.sql": "c80d2a5dfa082dd80bea82821366da5c20b2eb5eebbaff359db1d463cde0fd78",
    "0006_events_derive.sql": "ad5c9670925de1c7a377103c21771d30a67e13a4c9efe614ad94317ad45212c8",
    "0007_worker_actor.sql": "8e36950e2a771a345e169aff24b9c769510f515ae76c47ee34396e8753c85649",
    "0008_deadline.sql": "ccea98a2962cc74a70957c18c5150de01f0726303d15684e88b4d04f764fcba6",
    "0009_event_record.sql": "5f0c7ca4d7ed17fb401b3319ad249cd4405008dd390f82f07fa06082d4ce171c",
    "0010_result_fields.sql": "4b0f7e61a339e44bc79e64a606d14cb29aa8b10d9c2c21f9967ab467f9815772",
    "0011_lease_and_hold.sql": "3b8c604a159897c4e803e792d2fc8ee227fa0b465b52b0cc9e34c06764dababd",
    "0012_claim_generation.sql": "8db2a003353a5347cf88d62f1ff3ac72d34fd8e331533e22a867bdce25d08d98",
    "0013_adopt_cancel.sql": "9a2f1ccd8901ed8e16a81366c9b4fecb96a29baae8aadf454ff2123175a22b37",
}


@pytest.mark.parametrize("name", sorted(SIGNATURES))
def test_public_run_calls_accept_the_same_arguments(name: str) -> None:
    """Preserve positional calls, keywords, defaults and typing of existing callers."""
    module, _, symbol = name.rpartition(".")
    source = {"": jobrun, "lease": lease, "owner_hold": owner_hold}[module]
    assert str(inspect.signature(getattr(source, symbol))) == SIGNATURES[name]


def test_restart_selection_has_one_owner() -> None:
    """The host delegates restart selection and has no separate call convention."""
    import precis_jobrun as runs
    from precis_worker import windows

    assert not hasattr(jobrun, "reclaimable")
    assert windows.jobs.reclaimable is runs.reclaimable
    assert windows.jobs.Restart is runs.Restart


def test_application_supplies_the_unchanged_job_module() -> None:
    """A missing, renamed, extra or changed resource invalidates the extraction."""
    module = jobrun.MODULE
    assert (module.name, module.requires, module.schema) == ("job", ("core",), None)
    observed = {
        item.name: hashlib.sha256(item.read_bytes()).hexdigest()
        for item in module.directory.iterdir()
        if item.name.endswith(".sql")
    }
    assert observed == MIGRATIONS


APPLIED = datetime(2026, 1, 1, tzinfo=UTC)


class _Rows:
    def __init__(self) -> None:
        self.statements: list[str] = []

    def execute(self, query: str, values: Any) -> _Rows:
        self.statements.append(query)
        return self

    def fetchall(self) -> list[tuple[Any, ...]]:
        return [(*range(19), "h", "p", "b", *range(22, 42), APPLIED, 43)]


def test_selection_and_claim_agree_on_all_run_columns() -> None:
    """Decode identical run projections including holder, apply state and generation."""
    from typing import cast

    rows = _Rows()
    conn = cast(Any, rows)
    found = jobrun.get(conn, 1)
    assert found is not None
    holder = jobrun.Holder("h", "p", "b")
    assert found == jobrun.take(conn, 1, holder, timedelta(minutes=1))
    assert found.claimed_by == holder
    assert found.claim_generation == 43
    assert found.applied_at == APPLIED
    assert len(rows.statements) == 2
    assert all(query.startswith("SELECT ") for query in rows.statements)
