"""Tests for KimiProbe (API JSON primary + CLI PTY /status fallback) and fetch_usage."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from precis.load import kimi as kimi_probe
from precis.load.agy import OutputTooLarge
from precis.load.kimi import KimiProbe, parse_status_text, parse_usage_json
from precis.load.pools import POOL_KEYS
from precis.utils.llm import kimi as kimi_llm

NOW = datetime(2026, 12, 18, 20, 30, tzinfo=UTC)

SAMPLE_API_JSON: dict[str, Any] = {
    "user": {"membership": {"level": "LEVEL_ADVANCED"}},
    "usage": {
        "limit": "100",
        "used": "32",
        "remaining": "68",
        "resetTime": "2026-12-27T13:19:00Z",
    },
    "limits": [
        {
            "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
            "detail": {
                "limit": "100",
                "used": "5",
                "remaining": "95",
                "resetTime": "2026-12-19T01:17:00Z",
            },
        }
    ],
}

SAMPLE_TUI_STATUS = (
    "\x1b[36m╭ Status ───────────────────────────────────────────────╮\x1b[0m\r\n"
    "│ >_ Kimi Code (v2.10.0)                                │\r\n"
    "│ Plan usage                                            │\r\n"
    "│   5h limit       ░░░░░░░░░░  0% used   resets in 4h 47m     │\r\n"
    "│   Monthly limit  ██████░░░░  32% used  resets in 8d 16h 49m │\r\n"
    "│                  kimi 1% · code 31%                   │\r\n"
    "╰───────────────────────────────────────────────────────╯\r\n"
)


def test_current_api_uses_total_and_never_substitutes_code_share() -> None:
    reset = "2026-12-27T13:19:00Z"
    payload: dict[str, Any] = {
        "limits": SAMPLE_API_JSON["limits"],
        "usages": {
            "limit_5h": {"used_ratio": 0, "reset_time": reset},
            "limit_month_total": {"used_ratio": 0.3183, "reset_time": reset},
            "limit_month_code": {"used_ratio": 0.3079, "reset_time": reset},
        },
    }
    short, month = parse_usage_json(payload, NOW)
    assert short.percent_left == 100
    assert month.percent_left == pytest.approx(68.17)
    assert month.resets_at == datetime.fromisoformat(reset)
    del payload["usages"]["limit_month_total"]
    assert parse_usage_json(payload, NOW)[1].percent_left is None
    for bad in (False, "NaN", -1, 1.1):
        payload["usages"]["limit_month_total"] = {"used_ratio": bad}
        assert parse_usage_json(payload, NOW)[1].percent_left is None


def _fake_exe(tmp_path: Path) -> str:
    exe = tmp_path / "kimi"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    return str(exe)


def test_parse_usage_json_extracts_5h_and_month() -> None:
    readings = parse_usage_json(SAMPLE_API_JSON, NOW)
    by_win = {r.window: r for r in readings}
    assert by_win["5h"].percent_left == pytest.approx(95.0)
    assert by_win["5h"].resets_at == datetime(2026, 12, 19, 1, 17, tzinfo=UTC)
    assert by_win["5h"].source == kimi_probe.API_SOURCE
    assert by_win["month"].percent_left == pytest.approx(68.0)
    assert by_win["month"].resets_at == datetime(2026, 12, 27, 13, 19, tzinfo=UTC)


def test_parse_status_text_strips_ansi_and_computes_resets() -> None:
    readings = parse_status_text(SAMPLE_TUI_STATUS, NOW)
    by_win = {r.window: r for r in readings}
    assert by_win["5h"].percent_left == pytest.approx(100.0)
    assert by_win["5h"].resets_at == NOW + timedelta(hours=4, minutes=47)
    assert by_win["5h"].source == kimi_probe.CLI_SOURCE
    assert by_win["month"].percent_left == pytest.approx(68.0)
    assert by_win["month"].resets_at == NOW + timedelta(days=8, hours=16, minutes=49)


def test_kimi_probe_prefers_api_fetcher_over_cli_fallback(tmp_path: Path) -> None:
    exe = _fake_exe(tmp_path)
    called_cli = False

    def _boom(*_a: Any, **_kw: Any) -> bytes:
        nonlocal called_cli
        called_cli = True
        raise AssertionError("CLI should not run when API succeeds")

    probe = KimiProbe(
        api_fetcher=lambda: SAMPLE_API_JSON,
        which=lambda _: exe,
        runner=_boom,
    )
    got = probe.read(NOW)
    assert not called_cli
    assert {r.window: r.percent_left for r in got} == {"5h": 95.0, "month": 68.0}


def test_kimi_probe_falls_back_to_cli_when_api_missing_or_fails(
    tmp_path: Path,
) -> None:
    exe = _fake_exe(tmp_path)

    def _raise() -> dict[str, Any] | None:
        raise RuntimeError("network down")

    probe = KimiProbe(
        api_fetcher=_raise,
        which=lambda _: exe,
        runner=lambda *_a, **_kw: SAMPLE_TUI_STATUS.encode("utf-8"),
    )
    got = probe.read(NOW)
    assert {r.window: r.percent_left for r in got} == {"5h": 100.0, "month": 68.0}
    assert all(r.source == kimi_probe.CLI_SOURCE for r in got)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (subprocess.TimeoutExpired(["kimi"], 18), kimi_probe.TIMED_OUT),
        (OutputTooLarge(), kimi_probe.TOO_LARGE),
        (OSError("boom"), kimi_probe.LAUNCH_FAILED),
    ],
)
def test_kimi_probe_fails_closed_with_fixed_reason(
    tmp_path: Path, exc: Exception, expected: str
) -> None:
    exe = _fake_exe(tmp_path)

    def _fail(*_a: Any, **_kw: Any) -> bytes:
        raise exc

    got = KimiProbe(which=lambda _: exe, runner=_fail).read(NOW)
    assert [r.window for r in got] == ["5h", "month"]
    assert all(r.percent_left is None and r.reason == expected for r in got)


def test_kimi_probe_rejects_renamed_executable(tmp_path: Path) -> None:
    bad = tmp_path / "not-kimi"
    bad.write_text("#!/bin/sh\n", encoding="utf-8")
    bad.chmod(0o755)
    got = KimiProbe(which=lambda _: str(bad)).read(NOW)
    assert all(r.reason == kimi_probe.NOT_ALLOWED for r in got)


def test_kimi_pool_keys_wired() -> None:
    assert POOL_KEYS[("kimi", "5h")] == "llm:kimi:5h"
    assert POOL_KEYS[("kimi", "month")] == "llm:kimi:monthly"


def test_fetch_usage_refuses_disallowed_host_and_falls_back_to_china(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert kimi_llm.fetch_usage("sk-test", base="https://evil.example/v1") is None

    seen_urls: list[str] = []

    def _fake_get(client: httpx.Client, url: str, **kwargs: Any) -> httpx.Response:
        from precis.utils.safe_fetch import _assert_pinned_client

        _assert_pinned_client(client)
        seen_urls.append(url)
        assert kwargs["headers"]["Authorization"] == "Bearer sk-test"
        assert "precis-mcp" in kwargs["headers"]["User-Agent"]
        if "api.kimi.ai" in url:
            return httpx.Response(401, request=httpx.Request("GET", url))
        return httpx.Response(
            200, json=SAMPLE_API_JSON, request=httpx.Request("GET", url)
        )

    monkeypatch.setattr("precis.utils.http.polite_safe_get", _fake_get)
    monkeypatch.setattr(kimi_llm, "_profile_base_url", lambda: None)
    data = kimi_llm.fetch_usage("sk-test")
    assert data == SAMPLE_API_JSON
    assert seen_urls == [
        "https://api.kimi.ai/coding/v1/usages",
        "https://api.kimi.com/coding/v1/usages",
    ]


def test_usage_reader_handles_policy_and_provider_refusals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.utils.http import VendorError
    from precis.utils.safe_fetch import SsrfBlocked

    calls: list[str] = []

    def refused(client: httpx.Client, url: str, **kwargs: Any) -> httpx.Response:
        calls.append(url)
        if len(calls) == 1:
            raise VendorError("kimi", "refused", status=401)
        raise SsrfBlocked("blocked")

    monkeypatch.setattr("precis.utils.http.polite_safe_get", refused)
    monkeypatch.setattr(kimi_llm, "_profile_base_url", lambda: None)
    assert kimi_llm.fetch_usage("fixture") is None
    assert len(calls) == 2
