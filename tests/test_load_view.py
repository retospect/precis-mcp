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
from precis.load import agy, codex, hosts, serving, view
from precis.load.agy import AgyProbe
from precis.load.availability import evaluate_availability
from precis.load.claude import ClaudeProbe
from precis.load.codex import CodexProbe
from precis.load.devin import DevinProbe
from precis.load.kimi import KimiProbe
from precis.load.overlay import DisplayOverlay, OfferingOverlay, empty_overlay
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
    got = CodexProbe(home).read(NOW)
    assert [r.window for r in got] == ["5h", "week"]
    assert all(r.percent_left is None and r.reason in codex.REASONS for r in got)


# ── agy ─────────────────────────────────────────────────────────────────


def _bucket(bid: str, frac: Any = 0.5, **kw: Any) -> dict[str, Any]:
    window = "5h" if bid.endswith("5h") else "weekly"
    return {"id": bid, "window": window, "remaining_fraction": frac, **kw}


def _agy_body(*groups: list[dict[str, Any]]) -> str:
    doc = {
        "command": {
            "data": {
                "groups": [
                    {"name": f"group {i}", "buckets": buckets}
                    for i, buckets in enumerate(groups)
                ]
            }
        }
    }
    return json.dumps(doc)


AGY_JSON = _agy_body(
    [
        _bucket("gemini-weekly", 0.75, reset_time="2026-12-12T00:00:00Z"),
        _bucket("gemini-5h", 1.0, reset_time=None),
    ],
    [_bucket("3p-weekly", 0.5), _bucket("3p-5h", 0.25)],
)


@pytest.fixture
def agy_exe(tmp_path: Path) -> str:
    """A real regular executable named ``agy`` (the probe checks the file)."""
    exe = tmp_path / "bin" / "agy"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    return str(exe)


def _run(stdout: str | bytes = "", code: int = 0, seen: list[Any] | None = None) -> Any:
    def run(cmd: list[str], **kw: Any) -> tuple[int, bytes]:
        assert cmd[1:] == ["usage", "--json"] and kw["timeout"] == 20
        assert kw["max_bytes"] == agy.MAX_STDOUT_BYTES
        if seen is not None:
            seen.append(kw["env"])
        return code, stdout.encode() if isinstance(stdout, str) else stdout

    return run


def _agy(run: Any, exe: str | None) -> AgyProbe:
    return AgyProbe(run, lambda _: exe)


def test_agy_keys_readings_by_stable_bucket_id(agy_exe: str) -> None:
    got = _agy(_run(AGY_JSON), agy_exe).read(NOW)
    assert [(r.window, r.percent_left) for r in got] == [
        ("gemini-weekly", 75.0),
        ("gemini-5h", 100.0),
        ("3p-weekly", 50.0),
        ("3p-5h", 25.0),
    ]
    assert got[0].resets_at == datetime(2026, 12, 12, tzinfo=UTC)
    assert got[1].resets_at is None and got[1].reason is None
    assert all(r.source == "agy usage --json" and r.measured_at == NOW for r in got)
    keys = {view.POOL_KEYS[("agy", r.window)] for r in got}
    assert keys == {
        "llm:agy:geminiweekly",
        "llm:agy:gemini5h",
        "llm:agy:3pweekly",
        "llm:agy:3p5h",
    }


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        ({"id": "3p-5h", "window": "5h", "remaining_fraction": "x"}, None),
        ({"id": "3p-5h", "window": "weekly", "remaining_fraction": 0.5}, agy.CADENCE),
        ({"window": "5h", "remaining_fraction": 0.5}, agy.MISSING),
        ({"id": 7, "window": "5h", "remaining_fraction": 0.5}, agy.MISSING),
        ("not a bucket", agy.MISSING),
        (None, agy.MISSING),
    ],
    ids=["bad-fraction", "wrong-cadence", "no-id", "id-not-text", "string", "absent"],
)
def test_agy_one_bad_bucket_keeps_its_three_siblings(
    agy_exe: str, bad: Any, reason: str | None
) -> None:
    buckets: list[Any] = [_bucket("gemini-weekly"), _bucket("gemini-5h")]
    third: list[Any] = [_bucket("3p-weekly")] + ([] if bad is None else [bad])
    got = _agy(_run(_agy_body(buckets, third)), agy_exe).read(NOW)
    assert [r.window for r in got] == list(agy.BUCKETS)
    assert [r.percent_left for r in got[:3]] == [50.0, 50.0, 50.0]
    assert got[3].percent_left is None and got[3].window == "3p-5h"
    if reason is not None:
        assert got[3].reason == reason
    else:
        assert got[3].reason == "percentage missing or out of range"


def test_agy_duplicate_bucket_ids_are_refused_not_guessed(agy_exe: str) -> None:
    body = _agy_body(
        [_bucket("gemini-weekly", 0.9), _bucket("gemini-5h")],
        [_bucket("gemini-weekly", 0.1), _bucket("3p-weekly"), _bucket("3p-5h")],
    )
    got = {r.window: r for r in _agy(_run(body), agy_exe).read(NOW)}
    assert got["gemini-weekly"].percent_left is None
    assert got["gemini-weekly"].reason == agy.DUPLICATE
    assert got["3p-5h"].percent_left == 50.0


def test_agy_unknown_bucket_ids_are_ignored(agy_exe: str) -> None:
    body = _agy_body(
        [_bucket(b) for b in agy.BUCKETS] + [{"id": "new-thing", "window": "5h"}]
    )
    got = _agy(_run(body), agy_exe).read(NOW)
    assert [r.window for r in got] == list(agy.BUCKETS)
    assert all(r.percent_left == 50.0 for r in got)


def test_agy_runs_with_a_scrubbed_environment(
    agy_exe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_VAULT_KEY", "vault-secret-value")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-value")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/tmp/xdg")
    seen: list[Any] = []
    _agy(_run(AGY_JSON, seen=seen), agy_exe).read(NOW)
    (env,) = seen
    assert set(env) <= agy.ENV_KEEP | {k for k in env if k.startswith("XDG_")}
    assert env["XDG_CONFIG_HOME"] == "/tmp/xdg"
    assert "secret-value" not in json.dumps(env)


def test_agy_executable_must_be_a_regular_file_named_agy(tmp_path: Path) -> None:
    other = tmp_path / "evil"
    other.write_text("#!/bin/sh\n", encoding="utf-8")
    other.chmod(0o755)
    folder = tmp_path / "agy"
    folder.mkdir()
    plain = tmp_path / "plain" / "agy"
    plain.parent.mkdir()
    plain.write_text("x", encoding="utf-8")
    plain.chmod(0o644)
    calls: list[Any] = []
    for exe in (str(other), str(folder), str(plain), "agy", "/nonexistent/agy"):
        got = _agy(_run(AGY_JSON, seen=calls), exe).read(NOW)
        assert all(r.reason == agy.NOT_ALLOWED for r in got), exe
    assert calls == []


def test_run_capped_kills_a_child_over_the_byte_cap(tmp_path: Path) -> None:
    with pytest.raises(agy.OutputTooLarge):
        agy.run_capped(
            ["/bin/sh", "-c", "yes"], env={}, timeout=10, max_bytes=agy.MAX_STDOUT_BYTES
        )
    with pytest.raises(subprocess.TimeoutExpired):
        agy.run_capped(["/bin/sh", "-c", "sleep 5"], env={}, timeout=0.2, max_bytes=10)
    assert agy.run_capped(
        ["/bin/sh", "-c", "printf ok"], env={}, timeout=5, max_bytes=10
    ) == (0, b"ok")


def test_agy_failed_closed_cases_carry_fixed_codes(agy_exe: str) -> None:
    def raises(exc: BaseException) -> Any:
        def run(cmd: list[str], **kw: Any) -> Any:
            raise exc

        return run

    secret = "token=sk-live-abc /Users/someone/.config/agy/creds"
    cases = {
        agy.NOT_FOUND: _agy(_run(AGY_JSON), None),
        agy.TIMED_OUT: _agy(raises(subprocess.TimeoutExpired("agy", 20)), agy_exe),
        agy.TOO_LARGE: _agy(raises(agy.OutputTooLarge()), agy_exe),
        agy.LAUNCH_FAILED: _agy(raises(PermissionError(secret)), agy_exe),
        agy.EXIT_NONZERO: _agy(_run(secret, 2), agy_exe),
        agy.NOT_JSON: _agy(_run("<<not json>> " + secret), agy_exe),
        agy.NOT_UTF8: _agy(_run(b"\xff\xfe{"), agy_exe),
        agy.BAD_SHAPE: _agy(_run('{"command": {}}'), agy_exe),
    }
    for code, probe in cases.items():
        got = probe.read(NOW)
        assert [r.window for r in got] == list(agy.BUCKETS), code
        assert all(r.percent_left is None and r.reason == code for r in got), code
        assert all(r.reason in agy.REASONS for r in got)
        assert secret not in json.dumps([r.reason for r in got])
    oversized = _agy(_run("x" * (agy.MAX_STDOUT_BYTES + 1)), agy_exe).read(NOW)
    assert {r.reason for r in oversized} == {agy.TOO_LARGE}
    empty = _agy(_run('{"command": {"data": {"groups": []}}}'), agy_exe).read(NOW)
    assert {r.reason for r in empty} == {agy.MISSING}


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


def test_kimi_without_key_or_binary_and_devin_are_unknown() -> None:
    kimi = KimiProbe(which=lambda _: None).read(NOW)
    assert [r.window for r in kimi] == ["5h", "month"]
    assert all(r.percent_left is None and r.reason == "kimi-not-found" for r in kimi)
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


def _report() -> Any:
    return evaluate_availability(empty_overlay("test", "no overlay"), {}, NOW)


def _args(**kw: Any) -> argparse.Namespace:
    base: dict[str, Any] = dict(
        json=False,
        record=False,
        live=False,
        include_all=False,
        billing=None,
        database_url=None,
    )
    base.update(kw)
    return argparse.Namespace(**base)


def test_live_probes_print_one_line_per_window_and_fold_into_raw_pools(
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
    agy_week = WindowReading(
        "agy", "gemini-weekly", 75.0, None, "agy usage --json", NOW
    )
    kimi = KimiProbe(which=lambda _: None)
    monkeypatch.setattr(
        view,
        "_pools",
        lambda store: view.PoolBook({"llm:claude-sub:5h": _pool("llm:claude-sub:5h")}),
    )
    data = view.collect(
        _empty_store(),
        now=NOW,
        probes=[_Fixed("claude", claude), _Fixed("agy", agy_week), kimi],
    )
    text = view.render(data)
    lines = text.splitlines()
    # The fake store has no overlay: banner plus raw pools.
    assert "! overlay unreadable (config:model-availability): showing raw pools" in text
    raw = next(x for x in lines if x.startswith("llm:claude-sub:5h"))
    assert " 59% " in raw and "open" in raw and "fresh, 3m ago" in raw
    # No pool row for agy: a transient pool from the live reading.
    agy_raw = next(x for x in lines if x.startswith("llm:agy:geminiweekly"))
    assert " 75% " in agy_raw
    probes = text.split("LIVE PROBES")[1]
    got = next(x for x in probes.splitlines() if x.startswith("claude"))
    assert "left  59%" in got and got.endswith("claude_quota_snapshot, 3m ago")
    unknown = next(x for x in lines if x.startswith("kimi") and "month" in x)
    assert unknown.endswith("unknown (kimi-not-found)")


def test_default_collect_reads_only_the_cached_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        view,
        "default_probes",
        lambda s: (_ for _ in ()).throw(AssertionError("probes ran")),
    )
    data = view.collect(None, now=NOW)
    assert data.readings == () and "LIVE PROBES" not in view.render(data)


def _seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    offerings = (
        OfferingOverlay(
            key="claude-opus-5-5@claude_p/claude-sub",
            label="Opus",
            provider="claude",
            model="claude-opus-5-5",
            effort=None,
            cleverness_rank=2,
            billing="subscription",
            pools=("llm:claude-sub:5h", "llm:claude-sub:7d"),
            context_window=200_000,
        ),
        OfferingOverlay(
            key="gpt-x@codex_exec/codex",
            label="Codex",
            provider="codex",
            model="gpt-x",
            effort=None,
            cleverness_rank=1,
            billing="subscription",
            pools=("llm:codex:weekly",),
        ),
        OfferingOverlay(
            key="router@openai_compat/openrouter",
            label="Router",
            provider="openrouter",
            model="router",
            effort=None,
            cleverness_rank=3,
            billing="metered",
            pools=(),
            price_label="per token",
        ),
    )
    monkeypatch.setattr(
        view, "_overlay", lambda s: DisplayOverlay(1, offerings, "test")
    )
    week = dict(
        unit="percent",
        limit_reported=100.0,
        source="provider",
        reset_rule="rolling:604800",
        stale=False,
    )
    pools = {
        "llm:codex:weekly": _pool(
            "llm:codex:weekly",
            used_reported=20.0,
            reported_at=NOW - timedelta(minutes=5),
            resets_at=NOW + timedelta(seconds=604_800 * 0.3),
            **week,
        ),
        "llm:claude-sub:5h": _pool(
            "llm:claude-sub:5h",
            unit="percent",
            limit_reported=100.0,
            used_reported=90.0,
            reported_at=NOW - timedelta(minutes=1),
            source="provider",
            reset_rule="rolling:18000",
            resets_at=NOW + timedelta(seconds=18_000 * 0.9),
            stale=False,
        ),
    }
    monkeypatch.setattr(view, "_pools", lambda s: view.PoolBook(pools))


def test_render_prints_the_availability_table_in_cleverness_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seeded(monkeypatch)
    data = view.collect(_empty_store(), now=NOW)
    text = view.render(data)
    assert "MODEL AVAILABILITY  (billing: subscription, local, free)" in text
    assert "RAW POOLS" not in text and "Router" not in text
    table = text.split("MODEL AVAILABILITY")[1].split("LOCAL INFERENCE")[0]
    codex_line, opus_line = (
        x for x in table.splitlines() if x.startswith(("Codex", "Opus"))
    )
    assert codex_line.startswith("Codex")
    assert " 80% " in codex_line and " 30% " in codex_line and "+0.91" in codex_line
    assert "weekly 2026-12-11 14:24Z" in codex_line
    assert "open, use quickly" in codex_line
    assert "[llm:codex:weekly] fresh, 5m ago" in codex_line
    # The 7d row is missing; the 5h binds with negative urgency.
    assert "200k" in opus_line and "-0.70" in opus_line
    assert "open, use sparingly" in opus_line and "[llm:claude-sub:5h]" in opus_line
    assert "(no row: llm:claude-sub:7d)" in opus_line
    every = view.render(view.collect(_empty_store(), now=NOW, include_all=True))
    assert "per token" in every.split("Router")[1].splitlines()[0]


def test_json_carries_availability_rows_and_raw_pools(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _seeded(monkeypatch)
    monkeypatch.setattr(load_cli, "_open_store", lambda url: _empty_store())
    monkeypatch.setattr(view, "collect", partial(view.collect, now=NOW))
    load_cli.run(_args(json=True, billing=["metered,subscription"]))
    out = json.loads(capsys.readouterr().out)
    avail = out["availability"]
    assert avail["billing"] == ["metered", "subscription"]
    assert [r["label"] for r in avail["rows"]] == ["Codex", "Opus", "Router"]
    assert avail["rows"][0]["binding_urgency"] == pytest.approx(0.909, abs=1e-3)
    assert avail["rows"][0]["admitted_by_class"]["background"] is True
    assert avail["overlay_error"] is None
    assert [w["pool_key"] for w in avail["raw_pools"]] == [
        "llm:claude-sub:5h",
        "llm:codex:weekly",
    ]
    assert out["readings"] == [] and "serving" in out and "hosts" in out


def test_an_unknown_billing_class_exits_2(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc:
        load_cli.run(_args(billing=["owned"]))
    assert exc.value.code == 2
    assert "unknown billing class owned" in capsys.readouterr().err


def test_offline_live_synthesises_pools_from_readings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    reading = WindowReading(
        "codex", "week", 80.0, NOW + timedelta(days=2), "codex rollout", NOW
    )
    monkeypatch.setattr(load_cli, "_open_store", lambda url: None)
    monkeypatch.setattr(view, "default_probes", lambda s: [_Fixed("codex", reading)])
    monkeypatch.setattr(view, "collect", partial(view.collect, now=NOW))
    load_cli.run(_args(json=True, live=True))
    avail = json.loads(capsys.readouterr().out)["availability"]
    assert avail["overlay_error"].startswith("no database")
    (w,) = avail["raw_pools"]
    assert w["pool_key"] == "llm:codex:weekly" and w["cadence"] == "weekly"
    assert w["credits_remaining_pct"] == 80.0 and w["freshness"] == "fresh"


def test_a_live_reading_older_than_the_ledger_leaves_the_row_alone() -> None:
    stored = _pool(
        "llm:codex:weekly",
        used_reported=50.0,
        limit_reported=100.0,
        reported_at=NOW - timedelta(minutes=1),
    )
    old = WindowReading(
        "codex", "week", 90.0, None, "codex rollout", NOW - timedelta(hours=1)
    )
    folded = view.fold_readings(view.PoolBook({"llm:codex:weekly": stored}), [old], NOW)
    assert folded["llm:codex:weekly"] is stored


def test_collect_without_a_database_still_prints_probe_lines() -> None:
    data = view.collect(
        None, now=NOW, probes=[KimiProbe(which=lambda _: None), ClaudeProbe(None)]
    )
    text = view.render(data)
    assert "unknown (no database)" in text
    assert "no database: pool ledger unavailable" in text
    assert "! no database: overlay unavailable" in text
    assert data.serving.note == "no database" and data.hosts.note == "no database"
    assert json.loads(view.to_json(data))["generated_at"] == NOW.isoformat()


def test_a_probe_that_raises_is_one_unknown_line() -> None:
    class Boom:
        vendor = "boom"

        def read(self, now: datetime) -> list[WindowReading]:
            raise ProbeUnavailable("source offline")

    (r,) = view.collect(None, now=NOW, probes=[Boom()]).readings
    assert r.percent_left is None
    assert "ProbeUnavailable" in (r.reason or "")
    assert "source offline" in (r.reason or "")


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
    text = view.render(view.LoadView(NOW, _report(), s, h))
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
        (w,) = view.collect(
            _empty_store(), now=NOW, probes=[_Fixed("claude", reading)]
        ).availability.raw_pools
        assert w.pacing_state == expected, (age, stale_after_s)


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
    assert [r.percent_left for r in data.readings] == [None, 39.5]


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
    got = CodexProbe(tmp_path).read(NOW)
    assert all(r.percent_left is None and r.reason == codex.NO_LIMITS for r in got)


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
    args = _args(json=True, record=True)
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
def test_agy_fractions_are_range_checked_before_they_become_percent(
    frac: Any, agy_exe: str
) -> None:
    body = _agy_body([_bucket("3p-5h", frac)])
    exe = agy_exe
    (r,) = (x for x in _agy(_run(body), exe).read(NOW) if x.window == "3p-5h")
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
    data = view.LoadView(
        NOW, _report(), serving.read(store, NOW), hosts.read(store, NOW)
    )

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
    got = CodexProbe(tmp_path).read(NOW)
    assert all(r.percent_left is None and r.reason == codex.NO_LIMITS for r in got)


def test_agy_invalid_utf8_is_an_unknown_reading_from_the_probe(agy_exe: str) -> None:
    """Review 2.5: ``UnicodeDecodeError`` escaped ``AgyProbe.read``."""
    got = _agy(_run(b"\xff\xfe{"), agy_exe).read(NOW)
    assert all(r.percent_left is None and r.reason == agy.NOT_UTF8 for r in got)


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
        lambda s: [
            ClaudeProbe(s),
            CodexProbe(tmp_path),
            KimiProbe(which=lambda _: None),
        ],
    )
    # Render at the same instant used to construct the quota window.
    monkeypatch.setattr(view, "collect", partial(view.collect, now=NOW))
    load_cli.run(_args(live=True))
    out = capsys.readouterr().out
    assert executed == 0
    assert "codex   week" in out and "left  88%" in out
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


# ── bounded Codex scan (me8892397) ──────────────────────────────────────


def test_codex_scan_gives_up_past_the_entry_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rollout(tmp_path, _token_count(_week(12.0, NOW + timedelta(days=2))))
    for i in range(8):
        (tmp_path / "sessions" / f"junk-{i}").touch()
    monkeypatch.setattr(codex, "MAX_SCAN_FILES", 5)
    got = CodexProbe(tmp_path).read(NOW)
    assert all(r.percent_left is None and r.reason == codex.SCAN_LIMIT for r in got)


def test_codex_scan_stops_at_the_depth_cap_and_skips_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _rollout(tmp_path, _token_count(_week(12.0, NOW + timedelta(days=2))))
    monkeypatch.setattr(codex, "MAX_SCAN_DEPTH", 2)  # rollout sits at depth 3
    got = CodexProbe(tmp_path).read(NOW)
    assert {r.reason for r in got} == {codex.NO_ROLLOUT}
    # A symlinked directory or file is never followed, however deep the cap.
    monkeypatch.setattr(codex, "MAX_SCAN_DEPTH", 6)
    elsewhere = tmp_path / "elsewhere"
    path.parent.rename(elsewhere)
    (tmp_path / "sessions" / "2026" / "12" / "09").symlink_to(elsewhere)
    got = CodexProbe(tmp_path).read(NOW)
    assert {r.reason for r in got} == {codex.NO_ROLLOUT}


def test_codex_reads_at_most_the_file_byte_cap_from_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _rollout(tmp_path, _token_count(_week(12.0, NOW + timedelta(days=2))))
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "response_item", "text": "x" * 5000}) + "\n")
    monkeypatch.setattr(codex, "MAX_FILE_BYTES", 4096)
    got = CodexProbe(tmp_path).read(NOW)
    assert {r.reason for r in got} == {codex.NO_EVENT}
    monkeypatch.setattr(codex, "MAX_FILE_BYTES", 1 << 20)
    (r,) = CodexProbe(tmp_path).read(NOW)
    assert (r.window, r.percent_left) == ("week", 88.0)


def test_codex_both_windows_map_to_their_pools_and_a_month_maps_to_none(
    tmp_path: Path,
) -> None:
    five = {
        "used_percent": 30.0,
        "window_minutes": 300,
        "resets_at": int((NOW + timedelta(hours=3)).timestamp()),
    }
    _rollout(tmp_path, _token_count(five, _week(10.0, NOW + timedelta(days=5))))
    got = CodexProbe(tmp_path).read(NOW)
    assert [view.POOL_KEYS.get((r.vendor, r.window)) for r in got] == [
        "llm:codex:5h",
        "llm:codex:weekly",
    ]
    assert all(r.measured_at == datetime(2026, 12, 9, 11, 55, tzinfo=UTC) for r in got)
    assert ("codex", "43200m") not in view.POOL_KEYS


def test_to_toon_renders_two_tables_and_agy_env_keeps_ssh_client() -> None:
    from precis.load import agy as agy_mod
    from precis.load.hosts import HostRow, HostsBlock
    from precis.load.overlay import default_overlay_payload, parse_overlay_json
    from precis.load.serving import ServingBlock, ServingRow

    env = agy_mod.scrubbed_env(
        {
            "PATH": "/usr/bin",
            "HOME": "/tmp",
            "SSH_CLIENT": "10.0.0.1 12345 22",
            "OPENAI_API_KEY": "sk-secret",
            "PRECIS_DATABASE_URL": "postgresql://secret",
        }
    )
    assert env["SSH_CLIENT"] == "10.0.0.1 12345 22"
    assert "OPENAI_API_KEY" not in env and "PRECIS_DATABASE_URL" not in env

    ov = parse_overlay_json(json.dumps(default_overlay_payload()), source="test")
    srv = ServingBlock((ServingRow("gpu-node-1", 1.0, 0.0, 0.25, 12.0, False),))
    hst = HostsBlock((HostRow("gpu-node-1", 0.5, 0.4, 42.0, 1.0, 12.0, False),))
    rep = view.evaluate_availability(
        ov,
        {},
        NOW,
        serving={s.host: s for s in srv.rows},
    )
    lv = view.LoadView(
        generated_at=NOW,
        availability=rep,
        serving=srv,
        hosts=hst,
    )
    toon = view.to_toon(lv)
    assert (
        "{model\tctx\tcode\treas\trem\ttime\turg\treset\tstatus\tpool\tfresh\trun}"
        in toon
    )
    assert "{host\trunning\tqueued\tkv\tload1\tmem\tslices\tage}" in toon
    assert "local · gpu-node-1 1r/0q 25%kv" in toon
    assert "claude -p --model fable" in toon
    assert "gpu-node-1\t1\t0\t25%\t0.50\t42%\t1\t12s ago" in toon
