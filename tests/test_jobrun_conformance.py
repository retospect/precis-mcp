"""The same read scenarios over legacy job rows and the independent job schema."""

from __future__ import annotations

import ast
import inspect
import json
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from typing import Any, get_args

import psycopg
import pytest
from mcp_dispatch_pg import Holder
from psycopg.types.json import Jsonb

from precis import jobrun
from precis.jobrows import claim, lease, names, transition
from precis.store.store import Store
from precis.store.types import ChunkInsert, Ref
from precis.testing import jobrun as fixtures
from precis.workers._mint import mint_background_job

job_database = fixtures.job_database
T0 = datetime(2000, 1, 1, tzinfo=UTC)
T1 = datetime(2001, 1, 1, tzinfo=UTC)
T2 = datetime(2002, 1, 1, tzinfo=UTC)
T3 = datetime(2099, 1, 1, tzinfo=UTC)
HOLDER = Holder("maple", "worker", "first")
READS = (names, jobrun)
_STORAGE_KEYS = {
    "retry_of",
    "job_type",
    "executor",
    "params",
    "requires",
    "origin",
    "idem_key",
    "reserved",
    "deadline",
    "error",
    "footprint",
    "reclaims",
    "started_at",
    "finished_at",
    "lane",
    "score",
    "wake_when",
    "wake_deadline",
    "lease_host",
    "lease_process",
    "lease_boot_id",
    "last_claimed_at",
    "lease_until",
    "lease_code",
    "compute_handle",
    "compute_handle_released",
}


@dataclass
class _Pair:
    store: Store
    database: fixtures._Database
    old: psycopg.Connection[Any]
    new: psycopg.Connection[Any]
    numbers: tuple[list[int], list[int]] = field(default_factory=lambda: ([], []))
    records: tuple[list[int], list[int]] = field(default_factory=lambda: ([], []))
    created: list[datetime] = field(default_factory=list)
    event_counts: dict[int, int] = field(default_factory=dict)
    scratch: list[dict[str, Any]] = field(default_factory=list)

    @property
    def connections(self) -> tuple[psycopg.Connection[Any], psycopg.Connection[Any]]:
        return self.old, self.new

    def put(self, *, commit: bool = True, **values: Any) -> int:
        """Use both mint doors, then align writer-chosen timestamps for comparison."""
        logical = len(self.created)
        values = {"job_type": "example", "executor": "lane", "params": {}, **values}
        params = dict(values["params"])
        if values.get("target_host") is not None:
            params["target_node"] = values["target_host"]
        meta = {**values.get("data", {})}
        for key in ("requires", "idem_key", "deadline", "retry_of"):
            if values.get(key) is not None:
                value = values[key]
                if key == "deadline":
                    value = value.timestamp()
                elif key == "retry_of":
                    value = self.numbers[0][value]
                meta[key] = value
        if values.get("share_key") is not None:
            meta["lane"] = values["share_key"]
        parent = values.get("parent")
        ref = mint_background_job(
            self.store,
            conn=self.old,
            job_type=values["job_type"],
            executor=values["executor"],
            title="Read conformance",
            params=params,
            prio=values.get("prio", 5),
            origin=values.get("origin", "background"),
            idem_key=values.get("idem_key"),
            parent_id=None if parent is None else self.numbers[0][parent],
            meta_extra=meta,
        )
        # The switch is off here, so the mint wrote an old row.
        assert isinstance(ref, Ref)
        scratch = {
            key: value for key, value in ref.meta.items() if key not in _STORAGE_KEYS
        }
        number, fresh = jobrun.put(
            self.new,
            values["job_type"],
            values["executor"],
            "writer",
            params=params,
            origin=values.get("origin", "background"),
            prio=values.get("prio", 5),
            idem_key=values.get("idem_key"),
            parent=None if parent is None else self.records[1][parent],
            due_at=ref.created_at,
            thing=True,
            target_host=values.get("target_host"),
            requires=values.get("requires"),
            share_key=values.get("share_key"),
            deadline=values.get("deadline"),
            data=scratch,
        )
        assert fresh
        fresh_run = jobrun.get(self.new, number)
        assert fresh_run is not None and fresh_run.record is not None
        self.numbers[0].append(ref.id)
        self.numbers[1].append(number)
        self.records[0].append(ref.id)
        self.records[1].append(fresh_run.record)
        self.created.append(ref.created_at)
        self.scratch.append(scratch)
        fixtures.seed_legacy_times(self.old, ref.id, status_at=ref.created_at)
        fixtures.seed_run_fields(
            self.new, number, created_at=ref.created_at, queued_at=ref.created_at
        )
        if values.get("retry_of") is not None:
            fixtures.seed_run_fields(
                self.new, number, retry_of=self.numbers[1][values["retry_of"]]
            )
        if commit:
            self.commit()
        return logical

    def commit(self) -> None:
        self.old.commit()
        self.new.commit()

    def patch(self, logical: int, **values: Any) -> None:
        """Stamp legacy metadata through its existing statement functions."""
        old, new = (numbers[logical] for numbers in self.numbers)
        meta: dict[str, Any] = {}
        if values.get("state") in jobrun.TERMINAL:
            values = {"finished_at": T2, **values}
        new_values = dict(values)
        mapping = {
            "share_key": "lane",
            "claimed_at": "last_claimed_at",
            "code": "lease_code",
            "handle": "compute_handle",
            "due_at": "lease_until",
        }
        for key, value in values.items():
            if key == "state":
                fixtures.seed_legacy_state(self.store, self.old, old, value)
            elif key == "prio":
                self.store.set_prio(old, value, conn=self.old)
            elif key == "handle_open":
                meta["compute_handle_released"] = not value
            elif key == "wake":
                wake = dict(value) if value is not None else {}
                meta["wake_deadline"] = wake.pop("deadline", None)
                meta["wake_when"] = wake or None
            elif key == "data":
                meta.update(value)
                prior = jobrun.get(self.new, new)
                assert prior is not None
                new_values["data"] = {**prior.data, **value}
            elif key == "queued_at":
                pass  # Align the STATUS time after any state replacement below.
            elif key == "created_at":
                raise ValueError("Legacy creation times come from mint")
            elif key == "deadline":
                meta[key] = None if value is None else value.timestamp()
            elif key == "reclaims":
                meta[key] = [
                    {"at": T1.isoformat(), "why": "lease-expired"} for _ in range(value)
                ]
            else:
                meta[mapping.get(key, key)] = (
                    value.isoformat() if isinstance(value, datetime) else value
                )
        if "lease_until" in values:
            new_values["due_at"] = values["lease_until"] or self.created[logical]
        if "due_at" in values:
            new_values["lease_until"] = values["due_at"]
        claim_keys = {"last_claimed_at", "started_at", "reclaims", "lease_code"}
        claimed = {key: meta.pop(key) for key in tuple(meta) if key in claim_keys}
        if claimed:
            claim.stamp_lease_identity(self.old, fields=Jsonb(claimed), job_id=old)
        completion = {
            key: meta.pop(key)
            for key in tuple(meta)
            if key in {"finished_at", "error", "footprint"}
        }
        if completion:
            transition.stamp_completion(self.old, fields=Jsonb(completion), job_id=old)
        if "reserved" in meta:
            claim.stamp_reservation(
                self.old, reservation_json=json.dumps(meta.pop("reserved")), job_id=old
            )
        if "wake_when" in meta:
            lease.yield_claim(self.old, fields=Jsonb(meta), job_id=old)
            new_values["lease_until"] = None
            new_values["due_at"] = self.created[logical]
        elif meta:
            self.store.update_ref(old, meta_patch=meta, conn=self.old)
        if "queued_at" in values or values.get("state") in ("queued", "yielded"):
            prior = jobrun.get(self.new, new)
            assert prior is not None
            fixtures.seed_legacy_times(
                self.old, old, status_at=values.get("queued_at", prior.queued_at)
            )
        fixtures.seed_run_fields(self.new, new, **new_values)
        self.commit()

    def take(self, logical: int, holder: Holder = HOLDER, seconds: float = 300) -> None:
        old, new = (numbers[logical] for numbers in self.numbers)
        assert (
            jobrun.take(self.new, new, holder, timedelta(seconds=seconds)) is not None
        )
        claim.stamp_lease_identity(
            self.old,
            job_id=old,
            fields=Jsonb(
                {
                    "lease_host": holder.host,
                    "lease_process": holder.process,
                    "lease_boot_id": holder.boot,
                    "last_claimed_at": T1.isoformat(),
                    "started_at": T1.isoformat(),
                }
            ),
        )
        lease.stamp_lease(self.old, lease_seconds=seconds, job_id=old)
        fixtures.seed_legacy_state(self.store, self.old, old, "running")
        self.store.record_heartbeat(
            holder.host, meta={"boot_ids": {holder.process: holder.boot}}, conn=self.old
        )
        self.commit()
        # A fixed timestamp avoids comparing separate database clocks.
        self.patch(
            logical, claimed_at=T1, started_at=T1, lease_until=T0 if seconds < 0 else T3
        )

    def beat(self, holder: Holder) -> None:
        self.store.record_heartbeat(
            holder.host, meta={"boot_ids": {holder.process: holder.boot}}, conn=self.old
        )
        fixtures.seed_holder_beat(self.new, holder)
        self.commit()

    def where(self, side: int, **values: Any) -> jobrun.Where:
        for key in ("ids", "record", "parent", "before", "after", "skip_inactive"):
            if key in values:
                numbers = (
                    self.records[side]
                    if key in ("record", "parent")
                    else self.numbers[side]
                )
                value = values[key]
                values[key] = (
                    [numbers[n] for n in value]
                    if isinstance(value, (tuple, list))
                    else numbers[value]
                )
        return jobrun.Where(**values)

    def normalized(self, side: int, run: jobrun.Run) -> dict[str, Any]:
        result = asdict(run)
        # Legacy projections have no service accounting fields.
        if side == 0:
            assert run.served_host is None and run.served_until is None
        # A legacy row has no generation. Each native take in this fixture is a first.
        generation = result.pop("claim_generation")
        assert generation == (1 if side and run.claimed_by is not None else 0)
        result.pop("served_host")
        result.pop("served_until")
        for key in ("attempt", "record", "summary", "created_by"):
            result.pop(key)
        result["id"] = self.numbers[side].index(run.id)
        for key in ("parent", "retry_of"):
            if result[key] is not None:
                numbers = self.records[side] if key == "parent" else self.numbers[side]
                result[key] = numbers.index(result[key])
        return result

    def runs(
        self,
        expected: list[int],
        *,
        order: Any = "newest",
        limit: int | None = None,
        **where: Any,
    ) -> None:
        results = []
        for side, (read, connection) in enumerate(
            zip(READS, self.connections, strict=True)
        ):
            rows = read.runs(
                connection, self.where(side, **where), order=order, limit=limit
            )
            results.append([self.normalized(side, row) for row in rows])
            assert [row["id"] for row in results[-1]] == expected
        assert results[0] == results[1]

    @contextmanager
    def connect(
        self, side: int, *, lock_timeout: int = 1000
    ) -> Iterator[psycopg.Connection[Any]]:
        if side:
            with self.database.connect(lock_timeout=lock_timeout) as connection:
                yield connection
        else:
            with self.store.pool.connection(timeout=5) as connection:
                connection.execute(
                    "SELECT set_config('statement_timeout', '5000', true)"
                )
                connection.execute(
                    "SELECT set_config('lock_timeout', %s, true)", (str(lock_timeout),)
                )
                yield connection


@pytest.fixture
def pair(store: Store, job_database: fixtures._Database) -> Iterator[_Pair]:
    with store.pool.connection(timeout=5) as old, job_database.connect() as new:
        old.execute("SELECT set_config('statement_timeout', '10000', true)")
        old.execute("SELECT set_config('lock_timeout', '1000', true)")
        fixtures.seed_actor(new, "system")
        yield _Pair(store, job_database, old, new)


def test_ids_and_record_select_the_same_created_run(pair: _Pair) -> None:
    one, _ = pair.put(), pair.put()
    pair.runs([one], ids=[one])
    pair.runs([one], record=one)
    pair.runs([one], record=[one])


def test_exclusive_number_bounds_compose_with_state_and_limit(pair: _Pair) -> None:
    """Both read layouts bind the right values around the optional state hint."""
    first, middle, last = pair.put(), pair.put(), pair.put()
    pair.runs([middle], after=first, before=last, states=["queued"], limit=1)
    assert _counts(pair, before=last, states=["queued"])[0].n == 2


def test_inactive_hints_preserve_waiting_work_with_launch_evidence(pair: _Pair) -> None:
    """Bound hints drop idle rows but preserve pending launches on both layouts."""
    idle = pair.put()
    launched = pair.put(data={"submit_attempt": "pending"})
    skipped = [idle, launched]
    pair.runs([launched], skip_inactive=skipped, states=["queued"])
    assert _counts(pair, skip_inactive=skipped, states=["queued"])[0].n == 1


def test_legacy_read_cannot_certify_an_unheld_restart(pair: _Pair) -> None:
    """Only the native relation can prove an expired run has no owner hold."""
    expired = pair.put()
    pair.take(expired, seconds=-1)
    old = pair.where(0, skip_inactive=[expired], states=["running"])
    new = pair.where(1, skip_inactive=[expired], states=["running"])
    assert names.count(pair.old, old)[0].n == 1
    assert jobrun.count(pair.new, new)[0].n == 0
    assert jobrun.count(pair.new, jobrun.Where(states=["running"]))[0].n == 1


def test_for_host_includes_matching_pins_and_unpinned_runs(pair: _Pair) -> None:
    here = pair.put(target_host="maple")
    pair.put(target_host="cedar")
    unpinned = pair.put()
    pair.runs([here, unpinned], for_host="maple", order="oldest")


@pytest.mark.parametrize("sequence", [False, True])
def test_parent_selects_the_same_created_parent(pair: _Pair, sequence: bool) -> None:
    parent, other = pair.put(), pair.put()
    match, _ = pair.put(parent=parent), pair.put(parent=other)
    pair.runs([match], parent=[parent] if sequence else parent)


@pytest.mark.parametrize(
    "field,match,other,query",
    [
        ("job_type", "chosen", "other", "chosen"),
        ("job_type", "chosen", "other", ["chosen"]),
        ("executor", "chosen", "other", "chosen"),
        ("target_host", "maple", "cedar", "maple"),
        ("origin", "human", "agent", "human"),
        ("share_key", "chosen", "other", "chosen"),
        ("idem_key", "chosen", "other", "chosen"),
        (
            "params",
            {"nested": {"x": 1, "y": 2}},
            {"nested": {"x": 2, "y": 2}},
            {"nested": {"x": 1}},
        ),
        (
            "data",
            {"nested": {"x": 1, "y": 2}},
            {"nested": {"x": 2, "y": 2}},
            {"nested": {"x": 1}},
        ),
    ],
)
def test_each_mint_field_selects_a_run_that_differs_only_in_that_field(
    pair: _Pair, field: str, match: Any, other: Any, query: Any
) -> None:
    one, _ = pair.put(**{field: match}), pair.put(**{field: other})
    pair.runs([one], **{field: query})


@pytest.mark.parametrize(
    "field,match,other,filter_name,query",
    [
        ("state", "queued", "yielded", "states", ["queued"]),
        ("handle_open", True, False, "handle_open", True),
        ("handle_open", False, True, "handle_open", False),
        ("reserved", {"host": "maple"}, {"host": "cedar"}, "reserved_host", "maple"),
        ("wake", {"kind": "signal"}, {"kind": "time"}, "wake_kind", "signal"),
    ],
)
def test_each_stamped_field_selects_a_run_that_differs_only_in_that_field(
    pair: _Pair, field: str, match: Any, other: Any, filter_name: str, query: Any
) -> None:
    one, two = pair.put(), pair.put()
    if field == "handle_open":
        pair.patch(one, handle={"pid": 1})
        pair.patch(two, handle={"pid": 1})
    pair.patch(one, **{field: match})
    pair.patch(two, **{field: other})
    pair.runs([one], **{filter_name: query})


@pytest.mark.parametrize("field", ["holder_host", "holder_process"])
@pytest.mark.parametrize("sequence", [False, True])
def test_each_holder_field_selects_the_matching_incarnation(
    pair: _Pair, field: str, sequence: bool
) -> None:
    one, two = pair.put(), pair.put()
    pair.take(one)
    other = (
        Holder("cedar", HOLDER.process, HOLDER.boot)
        if field == "holder_host"
        else Holder(HOLDER.host, "other", HOLDER.boot)
    )
    pair.take(two, other)
    value: Any = HOLDER.host if field == "holder_host" else HOLDER.process
    if sequence and field == "holder_host":
        value = [value]
    pair.runs([one], **{field: value})


@pytest.mark.parametrize("column", get_args(jobrun.Time))
def test_each_named_time_includes_since_and_excludes_until(
    pair: _Pair, column: Any
) -> None:
    one, two = pair.put(), pair.put()
    if column in ("created_at", "queued_at"):
        boundary = pair.created[two]
    else:
        pair.patch(one, **{column: T0})
        pair.patch(two, **{column: T1})
        boundary = T1
    pair.runs([two], time=column, since=boundary)
    pair.runs([one], time=column, until=boundary)


def test_two_fields_combine_with_and(pair: _Pair) -> None:
    one = pair.put(job_type="chosen", executor="chosen")
    pair.put(job_type="other", executor="chosen")
    pair.put(job_type="chosen", executor="other")
    pair.runs([one], job_type="chosen", executor="chosen")


@pytest.mark.parametrize(
    "field", ["ids", "record", "parent", "job_type", "states", "holder_host"]
)
def test_an_empty_sequence_matches_nothing(pair: _Pair, field: str) -> None:
    pair.put()
    empty: dict[str, Any] = {field: []}
    pair.runs([], **empty)


@pytest.mark.parametrize(
    "prefix,other", [("a%", "anything"), ("a_", "ab"), ("a!", "a"), ("a\\", "a")]
)
def test_an_idempotency_prefix_treats_pattern_characters_as_letters(
    pair: _Pair, prefix: str, other: str
) -> None:
    one = pair.put(idem_key=prefix + "child")
    pair.put(idem_key=other + "child")
    pair.runs([one], idem_prefix=prefix)


@pytest.mark.parametrize("state", ["running", "cancel_requested"])
def test_dead_and_live_leases_separate_expiry_and_restart_from_unheld_work(
    pair: _Pair, state: str
) -> None:
    expired, restarted, live, unheld, terminal = [pair.put() for _ in range(5)]
    pair.take(expired, seconds=-1)
    old = Holder("cedar", "worker", "first")
    pair.take(restarted, old)
    pair.beat(Holder(old.host, old.process, "second"))
    pair.take(live)
    for logical in (expired, restarted, live, unheld):
        pair.patch(logical, state=state)
    pair.patch(unheld, lease_until=T0)
    pair.take(terminal)
    pair.patch(terminal, state="succeeded", lease_until=T0)
    pair.runs([expired, restarted], lease="dead", order="oldest")
    pair.runs([live], lease="live")


@pytest.mark.parametrize("order", get_args(jobrun.Order))
def test_each_order_and_limit_has_the_same_tie_breaks(pair: _Pair, order: Any) -> None:
    a, b, c, d = [pair.put(prio=priority, commit=False) for priority in (2, 1, 1, 1)]
    pair.commit()
    for logical, finished in ((a, T1), (b, T2), (c, T2)):
        pair.patch(logical, finished_at=finished)
    expected = {
        "newest": [d, c, b, a],
        "oldest": [a, b, c, d],
        "queue": [b, c, d, a],
        "finished": [c, b, a, d],
    }
    pair.runs(expected[order], executor="lane", order=order)
    pair.runs(expected[order][:2], executor="lane", order=order, limit=2)
    pair.runs([], executor="lane", order=order, limit=0)


@pytest.mark.parametrize("state", ["queued", "yielded"])
def test_waiting_runs_read_and_sort_by_when_they_last_became_waiting(
    pair: _Pair, state: str
) -> None:
    one, two = pair.put(), pair.put()
    for logical, created, queued in ((one, T0, T2), (two, T1, T1)):
        pair.patch(logical, state=state, queued_at=queued)
        fixtures.seed_legacy_times(
            pair.old, pair.numbers[0][logical], created_at=created
        )
        fixtures.seed_run_fields(
            pair.new, pair.numbers[1][logical], created_at=created, due_at=created
        )
    pair.commit()
    pair.runs([two, one], states=(state,), order="queue")
    pair.runs([one], states=(state,), time="queued_at", since=T2)
    pair.runs([two], states=(state,), time="queued_at", until=T2)
    for side, (read, connection) in enumerate(
        zip(READS, pair.connections, strict=True)
    ):
        run = read.get(connection, pair.numbers[side][one])
        assert run is not None and run.created_at == T0 and run.queued_at == T2
    assert _counts(pair, ("state",)) == [jobrun.Count((state,), 2, T1, None, None)]


@pytest.mark.parametrize("state", jobrun.TERMINAL)
def test_terminal_runs_without_a_finish_stamp_read_and_sort_by_the_row_update(
    pair: _Pair, state: str
) -> None:
    one, two = pair.put(), pair.put()
    for logical, finished in ((one, T2), (two, T1)):
        pair.patch(logical, state=state)
        fixtures.seed_legacy_times(
            pair.old, pair.numbers[0][logical], finished_at=finished
        )
        fixtures.seed_run_fields(
            pair.new, pair.numbers[1][logical], finished_at=finished
        )
    pair.commit()

    # The old terminal stamp also writes a footprint and scratch keys, so the
    # two sides are compared by which runs they return, not field by field.
    def found(side: int, order: Any = "newest", **where: Any) -> list[int]:
        rows = READS[side].runs(
            pair.connections[side],
            pair.where(side, states=(state,), **where),
            order=order,
        )
        return [pair.numbers[side].index(row.id) for row in rows]

    for side, (read, connection) in enumerate(
        zip(READS, pair.connections, strict=True)
    ):
        assert found(side, "finished") == [one, two]
        assert found(side, time="finished_at", since=T2) == [one]
        assert found(side, time="finished_at", until=T2) == [two]
        run = read.get(connection, pair.numbers[side][one])
        assert run is not None and run.finished_at == T2
    assert _counts(pair)[0].newest_finished == T2


def test_running_rows_without_a_claim_stamp_use_the_running_status_time(
    pair: _Pair,
) -> None:
    one, two = pair.put(), pair.put()
    for logical, claimed in ((one, T1), (two, T2)):
        pair.patch(logical, state="running")
        fixtures.seed_legacy_times(
            pair.old, pair.numbers[0][logical], status_at=claimed
        )
        fixtures.seed_run_fields(pair.new, pair.numbers[1][logical], claimed_at=claimed)
    pair.commit()
    pair.runs([one], states=("running",), time="claimed_at", until=T2)
    pair.runs([two], states=("running",), time="claimed_at", since=T2)
    assert _counts(pair)[0].newest_claimed == T2


def test_an_unfiltered_listing_requires_a_limit(pair: _Pair) -> None:
    a, b, c = [pair.put() for _ in range(3)]
    pair.runs([c, b], limit=2)
    pair.runs([], limit=0)


def test_get_returns_every_representable_field_and_none_for_an_unknown_number(
    pair: _Pair,
) -> None:
    parent = pair.put()
    logical = pair.put(
        parent=parent,
        retry_of=parent,
        params={"input": [1]},
        requires={"memory": 3},
        origin="human",
        target_host="maple",
        share_key="shared",
        prio=2,
        idem_key="every-field",
        deadline=T3,
        data={"scratch": True},
    )
    pair.take(logical)
    pair.patch(
        logical,
        code="exit",
        reclaims=3,
        reserved={"host": "maple"},
        handle={"pid": 7},
        handle_open=True,
        wake={"kind": "signal", "deadline": 123},
        finished_at=T2,
        error="detail",
        footprint={"ru_maxrss_mb": 7},
    )
    # Wake stamps release leases; retained holder identity remains readable.
    rows = []
    for side, (read, connection) in enumerate(
        zip(READS, pair.connections, strict=True)
    ):
        run = read.get(connection, pair.numbers[side][logical])
        assert run is not None
        rows.append(pair.normalized(side, run))
        assert read.get(connection, -1) is None
        assert run.params == {"input": [1], "target_node": "maple"}
        assert run.claimed_by == HOLDER
        assert run.code == "exit" and run.reclaims == 3
        assert run.error == "detail" and run.footprint == {"ru_maxrss_mb": 7}
        assert run.wake == {"kind": "signal", "deadline": 123}
        assert run.deadline == T3 and run.score is None
        assert run.data["scratch"] is True
    assert rows[0] == rows[1]
    assert rows[0] == {
        "id": logical,
        "retry_of": parent,
        "parent": parent,
        "job_type": "example",
        "executor": "lane",
        "target_host": "maple",
        "params": {"input": [1], "target_node": "maple"},
        "requires": {"memory": 3},
        "origin": "human",
        "share_key": "shared",
        "prio": 2,
        "score": None,
        "idem_key": "every-field",
        "state": "running",
        "queued_at": pair.created[logical],
        "due_at": pair.created[logical],
        "wake": {"kind": "signal", "deadline": 123},
        "claimed_by": asdict(HOLDER),
        "claimed_at": T1,
        "lease_until": None,
        "code": "exit",
        "reclaims": 3,
        "reserved": {"host": "maple"},
        "handle": {"pid": 7},
        "handle_open": True,
        "deadline": T3,
        "started_at": T1,
        "finished_at": T2,
        "error": "detail",
        "footprint": {"ru_maxrss_mb": 7},
        "data": pair.scratch[logical],
        "created_at": pair.created[logical],
        # Result-apply state (job/0011): no writer sets it yet, the old rows have none.
        "apply": None,
        "apply_why": None,
        "applied_at": None,
    }


def test_unknown_legacy_state_is_returned_without_enumeration_validation(
    pair: _Pair,
) -> None:
    logical = pair.put()
    fixtures.seed_legacy_state(
        pair.store, pair.old, pair.numbers[0][logical], "historic-state"
    )
    run = names.get(pair.old, pair.numbers[0][logical])
    assert run is not None and run.state == "historic-state"


@pytest.mark.parametrize("terminal", jobrun.TERMINAL)
@pytest.mark.parametrize("terminal_first", [False, True])
def test_a_legacy_row_with_two_states_reads_as_its_terminal_one(
    pair: _Pair, terminal: str, terminal_first: bool
) -> None:
    logical = pair.put()
    number = pair.numbers[0][logical]
    first, second = (terminal, "queued") if terminal_first else ("queued", terminal)
    fixtures.seed_legacy_state(pair.store, pair.old, number, first)
    fixtures.seed_legacy_times(pair.old, number, status_at=T1)
    fixtures.seed_legacy_extra_state(pair.store, pair.old, number, second)
    run = names.get(pair.old, number)
    assert run is not None and run.state == terminal
    where = jobrun.Where(ids=[number])
    assert [
        (group.key, group.n) for group in names.count(pair.old, where, by=("state",))
    ] == [((terminal,), 1)]
    assert names.runs(pair.old, jobrun.Where(ids=[number], states=("queued",))) == []


def test_hold_blocks_until_release_and_try_hold_returns_at_once(pair: _Pair) -> None:
    logical = pair.put()
    for side, read in enumerate(READS):
        number = pair.numbers[side][logical]
        barrier = Barrier(2)

        def wait_for_row(
            side: int = side,
            read: Any = read,
            number: int = number,
            barrier: Barrier = barrier,
        ) -> jobrun.Run | None:
            with pair.connect(side, lock_timeout=3000) as connection:
                barrier.wait(timeout=5)
                return read.hold(connection, number)

        with (
            pair.connect(side) as one,
            pair.connect(side, lock_timeout=100) as two,
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            assert read.hold(one, number) is not None
            assert read.try_hold(two, number) is None
            assert read.get(two, number) is not None
            future = executor.submit(wait_for_row)
            try:
                barrier.wait(timeout=5)
                with pytest.raises(TimeoutError):
                    future.result(timeout=0.1)
            finally:
                one.commit()
            result = future.result(timeout=5)
            assert result is not None and result.id == number
            assert read.try_hold(two, number) is not None
            assert read.hold(two, -1) is None
            assert read.try_hold(two, -1) is None


def test_pick_skips_held_rows_and_both_connections_return_without_waiting(
    pair: _Pair,
) -> None:
    logical = [pair.put() for _ in range(5)]
    results = []
    for side, read in enumerate(READS):
        where = pair.where(side, executor="lane")
        with (
            pair.connect(side, lock_timeout=100) as one,
            pair.connect(side, lock_timeout=100) as two,
        ):
            first = read.pick(one, where, limit=2)
            second = read.pick(two, where, limit=2)
            third = read.pick(one, where, limit=5)
            assert read.pick(two, where, limit=0) == []
            result = [
                [pair.numbers[side].index(row.id) for row in rows]
                for rows in (first, second, third)
            ]
            assert result == [logical[:2], logical[2:4], logical[:2] + logical[4:]]
            results.append(result)
    assert results[0] == results[1]


def _counts(pair: _Pair, by: tuple[Any, ...] = (), **where: Any) -> list[jobrun.Count]:
    results = []
    for side, (read, connection) in enumerate(
        zip(READS, pair.connections, strict=True)
    ):
        rows = read.count(connection, pair.where(side, **where), by=by)
        normalized = []
        for row in rows:
            key = tuple(
                pair.records[side].index(value)
                if column in ("record", "parent") and value is not None
                else value
                for column, value in zip(by, row.key, strict=True)
            )
            normalized.append(
                jobrun.Count(
                    key,
                    row.n,
                    row.oldest_queued,
                    row.newest_claimed,
                    row.newest_finished,
                )
            )
        results.append(normalized)
    assert results[0] == results[1]
    return results[0]


def test_ungrouped_count_includes_empty_results(pair: _Pair) -> None:
    assert _counts(pair) == [jobrun.Count((), 0, None, None, None)]
    one, _ = pair.put(), pair.put()
    assert _counts(pair)[0].n == 2
    assert _counts(pair, ids=[])[0].n == 0
    assert _counts(pair, ids=[one])[0].n == 1


@pytest.mark.parametrize("column", get_args(jobrun.By))
def test_each_grouping_column_preserves_keys_and_nulls(
    pair: _Pair, column: Any
) -> None:
    parent = pair.put()
    kwargs: dict[str, Any] = (
        {column: "chosen"}
        if column in ("executor", "job_type", "share_key", "target_host")
        else {}
    )
    if column == "origin":
        kwargs = {"origin": "human"}
    if column == "parent":
        kwargs = {"parent": parent}
    a, b, c = pair.put(**kwargs), pair.put(**kwargs), pair.put()
    if column in ("holder_host", "holder_process", "code"):
        for number in (a, b):
            pair.take(number)
            if column == "code":
                pair.patch(number, code="chosen")
    elif column == "state":
        pair.patch(c, state="yielded")
    rows = _counts(pair, (column,), ids=[a, b, c])
    assert sum(row.n for row in rows) == 3
    assert sorted(row.n for row in rows) == (
        [1, 1, 1] if column == "record" else [1, 2]
    )
    if column in (
        "target_host",
        "share_key",
        "parent",
        "holder_host",
        "holder_process",
        "code",
    ):
        assert rows[0].key == (None,)
    assert _counts(pair, (column,), ids=[]) == []


def test_two_grouping_columns_keep_the_requested_order(pair: _Pair) -> None:
    pair.put(job_type="alpha", executor="one")
    pair.put(job_type="alpha", executor="one")
    pair.put(job_type="alpha", executor="two")
    pair.put(job_type="beta", executor="one")
    assert {row.key: row.n for row in _counts(pair, ("job_type", "executor"))} == {
        ("alpha", "one"): 2,
        ("alpha", "two"): 1,
        ("beta", "one"): 1,
    }


def test_count_reports_all_three_aggregate_times(pair: _Pair) -> None:
    a, b, _ = [pair.put() for _ in range(3)]
    pair.patch(a, claimed_at=T1, finished_at=T2)
    pair.patch(b, claimed_at=T2, finished_at=T1)
    assert _counts(pair, ("executor",)) == [
        jobrun.Count(("lane",), 3, pair.created[a], T2, T2)
    ]


def _event(pair: _Pair, logical: int, text: str, kind: str = "job_event") -> None:
    ordinal = pair.event_counts.get(logical, 0)
    pair.event_counts[logical] = ordinal + 1
    chunks = pair.store.chunks.insert_chunks(
        pair.numbers[0][logical],
        [ChunkInsert(ord=ordinal, text=text, meta={"chunk_kind": kind})],
        conn=pair.old,
    )
    if kind == "job_event":
        number = jobrun.event(
            pair.new, pair.numbers[1][logical], kind, "system", {"text": text}
        )
        fixtures.seed_event_time(pair.new, number, chunks[0].created_at)
    pair.commit()


def _history(pair: _Pair, logical: list[int], **kwargs: Any) -> list[tuple[Any, ...]]:
    results = []
    for side, (read, connection) in enumerate(
        zip(READS, pair.connections, strict=True)
    ):
        rows = read.history(
            connection, [pair.numbers[side][number] for number in logical], **kwargs
        )
        assert [row.id for row in rows] == sorted(row.id for row in rows)
        assert all(
            row.record == pair.records[side][pair.numbers[side].index(row.run)]
            for row in rows
        )
        results.append(
            [
                (
                    pair.numbers[side].index(row.run),
                    row.event,
                    row.actor,
                    row.at,
                    row.payload,
                )
                for row in rows
            ]
        )
    assert results[0] == results[1]
    return results[0]


def test_history_reads_only_event_chunks_of_the_requested_runs(pair: _Pair) -> None:
    one, two, other = [pair.put() for _ in range(3)]
    _event(pair, two, "first")
    _event(pair, other, "excluded")
    _event(pair, one, "second")
    _event(pair, one, "not an event", "job_summary")
    rows = _history(pair, [one, two, one])
    assert [(row[0], row[4]) for row in rows] == [
        (two, {"text": "first"}),
        (one, {"text": "second"}),
    ]
    assert _history(pair, []) == []
    for read, connection in zip(READS, pair.connections, strict=True):
        assert read.history(connection, [-1]) == []


def test_history_filters_names_before_taking_the_newest_events_per_run(
    pair: _Pair,
) -> None:
    one, two = pair.put(), pair.put()
    for logical, text in ((one, "a"), (two, "b"), (one, "c"), (two, "d"), (one, "e")):
        _event(pair, logical, text)
    assert [row[4]["text"] for row in _history(pair, [one, two], newest=2)] == [
        "b",
        "c",
        "d",
        "e",
    ]
    assert [
        row[4]["text"]
        for row in _history(pair, [one, two], names=["job_event"], newest=1)
    ] == ["d", "e"]
    assert _history(pair, [one, two], newest=0) == []
    assert _history(pair, [one, two], names=[]) == []
    assert _history(pair, [one, two], names=["absent"]) == []


def test_footprints_reports_the_same_type_size_counts_and_percentiles(
    pair: _Pair,
) -> None:
    assert names.footprints(pair.old) == jobrun.footprints(pair.new) == []
    for kind, size, samples in (
        ("alpha", None, (0, 100)),
        ("alpha", "small", (20, 40)),
        ("beta", "small", (7,)),
    ):
        for sample in samples:
            data = {} if size is None else {"size": {"name": "batch", "value": size}}
            logical = pair.put(job_type=kind, data=data)
            pair.take(logical)
            assert jobrun.finish(
                pair.new,
                pair.numbers[1][logical],
                HOLDER,
                "succeeded",
                footprint={"ru_maxrss_mb": sample},
            )
            pair.patch(logical, state="succeeded", footprint={"ru_maxrss_mb": sample})
    old, new = names.footprints(pair.old), jobrun.footprints(pair.new)
    assert [(row.job_type, row.size, row.n, row.kept) for row in old] == [
        ("alpha", "", 2, 2),
        ("alpha", "batch=small", 2, 2),
        ("beta", "batch=small", 1, 1),
    ]
    assert old == new
    for row, expected in zip(old, ((50, 95), (30, 39), (7, 7)), strict=True):
        assert (row.p50, row.p95) == pytest.approx(expected)
    assert (
        names.footprints(pair.old, "alpha")
        == jobrun.footprints(pair.new, "alpha")
        == old[:2]
    )
    assert (
        names.footprints(pair.old, "missing")
        == jobrun.footprints(pair.new, "missing")
        == []
    )


def test_footprints_puts_malformed_sizes_in_the_empty_bucket(pair: _Pair) -> None:
    for size in (
        None,
        {},
        ["batch", "large"],
        {"name": 2, "value": "large"},
        {"name": "batch", "value": 2},
    ):
        logical = pair.put(job_type="malformed", data={"size": size})
        pair.take(logical)
        assert jobrun.finish(
            pair.new,
            pair.numbers[1][logical],
            HOLDER,
            "succeeded",
            footprint={"ru_maxrss_mb": 7},
        )
        pair.patch(logical, state="succeeded", footprint={"ru_maxrss_mb": 7})
    assert (
        names.footprints(pair.old)
        == jobrun.footprints(pair.new)
        == [jobrun.Footprint("malformed", "", 5, 5, 7, 7)]
    )


def test_every_legacy_read_works_with_only_pg_catalog_on_the_search_path(
    pair: _Pair,
) -> None:
    logical = pair.put()
    _event(pair, logical, "example")
    number = pair.numbers[0][logical]
    with pair.connect(0) as connection:
        connection.execute("SET LOCAL search_path = pg_catalog")
        for read in (names.get, names.hold, names.try_hold):
            run = read(connection, number)
            assert run is not None and run.id == number
        where = jobrun.Where(ids=[number])
        assert [row.id for row in names.runs(connection, where)] == [number]
        assert [row.id for row in names.pick(connection, where, limit=1)] == [number]
        assert names.count(connection, where)[0].n == 1
        assert names.history(connection, [number])[0].payload == {"text": "example"}
        assert names.footprints(connection) == []


class _NoStatements:
    def execute(self, *_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("validation sent a statement")


class _Statements:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def execute(self, query: str, values: tuple[Any, ...]) -> _Statements:
        self.calls.append((query, values))
        return self

    def fetchall(self) -> list[Any]:
        return []


@pytest.mark.parametrize(
    "name",
    ["get", "hold", "try_hold", "runs", "pick", "count", "history", "footprints"],
)
def test_the_read_signatures_and_types_have_one_definition(name: str) -> None:
    from precis import jobapi

    assert inspect.signature(getattr(names, name)) == inspect.signature(
        getattr(jobrun, name)
    )
    # The facade selects one of the two by the job switch; its parameters
    # are the shared signature's.
    assert [
        (p.name, p.kind, p.default)
        for p in inspect.signature(getattr(jobapi, name)).parameters.values()
    ] == [
        (p.name, p.kind, p.default)
        for p in inspect.signature(getattr(names, name)).parameters.values()
    ]
    for type_name in (
        "Run",
        "Where",
        "Count",
        "Event",
        "Footprint",
        "Order",
        "By",
        "LIVE",
        "TERMINAL",
    ):
        assert getattr(jobapi, type_name) is getattr(jobrun, type_name)


def test_the_read_facade_imports_only_its_two_implementations() -> None:
    source = Path(__file__).parents[1] / "src/precis/jobapi.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "precis.jobrows":
                module += "." + ",".join(a.name for a in node.names)
            modules.add(module)
        elif isinstance(node, ast.Import):
            modules.update(a.name for a in node.names)
    # Of precis, only the two implementations; the rest is the switch's
    # environment read and type names.
    assert {m for m in modules if m.startswith("precis")} <= {
        "precis",
        "precis.jobrows.names",
        "precis.jobrun",
    }
    assert {m for m in modules if not m.startswith("precis")} <= {
        "os",
        "collections.abc",
        "typing",
        "psycopg",
    }


@pytest.mark.parametrize("read", READS, ids=["legacy", "jobrun"])
@pytest.mark.parametrize(
    "name",
    ["get", "hold", "try_hold", "runs", "pick", "count", "history", "footprints"],
)
def test_each_read_sends_one_statement_on_the_borrowed_connection(
    read: Any, name: str
) -> None:
    connection = _Statements()
    if name in ("get", "hold", "try_hold"):
        getattr(read, name)(connection, 1)
    elif name in ("runs", "pick", "count"):
        kwargs = {"limit": 1} if name == "pick" else {}
        getattr(read, name)(connection, jobrun.Where(ids=[1]), **kwargs)
    elif name == "history":
        read.history(connection, [1])
    else:
        read.footprints(connection)
    assert len(connection.calls) == 1


@pytest.mark.parametrize("read_name", ["runs", "pick", "count"])
@pytest.mark.parametrize("field", ["states", "lease", "time"])
def test_invalid_where_enumerations_raise_the_same_error_without_a_statement(
    read_name: str, field: str
) -> None:
    errors = []
    for read in READS:
        value: Any = ["unknown"] if field == "states" else "unknown"
        kwargs = {"limit": 1} if read_name == "pick" else {}
        with pytest.raises(ValueError) as error:
            getattr(read, read_name)(
                _NoStatements(), jobrun.Where(**{field: value}), **kwargs
            )
        errors.append(str(error.value))
    assert errors[0] == errors[1]


@pytest.mark.parametrize(
    "call",
    [
        lambda read, c: read.runs(c, jobrun.Where(), order="unknown", limit=1),
        lambda read, c: read.count(c, jobrun.Where(), by=("unknown",)),
        lambda read, c: read.runs(c, jobrun.Where()),
        lambda read, c: read.pick(c, jobrun.Where(), limit=1),
        lambda read, c: read.pick(c, jobrun.Where(time="finished_at"), limit=1),
        lambda read, c: read.runs(c, jobrun.Where(ids=[1]), limit=-1),
        lambda read, c: read.pick(c, jobrun.Where(ids=[1]), limit=-1),
        lambda read, c: read.history(c, [1], newest=-1),
        lambda read, c: read.runs(c, jobrun.Where(ids=[1]), limit=1.5),
    ],
)
def test_invalid_orders_groups_limits_and_unset_filters_refuse_without_a_statement(
    call: Callable[..., Any],
) -> None:
    errors = []
    for read in READS:
        with pytest.raises(ValueError) as error:
            call(read, _NoStatements())
        errors.append(str(error.value))
    assert errors[0] == errors[1]
