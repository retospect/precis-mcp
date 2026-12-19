"""Join cached pool rows, the display overlay and optional live probes into
one view, and render it."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg

from precis.load import hosts, serving
from precis.load.agy import AgyProbe
from precis.load.availability import (
    AvailabilityReport,
    OfferingAvailability,
    WindowEval,
    admission_text,
    evaluate_availability,
    fmt_age,
    fmt_at,
    fmt_ctx,
    fmt_freshness,
    fmt_pct,
    fmt_reset,
    fmt_score,
    fmt_urgency,
)
from precis.load.claude import ClaudeProbe
from precis.load.codex import CodexProbe
from precis.load.devin import DevinProbe
from precis.load.kimi import KimiProbe
from precis.load.overlay import OVERLAY_ALIAS, DisplayOverlay, empty_overlay
from precis.load.overlay_store import read_overlay
from precis.load.pools import POOL_KEYS
from precis.load.readings import ProbeUnavailable, QuotaProbe, WindowReading
from precis.utils.llm.accounts import (
    DEFAULT_STALE_AFTER_S,
    Pool,
    list_pools,
    pool_stale_after_s,
    record_pool_report,
    report_is_stale,
)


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
    availability: AvailabilityReport
    serving: serving.ServingBlock
    hosts: hosts.HostsBlock
    #: Live probe readings (``--live`` / ``--record``); empty by default,
    #: when the view reads only the cached ledger.
    readings: tuple[WindowReading, ...] = ()
    pools_note: str | None = None
    recorded: tuple[Recorded, ...] = ()


def default_probes(store: Any | None) -> list[QuotaProbe]:
    from precis.utils.llm.kimi import make_usage_fetcher

    return [
        ClaudeProbe(store),
        CodexProbe(),
        AgyProbe(),
        KimiProbe(api_fetcher=make_usage_fetcher()),
        DevinProbe(),
    ]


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
        return PoolBook({}, "no database: pool ledger unavailable")
    try:
        return PoolBook(
            {p.provider: p for p in list_pools(store)},
            stale_after_s=pool_stale_after_s(store),
        )
    except _STORE_ERRORS as exc:
        name = type(exc).__name__
        return PoolBook({}, f"pool rows unreadable ({name})", error=name)


def _overlay(store: Any | None) -> DisplayOverlay:
    if store is None:
        return empty_overlay(
            OVERLAY_ALIAS, f"no database: overlay unavailable ({OVERLAY_ALIAS})"
        )
    return read_overlay(store)


#: Window lengths for a pool synthesised from a live reading when the
#: ledger has no row for it (offline ``--live``).
_LIVE_RULES = {
    "5h": "rolling:18000",
    "gemini-5h": "rolling:18000",
    "3p-5h": "rolling:18000",
    "7d": "rolling:604800",
    "week": "rolling:604800",
    "gemini-weekly": "rolling:604800",
    "3p-weekly": "rolling:604800",
    "month": "rolling:2592000",
}


def _transient(key: str, window: str) -> Pool:
    return Pool(
        provider=key,
        capacity=0,
        refill_per_sec=0.0,
        tokens=0.0,
        daily_cap=None,
        cls=None,
        unit="percent",
        limit_reported=None,
        used_reported=None,
        remaining_reported=None,
        reported_at=None,
        source=None,
        confidence=None,
        reset_rule=_LIVE_RULES.get(window),
        resets_at=None,
        expires_at=None,
        parked_until=None,
        stale=True,
    )


def fold_readings(
    book: PoolBook, readings: Sequence[WindowReading], now: datetime
) -> dict[str, Pool]:
    """The ledger rows with each numbered live reading standing in for its
    pool's stored report, judged by the ledger's own freshness rule. A
    reading older than the stored report leaves the row alone; a reading
    with no row becomes a transient pool (never written)."""
    pools = dict(book.pools)
    for r in readings:
        key = POOL_KEYS.get((r.vendor, r.window))
        if r.percent_left is None or key is None:
            continue
        base = pools.get(key) or _transient(key, r.window)
        if base.reported_at is not None and (
            r.measured_at is None or r.measured_at <= base.reported_at
        ):
            continue
        pools[key] = dataclasses.replace(
            base,
            used_reported=100.0 - r.percent_left,
            remaining_reported=r.percent_left,
            limit_reported=100.0,
            reported_at=r.measured_at,
            resets_at=r.resets_at,
            source="provider",
            stale=report_is_stale(
                r.measured_at, now=now, stale_after_s=book.stale_after_s
            ),
        )
    return pools


def _probe(probes: Sequence[QuotaProbe], now: datetime) -> list[WindowReading]:
    out: list[WindowReading] = []
    for probe in probes:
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
        out += found
    return out


def collect(
    store: Any | None,
    *,
    now: datetime | None = None,
    probes: Sequence[QuotaProbe] | None = None,
    live: bool = False,
    billing: Collection[str] | None = None,
    include_all: bool = False,
    groups: Collection[str] | None = None,
    exclude_vendors: Collection[str] | None = None,
    sort: str = "cleverness",
) -> LoadView:
    """Read the cached ledger and overlay; with ``live`` (or explicit
    ``probes``) also run the probes and fold their readings in. Nothing here
    raises for a missing database, file or CLI."""
    now = now or datetime.now(UTC)
    book = _pools(store)
    readings: list[WindowReading] = []
    if live or probes is not None:
        readings = _probe(probes if probes is not None else default_probes(store), now)
    serving_block = serving.read(store, now)
    serving_by_host = {s.host: s for s in serving_block.rows}
    report = evaluate_availability(
        _overlay(store),
        fold_readings(book, readings, now),
        now,
        billing=billing,
        include_all=include_all,
        serving=serving_by_host,
        groups=groups,
        exclude_vendors=exclude_vendors,
        sort=sort,
    )
    return LoadView(
        generated_at=now,
        availability=report,
        serving=serving_block,
        hosts=hosts.read(store, now),
        readings=tuple(readings),
        pools_note=book.note,
    )


def record(store: Any, view: LoadView) -> LoadView:
    """``--record``: pass each numbered reading with an existing percent pool to
    ``record_pool_report``. The only write; never creates a pool row."""
    book = _pools(store)
    done: list[Recorded] = []
    for r in view.readings:
        key = POOL_KEYS.get((r.vendor, r.window))
        if r.percent_left is None or key is None:
            continue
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


def _num(value: float | None, fmt: str) -> str:
    return fmt.format(value) if value is not None else "-"


_HEAD = (
    f"{'model':<24} {'ctx':>5} {'code':>5} {'reas':>5} {'rem':>5} {'time':>5} "
    f"{'urg':>6}  {'next reset':<28} {'admission':<28} [pool] freshness"
)


def _row(row: OfferingAvailability) -> str:
    adm = admission_text(row)
    if row.blocking_retry_at is not None:
        adm += f" until {fmt_at(row.blocking_retry_at)}"
    pool = f"[{row.binding_pool}]" if row.binding_pool else "[-]"
    fresh = (
        fmt_freshness(row.binding_freshness, row.binding_age_s)
        if row.binding_pool
        else "-"
    )
    line = (
        f"{row.label:<24} {fmt_ctx(row.context_window):>5} "
        f"{fmt_score(row.coding):>5} {fmt_score(row.reasoning):>5} "
        f"{fmt_pct(row.binding_credits_pct):>5} {fmt_pct(row.binding_time_pct):>5} "
        f"{fmt_urgency(row.binding_urgency):>6}  "
        f"{fmt_reset(row.binding_cadence, row.binding_resets_at):<28} "
        f"{adm:<28} {pool} {fresh}"
    )
    if row.missing_pools:
        line += f"  (no row: {', '.join(row.missing_pools)})"
    if row.run:
        line += f"  | {row.run}"
    return line


def _raw(w: WindowEval) -> str:
    adm = w.admission + (f", {w.advice}" if w.advice else "")
    return (
        f"{w.pool_key:<26} {fmt_pct(w.credits_remaining_pct):>5} "
        f"{fmt_pct(w.time_remaining_pct):>5} {fmt_urgency(w.urgency):>6}  "
        f"{fmt_reset(w.cadence, w.resets_at):<28} {adm:<28} "
        f"{fmt_freshness(w.freshness, w.age_s)}"
    )


def _probe_line(r: WindowReading, now: datetime) -> str:
    name = f"{r.vendor:<7} {r.window:<22}"
    if r.percent_left is None:
        return f"{name} unknown ({r.reason})"
    age = (now - r.measured_at).total_seconds() if r.measured_at else None
    return (
        f"{name} left {fmt_pct(r.percent_left):>4}  "
        f"reset {fmt_at(r.resets_at)}  {r.source}, {fmt_age(age)}"
    )


def render(view: LoadView) -> str:
    rep = view.availability
    out = [f"LOAD  {view.generated_at:%Y-%m-%d %H:%M}Z", ""]
    out.append(f"MODEL AVAILABILITY  (billing: {', '.join(rep.billing)})")
    if rep.overlay_error:
        out.append(f"! {rep.overlay_error}: showing raw pools")
    else:
        out.append(_HEAD)
        out += [_row(r) for r in rep.rows] or ["(no offering in this billing filter)"]
    if rep.overlay_error:
        out += ["", "RAW POOLS"]
        out += [_raw(w) for w in rep.raw_pools] or ["(no pool rows)"]
    if view.pools_note:
        out.append(f"note: {view.pools_note}")
    if view.readings:
        out += ["", "LIVE PROBES"]
        out += [_probe_line(r, view.generated_at) for r in view.readings]
    out += ["", "LOCAL INFERENCE"]
    if view.serving.note:
        out.append(f"unknown ({view.serving.note})")
    for s in view.serving.rows:
        out.append(
            f"{s.host:<14} running {_num(s.running, '{:.0f}'):>3}  "
            f"queued {_num(s.queued, '{:.0f}'):>3}  "
            f"kv {fmt_pct(None if s.kv_usage is None else s.kv_usage * 100):>4}  "
            f"{fmt_age(s.age_s)}{'  STALE' if s.stale else ''}"
        )
    out += ["", "HOSTS"]
    if view.hosts.note:
        out.append(f"unknown ({view.hosts.note})")
    for h in view.hosts.rows:
        out.append(
            f"{h.host:<14} load1 {_num(h.load1, '{:.2f}'):>6}  "
            f"mem {fmt_pct(h.mem_used_pct):>4}  "
            f"slices {_num(h.slices_running, '{:.0f}'):>3}  "
            f"{fmt_age(h.age_s)}{'  STALE' if h.stale else ''}"
        )
    if view.recorded:
        out += ["", "RECORDED"] + [f"{x.key}: {x.outcome}" for x in view.recorded]
    return "\n".join(out)


def _cell(value: object) -> str:
    return "-" if value is None or value == "" else str(value)


def to_toon(view: LoadView) -> str:
    """Two compact tab-delimited TOON tables via ``precis.format.toon.dump``."""
    from precis.format import toon

    rep = view.availability
    out = [
        f"# LOAD {view.generated_at:%Y-%m-%d %H:%M}Z  billing={','.join(rep.billing)}"
    ]
    if rep.overlay_error:
        out.append(f"# overlay_error: {rep.overlay_error}")
        raw_rows = [
            {
                "pool": _cell(w.pool_key),
                "rem": _cell(fmt_pct(w.credits_remaining_pct)),
                "time": _cell(fmt_pct(w.time_remaining_pct)),
                "urg": _cell(fmt_urgency(w.urgency)),
                "reset": _cell(fmt_reset(w.cadence, w.resets_at)),
                "status": _cell(w.admission + (f", {w.advice}" if w.advice else "")),
                "fresh": _cell(fmt_freshness(w.freshness, w.age_s)),
            }
            for w in rep.raw_pools
        ]
        out.append(
            toon.dump(
                raw_rows,
                schema=["pool", "rem", "time", "urg", "reset", "status", "fresh"],
            )
        )
    else:
        avail_rows = []
        for r in rep.rows:
            adm = admission_text(r)
            if r.blocking_retry_at is not None:
                adm += f" until {fmt_at(r.blocking_retry_at)}"
            fresh = (
                fmt_freshness(r.binding_freshness, r.binding_age_s)
                if r.binding_pool
                else "-"
            )
            avail_rows.append(
                {
                    "model": _cell(r.label),
                    "ctx": _cell(fmt_ctx(r.context_window)),
                    "code": _cell(fmt_score(r.coding)),
                    "reas": _cell(fmt_score(r.reasoning)),
                    "rem": _cell(fmt_pct(r.binding_credits_pct)),
                    "time": _cell(fmt_pct(r.binding_time_pct)),
                    "urg": _cell(fmt_urgency(r.binding_urgency)),
                    "reset": _cell(fmt_reset(r.binding_cadence, r.binding_resets_at)),
                    "status": _cell(adm),
                    "pool": _cell(r.binding_pool),
                    "fresh": _cell(fresh),
                    "run": _cell(r.run),
                }
            )
        out.append(
            toon.dump(
                avail_rows,
                schema=[
                    "model",
                    "ctx",
                    "code",
                    "reas",
                    "rem",
                    "time",
                    "urg",
                    "reset",
                    "status",
                    "pool",
                    "fresh",
                    "run",
                ],
            )
        )
    srv = {s.host: s for s in view.serving.rows}
    hst = {h.host: h for h in view.hosts.rows}
    host_rows = []
    for name in sorted(set(srv) | set(hst)):
        s = srv.get(name)
        h = hst.get(name)
        kv = None if s is None or s.kv_usage is None else fmt_pct(s.kv_usage * 100)
        age_s = h.age_s if h is not None else (s.age_s if s is not None else None)
        stale = (h.stale if h is not None else False) or (
            s.stale if s is not None else False
        )
        age_txt = fmt_age(age_s) + (" STALE" if stale else "")
        host_rows.append(
            {
                "host": _cell(name),
                "running": "-" if s is None else _cell(_num(s.running, "{:.0f}")),
                "queued": "-" if s is None else _cell(_num(s.queued, "{:.0f}")),
                "kv": _cell(kv),
                "load1": "-" if h is None else _cell(_num(h.load1, "{:.2f}")),
                "mem": "-" if h is None else _cell(fmt_pct(h.mem_used_pct)),
                "slices": "-" if h is None else _cell(_num(h.slices_running, "{:.0f}")),
                "age": _cell(age_txt),
            }
        )
    out += [
        "",
        toon.dump(
            host_rows,
            schema=[
                "host",
                "running",
                "queued",
                "kv",
                "load1",
                "mem",
                "slices",
                "age",
            ],
        ),
    ]
    return "\n".join(out)


def to_json(view: LoadView) -> str:
    def default(o: object) -> str:
        if isinstance(o, datetime):
            return o.isoformat()
        raise TypeError(f"not serialisable: {type(o).__name__}")

    return json.dumps(dataclasses.asdict(view), default=default, indent=2)
