"""Kimi Code quota probe: API JSON parser with official CLI ``/status`` fallback.

Standard library only, DB-free, no network client imports.
Route 1 (primary): caller injects an ``api_fetcher`` (wired from
:func:`precis.utils.llm.kimi.make_usage_fetcher` when ``KIMI_CODE_API_KEY`` is
available) returning the decoded ``coding/v1/usages`` JSON object.
Route 2 (fallback): drives the installed ``kimi`` CLI in a short-lived PTY
(``/status`` then ``/exit``, ``Session: none``, zero tokens spent) and parses
the ``Plan usage`` ``5h limit`` and ``Monthly limit`` rows. ``kimi -p`` is
never invoked (me543832).
"""

from __future__ import annotations

import fcntl
import math
import os
import pty
import re
import select
import shutil
import signal
import stat
import struct
import subprocess
import termios
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from precis.load.agy import OutputTooLarge, scrubbed_env
from precis.load.readings import WindowReading, reading, unknown

API_SOURCE = "kimi coding/v1/usages"
CLI_SOURCE = "kimi /status"
TIMEOUT_S = 18.0
MAX_PTY_BYTES = 262_144
_CHUNK = 8192

NOT_FOUND = "kimi-not-found"
NOT_ALLOWED = "kimi-executable-refused"
TIMED_OUT = "kimi-timeout"
LAUNCH_FAILED = "kimi-launch-failed"
TOO_LARGE = "kimi-output-too-large"
UNPARSEABLE = "kimi-status-unparseable"
API_FAILED = "kimi-api-failed"
REASON = "no KIMI_CODE_API_KEY and kimi CLI /status unavailable"

ApiFetcher = Callable[[], Mapping[str, Any] | None]
PtyRunner = Callable[..., bytes]

_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]"
)
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*used", re.IGNORECASE)
_RESET_IN_RE = re.compile(r"resets?\s+in\s+((?:\d+\s*[dhms]\s*)+)", re.IGNORECASE)
_UNIT_RE = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _pct_left_from_block(block: Mapping[str, Any]) -> float | None:
    limit = _num(block.get("limit"))
    remaining = _num(block.get("remaining"))
    used = _num(block.get("used"))
    if limit is not None and limit > 0:
        if remaining is not None:
            pct = (remaining / limit) * 100.0
            return max(0.0, min(100.0, pct))
        if used is not None:
            pct = (1.0 - used / limit) * 100.0
            return max(0.0, min(100.0, pct))
    return None


def _is_5h_window(window: Mapping[str, Any]) -> bool:
    dur = _num(window.get("duration"))
    unit = str(window.get("timeUnit") or "").upper()
    if dur is None:
        return False
    if "MINUTE" in unit and abs(dur - 300.0) < 1e-6:
        return True
    if "HOUR" in unit and abs(dur - 5.0) < 1e-6:
        return True
    if "SECOND" in unit and abs(dur - 18000.0) < 1e-6:
        return True
    return False


def parse_usage_json(payload: Any, now: datetime) -> list[WindowReading]:
    """Parse ``coding/v1/usages`` JSON into ``5h`` and ``month`` readings."""
    if not isinstance(payload, Mapping):
        return [unknown("kimi", w, API_SOURCE, API_FAILED) for w in ("5h", "month")]
    found: dict[str, WindowReading] = {}

    limits = payload.get("limits")
    if isinstance(limits, list):
        for item in limits:
            if not isinstance(item, Mapping):
                continue
            win = item.get("window")
            detail = item.get("detail")
            if (
                isinstance(win, Mapping)
                and isinstance(detail, Mapping)
                and _is_5h_window(win)
            ):
                pct = _pct_left_from_block(detail)
                if pct is not None:
                    found["5h"] = reading(
                        "kimi",
                        "5h",
                        left_percent=pct,
                        resets_at=_iso_utc(detail.get("resetTime")),
                        source=API_SOURCE,
                        measured_at=now,
                        now=now,
                    )
                    break

    usage = payload.get("usage")
    if isinstance(usage, Mapping):
        pct = _pct_left_from_block(usage)
        if pct is not None:
            found["month"] = reading(
                "kimi",
                "month",
                left_percent=pct,
                resets_at=_iso_utc(usage.get("resetTime")),
                source=API_SOURCE,
                measured_at=now,
                now=now,
            )

    # Current API reports fractional usage by window. The code-only share
    # is part of the monthly total and cannot stand in for that total.
    usages = payload.get("usages")
    if isinstance(usages, Mapping):
        for key, window in (("limit_month_total", "month"), ("limit_5h", "5h")):
            bucket = usages.get(key)
            if not isinstance(bucket, Mapping):
                continue
            used = _num(bucket.get("used_ratio"))
            if used is None or not 0 <= used <= 1:
                continue
            found[window] = reading(
                "kimi",
                window,
                left_percent=round((1 - used) * 100, 8),
                resets_at=_iso_utc(bucket.get("reset_time")),
                source=API_SOURCE,
                measured_at=now,
                now=now,
            )

    out: list[WindowReading] = []
    for w in ("5h", "month"):
        out.append(found.get(w) or unknown("kimi", w, API_SOURCE, API_FAILED))
    return out


def _parse_reset_delta(line: str) -> timedelta | None:
    m = _RESET_IN_RE.search(line)
    if not m:
        return None
    days = hours = minutes = seconds = 0
    for val_s, unit in _UNIT_RE.findall(m.group(1)):
        val = int(val_s)
        u = unit.lower()
        if u == "d":
            days += val
        elif u == "h":
            hours += val
        elif u == "m":
            minutes += val
        elif u == "s":
            seconds += val
    total = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    return total if total.total_seconds() > 0 else None


def parse_status_text(text: str, now: datetime) -> list[WindowReading]:
    """Parse ANSI-stripped ``kimi`` TUI ``/status`` output into readings."""
    clean = _ANSI_RE.sub("", text)
    found: dict[str, WindowReading] = {}
    for raw_line in clean.splitlines():
        low = raw_line.lower()
        window: str | None = None
        if "5h limit" in low:
            window = "5h"
        elif "monthly limit" in low or "weekly limit" in low:
            window = "month"
        if window is None or window in found:
            continue
        m_pct = _PCT_RE.search(raw_line)
        if not m_pct:
            continue
        used = float(m_pct.group(1))
        if not (math.isfinite(used) and 0.0 <= used <= 100.0):
            continue
        delta = _parse_reset_delta(raw_line)
        resets_at = (now + delta) if delta is not None else None
        found[window] = reading(
            "kimi",
            window,
            used_percent=used,
            resets_at=resets_at,
            source=CLI_SOURCE,
            measured_at=now,
            now=now,
        )
    return [
        found.get(w) or unknown("kimi", w, CLI_SOURCE, UNPARSEABLE)
        for w in ("5h", "month")
    ]


def _allowed(exe: str) -> bool:
    """``exe`` is named ``kimi`` and resolves to a regular executable file."""
    path = Path(exe)
    if path.name != "kimi" or not path.is_absolute():
        return False
    try:
        target = path.resolve(strict=True)
        mode = target.stat().st_mode
    except (OSError, RuntimeError):
        return False
    return stat.S_ISREG(mode) and os.access(target, os.X_OK)


def _find_kimi(which: Callable[[str], str | None]) -> str | None:
    exe = which("kimi")
    if exe or which is not shutil.which:
        return exe
    candidate = Path.home() / ".kimi-code" / "bin" / "kimi"
    return str(candidate) if candidate.exists() else None


def _run_pty_status(
    exe: str, *, env: dict[str, str], timeout: float, max_bytes: int
) -> bytes:
    """Run ``kimi`` in a short-lived PTY, request ``/status``, then ``/exit``."""
    pty_env = {**env, "TERM": "xterm-256color", "COLUMNS": "120", "LINES": "40"}
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
    except OSError:
        pass
    try:
        proc = subprocess.Popen(
            [exe],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=str(Path.home()),
            env=pty_env,
            close_fds=True,
            start_new_session=True,
        )
    except BaseException:
        os.close(slave)
        os.close(master)
        raise
    os.close(slave)

    buf = bytearray()
    t0 = time.monotonic()
    deadline = t0 + timeout
    dismissed_update = False
    sent_status = False
    sent_exit = False
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired([exe], timeout)
            ready, _, _ = select.select([master], [], [], min(0.2, left))
            if ready:
                try:
                    chunk = os.read(master, _CHUNK)
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise OutputTooLarge
            text = _ANSI_RE.sub("", buf.decode("utf-8", errors="replace"))
            if "Trust this" in text:
                break
            if not dismissed_update and (
                "Update Available" in text or "Esc continue" in text
            ):
                os.write(master, b"\x1b")
                dismissed_update = True
                time.sleep(0.3)
                continue
            if not sent_status and "│ >" in text:
                os.write(master, b"/status")
                time.sleep(0.25)
                os.write(master, b"\r")
                sent_status = True
            if (
                sent_status
                and not sent_exit
                and "Plan usage" in text
                and ("Monthly limit" in text or "Weekly limit" in text)
                and "used" in text
            ):
                time.sleep(0.25)
                os.write(master, b"/exit\r")
                sent_exit = True
                time.sleep(0.25)
                break
            if proc.poll() is not None:
                break
    finally:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        try:
            os.close(master)
        except OSError:
            pass
    return bytes(buf)


def _has_number(readings: list[WindowReading]) -> bool:
    return any(r.percent_left is not None for r in readings)


class KimiProbe:
    vendor = "kimi"

    def __init__(
        self,
        *,
        api_fetcher: ApiFetcher | None = None,
        which: Callable[[str], str | None] = shutil.which,
        runner: PtyRunner = _run_pty_status,
        env: Mapping[str, str] | None = None,
        timeout: float = TIMEOUT_S,
        max_bytes: int = MAX_PTY_BYTES,
    ) -> None:
        self._api_fetcher = api_fetcher
        self._which = which
        self._runner = runner
        self._env = env
        self._timeout = timeout
        self._max_bytes = max_bytes

    def _unknown(self, source: str, reason: str) -> list[WindowReading]:
        return [unknown(self.vendor, w, source, reason) for w in ("5h", "month")]

    def _read_cli(self, now: datetime) -> list[WindowReading]:
        exe = _find_kimi(self._which)
        if not exe:
            return self._unknown(CLI_SOURCE, NOT_FOUND)
        if not _allowed(exe):
            return self._unknown(CLI_SOURCE, NOT_ALLOWED)
        try:
            raw = self._runner(
                exe,
                env=scrubbed_env(self._env),
                timeout=self._timeout,
                max_bytes=self._max_bytes,
            )
        except subprocess.TimeoutExpired:
            return self._unknown(CLI_SOURCE, TIMED_OUT)
        except OutputTooLarge:
            return self._unknown(CLI_SOURCE, TOO_LARGE)
        except OSError:
            return self._unknown(CLI_SOURCE, LAUNCH_FAILED)
        return parse_status_text(raw.decode("utf-8", errors="replace"), now)

    def read(self, now: datetime) -> list[WindowReading]:
        if self._api_fetcher is not None:
            try:
                payload = self._api_fetcher()
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                payload = None
            if payload is not None:
                got = parse_usage_json(payload, now)
                if _has_number(got):
                    return got
        return self._read_cli(now)


__all__ = [
    "API_FAILED",
    "API_SOURCE",
    "CLI_SOURCE",
    "LAUNCH_FAILED",
    "MAX_PTY_BYTES",
    "NOT_ALLOWED",
    "NOT_FOUND",
    "REASON",
    "TIMED_OUT",
    "TIMEOUT_S",
    "TOO_LARGE",
    "UNPARSEABLE",
    "KimiProbe",
    "parse_status_text",
    "parse_usage_json",
]
