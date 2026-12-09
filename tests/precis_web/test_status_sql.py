"""Real-PG regression tests for the Status route's raw SQL.

The route-level tests in ``test_routes.py`` run against the web
``FakeStore``, which does *not* parse SQL — so they monkeypatch
``_backlog_counts`` / ``_recent_passes`` and never exercise the
queries themselves. These two passes log under ``pass='runner'``
(the runner's own logger; ``worker_logs.pass`` is the logger name,
not the handler), so the panels must recover the real pass name from
``payload->>'handler'``. That join only works against real postgres,
hence this file uses the live ``store`` fixture.

See ``docs`` / CLAUDE.md "psycopg % LIKE / fake-store gap".
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from psycopg import sql

from precis.store import Tag
from precis.workers.chunk_keywords import KEYWORDS_VERSION
from precis_web.routes.status import (
    _HOSTS_SQL,
    _automations,
    _background_anomalies,
    _backlog_counts,
    _health_ctx,
    _health_panel,
    _hosts,
    _llm_ops_ctx,
    _recent_passes,
    _services_ctx,
)


def test_hosts_preserves_liveness_and_problem_windows(store: Any) -> None:
    """gr732476: split aggregates retain quiet hosts and exact error counts."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO worker_logs (host, ts, level, message) VALUES "
            "('maple', now(), 'INFO', 'alive'),"
            "('maple', now() - interval '1 hour', 'WARNING', 'warn'),"
            "('maple', now() - interval '2 hours', 'ERROR', 'error'),"
            "('maple', now() - interval '25 hours', 'ERROR', 'old'),"
            "('maple', now(), 'CRITICAL', 'not counted by this panel'),"
            "('birch', now() - interval '2 days', 'INFO', 'quiet'),"
            "('elm', now() - interval '8 days', 'ERROR', 'expired')"
        )
        conn.commit()
    rows = _hosts(store)
    by_host = {row["host"]: row for row in rows}
    assert by_host["maple"]["problems"] == 2
    assert by_host["maple"]["stale"] is False
    assert by_host["birch"]["problems"] == 0
    assert by_host["birch"]["stale"] is True
    assert "elm" not in by_host
    assert rows.index(by_host["maple"]) < rows.index(by_host["birch"])


def test_hosts_has_covering_liveness_and_partial_problem_index_paths(
    store: Any,
) -> None:
    """Check eligibility, not tiny-fixture cost choices, for the actual SQL.

    gr735138: scan-method switches do not select a particular index. The
    bare-ts index can beat host/ts, and host/ts can beat the partial index
    on an empty fixture. Remove competing indexes transactionally instead
    of asserting those cost choices. Rollback restores every index, even
    when EXPLAIN fails; the production query and schema stay unchanged.
    """

    def plan(index: str) -> str:
        with store.pool.connection() as conn:
            with conn.transaction(force_rollback=True):
                indexes = conn.execute(
                    "SELECT indexrelid::regclass::text FROM pg_index "
                    "WHERE indrelid = 'worker_logs'::regclass "
                    "AND NOT indisprimary AND NOT indisunique"
                ).fetchall()
                for (name,) in indexes:
                    if name != index:
                        conn.execute(
                            sql.SQL("DROP INDEX {}").format(sql.Identifier(name))
                        )
                conn.execute("SET LOCAL enable_seqscan = off")
                conn.execute("SET LOCAL enable_bitmapscan = off")
                conn.execute("SET LOCAL enable_indexscan = on")
                conn.execute("SET LOCAL enable_indexonlyscan = on")
                return "\n".join(
                    row[0] for row in conn.execute("EXPLAIN " + _HOSTS_SQL)
                )

    liveness = plan("worker_logs_host_ts_idx")
    assert "Index Only Scan using worker_logs_host_ts_idx" in liveness, liveness
    problems = plan("worker_logs_level_ts_idx")
    assert "worker_logs_level_ts_idx" in problems, problems


def _log_runner_batch(
    store: Any,
    *,
    handler: str,
    ok: int,
    claimed: int,
    failed: int = 0,
    host: str = "maple",
) -> None:
    """Insert one ``pass='runner'`` worker_logs row, as the runner emits."""
    with store.pool.connection() as conn:
        conn.execute(
            """
            INSERT INTO worker_logs (host, pass, level, message, payload)
            VALUES (%s, 'runner', 'INFO', 'worker: batch',
                    jsonb_build_object('handler', %s::text, 'claimed', %s::int,
                                       'ok', %s::int, 'failed', %s::int))
            """,
            (host, handler, claimed, ok, failed),
        )
        conn.commit()


def test_backlog_last_done_reads_handler_not_pass(store: Any) -> None:
    """``last_ts`` comes from ``payload->>'handler'``, not ``pass``, for the
    passes still routed through ``worker_logs`` (``embed`` has its own
    truthful source since gr204324 — see
    ``test_backlog_embed_last_ts_from_chunk_embeddings`` below).

    A productive ``summarize:rake-lemma`` batch logged under ``pass='runner'``
    must still stamp the ``summarize`` backlog row's ``last_ts``. The
    ``chunk_keywords`` row only logged an idle batch → no ``last_ts``.
    """
    _log_runner_batch(store, handler="summarize:rake-lemma", ok=10, claimed=10)
    # An idle (claimed/ok = 0) batch must NOT count as productive.
    _log_runner_batch(store, handler="chunk_keywords", ok=0, claimed=0)

    backlog = _backlog_counts(store)

    assert backlog["summarize"].get("last_ts") is not None
    # chunk_keywords only logged an idle batch → no productive timestamp.
    assert backlog["chunk_keywords"].get("last_ts") is None


def test_backlog_embed_last_ts_from_chunk_embeddings(store: Any) -> None:
    """gr204324: embed dispatches via ``embed_batch`` -> ``job_inproc`` since
    the dispatch refactor, so it never logs a ``payload->>'handler'``
    matching ``'embed'`` under ``pass='runner'`` — the generic join every
    other pass uses can never match, and the check read "last batch never"
    forever even while ``chunk_embeddings`` was actively being written. The
    embed row's ``last_ts`` must instead come straight from
    ``max(chunk_embeddings.created_at)``, which a fresh write moves forward
    with NO ``worker_logs`` row at all."""
    with store.pool.connection() as conn:
        before = conn.execute("SELECT now()").fetchone()[0]
        conn.commit()

    ref = store.insert_ref(kind="memory", slug=None, title="t", meta={})
    with store.pool.connection() as conn:
        row = conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
            "VALUES (%s, 0, 'paragraph', 'x') RETURNING chunk_id",
            (ref.id,),
        ).fetchone()
        assert row is not None
        cid = int(row[0])
        conn.execute(
            "INSERT INTO chunk_embeddings (chunk_id, embedder, status) "
            "VALUES (%s, 'bge-m3', 'ok')",
            (cid,),
        )
        conn.commit()

    backlog = _backlog_counts(store)

    last_ts = backlog["embed"].get("last_ts")
    assert last_ts is not None
    assert last_ts >= before  # tracks the fresh write, not a stale/absent join


def test_backlog_embed_last_ts_is_none_on_an_empty_table(store: Any) -> None:
    """No ``chunk_embeddings`` rows at all → truthfully "never", not a stale
    leftover from the (now-unused) ``worker_logs`` join."""
    # A worker_logs row that would have (wrongly) satisfied the old join must
    # NOT resurrect a last_ts now that the source is chunk_embeddings itself.
    _log_runner_batch(store, handler="embed:bge-m3", ok=32, claimed=32)

    backlog = _backlog_counts(store)

    assert backlog["embed"].get("last_ts") is None


def _seed_kw_chunk(
    store: Any,
    *,
    text: str,
    with_ok_embedding: bool,
    with_current_keywords: bool,
) -> int:
    """Create a keyword-eligible ``memory`` chunk; optionally give it a current
    ``ok`` embedding and/or current keywords. content_sha is copied from the
    chunk so the ``IS NOT DISTINCT FROM`` gates match regardless of triggers.
    The embedding carries a real (zero) vector: the claim — and so the
    ``emb_ready`` backlog predicate — requires ``vector IS NOT NULL``."""
    ref = store.insert_ref(kind="memory", slug=None, title="t", meta={})
    with store.pool.connection() as conn:
        row = conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
            "VALUES (%s, 0, 'paragraph', %s) RETURNING chunk_id",
            (ref.id, text),
        ).fetchone()
        assert row is not None
        cid = int(row[0])
        if with_ok_embedding:
            conn.execute(
                "INSERT INTO chunk_embeddings (chunk_id, embedder, status, vector, content_sha) "
                "VALUES (%s, 'bge-m3', 'ok', %s, "
                "        (SELECT content_sha FROM chunks WHERE chunk_id = %s))",
                (cid, [0.0] * store.embedding_dim(), cid),
            )
        if with_current_keywords:
            conn.execute(
                "UPDATE chunks SET keywords = %s, "
                "keywords_meta = jsonb_build_object("
                "    'version', %s::text, 'content_sha', content_sha) "
                "WHERE chunk_id = %s",
                (["kw1", "kw2"], KEYWORDS_VERSION, cid),
            )
        conn.commit()
    return cid


def test_backlog_keywords_split_pending_vs_blocked(store: Any) -> None:
    """A keyword-eligible chunk missing its ``ok`` embedding is surfaced as
    *blocked* (real backlog waiting on embed), NOT hidden — the bug that let
    chunk_keywords read "100% done" while 71k paper chunks sat behind a stalled
    embed pass. An embedded-but-unkeyworded chunk is *pending*; a fully
    keyworded one is *done*."""
    long = "graphene nanoribbons confine electrons in one dimension; " * 4  # >150
    _seed_kw_chunk(
        store, text=long, with_ok_embedding=False, with_current_keywords=False
    )
    _seed_kw_chunk(
        store, text=long, with_ok_embedding=True, with_current_keywords=False
    )
    _seed_kw_chunk(store, text=long, with_ok_embedding=True, with_current_keywords=True)

    kw = _backlog_counts(store)["chunk_keywords"]

    # All three categories are populated by our seeds (>= on the shared test DB).
    assert kw["blocked"] >= 1  # un-embedded eligible chunk is now visible…
    assert kw["pending"] >= 1  # …distinct from claimable-now work…
    assert kw["done"] >= 1  # …and from completed work.
    assert kw["failed"] == 0  # keywords write in place — no terminal-failed state


def test_recent_passes_surfaces_real_handler_name(store: Any) -> None:
    """The panel shows ``embed`` / ``summarize`` — never the raw ``runner``."""
    _log_runner_batch(store, handler="embed:bge-m3", ok=32, claimed=32)
    _log_runner_batch(store, handler="summarize:rake-lemma", ok=10, claimed=10)
    # Idle batch is filtered out (claimed = 0).
    _log_runner_batch(store, handler="chunk_keywords", ok=0, claimed=0)

    passes = _recent_passes(store)

    names = {p["pass"] for p in passes}
    assert "embed" in names
    assert "summarize" in names
    assert "runner" not in names  # the logger name must never leak through
    assert "chunk_keywords" not in names  # idle batch excluded


def test_failed_passes_groups_by_handler_and_drops_verdict_passes(
    store: Any,
) -> None:
    """The failed-passes panel reports per-handler and excludes the passes
    that overload ``BatchResult.failed`` to mean a *normal verdict*.

    ``schedule`` overloads it to count *skipped* ticks (collision-skip) and
    ``corpus_reconcile`` to count held PDFs *recorded absent* on a host —
    neither is an error, yet a single wedged recurring / partially-mounted
    node logs tens of thousands of "failures" that are pure noise. Real
    handler errors (``embed:bge-m3`` poison chunks) must still surface —
    keyed by the real handler name recovered from ``payload->>'handler'``,
    never the raw ``runner`` logger name.
    """
    _log_runner_batch(store, handler="schedule", ok=0, claimed=2, failed=999)
    _log_runner_batch(store, handler="corpus_reconcile", ok=1, claimed=50, failed=49)
    _log_runner_batch(store, handler="embed:bge-m3", ok=0, claimed=4, failed=3)
    # A clean batch (failed=0) must not appear at all.
    _log_runner_batch(store, handler="chunk_keywords", ok=32, claimed=32, failed=0)

    fails = _background_anomalies(store)["failed_passes"]
    by_handler = {f["handler"]: f for f in fails}

    assert "schedule" not in by_handler  # skip-as-failed noise excluded
    assert "corpus_reconcile" not in by_handler  # absent-as-failed noise excluded
    assert "runner" not in by_handler  # logger name must never leak through
    assert "chunk_keywords" not in by_handler  # failed=0 → not a failure
    assert by_handler["embed:bge-m3"]["failed"] == 3


def test_health_panel_runs_against_real_pg(store: Any) -> None:
    """The Health sub-tab's liveness panel is ``health_digest.health_panel``
    — the same object the agent's ``/health`` read renders. Against real
    PG the panel's live freshness probes and the open-alert count must
    run cleanly (no snapshot yet → ``snapshot_age_hours`` is None)."""
    panel = _health_panel(store)

    assert set(panel) == {
        "computed_at",
        "snapshot_age_hours",
        "checks",
        "open_alerts",
        "open_critical",
        "alerts_note",
    }
    # This fixture store is not a copied database, so alert raises are not
    # logged-only and the panel carries no note (gr8888068).
    assert panel["alerts_note"] is None
    live = [c for c in panel["checks"] if c["live"]]
    assert live  # the _FRESHNESS_CHECKS probes re-ran on this store
    assert all(c["id"].startswith("watchdog:") for c in panel["checks"])


def test_automations_lists_tagged_recurrings_with_produced_artifact(
    store: Any,
) -> None:
    """The Automations panel surfaces recurring (``meta.schedule`` set)
    todos tagged ``automation`` (only), with their subtype, schedule, and
    the most recent ``derived-into`` artifact (cron-folded-into-recurring — folded from the
    retired ``kind='cron'``).

    A plain (untagged) recurring must not appear; the produced-artifact join
    follows the recurring → draft ``derived-into`` edge.
    """
    recurring = store.insert_ref(
        kind="todo",
        slug=None,
        title="compose the morning cast",
        meta={
            "schedule": {"cron": "0 6 * * *", "backfill_missed": False},
            "deliver": {"target": "conv:discord/g/c/t"},
        },
    )
    store.add_tag(recurring.id, Tag.open("automation"), set_by="agent")
    store.add_tag(recurring.id, Tag.open("cast-morning"), set_by="agent")
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO ref_events (ref_id, source, event, payload) "
            "VALUES (%s, 'schedule', 'deliver', %s)",
            (recurring.id, '{"tick": "2026-07-17T06:00"}'),
        )
        conn.commit()
    # A plain (untagged, non-recurring) reminder todo — must be excluded.
    store.insert_ref(kind="todo", slug=None, title="ping me later", meta={})
    # The artifact this recurring produced.
    draft = store.insert_ref(
        kind="draft", slug="morning-cast-ep", title="Morning cast episode"
    )
    store.add_link(
        src_ref_id=recurring.id, dst_ref_id=draft.id, relation="derived-into"
    )

    rows = _automations(store)
    by_id = {r["ref_id"]: r for r in rows}

    assert recurring.id in by_id
    row = by_id[recurring.id]
    assert row["label"] == "cast-morning"
    assert row["recurring"] == "0 6 * * *"
    assert row["fire_count"] == 1
    assert row["produced"] is not None
    assert row["produced"]["ref_id"] == draft.id
    assert row["produced"]["kind"] == "draft"
    # The untagged reminder is not an automation.
    assert all(r["payload"] != "ping me later" for r in rows)


def test_health_panel_live_probe_clears_when_fresh(store: Any) -> None:
    """A recent ``briefing`` pass log clears the ``morning_brief_cast``
    staleness; the live probe reads ``worker_logs.pass``, so a fresh row
    means "alive". (Was the Liveness panel's scheduled-signal test — the
    check verdict now comes from ``health_panel``.)"""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO worker_logs (host, pass, level, message) "
            "VALUES ('maple', 'briefing', 'INFO', 'delivered')"
        )
        conn.commit()

    by_id = {c["id"]: c for c in _health_panel(store)["checks"]}
    assert by_id["watchdog:reading/morning_brief_cast"]["status"] == "ok"


def test_llm_ops_ctx_ignores_stale_override_on_non_steerable_source(store: Any) -> None:
    """Finding 1 (Phase 2 review) — a ``llm.op.<source>`` row left over from
    before an operation was demoted into ``EXCLUDED_OPERATIONS`` (or one
    that was simply never registered) must NOT surface as "effective":
    ``resolve_op()`` only reads the override for a *registered* source, so
    a non-steerable row is dead data the router already ignores. The panel
    must show the default (or "—"), never the stale model."""
    from precis.budget import settings as budget_settings
    from precis.utils.llm import live_config

    # "classify_topics" is excluded (a functional model pin) — simulate a
    # stale override row somehow present under it.
    budget_settings.set_setting(
        store, live_config.op_key("classify_topics"), '{"model": "stale-ghost-model"}'
    )
    try:
        ctx = _llm_ops_ctx(store)
        by_source = {r["source"]: r for r in ctx["rows"]}
        row = by_source["classify_topics"]
        assert row["steerable"] is False
        assert row["override"] is None
        assert "stale-ghost-model" not in row["effective"]
        assert row["effective"] == "—"
    finally:
        budget_settings.clear_setting(store, live_config.op_key("classify_topics"))


# ── §K console v2 (gr162694): next-run, reserve, top_cpu wiring ─────


def test_services_ctx_next_run_cadence_vs_every_cycle_vs_job_executor(
    store: Any,
) -> None:
    """gr162694 #1, end to end through ``_services_ctx``: a cadence-backed
    row (``watch_poll``) shows its lease's wall-clock next fire, a plain
    per-cycle pass (``embed``) shows "every cycle", and a ``job_*``
    executor pass (data-driven, no fixed schedule) shows blank."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO scheduler_leases (name, interval_s, next_fire_at) "
            "VALUES ('watch_poll', 3600, now() + interval '5 minutes')"
        )
        conn.commit()
    ctx = _services_ctx(store, "*")
    rows = {r["name"]: r for cat in ctx["categories"] for r in cat["services"]}
    assert rows["watch_poll"]["next_run"]["text"].startswith("in ")
    assert rows["job_ssh_node"]["next_run"] is None
    assert rows["embed"]["next_run"]["text"] == "every cycle"


def test_services_ctx_reserve_scoped_to_selected_host(store: Any) -> None:
    """gr162694 #4: the reserve banner/form context is scoped to whichever
    host is selected — an unreserved host sees no active reserve."""
    from precis.workers.service_config import set_reserve

    set_reserve(store, "maple", hours=1, actor="ops")
    scoped = _services_ctx(store, "maple")
    assert scoped["reserve"] is not None
    assert scoped["reserve"]["actor"] == "ops"
    other = _services_ctx(store, "birch")
    assert other["reserve"] is None


def test_health_ctx_surfaces_reserve_latest_error_and_top_cpu(store: Any) -> None:
    """gr162694 #2/#4/#5, end to end through ``_health_ctx``: the reserve
    banner, the truncated latest-error line, and the heartbeat's already-
    collected ``top_cpu`` all ride the same per-host strip row."""
    from precis.workers.service_config import set_reserve

    set_reserve(store, "maple", hours=1, actor="ops")
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO host_heartbeat (host, ts, load1, load5, load15, meta) "
            "VALUES ('maple', now(), 1.0, 1.0, 1.0, "
            "        jsonb_build_object('top_cpu', jsonb_build_array("
            "          jsonb_build_object('cmd', 'postgres', 'cpu', 42.0))))"
        )
        conn.execute(
            "INSERT INTO worker_logs (host, pass, level, logger, message) "
            "VALUES ('maple', 'x', 'CRITICAL', 'l', 'disk full')"
        )
        conn.commit()
    ctx = _health_ctx(store, SimpleNamespace(corpus_dirs=[]))
    hb = {h["host"]: h for h in ctx["heartbeats"]}["maple"]
    assert hb["reserve"]["actor"] == "ops"
    assert hb["top_cpu"] == [{"cmd": "postgres", "cpu": 42.0}]
    assert hb["errors_6h"]["latest"]["line"] == "disk full"


def test_health_ctx_surfaces_registry_title_mismatch(store: Any) -> None:
    """gr353804: the Health sub-tab's ``title_mismatch`` metric, end to
    end through ``_health_ctx`` — a live paper whose registry title
    shares no distinctive word with its own chunk 0 counts toward
    ``n_mismatch``, and a paper already carrying the guard's
    ``paper-meta:title-mismatch`` tag counts toward ``n_tagged``."""
    mismatched = store.insert_ref(
        kind="paper",
        slug="mismatch-pa1",
        title="A novel hybrid carbon material for supercapacitor electrodes",
    )
    matched = store.insert_ref(
        kind="paper", slug="matched-pa1", title="Graphene Heterostructure Imaging"
    )
    tagged = store.insert_ref(kind="paper", slug="tagged-pa1", title="")
    with store.tx() as conn:
        conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text) VALUES (%s, 0, "
            "'paragraph', %s)",
            (
                mismatched.id,
                "Supplementary Information about an unrelated ligand-exchange "
                "reaction with corresponding infrared absorption spectra.",
            ),
        )
        conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text) VALUES (%s, 0, "
            "'paragraph', %s)",
            (
                matched.id,
                "Graphene Heterostructure Imaging reveals moire patterns at "
                "twisted bilayer interfaces.",
            ),
        )
        store.add_tag(tagged.id, Tag.open("paper-meta:title-mismatch"), conn=conn)

    ctx = _health_ctx(store, SimpleNamespace(corpus_dirs=[]))
    tm = ctx["title_mismatch"]
    assert tm["n_sampled"] >= 3
    assert tm["n_mismatch"] >= 1
    assert tm["n_tagged"] >= 1


def test_llm_op_stats_bounds_raw_read_and_uses_rollup(store: Any) -> None:
    """gr575088: the stats read bounds llm_call_log to 7 days and takes
    older activity from llm_call_rollup instead of grouping the whole
    table per poll."""
    from uuid import uuid4

    from precis import route_log
    from precis_web.routes.status import _llm_op_stats

    tag = uuid4().hex[:8]
    old_src, new_src = f"opstats-old-{tag}", f"opstats-new-{tag}"
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO llm_call_log (ts, source, model, features) VALUES "
            "(now() - interval '30 days', %s, 'm-old', '{}'),"
            "(now(), %s, 'm-new', '{}')",
            (old_src, new_src),
        )
        conn.commit()
        wm = conn.execute(
            "SELECT date_trunc('hour', now()) - interval '31 days'"
        ).fetchone()[0]
    store.set_setting(route_log._ROLLUP_WATERMARK_KEY, wm.isoformat())
    # Roll far enough that the 30-day-old row lands in a bucket.
    while route_log.rollup(store, hours_budget=744):
        pass

    stats = _llm_op_stats(store)
    assert old_src in stats  # history survives via the rollup bucket
    assert stats[old_src]["calls_7d"] == 0
    assert stats[old_src]["last_seen_model"] == "m-old"
    assert stats[old_src]["last_run"] is not None
    assert new_src in stats
    assert stats[new_src]["calls_7d"] == 1
    assert stats[new_src]["last_seen_model"] == "m-new"
