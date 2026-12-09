"""One fact: a lane (an ``llm_account``) is out until ``T`` (gr8888343).

Two stores say that a lane cannot serve, and before this module no reader
joined them:

* the pool park — ``external_rate_limits.parked_until`` on an
  ``llm:<account>:<window>`` row, written with its end time and source by
  :func:`precis.utils.llm.accounts.record_pool_failure` (a quota or rate
  window the vendor closed). It ends by itself at ``T``.
* the lane park — ``llm_account.parked_reason`` (``auth:<key>``, a health
  probe's outcome), written by :func:`precis.plans.lanes.park_lane`. It has
  no end time: the ``lane_health`` probe's green result lifts it.

The slice pickers read only the lane park, the router only the pool park,
so a quota-exhausted codex account kept receiving reviews that each failed
in a second and parked for two hours (gr8888343). Every reader now asks
this module: :func:`lane_out` / :func:`lane_out_until` for a derived
:class:`~precis.plans.lanes.Lane` (``Lane.parked`` is
``lane_out(lane) is not None``), :func:`account_out` for an account row
and its pools (the router's gate), :func:`pool_out_until` for one pool
(:func:`~precis.utils.llm.accounts.pacing`, the ``/pools`` view) and
:func:`health_reason` for the lane park's mark (the probe, the views).
``tests/test_lane_out_ratchet.py`` refuses any other attribute read of
``parked_until`` or ``parked_reason`` under ``src/precis``.

A lane is out while its lane park is set (until :data:`OPEN_ENDED`) or
while ANY of its account's pools is parked past ``now`` (until the latest
such park — the lane serves again only once every closed window opened).
No sweeper un-parks a pool: the fact reads ``parked_until > now``.

Stdlib only: :mod:`precis.plans.lanes` imports it at module top and
:mod:`precis.utils.llm.accounts` calls it from ``pacing``; the account and
pool rows are read duck-typed so neither import is needed here.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

#: The end of a lane park that names none (an auth or health park): the
#: probe's green result lifts it, the clock never does.
OPEN_ENDED = datetime.max.replace(tzinfo=UTC)

#: :attr:`LaneOut.source` of a lane (``llm_account``) park.
SOURCE_LANE = "lane"
#: :attr:`LaneOut.source` prefix of a pool park: ``pool:<key>``.
SOURCE_POOL = "pool:"


@dataclass(frozen=True, slots=True)
class LaneOut:
    """Why and until when a lane cannot serve.

    ``until`` is :data:`OPEN_ENDED` for a lane park; ``why`` the lane
    park's mark (``auth:not-logged-in``) or the pool park's
    (``llm:codex:weekly parked (provider)``); ``source`` is
    :data:`SOURCE_LANE` or ``pool:<key>``."""

    until: datetime
    why: str
    source: str

    @property
    def open_ended(self) -> bool:
        """``True`` for a park no clock ends (the lane park)."""
        return self.until == OPEN_ENDED

    def describe(self) -> str:
        """One line for a view or a job event: ``out until <T>Z (<why>)``,
        or ``out (<why>) until the lane health probe clears it``."""
        if self.open_ended:
            return f"out ({self.why}) until the lane health probe clears it"
        return f"out until {self.until:%Y-%m-%dT%H:%M}Z ({self.why})"


def _aware(t: datetime) -> datetime:
    """``t`` in UTC (a naive stamp is UTC already): the views print a
    literal ``Z`` after it."""
    return t.astimezone(UTC) if t.tzinfo is not None else t.replace(tzinfo=UTC)


def _now(now: datetime | None) -> datetime:
    return _aware(now) if now is not None else datetime.now(UTC)


def pool_out_until(pool: Any, now: datetime | None = None) -> datetime | None:
    """The end of ``pool``'s park while it is still ahead of ``now``, else
    ``None`` — the only read of a pool's ``parked_until`` column value."""
    until = getattr(pool, "parked_until", None)
    if not isinstance(until, datetime):
        return None
    until = _aware(until)
    return until if until > _now(now) else None


def health_reason(subject: Any) -> str | None:
    """The lane park's mark (``auth:<key>``) on an account row or a
    :class:`~precis.plans.lanes.Lane`, or ``None`` when the lane is not
    health-parked — the only read of ``parked_reason``."""
    reason = getattr(subject, "parked_reason", None)
    return reason if isinstance(reason, str) and reason else None


def pools_out(
    keys: Iterable[str], pools: Mapping[str, Any], now: datetime | None = None
) -> LaneOut | None:
    """The pool part of the fact: among ``keys`` (an account's pools) the
    latest park still ahead of ``now``, or ``None``. ``pools`` maps a pool
    key to its row (:class:`~precis.utils.llm.accounts.Pool`)."""
    at = _now(now)
    best: tuple[datetime, str, Any] | None = None
    for key in keys:
        row = pools.get(key)
        until = pool_out_until(row, at) if row is not None else None
        if until is not None and (best is None or until > best[0]):
            best = (until, key, row)
    if best is None:
        return None
    until, key, row = best
    source = getattr(row, "source", None)
    why = f"{key} parked" + (f" ({source})" if source else "")
    return LaneOut(until, why, SOURCE_POOL + key)


def _combine(health: str | None, pool: LaneOut | None) -> LaneOut | None:
    if health is not None:
        return LaneOut(OPEN_ENDED, health, SOURCE_LANE)
    return pool


def account_out(
    account: Any, pools: Mapping[str, Any], now: datetime | None = None
) -> LaneOut | None:
    """The fact for an ``llm_account`` row and the pool table (``{key:
    row}``): its lane park, else its latest live pool park."""
    keys = tuple(k for k in (getattr(account, "pools", ()) or ()) if isinstance(k, str))
    return _combine(health_reason(account), pools_out(keys, pools, now))


def lane_out(lane: Any, now: datetime | None = None) -> LaneOut | None:
    """The fact for a derived lane: its lane park, else the pool park
    :func:`~precis.plans.lanes.derive_lanes` captured (``lane.pool_out``)
    while that park is still ahead of ``now`` — it ends by itself."""
    pool = getattr(lane, "pool_out", None)
    if isinstance(pool, LaneOut) and pool.until <= _now(now):
        pool = None
    return _combine(health_reason(lane), pool if isinstance(pool, LaneOut) else None)


def lane_out_until(lane: Any, now: datetime | None = None) -> datetime | None:
    """When the lane serves again: :data:`OPEN_ENDED` for a lane park, the
    pool park's end, or ``None`` when the lane is in."""
    out = lane_out(lane, now)
    return out.until if out is not None else None


__all__ = [
    "OPEN_ENDED",
    "SOURCE_LANE",
    "SOURCE_POOL",
    "LaneOut",
    "account_out",
    "health_reason",
    "lane_out",
    "lane_out_until",
    "pool_out_until",
    "pools_out",
]
