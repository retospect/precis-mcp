"""LLM routing pages + the selector preview's data source.

``GET /api/llm/resolve`` mirrors :func:`~precis.utils.llm.router.resolve_selection`
over HTTP: given ``(model=alias, placement?, reasoning?, temperature?)`` it
returns what :func:`~precis.utils.llm.router.route` would actually pick,
without making a call. The shared ``_llm_selector.html.j2`` macro (used by
smartdraft's ask toolbar, and any future structured picker) fetches this on
every control change to render its live "→ model · placement" preview line.
Read-only, never raises — a bad/unknown alias comes back 200 with the row's
``error`` field set rather than a 4xx, so the widget can render the message
inline instead of special-casing a fetch failure.

``GET /llm`` / ``/llm/chain`` / ``/llm/op`` are the human read-only
baseline the operator reaches for first (gr484946): the only ``/llm/*``
paths that ever existed were the ``/factory`` editor's POST endpoints,
so the guessed GETs 404'd. ``/llm/chain`` renders the same live rung
table as the Models tab header (``_active_routing_ctx`` — resolved via
the same ``resolve_chain``/``resolve_model`` dispatch walks, so it can't
drift) plus the operator-override JSON and the per-op ``llm.op.*`` pins
that put a source on its own ladder (``_llm_op_pins_ctx``, gr623033);
``/llm/op`` the per-operation
routing rollup (``_llm_ops_ctx``). The chain table lazy-loads — the
shell paints, htmx fetches ``/llm/chain/panel`` (gr518162). Editing
stays on ``/status?tab=services`` — these pages link there.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)

from precis.load import availability
from precis.load import hosts as load_hosts
from precis.load import serving as load_serving
from precis.load.availability import AvailabilityReport, evaluate_availability
from precis.load.overlay import BILLING_CLASSES
from precis.load.overlay_store import read_overlay
from precis.load.plugin import _interpret_query, _row_matches
from precis.load.view import LoadView, to_json, to_toon
from precis.utils.llm import keyword_route
from precis.utils.llm.accounts import list_pools
from precis.utils.llm.router import (
    LlmRequest,
    Tier,
    _keyword_plan,
    resolve_selection,
)
from precis_web.deps import get_store, templates
from precis_web.routes.status import (
    _active_routing_ctx,
    _llm_chain_ctx,
    _llm_op_pins_ctx,
    _llm_ops_ctx,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/llm", tags=["llm"])

#: The read-only ``/llm`` section — see the module docstring.
pages = APIRouter(prefix="/llm", tags=["llm"])


def _parse_temperature(raw: str | None) -> float | None:
    """Best-effort float parse — junk or absent both degrade to ``None``
    rather than 400ing the preview fetch (mirrors
    :func:`~precis.utils.llm.router.llm_select_from_payload`'s leniency)."""
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except ValueError:
        return None


@router.get("/resolve")
async def resolve(
    request: Request,
    model: str = "big",
    placement: str | None = None,
    reasoning: str | None = None,
    temperature: str | None = None,
) -> JSONResponse:
    """Preview a structured ``(model=alias, placement, reasoning,
    temperature)`` selection — the JSON body is
    :func:`~precis.utils.llm.router.resolve_selection`'s return dict verbatim
    (``tier`` is rendered as its plain string value, already JSON-safe)."""
    row = resolve_selection(
        model,
        placement=placement or None,
        reasoning=reasoning or None,
        temperature=_parse_temperature(temperature),
    )
    return JSONResponse(row)


@pages.get("", response_class=HTMLResponse)
@pages.get("/", response_class=HTMLResponse)
async def llm_index(request: Request) -> RedirectResponse:
    """``/llm`` lands on the chain view — the routing baseline (gr484946)."""
    return RedirectResponse(url="/llm/chain", status_code=302)


@pages.get("/chain", response_class=HTMLResponse)
async def llm_chain(request: Request) -> HTMLResponse:
    """Per-tier live placement chains — the page is a shell: the rung
    cards lazy-load via ``GET /llm/chain/panel`` so the per-tier
    ``resolve_chain``/``resolve_model`` walks and the operator-override
    reads don't block the render (gr518162)."""
    return templates.TemplateResponse(
        request, "llm/chain.html.j2", {"active_tab": "llm"}
    )


@pages.get("/chain/panel", response_class=HTMLResponse)
async def llm_chain_panel(request: Request) -> HTMLResponse:
    """The chain cards themselves (htmx fragment): every rung's slot,
    model, transport and placement, as ``dispatch`` would walk them
    right now (``_active_routing_ctx``) — plus the cloud dial and any
    operator ``llm.chain.<tier>`` override JSON (``_llm_chain_ctx``),
    and the per-operation ``llm.op.<source>`` pins (``_llm_op_pins_ctx``)
    so a local rung an op steers to — which appears on no tier chain —
    shows where it actually serves (gr623033)."""
    store = get_store(request)
    ctx: dict[str, Any] = {}
    ctx.update(await asyncio.to_thread(_active_routing_ctx, store))
    ctx.update(await asyncio.to_thread(_llm_chain_ctx, store))
    ctx.update(await asyncio.to_thread(_llm_op_pins_ctx, store))
    return templates.TemplateResponse(request, "llm/_chain_panel.html.j2", ctx)


@pages.get("/op", response_class=HTMLResponse)
async def llm_op(request: Request) -> HTMLResponse:
    """Per-operation routing rollup — default vs effective model for
    every registered/observed call site (``_llm_ops_ctx``). Read-only;
    the Services tab owns the edits."""
    store = get_store(request)
    ctx: dict[str, Any] = {"active_tab": "llm"}
    ctx.update(await asyncio.to_thread(_llm_ops_ctx, store))
    return templates.TemplateResponse(request, "llm/op.html.j2", ctx)


#: ``?billing=`` values: the two named filters plus one billing class each.
_POOL_FILTERS = ("owned", "all", *sorted(BILLING_CLASSES))
_VALID_GROUPS = frozenset({"plan", "exec", "code"})
_VENDOR_CHOICES: tuple[tuple[str, str], ...] = (
    ("openai", "OpenAI"),
    ("claude", "Claude"),
    ("google", "Google"),
    ("moonshot", "Moonshot"),
    ("devin", "Devin"),
)


def _normalize_pool_params(
    *,
    billing: str,
    sort: str,
    group: str,
    exclude_vendor: str,
    q: str,
) -> tuple[str, str, str, list[str] | None, tuple[str, ...], tuple[str, ...]]:
    """Normalize URL query parameters and apply natural-language ``q`` hints."""
    if billing not in _POOL_FILTERS:
        billing = "owned"
    explicit_sort = sort if sort in availability.SORT_MODES else None
    explicit_group = group if group in _VALID_GROUPS else None
    groups_inferred, eff_sort, text_tokens = _interpret_query(
        q, group=explicit_group, sort=explicit_sort
    )
    if explicit_group is None and group and group != "all":
        parts = [g.strip() for g in group.split(",") if g.strip()]
        if parts and all(p in _VALID_GROUPS for p in parts):
            groups_inferred = parts
    eff_group = (
        groups_inferred[0]
        if groups_inferred and len(groups_inferred) == 1
        else ("all" if not groups_inferred else ",".join(groups_inferred))
    )
    excluded = tuple(
        dict.fromkeys(v.strip().lower() for v in exclude_vendor.split(",") if v.strip())
    )
    return billing, eff_sort, eff_group, groups_inferred, excluded, text_tokens


def _pools_view(
    store: Any,
    billing: str,
    *,
    sort: str = "pick",
    groups: list[str] | None = None,
    excluded: tuple[str, ...] = (),
    text_tokens: tuple[str, ...] = (),
) -> LoadView:
    """The shared evaluator + serving + hosts over the cached ledger (me8892398)."""
    from dataclasses import replace

    now = datetime.now(UTC)
    serving_block = load_serving.read(store, now)
    hosts_block = (
        load_hosts.read(store, now)
        if hasattr(store, "recent_heartbeats")
        else load_hosts.HostsBlock(())
    )
    serving_by_host = {s.host: s for s in serving_block.rows}
    report = evaluate_availability(
        read_overlay(store),
        list_pools(store),
        now,
        billing=None if billing in ("owned", "all") else (billing,),
        include_all=billing == "all",
        serving=serving_by_host,
        groups=groups,
        exclude_vendors=excluded or None,
        sort=sort,
    )
    if text_tokens and report.rows:
        matched = tuple(r for r in report.rows if _row_matches(r, text_tokens))
        report = replace(report, rows=matched)
    return LoadView(
        generated_at=now,
        availability=report,
        serving=serving_block,
        hosts=hosts_block,
    )


def _pools_report(
    store: Any,
    billing: str,
    *,
    sort: str = "pick",
    group: str | None = None,
    exclude_vendor: str | None = None,
) -> AvailabilityReport:
    """Back-compat helper returning just the AvailabilityReport."""
    groups = (
        [g.strip() for g in group.split(",") if g.strip()]
        if group and group != "all"
        else None
    )
    excluded = (
        tuple(v.strip() for v in exclude_vendor.split(",") if v.strip())
        if exclude_vendor
        else ()
    )
    return _pools_view(
        store, billing, sort=sort, groups=groups, excluded=excluded
    ).availability


def _pools_href(
    *,
    billing: str = "owned",
    sort: str = "pick",
    group: str = "all",
    excluded: tuple[str, ...] = (),
    q: str = "",
    base: str = "/llm/pools",
) -> str:
    from urllib.parse import urlencode

    params: list[tuple[str, str]] = []
    if billing != "owned":
        params.append(("billing", billing))
    if sort != "pick":
        params.append(("sort", sort))
    if group != "all":
        params.append(("group", group))
    if excluded:
        params.append(("exclude_vendor", ",".join(excluded)))
    if q.strip():
        params.append(("q", q.strip()))
    return f"{base}?{urlencode(params)}" if params else base


@pages.get("/pools", response_class=HTMLResponse)
async def llm_pools(
    request: Request,
    billing: str = "owned",
    sort: str = "",
    group: str = "",
    exclude_vendor: str = "",
    q: str = "",
) -> HTMLResponse:
    """Model availability from the cached ledger, without refreshing or spending."""
    billing, eff_sort, eff_group, groups, excluded, text_tokens = (
        _normalize_pool_params(
            billing=billing,
            sort=sort,
            group=group,
            exclude_vendor=exclude_vendor,
            q=q,
        )
    )
    view = await asyncio.to_thread(
        _pools_view,
        get_store(request),
        billing,
        sort=eff_sort,
        groups=groups,
        excluded=excluded,
        text_tokens=text_tokens,
    )
    live_hosts = [h for h in view.hosts.rows if not h.stale]
    stale_hosts = [h for h in view.hosts.rows if h.stale]
    return templates.TemplateResponse(
        request,
        "llm/pools.html.j2",
        {
            "active_tab": "llm",
            "view": view,
            "report": view.availability,
            "billing": billing,
            "sort": eff_sort,
            "group": eff_group,
            "excluded": excluded,
            "exclude_vendor": ",".join(excluded),
            "q": q.strip(),
            "vendor_choices": _VENDOR_CHOICES,
            "live_hosts": live_hosts,
            "stale_hosts": stale_hosts,
            "pools_href": _pools_href,
            "fmt": availability,
        },
    )


@pages.get("/pools.json", response_class=PlainTextResponse)
async def llm_pools_json(
    request: Request,
    billing: str = "owned",
    sort: str = "",
    group: str = "",
    exclude_vendor: str = "",
    q: str = "",
) -> PlainTextResponse:
    """Machine-readable JSON matching ``precis load --json``."""
    billing, eff_sort, _eff_group, groups, excluded, text_tokens = (
        _normalize_pool_params(
            billing=billing,
            sort=sort,
            group=group,
            exclude_vendor=exclude_vendor,
            q=q,
        )
    )
    view = await asyncio.to_thread(
        _pools_view,
        get_store(request),
        billing,
        sort=eff_sort,
        groups=groups,
        excluded=excluded,
        text_tokens=text_tokens,
    )
    return PlainTextResponse(to_json(view), media_type="application/json")


@pages.get("/pools.toon", response_class=PlainTextResponse)
async def llm_pools_toon(
    request: Request,
    billing: str = "owned",
    sort: str = "",
    group: str = "",
    exclude_vendor: str = "",
    q: str = "",
) -> PlainTextResponse:
    """Compact tab-separated TOON tables matching ``load/get``."""
    billing, eff_sort, _eff_group, groups, excluded, text_tokens = (
        _normalize_pool_params(
            billing=billing,
            sort=sort,
            group=group,
            exclude_vendor=exclude_vendor,
            q=q,
        )
    )
    view = await asyncio.to_thread(
        _pools_view,
        get_store(request),
        billing,
        sort=eff_sort,
        groups=groups,
        excluded=excluded,
        text_tokens=text_tokens,
    )
    return PlainTextResponse(to_toon(view), media_type="text/plain; charset=utf-8")


# ── keyword rules (precis.utils.llm.keyword_route) ──────────────────
#
# The ``/llm/rules`` section: list, add, disable and reorder the ordered
# (pattern → target) rules ``route()`` matches prompt text against, plus
# the ``/api/llm/keyword-route`` preview naming the rule a sample text
# fires and the plan it would dispatch. Writes hit ``llm_keyword_routes``
# directly and bust the snapshot so this process sees the edit at once.


def _scope_list(raw: str) -> list[str] | None:
    """A comma-joined scope field → a list, or ``None`` (matches all)."""
    vals = [v.strip() for v in raw.split(",") if v.strip()]
    return vals or None


def _add_rule(
    store: Any,
    *,
    pattern: str,
    is_regex: bool,
    target: dict[str, Any],
    sources: list[str] | None,
    tiers: list[str] | None,
    note: str,
) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO llm_keyword_routes "
            "(position, pattern, is_regex, target, sources, tiers, enabled, note) "
            "VALUES (COALESCE((SELECT max(position) FROM llm_keyword_routes), 0) "
            "+ 1, %s, %s, %s::jsonb, %s, %s, true, %s)",
            (
                pattern,
                is_regex,
                json.dumps(target),
                sources,
                tiers,
                note or None,
            ),
        )
    keyword_route.reset_cache()


def _toggle_rule(store: Any, rule_id: int, enabled: bool) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE llm_keyword_routes SET enabled = %s, updated_at = now() "
            "WHERE id = %s",
            (enabled, rule_id),
        )
    keyword_route.reset_cache()


def _move_rule(store: Any, rule_id: int, direction: str) -> None:
    """Swap ``rule_id`` with its neighbour in match order, then renumber
    ``position`` densely so ordering never drifts into gaps."""
    with store.pool.connection() as conn:
        ids = [
            int(r[0])
            for r in conn.execute(
                "SELECT id FROM llm_keyword_routes ORDER BY position, id"
            ).fetchall()
        ]
        if rule_id not in ids:
            return
        i = ids.index(rule_id)
        j = i - 1 if direction == "up" else i + 1
        if not 0 <= j < len(ids):
            return
        ids[i], ids[j] = ids[j], ids[i]
        conn.cursor().executemany(
            "UPDATE llm_keyword_routes SET position = %s, updated_at = now() "
            "WHERE id = %s",
            [(pos, rid) for pos, rid in enumerate(ids, 1)],
        )
    keyword_route.reset_cache()


def _target_from_form(target_kind: str, target_value: str) -> dict[str, Any] | None:
    """The rule ``target`` JSON from the add form — the ``llm.op.*``
    grammar. ``None`` ⇒ the form was malformed; the write is skipped."""
    value = target_value.strip()
    if target_kind == "model" and value:
        return {"model": value}
    if target_kind == "tier" and value in {t.value for t in Tier}:
        return {"tier": value}
    if target_kind == "chain" and value:
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            return None
        return {"chain": parsed} if isinstance(parsed, list) and parsed else None
    return None


@pages.get("/rules", response_class=HTMLResponse)
async def llm_rules(request: Request) -> HTMLResponse:
    """The keyword-routing rule list, in match order, with enable/reorder
    controls and the sample-text preview."""
    ctx: dict[str, Any] = {
        "active_tab": "llm",
        "kw_rules": await asyncio.to_thread(keyword_route.rules),
        "kw_tiers": [t.value for t in Tier],
    }
    return templates.TemplateResponse(request, "llm/rules.html.j2", ctx)


@pages.post("/rules/add", response_model=None)
async def llm_rule_add(
    request: Request,
    pattern: str = Form(...),
    is_regex: str = Form(""),
    target_kind: str = Form("model"),
    target_value: str = Form(""),
    sources: str = Form(""),
    tiers: str = Form(""),
    note: str = Form(""),
) -> RedirectResponse:
    """Append a keyword rule. A malformed pattern/target is a no-op."""
    store = get_store(request)
    try:
        target = _target_from_form(target_kind, target_value)
        if pattern.strip() and target is not None:
            await asyncio.to_thread(
                _add_rule,
                store,
                pattern=pattern.strip(),
                is_regex=is_regex == "on",
                target=target,
                sources=_scope_list(sources),
                tiers=_scope_list(tiers),
                note=note.strip(),
            )
    except Exception:
        log.warning("llm: rule add failed", exc_info=True)
    return RedirectResponse(url="/llm/rules", status_code=303)


@pages.post("/rules/toggle", response_model=None)
async def llm_rule_toggle(
    request: Request,
    rule_id: int = Form(...),
    enabled: str = Form(...),
) -> RedirectResponse:
    """Enable/disable one rule — disable is the operator's delete."""
    store = get_store(request)
    try:
        await asyncio.to_thread(
            _toggle_rule, store, rule_id, enabled.strip().lower() == "true"
        )
    except Exception:
        log.warning("llm: rule toggle failed", exc_info=True)
    return RedirectResponse(url="/llm/rules", status_code=303)


@pages.post("/rules/move", response_model=None)
async def llm_rule_move(
    request: Request,
    rule_id: int = Form(...),
    direction: str = Form(...),
) -> RedirectResponse:
    """Move one rule up/down in match order (first match wins)."""
    store = get_store(request)
    try:
        await asyncio.to_thread(_move_rule, store, rule_id, direction.strip().lower())
    except Exception:
        log.warning("llm: rule move failed", exc_info=True)
    return RedirectResponse(url="/llm/rules", status_code=303)


@router.get("/keyword-route")
async def keyword_route_preview(
    request: Request,
    text: str = "",
    source: str = "",
    tier: str = "",
) -> JSONResponse:
    """Preview which keyword rule a sample text fires and what it would
    dispatch — matched rule id/pattern/target plus the resolved plan (or
    the fallback reason when the target can't take the call). Read-only;
    a bad ``tier`` or an empty ``text`` degrades, never 4xxs."""
    rule = await asyncio.to_thread(
        keyword_route.match, text, source=source or None, tier=tier or None
    )
    row: dict[str, Any] = {"matched": rule is not None}
    if rule is None:
        return JSONResponse(row)
    row.update(rule_id=rule.rule_id, pattern=rule.pattern, target=rule.target)
    try:
        req_tier = Tier(tier)
    except ValueError:
        req_tier = Tier.BIG
    req = LlmRequest(tier=req_tier, prompt=text, source=source)
    plan = await asyncio.to_thread(_keyword_plan, rule, req)
    if isinstance(plan, str):
        row["fallback"] = plan
    else:
        ladder, model, plan_tier = plan
        row["model"] = model
        row["tier"] = plan_tier.value
        row["rungs"] = [
            {"model": r.model, "transport": r.transport.value} for r in ladder
        ]
    return JSONResponse(row)
