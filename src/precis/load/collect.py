"""Run the host-local probes and return JSON-safe readings. Standard library only.

The DB-free core the ``quota_probe`` job calls (me8892397 layer 1): no store,
no psycopg, no web layer. Every returned dict has a vendor, a window, a finite
``percent_left`` in 0..100 or ``None``, UTC ISO-8601 timestamps and, when
there is no number, a fixed reason code. A probe that raises turns into one
``probe-raised`` reading per vendor; nothing it carried is echoed.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from precis.load.readings import ProbeUnavailable, QuotaProbe, WindowReading

#: The vendors a host probes for itself; Claude stays application-side.
VENDORS = ("agy", "codex", "kimi")
PROBE_RAISED = "probe-raised"


def _default_probes() -> dict[str, QuotaProbe]:
    from precis.load.agy import AgyProbe
    from precis.load.codex import CodexProbe
    from precis.load.kimi import KimiProbe

    return {"agy": AgyProbe(), "codex": CodexProbe(), "kimi": KimiProbe()}


def _stamp(value: datetime | None) -> str | None:
    if value is None or value.utcoffset() is None:
        return None
    return value.astimezone(UTC).isoformat()


def _as_dict(r: WindowReading) -> dict[str, Any]:
    pct = r.percent_left
    if pct is not None and not (math.isfinite(pct) and 0.0 <= pct <= 100.0):
        pct = None
    return {
        "vendor": r.vendor,
        "window": r.window,
        "percent_left": pct,
        "resets_at": _stamp(r.resets_at),
        "measured_at": _stamp(r.measured_at),
        "source": r.source,
        "reason": r.reason if pct is None else None,
    }


def collect_probe_readings(
    vendors: Iterable[str],
    *,
    now: datetime | None = None,
    probes: Mapping[str, QuotaProbe] | None = None,
) -> list[dict[str, Any]]:
    """Readings for ``vendors`` (each one of :data:`VENDORS`), in that order.

    ``probes`` replaces the default vendor -> probe map (tests). An unknown
    vendor raises ``ValueError``: the caller validated its params.
    """
    now = now or datetime.now(UTC)
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    wanted: Sequence[str] = tuple(vendors)
    if unknown := sorted(set(wanted) - set(VENDORS)):
        raise ValueError(f"unknown vendor(s): {', '.join(unknown)}")
    table = _default_probes() if probes is None else probes
    out: list[dict[str, Any]] = []
    for vendor in wanted:
        try:
            found = table[vendor].read(now)
        except (
            ProbeUnavailable,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            LookupError,
            RuntimeError,
        ):  # typed probe boundary: never echo exception text or credentials
            found = [
                WindowReading(vendor, "?", None, None, "probe", None, PROBE_RAISED)
            ]
        out += [_as_dict(r) for r in found if r.vendor == vendor]
    return out


__all__ = ["PROBE_RAISED", "VENDORS", "collect_probe_readings"]
