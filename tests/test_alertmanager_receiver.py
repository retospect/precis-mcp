"""Alertmanager webhook receiver: payload -> ops message, and the failure
direction (anything not queued answers non-2xx so Alertmanager retries)."""

from __future__ import annotations

import argparse
import json
import stat
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from precis import alerts
from precis.cli import alertmanager_receiver as cli
from precis.store import Store, migrate
from precis.workers import alertmanager_receiver as rcv


def _store() -> Store:
    return cast(Store, object())


def _group(
    status: str = "firing", names: tuple[str, ...] = ("PostgresDown",)
) -> dict[str, Any]:
    return {
        "version": "4",
        "groupKey": '{}:{alertname="PostgresDown"}',
        "status": status,
        "alerts": [
            {
                "status": status,
                "fingerprint": f"fp{i}",
                "labels": {
                    "alertname": n,
                    "severity": "critical",
                    "instance": "203.0.113.5:9100",
                },
                "annotations": {"summary": f"{n} is down"},
            }
            for i, n in enumerate(names)
        ],
    }


@pytest.fixture(autouse=True)
def _alert_tables_live(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stub stores here have no copy ledger; the frozen tests opt in."""
    monkeypatch.setattr(rcv, "stood_down", lambda store: False)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, bool]]:
    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2")
    calls: list[tuple[str, str, bool]] = []

    def fake(store, title, body, *, reason="", raise_on_error=False):
        calls.append((title, body, raise_on_error))
        return True

    monkeypatch.setattr(rcv, "queue_ops_message", fake)
    return calls


def test_firing_group_formats_title_and_lines() -> None:
    title, body, _ = rcv.format_group(_group(names=("A", "B")))
    assert "FIRING: A, B (2)" in title
    assert "A @​ 203.0.113.5:9100: A is down" in body
    assert body.splitlines()[0] == title


def test_resolved_group_says_resolved() -> None:
    title, _, _ = rcv.format_group(_group("resolved"))
    assert "RESOLVED" in title and "FIRING" not in title


def test_large_group_is_capped_and_counted() -> None:
    names = tuple(f"R{i}" for i in range(rcv.MAX_ALERTS_LISTED + 5))
    _, body, _ = rcv.format_group(_group(names=names))
    assert "... +5 more" in body
    assert len(body.splitlines()) == rcv.MAX_ALERTS_LISTED + 2


def test_mentions_are_defanged_and_lines_capped() -> None:
    g = _group(names=("@everyone", "<@&123>"))
    g["alerts"][0]["annotations"]["summary"] = "@here " + "x" * 5000
    title, body, _ = rcv.format_group(g)
    for text in (title, body):
        assert "@everyone" not in text and "<@&" not in text and "@here" not in text
        assert all(text[i + 1] == "\u200b" for i, c in enumerate(text[:-1]) if c == "@")
    assert all(len(line) <= rcv.MAX_LINE_CHARS for line in body.splitlines()[1:])


def test_handler_has_socket_timeout() -> None:
    server = rcv.make_server(_store, "127.0.0.1", 0)
    try:
        handler_cls: Any = server.RequestHandlerClass
        assert handler_cls.timeout == rcv.REQUEST_TIMEOUT_S
    finally:
        server.server_close()


@pytest.mark.parametrize(
    "bad", [[], "x", {}, {"alerts": []}, {"alerts": ["x"]}, {"alerts": None}]
)
def test_non_groups_are_400(bad: Any, sent: list) -> None:
    code, _ = rcv.handle_payload(_store, bad, rcv.Deduper())
    assert code == 400 and sent == []


def test_queue_success_and_repeat_dedupe(sent: list) -> None:
    d = rcv.Deduper()
    assert rcv.handle_payload(_store, _group(), d) == (200, "queued")
    assert rcv.handle_payload(_store, _group(), d)[0] == 200
    assert len(sent) == 1, "identical group inside the TTL queues once"
    assert sent[0][2] is True, "receiver must ask queue_ops_message to raise"
    # resolved is a different message, not a duplicate
    rcv.handle_payload(_store, _group("resolved"), d)
    assert len(sent) == 2


def test_dedupe_expires() -> None:
    now = [0.0]
    d = rcv.Deduper(ttl_s=10, clock=lambda: now[0])
    d.mark("k")
    assert d.seen("k")
    now[0] = 11
    assert not d.seen("k")


def test_no_target_is_503_and_not_marked_delivered(
    monkeypatch: pytest.MonkeyPatch, sent: list
) -> None:
    monkeypatch.delenv(alerts.OPS_ALERT_TARGET_ENV)
    d = rcv.Deduper()
    assert rcv.handle_payload(_store, _group(), d)[0] == 503
    assert sent == []
    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2")
    assert rcv.handle_payload(_store, _group(), d)[0] == 200, "retry not suppressed"


def test_queue_failure_is_500_and_retry_is_not_deduped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2")
    boom = [True]

    def flaky(store, title, body, *, reason="", raise_on_error=False):
        if boom[0]:
            raise RuntimeError("db down")
        return True

    monkeypatch.setattr(rcv, "queue_ops_message", flaky)
    d = rcv.Deduper()
    assert rcv.handle_payload(_store, _group(), d)[0] == 500
    boom[0] = False
    assert rcv.handle_payload(_store, _group(), d) == (200, "queued")


def _no_spool_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """No spool configured by either channel."""
    monkeypatch.delenv(alerts.OPS_SPOOL_DIR_ENV, raising=False)
    monkeypatch.delenv("PRECIS_UPLOAD_STAGING", raising=False)


def test_queue_failure_spools_to_the_ops_spool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # gr814304 review: the DB write needs Postgres — the resource a
    # full-volume alert reports on — so a queue failure drops the group on
    # the shared spool for asa_bot's drain instead of answering 500.
    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2/2")
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o750)
    monkeypatch.setenv(alerts.OPS_SPOOL_DIR_ENV, str(spool))

    def down(store, title, body, *, reason="", raise_on_error=False):
        raise RuntimeError("db down")

    monkeypatch.setattr(rcv, "queue_ops_message", down)
    d = rcv.Deduper()
    code, reason = rcv.handle_payload(_store, _group(), d)
    assert code == 200 and "spool" in reason
    (drop,) = list((tmp_path / "spool").glob("*.json"))
    assert stat.S_IMODE(drop.stat().st_mode) == 0o640
    assert stat.S_IMODE(spool.stat().st_mode) == 0o750
    data = json.loads(drop.read_text(encoding="utf-8"))
    assert data["target"] == "discord/1/2/2"
    assert data["title"].startswith("🔥 FIRING")
    # the posted body carries the same divider + timestamp wrap a queued
    # message gets, so the drain posts it verbatim
    assert data["body"].startswith(alerts.OPS_POST_DIVIDER)
    assert "<t:" in data["body"] and "PostgresDown" in data["body"]
    # a repeat inside the dedupe window is acknowledged, not re-spooled
    assert rcv.handle_payload(_store, _group(), d)[0] == 200
    assert list((tmp_path / "spool").glob("*.json")) == [drop]


def test_spool_dir_derives_from_upload_staging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2/2")
    monkeypatch.delenv(alerts.OPS_SPOOL_DIR_ENV, raising=False)
    monkeypatch.setenv(
        "PRECIS_UPLOAD_STAGING", str(tmp_path / "papers" / "precis-upload-staging")
    )
    monkeypatch.setattr(
        rcv,
        "queue_ops_message",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")),
    )
    spool = tmp_path / "papers" / "ops-alert-spool"
    assert alerts.ops_spool_dir() == spool
    spool.mkdir(parents=True)
    assert rcv.handle_payload(_store, _group(), rcv.Deduper())[0] == 200
    assert list((tmp_path / "papers" / "ops-alert-spool").glob("*.json"))


def test_queue_and_spool_failures_are_500(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2/2")
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv(alerts.OPS_SPOOL_DIR_ENV, str(blocker / "spool"))
    monkeypatch.setattr(
        rcv,
        "queue_ops_message",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")),
    )
    assert rcv.handle_payload(_store, _group(), rcv.Deduper())[0] == 500


def test_queue_failure_without_any_spool_stays_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2/2")
    _no_spool_env(monkeypatch)
    monkeypatch.setattr(
        rcv,
        "queue_ops_message",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")),
    )
    assert rcv.handle_payload(_store, _group(), rcv.Deduper())[0] == 500


def test_successful_queue_removes_a_stale_spool_drop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A group that spooled during the outage then queued on the retry must
    # not also post from the drain — the queue win deletes the drop.
    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2/2")
    monkeypatch.setenv(alerts.OPS_SPOOL_DIR_ENV, str(tmp_path))
    key = rcv.format_group(_group())[2]
    stale = tmp_path / f"{key}.json"
    stale.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(rcv, "queue_ops_message", lambda *a, **k: True)
    assert rcv.handle_payload(_store, _group(), rcv.Deduper()) == (200, "queued")
    assert not stale.exists()


def test_stood_down_spools_under_the_group_key_and_a_later_queue_removes_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Database down (ledger unreadable) or alert tables frozen: the group
    spools under its own key, never answers "queued", and the drop is the
    one a later successful queue removes, so the drain cannot post it a
    second time."""
    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2/2")
    monkeypatch.setenv(alerts.OPS_SPOOL_DIR_ENV, str(tmp_path))
    queued: list[str] = []

    def queue(store, title, body, *, reason="", raise_on_error=False):
        queued.append(title)
        return True

    monkeypatch.setattr(rcv, "queue_ops_message", queue)
    monkeypatch.setattr(rcv, "stood_down", lambda store: True)
    key = rcv.format_group(_group())[2]
    code, reason = rcv.handle_payload(_store, _group(), rcv.Deduper())
    assert (code, queued) == (200, [])
    assert "spooled" in reason and "frozen" in reason
    assert [p.name for p in tmp_path.glob("*.json")] == [f"{key}.json"]

    monkeypatch.setattr(rcv, "stood_down", lambda store: False)
    assert rcv.handle_payload(_store, _group(), rcv.Deduper()) == (200, "queued")
    assert len(queued) == 1
    assert list(tmp_path.glob("*.json")) == []


def test_unreadable_ledger_through_the_real_check_spools_by_group_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real stood_down on a store whose ledger read fails."""
    from precis import content as content_api

    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2/2")
    monkeypatch.setenv(alerts.OPS_SPOOL_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(rcv, "stood_down", alerts.stood_down)

    def down(store: Any) -> bool:
        raise RuntimeError("db down")

    monkeypatch.setattr(content_api, "is_copied", down)
    monkeypatch.setattr(
        rcv,
        "queue_ops_message",
        lambda *a, **k: pytest.fail("queued past an unreadable ledger"),
    )
    key = rcv.format_group(_group())[2]
    assert rcv.handle_payload(_store, _group(), rcv.Deduper())[0] == 200
    assert [p.name for p in tmp_path.glob("*.json")] == [f"{key}.json"]


class _BrokenStore:
    def tx(self):
        raise RuntimeError("db down")


def test_queue_ops_message_raise_on_error_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2")
    # An uncopied database: the old message write is the path under test.
    monkeypatch.setattr(alerts, "stood_down", lambda store: False)
    with pytest.raises(RuntimeError):
        alerts.queue_ops_message(
            cast(Any, _BrokenStore()), "t", "b", raise_on_error=True
        )
    # default stays best-effort for existing callers
    assert alerts.queue_ops_message(cast(Any, _BrokenStore()), "t", "b") is True


def _post(port: int, data: bytes, path: str = "/alerts") -> int:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_http_round_trip(sent: list) -> None:
    server = rcv.make_server(_store, "127.0.0.1", 0)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        assert _post(port, json.dumps(_group()).encode()) == 200
        assert len(sent) == 1
        assert _post(port, b"not json") == 400
        assert _post(port, b"") == 400
        assert _post(port, b"{}", path="/elsewhere") == 404
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as r:
            assert r.status == 200
    finally:
        server.shutdown()
        server.server_close()


def test_cli_refuses_routable_bind(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.run(argparse.Namespace(host="::1", port=1, database_url=None))
    assert exc.value.code == 2
    assert "loopback" in capsys.readouterr().err


def test_host_label_is_named_in_the_line_when_present() -> None:
    # gr738880: the instance is a bare address; the node job's `host` label is
    # what tells the reader which machine it is.
    g = _group(names=("HighDiskUsage",))
    g["alerts"][0]["labels"]["host"] = "dbhost"
    g["alerts"][0]["annotations"]["summary"] = (
        "Disk usage above 85% on 203.0.113.5:9100 /System/Volumes/Data (11% free)"
    )
    _, body, _ = rcv.format_group(g)
    assert "HighDiskUsage @​ dbhost: Disk usage above 85% on 203.0.113.5" in body


def test_short_host_name_inside_the_summary_is_still_printed() -> None:
    g = _group(names=("HighDiskUsage",))
    g["alerts"][0]["labels"]["host"] = "db"
    g["alerts"][0]["annotations"]["summary"] = "db volume nearly full on 203.0.113.5"
    _, body, _ = rcv.format_group(g)
    assert "HighDiskUsage @​ db: db volume nearly full" in body


def test_without_host_label_the_line_is_unchanged() -> None:
    g = _group(names=("NodeDown",))
    g["alerts"][0]["annotations"]["summary"] = "something is down"
    _, body, _ = rcv.format_group(g)
    assert "NodeDown @​ 203.0.113.5:9100: something is down" in body


def test_host_label_is_defanged_and_line_capped() -> None:
    g = _group(names=("A",))
    g["alerts"][0]["labels"]["host"] = "@everyone"
    g["alerts"][0]["annotations"]["summary"] = "x" * 5000
    _, body, _ = rcv.format_group(g)
    assert "@everyone" not in body and "@​everyone" in body
    assert all(len(line) <= rcv.MAX_LINE_CHARS for line in body.splitlines()[1:])


@pytest.mark.parametrize("startup_error", [ConnectionError("db down"), SystemExit(1)])
def test_cli_serves_during_database_startup_failure_and_recovers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, startup_error: BaseException
) -> None:
    from precis.store import pool

    monkeypatch.setenv(alerts.OPS_ALERT_TARGET_ENV, "discord/1/2")
    monkeypatch.setenv(alerts.OPS_SPOOL_DIR_ENV, str(tmp_path))
    checks: list[str] = []
    queued: list[str] = []
    closed: list[bool] = []

    def check_schema(dsn: str) -> None:
        checks.append(dsn)
        if len(checks) == 1:
            raise startup_error

    class FakeStore:
        def __init__(self, pool: object, *, dsn: str) -> None:
            pass

        def close(self) -> None:
            closed.append(True)

    def queue(
        store: Store, title: str, body: str, *, reason: str, raise_on_error: bool
    ) -> bool:
        queued.append(title)
        return True

    def serve(get_store: Callable[[], Store], host: str, port: int) -> None:
        server = rcv.make_server(get_store, host, port)
        bound_port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{bound_port}/healthz", timeout=5
            ) as response:
                assert response.status == 200
            assert checks == []
            assert _post(bound_port, json.dumps(_group()).encode()) == 200
            assert len(list(tmp_path.glob("*.json"))) == 1
            assert queued == []
            assert _post(bound_port, json.dumps(_group("resolved")).encode()) == 200
            assert len(checks) == 2
            assert len(queued) == 1
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    monkeypatch.setattr(migrate, "check_schema_at_startup", check_schema)
    monkeypatch.setattr(pool, "create_pool", lambda *a, **kw: object())
    monkeypatch.setattr("precis.store.Store", FakeStore)
    monkeypatch.setattr(rcv, "queue_ops_message", queue)
    monkeypatch.setattr(rcv, "serve", serve)
    cli.run(argparse.Namespace(host="127.0.0.1", port=0, database_url="dbname=test"))
    assert closed == [True]
