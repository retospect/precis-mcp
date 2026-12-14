"""``precis load``: the probes fail closed, the view joins and renders (me692970)."""

from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest

from precis.cli import load as load_cli
from precis.load import hosts, serving, view
from precis.load.agy import AgyProbe
from precis.load.claude import ClaudeProbe
from precis.load.codex import CodexProbe
from precis.load.devin import DevinProbe
from precis.load.kimi import KimiProbe
from precis.load.readings import ProbeUnavailable, WindowReading, reading
from precis.store import pool as store_pool
from precis.utils.llm import accounts
from precis.utils.llm.accounts import Pool

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


# ── Codex ───────────────────────────────────────────────────────────────


def _rollout(
    home: Path, *events: dict[str, Any], mtime: datetime = NOW, name: str = "abc"
) -> Path:
    path = home / "sessions" / "2026" / "12" / "09" / f"rollout-2026-12-09-{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    head = {"type": "session_meta", "payload": {"cwd": "/work"}}
    path.write_text(
        "\n".join(json.dumps(e) for e in (head, *events)) + "\n", encoding="utf-8"
    )
    stamp = mtime.timestamp()
    os.utime(path, (stamp, stamp))
    return path


def _token_count(
    primary: dict[str, Any] | None,
    secondary: Any = None,
    *,
    timestamp: str | None = "2026-12-09T11:55:00Z",
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {"last_token_usage": {"input_tokens": 10}},
            "rate_limits": {"primary": primary, "secondary": secondary},
        },
    }
    if timestamp is not None:
        event["timestamp"] = timestamp
    return event


def _week(used: float, reset: datetime) -> dict[str, Any]:
    return {
        "used_percent": used,
        "window_minutes": 10080,
        "resets_at": int(reset.timestamp()),
    }


def test_codex_reads_the_last_token_count_of_the_newest_rollout(tmp_path: Path) -> None:
    reset = NOW + timedelta(hours=96)
    _rollout(
        tmp_path,
        _token_count(_week(5.0, reset)),
        {"type": "event_msg", "payload": {"type": "task_complete"}},
        _token_count(_week(12.0, reset)),
        mtime=NOW - timedelta(minutes=12),
    )
    (r,) = CodexProbe(tmp_path).read(NOW)
    assert (r.vendor, r.window, r.percent_left) == ("codex", "week", 88.0)
    assert r.resets_at == reset.replace(microsecond=0)
    assert r.measured_at == datetime(2026, 12, 9, 11, 55, tzinfo=UTC)
    assert r.source == "codex rollout" and r.reason is None


def test_codex_secondary_window_is_a_second_reading(tmp_path: Path) -> None:
    reset = NOW + timedelta(hours=3)
    five = {
        "used_percent": 30.0,
        "window_minutes": 300,
        "resets_at": int(reset.timestamp()),
    }
    _rollout(tmp_path, _token_count(five, _week(10.0, NOW + timedelta(days=5))))
    got = CodexProbe(tmp_path).read(NOW)
    assert [(r.window, r.percent_left) for r in got] == [("5h", 70.0), ("week", 90.0)]


def test_codex_window_that_ended_is_unknown_not_stale_high(tmp_path: Path) -> None:
    _rollout(
        tmp_path,
        _token_count(_week(97.0, NOW - timedelta(hours=1))),
        mtime=NOW - timedelta(hours=5),
    )
    (r,) = CodexProbe(tmp_path).read(NOW)
    assert r.percent_left is None and "window ended" in (r.reason or "")


@pytest.mark.parametrize("case", ["no-dir", "empty-dir", "garbage", "no-rate-limits"])
def test_codex_fails_closed(tmp_path: Path, case: str) -> None:
    home = tmp_path / "home"
    if case == "empty-dir":
        (home / "sessions").mkdir(parents=True)
    elif case == "garbage":
        _rollout(home, {"type": "event_msg"})
        path = next(home.rglob("rollout-*.jsonl"))
        path.write_text("not json\n\x00\x01\n", encoding="utf-8")
    elif case == "no-rate-limits":
        _rollout(home, {"type": "event_msg", "payload": {"type": "token_count"}})
    (r,) = CodexProbe(home).read(NOW)
    assert r.percent_left is None and r.reason


# ── agy ─────────────────────────────────────────────────────────────────

AGY_JSON = json.dumps(
    {
        "command": {
            "data": {
                "groups": [
                    {
                        "name": "Gemini",
                        "buckets": [
                            {
                                "id": "weekly",
                                "remaining_fraction": 0.75,
                                "reset_time": "2026-12-12T00:00:00Z",
                            },
                            {"id": "5h", "remaining_fraction": 1.0, "reset_time": None},
                        ],
                    }
                ]
            }
        }
    }
)


def _run(stdout: str | bytes = "", code: int = 0) -> Any:
    def run(cmd: list[str], **kw: Any) -> Any:
        assert cmd == ["/bin/agy", "usage", "--json"] and kw["timeout"] == 20
        return SimpleNamespace(returncode=code, stdout=stdout)

    return run


def test_agy_buckets_with_a_null_reset_time() -> None:
    got = AgyProbe(_run(AGY_JSON), lambda _: "/bin/agy").read(NOW)
    assert [(r.window, r.percent_left) for r in got] == [
        ("Gemini/weekly", 75.0),
        ("Gemini/5h", 100.0),
    ]
    assert got[0].resets_at == datetime(2026, 12, 12, tzinfo=UTC)
    assert got[1].resets_at is None and got[1].reason is None
    assert got[0].source == "agy usage --json"


def test_agy_failed_closed_cases() -> None:
    def timeout(cmd: list[str], **kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd, 20)

    def oserror(cmd: list[str], **kw: Any) -> Any:
        raise PermissionError("denied")

    cases = {
        "absent": AgyProbe(_run(AGY_JSON), lambda _: None),
        "timeout": AgyProbe(timeout, lambda _: "/bin/agy"),
        "oserror": AgyProbe(oserror, lambda _: "/bin/agy"),
        "exit": AgyProbe(_run("", 2), lambda _: "/bin/agy"),
        "garbage": AgyProbe(_run("<<not json>>"), lambda _: "/bin/agy"),
        "shape": AgyProbe(_run('{"command": {}}'), lambda _: "/bin/agy"),
        "empty": AgyProbe(
            _run('{"command": {"data": {"groups": []}}}'), lambda _: "/bin/agy"
        ),
    }
    for name, probe in cases.items():
        (r,) = probe.read(NOW)
        assert r.percent_left is None and r.reason, name


def test_agy_bucket_without_a_fraction_is_unknown() -> None:
    body = '{"command":{"data":{"groups":[{"name":"G","buckets":[{"id":"weekly"}]}]}}}'
    (r,) = AgyProbe(_run(body), lambda _: "/bin/agy").read(NOW)
    assert r.percent_left is None and r.reason


# ── Claude ──────────────────────────────────────────────────────────────


class _Snapshot:
    def __init__(self, row: Any) -> None:
        self.row = row

    def read_claude_quota(self) -> Any:
        if isinstance(self.row, Exception):
            raise self.row
        return self.row


def test_claude_reads_the_stored_snapshot() -> None:
    ts = NOW - timedelta(minutes=3)
    data = {
        "windows": {
            "five_hour": {
                "used_percentage": 41,
                "resets_at": "2026-12-09T14:18:00+00:00",
            },
            "seven_day": {"used_percentage": 60.5},
        }
    }
    store = _Snapshot(SimpleNamespace(ts=ts, data=data))
    five, seven = ClaudeProbe(store).read(NOW)
    assert (five.window, five.percent_left) == ("5h", 59.0)
    assert five.resets_at == datetime(2026, 12, 9, 14, 18, tzinfo=UTC)
    assert five.measured_at == ts and five.source == "claude_quota_snapshot"
    assert (seven.window, seven.percent_left, seven.resets_at) == ("7d", 39.5, None)


@pytest.mark.parametrize(
    "store",
    [
        None,
        _Snapshot(None),
        _Snapshot(psycopg.OperationalError("db down")),
        _Snapshot(ValueError("PRECIS_MCP_DB_ROLE 'bad role' is not a valid role name")),
        _Snapshot(TypeError("'int' object is not iterable")),
        _Snapshot(SimpleNamespace(ts=NOW, data="not-a-dict")),
        _Snapshot(SimpleNamespace(ts=NOW, data={"windows": "garbage"})),
    ],
)
def test_claude_fails_closed(store: Any) -> None:
    got = ClaudeProbe(store).read(NOW)
    assert [r.window for r in got] == ["5h", "7d"]
    assert all(r.percent_left is None and r.reason for r in got)


def test_kimi_and_devin_are_always_unknown_with_their_reason() -> None:
    kimi = KimiProbe().read(NOW)
    assert [r.window for r in kimi] == ["5h", "month"]
    assert all(r.percent_left is None and "me848843" in (r.reason or "") for r in kimi)
    (devin,) = DevinProbe().read(NOW)
    assert devin.percent_left is None and "me573300" in (devin.reason or "")


# ── join and render ─────────────────────────────────────────────────────


def _pool(key: str, **kw: Any) -> Pool:
    base: dict[str, Any] = dict(
        provider=key,
        capacity=1,
        refill_per_sec=1.0,
        tokens=1.0,
        daily_cap=None,
        cls="llm-api",
        unit="percent",
        limit_reported=None,
        used_reported=None,
        remaining_reported=None,
        reported_at=None,
        source=None,
        confidence=None,
        reset_rule=None,
        resets_at=None,
        expires_at=None,
        parked_until=None,
        stale=True,
    )
    base.update(kw)
    return Pool(**base)


class _Fixed:
    def __init__(self, vendor: str, *readings: WindowReading) -> None:
        self.vendor, self._readings = vendor, readings

    def read(self, now: datetime) -> list[WindowReading]:
        return list(self._readings)


def _empty_store() -> Any:
    class _EmptyConn:
        def __enter__(self) -> _EmptyConn:
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def execute(self, sql: str, params: Any = None) -> Any:
            return SimpleNamespace(fetchall=list, fetchone=lambda: None)

    return SimpleNamespace(
        pool=SimpleNamespace(connection=lambda: _EmptyConn()),
        recent_heartbeats=list,
        read_claude_quota=lambda: None,
        close=lambda: None,
    )


def _failing_store(exc: Exception) -> Any:
    class _FailConn:
        def __enter__(self) -> Any:
            raise exc

        def __exit__(self, *a: object) -> None:
            return None

    def _boom() -> Any:
        raise exc

    return SimpleNamespace(
        pool=SimpleNamespace(connection=lambda: _FailConn()),
        recent_heartbeats=_boom,
        read_claude_quota=_boom,
        close=lambda: None,
    )


def test_render_one_line_per_window_with_expected_and_an_unknown_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claude = WindowReading(
        "claude",
        "5h",
        59.0,
        NOW + timedelta(hours=2, minutes=18),
        "claude_quota_snapshot",
        NOW - timedelta(minutes=3),
    )
    agy = WindowReading("agy", "Gemini/weekly", 75.0, None, "agy usage --json", NOW)
    kimi = KimiProbe()
    monkeypatch.setattr(
        view,
        "_pools",
        lambda store: view.PoolBook({"llm:claude-sub:5h": _pool("llm:claude-sub:5h")}),
    )
    data = view.collect(
        _empty_store(),
        now=NOW,
        probes=[_Fixed("claude", claude), _Fixed("agy", agy), kimi],
    )
    lines = view.render(data).splitlines()
    got = next(x for x in lines if x.startswith("claude"))
    assert "used  41%" in got and "expected 100%" in got
    assert "reset   2.3h" in got and "behind" in got
    assert got.endswith("claude_quota_snapshot, 3m ago")
    # No pool row: the expected column prints "-"; the figure still shows.
    agy_line = next(x for x in lines if x.startswith("agy"))
    assert "used  25%" in agy_line and "expected    -" in agy_line
    unknown = next(x for x in lines if x.startswith("kimi") and "month" in x)
    assert unknown.endswith(
        "unknown (plan figure only in the Kimi TUI /usage (me848843))"
    )


def test_collect_without_a_database_still_prints_probe_lines() -> None:
    data = view.collect(None, now=NOW, probes=[KimiProbe(), ClaudeProbe(None)])
    text = view.render(data)
    assert "unknown (no database)" in text
    assert "no database: % expected unavailable" in text
    assert data.serving.note == "no database" and data.hosts.note == "no database"
    assert json.loads(view.to_json(data))["generated_at"] == NOW.isoformat()


def test_a_probe_that_raises_is_one_unknown_line() -> None:
    class Boom:
        vendor = "boom"

        def read(self, now: datetime) -> list[WindowReading]:
            raise ProbeUnavailable("source offline")

    (ln,) = view.collect(None, now=NOW, probes=[Boom()]).quota
    assert ln.reading.percent_left is None
    assert "ProbeUnavailable" in (ln.reading.reason or "")
    assert "source offline" in (ln.reading.reason or "")


def test_serving_and_hosts_lines_carry_age_and_stale() -> None:
    class Conn:
        def __enter__(self) -> Conn:
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def execute(self, sql: str) -> Any:
            rows: list[tuple[Any, ...]] = [
                ("gpu1", NOW - timedelta(seconds=20), 3.0, 0.0, 0.41)
            ]
            rows.append(("gpu2", NOW - timedelta(hours=2), 1.0, 2.0, None))
            return SimpleNamespace(fetchall=lambda: rows)

    beat = SimpleNamespace(
        host="mac1",
        ts=NOW - timedelta(seconds=30),
        load1=2.5,
        load5=1.0,
        load15=0.5,
        meta={"mem_used_pct": 61.0, "slices_running": 4},
    )
    retired = SimpleNamespace(
        host="old", ts=NOW, load1=0, load5=0, load15=0, meta={"retired": "2026-12-01"}
    )
    store = SimpleNamespace(
        pool=SimpleNamespace(connection=lambda: Conn()),
        recent_heartbeats=lambda: [beat, retired],
    )
    s = serving.read(store, NOW)
    assert [(r.host, r.stale) for r in s.rows] == [("gpu1", False), ("gpu2", True)]
    h = hosts.read(store, NOW)
    assert [(r.host, r.slices_running, r.mem_used_pct) for r in h.rows] == [
        ("mac1", 4.0, 61.0)
    ]
    text = view.render(view.LoadView(NOW, (), s, h, None))
    assert "gpu1" in text and "kv  41%" in text and "STALE" in text
    assert "mac1" in text and "old" not in text.split("HOSTS")[1]


def test_serving_without_rows_or_database_says_so_never_blank() -> None:
    class Empty:
        def __enter__(self) -> Empty:
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def execute(self, sql: str) -> Any:
            return SimpleNamespace(fetchall=list)

    store = SimpleNamespace(pool=SimpleNamespace(connection=lambda: Empty()))
    assert serving.read(store, NOW).note == "no host reports serving metrics"
    broken = _failing_store(psycopg.OperationalError("down"))
    assert serving.read(broken, NOW).note == "read failed (OperationalError)"


# ── review 1 reproductions ──────────────────────────────────────────────


def test_a_later_touch_does_not_revive_an_expired_codex_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review 1.1: 97% used, reset an hour ago, file touched after the reset."""
    _rollout(tmp_path, _token_count(_week(97.0, NOW - timedelta(hours=1))), mtime=NOW)
    (r,) = CodexProbe(tmp_path).read(NOW)
    assert r.percent_left is None and "window ended" in (r.reason or "")
    calls: list[Any] = []
    monkeypatch.setattr(
        view,
        "_pools",
        lambda s: view.PoolBook({"llm:codex:weekly": _pool("llm:codex:weekly")}),
    )

    def spy(*a: Any, **k: Any) -> bool:
        calls.append(a)
        return True

    monkeypatch.setattr(view, "record_pool_report", spy)
    data = view.collect(_empty_store(), now=NOW, probes=[CodexProbe(tmp_path)])
    assert view.record(_empty_store(), data).recorded == ()
    assert calls == []


def test_the_view_paces_a_reading_as_the_ledger_would(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review 1.2: a three-hour-old provider reading at 96% used with two days
    to reset is ``exhausted`` in the ledger, so it must not read ``ahead``."""

    def ledger(measured: datetime, stale_after_s: int) -> str:
        row = (
            "llm:claude-sub:7d", 1, 1.0, 1.0, None, "llm-api", "percent",
            100, 96, 4, measured, "provider", None, None,
            NOW + timedelta(days=2), None, None,
        )  # fmt: skip
        pool = accounts._pool_from_row(row, now=NOW, stale_after_s=stale_after_s)
        return accounts.pacing(pool, NOW).state

    for age, stale_after_s, expected in (
        (timedelta(minutes=10), 7200, "ahead"),
        (timedelta(hours=3), 7200, "exhausted"),
        (timedelta(hours=3), 4 * 3600, "ahead"),
    ):
        measured = NOW - age
        assert ledger(measured, stale_after_s) == expected
        reading = WindowReading(
            "claude",
            "7d",
            4.0,
            NOW + timedelta(days=2),
            "claude_quota_snapshot",
            measured,
        )
        monkeypatch.setattr(
            view,
            "_pools",
            lambda s, n=stale_after_s: view.PoolBook(
                {"llm:claude-sub:7d": _pool("llm:claude-sub:7d")}, stale_after_s=n
            ),
        )
        (line,) = view.collect(
            _empty_store(), now=NOW, probes=[_Fixed("claude", reading)]
        ).quota
        assert line.pace == expected, (age, stale_after_s)


@pytest.mark.parametrize("bad", [True, "bad", float("nan"), 101, -1, None])
def test_a_malformed_percentage_is_one_unknown_window_beside_its_sibling(
    bad: Any,
) -> None:
    """Review 1.3: ``true`` became a recordable 1% used and ``"bad"`` raised."""
    ts = NOW - timedelta(minutes=1)
    windows = {
        "five_hour": {"used_percentage": bad, "resets_at": "2026-12-09T14:00:00Z"},
        "seven_day": {"used_percentage": 60.5, "resets_at": "2026-12-12T00:00:00Z"},
    }
    store = _Snapshot(SimpleNamespace(ts=ts, data={"windows": windows}))
    five, seven = ClaudeProbe(store).read(NOW)
    assert five.percent_left is None and five.reason
    assert seven.percent_left == 39.5
    data = view.collect(None, now=NOW, probes=[ClaudeProbe(store)])
    assert [ln.reading.percent_left for ln in data.quota] == [None, 39.5]


def test_codex_reads_only_the_newest_rollout(tmp_path: Path) -> None:
    """Review 1.6: an older session's numbered limits are not used when the
    newest rollout's last ``token_count`` carries none."""
    reset = NOW + timedelta(hours=96)
    _rollout(
        tmp_path,
        _token_count(_week(12.0, reset)),
        mtime=NOW - timedelta(hours=2),
        name="older",
    )
    _rollout(
        tmp_path,
        {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": None}},
        mtime=NOW,
        name="newer",
    )
    (r,) = CodexProbe(tmp_path).read(NOW)
    assert r.percent_left is None and r.reason


def _noted_view(percent: float = 60.0) -> Any:
    reading = WindowReading(
        "codex", "week", percent, NOW + timedelta(days=2), "codex rollout", NOW
    )
    return reading


def test_a_failed_pool_write_is_kept_per_pool_and_exits_nonzero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review 1.5: a denied update printed ``failed`` and exited 0."""
    monkeypatch.setattr(
        view,
        "_pools",
        lambda s: view.PoolBook(
            {
                "llm:codex:weekly": _pool("llm:codex:weekly"),
                "llm:claude-sub:5h": _pool("llm:claude-sub:5h"),
            }
        ),
    )

    def deny(store: Any, key: str, **kw: Any) -> bool:
        if key == "llm:codex:weekly":
            raise PermissionError("denied")
        return True

    monkeypatch.setattr(view, "record_pool_report", deny)
    claude = WindowReading(
        "claude", "5h", 50.0, NOW + timedelta(hours=1), "claude_quota_snapshot", NOW
    )
    monkeypatch.setattr(
        view,
        "default_probes",
        lambda s: [_Fixed("codex", _noted_view()), _Fixed("claude", claude)],
    )
    store = _empty_store()
    monkeypatch.setattr(load_cli, "_open_store", lambda url: store)
    args = argparse.Namespace(json=True, record=True, database_url=None)
    with pytest.raises(SystemExit) as exc:
        load_cli.run(args)
    assert exc.value.code == 1
    out = json.loads(capsys.readouterr().out)
    got = {r["key"]: (r["outcome"], r["failed"]) for r in out["recorded"]}
    assert got == {
        "llm:codex:weekly": ("failed (PermissionError)", True),
        "llm:claude-sub:5h": ("recorded", False),
    }


def test_a_failed_pool_lookup_is_not_reported_as_a_missing_row() -> None:
    """Review 1.5: an unreadable ledger is a failure, not ``no pool row``."""
    data = view.collect(None, now=NOW, probes=[_Fixed("codex", _noted_view())])
    done = view.record(_failing_store(psycopg.OperationalError("down")), data).recorded
    assert [(r.key, r.failed) for r in done] == [("llm:codex:weekly", True)]
    assert "pool lookup (OperationalError)" in done[0].outcome
    assert "no pool row" not in done[0].outcome


# ── review 2 reproductions: one parse boundary ──────────────────────────


def _spy_record(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def spy(store: Any, key: str, **kw: Any) -> bool:
        calls.append(key)
        return True

    monkeypatch.setattr(view, "record_pool_report", spy)
    return calls


def _all_pools(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = set(view.POOL_KEYS.values())
    monkeypatch.setattr(
        view, "_pools", lambda s: view.PoolBook({k: _pool(k) for k in keys})
    )


def test_a_thirty_day_codex_window_never_reaches_the_weekly_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review 2.1: 43200 minutes at 96% used was named ``week`` and recorded."""
    month = {
        "used_percent": 96.0,
        "window_minutes": 43_200,
        "resets_at": int((NOW + timedelta(days=9)).timestamp()),
    }
    _rollout(tmp_path, _token_count(month))
    (r,) = CodexProbe(tmp_path).read(NOW)
    assert r.window == "43200m" and r.percent_left == 4.0
    _all_pools(monkeypatch)
    calls = _spy_record(monkeypatch)
    data = view.collect(_empty_store(), now=NOW, probes=[CodexProbe(tmp_path)])
    assert view.record(_empty_store(), data).recorded == ()
    assert calls == []


@pytest.mark.parametrize(
    ("minutes", "name"),
    [
        (300, "5h"),
        (10_080, "week"),
        (10_079, "10079m"),
        (360, "360m"),
        (0, "?"),
        (-5, "?"),
    ],
)
def test_codex_names_only_the_two_exact_window_lengths(
    tmp_path: Path, minutes: int, name: str
) -> None:
    w = {
        "used_percent": 10.0,
        "window_minutes": minutes,
        "resets_at": int((NOW + timedelta(hours=2)).timestamp()),
    }
    _rollout(tmp_path, _token_count(w))
    (r,) = CodexProbe(tmp_path).read(NOW)
    assert r.window == name


def test_an_invalid_reset_time_refuses_the_window_and_keeps_the_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review 2.2: ``resets_at="garbage"`` at 96% used became recordable."""
    bad = {"used_percent": 96.0, "window_minutes": 10_080, "resets_at": "garbage"}
    good = {
        "used_percent": 30.0,
        "window_minutes": 300,
        "resets_at": int((NOW + timedelta(hours=2)).timestamp()),
    }
    _rollout(tmp_path, _token_count(bad, good))
    week, five = CodexProbe(tmp_path).read(NOW)
    assert week.percent_left is None and "not valid" in (week.reason or "")
    assert five.percent_left == 70.0
    # The same refusal on a window that has a pool: Claude's 5h, with a sibling.
    snap = {
        "five_hour": {"used_percentage": 96.0, "resets_at": "garbage"},
        "seven_day": {"used_percentage": 20.0, "resets_at": "2026-12-12T00:00:00Z"},
    }
    store = _Snapshot(SimpleNamespace(ts=NOW, data={"windows": snap}))
    _all_pools(monkeypatch)
    calls = _spy_record(monkeypatch)
    data = view.collect(_empty_store(), now=NOW, probes=[ClaudeProbe(store)])
    view.record(_empty_store(), data)
    assert calls == ["llm:claude-sub:7d"]


def test_an_absent_reset_time_is_still_allowed() -> None:
    r = reading("agy", "g/w", left_percent=50.0, source="s", measured_at=NOW, now=NOW)
    assert r.resets_at is None and r.percent_left == 50.0 and r.reason is None


@pytest.mark.parametrize("frac", [True, 1.5, -0.1, float("nan"), "0.5", None])
def test_agy_fractions_are_range_checked_before_they_become_percent(frac: Any) -> None:
    body = json.dumps(
        {
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "G",
                            "buckets": [{"id": "w", "remaining_fraction": frac}],
                        }
                    ]
                }
            }
        }
    )
    (r,) = AgyProbe(_run(body), lambda _: "/bin/agy").read(NOW)
    assert r.percent_left is None and r.reason


@pytest.mark.parametrize(
    "bad",
    [True, "5", float("nan"), float("inf"), 101.0, -1.0],
)
def test_a_reading_refuses_a_bad_percentage_at_construction(bad: Any) -> None:
    with pytest.raises(ValueError, match="0..100"):
        WindowReading("v", "w", bad, None, "s", NOW)
    with pytest.raises(ValueError, match="timezone"):
        WindowReading("v", "w", 5.0, datetime(2026, 1, 1), "s", NOW)


def test_non_finite_gauges_become_null_in_strict_json() -> None:
    """Review 2.3: ``NaN`` in ``serving_kv_usage`` made ``--json`` unreadable."""

    class Conn:
        def __enter__(self) -> Conn:
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def execute(self, sql: str) -> Any:
            row = ("gpu1", NOW - timedelta(seconds=5), 3.0, 1.0, float("nan"))
            return SimpleNamespace(fetchall=lambda: [row])

    beat = SimpleNamespace(
        host="mac1",
        ts=NOW,
        load1=float("nan"),
        load5=float("inf"),
        load15=0.5,
        meta={"mem_used_pct": float("nan"), "slices_running": 4},
    )
    store = SimpleNamespace(
        pool=SimpleNamespace(connection=lambda: Conn()),
        recent_heartbeats=lambda: [beat],
    )
    data = view.LoadView(NOW, (), serving.read(store, NOW), hosts.read(store, NOW))

    def refuse(token: str) -> Any:
        raise AssertionError(f"non-finite {token} in JSON")

    out = json.loads(view.to_json(data), parse_constant=refuse)
    gpu = out["serving"]["rows"][0]
    assert gpu["kv_usage"] is None and gpu["running"] == 3.0 and gpu["queued"] == 1.0
    mac = out["hosts"]["rows"][0]
    assert mac["load1"] is None and mac["load5"] is None
    assert mac["mem_used_pct"] is None and mac["slices_running"] == 4.0


def test_codex_finds_the_token_count_before_a_huge_later_response(
    tmp_path: Path,
) -> None:
    """Review 2.4: a response over the old 2 MB tail hid the event."""
    reset = NOW + timedelta(hours=5)
    path = _rollout(tmp_path, _token_count(_week(12.0, reset)))
    huge = {"type": "response_item", "payload": {"text": "x" * 3_500_000}}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(huge) + "\n")
    (r,) = CodexProbe(tmp_path).read(NOW)
    assert r.percent_left == 88.0
    # An explicit last token_count without limits still wins over earlier ones.
    nolimits = {"type": "event_msg", "payload": {"type": "token_count"}}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(nolimits) + "\n")
    (r,) = CodexProbe(tmp_path).read(NOW)
    assert r.percent_left is None and "no rate_limits" in (r.reason or "")


def test_agy_invalid_utf8_is_an_unknown_reading_from_the_probe() -> None:
    """Review 2.5: ``UnicodeDecodeError`` escaped ``AgyProbe.read``."""
    (r,) = AgyProbe(_run(b"\xff\xfe{"), lambda _: "/bin/agy").read(NOW)
    assert r.percent_left is None and r.source == "agy usage --json" and r.reason


# ── codex review round 2 reproductions ──────────────────────────────────


def test_invalid_enforced_db_role_still_prints_independent_readings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Finding 1: invalid enforced role raises ValueError at pool checkout;
    serving, hosts, claude and pools fail closed while file-backed readings
    still print and no SQL executes."""
    monkeypatch.setenv("PRECIS_MCP_DB_ROLE_ENFORCE", "1")
    monkeypatch.setenv("PRECIS_MCP_DB_ROLE", "bad role!")
    executed = 0

    class _RoleConn:
        autocommit = False

        def execute(self, sql: Any, params: Any = None) -> Any:
            nonlocal executed
            executed += 1
            return SimpleNamespace(fetchall=list, fetchone=lambda: None)

    class _EnforcedCheckout:
        def __enter__(self) -> _RoleConn:
            conn: Any = _RoleConn()
            store_pool._apply_db_role(conn)
            return conn

        def __exit__(self, *a: object) -> None:
            return None

    class _RoleStore:
        def __init__(self) -> None:
            self.pool = SimpleNamespace(connection=lambda: _EnforcedCheckout())

        def read_claude_quota(self) -> Any:
            with self.pool.connection() as conn:
                return conn.execute("SELECT 1").fetchone()

        def recent_heartbeats(self) -> list[Any]:
            with self.pool.connection() as conn:
                return conn.execute("SELECT 1").fetchall()

        def close(self) -> None:
            return None

    reset = NOW + timedelta(hours=96)
    _rollout(
        tmp_path,
        _token_count(_week(12.0, reset), timestamp="2026-12-09T11:55:00Z"),
    )
    monkeypatch.setattr(load_cli, "_open_store", lambda url: _RoleStore())
    monkeypatch.setattr(
        view,
        "default_probes",
        lambda s: [ClaudeProbe(s), CodexProbe(tmp_path), KimiProbe()],
    )
    # Render at the same instant used to construct the quota window.
    monkeypatch.setattr(view, "collect", partial(view.collect, now=NOW))
    load_cli.run(argparse.Namespace(json=False, record=False, database_url=None))
    out = capsys.readouterr().out
    assert executed == 0
    assert "codex   week" in out and "used  12%" in out
    assert "pool rows unreadable (ValueError)" in out
    assert "LOCAL INFERENCE\nunknown (read failed (ValueError))" in out
    assert "HOSTS\nunknown (read failed (ValueError))" in out


def test_programming_errors_surface_from_probes_and_ledger_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 2: narrowed except tuples never hide AttributeError, TypeError
    or unrelated RuntimeError from internal bugs."""

    class _MisspelledProbe:
        vendor = "broken"

        def read(self, now: datetime) -> list[WindowReading]:
            broken: Any = self
            return broken.no_such_method()

    class _WrongSigProbe:
        vendor = "broken"

        def read(self, now: datetime) -> list[WindowReading]:
            fn: Any = lambda x: []
            return fn()

    with pytest.raises(AttributeError):
        view.collect(None, now=NOW, probes=[_MisspelledProbe()])
    with pytest.raises(TypeError):
        view.collect(None, now=NOW, probes=[_WrongSigProbe()])
    with pytest.raises(AttributeError):
        ClaudeProbe(SimpleNamespace()).read(NOW)
    with pytest.raises(RuntimeError):
        ClaudeProbe(_Snapshot(RuntimeError("internal bug"))).read(NOW)
    with pytest.raises(AttributeError):
        serving.read(SimpleNamespace(), NOW)

    class _NoExecuteConn:
        def __enter__(self) -> _NoExecuteConn:
            return self

        def __exit__(self, *a: object) -> None:
            return None

    with pytest.raises(AttributeError):
        serving.read(
            SimpleNamespace(pool=SimpleNamespace(connection=lambda: _NoExecuteConn())),
            NOW,
        )
    with pytest.raises(AttributeError):
        hosts.read(SimpleNamespace(), NOW)
    with pytest.raises(RuntimeError):
        hosts.read(
            SimpleNamespace(
                recent_heartbeats=lambda: (_ for _ in ()).throw(RuntimeError("bug"))
            ),
            NOW,
        )
    with pytest.raises(AttributeError):
        view._pools(SimpleNamespace())

    # Wrong record_pool_report signature surfaces as TypeError.
    _all_pools(monkeypatch)
    monkeypatch.setattr(view, "record_pool_report", lambda only_one: True)
    data = view.collect(None, now=NOW, probes=[_Fixed("codex", _noted_view())])
    with pytest.raises(TypeError):
        view.record(_empty_store(), data)

    # _open_store does not swallow RuntimeError from Store.connect.
    from precis import store as store_mod

    monkeypatch.setattr(
        store_mod.Store,
        "connect",
        classmethod(lambda cls, dsn: (_ for _ in ()).throw(RuntimeError("bug"))),
    )
    with pytest.raises(RuntimeError, match="bug"):
        load_cli._open_store("postgresql://example")

    # _open_store returns None on driver/config failures.
    monkeypatch.setattr(
        store_mod.Store,
        "connect",
        classmethod(
            lambda cls, dsn: (_ for _ in ()).throw(psycopg.OperationalError("down"))
        ),
    )
    assert load_cli._open_store("postgresql://example") is None
    from precis import config as config_mod

    monkeypatch.setattr(
        config_mod,
        "load_config",
        lambda: (_ for _ in ()).throw(ValueError("bad config")),
    )
    assert load_cli._open_store(None) is None


def test_hosts_handles_malformed_heartbeat_metadata() -> None:
    """Finding 2 / hosts.read: malformed metadata is handled at its boundary."""
    bad_beat = SimpleNamespace(
        host="mac1", ts=NOW, load1=1.5, load5=0.5, load15=0.2, meta=["not-a-dict"]
    )
    store = SimpleNamespace(recent_heartbeats=lambda: [bad_beat])
    block = hosts.read(store, NOW)
    assert len(block.rows) == 1
    assert block.rows[0].host == "mac1" and block.rows[0].load1 == 1.5
    assert block.rows[0].mem_used_pct is None and block.rows[0].slices_running is None

    bad_db = SimpleNamespace(
        recent_heartbeats=lambda: (_ for _ in ()).throw(
            TypeError("'int' object is not iterable")
        )
    )
    assert hosts.read(bad_db, NOW).note == "malformed heartbeat metadata (TypeError)"


def test_codex_uses_event_timestamp_not_mtime_and_preserves_newer_ledger_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 3: a 09:00 token_count in a file touched at 12:00 is dated 09:00
    and cannot overwrite an 11:00 ledger observation through record()."""
    reset = NOW + timedelta(days=3)
    nine_am = NOW - timedelta(hours=3)
    eleven_am = NOW - timedelta(hours=1)
    _rollout(
        tmp_path,
        _token_count(_week(80.0, reset), timestamp=nine_am.isoformat()),
        mtime=NOW,
    )
    (r,) = CodexProbe(tmp_path).read(NOW)
    assert r.measured_at == nine_am and r.percent_left == 20.0

    ledger_state: dict[str, Any] = {"reported_at": eleven_am, "used": 45.0}

    def fake_record(store: Any, key: str, **kw: Any) -> bool:
        if kw["reported_at"] < ledger_state["reported_at"]:
            return False
        ledger_state["reported_at"] = kw["reported_at"]
        ledger_state["used"] = kw["used"]
        return True

    _all_pools(monkeypatch)
    monkeypatch.setattr(view, "record_pool_report", fake_record)
    data = view.collect(_empty_store(), now=NOW, probes=[CodexProbe(tmp_path)])
    done = view.record(_empty_store(), data).recorded
    assert [(x.key, x.outcome, x.failed) for x in done] == [
        ("llm:codex:weekly", "ignored: older report", False)
    ]
    assert ledger_state == {"reported_at": eleven_am, "used": 45.0}


def test_codex_undated_event_does_not_supersede_dated_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 3: an undated token_count event carries measured_at=None and is
    skipped by record() rather than superseding a dated ledger report."""
    reset = NOW + timedelta(days=3)
    _rollout(tmp_path, _token_count(_week(80.0, reset), timestamp=None), mtime=NOW)
    (r,) = CodexProbe(tmp_path).read(NOW)
    assert r.percent_left == 20.0 and r.measured_at is None

    _all_pools(monkeypatch)
    calls = _spy_record(monkeypatch)
    data = view.collect(_empty_store(), now=NOW, probes=[CodexProbe(tmp_path)])
    done = view.record(_empty_store(), data).recorded
    assert [(x.key, x.outcome, x.failed) for x in done] == [
        ("llm:codex:weekly", "skipped: undated reading", False)
    ]
    assert calls == []


def test_overflowing_json_integer_is_rejected_without_discarding_siblings(
    tmp_path: Path,
) -> None:
    """Finding 4: 10**400 is valid JSON but overflows float(); reject it cleanly
    in reading(), WindowReading, serving.num(), codex and hosts."""
    huge = 10**400
    assert (
        reading(
            "codex", "week", used_percent=huge, source="s", measured_at=NOW, now=NOW
        ).percent_left
        is None
    )
    assert (
        reading(
            "agy", "g/w", left_fraction=huge, source="s", measured_at=NOW, now=NOW
        ).percent_left
        is None
    )
    assert (
        reading(
            "codex",
            "week",
            used_percent=10.0,
            resets_at=huge,
            source="s",
            measured_at=NOW,
            now=NOW,
        ).percent_left
        is None
    )
    bad_huge: Any = huge
    with pytest.raises(ValueError, match="0..100"):
        WindowReading("v", "w", bad_huge, None, "s", NOW)
    assert serving.num(huge) is None

    # Codex keeps the valid sibling when one window carries 10**400.
    reset = int((NOW + timedelta(hours=4)).timestamp())
    bad_win = {"used_percent": huge, "window_minutes": huge, "resets_at": reset}
    good_win = {"used_percent": 25.0, "window_minutes": 10_080, "resets_at": reset}
    _rollout(tmp_path, _token_count(bad_win, good_win))
    first, second = CodexProbe(tmp_path).read(NOW)
    assert first.window == "?" and first.percent_left is None
    assert second.window == "week" and second.percent_left == 75.0

    # Host and serving rows survive an overflowing figure in one field.
    beat = SimpleNamespace(
        host="mac1",
        ts=NOW,
        load1=huge,
        load5=1.0,
        load15=0.5,
        meta={"mem_used_pct": huge, "slices_running": 4},
    )
    h = hosts.read(SimpleNamespace(recent_heartbeats=lambda: [beat]), NOW)
    assert len(h.rows) == 1
    assert h.rows[0].load1 is None and h.rows[0].mem_used_pct is None
    assert h.rows[0].load5 == 1.0 and h.rows[0].slices_running == 4.0

    class _HugeServingConn:
        def __enter__(self) -> _HugeServingConn:
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def execute(self, sql: str) -> Any:
            return SimpleNamespace(fetchall=lambda: [("gpu1", NOW, huge, 2.0, 0.5)])

    s = serving.read(
        SimpleNamespace(pool=SimpleNamespace(connection=lambda: _HugeServingConn())),
        NOW,
    )
    assert len(s.rows) == 1
    assert (
        s.rows[0].running is None
        and s.rows[0].queued == 2.0
        and s.rows[0].kv_usage == 0.5
    )


def test_codex_ignores_non_object_json_line_mentioning_token_count(
    tmp_path: Path,
) -> None:
    """Finding 5: a trailing JSON array/string mentioning 'token_count' must not
    raise AttributeError or hide the preceding valid token_count event."""
    reset = NOW + timedelta(hours=5)
    path = _rollout(tmp_path, _token_count(_week(18.0, reset)))
    with path.open("a", encoding="utf-8") as f:
        f.write('["token_count"]\n"token_count"\n')
    (r,) = CodexProbe(tmp_path).read(NOW)
    assert (r.window, r.percent_left) == ("week", 82.0)


# ── the binding rule ────────────────────────────────────────────────────

_LOAD = Path(__file__).resolve().parents[1] / "src" / "precis"
_BANNED = ("auth", "credential", "oauth", "keyring")
_HTTP = {"requests", "httpx", "urllib", "urllib3", "aiohttp", "socket", "http"}


def _sources() -> list[Path]:
    files = sorted((_LOAD / "load").glob("*.py")) + [_LOAD / "cli" / "load.py"]
    assert len(files) > 8
    return files


def _code_strings(tree: ast.AST) -> list[str]:
    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docs.add(id(first.value))
    return [
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant)
        and isinstance(n.value, str)
        and id(n) not in docs
    ]


def test_no_probe_module_names_a_credential_path() -> None:
    for path in _sources():
        for text in _code_strings(ast.parse(path.read_text(encoding="utf-8"))):
            low = text.lower()
            assert not any(b in low for b in _BANNED), f"{path.name}: {text!r}"


def test_no_probe_module_imports_a_network_client() -> None:
    for path in _sources():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            assert not any(n.split(".")[0] in _HTTP for n in names), path.name
