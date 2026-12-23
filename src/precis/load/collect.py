"""Run host-local quota probes and return JSON-safe readings (stdlib only).

DB-free core invoked by ``precis.workers.quota_probe`` and by the fixed
read-only hop command ``python -m precis.load.collect --vendor codex``.
Every returned dict has ``vendor``, ``window``, a finite ``percent_left``
in ``0..100`` or ``None``, UTC ISO-8601 ``resets_at`` and ``measured_at``,
``source``, and a fixed ``reason`` code when unmeasured. Never echoes raw
paths, stdout, or credentials.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from precis.load.readings import ProbeUnavailable, QuotaProbe, WindowReading

#: Vendors supported by the lean quota collector.
VENDORS = ("codex", "kimi")
PROBE_RAISED = "probe-raised"


def _no_which(_name: str) -> str | None:
    return None


def _default_probes(
    *,
    kimi_fetcher: Callable[[], Mapping[str, Any] | None] | None = None,
    disable_kimi_cli: bool = False,
) -> dict[str, QuotaProbe]:
    from precis.load.codex import CodexProbe
    from precis.load.kimi import KimiProbe

    kimi = (
        KimiProbe(api_fetcher=kimi_fetcher, which=_no_which)
        if disable_kimi_cli
        else KimiProbe(api_fetcher=kimi_fetcher)
    )
    return {"codex": CodexProbe(), "kimi": kimi}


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
    kimi_fetcher: Callable[[], Mapping[str, Any] | None] | None = None,
    disable_kimi_cli: bool = False,
) -> list[dict[str, Any]]:
    """Collect readings for *vendors* (subset of :data:`VENDORS`) in order."""
    now = now or datetime.now(UTC)
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    wanted: Sequence[str] = tuple(vendors)
    if unknown := sorted(set(wanted) - set(VENDORS)):
        raise ValueError(f"unknown vendor(s): {', '.join(unknown)}")
    table = (
        _default_probes(kimi_fetcher=kimi_fetcher, disable_kimi_cli=disable_kimi_cli)
        if probes is None
        else probes
    )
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
        ):
            found = [
                WindowReading(vendor, "?", None, None, "probe", None, PROBE_RAISED)
            ]
        out += [_as_dict(r) for r in found if r.vendor == vendor]
    return out


def main(argv: Sequence[str] | None = None) -> int:
    """Fixed read-only entry point for cross-account Codex rollout reading."""
    parser = argparse.ArgumentParser(
        prog="python -m precis.load.collect",
        description="Emit sanitized host-local quota probe readings as JSON.",
    )
    parser.add_argument(
        "--vendor",
        choices=("codex",),
        required=True,
        help="Vendor to read locally (read-only).",
    )
    args = parser.parse_args(argv)
    readings = collect_probe_readings((args.vendor,))
    sys.stdout.write(json.dumps(readings, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

__all__ = ["PROBE_RAISED", "VENDORS", "collect_probe_readings", "main"]
