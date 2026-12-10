"""Devin: no usage command or file; the figure exists only in the interactive /usage."""

from __future__ import annotations

from datetime import datetime

from precis.load.readings import WindowReading, unknown

REASON = "no usage command or file; interactive /usage only (me573300)"


class DevinProbe:
    vendor = "devin"

    def read(self, now: datetime) -> list[WindowReading]:
        return [unknown(self.vendor, "week", "devin /usage (interactive only)", REASON)]
