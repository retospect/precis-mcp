"""Claude: the snapshot ``workers.quota_check`` stores, never a ``claude -p`` call."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import psycopg
from precis_load.readings import WindowReading, reading, to_utc, unknown

SOURCE = "claude_quota_snapshot"
#: Snapshot window key -> the window name this view prints.
WINDOWS = (("five_hour", "5h"), ("seven_day", "7d"), ("seven_day_fable", "fable"))


class ClaudeProbe:
    vendor = "claude"

    def __init__(self, store: Any | None) -> None:
        self._store = store

    def _fail(self, reason: str) -> list[WindowReading]:
        return [unknown(self.vendor, name, SOURCE, reason) for _, name in WINDOWS]

    def read(self, now: datetime) -> list[WindowReading]:
        if self._store is None:
            return self._fail("no database")
        try:
            row = self._store.read_claude_quota()
        except (psycopg.Error, OSError) as exc:
            return self._fail(f"snapshot read failed ({type(exc).__name__})")
        except (TypeError, ValueError) as exc:
            return self._fail(f"snapshot unavailable ({type(exc).__name__})")
        if row is None:
            return self._fail("no snapshot stored yet")
        if not isinstance(row.data, dict):
            return self._fail("snapshot payload malformed")
        windows = row.data.get("windows")
        windows = windows if isinstance(windows, dict) else {}
        out: list[WindowReading] = []
        for key, name in WINDOWS:
            bucket = windows.get(key)
            if not isinstance(bucket, dict) or bucket.get("used_percentage") is None:
                out.append(
                    unknown(
                        self.vendor,
                        name,
                        SOURCE,
                        f"snapshot has no {key}",
                        measured_at=to_utc(row.ts),
                    )
                )
                continue
            out.append(
                reading(
                    self.vendor,
                    name,
                    used_percent=bucket["used_percentage"],
                    resets_at=bucket.get("resets_at"),
                    source=SOURCE,
                    measured_at=to_utc(row.ts),
                    now=now,
                )
            )
        return out
