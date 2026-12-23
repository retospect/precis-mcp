"""Alerts as records on core content.

With ``alert`` selected (``PRECIS_CORE_KINDS``) the producer in
:mod:`precis.alerts` reads and writes alert records through Content, never
the old store doors or the old tables: each Store door fails the test, and
the old content tables are renamed away for the test's transaction, so raw
SQL on them fails too. The agent surface is the core kind
:class:`precis.content.kinds.alert.AlertHandler`.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record
from mcp_dispatch_pg.registry import link_type_put

import precis.content as api
from precis import alert_ids, alerts
from precis.config import PrecisConfig
from precis.content import gate, registry
from precis.content.handler import ConnectionSource
from precis.content.kinds.alert import (
    ACKED,
    NAME_SCHEME,
    RESOLVED,
    SEEN,
    AlertHandler,
)
from precis.dispatch import Hub
from precis.errors import Denied
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.testing.content import (
    ACTOR,
    data_counts,
    register_type,
    registry_rows,
    seed_created_at,
)
from precis.testing.db import connection_dsn
from precis.utils.db import with_tcp_keepalive
from tests._alert_rows import state_stamps

#: The old content tables, renamed away for each test's transaction.
OLD_TABLES = ("refs", "ref_tags", "tags", "chunks", "links")
#: The copy-ledger check, before a fixture forbids it.
REAL_STOOD_DOWN = alerts.stood_down

pytestmark = pytest.mark.db


def _forbid_old(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "tx",
        "get_ref",
        "insert_ref",
        "update_ref",
        "stamp_ref_meta",
        "retire_ref",
        "add_tag",
        "remove_tag",
        "add_link",
        "tags_for",
    ):
        monkeypatch.setattr(
            store, name, Mock(side_effect=AssertionError(f"old store call {name}"))
        )
    monkeypatch.setattr(
        store,
        "chunks",
        SimpleNamespace(
            insert_chunks=Mock(side_effect=AssertionError("old chunks")),
            list_chunks_for_ref=Mock(side_effect=AssertionError("old chunks")),
        ),
    )


def _register(content_db: psycopg.Connection[Any]) -> None:
    if "alert" not in registry_rows(content_db):
        register_type(content_db, type="alert", code="al")
    if "related-to" not in registry_rows(content_db, links=True):
        link_type_put(content_db, slug="related-to")
    content_db.execute(
        "INSERT INTO core.actor (slug) VALUES (%s) ON CONFLICT DO NOTHING",
        (alerts.SYSTEM_ACTOR,),
    )


@pytest.fixture
def content(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Content:
    _register(content_db)
    monkeypatch.setenv("PRECIS_CORE_KINDS", "alert")
    monkeypatch.delenv(alerts.ALERT_RERAISE_THROTTLE_ENV, raising=False)
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(content_db))
    monkeypatch.setattr(
        alerts, "stood_down", Mock(side_effect=AssertionError("copy ledger read"))
    )
    _forbid_old(store, monkeypatch)
    content_db.execute("SET LOCAL lock_timeout = '5s'")
    for table in OLD_TABLES:
        content_db.execute(f"ALTER TABLE public.{table} RENAME TO {table}_frozen_test")
    return Content(content_db, actor=ACTOR)


def _raise(store: Store, **changes: Any) -> tuple[int | None, bool]:
    arguments: dict[str, Any] = {
        "source": "disk_check",
        "fingerprint": "host-a:/",
        "title": "disk / at 97%",
        "detail": "3 GB free",
        "severity": "warn",
    }
    return alerts.raise_alert(store, **(arguments | changes))


def _one(content: Content, id: int) -> Record:
    return content.get(id)[0]


def _alerts(content: Content) -> list[Record]:
    rows = content.find(types="alert", retired=True, limit=100)
    assert isinstance(rows, list)
    return rows


def _state(row: Record, key: str, field: str) -> Any:
    value = row.state[key]
    assert isinstance(value, dict)
    return value[field]


def _holder(content: Content, value: str = "disk_check/host-a:/") -> int | None:
    rows = content.get(f"{NAME_SCHEME}:{value}", follow=False)
    return rows[0].id if rows else None


def test_raise_returns_a_record_and_a_repeat_returns_it_again(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    alert_id, is_new = _raise(store)
    assert isinstance(alert_id, int) and is_new
    row = _one(content, alert_id)
    assert row.type == "alert" and row.title == "disk / at 97%"
    assert row.text == "3 GB free"
    assert row.data == {
        "alert_source": "disk_check",
        "fingerprint": "host-a:/",
        "severity": "warn",
        "rule_id": alert_ids.rule_id("disk_check", "host-a:/"),
    }
    assert {"alert-state:open", "alert-source:disk_check", "severity:warn"} <= set(
        row.tags
    )
    assert _state(row, SEEN, "count") == 1
    assert _holder(content) == alert_id

    # The first repeat counts the sighting in state; the record is unchanged.
    assert _raise(store) == (alert_id, False)
    again = _one(content, alert_id)
    assert again.hash == row.hash and again.edited_at is None
    assert _state(again, SEEN, "count") == 2

    # Inside the throttle window a repeat writes nothing at all.
    counts = data_counts(content_db)
    stamps = state_stamps(content_db, alert_id)
    assert _raise(store) == (alert_id, False)
    assert data_counts(content_db) == counts
    assert state_stamps(content_db, alert_id) == stamps
    assert _state(_one(content, alert_id), SEEN, "count") == 2
    assert len(_alerts(content)) == 1


def test_a_changed_severity_updates_the_open_alert(
    store: Store, content: Content
) -> None:
    alert_id, _ = _raise(store)
    assert alert_id is not None
    _raise(store)
    assert _raise(store, severity="critical", detail="1 GB free") == (alert_id, False)
    row = _one(content, alert_id)
    assert isinstance(row.data, dict) and row.data["severity"] == "critical"
    assert row.text == "1 GB free"
    assert "severity:critical" in row.tags and "severity:warn" not in row.tags
    assert _state(row, SEEN, "count") == 3
    assert (
        alerts.open_alert_severity(store, source="disk_check", fingerprint="host-a:/")
        == "critical"
    )


def test_after_the_window_a_repeat_writes_again(
    store: Store, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    alert_id, _ = _raise(store)
    _raise(store)
    monkeypatch.setenv(alerts.ALERT_RERAISE_THROTTLE_ENV, "0")
    _raise(store)
    assert _state(_one(content, cast(int, alert_id)), SEEN, "count") == 3


def test_resolve_closes_it_and_a_later_raise_opens_a_new_one(
    store: Store, content: Content
) -> None:
    first, _ = _raise(store)
    assert first is not None
    assert alerts.resolve_alert_by_fingerprint(
        store, source="disk_check", fingerprint="host-a:/", resolved_by="probe"
    )
    row = _one(content, first)
    assert "alert-state:resolved" in row.tags and "alert-state:open" not in row.tags
    assert _state(row, RESOLVED, "by") == "probe"
    assert _holder(content) is None
    assert not alerts.resolve_alert_by_fingerprint(
        store, source="disk_check", fingerprint="host-a:/"
    )
    assert (
        alerts.open_alert_severity(store, source="disk_check", fingerprint="host-a:/")
        is None
    )

    second, is_new = _raise(store)
    assert is_new and second is not None and second != first
    assert _holder(content) == second
    history = alerts.alert_history(store, source="disk_check", fingerprint="host-a:/")
    assert history["state"] == "open" and history["recurrence"] == 2
    assert history["open"]["ref_id"] == second
    assert history["last_resolved_at"] is not None
    never = alerts.alert_history(store, source="disk_check", fingerprint="host-b:/")
    assert never["state"] == "never" and never["recurrence"] == 0


def test_list_open_alerts_sorts_and_hides_acked_alerts(
    store: Store, content: Content
) -> None:
    warn, _ = _raise(store)
    critical, _ = _raise(store, fingerprint="host-b:/", severity="critical")
    closed, _ = _raise(store, fingerprint="host-c:/")
    assert warn and critical and closed
    assert alerts.resolve_alert(store, closed, resolved_by="operator")
    assert not alerts.resolve_alert(store, closed)

    listed = alerts.list_open_alerts(store)
    assert [r["ref_id"] for r in listed] == [critical, warn]
    assert listed[1] | {"created_at": None, "updated_at": None} == {
        "ref_id": warn,
        "title": "disk / at 97%",
        "source": "disk_check",
        "fingerprint": "host-a:/",
        "severity": "warn",
        "detail": "3 GB free",
        "subject_ref_id": None,
        "seen_count": 1,
        "created_at": None,
        "updated_at": None,
        "acked_until": None,
        "total": None,
    }

    until = datetime.now(UTC) + timedelta(hours=1)
    assert alerts.ack_alert(store, critical, until=until, acked_by="ops")
    assert _state(_one(content, critical), ACKED, "by") == "ops"
    assert [r["ref_id"] for r in alerts.list_open_alerts(store)] == [warn]
    acked = alerts.list_open_alerts(store, include_acked=True)
    assert acked[0]["ref_id"] == critical and acked[0]["acked_until"]
    assert alerts.unack_alert(store, critical)
    assert len(alerts.list_open_alerts(store)) == 2
    assert not alerts.ack_alert(store, closed, until=until)


def test_open_alert_sources_reads_core(store: Store, content: Content) -> None:
    _raise(store, source="watchdog:embed")
    _raise(store, source="watchdog:fetch")
    closed, _ = _raise(store, source="watchdog:gone")
    _raise(store)
    assert closed is not None and alerts.resolve_alert(store, closed)
    assert alerts.open_alert_sources(store, like="watchdog:%") == [
        "watchdog:embed",
        "watchdog:fetch",
    ]
    assert alerts.open_alert_sources(store) == [
        "disk_check",
        "watchdog:embed",
        "watchdog:fetch",
    ]


def test_stale_and_quiet_alerts_resolve_by_source(
    store: Store, content: Content
) -> None:
    gone, _ = _raise(store, source="sweeper", fingerprint="off-lane-pin:a")
    kept, _ = _raise(store, source="sweeper", fingerprint="off-lane-pin:b")
    other, _ = _raise(store)
    assert gone and kept and other
    assert (
        alerts.resolve_stale_alerts(
            store, source="sweeper", live_fingerprints={"off-lane-pin:b"}
        )
        == 1
    )
    assert "alert-state:resolved" in _one(content, gone).tags
    assert "alert-state:open" in _one(content, kept).tags
    assert (
        alerts.resolve_quiet_alerts(store, windows=(("sweeper", "off-lane-pin:%", 0),))
        == 1
    )
    row = _one(content, kept)
    assert _state(row, RESOLVED, "by") == alerts.QUIET_RESOLVED_BY
    assert "alert-state:open" in _one(content, other).tags


def test_a_copied_open_alert_is_adopted_by_its_next_sighting(
    store: Store, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy carried open alerts without the name: the next raise finds
    them by tag and data and names them after backfill."""
    copied = content.put(
        "alert",
        title="disk / at 97%",
        text="3 GB free",
        data={
            "alert_source": "disk_check",
            "fingerprint": "host-a:/",
            "severity": "warn",
            "detail": "3 GB free",
            "seen_count": 4,
            "rule_id": alert_ids.rule_id("disk_check", "host-a:/"),
        },
        tags=["alert-state:open", "alert-source:disk_check", "severity:warn"],
    )
    assert (
        alerts.open_alert_severity(store, source="disk_check", fingerprint="host-a:/")
        == "warn"
    )
    assert _raise(store) == (copied.id, False)
    assert _holder(content) == copied.id
    # Unchanged and seen moments ago: the throttle holds the write.
    assert _one(content, copied.id).hash == copied.hash
    monkeypatch.setenv(alerts.ALERT_RERAISE_THROTTLE_ENV, "0")
    assert _raise(store) == (copied.id, False)
    row = _one(content, copied.id)
    assert row.text == "3 GB free"
    assert row.hash == copied.hash
    assert _state(row, SEEN, "count") == 5
    assert len(_alerts(content)) == 1


def test_an_alert_closed_through_its_tag_gives_up_the_name(
    store: Store, content: Content
) -> None:
    """An agent resolving through the tag door leaves the name on the record;
    the next raise takes it over for a new alert."""
    first, _ = _raise(store)
    assert first is not None
    content.tag(first, add=["alert-state:resolved"])
    second, is_new = _raise(store)
    assert is_new and second != first
    assert _holder(content) == second


def test_raise_links_its_subject(store: Store, content: Content) -> None:
    subject = content.put("alert", title="subject")
    alert_id, _ = _raise(store, subject_ref_id=subject.id)
    assert alert_id is not None
    links = content.links(alert_id, types="related-to")
    assert [(link.src, link.dst) for link in links] == [(alert_id, subject.id)]
    assert alerts.list_open_alerts(store)[0]["subject_ref_id"] == subject.id
    # A missing subject is skipped; the raise stands.
    other, is_new = _raise(store, fingerprint="host-b:/", subject_ref_id=999_999_999)
    assert is_new and other is not None


def test_opening_attempts_chat_once_even_on_failure(
    store: Store,
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notify = Mock(side_effect=OSError("chat offline"))
    plugin = Mock()
    plugin.load.return_value = notify
    monkeypatch.setattr(alerts, "entry_points", lambda **kw: [plugin])
    key, opened = _raise(store)
    assert opened and key
    original = _one(content, key).hash
    for _ in range(50):
        assert _raise(store) == (key, False)
    assert _one(content, key).hash == original
    notify.assert_called_once()
    assert "3 GB free" in notify.call_args.kwargs["text"]
    assert alerts.list_open_alerts(store)[0]["ref_id"] == key


def test_the_release_page_spools_a_real_file_on_a_copied_database(
    store: Store,
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Finding 8: no mocked queue. A copied database (the real stood_down
    over a copy ledger that says copied) puts the page on the spool."""
    monkeypatch.setattr(alerts, "stood_down", REAL_STOOD_DOWN)
    monkeypatch.setattr(api, "is_copied", lambda s: True)
    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2")
    monkeypatch.setenv(alerts.OPS_SPOOL_DIR_ENV, str(tmp_path))
    alerts.queue_ops_message(
        store,
        "coordinator ask td2 holds release",
        "Waiting for td2",
        reason="release-hold td2",
    )
    (drop,) = list(tmp_path.glob("*.json"))
    data = json.loads(drop.read_text(encoding="utf-8"))
    assert data["title"] == "coordinator ask td2 holds release"
    assert "td2" in data["body"]


@pytest.fixture
def runtime(
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> PrecisRuntime:
    pool = SimpleNamespace(connection=lambda: nullcontext(content_db))
    monkeypatch.setattr(api, "bind", lambda connection, **kw: content)
    hub = Hub()
    AlertHandler(cast(ConnectionSource, pool), actor=ACTOR)._register_with(hub)
    return PrecisRuntime(config=PrecisConfig(), hub=hub)


def test_agents_read_and_search_alerts_but_cannot_put(
    store: Store, content: Content, runtime: PrecisRuntime
) -> None:
    alert_id, _ = _raise(store)
    body, failed = runtime.dispatch_with_status(
        "get", {"kind": "alert", "id": f"al{alert_id}"}
    )
    assert not failed and "disk / at 97%" in body and "3 GB free" in body
    body, failed = runtime.dispatch_with_status(
        "search", {"kind": "alert", "tags": ["alert-source:disk_check"]}
    )
    assert not failed and f"al{alert_id}" in body
    body, failed = runtime.dispatch_with_status(
        "put", {"kind": "alert", "text": "hand-made"}
    )
    assert failed
    assert len(_alerts(content)) == 1


def test_the_tag_door_runs_the_alert_lifecycle(
    store: Store, content: Content, runtime: PrecisRuntime
) -> None:
    """Review B4: resolve A, re-raise as B, then reopen A through the door:
    refused, one open record. ack:6h silences instead of becoming a tag."""
    first, _ = _raise(store)
    body, failed = runtime.dispatch_with_status(
        "tag", {"kind": "alert", "id": f"al{first}", "add": ["alert-state:resolved"]}
    )
    assert not failed and "resolved" in body
    assert _holder(content) is None
    assert _state(_one(content, cast(int, first)), RESOLVED, "by") == ACTOR
    second, is_new = _raise(store)
    assert is_new and second != first
    body, failed = runtime.dispatch_with_status(
        "tag", {"kind": "alert", "id": f"al{first}", "add": ["alert-state:open"]}
    )
    assert failed and f"al{second}" in body
    assert [r["ref_id"] for r in alerts.list_open_alerts(store)] == [second]
    assert _holder(content) == second

    body, failed = runtime.dispatch_with_status(
        "tag", {"kind": "alert", "id": f"al{second}", "add": ["ack:6h", "triaged"]}
    )
    assert not failed
    row = _one(content, cast(int, second))
    assert "ack:6h" not in row.tags and "triaged" in row.tags
    assert _state(row, ACKED, "by") == ACTOR
    assert alerts.list_open_alerts(store) == []
    runtime.dispatch_with_status(
        "tag", {"kind": "alert", "id": f"al{second}", "remove": ["ack"]}
    )
    assert [r["ref_id"] for r in alerts.list_open_alerts(store)] == [second]

    # Once B is resolved, A may be reopened: it takes the name back.
    alerts.resolve_alert(store, cast(int, second))
    body, failed = runtime.dispatch_with_status(
        "tag", {"kind": "alert", "id": f"al{first}", "add": ["alert-state:open"]}
    )
    assert not failed and "reopened" in body
    assert _holder(content) == first
    assert RESOLVED not in _one(content, cast(int, first)).state
    assert _raise(store) == (first, False)


def test_get_serves_the_open_listing_and_failure_ids(
    store: Store, content: Content, runtime: PrecisRuntime
) -> None:
    """Review S7: /open and <source>/<fingerprint> through core dispatch."""
    open_id, _ = _raise(store)
    gone, _ = _raise(store, fingerprint="host-b:/")
    alerts.resolve_alert(store, cast(int, gone))
    body, failed = runtime.dispatch_with_status("get", {"kind": "alert", "id": "/open"})
    assert not failed and f"al{open_id}" in body and f"al{gone}" not in body
    body, failed = runtime.dispatch_with_status(
        "get", {"kind": "alert", "id": "disk_check/host-b:/"}
    )
    assert not failed and "resolved" in body and "recurrence: 1" in body
    body, failed = runtime.dispatch_with_status(
        "get", {"kind": "alert", "id": "disk_check/host-z:/"}
    )
    assert not failed and "never" in body and "recurrence: 0" in body
    body, failed = runtime.dispatch_with_status(
        "get", {"kind": "alert", "id": "disk_check/host-a:/"}
    )
    assert not failed and "open" in body and f"al{open_id}" in body


# ── gr8888540: the lifecycle doors pass the content gate ────────────────────


@pytest.mark.parametrize(
    "change",
    [
        {"add": ["alert-state:resolved"]},
        {"remove": ["alert-state:open"]},
        {"add": ["alert-state:open"]},
        {"add": ["ack:6h"]},
        {"remove": ["ack"]},
    ],
    ids=["resolve", "resolve-by-removal", "reopen", "ack", "unack"],
)
def test_gr8888540_lifecycle_tags_pass_check_write(
    store: Store,
    content: Content,
    runtime: PrecisRuntime,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, list[str]],
) -> None:
    """The kind's tag override ran resolve, reopen and ack without
    gate.check_write, so no tag rule a kind declares and no system-tag
    refusal could stop them. A refusing rule now stops each verb before
    anything is written, and sees the lifecycle tags it is judging."""
    alert_id, _ = _raise(store)
    assert alert_id is not None
    if change.get("add") == ["alert-state:open"]:
        alerts.resolve_alert(store, alert_id)
    seen: list[gate.Write] = []

    def refuse(
        who: gate.Principal, content: Content, write: gate.Write, door: Any
    ) -> None:
        seen.append(write)
        raise Denied("refused by a tag rule", next="ask the owner")

    monkeypatch.setattr(AlertHandler, "tag_rules", (refuse,))
    before = _one(content, alert_id)
    body, failed = runtime.dispatch_with_status(
        "tag", {"kind": "alert", "id": f"al{alert_id}", **change}
    )
    assert failed and "refused by a tag rule" in body, body
    assert [(w.verb, [s.id for s in w.subjects]) for w in seen] == [("tag", [alert_id])]
    assert (list(seen[0].add), list(seen[0].remove)) == (
        change.get("add", []),
        change.get("remove", []),
    )
    after = _one(content, alert_id)
    assert (after.tags, after.state) == (before.tags, before.state)


def test_gr8888540_open_listing_and_history_show_only_readable_alerts(
    store: Store, content: Content, runtime: PrecisRuntime
) -> None:
    """get /open and get <source>/<fingerprint> read every alert of the
    database without gate.check_read: an alert the request's credential is
    not given was listed with its id and title, and its history named it.
    Now it answers as if it did not exist."""
    secret = "zebra-pancake-hidden"
    shown, _ = _raise(store)
    hidden, _ = _raise(store, fingerprint="host-h:/", title=f"disk {secret}")
    assert shown is not None and hidden is not None

    def judge(kind: str, id: int) -> bool:
        return id != hidden

    with gate.credential(judge):
        body, failed = runtime.dispatch_with_status(
            "get", {"kind": "alert", "id": "/open"}
        )
        assert not failed and body.startswith("1 open alert(s)"), body
        assert f"al{shown}" in body and f"al{hidden}" not in body
        assert secret not in body
        body, failed = runtime.dispatch_with_status(
            "get", {"kind": "alert", "id": "disk_check/host-h:/"}
        )
        assert not failed, body
        assert f"al{hidden}" not in body and secret not in body
        assert "never" in body and "recurrence: 0" in body
        body, failed = runtime.dispatch_with_status(
            "get", {"kind": "alert", "id": "disk_check/host-a:/"}
        )
        assert not failed and f"al{shown}" in body and "recurrence: 1" in body


def test_the_reader_carries_a_raised_total(store: Store, content: Content) -> None:
    """health-digest-alerts reads a backlog detector's pre-LIMIT total."""
    _raise(store, source="nursery", fingerprint="backlog", extra_meta={"total": 297})
    (row,) = alerts.list_open_alerts(store)
    assert row["total"] == 297


def test_a_later_sighting_links_its_subject(store: Store, content: Content) -> None:
    """Review S6: an alert first raised without a subject gets its edge when
    a later (even throttled) sighting names one."""
    subject = content.put("alert", title="subject")
    alert_id, _ = _raise(store)
    assert alert_id is not None
    _raise(store)
    assert _raise(store, subject_ref_id=subject.id) == (alert_id, False)
    links = content.links(alert_id, types="related-to")
    assert [(link.src, link.dst) for link in links] == [(alert_id, subject.id)]


def test_the_kind_overrides_only_its_lifecycle_doors() -> None:
    assert {"get", "tag"} == {"get", "put", "edit", "search", "tag", "link"} & (
        AlertHandler.__dict__.keys()
    )
    spec = AlertHandler.spec
    assert not spec.uses_legacy_content
    assert (spec.supports_put, spec.supports_edit) == (False, False)
    assert all(
        (spec.supports_get, spec.supports_search, spec.supports_tag)
        + (spec.supports_link, spec.supports_delete)
    )
    policy = AlertHandler.derive_policy
    assert not (policy.vector or policy.keyword or policy.summary)
    assert registry.handler_class("alert") is AlertHandler
    assert registry.entries()["alert"].code == "al"


def _committed_core(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[], psycopg.Connection[Any]]:
    """Alert on core with each pool checkout its own committing connection,
    for tests that need two transactions at once. Returns the opener."""
    _register(content_db)
    content_db.commit()
    monkeypatch.setenv("PRECIS_CORE_KINDS", "alert")
    monkeypatch.setattr(
        alerts, "stood_down", Mock(side_effect=AssertionError("copy ledger read"))
    )
    _forbid_old(store, monkeypatch)

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(
            with_tcp_keepalive(connection_dsn(content_db)),
            connect_timeout=5,
            options="-clock_timeout=10000 -cstatement_timeout=15000",
        )

    monkeypatch.setattr(store.pool, "connection", connect)
    return connect


def _wait_for_a_lock_wait(content_db: psycopg.Connection[Any]) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        row = content_db.execute(
            "SELECT count(*) FROM pg_locks WHERE NOT granted"
        ).fetchone()
        if row and row[0]:
            return
        time.sleep(0.05)
    raise AssertionError("no transaction waited on the held record lock")


def test_quiet_resolve_rechecks_a_sighting_made_after_its_scan(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review B5: the sweep scans an alert as quiet, a detector sights it
    before the flip; the flip must see the sighting and leave it open."""
    connect = _committed_core(store, content_db, monkeypatch)
    alert_id, _ = _raise(store, source="sweeper", fingerprint="off-lane-pin:a")
    assert alert_id is not None
    old = datetime.now(UTC) - timedelta(hours=2)
    with connect() as aging:
        seed_created_at(aging, alert_id, old)
        Content(aging, actor=ACTOR).state(
            alert_id, SEEN, {"count": 2, "at": old.isoformat()}
        )
    detector = connect()
    try:
        Content(detector, actor=ACTOR).lock([alert_id], wait=True)
        result: list[int] = []
        sweep = threading.Thread(
            target=lambda: result.append(
                alerts.resolve_quiet_alerts(
                    store, windows=(("sweeper", "off-lane-pin:%", 3600),)
                )
            )
        )
        sweep.start()
        _wait_for_a_lock_wait(content_db)
        Content(detector, actor=ACTOR).state(
            alert_id, SEEN, {"count": 3, "at": datetime.now(UTC).isoformat()}
        )
        detector.commit()
        sweep.join(timeout=20)
    finally:
        detector.close()
    assert result == [0]
    row = Content(content_db, actor=ACTOR).get(alert_id)[0]
    assert "alert-state:open" in row.tags


@pytest.mark.parametrize(
    ("add", "remove"),
    [
        (["alert-state:resolved", "ack:2h"], []),
        (["alert-state:resolved", "alert-state:open"], []),
        (["ack:2h", "ack:5m"], []),
        (["ack:5m"], ["ack"]),
        ([], ["alert-state:resolved"]),
    ],
)
def test_bad_lifecycle_never_mutates(
    store: Store,
    content: Content,
    runtime: PrecisRuntime,
    add: list[str],
    remove: list[str],
) -> None:
    key, _ = _raise(store)
    assert key
    original = _one(content, key)
    _, failed = runtime.dispatch_with_status(
        "tag", {"kind": "alert", "id": key, "add": add, "remove": remove}
    )
    assert failed and _one(content, key).state == original.state
    assert _one(content, key).tags == original.tags


def test_unack_rollback_and_detail(
    store: Store, content: Content, runtime: PrecisRuntime
) -> None:
    a, _ = _raise(store)
    b, _ = _raise(store, fingerprint="host-b:/")
    assert a and b
    for handle in (a, "/open", "disk_check/host-a:/"):
        body, failed = runtime.dispatch_with_status(
            "get", {"kind": "alert", "id": handle}
        )
        assert not failed and "3 GB free" in body
    alerts.resolve_alert(store, b)
    runtime.dispatch_with_status("tag", {"kind": "alert", "id": a, "add": ["ack:1h"]})
    _, failed = runtime.dispatch_with_status(
        "tag", {"kind": "alert", "id": [a, b], "remove": ["ack"]}
    )
    assert failed and ACKED in _one(content, a).state
    runtime.dispatch_with_status("tag", {"kind": "alert", "id": a, "remove": ["ack"]})
    assert ACKED not in _one(content, a).state


def test_concurrent_raises_of_one_condition_make_one_record(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _committed_core(store, content_db, monkeypatch)
    workers = 4
    barrier = threading.Barrier(workers)

    def raise_one(_: int) -> tuple[int | None, bool]:
        barrier.wait(timeout=10)
        return _raise(store)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(raise_one, range(workers)))
    assert sum(is_new for _, is_new in results) == 1
    assert len({alert_id for alert_id, _ in results}) == 1
    assert Content(content_db, actor=ACTOR).find(types="alert", count=True) == 1


def test_daily_backfill_copies_verbatim_and_preserves_existing_payload(
    content_db: psycopg.Connection[Any], content: Content
) -> None:
    script = (
        Path(__file__).parents[1] / "scripts" / "backfill-daily-work.sql"
    ).read_text(encoding="utf-8")
    # Keep the fixture rollback in charge of the transaction.
    sql = script.split("BEGIN;", 1)[1].rsplit("COMMIT;", 1)[0]
    detail = "First line\r\nNext line\n  Indented Ω"
    data: dict[str, Any] = {"detail": detail, "severity": "warn"}
    original = content.put("alert", title="Test", data=data)
    reference = content.put("alert", title="Test", data=data, text=detail)
    untouched = [
        content.put("alert", title="Keep", text="Newer text", data=data),
        content.put("alert", title="Empty", data={"detail": ""}),
        content.put("alert", title="Null", data={"detail": None}),
        content.put("alert", title="Structured", data={"detail": ["lines"]}),
        content.put("memory", title="Other type", data=data),
    ]
    for _ in range(2):
        content_db.execute(sql)
        row = _one(content, original.id)
        assert row.text == detail and row.data == original.data
        assert row.hash == reference.hash
        for item in untouched:
            assert _one(content, item.id).hash == item.hash
    hits = content.find(types="alert", q="Indented", by="words")
    assert isinstance(hits, list) and original.id in {r.id for r in hits}
