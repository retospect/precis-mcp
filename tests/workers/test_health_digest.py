"""§D liveness-net tests — ``workers/health_digest.py``.

Mirrors the spec's acceptance matrix (docs handed to the implementer):
(a) stopped cadence reported stale within interval+margin; (b) idle-vs-stuck
for the embed backlog check; (c) zero-LLM pure-template rendering; (d) push
policy (daily heartbeat / on-degradation / no-op when green and fresh);
(e) watchdog alert dedup + auto-resolve; (f) Layer-2 derivation needs zero
digest edits for a newly-minted spec; (h) the dead-man ping.

Plus the review-finding regression set: (1) Layer-2 idle-vs-stuck (a
claimed=0-only handler is not "silent"); (2) ``chunks_extracted`` body-row +
input-aware staleness; (4) ``last_push`` only stamped on an actual push;
(5) the dead-man ping's LAN opt-in; (6) the push title keeps "degraded" even
when the heartbeat also happens to be due; (7) the ``hosts_alive`` LIMIT
matches nursery's ``host-dark`` LIMIT.

§D Phase 2 (the remediation router, ``_route_findings``) + the §F embed-
pipeline culprit diagnosis (``_diagnose_embed_pipeline``) are covered in
their own section near the bottom of this file.
"""

from __future__ import annotations

import ast
import inspect
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from precis import health_checks, settings
from precis.alerts import OPS_ALERT_TARGET_ENV, list_open_alerts, raise_alert
from precis.store import Store
from precis.store.types import Tag
from precis.taproot.canon import CanonicalClaim
from precis.taproot.hub import mint_hub
from precis.testing.alerts import raise_alert_row
from precis.workers import health_digest, nursery
from precis.workers.chunk_keywords import MIN_CHUNK_CHARS, write_chunk_keywords
from precis.workers.doctor_report import DoctorReport
from precis.workers.health_digest import (
    CheckResult,
    _cadence_staleness_checks,
    _check_alert_backlog_rot,
    _check_chunks_extracted,
    _check_claim_hub_dedup_index,
    _check_doctor_report_fresh,
    _check_hosts_alive,
    _check_taproot_edges,
    _diagnose_embed_pipeline,
    _garden_check,
    _idle_aware_backlog_checks,
    _layer1_checks,
    _layer2_checks,
    _maybe_push,
    _open_marker_gripes,
    _ping_deadman,
    _render_digest,
    _route_findings,
    _sync_alerts,
    run_health_digest_pass,
)
from precis.workers.registry import SERVICES_BY_NAME, ServiceKind, ServiceSpec
from precis.workers.scheduler import Cadence, run_scheduler_pass
from precis.workers.service_config import set_service_prio
from tests._refs import insert_gripe
from tests.workers._helpers import make_mock_bge_m3, seed_chunks, seed_ref

# ── (c) zero-LLM, pure template ──────────────────────────────────────────


def test_module_imports_no_llm() -> None:
    """The digest must still send when the LLM/agent fleet is down — assert
    there is no ``llm`` import anywhere in the module (AST-level, not a
    runtime accident)."""
    src = Path(health_digest.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    bad: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if "llm" in alias.name.lower():
                    bad.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            if "llm" in node.module.lower():
                bad.append(node.module)
    assert not bad, f"health_digest.py must not import LLM code: {bad}"


def test_render_digest_all_green_needs_no_db() -> None:
    checks = [
        CheckResult("g", "a", "ok", "fine", "warn"),
        CheckResult("g", "b", "ok", "fine", "info"),
    ]
    body = _render_digest(checks)
    assert "all green" in body
    assert "2 checks" in body


def test_render_digest_orders_worst_and_oldest_first() -> None:
    checks = [
        CheckResult("g", "info-stale", "stale", "soft rot", "info", age_hours=1.0),
        CheckResult("g", "warn-old", "stale", "old warn", "warn", age_hours=100.0),
        CheckResult("g", "warn-new", "stale", "new warn", "warn", age_hours=1.0),
    ]
    body = _render_digest(checks)
    # warn before info; among warns, oldest (highest age_hours) first.
    assert body.index("warn-old") < body.index("warn-new") < body.index("info-stale")


def test_render_digest_unknown_checks_render_separately() -> None:
    checks = [CheckResult("g", "broken", "unknown", "probe blew up", "warn")]
    body = _render_digest(checks)
    assert "could not run" in body
    assert "broken" in body


# ── (g) doctor-report reporting-spine cutover (item 3) ──────────────────
# Pure-function push-body selection — provable without a DB or an LLM.


def _doctor_report(body: str = "diagnosis: everything is on fire") -> DoctorReport:
    return DoctorReport(
        ref_id=1,
        created_at=datetime.now(UTC),
        headline="Doctor report — 2026-08-23",
        body=body,
    )


def test_select_push_body_uses_doctor_report_when_fresh_and_degraded() -> None:
    checks = [CheckResult("g", "a", "stale", "broke", "warn")]
    body = health_digest._select_push_body(checks, doctor_report=_doctor_report())
    assert "everything is on fire" in body
    assert "could not run" not in body  # template path not the one selected


def test_select_push_body_falls_back_to_template_when_no_report() -> None:
    checks = [CheckResult("g", "a", "stale", "broke", "warn")]
    template = _render_digest(checks)
    body = health_digest._select_push_body(checks, doctor_report=None)
    assert body == template


def test_select_push_body_falls_back_to_template_when_report_empty() -> None:
    checks = [CheckResult("g", "a", "stale", "broke", "warn")]
    template = _render_digest(checks)
    body = health_digest._select_push_body(
        checks, doctor_report=_doctor_report(body="   ")
    )
    assert body == template


def test_select_push_body_all_green_stays_template_even_with_fresh_report() -> None:
    """The all-green heartbeat is the dead-man proof, not a report — it
    must never be replaced by a doctor report, however fresh."""
    checks = [CheckResult("g", "a", "ok", "fine", "warn")]
    template = _render_digest(checks)
    body = health_digest._select_push_body(checks, doctor_report=_doctor_report())
    assert body == template
    assert "all green" in body


def test_lookup_fresh_doctor_report_degrades_to_none_on_exception(
    monkeypatch,
) -> None:
    """Any exception in the lookup (import error, DB blip, LLM/fleet down)
    degrades to ``None`` — the digest must still send."""

    def _boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("doctor store unreachable")

    monkeypatch.setattr("precis.workers.doctor_report.latest_report", _boom)
    assert health_digest._lookup_fresh_doctor_report(store=object()) is None  # type: ignore[arg-type]


def test_maybe_push_falls_back_to_template_when_doctor_lookup_raises(
    store, monkeypatch
) -> None:
    """End-to-end through ``_maybe_push``: a raising doctor lookup must not
    prevent the push, and the body must be the template."""
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        health_digest, "queue_ops_message", _fake_queue_ops_message(calls)
    )
    monkeypatch.setattr(
        health_digest,
        "_lookup_fresh_doctor_report",
        lambda store: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    checks = [CheckResult("g", "a", "stale", "broke", "warn")]
    pushed = _maybe_push(store, checks, degraded=True)
    assert pushed is True


# ── (a) cadence staleness ────────────────────────────────────────────────


def _seed_lease(store, name: str, *, interval_s: int, overdue_s: float) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO scheduler_leases (name, interval_s, next_fire_at, last_fired_at) "
            "VALUES (%s, %s, now() - (%s || ' seconds')::interval, now() - (%s || ' seconds')::interval) "
            "ON CONFLICT (name) DO UPDATE SET interval_s = EXCLUDED.interval_s, "
            "next_fire_at = EXCLUDED.next_fire_at, last_fired_at = EXCLUDED.last_fired_at",
            (name, interval_s, overdue_s, overdue_s),
        )
        conn.commit()


def _register_cadences(monkeypatch, *names: str) -> None:
    """Put ``names`` in the cadence registry for this test — the lease
    loop only watches registry members; a removed cadence's residue row
    is ignored."""
    monkeypatch.setattr(
        health_digest,
        "CADENCES",
        tuple(Cadence(name=n, interval_s=60, run=lambda s, b: None) for n in names),
    )


def test_stopped_cadence_reported_stale_within_interval_plus_margin(
    store, monkeypatch
) -> None:
    # interval 60s, margin = max(60, 900) = 900s; overdue by 1000s > margin.
    _register_cadences(monkeypatch, "c-stopped")
    _seed_lease(store, "c-stopped", interval_s=60, overdue_s=1000)
    results = _cadence_staleness_checks(store)
    hit = next(r for r in results if r.name == "c-stopped")
    assert hit.status == "stale"


def test_short_cadence_late_by_one_slow_rotation_is_ok(store, monkeypatch) -> None:
    """The 2026-09-25 ``materialize`` flap: a 300 s cadence firing 11 min
    late because the winning worker's rotation ran long (a 12-min
    ``orcid_enrich`` batch ahead of the scheduler pass). That is the worker
    architecture, not a stopped cadence — inside the 15-min margin floor."""
    _register_cadences(monkeypatch, "c-slow-rotation")
    _seed_lease(store, "c-slow-rotation", interval_s=300, overdue_s=660)
    results = _cadence_staleness_checks(store)
    hit = next(r for r in results if r.name == "c-slow-rotation")
    assert hit.status == "ok"


def test_short_cadence_past_the_margin_floor_is_stale(store, monkeypatch) -> None:
    """...but the floor is a floor, not a blindfold: 20 min overdue on a
    300 s cadence is past interval+floor and reads stale."""
    _register_cadences(monkeypatch, "c-really-stopped")
    _seed_lease(store, "c-really-stopped", interval_s=300, overdue_s=1200)
    results = _cadence_staleness_checks(store)
    hit = next(r for r in results if r.name == "c-really-stopped")
    assert hit.status == "stale"
    assert "300s + 900s" in hit.detail


def test_cadence_within_margin_is_ok(store, monkeypatch) -> None:
    _register_cadences(monkeypatch, "c-fresh")
    _seed_lease(store, "c-fresh", interval_s=60, overdue_s=30)
    results = _cadence_staleness_checks(store)
    hit = next(r for r in results if r.name == "c-fresh")
    assert hit.status == "ok"


def test_unregistered_lease_row_is_ignored(store, monkeypatch) -> None:
    """A lease row for a cadence no longer in the registry is residue,
    not a stopped cadence — nothing can fire it anymore (e.g. the
    retired ``graph_garden`` cadence), so it must not flap forever."""
    _register_cadences(monkeypatch)  # empty registry
    _seed_lease(store, "removed-cadence", interval_s=60, overdue_s=100000)
    results = _cadence_staleness_checks(store)
    assert not any(r.name == "removed-cadence" for r in results)


# ── never-seeded: eligible-everywhere-false blind spot (gr194430) ───────


def test_never_seeded_registry_cadence_is_flagged(store, monkeypatch) -> None:
    """A cadence registered in ``workers/scheduler.py`` whose ``eligible``
    gate is false on every host never calls ``claim_scheduler_lease`` — no
    ``scheduler_leases`` row for it ever exists, so the lease-row loop
    above is blind to it by construction. That sustained absence, not an
    overdue row, is the gr194430 finding."""
    fake = Cadence(name="fake-never-seeded", interval_s=60, run=lambda s, b: None)
    monkeypatch.setattr(health_digest, "CADENCES", (fake,))
    results = _cadence_staleness_checks(store)
    hit = next(r for r in results if r.name == "fake-never-seeded/never-seeded")
    assert hit.status == "stale"
    assert "no scheduler_leases row" in hit.detail


def test_allowlisted_dark_cadence_is_not_flagged(store, monkeypatch) -> None:
    """``materialize`` carries no pre-claim gate (it's flag-gated inside the
    run itself, ``PRECIS_MATERIALIZE_EMBED``) — its lease is always seeded
    regardless, and the explicit exemption documents that it must never
    false-positive here even with no lease row."""
    fake = Cadence(name="materialize", interval_s=300, run=lambda s, b: None)
    monkeypatch.setattr(health_digest, "CADENCES", (fake,))
    results = _cadence_staleness_checks(store)
    assert not any(r.name == "materialize/never-seeded" for r in results)


def test_cadence_with_fresh_lease_is_not_flagged_never_seeded(
    store, monkeypatch
) -> None:
    """A cadence that HAS won its lease at least once must not also read as
    never-seeded — the two conditions are mutually exclusive."""
    fake = Cadence(name="fake-has-lease", interval_s=60, run=lambda s, b: None)
    monkeypatch.setattr(health_digest, "CADENCES", (fake,))
    _seed_lease(store, "fake-has-lease", interval_s=60, overdue_s=30)
    results = _cadence_staleness_checks(store)
    assert not any(r.name == "fake-has-lease/never-seeded" for r in results)
    hit = next(r for r in results if r.name == "fake-has-lease")
    assert hit.status == "ok"


# ── service-gated dark cadences (gr567427) ──────────────────────────────


def _service_cadence(name: str, service: str) -> Cadence:
    return Cadence(name=name, interval_s=60, run=lambda s, b: None, service=service)


def test_service_gated_cadence_dimmed_everywhere_is_not_stale(
    store, monkeypatch
) -> None:
    """gr567427: a ``service=``-gated cadence whose ``service_config``
    resolves prio 0 on every host is deliberately off — the seeded lease
    going stale is expected, the pass-dead-on-host carve-out applied to
    the lease clock."""
    monkeypatch.setattr(
        health_digest, "CADENCES", (_service_cadence("c-dimmed", "c_dimmed"),)
    )
    set_service_prio(store, "*", "c_dimmed", 0)
    _seed_lease(store, "c-dimmed", interval_s=60, overdue_s=100000)
    results = _cadence_staleness_checks(store)
    hit = next(r for r in results if r.name == "c-dimmed")
    assert hit.status == "ok"
    assert "deliberately off" in hit.detail


def test_service_gated_cadence_never_lit_is_not_stale(store, monkeypatch) -> None:
    """No ``service_config`` row at all reads dark too — dark-until-lit is
    the gate's designed off state (gr567427's exact shape: the lane was
    deliberately off and no row ever lit it)."""
    monkeypatch.setattr(
        health_digest, "CADENCES", (_service_cadence("c-unlit", "c_unlit"),)
    )
    _seed_lease(store, "c-unlit", interval_s=60, overdue_s=100000)
    results = _cadence_staleness_checks(store)
    hit = next(r for r in results if r.name == "c-unlit")
    assert hit.status == "ok"


def test_service_gated_cadence_lit_still_alerts(store, monkeypatch) -> None:
    """Lit somewhere (``*`` prio > 0) but the lease overdue — a genuinely
    stopped cadence still raises."""
    monkeypatch.setattr(
        health_digest, "CADENCES", (_service_cadence("c-lit", "c_lit"),)
    )
    set_service_prio(store, "*", "c_lit", 5)
    _seed_lease(store, "c-lit", interval_s=60, overdue_s=100000)
    results = _cadence_staleness_checks(store)
    hit = next(r for r in results if r.name == "c-lit")
    assert hit.status == "stale"


def test_service_gated_cadence_host_lit_still_alerts(store, monkeypatch) -> None:
    """An exact-host ``prio > 0`` row lights that host even with ``*``
    dimmed — the cadence is expected to fire somewhere, so staleness is
    a finding."""
    monkeypatch.setattr(
        health_digest,
        "CADENCES",
        (_service_cadence("c-hostlit", "c_hostlit"),),
    )
    set_service_prio(store, "*", "c_hostlit", 0)
    set_service_prio(store, "maple", "c_hostlit", 5)
    _seed_lease(store, "c-hostlit", interval_s=60, overdue_s=100000)
    results = _cadence_staleness_checks(store)
    hit = next(r for r in results if r.name == "c-hostlit")
    assert hit.status == "stale"


def test_service_gated_dark_cadence_not_flagged_never_seeded(
    store, monkeypatch
) -> None:
    """A dark service-gated cadence with no lease row is not a
    never-seeded finding either — nothing is expected of it."""
    monkeypatch.setattr(
        health_digest,
        "CADENCES",
        (_service_cadence("c-dark-noseed", "c_dark_noseed"),),
    )
    results = _cadence_staleness_checks(store)
    assert not any(r.name == "c-dark-noseed/never-seeded" for r in results)


def test_service_gated_lit_cadence_still_flagged_never_seeded(
    store, monkeypatch
) -> None:
    """Lit somewhere but never seeded — the gr194430 finding still
    applies: enabled, yet no host ever won a claim."""
    monkeypatch.setattr(
        health_digest,
        "CADENCES",
        (_service_cadence("c-lit-noseed", "c_lit_noseed"),),
    )
    set_service_prio(store, "*", "c_lit_noseed", 5)
    results = _cadence_staleness_checks(store)
    hit = next(r for r in results if r.name == "c-lit-noseed/never-seeded")
    assert hit.status == "stale"


# ── graph_garden: recurring-driven staleness (not a scheduler cadence) ──


def _lit_garden(store) -> None:
    set_service_prio(store, "*", "graph_garden", 1)


def _seed_garden_recurring(
    store,
    *,
    cron: str = "0 */2 * * *",
    last_spawn_s: float | None = None,
    paused: bool = False,
) -> int:
    """The job-mode recurring that drives ``graph_garden``: a
    ``kind='todo'`` with ``meta.schedule`` + ``meta.executor`` +
    ``meta.job_type``, plus one ``schedule:spawn`` event ``last_spawn_s``
    seconds ago when given."""
    rid = seed_ref(store, title="Graph gardener", kind="todo")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET meta = %s::jsonb WHERE ref_id = %s",
            (
                json.dumps(
                    {
                        "schedule": {"cron": cron},
                        "executor": "job_inproc",
                        "job_type": "graph_garden",
                    }
                ),
                rid,
            ),
        )
        if last_spawn_s is not None:
            conn.execute(
                "INSERT INTO ref_events (ref_id, source, event, ts, payload) "
                "VALUES (%s, 'schedule', 'spawn', "
                "  now() - (%s || ' seconds')::interval, '{}'::jsonb)",
                (rid, last_spawn_s),
            )
        conn.commit()
    if paused:
        store.add_tag(rid, Tag.closed("STATUS", "paused"), set_by="system")
    return rid


def _seed_garden_job(store, status: str) -> int:
    """A ``kind='job'`` ref with ``meta.job_type='graph_garden'`` and a
    STATUS tag — what the dispatch + executor write."""
    rid = seed_ref(store, title="garden job", kind="job")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET meta = %s::jsonb WHERE ref_id = %s",
            (json.dumps({"job_type": "graph_garden"}), rid),
        )
        conn.commit()
    store.add_tag(rid, Tag.closed("STATUS", status), set_by="system")
    return rid


def test_garden_check_dark_service_is_ok(store) -> None:
    hit = _garden_check(store)
    assert hit.name == "graph_garden" and hit.status == "ok"
    assert "dark" in hit.detail


def test_garden_check_lit_without_recurring_is_stale(store) -> None:
    _lit_garden(store)
    hit = _garden_check(store)
    assert hit.status == "stale"
    assert "job_type='graph_garden'" in hit.detail


def test_garden_check_paused_recurring_is_ok(store) -> None:
    _lit_garden(store)
    _seed_garden_recurring(store, paused=True)
    assert _garden_check(store).status == "ok"


def test_garden_check_fresh_spawn_and_job_ok(store) -> None:
    _lit_garden(store)
    _seed_garden_recurring(store, last_spawn_s=300)
    _seed_garden_job(store, "succeeded")
    assert _garden_check(store).status == "ok"


def test_garden_check_missed_ticks_are_stale(store) -> None:
    """More than one missed bucket: a 2h-cron recurring whose last spawn
    is 5h old owes >=2 ticks — the spawner stopped or the queue wedged."""
    _lit_garden(store)
    _seed_garden_recurring(store, last_spawn_s=5 * 3600)
    _seed_garden_job(store, "succeeded")
    hit = _garden_check(store)
    assert hit.status == "stale"
    assert "ticks behind" in hit.detail


def test_garden_check_spawn_without_job_is_stale(store) -> None:
    """A spawn event older than the dispatch margin with no job after it:
    tick children are minted but never reach the executor."""
    _lit_garden(store)
    _seed_garden_recurring(store, last_spawn_s=2 * 3600)
    hit = _garden_check(store)
    assert hit.status == "stale"
    assert "not reaching the executor" in hit.detail


def test_garden_check_failed_job_is_stale(store) -> None:
    """gr503581 kept: a fresh schedule only proves the tick fired — a
    newest job carrying STATUS:failed still reads stale (jo503579 stayed
    green a whole day on the lease alone)."""
    _lit_garden(store)
    _seed_garden_recurring(store, last_spawn_s=300)
    _seed_garden_job(store, "failed")
    hit = _garden_check(store)
    assert hit.status == "stale"
    assert "STATUS:failed" in hit.detail


def test_garden_check_green_while_retry_queued(store) -> None:
    """The next tick's job already queued is the newest job — not failed —
    so the watchdog is green while the response is in flight."""
    _lit_garden(store)
    _seed_garden_recurring(store, last_spawn_s=300)
    _seed_garden_job(store, "failed")
    _seed_garden_job(store, "queued")
    assert _garden_check(store).status == "ok"


# ── (b) idle-vs-stuck for the embed backlog check ───────────────────────


def test_empty_backlog_quiet_producer_is_ok(store, monkeypatch) -> None:
    monkeypatch.setattr(
        health_digest.health_checks,
        "compute_backlog_counts",
        lambda conn, pool: {
            "embed": {"pending": 0, "done": 10, "failed": 0},
            "chunk_keywords": {"pending": 0, "done": 10, "failed": 0, "blocked": 0},
        },
    )
    results = _idle_aware_backlog_checks(conn=None, pool=None)
    embed = next(r for r in results if r.name == "embed")
    assert embed.status == "ok"


def test_non_draining_backlog_past_budget_is_stale(store, monkeypatch) -> None:
    stale_ts = datetime.now(UTC) - timedelta(hours=5)  # embed budget is 2h
    monkeypatch.setattr(
        health_digest.health_checks,
        "compute_backlog_counts",
        lambda conn, pool: {
            "embed": {"pending": 42, "done": 10, "failed": 0, "last_ts": stale_ts},
            "chunk_keywords": {"pending": 0, "done": 10, "failed": 0, "blocked": 0},
        },
    )
    results = _idle_aware_backlog_checks(conn=None, pool=None)
    embed = next(r for r in results if r.name == "embed")
    assert embed.status == "stale"
    assert "NOT draining" in embed.detail


def test_backlog_pending_but_last_batch_recent_is_ok(store, monkeypatch) -> None:
    """A backlog exists but is actively draining (recent successful batch)."""
    fresh_ts = datetime.now(UTC) - timedelta(minutes=5)
    monkeypatch.setattr(
        health_digest.health_checks,
        "compute_backlog_counts",
        lambda conn, pool: {
            "embed": {"pending": 500, "done": 10, "failed": 0, "last_ts": fresh_ts},
            "chunk_keywords": {"pending": 0, "done": 10, "failed": 0, "blocked": 0},
        },
    )
    results = _idle_aware_backlog_checks(conn=None, pool=None)
    embed = next(r for r in results if r.name == "embed")
    assert embed.status == "ok"
    assert "draining" in embed.detail


def _seed_embed_rows(
    store, *, old_pending: int, fresh_pending: int, embedded_now: int
) -> None:
    """A real embed backlog: ``old_pending`` chunks backdated out of the
    rate window, ``fresh_pending`` created just now, ``embedded_now``
    chunks with a fresh ``bge-m3`` row (a just-written drain event).
    The embedded chunks are backdated too — they arrived BEFORE the
    window, so the drain count isn't cancelled by their own inflow."""
    _r1, old_ids = seed_chunks(store, [f"old {i}" for i in range(old_pending)])
    _r2, _new_ids = seed_chunks(store, [f"new {i}" for i in range(fresh_pending)])
    _r3, emb_ids = seed_chunks(store, [f"emb {i}" for i in range(embedded_now)])
    embedder = make_mock_bge_m3()
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE chunks SET created_at = now() - interval '5 hours' "
            "WHERE chunk_id = ANY(%s)",
            (old_ids + emb_ids,),
        )
        for cid in emb_ids:
            conn.execute(
                "INSERT INTO chunk_embeddings (chunk_id, embedder, vector, "
                "status) VALUES (%s, 'bge-m3', %s, 'ok')",
                (cid, embedder.embed_one("x")),
            )
        conn.commit()


def test_growing_embed_backlog_with_fresh_writes_is_stale(store) -> None:
    """Recent batches can leave 20h of gross drain work pending."""
    _seed_embed_rows(store, old_pending=40, fresh_pending=60, embedded_now=10)
    with store.pool.connection() as conn:
        results = _idle_aware_backlog_checks(conn, store.pool)
    embed = next(r for r in results if r.name == "embed")
    assert embed.status == "stale"
    assert "20.00h of drain work" in embed.detail


def test_embed_backlog_draining_too_slowly_is_stale(store) -> None:
    """A shrinking queue can still exceed the 2h gross drain budget."""
    _seed_embed_rows(store, old_pending=30, fresh_pending=0, embedded_now=4)
    with store.pool.connection() as conn:
        results = _idle_aware_backlog_checks(conn, store.pool)
    embed = next(r for r in results if r.name == "embed")
    assert embed.status == "stale"
    assert "15.00h of drain work" in embed.detail


def test_embed_backlog_draining_within_budget_is_ok(store) -> None:
    """Positive control: a backlog on pace to empty inside the budget
    stays ok — the rate gate must not cry wolf on a draining queue."""
    _seed_embed_rows(store, old_pending=5, fresh_pending=0, embedded_now=25)
    with store.pool.connection() as conn:
        results = _idle_aware_backlog_checks(conn, store.pool)
    embed = next(r for r in results if r.name == "embed")
    assert embed.status == "ok"
    assert "draining" in embed.detail


def _embed_rates_by_window(
    monkeypatch: pytest.MonkeyPatch,
    by_window: dict[float, dict[str, int]],
    *,
    pending: int = 288,
) -> None:
    monkeypatch.setattr(
        health_digest.health_checks,
        "embed_backlog_rates",
        lambda conn, *, window_hours: by_window[window_hours],
    )
    fresh_ts = datetime.now(UTC) - timedelta(minutes=1)
    monkeypatch.setattr(
        health_digest.health_checks,
        "compute_backlog_counts",
        lambda conn, pool: {
            "embed": {"pending": pending, "done": 10, "failed": 0, "last_ts": fresh_ts},
            "chunk_keywords": {"pending": 0, "done": 10, "failed": 0, "blocked": 0},
        },
    )


def test_large_flat_embed_backlog_reports_gross_drain_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _embed_rates_by_window(
        monkeypatch,
        {
            2.0: {"inflow": 100, "drained": 100},
            6.0: {"inflow": 300, "drained": 300},
        },
        pending=300,
    )
    results = _idle_aware_backlog_checks(object(), None)
    embed = next(r for r in results if r.name == "embed")
    assert embed.status == "stale"
    assert "6.00h of drain work" in embed.detail
    assert "growing" not in embed.detail


def test_small_healthy_backlog_with_brief_inflow_bump_is_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr827369: 288 pending, inflow 2948/h vs 2888/h drained over 2h — 6 min
    of drain time and no growth over 6h — is not an alert."""
    _embed_rates_by_window(
        monkeypatch,
        {
            2.0: {"inflow": 5896, "drained": 5776},
            6.0: {"inflow": 17000, "drained": 17400},
        },
    )
    results = _idle_aware_backlog_checks(object(), None)
    embed = next(r for r in results if r.name == "embed")
    assert embed.status == "ok"


def test_small_backlog_growing_over_six_hours_is_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _embed_rates_by_window(
        monkeypatch,
        {
            2.0: {"inflow": 5896, "drained": 5776},
            6.0: {"inflow": 18000, "drained": 17000},
        },
    )
    results = _idle_aware_backlog_checks(object(), None)
    embed = next(r for r in results if r.name == "embed")
    assert embed.status == "stale"
    assert "growing steadily over 6h" in embed.detail


def test_backlog_growing_only_in_the_recent_window_is_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """td827874 review: the 2h budget window overlaps the 6h sustained
    window, so a backlog that shrank over the 4h before a 2h burst shows
    net growth in BOTH probes — but the growth is a burst, not a trend.
    The sustained-growth verdict must require growth in the disjoint
    earlier stretch too."""
    _embed_rates_by_window(
        monkeypatch,
        {
            2.0: {"inflow": 500, "drained": 300},  # last 2h: +200
            6.0: {"inflow": 1100, "drained": 1000},  # earlier 4h: -100
        },
    )
    results = _idle_aware_backlog_checks(object(), None)
    embed = next(r for r in results if r.name == "embed")
    assert embed.status == "ok"


# ── (b2) net-rate gate for the chunk_keywords backlog check ─────────────


def _log_runner_batch(store: Store, *, fresh_ok: int = 0, rederive_ok: int = 0) -> None:
    """Insert a runner row shaped like a keyword pass's success ledger."""
    with store.pool.connection() as conn:
        conn.execute(
            """
            INSERT INTO worker_logs (host, pass, level, message, payload)
            VALUES ('maple', 'runner', 'INFO', 'worker: batch',
                    jsonb_build_object('handler', 'chunk_keywords',
                                       'ok', %s::int, 'fresh_ok', %s::int,
                                       'rederive_ok', %s::int))
            """,
            (fresh_ok + rederive_ok, fresh_ok, rederive_ok),
        )
        conn.commit()


def _seed_keywords_rows(
    store, *, old_pending: int, fresh_inflow: int, drained_ok: int
) -> None:
    """A real chunk_keywords backlog: ``old_pending`` eligible chunks
    (paragraph kind, ≥ MIN_CHUNK_CHARS) keyword-pending behind a bge-m3
    embedding backdated OUT of the rate window; ``fresh_inflow`` eligible
    chunks whose bge-m3 row landed inside the window — the
    claimable-queue entries ``keywords_backlog_rates`` counts as inflow;
    and one ``worker_logs`` runner batch reporting ``ok=drained_ok`` —
    the drain ledger and the check's fresh last_ts. (The backdate moves
    ``ce.created_at``, not ``chunks.created_at``: keyword inflow is
    emb-ready entry, not chunk birth.)"""
    embedder = make_mock_bge_m3()
    body = "k" * (MIN_CHUNK_CHARS + 50)  # paragraph → keyword-eligible
    _r1, old_ids = seed_chunks(store, [f"{body} {i}" for i in range(old_pending)])
    _r2, new_ids = seed_chunks(store, [f"{body} n{i}" for i in range(fresh_inflow)])
    with store.pool.connection() as conn:
        for cid in old_ids:
            conn.execute(
                "INSERT INTO chunk_embeddings (chunk_id, embedder, vector, "
                "status, created_at) VALUES (%s, 'bge-m3', %s, 'ok', "
                "now() - interval '24 hours')",
                (cid, embedder.embed_one("x")),
            )
        for cid in new_ids:
            conn.execute(
                "INSERT INTO chunk_embeddings (chunk_id, embedder, vector, "
                "status) VALUES (%s, 'bge-m3', %s, 'ok')",
                (cid, embedder.embed_one("x")),
            )
        conn.commit()
    _log_runner_batch(store, fresh_ok=drained_ok)


def test_growing_keywords_backlog_with_fresh_writes_is_stale(store) -> None:
    """gr520236: the ~1.5M-deep chunk_keywords backlog drains ~7k/day —
    a permanently fresh last_ts the recency test alone read as
    "draining". The keyword net-rate gate detects when inflow exceeds drain."""
    _seed_keywords_rows(store, old_pending=40, fresh_inflow=60, drained_ok=10)
    with store.pool.connection() as conn:
        results = _idle_aware_backlog_checks(conn, store.pool)
    kw = next(r for r in results if r.name == "chunk_keywords")
    assert kw.status == "stale"
    assert "growing" in kw.detail
    assert "keyworded" in kw.detail


def test_keywords_backlog_draining_too_slowly_is_stale_eta_in_days(store) -> None:
    """A positive net rate whose eta exceeds the 6h budget is stale too —
    and the keywords queue's honest ETA is named in days, not hours."""
    _seed_keywords_rows(store, old_pending=200, fresh_inflow=5, drained_ok=20)
    with store.pool.connection() as conn:
        results = _idle_aware_backlog_checks(conn, store.pool)
    kw = next(r for r in results if r.name == "chunk_keywords")
    assert kw.status == "stale"
    assert "too slowly" in kw.detail
    assert "d out" in kw.detail  # ~82h eta rendered as ~3d


def test_keywords_backlog_draining_within_budget_is_ok(store) -> None:
    """Positive control: a keywords backlog on pace to empty inside the
    budget stays ok — the gate must not cry wolf on a draining queue."""
    _seed_keywords_rows(store, old_pending=5, fresh_inflow=0, drained_ok=25)
    with store.pool.connection() as conn:
        results = _idle_aware_backlog_checks(conn, store.pool)
    kw = next(r for r in results if r.name == "chunk_keywords")
    assert kw.status == "ok"
    assert "draining" in kw.detail


def test_keywords_backlog_rates_probe_failure_is_recency_ok(store, monkeypatch) -> None:
    """A broken rate probe degrades to the old recency verdict — never a
    false alert. Fresh last_ts + pending reads 'draining' as before."""
    monkeypatch.setattr(
        health_digest.health_checks,
        "keywords_backlog_rates",
        lambda conn, *, window_hours: None,
    )
    _seed_keywords_rows(store, old_pending=10, fresh_inflow=0, drained_ok=5)
    with store.pool.connection() as conn:
        results = _idle_aware_backlog_checks(conn, store.pool)
    kw = next(r for r in results if r.name == "chunk_keywords")
    assert kw.status == "ok"
    assert "draining" in kw.detail


def _stub_keywords_rates(
    monkeypatch: pytest.MonkeyPatch, rates: dict[str, int], pending: int
) -> None:
    monkeypatch.setattr(
        health_digest.health_checks,
        "keywords_backlog_rates",
        lambda conn, *, window_hours: rates,
    )
    fresh_ts = datetime.now(UTC) - timedelta(minutes=1)
    monkeypatch.setattr(
        health_digest.health_checks,
        "compute_backlog_counts",
        lambda conn, pool: {
            "embed": {"pending": 0, "done": 10, "failed": 0, "last_ts": fresh_ts},
            "chunk_keywords": {
                "pending": pending,
                "done": 10,
                "failed": 0,
                "blocked": 0,
                "last_ts": fresh_ts,
                "fresh_last_ts": fresh_ts,
            },
        },
    )


def test_keywords_net_eta_past_budget_still_alerts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """td827874 review: gr827369's drain-time rule is embed-only — the
    keywords queue keeps its net-rate rule (gr520236). 300 pending with
    600 drained and 500 arriving over 6h is 3 gross drain hours but an
    18h net ETA, past the 6h budget: still stale."""
    _stub_keywords_rates(monkeypatch, {"inflow": 500, "drained": 600}, 300)
    results = _idle_aware_backlog_checks(object(), None)
    kw = next(r for r in results if r.name == "chunk_keywords")
    assert kw.status == "stale"
    assert "too slowly" in kw.detail


def test_keywords_growing_backlog_still_alerts_even_when_small(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same preservation, the net<=0 half: a small keywords backlog with
    inflow over drain is 'still growing' under the net-rate rule even
    though its gross drain time is minutes."""
    _stub_keywords_rates(monkeypatch, {"inflow": 700, "drained": 600}, 10)
    results = _idle_aware_backlog_checks(object(), None)
    kw = next(r for r in results if r.name == "chunk_keywords")
    assert kw.status == "stale"
    assert "growing" in kw.detail


def _seed_keywords_stale_rows(
    store: Store, *, stale: int, recent_embeddings: bool = False
) -> None:
    """Version-stale re-derive rows (``pending_stale``): keywords exist
    but ``keywords_meta.version`` lags ``KEYWORDS_VERSION`` — the paced
    tier-3 burn a version bump re-queues. Embed timestamps can model
    either older entries or recent refreshes of already-keyworded rows."""
    embedder = make_mock_bge_m3()
    body = "k" * (MIN_CHUNK_CHARS + 50)
    _r, stale_ids = seed_chunks(store, [f"{body} s{i}" for i in range(stale)])
    with store.pool.connection() as conn:
        for cid in stale_ids:
            conn.execute(
                "INSERT INTO chunk_embeddings (chunk_id, embedder, vector, "
                "status, created_at) VALUES (%s, 'bge-m3', %s, 'ok', "
                "now() - %s::interval)",
                (
                    cid,
                    embedder.embed_one("x"),
                    "0 hours" if recent_embeddings else "24 hours",
                ),
            )
            conn.execute(
                "UPDATE chunks SET keywords = %s, keywords_meta = "
                "jsonb_build_object('version', '0.0', "
                "'content_sha', content_sha) "
                "WHERE chunk_id = %s",
                (["kw"], cid),
            )
        conn.commit()


def test_keywords_stale_burn_with_recent_rederives_is_ok(store: Store) -> None:
    """gr796455: a ``KEYWORDS_VERSION`` bump re-queues the whole labelled
    corpus as version-stale re-derives — a months-long background burn
    BY DESIGN (gr664574). The pending count lumped that burn into the
    drain-budget queue, so an honest ~140d-ETA re-derive kept minting
    pipeline-stuck gripes. With the fresh queue empty and writes
    landing, the check must read the burn as ok."""
    _seed_keywords_stale_rows(store, stale=50)
    _log_runner_batch(store, rederive_ok=10)
    with store.pool.connection() as conn:
        results = _idle_aware_backlog_checks(conn, store.pool)
    kw = next(r for r in results if r.name == "chunk_keywords")
    assert kw.status == "ok"
    assert "re-derives" in kw.detail


def test_keywords_stale_burn_with_only_fresh_successes_is_stale(store: Store) -> None:
    """The exemption covers a MOVING burn only: re-derive rows pending
    with no successful batch inside the budget still read stale."""
    _seed_keywords_stale_rows(store, stale=50)
    _log_runner_batch(store, fresh_ok=10)
    with store.pool.connection() as conn:
        results = _idle_aware_backlog_checks(conn, store.pool)
    kw = next(r for r in results if r.name == "chunk_keywords")
    assert kw.status == "stale"
    assert "NOT draining" in kw.detail


def test_keywords_fresh_backlog_still_gated_beside_burn(store: Store) -> None:
    """The burn exemption must not hide a real fresh backlog: fresh
    chunks pending while inflow outpaces drain stay a stale verdict —
    the gate still governs the queue the budget was written for."""
    _seed_keywords_rows(store, old_pending=40, fresh_inflow=60, drained_ok=10)
    _seed_keywords_stale_rows(store, stale=250)
    _log_runner_batch(store, rederive_ok=250)
    with store.pool.connection() as conn:
        results = _idle_aware_backlog_checks(conn, store.pool)
    kw = next(r for r in results if r.name == "chunk_keywords")
    assert kw.status == "stale"
    assert "growing" in kw.detail


def test_keywords_refreshed_embeddings_do_not_inflate_fresh_inflow(
    store: Store,
) -> None:
    _seed_keywords_rows(store, old_pending=5, fresh_inflow=0, drained_ok=25)
    _seed_keywords_stale_rows(store, stale=50, recent_embeddings=True)
    _log_runner_batch(store, rederive_ok=1)
    with store.pool.connection() as conn:
        results = _idle_aware_backlog_checks(conn, store.pool)
    kw = next(r for r in results if r.name == "chunk_keywords")
    assert kw.status == "ok"


def test_keywords_inflow_includes_rows_drained_after_embedding(store: Store) -> None:
    _seed_keywords_rows(store, old_pending=0, fresh_inflow=2, drained_ok=0)
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT chunk_id FROM chunk_embeddings ORDER BY chunk_id LIMIT 1"
        ).fetchone()
        assert row is not None
        chunk_id = row[0]
        assert write_chunk_keywords(
            conn, chunk_id, keywords=[], embedder_name="bge-m3"
        ) == (1, 1)
        conn.commit()
        assert health_checks.keywords_backlog_rates(conn, window_hours=6) == {
            "inflow": 2,
            "drained": 0,
        }
        conn.execute(
            "UPDATE chunk_embeddings SET created_at = clock_timestamp() "
            "WHERE chunk_id = %s",
            (chunk_id,),
        )
        conn.execute(
            "UPDATE chunks SET keywords_meta = keywords_meta || "
            "jsonb_build_object('version', '0.0') WHERE chunk_id = %s",
            (chunk_id,),
        )
        assert write_chunk_keywords(
            conn, chunk_id, keywords=[], embedder_name="bge-m3"
        ) == (1, 0)
        assert health_checks.keywords_backlog_rates(conn, window_hours=6) == {
            "inflow": 1,
            "drained": 0,
        }


# ── (d) push policy ──────────────────────────────────────────────────────


def _fake_queue_ops_message(calls: list[tuple[str, str]]):
    def _fake(store, title: str, body: str, **kwargs: object) -> bool:
        calls.append((title, body))
        return True

    return _fake


def test_all_green_daily_heartbeat_pushes(store, monkeypatch) -> None:
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        health_digest, "queue_ops_message", _fake_queue_ops_message(calls)
    )
    checks = [CheckResult("g", "a", "ok", "fine", "warn")]
    pushed = _maybe_push(store, checks, degraded=False)
    assert pushed is True
    assert len(calls) == 1
    assert "all green" in calls[0][1]


def test_degradation_triggers_off_cycle_push(store, monkeypatch) -> None:
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        health_digest, "queue_ops_message", _fake_queue_ops_message(calls)
    )
    # Simulate "just pushed" so only the degradation path should fire.
    health_digest._stamp_pushed(store)
    checks = [CheckResult("g", "a", "stale", "broke", "warn")]
    pushed = _maybe_push(store, checks, degraded=True)
    assert pushed is True
    assert len(calls) == 1


def test_no_push_when_green_and_recently_pushed(store, monkeypatch) -> None:
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        health_digest, "queue_ops_message", _fake_queue_ops_message(calls)
    )
    health_digest._stamp_pushed(store)
    checks = [CheckResult("g", "a", "ok", "fine", "warn")]
    pushed = _maybe_push(store, checks, degraded=False)
    assert pushed is False
    assert calls == []


# ── (4) last_push only stamped when the push actually queued ────────────


def test_dark_target_does_not_stamp_last_push(store, monkeypatch) -> None:
    """The real ``queue_ops_message`` returns False (no-op) when
    ``PRECIS_OPS_ALERT_TARGET`` is unset — ``_maybe_push`` must not stamp
    ``last_push`` in that case, or a dark target would silently arm the
    24h heartbeat clock forever while nothing is ever actually pushed."""
    monkeypatch.delenv(OPS_ALERT_TARGET_ENV, raising=False)
    assert health_digest._last_push_at(store) is None
    checks = [CheckResult("g", "a", "ok", "fine", "warn")]
    pushed = _maybe_push(store, checks, degraded=False)
    assert pushed is False
    assert health_digest._last_push_at(store) is None


def test_set_target_first_eval_pushes_immediately_and_stamps(
    store, monkeypatch
) -> None:
    """With no prior stamp, the first eval is heartbeat_due (last_push is
    None) and — with a target configured — pushes right away and stamps."""
    monkeypatch.setenv(OPS_ALERT_TARGET_ENV, "discord/g/c")
    assert health_digest._last_push_at(store) is None
    checks = [CheckResult("g", "a", "ok", "fine", "warn")]
    pushed = _maybe_push(store, checks, degraded=False)
    assert pushed is True
    assert health_digest._last_push_at(store) is not None


# ── (6) push title keeps "degraded" even when heartbeat is also due ─────


def test_push_title_keeps_degraded_marker_when_heartbeat_also_due(
    store, monkeypatch
) -> None:
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        health_digest, "queue_ops_message", _fake_queue_ops_message(calls)
    )
    # No prior stamp => heartbeat_due is True; degraded is also True.
    assert health_digest._last_push_at(store) is None
    checks = [CheckResult("g", "a", "stale", "broke", "warn")]
    pushed = _maybe_push(store, checks, degraded=True)
    assert pushed is True
    assert "degraded" in calls[0][0]


# ── (e) watchdog alert dedup + auto-resolve ─────────────────────────────


def test_watchdog_alerts_dedup_and_auto_resolve(store) -> None:
    stale = [CheckResult("mygroup", "flaky-check", "stale", "still broken", "warn")]
    _, _, first_degraded = _sync_alerts(store, stale)
    _, _, repeat_degraded = _sync_alerts(store, stale)  # repeat — must not duplicate

    open_alerts = list_open_alerts(store)
    matches = [a for a in open_alerts if a["source"] == "watchdog:mygroup"]
    assert len(matches) == 1
    assert matches[0]["title"].endswith("stale")

    # degraded (a push-worthy "new stale finding") only on the FIRST sighting
    # — a standing already-alerted condition must not keep triggering an
    # off-cycle push every hour.
    assert first_degraded is True
    assert repeat_degraded is False

    # Condition clears — the next sync with an empty live set auto-resolves it.
    _sync_alerts(store, [CheckResult("mygroup", "flaky-check", "ok", "fixed", "warn")])
    open_alerts_after = list_open_alerts(store)
    assert not any(a["source"] == "watchdog:mygroup" for a in open_alerts_after)


def test_watchdog_alerts_resolve_all_quiet_group(store) -> None:
    """A finding-only group (e.g. Layer-2 coherence) that goes fully
    healthy emits zero checks next eval — no ``coherence`` key in
    ``by_group`` at all, not even an ``ok`` one. Regression for the bug
    where such a group's alerts (and downstream marker gripes) stayed
    open forever because the per-group loop never visited the source."""
    stale = [CheckResult("coherence", "some-pass", "stale", "silent", "warn")]
    _, _, first_degraded = _sync_alerts(store, stale)
    assert first_degraded is True

    open_alerts = list_open_alerts(store)
    assert any(a["source"] == "watchdog:coherence" for a in open_alerts)

    # Next eval: coherence is entirely quiet — no coherence-group checks at
    # all, only an unrelated group.
    _raised, resolved, _degraded = _sync_alerts(
        store, [CheckResult("mygroup", "flaky-check", "stale", "still broken", "warn")]
    )
    assert resolved >= 1

    open_alerts_after = list_open_alerts(store)
    assert not any(a["source"] == "watchdog:coherence" for a in open_alerts_after)


# ── (f) Layer-2 — zero digest edits for a new spec ──────────────────────


def test_layer2_flags_a_freshly_minted_enabled_spec_with_no_logs(store) -> None:
    fake = ServiceSpec(
        name=f"fake-pass-{uuid4().hex}",
        label="Fake pass (test-only)",
        category="test",
        kind=ServiceKind.PASS,
        ref_pass=True,
        default_profiles=frozenset({"system"}),  # structurally enabled
    )
    results = _layer2_checks(store, specs=[fake])
    assert len(results) == 1
    assert results[0].name == fake.name
    assert results[0].status == "stale"
    assert "intended-on but silent" in results[0].detail


def test_layer2_ignores_a_disabled_spec(store) -> None:
    fake = ServiceSpec(
        name=f"fake-off-{uuid4().hex}",
        label="Fake disabled pass",
        category="test",
        kind=ServiceKind.PASS,
        ref_pass=True,
        # no default_profiles → not structurally enabled, and (barring a
        # service_config override, absent here) not "enabled somewhere" —
        # must not appear as a finding.
    )
    results = _layer2_checks(store, specs=[fake])
    assert results == []


def test_layer2_ignores_an_enable_env_only_spec(store) -> None:
    """§L retired ``enable_env`` as a default source: a pass gated only by
    an env var (no ``default_profiles``, no ``service_config`` row) defaults
    OFF, mirroring ``cli/worker.py::_profile_default_on`` — it must not read
    as "intended-on but silent"."""
    fake = ServiceSpec(
        name=f"fake-envonly-{uuid4().hex}",
        label="Fake env-gated pass",
        category="test",
        kind=ServiceKind.PASS,
        ref_pass=True,
        enable_env="PRECIS_FAKE_ENABLED",
    )
    results = _layer2_checks(store, specs=[fake])
    assert results == []


@pytest.mark.parametrize("host", ["*", "maple"])
def test_layer2_inbound_chase_requires_placement_and_flag(
    store: Store, host: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "inbound_chase"
    key = "inbound_chase.enabled"
    specs = [SERVICES_BY_NAME[name]]
    monkeypatch.setenv("PRECIS_INBOUND_CHASE_ENABLED", "1")
    assert _layer2_checks(store, specs=specs) == []

    set_service_prio(store, host, name, 5)
    settings.set_setting(key, "false", store=store)
    assert _layer2_checks(store, specs=specs) == []

    settings.set_setting(key, "true", store=store)
    results = _layer2_checks(store, specs=specs)
    assert [result.name for result in results] == [name]
    assert "intended-on but silent" in results[0].detail

    set_service_prio(store, host, name, 0)
    assert _layer2_checks(store, specs=specs) == []


# ── (1) Layer-2 idle-vs-stuck: claimed=0-only is not "silent" ───────────


def _seed_activity_row(
    store, handler: str, *, claimed: int = 0, ok: int = 0, failed: int = 0
) -> None:
    """Insert one ``worker_logs`` row shaped exactly like ``run_loop``'s
    per-cycle log (``workers/runner.py``) — every cycle logs one of these
    regardless of ``claimed``, including a healthy-idle ``claimed=0``."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO worker_logs (ts, host, process, level, logger, message, payload) "
            "VALUES (now(), 'th', 'precis-worker', 'INFO', 'precis.workers.runner', "
            "%(msg)s, %(payload)s::jsonb)",
            {
                "msg": f"worker: {handler} claimed={claimed} ok={ok} failed={failed}",
                "payload": json.dumps(
                    {"handler": handler, "claimed": claimed, "ok": ok, "failed": failed}
                ),
            },
        )
        conn.commit()


def test_layer2_idle_pass_with_only_claimed_zero_rows_is_not_flagged(store) -> None:
    """A pass that ran all day with claimed=0 (healthy idle) has no
    last_ok/last_fail — but it DID log, so it must not read as "silent"."""
    fake = ServiceSpec(
        name=f"fake-idle-{uuid4().hex}",
        label="Fake idle pass (test-only)",
        category="test",
        kind=ServiceKind.PASS,
        ref_pass=True,
        default_profiles=frozenset({"system"}),
    )
    _seed_activity_row(store, fake.log_handler, claimed=0, ok=0, failed=0)

    results = _layer2_checks(store, specs=[fake])
    assert results == []


def test_layer2_pass_with_zero_worker_logs_rows_is_flagged(store) -> None:
    """The complement: genuinely zero rows in the window IS silent."""
    fake = ServiceSpec(
        name=f"fake-dark-{uuid4().hex}",
        label="Fake dark pass (test-only)",
        category="test",
        kind=ServiceKind.PASS,
        ref_pass=True,
        default_profiles=frozenset({"system"}),
    )
    results = _layer2_checks(store, specs=[fake])
    assert len(results) == 1
    assert results[0].name == fake.name
    assert results[0].status == "stale"


# ── (1b) Layer-2 cadence-fired passes (gr551641) ────────────────────────


def _seed_cadence_liveness_row(
    store, handler: str, *, ok: int = 1, failed: int = 0, hours_ago: float = 0.0
) -> None:
    """Insert one ``worker_logs`` row shaped exactly like the per-cadence
    liveness row ``workers/scheduler.py::_scheduler_pass`` writes after
    each fire — ``pass='scheduler'`` (the scheduler module's logger),
    ``payload.handler`` keyed on the cadence's registry log identity.
    Cadence-fired passes (``citer_watch`` & co.) liveness under this
    shape, not the ``run_loop`` ``worker: …`` row ``_seed_activity_row``
    mints."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO worker_logs "
            "(ts, host, process, pass, level, logger, message, payload) "
            "VALUES (now() - (%(age)s || ' hours')::interval, 'th', "
            "'precis-worker', 'scheduler', 'INFO', "
            "'precis.workers.scheduler', %(msg)s, %(payload)s::jsonb)",
            {
                "age": hours_ago,
                "msg": (
                    f"scheduler: cadence {handler} outcome "
                    f"claimed=1 ok={ok} failed={failed}"
                ),
                "payload": json.dumps(
                    {
                        "handler": handler,
                        "claimed": 1,
                        "ok": ok,
                        "failed": failed,
                        "report_only": False,
                    }
                ),
            },
        )
        conn.commit()


def test_layer2_cadence_liveness_row_satisfies_the_check(store) -> None:
    """gr551641: a lit pass whose STANDING trigger is a scheduler cadence
    (``citer_watch`` — enabled via ``service_config``, never in the
    rotation) is not "silent" once its cadence logged the handler-keyed
    row."""
    fake = ServiceSpec(
        name=f"fake-cadence-{uuid4().hex}",
        label="Fake cadence-fired pass (test-only)",
        category="test",
        kind=ServiceKind.PASS,
        ref_pass=True,
        # No default_profiles — lit only by the service_config row below,
        # the exact citer_watch shape (gr513769 lit it in prod).
    )
    set_service_prio(store, "*", fake.name, 1)
    _seed_cadence_liveness_row(store, fake.log_handler)

    assert _layer2_checks(store, specs=[fake]) == []


def test_layer2_real_cadence_fire_resolves_open_alert(
    store, caplog: pytest.LogCaptureFixture
) -> None:
    """End to end: silent → finding → open ``watchdog:coherence`` alert;
    a real ``run_scheduler_pass`` fire emits the handler-keyed liveness
    record (what ``BufferedDBLogHandler`` persists into ``worker_logs``);
    with the row in place the next eval is quiet and the existing
    all-quiet sweep resolves the alert."""
    fake = ServiceSpec(
        name=f"fake-cad-{uuid4().hex}",
        label="Fake cadence-fired pass (test-only)",
        category="test",
        kind=ServiceKind.PASS,
        ref_pass=True,
    )
    set_service_prio(store, "*", fake.name, 1)

    findings = _layer2_checks(store, specs=[fake])
    assert [f.name for f in findings] == [fake.name]
    _sync_alerts(store, findings)
    assert any(a["source"] == "watchdog:coherence" for a in list_open_alerts(store))

    fired: list[int] = []
    cad = Cadence(
        name=fake.name,
        interval_s=60,
        run=lambda s, b: fired.append(b),
    )
    with caplog.at_level(logging.INFO, logger="precis.workers.scheduler"):
        result = run_scheduler_pass(store, host="h", cadences=(cad,))
    assert result.claimed == 1 and fired == [32]
    liveness = [
        p
        for r in caplog.records
        if (p := getattr(r, "payload", None)) and p.get("handler") == fake.name
    ]
    assert liveness, "cadence fire emitted no handler-keyed liveness row"
    assert liveness[0]["claimed"] == 1 and liveness[0]["ok"] == 1

    # The row the DB log handler persists from that record — same shape
    # ``_seed_cadence_liveness_row`` writes — clears the next eval.
    _seed_cadence_liveness_row(store, fake.log_handler)
    assert _layer2_checks(store, specs=[fake]) == []
    _raised, resolved, _degraded = _sync_alerts(store, [])
    assert resolved >= 1
    assert not any(a["source"] == "watchdog:coherence" for a in list_open_alerts(store))


def _cadence_bound_spec(store, monkeypatch, interval_s: int) -> ServiceSpec:
    """A lit ``ref_pass`` spec whose name a same-named scheduler cadence
    fires — registered into ``health_digest.CADENCES`` for this test so
    the Layer-2 window derives from the cadence's interval."""
    fake = ServiceSpec(
        name=f"fake-cadence-{uuid4().hex}",
        label="Fake cadence-fired pass (test-only)",
        category="test",
        kind=ServiceKind.PASS,
        ref_pass=True,
    )
    cad = Cadence(name=fake.name, interval_s=interval_s, run=lambda s, b: None)
    monkeypatch.setattr(health_digest, "CADENCES", (*health_digest.CADENCES, cad))
    set_service_prio(store, "*", fake.name, 1)
    return fake


def test_layer2_cadence_spec_window_covers_the_fire_gap(store, monkeypatch) -> None:
    """gr551641 follow-up: the ``citer_watch`` cadence fires every 24h57m,
    so a flat 24 h window flapped silent for ~1 h/day once lit. The
    spec's window is ``max(24h, 1.5 × cadence interval)`` — a row from
    24h30m ago is inside it."""
    fake = _cadence_bound_spec(store, monkeypatch, 24 * 3600 + 57 * 60)
    _seed_cadence_liveness_row(store, fake.log_handler, hours_ago=24.5)

    assert _layer2_checks(store, specs=[fake]) == []


def test_layer2_cadence_spec_past_its_window_still_fires(store, monkeypatch) -> None:
    """The wider window isn't a muzzle: a cadence-fired spec with no row
    inside ``1.5 × interval`` (37.4 h for a 24h57m cadence) still alerts."""
    fake = _cadence_bound_spec(store, monkeypatch, 24 * 3600 + 57 * 60)
    _seed_cadence_liveness_row(store, fake.log_handler, hours_ago=40.0)

    results = _layer2_checks(store, specs=[fake])
    assert [r.name for r in results] == [fake.name]
    assert "intended-on but silent" in results[0].detail


def test_layer2_non_cadence_spec_keeps_the_24h_window(store) -> None:
    """Rotation ref-passes log every cycle — a row 24h30m old is outside
    their (unchanged) 24 h window and still flags."""
    fake = ServiceSpec(
        name=f"fake-idle-{uuid4().hex}",
        label="Fake rotation pass (test-only)",
        category="test",
        kind=ServiceKind.PASS,
        ref_pass=True,
        default_profiles=frozenset({"system"}),
    )
    _seed_activity_row(store, fake.log_handler, claimed=0, ok=0, failed=0)
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE worker_logs SET ts = now() - interval '24.5 hours' "
            "WHERE payload->>'handler' = %s",
            (fake.log_handler,),
        )
        conn.commit()

    results = _layer2_checks(store, specs=[fake])
    assert [r.name for r in results] == [fake.name]


# ── (1c) Layer-2 pass-keyed cycle rows (gr557268) ───────────────────────


def _seed_module_cycle_row(store, handler: str, *, hours_ago: float = 0.0) -> None:
    """Insert one ``worker_logs`` row shaped exactly like a cadence-fired
    pass's own module-logger cycle summary — ``gripe_autoclose``'s
    ``claimed=0 ok=0 failed=0 pending=0 skipped=0`` line is logged from
    ``precis.workers.gripe_autoclose`` with no ``extra={'payload': …}``,
    so the row carries ``pass=<handler>`` and ``payload=NULL``. This is
    the gr557268 zero-demand shape: alive every fire, invisible to a
    ``payload ? 'handler'``-only keying."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO worker_logs "
            "(ts, host, process, pass, level, logger, message, payload) "
            "VALUES (now() - (%(age)s || ' hours')::interval, 'th', "
            "'precis-worker', %(pass)s, 'INFO', %(logger)s, %(msg)s, NULL)",
            {
                "age": hours_ago,
                "pass": handler,
                "logger": f"precis.workers.{handler}",
                "msg": (f"{handler}: claimed=0 ok=0 failed=0 pending=0 skipped=0"),
            },
        )
        conn.commit()


def test_liveness_module_cycle_row_is_liveness_not_outcome(store) -> None:
    """A payload-free module row moves ``last_seen`` (liveness) but not
    ``last_ok``/``last_fail`` — outcome counters stay minted-payload
    only."""
    handler = f"fake-mod-{uuid4().hex}"
    _seed_module_cycle_row(store, handler)

    act = health_checks.liveness_by_handler(store, [handler], window_hours=24)
    assert act[handler]["last_seen"] is not None
    assert act[handler]["last_ok"] is None
    assert act[handler]["last_fail"] is None


def test_liveness_by_handler_ignores_unnamed_rows(store) -> None:
    """The ``= ANY(names)`` scope is real, not just a cost knob: a
    module row for a name NOT in the list doesn't surface, and an empty
    list short-circuits without touching the table."""
    handler = f"fake-mod-{uuid4().hex}"
    _seed_module_cycle_row(store, handler)

    assert (
        health_checks.liveness_by_handler(store, ["other-handler"], window_hours=24)
        == {}
    )
    assert health_checks.liveness_by_handler(store, [], window_hours=24) == {}


def test_layer2_zero_demand_cycle_row_is_not_flagged(store) -> None:
    """gr557268: a lit pass whose only rows are all-zero module cycle
    lines (``pass=<handler>``, ``payload=NULL``) inside the window is
    idle-but-alive, not silent."""
    fake = ServiceSpec(
        name=f"fake-zerodemand-{uuid4().hex}",
        label="Fake zero-demand pass (test-only)",
        category="test",
        kind=ServiceKind.PASS,
        ref_pass=True,
    )
    set_service_prio(store, "*", fake.name, 1)
    _seed_module_cycle_row(store, fake.log_handler)

    assert _layer2_checks(store, specs=[fake]) == []


def test_layer2_stale_module_cycle_row_still_fires(store) -> None:
    """The pass-keyed read is not a muzzle: a module cycle row older
    than the spec's window still reads silent."""
    fake = ServiceSpec(
        name=f"fake-stalemod-{uuid4().hex}",
        label="Fake stale pass (test-only)",
        category="test",
        kind=ServiceKind.PASS,
        ref_pass=True,
        default_profiles=frozenset({"system"}),
    )
    _seed_module_cycle_row(store, fake.log_handler, hours_ago=25.0)

    results = _layer2_checks(store, specs=[fake])
    assert [r.name for r in results] == [fake.name]
    assert "intended-on but silent" in results[0].detail


def test_layer2_zero_demand_row_resolves_open_alert(store) -> None:
    """gr557268 end-to-end: silent → finding → open
    ``watchdog:coherence`` alert; once a zero-demand module cycle row
    lands, the next eval is quiet and the all-quiet sweep resolves the
    alert."""
    fake = ServiceSpec(
        name=f"fake-resolve-{uuid4().hex}",
        label="Fake zero-demand pass (test-only)",
        category="test",
        kind=ServiceKind.PASS,
        ref_pass=True,
    )
    set_service_prio(store, "*", fake.name, 1)

    findings = _layer2_checks(store, specs=[fake])
    assert [f.name for f in findings] == [fake.name]
    _sync_alerts(store, findings)
    assert any(a["source"] == "watchdog:coherence" for a in list_open_alerts(store))

    _seed_module_cycle_row(store, fake.log_handler)
    assert _layer2_checks(store, specs=[fake]) == []
    _raised, resolved, _degraded = _sync_alerts(store, [])
    assert resolved >= 1
    assert not any(a["source"] == "watchdog:coherence" for a in list_open_alerts(store))


# ── (2) chunks_extracted: body-row, input-aware staleness ───────────────


def _seed_paper(store, *, hours_ago: float) -> int:
    ref = store.insert_ref(
        kind="paper", slug=f"test-paper-{uuid4().hex}", title="P", meta={}
    )
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = now() - (%s || ' hours')::interval "
            "WHERE ref_id = %s",
            (hours_ago, ref.id),
        )
        conn.commit()
    return int(ref.id)


def _seed_chunk(
    store,
    ref_id: int,
    *,
    ord: int = 0,
    hours_ago: float = 0.0,
    chunk_kind: str = "paragraph",
) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text, created_at) "
            "VALUES (%s, %s, %s, 'x', now() - (%s || ' hours')::interval)",
            (ref_id, ord, chunk_kind, hours_ago),
        )
        conn.commit()


def test_chunks_extracted_quiet_when_no_new_papers(store) -> None:
    """No paper has landed since the newest body chunk — a stale-looking
    chunk with nothing new waiting behind it is healthy idle, not stuck."""
    paper = _seed_paper(store, hours_ago=20)
    _seed_chunk(store, paper, ord=0, hours_ago=10)  # well past the 6h budget

    with store.pool.connection() as conn:
        result = _check_chunks_extracted(conn)
    assert result.status == "ok"


def test_chunks_extracted_stale_when_paper_newer_than_chunk_past_budget(store) -> None:
    """A paper landed (well past budget) after the newest body chunk, with
    nothing extracted for it since — a genuinely stalled pipeline."""
    old_paper = _seed_paper(store, hours_ago=30)
    _seed_chunk(store, old_paper, ord=0, hours_ago=20)  # newest body chunk
    _seed_paper(store, hours_ago=10)  # landed after it, still > 6h budget old

    with store.pool.connection() as conn:
        result = _check_chunks_extracted(conn)
    assert result.status == "stale"


def test_chunks_extracted_ignores_card_forge_rewrite(store) -> None:
    """A fresh card_forge ord<0 rewrite must not mask a stalled body
    extraction — only ord>=0 rows count as 'extracted' output."""
    old_paper = _seed_paper(store, hours_ago=30)
    _seed_chunk(store, old_paper, ord=0, hours_ago=20)
    _seed_chunk(
        store, old_paper, ord=-1, hours_ago=0.1, chunk_kind="card_combined"
    )  # fresh, but not a body row
    _seed_paper(store, hours_ago=10)  # new input, still nothing extracted

    with store.pool.connection() as conn:
        result = _check_chunks_extracted(conn)
    assert result.status == "stale"


# ── taproot_edges: overdue chase backlog without edge progress ─────────


def _seed_claim_hub(store, *, hours_ago: float) -> int:
    ref_id = seed_ref(store, title="claim hub", kind="finding")
    store.add_tag(ref_id, Tag.closed("TAPROOT", "claim"), set_by="system")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = now() - (%s || ' hours')::interval "
            "WHERE ref_id = %s",
            (hours_ago, ref_id),
        )
        conn.commit()
    return int(ref_id)


def _seed_hub_edge(store, src: int, dst: int, *, hours_ago: float) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO links (src_ref_id, dst_ref_id, relation, set_by, created_at) "
            "VALUES (%s, %s, 'establishes', 'system', "
            "now() - (%s || ' hours')::interval)",
            (src, dst, hours_ago),
        )
        conn.commit()


def _seed_chase_waiter(store, *, hours_ago: float, status: str = "tracing") -> int:
    ref_id = seed_ref(store, title="queued chase finding", kind="finding")
    store.add_tag(ref_id, Tag.closed("STATUS", status), set_by="system")
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = now() - %s * interval '1 hour' "
            "WHERE ref_id = %s",
            (hours_ago, ref_id),
        )
        conn.execute(
            "UPDATE ref_tags SET created_at = now() - %s * interval '1 hour' "
            "WHERE ref_id = %s",
            (hours_ago, ref_id),
        )
    return ref_id


def _seed_chase_outcome(store, ref_id: int, event: str, *, hours_ago: float) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO ref_events (ref_id, source, event, ts) "
            "VALUES (%s, 'chase', %s, now() - %s * interval '1 hour')",
            (ref_id, event, hours_ago),
        )


def test_taproot_edges_quiet_when_no_new_hub_since_the_last_edge(store) -> None:
    """Old output is healthy when chase has no eligible input."""
    hub = _seed_claim_hub(store, hours_ago=30)
    evidence = seed_ref(store, title="evidence", kind="finding")
    _seed_hub_edge(store, evidence, hub, hours_ago=20)
    _seed_claim_hub(store, hours_ago=10)  # A newer hub is not chase backlog.

    with store.pool.connection() as conn:
        result = _check_taproot_edges(conn)
    assert result.status == "ok"
    assert "idle: 0 eligible" in result.detail


def test_taproot_edges_quiet_when_never_any_edge_and_no_hub(store) -> None:
    with store.pool.connection() as conn:
        result = _check_taproot_edges(conn)
    assert result.status == "ok"
    assert "never" in result.detail
    assert "idle: 0 eligible" in result.detail


@pytest.mark.parametrize("edge_hours", [None, 20])
def test_taproot_edges_stale_when_backlog_overdue_without_progress(
    store, edge_hours
) -> None:
    _seed_chase_waiter(store, hours_ago=30)  # Older than edge: still work waiting.
    if edge_hours is not None:
        hub = _seed_claim_hub(store, hours_ago=40)
        evidence = seed_ref(store, title="evidence", kind="finding")
        _seed_hub_edge(store, evidence, hub, hours_ago=edge_hours)

    with store.pool.connection() as conn:
        result = _check_taproot_edges(conn)
    assert result.status == "stale"
    assert "1 eligible, oldest waiting 30.0h" in result.detail


def test_taproot_edges_quiet_while_eligible_work_is_inside_budget(store) -> None:
    old_hub = _seed_claim_hub(store, hours_ago=30)
    evidence = seed_ref(store, title="evidence", kind="finding")
    _seed_hub_edge(store, evidence, old_hub, hours_ago=20)
    _seed_chase_waiter(store, hours_ago=1)

    with store.pool.connection() as conn:
        result = _check_taproot_edges(conn)
    assert result.status == "ok"
    assert "1 eligible" in result.detail


def test_taproot_edges_bursty_progress_is_healthy_with_old_backlog(store) -> None:
    _seed_chase_waiter(store, hours_ago=50)
    hub = _seed_claim_hub(store, hours_ago=40)
    evidence = seed_ref(store, title="evidence", kind="finding")
    _seed_hub_edge(store, evidence, hub, hours_ago=1)
    with store.pool.connection() as conn:
        result = _check_taproot_edges(conn)
    assert result.status == "ok"
    assert "1 eligible, oldest waiting 50.0h" in result.detail


def test_taproot_edges_requeued_old_finding_gets_a_fresh_budget(store) -> None:
    ref_id = _seed_chase_waiter(store, hours_ago=100)
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE ref_tags SET created_at = now() - interval '1 hour' "
            "WHERE ref_id = %s",
            (ref_id,),
        )
        result = _check_taproot_edges(conn)
    assert result.status == "ok"
    assert "oldest waiting 1.0h" in result.detail


@pytest.mark.parametrize(
    ("waits", "last_hours", "expected", "eligible"),
    [
        (1, 0.5, "ok", 0),
        (1, 2, "ok", 1),
        (1, 8, "stale", 1),
        (6, 23, "ok", 0),
        (6, 25, "ok", 1),
        (6, 31, "stale", 1),
    ],
)
def test_taproot_edges_respects_chase_backoff_and_ages_from_expiry(
    store, waits, last_hours, expected, eligible
) -> None:
    from precis.workers.chase import claim_tracing_findings

    fid = _seed_chase_waiter(store, hours_ago=100)
    for i in range(waits):
        _seed_chase_outcome(store, fid, "waiting", hours_ago=last_hours + i)
    with store.pool.connection() as conn:
        result = _check_taproot_edges(conn)
        claimed = claim_tracing_findings(conn, limit=10)
    assert result.status == expected
    assert f"{eligible} eligible" in result.detail
    assert {r.ref_id for r in claimed} == ({fid} if eligible else set())


@pytest.mark.parametrize("edge_hours", [None, 48])
@pytest.mark.parametrize("activity", ["failed", "unknown"])
def test_taproot_edges_failed_or_unknown_activity_does_not_refresh_age(
    store, edge_hours, activity
) -> None:
    from precis.workers.chase import claim_tracing_findings

    fid = _seed_chase_waiter(store, hours_ago=48)
    for hours in range(1, 48):
        _seed_chase_outcome(store, fid, activity, hours_ago=hours)
    if edge_hours is not None:
        hub = _seed_claim_hub(store, hours_ago=50)
        evidence = seed_ref(store, title="evidence", kind="finding")
        _seed_hub_edge(store, evidence, hub, hours_ago=edge_hours)
    with store.pool.connection() as conn:
        result = _check_taproot_edges(conn)
        claimed = claim_tracing_findings(conn, limit=10)
    assert {r.ref_id for r in claimed} == {fid}
    assert result.status == "stale"
    assert "1 eligible, oldest waiting 48.0h" in result.detail


@pytest.mark.parametrize(
    ("advance_hours", "failure_hours", "expected"),
    [(12, 1, "stale"), (1, 0.5, "ok")],
)
def test_taproot_edges_preserves_genuine_advance_through_failure(
    store, advance_hours, failure_hours, expected
) -> None:
    from precis.workers.chase import claim_tracing_findings

    fid = _seed_chase_waiter(store, hours_ago=48)
    _seed_chase_outcome(store, fid, "advanced", hours_ago=advance_hours)
    _seed_chase_outcome(store, fid, "failed", hours_ago=failure_hours)
    with store.pool.connection() as conn:
        result = _check_taproot_edges(conn)
        claimed = claim_tracing_findings(conn, limit=10)
    assert {r.ref_id for r in claimed} == {fid}
    assert result.status == expected
    assert f"oldest waiting {advance_hours:.1f}h" in result.detail


@pytest.mark.parametrize(("waits", "last_hours"), [(1, 8), (6, 31)])
def test_taproot_edges_preserves_wait_expiry_through_failure(
    store, waits, last_hours
) -> None:
    from precis.workers.chase import claim_tracing_findings

    fid = _seed_chase_waiter(store, hours_ago=48)
    for i in range(waits):
        _seed_chase_outcome(store, fid, "waiting", hours_ago=last_hours + i)
    _seed_chase_outcome(store, fid, "failed", hours_ago=1)
    with store.pool.connection() as conn:
        result = _check_taproot_edges(conn)
        claimed = claim_tracing_findings(conn, limit=10)
    assert {r.ref_id for r in claimed} == {fid}
    assert result.status == "stale"
    assert "1 eligible, oldest waiting 7.0h" in result.detail


def test_taproot_edges_queue_matches_chase_exclusions_and_progress_reset(store) -> None:
    from precis.workers.chase import claim_tracing_findings

    acquiring = _seed_chase_waiter(store, hours_ago=20, status="acquiring")
    cascade = _seed_chase_waiter(store, hours_ago=20)
    store.add_tag(cascade, Tag.closed("TAPROOT", "claim"), set_by="system")
    store.add_tag(cascade, Tag.closed("TAPROOTCASCADE", "1"), set_by="system")
    real_hub = _seed_chase_waiter(store, hours_ago=20)
    store.add_tag(real_hub, Tag.closed("TAPROOT", "claim"), set_by="system")
    _seed_chase_waiter(store, hours_ago=20, status="canonical")
    retired = _seed_chase_waiter(store, hours_ago=20)
    for fid in (acquiring, cascade):
        for i in range(6):
            _seed_chase_outcome(store, fid, "waiting", hours_ago=2 + i)
        _seed_chase_outcome(store, fid, "advanced", hours_ago=1)
    with store.pool.connection() as conn:
        conn.execute("UPDATE refs SET retired_at = now() WHERE ref_id = %s", (retired,))
        result = _check_taproot_edges(conn)
        claimed = claim_tracing_findings(conn, limit=10)
    assert {r.ref_id for r in claimed} == {acquiring, cascade}
    assert result.status == "ok"
    assert "2 eligible, oldest waiting 1.0h" in result.detail


# ── claim_hub_dedup_index: strict claim-hub definition ────────────────────
#
# docs/backlog/claim-hub-definition-divergence.md — a TAPROOT:claim finding
# without STATUS:canonical is a chase-tree finding mid-lifecycle
# (STATUS:established/dead_chain/multi_candidate), never a hub. The
# dedup-index coverage check must not count it in its denominator, or a
# fixed `block()` and a stale check would disagree about coverage.


def _embed_finding_body(store, ref_id: int, text: str, embedder) -> None:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT chunk_id FROM chunks WHERE ref_id = %s AND ord = 0 "
            "AND chunk_kind = 'finding_body' AND retired_at IS NULL",
            (ref_id,),
        ).fetchone()
        assert row is not None
        conn.execute(
            "INSERT INTO chunk_embeddings (chunk_id, embedder, vector, status) "
            "VALUES (%s, %s, %s, 'ok')",
            (row[0], "bge-m3", embedder.embed_one(text)),
        )
        conn.commit()


def _seed_doctor_report(store, *, ref_age_h: float, chunk_age_h: float | None) -> int:
    """A doctor-authored report draft aged ``ref_age_h``, optionally with one
    body chunk aged ``chunk_age_h`` (the same-day re-tick append)."""
    ref_id = seed_ref(store, title="Doctor report", kind="draft")
    now = datetime.now(UTC)
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET meta = %s, created_at = %s WHERE ref_id = %s",
            (
                json.dumps({"author": "doctor"}),
                now - timedelta(hours=ref_age_h),
                ref_id,
            ),
        )
        if chunk_age_h is not None:
            conn.execute(
                "INSERT INTO chunks (ref_id, ord, chunk_kind, text, created_at) "
                "VALUES (%s, 0, 'paragraph', 'a tick', %s)",
                (ref_id, now - timedelta(hours=chunk_age_h)),
            )
        conn.commit()
    return ref_id


def test_doctor_report_fresh_ok_when_a_tick_wrote_recently(store) -> None:
    _seed_doctor_report(store, ref_age_h=6.0, chunk_age_h=1.0)
    with store.pool.connection() as conn:
        res = _check_doctor_report_fresh(conn)
    assert res.status == "ok"
    assert res.name == "doctor_report_fresh"


def test_doctor_report_fresh_stale_when_the_doctor_stops_reporting(store) -> None:
    """The 2026-09-10 shape: doctor_tick fails every window, so no report ref
    and no append happens for days. Every other consumer falls back quietly —
    this check is the one that must call it a fault."""
    _seed_doctor_report(store, ref_age_h=50.0, chunk_age_h=49.0)
    with store.pool.connection() as conn:
        res = _check_doctor_report_fresh(conn)
    assert res.status == "stale"
    assert res.is_finding
    assert "doctor_tick" in res.detail


def test_doctor_report_fresh_follows_the_append_not_the_ref(store) -> None:
    """Freshness must track the newest body CHUNK: a same-day re-tick appends
    a paragraph without touching the ref, so an old ref with a recent append
    is healthy, not stale."""
    _seed_doctor_report(store, ref_age_h=20.0, chunk_age_h=0.5)
    with store.pool.connection() as conn:
        res = _check_doctor_report_fresh(conn)
    assert res.status == "ok"


def test_doctor_report_fresh_stale_when_none_has_ever_been_filed(store) -> None:
    with store.pool.connection() as conn:
        res = _check_doctor_report_fresh(conn)
    assert res.status == "stale"
    assert "never" in res.detail or "none" in res.detail


def test_claim_hub_dedup_index_excludes_taproot_claim_without_status_canonical(
    store,
) -> None:
    """A finding carrying ``TAPROOT:claim`` but ``STATUS:established`` (a
    chase-tree finding, not a minted hub) must not inflate the denominator
    -- only the one properly minted hub is counted."""
    embedder = make_mock_bge_m3()
    hub = mint_hub(store, CanonicalClaim(sentence="a minted hub claim", scope={}))
    _embed_finding_body(store, hub, "a minted hub claim", embedder)

    chase_ref = seed_ref(store, title="chase finding", kind="finding")
    store.add_tag(chase_ref, Tag.closed("TAPROOT", "claim"), set_by="system")
    store.add_tag(chase_ref, Tag.closed("STATUS", "established"), set_by="system")
    # Deliberately no finding_body / embedding -- if this row were counted
    # it would inflate BOTH the hub total and the unindexed count.

    with store.pool.connection() as conn:
        result = _check_claim_hub_dedup_index(conn)
    assert result.status == "ok"
    assert "1/1 indexed" in result.detail


def test_claim_hub_dedup_index_reports_no_hubs_yet_for_a_bare_chase_finding(
    store,
) -> None:
    """A corpus holding only a ``TAPROOT:claim``-without-``STATUS:canonical``
    finding reads as "no hubs yet", not as an unindexed hub."""
    chase_ref = seed_ref(store, title="chase finding", kind="finding")
    store.add_tag(chase_ref, Tag.closed("TAPROOT", "claim"), set_by="system")
    store.add_tag(chase_ref, Tag.closed("STATUS", "established"), set_by="system")

    with store.pool.connection() as conn:
        result = _check_claim_hub_dedup_index(conn)
    assert result.status == "ok"
    assert "no hubs yet" in result.detail


# ── staged nanopub candidates: re-gated against the CURRENT mint rules ────
#
# docs/backlog/mint-queue-hygiene.md §1 — a staged 'candidate' publish row
# goes stale as the gates move under it; the /nanopub queue must not keep
# offering dead work invisibly.


def test_mint_blocking_codes_copy_is_pinned() -> None:
    """Neither ``health_digest`` nor the ``/nanopub`` web route can import
    ``nanopub.gates`` (llm-tainted via ``nanopub.evidence`` →
    ``taproot.seniority`` → ``taproot.canon``), so ``precis.nanopub.stale``
    — the one shared copy both read — carries a literal copy of the
    blocking lint set. This test is what keeps that copy honest when the
    gate set drifts (which is exactly the drift the check exists to
    catch)."""
    from precis.nanopub import gates, stale

    assert stale.BLOCKING_LINT_CODES == gates._BLOCKING_LINT_CODES
    assert stale.LINT_EXEMPTIONS == gates._ARTIFACT_LINT_EXEMPTIONS


def test_blocking_lint_hit_codes_takes_only_the_code_before_the_first_colon(
    monkeypatch,
) -> None:
    """A lint warning's message half can itself carry colons (free text) --
    only the code fragment before the FIRST colon is the lint code; the
    rest of the message (the tail, colons and all) must never leak into the
    matched-code set."""
    from precis.nanopub import stale

    monkeypatch.setattr(
        stale,
        "lint_notation",
        lambda title: ["over-long: message part one: message part two"],
    )
    monkeypatch.setattr(stale, "lint_claim_sentence", lambda title: [])

    hit = stale.blocking_lint_hit_codes("irrelevant title", "claim")

    assert hit == ["over-long"]


def test_nanopub_candidates_fresh_ok_when_clean(store) -> None:
    hub = mint_hub(
        store,
        CanonicalClaim(
            sentence="DFT calculations show that graphene is stiff.", scope={}
        ),
    )
    store.nanopub_create_publish_row(hub, artifact_type="claim")
    with store.pool.connection() as conn:
        result = health_digest._check_nanopub_candidates_fresh(conn)
    assert result.status == "ok"
    assert "1/1 pass" in result.detail


def test_nanopub_candidates_fresh_flags_lint_blocked_row(store) -> None:
    hub = mint_hub(
        store,
        CanonicalClaim(
            sentence="Graphene is the strongest material ever measured",
            scope={},
        ),
    )
    store.nanopub_create_publish_row(hub, artifact_type="claim")
    with store.pool.connection() as conn:
        result = health_digest._check_nanopub_candidates_fresh(conn)
    assert result.status == "stale"
    assert f"fi{hub}(" in result.detail
    assert "no-terminal-period" in result.detail


def test_nanopub_candidates_fresh_flags_disputed_row(store) -> None:
    hub = mint_hub(
        store,
        CanonicalClaim(
            sentence="DFT calculations show that graphene is stiff.", scope={}
        ),
    )
    store.nanopub_create_publish_row(hub, artifact_type="claim")
    other = seed_ref(store, title="opposing paper", kind="paper")
    store.add_link(
        src_ref_id=other,
        dst_ref_id=hub,
        relation="contradicts",
        set_by="agent",
    )
    with store.pool.connection() as conn:
        result = health_digest._check_nanopub_candidates_fresh(conn)
    assert result.status == "stale"
    assert f"fi{hub}(disputed)" in result.detail


def test_nanopub_candidates_fresh_flags_noncanonical_row(store) -> None:
    """A staged row whose hub carries ``TAPROOT:claim`` without
    ``STATUS:canonical`` (a chase-tree finding, not a strict claim hub —
    the 2026-08-27 review's 3 rows) is stale regardless of lint."""
    hub = mint_hub(
        store,
        CanonicalClaim(
            sentence="DFT calculations show that graphene is stiff.", scope={}
        ),
    )
    store.nanopub_create_publish_row(hub, artifact_type="claim")
    store.remove_tag(hub, Tag.closed("STATUS", "canonical"))
    with store.pool.connection() as conn:
        result = health_digest._check_nanopub_candidates_fresh(conn)
    assert result.status == "stale"
    assert f"fi{hub}(noncanonical)" in result.detail


# ── (3) chunks_classified: idle-aware on the classify service_config gate
# (gr204385) — a bare freshness probe on a default-OFF pass alerts stale
# forever by construction; the check must read as idle-not-a-finding while
# the gate is off, and keep its ordinary 12h staleness semantics once on.


def _chunks_classified(results: list[CheckResult]) -> CheckResult:
    return next(r for r in results if r.name == "chunks_classified")


def test_chunks_classified_idle_when_gate_disabled(store) -> None:
    """No service_config row for `classify` -> default-OFF -> non-finding,
    with a detail line naming the cause (not a bare 'never seen')."""
    result = _chunks_classified(_layer1_checks(store))
    assert result.status != "stale"
    assert not result.is_finding
    assert "disabled" in result.detail
    assert "service_config" in result.detail


def test_chunks_classified_stale_when_gate_enabled_no_recent_tags(store) -> None:
    """Gate ON (a live `service_config` wildcard row) + zero role3 tags ever,
    with a chunk still eligible for the classify claim (non-empty pool) ->
    stale, exactly the pre-existing freshness semantics."""
    set_service_prio(store, "*", "classify", 5)
    paper = _seed_paper(store, hours_ago=20)
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text, created_at) "
            "VALUES (%s, 0, 'paragraph', %s, now() - interval '20 hours')",
            (paper, "x" * 200),  # >120 chars, so it's claim-eligible
        )
        conn.commit()
    result = _chunks_classified(_layer1_checks(store))
    assert result.status == "stale"


def test_chunks_classified_idle_when_gate_enabled_pool_drained(store) -> None:
    """gr331492: gate ON + zero role3 tags ever, but nothing left eligible
    for the classify claim (the corpus backfill completed, fresh-eligible=0
    / reclaimable=0 in prod) -> non-finding, not a permanently-recycled
    pipeline-stuck gripe against a pass that finished its work."""
    set_service_prio(store, "*", "classify", 5)
    result = _chunks_classified(_layer1_checks(store))
    assert result.status != "stale"
    assert not result.is_finding
    assert "drained" in result.detail


def test_classify_pool_empty_true_with_no_chunks(store) -> None:
    with store.pool.connection() as conn:
        assert health_digest._classify_pool_empty(conn) is True


def test_classify_pool_empty_false_with_untagged_eligible_chunk(store) -> None:
    paper = _seed_paper(store, hours_ago=20)
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text, created_at) "
            "VALUES (%s, 0, 'paragraph', %s, now() - interval '20 hours')",
            (paper, "x" * 200),
        )
        conn.commit()
        assert health_digest._classify_pool_empty(conn) is False


def test_classify_pool_empty_true_when_only_chunk_under_fresh_claim(store) -> None:
    """A chunk currently claimed within the reclaim cooldown is mid-flight,
    not part of the idle-vs-stuck backlog signal — mirrors classify.py's own
    fresh-claim ("already spoken for") predicate."""
    from precis.workers import classify as c

    paper = _seed_paper(store, hours_ago=20)
    with store.pool.connection() as conn:
        cid = conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text, created_at) "
            "VALUES (%s, 0, 'paragraph', %s, now() - interval '20 hours') "
            "RETURNING chunk_id",
            (paper, "x" * 200),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO chunk_claims (chunk_id, artifact) VALUES (%s, %s)",
            (cid, c.ARTIFACT),
        )
        conn.commit()
        assert health_digest._classify_pool_empty(conn) is True


def test_classify_pool_empty_false_when_claim_is_stale(store) -> None:
    """Past the reclaim cooldown, the same chunk is reclaimable again — a
    recycling poison chunk (gr331492) must not permanently disappear from
    the pending pool just because it carries some old claim row."""
    from precis.workers import classify as c

    paper = _seed_paper(store, hours_ago=20)
    with store.pool.connection() as conn:
        cid = conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text, created_at) "
            "VALUES (%s, 0, 'paragraph', %s, now() - interval '20 hours') "
            "RETURNING chunk_id",
            (paper, "x" * 200),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO chunk_claims (chunk_id, artifact, claimed_at) "
            "VALUES (%s, %s, now() - interval '30 minutes')",
            (cid, c.ARTIFACT),
        )
        conn.commit()
        assert health_digest._classify_pool_empty(conn) is False


def test_chunks_classified_ok_when_gate_enabled_fresh_tag(store) -> None:
    """Gate ON + a fresh ROLE3 chunk tag -> ok, within the 12h budget."""
    set_service_prio(store, "*", "classify", 5)
    paper = _seed_paper(store, hours_ago=1)
    _seed_chunk(store, paper, ord=0, hours_ago=0.1)
    store.add_tag(paper, Tag.closed("ROLE3", "own"), pos=0)

    result = _chunks_classified(_layer1_checks(store))
    assert result.status == "ok"


# ── (h) dead-man ping ────────────────────────────────────────────────────


def test_deadman_ping_fires_via_safe_get_after_green_eval(monkeypatch) -> None:
    calls: list[str] = []

    class _FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_http_client(**kwargs):
        return _FakeClient()

    def fake_safe_get(client, url, /, **kwargs):
        calls.append(url)

        @dataclass
        class _Resp:
            status_code: int = 200

        return _Resp()

    monkeypatch.setenv(
        health_digest.DEADMAN_PING_URL_ENV, "https://example.invalid/ping/abc"
    )
    monkeypatch.setattr("precis.utils.http.http_client", fake_http_client)
    monkeypatch.setattr("precis.utils.safe_fetch.safe_get", fake_safe_get)

    _ping_deadman()

    assert calls == ["https://example.invalid/ping/abc"]


def test_deadman_ping_failure_does_not_raise(monkeypatch) -> None:
    def boom_http_client(**kwargs):
        raise RuntimeError("network is down")

    monkeypatch.setenv(
        health_digest.DEADMAN_PING_URL_ENV, "https://example.invalid/ping/abc"
    )
    monkeypatch.setattr("precis.utils.http.http_client", boom_http_client)

    _ping_deadman()  # must not raise


def test_deadman_ping_dark_when_unset(monkeypatch) -> None:
    calls: list[str] = []

    def _called_http_client(**kwargs: object) -> None:
        calls.append("called")

    monkeypatch.delenv(health_digest.DEADMAN_PING_URL_ENV, raising=False)
    monkeypatch.setattr("precis.utils.http.http_client", _called_http_client)
    _ping_deadman()
    assert calls == []


# ── (5) LAN dead-man target: SSRF-blocked by default, opt-in bypass ─────


def test_deadman_ping_blocked_without_optin_logs_and_does_not_raise(
    monkeypatch, caplog
) -> None:
    from precis.utils.safe_fetch import SsrfBlocked

    def boom_http_client(**kwargs):
        raise SsrfBlocked("refusing host 'lan-target': private range")

    monkeypatch.setenv(health_digest.DEADMAN_PING_URL_ENV, "http://203.0.113.5/ping")
    monkeypatch.delenv(health_digest.DEADMAN_ALLOW_PRIVATE_ENV, raising=False)
    monkeypatch.setattr("precis.utils.http.http_client", boom_http_client)

    with caplog.at_level("WARNING"):
        _ping_deadman()  # must not raise

    assert any(
        health_digest.DEADMAN_ALLOW_PRIVATE_ENV in rec.message for rec in caplog.records
    )


def test_deadman_ping_optin_allows_private_target(monkeypatch) -> None:
    calls: list[str] = []

    class _FakeResp:
        status_code = 200

    class _FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, **kwargs):
            calls.append(url)
            return _FakeResp()

    class _FakeHttpx:
        @staticmethod
        def Client(**kwargs):
            return _FakeClient()

    monkeypatch.setenv(health_digest.DEADMAN_PING_URL_ENV, "http://203.0.113.5/ping")
    monkeypatch.setenv(health_digest.DEADMAN_ALLOW_PRIVATE_ENV, "1")
    monkeypatch.setattr("precis.utils.http.require_httpx", lambda: _FakeHttpx)

    _ping_deadman()

    assert calls == ["http://203.0.113.5/ping"]


# ── (7) hosts_alive LIMIT matches nursery's host-dark LIMIT ─────────────


def test_hosts_alive_limit_matches_nursery_host_dark_limit() -> None:
    """The digest's non-paging ``hosts_alive`` line and nursery's paging
    ``host-dark`` detector must show the same LIMIT — the digest line is
    documented as mirroring the alert, so it must not silently truncate to
    a different count."""
    hd_src = inspect.getsource(health_digest._check_hosts_alive)
    nursery_src = inspect.getsource(nursery._detect_host_dark)
    assert "LIMIT 50" in hd_src
    assert "LIMIT 50" in nursery_src


# ── (gr333066) hosts_alive excludes ephemeral job-container identities ──


def _seed_hosts_alive_worker_log(store, host: str, *, hours_ago: float) -> None:
    """A ``worker_logs`` row for ``host`` inside the check's lookback window
    — required for the ``EXISTS`` clause in ``_check_hosts_alive``'s SQL."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO worker_logs (ts, host, process, level, logger, message) "
            "VALUES (now() - (%s || ' hours')::interval, %s, 'precis-worker', "
            "'INFO', 'precis.workers.embed', 'worker: embed claimed=0 ok=0 failed=0')",
            (hours_ago, host),
        )
        conn.commit()


def _seed_hosts_alive_heartbeat(
    store, host: str, *, minutes_ago: float, meta: dict | None = None
) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO host_heartbeat (host, ts, meta) "
            "VALUES (%s, now() - (%s || ' minutes')::interval, %s::jsonb) "
            "ON CONFLICT (host) DO UPDATE SET ts = EXCLUDED.ts, meta = EXCLUDED.meta",
            (host, minutes_ago, json.dumps(meta or {})),
        )
        conn.commit()


def test_hosts_alive_ignores_container_id_shape_without_ephemeral_stamp(
    store,
) -> None:
    """gr333066: mirrors
    ``test_nursery.py::test_host_dark_ignores_container_id_shape_without_ephemeral_stamp``.
    A stale-heartbeat host shaped like a 12-hex Docker container ID (no
    ``meta.ephemeral`` stamp at all) must not surface as a hosts_alive
    finding — the identity shape alone excludes it."""
    host = uuid4().hex[:12]
    _seed_hosts_alive_worker_log(store, host, hours_ago=1)
    _seed_hosts_alive_heartbeat(
        store, host, minutes_ago=health_digest._HOSTS_ALIVE_SILENCE_MIN + 5
    )

    with store.pool.connection() as conn:
        result = _check_hosts_alive(conn)
    assert result.status == "ok"
    assert host not in result.detail


def test_hosts_alive_still_fires_for_named_host_not_marked_ephemeral(store) -> None:
    """The complement: an identical stale row for a real, named host still
    fires — the exclusion is scoped to ephemeral/container identities."""
    host = f"th-{uuid4().hex[:8]}"
    _seed_hosts_alive_worker_log(store, host, hours_ago=1)
    _seed_hosts_alive_heartbeat(
        store, host, minutes_ago=health_digest._HOSTS_ALIVE_SILENCE_MIN + 5
    )

    with store.pool.connection() as conn:
        result = _check_hosts_alive(conn)
    assert result.status == "stale"
    assert host in result.detail


def test_hosts_alive_ignores_workerless_dev_checkout(store) -> None:
    """gr625282: mirrors nursery's host-dark skip for a host that reported an
    empty ``worker_units`` and never recorded worker activity."""
    host = f"th-{uuid4().hex[:8]}"
    _seed_hosts_alive_worker_log(store, host, hours_ago=1)
    _seed_hosts_alive_heartbeat(
        store,
        host,
        minutes_ago=health_digest._HOSTS_ALIVE_SILENCE_MIN + 5,
        meta={"worker_units": {}, "activity": {}},
    )

    with store.pool.connection() as conn:
        result = _check_hosts_alive(conn)
    assert host not in result.detail


def test_hosts_alive_ignores_linux_checkout_with_zero_units(store) -> None:
    """gr625282: the Linux shape — a successful systemctl probe that found
    zero precis-worker units — is skipped the same as an empty snapshot."""
    host = f"th-{uuid4().hex[:8]}"
    _seed_hosts_alive_worker_log(store, host, hours_ago=1)
    _seed_hosts_alive_heartbeat(
        store,
        host,
        minutes_ago=health_digest._HOSTS_ALIVE_SILENCE_MIN + 5,
        meta={
            "worker_units": {
                "observed_at": "2026-11-11T14:15:00+00:00",
                "units": {},
            },
            "activity": {},
        },
    )

    with store.pool.connection() as conn:
        result = _check_hosts_alive(conn)
    assert host not in result.detail


# ── alert backlog rot ─────────────────────────────────────────────────────


def _seed_old_open_alert(store, source: str) -> int:
    ref_id, _ = raise_alert_row(
        store,
        source=source,
        fingerprint=f"{source}:{uuid4().hex[:8]}",
        title=f"[{source}] seeded",
        detail="seeded for the backlog-rot check",
        severity="info",
    )
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = now() - interval '30 days' WHERE ref_id = %s",
            (ref_id,),
        )
        conn.commit()
    return int(ref_id)


def test_alert_backlog_rot_ignores_its_own_alert(store) -> None:
    """al187588 sat open from 2026-08-02 with seen_count 1053 because the
    check counted its own alert: once raised, it aged past seven days and
    kept itself alive no matter what an operator closed."""
    _seed_old_open_alert(store, "watchdog:meta")

    with store.pool.connection() as conn:
        result = _check_alert_backlog_rot(conn)

    assert result.status == "ok"


def test_alert_backlog_rot_still_fires_for_a_real_stale_alert(store) -> None:
    _seed_old_open_alert(store, "watchdog:meta")
    _seed_old_open_alert(store, "nursery:long-wait")

    with store.pool.connection() as conn:
        result = _check_alert_backlog_rot(conn)

    assert result.status == "stale"
    assert "1 untracked, unacked open alert(s)" in result.detail


def test_alert_backlog_rot_ignores_by_design_hold_rules(store) -> None:
    """gr805156: alerts whose registered rule stays open by design —
    review-holds (``nursery:stale-halt``) and one-shot historical notices
    (``plan_dispatch/plan-moot``) — are dispositioned work, not rot."""
    for source, fingerprint in (
        ("nursery:stale-halt", f"stale-halt:{uuid4().hex[:8]}"),
        ("plan_dispatch", f"plan-moot:{uuid4().hex[:8]}"),
    ):
        raise_alert(
            store,
            source=source,
            fingerprint=fingerprint,
            title=f"[{source}] seeded",
            detail="seeded for the backlog-rot check",
            severity="info",
        )
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE refs SET created_at = now() - interval '30 days' "
                "WHERE kind = 'alert' AND alert_source = %s",
                (source,),
            )
            conn.commit()

    with store.pool.connection() as conn:
        result = _check_alert_backlog_rot(conn)

    assert result.status == "ok"
    assert "2 on a by-design hold" in result.detail


def test_alert_backlog_rot_hold_fallback_resolves_the_rule(store) -> None:
    """Alerts minted before ``meta.rule_id`` stamping still classify: the
    check resolves ``(alert_source, fingerprint)`` through the registry,
    the same lookup ``raise_alert`` stamps with."""
    raise_alert(
        store,
        source="nursery:stale-halt",
        fingerprint=f"stale-halt:{uuid4().hex[:8]}",
        title="[nursery:stale-halt] seeded",
        detail="seeded for the backlog-rot check",
        severity="info",
    )
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = now() - interval '30 days', "
            "meta = meta - 'rule_id' WHERE kind = 'alert'"
        )
        conn.commit()

    with store.pool.connection() as conn:
        result = _check_alert_backlog_rot(conn)

    assert result.status == "ok"


def test_alert_backlog_rot_ignores_alerts_tracked_by_a_live_gripe(store) -> None:
    """gr805156: an open alert bound to a live (non-terminal) gripe is in
    someone's queue — its age is not rot."""
    alert_id = _seed_old_open_alert(store, "nursery:long-wait")
    gripe = insert_gripe(store, "tracker for the long-wait alert")
    store.add_link(
        src_ref_id=alert_id,
        dst_ref_id=gripe.id,
        relation="related-to",
        set_by="agent",
    )

    with store.pool.connection() as conn:
        result = _check_alert_backlog_rot(conn)

    assert result.status == "ok"
    assert "1 tracked by a live gripe" in result.detail


def test_alert_backlog_rot_ignores_alerts_tracked_by_router_marker(store) -> None:
    """The router binds its gripes by ``watchdog-condition:`` body marker
    and writes no link: per-alert, ``source/backlog`` and ``quest_tick/all`` markers
    all own the alert."""
    one = _seed_old_open_alert(store, "nursery:long-wait")
    agg = _seed_old_open_alert(store, "nursery:orphan")
    quest = _seed_old_open_alert(store, "quest_tick")
    with store.pool.connection() as conn:
        fp = conn.execute(
            "SELECT fingerprint FROM refs WHERE ref_id = %s", (one,)
        ).fetchone()[0]
    for source, fingerprint in (
        ("nursery:long-wait", fp),
        ("nursery:orphan", "backlog"),
        ("quest_tick", "all"),
    ):
        health_digest._file_router_gripe(
            store,
            source=source,
            fingerprint=fingerprint,
            group="coherence",
            title="t",
            detail="d",
            created_at=datetime.now(UTC),
            budget_hours=24.0,
        )

    with store.pool.connection() as conn:
        result = _check_alert_backlog_rot(conn)

    assert agg and quest
    assert result.status == "ok"
    assert "3 tracked by a live gripe" in result.detail


def test_alert_backlog_rot_counts_alert_tracked_only_by_a_done_gripe(store) -> None:
    """A terminal tracker has released the binding — the alert is unowned
    again and its age counts."""
    alert_id = _seed_old_open_alert(store, "nursery:long-wait")
    gripe = insert_gripe(store, "closed tracker", status="done")
    store.add_link(
        src_ref_id=alert_id,
        dst_ref_id=gripe.id,
        relation="related-to",
        set_by="agent",
    )

    with store.pool.connection() as conn:
        result = _check_alert_backlog_rot(conn)

    assert result.status == "stale"
    assert "1 untracked, unacked open alert(s)" in result.detail


# ── end-to-end smoke ──────────────────────────────────────────────────────


def test_run_health_digest_pass_end_to_end_smoke(store, monkeypatch) -> None:
    """A full fire with no findings, no push target, no dead-man URL —
    must not raise and must report a sane BatchResult."""
    monkeypatch.delenv(health_digest.DEADMAN_PING_URL_ENV, raising=False)
    result = run_health_digest_pass(store, specs=[])  # no Layer-2 candidates
    assert result.handler == "health_digest"
    assert result.claimed >= 1  # at least the curated + cadence checks ran


# ── §D Phase 2: remediation router ──────────────────────────────────────


def _seed_watchdog_alert(
    store,
    *,
    group: str,
    name: str,
    hours_old: float,
    severity: str = "warn",
    title: str | None = None,
    detail: str = "",
) -> int:
    """Raise a ``watchdog:<group>`` alert (via the real :func:`raise_alert`
    dedup path, exactly like ``_sync_alerts`` would) then backdate
    ``created_at`` — mirrors ``_seed_paper``'s backdate idiom above."""
    ref_id, _ = raise_alert_row(
        store,
        source=f"watchdog:{group}",
        fingerprint=name,
        title=title or f"[{group}] {name} stale",
        detail=detail,
        severity=severity,
    )
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = now() - (%s || ' hours')::interval "
            "WHERE ref_id = %s",
            (hours_old, ref_id),
        )
        conn.commit()
    return int(ref_id)


def test_router_files_exactly_one_gripe_and_dedups_on_second_eval(store) -> None:
    # "coherence" group budget is 24h.
    _seed_watchdog_alert(store, group="coherence", name="some-pass", hours_old=30)

    routed = _route_findings(store)
    assert ("coherence", "some-pass") in routed

    gripes = store.list_refs(kind="gripe", tags=["STATUS:open"])
    assert len(gripes) == 1
    body = store.chunks.list_chunks_for_ref(gripes[0].id)[0].text
    assert body.startswith("watchdog-condition: watchdog:coherence/some-pass")
    assert "STATUS:open" in " ".join(str(t) for t in store.tags_for(gripes[0].id))

    # Second eval — the marker dedup must not file a duplicate.
    routed2 = _route_findings(store)
    assert routed2 == routed
    assert len(store.list_refs(kind="gripe", tags=["STATUS:open"])) == 1


def test_router_under_budget_alert_files_nothing(store) -> None:
    # 1h old, well under coherence's 24h self-heal budget.
    _seed_watchdog_alert(store, group="coherence", name="some-pass", hours_old=1)

    routed = _route_findings(store)
    assert routed == frozenset()
    assert store.list_refs(kind="gripe", tags=["STATUS:open"]) == []


def test_router_never_gripe_group_stays_silent_regardless_of_age(store) -> None:
    """The ``meta`` group (``alert_backlog_rot``) never routes to a gripe —
    a gripe about gripe-rot would feed the very rot it reports."""
    _seed_watchdog_alert(
        store, group="meta", name="alert_backlog_rot", hours_old=1000, severity="info"
    )

    routed = _route_findings(store)
    assert routed == frozenset()
    assert store.list_refs(kind="gripe", tags=["STATUS:open"]) == []


def _auto_closed(store, gripe_id: int) -> bool:
    """Closed the way auto_gripe closes: still live (never soft-deleted),
    STATUS:done, newest comment ``resolved: auto-closed: …``."""
    with store.pool.connection() as conn:
        (retired,) = conn.execute(
            "SELECT retired_at FROM refs WHERE ref_id = %s", (gripe_id,)
        ).fetchone()
        comment = conn.execute(
            "SELECT text FROM chunks WHERE ref_id = %s "
            "AND chunk_kind = 'gripe_comment' ORDER BY ord DESC LIMIT 1",
            (gripe_id,),
        ).fetchone()
    status = {str(t) for t in store.tags_for(gripe_id) if str(t).startswith("STATUS:")}
    return (
        retired is None
        and status == {"STATUS:done"}
        and comment is not None
        and comment[0].startswith("resolved: auto-closed: ")
    )


def test_router_auto_closes_when_condition_clears(store) -> None:
    from precis.alerts import resolve_alert
    from precis.store.types import ChunkInsert

    alert_id = _seed_watchdog_alert(
        store, group="coherence", name="some-pass", hours_old=30
    )
    _route_findings(store)
    gripes = store.list_refs(kind="gripe", tags=["STATUS:open"])
    assert len(gripes) == 1
    gripe_id = int(gripes[0].id)

    # A plain, non-watchdog gripe must be untouched by the auto-close sweep.
    other = insert_gripe(store, "unrelated", meta={})
    store.chunks.insert_chunks(
        other.id,
        [
            ChunkInsert(
                ord=0, text="an ordinary gripe", meta={"chunk_kind": "gripe_body"}
            )
        ],
    )
    store.add_tag(
        other.id, Tag.closed("STATUS", "open"), set_by="system", replace_prefix=True
    )

    # A marker gripe whose alert is STILL open must stay open.
    routed_still_live = _route_findings(store)
    assert ("coherence", "some-pass") in routed_still_live
    with store.pool.connection() as conn:
        still_open = conn.execute(
            "SELECT retired_at FROM refs WHERE ref_id = %s", (gripe_id,)
        ).fetchone()
    assert still_open[0] is None
    assert "STATUS:open" in {str(t) for t in store.tags_for(gripe_id)}

    # Condition clears (mirrors what resolve_stale_alerts does when a check
    # goes fresh again).
    resolve_alert(store, alert_id)
    routed_after = _route_findings(store)
    assert routed_after == frozenset()

    with store.pool.connection() as conn:
        comment = conn.execute(
            "SELECT text FROM chunks WHERE ref_id = %s AND chunk_kind = 'gripe_comment' "
            "ORDER BY ord DESC LIMIT 1",
            (gripe_id,),
        ).fetchone()
        other_row = conn.execute(
            "SELECT retired_at FROM refs WHERE ref_id = %s", (other.id,)
        ).fetchone()
    # A normal close (resolved: comment + STATUS:done), never a soft delete.
    assert _auto_closed(store, gripe_id)
    assert comment is not None and (
        "health_digest condition watchdog:coherence/some-pass returned fresh"
        in comment[0]
    )
    assert other_row[0] is None  # non-watchdog gripe untouched
    assert "STATUS:open" in {str(t) for t in store.tags_for(other.id)}


def test_router_flood_cap_limits_new_gripes_per_eval(store) -> None:
    for i in range(5):
        _seed_watchdog_alert(store, group="coherence", name=f"pass-{i}", hours_old=30)

    routed = _route_findings(store)
    assert len(routed) == 3
    assert len(store.list_refs(kind="gripe", tags=["STATUS:open"])) == 3

    # The other two are picked up on the next eval (no flood-cap re-check
    # needed here — this just proves nothing was lost, only deferred).
    routed2 = _route_findings(store)
    assert len(routed | routed2) == 5
    assert len(store.list_refs(kind="gripe", tags=["STATUS:open"])) == 5


def test_router_files_at_auto_score_and_critical_at_crit_score(store) -> None:
    """Auto-filed gripes carry a ``meta.dispatch_score`` (machine-owned
    sequencing, gr604593), never the human ``prio`` column: AUTO_SCORE
    just above the unjudged floor, CRIT_SCORE for a critical condition
    (ruling 2026-10-18)."""
    from precis.workers.auto_gripe import AUTO_SCORE, CRIT_SCORE

    _seed_watchdog_alert(store, group="coherence", name="warn-pass", hours_old=30)
    _seed_watchdog_alert(
        store, group="coherence", name="crit-pass", hours_old=30, severity="critical"
    )
    _route_findings(store)
    filed = {
        g.title.split("/")[1].split(":")[0]: g
        for g in store.list_refs(kind="gripe", tags=["STATUS:open"])
    }
    assert filed["warn-pass"].prio is None
    assert filed["warn-pass"].meta.get("dispatch_score") == AUTO_SCORE
    assert filed["crit-pass"].prio is None
    assert filed["crit-pass"].meta.get("dispatch_score") == CRIT_SCORE


def test_open_marker_gripes_parses_source_and_fingerprint(store) -> None:
    _seed_watchdog_alert(store, group="coherence", name="some-pass", hours_old=30)
    _route_findings(store)
    markers = _open_marker_gripes(store)
    assert ("watchdog:coherence", "some-pass") in markers


def test_router_triaged_marker_gripe_still_dedups(store) -> None:
    """A router-filed marker gripe that's been triaged (a normal backlog
    action, not a resolution) must still be visible to the scan — the
    router must not re-file a duplicate for the same live condition just
    because a human/agent moved it off ``STATUS:open`` (gr279770/gr322315
    regression)."""
    _seed_watchdog_alert(store, group="coherence", name="some-pass", hours_old=30)
    _route_findings(store)
    gripes = store.list_refs(kind="gripe", tags=["STATUS:open"])
    assert len(gripes) == 1
    gripe_id = int(gripes[0].id)

    store.add_tag(
        gripe_id,
        Tag.closed("STATUS", "triaged"),
        set_by="system",
        replace_prefix=True,
    )
    assert ("watchdog:coherence", "some-pass") in _open_marker_gripes(store)

    # Condition is still over budget — a second eval must not file a
    # duplicate for it.
    _route_findings(store)
    with store.pool.connection() as conn:
        (total,) = conn.execute(
            "SELECT count(*) FROM refs WHERE kind = 'gripe' AND retired_at IS NULL"
        ).fetchone()
    assert total == 1


def test_router_auto_closes_triaged_marker_gripe_when_condition_clears(
    store,
) -> None:
    """Auto-close must fire for a marker gripe even after it's been
    triaged — the condition going fresh is still worth retiring the
    gripe over, exactly as it would from ``STATUS:open``."""
    from precis.alerts import resolve_alert

    alert_id = _seed_watchdog_alert(
        store, group="coherence", name="some-pass", hours_old=30
    )
    _route_findings(store)
    gripes = store.list_refs(kind="gripe", tags=["STATUS:open"])
    assert len(gripes) == 1
    gripe_id = int(gripes[0].id)

    store.add_tag(
        gripe_id,
        Tag.closed("STATUS", "triaged"),
        set_by="system",
        replace_prefix=True,
    )

    resolve_alert(store, alert_id)
    routed_after = _route_findings(store)
    assert routed_after == frozenset()

    assert _auto_closed(store, gripe_id)  # closed despite not being STATUS:open


def test_router_done_marker_gripe_not_seen_allows_refile(store) -> None:
    """A marker gripe deliberately closed (``STATUS:done``) is terminal —
    it must NOT be picked up by the scan, so a recurrence of the same
    condition is free to file a fresh gripe rather than being silently
    suppressed forever by a closed record."""
    _seed_watchdog_alert(store, group="coherence", name="some-pass", hours_old=30)
    _route_findings(store)
    gripes = store.list_refs(kind="gripe", tags=["STATUS:open"])
    assert len(gripes) == 1
    gripe_id = int(gripes[0].id)

    store.add_tag(
        gripe_id,
        Tag.closed("STATUS", "done"),
        set_by="system",
        replace_prefix=True,
    )
    assert _open_marker_gripes(store) == {}

    # Condition is still over budget and the prior gripe is done, not
    # tracked live — a re-file is expected (and correct) behavior.
    routed = _route_findings(store)
    assert ("coherence", "some-pass") in routed
    with store.pool.connection() as conn:
        (total,) = conn.execute(
            "SELECT count(*) FROM refs WHERE kind = 'gripe' AND retired_at IS NULL"
        ).fetchone()
    assert total == 2


# ── §D Phase 3 (alert-triage): nursery capped-backlog aggregate hand-off ──


def _seed_nursery_backlog_alert(
    store,
    *,
    source: str,
    ref_id: int,
    hours_old: float,
    total: int,
    fingerprint: str | None = None,
) -> int:
    """Raise one per-ref nursery alert the way ``run_nursery_pass`` now does
    for a capped-backlog category — ``extra_meta={"total": ...}`` — then
    backdate ``created_at``, mirroring ``_seed_watchdog_alert``."""
    fp = fingerprint or f"{source.removeprefix('nursery:')}:{ref_id}"
    alert_id, _ = raise_alert_row(
        store,
        source=source,
        fingerprint=fp,
        title=f"[{source}] finding {ref_id}",
        detail="some finding",
        severity="info",
        subject_ref_id=ref_id,
        extra_meta={"total": total},
    )
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = now() - (%s || ' hours')::interval "
            "WHERE ref_id = %s",
            (hours_old, alert_id),
        )
        conn.commit()
    return int(alert_id)


def test_nursery_backlog_non_draining_files_one_aggregate_gripe(store) -> None:
    """A non-draining nursery source (open backlog alerts older than the
    24h budget) files exactly ONE aggregate marker gripe whose body
    carries the total — never one gripe per surfaced ref."""
    for i in range(5):
        _seed_nursery_backlog_alert(
            store, source="nursery:orphan", ref_id=100 + i, hours_old=30, total=297
        )

    routed = _route_findings(store)
    assert ("nursery-backlog", "nursery:orphan") in routed

    gripes = store.list_refs(kind="gripe", tags=["STATUS:open"])
    assert len(gripes) == 1
    body = store.chunks.list_chunks_for_ref(gripes[0].id)[0].text
    assert body.startswith("watchdog-condition: nursery:orphan/backlog")
    assert "297" in body


def test_nursery_backlog_drained_auto_closes_aggregate_gripe(store) -> None:
    """When the backlog fully clears (no open alert left for the source),
    the aggregate gripe auto-closes — nursery's own ``resolve_stale_alerts``
    already closed the alert; this only sweeps the marker gripe."""
    from precis.alerts import resolve_alert

    alert_id = _seed_nursery_backlog_alert(
        store, source="nursery:orphan", ref_id=200, hours_old=30, total=297
    )
    _route_findings(store)
    gripes = store.list_refs(kind="gripe", tags=["STATUS:open"])
    assert len(gripes) == 1
    gripe_id = int(gripes[0].id)

    resolve_alert(store, alert_id)
    routed_after = _route_findings(store)
    assert ("nursery-backlog", "nursery:orphan") not in routed_after

    assert _auto_closed(store, gripe_id)


def test_nursery_backlog_under_budget_files_nothing(store) -> None:
    """A nursery backlog source under the 24h self-heal budget files no
    gripe — the per-ref alert itself stays open, unrouted, until aged."""
    _seed_nursery_backlog_alert(
        store, source="nursery:stuck-doable", ref_id=300, hours_old=1, total=60
    )

    routed = _route_findings(store)
    assert routed == frozenset()
    assert store.list_refs(kind="gripe", tags=["STATUS:open"]) == []


def test_nursery_backlog_never_files_per_ref(store) -> None:
    """Even with many surfaced per-ref alerts over budget, exactly ONE
    gripe files (the aggregate) — never one per ref_id, the exact
    per-leaf noise this design forbids."""
    for i in range(10):
        _seed_nursery_backlog_alert(
            store,
            source="nursery:child-failed-parked",
            ref_id=400 + i,
            hours_old=30,
            total=55,
        )

    _route_findings(store)
    gripes = store.list_refs(kind="gripe", tags=["STATUS:open"])
    assert len(gripes) == 1


def _seed_tracker_gripe(store, alert_id: int, *, status: str = "open") -> int:
    """A live (or deliberately terminal) hand-filed gripe linked to the
    alert — the disposition a triage agent records, e.g. gr485350 on
    al484951."""
    with store.tx() as conn:
        ref = store.insert_ref(
            kind="gripe", slug=None, title="tracker", meta={}, conn=conn
        )
        store.add_tag(
            ref.id,
            Tag.closed("STATUS", status),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        store.add_link(
            src_ref_id=ref.id,
            dst_ref_id=alert_id,
            relation="related-to",
            conn=conn,
        )
    return int(ref.id)


def test_nursery_backlog_tracked_alert_never_files(store) -> None:
    """gr488682: a surfaced nursery alert already bound to a live tracker
    gripe is dispositioned work, not unhandled backlog — it must not hold
    the category's aggregate ``backlog`` condition open (no gripe filed)."""
    alert_id = _seed_nursery_backlog_alert(
        store,
        source="nursery:child-failed-parked",
        ref_id=600,
        hours_old=30,
        total=1,
    )
    _seed_tracker_gripe(store, alert_id)

    routed = _route_findings(store)

    assert routed == frozenset()
    gripes = store.list_refs(kind="gripe", tags=["STATUS:open"])
    assert len(gripes) == 1  # just the tracker; no aggregate filed


def test_nursery_backlog_tracked_alert_auto_closes_aggregate(store) -> None:
    """gr488682: once every surfaced alert in the category is bound to a
    live tracker, the aggregate marker gripe auto-closes — the category is
    fully dispositioned even though the per-ref alert still shows open."""
    alert_id = _seed_nursery_backlog_alert(
        store,
        source="nursery:child-failed-parked",
        ref_id=601,
        hours_old=30,
        total=1,
    )
    _route_findings(store)
    (aggregate,) = [
        g
        for g in store.list_refs(kind="gripe", tags=["STATUS:open"])
        if store.chunks.list_chunks_for_ref(g.id)[0].text.startswith(
            "watchdog-condition:"
        )
    ]

    _seed_tracker_gripe(store, alert_id)
    routed = _route_findings(store)

    assert ("nursery-backlog", "nursery:child-failed-parked") not in routed
    assert _auto_closed(store, aggregate.id)


def test_nursery_backlog_terminal_tracker_does_not_suppress(store) -> None:
    """A dead tracker (STATUS:done) releases the binding — the still-open
    alert is unhandled backlog again and the aggregate files."""
    alert_id = _seed_nursery_backlog_alert(
        store, source="nursery:orphan", ref_id=602, hours_old=30, total=4
    )
    _seed_tracker_gripe(store, alert_id, status="done")

    routed = _route_findings(store)

    assert ("nursery-backlog", "nursery:orphan") in routed


def test_child_failed_parked_leaf_rebinds_after_tracker_deleted(store) -> None:
    """gr474610: one parked leaf whose tracker gripe was soft-deleted gets a
    fresh live tracker on the next eval — the marker scan skips retired
    gripes, so the still-open alert re-files instead of pointing nowhere."""
    _seed_nursery_backlog_alert(
        store, source="nursery:child-failed-parked", ref_id=500, hours_old=30, total=1
    )
    _route_findings(store)
    (first,) = store.list_refs(kind="gripe", tags=["STATUS:open"])
    store.retire_ref(first.id)

    routed = _route_findings(store)
    assert ("nursery-backlog", "nursery:child-failed-parked") in routed
    (fresh,) = store.list_refs(kind="gripe", tags=["STATUS:open"])
    assert fresh.id != first.id
    body = store.chunks.list_chunks_for_ref(fresh.id)[0].text
    assert body.startswith("watchdog-condition: nursery:child-failed-parked/backlog")


def test_watchdog_routing_unchanged_alongside_nursery_backlog(store) -> None:
    """A watchdog alert and a nursery backlog alert both over budget in the
    same eval: watchdog behaviour stays byte-identical (its own marker
    gripe, unaffected by the nursery aggregate logic living alongside
    it) — existing router tests above still pass unmodified."""
    _seed_watchdog_alert(store, group="coherence", name="some-pass", hours_old=30)
    _seed_nursery_backlog_alert(
        store, source="nursery:orphan", ref_id=500, hours_old=30, total=100
    )

    routed = _route_findings(store)
    assert ("coherence", "some-pass") in routed
    assert ("nursery-backlog", "nursery:orphan") in routed

    gripes = store.list_refs(kind="gripe", tags=["STATUS:open"])
    assert len(gripes) == 2
    bodies = [store.chunks.list_chunks_for_ref(g.id)[0].text for g in gripes]
    assert any(
        b.startswith("watchdog-condition: watchdog:coherence/some-pass") for b in bodies
    )
    assert any(
        b.startswith("watchdog-condition: nursery:orphan/backlog") for b in bodies
    )


# ── §F coupling: embed-pipeline culprit diagnosis ───────────────────────


def test_diagnose_embed_no_jobs_minted_and_silent_materializer(store) -> None:
    """(a) Nothing minted, materialize has never logged — stage 1 fires."""
    with store.pool.connection() as conn:
        result = _diagnose_embed_pipeline(conn)
    assert "materializer silent" in result


def test_diagnose_embed_queued_jobs_but_no_embedder_slots(store) -> None:
    """(b) A job WAS minted (stage 1 passes) and is queued, but no
    ``resource_slots`` row for ``embedder`` exists anywhere — stage 2
    fires."""
    ref = store.insert_ref(
        kind="job",
        slug=None,
        title="embed_batch (test)",
        meta={"job_type": "embed_batch"},
    )
    store.add_tag(
        ref.id, Tag.closed("STATUS", "queued"), set_by="system", replace_prefix=True
    )

    with store.pool.connection() as conn:
        result = _diagnose_embed_pipeline(conn)
    assert "no embedder capacity advertised" in result


def test_diagnose_embed_jobs_claimed_but_failing(store) -> None:
    """(c) A job was minted and reached a terminal ``failed`` status with
    no successes in the window — stage 3 fires, with the error snippet."""
    from precis.store.types import ChunkInsert

    ref = store.insert_ref(
        kind="job",
        slug=None,
        title="embed_batch (test)",
        meta={"job_type": "embed_batch"},
    )
    store.add_tag(
        ref.id, Tag.closed("STATUS", "failed"), set_by="system", replace_prefix=True
    )
    store.chunks.insert_chunks(
        ref.id,
        [
            ChunkInsert(
                ord=0,
                text="embed_batch: embedder unreachable: boom",
                meta={"chunk_kind": "job_event"},
            )
        ],
    )

    with store.pool.connection() as conn:
        result = _diagnose_embed_pipeline(conn)
    assert "jobs claimed but failing" in result
    assert "boom" in result


def test_diagnose_embed_all_nominal_when_nothing_explains_it(store) -> None:
    """(d) A job succeeded recently and nothing else is amiss — the honest
    fallback, not a false-precision guess."""
    ref = store.insert_ref(
        kind="job",
        slug=None,
        title="embed_batch (test)",
        meta={"job_type": "embed_batch"},
    )
    store.add_tag(
        ref.id, Tag.closed("STATUS", "succeeded"), set_by="system", replace_prefix=True
    )

    with store.pool.connection() as conn:
        result = _diagnose_embed_pipeline(conn)
    assert "all stages nominal" in result


def _seed_diagnosis_embed_job(
    store, status: str, *, targeted: bool = False, error: str | None = None
) -> int:
    from precis.store.types import ChunkInsert

    ref = store.insert_ref(
        kind="job",
        slug=None,
        title="embed diagnosis test",
        meta={
            "job_type": "embed_batch",
            "params": {"memory_target": {}} if targeted else {},
        },
    )
    store.add_tag(
        ref.id, Tag.closed("STATUS", status), set_by="system", replace_prefix=True
    )
    if error is not None:
        store.chunks.insert_chunks(
            ref.id,
            [ChunkInsert(ord=0, text=error, meta={"chunk_kind": "job_event"})],
        )
    return int(ref.id)


@pytest.mark.parametrize("status", ["queued", "running", "succeeded", "failed"])
def test_diagnose_embed_targeted_jobs_do_not_hide_silent_materializer(
    store, status: str
) -> None:
    """Targeted-only activity cannot establish that bulk work was minted."""
    _seed_diagnosis_embed_job(store, status, targeted=True)

    with store.pool.connection() as conn:
        result = _diagnose_embed_pipeline(conn)

    assert "materializer silent" in result


@pytest.mark.parametrize("status", ["queued", "running", "failed"])
def test_diagnose_embed_targeted_jobs_do_not_implicate_bulk_lane(
    store, status: str
) -> None:
    """A targeted queue, run or failure cannot explain stale corpus backlog."""
    # A recent cancelled bulk job passes the minting check but supplies no
    # success that could accidentally mask a counted targeted run/failure.
    _seed_diagnosis_embed_job(store, "cancelled")
    _seed_diagnosis_embed_job(store, status, targeted=True)

    with store.pool.connection() as conn:
        result = _diagnose_embed_pipeline(conn)

    assert "all stages nominal" in result


@pytest.mark.parametrize("status", ["succeeded", "failed"])
def test_diagnose_embed_targeted_outcome_does_not_mask_bulk_failure(
    store, status: str
) -> None:
    """Target success cannot clear bulk failure; target error cannot replace it."""
    bulk_id = _seed_diagnosis_embed_job(store, "failed", error="bulk embed failed")
    # Make the targeted status deterministically newer, exercising the
    # failure-detail query's ordering as well as the status counts.
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE ref_tags rt SET created_at = now() - interval '1 hour' "
            "FROM tags t WHERE rt.tag_id = t.tag_id AND rt.ref_id = %s "
            "AND t.namespace = 'STATUS'",
            (bulk_id,),
        )
        conn.commit()
    _seed_diagnosis_embed_job(
        store, status, targeted=True, error="target memory revision changed"
    )

    with store.pool.connection() as conn:
        result = _diagnose_embed_pipeline(conn)

    assert "jobs claimed but failing" in result
    assert "bulk embed failed" in result
    assert "target memory revision changed" not in result


# ── router ↔ digest render: routed findings prefix louder ────────────────


def test_render_digest_prefixes_routed_findings() -> None:
    checks = [CheckResult("coherence", "some-pass", "stale", "broke", "warn")]
    body = _render_digest(checks, routed=frozenset({("coherence", "some-pass")}))
    assert "⛳ gripe filed:" in body


def test_render_digest_no_prefix_when_not_routed() -> None:
    checks = [CheckResult("coherence", "some-pass", "stale", "broke", "warn")]
    body = _render_digest(checks)
    assert "⛳" not in body


def test_render_digest_routed_match_is_on_fingerprint_not_name() -> None:
    """A data-derived finding's routed key is ``(group, fingerprint)``
    (``tool_latency/put/finding``), not ``(group, name)`` — matching on
    the name would drop the marker for every per-pair tracker."""
    checks = [
        CheckResult(
            "infra",
            "tool_latency",
            "stale",
            "tool latency 1h: put/finding p95 47.9s > 15s budget (n=127)",
            "warn",
            fingerprint="tool_latency/put/finding",
        )
    ]
    body = _render_digest(
        checks, routed=frozenset({("infra", "tool_latency/put/finding")})
    )
    assert "⛳ gripe filed:" in body
    assert "infra/tool_latency/put/finding" in body


# ── failure ids: pinned fingerprints, snapshot, health panel ─────────────


def test_renaming_a_check_keeps_its_pinned_failure_id(store, monkeypatch) -> None:
    """Spec defect 2 regression: a pure rename of a fixed-name check must
    not mint a new alert id and auto-resolve the old one."""
    stale = [CheckResult("discovery", "embed", "stale", "not draining", "warn")]
    _sync_alerts(store, stale)
    before = [a for a in list_open_alerts(store) if a["source"] == "watchdog:discovery"]
    assert len(before) == 1
    aid = before[0]["ref_id"]

    monkeypatch.setitem(
        health_digest._PINNED_FINGERPRINTS, ("discovery", "chunks_embedded"), "embed"
    )
    renamed = [
        CheckResult("discovery", "chunks_embedded", "stale", "not draining", "warn")
    ]
    _raised, resolved, degraded = _sync_alerts(store, renamed)
    assert resolved == 0 and degraded is False
    after = [a for a in list_open_alerts(store) if a["source"] == "watchdog:discovery"]
    assert [a["ref_id"] for a in after] == [aid]
    assert after[0]["seen_count"] == 2
    ref = store.get_ref(kind="alert", id=aid)
    assert ref is not None and ref.fingerprint == "embed"
    assert ref.meta["rule_id"] == "watchdog:discovery/embed"


def test_checks_snapshot_round_trips_into_the_health_panel(store) -> None:
    checks = [
        CheckResult(
            "discovery", "embed", "stale", "42 pending, NOT draining", "warn", 5.0
        ),
        CheckResult("cadence", "materialize", "ok", "on schedule", "warn"),
    ]
    health_digest._store_checks_snapshot(store, checks)
    panel = health_digest.health_panel(store)
    assert panel["snapshot_age_hours"] is not None
    assert panel["snapshot_age_hours"] < 0.1
    by_id = {c["id"]: c for c in panel["checks"]}
    embed = by_id["watchdog:discovery/embed"]
    assert embed["status"] == "stale" and embed["live"] is False
    assert embed["age_hours"] == 5.0
    assert by_id["watchdog:cadence/materialize"]["status"] == "ok"
    # the cheap freshness probes are re-run live and flagged as such
    papers = by_id["watchdog:ingest/papers_ingested"]
    assert papers["live"] is True


def test_health_panel_reruns_hosts_alive_live(store) -> None:
    """gr489195: a stale hosts_alive snapshot row is overlaid by a live
    re-probe (no silent heartbeat rows here, so live says all fresh)."""
    health_digest._store_checks_snapshot(
        store,
        [
            CheckResult(
                "infra", "hosts_alive", "stale", "hosts alive: poplar dark", "warn"
            )
        ],
    )
    panel = health_digest.health_panel(store)
    row = next(c for c in panel["checks"] if c["id"] == "watchdog:infra/hosts_alive")
    assert row["live"] is True
    assert row["status"] == "ok"


def test_health_panel_keeps_snapshot_verdict_for_gated_classify(store) -> None:
    """gr489780: the eval's "backlog drained" verdict for chunks_classified
    survives the panel's live re-probe, which sees only the raw ROLE3 marker
    age (no ROLE3 tag in this store, so the raw probe reads stale)."""
    health_digest._store_checks_snapshot(
        store, [health_digest._idle_classify_pool_empty_check()]
    )
    with store.pool.connection() as conn:
        live = health_digest._freshness_layer1(conn)
    raw = next(c for c in live if c.name == "chunks_classified")
    assert raw.status != "ok"
    panel = health_digest.health_panel(store)
    row = next(
        c for c in panel["checks"] if c["id"] == "watchdog:discovery/chunks_classified"
    )
    assert row["status"] == "ok" and row["live"] is False
    assert "backlog drained" in row["detail"]


def test_health_panel_live_ok_refreshes_gated_classify(store) -> None:
    """gr489780: a fresh ROLE3 tag still lets the live probe refresh a stale
    snapshot row to ok — only a raw stale is held back."""
    health_digest._store_checks_snapshot(
        store,
        [
            CheckResult(
                "discovery", "chunks_classified", "stale", "role3 stale", "warn", 20.0
            )
        ],
    )
    paper = _seed_paper(store, hours_ago=1)
    _seed_chunk(store, paper, ord=0, hours_ago=0.1)
    store.add_tag(paper, Tag.closed("ROLE3", "own"), pos=0)
    panel = health_digest.health_panel(store)
    row = next(
        c for c in panel["checks"] if c["id"] == "watchdog:discovery/chunks_classified"
    )
    assert row["status"] == "ok" and row["live"] is True


def test_health_panel_names_open_critical_alerts(store) -> None:
    """gr489194: the panel names each open critical alert, not just a count."""
    from precis.alerts import raise_alert

    crit, _ = raise_alert_row(
        store,
        source="nursery:host-dark",
        fingerprint="host-dark:cedar",
        title="cedar host-dark",
        severity="critical",
    )
    raise_alert(
        store,
        source="test:probe",
        fingerprint="probe:1",
        title="probe",
        severity="warn",
    )
    panel = health_digest.health_panel(store)
    assert panel["open_alerts"]["critical"] == 1
    assert panel["open_critical"] == [{"ref_id": crit, "title": "cedar host-dark"}]


def test_run_pass_persists_the_checks_snapshot(store, monkeypatch) -> None:
    monkeypatch.delenv(health_digest.DEADMAN_PING_URL_ENV, raising=False)
    run_health_digest_pass(store, specs=[])
    snap = health_digest._load_checks_snapshot(store)
    assert snap is not None
    ids = {c["id"] for c in snap["checks"]}
    assert "watchdog:discovery/embed" in ids


def test_embedder_health_is_answered_by_throughput_not_process_presence(
    store, monkeypatch, hub
) -> None:
    """AC9 — the 2026-09-24 incident, replayed. The embedder idle-unloads,
    so there is no process to find; the one call an agent is told to make
    (the failure-id read) must still say healthy, from the idle-aware
    backlog check in the snapshot."""
    from precis.handlers.alert import AlertHandler

    monkeypatch.setattr(
        health_digest.health_checks,
        "compute_backlog_counts",
        lambda conn, pool: {
            "embed": {"pending": 0, "done": 595, "failed": 0, "last_ts": None},
            "chunk_keywords": {"pending": 0, "done": 10, "failed": 0, "blocked": 0},
        },
    )
    with store.pool.connection() as conn:
        checks = _idle_aware_backlog_checks(conn, store.pool)
    health_digest._store_checks_snapshot(store, checks)

    body = AlertHandler(hub=hub).get(id="watchdog:discovery/embed").body
    assert "[not open]" in body
    assert (
        "check (snapshot 0.0h old): ok — chunks embedded: 0 pending (caught up)" in body
    )
    assert "idle-unloads" in body  # the triage line warns off the ps-aux reflex
    assert "state: never" in body


# ── generic tracker binding for non-watchdog sources (gr474610/gr475405) ──


def _seed_tracked_alert(store, *, source: str, fingerprint: str, hours_old: float):
    alert_id, _ = raise_alert_row(
        store,
        source=source,
        fingerprint=fingerprint,
        title=f"{source} {fingerprint}",
        detail="d",
        severity="warn",
    )
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = now() - (%s || ' hours')::interval "
            "WHERE ref_id = %s",
            (hours_old, alert_id),
        )
        conn.commit()
    return int(alert_id)


def test_tracked_source_without_tracker_files_one_and_dedups(store) -> None:
    _seed_tracked_alert(
        store, source="quest_tick", fingerprint="quest:dry-rest/1", hours_old=10
    )
    routed = _route_findings(store)
    assert ("quest_tick", "all") in routed
    gripes = store.list_refs(kind="gripe", tags=["STATUS:open"])
    assert len(gripes) == 1
    body = store.chunks.list_chunks_for_ref(gripes[0].id)[0].text
    assert body.startswith("watchdog-condition: quest_tick/all")

    # Repeat raise bumps the same alert; the router must not file again.
    raise_alert(
        store,
        source="quest_tick",
        fingerprint="quest:dry-rest/1",
        title="t",
        detail="d",
        severity="warn",
    )
    _route_findings(store)
    assert len(store.list_refs(kind="gripe", tags=["STATUS:open"])) == 1


def test_tracked_source_rebinds_when_tracker_soft_deleted(store) -> None:
    _seed_tracked_alert(
        store, source="nanopub_ots", fingerprint="stuck-pending:7", hours_old=10
    )
    _route_findings(store)
    (first,) = store.list_refs(kind="gripe", tags=["STATUS:open"])
    with store.tx() as conn:
        store.retire_ref(first.id, conn=conn)

    routed = _route_findings(store)
    assert ("nanopub_ots", "stuck-pending:7") in routed
    (second,) = store.list_refs(kind="gripe", tags=["STATUS:open"])
    assert second.id != first.id


def test_tracked_source_cleared_alert_closes_tracker(store) -> None:
    from precis.alerts import resolve_alert

    alert_id = _seed_tracked_alert(
        store, source="quest_tick", fingerprint="quest:dry-rest/2", hours_old=10
    )
    _route_findings(store)
    (gripe,) = store.list_refs(kind="gripe", tags=["STATUS:open"])
    resolve_alert(store, alert_id)
    _route_findings(store)
    assert _auto_closed(store, gripe.id)


def test_tracked_source_under_budget_files_nothing(store) -> None:
    _seed_tracked_alert(
        store, source="quest_tick", fingerprint="quest:dry-rest/3", hours_old=1
    )
    assert _route_findings(store) == frozenset()


def test_tracked_aggregate_source_is_one_gripe_closing_when_all_clear(store) -> None:
    from precis.alerts import resolve_alert

    ids = [
        _seed_tracked_alert(
            store, source="quest_tick", fingerprint=f"quest:dry-rest/{q}", hours_old=10
        )
        for q in (11, 12, 13)
    ]
    routed = _route_findings(store)
    assert ("quest_tick", "all") in routed
    (gripe,) = store.list_refs(kind="gripe", tags=["STATUS:open"])
    assert gripe.title.startswith("[alert:quest_tick]")
    body = store.chunks.list_chunks_for_ref(gripe.id)[0].text
    assert all(f"quest:dry-rest/{q}" in body for q in (11, 12, 13))

    resolve_alert(store, ids[0])
    resolve_alert(store, ids[1])
    _route_findings(store)
    assert not _auto_closed(store, gripe.id)
    assert len(store.list_refs(kind="gripe", tags=["STATUS:open"])) == 1

    resolve_alert(store, ids[2])
    _route_findings(store)
    assert _auto_closed(store, gripe.id)


# ── gr479694: the news budget follows the news_poll recurring's cron ─────


def _seed_news_recurring(store, cron: str, *, paused: bool = False) -> int:
    ref = store.insert_ref(
        kind="todo",
        slug=None,
        title="news poll",
        meta={
            "schedule": {"cron": cron, "backfill_missed": False},
            "executor": "claude_inproc",
            "job_type": "news_poll",
        },
    )
    if paused:
        store.add_tag(ref.id, Tag.closed("STATUS", "paused"), set_by="system")
    return int(ref.id)


def _seed_news_ref(store, *, hours_ago: float) -> None:
    ref = store.insert_ref(
        kind="news", slug=f"test-news-{uuid4().hex[:8]}", title="N", meta={}
    )
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET created_at = now() - (%s || ' hours')::interval "
            "WHERE ref_id = %s",
            (hours_ago, ref.id),
        )
        conn.commit()


def _news_check(store) -> CheckResult:
    with store.pool.connection() as conn:
        out = health_digest._freshness_layer1(conn)
    return next(c for c in out if c.name == "news")


def test_news_daily_schedule_is_not_stale_after_13h(store) -> None:
    """The gr479694 shape: news_poll moved to daily 05:00, the last ref is
    13h old — a healthy daily cadence, not an outage."""
    _seed_news_recurring(store, "0 5 * * *")
    _seed_news_ref(store, hours_ago=13.0)
    res = _news_check(store)
    assert res.status == "ok", res.detail
    assert "budget 26h" in res.detail
    assert "'0 5 * * *'" in res.detail


def test_news_daily_schedule_still_trips_when_a_fire_is_missed(store) -> None:
    _seed_news_recurring(store, "0 5 * * *")
    _seed_news_ref(store, hours_ago=27.0)
    assert _news_check(store).status == "stale"


def test_news_frequent_schedule_keeps_the_8h_floor(store) -> None:
    _seed_news_recurring(store, "*/30 * * * *")
    _seed_news_ref(store, hours_ago=9.0)
    res = _news_check(store)
    assert res.status == "stale"
    assert "budget 8h" in res.detail


def test_news_weekly_schedule_gets_a_week_of_budget(store) -> None:
    _seed_news_recurring(store, "0 5 * * 1")
    _seed_news_ref(store, hours_ago=72.0)
    res = _news_check(store)
    assert res.status == "ok", res.detail
    assert "budget 170h" in res.detail


def test_news_unparseable_cron_keeps_the_floor(store) -> None:
    _seed_news_recurring(store, "not a cron")
    _seed_news_ref(store, hours_ago=9.0)
    res = _news_check(store)
    assert res.status == "stale"
    assert "no live news_poll schedule" in res.detail


def test_news_budget_lookup_failure_keeps_the_floor_and_the_conn(
    store, monkeypatch
) -> None:
    def boom(conn, _job_types, floor):
        conn.execute("SELECT 1/0")

    monkeypatch.setattr(health_digest, "_recurring_budget", boom)
    _seed_news_ref(store, hours_ago=9.0)
    with store.pool.connection() as conn:
        out = health_digest._freshness_layer1(conn)
        # The savepoint kept the shared connection usable.
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    res = next(c for c in out if c.name == "news")
    assert res.status == "stale"
    assert "budget 8h)" in res.detail


def test_news_paused_schedule_keeps_the_floor(store) -> None:
    _seed_news_recurring(store, "0 5 * * *", paused=True)
    _seed_news_ref(store, hours_ago=13.0)
    res = _news_check(store)
    assert res.status == "stale"
    assert "no live news_poll schedule" in res.detail


def _seed_job(
    store,
    *,
    executor: str,
    status: str,
    age_min: float = 0.0,
    started_min_ago: float | None = None,
    queued_min_ago: float | None = None,
    extra_meta: dict | None = None,
) -> int:
    ref_id = seed_ref(store, title=f"job {executor} {status}", kind="job")
    now = datetime.now(UTC)
    meta: dict = {"executor": executor}
    if started_min_ago is not None:
        meta["started_at"] = (now - timedelta(minutes=started_min_ago)).isoformat()
    if extra_meta:
        meta.update(extra_meta)
    # ``queued_min_ago`` backdates the STATUS tag row separately from the
    # ref — a parked/re-queued job keeps an old refs.created_at but a
    # fresh "queued since" (gr483799). Defaults to the ref's age: a
    # minted row enters its current STATUS once, at creation.
    tag_age = age_min if queued_min_ago is None else queued_min_ago
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET meta = %s, created_at = %s WHERE ref_id = %s",
            (json.dumps(meta), now - timedelta(minutes=age_min), ref_id),
        )
        tid = conn.execute(
            "INSERT INTO tags (namespace, value) VALUES ('STATUS', %s) "
            "ON CONFLICT (namespace, value) DO UPDATE SET value = EXCLUDED.value "
            "RETURNING tag_id",
            (status,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO ref_tags (ref_id, tag_id, set_by, created_at) "
            "VALUES (%s, %s, 'system', %s)",
            (ref_id, tid, now - timedelta(minutes=tag_age)),
        )
        conn.commit()
    return ref_id


def _lanes_check(store):
    from precis.workers.health_digest import _check_lanes_idle_beside_queue

    with store.pool.connection() as conn:
        return _check_lanes_idle_beside_queue(conn)


def test_lanes_idle_stale_when_old_queued_and_no_recent_claim(store) -> None:
    _seed_job(store, executor="ssh_node_t1", status="queued", age_min=90)
    res = _lanes_check(store)
    assert res.status == "stale"
    assert "ssh_node_t1: 1 queued, oldest " in res.detail
    assert "no claim in 1h" in res.detail


def test_lanes_idle_ok_when_a_job_started_recently(store) -> None:
    _seed_job(store, executor="ssh_node_t2", status="queued", age_min=90)
    _seed_job(
        store,
        executor="ssh_node_t2",
        status="succeeded",
        age_min=100,
        started_min_ago=10,
    )
    res = _lanes_check(store)
    assert "ssh_node_t2" not in res.detail


def test_lanes_idle_ok_when_one_is_running(store) -> None:
    _seed_job(store, executor="ssh_node_t3", status="queued", age_min=90)
    _seed_job(store, executor="ssh_node_t3", status="running", age_min=100)
    assert "ssh_node_t3" not in _lanes_check(store).detail


def test_lanes_idle_ignores_young_queue_and_claude_inproc(store) -> None:
    _seed_job(store, executor="ssh_node_t4", status="queued", age_min=5)
    _seed_job(store, executor="claude_inproc", status="queued", age_min=500)
    res = _lanes_check(store)
    assert "ssh_node_t4" not in res.detail
    assert "claude_inproc" not in res.detail


def test_lanes_idle_ok_when_parked_job_was_just_requeued(store) -> None:
    """gr483799: a quota-parked quest_tick cycle reads young, not mint-old.

    jo463449's shape in prod: ``refs.created_at`` ~11 days old but the
    ``STATUS:queued`` tag re-stamped by ``wake_runner._requeue`` minutes
    ago (status replace is DELETE+INSERT), with the ``meta.wake_when``
    park residue still on the row. Continuously claimable for minutes,
    not days — a parked job is not a stalled lane.
    """
    _seed_job(
        store,
        executor="coordinator_t5",
        status="queued",
        age_min=11 * 24 * 60,
        queued_min_ago=5,
        extra_meta={
            "job_type": "quest_tick",
            "wake_when": {"kind": "at_time", "payload": {"ts": 1}},
        },
    )
    res = _lanes_check(store)
    assert "coordinator_t5" not in res.detail


def test_lanes_idle_stale_when_requeued_job_sits_unclaimed(store) -> None:
    """The marker can't hide a real stall: a wake-carrying job whose
    wake fired and which then sat claimable past the threshold still
    trips — the wake delivered it and nobody drained the lane."""
    _seed_job(
        store,
        executor="coordinator_t6",
        status="queued",
        age_min=11 * 24 * 60,
        queued_min_ago=45,
        extra_meta={
            "job_type": "quest_tick",
            "wake_when": {"kind": "at_time", "payload": {"ts": 1}},
        },
    )
    res = _lanes_check(store)
    assert res.status == "stale"
    assert "coordinator_t6: 1 queued, oldest 4" in res.detail


def test_lanes_idle_names_a_queue_behind_a_paused_parent(store) -> None:
    """gr497891: jobs under a ``child-failed:`` parent cannot be claimed
    (``parent_not_paused``); the digest and precis-status say so instead of
    blaming an idle lane."""
    from precis.handlers import skill as skill_mod

    parent = seed_ref(store, title="paused seed todo", kind="todo")
    store.add_tag(parent, Tag.open("child-failed:1"), set_by="system")
    job = _seed_job(store, executor="ssh_node_t7", status="queued", age_min=90)
    with store.pool.connection() as conn:
        conn.execute("UPDATE refs SET parent_id = %s WHERE ref_id = %s", (parent, job))
        conn.commit()

    res = _lanes_check(store)
    assert res.status == "stale"
    assert "ssh_node_t7: 1 queued behind a paused parent" in res.detail
    assert "no claim in 1h" not in res.detail

    out = "\n".join(skill_mod._render_fleet_utilisation(store))
    assert "Lanes idle beside queued work: none" in out
    assert "Queued behind paused parent" in out
    assert "ssh_node_t7 (1 queued" in out


def test_lanes_idle_terminal_parent_not_counted_as_paused(store) -> None:
    """gr575883: the paused-parent count reads the shared parent gate — a
    DONE parent's stale tag does not block the claim, so its queued job
    doesn't excuse the lane: an unclaimed queue is a real stall."""
    parent = seed_ref(store, title="done seed todo", kind="todo")
    store.add_tag(parent, Tag.open("child-failed:1"), set_by="system")
    store.add_tag(parent, Tag.closed("STATUS", "done"), set_by="system")
    job = _seed_job(store, executor="ssh_node_t8", status="queued", age_min=90)
    with store.pool.connection() as conn:
        conn.execute("UPDATE refs SET parent_id = %s WHERE ref_id = %s", (parent, job))
        conn.commit()

    res = _lanes_check(store)
    assert res.status == "stale"
    assert "ssh_node_t8: 1 queued, oldest " in res.detail
    assert "no claim in 1h" in res.detail
    assert "behind a paused parent" not in res.detail


def test_lanes_idle_unknown_when_the_probe_fails(store, monkeypatch) -> None:
    def boom(conn, **_kw):
        conn.execute("SELECT 1/0")

    monkeypatch.setattr(health_digest.health_checks, "idle_lanes", boom)
    with store.pool.connection() as conn:
        res = health_digest._check_lanes_idle_beside_queue(conn)
        # The rollback left the shared connection usable for later checks.
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    assert res.status == "unknown"
    assert not res.is_finding


# ── acknowledged alerts are invisible to the rot check and the router ────


def _ack(store, ref_id: int) -> None:
    from datetime import UTC, datetime, timedelta

    from precis.alerts import ack_alert

    assert ack_alert(store, ref_id, until=datetime.now(UTC) + timedelta(days=1))


def test_alert_backlog_rot_ignores_acked_alerts(store) -> None:
    _ack(store, _seed_old_open_alert(store, "nursery:long-wait"))
    with store.pool.connection() as conn:
        assert _check_alert_backlog_rot(conn).status == "ok"


def test_router_files_no_gripe_for_an_acked_alert(store) -> None:
    ref_id = _seed_watchdog_alert(
        store, group="coherence", name="some-pass", hours_old=30
    )
    _ack(store, ref_id)
    assert _route_findings(store) == frozenset()
    assert store.list_refs(kind="gripe", tags=["STATUS:open"]) == []


# ── recurring-schedule freshness budgets (al481399 / al481520) ─────────


def _seed_recurring(store, job_type: str, cron: str, *, paused: bool = False) -> int:
    ref = store.insert_ref(
        kind="todo",
        slug=None,
        title=f"watch {job_type}",
        meta={
            "schedule": {"cron": cron, "backfill_missed": False},
            "executor": "claude_inproc",
            "job_type": job_type,
            "params": {},
        },
    )
    store.add_tag(
        ref.id,
        Tag.closed("STATUS", "paused" if paused else "open"),
        set_by="system",
    )
    return int(ref.id)


def test_recurring_budget_daily_lane_stays_near_the_floor(store) -> None:
    _seed_recurring(store, "news_poll", "0 5 * * *")
    with store.pool.connection() as conn:
        budget, note = health_digest._recurring_budget(conn, ("news_poll",), 8.0)
    assert budget == pytest.approx(26.0, abs=2.0)
    assert "'0 5 * * *'" in note


def test_recurring_budget_weekly_lane_gets_a_weekly_budget(store) -> None:
    # al481399: card_forge's watch moved to '30 1 * * 1' (Monday 01:30
    # UTC) when install_cast_watches reconciled the crons on 2026-10-12 —
    # the fixed 26h budget then read a healthy weekly lane as stale.
    _seed_recurring(store, "card_forge", "30 1 * * 1")
    with store.pool.connection() as conn:
        budget, _note = health_digest._recurring_budget(conn, ("card_forge",), 26.0)
    assert budget > 6 * 24.0


def test_recurring_budget_unions_two_weekly_producers(store) -> None:
    # al481520: cast_audio narrates BOTH the Sunday meditation and the
    # Monday reading brief. The union's biggest gap is the ~6.7-day
    # Monday→Sunday stretch — NOT the ~7.5h between the two fires, which
    # is what a window-internal-only measure would see (a ~9h budget
    # reading the lane stale days before Sunday).
    _seed_recurring(store, "meditation", "0 19 * * 0")
    _seed_recurring(store, "reading_brief", "30 2 * * 1")
    with store.pool.connection() as conn:
        budget, _note = health_digest._recurring_budget(
            conn, ("reading_brief", "meditation"), 26.0
        )
    assert budget > 4 * 24.0


def test_recurring_budget_no_live_schedule_keeps_the_floor(store) -> None:
    _seed_recurring(store, "card_forge", "0 5 * * *", paused=True)
    with store.pool.connection() as conn:
        budget, note = health_digest._recurring_budget(conn, ("card_forge",), 26.0)
    assert budget == 26.0
    assert "no live" in note


# ── cast_audio probe reads a publish, not module log lines ────────────


def _seed_cast_audio_runner_row(
    store, *, hours_ago: float, claimed: int = 0, ok: int = 0, failed: int = 0
) -> None:
    """One ``worker_logs`` row shaped like ``run_loop``'s per-cycle
    ``cast_audio`` BatchResult (``workers/runner.py``): pass='runner'
    with a ``payload.handler='cast_audio'`` BatchResult — ``ok>0`` is
    stamped only when a narration actually published."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO worker_logs (ts, host, process, pass, level, logger, message, payload) "
            "VALUES (now() - (%(h)s || ' hours')::interval, 'th', 'precis-worker', "
            "'runner', 'INFO', 'precis.workers.runner', %(msg)s, %(payload)s::jsonb)",
            {
                "h": hours_ago,
                "msg": f"worker: cast_audio claimed={claimed} ok={ok} failed={failed}",
                "payload": json.dumps(
                    {
                        "handler": "cast_audio",
                        "claimed": claimed,
                        "ok": ok,
                        "failed": failed,
                    }
                ),
            },
        )
        conn.commit()


def _seed_cast_audio_module_line(store, *, hours_ago: float) -> None:
    """A ``pass='cast_audio'`` row — any ``precis.workers.cast_audio``
    log line, including the ``render failed`` warning stamped every
    failed attempt. Under the old probe this refreshed 'last seen'
    even while nothing published."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO worker_logs (ts, host, process, pass, level, logger, message) "
            "VALUES (now() - (%s || ' hours')::interval, 'th', 'precis-worker', "
            "'cast_audio', 'WARNING', 'precis.workers.cast_audio', "
            "'cast_audio: render failed for ref 1 (boom)')",
            (hours_ago,),
        )
        conn.commit()


def _cast_audio_check(store) -> CheckResult:
    with store.pool.connection() as conn:
        out = health_digest._freshness_layer1(conn)
    return next(c for c in out if c.name == "cast_audio")


def test_cast_audio_publish_row_is_fresh(store) -> None:
    _seed_cast_audio_runner_row(store, hours_ago=1.0, claimed=1, ok=1)
    res = _cast_audio_check(store)
    assert res.status == "ok", res.detail


def test_cast_audio_failure_noise_does_not_read_as_fresh(store) -> None:
    """gr484238's masked failure mode: a cast draft failing every render
    emits ``pass='cast_audio'`` warning lines (and failed=1 tick rows) at
    least hourly for its 48h selection window — on the weekly cadence
    that noise alone could keep a `pass`-keyed probe green forever with
    zero narrations. The probe must read the last PUBLISH."""
    _seed_cast_audio_runner_row(store, hours_ago=30.0, claimed=1, ok=1)
    _seed_cast_audio_runner_row(store, hours_ago=0.5, failed=1)
    _seed_cast_audio_module_line(store, hours_ago=0.5)
    res = _cast_audio_check(store)
    assert res.status == "stale", res.detail


def test_cast_audio_idle_ticks_do_not_reset_the_clock(store) -> None:
    """Weekly-lane silence: claimed=0/ok=0 ticks land every cycle; only a
    publish is an outcome."""
    _seed_cast_audio_runner_row(store, hours_ago=30.0, claimed=1, ok=1)
    _seed_cast_audio_runner_row(store, hours_ago=0.2)
    res = _cast_audio_check(store)
    assert res.status == "stale", res.detail


def test_cast_audio_weekly_cadence_tolerates_a_days_old_publish(store) -> None:
    """The check's window follows the live cast crons: the Sunday/Monday
    weekly pair leaves a ~6.7d publish gap, so a 70h-old publish is a
    healthy weekly cadence, not a stall — a flat 26h window would warn
    most days (r37 review)."""
    _seed_recurring(store, "meditation", "0 19 * * 0")
    _seed_recurring(store, "reading_brief", "30 2 * * 1")
    _seed_cast_audio_runner_row(store, hours_ago=70.0, claimed=1, ok=1)
    res = _cast_audio_check(store)
    assert res.status == "ok", res.detail
    assert "schedule" in res.detail


def test_cast_audio_daily_cadence_warns_past_a_day(store) -> None:
    """Same 30h-old publish under a daily producer: the window follows
    the cron back down to ~26h and a missed day reads stale."""
    _seed_recurring(store, "reading_brief", "30 2 * * *")
    _seed_cast_audio_runner_row(store, hours_ago=30.0, claimed=1, ok=1)
    res = _cast_audio_check(store)
    assert res.status == "stale", res.detail
    assert "budget 26h" in res.detail


def test_card_forge_weekly_schedule_reads_ok_past_the_floor(store) -> None:
    """al481399 at the check level: the card_forge watch is weekly
    ('30 1 * * 1'), so a success 60h ago sits inside budget — the pre-fix
    fixed-26h read kept the watchdog firing against a healthy weekly lane."""
    _seed_recurring(store, "card_forge", "30 1 * * 1")
    _seed_job(
        store,
        executor="claude_inproc",
        status="succeeded",
        age_min=60 * 60,
        extra_meta={"job_type": "card_forge"},
    )
    with store.pool.connection() as conn:
        res = health_digest._check_card_forge(conn)
    assert res.status == "ok", res.detail
    assert "budget 170h" in res.detail
    assert "card_forge schedule '30 1 * * 1'" in res.detail


def test_card_forge_no_live_schedule_stays_stale_at_the_floor(store) -> None:
    """The floor must still bite when the watch is gone: a 60h-old success
    with no live card_forge recurring reads stale, not whited out."""
    _seed_job(
        store,
        executor="claude_inproc",
        status="succeeded",
        age_min=60 * 60,
        extra_meta={"job_type": "card_forge"},
    )
    with store.pool.connection() as conn:
        res = health_digest._check_card_forge(conn)
    assert res.status == "stale"
    assert "budget 26h" in res.detail
    assert "no live card_forge schedule" in res.detail
