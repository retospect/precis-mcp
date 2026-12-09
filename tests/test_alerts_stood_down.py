"""The alert producer once the database was copied, with alert not on core.

Unless ``alert`` is selected for core content (``PRECIS_CORE_KINDS``; see
``tests/test_content_alert.py``), the kind gate closes the kind once the
copy ledger reports a completed copy. From then on the old alert tables are
frozen: a raise, a resolve or an ops push must not write them, must not
raise, and must still tell someone. Most tests here run without a database
(any use of the store fails); the last two check the decision on a real one.
"""

from __future__ import annotations

import contextlib
import gc
import json
import logging
import time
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
    for state in (alerts._LEDGER, alerts._LEDGER_BY_ID, alerts._COPIED, alerts._WARNED):
        state.clear()
    yield
    for state in (alerts._LEDGER, alerts._LEDGER_BY_ID, alerts._COPIED, alerts._WARNED):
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
    # No collector pass: a store is not in a reference cycle, so its entry
    # must go the moment it is freed. (The old version called gc.collect()
    # a hundred times; in a full-suite worker with a 3 GB heap that ran past
    # the five-minute hang timeout and the worker was killed.)
    enabled = gc.isenabled()
    # A full-suite worker's heap: a million live containers made each
    # collector pass slow; without one the loop stays fast.
    ballast: list[list[int]] = [[] for _ in range(1_000_000)]
    started = time.monotonic()
    gc.disable()
    try:
        for _ in range(50):
            first = _NoStore()
            copied_ids.add(id(first))
            assert alerts.stood_down(first) is True
            assert alerts.stood_down(first) is True
            address = id(first)
            del first
            assert len(alerts._COPIED) == 0
            copied_ids.discard(address)
            second = _NoStore()
            assert alerts.stood_down(second) is False
            del second
            assert len(alerts._COPIED) == 0
    finally:
        if enabled:
            gc.enable()
    assert time.monotonic() - started < 5
    del ballast
    assert len(asked) == 100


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


def _nursery_pass(store: Any) -> None:
    """A detector pass as the callers write it: page on a new critical."""
    _, is_new = alerts.raise_alert(
        store,
        source="nursery",
        fingerprint="dead:w",
        title="worker dead",
        severity="critical",
    )
    if is_new:
        alerts.notify_critical_alert(
            store, "worker dead", "no beat", fingerprint="dead:w"
        )


def test_a_failed_page_is_sent_again_while_the_condition_stands(
    copied: list[Any],
    no_store: Any,
    pages: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The spool share is away on the first pass and back on the second:
    the standing critical condition pages exactly once, on pass two."""
    spool = tmp_path / "spool"
    monkeypatch.setenv(alerts.OPS_SPOOL_DIR_ENV, str(spool))
    _nursery_pass(no_store)
    assert len(pages) == 1 and not spool.exists()
    spool.mkdir()
    _nursery_pass(no_store)
    assert len(pages) == 2 and len(list(spool.glob("*.json"))) == 1
    _nursery_pass(no_store)
    assert len(pages) == 2 and len(list(spool.glob("*.json"))) == 1


def test_a_resolved_condition_takes_its_pending_page_with_it(
    copied: list[Any],
    no_store: Any,
    pages: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(alerts.OPS_SPOOL_DIR_ENV, str(tmp_path / "spool"))
    _nursery_pass(no_store)
    alerts.resolve_alert_by_fingerprint(
        no_store, source="nursery", fingerprint="dead:w"
    )
    (tmp_path / "spool").mkdir()
    _nursery_pass(no_store)  # a new incident: its own first page
    _nursery_pass(no_store)
    assert len(pages) == 2 and len(list((tmp_path / "spool").glob("*.json"))) == 1


def test_dismiss_and_ack_leave_frozen_rows_alone(
    copied: list[Any], no_store: Any
) -> None:
    """Review B1: copied, alert not selected. The web dismiss route and the
    ack paths must not reach the frozen old rows (no_store fails on any use)."""
    until = datetime.now(UTC)
    assert alerts.resolve_alert(no_store, 5, resolved_by="operator") is False
    assert alerts.ack_alert(no_store, 5, until=until, acked_by="ops") is False
    assert alerts.unack_alert(no_store, 5) is False


#: A synthetic credential the secret scanner masks.
CREDENTIAL = "gh" + "p_" + ("aB3dE5fG7hJ9kL1mN3pQ" + "5rS7tU9vW1xY3zA5")


def test_a_pending_page_and_its_delivery_are_masked(
    copied: list[Any],
    no_store: Any,
    pages: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review B2: detector output with a credential is masked before the
    page is kept pending and before it is sent."""
    spool = tmp_path / "spool"
    monkeypatch.setenv(alerts.OPS_SPOOL_DIR_ENV, str(spool))
    detail = f"argv: deploy --token {CREDENTIAL}"
    _, is_new = alerts.raise_alert(
        no_store, source="nursery", fingerprint="leak", title="t", severity="critical"
    )
    assert is_new
    alerts.notify_critical_alert(no_store, "worker dead", detail, fingerprint="leak")
    page = alerts._ledger(no_store)[("nursery", "leak")].page
    assert page is not None and CREDENTIAL not in json.dumps(page)
    spool.mkdir()
    assert alerts.deliver_pending_pages(no_store) == 1
    (drop,) = list(spool.glob("*.json"))
    assert CREDENTIAL not in drop.read_text(encoding="utf-8")
    assert alerts._ledger(no_store)[("nursery", "leak")].page is None


def test_a_page_is_retried_without_a_new_sighting_of_its_condition(
    copied: list[Any],
    no_store: Any,
    pages: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review B3 (halt_heal): its escalation marker stops it raising the
    condition again, so a failed first page must go out on the next raise
    of any condition on the store."""
    spool = tmp_path / "spool"
    monkeypatch.setenv(alerts.OPS_SPOOL_DIR_ENV, str(spool))
    alerts.raise_alert(
        no_store, source="halt_heal", fingerprint="k", title="t", severity="critical"
    )
    alerts.notify_critical_alert(no_store, "halt heal stuck", fingerprint="k")
    assert len(pages) == 1 and not spool.exists()
    spool.mkdir()
    alerts.raise_alert(no_store, source="nursery", fingerprint="other", title="o")
    assert len(pages) == 2 and len(list(spool.glob("*.json"))) == 1
    alerts.raise_alert(no_store, source="nursery", fingerprint="other", title="o")
    assert len(pages) == 2


def test_overlapping_retries_send_a_page_once(
    copied: list[Any],
    no_store: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review B3: two threads retry the same pending page; the claim lets
    one send it, and the other finds nothing to send."""
    import threading

    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2")
    monkeypatch.setenv(alerts.OPS_SPOOL_DIR_ENV, str(tmp_path / "missing"))
    alerts.raise_alert(
        no_store, source="s", fingerprint="f", title="t", severity="critical"
    )
    alerts.notify_critical_alert(no_store, "page", fingerprint="f")
    entered, release = threading.Event(), threading.Event()
    sent: list[str] = []

    def slow_spool(title: str, body: str, *, target: str, key: str) -> Path:
        sent.append(key)
        entered.set()
        release.wait(timeout=10)
        return tmp_path / f"{key}.json"

    monkeypatch.setattr(alerts, "spool_ops_message", slow_spool)
    first = threading.Thread(target=alerts.deliver_pending_pages, args=(no_store,))
    first.start()
    assert entered.wait(timeout=10)
    assert alerts.deliver_pending_pages(no_store) == 0
    release.set()
    first.join(timeout=10)
    assert len(sent) == 1
    assert alerts.deliver_pending_pages(no_store) == 0


def test_each_store_keeps_its_own_ledger(copied: list[Any]) -> None:
    """Two databases in one process: a raise on A is no sighting on B, and
    a resolve on A leaves B's entry."""
    a: Any = _NoStore()
    b: Any = _NoStore()
    assert alerts.raise_alert(a, source="s", fingerprint="f", title="T") == (
        None,
        True,
    )
    assert alerts.raise_alert(b, source="s", fingerprint="f", title="T") == (
        None,
        True,
    )
    assert alerts.resolve_alert_by_fingerprint(a, source="s", fingerprint="f")
    assert alerts.open_alert_severity(b, source="s", fingerprint="f") == "warn"
    assert alerts.resolve_stale_alerts(a, source="s", live_fingerprints=()) == 0
    assert [r["fingerprint"] for r in alerts.list_open_alerts(b)] == ["f"]
    assert alerts.list_open_alerts(a) == []


def test_the_open_readers_answer_from_the_ledger(
    copied: list[Any], no_store: Any
) -> None:
    alerts.raise_alert(no_store, source="watchdog:embed", fingerprint="x", title="E")
    alerts.raise_alert(
        no_store,
        source="watchdog:fetch",
        fingerprint="y",
        title="F",
        severity="critical",
    )
    alerts.raise_alert(no_store, source="disk_check", fingerprint="z", title="D")
    alerts.raise_alert(no_store, source="disk_check", fingerprint="z", title="D")
    listed = alerts.list_open_alerts(no_store)
    assert [r["source"] for r in listed][0] == "watchdog:fetch"
    disk = next(r for r in listed if r["source"] == "disk_check")
    assert disk["ref_id"] is None and disk["seen_count"] == 2
    assert alerts.open_alert_sources(no_store, like="watchdog:%") == [
        "watchdog:embed",
        "watchdog:fetch",
    ]
    assert alerts.list_open_alerts(no_store, limit=1)[0]["severity"] == "critical"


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
    from precis.testing.content import copied_ledger, prepare_boot

    # A local patch, undone before the store fixture closes its real pool.
    with pytest.MonkeyPatch.context() as local:
        prepare_boot(local, store, content_db, enabled=kinds)
        copied_ledger(content_db, complete=complete)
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
    from precis.testing.content import copied_ledger

    copied_ledger(content_db, complete=complete)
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


@pytest.mark.db
def test_the_release_page_queues_a_real_message_row_when_not_copied(
    store: Store, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Finding 8: no mocked queue. An uncopied database gets a message row
    for asa_bot and no spool file."""
    from precis.workers.job_types import plan_dispatch as tick

    monkeypatch.setattr(content_api, "is_copied", lambda s: False)
    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2")
    monkeypatch.setenv(alerts.OPS_SPOOL_DIR_ENV, str(tmp_path))
    tick._page_release_hold(
        store, cast(Any, SimpleNamespace(id=1)), 2, "waiting", "release"
    )
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT title, meta->>'reason' FROM refs WHERE kind = 'message'"
        ).fetchall()
    assert rows == [
        ("coordinator ask td2 holds release", "release-hold coordinator-ask td2")
    ]
    assert list(tmp_path.glob("*.json")) == []


@pytest.mark.db
def test_a_delivery_key_queues_one_message_row(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review B3: a page retried after a lost acknowledgement is queued once."""
    monkeypatch.setattr(content_api, "is_copied", lambda s: False)
    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2")
    for _ in range(2):
        push = alerts.push_ops_message(store, "page", "body", once="incident-1")
        assert push.outcome == "queued"
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT count(*) FROM refs WHERE kind = 'message' "
            "AND meta->>'delivery_key' = 'incident-1'"
        ).fetchone()
    assert rows == (1,)


@pytest.mark.db
def test_the_open_readers_answer_from_old_rows_when_not_copied(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(content_api, "is_copied", lambda s: False)
    alerts.raise_alert(store, source="watchdog:embed", fingerprint="x", title="E")
    alerts.raise_alert(store, source="disk_check", fingerprint="z", title="D")
    gone, _ = alerts.raise_alert(
        store, source="watchdog:gone", fingerprint="g", title="G"
    )
    assert gone is not None and alerts.resolve_alert(store, gone)
    assert alerts.open_alert_sources(store, like="watchdog:%") == ["watchdog:embed"]
    assert {r["source"] for r in alerts.list_open_alerts(store)} == {
        "watchdog:embed",
        "disk_check",
    }
    alerts.raise_alert(
        store,
        source="nursery",
        fingerprint="backlog",
        title="B",
        extra_meta={"total": 297},
    )
    totals = {r["source"]: r["total"] for r in alerts.list_open_alerts(store)}
    assert totals == {"watchdog:embed": None, "disk_check": None, "nursery": 297}
