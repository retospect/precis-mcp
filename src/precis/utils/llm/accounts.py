"""The ``llm_account`` / pool ledger, its usage-signal writers and pacing.

Two of the five offering records (memory me568184): **account** (one
credential at one provider under one plan, ``llm_account``) and **pool**
(a rate bucket with a reset rule and explicit scope, a row of
``external_rate_limits`` whose ``provider`` starts with ``llm:``). This
module supplies typed reads, the UPDATE-only usage-signal writers for
existing pools (:func:`record_pool_report`, :func:`record_pool_failure`,
:func:`add_pool_usage`) and :func:`consume_cap`, the one writer here that
inserts rows: a
subscription profile's window cap meters into its own
``llm:<profile>:calls|tokens`` rows, so the cap holds across processes.
The owner-only account write path (which also creates an account's
carrier pool rows) lives in the handler's ``put`` (validation needs
:mod:`precis.todo.guards` and :mod:`precis.secret_status`, which would make
this module import the handler layer if the upsert lived here too).

:func:`pacing` is a pool's read-time state (memory me568188): the target
used fraction is :data:`PACE_TARGET` until :data:`DRAIN_WINDOW` before the
pool's next reset or expiry, then 1.0, and the used fraction against that
target reads ``behind`` / ``on-pace`` / ``ahead`` / ``exhausted`` (or
``unknown``). Nothing is stored: the state derives from the reported
columns, ``parked_until`` and the clock. :func:`precis.budget.breaker.gate_tier`
pauses background claude-OAuth work on an ``ahead`` or ``exhausted``
:data:`CLAUDE_SUB_POOLS` pool, and the router's subscription cap refuses
on its cap rows the same way.

:func:`parse_reset_rule` / :func:`format_reset_rule` / :func:`next_reset`
are the typed reset-rule grammar: ``rolling:<seconds>``;
``calendar:<daily|weekly|monthly>:<anchor>@<IANA tz>`` (``anchor`` is
``HH:MM`` for ``daily``, ``<mon|tue|...>:HH:MM`` for ``weekly``,
``<1-28>:HH:MM`` for ``monthly`` — the day-of-month is capped at 28 so
every month has one); ``expires:<ISO UTC>``. Garbage refuses with
``ValueError``; the handler's ``put`` wraps that into a ``BadInput``.

``pick_lane``, ``ladder`` and ``rate_limit.acquire``/``park``/
``_record_refusal`` read ``external_rate_limits`` exactly as before.
Reporting never changes a pool's unit or reset rule, and older reports
cannot overwrite newer ones.
"""

from __future__ import annotations

import datetime as _dt
import logging
import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from precis_load.policy import (
    DEFAULT_STALE_AFTER_S,
    DRAIN_WINDOW,
    PACE_BAND,
    PACE_TARGET,
    CalendarReset,
    ExpiresReset,
    Pacing,
    Pool,
    ResetRule,
    RollingReset,
    format_reset_rule,
    next_reset,
    pacing,
    parse_reset_rule,
    report_is_stale,
    window_left_pct,
)

from precis import settings

if TYPE_CHECKING:
    from psycopg import Connection

    from precis.store import Store

#: Pool keys this account/pool ledger reads: ``llm:<account>:<window>``,
#: never ``host:`` (the existing per-netloc outbound-policy rows).
POOL_PREFIX = "llm:"
log = logging.getLogger(__name__)

#: The ``<account>`` segment of a pool key — what a capped subscription
#: profile's name must match for :func:`consume_cap` to key its rows.
POOL_ACCOUNT_RE = re.compile(r"[a-z0-9-]+")

#: The axes a subscription profile's window cap meters, one pool row each
#: (``llm:<profile>:calls``, ``llm:<profile>:tokens``).
CAP_AXES: tuple[str, ...] = ("calls", "tokens")

#: The Claude subscription's two pools, the ones the breaker paces
#: background claude-OAuth work on.
CLAUDE_SUB_POOLS: tuple[str, ...] = ("llm:claude-sub:5h", "llm:claude-sub:7d")


@dataclass(frozen=True, slots=True)
class Account:
    """One row of ``llm_account`` — a credential at a provider under a plan."""

    name: str
    vendor: str
    plan: str
    adapter: str
    profile: str | None
    api_key_ref: str | None
    concurrency: int
    task_classes: tuple[str, ...]
    models: tuple[str, ...]
    default_model: str | None
    enabled: bool
    entitlement: dict[str, Any]
    privacy: dict[str, Any]
    promo_expiry: date | None
    pools: tuple[str, ...]
    updated_at: datetime
    #: Preference order for the derived lane table (0283): the LANES seed
    #: held it in tuple position; 100 = unrated.
    lane_rank: int = 100
    #: Lane health (0288, gr588221): ``parked_reason`` set holds the lane
    #: out of dispatch exactly like ``enabled=False`` — a short
    #: ``<class>:<key>`` mark ("auth:not-logged-in") — while ``enabled``
    #: stays the human switch no writer here touches. ``parked_at`` is
    #: the first sighting of the current park; the ``health_*`` pair is
    #: the lane_health probe's last stamp.
    parked_reason: str | None = None
    parked_at: datetime | None = None
    health_checked_at: datetime | None = None
    health_outcome: str | None = None


_ACCOUNT_COLS = (
    "name, vendor, plan, adapter, profile, api_key_ref, concurrency, "
    "task_classes, models, default_model, enabled, entitlement, privacy, "
    "promo_expiry, pools, updated_at, lane_rank, "
    "parked_reason, parked_at, health_checked_at, health_outcome"
)


def _account_from_row(row: tuple[Any, ...]) -> Account:
    return Account(
        name=row[0],
        vendor=row[1],
        plan=row[2],
        adapter=row[3],
        profile=row[4],
        api_key_ref=row[5],
        concurrency=row[6],
        task_classes=tuple(row[7] or ()),
        models=tuple(row[8] or ()),
        default_model=row[9],
        enabled=row[10],
        entitlement=row[11] or {},
        privacy=row[12] or {},
        promo_expiry=row[13],
        pools=tuple(row[14] or ()),
        updated_at=row[15],
        lane_rank=row[16],
        parked_reason=row[17],
        parked_at=row[18],
        health_checked_at=row[19],
        health_outcome=row[20],
    )


def list_accounts(store: Store) -> list[Account]:
    """Every ``llm_account`` row, name-ordered."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"SELECT {_ACCOUNT_COLS} FROM llm_account ORDER BY name"
        ).fetchall()
    return [_account_from_row(r) for r in rows]


def get_account(store: Store, name: str) -> Account | None:
    """The ``llm_account`` row named ``name``, or ``None``."""
    with store.pool.connection() as conn:
        row = conn.execute(
            f"SELECT {_ACCOUNT_COLS} FROM llm_account WHERE name = %s", (name,)
        ).fetchone()
    return _account_from_row(row) if row is not None else None


_POOL_COLS = (
    'provider, capacity, refill_per_sec, tokens, daily_cap, "class", unit, '
    "limit_reported, used_reported, remaining_reported, reported_at, "
    "source, confidence, reset_rule, resets_at, expires_at, parked_until"
)


def pool_stale_after_s(store: Store) -> int:
    """The configured age past which a pool's usage report is stale."""
    value = settings.get_int("llm.pool_stale_after_s", store=store)
    return DEFAULT_STALE_AFTER_S if value is None else value


def _pool_from_row(row: tuple[Any, ...], *, now: datetime, stale_after_s: int) -> Pool:
    return Pool(
        provider=row[0],
        capacity=row[1],
        refill_per_sec=row[2],
        tokens=row[3],
        daily_cap=row[4],
        cls=row[5],
        unit=row[6],
        limit_reported=float(row[7]) if row[7] is not None else None,
        used_reported=float(row[8]) if row[8] is not None else None,
        remaining_reported=float(row[9]) if row[9] is not None else None,
        reported_at=row[10],
        source=row[11],
        confidence=row[12],
        reset_rule=row[13],
        resets_at=row[14],
        expires_at=row[15],
        parked_until=row[16],
        stale=report_is_stale(row[10], now=now, stale_after_s=stale_after_s),
    )


def list_pools(store: Store) -> list[Pool]:
    """Every ``external_rate_limits`` row whose ``provider`` is a pool key
    (``llm:<account>:<window>``), provider-ordered. ``host:`` rows (the
    outbound-policy per-netloc rows) are a different scope and never
    returned here."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"SELECT {_POOL_COLS} FROM external_rate_limits "
            "WHERE provider LIKE %s ORDER BY provider",
            (POOL_PREFIX + "%",),
        ).fetchall()
    stale_after_s = pool_stale_after_s(store)
    now = datetime.now(UTC)
    return [_pool_from_row(r, now=now, stale_after_s=stale_after_s) for r in rows]


#: How far ahead of the writer's clock a report may be stamped.
MAX_CLOCK_SKEW = timedelta(minutes=5)


def _report_number(value: object) -> float | None:
    """A finite, non-negative ``float`` from a report figure; ``None`` for
    anything else (booleans, strings, NaN, infinity, negatives)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


#: The pool's limit for a complement: stored, else this report's, else 100
#: for a ``percent`` pool. SET expressions read the row's old values.
_CAP = (
    "COALESCE(limit_reported, %(limit)s::numeric, "
    "CASE WHEN unit = 'percent' THEN 100 END)"
)
_REPORT_SQL = (
    "UPDATE external_rate_limits SET "
    f"used_reported = COALESCE(%(used)s::numeric, {_CAP} - %(remaining)s::numeric), "
    f"remaining_reported = COALESCE(%(remaining)s::numeric, {_CAP} - %(used)s::numeric), "
    "limit_reported = COALESCE(limit_reported, %(limit)s::numeric), "
    "source = %(source)s, reported_at = %(at)s, resets_at = %(resets)s "
    "WHERE provider = %(key)s "
    "AND (reported_at IS NULL OR reported_at < %(at)s) RETURNING provider"
)


def _aware(value: object) -> bool:
    # The module, not the name: tests swap ``datetime`` here for a clock.
    return isinstance(value, _dt.datetime) and value.utcoffset() is not None


def record_pool_report(
    store: Store,
    key: str,
    *,
    used: float | Decimal | None = None,
    remaining: float | Decimal | None = None,
    limit: float | Decimal | None = None,
    source: str,
    reported_at: datetime,
    resets_at: datetime | None = None,
    now: datetime | None = None,
) -> bool:
    """Record an existing pool's report when it is strictly newer than the
    stored one; ``False`` for every refusal.

    Refused before any write: an unknown key, a ``reported_at`` that is not
    tz-aware or lies more than :data:`MAX_CLOCK_SKEW` past ``now``, a
    tz-naive ``resets_at``, a ``used`` / ``remaining`` / ``limit`` that is
    not a finite non-negative number, and a report carrying neither ``used``
    nor ``remaining``. A report at or before the stored ``reported_at`` is
    ignored, so a replay never overwrites or refreshes a measurement.

    A written report replaces the measurement whole: ``used``,
    ``remaining`` and ``resets_at`` all come from this report (``None``
    clears), so an older figure never rides a newer timestamp. When only
    one of ``used`` / ``remaining`` is given, the other is its complement
    against the pool's limit (a ``percent`` pool's is 100), else NULL.
    Limits fill NULL once; seeded limits (Devin's one session) survive.
    Unknown keys never create carrier rows.
    """
    now = datetime.now(UTC) if now is None else now
    if not key.startswith(POOL_PREFIX):
        log.warning("pool report: unknown pool key %s", key)
        return False
    figures = {"used": used, "remaining": remaining, "limit": limit}
    numbers = {name: _report_number(v) for name, v in figures.items()}
    bad = [n for n, v in figures.items() if v is not None and numbers[n] is None]
    if limit is not None and numbers["limit"] == 0.0:
        bad.append("limit")
    if (
        not _aware(reported_at)
        or reported_at > now + MAX_CLOCK_SKEW
        or (resets_at is not None and not _aware(resets_at))
        or bad
        or (used is None and remaining is None)
    ):
        log.warning("pool report: refused invalid report for %s", key)
        return False
    with store.pool.connection() as conn:
        row = conn.execute(
            _REPORT_SQL,
            {
                "used": used,
                "remaining": remaining,
                "limit": limit,
                "source": source,
                "at": reported_at,
                "resets": resets_at,
                "key": key,
            },
        ).fetchone()
        if row is not None:
            return True
        known = conn.execute(
            "SELECT 1 FROM external_rate_limits WHERE provider = %s", (key,)
        ).fetchone()
    if known is None:
        log.warning("pool report: unknown pool key %s", key)
    return False


def _usable_amount(key: str, amount: float | Decimal) -> bool:
    """Whether ``key`` is a pool key and ``amount`` positive and finite.

    Warns on either refusal with the pool-usage messages.
    """
    if not key.startswith(POOL_PREFIX):
        log.warning("pool usage: unknown pool key %s", key)
        return False
    try:
        numeric = float(amount)
    except (OverflowError, TypeError, ValueError):
        numeric = math.nan
    if not math.isfinite(numeric) or numeric <= 0:
        log.warning("pool usage: bad amount %r for %s", amount, key)
        return False
    return True


def add_pool_usage(
    store: Store,
    key: str,
    amount: float | Decimal,
    *,
    source: str = "estimate",
    now: datetime,
) -> bool:
    """Add ``amount`` to an existing pool's ``used_reported``.

    The caller-side meter for usage a provider never reports back
    (td572038): Devin session ACUs and OpenRouter per-call dollars feed
    their pools here. ``amount`` must be positive and finite — anything
    else returns ``False``. A row whose ``reset_rule`` window has ended
    (``resets_at`` NULL or already past) restarts: ``used_reported``
    becomes ``amount`` and ``resets_at`` the next calendar/rolling
    instant after ``now``; inside a window the amount accumulates. A
    rule-less row accumulates forever and leaves ``resets_at`` alone.
    Never inserts a row, never sets a limit: an unknown key warns and
    returns ``False``. The read-modify-write runs under ``FOR UPDATE``
    in one transaction, so concurrent feeders serialise on the row.
    :func:`add_pool_usage_in` meters inside a locked run transaction.
    """
    if not _usable_amount(key, amount):
        return False
    with store.pool.connection() as conn:
        return add_pool_usage_in(conn, key, amount, source=source, now=now)


def add_pool_usage_in(
    conn: Connection,
    key: str,
    amount: float | Decimal,
    *,
    source: str = "estimate",
    now: datetime,
) -> bool:
    """:func:`add_pool_usage` on the caller's open connection.

    ``conn.transaction()`` is a savepoint when the caller already holds
    a transaction, so a locked run commits its meter and mark together.
    """
    if not _usable_amount(key, amount):
        return False
    with conn.transaction():
        row = conn.execute(
            "SELECT reset_rule, resets_at FROM external_rate_limits "
            "WHERE provider = %s FOR UPDATE",
            (key,),
        ).fetchone()
        if row is None:
            log.warning("pool usage: unknown pool key %s", key)
            return False
        rule_text, resets_at = row
        if rule_text is not None and (resets_at is None or resets_at <= now):
            conn.execute(
                "UPDATE external_rate_limits SET used_reported = %s, "
                "resets_at = %s, reported_at = %s, source = %s "
                "WHERE provider = %s",
                (
                    amount,
                    next_reset(parse_reset_rule(rule_text), now),
                    now,
                    source,
                    key,
                ),
            )
        else:
            conn.execute(
                "UPDATE external_rate_limits SET "
                "used_reported = COALESCE(used_reported, 0) + %s, "
                "reported_at = %s, source = %s WHERE provider = %s",
                (amount, now, source, key),
            )
    return True


def record_pool_failure(
    store: Store,
    key: str,
    *,
    reason_class: str,
    retry_at: datetime,
    notice: str | None = None,
) -> bool:
    """Extend an existing pool's park without shortening its horizon.

    ``notice='provider'`` identifies an explicit provider reset/pause;
    absent that evidence the horizon is an estimate. Provenance follows
    the horizon retained, including when a shorter failure arrives later.
    """
    if not key.startswith(POOL_PREFIX):
        log.warning("pool failure: unknown pool key %s (%s)", key, reason_class)
        return False
    source = "provider" if notice == "provider" else "estimate"
    with store.pool.connection() as conn:
        row = conn.execute(
            "UPDATE external_rate_limits SET "
            "source = CASE WHEN parked_until IS NULL OR parked_until <= %s "
            "THEN %s ELSE source END, "
            "parked_until = GREATEST(parked_until, %s) "
            "WHERE provider = %s RETURNING provider",
            (retry_at, source, retry_at, key),
        ).fetchone()
    if row is None:
        log.warning("pool failure: unknown pool key %s (%s)", key, reason_class)
        return False
    return True


def consume_cap(
    store: Store,
    profile: str,
    *,
    axis: str,
    amount: float,
    limit: float,
    window_s: float,
    now: datetime,
) -> bool:
    """Meter ``amount`` against a subscription profile's window cap.

    The one writer that inserts pool rows: upserts ``llm:<profile>:<axis>``
    (``axis`` is ``calls`` or ``tokens``; any other key warns and returns
    ``False``). A new row takes the 0280 carrier shape with ``unit`` the
    axis, ``limit_reported`` the cap, ``reset_rule`` ``rolling:<window>``
    and an estimated ``used_reported`` of ``amount`` over a window ending
    ``window_s`` after ``now``. On an existing row a window that has reset
    (``resets_at`` NULL or past) restarts at ``amount``; otherwise
    ``amount`` adds to it. Limit and rule follow the cap either way. One
    statement, so concurrent processes serialise on the row.
    """
    if axis not in CAP_AXES or not POOL_ACCOUNT_RE.fullmatch(profile):
        log.warning("pool cap: unknown pool key %s%s:%s", POOL_PREFIX, profile, axis)
        return False
    key = f"{POOL_PREFIX}{profile}:{axis}"
    rule = f"rolling:{math.ceil(window_s)}"
    resets_at = now + timedelta(seconds=window_s)
    with store.pool.connection() as conn:
        row = conn.execute(
            "INSERT INTO external_rate_limits AS r (provider, capacity, "
            'refill_per_sec, tokens, daily_cap, "class", unit, limit_reported, '
            "reset_rule, used_reported, resets_at, source, reported_at) "
            "VALUES (%s, 1, 1.0, 1, NULL, 'llm-api', %s, %s, %s, %s, %s, "
            "'estimate', %s) ON CONFLICT (provider) DO UPDATE SET "
            "used_reported = CASE WHEN r.resets_at IS NULL OR r.resets_at <= %s "
            "THEN EXCLUDED.used_reported "
            "ELSE COALESCE(r.used_reported, 0) + EXCLUDED.used_reported END, "
            "resets_at = CASE WHEN r.resets_at IS NULL OR r.resets_at <= %s "
            "THEN EXCLUDED.resets_at ELSE r.resets_at END, "
            "limit_reported = EXCLUDED.limit_reported, "
            "reset_rule = EXCLUDED.reset_rule, "
            "reported_at = EXCLUDED.reported_at RETURNING provider",
            (key, axis, limit, rule, amount, resets_at, now, now, now),
        ).fetchone()
    return row is not None


__all__ = [
    "CAP_AXES",
    "CLAUDE_SUB_POOLS",
    "DEFAULT_STALE_AFTER_S",
    "DRAIN_WINDOW",
    "MAX_CLOCK_SKEW",
    "PACE_BAND",
    "PACE_TARGET",
    "POOL_ACCOUNT_RE",
    "POOL_PREFIX",
    "Account",
    "CalendarReset",
    "ExpiresReset",
    "Pacing",
    "Pool",
    "ResetRule",
    "RollingReset",
    "add_pool_usage",
    "add_pool_usage_in",
    "consume_cap",
    "format_reset_rule",
    "get_account",
    "list_accounts",
    "list_pools",
    "next_reset",
    "pacing",
    "parse_reset_rule",
    "pool_stale_after_s",
    "record_pool_failure",
    "record_pool_report",
    "report_is_stale",
    "window_left_pct",
]
