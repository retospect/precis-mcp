"""Codex: the rate limits in the newest rollout file the ``codex`` CLI wrote.

Standard library only. Only ``$CODEX_HOME/sessions/**/rollout-*.jsonl`` is
read, never the CLI's login file. The scan is bounded (entries, depth, bytes
read per file) and never follows symlinks, so a pathological tree cannot hang
or exhaust a worker. Every failure reason is a fixed code.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from precis.load.readings import WindowReading, finite_float, reading, to_utc, unknown

SOURCE = "codex rollout"
#: Bytes read per step while scanning a rollout backwards.
_CHUNK = 1_000_000
#: Directory entries visited under ``sessions`` before the scan gives up.
MAX_SCAN_FILES = 20_000
#: Directory levels below ``sessions`` (``YYYY/MM/DD`` is 3).
MAX_SCAN_DEPTH = 6
#: Bytes read backwards from a rollout's end looking for the last event.
MAX_FILE_BYTES = 32 * 1024 * 1024

NO_ROLLOUT = "codex-no-rollout"
SCAN_LIMIT = "codex-scan-limit"
READ_FAILED = "codex-read-failed"
NO_EVENT = "codex-no-token-count"
NO_LIMITS = "codex-no-rate-limits"
NO_WINDOW = "codex-no-window"
REASONS = frozenset(
    {NO_ROLLOUT, SCAN_LIMIT, READ_FAILED, NO_EVENT, NO_LIMITS, NO_WINDOW}
)


class ScanLimit(Exception):
    """The sessions tree holds more entries than :data:`MAX_SCAN_FILES`."""


#: The window lengths with a pool: exact minutes -> the window name.
_WINDOWS: dict[float, str] = {300: "5h", 10_080: "week"}


def _window_name(minutes: object) -> str:
    """The vendor window for a length in minutes. Only the two supported
    lengths get a name that can reach a pool; any other positive length keeps
    its own ``<n>m`` name (unmapped), anything else is ``?``."""
    value = finite_float(minutes)
    if value is None or value <= 0:
        return "?"
    return _WINDOWS.get(value, f"{value:g}m")


def _token_count(raw: bytes) -> tuple[bool, dict[str, Any] | None, datetime | None]:
    """``(is a token_count event, its rate_limits dict or None, event time or None)``."""
    if b"token_count" not in raw:
        return False, None, None
    try:
        d = json.loads(raw)
    except ValueError:
        return False, None, None
    if not isinstance(d, dict):
        return False, None, None
    pl = d.get("payload")
    if d.get("type") != "event_msg" or not isinstance(pl, dict):
        return False, None, None
    if pl.get("type") != "token_count":
        return False, None, None
    rl = pl.get("rate_limits")
    return True, rl if isinstance(rl, dict) else None, to_utc(d.get("timestamp"))


def _last_limits(path: Path) -> tuple[bool, dict[str, Any] | None, datetime | None]:
    """The last ``token_count`` event: ``(found, rate_limits or None, event time or None)``.

    Scans backwards in bounded chunks, so one huge response after the event
    cannot hide it, but never more than :data:`MAX_FILE_BYTES` from the end.
    """
    with path.open("rb") as f:
        pos = f.seek(0, os.SEEK_END)
        floor = max(pos - MAX_FILE_BYTES, 0)
        carry = b""
        while pos > floor:
            step = min(_CHUNK, pos - floor)
            pos -= step
            f.seek(pos)
            lines = (f.read(step) + carry).split(b"\n")
            # Without the start of the file the first piece may be partial.
            carry, whole = (lines[0], lines[1:]) if pos > 0 else (b"", lines)
            for raw in reversed(whole):
                found, limits, event_ts = _token_count(raw)
                if found:
                    return True, limits, event_ts
    return False, None, None


def newest_rollout(root: Path) -> Path | None:
    """The most recently modified ``rollout-*.jsonl`` under ``root``.

    Walks at most :data:`MAX_SCAN_DEPTH` levels and :data:`MAX_SCAN_FILES`
    entries without following symlinks; raises :class:`ScanLimit` past the
    entry cap (a partial walk cannot name the newest file).
    """
    best: tuple[float, str] | None = None
    stack: list[tuple[str, int]] = [(str(root), 0)]
    visited = 0
    while stack:
        folder, depth = stack.pop()
        with os.scandir(folder) as entries:
            for entry in entries:
                visited += 1
                if visited > MAX_SCAN_FILES:
                    raise ScanLimit
                if entry.is_dir(follow_symlinks=False):
                    if depth < MAX_SCAN_DEPTH:
                        stack.append((entry.path, depth + 1))
                elif (
                    entry.name.startswith("rollout-")
                    and entry.name.endswith(".jsonl")
                    and entry.is_file(follow_symlinks=False)
                ):
                    mtime = entry.stat(follow_symlinks=False).st_mtime
                    if best is None or mtime > best[0]:
                        best = (mtime, entry.path)
    return Path(best[1]) if best else None


class CodexProbe:
    vendor = "codex"

    def __init__(self, home: Path | None = None) -> None:
        self._home = home or Path(
            os.environ.get("CODEX_HOME") or Path.home() / ".codex"
        )

    def _fail(self, reason: str) -> list[WindowReading]:
        return [
            unknown(self.vendor, window, SOURCE, reason) for window in ("5h", "week")
        ]

    def read(self, now: datetime) -> list[WindowReading]:
        root = self._home / "sessions"
        try:
            # The newest rollout is the source: an older session's limits are
            # not this account's present window.
            path = newest_rollout(root) if root.is_dir() else None
            if path is None:
                return self._fail(NO_ROLLOUT)
            found, limits, measured_at = _last_limits(path)
        except ScanLimit:
            return self._fail(SCAN_LIMIT)
        except OSError:  # a probe never raises
            return self._fail(READ_FAILED)
        if not found:
            return self._fail(NO_EVENT)
        if limits is None:
            return self._fail(NO_LIMITS)
        out = [
            reading(
                self.vendor,
                _window_name(w.get("window_minutes")),
                used_percent=w.get("used_percent"),
                resets_at=w.get("resets_at"),
                source=SOURCE,
                measured_at=measured_at,
                now=now,
            )
            for slot in ("primary", "secondary")
            if isinstance(w := limits.get(slot), dict)
        ]
        return out or self._fail(NO_WINDOW)
