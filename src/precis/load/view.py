"""Join the probes, pool rows and host sources into one view, and render it."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg

from precis.load import hosts, serving
from precis.load.agy import AgyProbe
from precis.load.claude import ClaudeProbe
from precis.load.codex import CodexProbe
from precis.load.devin import DevinProbe
from precis.load.kimi import KimiProbe
from precis.load.readings import ProbeUnavailable, QuotaProbe, WindowReading
from precis.utils.llm.accounts import (
    DEFAULT_STALE_AFTER_S,
    Pool,
    list_pools,
    pacing,
    pool_stale_after_s,
    record_pool_report,
    report_is_stale,
)

#: (vendor, window) -> the ``external_rate_limits`` pool that carries it.
#: A window absent here has no pool row (agy, codex 5h): it prints, never records.
POOL_KEYS: dict[tuple[str, str], str] = {
    ("claude", "5h"): "llm:claude-sub:5h",
    ("claude", "7d"): "llm:claude-sub:7d",
    ("codex", "week"): "llm:codex:weekly",
    ("kimi", "month"): "llm:kimi:monthly",
    ("devin", "week"): "llm:devin:sessions",
}


@dataclass(frozen=True, slots=True)
class QuotaLine:
    reading: WindowReading
    used_percent: float | None
    #: Percent of the pool the pacing target allows now (``pacing().target``);
    #: ``None`` where the window has no pool row.
    expected_percent: float | None
    pace: str | None
    hours_to_reset: float | None
    pool_key: str | None
    age_s: float | None


@dataclass(frozen=True, slots=True)
class Recorded:
    key: str
    outcome: str
    #: A requested write that did not happen because something broke (not a
    #: skip or an older report): ``precis load --record`` exits nonzero on it.
    failed: bool = False


@dataclass(frozen=True, slots=True)
class LoadView:
    generated_at: datetime
    quota: tuple[QuotaLine, ...]
    serving: serving.ServingBlock
    hosts: hosts.HostsBlock
    pools_note: str | None = None
    recorded: tuple[Recorded, ...] = ()


def default_probes(store: Any | None) -> list[QuotaProbe]:
    return [ClaudeProbe(store), CodexProbe(), AgyProbe(), KimiProbe(), DevinProbe()]


@dataclass(frozen=True, slots=True)
class PoolBook:
    """The pool rows plus the ledger's staleness threshold; ``error`` is set
    when the lookup itself failed (distinct from a missing row)."""

    pools: dict[str, Pool]
    note: str | None = None
    stale_after_s: int = DEFAULT_STALE_AFTER_S
    error: str | None = None


#: Database, transport and checkout-refusal errors at ledger boundaries.
_STORE_ERRORS = (psycopg.Error, OSError, ValueError)


def _pools(store: Any | None) -> PoolBook:
    if store is None:
        return PoolBook({}, "no database: % expected unavailable")
    try:
        return PoolBook(
            {p.provider: p for p in list_pools(store)},
            stale_after_s=pool_stale_after_s(store),
        )
    except _STORE_ERRORS as exc:
        name = type(exc).__name__
        return PoolBook(
            {},
            f"pool rows unreadable ({name}): % expected unavailable",
            error=name,
        )


def _line(r: WindowReading, book: PoolBook, now: datetime) -> QuotaLine:
    key = POOL_KEYS.get((r.vendor, r.window))
    pool = book.pools.get(key) if key else None
    resets = r.resets_at or (
        pool.resets_at if pool and r.percent_left is not None else None
    )
    hours = (resets - now).total_seconds() / 3600 if resets and resets > now else None
    age = (now - r.measured_at).total_seconds() if r.measured_at else None
    if r.percent_left is None:
        return QuotaLine(r, None, None, None, hours, key, age)
    expected = pace = None
    if pool is not None:
        # The live reading stands in for the pool's stored report, judged by
        # the ledger's own freshness rule on the reading's measurement time.
        live = dataclasses.replace(
            pool,
            used_reported=100.0 - r.percent_left,
            remaining_reported=r.percent_left,
            limit_reported=100.0,
            reported_at=r.measured_at,
            resets_at=resets,
            source="provider",
            stale=report_is_stale(
                r.measured_at, now=now, stale_after_s=book.stale_after_s
            ),
        )
        p = pacing(live, now)
        expected, pace = p.target * 100, p.state
    return QuotaLine(r, 100.0 - r.percent_left, expected, pace, hours, key, age)


def collect(
    store: Any | None,
    *,
    now: datetime | None = None,
    probes: Sequence[QuotaProbe] | None = None,
) -> LoadView:
    """Run every source. Nothing here raises for a missing database, file or CLI."""
    now = now or datetime.now(UTC)
    book = _pools(store)
    lines: list[QuotaLine] = []
    for probe in probes if probes is not None else default_probes(store):
        try:
            found = probe.read(now)
        except ProbeUnavailable as exc:
            detail = str(exc).strip()
            label = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
            found = [
                WindowReading(
                    probe.vendor,
                    "?",
                    None,
                    None,
                    "probe",
                    None,
                    f"probe unavailable ({label})",
                )
            ]
        lines += [_line(r, book, now) for r in found]
    return LoadView(
        now,
        tuple(lines),
        serving.read(store, now),
        hosts.read(store, now),
        book.note,
    )


def record(store: Any, view: LoadView) -> LoadView:
    """``--record``: pass each numbered reading with an existing percent pool to
    ``record_pool_report``. The only write; never creates a pool row."""
    book = _pools(store)
    done: list[Recorded] = []
    for ln in view.quota:
        r = ln.reading
        if r.percent_left is None or ln.pool_key is None:
            continue
        key = ln.pool_key
        pool = book.pools.get(key)
        if book.error is not None:
            done.append(Recorded(key, f"failed: pool lookup ({book.error})", True))
        elif pool is None:
            done.append(Recorded(key, "skipped: no pool row"))
        elif pool.unit != "percent":
            done.append(Recorded(key, f"skipped: pool unit is {pool.unit}"))
        elif r.measured_at is None:
            done.append(Recorded(key, "skipped: undated reading"))
        else:
            try:
                ok = record_pool_report(
                    store,
                    key,
                    used=100.0 - r.percent_left,
                    remaining=r.percent_left,
                    limit=100,
                    source="provider",
                    reported_at=r.measured_at,
                    resets_at=r.resets_at,
                )
            except _STORE_ERRORS as exc:
                done.append(Recorded(key, f"failed ({type(exc).__name__})", True))
                continue
            done.append(Recorded(key, "recorded" if ok else "ignored: older report"))
    return dataclasses.replace(view, recorded=tuple(done))


# ── render ──────────────────────────────────────────────────────────────


def _age(seconds: float | None) -> str:
    if seconds is None:
        return "age ?"
    if seconds < 90:
        return f"{seconds:.0f}s ago"
    if seconds < 5400:
        return f"{seconds / 60:.0f}m ago"
    if seconds < 172800:
        return f"{seconds / 3600:.0f}h ago"
    return f"{seconds / 86400:.0f}d ago"


def _pct(value: float | None, fmt: str = "{:.0f}%") -> str:
    return fmt.format(value) if value is not None else "-"


def render(view: LoadView) -> str:
    out = [f"LOAD  {view.generated_at:%Y-%m-%d %H:%M}Z", ""]
    out.append("QUOTA WINDOWS  (% used, % expected by now, hours to reset)")
    for ln in view.quota:
        r = ln.reading
        name = f"{r.vendor:<7} {r.window:<22}"
        if r.percent_left is None:
            out.append(f"{name} unknown ({r.reason})")
            continue
        hrs = f"{ln.hours_to_reset:.1f}h" if ln.hours_to_reset is not None else "-"
        out.append(
            f"{name} used {_pct(ln.used_percent):>4}  expected "
            f"{_pct(ln.expected_percent):>4}  reset {hrs:>6}  "
            f"{(ln.pace or '-'):<8} {r.source}, {_age(ln.age_s)}"
        )
    if view.pools_note:
        out.append(f"note: {view.pools_note}")
    out += ["", "LOCAL INFERENCE"]
    if view.serving.note:
        out.append(f"unknown ({view.serving.note})")
    for s in view.serving.rows:
        out.append(
            f"{s.host:<14} running {_pct(s.running, '{:.0f}'):>3}  "
            f"queued {_pct(s.queued, '{:.0f}'):>3}  "
            f"kv {_pct(None if s.kv_usage is None else s.kv_usage * 100):>4}  "
            f"{_age(s.age_s)}{'  STALE' if s.stale else ''}"
        )
    out += ["", "HOSTS"]
    if view.hosts.note:
        out.append(f"unknown ({view.hosts.note})")
    for h in view.hosts.rows:
        out.append(
            f"{h.host:<14} load1 {_pct(h.load1, '{:.2f}'):>6}  "
            f"mem {_pct(h.mem_used_pct):>4}  "
            f"slices {_pct(h.slices_running, '{:.0f}'):>3}  "
            f"{_age(h.age_s)}{'  STALE' if h.stale else ''}"
        )
    if view.recorded:
        out += ["", "RECORDED"] + [f"{x.key}: {x.outcome}" for x in view.recorded]
    return "\n".join(out)


def to_json(view: LoadView) -> str:
    def default(o: object) -> str:
        if isinstance(o, datetime):
            return o.isoformat()
        raise TypeError(f"not serialisable: {type(o).__name__}")

    return json.dumps(dataclasses.asdict(view), default=default, indent=2)
