"""Worker ceiling from the container memory limit (gr788515)."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from tests import _worker_budget as wb

GIB = 1024**3


def test_24g_gate_fits_four_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(wb.WORKER_BUDGET_ENV, raising=False)
    assert wb.max_workers(24 * GIB) == 4


def test_no_limit_means_no_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(wb.WORKER_BUDGET_ENV, raising=False)
    assert wb.max_workers(None) is None


def test_tiny_limit_keeps_one_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(wb.WORKER_BUDGET_ENV, raising=False)
    assert wb.max_workers(GIB) == 1


def test_budget_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(wb.WORKER_BUDGET_ENV, "4096")
    assert wb.max_workers(24 * GIB) == 6


def test_rss_ignores_builtin_open_mock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    statm = tmp_path / "statm"
    statm.write_text("1024 512 0 0 0 0 0\n", encoding="ascii")
    monkeypatch.setattr(wb, "_PROC_STATM", statm)

    def fake_open(path: str, *_args: object, **_kwargs: object) -> None:
        raise KeyError(path)

    with monkeypatch.context() as patch:
        patch.setattr("builtins.open", fake_open)
        assert wb.rss_mb() == 512 * os.sysconf("SC_PAGE_SIZE") / 1024**2


def test_alarm_is_throttled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(wb.RSS_ALARM_ENV, "100")
    monkeypatch.setattr(wb, "rss_mb", lambda: 512.0)
    assert wb.rss_alarm(None) == 512.0
    assert wb.rss_alarm(512.0) is None
    monkeypatch.setattr(wb, "rss_mb", lambda: 1536.0)
    assert wb.rss_alarm(512.0) == 1536.0
    monkeypatch.setenv(wb.RSS_ALARM_ENV, "0")
    assert wb.rss_alarm(None) is None


def test_rss_mb_reads_past_patched_open_and_sysconf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """rss_mb runs in ``pytest_runtest_teardown`` while the calling test's
    monkeypatches are still live, so a fake ``builtins.open`` or
    ``os.sysconf`` (the thermal-file and darwin-mem probe tests) must not
    break it: a teardown error poisons the run and cascades "previous item
    was not torn down properly" into every later item. This test's own
    teardown re-runs the scenario."""
    before = wb.rss_mb()

    def _fake_open(*_a: object, **_k: object) -> object:
        raise KeyError("/proc/self/statm")

    def _fake_sysconf(name: str) -> int:
        raise ValueError(name)

    monkeypatch.setattr("builtins.open", _fake_open)
    monkeypatch.setattr(wb.os, "sysconf", _fake_sysconf)
    after = wb.rss_mb()
    # Linux: the statm read dodges both fakes and still returns a real
    # number; elsewhere the getrusage peak dodges them too, so both calls
    # either read or both degrade — never a raise.
    assert (after is not None) == (before is not None)


def test_rss_falls_back_to_rusage_only_off_linux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr829790: an absent statm is a platform fact off Linux — read the
    getrusage peak so the macOS legs' alarm can fire — but on Linux it
    can only be a monkeypatch, and a faked probe means "no reading",
    never a peak nobody asked for."""
    monkeypatch.setattr(wb, "_PROC_STATM", Path("/nonexistent-precis-statm"))
    monkeypatch.setattr(wb.sys, "platform", "linux")
    assert wb.rss_mb() is None
    monkeypatch.setattr(wb.sys, "platform", "darwin")
    assert wb.rss_mb() is not None


def test_darwin_fallback_units_and_alarm_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr829790: pin the fallback's numbers, not just that it returns one —
    ``ru_maxrss`` is BYTES on darwin (KiB on the other BSDs) and the
    unset-env default line is ``DARWIN_RSS_ALARM_MB``, so a units slip or
    a moved cutoff fails here instead of passing as any numeric reading.
    """
    monkeypatch.setattr(wb, "_PROC_STATM", Path("/nonexistent-precis-statm"))
    monkeypatch.delenv(wb.RSS_ALARM_ENV, raising=False)
    monkeypatch.setattr(wb.sys, "platform", "darwin")
    monkeypatch.setattr(
        wb.resource,
        "getrusage",
        lambda _who: SimpleNamespace(ru_maxrss=1600 * 1024**2),
    )
    assert wb.rss_mb() == 1600.0
    assert wb.rss_alarm(None) == 1600.0
    monkeypatch.setattr(
        wb.resource,
        "getrusage",
        lambda _who: SimpleNamespace(ru_maxrss=1400 * 1024**2),
    )
    assert wb.rss_alarm(None) is None
    # Off darwin and off linux the peak is KiB, not bytes.
    monkeypatch.setattr(wb.sys, "platform", "freebsd")
    monkeypatch.setattr(
        wb.resource,
        "getrusage",
        lambda _who: SimpleNamespace(ru_maxrss=900 * 1024),
    )
    assert wb.rss_mb() == 900.0


def test_rss_reads_none_when_pagesize_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A patched/absent page-size probe is "no reading", not a raise.

    The r355 gate cascade: a capability-probe test monkeypatched the
    page-size probe to raise ValueError; _record_worker_rss ran at teardown
    before the undo, the raise skipped teardown_exact, and every later item
    errored.
    """

    def getpagesize() -> int:
        raise ValueError("patched")

    monkeypatch.setattr(wb.resource, "getpagesize", getpagesize)
    assert wb.rss_mb() is None
    monkeypatch.setenv(wb.RSS_ALARM_ENV, "100")
    assert wb.rss_alarm(None) is None


def test_teardown_recorder_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever the probe does, teardown telemetry must not propagate."""
    from tests.conftest import _record_worker_rss

    def boom(_last: float | None) -> float | None:
        raise RuntimeError("patched")

    monkeypatch.setattr(wb, "rss_alarm", boom)
    _record_worker_rss(cast(pytest.Item, None))
