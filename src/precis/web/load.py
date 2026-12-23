"""Composable ``mcp-dispatch-web`` service for model availability (``/load``).

Exposes ``GET /load`` (HTML with unified headroom bullet bars), ``GET /load/toon``
and ``GET /load/json`` under the host's deny-by-default authentication umbrella
and shared :class:`~mcp_dispatch_web.ScopePolicy`. Read-only: never writes to
the database and declares zero public routes.
"""

from __future__ import annotations

import argparse
import dataclasses
import html
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

import anyio
import psycopg
from mcp_dispatch import Dispatch
from mcp_dispatch_web import (
    AppConfig,
    Authenticator,
    PasswordAuth,
    PasswordUser,
    Principal,
    ScopePolicy,
    StaticBearerAuth,
    WebApp,
    WebService,
    render_page,
)
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp

from precis.load import availability, view
from precis.load.availability import OfferingAvailability, WindowEval
from precis.load.overlay import BILLING_CLASSES
from precis.load.plugin import Load, _interpret_query, _row_matches

log = logging.getLogger(__name__)

LOAD_SCOPE = "load:read"
DEFAULT_FAIL_CLOSED_SCOPE = "admin"
MIN_SECRET_BYTES = 32

_POOL_FILTERS = ("owned", "all", *sorted(BILLING_CLASSES))
_VALID_GROUPS = frozenset({"plan", "exec", "code"})
_VENDOR_CHOICES: tuple[tuple[str, str], ...] = (
    ("openai", "OpenAI"),
    ("claude", "Claude"),
    ("google", "Google"),
    ("moonshot", "Moonshot"),
    ("devin", "Devin"),
)

_PAGE_CSS = """
.ld-top{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:baseline;gap:8px;margin-bottom:4px}
.ld-top h1{margin:0;font-size:1.55rem;letter-spacing:-.025em}
.ld-meta{font-size:12px;color:var(--muted);display:flex;flex-wrap:wrap;gap:8px}
.ld-meta a,.ld-pills a{color:var(--accent);text-decoration:none}
.ld-meta a:hover,.ld-pills a:hover{text-decoration:underline}
.ld-sub{font-size:12px;color:var(--muted);margin:0 0 10px}
.ld-search{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:10px}
.ld-search input[type=search]{flex:1;min-width:14rem;padding:5px 8px;border:1px solid var(--line);border-radius:4px;background:var(--bg);color:var(--fg);font:inherit}
.ld-search button{padding:5px 10px;border:1px solid var(--line);border-radius:4px;background:var(--bg);color:var(--fg);cursor:pointer;font-size:12px}
.ld-pills{font-size:12px;margin-bottom:14px;display:flex;flex-direction:column;gap:6px}
.ld-pill-row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.ld-vendor{padding:1px 6px;border:1px solid var(--line);border-radius:4px;font-size:12px;color:var(--muted)}
.ld-vendor-off{font-weight:700;text-decoration:line-through;color:var(--fg)}
.ld-formats{display:flex;align-items:center;gap:4px;padding-block:6px;border-bottom:1px solid var(--line);margin-top:12px}
.ld-formats a{font-size:.8125rem;font-weight:600;text-decoration:none;color:var(--muted);padding:6px 12px;border-radius:6px}
.ld-formats a:last-child:not([data-view]){margin-left:auto;color:var(--accent)}
.ld-formats a:hover,.ld-formats a[aria-current]{background:color-mix(in srgb,var(--accent) 10%,transparent);color:var(--accent)}
.ld-raw{max-width:100%;overflow:auto;line-height:1.55;font-size:.81rem;padding-block:10px}
.ld-wrap{overflow-x:auto;overflow-wrap:normal}
.ld-tbl td:nth-child(2){min-width:9rem}
table.ld-tbl{width:100%;border-collapse:collapse;font-size:13px;text-align:left}
table.ld-tbl th{font-size:11px;color:var(--muted);font-weight:600;border-bottom:1px solid var(--line);padding:6px 8px;white-space:nowrap}
table.ld-tbl td{border-bottom:1px solid var(--line);padding:6px 8px;vertical-align:middle}
.ld-mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;white-space:nowrap}
.ld-tier{font-size:11px;padding:1px 6px;border:1px solid var(--line);border-radius:4px;color:var(--muted);white-space:nowrap}
.ld-hr{display:inline-flex;align-items:center;gap:8px;white-space:nowrap}
.hr-bar{position:relative;display:inline-block;width:96px;height:10px;border-radius:3px;background:rgba(128,128,128,.18);vertical-align:middle;flex-shrink:0}
.hr-time{position:absolute;left:0;top:0;bottom:0;border-radius:3px;background:rgba(100,116,139,.44)}
.hr-cred{position:absolute;top:-2px;bottom:-2px;width:3px;border-radius:1.5px;transform:translateX(-50%)}
.hr-cred-quick{background:#16a34a}
.hr-cred-pace{background:#3b82f6}
.hr-cred-spare{background:#dc2626}
.hr-cred-muted{background:#64748b}
.ld-banner{padding:8px 10px;margin-bottom:12px;border:1px solid var(--warn);border-radius:4px;font-size:13px}
.ld-foot{margin-top:20px;padding-top:12px;border-top:1px solid var(--line);display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:16px;font-size:12px}
.ld-foot h2{margin:0 0 6px;font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
details.ld-win>summary{cursor:pointer;list-style:none}
details.ld-win>summary::-webkit-details-marker{display:none}
.ld-win-list{margin-top:4px;padding-left:14px;color:var(--muted);font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11px}
"""

_DEFAULT_STORE_CACHE: dict[str, Any] = {}


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _open_default_store(database_url: str | None = None) -> Any | None:
    """Open or reuse a read-only Store from *database_url* or ``PRECIS_DATABASE_URL``."""
    from precis.config import load_config
    from precis.store import Store

    dsn: str | None = database_url
    if not dsn:
        try:
            dsn = load_config().database_url
        except (ValueError, OSError):
            return None
    if not dsn:
        return None
    cached = _DEFAULT_STORE_CACHE.get(dsn)
    if cached is not None:
        return cached
    try:
        store = Store.connect(dsn)
    except (psycopg.Error, OSError, ValueError):
        return None
    _DEFAULT_STORE_CACHE[dsn] = store
    return store


def _resolve_request_store(
    request: Request, get_store: Callable[[], Any | None] | None
) -> Any | None:
    if get_store is not None:
        return get_store()
    app_state = getattr(request.app, "state", None)
    attached = getattr(app_state, "store", None) if app_state is not None else None
    if attached is not None:
        return attached
    return _open_default_store()


def _normalize_params(
    params: Mapping[str, str],
) -> tuple[str, str, str, tuple[str, ...], str]:
    """Only explicit, valid choices should survive a change of search text."""
    billing = (params.get("billing") or "owned").strip()
    if billing not in _POOL_FILTERS:
        billing = "owned"
    sort = (params.get("sort") or "").strip()
    if sort not in availability.SORT_MODES:
        sort = ""
    group = (params.get("group") or "").strip()
    if group != "all":
        parts = [g.strip() for g in group.split(",") if g.strip()]
        group = ",".join(parts) if all(g in _VALID_GROUPS for g in parts) else ""
    raw_excl = (params.get("exclude_vendor") or "").strip()
    excluded = tuple(
        dict.fromkeys(v.strip().lower() for v in raw_excl.split(",") if v.strip())
    )
    return billing, sort, group, excluded, (params.get("q") or "").strip()


def _selection(
    q: str, group: str, sort: str
) -> tuple[list[str] | None, str, tuple[str, ...]]:
    """Apply hints to the current results and highlights, never to the URLs."""
    groups, mode, tokens = _interpret_query(
        q, group=group if group in _VALID_GROUPS else None, sort=sort or None
    )
    if group:
        groups = None if group == "all" else group.split(",")
    return groups, mode, tokens


def _collect_filtered(
    store: Any | None,
    *,
    billing: str,
    sort: str,
    groups: list[str] | None,
    excluded: tuple[str, ...],
    text_tokens: tuple[str, ...],
) -> view.LoadView:
    """Collect the read-only LoadView from cached ledger/overlay and apply ``q`` tokens."""
    data = view.collect(
        store,
        live=False,
        billing=None if billing in ("owned", "all") else [billing],
        include_all=(billing == "all"),
        groups=groups,
        exclude_vendors=list(excluded) if excluded else None,
        sort=sort,
    )
    if text_tokens and data.availability.rows:
        matched = tuple(
            r for r in data.availability.rows if _row_matches(r, text_tokens)
        )
        data = dataclasses.replace(
            data,
            availability=dataclasses.replace(data.availability, rows=matched),
        )
    return data


def _href(base: str, params: Mapping[str, str]) -> str:
    query = urlencode({key: value for key, value in params.items() if value})
    return f"{base}?{query}" if query else base


def _render_bar(
    credits_pct: float | None,
    time_pct: float | None,
    urgency: float | None,
    advice: str | None,
) -> str:
    if credits_pct is None and time_pct is None:
        return ""
    if advice == "use quickly":
        tick_cls = "hr-cred-quick"
    elif advice == "use sparingly":
        tick_cls = "hr-cred-spare"
    elif urgency is not None:
        tick_cls = "hr-cred-pace"
    else:
        tick_cls = "hr-cred-muted"
    title = (
        f"Fill = window time left ({availability.fmt_pct(time_pct)}), "
        f"line = credits left ({availability.fmt_pct(credits_pct)})"
    )
    parts = [f'<span class="hr-bar" title="{_e(title)}">']
    if time_pct is not None:
        t_clamped = max(0.0, min(100.0, time_pct))
        parts.append(f'<span class="hr-time" style="width:{t_clamped:.1f}%"></span>')
    if credits_pct is not None:
        c_clamped = max(0.0, min(100.0, credits_pct))
        parts.append(
            f'<span class="hr-cred {tick_cls}" style="left:{c_clamped:.1f}%"></span>'
        )
    parts.append("</span>")
    return "".join(parts)


def _fmt_num(val: float | None) -> str:
    return f"{val:.0f}" if val is not None else "-"


def _render_raw_pools(raw_pools: tuple[WindowEval, ...]) -> str:
    if not raw_pools:
        return "<p class='muted'>No pools recorded.</p>"
    rows: list[str] = []
    for w in raw_pools:
        bar = _render_bar(
            w.credits_remaining_pct, w.time_remaining_pct, w.urgency, w.advice
        )
        nums = f"{_fmt_num(w.credits_remaining_pct)}/{_fmt_num(w.time_remaining_pct)}"
        urg = _e(availability.fmt_urgency(w.urgency))
        adv = f" <span class='muted'>{_e(w.advice)}</span>" if w.advice else ""
        reset = _e(availability.fmt_reset(w.cadence, w.resets_at))
        if w.retry_at is not None:
            reset += (
                f"<div class='muted'>Retry {_e(availability.fmt_at(w.retry_at))}</div>"
            )
        fresh = _e(availability.fmt_freshness(w.freshness, w.age_s))
        rows.append(
            "<tr>"
            f"<td class='ld-mono'>{_e(w.pool_key)}</td>"
            f"<td><span class='ld-hr ld-mono'>{bar}<span>{nums}</span>"
            f"<strong>{urg}</strong>{adv}</span></td>"
            f"<td class='ld-mono'>{reset}</td>"
            f"<td><strong>{_e(w.admission)}</strong></td>"
            f"<td class='muted'>{fresh}</td>"
            "</tr>"
        )
    return (
        "<div class='ld-wrap'><table class='ld-tbl'><thead><tr>"
        "<th>Pool</th><th>Headroom (cred/time · urg)</th><th>Reset / retry (UTC)</th>"
        "<th>Admission</th><th>Freshness</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div>"
    )


def _render_model_cell(row: OfferingAvailability) -> str:
    pool_tag = (
        f" <span class='muted ld-mono'>[{_e(row.binding_pool)}]</span>"
        if row.binding_pool
        else ""
    )
    if len(row.windows) > 1:
        sub_lines = "".join(
            f"<div>{_e(w.pool_key)}: {_fmt_num(w.credits_remaining_pct)}/"
            f"{_fmt_num(w.time_remaining_pct)} {_e(availability.fmt_urgency(w.urgency))}"
            f" · {_e(w.admission)}{', ' + _e(w.advice) if w.advice else ''}"
            f" · {_e(availability.fmt_freshness(w.freshness, w.age_s))}</div>"
            for w in row.windows
        )
        head = (
            f"<details class='ld-win'><summary>▸ <strong>{_e(row.label)}</strong>"
            f"{pool_tag}</summary><div class='ld-win-list'>{sub_lines}</div></details>"
        )
    else:
        head = f"<strong>{_e(row.label)}</strong>{pool_tag}"
    if row.missing_pools:
        miss = _e(", ".join(row.missing_pools))
        head += f"<div class='muted'>no row: {miss}</div>"
    return head


def _render_offerings_table(rows_data: tuple[OfferingAvailability, ...]) -> str:
    if not rows_data:
        return "<p class='muted'>No matching offerings.</p>"
    body_rows: list[str] = []
    for row in rows_data:
        tier = (
            f"<span class='ld-tier'>{_e(row.group)}</span>"
            if row.group
            else "<span class='muted'>-</span>"
        )
        model_html = _render_model_cell(row)
        ctx_str = _e(availability.fmt_ctx(row.context_window))
        scores = (
            f"{_e(availability.fmt_score(row.coding))}/"
            f"{_e(availability.fmt_score(row.reasoning))}"
        )
        adm = _e(availability.admission_text(row))
        if row.binding_credits_pct is not None or row.binding_time_pct is not None:
            bar = _render_bar(
                row.binding_credits_pct,
                row.binding_time_pct,
                row.binding_urgency,
                row.advice,
            )
            nums = (
                f"{_fmt_num(row.binding_credits_pct)}/{_fmt_num(row.binding_time_pct)}"
            )
            urg = _e(availability.fmt_urgency(row.binding_urgency))
            headroom = (
                f"<span class='ld-hr ld-mono'>{bar}<span>{nums}</span>"
                f"<strong>{urg}</strong><span><strong>{adm}</strong></span></span>"
            )
        else:
            urg_part = (
                f" <strong class='ld-mono'>{_e(availability.fmt_urgency(row.binding_urgency))}</strong>"
                if row.binding_urgency is not None
                else ""
            )
            headroom = f"<strong>{adm}</strong>{urg_part}"
        reset = _e(availability.fmt_reset(row.binding_cadence, row.binding_resets_at))
        if row.blocking_retry_at is not None:
            reset += f"<div class='muted'>Retry {_e(availability.fmt_at(row.blocking_retry_at))}</div>"
        fresh = (
            _e(availability.fmt_freshness(row.binding_freshness, row.binding_age_s))
            if row.binding_pool
            else "-"
        )
        run_cmd = f"<code>{_e(row.run)}</code>" if row.run else "-"
        body_rows.append(
            f"<tr data-offering='{_e(row.key)}'>"
            f"<td>{tier}</td><td>{model_html}</td>"
            f"<td class='ld-mono'>{ctx_str}</td><td class='ld-mono'>{scores}</td>"
            f"<td>{headroom}</td><td class='ld-mono'>{reset}</td>"
            f"<td class='muted'>{fresh}</td><td class='ld-mono'>{run_cmd}</td>"
            "</tr>"
        )
    return (
        "<div class='ld-wrap'><table class='ld-tbl'><thead><tr>"
        "<th>Tier</th><th>Model</th><th>Ctx</th><th>Code/Reas</th>"
        "<th>Headroom (cred/time · urg)</th><th>Reset (UTC)</th>"
        "<th>Fresh</th><th>Run</th></tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody></table></div>"
    )


def _render_pills(
    *,
    prefix: str,
    params: dict[str, str],
    excluded: tuple[str, ...],
    billing_list: tuple[str, ...],
) -> str:
    groups, sort, _ = _selection(params["q"], params["group"], params["sort"])
    group = ",".join(groups) if groups else "all"

    def _group_links(
        label: str,
        choices: Sequence[tuple[str, str]],
        current: str,
        key: str,
    ) -> str:
        items: list[str] = []
        for val, title in choices:
            if current == val:
                items.append(f"<strong>{_e(title)}</strong>")
            else:
                url = _href(prefix, params | {key: val})
                items.append(
                    f"<a aria-label='{_e(label)} {_e(title)}' href='{_e(url)}'>{_e(title)}</a>"
                )
        return f"<span><span class='muted'>{label}:</span> {' · '.join(items)}</span>"

    row1 = " <span class='muted'>|</span> ".join(
        (
            _group_links(
                "Group",
                (("all", "All"), ("plan", "Plan"), ("exec", "Exec"), ("code", "Code")),
                group,
                "group",
            ),
            _group_links(
                "Sort",
                (
                    ("pick", "Pick"),
                    ("cleverness", "Cleverness"),
                    ("urgency", "Urgency"),
                    ("coding", "Coding"),
                    ("reasoning", "Reasoning"),
                ),
                sort,
                "sort",
            ),
            _group_links(
                "Billing",
                (("", "Owned"), ("all", "All"), ("metered", "Metered")),
                params["billing"],
                "billing",
            )
            + f" <span class='muted'>({_e(', '.join(billing_list))})</span>",
        )
    )

    vendor_chips: list[str] = []
    for v_key, v_label in _VENDOR_CHOICES:
        active = v_key in excluded
        next_excl = (
            [v for v in excluded if v != v_key] if active else [*excluded, v_key]
        )
        url = _href(prefix, params | {"exclude_vendor": ",".join(next_excl)})
        cls = "ld-vendor ld-vendor-off" if active else "ld-vendor"
        action = "Include" if active else "Exclude"
        vendor_chips.append(
            f"<a class='{cls}' aria-label='{action} {_e(v_label)}' href='{_e(url)}'>{_e(v_label)}</a>"
        )

    row2 = f"<span class='muted'>Exclude vendor:</span> {' '.join(vendor_chips)}"
    return (
        "<div class='ld-pills'>"
        f"<div class='ld-pill-row'>{row1}</div>"
        f"<div class='ld-pill-row'>{row2}</div>"
        "</div>"
    )


def _render_footer(data: view.LoadView) -> str:
    live_hosts = [h for h in data.hosts.rows if not h.stale]
    stale_hosts = [h for h in data.hosts.rows if h.stale]
    if not (data.serving.rows or live_hosts or stale_hosts):
        return ""
    if data.serving.rows:
        srv_lines = "".join(
            f"<div class='ld-mono {'muted' if s.stale else ''}'>"
            f"<strong>{_e(s.host)}</strong>: {_fmt_num(s.running)} running · "
            f"{_fmt_num(s.queued)} queued · "
            f"{f'{s.kv_usage * 100:.0f}%' if s.kv_usage is not None else '-'} kv · "
            f"{_e(availability.fmt_age(s.age_s))}{' STALE' if s.stale else ''}</div>"
            for s in data.serving.rows
        )
    else:
        srv_lines = f"<span class='muted'>{_e(data.serving.note or 'none')}</span>"

    host_parts: list[str] = []
    if live_hosts:
        live_items = " &nbsp; ".join(
            f"<span><strong>{_e(h.host)}</strong> load "
            f"{f'{h.load1:.2f}' if h.load1 is not None else '-'} · mem "
            f"{_e(availability.fmt_pct(h.mem_used_pct))} · "
            f"{_e(availability.fmt_age(h.age_s))}</span>"
            for h in live_hosts
        )
        host_parts.append(f"<div class='ld-mono'>{live_items}</div>")
    else:
        host_parts.append(
            f"<span class='muted'>{_e(data.hosts.note or 'no live hosts')}</span>"
        )
    if stale_hosts:
        stale_names = ", ".join(
            f"{h.host} ({availability.fmt_age(h.age_s)})" for h in stale_hosts
        )
        host_parts.append(
            f"<details class='ld-win muted'><summary>{len(stale_hosts)} stale host(s)</summary>"
            f"<div class='ld-win-list'>{_e(stale_names)}</div></details>"
        )
    return (
        "<div class='ld-foot'>"
        f"<div><h2>Local inference</h2>{srv_lines}</div>"
        f"<div><h2>Cluster hosts</h2>{''.join(host_parts)}</div>"
        "</div>"
    )


def render_load_html(
    data: view.LoadView,
    *,
    prefix: str = "/load",
    billing: str = "owned",
    sort: str = "",
    group: str = "",
    excluded: tuple[str, ...] = (),
    q: str = "",
    display: str = "table",
) -> str:
    """Render the body HTML for the model availability page (CSP-safe, zero JS)."""
    report = data.availability
    ts = data.generated_at.strftime("%Y-%m-%d %H:%MZ")
    if display not in {"toon", "json"}:
        display = "table"
    filters = {
        "billing": billing if billing != "owned" else "",
        "sort": sort,
        "group": group,
        "exclude_vendor": ",".join(excluded),
        "q": q,
    }
    params = filters | {"format": display if display != "table" else ""}
    links: list[str] = []
    for mode, label in (("table", "Table"), ("toon", "TOON"), ("json", "JSON")):
        url = _href(prefix, filters if mode == "table" else filters | {"format": mode})
        active = " aria-current='page'" if mode == display else ""
        links.append(f"<a data-view='{mode}' href='{_e(url)}'{active}>{label}</a>")
    if display != "table":
        raw_url = _href(f"{prefix}/{display}", filters)
        links.append(f"<a href='{_e(raw_url)}'>Raw {display.upper()}</a>")
    formats = f"<nav class='ld-formats' aria-label='View format'>{''.join(links)}</nav>"
    hidden = "".join(
        f"<input type='hidden' name='{name}' value='{_e(value)}'/>"
        for name, value in params.items()
        if value and name != "q"
    )
    reset_url = _href(prefix, {"format": params["format"]})
    reset_link = (
        f"<a href='{_e(reset_url)}' class='muted'>Reset</a>"
        if any(filters.values())
        else ""
    )

    if display != "table":
        raw = view.to_toon(data) if display == "toon" else view.to_json(data)
        main_tbl = f"<pre class='ld-raw' tabindex='0'>{_e(raw)}</pre>"
    elif report.overlay_error:
        main_tbl = (
            f"<div class='ld-banner' role='alert'><strong>{_e(report.overlay_error)}</strong>: "
            f"showing raw pools.</div>{_render_raw_pools(report.raw_pools)}"
        )
    else:
        main_tbl = _render_offerings_table(report.rows)

    pills = _render_pills(
        prefix=prefix,
        params=params,
        excluded=excluded,
        billing_list=report.billing,
    )
    footer = _render_footer(data)
    return (
        f"<style>{_PAGE_CSS}</style>"
        "<div class='ld-top'><h1>LLMs</h1>"
        f"<div class='ld-meta'><span>Cached {_e(ts)}</span></div></div>"
        "<p class='ld-sub'>The bar shows time remaining. The line shows remaining credits.</p>"
        f"<form method='get' action='{_e(prefix)}' class='ld-search'>{hidden}"
        f"<input type='search' name='q' value='{_e(q)}' "
        "aria-label='Search models' placeholder='Search models or describe a task'/>"
        f"<button type='submit'>Search</button>{reset_link}</form>"
        f"{pills}{formats}{main_tbl}{footer}"
    )


def make_service(
    get_store: Callable[[], Any | None] | None = None,
    *,
    prefix: str = "/load",
    scopes: frozenset[str] = frozenset({LOAD_SCOPE}),
    renderer: Callable[[Request, str, str], HTMLResponse] = render_page,
) -> WebService:
    """Build the authenticated, read-only ``WebService`` for ``/load``."""

    async def _load_data(
        request: Request,
    ) -> tuple[view.LoadView, str, str, str, tuple[str, ...], str]:
        billing, sort, group, excluded, q = _normalize_params(request.query_params)
        groups, mode, tokens = _selection(q, group, sort)
        store = _resolve_request_store(request, get_store)
        data = await anyio.to_thread.run_sync(
            lambda: _collect_filtered(
                store,
                billing=billing,
                sort=mode,
                groups=groups,
                excluded=excluded,
                text_tokens=tokens,
            )
        )
        return data, billing, sort, group, excluded, q

    async def handle_html(request: Request) -> HTMLResponse:
        data, billing, sort, group, excluded, q = await _load_data(request)
        body = render_load_html(
            data,
            prefix=prefix,
            billing=billing,
            sort=sort,
            group=group,
            excluded=excluded,
            q=q,
            display=request.query_params.get("format", "table"),
        )
        return renderer(request, "LLMs", body)

    async def handle_toon(request: Request) -> PlainTextResponse:
        data, *_ = await _load_data(request)
        return PlainTextResponse(
            view.to_toon(data), media_type="text/plain; charset=utf-8"
        )

    async def handle_json(request: Request) -> Response:
        data, *_ = await _load_data(request)
        return Response(
            view.to_json(data), media_type="application/json; charset=utf-8"
        )

    return WebService(
        prefix=prefix,
        kind="load",
        nav="LLMs",
        scopes=scopes,
        routes=(
            Route("/", handle_html, methods=["GET"]),
            Route("/toon", handle_toon, methods=["GET"]),
            Route("/json", handle_json, methods=["GET"]),
        ),
    )


class DualAuth:
    """Composite authenticator pairing browser cookies with Bearer ``/mcp`` tokens."""

    def __init__(
        self,
        cookie_auth: Authenticator,
        bearer_auth: Authenticator | None = None,
    ) -> None:
        self._cookie = cookie_auth
        self._bearer = bearer_auth

    def authenticate_bearer(self, token: str) -> Principal | None:
        """Delegate Bearer verification to *bearer_auth*, if configured."""
        if self._bearer is None:
            return None
        return self._bearer.authenticate_bearer(token)

    def authenticate_cookie(self, request: Request) -> Principal | None:
        """Delegate browser session cookie verification to *cookie_auth*."""
        return self._cookie.authenticate_cookie(request)

    def login_path(self) -> str | None:
        """Return the browser login path from *cookie_auth*."""
        return self._cookie.login_path()

    def auth_routes(self) -> Sequence[Route]:
        """Return the browser auth routes from *cookie_auth*."""
        return self._cookie.auth_routes()


def default_scope_policy(
    extra_kinds: Mapping[str, frozenset[str]] | None = None,
) -> ScopePolicy:
    """Fail-closed ``ScopePolicy`` requiring explicit ``load:read`` and ``admin`` default."""
    kinds: dict[str, frozenset[str]] = {"load": frozenset({LOAD_SCOPE})}
    if extra_kinds:
        kinds.update({k: frozenset(v) for k, v in extra_kinds.items()})
    return ScopePolicy(
        kinds,
        default_scopes=frozenset({DEFAULT_FAIL_CLOSED_SCOPE}),
    )


def build_web_app(
    *,
    store: Any | None = None,
    get_store: Callable[[], Any | None] | None = None,
    auth: Authenticator | None = None,
    policy: ScopePolicy | None = None,
    public_origin: str = "http://127.0.0.1:8000",
    trusted_proxies: frozenset[str] = frozenset(),
    site_title: str = "Précis Load",
    extra_services: Sequence[WebService] = (),
    mount_mcp: bool = True,
) -> WebApp:
    """Build a composed :class:`WebApp` mounting ``/load`` and stateless ``/mcp``."""
    store_getter = get_store or (lambda: store)
    dispatch = Dispatch(builtin_skills=False)
    dispatch.add("load", Load)

    def _make_call(_principal: Principal) -> Any:
        return nullcontext(SimpleNamespace(store=store_getter()))

    services = (make_service(store_getter), *extra_services)
    eff_policy = policy if policy is not None else default_scope_policy()
    return WebApp(
        dispatch,
        services,
        auth=auth,
        policy=eff_policy,
        config=AppConfig(
            site_title=site_title,
            public_origin=public_origin,
            trusted_proxies=trusted_proxies,
            make_call=_make_call,
            mount_mcp=mount_mcp,
        ),
    )


def _read_secret(
    cfg: Mapping[str, str],
    env_key: str,
    file_key: str,
    *,
    required: bool,
) -> str | None:
    """Read a secret from *env_key* or *file_key* (mode 600 file), failing loud."""
    direct = (cfg.get(env_key) or "").strip()
    path_raw = (cfg.get(file_key) or "").strip()
    if direct and path_raw:
        raise ValueError(f"Set only one of {env_key} or {file_key}, not both.")
    if path_raw:
        try:
            value = Path(path_raw).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ValueError(f"Cannot read {file_key} ({path_raw!r}): {exc}") from None
        if not value:
            raise ValueError(f"{file_key} ({path_raw!r}) is empty.")
        return value
    if direct:
        return direct
    if required:
        raise ValueError(f"Missing required secret: set {env_key} or {file_key}.")
    return None


def build_prod_web_app(
    env: Mapping[str, str] | None = None, *, mount_mcp: bool = True
) -> WebApp:
    """Build the production :class:`WebApp` from environment variables / secret files.

    Required configuration (fails loud — never drops into ``auth=None``):
    - ``PRECIS_WEB_PUBLIC_ORIGIN`` (e.g. ``https://precis.example.ts.net:8443``)
    - ``PRECIS_WEB_USER`` (e.g. ``reto``)
    - ``PRECIS_WEB_PASSWORD_HASH`` or ``PRECIS_WEB_PASSWORD_HASH_FILE``
    - ``PRECIS_WEB_SECRET`` or ``PRECIS_WEB_SECRET_FILE`` (at least 32 UTF-8 bytes)

    Optional configuration:
    - ``PRECIS_WEB_USER_SCOPES`` (default ``load:read``)
    - ``PRECIS_WEB_BEARER_TOKEN`` or ``PRECIS_WEB_BEARER_TOKEN_FILE``
    - ``PRECIS_WEB_BEARER_SCOPES`` (default ``load:read``)
    - ``PRECIS_WEB_TRUSTED_PROXIES`` (e.g. ``127.0.0.1,::1`` behind Tailscale serve)
    - ``PRECIS_WEB_SITE_TITLE`` (default ``Précis Load``)
    - ``PRECIS_DATABASE_URL`` or ``PRECIS_DATABASE_URL_FILE``
    """
    cfg = os.environ if env is None else env
    origin = (cfg.get("PRECIS_WEB_PUBLIC_ORIGIN") or "").strip()
    user = (cfg.get("PRECIS_WEB_USER") or "").strip()
    if not origin:
        raise ValueError("Missing required PRECIS_WEB_PUBLIC_ORIGIN.")
    if not user:
        raise ValueError("Missing required PRECIS_WEB_USER.")
    if cfg.get("PRECIS_WEB_CREDENTIAL_FILE", "").strip():
        raise ValueError(
            "Managed credentials require the standalone precis-web server."
        )
    pw_hash = _read_secret(
        cfg, "PRECIS_WEB_PASSWORD_HASH", "PRECIS_WEB_PASSWORD_HASH_FILE", required=True
    )
    secret_raw = _read_secret(
        cfg, "PRECIS_WEB_SECRET", "PRECIS_WEB_SECRET_FILE", required=True
    )
    assert pw_hash is not None and secret_raw is not None
    secret_bytes = secret_raw.encode("utf-8")
    if len(secret_bytes) < MIN_SECRET_BYTES:
        raise ValueError(
            f"PRECIS_WEB_SECRET must be at least {MIN_SECRET_BYTES} bytes."
        )

    scopes_raw = (cfg.get("PRECIS_WEB_USER_SCOPES") or LOAD_SCOPE).strip()
    user_scopes = frozenset(s.strip() for s in scopes_raw.split(",") if s.strip())
    users = {user: PasswordUser(pw_hash, user_scopes)}
    browser = PasswordAuth(users, secret_bytes, public_origin=origin)
    bearer_tok = _read_secret(
        cfg,
        "PRECIS_WEB_BEARER_TOKEN",
        "PRECIS_WEB_BEARER_TOKEN_FILE",
        required=False,
    )
    bearer_auth: Authenticator | None = None
    if bearer_tok:
        bearer_scopes_raw = (cfg.get("PRECIS_WEB_BEARER_SCOPES") or LOAD_SCOPE).strip()
        bearer_scopes = frozenset(
            s.strip() for s in bearer_scopes_raw.split(",") if s.strip()
        )
        bearer_auth = StaticBearerAuth(
            {bearer_tok: Principal("mcp-client", bearer_scopes)}
        )

    dsn_override = _read_secret(
        cfg, "PRECIS_DATABASE_URL", "PRECIS_DATABASE_URL_FILE", required=False
    )
    proxies_raw = (cfg.get("PRECIS_WEB_TRUSTED_PROXIES") or "").strip()
    trusted_proxies = frozenset(p.strip() for p in proxies_raw.split(",") if p.strip())
    title = (cfg.get("PRECIS_WEB_SITE_TITLE") or "Précis Load").strip()
    auth = DualAuth(browser, bearer_auth)
    return build_web_app(
        get_store=lambda: _open_default_store(dsn_override),
        auth=auth,
        mount_mcp=mount_mcp,
        public_origin=origin,
        trusted_proxies=trusted_proxies,
        site_title=title,
    )


def create_prod_app(env: Mapping[str, str] | None = None) -> ASGIApp:
    """ASGI factory for production launch.

    Prefer ``python -m precis.web.load --host 127.0.0.1 --port <PORT>``, which
    invokes :meth:`WebApp.serve` and unconditionally passes
    ``proxy_headers=False``. If launching via uvicorn directly, always pass
    ``--no-proxy-headers``:
    ``uvicorn precis.web.load:create_prod_app --factory --host 127.0.0.1 --port <PORT> --no-proxy-headers``.
    """
    return build_prod_web_app(env).asgi


def main(argv: Sequence[str] | None = None) -> int:
    """Run the production ``/load`` + ``/mcp`` server with ``proxy_headers=False``."""
    parser = argparse.ArgumentParser(
        prog="python -m precis.web.load",
        description="Serve the authenticated Précis /load web page and /mcp endpoint.",
    )
    parser.add_argument(
        "--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)."
    )
    parser.add_argument(
        "--port", type=int, default=8080, help="Bind port (default 8080)."
    )
    args = parser.parse_args(argv)
    app = build_prod_web_app()
    app.serve(host=args.host, port=args.port)
    return 0


#: Entry point target for ``[project.entry-points."mcp_dispatch.web"]``.
service: WebService = make_service()

if __name__ == "__main__":
    raise SystemExit(main())

__all__ = [
    "DEFAULT_FAIL_CLOSED_SCOPE",
    "LOAD_SCOPE",
    "MIN_SECRET_BYTES",
    "DualAuth",
    "build_prod_web_app",
    "build_web_app",
    "create_prod_app",
    "default_scope_policy",
    "main",
    "make_service",
    "render_load_html",
    "service",
]
