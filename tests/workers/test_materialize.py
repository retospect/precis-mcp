"""The demand materializer (§F cycle a/b) — hysteresis + the
default-ON/opt-out cutover discipline.

Drives :func:`precis.workers.materialize.run_materialize_pass` directly
against a synthetic ``_BacklogSource`` (a controllable fake backlog count)
so these tests pin the mint/hysteresis LOGIC without needing a real
multi-thousand-chunk corpus. ``embed_batch``'s own drain behaviour is
covered in ``tests/workers/test_embed_batch.py``; the cadence WIRING
(``materialize`` in ``scheduler.CADENCES``) is covered in
``tests/test_scheduler_pass.py``.

§F cycle b flipped the module's own dark-ship gate to default-ON — the
autouse fixture below still pins ``PRECIS_MATERIALIZE_EMBED=1``
explicitly for every hysteresis/mint test in this file (belt-and-braces
against the default ever drifting back), but the cutover itself is
covered by the "default-ON, '0' is the opt-out" section.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest

from precis.store import Store
from precis.store.types import Tag
from precis.workers import materialize as m
from precis.workers.executors._common import _MAX_RUNNING_DEFAULTS
from tests.workers._helpers import seed_chunk, seed_ref
from tests.workers.test_memory_embed import _memory

pytestmark = pytest.mark.db

_DRAIN_CAP = _MAX_RUNNING_DEFAULTS["derived_drain"]


def _fake_clock(monkeypatch: pytest.MonkeyPatch, *, start: float = 1_000_000.0) -> dict:
    """Pin ``materialize``'s wall clock to a controllable fake — the tick
    bucket (§F cycle a fix) is now DETERMINISTIC (``int(time.time()) //
    _TICK_BUCKET_S``), so a test that wants two calls to land in
    DIFFERENT cadence windows (the realistic "next 300s tick" case) must
    advance this fake between them; a test pinning both calls to the SAME
    value simulates the concurrent/repeated-invocation case the fix
    targets."""
    state = {"t": start}
    monkeypatch.setattr(m.time, "time", lambda: state["t"])
    return state


def _fake_source(
    store_backlog: dict[str, int],
    *,
    job_type: str = "fake_batch",
    batch_limit: int = 2000,
) -> m._BacklogSource:
    return m._BacklogSource(
        name="fake",
        job_type=job_type,
        executor="job_inproc",
        count_fn=lambda _store: store_backlog["n"],
        batch_limit=batch_limit,
        params_fn=lambda limit: {"limit": limit},
    )


def _queued_job_count(store: Store, job_type: str) -> int:
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            SELECT count(*) FROM refs r
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND r.meta->>'job_type' = %s
            """,
            (job_type,),
        ).fetchone()
    return int(row[0]) if row else 0


def _fake_band_source(
    backlog: dict[str, int], *, pass_name: str = "classify"
) -> m._BacklogSource:
    """A SMALL-LLM derived-drain BAND source (``is_band=True``) over a
    controllable fake backlog count, always-enabled so the tests pin the band
    POLICY directly (not the per-source env flags)."""
    return m._BacklogSource(
        name=f"{pass_name}_band_fake",
        job_type="derived_drain",
        executor="job_inproc",
        count_fn=lambda _store: backlog["n"],
        batch_limit=m._DEFAULT_SMALL_DRAIN_LIMIT,
        # Use the REAL params builder so params.limit flows through
        # _small_drain_limit() — the same figure the band's capacity math reads.
        params_fn=m._small_drain_params(pass_name),
        enabled_fn=lambda: True,
        is_band=True,
        params_pass=pass_name,
    )


def _queued_derived(store: Store, pass_name: str) -> int:
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            SELECT count(*) FROM refs r
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND r.meta->>'job_type' = 'derived_drain'
               AND r.meta->'params'->>'pass' = %s
            """,
            (pass_name,),
        ).fetchone()
    return int(row[0]) if row else 0


def _seed_derived(
    store: Store,
    pass_name: str,
    n: int,
    *,
    status: str = "queued",
    prio: int = 8,
    lease_host: str | None = None,
) -> None:
    """Insert ``n`` derived_drain jobs for ``pass_name`` at ``status`` directly
    (no idem_key, so they don't interfere with a same-tick mint)."""
    with store.pool.connection() as conn:
        for _ in range(n):
            ref = store.insert_ref(
                kind="job",
                slug=None,
                title="seed",
                meta={
                    "job_type": "derived_drain",
                    "executor": "job_inproc",
                    "params": {"pass": pass_name, "limit": 500},
                    **({"lease_host": lease_host} if lease_host else {}),
                },
                prio=prio,
                conn=conn,
            )
            store.add_tag(
                ref.id,
                Tag.closed("STATUS", status),
                set_by="system",
                replace_prefix=True,
                conn=conn,
            )
        conn.commit()


@pytest.fixture
def _small_band_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # Shrink the band so tests mint a handful, not 50.
    monkeypatch.setenv("PRECIS_SMALL_BAND_LOW", "2")
    monkeypatch.setenv("PRECIS_SMALL_BAND_HIGH", "5")


def _job_prios(store: Store, job_type: str) -> list[int | None]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT prio FROM refs WHERE kind = 'job' AND retired_at IS NULL "
            "AND meta->>'job_type' = %s ORDER BY ref_id",
            (job_type,),
        ).fetchall()
    return [r[0] for r in rows]


def _derived_prios(
    store: Store, pass_name: str, *, status: str | None = None
) -> list[int | None]:
    """``derived_drain`` job prios for one ``params.pass``, optionally narrowed
    to one STATUS — the Finding-5 rebalance assertions need per-band, per-
    status visibility that :func:`_job_prios` (whole ``job_type``) doesn't
    give."""
    status_join = ""
    args: list[Any] = [pass_name]
    if status is not None:
        status_join = (
            "AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
            "WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' AND t.value = %s)"
        )
        args.append(status)
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT prio FROM refs r
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND r.meta->>'job_type' = 'derived_drain'
               AND r.meta->'params'->>'pass' = %s
               {status_join}
             ORDER BY r.ref_id
            """,
            tuple(args),
        ).fetchall()
    return [r[0] for r in rows]


def _set_all_status(store: Store, job_type: str, status: str) -> None:
    with store.pool.connection() as conn:
        ids = [
            int(r[0])
            for r in conn.execute(
                "SELECT ref_id FROM refs WHERE kind = 'job' AND retired_at IS NULL "
                "AND meta->>'job_type' = %s",
                (job_type,),
            ).fetchall()
        ]
    for rid in ids:
        store.add_tag(
            rid, Tag.closed("STATUS", status), set_by="system", replace_prefix=True
        )


@pytest.fixture(autouse=True)
def _enable_materialize(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    monkeypatch.setenv("PRECIS_MATERIALIZE_EMBED", "1")
    monkeypatch.delenv("PRECIS_EMBED_BACKLOG_HIGH", raising=False)
    monkeypatch.delenv("PRECIS_EMBED_BACKLOG_AGE_MINUTES", raising=False)
    monkeypatch.delenv("PRECIS_EMBED_BATCH_MAX_JOBS", raising=False)
    # The SMALL bands pin to the gateway host (made-up name here).
    monkeypatch.setenv("PRECIS_GATEWAY_HOST", "maple")
    monkeypatch.delenv(m._SMALL_TARGET_NODE_ENV, raising=False)
    monkeypatch.setattr(m, "_warned_no_target_node", False)


# ── §F cycle b cutover: default-ON, "0" is the opt-out ───────────────────


def test_unset_flag_is_active_by_default(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§F cycle b: the materializer is now the standing drain — an unset
    ``PRECIS_MATERIALIZE_EMBED`` (the fleet default post-cutover) mints,
    same as the explicit ``"1"`` the autouse fixture sets for every other
    test in this file."""
    monkeypatch.delenv("PRECIS_MATERIALIZE_EMBED", raising=False)
    backlog = {"n": 999_999}
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_source(backlog),))

    result = m.run_materialize_pass(store)

    assert result.claimed == 4
    assert _queued_job_count(store, "fake_batch") == 4


def test_core_memory_stands_down_before_backlog_or_mint(
    store: Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")

    def refuse_backlog(_store: Store) -> int:
        pytest.fail("core memory must not read the legacy backlog")

    source = _fake_source({"n": 999_999}, job_type="embed_batch")
    source = m._BacklogSource(
        name=source.name,
        job_type=source.job_type,
        executor=source.executor,
        count_fn=refuse_backlog,
        batch_limit=source.batch_limit,
        params_fn=source.params_fn,
    )
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (source,))
    before = _queued_job_count(store, "embed_batch")
    with (
        caplog.at_level("INFO", logger="precis.workers.materialize"),
        patch.object(store, "insert_ref") as insert_ref,
    ):
        result = m.run_materialize_pass(store)
    insert_ref.assert_not_called()

    assert (result.handler, result.claimed, result.ok, result.failed) == (
        "materialize",
        0,
        0,
        0,
    )
    assert _queued_job_count(store, "embed_batch") == before
    assert [record.getMessage() for record in caplog.records] == [
        "memory: run materialize pass has not moved to the new layout; stood down."
    ]


def test_explicit_off_is_a_pure_noop(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``PRECIS_MATERIALIZE_EMBED=0`` is the documented opt-out/rollback —
    a byte-identical no-op regardless of how far over the backlog is."""
    monkeypatch.setenv("PRECIS_MATERIALIZE_EMBED", "0")
    backlog = {"n": 999_999}
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_source(backlog),))

    result = m.run_materialize_pass(store)

    assert (result.claimed, result.ok, result.failed) == (0, 0, 0)
    assert _queued_job_count(store, "fake_batch") == 0


# ── threshold ─────────────────────────────────────────────────────────────


def test_below_threshold_mints_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    backlog = {"n": m._DEFAULT_BACKLOG_HIGH}  # exactly at HIGH, not above
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_source(backlog),))

    result = m.run_materialize_pass(store)

    assert (result.claimed, result.ok, result.failed) == (0, 0, 0)
    assert _queued_job_count(store, "fake_batch") == 0


def test_above_threshold_mints_bounded_batch_at_prio_8(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    backlog = {"n": 10_000}  # ceil(10000/2000) = 5, capped at max_jobs (4)
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_source(backlog),))

    result = m.run_materialize_pass(store)

    assert result.claimed == 4
    assert _queued_job_count(store, "fake_batch") == 4
    assert _job_prios(store, "fake_batch") == [8, 8, 8, 8]


def test_mints_fewer_than_max_when_backlog_is_smaller(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    backlog = {"n": m._DEFAULT_BACKLOG_HIGH + 1}  # just above HIGH
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_source(backlog),))

    result = m.run_materialize_pass(store)

    assert result.claimed == 1  # ceil(501/2000) = 1
    assert _queued_job_count(store, "fake_batch") == 1


# ── hysteresis: no re-mint while a batch is live ─────────────────────────


def test_second_tick_with_live_jobs_mints_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    backlog = {"n": 10_000}
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_source(backlog),))

    first = m.run_materialize_pass(store)
    assert first.claimed == 4

    second = m.run_materialize_pass(store)

    assert second.claimed == 0
    assert _queued_job_count(store, "fake_batch") == 4  # unchanged


def test_live_below_cap_mints_only_uncovered_backlog(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr506753 top-up minting: jobs still in flight don't block the next
    mint — with 2 live (each covering up to batch_limit) of a 10k backlog,
    the uncovered 6k mints 2 more (ceil(6000/2000)=3, capped at the live
    ceiling of 4). The old all-or-nothing hysteresis idled the lane until
    the whole batch drained."""
    backlog = {"n": 10_000}
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_source(backlog),))
    clock = _fake_clock(monkeypatch)

    first = m.run_materialize_pass(store)
    assert first.claimed == 4

    # Two of the four drain; two stay live.
    with store.pool.connection() as conn:
        done_ids = [
            int(r[0])
            for r in conn.execute(
                "SELECT ref_id FROM refs WHERE kind = 'job' "
                "AND meta->>'job_type' = 'fake_batch' ORDER BY ref_id LIMIT 2"
            ).fetchall()
        ]
    for rid in done_ids:
        store.add_tag(
            rid,
            Tag.closed("STATUS", "succeeded"),
            set_by="system",
            replace_prefix=True,
        )
    clock["t"] += m._TICK_BUCKET_S  # next cadence tick, a new window

    second = m.run_materialize_pass(store)

    # uncovered = 10000 - 2*2000 = 6000 → ceil = 3, capped at 4-2 live.
    assert second.claimed == 2
    assert m._live_jobs(store, "fake_batch") == 4  # 2 still live + 2 new


def test_live_jobs_fully_covering_backlog_mints_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Top-up never over-mints: live jobs whose combined capacity already
    covers the backlog mint nothing even below the live ceiling."""
    backlog = {"n": 3_000}  # > high(500); one job covers it, four is overkill
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_source(backlog),))
    clock = _fake_clock(monkeypatch)

    first = m.run_materialize_pass(store)
    assert first.claimed == 2  # ceil(3000/2000) = 2
    clock["t"] += m._TICK_BUCKET_S

    second = m.run_materialize_pass(store)

    assert second.claimed == 0  # 2 live × 2000 = 4000 already covers 3000
    assert _queued_job_count(store, "fake_batch") == 2


def test_drained_then_still_above_remints(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    backlog = {"n": 10_000}
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_source(backlog),))
    clock = _fake_clock(monkeypatch)

    first = m.run_materialize_pass(store)
    assert first.claimed == 4

    _set_all_status(store, "fake_batch", "succeeded")  # the batch drained
    clock["t"] += m._TICK_BUCKET_S  # the next cadence tick, a new window

    second = m.run_materialize_pass(store)

    assert second.claimed == 4  # still above threshold → re-mints
    assert _queued_job_count(store, "fake_batch") == 8  # 4 old + 4 new


@pytest.mark.parametrize("status", ["queued", "running"])
@pytest.mark.parametrize(
    ("job_meta", "expected"),
    [
        pytest.param({}, 1, id="missing-params"),
        pytest.param({"params": None}, 1, id="null-params"),
        pytest.param({"params": {}}, 1, id="bulk"),
        pytest.param({"params": {"memory_target": {}}}, 0, id="empty-target"),
        pytest.param({"params": {"memory_target": None}}, 0, id="null-target"),
    ],
)
def test_live_embed_jobs_count_only_bulk_capacity(
    store: Store, status: str, job_meta: dict[str, Any], expected: int
) -> None:
    job = store.insert_ref(
        kind="job",
        slug=None,
        title="Embed capacity",
        meta={"job_type": "embed_batch", **job_meta},
    )
    store.add_tag(job.id, Tag.closed("STATUS", status), set_by="system")

    assert m._live_jobs(store, "embed_batch") == expected
    assert m._live_jobs(store, "embed_batch", statuses=(status,)) == expected


def test_target_key_does_not_change_other_job_type_live_counts(store: Store) -> None:
    _seed_job(store, "fake_batch", params={"memory_target": {}})

    assert m._live_jobs(store, "fake_batch") == 1


@pytest.mark.parametrize("status", ["queued", "running"])
def test_targeted_memory_job_does_not_cover_paper_backlog(
    store: Store, status: str
) -> None:
    """gr563701: two memory chunks cannot cover 1,000 pending paper chunks."""
    paper_id = seed_ref(store)
    with store.tx() as conn:
        conn.execute(
            "INSERT INTO chunks (ref_id, set_by, ord, chunk_kind, text) "
            "SELECT %s, 'system', n, 'paragraph', 'Pending paper paragraph ' || n "
            "FROM generate_series(0, 999) AS n",
            (paper_id,),
        )
    target = _memory(store)
    assert len(target["chunks"]) == 2
    _seed_job(
        store,
        "embed_batch",
        status,
        params={"memory_target": target, "limit": 2},
    )
    source = next(src for src in m._BACKLOG_SOURCES if src.job_type == "embed_batch")

    # 1,000 paper + 2 memory chunks pending; the targeted job covers none of
    # the bulk backlog, so the bulk mint sizes to the whole of it.
    minted = -(-1002 // m._DEFAULT_BATCH_LIMIT)
    assert m._materialize_one(store, source) == minted
    assert _queued_job_count(store, "embed_batch") == minted + 1
    assert m._live_jobs(store, "embed_batch") == minted
    assert m._materialize_one(store, source) == 0


def test_targeted_jobs_do_not_fill_bulk_live_cap(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    for _ in range(m._DEFAULT_MAX_JOBS):
        _seed_job(store, "embed_batch", params={"memory_target": {}, "limit": 2})
    _seed_job(store, "embed_batch")
    source = _fake_source({"n": 10_000}, job_type="embed_batch")

    with caplog.at_level("WARNING", logger="precis.workers.materialize"):
        minted = m._materialize_one(store, source)

    assert minted == m._DEFAULT_MAX_JOBS - 1
    assert m._live_jobs(store, "embed_batch") == m._DEFAULT_MAX_JOBS
    warning = next(r for r in caplog.records if "not draining" in r.message)
    assert "live_jobs=1" in warning.message


# ── failed-job cooldown ──────────────────────────────────────────────────


@pytest.mark.parametrize("bulk_status", [None, "failed", "succeeded"])
@pytest.mark.parametrize("target_status", ["failed", "cancelled", "succeeded"])
def test_targeted_jobs_neither_start_nor_clear_bulk_embed_cooldown(
    store: Store, bulk_status: str | None, target_status: str
) -> None:
    if bulk_status is not None:
        bulk = store.insert_ref(
            kind="job",
            slug=None,
            title="Bulk embedding",
            meta={"job_type": "embed_batch"},
        )
        store.add_tag(bulk.id, Tag.closed("STATUS", bulk_status), set_by="system")
        with store.tx() as conn:
            conn.execute(
                "UPDATE ref_tags SET created_at = now() - interval '1 minute' "
                "WHERE ref_id = %s",
                (bulk.id,),
            )
    target = store.insert_ref(
        kind="job",
        slug=None,
        title="Targeted embedding",
        meta={"job_type": "embed_batch", "params": {"memory_target": {}}},
    )
    store.add_tag(target.id, Tag.closed("STATUS", target_status), set_by="system")

    assert m._in_failed_cooldown(store, "embed_batch") is (bulk_status == "failed")


def test_failed_job_cooldown_suppresses_remint(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    backlog = {"n": 10_000}
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_source(backlog),))

    first = m.run_materialize_pass(store)
    assert first.claimed == 4
    _set_all_status(store, "fake_batch", "failed")  # the batch just failed

    second = m.run_materialize_pass(store)

    assert second.claimed == 0  # cooldown suppresses the re-mint
    assert _queued_job_count(store, "fake_batch") == 4


def test_failed_job_outside_cooldown_remints(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    backlog = {"n": 10_000}
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_source(backlog),))
    clock = _fake_clock(monkeypatch)

    first = m.run_materialize_pass(store)
    assert first.claimed == 4
    _set_all_status(store, "fake_batch", "failed")
    stale = datetime.now(UTC) - timedelta(minutes=m._FAILED_COOLDOWN_MINUTES + 5)
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE ref_tags SET created_at = %s "
            "WHERE tag_id = (SELECT tag_id FROM tags WHERE namespace = 'STATUS' "
            "AND value = 'failed')",
            (stale,),
        )
        conn.commit()
    clock["t"] += m._TICK_BUCKET_S  # the next cadence tick, a new window

    second = m.run_materialize_pass(store)

    assert second.claimed == 4  # cooldown window has passed


# ── concurrent/repeated mint in the same tick bucket dedupes ────────────


def test_repeated_mint_in_same_tick_bucket_dedupes(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manual ``--only materialize`` run landing in the same 300s
    cadence window as another mint (or itself re-run) must NOT double the
    batch — the idem_key's ``tick`` is a deterministic wall-clock bucket,
    not a fresh nonce per call, so the existence check dedupes it."""
    backlog = {"n": 10_000}
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_source(backlog),))
    # Pin both calls to the SAME bucket regardless of real wall-clock drift
    # between them (the test itself takes non-zero time to run).
    _fake_clock(monkeypatch)

    first = m.run_materialize_pass(store)
    second = m.run_materialize_pass(store)

    assert first.claimed == 4
    assert second.claimed == 0  # same bucket → same idem_keys → deduped
    assert _queued_job_count(store, "fake_batch") == 4


# ── env overrides ─────────────────────────────────────────────────────────


def test_backlog_high_and_max_jobs_env_overrides(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_EMBED_BACKLOG_HIGH", "50")
    monkeypatch.setenv("PRECIS_EMBED_BATCH_MAX_JOBS", "2")
    backlog = {"n": 60}  # above the overridden HIGH (50)
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_source(backlog, batch_limit=10),))

    result = m.run_materialize_pass(store)

    # ceil(60/10) = 6, capped at overridden max_jobs (2)
    assert result.claimed == 2
    assert _queued_job_count(store, "fake_batch") == 2


# ── backlog WARNING (poor-man's liveness until §D) ───────────────────────


def test_backlog_above_4x_high_logs_warning(
    store: Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A backlog piled up to 4x HIGH despite mints already in flight is a
    liveness signal (embed_batch not claiming / the embedder unreachable)
    — one WARNING line, not a new alert kind."""
    backlog = {"n": m._DEFAULT_BACKLOG_HIGH * 4 + 1}  # just over 4x HIGH
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_source(backlog),))

    with caplog.at_level("WARNING", logger="precis.workers.materialize"):
        m.run_materialize_pass(store)

    assert any(
        "backlog" in rec.message and "not draining" in rec.message
        for rec in caplog.records
    )


def test_backlog_below_4x_high_is_silent(
    store: Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Just above the mint threshold (HIGH) but well under the 4x
    liveness line — no WARNING, normal churn."""
    backlog = {"n": m._DEFAULT_BACKLOG_HIGH + 1}
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_source(backlog),))

    with caplog.at_level("WARNING", logger="precis.workers.materialize"):
        m.run_materialize_pass(store)

    assert not any("not draining" in rec.message for rec in caplog.records)


def test_backlog_warning_fires_once_per_tick(
    store: Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """One line per tick, not one per something-else — a single
    ``run_materialize_pass`` call over one source logs the WARNING
    exactly once even though the backlog stays far over 4x HIGH."""
    backlog = {"n": m._DEFAULT_BACKLOG_HIGH * 5}
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_source(backlog),))

    with caplog.at_level("WARNING", logger="precis.workers.materialize"):
        m.run_materialize_pass(store)

    warnings = [r for r in caplog.records if "not draining" in r.message]
    assert len(warnings) == 1


# ── SMALL-LLM derived-drain BAND policy (is_band=True) ───────────────────


def test_band_below_low_mints_toward_high(
    store: Store, monkeypatch: pytest.MonkeyPatch, _small_band_env: None
) -> None:
    """Live jobs below LOW with backlog present → top the band up to HIGH."""
    backlog = {"n": 999_999}
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_band_source(backlog),))

    result = m.run_materialize_pass(store)

    assert result.claimed == 5  # high(5) - live(0), backlog can feed all
    assert _queued_derived(store, "classify") == 5
    assert _job_prios(store, "derived_drain") == [8, 8, 8, 8, 8]


def test_band_at_low_mints_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch, _small_band_env: None
) -> None:
    """Hysteresis: live already at/above LOW → no re-mint."""
    backlog = {"n": 999_999}
    _seed_derived(store, "classify", 2)  # == LOW
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_band_source(backlog),))

    result = m.run_materialize_pass(store)

    assert result.claimed == 0
    assert _queued_derived(store, "classify") == 2  # unchanged


def test_band_empty_backlog_mints_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch, _small_band_env: None
) -> None:
    """An empty queue mints nothing even below LOW — no zero-row jobs."""
    backlog = {"n": 0}
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_band_source(backlog),))

    result = m.run_materialize_pass(store)

    assert result.claimed == 0
    assert _queued_derived(store, "classify") == 0


def test_band_backlog_caps_mint_below_high(
    store: Store, monkeypatch: pytest.MonkeyPatch, _small_band_env: None
) -> None:
    """Never mint more jobs than the backlog can feed (ceil(count/limit))."""
    backlog = {"n": 600}  # ceil(600/500) = 2, below HIGH-live (5)
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_band_source(backlog),))

    result = m.run_materialize_pass(store)

    assert result.claimed == 2
    assert _queued_derived(store, "classify") == 2


def test_band_per_source_independent(
    store: Store, monkeypatch: pytest.MonkeyPatch, _small_band_env: None
) -> None:
    """A full classify band does NOT suppress the summarize band — each source
    counts its own live jobs via params_pass (the anti-starvation property)."""
    backlog = {"n": 999_999}
    _seed_derived(store, "classify", 5)  # classify band full (== HIGH)
    monkeypatch.setattr(
        m, "_BACKLOG_SOURCES", (_fake_band_source(backlog, pass_name="llm_summarize"),)
    )

    result = m.run_materialize_pass(store)

    assert result.claimed == 5  # summarize still mints its own band
    assert _queued_derived(store, "llm_summarize") == 5
    assert _queued_derived(store, "classify") == 5  # untouched


def test_band_failed_cooldown_is_per_pass(
    store: Store, monkeypatch: pytest.MonkeyPatch, _small_band_env: None
) -> None:
    """A freshly-failed classify job puts CLASSIFY's band in cooldown but not
    summarize's — failed-cooldown is discriminated by params_pass."""
    backlog = {"n": 999_999}
    _seed_derived(store, "classify", 1, status="failed")  # recent failure

    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_band_source(backlog),))
    assert m.run_materialize_pass(store).claimed == 0  # classify in cooldown

    monkeypatch.setattr(
        m, "_BACKLOG_SOURCES", (_fake_band_source(backlog, pass_name="llm_summarize"),)
    )
    assert m.run_materialize_pass(store).claimed == 5  # summarize unaffected


def test_band_full_but_nothing_running_warns(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    _small_band_env: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Band full of QUEUED jobs that nothing is draining (dead maple /
    target_node misconfig) while backlog remains → the stuck-queue WARNING (the
    band analogue of the high-water liveness signal)."""
    backlog = {"n": 999_999}
    _seed_derived(store, "classify", 5, status="queued")  # band full, 0 running
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_band_source(backlog),))

    with caplog.at_level("WARNING", logger="precis.workers.materialize"):
        result = m.run_materialize_pass(store)

    assert result.claimed == 0  # band full → no mint
    assert any(
        "nothing is draining" in r.message and "classify_band_fake" in r.message
        for r in caplog.records
    )


def test_band_full_and_running_is_silent(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    _small_band_env: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Band full but jobs ARE running (normal steady drain) → no stuck WARNING."""
    backlog = {"n": 999_999}
    _seed_derived(store, "classify", 4, status="queued")
    _seed_derived(store, "classify", 1, status="running")  # something IS draining
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_band_source(backlog),))

    with caplog.at_level("WARNING", logger="precis.workers.materialize"):
        m.run_materialize_pass(store)

    assert not any("nothing is draining" in r.message for r in caplog.records)


def test_band_full_behind_saturated_lane_is_silent(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    _small_band_env: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """gr506754: band full with 0 running FOR THIS PASS while the sibling
    band occupies the whole per-host ``derived_drain`` cap — the lane is
    saturated, not dead: no stuck WARNING and no starved-prio promotion
    (a previously-promoted band reverts to ``_MINT_PRIO``)."""
    backlog = {"n": 999_999}
    # This band's queued rows carry a stale promotion from an earlier
    # genuinely-stuck tick — the saturated lane must revert it.
    _seed_derived(store, "llm_summarize", 5, status="queued", prio=m._STARVED_PRIO)
    # The sibling band holds the whole capped lane on the pinned node
    # (derived_drain max_running default, lease_host = the band's target node).
    _seed_derived(
        store,
        "classify",
        _DRAIN_CAP,
        status="running",
        lease_host="maple",
    )
    monkeypatch.setattr(
        m,
        "_BACKLOG_SOURCES",
        (_fake_band_source(backlog, pass_name="llm_summarize"),),
    )

    with caplog.at_level("WARNING", logger="precis.workers.materialize"):
        m.run_materialize_pass(store)

    assert not any("nothing is draining" in r.message for r in caplog.records)
    assert _derived_prios(store, "llm_summarize", status="queued") == [m._MINT_PRIO] * 5


def test_band_warns_when_lane_has_free_capacity(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    _small_band_env: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Still stuck: the sibling occupies LESS than the type cap — a claim
    of this band would not be cap-blocked yet 0 of it runs."""
    backlog = {"n": 999_999}
    _seed_derived(store, "llm_summarize", 5, status="queued")
    if _DRAIN_CAP > 1:
        _seed_derived(
            store,
            "classify",
            _DRAIN_CAP - 1,
            status="running",
            lease_host="maple",
        )
    monkeypatch.setattr(
        m,
        "_BACKLOG_SOURCES",
        (_fake_band_source(backlog, pass_name="llm_summarize"),),
    )

    with caplog.at_level("WARNING", logger="precis.workers.materialize"):
        m.run_materialize_pass(store)

    assert any("nothing is draining" in r.message for r in caplog.records)
    assert (
        _derived_prios(store, "llm_summarize", status="queued") == [m._STARVED_PRIO] * 5
    )


# ── Finding 5 — dynamic prio nudge for a stuck band ──────────────────────


def test_stuck_band_queued_rows_promoted_to_starved_prio(
    store: Store, monkeypatch: pytest.MonkeyPatch, _small_band_env: None
) -> None:
    """Band full of QUEUED jobs, 0 running (the stuck signature) → the
    band's queued rows are promoted to ``_STARVED_PRIO`` so they win the
    ``claim_executor_jobs`` ``ref_id ASC`` tiebreak over a continuously
    re-minted sibling band (Finding 5)."""
    backlog = {"n": 999_999}
    _seed_derived(store, "classify", 5, status="queued")  # band full, 0 running
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_band_source(backlog),))

    result = m.run_materialize_pass(store)

    assert result.claimed == 0  # still no mint — this is purely a prio nudge
    assert _derived_prios(store, "classify") == [m._STARVED_PRIO] * 5


def test_stuck_band_prio_reverts_once_running(
    store: Store, monkeypatch: pytest.MonkeyPatch, _small_band_env: None
) -> None:
    """A band previously promoted (simulating a prior stuck tick) reverts its
    QUEUED rows to ``_MINT_PRIO`` the moment something is actually running —
    the self-correcting half of Finding 5's fix."""
    backlog = {"n": 999_999}
    _seed_derived(store, "classify", 4, status="queued", prio=m._STARVED_PRIO)
    _seed_derived(store, "classify", 1, status="running")  # something IS draining
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_band_source(backlog),))

    m.run_materialize_pass(store)

    assert _derived_prios(store, "classify", status="queued") == [m._MINT_PRIO] * 4


def test_stuck_band_rebalance_scoped_to_one_band(
    store: Store, monkeypatch: pytest.MonkeyPatch, _small_band_env: None
) -> None:
    """The prio nudge for a stuck classify band leaves the sibling summarize
    band (same job_type, different params.pass) and an unrelated job_type
    (embed_batch) untouched."""
    backlog = {"n": 999_999}
    _seed_derived(store, "classify", 5, status="queued")  # stuck
    _seed_derived(store, "llm_summarize", 5, status="queued")  # sibling band
    with store.pool.connection() as conn:
        embed_ref = store.insert_ref(
            kind="job",
            slug=None,
            title="embed seed",
            meta={"job_type": "embed_batch", "executor": "job_inproc", "params": {}},
            prio=m._MINT_PRIO,
            conn=conn,
        )
        store.add_tag(
            embed_ref.id,
            Tag.closed("STATUS", "queued"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        conn.commit()
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_band_source(backlog),))

    m.run_materialize_pass(store)

    assert _derived_prios(store, "classify") == [m._STARVED_PRIO] * 5
    assert _derived_prios(store, "llm_summarize") == [m._MINT_PRIO] * 5
    assert _job_prios(store, "embed_batch") == [m._MINT_PRIO]


def test_drain_limit_env_scales_mint_capacity(
    store: Store, monkeypatch: pytest.MonkeyPatch, _small_band_env: None
) -> None:
    """PRECIS_SMALL_DRAIN_LIMIT feeds BOTH params.limit and the band's
    per-job capacity math — raising it mints FEWER jobs for the same backlog
    (each job drains more), never a desynced over-mint."""
    monkeypatch.setenv("PRECIS_SMALL_DRAIN_LIMIT", "1000")
    backlog = {"n": 1500}  # ceil(1500/1000) = 2 (was ceil(1500/500)=3 at default)
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_band_source(backlog),))

    result = m.run_materialize_pass(store)

    assert result.claimed == 2
    # and the minted jobs carry the raised per-job limit
    with store.pool.connection() as conn:
        limits = [
            int(r[0])
            for r in conn.execute(
                "SELECT (meta->'params'->>'limit')::int FROM refs "
                "WHERE kind='job' AND meta->>'job_type'='derived_drain' "
                "AND meta->'params'->>'pass'='classify'"
            ).fetchall()
        ]
    assert limits == [1000, 1000]


def test_small_drain_concurrency_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """``params.concurrency`` is minted only from an explicit
    PRECIS_SMALL_DRAIN_CONCURRENCY — unset, the key is absent so the drain
    derives its width from advertised ``resource_slots`` capacity at claim
    time (``derived_drain._derived_concurrency``)."""
    monkeypatch.delenv("PRECIS_SMALL_DRAIN_CONCURRENCY", raising=False)
    params = m._small_drain_params("llm_summarize")(0)
    assert params["pass"] == "llm_summarize"
    assert "concurrency" not in params
    monkeypatch.setenv("PRECIS_SMALL_DRAIN_CONCURRENCY", "9")
    assert m._small_drain_params("llm_summarize")(0)["concurrency"] == 9


def test_small_target_node_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    """Env var (when SET) beats the setting; set-but-empty means unpinned;
    neither gives ``None`` (the bands then skip)."""
    assert m._band_target_node() == "maple"
    assert m._small_drain_params("classify")(0)["target_node"] == "maple"

    monkeypatch.setenv(m._SMALL_TARGET_NODE_ENV, "birch")
    assert m._band_target_node() == "birch"
    assert m._small_drain_params("classify")(0)["target_node"] == "birch"

    monkeypatch.setenv(m._SMALL_TARGET_NODE_ENV, "")
    assert m._band_target_node() == ""
    assert "target_node" not in m._small_drain_params("classify")(0)

    monkeypatch.delenv(m._SMALL_TARGET_NODE_ENV)
    monkeypatch.delenv("PRECIS_GATEWAY_HOST")
    assert m._band_target_node() is None


def test_small_band_without_target_node_skips_and_warns_once(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    _small_band_env: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No env pin and no gateway host: the SMALL bands mint NOTHING (never an
    unpinned job — the SMALL endpoint is loopback-only) and warn once."""
    monkeypatch.delenv("PRECIS_GATEWAY_HOST")
    backlog = {"n": 999_999}
    monkeypatch.setattr(
        m,
        "_BACKLOG_SOURCES",
        (
            _fake_band_source(backlog, pass_name="llm_summarize"),
            _fake_band_source(backlog, pass_name="classify"),
        ),
    )

    with caplog.at_level("WARNING", logger="precis.workers.materialize"):
        r1 = m.run_materialize_pass(store)
        r2 = m.run_materialize_pass(store)

    assert r1.claimed == 0 and r2.claimed == 0
    assert _queued_derived(store, "llm_summarize") == 0
    assert _queued_derived(store, "classify") == 0
    warns = [r for r in caplog.records if "SMALL bands skipped" in r.message]
    assert len(warns) == 1
    assert "cluster.gateway_host" in warns[0].getMessage()


def test_small_band_empty_env_pin_mints_unpinned(
    store: Store, monkeypatch: pytest.MonkeyPatch, _small_band_env: None
) -> None:
    """An explicitly empty target-node env keeps its meaning: mint unpinned
    (and the unset-setting skip does not apply)."""
    monkeypatch.delenv("PRECIS_GATEWAY_HOST")
    monkeypatch.setenv(m._SMALL_TARGET_NODE_ENV, "")
    backlog = {"n": 999_999}
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (_fake_band_source(backlog),))

    assert m.run_materialize_pass(store).claimed > 0
    assert _queued_derived(store, "classify") > 0


def test_band_source_disabled_mints_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch, _small_band_env: None
) -> None:
    """enabled_fn=False (the default-OFF dark-ship gate) → the source is skipped
    entirely regardless of backlog."""
    backlog = {"n": 999_999}
    src = m._BacklogSource(
        name="classify_band_off",
        job_type="derived_drain",
        executor="job_inproc",
        count_fn=lambda _s: backlog["n"],
        batch_limit=500,
        params_fn=lambda limit: {"pass": "classify", "limit": limit},
        enabled_fn=lambda: False,
        is_band=True,
        params_pass="classify",
    )
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (src,))

    assert m.run_materialize_pass(store).claimed == 0
    assert _queued_derived(store, "classify") == 0


def test_backlog_warning_reports_live_jobs_count(
    store: Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The WARNING carries ``live_jobs=N`` so an operator can tell
    "stuck" (0 live — nothing is draining it) from "draining a big
    legacy backlog" (jobs minted and running, just behind) — without
    changing the fire condition (still purely count vs. 4x HIGH)."""
    backlog = {"n": m._DEFAULT_BACKLOG_HIGH * 5}
    src = _fake_source(backlog)
    monkeypatch.setattr(m, "_BACKLOG_SOURCES", (src,))

    with caplog.at_level("WARNING", logger="precis.workers.materialize"):
        first = m.run_materialize_pass(store)

    # First tick mints jobs (backlog above HIGH, nothing live yet) —
    # the WARNING fired on the SAME tick reports 0 live (queued jobs
    # aren't inserted until after the WARNING is logged).
    assert first.claimed > 0
    warning = next(r for r in caplog.records if "not draining" in r.message)
    assert "live_jobs=0" in warning.message

    caplog.clear()
    with caplog.at_level("WARNING", logger="precis.workers.materialize"):
        m.run_materialize_pass(store)

    # Second tick: the first tick's jobs are still queued/live — the
    # WARNING now reports a nonzero live_jobs (draining, not stuck).
    warning = next(r for r in caplog.records if "not draining" in r.message)
    assert "live_jobs=0" not in warning.message


# ── age trigger (gr483036): a sub-high-water backlog that outwaited AGE ──
#
# These exercise the REAL embed ``_BacklogSource`` end to end — real
# ``unembedded_chunk_count`` + ``oldest_unembedded_chunk_at`` over seeded
# chunks — via ``run_materialize_pass`` (both SMALL band sources are
# default-OFF, so the pass reaches only the embed source), unlike the
# synthetic-source sections above which pin policy without a corpus.


def _seed_job(
    store: Store,
    job_type: str,
    status: str = "queued",
    *,
    params: dict[str, Any] | None = None,
) -> None:
    """Insert one job ref at ``status`` directly (no idem_key, so it can't
    interfere with a same-tick mint's dedupe)."""
    with store.pool.connection() as conn:
        ref = store.insert_ref(
            kind="job",
            slug=None,
            title=f"seed {job_type}",
            meta={
                "job_type": job_type,
                "executor": "job_inproc",
                "params": params or {},
            },
            prio=m._MINT_PRIO,
            conn=conn,
        )
        store.add_tag(
            ref.id,
            Tag.closed("STATUS", status),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        conn.commit()


def _seed_chunk_aged(
    store: Store, *, minutes: float, chunk_kind: str = "paragraph"
) -> int:
    """One chunk backdated ``minutes`` into the past — an eligible
    unembedded chunk that has been waiting. Returns its ``chunk_id``."""
    ref_id = seed_ref(store)
    cid = seed_chunk(store, ref_id=ref_id, text="backlog chunk", chunk_kind=chunk_kind)
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE chunks SET created_at = %s WHERE chunk_id = %s",
            (datetime.now(UTC) - timedelta(minutes=minutes), cid),
        )
        conn.commit()
    return cid


def test_age_trigger_mints_one_when_oldest_pending_outwaited(store: Store) -> None:
    """gr483036: one eligible chunk older than
    ``PRECIS_EMBED_BACKLOG_AGE_MINUTES`` (30m default) with the backlog far
    below HIGH still mints ONE ``embed_batch`` — the trickle path the 2h
    watchdog was missing between 4.5h-spaced bulk mints."""
    _seed_chunk_aged(store, minutes=45)

    result = m.run_materialize_pass(store)

    assert result.claimed == 1
    assert _queued_job_count(store, "embed_batch") == 1
    # The live minted job then suppresses any second trickle mint — the
    # same hysteresis the high-water path honours.
    assert m.run_materialize_pass(store).claimed == 0
    assert _queued_job_count(store, "embed_batch") == 1


def test_age_trigger_mints_nothing_for_fresh_backlog(store: Store) -> None:
    """A sub-high backlog whose oldest chunk is younger than the age
    threshold keeps waiting for the high-water — no trickle mint."""
    _seed_chunk_aged(store, minutes=5)

    result = m.run_materialize_pass(store)

    assert result.claimed == 0
    assert _queued_job_count(store, "embed_batch") == 0


def test_age_trigger_mints_nothing_while_embed_batch_live(store: Store) -> None:
    """A queued ``embed_batch`` already covers the stale backlog — the age
    trigger must not pile a second mint on."""
    _seed_chunk_aged(store, minutes=120)
    _seed_job(store, "embed_batch")

    result = m.run_materialize_pass(store)

    assert result.claimed == 0
    assert _queued_job_count(store, "embed_batch") == 1  # only the seed


@pytest.mark.parametrize("status", ["queued", "running"])
def test_age_trigger_mints_despite_targeted_memory_job(
    store: Store, status: str
) -> None:
    _seed_chunk_aged(store, minutes=120)
    target = _memory(store)
    _seed_job(
        store,
        "embed_batch",
        status,
        params={"memory_target": target, "limit": len(target["chunks"])},
    )

    result = m.run_materialize_pass(store)

    assert (result.claimed, result.ok, result.failed) == (1, 1, 0)
    assert _queued_job_count(store, "embed_batch") == 2
    assert m._live_jobs(store, "embed_batch") == 1
    assert m.run_materialize_pass(store).claimed == 0


def test_age_trigger_ignores_skip_kind_chunks(store: Store) -> None:
    """``field``/``references`` chunks are ineligible — an aged skip-kind
    chunk neither counts toward the backlog nor fires the trigger (the
    probe shares ``unembedded_chunk_count``'s predicate)."""
    _seed_chunk_aged(store, minutes=120, chunk_kind="field")

    result = m.run_materialize_pass(store)

    assert result.claimed == 0
    assert _queued_job_count(store, "embed_batch") == 0


def test_age_threshold_env_override(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``PRECIS_EMBED_BACKLOG_AGE_MINUTES`` follows the same env pattern as
    the high-water — ``0`` fires on any waiting backlog."""
    monkeypatch.setenv("PRECIS_EMBED_BACKLOG_AGE_MINUTES", "0")
    _seed_chunk_aged(store, minutes=1)

    assert m.run_materialize_pass(store).claimed == 1


def test_embed_batch_default_limit_stays_short_and_in_sync() -> None:
    """gr622922: an in-line embed_batch job holds the serial rotation for
    its whole run (~4-6 chunks/s), so the minted size and the job's own
    default stay at 500 (~1.5-2 min), not the old 2000 (350-485 s)."""
    from precis.workers.job_types import embed_batch

    assert m._DEFAULT_BATCH_LIMIT == embed_batch._DEFAULT_LIMIT == 500
