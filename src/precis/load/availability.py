"""Model availability: the display overlay joined to the pool ledger (me8892398).

One pure evaluator, :func:`evaluate_availability`, shared by ``precis load``
and ``GET /llm/pools``. No database, no clock and no side effects: the
caller passes the overlay, the pool rows and ``now``.

Each pool window is judged on three separate axes (:class:`WindowEval`):

* **Admission** — the hard gate of me568188, read from
  :func:`~precis.utils.llm.accounts.pacing`: ``exhausted`` (nothing runs),
  ``held-bg`` (the pool reached its pacing cap before the drain window, so
  background work waits while deliverable and interactive work run), or
  ``open``.
* **Freshness** — how current the figure is: ``fresh``; ``idle`` (a passive
  source such as the Codex rollout file had no recent run, which is normal);
  ``stale`` (an active probe is overdue, which wants attention); ``reset``
  (the reported window has ended and no new figure arrived yet); ``unknown``
  (never reported).
* **Urgency** — only for an ``open`` and ``fresh`` rolling window:
  ``(c - t) / (t + 0.25)`` with ``c`` the share of credits left and ``t``
  the share of the window left. Positive means credits will lapse unused at
  the current pace; negative means the window will run dry first.

An offering draws on one or more pools; its row is bound by the most
restrictive window (:class:`OfferingAvailability`). Optimistic advice never
comes from a window whose figure is not fresh, and never outranks a sibling
window that cannot be judged.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from precis.load.overlay import (
    BILLING_CLASSES,
    OFFERING_GROUP_SET,
    OFFERING_GROUPS,
    BenchmarkScore,
    DisplayOverlay,
    OfferingOverlay,
)
from precis.load.pools import POOL_PROBE_MODE
from precis.utils.llm.accounts import (
    CalendarReset,
    ExpiresReset,
    Pool,
    RollingReset,
    pacing,
    parse_reset_rule,
    window_left_pct,
)
from precis.utils.timeutil import as_utc

Admission = Literal["open", "held-bg", "exhausted", "throttled"]
Freshness = Literal["fresh", "idle", "stale", "reset", "unknown"]

#: The billing classes shown by default: what Reto already pays for or runs.
OWNED_BILLING: tuple[str, ...] = ("subscription", "local", "free")
WORK_CLASSES: tuple[str, ...] = ("background", "deliverable", "interactive")

USE_QUICKLY = "use quickly"
USE_SPARINGLY = "use sparingly"
ON_PACE = "on pace"
#: Provisional advice bands on the urgency score.
URGENCY_BAND = 0.30
#: Added to the time share in the urgency denominator so the last minutes
#: of a window do not blow the score up.
URGENCY_DAMPING = 0.25
#: Mild positive urgency for open zero-marginal-cost offerings (free / local).
NO_COST_URGENCY = 0.20
#: Supported sort orders for :func:`evaluate_availability`, CLI and web view.
SORT_MODES = ("cleverness", "pick", "urgency", "coding", "reasoning")
_GROUP_RANK: Mapping[str, int] = {g: i for i, g in enumerate(OFFERING_GROUPS)}

_SEVERITY: Mapping[str, int] = {"open": 1, "held-bg": 2, "exhausted": 3}
_ADMITTED: Mapping[str, tuple[bool, bool, bool]] = {
    "open": (True, True, True),
    "held-bg": (False, True, True),
    "exhausted": (False, False, False),
    "throttled": (False, False, False),
}
_CALENDAR_SECONDS: Mapping[str, int] = {
    "daily": 86_400,
    "weekly": 604_800,
    "monthly": 2_592_000,
}


def _by_class(admission: str) -> dict[str, bool]:
    return dict(zip(WORK_CLASSES, _ADMITTED[admission], strict=True))


@dataclass(frozen=True, slots=True)
class WindowEval:
    """One pool window judged on admission, freshness and urgency."""

    pool_key: str
    pacing_state: str
    admission: Admission
    admitted_by_class: dict[str, bool]
    freshness: Freshness
    probe_mode: str
    age_s: float | None
    credits_remaining_pct: float | None
    time_remaining_pct: float | None
    urgency: float | None
    advice: str | None
    cadence: str | None
    #: Window length in seconds (calendar periods approximated), used to
    #: tell a short window from its longer sibling; ``None`` for an expiry.
    cadence_s: int | None
    resets_at: datetime | None
    expires_at: datetime | None
    retry_at: datetime | None
    #: True for a refusal-parked gate pool (no unit, no reset rule, no
    #: reported usage — e.g. llm:claude-sub:fable): blocks when parked,
    #: transparent when unparked so it never suppresses sibling urgency.
    park_only: bool = False


@dataclass(frozen=True, slots=True)
class OfferingAvailability:
    """One overlay offering bound by its most restrictive pool window."""

    key: str
    label: str
    provider: str
    model: str
    effort: str | None
    cleverness_rank: int
    billing: str
    context_window: int | None
    coding: BenchmarkScore | None
    reasoning: BenchmarkScore | None
    admission: Admission
    admitted_by_class: dict[str, bool]
    advice: str | None
    #: ``local`` / ``free`` / the price label for rows not paced by a
    #: subscription window; ``None`` for a subscription.
    status_token: str | None
    binding_pool: str | None
    binding_credits_pct: float | None
    binding_time_pct: float | None
    binding_urgency: float | None
    binding_resets_at: datetime | None
    binding_cadence: str | None
    #: The binding window's own freshness and age, never blended.
    binding_freshness: Freshness
    binding_age_s: float | None
    earliest_reset: datetime | None
    blocking_retry_at: datetime | None
    missing_pools: tuple[str, ...]
    windows: tuple[WindowEval, ...]
    run: str | None = None
    host: str | None = None
    group: str | None = None
    vendor_class: str | None = None


@dataclass(frozen=True, slots=True)
class AvailabilityReport:
    generated_at: datetime
    billing: tuple[str, ...]
    rows: tuple[OfferingAvailability, ...]
    raw_pools: tuple[WindowEval, ...]
    overlay_source: str
    overlay_error: str | None


# ── one window ──────────────────────────────────────────────────────────


def probe_mode(pool: Pool) -> str:
    """``passive`` when the figure comes from a file the vendor CLI wrote
    as a side effect of a run (Codex), else ``active``."""
    parts = pool.provider.split(":")
    account = parts[1] if len(parts) == 3 else ""
    vendor_prefix = account.split("-", 1)[0]
    for name in (account, vendor_prefix, pool.source or ""):
        if name in POOL_PROBE_MODE:
            return POOL_PROBE_MODE[name]
    return "active"


def _cadence(rule_text: str | None) -> tuple[str | None, int | None]:
    if not rule_text:
        return None, None
    try:
        rule = parse_reset_rule(rule_text)
    except ValueError:
        return None, None
    if isinstance(rule, RollingReset):
        s = rule.seconds
        if s == 604_800:
            return "weekly", s
        if s % 86_400 == 0:
            return f"{s // 86_400}d", s
        if s % 3600 == 0:
            return f"{s // 3600}h", s
        return "rolling", s
    if isinstance(rule, CalendarReset):
        return rule.period, _CALENDAR_SECONDS.get(rule.period)
    if isinstance(rule, ExpiresReset):
        return "expires", None
    return None, None  # pragma: no cover - ResetRule is closed


def advice_for(urgency: float) -> str:
    if urgency >= URGENCY_BAND:
        return USE_QUICKLY
    if urgency <= -URGENCY_BAND:
        return USE_SPARINGLY
    return ON_PACE


def evaluate_window(pool: Pool, now: datetime) -> WindowEval:
    """Admission, freshness and urgency of one pool row at ``now``."""
    p = pacing(pool, now)
    admission: Admission
    if p.state == "exhausted":
        admission = "exhausted"
    elif p.state == "ahead":
        admission = "held-bg"
    else:
        admission = "open"
    credits = (
        None if p.fraction is None else max(0.0, min(100.0, (1 - p.fraction) * 100))
    )
    mode = probe_mode(pool)
    freshness: Freshness
    if pool.reported_at is None or credits is None:
        freshness = "unknown"
    elif pool.resets_at is not None and now >= pool.resets_at:
        freshness = "reset"
    elif pool.stale:
        freshness = "idle" if mode == "passive" else "stale"
    else:
        freshness = "fresh"
    age = (now - pool.reported_at).total_seconds() if pool.reported_at else None
    time_left = window_left_pct(pool, now)
    urgency = advice = None
    if (
        admission == "open"
        and freshness == "fresh"
        and credits is not None
        and time_left is not None
    ):
        c, t = credits / 100.0, time_left / 100.0
        urgency = (c - t) / (t + URGENCY_DAMPING)
        advice = advice_for(urgency)
    cadence, cadence_s = _cadence(pool.reset_rule)
    park_only = (
        pool.unit is None
        and pool.reset_rule is None
        and pool.used_reported is None
        and pool.remaining_reported is None
    )
    return WindowEval(
        pool_key=pool.provider,
        pacing_state=p.state,
        admission=admission,
        admitted_by_class=_by_class(admission),
        freshness=freshness,
        probe_mode=mode,
        age_s=age,
        credits_remaining_pct=credits,
        time_remaining_pct=time_left,
        urgency=urgency,
        advice=advice,
        cadence=cadence,
        cadence_s=cadence_s,
        resets_at=pool.resets_at,
        expires_at=pool.expires_at,
        retry_at=p.retry_at,
        park_only=park_only,
    )


# ── one offering ────────────────────────────────────────────────────────


def _status_token(
    offering: OfferingOverlay, serving: Mapping[str, Any] | None = None
) -> str | None:
    if offering.billing == "local":
        host = offering.host
        row = serving.get(host) if (host and serving) else None
        if row is None and not host and serving:
            rows = sorted(
                serving.items(),
                key=lambda kv: (bool(getattr(kv[1], "stale", False)), kv[0]),
            )
            host, row = rows[0]
        if row is not None and host:
            if getattr(row, "stale", False):
                return f"local · {host} stale"
            run_n = getattr(row, "running", None)
            q_n = getattr(row, "queued", None)
            kv = getattr(row, "kv_usage", None)
            parts: list[str] = []
            if run_n is not None or q_n is not None:
                r_txt = "-" if run_n is None else f"{run_n:.0f}"
                q_txt = "-" if q_n is None else f"{q_n:.0f}"
                parts.append(f"{r_txt}r/{q_txt}q")
            if kv is not None:
                parts.append(f"{kv * 100:.0f}%kv")
            detail = " ".join(parts)
            return f"local · {host}" + (f" {detail}" if detail else "")
        return f"local · {host}" if host else "local"
    if offering.billing == "free":
        return "free"
    if offering.billing == "metered":
        return offering.price_label or "metered"
    return None


def _later(at: datetime | None) -> float:
    return at.timestamp() if at is not None else float("-inf")


def _short(w: WindowEval) -> float:
    return float(w.cadence_s) if w.cadence_s is not None else float("inf")


def _long(w: WindowEval) -> float:
    return float(w.cadence_s) if w.cadence_s is not None else 0.0


def _unstarted_full(w: WindowEval) -> bool:
    """An open, fresh window sitting at 100% with no active reset clock yet
    (e.g. an unstarted 5h bucket reporting ``Quota available``): completely
    unconstrained, so it should never mask its weekly/monthly sibling."""
    return (
        w.admission == "open"
        and w.freshness == "fresh"
        and w.credits_remaining_pct is not None
        and w.credits_remaining_pct >= 100.0
        and w.resets_at is None
    )


def _bind(
    windows: Sequence[WindowEval], missing: bool
) -> tuple[Admission, WindowEval | None, str | None, float | None]:
    """The offering's admission, binding window, advice, and unified urgency."""
    if not windows:
        return "open", None, None, None
    worst = max(_SEVERITY[w.admission] for w in windows)
    blocked = [w for w in windows if _SEVERITY[w.admission] == worst]
    if worst > _SEVERITY["open"]:
        # The window that keeps the offering closed longest binds.
        binding = max(blocked, key=lambda w: (_later(w.retry_at), w.pool_key))
        admission: Admission = binding.admission
        if admission == "exhausted":
            exhausted = [w for w in windows if w.admission == "exhausted"]
            longest_open = max(
                (
                    _short(w)
                    for w in windows
                    if w.admission == "open" and (w.credits_remaining_pct or 0) > 0
                ),
                default=None,
            )
            if longest_open is not None and all(
                w.park_only or _short(w) < longest_open for w in exhausted
            ):
                # A short or park-only gate ran dry inside a longer open window.
                admission = "throttled"
        return admission, binding, None, None
    scored = [w for w in blocked if w.urgency is not None]
    unscored = sorted(
        (
            w
            for w in blocked
            if w.urgency is None and not w.park_only and not _unstarted_full(w)
        ),
        key=lambda w: (_short(w), w.pool_key),
    )
    if scored:
        # Longest scored window (weekly/monthly) sets the base budget urgency.
        primary = max(
            scored,
            key=lambda w: (
                _long(w),
                w.urgency if w.urgency is not None else 0.0,
                w.pool_key,
            ),
        )
        assert primary.urgency is not None
        shorter_neg = [
            w
            for w in scored
            if w is not primary and w.urgency is not None and w.urgency < 0
        ]
        if shorter_neg:
            worst_short = min(
                shorter_neg,
                key=lambda w: (w.urgency if w.urgency is not None else 0.0, w.pool_key),
            )
            assert worst_short.urgency is not None
            if primary.urgency >= 0:
                # Smoothly damp weekly/monthly urgency as a shorter 5h window
                # inches toward its limit: ``long + min(0, short)``.
                unified = primary.urgency + worst_short.urgency
                binding = worst_short if unified < 0 else primary
            else:
                unified = min(primary.urgency, worst_short.urgency)
                binding = (
                    worst_short if worst_short.urgency < primary.urgency else primary
                )
        else:
            unified = primary.urgency
            binding = primary
        if unified < 0:
            return "open", binding, advice_for(unified), unified
        if not (unscored or missing):
            return "open", binding, advice_for(unified), unified
        # A sibling window cannot be judged: no optimistic advice.
        if unscored:
            return "open", unscored[0], None, None
        return "open", binding, None, unified
    return "open", unscored[0] if unscored else blocked[0], None, None


@dataclass(frozen=True, slots=True)
class PoolsAvailability:
    """A set of pool windows bound by the most restrictive one — the part of
    an offering row that routing reads (:func:`evaluate_pools`)."""

    admission: Admission
    binding: WindowEval | None
    advice: str | None
    windows: tuple[WindowEval, ...]
    missing: tuple[str, ...]
    urgency: float | None = None


def evaluate_pools(
    keys: Sequence[str], pools: Mapping[str, Pool], now: datetime
) -> PoolsAvailability:
    """Evaluate the windows ``keys`` names and bind them (:func:`_bind`).

    Shared by :func:`evaluate_offering` and shadow routing
    (:mod:`precis.utils.llm.decide`), so neither restates pacing, window
    share or binding."""
    windows = tuple(evaluate_window(pools[k], now) for k in keys if k in pools)
    missing = tuple(k for k in keys if k not in pools)
    admission, binding, advice, urgency = _bind(windows, bool(missing))
    return PoolsAvailability(admission, binding, advice, windows, missing, urgency)


def evaluate_offering(
    offering: OfferingOverlay,
    pools: Mapping[str, Pool],
    now: datetime,
    *,
    serving: Mapping[str, Any] | None = None,
) -> OfferingAvailability:
    bound = evaluate_pools(offering.pools, pools, now)
    windows, missing = bound.windows, bound.missing
    admission, binding, advice = bound.admission, bound.binding, bound.advice
    resets = [w.resets_at for w in windows if w.resets_at and w.resets_at > now]
    retries = [
        w.retry_at
        for w in windows
        if w.admission != "open" and w.retry_at and w.retry_at > now
    ]
    status_token = _status_token(offering, serving)
    binding_urgency = bound.urgency
    if (
        binding_urgency is None
        and admission == "open"
        and offering.billing in ("free", "local")
        and not (status_token and status_token.endswith(" stale"))
    ):
        binding_urgency = NO_COST_URGENCY
    return OfferingAvailability(
        key=offering.key,
        label=offering.label,
        provider=offering.provider,
        model=offering.model,
        effort=offering.effort,
        cleverness_rank=offering.cleverness_rank,
        billing=offering.billing,
        context_window=offering.context_window,
        coding=offering.coding,
        reasoning=offering.reasoning,
        admission=admission,
        admitted_by_class=_by_class(admission),
        advice=advice,
        status_token=status_token,
        binding_pool=binding.pool_key if binding else None,
        binding_credits_pct=binding.credits_remaining_pct if binding else None,
        binding_time_pct=binding.time_remaining_pct if binding else None,
        binding_urgency=binding_urgency,
        binding_resets_at=binding.resets_at if binding else None,
        binding_cadence=binding.cadence if binding else None,
        binding_freshness=binding.freshness if binding else "unknown",
        binding_age_s=binding.age_s if binding else None,
        earliest_reset=min(resets) if resets else None,
        blocking_retry_at=max(retries) if retries else None,
        missing_pools=missing,
        windows=windows,
        run=offering.run,
        host=offering.host,
        group=offering.group,
        vendor_class=offering.vendor_class,
    )


# ── the report ──────────────────────────────────────────────────────────


def billing_filter(
    billing: Collection[str] | None = None, *, include_all: bool = False
) -> tuple[str, ...]:
    """The billing classes to show; raises ``ValueError`` on an unknown one."""
    if billing:
        unknown = sorted(set(billing) - BILLING_CLASSES)
        if unknown:
            raise ValueError(
                f"unknown billing class {', '.join(unknown)}; "
                f"one of {', '.join(sorted(BILLING_CLASSES))}"
            )
        return tuple(sorted(set(billing)))
    if include_all:
        return tuple(sorted(BILLING_CLASSES))
    return OWNED_BILLING


def group_filter(groups: Collection[str] | None) -> tuple[str, ...] | None:
    """Validate optional capability groups; ``None`` means no group filter."""
    if not groups:
        return None
    unknown = sorted(set(groups) - OFFERING_GROUP_SET)
    if unknown:
        raise ValueError(
            f"unknown group {', '.join(unknown)}; one of {', '.join(OFFERING_GROUPS)}"
        )
    return tuple(g for g in OFFERING_GROUPS if g in groups)


def sort_mode(mode: str | None) -> str:
    """Validate the sort mode (default ``cleverness``)."""
    chosen = "cleverness" if not mode else mode.strip().lower()
    if chosen not in SORT_MODES:
        raise ValueError(f"unknown sort {chosen!r}; one of {', '.join(SORT_MODES)}")
    return chosen


def _sort_key(row: OfferingAvailability, mode: str) -> tuple[Any, ...]:
    if mode == "cleverness":
        return (row.cleverness_rank, row.key)
    blocked = 0 if row.admission == "open" else 1
    urg = row.binding_urgency
    urg_neg = -(urg if urg is not None else -999.0)
    if mode == "pick":
        grp = _GROUP_RANK.get(row.group or "", len(OFFERING_GROUPS))
        return (blocked, grp, urg_neg, row.cleverness_rank, row.key)
    if mode == "urgency":
        return (
            blocked,
            0 if urg is not None else 1,
            urg_neg,
            row.cleverness_rank,
            row.key,
        )
    if mode == "coding":
        sc = row.coding.score if row.coding is not None else None
        return (
            blocked,
            0 if sc is not None else 1,
            -(sc if sc is not None else 0.0),
            urg_neg,
            row.cleverness_rank,
            row.key,
        )
    # reasoning
    sc = row.reasoning.score if row.reasoning is not None else None
    return (
        blocked,
        0 if sc is not None else 1,
        -(sc if sc is not None else 0.0),
        urg_neg,
        row.cleverness_rank,
        row.key,
    )


def evaluate_availability(
    overlay: DisplayOverlay,
    pools: Mapping[str, Pool] | Sequence[Pool],
    now: datetime,
    *,
    billing: Collection[str] | None = None,
    include_all: bool = False,
    serving: Mapping[str, Any] | None = None,
    groups: Collection[str] | None = None,
    exclude_vendors: Collection[str] | None = None,
    sort: str = "cleverness",
) -> AvailabilityReport:
    """Every overlay offering matching the filters, sorted by ``sort``, plus
    every pool evaluated on its own (shown when the overlay failed closed)."""
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    now = now.astimezone(UTC)
    book = dict(pools) if isinstance(pools, Mapping) else {p.provider: p for p in pools}
    wanted = billing_filter(billing, include_all=include_all)
    wanted_groups = group_filter(groups)
    mode = sort_mode(sort)
    excluded = (
        {v.strip().lower() for v in exclude_vendors if v and v.strip()}
        if exclude_vendors
        else set()
    )
    rows = sorted(
        (
            evaluate_offering(o, book, now, serving=serving)
            for o in overlay.offerings
            if o.billing in wanted
            and (wanted_groups is None or o.group in wanted_groups)
            and (not excluded or (o.vendor_class or "").lower() not in excluded)
        ),
        key=lambda r: _sort_key(r, mode),
    )
    raw = tuple(evaluate_window(book[k], now) for k in sorted(book))
    return AvailabilityReport(
        generated_at=now,
        billing=wanted,
        rows=tuple(rows),
        raw_pools=raw,
        overlay_source=overlay.source,
        overlay_error=overlay.error,
    )


# ── shared text formatting (CLI and web) ────────────────────────────────


def fmt_pct(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}%"


def fmt_ctx(tokens: int | None) -> str:
    if tokens is None:
        return "-"
    if tokens >= 1_000_000 and tokens % 10_000 == 0:
        return f"{tokens / 1_000_000:g}M"
    if tokens >= 1000:
        return f"{tokens // 1000}k"
    return str(tokens)


def fmt_score(score: BenchmarkScore | None) -> str:
    return "-" if score is None or score.score is None else f"{score.score:g}"


def fmt_urgency(value: float | None) -> str:
    if value is None:
        return "-"
    if round(value, 2) == 0:
        return "0.00"
    return f"{value:+.2f}"


def fmt_at(at: datetime | None) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%MZ") if at else "-"


def fmt_reset(cadence: str | None, at: datetime | None) -> str:
    if at is None:
        return "-"
    return f"{cadence} {fmt_at(at)}" if cadence else fmt_at(at)


def fmt_age(seconds: float | None) -> str:
    if seconds is None:
        return "age ?"
    seconds = max(0.0, seconds)
    if seconds < 90:
        return f"{seconds:.0f}s ago"
    if seconds < 5400:
        return f"{seconds / 60:.0f}m ago"
    if seconds < 172_800:
        return f"{seconds / 3600:.0f}h ago"
    return f"{seconds / 86_400:.0f}d ago"


def fmt_freshness(freshness: str, age_s: float | None) -> str:
    if freshness == "unknown":
        return "unknown"
    return f"{freshness}, {fmt_age(age_s)}"


def admission_text(row: OfferingAvailability) -> str:
    """The admission column: the gate, then the advice when there is one."""
    text: str = row.admission
    if row.admission == "open" and row.status_token:
        text = row.status_token
    if row.advice:
        text = f"{text}, {row.advice}"
    return text


_MIN_WAIT = timedelta(seconds=60)
_MAX_WAIT = timedelta(minutes=15)


@dataclass(frozen=True, slots=True)
class Pick:
    """The offering chosen for one attempt."""

    key: str
    provider: str
    model: str
    effort: str | None
    vendor: str
    group: str


@dataclass(frozen=True, slots=True)
class Wait:
    """No offering is usable; look again at ``until``."""

    until: datetime


def _aside_times(set_aside: Mapping[str, str] | None) -> dict[str, datetime]:
    if not set_aside:
        return {}
    times: dict[str, datetime] = {}
    for key, text in set_aside.items():
        at = as_utc(text)
        if at is not None:
            times[key] = at
    return times


def _provider_vendor_match(
    row: OfferingAvailability, providers: Collection[str], only_vendor: str | None
) -> bool:
    """The provider and vendor conditions a usable or wait-worthy row meets."""
    vendor = row.vendor_class
    if row.provider not in providers or not vendor:
        return False
    return only_vendor is None or vendor.lower() == only_vendor.lower()


def _wait_until(
    rows: Sequence[tuple[OfferingAvailability, datetime | None]], now: datetime
) -> datetime:
    """The earliest named recovery time, clamped to the polling bounds."""
    times: list[datetime] = []
    for row, aside_at in rows:
        for at in (row.blocking_retry_at, row.earliest_reset, aside_at):
            if at is not None and at > now:
                times.append(at)
    if not times:
        return now + _MAX_WAIT
    return min(now + _MAX_WAIT, max(now + _MIN_WAIT, min(times)))


def pick_offering(
    overlay: DisplayOverlay,
    pools: Mapping[str, Pool] | Sequence[Pool],
    now: datetime,
    *,
    classes: Sequence[str],
    floor: int = 0,
    providers: Collection[str],
    work_class: str = "deliverable",
    exclude_vendors: Collection[str] = (),
    only_vendor: str | None = None,
    set_aside: Mapping[str, str] | None = None,
    available_keys: Collection[str] | None = None,
) -> Pick | Wait:
    """The first usable offering at or above ``floor``, or when to retry."""
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if work_class not in WORK_CLASSES:
        raise ValueError(f"unknown work class {work_class!r}")
    if floor < 0 or floor >= len(classes):
        raise ValueError(f"floor {floor} is outside the classes")
    now = now.astimezone(UTC)
    aside = _aside_times(set_aside)
    blocked: list[tuple[OfferingAvailability, datetime | None]] = []
    for group in classes[floor:]:
        report = evaluate_availability(
            overlay,
            pools,
            now,
            billing=OWNED_BILLING,
            groups=(group,),
            exclude_vendors=exclude_vendors,
            sort="pick",
        )
        for row in report.rows:
            aside_at = aside.get(row.key)
            is_aside = aside_at is not None and aside_at > now
            matches = _provider_vendor_match(row, providers, only_vendor)
            admitted = row.admitted_by_class[work_class]
            if available_keys is not None and row.key not in available_keys:
                continue
            if matches and admitted and not is_aside:
                vendor = row.vendor_class
                assert vendor is not None
                return Pick(
                    key=row.key,
                    provider=row.provider,
                    model=row.model,
                    effort=row.effort,
                    vendor=vendor.lower(),
                    group=group,
                )
            if matches and (not admitted or is_aside):
                blocked.append((row, aside_at if is_aside else None))
    return Wait(_wait_until(blocked, now))


__all__ = [
    "NO_COST_URGENCY",
    "ON_PACE",
    "OWNED_BILLING",
    "SORT_MODES",
    "USE_QUICKLY",
    "USE_SPARINGLY",
    "WORK_CLASSES",
    "AvailabilityReport",
    "OfferingAvailability",
    "Pick",
    "PoolsAvailability",
    "Wait",
    "WindowEval",
    "admission_text",
    "advice_for",
    "billing_filter",
    "evaluate_availability",
    "evaluate_offering",
    "evaluate_pools",
    "evaluate_window",
    "fmt_age",
    "fmt_at",
    "fmt_ctx",
    "fmt_freshness",
    "fmt_pct",
    "fmt_reset",
    "fmt_score",
    "fmt_urgency",
    "group_filter",
    "pick_offering",
    "probe_mode",
    "sort_mode",
]
