"""Codex: the rate limits in the newest rollout file the ``codex`` CLI wrote.

Parsing follows ``scripts/fleet-report`` (``codex_sessions``, the
``token_count`` branch): the script is not imported and stays unchanged. Only
``$CODEX_HOME/sessions/**/rollout-*.jsonl`` is read, never ``auth.json``.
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

    Scans backwards in bounded chunks to the start of the file, so one huge
    response after the event cannot hide it.
    """
    with path.open("rb") as f:
        pos = f.seek(0, os.SEEK_END)
        carry = b""
        while pos > 0:
            step = min(_CHUNK, pos)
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


class CodexProbe:
    vendor = "codex"

    def __init__(self, home: Path | None = None) -> None:
        self._home = home or Path(
            os.environ.get("CODEX_HOME") or Path.home() / ".codex"
        )

    def _fail(self, reason: str, window: str = "week") -> list[WindowReading]:
        return [unknown(self.vendor, window, SOURCE, reason)]

    def read(self, now: datetime) -> list[WindowReading]:
        try:
            root = self._home / "sessions"
            files = list(root.rglob("rollout-*.jsonl"))
            if not files:
                return self._fail("no codex rollout file found")
            # The newest rollout is the source: an older session's limits are
            # not this account's present window.
            path = max(files, key=lambda p: p.stat().st_mtime)
            found, limits, measured_at = _last_limits(path)
        except OSError as exc:  # a probe never raises
            return self._fail(f"rollout read failed ({type(exc).__name__})")
        if not found:
            return self._fail("newest rollout has no token_count event")
        if limits is None:
            return self._fail("newest rollout's last token_count has no rate_limits")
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
        return out or self._fail("rate_limits holds no window")
