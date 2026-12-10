"""The probe interface: one Protocol, one reading type that refuses bad values.

Every external figure enters through two doors only: :func:`reading` (a vendor
number plus its reset time, parsed from raw input) and :func:`unknown` (no
number, a reason). :class:`WindowReading` itself refuses a malformed value, so
nothing downstream (pacing, ``--record``, JSON) ever sees a boolean, NaN, an
out-of-range percentage or a naive timestamp.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol


def finite_float(value: object) -> float | None:
    """A finite ``float`` from a raw int or float; booleans, strings, NaN,
    infinity and overflowing integers return ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def is_real(value: object) -> bool:
    """A finite int or float; booleans, strings, NaN, infinity and overflowing
    integers are not."""
    return finite_float(value) is not None


class ProbeUnavailable(Exception):
    """Explicit failure raised by a probe when its source is unavailable.

    :func:`~precis.load.view.collect` turns this into one failed-closed
    ``unknown`` reading; programming errors (``AttributeError``,
    ``TypeError``, ``KeyError``, ...) do not inherit from it and propagate.
    """


@dataclass(frozen=True, slots=True)
class WindowReading:
    """One vendor quota window as one probe saw it.

    ``window`` is the vendor's own window name (``5h``, ``week``, ``month``).
    ``percent_left`` is a finite 0..100 number, or ``None`` with ``reason``
    saying why. ``resets_at`` and ``measured_at`` are aware datetimes or
    ``None``. ``source`` says where the number came from. A value outside
    that contract raises ``ValueError``: build one with :func:`reading` or
    :func:`unknown`, which fail closed instead.
    """

    vendor: str
    window: str
    percent_left: float | None
    resets_at: datetime | None
    source: str
    measured_at: datetime | None
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.percent_left is not None:
            pct = finite_float(self.percent_left)
            if pct is None or not 0.0 <= pct <= 100.0:
                raise ValueError(f"percent_left {self.percent_left!r} is not 0..100")
        for stamp in (self.resets_at, self.measured_at):
            if stamp is not None and stamp.tzinfo is None:
                raise ValueError("reading timestamps must be timezone-aware")


class QuotaProbe(Protocol):
    """One vendor behind one method. A probe never raises and never guesses."""

    vendor: str

    def read(self, now: datetime) -> list[WindowReading]: ...


def unknown(
    vendor: str, window: str, source: str, reason: str, **kw: datetime | None
) -> WindowReading:
    """A failed-closed reading: no number, the plain cause."""
    return WindowReading(
        vendor,
        window,
        None,
        kw.get("resets_at"),
        source,
        kw.get("measured_at"),
        reason,
    )


def reading(
    vendor: str,
    window: str,
    *,
    used_percent: object = None,
    left_percent: object = None,
    left_fraction: object = None,
    resets_at: object = None,
    source: str,
    measured_at: datetime | None,
    now: datetime,
) -> WindowReading:
    """Parse one raw vendor window into a reading, or fail closed.

    Everything vendor-supplied arrives here raw and is checked before any
    arithmetic: the percentage must be a finite number in 0..100 (booleans,
    strings, NaN and out-of-range values are refused, never clamped). A reset
    time may be absent (``None``) but not malformed: a present value that does
    not parse refuses the window, since the writer would otherwise keep the
    ledger's old reset beside new usage. A reset at or before ``now`` ends the
    window whatever the source's own timestamp says (the reactive Claude
    budget reader does the same), so the figure reads unknown.
    """
    is_left = left_fraction is not None or left_percent is not None
    if left_fraction is not None:
        # A 0..1 fraction is range-checked as such before it becomes a percent.
        frac = finite_float(left_fraction)
        value = frac * 100.0 if frac is not None and 0.0 <= frac <= 1.0 else None
    elif left_percent is not None:
        value = finite_float(left_percent)
    else:
        value = finite_float(used_percent)
    reset = to_utc(resets_at)
    if value is None or not 0.0 <= value <= 100.0:
        return unknown(
            vendor,
            window,
            source,
            "percentage missing or out of range",
            resets_at=reset,
            measured_at=measured_at,
        )
    if resets_at is not None and reset is None:
        return unknown(
            vendor,
            window,
            source,
            "reset time present but not valid",
            measured_at=measured_at,
        )
    if reset is not None and reset <= now:
        return unknown(
            vendor,
            window,
            source,
            f"window ended {reset:%Y-%m-%d %H:%M}Z; no newer report",
            measured_at=measured_at,
        )
    left = value if is_left else 100.0 - value
    return WindowReading(vendor, window, left, reset, source, measured_at)


def to_utc(value: object) -> datetime | None:
    """An ISO-8601 string, finite epoch seconds or datetime as an aware UTC
    datetime, else ``None``. Naive input is read as UTC."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, bool):
        return None
    elif isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), UTC)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
