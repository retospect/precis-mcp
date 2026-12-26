"""Tests for lean 10.3.0 quota_probe, quota_check, services selection, and runpy fix."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest

from precis.cli._worker_passes import PASSES, build_ref_passes
from precis.load.collect import VENDORS, collect_probe_readings
from precis.load.collect import main as collect_main
from precis.workers import quota_check, quota_probe, services
from precis.workers.registry import SERVICES_BY_NAME

NOW = datetime(2026, 12, 20, 21, 0, tzinfo=UTC)


class _StubStore:
    """In-memory stand-in for Store app_state and pool reports."""

    def __init__(self, grant_json: str | None = None) -> None:
        self.grant_json = grant_json
        self.claude_snapshot: Any = None
        self.reports: dict[str, tuple[datetime, float, datetime | None]] = {}

    def get_setting(self, key: str) -> str | None:
        return self.grant_json if key == quota_probe.GRANTS_KEY else None

    def read_claude_quota(self, *, scope: str = "unified") -> Any:
        del scope
        return self.claude_snapshot


def _make_recorder(store: _StubStore) -> Any:
    """Strictly-newer-wins record_pool_report stand-in matching accounts.py."""

    def _record(
        _store: Any,
        key: str,
        *,
        used: float | None = None,
        remaining: float | None = None,
        limit: float | None = None,
        source: str,
        reported_at: datetime,
        resets_at: datetime | None = None,
        now: datetime | None = None,
    ) -> bool:
        del used, limit, source, now
        assert reported_at.tzinfo is not None
        assert remaining is not None
        prev = store.reports.get(key)
        if prev is not None and reported_at <= prev[0]:
            return False
        store.reports[key] = (reported_at, float(remaining), resets_at)
        return True

    return _record


# ── (a) Lean worker service selection & live off switch ──────────────────────


def test_worker_services_selects_quota_probe_and_quota_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PRECIS_WORKER_SERVICES accepts quota_probe and quota_check without job-queue flags."""
    services._resolve.cache_clear()
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "quota_probe,quota_check")
    sel = services.selected()
    assert sel is not None
    assert sel.passes == frozenset({"heartbeat", "quota_probe", "quota_check"})
    assert sel.jobs == frozenset()
    services.validate(sel.passes, sel)
    desc = sel.describe()
    assert desc["passes"] == ["heartbeat", "quota_check", "quota_probe"]

    assert "quota_probe" in PASSES and "quota_check" in PASSES
    assert "quota_probe" in SERVICES_BY_NAME and "quota_check" in SERVICES_BY_NAME
    assert SERVICES_BY_NAME["quota_probe"].default_profiles == frozenset()
    assert SERVICES_BY_NAME["quota_check"].default_profiles == frozenset()

    with ExitStack() as stack:
        passes = build_ref_passes(
            _StubStore(),  # type: ignore[arg-type]
            sel.passes,
            once=True,
            stack=stack,
            dsn="",
            stop=Event(),
        )
    names = [fn.__name__ for fn in passes]
    assert "_quota_probe_pass" in names
    assert "_quota_check_pass" in names

    # Omitting them leaves only heartbeat
    services._resolve.cache_clear()
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "")
    idle = services.selected()
    assert idle is not None
    assert idle.passes == frozenset({"heartbeat"})


# ── (b) Vault-backed Kimi (no CLI PTY fallback) & Claude quota_check ─────────


def test_kimi_probe_uses_vault_api_fetcher_and_never_falls_back_to_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """quota_probe reads Kimi via the vault API fetcher and disables CLI PTY fallback."""
    quota_probe._LAST_RUN.clear()
    grant = json.dumps({"host-a": {"vendors": ["kimi"]}})
    store = _StubStore(grant)
    monkeypatch.setattr(quota_probe, "record_pool_report", _make_recorder(store))

    reset_5h = (NOW + timedelta(hours=3)).isoformat()
    reset_mo = (NOW + timedelta(days=12)).isoformat()
    api_payload = {
        "usage": {"limit": "100", "used": "32", "resetTime": reset_mo},
        "limits": [
            {
                "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                "detail": {"limit": "100", "used": "5", "resetTime": reset_5h},
            }
        ],
    }

    res = quota_probe.run_quota_probe_pass(
        store,  # type: ignore[arg-type]
        once=True,
        now=NOW,
        host="host-a",
        kimi_fetcher_factory=lambda: lambda: api_payload,
    )
    assert res.claimed == 1 and res.ok == 1 and res.failed == 0
    assert store.reports["llm:kimi:5h"][1] == pytest.approx(95.0)
    assert store.reports["llm:kimi:monthly"][1] == pytest.approx(68.0)

    # When vault key is absent (fetcher returns None), CLI PTY is disabled (never runs kimi)
    pty_called = False

    def _forbid_pty(*_args: Any, **_kwargs: Any) -> bytes:
        nonlocal pty_called
        pty_called = True
        return b""

    monkeypatch.setattr("precis_load.probes.kimi._run_pty_status", _forbid_pty)
    store2 = _StubStore(grant)
    monkeypatch.setattr(quota_probe, "record_pool_report", _make_recorder(store2))
    res2 = quota_probe.run_quota_probe_pass(
        store2,  # type: ignore[arg-type]
        once=True,
        now=NOW,
        host="host-a",
        kimi_fetcher_factory=lambda: None,
    )
    assert res2.ok == 1
    assert not pty_called
    assert store2.reports == {}


def test_quota_check_pass_records_claude_pools_and_respects_throttle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """quota_check updates claude_quota_snapshot and records 5h/7d pools with snapshot.ts."""
    store = _StubStore()
    snap = SimpleNamespace(
        ts=NOW - timedelta(seconds=30),
        windows={
            "five_hour": {
                "used_percentage": 12.0,
                "resets_at": (NOW + timedelta(hours=4)).isoformat(),
            },
            "seven_day": {
                "used_percentage": 25.0,
                "resets_at": (NOW + timedelta(days=5)).isoformat(),
            },
            "seven_day_fable": {
                "used_percentage": 32.0,
                "resets_at": (NOW + timedelta(days=5)).isoformat(),
            },
        },
    )
    monkeypatch.setattr(
        quota_check,
        "refresh_snapshot",
        lambda _s, *, vault_only: (snap, quota_check.RefreshOutcome.OK),
    )
    monkeypatch.setattr(quota_check, "resolve_stale_alerts", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "precis.utils.llm.accounts.record_pool_report", _make_recorder(store)
    )
    monkeypatch.setattr("precis.budget.quota.probe_due", lambda _s: False)

    res = quota_check.run_quota_check_pass(store, once=True)  # type: ignore[arg-type]
    assert res.claimed == 1 and res.ok == 1
    assert store.reports["llm:claude-sub:5h"][0] == snap.ts
    assert store.reports["llm:claude-sub:5h"][1] == pytest.approx(88.0)
    assert store.reports["llm:claude-sub:7d"][1] == pytest.approx(75.0)
    assert store.reports["llm:claude-sub:fable"][0] == snap.ts
    assert store.reports["llm:claude-sub:fable"][1] == pytest.approx(68.0)

    # Fresh snapshot throttles in continuous mode (once=False)
    store.claude_snapshot = SimpleNamespace(ts=datetime.now(UTC))
    res_skip = quota_check.run_quota_check_pass(store, once=False)  # type: ignore[arg-type]
    assert res_skip.claimed == 0


def test_missing_vault_values_skip_providers_and_throttle_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis import secrets

    store = _StubStore(json.dumps({"host-a": {"vendors": ["kimi"]}}))
    lookups: list[str] = []
    clock = [1000.0]
    monkeypatch.setattr(quota_check, "_retry_after", 0.0)
    monkeypatch.setattr(
        quota_check, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )

    def missing(name: str, **kwargs: Any) -> str:
        assert kwargs["store"] is store
        lookups.append(name)
        raise secrets.VaultSecretUnavailable("unavailable")

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("unavailable vault must skip fallback and provider calls")

    monkeypatch.setattr(secrets, "require_vault_secret", missing)
    monkeypatch.setattr(secrets, "get_secret", unexpected)
    monkeypatch.setattr("precis.utils.claude_quota.run_claude", unexpected)
    monkeypatch.setattr("precis.utils.llm.kimi.fetch_usage", unexpected)
    quota_probe.run_quota_probe_pass(store, once=True, host="host-a")  # type: ignore[arg-type]
    first = quota_check.run_quota_check_pass(store)  # type: ignore[arg-type]
    assert first.failed == 1 and first.report_only
    clock[0] += quota_check.REFRESH_INTERVAL_S - 1
    assert not quota_check.run_quota_check_pass(store).claimed  # type: ignore[arg-type]
    assert lookups == ["KIMI_CODE_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"]
    clock[0] += 1
    assert quota_check.run_quota_check_pass(store).failed == 1  # type: ignore[arg-type]
    assert quota_check.run_quota_check_pass(store, once=True).failed == 1  # type: ignore[arg-type]
    assert len(lookups) == 4


def test_claude_quota_worker_passes_only_vault_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.utils import claude_quota
    from precis.utils.claude_oauth import API_KEY_VAR, ENV_VAR

    monkeypatch.setenv(ENV_VAR, "ambient")
    monkeypatch.setenv(API_KEY_VAR, "ambient")
    monkeypatch.setattr(
        "precis.secrets.require_vault_secret", lambda name, store: "fixture"
    )
    seen = []

    def capture(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        return SimpleNamespace(stdout="{}")

    monkeypatch.setattr(claude_quota, "run_claude", capture)
    _, outcome = claude_quota.refresh_snapshot(_StubStore(), vault_only=True)
    assert outcome == claude_quota.RefreshOutcome.NO_LIMITS
    assert seen[0]["env"][ENV_VAR] == "fixture"
    assert API_KEY_VAR not in seen[0]["env"]
    assert seen[0]["bootstrap_oauth"] is False


# ── (c) Fixed Codex hop command & strictly-newer-wins rollout timestamp ──────


@pytest.mark.parametrize("vendor", ["codex", "agy"])
@pytest.mark.parametrize("refuse", [False, True])
def test_vendor_reader_respects_capacity(
    monkeypatch: pytest.MonkeyPatch, vendor: str, refuse: bool
) -> None:
    from precis.workers import admission

    events: list[str] = []
    store = _StubStore()

    @contextmanager
    def hold(
        owner: Any, host: str, footprint: admission.Footprint, holder: str
    ) -> Iterator[None]:
        assert owner is store and host == admission.local_host()
        assert footprint.wall_s == quota_probe.HOP_TIMEOUT_S
        assert footprint.cpu_milli > 0 and footprint.mem_mb > 0
        events.append("request")
        if refuse:
            raise admission.Refused("no capacity")
        try:
            yield
        finally:
            events.append("release")

    def launch(cmd: list[str], **kwargs: Any) -> Any:
        events.append("launch")
        assert cmd == quota_probe.hop_command("reader", vendor=vendor)
        assert kwargs["timeout"] == quota_probe.HOP_TIMEOUT_S
        assert kwargs["cwd"] == "/" and kwargs["stdin"] == subprocess.DEVNULL
        assert "PRECIS_DATABASE_URL" not in kwargs["env"]
        return SimpleNamespace(
            returncode=0, stdout=json.dumps([{"vendor": vendor}]).encode()
        )

    monkeypatch.setattr(admission, "hold", hold)
    monkeypatch.setattr(subprocess, "run", launch)
    result = quota_probe._run_vendor_hop(store, "reader", vendor=vendor)  # type: ignore[arg-type]
    assert events == (["request"] if refuse else ["request", "launch", "release"])
    assert result == ([] if refuse else [{"vendor": vendor}])


def test_codex_hop_command_shape_and_strictly_newer_wins_across_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fixed hop omits -D, reports rollout timestamp, and blocks stale hosts from overwriting."""
    cmd = quota_probe.hop_command(
        "alice", python_executable="/opt/venv/bin/python", sudo_bin="/usr/bin/sudo"
    )
    assert cmd == [
        "/usr/bin/sudo",
        "-n",
        "-H",
        "-u",
        "alice",
        "--",
        "/opt/venv/bin/python",
        "-m",
        "precis.load.collect",
        "--vendor",
        "codex",
    ]
    assert "-D" not in cmd

    with pytest.raises(ValueError, match="invalid run_as"):
        quota_probe.hop_command("root")
    with pytest.raises(ValueError, match="invalid run_as"):
        quota_probe.hop_command("bad;user")

    quota_probe._LAST_RUN.clear()
    grant = json.dumps(
        {
            "host-a": {"vendors": ["codex"], "run_as": {"codex": "alice"}},
            "host-b": {"vendors": ["codex"], "run_as": {"codex": "coder"}},
        }
    )
    store = _StubStore(grant)
    monkeypatch.setattr(quota_probe, "record_pool_report", _make_recorder(store))

    newer_ts = NOW - timedelta(minutes=2)
    older_ts = NOW - timedelta(hours=3)
    reset_iso = (NOW + timedelta(days=6)).isoformat()

    hop_calls: list[str] = []

    def _hop_fresh(acct: str) -> list[dict[str, Any]]:
        hop_calls.append(acct)
        return [
            {
                "vendor": "codex",
                "window": "week",
                "percent_left": 94.0,
                "resets_at": reset_iso,
                "measured_at": newer_ts.isoformat(),
                "source": "codex rollout",
                "reason": None,
            },
            {
                # Missing measured_at must be skipped (never stamped with `now`)
                "vendor": "codex",
                "window": "5h",
                "percent_left": 99.0,
                "resets_at": reset_iso,
                "measured_at": None,
                "source": "codex rollout",
                "reason": None,
            },
        ]

    def _hop_stale(acct: str) -> list[dict[str, Any]]:
        hop_calls.append(acct)
        return [
            {
                "vendor": "codex",
                "window": "week",
                "percent_left": 98.0,
                "resets_at": reset_iso,
                "measured_at": older_ts.isoformat(),
                "source": "codex rollout",
                "reason": None,
            }
        ]

    # Host A reports fresher rollout (94% at newer_ts)
    res_a = quota_probe.run_quota_probe_pass(
        store,  # type: ignore[arg-type]
        once=True,
        now=NOW,
        host="host-a",
        codex_hop_runner=_hop_fresh,
    )
    assert res_a.ok == 1
    assert hop_calls == ["alice"]
    assert store.reports["llm:codex:weekly"][0] == newer_ts
    assert store.reports["llm:codex:weekly"][1] == pytest.approx(94.0)
    assert "llm:codex:5h" not in store.reports  # undated reading refused

    # Host B runs LATER in wall time (NOW + 5m) with an OLDER rollout (98% at older_ts)
    res_b = quota_probe.run_quota_probe_pass(
        store,  # type: ignore[arg-type]
        once=True,
        now=NOW + timedelta(minutes=5),
        host="host-b",
        codex_hop_runner=_hop_stale,
    )
    assert res_b.ok == 1
    assert hop_calls == ["alice", "coder"]
    # Strictly-newer-wins kept host-a's 94% reading intact!
    assert store.reports["llm:codex:weekly"][0] == newer_ts
    assert store.reports["llm:codex:weekly"][1] == pytest.approx(94.0)


def test_grant_validation_withdrawal_and_collect_cli(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grant parsing rejects root/unknown vendors, withdrawal stops write, collect CLI emits JSON."""
    assert quota_probe.parse_host_grant(None, "host-a") is None
    assert quota_probe.parse_host_grant("{bad", "host-a") is None
    invalid_run_as: tuple[object, ...] = (
        False,
        [],
        {"kimi": "alice"},
        {"codex": "alice"},
    )
    for bad in invalid_run_as:
        raw = json.dumps({"host-a": {"vendors": ["kimi"], "run_as": bad}})
        assert quota_probe.parse_host_grant(raw, "host-a") is None
    assert (
        quota_probe.parse_host_grant(
            json.dumps({"host-a": {"vendors": ["bogus"]}}), "host-a"
        )
        is None
    )
    assert (
        quota_probe.parse_host_grant(
            json.dumps({"host-a": {"vendors": ["agy"], "run_as": {"agy": "alice"}}}),
            "host-a",
        )
        is not None
    )
    assert (
        quota_probe.parse_host_grant(
            json.dumps({"host-a": {"vendors": ["codex"], "run_as": {"codex": "root"}}}),
            "host-a",
        )
        is None
    )

    # Revoking grant mid-probe prevents write
    quota_probe._LAST_RUN.clear()
    store = _StubStore(
        json.dumps({"host-a": {"vendors": ["codex"], "run_as": {"codex": "alice"}}})
    )
    monkeypatch.setattr(quota_probe, "record_pool_report", _make_recorder(store))

    def _revoke_during_hop(_acct: str) -> list[dict[str, Any]]:
        store.grant_json = "{}"
        return [
            {
                "vendor": "codex",
                "window": "week",
                "percent_left": 90.0,
                "resets_at": None,
                "measured_at": NOW.isoformat(),
                "source": "codex rollout",
                "reason": None,
            }
        ]

    res = quota_probe.run_quota_probe_pass(
        store,  # type: ignore[arg-type]
        once=True,
        now=NOW,
        host="host-a",
        codex_hop_runner=_revoke_during_hop,
    )
    assert res.claimed == 1 and res.ok == 0
    assert store.reports == {}

    # collect.main --vendor codex and --vendor agy emit JSON list
    assert VENDORS == ("agy", "codex", "kimi")
    monkeypatch.setattr(
        "precis_load.collect.collect_probe_readings",
        lambda vs: [{"vendor": vs[0], "window": "week", "percent_left": 91.0}],
    )
    assert collect_main(["--vendor", "codex"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == [{"vendor": "codex", "window": "week", "percent_left": 91.0}]
    assert collect_main(["--vendor", "agy"]) == 0
    out_agy = json.loads(capsys.readouterr().out)
    assert out_agy == [{"vendor": "agy", "window": "week", "percent_left": 91.0}]
    with pytest.raises(ValueError, match="unknown vendor"):
        collect_probe_readings(("bogus",), now=NOW)


def test_agy_hop_command_and_pass_records_all_four_pools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AGY hop builds the fixed --vendor agy command and records all four pools."""
    cmd = quota_probe.hop_command(
        "alice",
        vendor="agy",
        python_executable="/opt/venv/bin/python",
        sudo_bin="/usr/bin/sudo",
    )
    assert cmd == [
        "/usr/bin/sudo",
        "-n",
        "-H",
        "-u",
        "alice",
        "--",
        "/opt/venv/bin/python",
        "-m",
        "precis.load.collect",
        "--vendor",
        "agy",
    ]
    with pytest.raises(ValueError, match="invalid hop vendor"):
        quota_probe.hop_command("alice", vendor="kimi")

    quota_probe._LAST_RUN.clear()
    grant = json.dumps({"host-a": {"vendors": ["agy"], "run_as": {"agy": "alice"}}})
    store = _StubStore(grant)
    monkeypatch.setattr(quota_probe, "record_pool_report", _make_recorder(store))
    reset_5h = (NOW + timedelta(hours=3)).isoformat()
    reset_wk = (NOW + timedelta(days=5)).isoformat()

    def _agy_hop(acct: str) -> list[dict[str, Any]]:
        assert acct == "alice"
        return [
            {
                "vendor": "agy",
                "window": "gemini-weekly",
                "percent_left": 97.0,
                "resets_at": reset_wk,
                "measured_at": NOW.isoformat(),
                "source": "agy usage --json",
                "reason": None,
            },
            {
                "vendor": "agy",
                "window": "gemini-5h",
                "percent_left": 99.0,
                "resets_at": reset_5h,
                "measured_at": NOW.isoformat(),
                "source": "agy usage --json",
                "reason": None,
            },
            {
                "vendor": "agy",
                "window": "3p-weekly",
                "percent_left": 86.0,
                "resets_at": reset_wk,
                "measured_at": NOW.isoformat(),
                "source": "agy usage --json",
                "reason": None,
            },
            {
                "vendor": "agy",
                "window": "3p-5h",
                "percent_left": 100.0,
                "resets_at": None,
                "measured_at": NOW.isoformat(),
                "source": "agy usage --json",
                "reason": None,
            },
        ]

    res = quota_probe.run_quota_probe_pass(
        store,  # type: ignore[arg-type]
        once=True,
        now=NOW,
        host="host-a",
        agy_hop_runner=_agy_hop,
    )
    assert res.ok == 1
    assert store.reports["llm:agy:geminiweekly"][1] == pytest.approx(97.0)
    assert store.reports["llm:agy:gemini5h"][1] == pytest.approx(99.0)
    assert store.reports["llm:agy:3pweekly"][1] == pytest.approx(86.0)
    assert store.reports["llm:agy:3p5h"][1] == pytest.approx(100.0)


def test_python_m_precis_web_load_has_no_runpy_warning() -> None:
    """Running python -m precis.web.load --help emits zero RuntimeWarning."""
    proc = subprocess.run(
        [
            sys.executable,
            "-W",
            "error::RuntimeWarning",
            "-m",
            "precis.web.load",
            "--help",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    # When mcp_dispatch_web is absent, ModuleNotFoundError is fine; RuntimeWarning must NEVER occur.
    assert "RuntimeWarning" not in proc.stderr
    assert "found in sys.modules after import of package" not in proc.stderr
