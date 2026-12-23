"""Application claims and in-process dispatch on runs with legacy writes refused."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis import jobapi, jobrun, liveness
from precis.content import bind
from precis.jobrun import Holder
from precis.store import Store
from precis.store._resource_slots_ops import reserve_resource_slots
from precis.testing import jobrun as fixtures
from precis.testing.content import (
    attention_reads,
    register_type,
    registry_rows,
    seed_expired_tagging,
)
from precis.utils import job_footprint
from precis.utils.job_bubble import ORPHAN_RETRY_CAP
from precis.workers import claim_pause, job_types, pass_runs
from precis.workers._mint import mint_background_job
from precis.workers.executors import _common as common
from precis.workers.executors import job_inproc
from precis.workers.executors._context import DispatchContext
from precis.workers.job_types import JobTypeSpec

job_run_enabled = fixtures.job_run_enabled
job_store_connection = fixtures.job_store_connection
HOLDER = Holder("host-a", "worker-test", "test-boot")
PAST = datetime(2000, 1, 1, tzinfo=UTC)


@pytest.fixture
def worker_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        liveness, "worker_identity", lambda: (HOLDER.boot, HOLDER.process, HOLDER.host)
    )
    monkeypatch.setattr(common, "reserve_host", lambda: HOLDER.host)
    monkeypatch.setitem(common._bg_share_ticks, "job_inproc", 0)
    monkeypatch.setenv("PRECIS_NODE", HOLDER.host)
    monkeypatch.delenv("PRECIS_JOB_INPROC_RELEASE_ONLY", raising=False)
    monkeypatch.delenv("PRECIS_SUSPENDED_JOB_TYPES", raising=False)
    monkeypatch.setenv("PRECIS_CLAIM_CLASS_RANK", "1")
    monkeypatch.setattr(
        job_inproc, "process_unclaimable_job_types", lambda: frozenset()
    )
    monkeypatch.setattr(
        job_footprint, "take", lambda _: {"ru_maxrss_mb": None, "cpu_s": None}
    )


def _forbid(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("legacy job path reached")


@pytest.fixture
def no_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    for module, name in (
        (common._footprint_admission, "predicted_rss_mb"),
        (claim_pause.pause, "pause_tags"),
    ):
        monkeypatch.setattr(module, name, _forbid)


def _mint(store: Store, conn: psycopg.Connection[Any], **values: Any) -> jobrun.Run:
    run = mint_background_job(
        store,
        conn=conn,
        job_type=values.pop("job_type", "swap-two"),
        executor=values.pop("executor", "job_inproc"),
        title=values.pop("title", "test job"),
        **values,
    )
    assert isinstance(run, jobrun.Run)
    return run


def _get(conn: psycopg.Connection[Any], number: int) -> jobrun.Run:
    run = jobrun.get(conn, number)
    assert run is not None
    return run


def _claim(
    conn: psycopg.Connection[Any], **values: Any
) -> list[tuple[int, str, dict[str, Any]]]:
    return common.claim_executor_jobs(
        conn,
        executor="job_inproc",
        limit=values.pop("limit", 10),
        node=HOLDER.host,
        **values,
    )


@pytest.mark.db
@pytest.mark.usefixtures("job_run_enabled", "worker_setup", "no_legacy")
class TestRunClaim:
    def test_application_policy_and_aggregate_inputs(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        conn = job_store_connection
        sample = _mint(store, conn)
        assert jobrun.take(conn, sample.id, HOLDER, timedelta(minutes=5))
        assert jobrun.finish(
            conn, sample.id, HOLDER, "succeeded", footprint={"ru_maxrss_mb": 42}
        )
        run = _mint(
            store,
            conn,
            params={"model": "test-model"},
            meta_extra={"requires": {"gpu": 1}},
        )
        conn.commit()
        store.record_heartbeat(HOLDER.host)
        store.sync_host_resource_slots(HOLDER.host, {"gpu": 1})
        store.set_setting("claim.share.swap-two", "3")
        store.set_setting("claim.executor_cap.job_inproc", "2")
        store.set_setting("claim.reserve.job_inproc", '{"swap-two": 1}')
        store.set_setting("claim.max_running.swap-two", "1")
        store.set_setting(f"claim.last_model.{HOLDER.host}", "test-model")
        store.set_setting(
            f"claim.last_model_at.{HOLDER.host}", str(datetime.now(UTC).timestamp())
        )
        monkeypatch.setenv("PRECIS_JOB_INPROC_LEASE_S", "123")
        claimed = Mock(wraps=pass_runs.claim_for_pass)
        monkeypatch.setattr(pass_runs, "claim_for_pass", claimed)
        assert [r[0] for r in _claim(conn)] == [run.id]
        args = claimed.call_args.kwargs
        assert args["holder"] == HOLDER
        assert args["lease"] == timedelta(seconds=123)
        assert args["actor"] == jobapi.WORKER_ACTOR and args["code"]
        assert args["limits"].executor == 2
        assert args["limits"].reserve == {"swap-two": 1}
        assert args["limits"].per_type["swap-two"] == 1
        policy = args["policy"]
        assert policy.class_rank and policy.lane_weights == {"swap-two": 3}
        assert policy.eligible_lanes == frozenset({"swap-two"})
        assert policy.host_count["gpu"] == 1
        assert policy.warm_model == {HOLDER.host: "test-model"}
        assert policy.default_host == HOLDER.host
        assert policy.requires(run) == {"gpu": 1}
        assert policy.model(run) == "test-model"
        assert policy.factory_types == frozenset(common.FACTORY_PIPELINE_JOB_TYPES)
        assert policy.release_types == frozenset(common.RELEASE_LEG_JOB_TYPES)
        assert policy.age_step_s == common.claim_age_step_s()
        assert policy.class_age_s == common.claim_class_age_s()
        assert policy.background_every == common._BG_SHARE_EVERY
        assert policy.charge_s == common._BATCH_CLAIM_CHARGE_S
        assert args["usage"]["swap-two"] > 0
        assert args["ticks"] == 0
        assert args["predicted_rss"]("swap-two", None, None, 1) == 42
        assert args["predicted_rss"]("swap-two", None, None, 2) is None

    @pytest.mark.parametrize("executor", ["job_inproc"])
    @pytest.mark.parametrize("raises", [False, True])
    def test_pass_finishes_and_refunds(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        monkeypatch: pytest.MonkeyPatch,
        executor: str,
        raises: bool,
    ) -> None:
        conn = job_store_connection
        from precis import agentlog, principal

        monkeypatch.delenv(agentlog.SOURCE_ENV_VAR, raising=False)
        seen: list[int] = []
        failed: list[int] = []
        synthetic = "gh" + "p_" + ("aB3dE5fG7hJ9kL1mN3pQ" + "5rS7tU9vW1xY3zA5")

        def dispatch(ctx: DispatchContext, spec: JobTypeSpec) -> None:
            assert agentlog.current_source_from_env() == spec.name
            assert principal.current() == f"worker:{spec.name}"
            seen.append(ctx.ref_id)
            assert ctx.meta["job_type"] == spec.name
            with store.pool.connection() as active:
                assert _get(active, ctx.ref_id).reserved == {
                    "host": HOLDER.host,
                    "slots": {"gpu": 1},
                }
            assert ctx.renew_lease is not None and ctx.renew_lease()
            assert job_inproc.renew_own_lease(store, ctx.ref_id, ctx.meta)
            ctx.append_chunk("job_event", "dispatcher ran")
            if raises:
                raise RuntimeError("stub failure " + synthetic)
            ctx.append_chunk("job_summary", "finished stub")

        spec = JobTypeSpec(
            name="swap-two",
            params_schema={"type": "object"},
            compatible_executors=frozenset({executor}),
            requires=frozenset(),
            description="Test dispatcher",
            dispatch=dispatch,
            on_failed=lambda ctx: failed.append(ctx.ref_id),
        )
        monkeypatch.setitem(job_types._REGISTRY, spec.name, spec)
        monkeypatch.setattr(common, "installed_job_types", lambda: [spec.name])
        store.record_heartbeat(HOLDER.host)
        store.sync_host_resource_slots(HOLDER.host, {"gpu": 1})
        run = _mint(store, conn, executor=executor, meta_extra={"requires": {"gpu": 1}})
        conn.commit()
        execute = job_inproc.run_job_inproc_pass
        result = execute(store, limit=1)
        assert result == {"claimed": 1, "ok": int(not raises), "failed": int(raises)}
        assert seen == [run.id]
        assert agentlog.current_source_from_env() is None
        assert failed == ([run.id] if raises else [])
        finished = _get(conn, run.id)
        assert finished.state == ("failed" if raises else "succeeded")
        assert finished.claimed_by == HOLDER and finished.reserved is None
        assert finished.started_at is not None and finished.finished_at is not None
        assert ("stub failure" in (finished.error or "")) is raises
        if raises:
            assert finished.error is not None
            assert synthetic not in finished.error
            assert "<redacted:github token>" in finished.error
        assert store.resource_slots_for_host(HOLDER.host)[0].free == 1
        events = jobrun.history(conn, [run.id], names=("job.event",))
        assert any(e.payload == {"text": "dispatcher ran"} for e in events)
        assert store.count_refs(kind="job") == 0

    @pytest.mark.parametrize("mode", ["none", "record", "record_and_parent"])
    @pytest.mark.parametrize("where", ["record", "parent"])
    @pytest.mark.parametrize(
        "tag,expiry,paused",
        [
            ("halt", None, True),
            ("halt:test", None, True),
            ("ask-user", None, True),
            ("waiting-for:test", None, True),
            ("child-failed:test", None, True),
            ("hold:no-dispatch", None, True),
            ("claimed-by:test", "live", True),
            ("claimed-by:test", "expired", False),
            ("claimed-by:test", None, False),
            ("halted", None, False),
        ],
    )
    def test_core_pause_modes(
        self,
        job_store_connection: psycopg.Connection[Any],
        mode: str,
        where: str,
        tag: str,
        expiry: str | None,
        paused: bool,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        conn = job_store_connection
        content = bind(conn, actor=jobapi.WORKER_ACTOR)
        parent = content.put("memory", title="parent")
        number, _ = jobrun.put(
            conn, "swap-two", "job_inproc", "worker", parent=parent.id, thing=True
        )
        run = _get(conn, number)
        assert run.record is not None
        subject = run.record if where == "record" else parent.id
        content.tag(subject, add=[tag])
        if expiry:
            seed_expired_tagging(
                conn,
                record=subject,
                tag=tag,
                at=datetime.now(UTC) + timedelta(hours=1 if expiry == "live" else -1),
            )
        reads = Mock()

        # A wrapper records calls while retaining Content's real reads.
        def get(self: Content, *args: Any, **kwargs: Any) -> Any:
            reads(self, *args, **kwargs)
            return original(self, *args, **kwargs)

        original = Content.get
        monkeypatch.setattr(Content, "get", get)
        before = {id: attention_reads(conn, id) for id in (run.record, parent.id)}
        rows = _claim(
            conn,
            exclude_paused=mode == "record",
            parent_not_paused=mode == "record_and_parent",
        )
        gated = paused and (
            mode == "record_and_parent" or (mode == "record" and where == "record")
        )
        assert [r[0] for r in rows] == ([] if gated else [run.id])
        # A filtered pass takes one snapshot. Only a selected row gets
        # the second read, under its run lock, before the claim can spend.
        expected_reads = 0 if mode == "none" else 1 + int(not gated)
        assert reads.call_count == expected_reads
        for read in reads.call_args_list:
            assert read.args[1] == sorted([run.record, parent.id])
            assert read.kwargs == {"follow": False, "mark": None}
        assert {id: attention_reads(conn, id) for id in before} == before

    def test_pause_batch_is_shared_and_refreshed_on_the_next_pass(
        self,
        job_store_connection: psycopg.Connection[Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        conn = job_store_connection
        content = bind(conn, actor="worker")
        parent = content.put("memory", title="parent", tags=["halt:test"])
        numbers = [
            jobrun.put(
                conn, "swap-two", "job_inproc", "worker", parent=parent.id, thing=True
            )[0]
            for _ in range(2)
        ]
        records = {_get(conn, number).record for number in numbers}
        reads = Mock()
        original = Content.get

        def get(self: Content, *args: Any, **kwargs: Any) -> Any:
            reads(*args, **kwargs)
            return original(self, *args, **kwargs)

        monkeypatch.setattr(Content, "get", get)
        assert _claim(conn, parent_not_paused=True) == []
        reads.assert_called_once_with(
            sorted(records | {parent.id}), follow=False, mark=None
        )
        # Tag mutations use Content's own raw read, leaving the get counter
        # scoped to the claim snapshot throughout both passes.
        content.tag(parent.id, remove=["halt:test"])
        assert {r[0] for r in _claim(conn, parent_not_paused=True)} == set(numbers)
        # The second pass repeats the shared snapshot, then rechecks each
        # selected row with its parent. No predicate does a duplicate read.
        assert reads.call_count == 4
        calls = reads.call_args_list
        assert calls[1] == calls[0]
        assert {frozenset(c.args[0]) for c in calls[2:]} == {
            frozenset((record, parent.id)) for record in records
        }
        assert all(c.kwargs == {"follow": False, "mark": None} for c in calls)

    @pytest.mark.parametrize(
        "retired,terminal,missing",
        [(True, False, False), (False, True, False), (False, False, True)],
    )
    def test_inactive_parents_gate_nothing(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        retired: bool,
        terminal: bool,
        missing: bool,
    ) -> None:
        conn = job_store_connection
        content = bind(conn, actor="worker")
        parent = content.put("memory", title="parent")
        content.tag(
            parent.id, add=["halt:test"] + (["STATUS:done"] if terminal else [])
        )
        if retired:
            content.retire(parent.id)
        run = _mint(store, conn, parent_id=parent.id)
        if missing:
            # The FK prevents minting this state; exercise the pause reader's
            # missing-record contract with a run snapshot carrying an absent id.
            assert (
                claim_pause.paused_parents(conn, [replace(run, parent=9_000_000_000)])
                == set()
            )
            return
        assert [r[0] for r in _claim(conn, parent_not_paused=True)] == [run.id]

    def test_served_wait_exempts_only_its_run_and_only_that_tag(
        self, store: Store, job_store_connection: psycopg.Connection[Any]
    ) -> None:
        conn = job_store_connection
        content = bind(conn, actor="worker")
        parent = content.put("memory", title="parent")
        content.tag(parent.id, add=["waiting-for:test"])
        serving = _mint(
            store,
            conn,
            parent_id=parent.id,
            meta_extra={"serves_parent_wait": "waiting-for:test"},
        )
        sibling = _mint(store, conn, parent_id=parent.id)
        assert [r[0] for r in _claim(conn, parent_not_paused=True)] == [serving.id]
        content.tag(parent.id, add=["halt:test"])
        other = _mint(
            store,
            conn,
            parent_id=parent.id,
            meta_extra={"serves_parent_wait": "waiting-for:test"},
        )
        assert _claim(conn, parent_not_paused=True) == []
        assert all(_get(conn, id).state == "queued" for id in (sibling.id, other.id))

    def test_retired_record_has_no_pause(
        self, job_store_connection: psycopg.Connection[Any]
    ) -> None:
        conn = job_store_connection
        number, _ = jobrun.put(conn, "swap-two", "job_inproc", "worker", thing=True)
        run = _get(conn, number)
        assert run.record is not None
        content = bind(conn, actor="worker")
        content.tag(run.record, add=["halt"])
        content.retire(run.record)
        assert [r[0] for r in _claim(conn, exclude_paused=True)] == [number]

    def test_poisoned_reclaim_bubbles_and_refunds(
        self, store: Store, job_store_connection: psycopg.Connection[Any]
    ) -> None:
        conn = job_store_connection
        content = bind(conn, actor="worker")
        parent = content.put(
            "memory",
            title="parent",
            data={
                "orphan_retry_count": ORPHAN_RETRY_CAP - 1,
                "orphan_retry_window_start": datetime.now(UTC).isoformat(),
            },
        )
        store.record_heartbeat(HOLDER.host)
        store.sync_host_resource_slots(HOLDER.host, {"gpu": 1})
        run = _mint(
            store, conn, parent_id=parent.id, meta_extra={"requires": {"gpu": 1}}
        )
        assert reserve_resource_slots(conn, HOLDER.host, {"gpu": 1})
        assert jobrun.take(
            conn,
            run.id,
            HOLDER,
            timedelta(minutes=5),
            reserved={"host": HOLDER.host, "slots": {"gpu": 1}},
        )
        fixtures.seed_run_fields(
            conn, run.id, reclaims=common.MAX_ATTEMPTS - 1, lease_until=PAST
        )
        assert _claim(conn, reclaim_stale_running=True) == []
        ended = _get(conn, run.id)
        assert ended.state == "failed" and "crash-loop guard" in (ended.error or "")
        parent_now = content.get(parent.id)[0]
        assert isinstance(parent_now.data, dict)
        assert parent_now.data["orphan_retry_count"] == ORPHAN_RETRY_CAP
        assert "child-failed" in parent_now.tags
        assert "halt:orphan-retry-cap" in parent_now.tags
        assert ended.reserved is None
        conn.commit()
        assert store.resource_slots_for_host(HOLDER.host)[0].free == 1
        assert any(
            e.payload == {"text": ended.error}
            for e in jobrun.history(conn, [run.id], names=("job.event",))
        )

    def test_suspended_excluded_and_included_types(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        conn = job_store_connection
        jobs = {
            name: _mint(store, conn, job_type=name)
            for name in ("suspended", "excluded", "outside", "inside")
        }
        monkeypatch.setenv("PRECIS_SUSPENDED_JOB_TYPES", "suspended")
        rows = _claim(
            conn,
            exclude_job_types=frozenset({"excluded"}),
            include_job_types=("suspended", "excluded", "inside"),
        )
        assert [r[0] for r in rows] == [jobs["inside"].id]
        assert all(
            _get(conn, jobs[name].id).state == "queued"
            for name in ("suspended", "excluded", "outside")
        )

    @pytest.mark.parametrize("scope", ["executor", "type"])
    def test_caps_stop_claims(
        self, store: Store, job_store_connection: psycopg.Connection[Any], scope: str
    ) -> None:
        conn = job_store_connection
        key = (
            "claim.executor_cap.job_inproc"
            if scope == "executor"
            else "claim.max_running.swap-two"
        )
        store.set_setting(key, "1")
        runs = [_mint(store, conn), _mint(store, conn)]
        assert len(_claim(conn)) == 1
        assert _claim(conn) == []
        assert sorted(_get(conn, r.id).state for r in runs) == ["queued", "running"]

    def test_active_host_reserve_stops_even_reclaims(
        self, store: Store, job_store_connection: psycopg.Connection[Any]
    ) -> None:
        conn = job_store_connection
        from precis.workers.service_config import set_reserve

        run = _mint(store, conn, prio=1)
        set_reserve(store, HOLDER.host, hours=1)
        assert _claim(conn, respect_reserve=True, reclaim_stale_running=True) == []
        assert _get(conn, run.id).state == "queued"

    def test_background_ticks_written_back(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        conn = job_store_connection
        monkeypatch.setitem(
            common._bg_share_ticks, "job_inproc", common._BG_SHARE_EVERY - 1
        )
        agent = _mint(store, conn, origin="agent")
        background = _mint(store, conn)
        assert [r[0] for r in _claim(conn, limit=1)] == [background.id]
        assert common._bg_share_ticks["job_inproc"] == common._BG_SHARE_EVERY
        assert [r[0] for r in _claim(conn, limit=1)] == [agent.id]
        assert common._bg_share_ticks["job_inproc"] == common._BG_SHARE_EVERY + 1

    def test_meta_and_own_reads(
        self, store: Store, job_store_connection: psycopg.Connection[Any]
    ) -> None:
        conn = job_store_connection
        # Another test of the session may have committed the toy kind.
        if "todo" not in registry_rows(conn):
            register_type(conn, type="todo", code="td")
        parent = bind(conn, actor="worker").put("todo", title="parent")
        run = _mint(
            store,
            conn,
            parent_id=parent.id,
            idem_key="two:meta",
            params={"value": 7},
            meta_extra={
                "requires": {"gpu": 1},
                "custom": "kept",
                "task_log": {"input": "transcript stays private"},
            },
        )
        assert run.data["task_log"] == {"input": "transcript stays private"}
        assert jobapi.run_meta(run) == {
            "job_type": "swap-two",
            "executor": "job_inproc",
            "params": {"value": 7},
            "idem_key": "two:meta",
            "origin": "background",
            "requires": {"gpu": 1},
            "title": "test job",
            "custom": "kept",
        }
        conn.commit()
        assert _get(conn, run.id).params == {"value": 7}
        assert _get(conn, run.id).parent == parent.id

    @pytest.mark.parametrize("executor", ["job_inproc"])
    def test_lost_renewal_skips_success(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        monkeypatch: pytest.MonkeyPatch,
        executor: str,
    ) -> None:
        conn = job_store_connection
        run = _mint(store, conn, executor=executor)
        assert jobrun.take(conn, run.id, HOLDER, timedelta(minutes=5))
        conn.commit()
        meta = jobapi.run_meta(run)
        # This process has become a different holder; the row remains the first's.
        monkeypatch.setattr(
            liveness,
            "worker_identity",
            lambda: ("next-boot", HOLDER.process, HOLDER.host),
        )

        def dispatch(ctx: DispatchContext, spec: JobTypeSpec) -> None:
            if executor == "job_inproc":
                assert job_inproc.renew_own_lease(store, run.id, ctx.meta) is False
            else:
                assert ctx.renew_lease is not None and ctx.renew_lease() is False

        spec = JobTypeSpec(
            name="swap-two",
            params_schema={"type": "object"},
            compatible_executors=frozenset({executor}),
            requires=frozenset(),
            description="Test lease loss",
            dispatch=dispatch,
        )
        monkeypatch.setitem(job_types._REGISTRY, spec.name, spec)
        monkeypatch.setattr(job_inproc, "_finalize_plugin_dispatch", _forbid)
        ctx = job_inproc._build_dispatch_context(
            store, run.id, "test", meta, lease_seconds=job_inproc._lease_seconds()
        )
        assert job_inproc._dispatch_one(ctx) == ("failed", None)
        assert meta["_lease_lost"] is True
        assert _get(conn, run.id).state == "running"
