"""Kimi: no machine-readable plan figure. ``kimi -p`` is forbidden (me543832)."""

from __future__ import annotations

from datetime import datetime

from precis.load.readings import WindowReading, unknown

REASON = "plan figure only in the Kimi TUI /usage (me848843)"


class KimiProbe:
    vendor = "kimi"

    def read(self, now: datetime) -> list[WindowReading]:
        return [
            unknown(self.vendor, window, "kimi /usage (TUI only)", REASON)
            for window in ("5h", "month")
        ]
