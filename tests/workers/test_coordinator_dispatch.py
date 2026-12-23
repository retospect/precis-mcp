"""``coordinator._run_one`` routes plugin job_types through their
``spec.dispatch`` callable and rejects specs without one.

Mirrors the unit-test pattern in ``test_claude_inproc_dispatch``:
we stub the store + claude_inproc helpers so the dispatch routing
can be asserted without a live Postgres.
"""

from __future__ import annotations

import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from precis.workers.executors import coordinator
from precis.workers.executors._context import DispatchContext
from precis.workers.executors._yield import Done, WakeWhen, Yield
from precis.workers.job_types import JobTypeSpec, _reset_plugin_cache


@pytest.fixture(autouse=True)
def _reset_plugin_cache_fixture() -> Any:
    _reset_plugin_cache()
    yield
    _reset_plugin_cache()


@dataclass
class _FakeRow:
    def fetchone(self) -> tuple[int]:
        return (0,)

    def fetchall(self) -> list[tuple[int]]:
        return []


@dataclass
class _FakeConn:
    def execute(self, *_args: Any, **_kw: Any) -> _FakeRow:
        return _FakeRow()

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass


class _FakePool:
    @contextmanager
    def connection(self) -> Any:
        yield _FakeConn()


class _FakeStore:
    def __init__(self) -> None:
        self.pool = _FakePool()
        self.add_tag = MagicMock()
        self.chunks = self  # chunks carve: flat fake doubles as its own sub-store
        self.insert_chunks = MagicMock()
        self.list_chunks_for_ref = MagicMock(return_value=[])


def _spec_with_dispatch(dispatch_fn: Any) -> JobTypeSpec:
    return JobTypeSpec(
        name="plugin_coordinator_demo",
        params_schema={"type": "object", "properties": {}},
        compatible_executors=frozenset({"coordinator"}),
        requires=frozenset(),
        description="d",
        run=lambda **_: None,
        dispatch=dispatch_fn,
    )


# ── Dispatch routing ──────────────────────────────────────────────


class TestCoordinatorDispatch:
    def test_plugin_spec_dispatch_called_with_ctx(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, Any] = {}

        def _dispatch(ctx: DispatchContext, spec: JobTypeSpec) -> None:
            captured["ctx"] = ctx
            captured["spec"] = spec

        spec = _spec_with_dispatch(_dispatch)
        monkeypatch.setattr(
            coordinator,
            "get_job_type",
            lambda name: spec if name == "plugin_coordinator_demo" else None,
        )
        # This test asserts routing only; persistence of the return has
        # its own suite below (TestCoordinatorPersistsReturn). Stub it so
        # the no-op dispatch's ``None`` return doesn't trip the
        # contract-violation path against the bare fake store.
        monkeypatch.setattr(
            coordinator, "_persist_dispatch_result", lambda *a, **k: None
        )

        store = _FakeStore()
        ctx = coordinator._build_dispatch_context(
            store,
            ref_id=101,
            title="campaign#101",
            meta={"job_type": "plugin_coordinator_demo"},
        )
        coordinator._run_one(ctx)

        assert captured["spec"] is spec
        assert isinstance(captured["ctx"], DispatchContext)
        assert captured["ctx"].ref_id == 101

    def test_spec_without_dispatch_records_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The coordinator path has no built-in fallback — a spec
        without ``dispatch`` must be rejected with a clear reason."""
        spec = JobTypeSpec(
            name="no_dispatch_plugin",
            params_schema={"type": "object", "properties": {}},
            compatible_executors=frozenset({"coordinator"}),
            requires=frozenset(),
            description="d",
            run=lambda **_: None,
            # dispatch=None (default) — illegal for coordinator
        )
        monkeypatch.setattr(coordinator, "get_job_type", lambda name: spec)

        failures: list[str] = []
        monkeypatch.setattr(
            coordinator,
            "_record_failure",
            lambda store, ref_id, reason, *, gripe_rollback, grant: failures.append(
                reason
            ),
        )

        store = _FakeStore()
        ctx = coordinator._build_dispatch_context(
            store,
            ref_id=42,
            title="t",
            meta={"job_type": "no_dispatch_plugin"},
        )
        coordinator._run_one(ctx)

        assert len(failures) == 1
        assert "no spec.dispatch callable" in failures[0]

    def test_missing_job_type_records_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unknown job type produces one failure identifying the missing type."""
        monkeypatch.setattr(coordinator, "get_job_type", lambda name: None)

        failures: list[str] = []
        monkeypatch.setattr(
            coordinator,
            "_record_failure",
            lambda store, ref_id, reason, *, gripe_rollback, grant: failures.append(
                reason
            ),
        )

        store = _FakeStore()
        ctx = coordinator._build_dispatch_context(
            store,
            ref_id=43,
            title="t",
            meta={"job_type": "totally_unknown"},
        )
        coordinator._run_one(ctx)

        assert len(failures) == 1
        assert "unknown job_type" in failures[0]


class TestStatusForWakeKind:
    """The closed STATUS:waiting_* vocabulary aligns with the
    WakeKind enum so the wake_runner can index on exact match."""

    def test_every_wake_kind_has_a_status(self) -> None:
        # Sanity: every kind WakeWhen accepts maps to a status.
        # If a future WakeKind is added, the mapping must extend.
        for kind in ("children_done", "at_time", "tag_cleared", "tag_added"):
            assert kind in coordinator._STATUS_FOR_WAKE_KIND


# ── Yield types are usable ────────────────────────────────────────


class TestYieldTypes:
    def test_done_constructs(self) -> None:
        d = Done(summary="ok", success=True, summary_meta={"wall_seconds": 1.0})
        assert d.summary == "ok"
        assert d.summary_meta["wall_seconds"] == 1.0

    def test_yield_constructs(self) -> None:
        y = Yield(
            state={"phase": "screen", "batch_n": 3},
            wake_when=WakeWhen(
                kind="children_done",
                payload={"child_job_ids": [101, 102, 103]},
            ),
        )
        assert y.state["phase"] == "screen"
        assert y.wake_when.kind == "children_done"
        assert y.wake_when.payload["child_job_ids"] == [101, 102, 103]


class _RowsConn:
    """Minimal fake ``Connection`` returning a fixed set of rows —
    enough to unit-test ``_children_wake_deadline_s``'s pure MAX+margin /
    fallback logic without a live database."""

    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def execute(self, *_args: Any, **_kw: Any) -> _RowsConn:
        return self

    def fetchall(self) -> list[tuple]:
        return self._rows


def _rows_conn(rows: list[tuple]) -> Any:
    """`_RowsConn` typed as a real Connection for mypy — the fake only
    needs execute/fetchall, and `_children_wake_deadline_s` is unit-pure."""
    from psycopg import Connection

    return cast(Connection, _RowsConn(rows))


class TestChildrenWakeDeadline:
    """§H piece 5: MAX (not sum) of the children's wall_seconds + margin,
    FLOORED at PRECIS_WAKE_DEADLINE_HOURS (default 6h) — review Finding 5:
    a resource-serialized fan-out (executor concurrency limit / slot
    scarcity) can legitimately take far longer than any single child's own
    wall_seconds, so a tight MAX alone must never trip the deadline early.
    The floor also covers the "no child declares a budget at all" case."""

    @pytest.fixture(autouse=True)
    def _runs_from_rows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Each one-column row of the fake connection stands for a child run."""

        def runs(conn: Any, _where: Any) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    params={} if raw is None else {"resources": {"wall_seconds": raw}}
                )
                for (raw,) in conn.execute().fetchall()
            ]

        monkeypatch.setattr(coordinator.jobapi, "runs", runs)

        monkeypatch.setattr(
            coordinator.jobapi, "run_meta", lambda row: {"params": row.params}
        )

    def test_large_known_wall_seconds_beats_the_floor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When MAX(wall)+margin exceeds the default 6h floor, the
        computed value wins — a genuinely long-running child's own budget
        is respected, never clamped down."""
        monkeypatch.delenv("PRECIS_WAKE_DEADLINE_HOURS", raising=False)
        conn = _rows_conn([("18000",), ("72000",), (None,)])
        deadline_s = coordinator._children_wake_deadline_s(conn, [1, 2, 3])
        assert deadline_s == 72000 + coordinator._WAKE_DEADLINE_MARGIN_S

    def test_small_known_wall_seconds_floors_at_default_hours(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A KNOWN but small per-child wall_seconds budget still floors at
        PRECIS_WAKE_DEADLINE_HOURS — the master's "resource-serialized
        fan-out isn't tripped early" fix. Pre-fix, this would have
        returned 900 + margin (~1h15m), well under the 6h floor."""
        monkeypatch.delenv("PRECIS_WAKE_DEADLINE_HOURS", raising=False)
        conn = _rows_conn([("900",)])
        deadline_s = coordinator._children_wake_deadline_s(conn, [1])
        assert deadline_s == 6.0 * 3600
        assert deadline_s > 900 + coordinator._WAKE_DEADLINE_MARGIN_S

    def test_no_known_budget_falls_back_to_default_hours(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("PRECIS_WAKE_DEADLINE_HOURS", raising=False)
        conn = _rows_conn([(None,), (None,)])
        assert coordinator._children_wake_deadline_s(conn, [1, 2]) == 6.0 * 3600

    def test_empty_child_list_falls_back_to_default_hours(self) -> None:
        conn = _rows_conn([])
        assert coordinator._children_wake_deadline_s(conn, []) == 6.0 * 3600

    def test_default_hours_env_overridable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PRECIS_WAKE_DEADLINE_HOURS", "2")
        conn = _rows_conn([])
        assert coordinator._children_wake_deadline_s(conn, []) == 2.0 * 3600

    def test_floor_itself_is_env_overridable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The floor a small known budget lands on is the SAME env-
        overridable default — not a hardcoded 6h. A 0s known child budget
        computes to exactly the margin (3600s); a floor set well above
        that (2h) must win."""
        monkeypatch.setenv("PRECIS_WAKE_DEADLINE_HOURS", "2")
        conn = _rows_conn([("0",)])
        deadline_s = coordinator._children_wake_deadline_s(conn, [1])
        assert deadline_s == 2.0 * 3600

    def test_malformed_wall_seconds_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A malformed wall_seconds value is ignored (not treated as
        known); the one valid small value present still floors at the
        default hours rather than surfacing 900 + margin directly."""
        monkeypatch.delenv("PRECIS_WAKE_DEADLINE_HOURS", raising=False)
        conn = _rows_conn([("not-a-number",), ("900",)])
        deadline_s = coordinator._children_wake_deadline_s(conn, [1, 2])
        assert deadline_s == 6.0 * 3600


class TestWaitingStatusVocab:
    """The ``STATUS:waiting_*`` values a Yield parks at must be in the
    closed STATUS vocabulary — ``_common.set_status`` validates via
    ``Tag.parse_strict``, so a missing value fails the first *real*
    (unstubbed) Yield at persist time. Regression for the gap where
    all four were absent from ``_CLOSED_VOCAB``."""

    def test_all_waiting_statuses_parse_strict(self) -> None:
        from precis.store.types import Tag
        from precis.workers.executors import _common

        for value in (
            _common.WAITING_CHILDREN,
            _common.WAITING_TIME,
            _common.WAITING_ASK_USER,
            _common.WAITING_MANUAL_KICK,
        ):
            tag = Tag.parse_strict(f"STATUS:{value}")
            assert tag.value == value


class TestLeaseKeepalive:
    def test_keepalive_renews_the_lease_repeatedly_while_the_slice_runs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(coordinator, "_LEASE_KEEPALIVE_INTERVAL_S", 0.02)
        renewals: list[dict[str, Any]] = []

        def _fake_renew(keepalive: Any) -> bool:
            renewals.append({"ref_id": keepalive._ref_id})
            return True

        monkeypatch.setattr(coordinator._LeaseKeepalive, "_renew_once", _fake_renew)

        store = _FakeStore()
        with coordinator._LeaseKeepalive(store, 55, {"lease_boot_id": "b"}):
            # Wait for the ticks rather than sleeping a fixed span: at a
            # 0.02s interval a loaded/oversubscribed runner can schedule the
            # keepalive thread just once inside a 0.09s window (a macOS CI
            # flake). Generous deadline, exits as soon as the point is proven.
            deadline = time.monotonic() + 10.0
            while len(renewals) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)

        # Renewed more than once (the whole point — a single claim-time
        # stamp wouldn't need a keepalive at all), always for the right
        # job, always sized to the full lease window (not the interval).
        assert len(renewals) >= 2
        assert all(r["ref_id"] == 55 for r in renewals)

    def test_keepalive_thread_is_not_left_running_after_the_slice_ends(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(coordinator, "_LEASE_KEEPALIVE_INTERVAL_S", 0.02)
        monkeypatch.setattr(
            coordinator._LeaseKeepalive, "_renew_once", lambda *_a, **_k: True
        )

        store = _FakeStore()
        ka = coordinator._LeaseKeepalive(store, 1, {})
        with ka:
            time.sleep(0.05)

        # __exit__ joins and clears the thread — nothing left running.
        assert ka._thread is None

    def test_keepalive_stops_renewing_once_identity_is_lost(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A renewal returning False means another worker
        generation already reclaimed the job — the keepalive must stop
        calling it (and must NOT touch the still-running slice itself)."""
        monkeypatch.setattr(coordinator, "_LEASE_KEEPALIVE_INTERVAL_S", 0.02)
        calls: list[int] = []

        def _fake_renew(*_a: Any, **_k: Any) -> bool:
            calls.append(1)
            return False

        monkeypatch.setattr(coordinator._LeaseKeepalive, "_renew_once", _fake_renew)

        store = _FakeStore()
        with coordinator._LeaseKeepalive(store, 9, {}) as ka:
            # Losing identity makes _run return, so "stopped renewing" has
            # a deterministic observable: the thread dies. Join it (with a
            # generous timeout — a fixed sleep here flaked on loaded macOS
            # CI runners that never scheduled even the first tick) and the
            # call count is final.
            assert ka._thread is not None
            ka._thread.join(timeout=10.0)
            assert not ka._thread.is_alive()

        assert len(calls) == 1

    def test_run_coordinator_pass_wraps_each_slice_in_a_keepalive(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The wiring itself: run_coordinator_pass's sequential loop must
        actually engage `_LeaseKeepalive` around `_run_one` — not merely
        have the class exist unused."""
        entered: list[int] = []
        exited: list[int] = []

        class _SpyKeepalive:
            def __init__(self, _store: Any, ref_id: int, _meta: dict[str, Any]) -> None:
                self._ref_id = ref_id

            def __enter__(self) -> _SpyKeepalive:
                entered.append(self._ref_id)
                return self

            def __exit__(self, *_exc_info: Any) -> None:
                exited.append(self._ref_id)

        monkeypatch.setattr(coordinator, "_LeaseKeepalive", _SpyKeepalive)
        monkeypatch.setattr(
            coordinator,
            "_claim_jobs",
            lambda conn, *, limit: [(1, "t", {"job_type": "x"})],
        )
        monkeypatch.setattr(coordinator.run_state, "begin", lambda *_: "run")
        monkeypatch.setattr(coordinator, "_run_one", lambda *_a, **_k: None)

        store = _FakeStore()
        out = coordinator.run_coordinator_pass(store, limit=1)

        assert entered == [1]
        assert exited == [1]
        assert out == {"claimed": 1, "ok": 1, "failed": 0}


# ── Pass wall budget (gr549215) ─────────────────────────────────
#
# One pass may not hold the rotation for as long as its longest slice
# runs — a >70 min survey_extract starved every other ref-pass on
# maple's catch-all. The pass stamps its deadline on each claimed
# job's ctx.pass_deadline and stops claiming once the budget is spent.


class TestPassBudget:
    def _rows(self, n: int) -> list[tuple[int, str, dict[str, Any]]]:
        return [(i, f"job{i}", {"job_type": "x"}) for i in range(1, n + 1)]

    def _stub_pass(self, monkeypatch: pytest.MonkeyPatch, rows: list) -> dict:
        monkeypatch.setattr(coordinator.run_state, "begin", lambda *_: "run")
        monkeypatch.setattr(
            coordinator, "_LeaseKeepalive", lambda *_a, **_k: nullcontext()
        )
        calls: dict[str, list] = {"ran": [], "claimed": []}

        def _claim_one(conn: Any, *, limit: int) -> list:
            assert limit == 1
            if not rows:
                return []
            row = rows.pop(0)
            calls["claimed"].append(row[0])
            return [row]

        def _fake_run_one(ctx: Any) -> None:
            calls["ran"].append(ctx)

        monkeypatch.setattr(coordinator, "_claim_jobs", _claim_one)
        monkeypatch.setattr(coordinator, "_run_one", _fake_run_one)
        return calls

    def test_budget_env_default_and_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("PRECIS_COORDINATOR_PASS_BUDGET_S", raising=False)
        assert coordinator._pass_budget_s() == 120.0
        monkeypatch.setenv("PRECIS_COORDINATOR_PASS_BUDGET_S", "45")
        assert coordinator._pass_budget_s() == 45.0
        monkeypatch.setenv("PRECIS_COORDINATOR_PASS_BUDGET_S", "bogus")
        assert coordinator._pass_budget_s() == 120.0

    def test_over_budget_pass_does_not_claim_unstarted_jobs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Job 1 spends the budget; jobs 2-4 never leave the queue."""
        monkeypatch.setenv("PRECIS_COORDINATOR_PASS_BUDGET_S", "10")
        calls = self._stub_pass(monkeypatch, self._rows(4))
        # Clock reads: the pass's deadline stamp, then the per-job
        # budget check — under at t=5 (job 1 runs), over at t=20.
        ticks = iter([0.0, 5.0, 20.0])
        monkeypatch.setattr(time, "monotonic", lambda: next(ticks, 20.0))

        out = coordinator.run_coordinator_pass(_FakeStore())

        assert [c.ref_id for c in calls["ran"]] == [1]
        assert calls["ran"][0].pass_deadline == 10.0
        assert calls["claimed"] == [1]
        assert out == {"claimed": 1, "ok": 1, "failed": 0}

    def test_zero_budget_disables_the_deadline(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PRECIS_COORDINATOR_PASS_BUDGET_S", "0")
        calls = self._stub_pass(monkeypatch, self._rows(3))

        out = coordinator.run_coordinator_pass(_FakeStore())

        assert [c.ref_id for c in calls["ran"]] == [1, 2, 3]
        assert all(c.pass_deadline is None for c in calls["ran"])
        assert calls["claimed"] == [1, 2, 3]
        assert out == {"claimed": 3, "ok": 3, "failed": 0}

    def test_pass_stops_at_the_exact_deadline(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PRECIS_COORDINATOR_PASS_BUDGET_S", "5")
        calls = self._stub_pass(monkeypatch, self._rows(4))
        ticks = iter([0.0, 5.0])
        monkeypatch.setattr(time, "monotonic", lambda: next(ticks, 5.0))

        out = coordinator.run_coordinator_pass(_FakeStore())

        assert calls == {"ran": [], "claimed": []}
        assert out == {"claimed": 0, "ok": 0, "failed": 0}

    def test_limit_caps_the_number_of_slices(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PRECIS_COORDINATOR_PASS_BUDGET_S", "0")
        calls = self._stub_pass(monkeypatch, self._rows(4))

        out = coordinator.run_coordinator_pass(_FakeStore(), limit=2)

        assert calls["claimed"] == [1, 2]
        assert out == {"claimed": 2, "ok": 2, "failed": 0}

    @pytest.mark.parametrize("limit", [0, -1])
    def test_invalid_limit_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch, limit: int
    ) -> None:
        calls = self._stub_pass(monkeypatch, self._rows(4))

        with pytest.raises(ValueError, match="limit must be positive"):
            coordinator.run_coordinator_pass(_FakeStore(), limit=limit)

        assert calls == {"ran": [], "claimed": []}
