"""Factory-stop stand-down and dry-run mode for ``gripe_dispatch``."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.registry import link_type_put

from precis import jobapi
from precis import settings as psettings
from precis.store import Store
from precis.testing import jobrun as job_fixtures
from precis.testing.content import (
    ACTOR,
    data_counts,
    register_type,
    registry_rows,
    seed_age,
    seed_tag_set_at,
    temporary_registry,
)
from precis.testing.jobrun import job_store_connection as job_store_connection
from precis.todocore import read, status, write
from precis.todorows import diff as todorows_diff
from precis.workers import factory_stop
from precis.workers import gripe_dispatch as gd
from tests.workers.test_gripe_dispatch import (  # noqa: F401
    _fresh_trust_cache,
    _gripe,
    _light,
    _payload_rows,
    _roots_for,
)
from tests.workers.test_gripe_dispatch import two_lanes as two_lanes

pytestmark = pytest.mark.db

#: Production's exact factory-stop row shape (``factory_stop.py``, ``test_factory_stop.py``).
STOP_SINCE = datetime(2026, 12, 4, 12, 59, 44, tzinfo=UTC)
STOP_ACTOR = "claude-coordinator: Reto asked to stop the factory for the cutover"
OLD_TABLES = ("refs", "ref_tags", "tags", "chunks", "links")
SETTLED = timedelta(hours=1)
SHA = "b" * 40
REPO_ROOT = Path(__file__).resolve().parents[2]


def _seed_prod_stop_row(conn: psycopg.Connection[Any]) -> None:
    conn.execute(
        "INSERT INTO service_config (host, service, prio, updated_at, actor) "
        "VALUES ('*', 'plan_dispatch', 0, %s, %s) "
        "ON CONFLICT (host, service) DO UPDATE "
        "SET prio = EXCLUDED.prio, updated_at = EXCLUDED.updated_at, "
        "actor = EXCLUDED.actor",
        (STOP_SINCE, STOP_ACTOR),
    )


def _old_write_counts(store: Store) -> dict[str, int]:
    """Row counts of every table the pass can write on the old layout."""
    with store.pool.connection() as conn:
        old = todorows_diff.old_table_counts(conn)
        assert old is not None
        counts: dict[str, int] = {
            "refs": int(old[0]),
            "chunks": int(old[1]),
            "ref_tags": int(old[2]),
            "links": int(old[3]),
        }
        for table in ("service_config", "app_state", "worker_logs"):
            row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
            assert row is not None
            counts[table] = int(row[0])
    return counts


def _core_write_counts(connection: psycopg.Connection[Any]) -> dict[str, int]:
    """Row counts of every table the pass can write on core + job.run."""
    counts = dict(data_counts(connection))
    for label, table in (
        ("job.run", "job.run"),
        ("job.attachment", "job.attachment"),
        ("job.lease", "job.lease"),
        ("job.owner_hold", "job.owner_hold"),
        ("service_config", "service_config"),
        ("app_state", "app_state"),
        ("worker_logs", "worker_logs"),
    ):
        row = connection.execute(f"SELECT count(*) FROM {table}").fetchone()
        assert row is not None
        counts[label] = int(row[0])
    return counts


def _xact_tuple_writes(
    connection: psycopg.Connection[Any],
) -> dict[str, tuple[int, int, int]]:
    """Per-table ``(ins, upd, del)`` counters for the active transaction across
    every user table in every schema (catches UPDATEs that preserve row counts)."""
    rows = connection.execute(
        "SELECT schemaname || '.' || relname, n_tup_ins, n_tup_upd, n_tup_del "
        "FROM pg_stat_xact_user_tables "
        "WHERE n_tup_ins > 0 OR n_tup_upd > 0 OR n_tup_del > 0"
    ).fetchall()
    return {str(name): (int(i), int(u), int(d)) for name, i, u, d in rows}


def _rate_limit_snapshot(dsn: str) -> list[tuple[Any, ...]]:
    """Committed state of ``external_rate_limits`` on an independent connection
    (catches ``rate_limit.acquire`` autocommit UPDATEs)."""
    with psycopg.connect(dsn, autocommit=True) as conn:
        return conn.execute(
            "SELECT provider, tokens, day_used, last_refill, last_used_at, "
            "refused_today FROM external_rate_limits ORDER BY provider"
        ).fetchall()


@pytest.fixture
def core_content(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Content:
    """Core todos, gripes and ``job.run``, with old tables renamed away."""
    connection = job_store_connection
    types = registry_rows(connection)
    for slug, code in (
        ("todo", "td"),
        ("gripe", "gr"),
        ("todo_comment", "tcm"),
        ("gripe_comment", "gcm"),
    ):
        if slug not in types:
            register_type(connection, type=slug, code=code)
    edges = registry_rows(connection, links=True)
    for slug in ("related-to", "blocked-by", "fixes"):
        if slug not in edges:
            link_type_put(connection, slug=slug)
    for actor in (jobapi.WORKER_ACTOR, "system", write.EVENT_ACTOR):
        job_fixtures.seed_actor(connection, actor)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setattr(jobapi, "SWITCH_BLOCKERS", {})
    monkeypatch.setattr(read, "reader", lambda conn: Content(conn, actor=ACTOR))
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(connection))
    monkeypatch.setattr(gd, "gripe_dispatch_enabled", lambda *a, **k: True)
    connection.execute("SET LOCAL lock_timeout = '5s'")
    for table in OLD_TABLES:
        connection.execute(f"ALTER TABLE public.{table} RENAME TO {table}_frozen_test")
    return Content(connection, actor=ACTOR)


@pytest.fixture
def core_gripe(
    core_content: Content, job_store_connection: psycopg.Connection[Any]
) -> Callable[..., int]:
    def make(
        *tags: str,
        state: str = "triaged",
        settled: bool = True,
        title: str = "probe",
        text: str = "the report",
        data: dict[str, Any] | None = None,
    ) -> int:
        row = core_content.put(
            "gripe",
            title=title,
            text=text,
            tags=[f"STATUS:{state}", *tags],
            data=data,
        )
        if settled:
            seed_age(job_store_connection, record=row.id, by=SETTLED)
            seed_age(
                job_store_connection, record=row.id, by=SETTLED, namespace="STATUS"
            )
            for tag in tags:
                seed_tag_set_at(
                    job_store_connection,
                    record=row.id,
                    tag=tag,
                    at=datetime.now(UTC) - SETTLED,
                )
        return row.id

    return make


# ── factory stop stand-down ─────────────────────────────────────────────


def test_prod_stop_row_stands_down_and_writes_nothing(
    store: Store,
    two_lanes: Any,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With production's exact stop row, the pass writes nothing and reports
    one ``.stood_down(...)`` line."""
    monkeypatch.delenv(factory_stop.ENV, raising=False)
    _light(store)
    _gripe(store, "needs fix")
    with store.pool.connection() as conn:
        _seed_prod_stop_row(conn)
    before = _old_write_counts(store)

    with caplog.at_level(logging.WARNING, logger="precis.workers.gripe_dispatch"):
        res = gd.run_gripe_dispatch_pass(store, host="h1")

    assert (res.claimed, res.ok, res.failed) == (0, 0, 0)
    line = res.extra["stood_down"]
    assert line == "1 would dispatch; stood down: factory stop since 2026-12-04 12:59Z"
    assert "\n" not in line
    assert "plan_dispatch prio 0 on host *" in res.extra["read_only"]
    assert "2026-12-04 12:59Z" in res.extra["read_only"]
    assert _old_write_counts(store) == before
    payloads = _payload_rows(caplog, "gripe_dispatch")
    assert payloads and payloads[-1]["stood_down"] == line


def test_factory_stop_runs_before_enabled_check_and_layout(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop is consulted FIRST — before ``gripe_dispatch_enabled`` and
    before ``require_layout`` — so even a dark or half-core host stands down."""
    monkeypatch.delenv(factory_stop.ENV, raising=False)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "gripe")
    monkeypatch.delenv("PRECIS_JOB_RUN", raising=False)
    with store.pool.connection() as conn:
        _seed_prod_stop_row(conn)
    enabled_spy = Mock(side_effect=AssertionError("enabled checked before stop"))
    monkeypatch.setattr(gd, "gripe_dispatch_enabled", enabled_spy)

    res = gd.run_gripe_dispatch_pass(store, host="h1")

    enabled_spy.assert_not_called()
    assert (res.claimed, res.ok, res.failed) == (0, 0, 0)
    assert (
        res.extra["stood_down"]
        == "0 would dispatch; stood down: factory stop since 2026-12-04 12:59Z"
    )


def test_without_stop_row_pass_behaves_as_before(
    store: Store, two_lanes: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(factory_stop.ENV, raising=False)
    _light(store)
    gid = _gripe(store, "needs fix")

    res = gd.run_gripe_dispatch_pass(store, host="h1")

    assert (res.claimed, res.ok, res.failed) == (1, 1, 0)
    assert "stood_down" not in res.extra
    assert [m["gripe"] for m in res.extra["minted"]] == [gid]
    assert len(_roots_for(store, gid)) == 1


def test_prod_stop_row_stands_down_on_core_and_writes_nothing(
    store: Store,
    core_content: Content,
    core_gripe: Callable[..., int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(factory_stop.ENV, raising=False)
    core_gripe("fix:code")
    _seed_prod_stop_row(job_store_connection)
    monkeypatch.setattr(gd, "build_queue_supply", lambda *a, **k: (4, 0), raising=True)
    before = _core_write_counts(job_store_connection)
    xact_before = _xact_tuple_writes(job_store_connection)

    res = gd.run_gripe_dispatch_pass(store)

    assert (res.claimed, res.ok, res.failed) == (0, 0, 0)
    assert (
        res.extra["stood_down"]
        == "1 would dispatch; stood down: factory stop since 2026-12-04 12:59Z"
    )
    assert _core_write_counts(job_store_connection) == before
    assert _xact_tuple_writes(job_store_connection) == xact_before


# ── dry-run mode ────────────────────────────────────────────────────────


def test_dry_run_uncached_moot_sha_never_hits_http_limiter_or_writes(
    store: Store,
    core_content: Content,
    core_gripe: Callable[..., int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An uncached moot SHA must never reach ``with_backoff`` / the HTTP
    limiter (which locks and UPDATEs ``external_rate_limits``). Dry run uses
    only cached or local ancestry evidence, performs zero tuple writes across
    every table (including ``external_rate_limits``), and reports unverified
    gripe IDs under ``moot_unverified``."""
    from precis.plans import gates, pr_class
    from precis.utils import http as http_mod
    from precis.utils import rate_limit
    from precis.workers import factory_rescue

    assert store.dsn is not None
    monkeypatch.delenv(factory_stop.ENV, raising=False)
    monkeypatch.setenv("PRECIS_DATABASE_URL", store.dsn)
    monkeypatch.setenv("PRECIS_RATE_LIMIT", "1")
    rate_limit.close()
    gates._ANCESTOR_CACHE.clear()
    gates._ANCESTOR_CACHE[(SHA, "main")] = True

    monkeypatch.setattr(gd, "build_queue_supply", lambda *a, **k: (4, 0), raising=True)
    monkeypatch.setattr(pr_class, "resolve_repo", lambda _s: "owner/repo")
    monkeypatch.setattr(factory_rescue, "_sha_on_main", lambda _sha, *, fetch: False)

    # Wrap the real with_backoff and rate_limit.acquire so the real limiter
    # path is live AND any accidental call fails the assertion loudly.
    real_with_backoff = http_mod.with_backoff
    real_acquire = rate_limit.acquire
    backoff_calls: list[Any] = []
    acquire_calls: list[Any] = []

    def spy_backoff(*a: Any, **k: Any) -> Any:
        backoff_calls.append((a, k))
        return real_with_backoff(*a, **k)

    def spy_acquire(*a: Any, **k: Any) -> Any:
        acquire_calls.append((a, k))
        return real_acquire(*a, **k)

    monkeypatch.setattr(http_mod, "with_backoff", spy_backoff)
    monkeypatch.setattr(rate_limit, "acquire", spy_acquire)

    cached_gid = core_gripe("fix:code", "origin:ci-watch", title="moot cached")
    core_content.put(
        "gripe_comment",
        under=cached_gid,
        text=f"moot: gr{cached_gid} already fixed by {SHA} — plan dropped (td1)",
    )
    uncached_sha = "d" * 40
    uncached_gid = core_gripe("fix:code", "origin:ci-watch", title="moot uncached")
    core_content.put(
        "gripe_comment",
        under=uncached_gid,
        text=(
            f"moot: gr{uncached_gid} already fixed by {uncached_sha} "
            "— plan dropped (td2)"
        ),
    )

    # Seed a committed github row in external_rate_limits so a real
    # with_backoff call would lock and UPDATE it on its autocommit connection.
    with psycopg.connect(store.dsn, autocommit=True) as rl_conn:
        prior = rl_conn.execute(
            "SELECT capacity, refill_per_sec, tokens, daily_cap, day_used, "
            "day_start, last_refill, last_used_at, refused_today "
            "FROM external_rate_limits WHERE provider = 'github'"
        ).fetchone()
        rl_conn.execute(
            "INSERT INTO external_rate_limits "
            "(provider, capacity, refill_per_sec, tokens, day_used, day_start, last_refill) "
            "VALUES ('github', 100, 1.0, 50, 0, CURRENT_DATE, now() - interval '1 hour') "
            "ON CONFLICT (provider) DO UPDATE "
            "SET capacity = 100, refill_per_sec = 1.0, tokens = 50, "
            "day_used = 0, day_start = CURRENT_DATE, "
            "last_refill = now() - interval '1 hour'"
        )
    try:
        rl_before = _rate_limit_snapshot(store.dsn)
        xact_before = _xact_tuple_writes(job_store_connection)
        counts_before = _core_write_counts(job_store_connection)

        dry = gd.run_gripe_dispatch_pass(store, dry_run=True)

        assert backoff_calls == []
        assert acquire_calls == []
        assert _rate_limit_snapshot(store.dsn) == rl_before
        assert _xact_tuple_writes(job_store_connection) == xact_before
        assert _core_write_counts(job_store_connection) == counts_before

        assert dry.extra["would_resolve_moot"] == [
            {"gripe": cached_gid, "sha": SHA[:9]}
        ]
        assert dry.extra["moot_unverified"] == [
            {"gripe": uncached_gid, "sha": uncached_sha[:9]}
        ]
        assert dry.extra["counts"]["moot_unverified"] == 1
        uncached_row = read.one(core_content, uncached_gid)
        assert uncached_row is not None
        assert read.text(uncached_row, gd.MOOT_RECHECK_META) is None
    finally:
        gates._ANCESTOR_CACHE.clear()
        rate_limit.close()
        with psycopg.connect(store.dsn, autocommit=True) as rl_conn:
            if prior is None:
                rl_conn.execute(
                    "DELETE FROM external_rate_limits WHERE provider = 'github'"
                )
            else:
                rl_conn.execute(
                    "UPDATE external_rate_limits SET capacity=%s, refill_per_sec=%s, "
                    "tokens=%s, daily_cap=%s, day_used=%s, day_start=%s, "
                    "last_refill=%s, last_used_at=%s, refused_today=%s "
                    "WHERE provider = 'github'",
                    prior,
                )


def test_dry_run_and_stand_down_project_existing_enqueue_with_real_queue_reader(
    store: Store,
    core_content: Content,
    core_gripe: Callable[..., int],
    job_store_connection: psycopg.Connection[Any],
    two_lanes: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With 1 spare queue slot, 1 existing doable unqueued build, and 1
    eligible gripe, dry-run AND stand-down project the existing enqueue first
    and report 0 mints — matching the live pass, using the real
    ``enqueue_roots`` and real ``build_queue_supply``."""
    from precis.workers.executors import _common as claims

    monkeypatch.delenv(factory_stop.ENV, raising=False)
    monkeypatch.setattr(
        claims, "advertised_by_host", lambda _conn: {"maple": {"builder"}}
    )
    monkeypatch.setattr(claims, "executor_lane_limits", lambda _c, _e, _h: (1, {}))
    monkeypatch.setattr(claims, "reserve_active", lambda _c, _h: False)
    monkeypatch.setattr(claims, "job_type_running_caps", lambda _c: {})
    monkeypatch.setattr(
        gd.ServiceConfigResolver, "enabled", lambda self, svc, **kw: True
    )
    real_get_int = psettings.get_int
    monkeypatch.setattr(
        psettings,
        "get_int",
        lambda key, **kw: (
            1
            if key == "factory.gripe_dispatch.queue_depth"
            else real_get_int(key, **kw)
        ),
    )

    existing_gid = core_gripe("fix:code", title="existing build")
    existing_chain = gd.mint_once(store, existing_gid)
    eligible_gid = core_gripe("fix:code", title="second gripe")

    # 1. Dry run: real enqueue_roots(dry_run=True) + real build_queue_supply.
    xact_before = _xact_tuple_writes(job_store_connection)
    with monkeypatch.context() as lock_ctx:
        lock_spy = Mock(
            side_effect=AssertionError("dry run must not take advisory locks")
        )
        lock_ctx.setattr(gd, "try_xact_advisory_lock", lock_spy)
        from precis.workers.job_types import plan_dispatch

        lock_ctx.setattr(plan_dispatch, "try_xact_advisory_lock", lock_spy)
        dry = gd.run_gripe_dispatch_pass(store, dry_run=True)
        lock_spy.assert_not_called()

    assert _xact_tuple_writes(job_store_connection) == xact_before
    assert dry.extra["free_executor_slots"] == 1
    assert dry.extra["would_enqueue_roots"] == [existing_chain.root_id]
    assert dry.extra["would_enqueue_builds"] == 1
    assert dry.extra["queued_builds"] == 1
    assert dry.extra["slots"] == 0
    assert dry.extra["would_mint"] == []
    assert dry.extra["counts"]["would_mint"] == 0

    # 2. Stand-down count uses the exact same projection (0 would dispatch).
    _seed_prod_stop_row(job_store_connection)
    xact_before_stop = _xact_tuple_writes(job_store_connection)
    stood = gd.run_gripe_dispatch_pass(store)
    assert _xact_tuple_writes(job_store_connection) == xact_before_stop
    assert (
        stood.extra["stood_down"]
        == "0 would dispatch; stood down: factory stop since 2026-12-04 12:59Z"
    )
    job_store_connection.execute(
        "DELETE FROM service_config WHERE host = '*' AND service = 'plan_dispatch'"
    )

    # 2b. Preview under PRECIS_FACTORY=off still projects valid existing builds.
    with monkeypatch.context() as env_ctx:
        env_ctx.setenv(factory_stop.ENV, "off")
        dry_off = gd.run_gripe_dispatch_pass(store, dry_run=True)
        assert dry_off.extra["would_enqueue_roots"] == [existing_chain.root_id]
        assert dry_off.extra["would_enqueue_builds"] == 1
        assert dry_off.extra["slots"] == 0
        assert dry_off.extra["would_mint"] == []

    # 3. Live pass queues the existing build first and mints nothing.
    real = gd.run_gripe_dispatch_pass(store)
    assert real.extra["queued_builds"] == 1
    assert real.extra["slots"] == 0
    assert real.extra["minted"] == []
    assert real.claimed == 0
    queued_runs = jobapi.runs(
        job_store_connection,
        jobapi.Where(job_type="run_slice", states=("queued",)),
    )
    assert len(queued_runs) == 1
    assert queued_runs[0].parent == existing_chain.ids["build"]

    # 4. A non-doable (paused) existing chain is NOT counted in would_enqueue_roots.
    assert eligible_gid != existing_gid
    dry_after = gd.run_gripe_dispatch_pass(store, dry_run=True)
    assert dry_after.extra["would_enqueue_roots"] == []
    assert dry_after.extra["would_enqueue_builds"] == 0
    assert dry_after.extra["queued_builds"] == 1
    assert dry_after.extra["would_mint"] == []


def test_dry_run_and_stand_down_skip_refused_existing_build_matching_live_pass(
    store: Store,
    core_content: Content,
    core_gripe: Callable[..., int],
    job_store_connection: psycopg.Connection[Any],
    two_lanes: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An existing ``run_slice`` build that passes schema checks but is refused
    by ``validate_submit`` (e.g. ``acceptance_tests={"README.md": "text"}``)
    must not consume a projected queue slot. With 1 free slot and 1 eligible
    gripe, dry-run, stand-down (both DB stop row and ``PRECIS_FACTORY=off``),
    and the live pass must all agree that 1 gripe dispatches."""
    from precis.workers.executors import _common as claims
    from precis.workers.job_types import plan_dispatch

    monkeypatch.delenv(factory_stop.ENV, raising=False)
    monkeypatch.setattr(
        claims, "advertised_by_host", lambda _conn: {"maple": {"builder"}}
    )
    monkeypatch.setattr(claims, "executor_lane_limits", lambda _c, _e, _h: (1, {}))
    monkeypatch.setattr(claims, "reserve_active", lambda _c, _h: False)
    monkeypatch.setattr(claims, "job_type_running_caps", lambda _c: {})
    monkeypatch.setattr(
        gd.ServiceConfigResolver, "enabled", lambda self, svc, **kw: True
    )
    real_get_int = psettings.get_int
    monkeypatch.setattr(
        psettings,
        "get_int",
        lambda key, **kw: (
            1
            if key == "factory.gripe_dispatch.queue_depth"
            else real_get_int(key, **kw)
        ),
    )

    refused_gid = core_gripe("fix:code", title="existing refused build")
    refused_chain = gd.mint_once(store, refused_gid)
    refused_build = refused_chain.ids["build"]
    write.stamp(
        core_content,
        refused_build,
        {
            "op": {
                "type": "run_slice",
                "params": {"acceptance_tests": {"README.md": "text"}},
            }
        },
    )
    eligible_gid = core_gripe("fix:code", title="eligible gripe")

    # 1. Dry run: refused build is NOT counted toward projected queue depth.
    xact_before = _xact_tuple_writes(job_store_connection)
    with monkeypatch.context() as lock_ctx:
        lock_spy = Mock(
            side_effect=AssertionError("dry run must not take advisory locks")
        )
        lock_ctx.setattr(gd, "try_xact_advisory_lock", lock_spy)
        lock_ctx.setattr(plan_dispatch, "try_xact_advisory_lock", lock_spy)
        dry = gd.run_gripe_dispatch_pass(store, dry_run=True)
        lock_spy.assert_not_called()

    assert _xact_tuple_writes(job_store_connection) == xact_before
    assert dry.extra["would_enqueue_roots"] == []
    assert dry.extra["would_enqueue_builds"] == 0
    assert dry.extra["queued_builds"] == 0
    assert dry.extra["slots"] == 1
    assert [m["gripe"] for m in dry.extra["would_mint"]] == [eligible_gid]
    assert dry.extra["counts"]["would_mint"] == 1

    # 2. Stand-down under DB stop row agrees: 1 would dispatch.
    _seed_prod_stop_row(job_store_connection)
    xact_before_stop = _xact_tuple_writes(job_store_connection)
    stood = gd.run_gripe_dispatch_pass(store)
    assert _xact_tuple_writes(job_store_connection) == xact_before_stop
    assert (
        stood.extra["stood_down"]
        == "1 would dispatch; stood down: factory stop since 2026-12-04 12:59Z"
    )
    job_store_connection.execute(
        "DELETE FROM service_config WHERE host = '*' AND service = 'plan_dispatch'"
    )

    # 3. Preview under PRECIS_FACTORY=off also runs validate_submit without
    #    falsely treating the kill switch itself as a permanent refusal.
    with monkeypatch.context() as env_ctx:
        env_ctx.setenv(factory_stop.ENV, "off")
        dry_off = gd.run_gripe_dispatch_pass(store, dry_run=True)
        assert dry_off.extra["would_enqueue_builds"] == 0
        assert [m["gripe"] for m in dry_off.extra["would_mint"]] == [eligible_gid]

    # 4. Live pass rejects the bad build and mints the eligible gripe.
    real = gd.run_gripe_dispatch_pass(store)
    assert real.extra["queued_builds"] == 0
    assert real.extra["slots"] == 1
    assert [m["gripe"] for m in real.extra["minted"]] == [eligible_gid]
    queued_runs = jobapi.runs(
        job_store_connection,
        jobapi.Where(job_type="run_slice", states=("queued",)),
    )
    assert all(r.parent != refused_build for r in queued_runs)
    assert len(queued_runs) == 1


def test_dry_run_projects_enqueue_lane_gap_coordinator_ask_matching_live_pass(
    store: Store,
    core_content: Content,
    core_gripe: Callable[..., int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh unblocked build with no enabled lane for its task class reaches
    ``_block_lane_gap`` during ``enqueue_roots``: live enqueue creates an ask
    todo, links the build ``blocked-by`` it, and comments on the build. Dry run
    must report that ask (node id, root id, reason, and effects) with zero
    writes, even when there are no intake candidates."""
    from precis.plans.lanes import Lane
    from precis.todocore import comments, tags
    from precis.workers.job_types import plan_dispatch
    from tests._lane_rows import use_lanes

    monkeypatch.delenv(factory_stop.ENV, raising=False)
    monkeypatch.setattr(gd, "build_queue_supply", lambda *a, **k: (1, 0), raising=True)
    # Only a ``review`` lane is enabled; ``code`` (the build's task class) has
    # no enabled lane, so enqueue reaches ``_block_lane_gap``.
    use_lanes(
        monkeypatch,
        Lane("codex", "codex_exec", "codex", 1, frozenset({"review"}), vendor="openai"),
    )

    existing_gid = core_gripe("fix:code", title="needs code lane")
    chain = gd.mint_once(store, existing_gid)
    build_id = chain.ids["build"]

    before_counts = _core_write_counts(job_store_connection)
    xact_before = _xact_tuple_writes(job_store_connection)
    with monkeypatch.context() as lock_ctx:
        lock_spy = Mock(
            side_effect=AssertionError("dry run must not take advisory locks")
        )
        lock_ctx.setattr(gd, "try_xact_advisory_lock", lock_spy)
        lock_ctx.setattr(plan_dispatch, "try_xact_advisory_lock", lock_spy)
        dry = gd.run_gripe_dispatch_pass(store, dry_run=True)
        lock_spy.assert_not_called()

    assert _core_write_counts(job_store_connection) == before_counts
    assert _xact_tuple_writes(job_store_connection) == xact_before
    assert dry.extra["would_mint"] == []
    assert dry.extra["would_enqueue_roots"] == []
    assert dry.extra["would_enqueue_builds"] == 0
    assert dry.extra["counts"]["would_enqueue_asks"] == 1
    assert dry.extra["would_enqueue_asks"] == [
        {
            "root": chain.root_id,
            "node": build_id,
            "kind": "lane_gap",
            "why": (
                "no enabled lane for class code; "
                "next: enable a lane or retarget the class"
            ),
            "effects": ["ask_todo", "blocked_by_link", "node_comment"],
        }
    ]

    # Live pass creates the ask todo, links build blocked-by it, and comments.
    real = gd.run_gripe_dispatch_pass(store)
    assert real.extra["minted"] == []
    queued_runs = jobapi.runs(
        job_store_connection,
        jobapi.Where(job_type="run_slice", states=("queued",)),
    )
    assert queued_runs == []
    blocker_edges = core_content.links([build_id], types="blocked-by")
    ask_ids = [
        edge.dst
        for edge in blocker_edges
        if edge.src == build_id
        and edge.dst is not None
        and tags.has_open(core_content, edge.dst, "ask-coordinator")
    ]
    assert len(ask_ids) == 1
    ask_id = ask_ids[0]
    ask_row = read.one(core_content, ask_id)
    assert ask_row is not None and ask_row.parent == chain.root_id
    build_comments = [
        piece.text or ""
        for piece in comments.pieces(core_content, build_id, "todo_comment")
    ]
    assert any(
        f"ask td{ask_id}" in text and "no enabled lane for class code" in text
        for text in build_comments
    )

    # Next dry run sees the ask blocker and reports zero pending enqueue asks.
    dry_after = gd.run_gripe_dispatch_pass(store, dry_run=True)
    assert dry_after.extra["would_enqueue_asks"] == []
    assert dry_after.extra["counts"]["would_enqueue_asks"] == 0


def test_dry_run_excludes_carried_resolved_gripe_from_unsupported_notes_before_limit(
    store: Store,
    core_content: Content,
    core_gripe: Callable[..., int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unsupported-project nightly gripe covered by a completed release
    receipt moves to ``auto_verify`` before skip notes run: dry run must
    exclude it from ``would_note_unsupported`` BEFORE applying the batch
    limit so the replacement ID is selected, matching the live pass."""
    from precis.todocore import comments

    monkeypatch.delenv(factory_stop.ENV, raising=False)
    monkeypatch.setattr(gd, "build_queue_supply", lambda *a, **k: (0, 0), raising=True)
    monkeypatch.setattr(gd, "_UNSUPPORTED_NOTE_BATCH", 1, raising=False)

    sig_carried = "ci:check.yml:tests/test_sample.py::test_elsewhere_carried"
    green_at = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    core_content.put(
        "todo",
        title="release r100",
        tags=["STATUS:done", "release-pass"],
        data={
            "release": {"rN": "r100", "sha": "a" * 40},
            "release_tests_carried": {
                "rN": "r100",
                "head": SHA,
                "green_at": green_at,
                "signatures": [sig_carried],
            },
        },
    )
    carried_elsewhere = core_gripe(
        "fix:code",
        "ci:nightly",
        "project:autocatpath",
        title="elsewhere carried nightly",
        data={
            "filed_by": {"principal": "worker:ci_watch"},
            "ci": {"wf": "nightly", "sig": sig_carried},
        },
    )
    replacement_elsewhere = core_gripe(
        "fix:code",
        "project:autocatpath",
        title="elsewhere replacement",
    )

    dry = gd.run_gripe_dispatch_pass(store, dry_run=True)
    assert dry.extra["would_resolve_carried"] == [
        {"gripe": carried_elsewhere, "sha": SHA[:9], "rn": "r100"}
    ]
    assert dry.extra["would_note_unsupported"] == [replacement_elsewhere]
    assert carried_elsewhere not in dry.extra["would_note_unsupported"]

    # Live pass moves carried_elsewhere to auto_verify (no skip note) and notes
    # replacement_elsewhere instead.
    gd.run_gripe_dispatch_pass(store)
    carried_row = read.one(core_content, carried_elsewhere)
    assert carried_row is not None and status.status(carried_row) == "auto_verify"
    carried_comments = [
        piece.text or ""
        for piece in comments.pieces(core_content, carried_elsewhere, "gripe_comment")
    ]
    assert not any(
        text.startswith(gd._PROJECT_SKIP_PREFIX) for text in carried_comments
    )
    replacement_comments = [
        piece.text or ""
        for piece in comments.pieces(
            core_content, replacement_elsewhere, "gripe_comment"
        )
    ]
    assert any(
        text.startswith(gd._PROJECT_SKIP_PREFIX) for text in replacement_comments
    )


def test_dry_run_writes_nothing_and_matches_real_pass_on_core(
    store: Store,
    core_content: Content,
    core_gripe: Callable[..., int],
    job_store_connection: psycopg.Connection[Any],
    two_lanes: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dry run computes mint / route / moot-resolve / stall / unsupported-note
    picks, acquires no advisory lock, writes zero rows to any table, and
    matches what a real pass does right after."""
    from precis.plans import gates
    from precis.workers import factory_rescue
    from precis.workers.job_types import plan_dispatch

    monkeypatch.delenv(factory_stop.ENV, raising=False)
    monkeypatch.setattr(gd, "build_queue_supply", lambda *a, **k: (4, 0), raising=True)
    monkeypatch.setattr(factory_rescue, "_sha_on_main", lambda _sha, *, fetch: False)
    gates._ANCESTOR_CACHE.clear()
    gates._ANCESTOR_CACHE[(SHA, "main")] = True

    mint_gid = core_gripe("fix:code", title="mint me")
    route_gid = core_gripe("fix:code", title="route me")
    unsupported_gid = core_gripe("fix:code", "project:autocatpath", title="elsewhere")
    moot_gid = core_gripe("fix:code", "origin:ci-watch", title="moot ci")
    core_content.put(
        "gripe_comment",
        under=moot_gid,
        text=f"moot: gr{moot_gid} already fixed by {SHA} — plan dropped (td1)",
    )
    unanswered_gid = core_gripe("fix:code", "origin:ci-watch", title="moot unknown")
    unanswered_sha = "c" * 40
    core_content.put(
        "gripe_comment",
        under=unanswered_gid,
        text=(
            f"moot: gr{unanswered_gid} already fixed by {unanswered_sha} "
            "— plan dropped (td2)"
        ),
    )
    stalled_gid = core_gripe("fix:code", title="stalled chain")
    stalled_mint = gd.mint_once(store, stalled_gid)

    monkeypatch.setattr(
        gd._route,
        "coordinator_route",
        lambda report, _deny, **_kw: (
            "asks to write a deny path" if "route me" in report else None
        ),
    )
    monkeypatch.setattr(gd, "stall_hours", lambda _s: 0)
    monkeypatch.setattr(
        plan_dispatch, "live_and_held_nodes", lambda _s, _r: (set(), set())
    )

    try:
        before = _core_write_counts(job_store_connection)
        xact_before = _xact_tuple_writes(job_store_connection)
        with monkeypatch.context() as lock_ctx:
            lock_spy = Mock(
                side_effect=AssertionError("dry run must not take advisory locks")
            )
            lock_ctx.setattr(gd, "try_xact_advisory_lock", lock_spy)
            lock_ctx.setattr(plan_dispatch, "try_xact_advisory_lock", lock_spy)
            dry = gd.run_gripe_dispatch_pass(store, dry_run=True)
            lock_spy.assert_not_called()

        assert _core_write_counts(job_store_connection) == before
        assert _xact_tuple_writes(job_store_connection) == xact_before
        # Unanswered moot gripe must NOT get a moot_recheck_after stamp in dry run.
        unanswered_row = read.one(core_content, unanswered_gid)
        assert unanswered_row is not None
        assert read.text(unanswered_row, gd.MOOT_RECHECK_META) is None

        assert dry.report_only is True
        assert dry.extra["dry_run"] is True
        assert dry.extra["minted"] == []
        assert [m["gripe"] for m in dry.extra["would_mint"]] == [mint_gid]
        assert [r["gripe"] for r in dry.extra["would_route"]] == [route_gid]
        assert dry.extra["would_resolve_moot"] == [{"gripe": moot_gid, "sha": SHA[:9]}]
        assert dry.extra["moot_unverified"] == [
            {"gripe": unanswered_gid, "sha": unanswered_sha[:9]}
        ]
        assert [s["root"] for s in dry.extra["would_stall"]] == [stalled_mint.root_id]
        assert dry.extra["would_note_unsupported"] == [unsupported_gid]
        # Stalled chain's build would be blocked by its stall ask before enqueue.
        assert dry.extra["would_enqueue_roots"] == []
        assert dry.extra["would_enqueue_builds"] == 0
        assert dry.extra["would_enqueue_asks"] == []
        assert dry.extra["counts"] == {
            "would_mint": 1,
            "would_route": 1,
            "would_resolve_moot": 1,
            "moot_unverified": 1,
            "would_resolve_carried": 0,
            "would_stall": 1,
            "would_note_unsupported": 1,
            "would_trip_breaker": 0,
            "would_enqueue_roots": 0,
            "would_enqueue_builds": 0,
            "would_enqueue_asks": 0,
            "held": 0,
        }

        # Now run the real pass (with GitHub lookup stubbed to None for the
        # uncached sha so tests do no network I/O) and verify exact parity.
        monkeypatch.setattr(
            gates,
            "_github_ancestor",
            lambda _s, sha, _h: True if sha == SHA else None,
        )
        real = gd.run_gripe_dispatch_pass(store)

        assert [m["gripe"] for m in real.extra["minted"]] == [
            m["gripe"] for m in dry.extra["would_mint"]
        ]
        assert [r["gripe"] for r in real.extra["routed"]] == [
            r["gripe"] for r in dry.extra["would_route"]
        ]
        assert real.extra["moot_resolved"] == dry.extra["would_resolve_moot"]
        assert [s["root"] for s in real.extra["stalled"]] == [
            s["root"] for s in dry.extra["would_stall"]
        ]
    finally:
        gates._ANCESTOR_CACHE.clear()


def test_dry_run_skips_settled_and_moot_resolved_carried_gripes(
    store: Store,
    core_content: Content,
    core_gripe: Callable[..., int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A carried nightly gripe leaves ``would_resolve_carried`` once settled
    (e.g. ``auto_verify`` after the live pass), and a gripe already predicted
    to move by the moot sweep is not duplicated in ``would_resolve_carried``."""
    from precis.plans import gates
    from precis.workers import factory_rescue

    monkeypatch.delenv(factory_stop.ENV, raising=False)
    monkeypatch.setattr(gd, "build_queue_supply", lambda *a, **k: (0, 0), raising=True)
    monkeypatch.setattr(factory_rescue, "_sha_on_main", lambda _sha, *, fetch: False)
    gates._ANCESTOR_CACHE.clear()
    gates._ANCESTOR_CACHE[(SHA, "main")] = True

    sig_carried = "ci:check.yml:tests/test_sample.py::test_carried"
    sig_both = "ci:check.yml:tests/test_sample.py::test_both"
    green_at = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    core_content.put(
        "todo",
        title="release r99",
        tags=["STATUS:done", "release-pass"],
        data={
            "release": {"rN": "r99", "sha": "a" * 40},
            "release_tests_carried": {
                "rN": "r99",
                "head": SHA,
                "green_at": green_at,
                "signatures": [sig_carried, sig_both],
            },
        },
    )
    carried_gid = core_gripe(
        "fix:code",
        "ci:nightly",
        title="carried nightly",
        data={
            "filed_by": {"principal": "worker:ci_watch"},
            "ci": {"wf": "nightly", "sig": sig_carried},
        },
    )
    both_gid = core_gripe(
        "fix:code",
        "ci:nightly",
        title="moot and carried",
        data={
            "filed_by": {"principal": "worker:ci_watch"},
            "ci": {"wf": "nightly", "sig": sig_both},
        },
    )
    core_content.put(
        "gripe_comment",
        under=both_gid,
        text=f"moot: gr{both_gid} already fixed by {SHA} — plan dropped (td9)",
    )

    try:
        dry1 = gd.run_gripe_dispatch_pass(store, dry_run=True)
        assert dry1.extra["would_resolve_moot"] == [{"gripe": both_gid, "sha": SHA[:9]}]
        assert dry1.extra["would_resolve_carried"] == [
            {"gripe": carried_gid, "sha": SHA[:9], "rn": "r99"}
        ]

        # Run live pass: both gripes reach STATUS:auto_verify.
        gd.run_gripe_dispatch_pass(store)
        carried_row = read.one(core_content, carried_gid)
        both_row = read.one(core_content, both_gid)
        assert carried_row is not None and status.status(carried_row) == "auto_verify"
        assert both_row is not None and status.status(both_row) == "auto_verify"

        # Next preview: neither already-settled gripe appears in would_resolve_carried.
        dry2 = gd.run_gripe_dispatch_pass(store, dry_run=True)
        assert dry2.extra["would_resolve_moot"] == []
        assert dry2.extra["would_resolve_carried"] == []
    finally:
        gates._ANCESTOR_CACHE.clear()


def test_dry_run_previews_while_factory_stop_is_on_and_writes_nothing(
    store: Store, two_lanes: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operator can run ``dry_run=True`` while the factory stop is active
    to preview what lifting the stop will touch, writing nothing."""
    monkeypatch.delenv(factory_stop.ENV, raising=False)
    _light(store)
    g1 = _gripe(store, "first fix", prio=1)
    g2 = _gripe(store, "second fix", prio=2)
    with store.pool.connection() as conn:
        _seed_prod_stop_row(conn)
    before = _old_write_counts(store)

    dry = gd.run_gripe_dispatch_pass(store, host="h1", dry_run=True)

    assert _old_write_counts(store) == before
    assert dry.extra["dry_run"] is True
    assert dry.extra["factory_stop"].startswith("factory stop since 2026-12-04 12:59Z")
    assert (
        dry.extra["stood_down"]
        == "2 would dispatch; stood down: factory stop since 2026-12-04 12:59Z"
    )
    assert [m["gripe"] for m in dry.extra["would_mint"]] == [g1, g2]

    # Lift the stop and verify the real pass mints the exact same gripes.
    with store.pool.connection() as conn:
        conn.execute(
            "DELETE FROM service_config WHERE host = '*' AND service = 'plan_dispatch'"
        )
    real = gd.run_gripe_dispatch_pass(store, host="h1")

    assert [m["gripe"] for m in real.extra["minted"]] == [
        m["gripe"] for m in dry.extra["would_mint"]
    ]


def test_published_dry_run_doc_command_runs_against_test_db(
    store: Store, job_store_connection: psycopg.Connection[Any]
) -> None:
    """The exact preview snippet published in ``docs/effects/gripe_dispatch.md``
    connects cleanly via ``Store.connect(resolve_dsn(None))`` and prints valid
    dry-run JSON against the test database."""
    del job_store_connection  # ensures core + job schemas are migrated on store.dsn
    assert store.dsn is not None
    doc = (REPO_ROOT / "docs/effects/gripe_dispatch.md").read_text(encoding="utf-8")
    match = re.search(r'uv run python -c "\n(.*?)\n"', doc, re.DOTALL)
    assert match is not None, "documented python snippet missing"
    code = match.group(1)
    assert "Store.connect(resolve_dsn(None))" in code

    env = {
        **os.environ,
        "PRECIS_DATABASE_URL": store.dsn,
        "PRECIS_CORE_KINDS": "memory,todo,gripe",
        "PRECIS_JOB_RUN": "1",
    }
    with temporary_registry(
        store.dsn,
        types=(
            ("todo", "td"),
            ("gripe", "gr"),
            ("todo_comment", "tcm"),
            ("gripe_comment", "gcm"),
        ),
        links=("related-to", "blocked-by", "fixes"),
    ):
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=60,
        )

    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload["report_only"] is True
    assert payload["extra"]["dry_run"] is True
    assert "counts" in payload["extra"]
