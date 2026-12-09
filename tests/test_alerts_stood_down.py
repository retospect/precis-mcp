"""The alert producer once the database was copied to the new layout.

The ``alert`` kind has no core implementation, so the kind gate closes it
once the copy ledger reports a completed copy, whatever
``PRECIS_CORE_KINDS`` holds. From then on the old alert tables are frozen:
a raise, a resolve or an ops push must not write them, must not raise, and
must still tell someone. Most tests here run without a database (any use
of the store fails); the last two check the decision on a real one.
"""

from __future__ import annotations

import contextlib
import gc
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest

from precis import alerts, jobapi
from precis import content as content_api
from precis.store import Store
from precis.utils.claude_quota import raise_auth_alert
from precis.workers import halt_recovery


class _NoStore:
    """A store whose every use fails the test."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"stood-down alert path touched store.{name}")


@pytest.fixture
def no_store() -> Any:
    return _NoStore()


@pytest.fixture
def copied(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every store reads as copied; returns the stores the ledger was asked about."""
    asked: list[Any] = []

    def is_copied(store: Any) -> bool:
        asked.append(store)
        return True

    monkeypatch.setattr(content_api, "is_copied", is_copied)
    return asked


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """A configured target and spool; returns each spooled page's title."""
    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2")
    monkeypatch.setenv(alerts.OPS_SPOOL_DIR_ENV, str(tmp_path))
    sent: list[str] = []
    real = alerts.spool_ops_message

    def spool(title: str, body: str, *, target: str, key: str) -> Path:
        sent.append(title)
        return real(title, body, target=target, key=key)

    monkeypatch.setattr(alerts, "spool_ops_message", spool)
    return sent


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(alerts.OPS_ALERT_TARGET_ENV, raising=False)
    monkeypatch.delenv(alerts.OPS_SPOOL_DIR_ENV, raising=False)
    monkeypatch.delenv("PRECIS_UPLOAD_STAGING", raising=False)
    for state in (alerts._LEDGER, alerts._COPIED, alerts._WARNED):
        state.clear()
    yield
    for state in (alerts._LEDGER, alerts._COPIED, alerts._WARNED):
        state.clear()


@pytest.mark.parametrize("kinds", ["", "memory", "memory,todo,gripe", "not-a-kind"])
@pytest.mark.parametrize("ledger", [True, False])
def test_stood_down_follows_the_copy_ledger_not_the_kind_switch(
    monkeypatch: pytest.MonkeyPatch, no_store: Any, kinds: str, ledger: bool
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", kinds)
    monkeypatch.setattr(content_api, "is_copied", lambda store: ledger)
    assert alerts.stood_down(no_store) is ledger


def test_a_copied_answer_is_kept_and_an_uncopied_one_rechecked(
    monkeypatch: pytest.MonkeyPatch, no_store: Any
) -> None:
    answers = iter([False, True])
    asked: list[int] = []

    def is_copied(store: Any) -> bool:
        asked.append(1)
        return next(answers)

    monkeypatch.setattr(content_api, "is_copied", is_copied)
    assert alerts.stood_down(no_store) is False
    assert alerts.stood_down(no_store) is False
    assert len(asked) == 1
    monkeypatch.setattr(alerts, "_COPIED_RECHECK_S", 0.0)
    assert alerts.stood_down(no_store) is True
    monkeypatch.setattr(alerts, "_COPIED_RECHECK_S", 3600.0)
    assert alerts.stood_down(no_store) is True
    assert len(asked) == 2


def test_a_copied_store_does_not_decide_for_a_later_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copied store's answer dies with it: a later store, even one at the
    same address, reads its own ledger (re-review repro: tests, rehearsal
    and restore tools open a copied then an uncopied database in one
    process)."""
    copied_ids: set[int] = set()
    asked: list[int] = []

    def is_copied(store: Any) -> bool:
        asked.append(id(store))
        return id(store) in copied_ids

    monkeypatch.setattr(content_api, "is_copied", is_copied)
    for _ in range(50):
        first = _NoStore()
        copied_ids.add(id(first))
        assert alerts.stood_down(first) is True
        assert alerts.stood_down(first) is True
        address = id(first)
        del first
        gc.collect()
        copied_ids.discard(address)
        second = _NoStore()
        assert alerts.stood_down(second) is False
        del second
        gc.collect()
    assert len(asked) == 100
    assert len(alerts._COPIED) == 0


def test_two_live_stores_keep_separate_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    copied_store, live_store = _NoStore(), _NoStore()
    monkeypatch.setattr(content_api, "is_copied", lambda store: store is copied_store)
    assert alerts.stood_down(copied_store) is True
    assert alerts.stood_down(live_store) is False
    assert alerts.stood_down(copied_store) is True


def test_a_store_without_weak_references_is_read_every_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[int] = []

    def is_copied(store: Any) -> bool:
        asked.append(1)
        return True

    monkeypatch.setattr(content_api, "is_copied", is_copied)
    stub = SimpleNamespace()
    assert alerts.stood_down(stub) and alerts.stood_down(stub)
    assert len(asked) == 2


def test_an_unreadable_ledger_stands_down_and_warns_once(
    monkeypatch: pytest.MonkeyPatch, no_store: Any, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(store: Any) -> bool:
        raise RuntimeError("cannot read port.step")

    monkeypatch.setattr(content_api, "is_copied", broken)
    caplog.set_level(logging.WARNING, logger="precis.alerts")
    for _ in range(3):
        assert alerts.stood_down(no_store) is True
        alerts.raise_alert(no_store, source="s", fingerprint="f", title="T")
        alerts.open_alert_severity(no_store, source="s", fingerprint="f")
    assert sum("copy ledger unreadable" in r.getMessage() for r in caplog.records) == 1


def test_raise_logs_once_returns_no_id_and_never_touches_the_store(
    copied: list[Any], no_store: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="precis.alerts")

    def disk() -> tuple[int | None, bool]:
        return alerts.raise_alert(
            no_store,
            source="disk_check",
            fingerprint="host-a:/",
            title="disk / at 97%",
            detail="3 GB free",
            severity="critical",
        )

    assert disk() == (None, True)
    assert disk() == (None, False)
    logged = [r for r in caplog.records if "logged only" in r.getMessage()]
    assert len(logged) == 1
    assert "[critical] disk / at 97%" in logged[0].getMessage()
    # The ledger was read once for the store, then cached.
    assert copied == [no_store]


def test_raise_logs_again_on_change_and_after_the_throttle(
    copied: list[Any],
    no_store: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="precis.alerts")

    def starved(severity: str) -> None:
        alerts.raise_alert(
            no_store,
            source="sweeper",
            fingerprint="starved:x",
            title="starved",
            severity=severity,
        )

    starved("warn")
    starved("critical")
    monkeypatch.setenv(alerts.ALERT_RERAISE_THROTTLE_ENV, "0")
    starved("critical")
    assert sum("logged only" in r.getMessage() for r in caplog.records) == 3


def test_severity_and_resolves_read_the_ledger(
    copied: list[Any], no_store: Any
) -> None:
    alerts.raise_alert(
        no_store, source="s", fingerprint="a", title="A", severity="warn"
    )
    alerts.raise_alert(no_store, source="s", fingerprint="b", title="B")
    alerts.raise_alert(no_store, source="t", fingerprint="a", title="T")
    assert alerts.open_alert_severity(no_store, source="s", fingerprint="a") == "warn"
    assert (
        alerts.resolve_stale_alerts(no_store, source="s", live_fingerprints={"b"}) == 1
    )
    assert alerts.open_alert_severity(no_store, source="s", fingerprint="a") is None
    assert alerts.open_alert_severity(no_store, source="t", fingerprint="a") == "warn"
    assert alerts.resolve_alert_by_fingerprint(no_store, source="s", fingerprint="b")
    assert not alerts.resolve_alert_by_fingerprint(
        no_store, source="s", fingerprint="b"
    )
    # A resolved condition that comes back is a first sighting again.
    again = alerts.raise_alert(no_store, source="s", fingerprint="a", title="A")
    assert again == (None, True)


def test_each_push_is_one_spooled_page(
    copied: list[Any], no_store: Any, pages: list[str], tmp_path: Path
) -> None:
    assert alerts.notify_critical_alert(
        no_store, "worker dead", "no beat", fingerprint="w"
    )
    assert pages == ["🚨 worker dead"]
    drops = list(tmp_path.glob("*.json"))
    assert len(drops) == 1
    payload = json.loads(drops[0].read_text(encoding="utf-8"))
    assert payload["target"] == "discord/1/2"
    assert "worker dead" in payload["body"]


def test_two_sources_sharing_a_fingerprint_keep_separate_drops(
    copied: list[Any], no_store: Any, pages: list[str], tmp_path: Path
) -> None:
    alerts.notify_critical_alert(no_store, "disk full on a", fingerprint="host-a")
    alerts.notify_critical_alert(no_store, "worker dead on a", fingerprint="host-a")
    assert len(pages) == 2
    assert len(list(tmp_path.glob("*.json"))) == 2


def test_ops_push_without_a_spool_is_dropped_not_raised(
    copied: list[Any], no_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2")
    assert alerts.queue_ops_message(no_store, "t", "b") is False
    with pytest.raises(RuntimeError):
        alerts.queue_ops_message(no_store, "t", "b", raise_on_error=True)


def test_quota_auth_alert_pages_once_for_a_standing_condition(
    copied: list[Any], no_store: Any, pages: list[str]
) -> None:
    """quota_check's auth alert: raise, resolve, and a push on first sighting only."""
    raise_auth_alert(no_store, host="host-a")
    raise_auth_alert(no_store, host="host-a")
    raise_auth_alert(no_store, host="host-a")
    assert len(pages) == 1
    assert "can't authenticate on host-a" in pages[0]


class _HaltConn:
    """Old-table reads answer empty (reads stay allowed); a write fails."""

    def execute(self, query: str, params: Any = None) -> Any:
        verb = query.lstrip().split(None, 1)[0].upper()
        if verb in {"INSERT", "UPDATE", "DELETE"}:
            raise AssertionError(f"old table write: {' '.join(query.split())[:60]}")
        return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        yield


def _ledger_reads(monkeypatch: pytest.MonkeyPatch, ledger: str) -> None:
    """The real stood_down_on, over a copy ledger that is complete or fails."""
    from precis.port.runner import Runner

    def copied(self: Any, conn: Any) -> bool:
        if ledger == "fails":
            raise psycopg.errors.QueryCanceled("statement timeout")
        return ledger == "copied"

    monkeypatch.setattr(Runner, "copied", copied)


class _HaltStore(_NoStore):
    @contextlib.contextmanager
    def tx(self) -> Iterator[_HaltConn]:
        yield _HaltConn()


def _halt_world(
    monkeypatch: pytest.MonkeyPatch,
    tags: dict[int, set[str]],
    runs: list[Any],
    *,
    ledger: str = "copied",
) -> list[int]:
    """Drive halt_recovery DB-free on the job.run path; returns released parents."""
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setattr(jobapi, "on_run", lambda: True)
    _ledger_reads(monkeypatch, ledger)
    monkeypatch.setattr(halt_recovery, "_lock", lambda conn: True)
    monkeypatch.setattr(halt_recovery.jobapi, "runs", lambda conn, where, **kw: runs)
    monkeypatch.setattr(
        halt_recovery,
        "Content",
        lambda conn, actor=None: SimpleNamespace(states=lambda key: {}),
    )
    halts = {parent: {"class": "infra"} for parent in tags}
    monkeypatch.setattr(
        halt_recovery,
        "_park_rows",
        lambda conn, probe=False: [
            (p, dict(halts[p]), t)
            for p in sorted(tags)
            for t in sorted(tags[p])
            if t.startswith("waiting-for:")
        ],
    )

    def retag(
        store: Any, conn: Any, parent: int, *, add: Any = (), remove: Any = ()
    ) -> None:
        tags[parent] -= set(remove)
        tags[parent] |= set(add)

    monkeypatch.setattr(halt_recovery, "_tags", retag)
    monkeypatch.setattr(
        halt_recovery,
        "_save_halt",
        lambda conn, ref_id, halt: halts.update({ref_id: halt}),
    )
    released: list[int] = []

    def release(store: Any, conn: Any, parent: int, halt: Any, tag: str) -> bool:
        released.append(parent)
        tags[parent].discard(tag)
        return True

    monkeypatch.setattr(halt_recovery, "_release", release)
    return released


def test_halt_recovery_does_not_trip_a_breaker_it_cannot_track(
    copied: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three infra halts across two todos would trip the breaker; stood down,
    no alert row can hold its state, so the cohort must not be parked under
    it (it could never probe or release)."""
    now = datetime.now(UTC).isoformat()
    tags = {11: {"waiting-for:infra"}, 12: {"waiting-for:infra"}}
    runs = [
        SimpleNamespace(id=i, parent=p, data={"halt": {"at": now}})
        for i, p in ((1, 11), (2, 11), (3, 12))
    ]
    _halt_world(monkeypatch, tags, runs)
    store = _HaltStore()
    for _ in range(3):
        halt_recovery.advance_halt_recovery(cast(Store, store))
    assert tags == {11: {"waiting-for:infra"}, 12: {"waiting-for:infra"}}


def test_halt_recovery_releases_a_cohort_parked_before_the_copy(
    copied: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    tags = {21: {"waiting-for:outage-77"}}
    released = _halt_world(monkeypatch, tags, [])
    halt_recovery.advance_halt_recovery(cast(Store, _HaltStore()))
    assert released == [21]
    assert tags == {21: set()}


def test_a_failed_ledger_read_keeps_a_parked_cohort_waiting(
    copied: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A statement timeout on the ledger read is not a copy: the cohort
    waits on its breaker alert instead of being released."""
    tags = {21: {"waiting-for:outage-77"}}
    released = _halt_world(monkeypatch, tags, [], ledger="fails")
    halt_recovery.advance_halt_recovery(cast(Store, _HaltStore()))
    assert released == []
    assert tags == {21: {"waiting-for:outage-77"}}


@pytest.mark.parametrize(("ledger", "kept"), [("fails", True), ("copied", False)])
def test_a_failed_ledger_read_keeps_the_open_breaker(
    monkeypatch: pytest.MonkeyPatch, ledger: str, kept: bool
) -> None:
    _ledger_reads(monkeypatch, ledger)
    breaker = (77, {"state": "open"})
    monkeypatch.setattr(
        halt_recovery.todorow_data,
        "latest_open_alert",
        lambda conn, source, fingerprint: breaker,
    )
    got = halt_recovery._open_breaker(cast(psycopg.Connection, _HaltConn()))
    assert (got == breaker) is kept


def _alert_rows(connection: psycopg.Connection[Any]) -> int:
    row = connection.execute(
        "SELECT count(*) FROM refs WHERE kind = 'alert' AND alert_source = 'probe'"
    ).fetchone()
    assert row is not None
    return int(row[0])


@pytest.mark.db
@pytest.mark.parametrize(
    ("complete", "kinds", "written"),
    [(True, "", 0), (False, "memory", 1)],
)
def test_the_copy_ledger_decides_on_a_real_database(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    complete: bool,
    kinds: str,
    written: int,
) -> None:
    """A copied database with the kind switch empty writes no alert row; an
    uncopied one with kinds on core still does (the old tables are live)."""
    from tests.test_copied_database_gate import _ledger, _prepare

    # A local patch, undone before the store fixture closes its real pool.
    with pytest.MonkeyPatch.context() as local:
        _prepare(local, store, content_db, enabled=kinds)
        _ledger(content_db, complete=complete)
        ref_id, is_new = alerts.raise_alert(
            store, source="probe", fingerprint="f", title="probe alert"
        )
        assert is_new
        assert (ref_id is None) is complete
        assert _alert_rows(content_db) == written


@pytest.mark.db
@pytest.mark.parametrize("complete", [True, False])
def test_stood_down_on_reads_the_real_ledger_and_a_timeout(
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    complete: bool,
) -> None:
    """The real stood_down_on: a complete ledger is a copy, an incomplete
    one is not, and a statement timeout answers what the caller asked for,
    leaving the caller's transaction usable."""
    from precis.port.runner import Runner
    from tests.test_copied_database_gate import _ledger

    _ledger(content_db, complete=complete)
    assert alerts.stood_down_on(content_db) is complete
    assert alerts.stood_down_on(content_db, unreadable=False) is complete

    real = Runner.copied

    def slow(self: Any, conn: Any) -> bool:
        conn.execute("SELECT pg_sleep(1)")
        return real(self, conn)

    monkeypatch.setattr(Runner, "copied", slow)
    content_db.execute("SET LOCAL statement_timeout = '50ms'")
    try:
        assert alerts.stood_down_on(content_db, unreadable=False) is False
        assert alerts.stood_down_on(content_db) is True
    finally:
        content_db.execute("SET LOCAL statement_timeout = 0")
    assert content_db.execute("SELECT 1").fetchone() == (1,)


def test_quiet_resolve_stands_down(copied: list[Any], no_store: Any) -> None:
    """Pre-copy budget and sweeper alerts pass their quiet window on a copied
    database: nothing resolves and the frozen tables are never touched."""
    assert alerts.resolve_quiet_alerts(no_store) == 0
