"""``health_digest`` on a copied database, with ``alert`` not on core.

The old alert rows are frozen once the copy is complete; the alert module
logs raises and keeps a ledger of what it accepted. The digest must ask
that module what is open, never read the frozen rows: a watchdog group
that emits checks only on failure must page again when it fails again
after a quiet pass, and the router and the panel must not present the
alerts that were open at copy time as today's state.

Same core fixture as the content test kit (``precis.testing.content``): each old Store
door fails the test, and the old content tables are renamed away for the
test's transaction, so raw SQL on them fails too. The ops spool is a real
directory.
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import psycopg
import pytest

from precis import alerts
from precis import content as content_api
from precis.store import Store
from precis.testing.content import forbid_old_doors, old_tables_renamed
from precis.workers import conditions
from precis.workers import health_digest as hd

pytestmark = pytest.mark.db

TARGET = "discord/1/2"


@pytest.fixture
def copied_db(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Store:
    """A store whose database reads as copied, old tables gone, spool real."""
    for state in (alerts._LEDGER, alerts._LEDGER_BY_ID, alerts._COPIED, alerts._WARNED):
        state.clear()
    monkeypatch.setattr(content_api, "is_copied", lambda _store: True)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, TARGET)
    monkeypatch.setenv(alerts.OPS_SPOOL_DIR_ENV, str(tmp_path))
    monkeypatch.delenv("PRECIS_UPLOAD_STAGING", raising=False)
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(content_db))
    forbid_old_doors(store, monkeypatch)
    old_tables_renamed(content_db)
    return store


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each page the spool was asked to drop (the real drop still happens)."""
    sent: list[str] = []
    real = alerts.spool_ops_message

    def spool(title: str, body: str, *, target: str, key: str) -> Path:
        sent.append(title)
        return real(title, body, target=target, key=key)

    monkeypatch.setattr(alerts, "spool_ops_message", spool)
    return sent


def _finding(group: str = "coherence", name: str = "probe") -> hd.CheckResult:
    return hd.CheckResult(group, name, "stale", "went stale", "warn", 30.0)


def _pass(
    store: Store, monkeypatch: pytest.MonkeyPatch, checks: list[hd.CheckResult]
) -> None:
    """One digest pass with a fixed set of checks (the entry point is real)."""
    monkeypatch.setattr(hd, "_evaluate_checks", lambda _store, specs=None: checks)
    monkeypatch.setattr(hd, "_store_checks_snapshot", lambda _store, _checks: None)
    # The doctor report is read from the old tables (not an alert read).
    monkeypatch.setattr(hd, "_lookup_fresh_doctor_report", lambda _store: None)
    monkeypatch.setattr(conditions, "run_condition_checks", lambda _store: ([], []))
    monkeypatch.setattr(conditions, "run_condition_heals", lambda _store, _f: None)
    hd.run_health_digest_pass(store)


def test_failure_silence_failure_pages_twice(
    copied_db: Store, monkeypatch: pytest.MonkeyPatch, pages: list[str], tmp_path: Path
) -> None:
    """A failure-only group: finding, no checks, finding again.

    The first pass pages (first sighting and the heartbeat is due); the
    quiet pass resolves the group's ledger entry; the second failure is a
    first sighting again, so it pages again even though the heartbeat is not
    due. The ledger entry surviving the quiet pass is the lost page.
    """
    _pass(copied_db, monkeypatch, [_finding()])
    assert pages == ["health_digest: degraded"]
    assert len(list(tmp_path.glob("ops-*.json"))) == 1
    assert alerts.open_alert_sources(copied_db, like="watchdog:%") == [
        "watchdog:coherence"
    ]

    _pass(copied_db, monkeypatch, [])
    assert alerts.open_alert_sources(copied_db, like="watchdog:%") == []
    assert pages == ["health_digest: degraded"]

    _pass(copied_db, monkeypatch, [_finding()])
    assert pages == ["health_digest: degraded", "health_digest: degraded"]


def test_the_panel_and_the_router_say_logged_only_and_touch_no_old_table(
    copied_db: Store,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    alerts.raise_alert(
        copied_db,
        source="watchdog:coherence",
        fingerprint="probe",
        title="[coherence] probe stale",
        detail="d",
        severity="critical",
    )
    monkeypatch.setattr(hd, "_freshness_layer1", lambda _conn: [])
    monkeypatch.setattr(
        hd,
        "_check_hosts_alive",
        lambda _conn: hd.CheckResult("h", "h", "ok", "", "info"),
    )
    with caplog.at_level(logging.INFO, logger=hd.log.name):
        assert hd._route_findings(copied_db) == frozenset()
    assert hd.ALERTS_LOGGED_ONLY in caplog.text

    panel = hd.health_panel(copied_db)
    assert panel["alerts_note"] == hd.ALERTS_LOGGED_ONLY
    assert panel["open_alerts"] == {"critical": 1}
    assert [row["title"] for row in panel["open_critical"]] == [
        "[coherence] probe stale"
    ]
