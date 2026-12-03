"""Condition registry + bounded_heal (self-healing-spine Layer 2, slice 3).

The declarative probe rows (pass-dead-on-host / rescue-pass-cadence /
pass-wedged / llm-degraded / dead-generation-claims), their mapping onto
the health_digest CheckResult lifecycle, and the bounded heal arm
(attempt budget + cooldown + cap-then-gripe + CAS race safety +
restart-once whitelist, dark by default).
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta

import pytest
from psycopg.types.json import Jsonb

from precis.alert_ids import ALERT_RULES
from precis.dispatch import Hub
from precis.handlers.quest import QuestHandler
from precis.quest import loop as loop_mod
from precis.store import Store
from precis.store.types import Tag
from precis.workers.bounded_heal import HealSpec, run_bounded_heal
from precis.workers.conditions import (
    CONDITIONS,
    Condition,
    ConditionFinding,
    HealRequest,
    _handler_service,
    _liveness_handler_names,
    _probe_backup_failed,
    _probe_backup_stale,
    _probe_dead_generation_claims,
    _probe_deploy_fleet,
    _probe_limiter_bypassed,
    _probe_limiter_host_cap,
    _probe_limiter_refusing,
    _probe_llm_degraded,
    _probe_local_serving_pressure,
    _probe_pass_dead,
    _probe_pass_wedged,
    _probe_quest_tick_stalled,
    _probe_rescue_cadence,
    _probe_settings_env_shadowed,
    run_condition_checks,
    run_condition_heals,
)

pytestmark = pytest.mark.db

_HOST = "cond-test-host"
_PROC = "precis-worker"


def _uniq(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _seed_heartbeat(store: Store, *, meta: dict | None = None) -> None:
    with store.pool.connection() as conn:
        conn.execute("DELETE FROM host_heartbeat WHERE host = %s", (_HOST,))
        conn.execute(
            "INSERT INTO host_heartbeat (host, ts, meta) VALUES (%s, now(), %s::jsonb)",
            (_HOST, json.dumps(meta or {})),
        )
        conn.commit()


#: service_config rows _seed_pass_logs registered for its handler —
#: dropped by the teardown below so the shared DB keeps no residue.
_registered_services: set[tuple[str, str]] = set()


@pytest.fixture(autouse=True)
def _drop_seeded_services(store: Store):
    yield
    if _registered_services:
        with store.pool.connection() as conn:
            for host, service in _registered_services:
                conn.execute(
                    "DELETE FROM service_config WHERE host = %s AND service = %s",
                    (host, service),
                )
            conn.commit()
        _registered_services.clear()


def _seed_pass_logs(
    store: Store,
    handler: str,
    *,
    n: int,
    last_age_s: float,
    process: str = _PROC,
    registered: bool = True,
    replace: bool = True,
) -> None:
    """n rows over the past 7 days for (host, proc, handler), the newest
    ``last_age_s`` old — the every-cycle BatchResult log shape.

    ``registered`` (default) plants a ``service_config`` row, which makes
    dynamic axis names eligible for the probe. ``replace`` (default) first
    drops the handler's rows on the host; ``replace=False`` adds a second
    process's history."""
    with store.pool.connection() as conn:
        if replace:
            conn.execute(
                "DELETE FROM worker_logs WHERE host = %s AND payload->>'handler' = %s",
                (_HOST, handler),
            )
        if registered:
            conn.execute(
                "INSERT INTO service_config (host, service, prio) "
                "VALUES ('*', %s, 1) ON CONFLICT (host, service) "
                "DO UPDATE SET prio = 1",
                (handler,),
            )
            _registered_services.add(("*", handler))
        conn.execute(
            "INSERT INTO worker_logs (ts, host, process, level, logger, message, payload) "
            "SELECT now() - make_interval(secs => %(last)s) "
            "       - (gs || ' hours')::interval, "
            "       %(host)s, %(proc)s, 'INFO', 'precis.workers.runner', "
            "       'worker: batch', "
            "       jsonb_build_object('handler', %(handler)s::text, 'claimed', 0, "
            "                          'ok', 0, 'failed', 0) "
            "  FROM generate_series(0, %(n)s - 1) gs",
            {
                "last": last_age_s,
                "host": _HOST,
                "proc": process,
                "handler": handler,
                "n": n,
            },
        )
        conn.commit()


def _mk_quest(store: Store, text: str) -> int:
    h = QuestHandler(hub=Hub(store=store))
    resp = h.put(text=text)
    m = re.search(r"\bqu(\d+)\b", resp.body)
    assert m is not None, resp.body
    return int(m.group(1))


def _set_status(store: Store, ref_id: int, status: str) -> None:
    store.add_tag(
        ref_id,
        Tag.closed("STATUS", status),
        set_by="agent",
        replace_prefix=True,
    )


def _age_status(store: Store, ref_id: int, age_sql: str) -> None:
    """Backdate ``ref_id``'s current STATUS tag row's ``created_at``
    server-side (e.g. ``'2 minutes'``) — same trick as
    ``tests/test_quest_loop.py``'s helper, works for a quest's
    STATUS:active tag or a job's STATUS: terminal tag alike."""
    with store.pool.connection() as conn:
        conn.execute(
            """
            UPDATE ref_tags rt SET created_at = (now() - (%s)::interval)
              FROM tags t
             WHERE rt.tag_id = t.tag_id AND t.namespace = 'STATUS'
               AND rt.ref_id = %s
            """,
            (age_sql, ref_id),
        )
        conn.commit()


def _set_rest_reason(store: Store, job_id: int, reason: str) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET meta = meta || %s::jsonb WHERE ref_id = %s",
            (Jsonb({"rest_reason": reason}), job_id),
        )
        conn.commit()


# ── pass-dead-on-host ────────────────────────────────────────────────────


def test_pass_dead_fires_for_silent_handler_on_live_host(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = _uniq("axis:classifyish")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_BUDGET_S", "3600")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", "5")
    _seed_heartbeat(store)
    _seed_pass_logs(store, handler, n=10, last_age_s=4 * 3600.0)
    found = [f for f in _probe_pass_dead(store) if handler in f.key]
    assert len(found) == 1
    assert found[0].heal == HealRequest("restart-worker", _HOST, _PROC)
    assert "silent" in found[0].detail


def test_pass_dead_quiet_when_handler_recent(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = _uniq("axis:livepass")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_BUDGET_S", "3600")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", "5")
    _seed_heartbeat(store)
    _seed_pass_logs(store, handler, n=10, last_age_s=60.0)
    assert [f for f in _probe_pass_dead(store) if handler in f.key] == []


@pytest.mark.parametrize(
    ("handler", "min_rows", "last_age_s", "logger", "fires"),
    [
        ("gripe_autoclose", 5, 60, "precis.workers.scheduler", False),
        ("run_quality", 5, 60, "precis.workers.scheduler", False),
        ("transcript_audit", 5, 60, "precis.workers.scheduler", False),
        ("lane_health", 150, 6 * 3600, "precis.workers.scheduler", False),
        ("lane_health", 5, 6 * 3600, "precis.workers.scheduler", True),
        ("lane_health", 5, 60, "precis.workers.runner", True),
        ("fetch_oa", 5, 60, "precis.workers.scheduler", True),
    ],
    ids=["fast", "rq", "ta", "slow", "over-budget", "non-cadence-row", "host-local"],
)
def test_pass_dead_follows_scheduler_outcomes_across_hosts(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    min_rows: int,
    last_age_s: float,
    logger: str,
    fires: bool,
) -> None:
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_BUDGET_S", "3600")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", str(min_rows))
    remote = _uniq("cond-test-peer")
    key = f"pass-dead:{_HOST}/{_PROC}/{handler}"
    _seed_heartbeat(store)
    _seed_pass_logs(store, handler, n=60, last_age_s=15 * 3600, registered=False)
    assert any(f.key == key for f in _probe_pass_dead(store))
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO worker_logs (ts, host, process, level, logger, message, payload) "
            "VALUES (now() - make_interval(secs => %s), %s, %s, 'INFO', %s, %s, %s)",
            (
                last_age_s,
                remote,
                _PROC,
                logger,
                f"scheduler: cadence {handler} outcome claimed=1 ok=1 failed=0",
                Jsonb({"handler": handler, "claimed": 1, "ok": 1, "failed": 0}),
            ),
        )
        conn.commit()
    try:
        assert any(f.key == key for f in _probe_pass_dead(store)) == fires
    finally:
        with store.pool.connection() as conn:
            conn.execute("DELETE FROM worker_logs WHERE host = %s", (remote,))
            conn.commit()


@pytest.mark.parametrize(
    ("handler", "suppressed"),
    [("run_quality", True), ("transcript_audit", True), ("idea_feed", False)],
    ids=["model-free", "transcript-audit", "spending"],
)
def test_pass_dead_follows_lease_clock_when_outcome_row_missing(
    store: Store, monkeypatch: pytest.MonkeyPatch, handler: str, suppressed: bool
) -> None:
    """gr834849: a relocated cadence stays live fleet-wide even when its
    outcome rows never reach ``worker_logs`` (demoted flush, or an older
    emitter without the liveness payload). ``scheduler_leases`` is stamped
    synchronously by the won claim, so it proves the cadence relocated
    rather than died."""
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_BUDGET_S", "3600")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", "5")
    key = f"pass-dead:{_HOST}/{_PROC}/{handler}"
    _seed_heartbeat(store)
    _seed_pass_logs(store, handler, n=60, last_age_s=15 * 3600)
    assert any(f.key == key for f in _probe_pass_dead(store))
    with store.pool.connection() as conn:
        prior = conn.execute(
            "SELECT interval_s, next_fire_at, last_fired_at, last_host "
            "FROM scheduler_leases WHERE name = %s",
            (handler,),
        ).fetchone()
        conn.execute(
            "INSERT INTO scheduler_leases "
            "(name, interval_s, next_fire_at, last_fired_at, last_host) "
            "VALUES (%s, 1800, now() + interval '30 minutes', "
            "        now() - interval '60 seconds', %s) "
            "ON CONFLICT (name) DO UPDATE SET "
            "last_fired_at = EXCLUDED.last_fired_at, "
            "last_host = EXCLUDED.last_host",
            (handler, _uniq("cond-test-peer")),
        )
        conn.commit()
    try:
        # A fresh claim suppresses the silence only for a model-free cadence:
        # a spending one claims before the daily-ceiling skip (proves nothing).
        got = [f for f in _probe_pass_dead(store) if f.key == key]
        assert (got == []) is suppressed
        # A stale lease never does: the cadence is fleet-dead, not relocated.
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE scheduler_leases SET last_fired_at = now() - interval '15 hours' "
                "WHERE name = %s",
                (handler,),
            )
            conn.commit()
        assert any(f.key == key for f in _probe_pass_dead(store))
    finally:
        with store.pool.connection() as conn:
            if prior is None:
                conn.execute("DELETE FROM scheduler_leases WHERE name = %s", (handler,))
            else:
                conn.execute(
                    "UPDATE scheduler_leases SET interval_s = %s, next_fire_at = %s, "
                    "last_fired_at = %s, last_host = %s WHERE name = %s",
                    (*prior, handler),
                )
            conn.commit()


def test_pass_dead_slow_tier_fires_after_outage_past_7d_window(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr500868: a low-traffic pass (under the 150-rows/7d floor) silent for
    9 days has an EMPTY 7d history; the 30d slow tier still sees it."""
    handler = _uniq("axis:slowdead")
    monkeypatch.delenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", raising=False)
    _seed_heartbeat(store)
    _seed_pass_logs(store, handler, n=60, last_age_s=9 * 86400.0)
    found = [f for f in _probe_pass_dead(store) if handler in f.key]
    assert len(found) == 1
    assert found[0].heal == HealRequest("restart-worker", _HOST, _PROC)


def test_pass_dead_slow_tier_quiet_within_slow_budget(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Silence under the 12h slow budget is an ordinary quiet stretch."""
    handler = _uniq("axis:slowquiet")
    monkeypatch.delenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", raising=False)
    _seed_heartbeat(store)
    _seed_pass_logs(store, handler, n=60, last_age_s=6 * 3600.0)
    assert [f for f in _probe_pass_dead(store) if handler in f.key] == []


def test_pass_dead_slow_tier_stops_after_max_silence(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The slow tier ignores even configured handlers beyond its silence cap."""
    handler = _uniq("axis:slowgone")
    monkeypatch.delenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", raising=False)
    _seed_heartbeat(store)
    _seed_pass_logs(store, handler, n=60, last_age_s=20 * 86400.0)
    assert [f for f in _probe_pass_dead(store) if handler in f.key] == []


def test_pass_dead_slow_tier_ignores_rare_handlers(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = _uniq("axis:rare")
    monkeypatch.delenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", raising=False)
    _seed_heartbeat(store)
    _seed_pass_logs(store, handler, n=5, last_age_s=9 * 86400.0)
    assert [f for f in _probe_pass_dead(store) if handler in f.key] == []


def test_pass_dead_ignores_a_ghost_handler_name(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr501991: ``_orcid_enrich_pass`` rows were minted only by the
    stuck-pass warning's ``__name__`` keying while the pass logged
    ``orcid_enrich``; when the pass stopped hanging, the ghost name went
    silent and pass-dead fired on a name nothing writes. An unregistered
    handler name never fires — on either tier."""
    ghost = _uniq("_ghost_pass")
    monkeypatch.delenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", raising=False)
    _seed_heartbeat(store)
    _seed_pass_logs(store, ghost, n=60, last_age_s=5 * 86400.0, registered=False)
    assert [f for f in _probe_pass_dead(store) if ghost in f.key] == []


def test_pass_dead_ignores_a_shadowed_service_token(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr506756: ``fetch`` is the service *token* — the pass's log
    identity is ``fetch_oa`` (``ServiceSpec.log_name``). Runner failure
    paths used to mint ``fetch`` rows, so when the deadline crashes
    stopped the token went silent and pass-dead fired on a live pass. A
    shadowed token is never emitted: its silence must not fire, while
    the real emitter's own silence still does."""
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_BUDGET_S", "3600")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", "5")
    _seed_heartbeat(store)
    _seed_pass_logs(store, "fetch", n=10, last_age_s=4 * 3600.0, registered=False)
    _seed_pass_logs(store, "fetch_oa", n=10, last_age_s=4 * 3600.0, registered=False)
    found = _probe_pass_dead(store)
    assert [f for f in found if f.key.endswith("/fetch")] == []
    assert [f for f in found if f.key.endswith("/fetch_oa")]


@pytest.mark.parametrize("handler", ["context_sentence", "topic:test"])
def test_pass_dead_ignores_non_emitters_with_saved_config(
    store: Store, monkeypatch: pytest.MonkeyPatch, handler: str
) -> None:
    """A saved priority cannot register a retired pass or a topic toggle."""
    monkeypatch.delenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", raising=False)
    _seed_heartbeat(store)
    _seed_pass_logs(store, handler, n=60, last_age_s=26.4 * 3600)
    assert handler not in _liveness_handler_names(store)
    assert not any(f.key.endswith(f"/{handler}") for f in _probe_pass_dead(store))


def test_every_liveness_watched_name_resolves_to_a_real_pass(
    store: Store,
) -> None:
    """Every ``payload.handler`` the pass-dead probe can still watch
    resolves to a real pass — a registry ``ServiceSpec`` (``name`` or
    ``log_handler``) or a configured dynamic ``axis:*`` service."""
    from precis.workers.registry import SERVICES, SERVICES_BY_NAME

    names = _liveness_handler_names(store)
    for spec in SERVICES:
        assert spec.name in names and spec.log_handler in names
    for name in names:
        assert _handler_service(name) in SERVICES_BY_NAME or name.startswith("axis:"), (
            name
        )
    assert "orcid_enrich" in names and "_orcid_enrich_pass" not in names


def test_pass_dead_quiet_when_host_dark(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead HOST is the nursery's host-dark business — this per-pass row
    must not pile on."""
    handler = _uniq("axis:darkhost")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_BUDGET_S", "3600")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", "5")
    with store.pool.connection() as conn:
        conn.execute("DELETE FROM host_heartbeat WHERE host = %s", (_HOST,))
        conn.commit()
    _seed_pass_logs(store, handler, n=10, last_age_s=4 * 3600.0)
    assert [f for f in _probe_pass_dead(store) if handler in f.key] == []


def test_pass_dead_respects_service_config_off(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """prio=0 (live off switch) means silence is deliberate, not a death."""
    handler = _uniq("axis:switchedoff")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_BUDGET_S", "3600")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", "5")
    _seed_heartbeat(store)
    _seed_pass_logs(store, handler, n=10, last_age_s=4 * 3600.0)
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO service_config (host, service, prio) VALUES (%s, %s, 0) "
            "ON CONFLICT (host, service) DO UPDATE SET prio = 0",
            (_HOST, handler),
        )
        conn.commit()
    try:
        assert [f for f in _probe_pass_dead(store) if handler in f.key] == []
    finally:
        with store.pool.connection() as conn:
            conn.execute(
                "DELETE FROM service_config WHERE host = %s AND service = %s",
                (_HOST, handler),
            )
            conn.commit()


def test_pass_dead_excuses_a_dark_host_of_a_service_gated_cadence(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr635245: the ``gripe_dispatch`` cadence is ``service=``-gated with
    ``claim_when_dark`` — a host with no ``service_config`` row skips the
    fire without claiming, so without a liveness row, while another host
    is lit. That silence is the gate, not a death. A lit host's silence
    still is one, and so is a row-less host's while no row lights the
    service anywhere (it then claims every fire)."""
    from precis.workers.service_config import set_service_prio

    handler = "gripe_dispatch"
    lit_host = "cond-test-lit-host"
    key = f"pass-dead:{_HOST}/{_PROC}/{handler}"
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_BUDGET_S", "3600")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", "5")
    _seed_heartbeat(store)
    _seed_pass_logs(store, handler, n=10, last_age_s=4 * 3600.0, registered=False)

    def fired() -> list[ConditionFinding]:
        return [f for f in _probe_pass_dead(store) if f.key == key]

    # Dark fleet-wide: the row-less host claims every fire and logs it.
    assert len(fired()) == 1

    # Another host lit: the row-less host skips before the claim.
    _registered_services.add((lit_host, handler))
    set_service_prio(store, lit_host, handler, 1)
    assert fired() == []

    # This host lit too: it fires the cadence, so its silence is a death.
    _registered_services.add((_HOST, handler))
    set_service_prio(store, _HOST, handler, 1)
    found = fired()
    assert len(found) == 1
    assert found[0].heal == HealRequest("restart-worker", _HOST, _PROC)


@pytest.mark.parametrize(
    ("handler", "rows", "fires"),
    [
        # `*` alone lights every host: this one fires the cadence.
        ("gripe_dispatch", [("*", 1)], True),
        # An exact-host 0 beats the lit `*`: this host skips, the fleet is lit.
        ("gripe_dispatch", [("*", 1), (_HOST, 0)], False),
        # No ``claim_when_dark``: a row-less host skips whatever the fleet does.
        ("gripe_triage", [], False),
        ("asks_triage", [], False),
    ],
    ids=["star-lit", "exact-zero-under-lit-star", "triage-no-row", "asks-no-row"],
)
def test_pass_dead_mirrors_the_cadence_service_gate(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    rows: list[tuple[str, int]],
    fires: bool,
) -> None:
    """gr635245: the probe resolves a ``service=``-gated cadence's rows the
    scheduler's way — exact host over ``*``, no row dark — and a cadence
    without ``claim_when_dark`` is silent on a dark host even when no row
    lights the service anywhere."""
    from precis.workers.service_config import set_service_prio

    key = f"pass-dead:{_HOST}/{_PROC}/{handler}"
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_BUDGET_S", "3600")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", "5")
    _seed_heartbeat(store)
    _seed_pass_logs(store, handler, n=10, last_age_s=4 * 3600.0, registered=False)
    for host, prio in rows:
        _registered_services.add((host, handler))
        set_service_prio(store, host, handler, prio)
    assert [f.key for f in _probe_pass_dead(store) if f.key == key] == (
        [key] if fires else []
    )


def _unit_snapshot(
    process: str = _PROC,
    *,
    active: str = "inactive",
    enabled: str = "disabled",
    age_s: float = 0,
) -> dict:
    return {
        "observed_at": (datetime.now(UTC) - timedelta(seconds=age_s)).isoformat(),
        "units": {process: {"active_state": active, "unit_file_state": enabled}},
    }


@pytest.mark.parametrize(
    "process", [_PROC, "precis-worker-compute", "precis-worker-sandbox"]
)
def test_pass_dead_parking_clears_next_probe_and_reenable_restores(
    store: Store, monkeypatch: pytest.MonkeyPatch, process: str
) -> None:
    handler = _uniq("axis:parked")
    other_handler = _uniq("axis:other-process")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_BUDGET_S", "3600")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", "5")
    _seed_heartbeat(store)
    _seed_pass_logs(store, handler, n=10, last_age_s=4 * 3600, process=process)
    _seed_pass_logs(
        store, other_handler, n=10, last_age_s=4 * 3600, process="precis-worker-other"
    )
    assert any(handler in f.key for f in _probe_pass_dead(store))

    _seed_heartbeat(store, meta={"worker_units": _unit_snapshot(process)})
    found = _probe_pass_dead(store)
    assert not any(handler in f.key for f in found)
    assert any(other_handler in f.key for f in found)

    # No history aged out: changing only unit intent restores the alert.
    _seed_heartbeat(
        store, meta={"worker_units": _unit_snapshot(process, enabled="enabled")}
    )
    assert any(handler in f.key for f in _probe_pass_dead(store))


@pytest.mark.parametrize(
    ("active", "enabled"),
    [
        ("failed", "enabled"),
        ("inactive", "enabled"),
        ("failed", "disabled"),
        ("active", "disabled"),
        ("inactive", "static"),
    ],
)
def test_pass_dead_still_expects_crashed_or_unparked_unit(
    store: Store, monkeypatch: pytest.MonkeyPatch, active: str, enabled: str
) -> None:
    handler = _uniq("axis:crashed")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_BUDGET_S", "3600")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", "5")
    _seed_pass_logs(store, handler, n=10, last_age_s=4 * 3600)
    _seed_heartbeat(
        store, meta={"worker_units": _unit_snapshot(active=active, enabled=enabled)}
    )
    assert any(handler in f.key for f in _probe_pass_dead(store))


def test_pass_dead_reports_retired_lane_when_unit_is_not_installed(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr495419: a lane retired by host-lanes has no unit file; the finding
    says so (no restart heal) instead of calling the handler dead."""
    handler = _uniq("axis:retired")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_BUDGET_S", "3600")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", "5")
    lane = "precis-worker-compute"
    _seed_pass_logs(store, handler, n=10, last_age_s=4 * 3600, process=lane)
    # Unit listing fresh, lists only the heartbeat worker: lane retired.
    _seed_heartbeat(
        store,
        meta={
            "worker_units": _unit_snapshot(_PROC, active="active", enabled="enabled")
        },
    )
    (found,) = [f for f in _probe_pass_dead(store) if handler in f.key]
    assert found.detail.startswith("lane retired")
    assert found.heal is None

    # Unit still installed (crashed): stays a dead handler with its heal.
    snap = _unit_snapshot(lane, active="failed", enabled="enabled")
    _seed_heartbeat(store, meta={"worker_units": snap})
    (found,) = [f for f in _probe_pass_dead(store) if handler in f.key]
    assert "dead handler" in found.detail
    assert found.heal is not None

    # No unit evidence at all: unknown, never "retired".
    _seed_heartbeat(store)
    (found,) = [f for f in _probe_pass_dead(store) if handler in f.key]
    assert "dead handler" in found.detail


def test_pass_dead_excuses_a_handler_that_moved_lanes_on_the_host(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr558710: 8c813c1b7 moved hub_refine and job_claude_inproc off the
    base lane on purpose; both kept logging under their own lane on the
    same host, yet the base lane's silence read as a dead handler with a
    restart-worker heal for a lane that had nothing to heal."""
    handler = _uniq("axis:moved")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_BUDGET_S", "3600")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", "5")
    _seed_heartbeat(store)
    _seed_pass_logs(store, handler, n=10, last_age_s=4 * 3600)
    assert any(handler in f.key for f in _probe_pass_dead(store))

    # Live on another lane of the same host inside the budget: not dead.
    _seed_pass_logs(
        store,
        handler,
        n=10,
        last_age_s=60.0,
        process="precis-worker-hubrefine",
        replace=False,
    )
    assert [f for f in _probe_pass_dead(store) if handler in f.key] == []

    # Silent on both lanes: each lane's silence is a finding again.
    _seed_pass_logs(store, handler, n=10, last_age_s=4 * 3600)
    _seed_pass_logs(
        store,
        handler,
        n=10,
        last_age_s=2 * 3600,
        process="precis-worker-hubrefine",
        replace=False,
    )
    found = [f for f in _probe_pass_dead(store) if handler in f.key]
    assert sorted(f.key.split("/")[1] for f in found) == [
        _PROC,
        "precis-worker-hubrefine",
    ]


@pytest.mark.parametrize(
    "snapshot",
    [
        None,
        {},
        {"observed_at": "invalid"},
        {"observed_at": "2026-10-12T00:00:00"},
        {"observed_at": 123},
        {"units": {}},
        {
            "observed_at": "2020-01-01T00:00:00+00:00",
            "units": {
                _PROC: {"active_state": "inactive", "unit_file_state": "disabled"}
            },
        },
    ],
)
def test_pass_dead_unknown_or_stale_unit_evidence_does_not_suppress(
    store: Store, monkeypatch: pytest.MonkeyPatch, snapshot: object
) -> None:
    handler = _uniq("axis:unknown-state")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_BUDGET_S", "3600")
    monkeypatch.setenv("PRECIS_COND_PASS_DEAD_MIN_ROWS", "5")
    _seed_pass_logs(store, handler, n=10, last_age_s=4 * 3600)
    _seed_heartbeat(store, meta={"worker_units": snapshot})
    assert any(handler in f.key for f in _probe_pass_dead(store))


def test_pass_wedged_ignores_stale_activity_for_parked_unit(store: Store) -> None:
    meta = {
        "activity": {_PROC: {"pass": "classify", "since": "2020-01-01T00:00:00Z"}},
    }
    _seed_heartbeat(store, meta=meta)
    assert any(_HOST in f.key for f in _probe_pass_wedged(store))
    meta["worker_units"] = _unit_snapshot()
    _seed_heartbeat(store, meta=meta)
    assert not any(_HOST in f.key for f in _probe_pass_wedged(store))


# ── quest-tick-stalled (gr465967) ─────────────────────────────────────────


def _set_wake(store: Store, job_id: int, ts_offset_s: int) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE refs SET meta = meta || jsonb_build_object("
            "'wake_when', jsonb_build_object('kind', 'at_time', "
            "'payload', jsonb_build_object('ts', "
            "extract(epoch from now())::bigint + %s))) WHERE ref_id = %s",
            (ts_offset_s, job_id),
        )
        conn.commit()


def _stalled_for(store: Store, quest_id: int) -> list[ConditionFinding]:
    return [
        f
        for f in _probe_quest_tick_stalled(store)
        if f.key == f"quest-tick-stalled:{quest_id}"
    ]


def test_quest_tick_stalled_fires_for_overdue_queued_loop(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_COND_QUEST_TICK_STALL_S", "60")
    _seed_heartbeat(store)
    q = _mk_quest(store, "a striving whose loop was never claimed")
    job_id, _ = loop_mod.ensure_quest_loop(store, q)
    assert job_id is not None
    _set_status(store, job_id, "queued")
    _age_status(store, job_id, "2 minutes")
    found = _stalled_for(store, q)
    assert len(found) == 1
    assert f"loop job {job_id}" in found[0].detail


def test_quest_tick_stalled_fires_for_overdue_waiting_time_wake(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_COND_QUEST_TICK_STALL_S", "60")
    _seed_heartbeat(store)
    q = _mk_quest(store, "a striving whose wake never fired")
    job_id, _ = loop_mod.ensure_quest_loop(store, q)
    assert job_id is not None
    _set_status(store, job_id, "waiting_time")
    _set_wake(store, job_id, -600)
    assert len(_stalled_for(store, q)) == 1


def test_quest_tick_stalled_quiet_for_future_wake_and_fresh_queue(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A quota/breaker pause parks the wake in the future; a just-queued
    loop has not waited the budget yet — neither is a stall."""
    monkeypatch.setenv("PRECIS_COND_QUEST_TICK_STALL_S", "60")
    _seed_heartbeat(store)
    q1 = _mk_quest(store, "a striving parked until quota reset")
    j1, _ = loop_mod.ensure_quest_loop(store, q1)
    assert j1 is not None
    _set_status(store, j1, "waiting_time")
    _set_wake(store, j1, 3600)
    q2 = _mk_quest(store, "a striving queued a moment ago")
    j2, _ = loop_mod.ensure_quest_loop(store, q2)
    assert j2 is not None
    _set_status(store, j2, "queued")
    assert _stalled_for(store, q1) == []
    assert _stalled_for(store, q2) == []


def test_quest_tick_stalled_quiet_when_fleet_dark(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_COND_QUEST_TICK_STALL_S", "60")
    with store.pool.connection() as conn:
        conn.execute("DELETE FROM host_heartbeat")
        conn.commit()
    q = _mk_quest(store, "a striving on a dark fleet")
    job_id, _ = loop_mod.ensure_quest_loop(store, q)
    assert job_id is not None
    _set_status(store, job_id, "queued")
    _age_status(store, job_id, "2 minutes")
    assert _stalled_for(store, q) == []


# ── rescue-pass-cadence (gr204708 — demand-gated quest_loop_reconcile) ────


def test_rescue_cadence_quest_reconcile_fires_when_active_quest_waited(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_COND_RESCUE_GAP_BUDGET_S", "60")
    _seed_heartbeat(store)
    _seed_pass_logs(store, "quest_loop_reconcile", n=1, last_age_s=120.0)
    q = _mk_quest(store, "a striving that needs a fresh loop")
    job_id, _ = loop_mod.ensure_quest_loop(store, q)
    assert job_id is not None
    _set_status(store, job_id, "cancelled")
    # A second, non-STATUS tag on the job (the reaper stamps
    # reaped:reboot-orphan on exactly this cancelled shape) — regression
    # guard for the demand SQL's DISTINCT ON tie-break: the extra ref_tags
    # row must not shadow the STATUS row.
    store.add_tag(job_id, Tag.open("reaped:reboot-orphan"), set_by="agent")
    _age_status(store, job_id, "2 minutes")

    found = [
        f
        for f in _probe_rescue_cadence(store)
        if f.key == "rescue-gap:quest_loop_reconcile"
    ]
    assert len(found) == 1
    assert "waiting" in found[0].detail


def test_rescue_cadence_quest_reconcile_quiet_with_no_active_quests(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gr204708 false positive: a cadence gap with nothing waiting."""
    monkeypatch.setenv("PRECIS_COND_RESCUE_GAP_BUDGET_S", "60")
    _seed_heartbeat(store)
    _seed_pass_logs(store, "quest_loop_reconcile", n=1, last_age_s=120.0)

    found = [
        f
        for f in _probe_rescue_cadence(store)
        if f.key == "rescue-gap:quest_loop_reconcile"
    ]
    assert found == []


def test_rescue_cadence_quest_reconcile_quiet_when_loop_live(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-terminal (running) loop means the loop is live — not waiting."""
    monkeypatch.setenv("PRECIS_COND_RESCUE_GAP_BUDGET_S", "60")
    _seed_heartbeat(store)
    _seed_pass_logs(store, "quest_loop_reconcile", n=1, last_age_s=120.0)
    q = _mk_quest(store, "a striving mid-tick")
    job_id, _ = loop_mod.ensure_quest_loop(store, q)
    assert job_id is not None
    _set_status(store, job_id, "running")

    found = [
        f
        for f in _probe_rescue_cadence(store)
        if f.key == "rescue-gap:quest_loop_reconcile"
    ]
    assert found == []


def test_rescue_cadence_quest_reconcile_quiet_during_failed_backoff(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A most-recent 'failed' loop is deliberate exponential backoff
    (``_failed_rest_cooldown_active``) — not starvation."""
    monkeypatch.setenv("PRECIS_COND_RESCUE_GAP_BUDGET_S", "60")
    _seed_heartbeat(store)
    _seed_pass_logs(store, "quest_loop_reconcile", n=1, last_age_s=120.0)
    q = _mk_quest(store, "a striving resting on failure")
    job_id, _ = loop_mod.ensure_quest_loop(store, q)
    assert job_id is not None
    _set_status(store, job_id, "failed")
    _age_status(store, job_id, "2 minutes")

    found = [
        f
        for f in _probe_rescue_cadence(store)
        if f.key == "rescue-gap:quest_loop_reconcile"
    ]
    assert found == []


def test_rescue_cadence_quest_reconcile_quiet_during_dry_rest(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry rest (succeeded + meta.rest_reason='dry') is a deliberate
    cooldown (``_dry_rest_cooldown_active``) — not starvation."""
    monkeypatch.setenv("PRECIS_COND_RESCUE_GAP_BUDGET_S", "60")
    _seed_heartbeat(store)
    _seed_pass_logs(store, "quest_loop_reconcile", n=1, last_age_s=120.0)
    q = _mk_quest(store, "a striving resting dry")
    job_id, _ = loop_mod.ensure_quest_loop(store, q)
    assert job_id is not None
    _set_status(store, job_id, "succeeded")
    _set_rest_reason(store, job_id, "dry")
    _age_status(store, job_id, "2 minutes")

    found = [
        f
        for f in _probe_rescue_cadence(store)
        if f.key == "rescue-gap:quest_loop_reconcile"
    ]
    assert found == []


def test_rescue_cadence_sweeper_fires_on_gap_alone(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pure-cadence handlers (system-profile, fast rotation) fire on the
    gap alone — no demand probe is consulted."""
    monkeypatch.setenv("PRECIS_COND_RESCUE_GAP_BUDGET_S", "60")
    _seed_heartbeat(store)
    _seed_pass_logs(store, "sweeper", n=1, last_age_s=120.0)

    found = [f for f in _probe_rescue_cadence(store) if f.key == "rescue-gap:sweeper"]
    assert len(found) == 1
    assert "waiting" not in found[0].detail


# ── pass-wedged ──────────────────────────────────────────────────────────


def test_pass_wedged_fires_on_stale_activity(store: Store) -> None:
    _seed_heartbeat(
        store,
        meta={
            "activity": {
                _PROC: {"pass": "_bib_parse_pass", "since": "2020-01-01T00:00:00+00:00"}
            }
        },
    )
    found = [f for f in _probe_pass_wedged(store) if _HOST in f.key]
    assert len(found) == 1
    assert "_bib_parse_pass" in found[0].detail
    assert found[0].heal == HealRequest("restart-worker", _HOST, _PROC)


def test_pass_wedged_quiet_when_idle_or_fresh(store: Store) -> None:
    _seed_heartbeat(
        store,
        meta={"activity": {_PROC: {"idle": True, "last_pass": "x", "finished": "y"}}},
    )
    assert [f for f in _probe_pass_wedged(store) if _HOST in f.key] == []


# ── llm-degraded ─────────────────────────────────────────────────────────


def test_llm_degraded_fires_on_error_rate(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = _uniq("mdl")
    monkeypatch.setenv("PRECIS_COND_LLM_MIN_CALLS", "5")
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO llm_call_log (source, tier, transport, model, errored) "
            "SELECT 'cond-test', 'SMALL', 'local', %(model)s, gs %% 2 = 0 "
            "  FROM generate_series(1, 10) gs",
            {"model": model},
        )
        conn.commit()
    found = [f for f in _probe_llm_degraded(store) if model in f.key]
    assert len(found) == 1
    assert "50%" in found[0].detail


def test_llm_degraded_ignores_gated_rows(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr516941: a router gate-out (breaker trip / cloud throttle / saturated
    slot) logs an ``errored`` lite row with ``features.gated`` — a queued
    pause is not a degraded wire, so the probe must not count it (a multi-hour
    quota pause would otherwise fire at 100% err_rate on every poll)."""
    model = _uniq("mdl")
    monkeypatch.setenv("PRECIS_COND_LLM_MIN_CALLS", "5")
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO llm_call_log (source, tier, transport, model, errored, "
            "features) SELECT 'cond-test', 'SMALL', 'local', %(model)s, true, "
            "%(feat)s::jsonb FROM generate_series(1, 10) gs",
            {"model": model, "feat": json.dumps({"gated": True})},
        )
        conn.commit()
    assert [f for f in _probe_llm_degraded(store) if model in f.key] == []


# ── dead-generation-claims (the claims-vs-liveness panel row) ────────────


def test_dead_generation_claims_fires_on_stale_epoch_dead_hold(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_COND_DEAD_GEN_AGE_S", "60")
    res = _uniq("llm:cond")
    _seed_heartbeat(store, meta={"boot_ids": {_PROC: "11ce11ce" * 4}})
    with store.pool.connection() as conn:
        conn.execute("DELETE FROM resource_slot_holds WHERE resource = %s", (res,))
        conn.execute(
            "INSERT INTO resource_slot_holds "
            "(host, resource, units, holder, acquired_at, expires_at, "
            " holder_host, holder_process, holder_boot_id) "
            "VALUES (%s, %s, 1, 'cond:1', now() - interval '2 hours', "
            "        now() + interval '1 hour', %s, %s, %s)",
            (_HOST, res, _HOST, _PROC, "deadbeef" * 4),
        )
        conn.commit()
    found = [
        f for f in _probe_dead_generation_claims(store) if f"{_HOST}/{_PROC}" in f.key
    ]
    assert len(found) == 1
    assert "reclaim lane" in found[0].detail
    with store.pool.connection() as conn:
        conn.execute("DELETE FROM resource_slot_holds WHERE resource = %s", (res,))
        conn.commit()


# ── settings-env-shadowed (db-resident-settings.md slice 4 visibility) ───


def test_settings_env_shadowed_fires_when_db_row_now_wins(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis import settings as psettings

    key = "contact.polite_email"
    monkeypatch.delenv("PRECIS_UNPAYWALL_EMAIL", raising=False)
    psettings.invalidate(key)
    psettings.set_setting(key, "ops@example.org", store=store)
    try:
        _seed_heartbeat(store, meta={"settings_env_present": [key]})
        found = [
            f
            for f in _probe_settings_env_shadowed(store)
            if f.key == f"settings-env-shadowed:{_HOST}/{key}"
        ]
        assert len(found) == 1
        assert "safe to drop" in found[0].detail
    finally:
        psettings.clear_setting(key, store=store)


def test_settings_env_shadowed_quiet_when_no_db_row(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis import settings as psettings

    key = "contact.polite_email"
    monkeypatch.delenv("PRECIS_UNPAYWALL_EMAIL", raising=False)
    psettings.clear_setting(key, store=store)  # ensure no DB row lingers
    _seed_heartbeat(store, meta={"settings_env_present": [key]})
    found = [
        f
        for f in _probe_settings_env_shadowed(store)
        if f.key == f"settings-env-shadowed:{_HOST}/{key}"
    ]
    assert found == []


def test_settings_env_shadowed_ignores_unregistered_keys(store: Store) -> None:
    _seed_heartbeat(store, meta={"settings_env_present": ["not.a.real.key"]})
    assert _probe_settings_env_shadowed(store) == []


# ── run_condition_checks mapping ─────────────────────────────────────────


def test_checks_mapping_green_stale_unknown(store: Store) -> None:
    def _green(_s: Store) -> list[ConditionFinding]:
        return []

    def _fired(_s: Store) -> list[ConditionFinding]:
        return [ConditionFinding(key="x:1", detail="d")]

    def _boom(_s: Store) -> list[ConditionFinding]:
        raise RuntimeError("probe broke")

    checks, findings = run_condition_checks(
        store,
        conditions=(
            Condition("green-row", "warn", _green),
            Condition("fired-row", "warn", _fired),
            Condition("broken-row", "warn", _boom),
        ),
    )
    by_status = {c.status: c for c in checks}
    assert by_status["ok"].name == "green-row"
    assert by_status["stale"].name == "x:1" and by_status["stale"].is_finding
    assert by_status["unknown"].name == "broken-row"
    assert not by_status["unknown"].is_finding  # never a false alarm
    assert [f.key for f in findings] == ["x:1"]


# ── bounded_heal ─────────────────────────────────────────────────────────


def _spec(key: str, *, cap: int = 3, cooldown: float = 3600.0) -> HealSpec:
    return HealSpec(key=key, cap=cap, base_cooldown_s=cooldown, title="t", detail="d")


def test_bounded_heal_first_attempt_runs_then_cooldown(store: Store) -> None:
    key = _uniq("heal")
    calls = {"n": 0}

    def _act() -> bool:
        calls["n"] += 1
        return True

    assert run_bounded_heal(store, _spec(key), _act) == "healed"
    assert calls["n"] == 1
    # Immediately again: inside the cooldown, no second action.
    assert run_bounded_heal(store, _spec(key), _act) == "cooldown"
    assert calls["n"] == 1


def test_bounded_heal_cap_latches_and_files_one_gripe(store: Store) -> None:
    key = _uniq("healcap")
    assert run_bounded_heal(store, _spec(key, cap=1), lambda: True) == "healed"
    # cap reached → latch + gripe, action NOT run again
    ran = {"n": 0}

    def _never() -> bool:
        ran["n"] += 1
        return True

    assert run_bounded_heal(store, _spec(key, cap=1), _never) == "capped"
    assert run_bounded_heal(store, _spec(key, cap=1), _never) == "latched"
    assert ran["n"] == 0
    with store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM refs WHERE kind = 'gripe' AND title LIKE %s",
            (f"[bounded-heal] {key}%",),
        ).fetchone()
    assert n is not None and int(n[0]) == 1


def test_bounded_heal_state_ages_out_to_fresh_budget(store: Store) -> None:
    key = _uniq("healage")
    assert run_bounded_heal(store, _spec(key, cap=1), lambda: True) == "healed"
    # Backdate the state past reset_after_s → a NEW incident gets a budget.
    with store.pool.connection() as conn:
        raw = conn.execute(
            "SELECT value FROM app_settings WHERE key = %s",
            (f"bounded_heal:{key}",),
        ).fetchone()
        assert raw is not None
        state = json.loads(raw[0])
        state["last_at"] = "2020-01-01T00:00:00+00:00"
        conn.execute(
            "UPDATE app_settings SET value = %s WHERE key = %s",
            (json.dumps(state, sort_keys=True), f"bounded_heal:{key}"),
        )
        conn.commit()
    assert run_bounded_heal(store, _spec(key, cap=1), lambda: True) == "healed"


def test_bounded_heal_failed_action_still_burns_attempt(store: Store) -> None:
    key = _uniq("healfail")
    assert run_bounded_heal(store, _spec(key), lambda: False) == "failed"
    assert run_bounded_heal(store, _spec(key), lambda: True) == "cooldown"


# ── the restart-once heal arm ────────────────────────────────────────────


def _wedged_finding() -> ConditionFinding:
    return ConditionFinding(
        key=f"pass-wedged:{_HOST}/{_PROC}",
        detail="wedged",
        heal=HealRequest("restart-worker", _HOST, _PROC),
    )


def test_heal_arm_dark_by_default(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PRECIS_RESTART_ONCE_ENABLED", raising=False)
    ran: list[list[str]] = []
    assert run_condition_heals(store, [_wedged_finding()], runner=ran.append) == 0  # type: ignore[arg-type]
    assert ran == []


def test_heal_arm_runs_vetted_command_once(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_RESTART_ONCE_ENABLED", "1")
    _seed_heartbeat(store, meta={"platform": "Darwin"})
    # unique key per test run: clear any prior bounded_heal state
    with store.pool.connection() as conn:
        conn.execute(
            "DELETE FROM app_settings WHERE key = %s",
            (f"bounded_heal:restart-worker:{_HOST}:{_PROC}",),
        )
        conn.commit()
    ran: list[list[str]] = []

    def _runner(cmd: list[str]) -> bool:
        ran.append(cmd)
        return True

    n = run_condition_heals(
        store, [_wedged_finding(), _wedged_finding()], runner=_runner
    )
    assert n == 1  # deduped per (host, process) within a pass
    assert len(ran) == 1
    cmd = ran[0]
    assert cmd[0] == "ssh" and f"deploy@{_HOST}" in cmd
    assert cmd[-4:] == ["/bin/launchctl", "kickstart", "-k", "system/com.precis.worker"]
    # Second tick, still red: cap=1 → no second bounce (capped → gripe).
    n2 = run_condition_heals(store, [_wedged_finding()], runner=_runner)
    assert n2 == 0
    assert len(ran) == 1


def test_heal_arm_ignores_unwhitelisted_process(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_RESTART_ONCE_ENABLED", "1")
    ran: list[list[str]] = []

    def _runner(cmd: list[str]) -> bool:
        ran.append(cmd)
        return True

    f = ConditionFinding(
        key="x", detail="d", heal=HealRequest("restart-worker", _HOST, "asa-bot")
    )
    assert run_condition_heals(store, [f], runner=_runner) == 0
    assert ran == []


def test_heal_arm_rechecks_parking_without_spending_attempt(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_RESTART_ONCE_ENABLED", "1")
    # A finding already queued before the role change must be harmless.
    finding = _wedged_finding()
    _seed_heartbeat(store, meta={"platform": "Linux", "worker_units": _unit_snapshot()})
    key = f"bounded_heal:restart-worker:{_HOST}:{_PROC}"
    with store.pool.connection() as conn:
        conn.execute("DELETE FROM app_settings WHERE key = %s", (key,))
        conn.commit()
    ran: list[list[str]] = []

    def runner(cmd: list[str]) -> bool:
        ran.append(cmd)
        return True

    assert run_condition_heals(store, [finding], runner=runner) == 0
    assert ran == []
    with store.pool.connection() as conn:
        assert (
            conn.execute("SELECT 1 FROM app_settings WHERE key = %s", (key,)).fetchone()
            is None
        )

    # Enabled but crashed still qualifies for the existing bounded heal.
    _seed_heartbeat(
        store,
        meta={
            "platform": "Linux",
            "worker_units": _unit_snapshot(active="failed", enabled="enabled"),
        },
    )
    assert run_condition_heals(store, [finding], runner=runner) == 1
    assert len(ran) == 1
    assert ran[0][-2:] == ["restart", "precis-worker"]


# ── agent-ticks-toolless (the 2026-08-15 zombie-loop signature) ───────────


def _seed_toolless_event(store: Store, *, age_s: float = 60.0) -> None:
    parent = store.insert_ref(kind="todo", slug=None, title=_uniq("toolless-parent"))
    job = store.insert_ref(
        kind="job", slug=None, title="plan_tick", parent_id=parent.id
    )
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO chunks (ref_id, set_by, ord, chunk_kind, text, created_at) "
            "VALUES (%s, 'system', 0, 'job_event', %s, "
            "        now() - make_interval(secs => %s))",
            (
                job.id,
                "runner: tick hit no-precis-tools (resumable, streak 1/3); "
                "not bubbling — a fresh tick will continue next dispatch sweep.",
                age_s,
            ),
        )
        conn.commit()


def test_toolless_ticks_fire_at_threshold(store: Store, monkeypatch) -> None:
    from precis.workers.conditions import _probe_toolless_agent_spend

    monkeypatch.setenv("PRECIS_COND_TOOLLESS_MIN_TICKS", "3")
    for _ in range(3):
        _seed_toolless_event(store)
    findings = _probe_toolless_agent_spend(store)
    assert [f.key for f in findings] == ["agent-ticks-toolless"]
    assert "zero successful precis tool calls" in findings[0].detail


def test_toolless_ticks_quiet_below_threshold(store: Store, monkeypatch) -> None:
    # The probe counts globally over a shared table, so the quiet case is
    # asserted via an unreachable threshold rather than a tight window (a
    # sibling test's fresh rows would leak into any window).
    from precis.workers.conditions import _probe_toolless_agent_spend

    monkeypatch.setenv("PRECIS_COND_TOOLLESS_MIN_TICKS", "100000")
    _seed_toolless_event(store)
    findings = _probe_toolless_agent_spend(store)
    assert findings == []


def test_limiter_bypassed_fires_only_with_traffic_and_stale_row(store: Store) -> None:
    """gr503435: stale ``last_refill`` + same-window fetcher events fires;
    stale row without traffic, or fresh row with traffic, stays green."""
    old = datetime.now(UTC) - timedelta(days=3)
    with store.pool.connection() as conn:
        row = conn.execute(
            "INSERT INTO refs (kind, title) VALUES ('paper', 'lb') RETURNING ref_id"
        ).fetchone()
        assert row is not None
        ref_id = row[0]
        conn.execute(
            "UPDATE external_rate_limits SET last_refill = %s WHERE provider = 'unpaywall'",
            (old,),
        )
        conn.execute(
            "UPDATE external_rate_limits SET last_refill = %s WHERE provider = 'openalex'",
            (old,),
        )
        conn.execute(
            "UPDATE external_rate_limits SET last_refill = now() WHERE provider = 'arxiv'"
        )
    store.append_event(ref_id, source="fetcher:unpaywall", event="fetch_failed")
    store.append_event(ref_id, source="fetcher:arxiv", event="fetch_ok")
    # openalex: stale row but only a no-call event -> not traffic
    store.append_event(ref_id, source="fetcher:openalex", event="no_oa_version")

    keys = {f.key for f in _probe_limiter_bypassed(store)}
    assert "limiter-bypassed:unpaywall" in keys
    assert "limiter-bypassed:openalex" not in keys
    assert "limiter-bypassed:arxiv" not in keys


def test_limiter_host_cap_fires_only_when_full_of_live_rows(
    store: Store, monkeypatch
) -> None:
    """gr507345: the cap is reached AND nothing is idle enough to evict →
    one finding; room left, or an evictable idle row, → green."""
    from precis.utils import rate_limit

    live = f"host:test-cond-{uuid.uuid4().hex[:8]}.example"
    idle = f"host:test-cond-{uuid.uuid4().hex[:8]}.example"
    with store.pool.connection() as conn:
        for p in (live, idle):
            conn.execute(
                "INSERT INTO external_rate_limits (provider, capacity, refill_per_sec, tokens) "
                "VALUES (%s, 1, 1.0, 1) ON CONFLICT DO NOTHING",
                (p,),
            )
        conn.execute(
            "UPDATE external_rate_limits SET last_refill = now() - interval '2 days' "
            "WHERE provider = %s",
            (idle,),
        )
        count_row = conn.execute(
            "SELECT count(*) FROM external_rate_limits WHERE provider LIKE 'host:%'"
        ).fetchone()
    assert count_row is not None
    n_hosts = int(count_row[0])
    try:
        # Room left: green regardless of idleness.
        monkeypatch.setattr(rate_limit, "MAX_SEEDED_HOST_ROWS", n_hosts + 1)
        assert _probe_limiter_host_cap(store) == []
        # Full, but the idle row can be evicted: green.
        monkeypatch.setattr(rate_limit, "MAX_SEEDED_HOST_ROWS", n_hosts)
        assert _probe_limiter_host_cap(store) == []
        # Full of live rows: fires, naming the cap and the idle threshold.
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE external_rate_limits SET last_refill = now() "
                "WHERE provider LIKE 'host:%'"
            )
        findings = _probe_limiter_host_cap(store)
        assert [f.key for f in findings] == ["limiter-cap-full"]
        assert f"{n_hosts}/{n_hosts} host: rows" in findings[0].detail
        assert "runs unpaced" in findings[0].detail
    finally:
        with store.pool.connection() as conn:
            conn.execute(
                "DELETE FROM external_rate_limits WHERE provider = ANY(%s)",
                ([live, idle],),
            )


def _refuse_row(
    store: Store, n: int, last: str = "now()", used: int = 0, day: str = "CURRENT_DATE"
) -> str:
    """A provider row showing ``n`` durable refusals against ``used``
    granted calls (S2b's ``refused_today``/``last_refused_at``, counted
    since ``day_start``); returns its unique name."""
    provider = f"test-cond-refuse-{uuid.uuid4().hex[:8]}"
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO external_rate_limits "
            "(provider, capacity, refill_per_sec, tokens) "
            "VALUES (%s, 1, 1.0, 1)",
            (provider,),
        )
        conn.execute(
            "UPDATE external_rate_limits SET refused_today = %s, "
            f"day_used = %s, day_start = {day}, "
            f"last_refused_at = {last} WHERE provider = %s",
            (n, used, provider),
        )
    return provider


def test_limiter_refusing_fires_over_floor_and_resolves(store: Store) -> None:
    """``limiter-refusing``: a row over the daily refusal floor with a fresh
    ``last_refused_at`` fires ``limiter-refusing:<provider>``; clearing the
    count resolves it (the auto-close half)."""
    provider = _refuse_row(store, 50)
    try:
        fired = _probe_limiter_refusing(store)
        keys = [f.key for f in fired]
        assert f"limiter-refusing:{provider}" in keys
        assert "50" in next(f for f in fired if f.key.endswith(provider)).detail
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE external_rate_limits SET refused_today = 0 WHERE provider = %s",
                (provider,),
            )
        assert all(not f.key.endswith(provider) for f in _probe_limiter_refusing(store))
    finally:
        with store.pool.connection() as conn:
            conn.execute(
                "DELETE FROM external_rate_limits WHERE provider = %s",
                (provider,),
            )


def test_limiter_refusing_quiet_when_refusals_are_a_drip(store: Store) -> None:
    """gr517747: a deliberately tight cap sheds routine overflow — dozens
    refused against a busy day's grants is the cap working, not a stuck
    lane; refusals must be the majority of demand to fire."""
    provider = _refuse_row(store, 50, used=200)
    try:
        assert all(not f.key.endswith(provider) for f in _probe_limiter_refusing(store))
    finally:
        with store.pool.connection() as conn:
            conn.execute(
                "DELETE FROM external_rate_limits WHERE provider = %s",
                (provider,),
            )


def test_limiter_refusing_rollover_counts_as_zero(store: Store) -> None:
    """A row untouched since the day rolled over reads both counters as
    0 via the ``day_start`` CASE — stale counts can never fire."""
    provider = _refuse_row(store, 50, day="CURRENT_DATE - 1")
    try:
        assert all(not f.key.endswith(provider) for f in _probe_limiter_refusing(store))
    finally:
        with store.pool.connection() as conn:
            conn.execute(
                "DELETE FROM external_rate_limits WHERE provider = %s",
                (provider,),
            )


def test_limiter_refusing_quiet_on_a_stale_last_refusal(store: Store) -> None:
    """A burst that went quiet resolves via the recency arm rather than
    holding the check red until the refused_today day rollover."""
    provider = _refuse_row(store, 50, last="now() - interval '5 hours'")
    try:
        assert all(not f.key.endswith(provider) for f in _probe_limiter_refusing(store))
    finally:
        with store.pool.connection() as conn:
            conn.execute(
                "DELETE FROM external_rate_limits WHERE provider = %s",
                (provider,),
            )


def test_limiter_refusing_green_on_pre_s1_schema(store: Store, monkeypatch) -> None:
    """Code ahead of migration 0233: no refusal columns -> no findings,
    never an 'unknown' check on a deploy lagging its migration."""
    from precis.utils import rate_limit

    monkeypatch.setattr(rate_limit, "_has_s1_cols", False)
    monkeypatch.setattr(rate_limit, "_s1_cols_at", time.monotonic())
    provider = _refuse_row(store, 50)
    try:
        assert all(not f.key.endswith(provider) for f in _probe_limiter_refusing(store))
    finally:
        with store.pool.connection() as conn:
            conn.execute(
                "DELETE FROM external_rate_limits WHERE provider = %s",
                (provider,),
            )


# ── deploy-fleet-coverage (gr507870) ────────────────────────────────────
#
# A heartbeating host dropped from every overlay deploy group keeps
# serving its last sha in silence. The probe diffs the ledger
# ``scripts/deploy`` publishes into app_settings.deploy.fleet
# ({"sha", "at", "covered", "skipped"}) against fresh host_heartbeat rows.

_FLEET_SHA_A = "a" * 40
_FLEET_SHA_B = "b" * 40
_FLEET_SHA_C = "c" * 40


def _seed_beat(
    store: Store, host: str, *, code_sha: str | None = None, boot_ids=None
) -> None:
    meta = {"code_sha": code_sha} if code_sha else {}
    if boot_ids is not None:
        meta["boot_ids"] = boot_ids
    with store.pool.connection() as conn:
        conn.execute("DELETE FROM host_heartbeat WHERE host = %s", (host,))
        conn.execute(
            "INSERT INTO host_heartbeat (host, ts, meta) VALUES (%s, now(), %s::jsonb)",
            (host, json.dumps(meta)),
        )
        conn.commit()


def _set_ledger(store: Store, payload: dict | None) -> None:
    with store.pool.connection() as conn:
        if payload is None:
            conn.execute("DELETE FROM app_settings WHERE key = 'deploy.fleet'")
        else:
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES ('deploy.fleet', %s) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                (json.dumps(payload),),
            )
        conn.commit()


@pytest.fixture
def fleet_ledger(store: Store):
    """Deploy ledger + fake beat hosts, cleaned up afterwards."""
    saved: list[str] = []
    yield saved
    with store.pool.connection() as conn:
        conn.execute("DELETE FROM app_settings WHERE key = 'deploy.fleet'")
        for h in saved:
            conn.execute("DELETE FROM host_heartbeat WHERE host = %s", (h,))
        conn.commit()


def test_deploy_fleet_flags_uncovered_and_lagging_hosts(
    store: Store, fleet_ledger
) -> None:
    """The incident shape: a live host in no deploy group fires
    ``deploy-uncovered``; a covered host on a stale ``code_sha`` fires
    ``deploy-behind`` (naming the recorded skip); a current host is quiet."""
    _set_ledger(
        store,
        {
            "sha": _FLEET_SHA_A,
            "at": "2026-10-23T00:00:00Z",
            "covered": ["fleet-a", "fleet-b"],
            "skipped": {"fleet-b": _FLEET_SHA_B},
        },
    )
    for h in ("fleet-a", "fleet-b", "fleet-c"):
        fleet_ledger.append(h)
    _seed_beat(store, "fleet-a", code_sha=_FLEET_SHA_A)  # covered + current
    _seed_beat(store, "fleet-b", code_sha=_FLEET_SHA_B)  # covered + behind
    _seed_beat(store, "fleet-c", code_sha=_FLEET_SHA_B)  # uncovered

    keys = {f.key: f.detail for f in _probe_deploy_fleet(store)}
    mine = {
        k: v
        for k, v in keys.items()
        if k.endswith((":fleet-a", ":fleet-b", ":fleet-c"))
    }
    assert set(mine) == {"deploy-behind:fleet-b", "deploy-uncovered:fleet-c"}
    assert "recorded it skipped" in mine["deploy-behind:fleet-b"]
    assert "no deploy group" in mine["deploy-uncovered:fleet-c"]


def test_deploy_fleet_builder_slot_of_covered_host_is_covered(
    store: Store, fleet_ledger
) -> None:
    """gr708881: a managed builder lane beats under <host>-<user> (gr695674)
    while the ledger names the base host — 20i refreshes the slot's venv
    through the base's group on every redeploy, so the slot is covered,
    not deploy-uncovered. Stale slot code still fires deploy-behind under
    the slot's own name."""
    _set_ledger(store, {"sha": _FLEET_SHA_A, "covered": ["fleet-a"]})
    fleet_ledger.extend(("fleet-a", "fleet-a-coder"))
    _seed_beat(store, "fleet-a", code_sha=_FLEET_SHA_A)
    _seed_beat(
        store,
        "fleet-a-coder",
        code_sha=_FLEET_SHA_A,
        boot_ids={"precis-worker-builder": "boot-1"},
    )
    keys = {f.key for f in _probe_deploy_fleet(store)}
    assert "deploy-uncovered:fleet-a-coder" not in keys

    _seed_beat(
        store,
        "fleet-a-coder",
        code_sha=_FLEET_SHA_B,
        boot_ids={"precis-worker-builder": "boot-1"},
    )
    mine = {f.key: f.detail for f in _probe_deploy_fleet(store)}
    assert "deploy-uncovered:fleet-a-coder" not in mine
    assert "deploy-behind:fleet-a-coder" in mine


def test_deploy_fleet_builder_slot_of_uncovered_host_still_flags(
    store: Store, fleet_ledger
) -> None:
    """The slot rides the BASE's coverage, not the unit name: a builder
    lane on a host in no deploy group still fires deploy-uncovered for
    both names — the evidence exempts the covered-base case only."""
    _set_ledger(store, {"sha": _FLEET_SHA_A, "covered": ["fleet-a"]})
    fleet_ledger.extend(("fleet-z", "fleet-z-coder"))
    _seed_beat(store, "fleet-z", code_sha=_FLEET_SHA_A)
    _seed_beat(
        store,
        "fleet-z-coder",
        code_sha=_FLEET_SHA_A,
        boot_ids={"precis-worker-builder": "boot-1"},
    )
    keys = {f.key for f in _probe_deploy_fleet(store)}
    assert "deploy-uncovered:fleet-z" in keys
    assert "deploy-uncovered:fleet-z-coder" in keys


def test_deploy_fleet_dash_extended_host_without_builder_evidence_stays_flagged(
    store: Store, fleet_ledger
) -> None:
    """A real host whose name merely dash-extends a covered host is NOT
    covered by it: the builder exemption requires the unit's boot_ids
    evidence, never the name alone (and never a different unit's key)."""
    _set_ledger(store, {"sha": _FLEET_SHA_A, "covered": ["fleet-a"]})
    fleet_ledger.extend(("fleet-a", "fleet-a-lane", "fleet-a-old"))
    _seed_beat(store, "fleet-a", code_sha=_FLEET_SHA_A)
    _seed_beat(store, "fleet-a-lane", code_sha=_FLEET_SHA_A)
    _seed_beat(
        store,
        "fleet-a-old",
        code_sha=_FLEET_SHA_A,
        boot_ids={"precis-worker": "boot-1"},
    )
    keys = {f.key for f in _probe_deploy_fleet(store)}
    assert "deploy-uncovered:fleet-a-lane" in keys
    assert "deploy-uncovered:fleet-a-old" in keys


def test_builder_slot_base_requires_exactly_one_covered_prefix() -> None:
    """Ambiguity is a finding, not a guess: zero or two covered
    dash-prefixes never exempt a beat."""
    from precis.workers.conditions import _builder_slot_base

    boots = {"precis-worker-builder": "b"}
    assert _builder_slot_base("maple-coder", {"maple"}, boots) == "maple"
    assert _builder_slot_base("maple-coder", {"maple2"}, boots) is None
    assert _builder_slot_base("maple-x-y", {"maple", "maple-x"}, boots) is None
    assert _builder_slot_base("maple", {"maple"}, boots) is None
    assert _builder_slot_base("maple-coder", {"maple"}, None) is None
    assert _builder_slot_base("maple-coder", {"maple"}, {}) is None
    assert _builder_slot_base("maple-coder", {"maple"}, {"precis-worker": "b"}) is None


def test_deploy_fleet_stale_ledger_is_one_finding(store: Store, fleet_ledger) -> None:
    """All covered hosts serve one sha the ledger lacks: one
    ``deploy-ledger:stale`` naming both, no per-host ``deploy-behind``.
    Mixed hosts keep the per-host findings."""
    mine = ("fleet-a", "fleet-b")
    fleet_ledger.extend(mine)
    _set_ledger(store, {"sha": _FLEET_SHA_A, "covered": list(mine)})
    for h in mine:
        _seed_beat(store, h, code_sha=_FLEET_SHA_B)
    found = _probe_deploy_fleet(store)
    stale = [f for f in found if f.key == "deploy-ledger:stale"]
    assert len(stale) == 1
    assert _FLEET_SHA_A[:12] in stale[0].detail
    assert _FLEET_SHA_B[:12] in stale[0].detail
    assert not [f for f in found if f.key.rsplit(":", 1)[-1] in mine]

    _seed_beat(store, "fleet-a", code_sha=_FLEET_SHA_A)
    found = _probe_deploy_fleet(store)
    assert "deploy-ledger:stale" not in {f.key for f in found}
    assert "deploy-behind:fleet-b" in {f.key for f in found}


def test_deploy_fleet_ledger_missing_or_invalid(store: Store, fleet_ledger) -> None:
    """No ledger row means the check is blind — that gets its own finding
    (the gr507870 shape), and a malformed payload does too."""
    _set_ledger(store, None)
    findings = _probe_deploy_fleet(store)
    assert [f.key for f in findings] == ["deploy-ledger:unpublished"]

    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES ('deploy.fleet', 'not-json') "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        )
        conn.commit()
    findings = _probe_deploy_fleet(store)
    assert [f.key for f in findings] == ["deploy-ledger:invalid"]


def test_deploy_fleet_ignores_dark_hosts(store: Store, fleet_ledger) -> None:
    """A host gone dark is host-dark's business, not a coverage finding."""
    _set_ledger(store, {"sha": _FLEET_SHA_A, "covered": ["fleet-a"]})
    fleet_ledger.extend(("fleet-dark", "fleet-a"))
    _seed_beat(store, "fleet-a", code_sha=_FLEET_SHA_A)
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO host_heartbeat (host, ts, meta) "
            "VALUES ('fleet-dark', now() - interval '3 hours', '{}'::jsonb)"
        )
        conn.commit()
    keys = {f.key for f in _probe_deploy_fleet(store)}
    assert "deploy-uncovered:fleet-dark" not in keys
    assert "deploy-behind:fleet-a" not in keys


def test_deploy_fleet_in_flight_target(store: Store, fleet_ledger) -> None:
    """gr536349: mid-deploy the ledger's ``sha`` still names the last green
    release while hosts restart onto the new target — a fresh ``deploying``
    field keeps them from reading as behind. A stale one (the deploy died
    mid-run) is ignored."""
    fresh = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    stale = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for h in ("fleet-a", "fleet-b", "fleet-c"):
        fleet_ledger.append(h)
    _seed_beat(store, "fleet-a", code_sha=_FLEET_SHA_A)  # still on last release
    _seed_beat(store, "fleet-b", code_sha=_FLEET_SHA_B)  # already on the target
    _seed_beat(store, "fleet-c", code_sha=_FLEET_SHA_C)  # on neither
    mine = ("fleet-a", "fleet-b", "fleet-c")

    def ledger(at: str | None) -> dict:
        d: dict = {"sha": _FLEET_SHA_A, "covered": list(mine)}
        if at is not None:
            d["deploying"] = {"sha": _FLEET_SHA_B, "at": at}
        return d

    def keys() -> set[str]:
        return {
            f.key
            for f in _probe_deploy_fleet(store)
            if f.key.rsplit(":", 1)[-1] in mine
        }

    # In-flight: fleet-a on the old release is fine, fleet-b on the target
    # is fine, fleet-c on neither is behind.
    _set_ledger(store, ledger(fresh))
    assert keys() == {"deploy-behind:fleet-c"}

    # No in-flight field — the pre-fix shape: fleet-b reads as behind.
    _set_ledger(store, ledger(None))
    assert "deploy-behind:fleet-b" in keys()

    # A malformed ``deploying`` is ignored the same way.
    _set_ledger(store, {**ledger(None), "deploying": "junk"})
    assert "deploy-behind:fleet-b" in keys()

    # A stale in-flight (the deploy died past the expiry) is ignored.
    _set_ledger(store, ledger(stale))
    assert "deploy-behind:fleet-b" in keys()


# ── local-serving-pressure (llm-lane-scheduler S0) ───────────────────────


def _seed_serving_beats(
    store: Store,
    host: str,
    rows: Sequence[tuple[float, float | None, float | None, float | None]],
    *,
    served: bool = True,
) -> None:
    """One host_heartbeat_log row per tuple ``(age_min, kv_usage,
    retractions_total, swap_in_pages_total)`` — the columns the heartbeat
    scrape writes on a serving host. ``served`` plants a non-NULL
    ``serving_running`` (a successful scrape); a non-serving host leaves
    every ``serving_*`` column NULL."""
    with store.pool.connection() as conn:
        conn.execute("DELETE FROM host_heartbeat_log WHERE host = %s", (host,))
        for age_min, kv, retractions, swap in rows:
            conn.execute(
                "INSERT INTO host_heartbeat_log "
                "(host, ts, serving_running, serving_kv_usage, "
                " serving_retractions_total, swap_in_pages_total) "
                "VALUES (%s, now() - make_interval(mins => %s), %s, %s, %s, %s)",
                (host, age_min, 1.0 if served else None, kv, retractions, swap),
            )
        conn.commit()


def _serving_findings(store: Store, host: str) -> list[ConditionFinding]:
    return [f for f in _probe_local_serving_pressure(store) if host in f.key]


def test_serving_pressure_fires_on_synthetic_swap_in_series(store: Store) -> None:
    """The S0 acceptance case: a synthetic swap-in series rising over 6
    consecutive beats (≈6 min at the per-minute beat) fires."""
    host = _uniq("serving-swap")
    _seed_serving_beats(
        store, host, [(8 - i, None, None, 1000 + 50 * i) for i in range(8)]
    )
    found = _serving_findings(store, host)
    assert len(found) == 1
    assert found[0].key == f"local-serving-pressure:{host}"
    assert "swap-in" in found[0].detail


def test_serving_pressure_fires_on_sustained_kv(store: Store) -> None:
    host = _uniq("serving-kv")
    _seed_serving_beats(store, host, [(6 - i, 0.95, None, None) for i in range(6)])
    found = _serving_findings(store, host)
    assert len(found) == 1
    assert "KV usage" in found[0].detail


def test_serving_pressure_quiet_below_sustain(store: Store) -> None:
    """Four hot beats is a burst, not sustained pressure."""
    host = _uniq("serving-short")
    _seed_serving_beats(store, host, [(4 - i, 0.95, None, None) for i in range(4)])
    assert _serving_findings(store, host) == []


def test_serving_pressure_fires_on_sustained_retractions(store: Store) -> None:
    """``serving_retractions_total`` is the num_retracted_reqs GAUGE —
    a level held > 0 for the sustain window fires."""
    host = _uniq("serving-retract")
    _seed_serving_beats(store, host, [(6 - i, 0.3, 3.0, None) for i in range(6)])
    found = _serving_findings(store, host)
    assert len(found) == 1
    assert "retractions > 0" in found[0].detail


def test_serving_pressure_quiet_when_retractions_zero(store: Store) -> None:
    host = _uniq("serving-retract-zero")
    _seed_serving_beats(store, host, [(6 - i, 0.3, 0.0, None) for i in range(6)])
    assert _serving_findings(store, host) == []


def test_serving_pressure_quiet_on_retraction_burst(store: Store) -> None:
    """A gauge spike for fewer than sustain beats is a burst, not
    sustained pressure."""
    host = _uniq("serving-retract-short")
    _seed_serving_beats(store, host, [(4 - i, 0.3, 2.0, None) for i in range(4)])
    assert _serving_findings(store, host) == []


def test_serving_pressure_retraction_clear_breaks_the_run(store: Store) -> None:
    """The gauge falling back to 0 (retractions drained or the server
    restarted) ends the run — three beats held, one clear, three held
    is not six."""
    host = _uniq("serving-retract-clear")
    _seed_serving_beats(
        store,
        host,
        [
            (7, None, 2, None),
            (6, None, 2, None),
            (5, None, 2, None),
            (4, None, 0, None),
            (3, None, 2, None),
            (2, None, 2, None),
            (1, None, 2, None),
        ],
    )
    assert _serving_findings(store, host) == []


def test_serving_pressure_retraction_gap_breaks_the_run(store: Store) -> None:
    """Same gap rule as the KV arm: two 3-beat retracted bursts split by
    a 6-minute scrape gap must not glue into one sustained run."""
    host = _uniq("serving-retract-gap")
    _seed_serving_beats(
        store,
        host,
        [
            (12, None, 2, None),
            (11, None, 2, None),
            (10, None, 2, None),
            (4, None, 2, None),
            (3, None, 2, None),
            (2, None, 2, None),
        ],
    )
    assert _serving_findings(store, host) == []


def test_serving_pressure_flat_swap_is_quiet(store: Store) -> None:
    host = _uniq("serving-flat")
    _seed_serving_beats(store, host, [(6 - i, 0.5, 0, 9000.0) for i in range(6)])
    assert _serving_findings(store, host) == []


def test_serving_pressure_ignores_swap_on_a_non_serving_host(
    store: Store,
) -> None:
    """Any Linux worker can swap; only a box with a successful serving
    scrape (a non-NULL ``serving_*`` row in the window) may fire on the
    swap-in signal."""
    host = _uniq("serving-noserve")
    _seed_serving_beats(
        store,
        host,
        [(8 - i, None, None, 1000 + 50 * i) for i in range(8)],
        served=False,
    )
    assert _serving_findings(store, host) == []


def test_serving_pressure_scrape_gap_breaks_the_run(store: Store) -> None:
    """Two 3-beat hot bursts split by a 6-minute scrape gap must not glue
    into one sustained 6-beat run."""
    host = _uniq("serving-gap")
    _seed_serving_beats(
        store,
        host,
        [
            (12, 0.95, None, None),
            (11, 0.95, None, None),
            (10, 0.95, None, None),
            (4, 0.95, None, None),
            (3, 0.95, None, None),
            (2, 0.95, None, None),
        ],
    )
    assert _serving_findings(store, host) == []


def _serving_keys(store: Store, *hosts: str) -> list[str]:
    return sorted(
        f.key
        for f in _probe_local_serving_pressure(store)
        if any(f.key.endswith(f":{h}") for h in hosts)
    )


def test_serving_pressure_aliases_second_identity_onto_base(store: Store) -> None:
    """gr744018: ``hostA`` and ``hostA-coder`` share the box's metrics, so
    the same pressure on both is ONE finding keyed on the base."""
    base = _uniq("hostA")
    second = f"{base}-coder"
    series = [(8 - i, None, None, 1000 + 50 * i) for i in range(8)]
    _seed_serving_beats(store, base, series)
    _seed_serving_beats(store, second, series)
    assert _serving_keys(store, base, second) == [f"local-serving-pressure:{base}"]
    (found,) = [f for f in _probe_local_serving_pressure(store) if base in f.key]
    assert second in found.detail and "swap-in" in found.detail


def test_serving_pressure_suffixed_identity_alone_keeps_own_key(
    store: Store,
) -> None:
    """No base beating in the window: the suffixed identity is its own box."""
    second = _uniq("hostA") + "-coder"
    _seed_serving_beats(
        store, second, [(8 - i, None, None, 1000 + 50 * i) for i in range(8)]
    )
    assert _serving_keys(store, second) == [f"local-serving-pressure:{second}"]


def test_serving_pressure_unrelated_host_unaffected_by_alias(store: Store) -> None:
    base = _uniq("hostA")
    other = _uniq("hostB")
    series = [(8 - i, None, None, 1000 + 50 * i) for i in range(8)]
    _seed_serving_beats(store, base, series)
    _seed_serving_beats(store, f"{base}-coder", series)
    _seed_serving_beats(store, other, series)
    assert _serving_keys(store, base, other) == sorted(
        [f"local-serving-pressure:{base}", f"local-serving-pressure:{other}"]
    )


def test_serving_pressure_fires_then_resolves(store: Store) -> None:
    """The digest lifecycle: a fired instance produces a ``stale``
    CheckResult named by its key, and a green probe produces the ``ok``
    row that auto-closes the alert next pass."""
    cond = Condition("local-serving-pressure", "warn", _probe_local_serving_pressure)
    host = _uniq("serving-cycle")
    _seed_serving_beats(
        store, host, [(8 - i, None, None, 1000 + 50 * i) for i in range(8)]
    )
    checks, findings = run_condition_checks(store, conditions=(cond,))
    stale = [c for c in checks if c.name == f"local-serving-pressure:{host}"]
    assert len(stale) == 1 and stale[0].status == "stale"
    assert len(findings) == 1

    _seed_serving_beats(store, host, [(2, 0.2, 0, 5000.0), (1, 0.2, 0, 5000.0)])
    checks, findings = run_condition_checks(store, conditions=(cond,))
    ok = [c for c in checks if c.name == "local-serving-pressure"]
    assert len(ok) == 1 and ok[0].status == "ok"
    assert findings == []


# ── backup-stale (gr738880) ──────────────────────────────────────────────
#
# The DB-node backup scripts stamp app_state backup.* only after a completed,
# NAS-verified run; a stale or missing-after-skip stamp is the only signal a
# skipped night leaves.


def _stamp_backup(
    store: Store,
    *,
    run_at: str | None,
    size: str = "36500000000",
    kind: str = "pg-dump-tar-zst",
) -> None:
    with store.pool.connection() as conn:
        conn.execute("DELETE FROM app_state WHERE key LIKE 'backup.%'")
        if run_at is not None:
            conn.execute(
                "INSERT INTO app_state (key, value) VALUES "
                "('backup.last_run_at', %s), ('backup.last_size_bytes', %s), "
                "('backup.last_kind', %s)",
                (run_at, size, kind),
            )
        conn.commit()


def _iso_ago(hours: float) -> str:
    when = datetime.now(UTC) - timedelta(hours=hours)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def backup_stamp(store: Store) -> Iterator[None]:
    yield
    _stamp_backup(store, run_at=None)


def test_backup_stale_no_record_is_no_finding(store: Store, backup_stamp) -> None:
    """A dev instance, or a prod whose scripts predate the stamp, must not
    alert."""
    _stamp_backup(store, run_at=None)
    assert _probe_backup_stale(store) == []


def test_backup_stale_fresh_stamp_is_green(store: Store, backup_stamp) -> None:
    _stamp_backup(store, run_at=_iso_ago(20))
    assert _probe_backup_stale(store) == []


def test_backup_stale_old_stamp_fires_one_finding(store: Store, backup_stamp) -> None:
    _stamp_backup(store, run_at=_iso_ago(37))
    (finding,) = _probe_backup_stale(store)
    assert finding.key == "backup-stale"
    assert "37h ago" in finding.detail
    assert "pg-dump-tar-zst" in finding.detail and "34.0 GiB" in finding.detail
    assert "free-space guard" in finding.detail and "backup-pg.log" in finding.detail
    assert finding.heal is None


def test_backup_stale_unparseable_stamp_is_a_finding(
    store: Store, backup_stamp
) -> None:
    _stamp_backup(store, run_at="last tuesday")
    (finding,) = _probe_backup_stale(store)
    assert finding.key == "backup-stale"
    assert "unparseable" in finding.detail and "'last tuesday'" in finding.detail


def test_backup_stale_threshold_override_is_respected(
    store: Store, backup_stamp, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stamp_backup(store, run_at=_iso_ago(10))
    assert _probe_backup_stale(store) == []
    monkeypatch.setenv("PRECIS_COND_BACKUP_STALE_H", "6")
    assert [f.key for f in _probe_backup_stale(store)] == ["backup-stale"]
    _stamp_backup(store, run_at=_iso_ago(40))
    monkeypatch.setenv("PRECIS_COND_BACKUP_STALE_H", "48")
    assert _probe_backup_stale(store) == []


def test_backup_stale_is_registered_and_resolves_on_restamp(
    store: Store, backup_stamp
) -> None:
    """Through the registry: stale → a ``stale`` row named by the key (warn),
    the next completed run's stamp → the ``ok`` row that auto-closes it."""
    cond = next(c for c in CONDITIONS if c.name == "backup-stale")
    assert cond.severity == "warn"
    _stamp_backup(store, run_at=_iso_ago(50))
    checks, findings = run_condition_checks(store, conditions=(cond,))
    stale = [c for c in checks if c.name == "backup-stale"]
    assert len(stale) == 1 and stale[0].status == "stale" and len(findings) == 1
    _stamp_backup(store, run_at=_iso_ago(1))
    checks, findings = run_condition_checks(store, conditions=(cond,))
    assert [c.status for c in checks if c.name == "backup-stale"] == ["ok"]
    assert findings == []
    assert any(r.subject == "backup-stale" for r in ALERT_RULES)


# ── backup-failed (gr814304) ─────────────────────────────────────────────
#
# Each DB-node backup leg's EXIT trap stamps app_state backup.<kind>.failed_at
# / .error on a non-zero exit and its next completed run deletes the keys, so
# a present key is "this leg is down" — the same-morning signal backup-stale
# cannot give while the other leg keeps the shared last_run_at fresh.


def _stamp_backup_failure(
    store: Store,
    *,
    kind: str = "pg-dump-tar-zst",
    failed_at: str | None = "2026-11-26T04:59:48Z",
    error: str | None = "exit 1 during pg_dump",
) -> None:
    with store.pool.connection() as conn:
        conn.execute("DELETE FROM app_state WHERE key LIKE 'backup.%'")
        if failed_at is not None:
            conn.execute(
                "INSERT INTO app_state (key, value) VALUES (%s, %s), (%s, %s)",
                (
                    f"backup.{kind}.failed_at",
                    failed_at,
                    f"backup.{kind}.error",
                    error or "exit 1 during pg_dump",
                ),
            )
        conn.commit()


@pytest.fixture
def backup_failure(store: Store) -> Iterator[None]:
    yield
    _stamp_backup_failure(store, failed_at=None)


def test_backup_failed_no_record_is_no_finding(store: Store, backup_failure) -> None:
    """A leg that never failed (or a prod whose scripts predate the failure
    stamp) must not alert — even with a fresh success stamp present."""
    _stamp_backup_failure(store, failed_at=None)
    _stamp_backup(store, run_at=_iso_ago(1))
    assert _probe_backup_failed(store) == []


def test_backup_failed_present_key_fires_one_finding_per_leg(
    store: Store, backup_failure
) -> None:
    _stamp_backup_failure(store)
    (finding,) = _probe_backup_failed(store)
    assert finding.key == "backup-failed:pg-dump-tar-zst"
    assert "pg-dump-tar-zst" in finding.detail
    assert "2026-11-26T04:59:48Z" in finding.detail
    assert "exit 1 during pg_dump" in finding.detail
    assert finding.heal is None
    # a second leg down at the same time is its own finding
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO app_state (key, value) VALUES "
            "('backup.pg-dump-dir.failed_at', '2026-11-26T05:10:00Z'), "
            "('backup.pg-dump-dir.error', 'exit 1 during free-space guard')"
        )
        conn.commit()
    findings = _probe_backup_failed(store)
    assert [f.key for f in findings] == [
        "backup-failed:pg-dump-tar-zst",
        "backup-failed:pg-dump-dir",
    ]


def test_backup_failed_is_registered_and_resolves_when_the_leg_recovers(
    store: Store, backup_failure
) -> None:
    """Through the registry: a failure record → a ``stale`` row named by the
    per-leg key (warn), the leg's next completed run deleting the keys → the
    ``ok`` row that auto-closes the alert."""
    cond = next(c for c in CONDITIONS if c.name == "backup-failed")
    assert cond.severity == "warn"
    _stamp_backup_failure(store)
    checks, findings = run_condition_checks(store, conditions=(cond,))
    stale = [c for c in checks if c.name == "backup-failed:pg-dump-tar-zst"]
    assert len(stale) == 1 and stale[0].status == "stale" and len(findings) == 1
    _stamp_backup_failure(store, failed_at=None)  # the leg's success DELETE
    checks, findings = run_condition_checks(store, conditions=(cond,))
    assert [c.status for c in checks if c.name == "backup-failed"] == ["ok"]
    assert findings == []
    assert any(r.subject == "backup-failed:{kind}" for r in ALERT_RULES)
