"""Per-host local-LLM advertisement — discover this host's llama-swap models and
advertise them as ``served_by`` cards + ``resource_slots``, so the router can
route to them **directly** (bypassing the litellm proxy).

Runs in the per-host heartbeat (:func:`precis.workers.heartbeat._report_resource_slots`),
alongside the capability probe: each worker polls its OWN loopback llama-swap
``/v1/models``, reads ``--parallel`` from the local llama-swap config for each
model's slot capacity, and reconciles its ``served_by`` entries + slots. There is
**no feature flag** — a host with no local llama-swap answering is a no-op (the
probe fails and nothing is written). Decentralised: each host owns only its own
``served_by`` entry on a shared card, so the agent host + the GPU node both serving
the same 27B advertise into one card without clobbering each other's endpoint.

On a copied database the cards live in core (``core.record`` of type ``llm``,
the old ``refs.meta`` as its data) and are read and written there through
``mcp_dispatch_pg.Content``; the old ``refs`` table is frozen (gr8888550).

Design-of-record: ``local-model-router-integration`` (git-only).
"""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from precis.llm_catalog import LLM_KIND, build_meta, synced_offerings, upsert_card
from precis.workers.llm_reconcile import llm_served_slots_from_cards

if TYPE_CHECKING:
    from mcp_dispatch_pg import Content, Record

    from precis.store.store import Store

log = logging.getLogger(__name__)

#: The OS-default llama-swap loopback port (llama_swap_port_{macos,linux} in the
#: overlay). Overridden by ``PRECIS_LOCAL_SERVE_URL`` (config, not a flag).
_DEFAULT_PORT: dict[str, int] = {"Darwin": 11445, "Linux": 11444}


def local_serve_url() -> str | None:
    """This host's local llama-swap OpenAI base URL (``…/v1``).

    ``$PRECIS_LOCAL_SERVE_URL`` wins; else the OS-default loopback port. ``None``
    when the OS is unrecognised (no default) — the caller then no-ops.
    """
    env = os.environ.get("PRECIS_LOCAL_SERVE_URL")
    if env:
        return env.rstrip("/")
    port = _DEFAULT_PORT.get(platform.system())
    return f"http://127.0.0.1:{port}/v1" if port else None


def _get_json(url: str, timeout: float = 6.0) -> Any:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    # Loopback only (127.0.0.1) — not an agent-supplied URL, so safe_fetch's SSRF
    # guard doesn't apply; the base url is OS/env-derived, never user input.
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def discover_local_models(base_url: str) -> dict[str, int] | None:
    """GET ``{base_url}/models`` → ``{model_id: max_parallel}``.

    Returns ``None`` on a probe failure (transient — the caller must NOT retract a
    real advertisement on a blip); ``{}`` when the server answers with no models
    (definitively empty → retract). ``max_parallel`` is read from the local
    llama-swap config (``--parallel``), defaulting to 1 where unknown.
    """
    try:
        data = _get_json(base_url.rstrip("/") + "/models")
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return None
    ids = [
        m["id"]
        for m in (data or {}).get("data", [])
        if isinstance(m, dict) and m.get("id")
    ]
    parallel = _parallel_by_model()
    return {mid: parallel.get(mid, 1) for mid in ids}


def _parallel_by_model() -> dict[str, int]:
    """Best-effort: per-model ``--parallel`` from the local llama-swap config.

    Path from ``$PRECIS_LOCAL_SERVE_CONFIG`` (default ``/etc/llama-swap/config.yaml``).
    Returns ``{}`` when the config is absent / unreadable / unparseable — the
    caller then defaults every model to a slot capacity of 1 (safe: a ``parallel=1``
    backend must not be over-advertised).
    """
    path = os.environ.get("PRECIS_LOCAL_SERVE_CONFIG", "/etc/llama-swap/config.yaml")
    try:
        import yaml  # llama-swap config is YAML; PyYAML is a runtime dep

        with open(path, encoding="utf-8") as fh:
            cfg = yaml.safe_load(fh) or {}
    except (OSError, ImportError, ValueError):
        return {}
    except Exception:
        log.warning(
            "llm_serving: could not parse %s for --parallel", path, exc_info=True
        )
        return {}
    out: dict[str, int] = {}
    for name, spec in (cfg.get("models") or {}).items():
        cmd = spec.get("cmd", "") if isinstance(spec, dict) else ""
        match = re.search(r"--parallel\s+(\d+)", str(cmd))
        if match:
            out[str(name)] = max(1, int(match.group(1)))
    return out


def _auto_prose(model_id: str) -> str:
    """Stable capability prose for an auto-discovered card — deliberately does NOT
    name hosts (those live in ``served_by``), so the embedding doesn't churn as
    hosts come and go."""
    return (
        f"Local model `{model_id}` — auto-discovered on the cluster's llama-swap. "
        "Directly addressable by this model_id; bind the SMALL tier "
        "(`PRECIS_SUMMARIZE_MODEL`) or an `llm.chain.big` operator override to "
        "route to it."
    )


def _served_by_signature(served: list[dict[str, Any]]) -> frozenset[tuple[Any, ...]]:
    """Order-insensitive fingerprint of a ``served_by`` list.

    The rebuild filters out this host's OLD entry then appends its NEW entry at
    the end, so a plain list ``==`` against the stored value can differ purely
    by ordering when other hosts have entries on the same card. Compare as a
    set of sorted-item tuples instead, so the dirty-check below only fires a
    write when the served_by content actually changed.
    """
    return frozenset(tuple(sorted(e.items())) for e in served)


@dataclass(frozen=True, slots=True)
class _Card:
    """One ``llm`` card as this pass reads it, from either layout."""

    id: int
    meta: dict[str, Any]


@dataclass(slots=True)
class _Plan:
    """The card writes one advertise pass decided on, layout-free."""

    #: ``(model_id, served_by entry)`` for each served model with no card yet.
    create: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    #: ``(card id, model_id, served_by, offerings)`` for each card that changed.
    update: list[tuple[int, str, list[dict[str, Any]], list[dict[str, Any]]]] = field(
        default_factory=list
    )
    advertised: int = 0
    pruned: int = 0


def _plan(
    cards: list[_Card], discovered: dict[str, int], host: str, base_url: str
) -> _Plan:
    """Decide this host's card writes from the current cards.

    Only touches entries this pass owns — those with ``source="auto"`` (the
    default for an entry lacking ``source``, back-compat with everything
    written before that key existed). An entry stamped ``source="static"``
    (e.g. :func:`precis.llm_catalog.seed_slullama_card`'s remote-tunnel card)
    is never added, replaced, or pruned here, even for this same ``host`` — a
    static entry routes to a model this host's OWN llama-swap will never
    discover, so treating it as this pass's business would strip it on the
    very next heartbeat.

    A card is written only when its rebuilt ``served_by`` differs,
    order-insensitively, from what is stored, or its derived local offering
    is out of sync (gr502698 — the offering mirrors the card-level
    ``served_by``). Skipping is safe: dispatch liveness comes from the
    ``resource_slots`` reservation + ``served_by.endpoint``, re-read on a
    process-local 60s timer, not from this write's cadence.
    """

    def _is_auto_here(e: dict[str, Any]) -> bool:
        return e.get("host") == host and e.get("source", "auto") != "static"

    def _change(card: _Card, served: list[dict[str, Any]], current: Any) -> None:
        stored = card.meta.get("offerings") or []
        synced = synced_offerings(
            card.meta.get("offerings"), served, prev_served_by=current
        )
        if (
            _served_by_signature(served) != _served_by_signature(current)
            or synced != stored
        ):
            plan.update.append(
                (card.id, str(card.meta.get("model_id")), served, synced)
            )

    plan = _Plan()
    by_model = {c.meta.get("model_id"): c for c in cards}
    for model_id, max_parallel in discovered.items():
        entry = {
            "host": host,
            "endpoint": base_url,
            "model": model_id,
            "max_parallel": max_parallel,
            "source": "auto",
        }
        card = by_model.get(model_id)
        if card is None:
            plan.create.append((model_id, entry))
        else:
            current = card.meta.get("served_by") or []
            served = [e for e in current if not _is_auto_here(e)]
            served.append(entry)
            _change(card, served, current)
        plan.advertised += 1
    for card in cards:
        current = card.meta.get("served_by") or []
        if card.meta.get("model_id") not in discovered and any(
            _is_auto_here(e) for e in current
        ):
            _change(card, [e for e in current if not _is_auto_here(e)], current)
            plan.pruned += 1
    return plan


def advertise_local_llm(
    store: Store, host: str, *, base_url: str | None = None
) -> tuple[int, int]:
    """Reconcile THIS host's local-LLM advertisement to what its llama-swap serves.

    For each served model: ensure an ``llm`` card exists, set **this host's**
    ``served_by`` entry (endpoint + server-side model + ``max_parallel``); drop
    this host's entry from cards for models it no longer serves; then re-derive the
    ``resource_slots`` from all cards. Best-effort caller (heartbeat swallows).
    Returns ``(advertised, pruned)``. No-op (``0, 0``) with no local server / a
    probe blip. Which entries are this pass's own: :func:`_plan`.

    On a copied database (:func:`precis.content.is_copied`) the old ``refs``
    table is frozen, so the cards are read and written in core through
    :func:`_advertise_core` (gr8888550); the old layout keeps its path.
    """
    base_url = base_url or local_serve_url()
    if not base_url:
        return (0, 0)
    discovered = discover_local_models(base_url)
    if discovered is None:
        return (0, 0)  # transient probe failure — leave the existing advertisement

    from precis import content

    if content.is_copied(store):
        return _advertise_core(store, host, base_url, discovered)

    cards = store.list_refs(kind=LLM_KIND, limit=1000)
    plan = _plan(
        [_Card(c.id, dict(c.meta or {})) for c in cards], discovered, host, base_url
    )
    for model_id, entry in plan.create:
        upsert_card(
            store, model_id=model_id, text=_auto_prose(model_id), served_by=[entry]
        )
    for card_id, _model_id, served, synced in plan.update:
        store.update_ref(card_id, meta_patch={"served_by": served, "offerings": synced})

    # Re-derive the llm: slot rows from the now-updated cards (cards are the truth;
    # the existing full-namespace reconcile keeps every host's slots consistent).
    fresh = store.list_refs(kind=LLM_KIND, limit=1000)
    store.reconcile_llm_served_slots(llm_served_slots_from_cards(fresh))

    return (plan.advertised, plan.pruned)


# ── on core: the copied database ─────────────────────────────────────────

#: Core actor of every card write, as for alerts and system-written memories.
SYSTEM_ACTOR = "system"

#: ``pg_advisory_xact_lock`` key serialising the card reconcile across hosts:
#: two hosts serving one model must not both create its card, and two hosts
#: rewriting one card's ``served_by`` must not drop each other's entry.
_CARDS_LOCK = 0x6C6C6D5F63617264  # "llm_card"


def _core_cards(content: Content) -> list[_Card]:
    """Every live ``llm`` card in core, paged."""
    rows: list[Record] = []
    while True:
        page = content.find(types=LLM_KIND, limit=1000, offset=len(rows))
        assert isinstance(page, list)
        rows.extend(page)
        if len(page) < 1000:
            break
    return [
        _Card(row.id, dict(row.data) if isinstance(row.data, dict) else {})
        for row in rows
    ]


def _advertise_core(
    store: Store, host: str, base_url: str, discovered: dict[str, int]
) -> tuple[int, int]:
    """:func:`advertise_local_llm` on core: one transaction for the cards, then
    the ``llm:`` slots from the cards it committed."""
    from mcp_dispatch_pg import Content

    with store.pool.connection() as connection, connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (_CARDS_LOCK,))
        content = Content(connection, actor=SYSTEM_ACTOR)
        plan = _plan(_core_cards(content), discovered, host, base_url)
        for model_id, entry in plan.create:
            meta = build_meta(model_id=model_id, served_by=[entry])
            meta["offerings"] = synced_offerings(None, meta["served_by"])
            content.put(LLM_KIND, title=_auto_prose(model_id), data=meta)
        for card_id, _model_id, served, synced in plan.update:
            patch: dict[str, Any] = {"served_by": served, "offerings": synced}
            content.edit(card_id, data=patch)
        fresh = _core_cards(content)
    store.reconcile_llm_served_slots(llm_served_slots_from_cards(fresh))
    return (plan.advertised, plan.pruned)


__all__ = ["advertise_local_llm", "discover_local_models", "local_serve_url"]
