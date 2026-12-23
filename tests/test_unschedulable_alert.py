"""Queue and placement alerts for native jobs and content parents."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from precis import jobrun
from precis.content import bind
from precis.store import Store
from precis.testing import jobrun as fixtures
from precis.workers import job_types
from precis.workers.sweeper import _alert_unschedulable_jobs

job_store_connection = fixtures.job_store_connection
job_run_enabled = fixtures.job_run_enabled
pytestmark = pytest.mark.usefixtures("job_run_enabled")


def _queue(store: Store, meta: dict[str, Any], parent_id: int | None = None) -> int:
    with store.tx() as conn:
        return jobrun.put(
            conn,
            meta["job_type"],
            meta["executor"],
            "worker",
            parent=parent_id,
            requires=meta.get("requires"),
            params=meta.get("params"),
            target_host=meta.get("params", {}).get("target_node"),
            data={k: meta[k] for k in ("serves_parent_wait",) if k in meta},
        )[0]


def _upsert_host_heartbeat(store: Store, host: str, *, age_minutes: float) -> None:
    """Seed/refresh a ``host_heartbeat`` row at a given age — the real
    heartbeat probe writes ``resource_slots`` and ``host_heartbeat``
    together each pass, so any advertisement in these tests should carry a
    matching heartbeat row (fresh, unless the test is deliberately
    simulating a fossil)."""
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO host_heartbeat (host, ts) "
            "VALUES (%s, now() - %s::interval) "
            "ON CONFLICT (host) DO UPDATE SET ts = EXCLUDED.ts",
            (host, f"{age_minutes} minutes"),
        )


def _alert_open(store: Store, fingerprint: str) -> bool:
    """True iff an unresolved alert with this fingerprint exists."""
    return bool(_alert_detail(store, fingerprint) is not None)


def _alert_detail(store: Store, fingerprint: str) -> str | None:
    """The stored detail of the open alert with this fingerprint, if any."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta->>'detail' FROM refs WHERE kind = 'alert' AND "
            "retired_at IS NULL AND resolved_at IS NULL AND "
            "meta->>'fingerprint' = %s LIMIT 1",
            (fingerprint,),
        ).fetchone()
    return str(row[0]) if row else None


def test_unpinned_unadvertised_job_is_flagged(store: Store) -> None:
    jid = _queue(
        store,
        {"job_type": "demo", "executor": "x", "requires": {"gpu": 1}, "params": {}},
    )
    _alert_unschedulable_jobs(store)
    assert _alert_open(store, f"unschedulable:{jid}") is True


def test_pinned_job_not_flagged(store: Store) -> None:
    """A target_node pin means the node gate still runs it — not stuck."""
    jid = _queue(
        store,
        {
            "job_type": "demo",
            "requires": {"gpu": 1},
            "executor": "x",
            "params": {"target_node": "spruce"},
        },
    )
    _alert_unschedulable_jobs(store)
    assert _alert_open(store, f"unschedulable:{jid}") is False


def test_advertised_capability_not_flagged(store: Store) -> None:
    store.sync_host_resource_slots("some_host", {"gpu": 1})
    _upsert_host_heartbeat(store, "some_host", age_minutes=0.5)
    jid = _queue(
        store,
        {"job_type": "demo", "executor": "x", "requires": {"gpu": 1}, "params": {}},
    )
    _alert_unschedulable_jobs(store)
    assert _alert_open(store, f"unschedulable:{jid}") is False


def test_fossil_advertisement_does_not_suppress_alert(store: Store) -> None:
    """gr333205: a retired daemon's frozen ``resource_slots`` row (heartbeat
    weeks stale) must not read as a live advertisement — the retract-on-
    absent discipline never runs again once the daemon is gone, so without
    a staleness filter this fossil masks the capability gap forever."""
    store.sync_host_resource_slots("retired_host", {"gpu": 1})
    _upsert_host_heartbeat(store, "retired_host", age_minutes=60 * 24 * 21)  # 3 weeks
    jid = _queue(
        store,
        {"job_type": "demo", "executor": "x", "requires": {"gpu": 1}, "params": {}},
    )
    _alert_unschedulable_jobs(store)
    assert _alert_open(store, f"unschedulable:{jid}") is True


def test_fresh_heartbeat_host_still_advertises(store: Store) -> None:
    """A host with a fresh heartbeat still counts as advertising — the
    staleness filter must not false-positive a live, quiet host."""
    store.sync_host_resource_slots("live_host", {"gpu": 1})
    _upsert_host_heartbeat(store, "live_host", age_minutes=1.0)
    jid = _queue(
        store,
        {"job_type": "demo", "executor": "x", "requires": {"gpu": 1}, "params": {}},
    )
    _alert_unschedulable_jobs(store)
    assert _alert_open(store, f"unschedulable:{jid}") is False


def test_no_requires_not_flagged(store: Store) -> None:
    jid = _queue(store, {"job_type": "demo", "executor": "x", "params": {}})
    _alert_unschedulable_jobs(store)
    assert _alert_open(store, f"unschedulable:{jid}") is False


@pytest.mark.parametrize("executor", ["coordinator", "job_inproc"])
@pytest.mark.parametrize(
    "mode,advertised,alert",
    [("model", False, True), ("model", True, False), ("local", False, False)],
)
def test_conditional_tool_need_selects_the_right_alert(
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    executor: str,
    mode: str,
    advertised: bool,
    alert: bool,
) -> None:
    spec = job_types.JobTypeSpec(
        name="demo_tool",
        params_schema={"type": "object"},
        compatible_executors=frozenset({executor}),
        requires=frozenset(),
        description="Conditional tool",
        conditional_requires=lambda params: (
            frozenset({"codex_bin"}) if params.get("mode") == "model" else frozenset()
        ),
        dispatch=lambda *_: None,
    )
    monkeypatch.setitem(job_types._REGISTRY, spec.name, spec)
    if advertised:
        store.sync_host_resource_slots("ash", {"codex_bin": 1})
        _upsert_host_heartbeat(store, "ash", age_minutes=0)
    jid = _queue(
        store, {"job_type": "demo_tool", "executor": executor, "params": {"mode": mode}}
    )
    _alert_unschedulable_jobs(store)
    assert _alert_open(store, f"unschedulable:{jid}") is alert
    if alert:
        detail = _alert_detail(store, f"unschedulable:{jid}") or ""
        assert "codex_bin" in detail and "codex login" in detail


def test_alert_resolves_once_capability_is_advertised(store: Store) -> None:
    """gr254322: a later-advertised capability closes the stale alert."""
    jid = _queue(
        store,
        {"job_type": "demo", "executor": "x", "requires": {"gpu": 1}, "params": {}},
    )
    _alert_unschedulable_jobs(store)
    assert _alert_open(store, f"unschedulable:{jid}") is True

    store.sync_host_resource_slots("some_host", {"gpu": 1})
    _upsert_host_heartbeat(store, "some_host", age_minutes=0.5)
    _alert_unschedulable_jobs(store)
    assert _alert_open(store, f"unschedulable:{jid}") is False


def test_alert_resolves_once_job_leaves_queued(store: Store) -> None:
    """gr254322: the job moving out of STATUS:queued also closes the alert."""
    jid = _queue(
        store,
        {"job_type": "demo", "executor": "x", "requires": {"gpu": 1}, "params": {}},
    )
    _alert_unschedulable_jobs(store)
    assert _alert_open(store, f"unschedulable:{jid}") is True

    with store.tx() as conn:
        assert jobrun.close(conn, jid, "cancelled")
    _alert_unschedulable_jobs(store)
    assert _alert_open(store, f"unschedulable:{jid}") is False


def _queue_aged_job(
    store: Store,
    *,
    job_type: str,
    origin: str | None,
    prio: int | None,
    queued_min_ago: float,
) -> int:

    with store.tx() as conn:
        n, _ = jobrun.put(
            conn,
            job_type,
            "job_inproc",
            "worker",
            origin=origin or "background",
            prio=prio or 5,
        )
        fixtures.seed_run_fields(
            conn, n, queued_at=datetime.now(UTC) - timedelta(minutes=queued_min_ago)
        )
        return n


def test_starved_control_alert_fires_on_aged_recurring(store: Store) -> None:
    """gr592211: a recurring job_inproc job queued >15m fires the
    starvation alert; background bulk work at the same age does not."""
    from precis.workers.sweeper import _alert_starved_control_jobs

    poll = _queue_aged_job(
        store,
        job_type="control",
        origin="recurring",
        prio=2,
        queued_min_ago=20,
    )
    _queue_aged_job(
        store,
        job_type="bulk",
        origin="background",
        prio=8,
        queued_min_ago=60,
    )
    _queue_aged_job(
        store,
        job_type="control",
        origin="recurring",
        prio=2,
        queued_min_ago=2,
    )
    assert _alert_starved_control_jobs(store) == 1
    assert _alert_open(store, "control:job_inproc") is True
    with store.pool.connection() as conn:
        detail = conn.execute(
            "SELECT title FROM refs WHERE kind = 'alert' "
            "AND resolved_at IS NULL "
            "AND meta->>'fingerprint' = 'control:job_inproc'",
        ).fetchone()
    assert detail is not None and f"#{poll}" in str(detail[0])


def test_starved_control_alert_self_resolves(store: Store) -> None:
    """The alert closes itself once no control job waits past the bound
    — a drained queue leaves no open alert."""
    from precis.workers.sweeper import _alert_starved_control_jobs

    poll = _queue_aged_job(
        store, job_type="control", origin="recurring", prio=2, queued_min_ago=20
    )
    _alert_starved_control_jobs(store)
    assert _alert_open(store, "control:job_inproc") is True

    with store.tx() as conn:
        assert jobrun.close(conn, poll, "cancelled")
    assert _alert_starved_control_jobs(store) == 0
    assert _alert_open(store, "control:job_inproc") is False


def test_starved_control_alert_not_hidden_by_bulk_backlog(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """td593845 review: the scan cap used to bound the scan BEFORE the
    control filter — a bulk backlog deeper than the cap pushed every
    overdue control row out of the scanned window, so the alert never
    fired. The cap now bounds control-class rows only."""
    import precis.workers.sweeper as sweeper_mod
    from precis.workers.sweeper import _alert_starved_control_jobs

    monkeypatch.setattr(sweeper_mod, "_UNSCHEDULABLE_SCAN_CAP", 3)
    for _ in range(5):
        _queue_aged_job(
            store,
            job_type="bulk",
            origin="background",
            prio=8,
            queued_min_ago=60,
        )
    _queue_aged_job(
        store,
        job_type="control",
        origin="recurring",
        prio=2,
        queued_min_ago=20,
    )
    assert _alert_starved_control_jobs(store) == 1
    assert _alert_open(store, "control:job_inproc") is True


def _paused_parent(store: Store, *tags: str, status: str | None = None) -> int:

    with store.tx() as conn:
        content = bind(conn, actor="worker")
        parent = content.put("memory", title="p")
        content.tag(
            parent.id, add=list(tags) + ([f"STATUS:{status}"] if status else [])
        )
        return parent.id


def test_parent_paused_job_is_flagged(store: Store) -> None:
    parent = _paused_parent(store, "waiting-for:fleet")
    jid = _queue(
        store, {"job_type": "demo", "executor": "ssh_node", "params": {}}, parent
    )
    assert _alert_unschedulable_jobs(store) == 1
    assert _alert_open(store, f"parent-paused:{jid}") is True


def test_terminal_parent_not_flagged(store: Store) -> None:
    """The alert reads the SAME predicate as the claim gate: a done
    parent's stale ``waiting-for:`` tag neither blocks the claim nor
    flags an alert."""
    parent = _paused_parent(store, "waiting-for:fleet", status="done")
    jid = _queue(
        store, {"job_type": "demo", "executor": "ssh_node", "params": {}}, parent
    )
    assert _alert_unschedulable_jobs(store) == 0
    assert _alert_open(store, f"parent-paused:{jid}") is False


def test_job_the_wait_is_for_is_not_flagged(store: Store) -> None:
    """gr738684: the ``ci_rerun`` a parked fix waits for is claimable, so
    no alert; with a second pause tag it is gated again and the alert
    names that tag only — removing the wait tag would not release it."""
    serving = {
        "job_type": "demo",
        "executor": "ssh_node",
        "params": {},
        "serves_parent_wait": "waiting-for:ci-rerun",
    }
    free = _queue(store, dict(serving), _paused_parent(store, "waiting-for:ci-rerun"))
    held = _queue(
        store,
        dict(serving),
        _paused_parent(store, "waiting-for:ci-rerun", "ask-user"),
    )
    assert _alert_unschedulable_jobs(store) == 1
    assert _alert_open(store, f"parent-paused:{free}") is False
    assert _alert_open(store, f"parent-paused:{held}") is True
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT title FROM refs WHERE kind = 'alert' AND meta->>'fingerprint' = %s",
            (f"parent-paused:{held}",),
        ).fetchone()
    assert row is not None
    assert "ask-user" in row[0] and "waiting-for:ci-rerun" not in row[0]


def test_unparent_gated_executor_not_flagged(store: Store) -> None:
    """``coordinator`` never passes ``parent_not_paused`` — the claim
    gate doesn't bind its jobs, so no parent-pause alert (the unschedulable
    check below stays the only scheduler surface for that lane)."""
    parent = _paused_parent(store, "halt:manual")
    jid = _queue(
        store, {"job_type": "demo", "executor": "coordinator", "params": {}}, parent
    )
    assert _alert_unschedulable_jobs(store) == 0
    assert _alert_open(store, f"parent-paused:{jid}") is False
