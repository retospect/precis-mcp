"""The LLM routing **seam**: the one place model selection, transport choice,
and result normalization live.

Four pieces:

* :func:`resolve_model` — the tier→model table. Resolution order: a web-set
  ``app_settings`` override (the ``/factory`` live switch,
  :mod:`precis.utils.llm.live_config`) → env var → compiled default; no
  override row resolves byte-for-byte to the model in use today.
* :func:`select_transport` — the default transport inferred from model and tools.
* :class:`LlmProvider` + the adapter classes + :func:`route` — the port.
  Every backend implements ``run(req, *, model) -> LlmResult``; ``route``
  resolves the model, looks up the provider in the :data:`Transport`-keyed
  registry, and calls it. A new backend is a new provider class + a registry
  row — zero caller changes. Each adapter wraps its existing helper rather
  than reimplementing it.
* :class:`LlmResult` + the ``result_from_*`` adapters — one normalized shape
  unifying the JSON-block / stream-json result-event / OpenAI-choices
  outputs.
* :func:`_claude_p_max_usd` — tier-aware ``--max-budget-usd`` default for the
  ``claude_p`` rung (:class:`ClaudePProvider`), since
  :mod:`precis.utils.claude_p` itself has no notion of tier. Precedence:
  ``LlmRequest.max_usd`` (explicit) > ``PRECIS_CLAUDE_MAX_USD`` (env) >
  :data:`_CLAUDE_P_TIER_MAX_USD` (tier default) — see gr255847.
* :func:`_claude_p_timeout_s` — the same tier-aware treatment for the
  ``claude_p`` rung's wall-clock cap. Precedence: ``LlmRequest.timeout_s``
  (explicit — including one a chain rung stamped) >
  ``PRECIS_CLAUDE_TIMEOUT_S`` (env) > :data:`_CLAUDE_P_TIER_TIMEOUT_S`
  (tier default) — see gr696218.
* named provider profiles (:class:`ProviderProfile`, the ``llm.profiles``
  config row read via :mod:`precis.utils.llm.live_config`) — a rung's
  ``profile`` key pins its own hosted endpoint + credential reference, so
  one process routes several hosted providers in a single chain
  (gr543825). A profile's ``api_key_ref`` is only ever Bearer'd to hosts
  on that key's code-constant allowlist
  (:func:`_profile_base_url_refusal`, gr586613) — a profile write can
  never redirect a provider key. A ``kind='subscription'`` profile
  additionally gates its rung through an ops allowlist, a bulk-work
  guard and a window cap kept in the pool ledger. The ``kimi``-adapter
  subscription profile gates the same way (gr543829): autonomous kimi
  use is sanctioned by the account owner's 2026-11-07 ruling
  (me573727, td573681 comment 4) — the bulk guard and window cap still
  apply.

:class:`Tier` aligns with :class:`~precis.utils.prompt.model.Profile`: a
``HELPER`` (tool-less, one-shot) profile rides ``MEDIUM``/``SMALL`` on
``claude_p``/local; an ``AGENT`` (tools, multi-turn) profile rides
``BIG``/``FRONTIER`` on ``claude_agent`` (or a served OSS model on ``BIG``
when the chain routes there).

:data:`Transport.OPENAI_TOOLS` is an OSS model driving the precis verbs over
the OpenAI ``tools=`` wire (:class:`OpenAIToolsProvider`), in-process. It
serves tool-using OpenAI-compatible models, both local and hosted.
"""

from __future__ import annotations

import base64
import contextlib
import logging
import math
import os
import random
import re
import socket
import sys
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from dataclasses import replace as _replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from urllib.error import HTTPError
from urllib.parse import urlparse

from precis.utils._claude_subprocess import ClaudeProcessError, resolve_binary
from precis.utils.claude_agent import (
    AgentResult,
    call_claude_agent,
    call_claude_agent_async,
    stream_final_text,
    stream_model_usage,
)
from precis.utils.claude_p import (
    ClaudePResult,
    ClaudePUnparseableError,
    _envelope_subtype,
    call_claude_p,
    unwrap_envelope,
)
from precis.utils.codex_exec import (
    CodexExecError,
    CodexExecResult,
    CodexExecUnparseableError,
    call_codex_exec,
)
from precis.utils.llm import autoskill as _autoskill
from precis.utils.llm import failure as _failure
from precis.utils.llm import keyword_route as _keyword_route
from precis.utils.llm.quota import (
    is_quota_exhaustion_text,
    is_quota_notice_strict,
    quota_retry_at,
)
from precis.utils.rate_limit import RateLimited

if TYPE_CHECKING:
    from precis.utils.inproc_context import TickContext
    from precis.utils.llm.local_serving import LocalSlot
    from precis.utils.llm.openai_tools import AgentLoopResult
    from precis.utils.prompt.model import Profile

log = logging.getLogger(__name__)


class Tier(StrEnum):
    """Capability tier — *what* the task needs, not *which* model.

    Bundles a capability level with a tool-use expectation; maps onto a
    concrete model (:func:`resolve_model`) and a transport
    (:func:`select_transport`). Every call site routes on task need, never
    on where it happens to run.

    * ``FRONTIER`` — heavy reasoning + tools (opus-class): structural/deep
      reviewers, fix-gripe, ``llm_tier='opus'`` ticks, dream, the generic
      ``claude_agent`` default.
    * ``BIG`` — general agentic workhorse (sonnet-class): planner, tex-fix,
      weave; also the tools-capable rung a served OSS model (local
      ``qwen-heavy``-class) runs on when the chain routes there.
    * ``MEDIUM`` — one-shot JSON judge / cheap triage (haiku-class): the
      chase-verifier shape.
    * ``SMALL`` — categorizer/classifier rung (``summarizer`` alias):
      per-chunk gloss, inject-scan. Tool-less by construction.
    """

    FRONTIER = "frontier"
    BIG = "big"
    MEDIUM = "medium"
    SMALL = "small"


#: Retired location-coupled tier strings, mapped onto their capability-tier
#: analogue so a stored value (a quest's ``meta.loop.tier``, a baked
#: ``quest_tick`` job's ``meta.params.tier``, a route-log ``llm_call_log.tier``
#: row) still resolves via :func:`tier_from_str` instead of raising. Never
#: write these from new code.
_LEGACY_TIER_ALIASES: dict[str, Tier] = {
    "cloud-super": Tier.FRONTIER,
    "cloud-mid": Tier.BIG,
    "cloud-small": Tier.MEDIUM,
    "local-small": Tier.SMALL,
    "local-big": Tier.BIG,
}


def tier_from_str(value: str, *, default: Tier = Tier.MEDIUM) -> Tier:
    """Resolve ``value`` to a :class:`Tier`: a live tier string, a retired
    alias (:data:`_LEGACY_TIER_ALIASES`), or ``default`` — never raises,
    logging on an unrecognized value. Use this for a **stored** tier value;
    a fresh CLI/API argument should raise on a typo via a bare ``Tier(value)``
    instead.
    """
    try:
        return Tier(value)
    except ValueError:
        pass
    alias = _LEGACY_TIER_ALIASES.get(value)
    if alias is not None:
        return alias
    log.warning(
        "router: unrecognized tier %r — falling back to %s", value, default.value
    )
    return default


class Transport(StrEnum):
    """Which wrapper carries a request.

    * ``CLAUDE_AGENT`` — :func:`precis.utils.claude_agent.call_claude_agent`
      (multi-turn, MCP tools, stream-json result event).
    * ``CLAUDE_P`` — :func:`precis.utils.claude_p.call_claude_p`
      (one-shot, no tools, last-JSON-block parse).
    * ``LOCAL`` — the loopback ``LlmClient`` (OpenAI
      ``/v1/chat/completions``, tool-less local completion) — a
      served_by-direct/loopback path, not a proxy.
    * ``OPENAI_COMPAT`` — the same wire pointed at a *hosted* OSS backend
      (OpenRouter / DeepInfra / a remote vLLM), authed with a vault-resolved
      key. Tool-less; tool-using calls go to ``OPENAI_TOOLS``.
    * ``OPENAI_TOOLS`` — an OSS model driving the precis verbs over the
      OpenAI ``tools=`` wire, in-process (:mod:`precis.utils.llm.openai_tools`
      + :mod:`precis.utils.llm.precis_tools`). Serves both a served local
      model backing ``BIG`` and tool-using hosted
      calls — same wire, different base url.
    * ``CODEX_EXEC`` — :func:`precis.utils.codex_exec.call_codex_exec`
      (one-shot ``codex exec`` on the ChatGPT subscription, tool-less,
      ``--json`` event stream). Ships dark: a chain rung on it is dropped
      at dispatch until an operator lights the lane
      (:func:`precis.utils.llm.live_config.codex_exec_enabled`).
    """

    CLAUDE_AGENT = "claude_agent"
    CLAUDE_P = "claude_p"
    LOCAL = "local"
    OPENAI_COMPAT = "openai_compat"
    OPENAI_TOOLS = "openai_tools"
    CODEX_EXEC = "codex_exec"

    @property
    def carries_tools(self) -> bool:
        """Can a call on this wire actually invoke a precis verb?

        Only ``CLAUDE_AGENT`` (MCP over ``claude -p --mcp-config``) and
        ``OPENAI_TOOLS`` (the in-process ``tools=`` loop). The other three
        are completion wires: they accept ``tools_needed=True`` without
        complaint and return prose. :func:`select_transport` is built on
        this invariant; :func:`resolve_chain`'s operator-override path
        enforces it too.
        """
        return self in (Transport.CLAUDE_AGENT, Transport.OPENAI_TOOLS)


# ── the tier → model table (the ONE consolidation point) ───────────────
#
# Each row is ``tier: (env_var, default)``. The cloud triad
# (FRONTIER/BIG/MEDIUM) pins a model *id* via ``PRECIS_MODEL_{OPUS,SONNET,
# HAIKU}`` so ``llm_tier='opus'`` binds to one generation regardless of the
# CLI's own default. Every cloud-reasoning caller (dream, tex-fix, reviewers,
# fix-gripe, the generic ``claude_agent`` default) resolves through here.
_TIER_MODEL: dict[Tier, tuple[str, str]] = {
    Tier.FRONTIER: ("PRECIS_MODEL_OPUS", "claude-opus-5-5"),
    Tier.BIG: ("PRECIS_MODEL_SONNET", "claude-sonnet-5-5"),
    Tier.MEDIUM: ("PRECIS_MODEL_HAIKU", "claude-haiku-5-5"),
    # The local ``summarizer`` alias (``LlmConfig.model`` default), read
    # from ``PRECIS_SUMMARIZE_MODEL`` exactly as ``LlmConfig.from_env``.
    Tier.SMALL: ("PRECIS_SUMMARIZE_MODEL", "summarizer"),
}

# Import-time totality guard: every Tier must have a resolver row, so
# adding a tier without a model is a load-time failure, not a KeyError
# at dispatch (mirrors the TodoView totality assert in handlers/todo.py).
assert set(_TIER_MODEL) == set(Tier), "resolve_model: tier table is not total"

#: Purposes a ``kind='subscription'`` provider-profile rung refuses
#: (:func:`_subscription_refusal`) — matched against the call's
#: :attr:`LlmRequest.source` (exact or ``:``-prefixed base) and its explicit
#: ``work_class``. Bulk lanes burn calls at corpus scale — the hosted
#: ``glm-4.7-flash`` SMALL lane alone did ~325k calls in 48 h — and a flat
#: subscription plan is sized for interactive/deliverable traffic, not that
#: drain. A refusal is rung-scoped: the chain falls through to the next
#: rung, so a subscription rung in a bulk lane is visible dead config, not a
#: traffic leak onto the plan.
_SUBSCRIPTION_BULK_WORK: frozenset[str] = frozenset(
    {
        # The per-chunk corpus drains — SMALL covers most of these too, but
        # the set is the second bar for a bulk pass running on a bigger tier.
        "llm_summarize",
        "classify",
        "inject_scan",
        "stub_rank",
        "paper_glossary",
        "bib_parse",
        # BIG-tier bulk (a per-card describe pass).
        "card_describe",
        # MEDIUM-tier bulk (a labelled generated abstract per abstract-less
        # paper — corpus-wide, so just as un-sized for a flat plan).
        "gen_abstract",
        # Keyword/embedding-side high-volume helpers — they do not ride
        # route() today, but the label costs nothing if they ever do.
        "chunk_keywords",
        "tag_embeddings",
        "embed",
    }
)


def resolve_model(tier: Tier) -> str:
    """The concrete model id for ``tier`` — the ONE place model selection
    lives.

    Resolution order: a per-process ``PRECIS_LLM_MODEL_<TIER>`` env var, then
    a web-set ``app_settings`` override
    (:func:`precis.utils.llm.live_config.model_override`) → env var →
    compiled default in :data:`_TIER_MODEL`. No override row (or no store
    bound) ⇒ no-op, byte-for-byte the model in use today.

    """
    from precis.utils.llm import live_config

    override = live_config.model_override(tier)
    if override:
        return override
    env_var, default = _TIER_MODEL[tier]
    return os.environ.get(env_var, default)


#: Per-tier ``(thinking, temperature)`` default, applied by :func:`route`
#: when :attr:`LlmRequest.thinking`/``.temperature`` are left ``None``.
#: ``SMALL`` gets thinking **off** + temperature **0.0**: a per-chunk
#: gloss/inject-scan must answer deterministically and must not burn its
#: whole budget on a reasoning trace when the tier's model is local
#: *thinking-only* (leaving thinking on there yields an empty completion).
#: Every other tier gets thinking **on** + temperature **None** (the
#: provider's own default — omitted from the wire).
_TIER_GEN_DEFAULTS: dict[Tier, tuple[bool, float | None]] = {
    Tier.SMALL: (False, 0.0),
    Tier.MEDIUM: (True, None),
    Tier.BIG: (True, None),
    Tier.FRONTIER: (True, None),
}

# Import-time totality guard, mirroring _TIER_MODEL's above.
assert set(_TIER_GEN_DEFAULTS) == set(Tier), (
    "_tier_gen_defaults: tier table is not total"
)

#: Per-tier default ``--max-budget-usd`` for the :data:`Transport.CLAUDE_P`
#: rung, applied by :class:`ClaudePProvider` when a caller leaves
#: :attr:`LlmRequest.max_usd` unset. ``claude_p.py`` itself only knows
#: ``_DEFAULT_MAX_USD = 0.10`` (Haiku-sized, per its own comment) because it
#: has no notion of tier — the router does, so tier-awareness lives here, not
#: there. Without this table every BIG/FRONTIER ``claude_p`` rung (the
#: deliberate tool-less-first probe ahead of ``claude_agent``) was capped at Haiku
#: money and blew its budget on essentially every real Sonnet/Opus call,
#: guaranteeing a failover to the ``claude_agent`` rung on every single
#: dispatch: pure cost + latency waste (gr255847). Values are engineering
#: defaults, not measured p99s — sized so rung 0 stops being a
#: guaranteed-fail probe while the fleet-wide budget breaker
#: (``PRECIS_DAILY_COST_CEILING``) remains the real backstop:
#:
#: * ``SMALL``    — 0.10 (unchanged; already right-sized for Haiku-class).
#: * ``MEDIUM``   — 0.50 (Haiku-class judge with more headroom).
#: * ``BIG``      — 2.00 (Sonnet-class; matches ``claude_agent``'s own
#:   ``_DEFAULT_MAX_USD`` for the same tier, so failing over rung-to-rung
#:   doesn't also change the budget class).
#: * ``FRONTIER`` — 5.00 (Opus-class).
#:
#: Precedence (see :func:`_claude_p_max_usd`): an explicit
#: ``LlmRequest.max_usd`` always wins; failing that, ``PRECIS_CLAUDE_MAX_USD``
#: (if set) wins over this table — the operator env knob must not go dead
#: just because the router now supplies a non-``None`` default.
_CLAUDE_P_TIER_MAX_USD: dict[Tier, float] = {
    Tier.SMALL: 0.10,
    Tier.MEDIUM: 0.50,
    Tier.BIG: 2.00,
    Tier.FRONTIER: 5.00,
}

# Import-time totality guard, mirroring _TIER_MODEL's above.
assert set(_CLAUDE_P_TIER_MAX_USD) == set(Tier), (
    "_CLAUDE_P_TIER_MAX_USD: tier table is not total"
)


def _claude_p_max_usd(req: LlmRequest) -> float:
    """Resolve the ``--max-budget-usd`` for one :data:`Transport.CLAUDE_P`
    call: ``req.max_usd`` (explicit per-call override) > ``PRECIS_CLAUDE_MAX_USD``
    (operator env override) > :data:`_CLAUDE_P_TIER_MAX_USD` (tier-aware
    default). Resolving the env var here — not letting it fall through to
    :func:`~precis.utils.claude_p.call_claude_p`'s own ``max_usd is None``
    check — is required: once this function always returns a float, the
    router never again passes ``None`` down, so ``call_claude_p``'s env
    fallback would otherwise never fire.
    """
    if req.max_usd is not None:
        return req.max_usd
    env_usd = os.environ.get("PRECIS_CLAUDE_MAX_USD")
    if env_usd:
        return float(env_usd)
    return _CLAUDE_P_TIER_MAX_USD[req.tier]


#: Default wall-clock caps for router-dispatched ``claude -p`` calls.
#: gr696218 recorded repeated MEDIUM timeouts at 120 s; 300 s gives that
#: rung more time before failover. The roughly 150 s completion was on
#: the separate ``claude_agent`` fallback. Live verification of the new cap
#: on ``claude -p`` is pending.
#: SMALL retains 120 s. BIG and FRONTIER use the agent transport's
#: 600 s default for the larger models.
_CLAUDE_P_TIER_TIMEOUT_S: dict[Tier, float] = {
    Tier.SMALL: 120.0,
    Tier.MEDIUM: 300.0,
    Tier.BIG: 600.0,
    Tier.FRONTIER: 600.0,
}

# Import-time totality guard, mirroring _TIER_MODEL's above.
assert set(_CLAUDE_P_TIER_TIMEOUT_S) == set(Tier), (
    "_CLAUDE_P_TIER_TIMEOUT_S: tier table is not total"
)


def _claude_p_timeout_s(req: LlmRequest) -> float:
    """Resolve the wall-clock timeout for one :data:`Transport.CLAUDE_P`
    call: ``req.timeout_s`` (explicit per-call override — including one a
    chain rung's ``timeout_s`` stamped in :meth:`FailoverProvider._walk`) >
    ``PRECIS_CLAUDE_TIMEOUT_S`` (operator env override) >
    :data:`_CLAUDE_P_TIER_TIMEOUT_S` (tier-aware default). Resolving the
    env var here — not letting it fall through to
    :func:`~precis.utils.claude_p.call_claude_p`'s own ``timeout_s is None``
    check — is required: once this function always returns a float, the
    router never again passes ``None`` down, so ``call_claude_p``'s env
    fallback would otherwise never fire.
    """
    if req.timeout_s is not None:
        return req.timeout_s
    env_s = os.environ.get("PRECIS_CLAUDE_TIMEOUT_S")
    if env_s:
        return float(env_s)
    return _CLAUDE_P_TIER_TIMEOUT_S[req.tier]


def _tier_gen_defaults(tier: Tier) -> tuple[bool, float | None]:
    """``tier``'s ``(thinking, temperature)`` default — see
    :data:`_TIER_GEN_DEFAULTS`. :func:`route` uses this only when the
    caller's :class:`LlmRequest` left the corresponding field ``None``; an
    explicit request value always wins."""
    return _TIER_GEN_DEFAULTS[tier]


# ── planner model aliases (the meta.llm_tier dropdown vocab) ───────────
#
# ``meta.llm_tier`` on a todo names a *capability tier*, not a vendor model:
# the dispatcher synthesizes ``plan_tick``'s ``model`` param from it and the
# tick resolves the concrete model via :func:`resolve_model`. This is the ONE
# ordered source the dispatcher, the closed-vocab guards, and the web
# model-pickers key on, so the tier map and the dropdown never drift.
# ``local`` pins ``BIG`` directly — a served OSS model backs it when the
# backend/chain routes there (:func:`select_transport` / a served_by slot).
PLANNER_TIER_BY_ALIAS: dict[str, Tier] = {
    "opus": Tier.FRONTIER,
    "sonnet": Tier.BIG,
    "haiku": Tier.MEDIUM,
    "local": Tier.BIG,
    "frontier": Tier.FRONTIER,
    "big": Tier.BIG,
    "medium": Tier.MEDIUM,
    "small": Tier.SMALL,
}

#: Ordered alias vocabulary — dropdown order AND the ``LLM:`` closed-vocab set.
PLANNER_MODEL_ALIASES: tuple[str, ...] = tuple(PLANNER_TIER_BY_ALIAS)


#: TTL (seconds) for the per-model catalog-card cache backing
#: :func:`planner_model_choices` — mirrors :data:`live_config._TTL_S` so a
#: page rendering several pickers doesn't re-query the ``llm`` catalog per
#: dropdown, while a ``params``/``capability`` edit still surfaces within one
#: cache window instead of needing a process restart.
_CARD_TTL_S = 15.0
_card_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
# Same check-then-set guard live_config._cache carries — keeps concurrent web
# renders from racing duplicate catalog queries for the same model id.
_card_lock = threading.Lock()


def _catalog_card_meta(model: str) -> dict[str, Any] | None:
    """Best-effort ``llm`` catalog-card ``meta`` for ``model`` — the ``size``/
    ``context`` decoration on the picker. Reads through
    :func:`precis.budget.meter.active_store` (the same channel
    :mod:`live_config` reads through); no store bound, no matching card, or
    any lookup failure all degrade to ``None`` rather than raising — this must
    never break :func:`planner_model_choices`. TTL-cached per model id
    (:data:`_CARD_TTL_S`).
    """
    with _card_lock:
        now = time.monotonic()
        cached = _card_cache.get(model)
        if cached is not None and cached[0] > now:
            return cached[1]
        meta: dict[str, Any] | None = None
        try:
            from precis.budget import meter

            store = meter.active_store()
            if store is not None:
                ref = store.find_ref_by_meta(kind="llm", key="model_id", value=model)
                if ref is not None:
                    meta = ref.meta
        except Exception:
            meta = None
        _card_cache[model] = (now + _CARD_TTL_S, meta)
        return meta


def planner_model_choices() -> list[dict[str, Any]]:
    """THE model-picker source — one row per ``(alias, tier)`` in
    :data:`PLANNER_TIER_BY_ALIAS`, reflecting what the tier actually routes
    to right now.

    ``model`` is rung 0 of the live chain (:func:`resolve_chain`, the same
    resolver :func:`route` walks), not the bare :func:`resolve_model`
    default — an operator ``llm.chain.<tier>`` override shows up here.
    ``tools_needed`` is ``True`` for every tier but ``SMALL`` (the tool-using
    planner-tick tiers must mirror the chain a tool-needing call walks).
    ``placement``/``fallbacks`` describe that chain; ``size``/``context`` are
    best-effort catalog-card meta (:func:`_catalog_card_meta`), ``None`` when
    absent.

    A per-alias resolution error degrades that row to
    ``{alias, tier, model, placement: None, fallbacks: [], size: None,
    context: None}`` rather than raising, so one bad tier can't blank the
    whole dropdown.
    """
    rows: list[dict[str, Any]] = []
    for alias, tier in PLANNER_TIER_BY_ALIAS.items():
        try:
            tools_needed = tier is not Tier.SMALL
            default_model = resolve_model(tier)
            chain = resolve_chain(tier, tools_needed=tools_needed, model=default_model)
            if chain:
                rung0 = chain[0]
                model = rung0.model or default_model
                placement = "cloud" if _rung_is_cloud(rung0) else "local"
                seen = {model}
                fallbacks: list[str] = []
                for r in chain[1:]:
                    # A rung with ``model=None`` inherits the tier's resolved
                    # primary (same rule dispatch applies), NOT rung 0's model.
                    fb = r.model or default_model
                    if fb not in seen:
                        fallbacks.append(fb)
                        seen.add(fb)
            else:
                model = default_model
                placement = "cloud"
                fallbacks = []

            card = _catalog_card_meta(model)
            size: Any = None
            context: Any = None
            if card:
                params = card.get("params")
                if isinstance(params, dict):
                    size = params.get("size")
                capability = card.get("capability")
                if isinstance(capability, dict):
                    context = capability.get("max_input")

            rows.append(
                {
                    "alias": alias,
                    "tier": tier.value,
                    "model": model,
                    "placement": placement,
                    "fallbacks": fallbacks,
                    "size": size,
                    "context": context,
                }
            )
        except Exception:
            log.warning(
                "router: planner_model_choices failed for alias %r",
                alias,
                exc_info=True,
            )
            # ``resolve_model`` may be the very call that failed above —
            # degrade to the alias itself rather than raise out of the
            # degrade path and blank the whole dropdown.
            try:
                fallback_model = resolve_model(tier) or alias
            except Exception:
                fallback_model = alias
            rows.append(
                {
                    "alias": alias,
                    "tier": tier.value,
                    "model": fallback_model,
                    "placement": None,
                    "fallbacks": [],
                    "size": None,
                    "context": None,
                }
            )
    return rows


def rung_knobs(rung: Rung) -> dict[str, Any]:
    """Static per-transport honesty table for the structured-selection UI's
    knob greying: which gen-param controls (`temperature`/`thinking`/`effort`)
    ``rung``'s transport actually forwards to the wire.

    Returns ``{"temperature": bool, "temp_max": float | None, "thinking":
    bool, "effort": bool}``. Per transport:

    * ``CLAUDE_AGENT`` — none: the agentic lane has no such knobs.
    * ``CLAUDE_P`` — ``thinking`` on/off only, *caller-pinned* values:
      an explicit ``False`` reaches the child as ``MAX_THINKING_TOKENS=0``
      (gr506762 — the lane was billing hidden thinking tokens on
      ``thinking=False`` calls); a tier-default fill stays off the wire
      (:attr:`LlmRequest.thinking_explicit`). ``effort`` has no wire.
    * ``LOCAL`` — ``temperature`` (max ``2.0``); ``thinking`` not forwarded
      (no confirmed llama.cpp/llama-swap key, see :func:`_dispatch_local`);
      no UI ``effort`` knob (a chain rung may still carry
      ``reasoning_effort``, sent as the wire's ``reasoning_effort`` field;
      see :attr:`Rung.reasoning_effort`).
    * ``OPENAI_COMPAT`` — all three (:func:`openrouter_routing`'s
      ``reasoning.enabled``/``reasoning.effort``).
    * ``OPENAI_TOOLS`` — ``temperature``; ``thinking`` only when
      ``PRECIS_LLM_BASE_URL`` is set (:func:`run_oss_tool_loop` applies the
      no-thinking directive only to a hosted call, same caveat as ``LOCAL``
      for a direct llama-swap endpoint); no ``effort`` (unsupported param).
    * ``CODEX_EXEC`` — none: ``codex exec`` is a one-shot CLI run; model is
      the only tunable this lane forwards (``-m``/``PRECIS_CODEX_MODEL``).
    """
    if rung.transport is Transport.CLAUDE_AGENT:
        return {
            "temperature": False,
            "temp_max": None,
            "thinking": False,
            "effort": False,
        }
    if rung.transport is Transport.CLAUDE_P:
        return {
            "temperature": False,
            "temp_max": None,
            "thinking": True,
            "effort": False,
        }
    if rung.transport is Transport.LOCAL:
        return {
            "temperature": True,
            "temp_max": 2.0,
            "thinking": False,
            "effort": False,
        }
    if rung.transport is Transport.OPENAI_COMPAT:
        return {
            "temperature": True,
            "temp_max": 2.0,
            "thinking": True,
            "effort": True,
        }
    if rung.transport is Transport.CODEX_EXEC:
        return {
            "temperature": False,
            "temp_max": None,
            "thinking": False,
            "effort": False,
        }
    # Transport.OPENAI_TOOLS
    return {
        "temperature": True,
        "temp_max": 2.0,
        "thinking": bool(os.environ.get("PRECIS_LLM_BASE_URL")),
        "effort": False,
    }


#: The UI-level combined reasoning selector → the ``(thinking, effort)`` pair
#: :func:`resolve_selection` / a future dispatch caller thread onto
#: :attr:`LlmRequest.thinking` / :attr:`.effort`.
_REASONING_TO_KNOBS: dict[str, tuple[bool | None, str | None]] = {
    "off": (False, None),
    "low": (True, "low"),
    "medium": (True, "medium"),
    "high": (True, "high"),
}


def reasoning_to_knobs(reasoning: str | None) -> tuple[bool | None, str | None]:
    """Map the UI's combined reasoning selector to the
    ``(thinking, effort)`` pair :class:`LlmRequest` actually carries.

    ``None`` or ``"default"`` → ``(None, None)`` — let :func:`route`
    resolve the tier's own default (:func:`_tier_gen_defaults`), the same as
    a caller that never touched the selector. ``"off"`` → ``(False, None)`` —
    thinking off, no effort level. ``"low"``/``"medium"``/``"high"`` →
    ``(True, <value>)`` — thinking on, at that effort. Any other (unknown)
    string degrades to the same ``(None, None)`` "resolve the default" pair
    as ``None``, never raising.
    """
    if reasoning is None or reasoning == "default":
        return (None, None)
    return _REASONING_TO_KNOBS.get(reasoning, (None, None))


def resolve_selection(
    alias: str,
    *,
    placement: str | None = None,
    reasoning: str | None = None,
    temperature: float | None = None,
) -> dict[str, Any]:
    """Preview what :func:`route` would pick for a structured
    ``(alias, placement, reasoning, temperature)`` selection, without making
    a call — the ``/factory`` picker's live preview row. Never raises; every
    failure degrades to an ``error``-carrying row of the same shape.

    Resolution mirrors :func:`planner_model_choices` (alias → tier →
    :func:`resolve_chain`) with :func:`_apply_placement` layered in. Return
    keys are always present: ``alias, tier, model, transport,
    placement_effective, fallbacks, knobs, size, context, warnings, error,
    temp_default``. ``temp_default`` is the temperature :func:`route`
    would apply when the caller leaves ``temperature`` unset: ``None`` when
    the rung ignores temperature (:func:`rung_knobs`); else the catalog
    card's ``gen_defaults.temperature`` when present and in ``[0, 2]``; else
    the tier's :func:`_tier_gen_defaults` value.

    ``warnings`` are advisory honesty notes against :func:`rung_knobs` (e.g.
    a ``temperature`` given to a route that ignores it) — they never fail
    resolution.
    """
    degraded: dict[str, Any] = {
        "alias": alias,
        "tier": None,
        "model": None,
        "transport": None,
        "placement_effective": None,
        "fallbacks": [],
        "knobs": None,
        "size": None,
        "context": None,
        "warnings": [],
        "error": None,
        "temp_default": None,
    }

    tier = PLANNER_TIER_BY_ALIAS.get(alias.lower())
    if tier is None:
        degraded["error"] = f"unknown tier/alias {alias!r}"
        return degraded

    degraded["tier"] = tier.value

    tools_needed = tier is not Tier.SMALL
    try:
        default_model = resolve_model(tier)
        chain = resolve_chain(tier, tools_needed=tools_needed, model=default_model)
    except Exception:
        log.warning(
            "router: resolve_selection failed resolving chain for alias %r",
            alias,
            exc_info=True,
        )
        degraded["error"] = f"failed to resolve the chain for tier {tier.value}"
        return degraded

    placed = _apply_placement(chain, placement)
    if chain and not placed:
        degraded["error"] = f"no {placement} rung for tier {tier.value}"
        return degraded

    if not placed:
        degraded["model"] = default_model
        degraded["error"] = f"no rung resolved for tier {tier.value}"
        return degraded

    rung0 = placed[0]
    model = rung0.model or default_model
    placement_effective = "cloud" if _rung_is_cloud(rung0) else "local"

    seen = {model}
    fallbacks: list[str] = []
    for r in placed[1:]:
        # A rung with model=None inherits the tier's resolved primary (same
        # de-dup rule as planner_model_choices), NOT rung 0's model.
        fb = r.model or default_model
        if fb not in seen:
            fallbacks.append(fb)
            seen.add(fb)

    knobs = rung_knobs(rung0)

    card = _catalog_card_meta(model)
    size: Any = None
    context: Any = None
    if card:
        params = card.get("params")
        if isinstance(params, dict):
            size = params.get("size")
        capability = card.get("capability")
        if isinstance(capability, dict):
            context = capability.get("max_input")

    warnings: list[str] = []
    if temperature is not None and not knobs["temperature"]:
        warnings.append("temperature is ignored on this route")
    if reasoning in ("low", "medium", "high"):
        if not knobs["effort"] and knobs["thinking"]:
            warnings.append(
                "reasoning levels are not supported on this route — on/off only"
            )
        elif not knobs["thinking"] and not knobs["effort"]:
            warnings.append("reasoning setting is ignored on this route")
    elif reasoning is not None and reasoning != "default":
        if not knobs["thinking"] and not knobs["effort"]:
            warnings.append("reasoning setting is ignored on this route")

    temp_default: float | None = None
    if knobs["temperature"]:
        card_temp = None
        if card:
            gen_defaults = card.get("gen_defaults")
            if isinstance(gen_defaults, dict):
                candidate = gen_defaults.get("temperature")
                if isinstance(candidate, (int, float)) and not isinstance(
                    candidate, bool
                ):
                    if 0 <= candidate <= 2:
                        card_temp = float(candidate)
        temp_default = (
            card_temp if card_temp is not None else _tier_gen_defaults(tier)[1]
        )

    return {
        "alias": alias,
        "tier": tier.value,
        "model": model,
        "transport": rung0.transport.value,
        "placement_effective": placement_effective,
        "fallbacks": fallbacks,
        "knobs": knobs,
        "size": size,
        "context": context,
        "warnings": warnings,
        "error": None,
        "temp_default": temp_default,
    }


#: Web-payload keys :func:`llm_select_from_payload` accepts for ``placement``.
_SELECT_PLACEMENT_VALUES: frozenset[str] = frozenset({"local", "cloud"})


def llm_select_from_payload(
    *,
    placement: str | None = None,
    reasoning: str | None = None,
    temperature: str | float | int | None = None,
) -> dict[str, Any]:
    """Build a ``meta.llm_select`` dict from raw web-form/JSON knobs.

    The single shared mapping behind every write path that lets a caller
    thread a structured selection (placement / reasoning / temperature) onto
    a todo (the smartdraft ask, the retry form) — one source so the two
    routes can't drift on what counts as a valid knob.

    Degrades a junk value to *absent* rather than raising: an unrecognised
    ``placement``, an unmapped ``reasoning`` string, or an unparsable/
    out-of-range ``temperature`` is silently dropped from the result — the
    caller (a websocket ask, a retry form post) must not 500 on a typo'd
    knob. Returns ``{}`` when nothing valid was supplied, so callers can
    test truthiness to decide whether to set ``meta['llm_select']`` at all.
    """
    select: dict[str, Any] = {}
    # Guard against a non-str web knob (e.g. a stray list/dict in the JSON
    # body) *before* it reaches a frozenset/dict membership test below —
    # those raise TypeError on an unhashable key, which would turn a junk
    # knob into a 500 instead of the required silent degrade.
    if not isinstance(placement, str):
        placement = None
    if not isinstance(reasoning, str):
        reasoning = None
    if placement in _SELECT_PLACEMENT_VALUES:
        select["placement"] = placement
    thinking, effort = reasoning_to_knobs(reasoning)
    if thinking is not None:
        select["thinking"] = thinking
    if effort is not None:
        select["effort"] = effort
    if temperature is not None:
        try:
            t = float(temperature)
        except (TypeError, ValueError):
            t = None
        if t is not None and 0 <= t <= 2:
            select["temperature"] = t
    return select


# ── transport selection ────────────────────────────────────────────────


def is_claude_model(model: str) -> bool:
    """Identify native Claude IDs and the CLI's short model aliases."""
    return model.startswith("claude-") or model in {"opus", "sonnet", "haiku"}


def select_transport(
    tier: Tier, *, tools_needed: bool, model: str | None = None
) -> Transport:
    """Infer the default wire from the resolved model and tool requirement.

    Explicit chains own their transport. For inferred routes, local aliases
    and advertised models use local serving. Other non-Claude IDs use the
    OpenAI-compatible wire and go through its endpoint availability check.
    """
    from precis.utils.llm import local_serving

    model = model or resolve_model(tier)
    tools_needed = tools_needed and tier is not Tier.SMALL
    if is_claude_model(model):
        return Transport.CLAUDE_AGENT if tools_needed else Transport.CLAUDE_P
    if tools_needed:
        return Transport.OPENAI_TOOLS
    if model in _LOCAL_ONLY_MODEL_ALIASES or local_serving.served_locally(model):
        return Transport.LOCAL
    return Transport.OPENAI_COMPAT


def transport_for_profile(profile: Profile, tier: Tier) -> Transport:
    """Convenience bridge from a prompt-assembler
    :class:`~precis.utils.prompt.model.Profile` to a transport.

    An ``AGENT`` profile needs tools; a ``HELPER`` profile does not — so
    this is :func:`select_transport` with ``tools_needed`` derived from
    the profile. Kept thin so the profile→router alignment is explicit.
    """
    from precis.utils.prompt.model import Profile as _Profile

    return select_transport(tier, tools_needed=profile is _Profile.AGENT)


# ── the normalized result ──────────────────────────────────────────────


class _HasText(Protocol):
    """Duck type for the local ``LlmClient.complete`` result.

    Matches :class:`precis.workers.llm_summarize.LlmResult` (``.text`` +
    ``.total_tokens``) without importing it — keeps this module free of
    the worker/DB import chain and lets tests pass a plain fake.
    """

    text: str


@dataclass(frozen=True, slots=True)
class LlmResult:
    """One normalized outcome across every transport.

    * ``text`` — final text: ``claude_p``'s raw stdout (JSON embedded),
      ``claude_agent``'s stream-json result text, or the local transport's
      OpenAI choice content.
    * ``cost_usd`` — best-effort USD cost (``None`` when unreported, e.g.
      loopback local).
    * ``turns_used`` — agent turn count (``None`` for one-shot transports).
    * ``duration_s`` — agent wall-clock (``None`` for one-shot/local); read
      by dream + review telemetry.
    * ``data`` — parsed JSON dict for the ``claude_p`` judge path (``None``
      otherwise), so the caller skips re-parsing ``text``.
    * ``model``/``tier`` — what actually ran, for attribution.
    * ``error`` — ``None`` on success; a message on a caught transport
      failure (:func:`route`).
    * ``paused`` — ``True`` for a window-scoped breaker trip (dollar cap or
      claude-OAuth quota), not a genuine failure — a pinned pass **skips**
      (clears when the window rolls off) instead of recording a failure and
      spinning every cycle.
    * ``interrupted`` — ``True`` for a signal-terminated subprocess (exit ≥
      128 = 128 + signum: SIGTERM→143, SIGINT→130, SIGKILL→137) — a worker
      bounce/jetsam cull, not a dispatch/config failure. Same skip-not-fail
      treatment as ``paused``.
    * ``timed_out`` — ``True`` for a wall-clock timeout (streamed hard
      ceiling/idle timeout, or a one-shot socket cap). A strict refinement of
      ``paused`` (every timeout is a paused unavailability; a 429, connection
      failure, or drain isn't a timeout). A bounded give-up budget needs the
      split: a capped window or drain clears itself, but resending an
      identical prompt to an exhausted rung exhausts it again,
      deterministically. Read by :func:`~precis.quest.tick.run_quest_tick`
      to stamp :attr:`~precis.quest.tick.QuestTickOutcome.pause_kind`.
    * ``cli_unavailable`` — ``True`` when the failure is a claude host
      defect: the CLI binary itself missing on this host
      (:attr:`~precis.utils._claude_subprocess.ClaudeProcessError.
      binary_missing` — no ``claude`` on PATH, or a bad
      ``PRECIS_CLAUDE_BIN``), or the availability gate dropping every claude
      rung because the binary/credential doesn't resolve here (gr500371 —
      that shape IS ``paused`` so a batch pass skips instead of failing
      each row). Retrying the identical call on the SAME host can't
      self-heal it — unlike a timeout/breaker/rate-limit. Read by
      :func:`~precis.quest.tick.run_quest_tick` to stamp
      :attr:`~precis.quest.tick.QuestTickOutcome.failure_kind` (gr335087).
    * ``quota_exhausted`` — ``True`` when a ``claude_agent`` run ended
      CLEANLY (no ``error_*`` stream-json subtype) but its final
      text is nothing but an account-quota-exhaustion notice
      (:func:`~precis.utils.llm.quota.is_quota_exhaustion_text` —
      gr345336). Anthropic surfaces this with no structural signal
      whatsoever: it reads exactly like a normal completed turn, so
      :func:`result_from_agent` has to recognize the wording and flip
      ``paused``/``error`` itself rather than leaving it to look like an
      ordinary (but unparseable) model answer. Read by
      :func:`~precis.quest.tick.run_quest_tick` to stamp
      :attr:`~precis.quest.tick.QuestTickOutcome.pause_kind` as
      ``"quota"`` — a free-retry window pause like a breaker trip, never
      charged to a give-up budget the way a deterministic ``timed_out``
      pause is.
    """

    text: str
    cost_usd: float | None
    turns_used: int | None
    model: str
    tier: Tier
    error: str | None = None
    duration_s: float | None = None
    data: dict[str, Any] | None = None
    paused: bool = False

    interrupted: bool = False
    timed_out: bool = False
    cli_unavailable: bool = False
    quota_exhausted: bool = False
    #: ``True`` when this host's ``admission.hold`` refused the launch (it
    #: cannot fit the call right now). Always also ``paused``; a caller that
    #: keeps a fleet-wide halt must not renew it on this host's refusal.
    host_at_capacity: bool = False
    #: ``True`` when a gated ``claude_agent`` run (``require_mcp``, gr463517)
    #: refused to START the pass because the required MCP server (``precis``)
    #: never reported ``connected`` — no model turn ran, so it cost $0. A
    #: host-wiring defect, not ``paused`` (retrying the identical call at once
    #: would fail the same way): the caller raises a visible alert and backs
    #: off. ``error`` carries the status and wait.
    mcp_not_ready: bool = False
    #: ``True`` when the transport never reached the model because the
    #: assembled ``claude -p`` argv exceeded the kernel's exec limit —
    #: :attr:`~precis.utils._claude_subprocess.ClaudeProcessError.argv_too_long`
    #: (an argv element over the per-item cap, or the container runtime's
    #: inner ``exec`` reporting the same; gr573328). A deterministic
    #: *config* defect — the identical retry fails identically, in-proc or
    #: containerized. Read by
    #: :func:`~precis.quest.tick.run_quest_tick` to stamp
    #: :attr:`~precis.quest.tick.QuestTickOutcome.failure_kind` so the
    #: coordinator rests the loop as ``failure_class="config"``.
    argv_too_long: bool = False
    #: OpenAI ``usage.total_tokens`` for the local/openai-compat transports
    #: (``None`` for claude, which reports cost not tokens). Kept so a
    #: direct-``LlmClient`` pass folded through :class:`DispatchClient` still
    #: gets its token count for accounting.
    total_tokens: int | None = None
    #: Count of ``tool_use`` blocks in a ``claude_agent`` stream (``None`` for
    #: one-shot transports / no stream to count). The review seam's
    #: empty-result assertion reads a ``0`` here as definitive evidence the
    #: pass acted — one leg of the silent-empty conjunction.
    tool_calls: int | None = None
    #: Complete raw stdout of a ``claude_agent`` stream-json run (every turn +
    #: tool call/result), for a caller that stores a debuggable transcript or
    #: parses the terminal reason itself (the planner tick). ``None`` for
    #: non-agent transports.
    raw_text: str | None = None
    #: How a ``claude_agent`` run terminated abnormally — ``'max_turns'``, a
    #: ``'budget'``-class reason, another ``error_*`` subtype, or ``None`` on
    #: a clean run — so a caller maps a recovered exhaustion onto a resumable
    #: outcome without re-parsing the stream. ``None`` for non-agent transports.
    terminal_reason: str | None = None
    #: The OSS tool loop's raw ``stop_reason`` or a one-shot OpenAI
    #: ``finish_reason`` (including ``'length'``/``'max_tokens'``). Preserve
    #: the provider signal even when the partial text parses as valid JSON.
    #: ``None`` when the transport does not report it.
    stop_reason: str | None = None
    #: Token telemetry from a ``claude_agent`` run's trailing ``result`` event
    #: (:func:`~precis.utils.claude_agent.AgentResult`'s matching fields —
    #: cumulative for the whole run, not a per-turn delta). ``None`` for
    #: non-agent transports and any agent run without a stream to read.
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_creation_tokens: int | None = None
    #: ``'local'``/``'cloud'`` for the rung that ACTUALLY ran
    #: (:func:`_rung_is_cloud`), stamped from the winning rung not rung 0 — a
    #: local primary that fell back to cloud really did spend money.
    #: ``None`` only when no rung was resolved (an early error return).
    placement: str | None = None
    #: The label of the chain rung this result came from — :attr:`Rung.label`
    #: (``'oss'``/``'claude-fallback'``/a chain ``placement`` label) or the
    #: transport value when the rung is unlabelled — stamped by
    #: :class:`FailoverProvider` per attempt so the route-log row names the
    #: provider entry (the offering, in decide vocabulary) that produced it.
    #: ``None`` on a result that never went through the ladder.
    rung_label: str | None = None
    #: The :class:`Transport` of the chain rung that produced this result —
    #: stamped by :class:`FailoverProvider` per attempt (with ``rung_label``)
    #: so the route-log row's ``transport`` column names the wire that
    #: ACTUALLY ran, not rung 0's: a local rung 0 that fell through to a
    #: hosted rung would otherwise attribute the hosted attempt's outcome to
    #: the local wire, corrupting cross-provider suitability (gr595543
    #: review). ``None`` on a result that never went through the ladder.
    rung_transport: Transport | None = None
    #: The producing rung attempt's own wall clock in milliseconds — stamped
    #: by :class:`FailoverProvider` on the result it returns, so the
    #: caller's outcome row charges the winning attempt's latency instead of
    #: the run's whole failover walk (earlier rungs' tries already carry
    #: their own superseded rows; charging their time to the outcome row
    #: double-counts, gr595543 review). ``None`` — the caller times its own
    #: window (a single-rung direct dispatch, a gate early-out).
    attempt_ms: int | None = None
    #: The caller's hard-gate verdict on this attempt
    #: (:attr:`LlmRequest.accept` — an :data:`AcceptFn`): ``"pass"`` on an
    #: approved error-free reply, ``"rejected"`` on a refused one
    #: (``gate_reason`` carries the contract's trip reason), ``None`` when
    #: the call was ungated or the attempt errored before the gate ran.
    #: Stamped by :class:`FailoverProvider`; the route-log row mirrors it
    #: as ``features.gate_verdict``/``features.gate_reason`` (gr595543).
    gate_verdict: str | None = None
    gate_reason: str | None = None
    #: The provider *entry* that ran — the ``<account>`` segment of the
    #: rung's offering key and pool rows (:func:`rung_account`), stamped
    #: from the rung that actually ran, same as ``placement``. One entry
    #: per (provider, access method, account): a ``--bare`` API-key rung
    #: reads ``anthropic-api`` where its sibling OAuth rung reads
    #: ``claude-sub`` — rate limits, parks and pass rate are learned and
    #: stored per entry, never pooled per provider (gr595548). ``None``
    #: when no rung was resolved.
    account: str | None = None
    #: ``llm_call_log.request_hash`` the call was logged under (the
    #: post-replacement request :func:`_record_dispatch` actually wrote), so a
    #: caller can point a stored verdict back at its replayable prompt. ``None``
    #: when nothing was logged (no store bound, ``log_call`` off, a lite row,
    #: or a failed write).
    request_hash: str | None = None
    #: Structured failure class (:mod:`precis.utils.llm.failure`):
    #: ``quota`` (Claude window exhausted), ``budget`` (a spend cap — the
    #: dollar breaker, provider credits, 402), ``rate`` (bare 429 /
    #: overloaded), ``transport`` (timeout, connection failure, 5xx),
    #: ``content`` (the model refused — no rung will do better) or
    #: ``unparseable`` (the reply carried no parseable JSON block — a
    #: format flake another rung's sample may clear). Stamped by
    #: the router on every classifiable ``error``; a successful result and
    #: an unrecognized failure stay ``None``. Every ``paused`` result
    #: carries a class. :class:`FailoverProvider` falls through on
    #: :data:`~precis.utils.llm.failure.FALL_THROUGH_CLASSES` and on an
    #: unclassified error, never on ``content``.
    reason_class: _failure.FailureClass | None = None
    #: Earliest sensible retry, UTC: the parsed quota reset, else the
    #: class's fixed horizon (:data:`~precis.utils.llm.failure.DEFAULT_HORIZON`).
    #: ``None`` when unclassified or ``content``.
    retry_at: datetime | None = None
    #: The identity the *wire* reported — never the requested/booked one.
    #: ``{"model": str, "provider": str|None, "quant": None}`` on
    #: OpenAI-compatible wires (the response body's fields, ``quant``
    #: unreported on every wire today); on the claude lanes ``model`` is
    #: the primary ``modelUsage`` id (most output tokens) and ``models``
    #: the full billed list. ``None`` when the wire carried no identity —
    #: never synthesized from request config.
    observed: dict[str, Any] | None = None
    #: A local endpoint cooldown prevented any request from being sent.
    local_endpoint_skipped: bool = False


def _observed_from_response(model: Any, provider: Any) -> dict[str, Any] | None:
    """Build ``LlmResult.observed`` from wire-reported fields.

    ``None`` unless the response reported a model id — a missing model
    means the wire carried no identity to record, and guessing from the
    request would silently turn *requested* into *observed*.
    """
    if not isinstance(model, str) or not model:
        return None
    return {
        "model": model,
        "provider": provider if isinstance(provider, str) else None,
        "quant": None,
    }


def _observed_from_claude_stream(raw_stdout: str | None) -> dict[str, Any] | None:
    """Build ``LlmResult.observed`` from a claude wire's ``modelUsage``.

    Works on both claude lanes: a ``claude_agent`` stream-json transcript
    and the single-line ``claude_p`` envelope share the trailing
    ``{"type":"result"}`` event shape :func:`stream_model_usage` reads.
    ``model`` is the primary id — the ``modelUsage`` entry billed for the
    most output tokens — so a call whose secondary-model set varies does
    not read as an identity change; the full billed list stays in
    ``models``. ``None`` when no result event/id exists.
    """
    usage = stream_model_usage(raw_stdout or "")
    ids = sorted(usage)
    if not ids:
        return None

    def _out(mid: str) -> int:
        entry = usage.get(mid)
        if not isinstance(entry, dict):
            return 0
        tokens = entry.get("outputTokens")
        if isinstance(tokens, bool) or not isinstance(tokens, int | float):
            return 0
        return int(tokens)

    return {
        "model": max(ids, key=lambda m: (_out(m), m)),
        "models": ids,
        "provider": None,
        "quant": None,
    }


def result_from_agent(res: AgentResult, *, model: str, tier: Tier) -> LlmResult:
    """Normalize a :class:`~precis.utils.claude_agent.AgentResult`.

    A CLEAN run (``terminal_reason`` ``None`` or ``'completed'`` — no
    ``error_*`` stream-json subtype) whose final text is nothing but an
    account-quota-exhaustion notice (gr345336) is reported
    ``paused``/``quota_exhausted`` instead of as an ordinary answer — see
    :attr:`LlmResult.quota_exhausted`. Anthropic gives this no reliable
    structural signal (it looks like a completed turn); text is all there is
    to key on.

    ``'completed'`` counts as clean because current CLIs stamp it on every
    finished turn, quota notices included (a 2026-10-01 quest_tick stream:
    ``"terminal_reason":"completed"`` beside ``"api_error_status":429``).
    A ``None``-only guard let those notices through as unparseable answers,
    which spent quest_tick's failure budget and rested qu164903 (gr345366).
    """
    result = LlmResult(
        text=res.final_text,
        cost_usd=res.cost_usd,
        turns_used=res.turns_used,
        model=model,
        tier=tier,
        duration_s=res.duration_s,
        tool_calls=res.tool_calls,
        raw_text=res.raw_stdout,
        terminal_reason=res.terminal_reason,
        input_tokens=res.input_tokens,
        output_tokens=res.output_tokens,
        cache_read_tokens=res.cache_read_tokens,
        cache_creation_tokens=res.cache_creation_tokens,
        observed=_observed_from_claude_stream(res.raw_stdout),
    )
    if res.terminal_reason in (None, "completed") and is_quota_exhaustion_text(
        res.final_text
    ):
        result = _replace(
            result,
            paused=True,
            quota_exhausted=True,
            reason_class="quota",
            retry_at=quota_retry_at(result.text),
            error=f"account quota exhausted: {res.final_text.strip()}",
        )
    return result


def result_from_claude_p(res: ClaudePResult, *, model: str, tier: Tier) -> LlmResult:
    """Normalize a :class:`~precis.utils.claude_p.ClaudePResult`.

    ``text`` is the assistant's reply with the metering envelope stripped
    (falls back to ``res.raw_stdout`` for a legacy 3-field ``ClaudePResult``
    or any stdout that wasn't an envelope — otherwise ``LlmResult.text``
    would silently become the metadata envelope, which
    :mod:`precis.taproot.canon` / :mod:`precis.utils.llm.requirement`'s
    ``res.data or _parse_json_object(res.text)`` fallbacks would then parse
    as if it were the judge's answer). ``data`` carries the parsed JSON dict
    so a judge caller reads ``LlmResult.data`` exactly as it read
    ``ClaudePResult.data``.

    Same quota-notice classification as :func:`result_from_agent`
    (gr345336): the CLI returns "You're out of extra usage · resets …" as
    an ordinary exit-0 reply on this lane too, and every ``CLAUDE_P``
    caller (quest_tick's three rungs, plan_tick, doctor_tick, …) then read
    it as an unparseable answer and *failed* the job instead of pausing
    for a free retry — ~2/3 of gr345366's "unparseable model output".
    """
    text = res.text or res.raw_stdout
    result = LlmResult(
        text=text,
        cost_usd=res.cost_usd,
        turns_used=None,
        model=model,
        tier=tier,
        data=res.data,
        input_tokens=res.input_tokens,
        output_tokens=res.output_tokens,
        cache_read_tokens=res.cache_read_tokens,
        cache_creation_tokens=res.cache_creation_tokens,
        observed=_observed_from_claude_stream(res.raw_stdout),
    )
    if not res.data and is_quota_exhaustion_text(text):
        result = _replace(
            result,
            paused=True,
            quota_exhausted=True,
            reason_class="quota",
            retry_at=quota_retry_at(result.text),
            error=f"account quota exhausted: {text.strip()}",
        )
    return result


def result_from_codex_exec(
    res: CodexExecResult, *, model: str, tier: Tier
) -> LlmResult:
    """Normalize a :class:`~precis.utils.codex_exec.CodexExecResult`.

    Same contract as :func:`result_from_claude_p`: ``text`` is the reply
    with the wire framing stripped (the joined ``agent_message`` items,
    falling back to ``raw_stdout`` for a bare-text run); ``data`` is the
    parsed JSON dict a judge caller reads. Same quota-notice check too —
    an exhausted ChatGPT window arrives as an ordinary exit-0 reply that
    IS the notice (or as a ``turn.failed``/``error`` event, folded in on
    the error path by :func:`_codex_error_result`), and the loose
    lead-ins in :mod:`precis.utils.llm.quota` (``usage limit`` family)
    match its wording. ``cost_usd`` stays ``None``: a subscription call
    reports tokens, never dollars.
    """
    text = res.text or res.raw_stdout
    result = LlmResult(
        text=text,
        cost_usd=res.cost_usd,
        turns_used=None,
        model=model,
        tier=tier,
        data=res.data,
        input_tokens=res.input_tokens,
        output_tokens=res.output_tokens,
        cache_read_tokens=res.cache_read_tokens,
    )
    if not res.data and is_quota_exhaustion_text(text):
        result = _replace(
            result,
            paused=True,
            quota_exhausted=True,
            reason_class="quota",
            retry_at=quota_retry_at(result.text),
            error=f"account quota exhausted: {text.strip()}",
        )
    return result


def result_from_openai(res: _HasText, *, model: str, tier: Tier) -> LlmResult:
    """Normalize a local ``LlmClient.complete`` result (OpenAI choices).

    Cost: prefer ``res.cost_usd`` (OpenRouter's ``usage.cost``); else price
    the token split via :mod:`precis.budget.pricing` (``None`` for an
    unpriced model, read as free by the cost bands).

    Data: parses the trailing JSON block out of ``text``
    (:func:`~precis.utils.claude_p._parse_last_json_block`, same as the
    claude path) so an OSS judge (chase verify, good_search triage, figure)
    reads ``LlmResult.data`` at parity instead of degrading to a fallback.

    Tokens: ``prompt_tokens``/``completion_tokens`` map onto
    :attr:`LlmResult.input_tokens`/``output_tokens``; no cache split (a
    local/OpenRouter ``usage`` block carries none — an honest ``None``, not
    a fabricated value).

    All fields read leniently (``getattr``), so a bare ``.text`` fake still
    normalizes.
    """
    from precis.budget.pricing import cost_from_tokens
    from precis.utils.claude_p import _parse_last_json_block

    prompt_tokens = getattr(res, "prompt_tokens", None)
    completion_tokens = getattr(res, "completion_tokens", None)
    cost = getattr(res, "cost_usd", None)
    if cost is None:
        cost = cost_from_tokens(
            model, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens
        )
    return LlmResult(
        text=res.text,
        cost_usd=cost,
        turns_used=None,
        model=model,
        tier=tier,
        data=_parse_last_json_block(res.text),
        total_tokens=getattr(res, "total_tokens", None),
        input_tokens=prompt_tokens,
        output_tokens=completion_tokens,
        stop_reason=getattr(res, "finish_reason", None),
        observed=_observed_from_response(
            getattr(res, "response_model", None),
            getattr(res, "response_provider", None),
        ),
    )


# ── the request + route seam ────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class LlmImage:
    """One raster image a request grounds on (gr497688 S3 — figure
    descriptions are vision calls). ``data`` is the encoded image
    (PNG today); ``media_type`` its mime. Only the ``claude_p`` rung
    attaches images to the wire — ``claude -p`` reads the bytes piped on
    stdin; every other transport (``claude_agent``, OSS, local) drops
    them (text-only degrade — vision is a Sonnet-class feature)."""

    data: bytes
    media_type: str = "image/png"


def _content_text(content: Any) -> str:
    """Message ``content`` → its text: a ``str`` passes through; an
    Anthropic content-block list joins its ``text`` blocks (image blocks
    carry no text)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(b.get("text", ""))
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return str(content)


def _content_images(content: Any) -> tuple[LlmImage, ...]:
    """The Anthropic ``image`` blocks in a block-list ``content``,
    normalized to :class:`LlmImage` (base64 ``source.data`` decoded)."""
    if not isinstance(content, list):
        return ()
    out: list[LlmImage] = []
    for b in content:
        if not isinstance(b, dict) or b.get("type") != "image":
            continue
        src = b.get("source") or {}
        raw = src.get("data")
        if isinstance(raw, str):
            data = base64.b64decode(raw)
        elif isinstance(raw, (bytes, bytearray)):
            data = bytes(raw)
        else:
            continue
        out.append(
            LlmImage(data=data, media_type=str(src.get("media_type") or "image/png"))
        )
    return tuple(out)


def _text_only_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten block-list ``content`` to plain text for the OSS/local
    wires — ``/v1/chat/completions`` takes ``str`` content (or OpenAI
    ``image_url`` blocks, which the Sonnet-class-only vision feature
    never needs), so Anthropic ``image`` blocks would 400 the call."""
    if all(isinstance(m.get("content"), str) for m in messages):
        return messages
    return [dict(m, content=_content_text(m.get("content"))) for m in messages]


@dataclass
class LlmRequest:
    """One routed LLM call. ``tier`` + ``tools_needed`` pick the
    transport; the rest are pass-through knobs for the chosen wrapper.

    ``prompt`` feeds the ``claude_*`` transports (and, when ``messages``
    is unset, the local transport as a single user turn); ``messages``
    is the OpenAI-shaped alternative for the local transport. ``model``
    overrides :func:`resolve_model` when a caller pins one explicitly.
    ``messages`` content may be a ``str`` or an Anthropic content-block
    list — :class:`DispatchClient` splits the block list into prompt
    text (``_content_text``) plus ``images``; the claude transports attach
    them, the OSS/local wires read text only (:func:`_text_only_messages`).
    """

    tier: Tier
    prompt: str = ""
    messages: list[dict[str, Any]] | None = None
    images: tuple[LlmImage, ...] = ()
    tools_needed: bool = False
    model: str | None = None
    max_usd: float | None = None
    timeout_s: float | None = None
    #: Stream the completion over SSE (``OPENAI_TOOLS`` only). When set,
    #: ``timeout_s`` becomes the hard wall ceiling per turn while a separate
    #: idle timeout (:func:`_stream_idle_timeout_s`) detects a dead
    #: connection, so an actively-reasoning model isn't cut by a blind socket
    #: cap; an abort preserves partial output (``StreamTimeout`` →
    #: ``LlmResult.text``). Default ``False`` = the blocking POST.
    stream: bool = False
    #: Completion-length cap. Local/openai-compat: the ``LlmConfig.max_tokens``
    #: field, a real generation-time stop (``None`` keeps its default, 220 —
    #: the summarizer's short-gloss cap; a longer structured payload, e.g.
    #: paper_glossary, pins its own or the JSON truncates). ``OPENAI_TOOLS``:
    #: same effect via the per-turn wire payload (:func:`run_oss_tool_loop`).
    #: ``claude_agent`` (the ``claude`` CLI) has no completion-length flag —
    #: only ``--max-turns``/``--max-budget-usd``, neither of which bounds one
    #: response — so :class:`ClaudeAgentProvider` treats a set ``max_tokens``
    #: as **best-effort post-hoc truncation** (:func:`_truncate_to_max_tokens`):
    #: the full response still generates and is billed. A caller needing a
    #: real generation-time cap must use a local/openai-compat tier.
    max_tokens: int | None = None
    #: Reasoning + sampling passthrough. ``None`` on either ⇒ :func:`route`
    #: resolves the tier default (:func:`_tier_gen_defaults`): ``SMALL`` gets
    #: thinking **off** + temperature **0.0** (deterministic, and required for
    #: a local thinking-only model — thinking left on there yields an empty
    #: completion); every other tier gets thinking **on** + temperature
    #: **None** (provider default, field omitted from the wire). An explicit
    #: value here always wins. On ``claude_p`` a *caller-pinned* ``False``
    #: reaches the child as ``MAX_THINKING_TOKENS=0`` (extended thinking
    #: off — the knob exists, the lane billed hidden thinking tokens
    #: without it, gr506762); a tier-default fill stays off the wire —
    #: thinking-off is a per-job opt-in (``measure_accept``,
    #: ``survey_extract:table_recipe``), not a tier property: the
    #: ``SMALL`` default exists for the *local* thinking-only models, and
    #: forwarding it to ``claude -p`` darkened every claude_p rung that
    #: tier landed on (``thinking_explicit`` below). ``claude_agent`` has
    #: no such knob and ignores the field.
    thinking: bool | None = None
    #: Provenance stamp for :attr:`thinking`, written once by
    #: :func:`route` at gen-param resolution: ``None`` = not yet routed
    #: (``thinking`` is still the raw caller value), ``True`` = the caller
    #: pinned it, ``False`` = ``route`` filled the tier default.
    #: :class:`ClaudePProvider` forwards ``thinking`` only when this is
    #: not ``False`` — an unrouted request's ``thinking`` is caller-set
    #: by definition, so it still counts as explicit.
    thinking_explicit: bool | None = None
    temperature: float | None = None
    #: A booked OpenRouter variant (``meta.endpoints``: provider/quant/window)
    #: + reasoning effort, pinned onto the ``openai_compat`` wire so the call
    #: reproducibly hits that provider×quant instead of OpenRouter
    #: load-balancing. ``None`` ⇒ slug only. A ``select_offering`` caller
    #: threads ``Selection.endpoint`` here.
    endpoint: dict[str, Any] | None = None
    effort: str | None = None
    #: Strict rung filter on the resolved chain — ``'local'``/``'cloud'`` keep
    #: only matching rungs (:func:`_rung_is_cloud`); any other value is a
    #: no-op. Unlike :func:`_apply_cloud_throttle`'s fallback-to-paused
    #: behavior, this is **strict**: emptying an otherwise-nonempty chain is
    #: an *error* result, not a silent degrade.
    placement: str | None = None
    #: Direct local-serving base URL (llama-swap's OpenAI endpoint), threaded
    #: by :func:`route` when a reserved
    #: :class:`~precis.utils.llm.local_serving.LocalSlot` declares an
    #: ``endpoint`` — the LOCAL transport routes here instead of the default.
    #: ``None`` ⇒ the ``LlmConfig.from_env`` URL.
    local_url: str | None = None
    #: Per-rung ``reasoning_effort`` for the LOCAL wire (``low``/``medium``/
    #: ``high``), stamped by :class:`FailoverProvider` from
    #: :attr:`Rung.reasoning_effort`; :func:`_dispatch_local` sends it as
    #: ``extra_body={"reasoning_effort": ...}``. ``None`` ⇒ nothing extra.
    local_reasoning_effort: str | None = None
    #: A ``llm.profiles`` entry name — stamped by
    #: :class:`FailoverProvider` from :attr:`Rung.profile`, or pinned by a
    #: caller dispatching at one named provider. The hosted wires
    #: (:func:`_dispatch_openai_compat`, :func:`run_oss_tool_loop`) then use
    #: that profile's ``base_url``/key instead of the process-wide
    #: ``PRECIS_LLM_BASE_URL``/host-keyed default. ``None`` ⇒ unchanged.
    profile: str | None = None
    #: Optional synchronous budget reservation before each provider attempt.
    admit_attempt: Callable[[], bool] | None = None
    #: Caller label ("dream", "review:structural", "chase:verify", ...) — the
    #: categorical feature the route-log keys on. Free-form; empty if unset.
    source: str = ""
    #: Demand metadata only; deliberately excluded from request serialization.
    task_kind: str | None = None
    consequence: str | None = None
    privacy_class: str = "default"
    #: Caller-owned JSON telemetry, merged into the call-log features. Omitted
    #: from serialized requests when unset, preserving existing request hashes.
    features: dict[str, Any] | None = None
    #: The ref this call is *for* (a quest/paper/todo id), stamped onto
    #: ``llm_call_log.ref_id`` for entity-level attribution. ``None`` ⇒
    #: pass-level only. Cannot be back-filled — an inproc pass with a natural
    #: ref should set it.
    ref_id: int | None = None
    #: Who waits on this call — ``interactive`` / ``deliverable`` /
    #: ``background`` (:mod:`precis.budget.work_class`); picks the quota-taper
    #: floors (:data:`precis.budget.quota.TAPER_FLOORS`). ``None`` ⇒ the
    #: ambient ``work_class_scope`` (MCP tool call, web request) or background.
    work_class: str | None = None
    #: The tier/model a caller asked for first when this call is its budget
    #: *degradation* — a smaller tier or local retry after that one paused at
    #: the breaker (asa_bot's chat turns, gr479851). Stamped into the
    #: route-log features so the Budget tab can count degraded routing.
    #: ``None`` ⇒ an ordinary call.
    degraded_from: str | None = None
    #: The keyword rule that retargeted this call, stamped by :func:`route`
    #: when a :mod:`precis.utils.llm.keyword_route` rule matched (the
    #: ``llm_keyword_routes.id`` / ``code:<n>`` id, logged into the route-log
    #: features). Always ``None`` on a caller-built request.
    keyword_rule: str | None = None
    #: Write this call to the route-log at all. ``False`` = no row.
    log_call: bool = True
    #: Store the full request/response text (the ``llm_blob`` replay
    #: material) alongside the metadata row. A high-volume mechanical batch
    #: pass (per-chunk summarize/classify) sets ``False`` for a **lite** row:
    #: metadata (chars/cost/duration/ref_id, ~660 B/row) is kept, the
    #: per-call blob is not. Ignored when ``log_call`` is ``False``.
    log_blobs: bool = True
    # claude_agent pass-through knobs (ignored by the other transports).
    system_prompt: str | Path | None = None
    mcp_config: str | Path | None = None
    max_turns: int = 20
    #: ``claude -p`` reports ``total_cost_usd``/``num_turns``/``usage`` only in
    #: the trailing stream-json ``result`` event — the text path has no cost
    #: source (the stderr ``Cost: $N.NN`` regex fallback no longer matches
    #: modern Claude Code output). Defaulting this to ``stream-json`` makes
    #: cost the default and ``text`` the opt-out; the other transports ignore
    #: it, and callers reading ``LlmResult.text`` are unaffected (the
    #: stream-json path lifts the result event into ``final_text``, changing
    #: only ``raw_text``'s shape).
    output_format: str = "stream-json"
    disallowed_tools: tuple[str, ...] = field(default_factory=tuple)
    permission_mode: str | None = None
    #: Keep per-turn host MCP configs from being replaced by the container's.
    allow_agent_container: bool = True
    #: Optional verb allowlist for the in-process OPENAI_TOOLS transport.
    openai_tool_allowlist: frozenset[str] | None = None
    #: ``(store, ref_id, source)`` for a ``ref_events`` audit row on success
    #: (CAD/structure/follow-up paths). ``store`` is typed loosely to keep
    #: this module free of the DB import chain.
    log_event: tuple[Any, int, str] | None = None
    # Extra CLI flags forwarded to the claude_* transports.
    extra_args: tuple[str, ...] = field(default_factory=tuple)
    #: Extra top-level ``--settings`` JSON keys for the ``claude_agent``
    #: transport (asa: ``autoMemoryEnabled``/``disableBundledSkills``).
    settings_extra: Mapping[str, Any] | None = None
    #: Extra env vars overlaid onto the ``claude_agent`` subprocess env (the
    #: planner tick's runtime back-doors: ``PRECIS_CURRENT_TODO``/``_MODEL``/
    #: ``PRECIS_WORKSPACE``/the agentlog id/``PRECIS_KINDS_DISABLED``). The
    #: spawned MCP server inherits them; on ``OPENAI_TOOLS`` — no subprocess
    #: env to inherit — the same keys bind the per-tick ContextVar for the
    #: loop's span instead (:func:`_overlay_tick_context`), so run attribution
    #: (``tool_calls.agentlog_id``/``source``, ``touched`` links) works
    #: in-process too. The router adds ``PRECIS_CURRENT_SOURCE`` = ``source``
    #: (see :func:`_overlay_with_source`) unless the caller set it. Other
    #: transports ignore it. ``None`` ⇒ inherit the worker env unchanged.
    env_overlay: dict[str, str] | None = None
    #: Working directory for the ``claude_agent`` subprocess — a CLAUDE.md-free
    #: neutral cwd so ``claude -p`` discovers no ambient project persona.
    #: Ignored by other transports. ``None`` ⇒ the worker's cwd.
    cwd: str | Path | None = None
    #: Real-time progress callback, awaited once per parsed ``stream-json``
    #: event as a ``claude_agent`` run streams (asa_bot's Discord "thinking…"
    #: updates). Only :func:`dispatch_async` honors this; the sync
    #: :func:`route` has no streaming path and ignores it. ``None`` ⇒ no
    #: callback, and :func:`dispatch_async` delegates to sync ``route``.
    on_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None
    #: Strict transport pin (td573740): keep only rungs on this transport —
    #: a ``params.envelope``-declared plan_tick sets
    #: :data:`Transport.CLAUDE_AGENT` because the named envelope's facets
    #: (the ``--tools`` allowlist, the write-kind env fence) exist only on
    #: that wire. Strict like :attr:`placement`: an emptied nonempty chain
    #: is an error result, never a silent fall-through to an unboxed rung.
    #: ``None`` ⇒ no filter (the open default).
    require_transport: Transport | None = None
    #: The caller's hard gate — an :data:`AcceptFn` judged per attempt
    #: inside the ladder: ``True`` accepts the error-free reply, ``False``
    #: (or the contract's own reason string) rejects it, walking past to
    #: the next rung and stamping :attr:`LlmResult.gate_verdict` on each
    #: attempt (gr595543: a gate rejection IS the escalation trigger —
    #: attempt N+1 on a bigger rung, not an invisible same-model retry).
    #: Caller-side only: never serialized into the request, never sent to
    #: a transport. ``None`` ⇒ error-free accepts (transport-error-only
    #: failover — the default).
    accept: AcceptFn | None = None
    #: Pin a single Claude Agent rung for streaming dispatch, overriding live
    #: tier and operation routing. A rejected rung ends the call.
    stream_rung: Rung | None = None
    #: Opt into a dedicated process group and receive its ID on spawn.
    on_process_group: Callable[[int], None] | None = None

    def __post_init__(self) -> None:
        if self.task_kind is not None and not isinstance(self.task_kind, str):
            raise ValueError("task_kind must be a string or None")
        if self.consequence not in (None, "low", "medium", "high"):
            raise ValueError("consequence must be low, medium, high or None")
        if self.privacy_class not in ("default", "local-only"):
            raise ValueError("privacy_class must be default or local-only")


class LlmProvider(Protocol):
    """One narrow port every backend implements.

    Takes a resolved ``model`` id and an :class:`LlmRequest`, returns a
    normalized :class:`LlmResult` — folds transport failures into
    :attr:`LlmResult.error` rather than raising (a programming error, an
    unwired path, still raises). :data:`_PROVIDERS` maps each
    :class:`Transport` to one implementation; :func:`route` is the only
    caller. Adding a backend is a new class + a registry row — no caller,
    ``route``, or :class:`Tier` change.
    """

    def run(self, req: LlmRequest, *, model: str) -> LlmResult: ...


#: Rough words-per-token ratio for approximating a length cap on a transport
#: that has no native ``max_tokens`` knob — mirrors
#: ``precis.reading.cast_common._TOKENS_PER_WORD`` (kept as a local constant
#: here so this module doesn't reach into the reading layer).
_APPROX_TOKENS_PER_WORD = 1.4


def _truncate_to_max_tokens(text: str, max_tokens: int) -> str:
    """Best-effort post-hoc length cap for ``claude_agent`` (see
    :attr:`LlmRequest.max_tokens` — the CLI has no generation-time stop, so
    the model still runs to completion and is billed regardless).

    Restores the output-length guarantee a duration-targeted pass needs (a
    nidra/brief that must fit its spoken-time budget) by cutting the text
    back after the fact: snaps to the last paragraph break at/before the
    word budget (falls back to a sentence break, then a hard word cut).
    """
    budget_words = max(1, int(max_tokens / _APPROX_TOKENS_PER_WORD))
    positions = list(re.finditer(r"\S+", text))
    if len(positions) <= budget_words:
        return text
    cutoff = positions[budget_words - 1].end()
    para_break = text.rfind("\n\n", 0, cutoff)
    if para_break > 0:
        return text[:para_break].rstrip()
    sentence_break = max(
        (
            text.rfind(marker, 0, cutoff)
            for marker in (". ", "! ", "? ", ".\n", "!\n", "?\n")
        ),
        default=-1,
    )
    if sentence_break > 0:
        return text[: sentence_break + 1].rstrip()
    return text[:cutoff].rstrip()


class ClaudeAgentProvider:
    """``claude -p`` multi-turn agent (MCP tools, stream-json result).

    Wraps :func:`~precis.utils.claude_agent.call_claude_agent` via the
    module global so a test that monkeypatches ``router.call_claude_agent``
    still intercepts it.

    ``bare`` comes from the chain rung (see :class:`Rung`) and forces
    API-key auth for this rung's calls.
    """

    def __init__(self, *, bare: bool = False) -> None:
        self._bare = bare

    def run(self, req: LlmRequest, *, model: str) -> LlmResult:
        try:
            res = call_claude_agent(
                req.prompt,
                model=model,
                bare=self._bare,
                system_prompt=req.system_prompt,
                mcp_config=req.mcp_config,
                max_turns=req.max_turns,
                timeout_s=req.timeout_s,
                max_usd=req.max_usd,
                output_format=req.output_format,
                disallowed_tools=req.disallowed_tools,
                permission_mode=req.permission_mode or "bypassPermissions",
                allow_container=req.allow_agent_container,
                extra_args=req.extra_args,
                settings_extra=req.settings_extra,
                log_event=req.log_event,
                env_overlay=_overlay_with_source(req),
                cwd=req.cwd,
                # gr463517: a tool-using pass with an MCP config only starts
                # once ``precis`` reports connected (fail closed, $0 otherwise).
                # Derived here, not a new LlmRequest field. The async twin
                # (``_dispatch_claude_agent_async``) is deliberately ungated.
                require_mcp=(
                    ("precis",)
                    if req.tools_needed and req.mcp_config is not None
                    else ()
                ),
            )
        except ClaudeProcessError as exc:
            return _error_result(exc, model=model, tier=req.tier)
        result = result_from_agent(res, model=model, tier=req.tier)
        if req.max_tokens is not None and result.error is None:
            # No CLI flag bounds a single response's length (see
            # LlmRequest.max_tokens) — truncate post-hoc so a caller that
            # pinned a budget (a duration-targeted cast) still gets output
            # that fits it, even though the full (costly) generation ran.

            result = _replace(
                result, text=_truncate_to_max_tokens(result.text, req.max_tokens)
            )
        return result


class ClaudePProvider:
    """``claude -p`` one-shot JSON judge (no tools, last-JSON-block).

    ``bare`` comes from the chain rung (see :class:`Rung`) and forces
    API-key auth for this rung's calls.
    """

    def __init__(self, *, bare: bool = False) -> None:
        self._bare = bare

    def run(self, req: LlmRequest, *, model: str) -> LlmResult:
        try:
            pres = call_claude_p(
                req.prompt,
                model=model,
                max_usd=_claude_p_max_usd(req),
                timeout_s=_claude_p_timeout_s(req),
                extra_args=req.extra_args,
                bare=self._bare,
                images=req.images,
                # Forward thinking only when the caller pinned it — a
                # tier-default fill (thinking_explicit=False) stays off
                # the wire or every SMALL-tier request landing here would
                # lose thinking to MAX_THINKING_TOKENS=0, a knob that
                # exists for the *local* thinking-only rung. An unrouted
                # request (explicit=None) is caller-set by definition.
                thinking=(req.thinking if req.thinking_explicit is not False else None),
            )
        except ClaudeProcessError as exc:
            return _error_result(exc, model=model, tier=req.tier)
        return result_from_claude_p(pres, model=model, tier=req.tier)


def _codex_error_result(exc: CodexExecError, *, model: str, tier: Tier) -> LlmResult:
    """Fold a ``codex exec`` failure into a normalized error result.

    :func:`_error_result` already maps the structural classes
    (``binary_missing`` → ``cli_unavailable``, ``timed_out`` → ``paused``,
    non-zero exit → classified error). The lane's own addition: the CLI's
    extracted ``reply`` (an ``agent_message`` that failed the contract, or
    a ``turn.failed``/``error`` event's message — the shape a ChatGPT
    usage-limit notice arrives in) is surfaced as ``text`` and
    quota-checked, so the rung *pauses* rather than failing — the same
    treatment :func:`result_from_agent` gives a quota word-salad reply
    (gr345336's lesson: a subscription exhaustion must never read as an
    unparseable answer and burn a failure budget)."""
    result = _error_result(exc, model=model, tier=tier)
    reply = getattr(exc, "reply", None)
    if reply is not None:
        result = _replace(result, text=reply)
    if result.cli_unavailable or result.timed_out:
        return result
    notice = result.text or (result.error or "")
    if result.reason_class == "quota" or (notice and is_quota_exhaustion_text(notice)):
        return _replace(
            result,
            paused=True,
            quota_exhausted=True,
            reason_class="quota",
            retry_at=result.retry_at or quota_retry_at(notice),
        )
    if isinstance(exc, CodexExecUnparseableError):
        return _classified(result, reason_class="unparseable")
    return result


class CodexExecProvider:
    """``codex exec`` one-shot judge on the ChatGPT subscription
    (:mod:`precis.utils.codex_exec`, gr543830). Ships dark — the rung gate
    drops it until the lane is lit; reachable only via an operator chain
    rung, never :func:`select_transport`."""

    def run(self, req: LlmRequest, *, model: str) -> LlmResult:
        try:
            cres = call_codex_exec(
                req.prompt,
                model=model,
                timeout_s=req.timeout_s,
                extra_args=req.extra_args,
            )
        except CodexExecError as exc:
            return _codex_error_result(exc, model=model, tier=req.tier)
        return result_from_codex_exec(cres, model=model, tier=req.tier)


class LocalProvider:
    """Loopback local ``LlmClient`` — OpenAI ``/v1/chat/completions``,
    tool-less local completion."""

    def run(self, req: LlmRequest, *, model: str) -> LlmResult:
        return _dispatch_local(req, model)


class OpenAICompatProvider:
    """A *hosted* OpenAI-compatible OSS backend — OpenRouter / DeepInfra / a
    remote vLLM — over the same ``/v1/chat/completions`` wire as the loopback
    proxy, but at ``PRECIS_LLM_BASE_URL`` and authed with a vault-resolved
    key (:func:`_provider_api_key`, keyed off that url's host).

    Tool-less (summarize/classify/judge calls); tool-using calls take
    :class:`OpenAIToolsProvider`. Model ids come from ``resolve_model``'s
    table, so a deployment points ``PRECIS_MODEL_*`` at OSS ids (e.g.
    ``PRECIS_MODEL_OPUS=deepseek-ai/DeepSeek-V3``).
    """

    def run(self, req: LlmRequest, *, model: str) -> LlmResult:
        return _dispatch_openai_compat(req, model)


class OpenAIToolsProvider:
    """An OSS model driving the precis verbs over the OpenAI ``tools=`` wire.

    :func:`~precis.utils.llm.openai_tools.run_tool_loop` drives a hosted or
    local OSS backend (``PRECIS_LLM_BASE_URL``, vault key) through a
    tool-calling conversation, executing each call in-process via
    ``runtime.dispatch`` — no MCP socket round-trip. Serves both a served
    local model backing ``BIG`` and hosted OpenAI-compatible
    cloud calls.
    """

    def run(self, req: LlmRequest, *, model: str) -> LlmResult:
        return _dispatch_openai_tools(req, model)


# The Transport → provider registry: the ONE place a transport binds to a
# concrete backend. Swap or add a row to reroute without touching callers.
_PROVIDERS: dict[Transport, LlmProvider] = {
    Transport.CLAUDE_AGENT: ClaudeAgentProvider(),
    Transport.CLAUDE_P: ClaudePProvider(),
    Transport.LOCAL: LocalProvider(),
    Transport.OPENAI_COMPAT: OpenAICompatProvider(),
    Transport.OPENAI_TOOLS: OpenAIToolsProvider(),
    Transport.CODEX_EXEC: CodexExecProvider(),
}

# Import-time totality guard: every Transport must have a provider, so
# adding one without wiring a backend is a load-time failure, not a
# KeyError at dispatch (mirrors the _TIER_MODEL resolver assert above).
assert set(_PROVIDERS) == set(Transport), "dispatch: provider registry is not total"


def provider_for(transport: Transport, *, bare: bool = False) -> LlmProvider:
    """The provider bound to ``transport`` — the registry accessor.

    ``bare=True`` (a rung's API-key opt-in) can't come from the shared
    registry: it holds one stateless singleton per transport, and flipping
    auth on it would leak onto every other caller. Build a per-rung instance
    instead; only the two claude transports carry the flag.
    """
    if not bare:
        return _PROVIDERS[transport]
    if transport is Transport.CLAUDE_P:
        return ClaudePProvider(bare=True)
    if transport is Transport.CLAUDE_AGENT:
        return ClaudeAgentProvider(bare=True)
    log.warning(
        "llm-chain: bare=true on a %s rung has no effect — API-key auth is a "
        "claude-transport concept (claude_p / claude_agent); the OSS wires "
        "authenticate with their own vault-resolved keys.",
        transport.value,
    )
    return _PROVIDERS[transport]


# ── named provider profiles (llm.profiles) ─────────────────────────────
#
# One process-wide ``PRECIS_LLM_BASE_URL`` cannot route two hosted
# providers in a single chain: every hosted rung read the same env url and
# the same host-keyed vault lookup. A *provider profile* names a hosted
# endpoint + its credential + a billing kind, so a chain can mix providers
# per rung (gr543825 — the prerequisite for the subscription lanes). The
# table lives where the other live router config lives: the
# ``llm.profiles`` ``app_settings`` row (a JSON name → profile map),
# overridable per-process by ``PRECIS_LLM_PROFILES`` — same mechanism and
# precedence as ``llm.chain.<tier>`` (:mod:`precis.utils.llm.live_config`).
# No profile named anywhere ⇒ byte-identical behaviour.


@dataclass(frozen=True, slots=True)
class SubscriptionCap:
    """A subscription profile's window budget.

    ``calls`` / ``tokens`` bound usage inside a ``window_s``-second window;
    either may be ``None`` (unbounded on that axis). Each bounded axis is a
    pool row, ``llm:<profile>:calls`` / ``llm:<profile>:tokens``
    (:func:`~precis.utils.llm.accounts.consume_cap`): a window opens with
    the first call after the last one reset, and the count is shared by
    every process on the store.
    """

    calls: int | None
    tokens: int | None
    window_s: float


@dataclass(frozen=True, slots=True)
class ProviderProfile:
    """A named hosted-provider endpoint a chain rung can pin.

    ``base_url`` replaces the process-wide ``PRECIS_LLM_BASE_URL`` for that
    rung; ``api_key_ref`` names a vault/env secret resolved **at call
    time** (:func:`_profile_api_key`) — the key value is never stored on
    the profile and never logged. ``base_url`` + ``api_key_ref`` are
    bound at send time by a per-key host allowlist
    (:func:`_profile_base_url_refusal`, gr586613): a profile write can
    only point a provider key at hosts the code names. ``kind`` is
    ``'metered'`` (per-token billing — the default) or
    ``'subscription'`` (a flat plan the bulk
    guard + window cap protect). ``cap`` bounds a subscription profile's
    usage per window, metered in the pool ledger under the profile's name
    — so a capped profile's name must be a pool-key account segment
    (``[a-z0-9-]+``).

    ``adapter`` opts the wire into a provider-specific request/failure
    shape (:data:`_PROFILE_ADAPTERS` — ``'kimi'`` →
    :mod:`precis.utils.llm.kimi`). ``gate`` names a ``service_config``
    service that must be lit (``prio > 0``) before the profile's rungs
    may run — the dark switch a subscription adapter ships behind.
    ``ops`` (subscription profiles only) allowlists the ``req.source``
    ops the rung serves (:func:`_subscription_refusal`): ``None`` (the
    key absent or null) means no op gate; a present list is the
    allowlist — an explicitly **empty** list serves nothing (the Kimi
    adapter shipped that way under the 2026-11-01 ruling; it ships
    ``ops`` absent since the 2026-11-07 ruling, gr543829).
    ``thinking_required`` lists model ids the wire must never send a
    thinking-disable directive for (:func:`openrouter_routing`).
    """

    name: str
    base_url: str
    api_key_ref: str | None
    kind: str  # 'metered' | 'subscription'
    cap: SubscriptionCap | None
    adapter: str | None
    gate: str | None
    ops: frozenset[str] | None
    thinking_required: frozenset[str] | None


#: ``adapter`` values :func:`resolve_profile` accepts — each names a
#: provider-specific wire shape; today only the Kimi Code subscription
#: adapter (:mod:`precis.utils.llm.kimi`, gr543829).
_PROFILE_ADAPTERS: frozenset[str] = frozenset({"kimi"})


def _parse_profile_cap(name: str, raw: object) -> SubscriptionCap | None:
    """Validate a profile's ``cap`` block; ``None`` when malformed (the
    caller treats a malformed cap as a malformed profile — it logs why)."""
    if not isinstance(raw, dict):
        log.warning("llm-profile %r: cap must be an object (%r)", name, raw)
        return None
    window = raw.get("window_s")
    if not isinstance(window, (int, float)) or isinstance(window, bool) or window <= 0:
        log.warning(
            "llm-profile %r: cap.window_s must be a positive number (%r)",
            name,
            window,
        )
        return None
    limits: dict[str, int | None] = {}
    for key in ("calls", "tokens"):
        value = raw.get(key)
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool) or value <= 0
        ):
            log.warning(
                "llm-profile %r: cap.%s must be a positive int (%r)",
                name,
                key,
                value,
            )
            return None
        limits[key] = value
    return SubscriptionCap(
        calls=limits["calls"], tokens=limits["tokens"], window_s=float(window)
    )


def resolve_profile(name: str | None) -> ProviderProfile | None:
    """Resolve a named provider profile from ``llm.profiles``.

    ``None`` for an unset name, an unknown name, or a malformed entry —
    each malformed field is warned once per read; the rung's host-availability
    check (:func:`_hosted_oss_unavailable`) and the hosted wires' config
    guard turn the unresolvable name into a named failure rather than a
    silent fall-back to ``PRECIS_LLM_BASE_URL`` (which would send the call
    — and someone else's key — to a different provider than the chain
    pinned).
    """
    if not name:
        return None
    from precis.utils.llm import live_config

    raw = (live_config.profiles_override() or {}).get(name)
    if not isinstance(raw, dict):
        log.warning(
            "llm-profile: %r has no entry in llm.profiles — rungs naming it "
            "cannot dispatch",
            name,
        )
        return None
    base_url = raw.get("base_url")
    if not isinstance(base_url, str) or not (
        urlparse(base_url).scheme and urlparse(base_url).netloc
    ):
        log.warning(
            "llm-profile %r needs a full http(s) base_url (%r) — ignored",
            name,
            base_url,
        )
        return None
    api_key_ref = raw.get("api_key_ref")
    if api_key_ref is not None and not isinstance(api_key_ref, str):
        log.warning(
            "llm-profile %r: api_key_ref must name a vault/env secret (%r) — ignored",
            name,
            api_key_ref,
        )
        return None
    kind = raw.get("kind", "metered")
    if kind not in ("metered", "subscription"):
        log.warning(
            "llm-profile %r: kind must be 'metered' or 'subscription' (%r) — ignored",
            name,
            kind,
        )
        return None
    cap: SubscriptionCap | None = None
    if raw.get("cap") is not None:
        cap = _parse_profile_cap(name, raw["cap"])
        if cap is None:
            return None
        from precis.utils.llm.accounts import POOL_ACCOUNT_RE

        if not POOL_ACCOUNT_RE.fullmatch(name):
            log.warning(
                "llm-profile %r: a capped profile's name keys its cap pools "
                "(llm:<name>:calls|tokens) and must match [a-z0-9-]+ — ignored",
                name,
            )
            return None
    adapter = raw.get("adapter")
    if adapter is not None and (
        not isinstance(adapter, str) or adapter not in _PROFILE_ADAPTERS
    ):
        log.warning(
            "llm-profile %r: adapter must be one of %s (%r) — ignored",
            name,
            sorted(_PROFILE_ADAPTERS),
            adapter,
        )
        return None
    gate = raw.get("gate")
    if gate is not None and (not isinstance(gate, str) or not gate.strip()):
        log.warning(
            "llm-profile %r: gate must name a service_config service (%r) — ignored",
            name,
            gate,
        )
        return None
    ops = _parse_profile_str_list(name, raw, "ops")
    if ops is None:
        return None
    thinking_required = _parse_profile_str_list(name, raw, "thinking_required")
    if thinking_required is None:
        return None
    return ProviderProfile(
        name=name,
        base_url=base_url,
        api_key_ref=api_key_ref,
        kind=kind,
        cap=cap,
        adapter=adapter,
        gate=gate.strip() if isinstance(gate, str) else None,
        # ``ops`` distinguishes absent (``None`` — no allowlist) from a
        # present list: an explicit ``"ops": []`` is an allowlist that
        # serves nothing, not a missing gate.
        ops=ops if raw.get("ops") is not None else None,
        thinking_required=thinking_required or None,
    )


def _parse_profile_str_list(name: str, raw: dict, key: str) -> frozenset[str] | None:
    """Parse a profile's optional string-list field (``ops``,
    ``thinking_required``) — ``frozenset`` of entries, ``frozenset()``
    absent, or ``None`` on a malformed value (the caller drops the
    profile, same as every other malformed field)."""
    value = raw.get(key)
    if value is None:
        return frozenset()
    if not isinstance(value, list) or not all(
        isinstance(v, str) and v.strip() for v in value
    ):
        log.warning(
            "llm-profile %r: %s must be a list of non-empty strings (%r) — ignored",
            name,
            key,
            value,
        )
        return None
    return frozenset(v.strip() for v in value)


def _cap_limits(cap: SubscriptionCap) -> dict[str, int]:
    """The cap's bounded axes (``calls`` / ``tokens``) and their limits."""
    return {
        axis: limit
        for axis, limit in (("calls", cap.calls), ("tokens", cap.tokens))
        if limit is not None
    }


def _subscription_tally(profile: ProviderProfile, result: LlmResult) -> None:
    """Meter one dispatched subscription-rung call into the profile's cap
    pools (:func:`~precis.utils.llm.accounts.consume_cap`): 1 call and its
    tokens, on each axis the cap bounds.

    Counts every completed attempt — even an error result went out over
    the wire and may have drawn plan usage, so counting it is the safe
    side for a cap. Tokens prefer the provider's ``usage.total_tokens``
    (what it billed), falling back to the input+output split. Dark without
    a bound store; a failed write warns and never raises.
    """
    cap = profile.cap
    if cap is None:
        return
    from precis.budget import meter as _meter

    store = _meter.active_store()
    if store is None:
        return
    from precis.utils.llm.accounts import consume_cap

    tokens = result.total_tokens
    if tokens is None:
        tokens = (result.input_tokens or 0) + (result.output_tokens or 0)
    spent = {"calls": 1, "tokens": int(tokens or 0)}
    now = datetime.now(UTC)
    for axis, limit in _cap_limits(cap).items():
        try:
            consume_cap(
                store,
                profile.name,
                axis=axis,
                amount=spent[axis],
                limit=limit,
                window_s=cap.window_s,
                now=now,
            )
        except Exception:
            log.warning(
                "llm-profile %r: cap pool write failed (%s)",
                profile.name,
                axis,
                exc_info=True,
            )


def _subscription_cap_refusal(
    profile: ProviderProfile,
    cap: SubscriptionCap,
    req: LlmRequest,
    *,
    model: str,
) -> LlmResult | None:
    """The window cap's refusal, read from the profile's cap pools — an
    ``exhausted`` row refuses every call, an ``ahead`` row a background one
    (:func:`~precis.utils.llm.accounts.pacing`, judged against the cap's
    current limit so an operator's raised cap applies at once). Dark
    without a bound store; a store with no ledger admits quietly, and any
    other failed read warns and admits."""
    from precis.budget import meter as _meter

    store = _meter.active_store()
    if store is None:
        return None
    from precis.budget.work_class import WorkClass
    from precis.budget.work_class import resolve as _resolve_class
    from precis.utils.llm import accounts as _accounts

    limits = {
        f"{_accounts.POOL_PREFIX}{profile.name}:{axis}": limit
        for axis, limit in _cap_limits(cap).items()
    }
    if not limits:
        return None
    try:
        rows = [p for p in _accounts.list_pools(store) if p.provider in limits]
    except (AttributeError, TypeError) as exc:
        # A store with no ``.pool`` / ``fetchall`` (a test fake): quiet.
        log.debug(
            "llm-profile %r: store has no pool ledger (%s) — admitting",
            profile.name,
            exc,
        )
        return None
    except Exception:
        log.warning(
            "llm-profile %r: cap pool read failed — admitting",
            profile.name,
            exc_info=True,
        )
        return None
    now = datetime.now(UTC)
    background = _resolve_class(req.work_class) is WorkClass.BACKGROUND
    refusing: list[tuple[_accounts.Pool, _accounts.Pacing]] = []
    for found in rows:
        capped = _replace(found, limit_reported=float(limits[found.provider]))
        pace = _accounts.pacing(capped, now)
        if pace.state == "exhausted" or (pace.state == "ahead" and background):
            refusing.append((capped, pace))
    if not refusing:
        return None
    row, pace = max(refusing, key=lambda item: item[1].retry_at or now)
    verdict = "reached" if pace.state == "exhausted" else "ahead of pace"
    return LlmResult(
        text="",
        cost_usd=None,
        turns_used=None,
        model=model,
        tier=req.tier,
        error=(
            f"subscription profile {profile.name!r} window cap {verdict} "
            f"({row.provider} at {row.used_reported or 0:g}/"
            f"{limits[row.provider]} in {cap.window_s:.0f}s) — skipped"
        ),
        paused=True,
        reason_class="subscription_cap",
        retry_at=pace.retry_at,
    )


def _subscription_refusal(
    profile: ProviderProfile, req: LlmRequest, *, model: str
) -> LlmResult | None:
    """Why a profile's rung must skip THIS call, as a result — ``None``
    when the rung may run. ``kind='subscription'`` profiles carry the
    ops/bulk/cap lane guards (a metered profile buys per token and needs
    none).

    * **Worker guard** — retired 2026-11-07: the account owner sanctioned
      autonomous use of the Kimi Code subscription (me573727, td573681
      comment 4), superseding the 2026-11-01 interactive-only ruling
      (gr543829). A kimi profile now gates like any other subscription
      profile — the bulk guard and window cap below still protect the
      plan.
    * **Ops allowlist** — a subscription profile carrying ``ops`` serves
      only those ``req.source`` ops (exact or ``:``-prefixed base) or
      ``req.work_class`` labels; an explicitly empty list serves none:
      ``subscription_op_refused``.
    * **Bulk guard** — the ``SMALL`` tier and the bulk purposes in
      :data:`_SUBSCRIPTION_BULK_WORK` (matched on ``req.source``, exact or
      ``:``-prefixed, and on an explicit ``req.work_class``) refuse
      outright: ``subscription_bulk_refused``, a permanent shape
      mismatch, so not ``paused``.
    * **Window cap** — the profile's cap pools
      (:func:`_subscription_cap_refusal`): a row at its limit refuses for
      the window, a row ahead of pace refuses background work:
      ``subscription_cap``, ``paused`` with ``retry_at`` when the row opens
      again.

    Every refusal is rung-scoped: :class:`FailoverProvider` treats the
    result like any other failed rung — it logs the ``reason_class`` and
    walks on, so the refusal never pauses the rest of the chain.
    """
    if profile.kind != "subscription":
        return None
    source = req.source or ""
    if (
        profile.ops is not None
        and source not in profile.ops
        and source.partition(":")[0] not in profile.ops
        and (req.work_class or "") not in profile.ops
    ):
        return LlmResult(
            text="",
            cost_usd=None,
            turns_used=None,
            model=model,
            tier=req.tier,
            error=(
                f"subscription profile {profile.name!r} refuses op "
                f"{source or 'unset'!r} — not in its ops allowlist "
                f"({sorted(profile.ops)})"
            ),
            reason_class="subscription_op_refused",
        )
    if (
        req.tier is Tier.SMALL
        or source in _SUBSCRIPTION_BULK_WORK
        or source.partition(":")[0] in _SUBSCRIPTION_BULK_WORK
        or (req.work_class or "") in _SUBSCRIPTION_BULK_WORK
    ):
        return LlmResult(
            text="",
            cost_usd=None,
            turns_used=None,
            model=model,
            tier=req.tier,
            error=(
                f"subscription profile {profile.name!r} refuses bulk work "
                f"(tier={req.tier.value}, source={source or 'unset'}) — "
                "subscription plans are not sized for the bulk lanes"
            ),
            reason_class="subscription_bulk_refused",
        )
    cap = profile.cap
    if cap is not None:
        return _subscription_cap_refusal(profile, cap, req, model=model)
    return None


# ── failover ladder (composes the port) ────────────────────────────────


@dataclass(frozen=True, slots=True)
class Rung:
    """One failover attempt: a :class:`Transport` + an optional model override.

    ``model=None`` uses the ``model`` :meth:`FailoverProvider.run` was given
    (the primary, tier-resolved one); a fallback rung pins its own — e.g. the
    claude safety net pins the tier's compiled-in claude id so a
    ``PRECIS_MODEL_*`` override pointing at an OSS id doesn't leak onto
    ``claude -p``.

    ``bare`` opts this rung into **API-key** auth (``ANTHROPIC_API_KEY``,
    billed per token) instead of the Max subscription's OAuth token. Only
    the two claude transports honor it. Default ``False`` everywhere —
    moving spend onto the key is always an explicit per-rung decision.

    ``max_tokens`` overrides the request's completion cap for this rung only
    (a caller-pinned ``req.max_tokens`` still wins — the caller's cap is a
    correctness constraint the rung must not shrink). Why it exists: the
    ``local`` wire's default cap is the summarizer's 220
    (:class:`~precis.workers.llm_summarize.LlmConfig`), which a reasoning
    model like gpt-oss-120b spends entirely on its thinking channel — the
    measured result is ``finish_reason=length`` and empty content, every
    call (2026-10-14, chase:verify eval). A local rung for such a model
    carries ``"max_tokens"`` in its chain dict to give the answer room.

    ``timeout_s`` is this rung's wall-clock cap, with the same precedence as
    ``max_tokens`` (a caller-pinned ``req.timeout_s`` wins). ``None`` keeps
    today's behaviour — on the local wire the SMALL tier's
    ``_SMALL_LOCAL_TIMEOUT_S`` cap. It exists because a big local model (the
    local-serving node's gpt-oss-120b rung) legitimately needs ~60 s, which that 30 s cap
    cut off every time (gr489474).

    ``reasoning_effort`` (``"low"``/``"medium"``/``"high"``) is sent on the
    ``local`` wire only, as the OpenAI-compatible ``reasoning_effort`` body
    field, so a reasoning model (gpt-oss-120b) spends fewer tokens thinking.
    ``None`` sends the request exactly as before.

    ``profile`` names a ``llm.profiles`` entry — the rung then dispatches
    on that profile's ``base_url`` and key instead of the process-wide
    ``PRECIS_LLM_BASE_URL``/host-keyed default, so one chain can mix two
    hosted providers (gr543825). A ``kind='subscription'`` profile also
    gates the rung through :func:`_subscription_refusal` (ops allowlist,
    bulk guard, window cap) before it runs. ``None`` ⇒ unchanged
    behaviour.
    """

    transport: Transport
    model: str | None = None
    label: str = ""
    bare: bool = False
    max_tokens: int | None = None
    timeout_s: float | None = None
    reasoning_effort: str | None = None
    profile: str | None = None


#: A quality (hard) gate on an error-free result: return ``True`` to accept,
#: ``False`` — or the contract's own rejection-reason string — to fall through
#: to the next rung (the string is logged as the row's
#: ``features.gate_reason``). ``None`` (the default) accepts any error-free
#: result — i.e. failover is transport-error-only.
AcceptFn = Callable[[LlmResult], bool | str]


# ── attempts ledger (gr595543) ──────────────────────────────────────────
#
# One **run** is one ``route()``/``dispatch_async()`` invocation. Every
# ``llm_call_log`` row the run writes — each rung the ladder walks past, an
# in-process retry, a gate early-out, the final outcome — carries the run's
# ``run_id`` and its 1-based ``attempt`` ordinal, so "small failed, big
# succeeded on the same run" is countable and escalation reads as attempt
# N+1 on a bigger rung.


@dataclass(slots=True)
class _RunLedger:
    """One run's mutable ledger cursor: the id every row shares plus the
    count of rows written so far. Mutable on purpose — the attempt ordinal
    advances across ``_record_dispatch`` calls in the run's dynamic extent.

    ``joinable`` is set only by :func:`run_scope`: the next ``route()``/
    ``dispatch_async()`` boundary adopts the ledger (and flips the flag off
    for its extent) instead of minting."""

    run_id: str
    attempt: int = 0
    joinable: bool = False


#: The active run's cursor, bound by :func:`route`/:func:`dispatch_async` for
#: the call's dynamic extent. A ContextVar (not module state) keeps a nested
#: ``route()`` — the requirement judge firing inside ``_decision_probe`` —
#: on its own run instead of charging its rows to the caller's.
_RUN: ContextVar[_RunLedger | None] = ContextVar("precis_llm_run", default=None)


@contextlib.contextmanager
def _new_run_scope() -> Iterator[None]:
    """A fresh run — the ``route()``/``dispatch_async()`` entry boundary.
    Always mints, never joins: a nested ``route()`` is a separate logical
    call, not another attempt at the outer request."""
    token = _RUN.set(_RunLedger(run_id=uuid.uuid4().hex))
    try:
        yield
    finally:
        _RUN.reset(token)


@contextlib.contextmanager
def run_scope() -> Iterator[str]:
    """Bind one shared run for every ``route()``/``dispatch_async()`` call
    in this extent (gr595543); yields its ``run_id``.

    A caller's own attempt *sequence* — a hard-gate rejection's repair
    turns, an escalation re-dispatch on a bigger rung (llm_summarize's
    contract repair + escalate client) — logs under one ``run_id`` with
    ascending ``attempt`` ordinals instead of each ``route()`` minting an
    unrelated run. Mint-only: a nested ``run_scope()`` starts a NEW run,
    and a ``route()`` inside another ``route()``'s extent — the
    requirement judge inside the decision probe — still mints its own.
    """
    ledger = _RunLedger(run_id=uuid.uuid4().hex, joinable=True)
    token = _RUN.set(ledger)
    try:
        yield ledger.run_id
    finally:
        _RUN.reset(token)


@contextlib.contextmanager
def _route_run_scope() -> Iterator[None]:
    """The ``route()``/``dispatch_async()`` entry boundary: adopt a
    caller-bound :func:`run_scope` ledger when one is bound — flipping
    ``joinable`` off for the call's extent so a nested ``route()`` mints
    its own run — else mint a fresh run."""
    run = _RUN.get()
    if run is not None and run.joinable:
        run.joinable = False
        try:
            yield
        finally:
            run.joinable = True
        return
    with _new_run_scope():
        yield


@contextlib.contextmanager
def _join_run_scope() -> Iterator[None]:
    """Join the active run; mint one when a ledger writer runs detached —
    a :class:`FailoverProvider` used outside ``route()`` (tests, the eval
    harness) still groups its rung walk under one id."""
    if _RUN.get() is not None:
        yield
        return
    with _new_run_scope():
        yield


def _run_attempt() -> tuple[str, int]:
    """The ``(run_id, attempt)`` for the row being written — joins the
    active run (bumping its ordinal) or mints a singleton run for a
    detached writer (``record_dispatch`` outside any scope)."""
    run = _RUN.get()
    if run is None:
        return uuid.uuid4().hex, 1
    run.attempt += 1
    return run.run_id, run.attempt


def _empty_length_is_failure(res: LlmResult) -> LlmResult:
    """An empty completion that stopped on the length cap is a failed call: a
    reasoning model spent its whole ``max_tokens`` thinking and left no answer
    (glm at 220 tokens, gr489474). Mark it an error so the ladder falls through
    instead of returning ``""`` as if it were an answer."""
    if (
        res.error is None
        and not (res.text or "").strip()
        and res.data is None
        and res.stop_reason in {"length", "max_tokens"}
    ):
        return _replace(
            res, error=f"empty completion (finish_reason={res.stop_reason})"
        )
    return res


class FailoverProvider:
    """Compose the port over an ordered ladder — the LLM-independence safety net.

    Walk the rungs; return the first result with no :attr:`LlmResult.error`
    that the ``accept`` gate approves, else the last attempt (carrying its
    error). Because it *is* a provider, a caller can't tell a ladder from a
    single model. Failure triggers:

    * **transport down / hard error** — a rung sets ``res.error`` → fall through.
    * **quality / verdict** — ``accept(res)`` returns ``False`` → fall through
      (a seam for a judge-gated escalate; unused by the default ladder).

    A ``content``-class error (:attr:`LlmResult.reason_class` — the model
    refused or was filtered) never falls through: the next rung gets the
    same prompt and gives the same answer, so walking on would only spend.
    Every other class, and an unclassified error, does.

    Cost/turn ceilings (``max_usd``/``max_turns``) live inside each provider,
    bounding a rung rather than the ladder.
    """

    def __init__(self, rungs: list[Rung], *, accept: AcceptFn | None = None) -> None:
        if not rungs:
            raise ValueError("FailoverProvider needs at least one rung")
        self._rungs = tuple(rungs)
        self._accept = accept

    def run(self, req: LlmRequest, *, model: str) -> LlmResult:
        # One ladder walk is a single run's rung sequence: join the caller's
        # run (route()'s scope) or mint one when detached, so the
        # intermediate-failure rows below share one run_id with the final
        # row the caller writes.
        with _join_run_scope():
            return self._walk(req, model=model)

    def _walk(self, req: LlmRequest, *, model: str) -> LlmResult:
        last: LlmResult | None = None
        for i, rung in enumerate(self._rungs):
            # A rung's `max_tokens` applies only when the caller left the cap
            # unset — a pinned request cap is a correctness constraint.
            call_req = req
            if rung.max_tokens is not None and req.max_tokens is None:
                call_req = _replace(call_req, max_tokens=rung.max_tokens)
            if rung.timeout_s is not None and req.timeout_s is None:
                call_req = _replace(call_req, timeout_s=rung.timeout_s)
            if rung.reasoning_effort is not None and rung.transport is Transport.LOCAL:
                call_req = _replace(
                    call_req, local_reasoning_effort=rung.reasoning_effort
                )
            if rung.profile is not None:
                call_req = _replace(call_req, profile=rung.profile)
            started = time.monotonic()
            # Apply the hosted-small remap at each hop, including fallback
            # from a local rung. Configured hosted pins are validated by
            # parse_chain_rungs.
            rung_model = _hosted_small_remap(
                rung.model or model,
                rung.transport,
                has_local_slot=call_req.local_url is not None,
                profile=rung.profile,
            )
            rung_profile = resolve_profile(rung.profile) if rung.profile else None
            # A subscription-profile rung gates per call here (ops
            # allowlist, bulk guard, window cap). The refusal is
            # an ordinary failed-rung result —
            # the ladder logs it with its reason_class and walks on.
            refusal = (
                _subscription_refusal(rung_profile, call_req, model=rung_model)
                if rung_profile is not None
                else None
            )
            if refusal is not None:
                last = refusal
            else:
                if req.admit_attempt is not None and not req.admit_attempt():
                    return LlmResult(
                        text="",
                        cost_usd=None,
                        turns_used=None,
                        model=rung_model,
                        tier=req.tier,
                        error="provider attempt budget exhausted",
                        reason_class="budget",
                    )
                last = _classified(
                    _empty_length_is_failure(
                        provider_for(rung.transport, bare=rung.bare).run(
                            call_req, model=rung_model
                        )
                    )
                )
                _harvest_pool_signals(last, transport=rung.transport, bare=rung.bare)
                if rung_profile is not None and rung_profile.kind == "subscription":
                    _subscription_tally(rung_profile, last)
            # Stamp the rung that actually ran. Done per-iteration (not once at
            # the end) so a fall-through to a cloud rung is recorded as cloud —
            # the accounting must follow the money, not the operator's intent.
            # ``rung_label`` rides along so the row names the provider entry
            # (the offering) that produced it; `account` names the rung's
            # provider entry beside it, so the attempts ledger and the health
            # demotion attribute the attempt to the login route that ran, not
            # the provider (gr595548); ``rung_transport`` keeps the row's
            # transport column on the wire that ran, not rung 0's.
            last = _replace(
                last,
                placement=_placement_of(rung),
                rung_label=rung.label or rung.transport.value,
                account=request_account(req, rung),
                rung_transport=rung.transport,
            )
            accepted = last.error is None
            if accepted and self._accept is not None:
                verdict = self._accept(last)
                # The caller's hard gate judges an error-free reply: True
                # passes; False — or the contract's own reason string — is
                # a rejection, stamped so the attempt's route-log row records
                # the gate outcome (features.gate_verdict/gate_reason). A
                # rejected rung walks past like an errored one: escalation
                # is attempt N+1 on a bigger rung, not an invisible
                # same-model retry (gr595543).
                if verdict is True:
                    last = _replace(last, gate_verdict="pass")
                else:
                    last = _replace(
                        last,
                        gate_verdict="rejected",
                        gate_reason=verdict if isinstance(verdict, str) else None,
                    )
                    accepted = False
            if accepted:
                if i > 0:
                    # A fallback rung ran — warn: the primary failed and this
                    # rung costs (e.g. the claude safety net). Visible in
                    # worker_logs / the /status panel so a failover storm during
                    # an OSS eval is noticed rather than silently billed.
                    log.warning(
                        "llm-failover: fell back to rung %d (%s, model=%s) after "
                        "%d failed rung(s) — the fallback runs and costs; check "
                        "the primary backend.",
                        i,
                        rung.label or rung.transport.value,
                        rung.model or model,
                        i,
                    )
                # The winning attempt's own wall clock — the caller's
                # outcome row charges THIS, not the walk's whole span
                # (earlier rungs' tries carry their own superseded rows).
                return _replace(
                    last, attempt_ms=int((time.monotonic() - started) * 1000)
                )
            if last.local_endpoint_skipped:
                continue
            if last.error is not None:
                log.warning(
                    "llm-failover: rung %d (%s, model=%s) failed: %s (class=%s)",
                    i,
                    rung.label or rung.transport.value,
                    rung.model or model,
                    last.error,
                    last.reason_class or "unclassified",
                )
                if last.reason_class == "content":
                    return last
                if i < len(self._rungs) - 1:
                    # A rung we are walking past would otherwise leave no
                    # trace beyond the warning above. The final rung's result
                    # is logged by the caller (`route`), so only intermediate
                    # failures are written here (gr489474). `superseded`
                    # because the next attempt's row is this run's outcome.
                    _record_dispatch(
                        call_req,
                        last,
                        transport=rung.transport,
                        duration_ms=int((time.monotonic() - started) * 1000),
                        superseded=True,
                    )
            elif last.gate_verdict == "rejected" and i < len(self._rungs) - 1:
                # A callback-rejected attempt ran clean but lost the gate —
                # log it like an errored walk-past (same superseded shape),
                # else the ledger shows a silent jump to the next rung.
                log.warning(
                    "llm-failover: rung %d (%s, model=%s) rejected by the "
                    "caller gate%s",
                    i,
                    rung.label or rung.transport.value,
                    rung.model or model,
                    f": {last.gate_reason}" if last.gate_reason else "",
                )
                _record_dispatch(
                    call_req,
                    last,
                    transport=rung.transport,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    superseded=True,
                )
        assert last is not None  # rungs is non-empty
        # The terminal attempt's own wall clock — same contract as the
        # accepted-rung return above.
        return _replace(last, attempt_ms=int((time.monotonic() - started) * 1000))


def _claude_default(tier: Tier) -> str:
    """The tier's compiled-in claude model id, ignoring any PRECIS_MODEL_*
    override — so a claude fallback rung stays on claude even when the override
    points the primary at an OSS id. ``BIG``/``MEDIUM``/``FRONTIER`` each have
    their own claude default; ``SMALL`` never reaches this (its ladder skips
    the claude fallback entirely — see :func:`_failover_ladder`)."""
    return _TIER_MODEL[tier][1]


def _failover_enabled() -> bool:
    return os.environ.get("PRECIS_LLM_FAILOVER", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _failover_ladder(
    tier: Tier, *, tools_needed: bool, model: str | None = None
) -> list[Rung]:
    """The default OSS→claude ladder: the model's primary transport, then
    the claude equivalent as a safety net (only when the primary is OSS — a
    claude/local primary has nothing to fall back to).

    ``SMALL`` never falls back to claude (low-stakes/high-volume dispatch
    traffic stays on the OSS rung regardless of this call's resolution).
    """
    primary = select_transport(tier, tools_needed=tools_needed, model=model)
    if primary in (Transport.OPENAI_TOOLS, Transport.OPENAI_COMPAT):
        if tier is Tier.SMALL:
            return [Rung(primary, label="oss")]
        claude = Transport.CLAUDE_AGENT if tools_needed else Transport.CLAUDE_P
        return [
            Rung(primary, label="oss"),
            Rung(claude, model=_claude_default(tier), label="claude-fallback"),
        ]
    return [Rung(primary, label="primary")]


def _default_chain(
    tier: Tier, *, tools_needed: bool, model: str | None = None
) -> list[Rung]:
    """The rung list for a tier with **no operator chain override**.

    ``PRECIS_LLM_FAILOVER`` is the dark switch for the built-in OSS→claude
    safety-net ladder (:func:`_failover_ladder`). Off (default): a tier
    resolves to a single rung, its primary transport
    (``select_transport`` → one provider). On: the full auto-failover ladder.
    """
    if _failover_enabled():
        return _failover_ladder(tier, tools_needed=tools_needed, model=model)
    primary = select_transport(tier, tools_needed=tools_needed, model=model)
    return [Rung(primary, label="primary")]


def resolve_chain(
    tier: Tier, *, tools_needed: bool, model: str | None = None
) -> list[Rung]:
    """The rung list :func:`route` / :func:`dispatch_async` actually walk:
    an operator-owned ``app_settings`` chain override layered in front of the
    compiled default (:func:`_default_chain`).

    An ``llm.chain.<tier>`` override is honoured regardless of
    ``PRECIS_LLM_FAILOVER``. No override ⇒ :func:`_default_chain`. A
    ``PRECIS_LLM_CHAIN_<TIER>`` env var (same value format) beats the DB row
    for this process; a malformed env chain (or rung) raises ``BadInput``
    instead of falling back.

    A configured override
    (:func:`~precis.utils.llm.live_config.chain_override`) is a list of rung
    dicts (``{"placement": "cloud"|"local", "model": <str>, "transport":
    <str>, "bare": <bool>, "max_tokens": <int>, "profile": <str>}``,
    ``bare`` optional default ``False``, ``max_tokens``
    and ``timeout_s`` optional positive numbers, ``profile`` an optional
    ``llm.profiles`` entry name — see :class:`Rung`)
    mapped onto :class:`Rung` in order, ``placement`` carried
    through as the label. Any malformed rung degrades the *whole* chain back
    to :func:`_default_chain` — never partial — logged once.

    **A tool-using call skips rungs whose transport can't carry tools**
    (:attr:`Transport.carries_tools`). A chain is written per *tier*, but a
    tier serves both agentic and completion traffic, so a completion rung is
    legitimate in the chain and wrong only for *this* call — a per-call
    filter. Unfiltered, an agentic call on a completion wire gets no verbs,
    answers from the prompt alone, and bills in full while changing nothing.
    An emptied filter falls back to :func:`_default_chain`; an operator who
    wants OSS on agentic work says so with an explicit ``openai_tools`` rung.
    """
    from precis.utils.llm import live_config

    override = live_config.chain_override(tier)
    if not override:
        return _default_chain(tier, tools_needed=tools_needed, model=model)

    def _fallback(reason: str, i: int, detail: object) -> list[Rung]:
        if live_config.chain_env_active(tier):
            # A per-process env chain is a deliberate one-off: a bad rung
            # fails loudly rather than silently running the default chain.
            from precis.errors import BadInput

            var = live_config.chain_env_var(tier)
            raise BadInput(
                f"{var} rung {i} {reason} ({detail!r})",
                next=f"fix {var}: each rung needs a model and a known transport",
            )
        log.warning(
            "llm-chain: %s rung %d %s (%r) — falling back to the default chain",
            live_config.chain_key(tier),
            i,
            reason,
            detail,
        )
        return _default_chain(tier, tools_needed=tools_needed, model=model)

    rungs, bad = parse_chain_rungs(override)
    if bad is not None:
        return _fallback(*bad)

    if tools_needed:
        keep = filter_tool_rungs(rungs, live_config.chain_key(tier))
        return keep or _default_chain(tier, tools_needed=True, model=model)

    return rungs


_REASONING_EFFORTS = frozenset({"low", "medium", "high"})


def parse_chain_rungs(
    override: list,
) -> tuple[list[Rung], tuple[str, int, object] | None]:
    """Map a configured rung-dict list onto :class:`Rung` (the grammar shared by
    ``llm.chain.<tier>`` and an ``llm.op.<source>`` ``chain``). Returns
    ``(rungs, None)`` or, on the first malformed rung, ``([], (reason, index,
    detail))`` — the caller decides whether that raises or degrades."""
    rungs: list[Rung] = []
    for i, raw in enumerate(override):
        if not isinstance(raw, dict):
            return [], ("is not an object", i, raw)
        model = raw.get("model")
        if not model or not isinstance(model, str):
            return [], ("is missing a model", i, raw)
        transport_raw = raw.get("transport")
        if not isinstance(transport_raw, str):
            return [], ("has an unknown transport", i, transport_raw)
        try:
            transport = Transport(transport_raw)
        except ValueError:
            return [], ("has an unknown transport", i, transport_raw)
        if model in _LOCAL_ONLY_MODEL_ALIASES and transport in (
            Transport.OPENAI_COMPAT,
            Transport.OPENAI_TOOLS,
        ):
            return [], (f"pins a local-only model alias on {transport.value}", i, model)
        prof_raw = raw.get("profile")
        if prof_raw is not None and (
            not isinstance(prof_raw, str) or not prof_raw.strip()
        ):
            return [], ("has an invalid profile name", i, prof_raw)
        if (
            transport is Transport.OPENAI_COMPAT
            and prof_raw is None
            and not os.environ.get("PRECIS_LLM_BASE_URL")
        ):
            # An explicitly hosted completion rung needs an endpoint.
            return [], (
                "pins openai_compat with PRECIS_LLM_BASE_URL unset",
                i,
                transport_raw,
            )
        # A profiled rung carries its own endpoint, so the env-base-url
        # guard above does not apply to it; an unresolvable profile name is
        # caught later by the host-availability drop / the wire's own
        # config guard instead of failing the whole chain here.
        placement = raw.get("placement")
        bare_raw = raw.get("bare", False)
        if not isinstance(bare_raw, bool):
            return [], ("has a non-boolean bare", i, bare_raw)
        mt_raw = raw.get("max_tokens")
        if mt_raw is not None and (
            not isinstance(mt_raw, int) or isinstance(mt_raw, bool) or mt_raw <= 0
        ):
            return [], ("has a non-positive-integer max_tokens", i, mt_raw)
        to_raw = raw.get("timeout_s")
        if to_raw is not None and (
            not isinstance(to_raw, (int, float))
            or isinstance(to_raw, bool)
            or to_raw <= 0
        ):
            return [], ("has a non-positive-number timeout_s", i, to_raw)
        re_raw = raw.get("reasoning_effort")
        if re_raw is not None and re_raw not in _REASONING_EFFORTS:
            return [], ("has an unknown reasoning_effort (low|medium|high)", i, re_raw)
        rungs.append(
            Rung(
                transport,
                model=model,
                label=placement if placement else "chain",
                bare=bare_raw,
                max_tokens=mt_raw,
                timeout_s=float(to_raw) if to_raw is not None else None,
                reasoning_effort=re_raw,
                profile=prof_raw,
            )
        )
    return rungs, None


def filter_tool_rungs(rungs: list[Rung], key: str, *, warn: bool = True) -> list[Rung]:
    """Drop rungs whose transport can't carry tools (a tool-using call's
    per-call filter; ``key`` names the chain in the warning)."""
    keep = [r for r in rungs if r.transport.carries_tools]
    if warn and len(keep) != len(rungs):
        log.warning(
            "llm-chain: %s drops %d tool-less rung(s) (%s) for a tool-using "
            "call — a completion wire returns prose, not verb calls%s",
            key,
            len(rungs) - len(keep),
            ", ".join(
                r.transport.value for r in rungs if not r.transport.carries_tools
            ),
            "" if keep else "; falling back to the default chain",
        )
    return keep


def planner_rung0_model(model_alias: str, job_type: str | None = None) -> str | None:
    """The concrete model id a planner tick for ``model_alias`` will drive on
    rung 0, when that rung is an OSS model-carrying transport — else ``None``.

    Mirrors ``plan_tick._select_planner_transport``'s resolution (alias →
    operations override → chain → rung 0) so the affinity decision agrees
    with the harness the tick will actually run. Returns ``rung0.model`` only
    for a ``LOCAL``/``OPENAI_TOOLS`` rung pinning a concrete model (the
    served-OSS case); a claude cloud rung or a model-less rung yields
    ``None``. The caller still decides whether that model is actually
    *served* before gating a job on it.
    """
    from precis.utils.llm import operations

    tier = PLANNER_TIER_BY_ALIAS.get(model_alias, Tier.FRONTIER)
    op = operations.resolve_op(job_type) if job_type else None
    if op is not None:
        tier = op[0]
    ladder = resolve_chain(tier, tools_needed=True)
    if not ladder:
        return None
    rung0 = ladder[0]
    if rung0.model and rung0.transport in (Transport.LOCAL, Transport.OPENAI_TOOLS):
        return rung0.model
    return None


def _placement_of(rung: Rung) -> str:
    """``'cloud'``/``'local'`` for one rung — the string form of
    :func:`_rung_is_cloud`, recorded on :attr:`LlmResult.placement` and
    ``llm_call_log.placement`` so the cost caps can tell spend from
    utilisation. One classifier, two consumers: the cloud-throttle prunes on
    ``_rung_is_cloud`` and the dollar caps exclude on this string.
    """
    return "cloud" if _rung_is_cloud(rung) else "local"


def rung_account(rung: Rung) -> str:
    """The rung's provider *entry* — the ``<account>`` segment of its
    offering key and its pool/limiter rows.

    One entry per (provider, access method, account): the two claude
    transports split on ``bare`` (``--bare`` = the API-key login
    ``anthropic-api``, per-token billing; default = the Max-subscription
    login ``claude-sub``, OAuth quota), ``codex_exec`` is the OpenAI
    subscription CLI, ``local`` the free local pool, and a hosted rung's
    ``llm.profiles`` name is its (endpoint, credential) entry — the
    env-default hosted lane is ``metered``. Everything that learns or
    meters provider state — the ``llm_call_log`` attempts ledger, the
    rank's health demotion, ``external_rate_limits``/pool rows — keys on
    this name so limits learned on one login route are never applied to
    a sibling route on the same provider (gr595548).
    """
    if rung.transport in (Transport.CLAUDE_P, Transport.CLAUDE_AGENT):
        return "anthropic-api" if rung.bare else "claude-sub"
    if rung.transport is Transport.CODEX_EXEC:
        return "codex"
    if rung.transport is Transport.LOCAL:
        return "local"
    return rung.profile or "metered"


def request_account(req: LlmRequest, rung: Rung) -> str:
    """:func:`rung_account` for a rung dispatched under ``req`` — a hosted
    rung with no profile of its own runs under the request's pinned
    ``req.profile``, so that credential's entry is the one to stamp, not
    the env-default ``metered`` (gr595548)."""
    if (
        req.profile
        and not rung.profile
        and rung.transport
        not in (
            Transport.CLAUDE_P,
            Transport.CLAUDE_AGENT,
            Transport.CODEX_EXEC,
            Transport.LOCAL,
        )
    ):
        return req.profile
    return rung_account(rung)


def _limiter_row(profile: ProviderProfile | None) -> str | None:
    """The provider-entry ``external_rate_limits`` row a hosted dispatch
    parks and counts refusals on — ``llm:<profile>:rate`` for a named
    profile, ``None`` (the shared ``host:<netloc>`` row) for the
    env-default lane (gr595548). The name mirrors the subscription-cap
    pool keys (``llm:<profile>:calls``/``:tokens``) so the entry's state
    all lives under ``llm:<profile>:``."""
    return f"llm:{profile.name}:rate" if profile is not None else None


def _rung_is_cloud(rung: Rung) -> bool:
    """Classify a chain rung as cloud (hits a cloud API) vs local, for the
    cloud-throttle's rung pruning.

    An operator chain rung carries an explicit ``placement`` label
    (``"cloud"``/``"local"``, written by the chain editor) — authoritative
    when present. A default-chain rung (``_failover_ladder``/``_default_chain``
    labels: ``"primary"``/``"oss"``/``"claude-fallback"``, or an operator
    rung with no ``placement`` → ``"chain"``) is classified by transport:

    * ``CLAUDE_AGENT`` / ``CLAUDE_P`` → always Anthropic **cloud**.
    * ``LOCAL`` → the loopback local completion wire → **local**.
    * ``OPENAI_COMPAT`` / ``OPENAI_TOOLS`` → hosted-OSS **cloud** when a hosted
      endpoint is configured (``PRECIS_LLM_BASE_URL`` set, or a named
      :attr:`Rung.profile` — by definition a hosted endpoint), else
      **local** (a
      ``served_by`` llama-swap slot is the only way these run without a base
      url). Conservative for a throttle whose job is to keep work off cloud: a
      rung that *might* have gone to a local ``served_by`` slot but has a hosted
      base url set is treated as cloud and pruned — an operator that wants it
      kept labels it ``placement: "local"`` in the chain, which wins above.
    """
    if rung.label == "local":
        return False
    if rung.label == "cloud":
        return True
    if rung.transport in (
        Transport.CLAUDE_AGENT,
        Transport.CLAUDE_P,
        Transport.CODEX_EXEC,
    ):
        return True
    if rung.transport is Transport.LOCAL:
        return False
    if rung.profile:
        return True
    return bool(os.environ.get("PRECIS_LLM_BASE_URL"))


def _routed_placement(rung0: Rung, slot: LocalSlot | None) -> str:
    """``'local'``/``'cloud'`` for where the router *meant* a call to run —
    ``llm_call_log.placement_routed`` (migration 0179), the intent half of the
    routed-vs-landed split; :attr:`LlmResult.placement` is the landed half.

    ``rung0`` is rung 0 after the operator-intent filters (strict
    ``placement=`` pin, cloud throttle) and before any mechanical fallback
    (unserved-local skip, saturated-slot hosted retry, failover walk).
    ``slot`` is the slot acquired for the call, if any: a busy slot still
    means local capacity was the target (``served_by`` is declared, so this
    holds even on a cloud-labelled rung), and a reserved slot with an
    endpoint is local hardware whatever the rung's own label says (the same
    rule the landed stamp uses).
    """
    if slot is not None and (slot.paused or (slot.reserved and slot.endpoint)):
        return "local"
    return _placement_of(rung0)


def _fallback_placement(transport: Transport) -> str:
    """Transport-only local/cloud guess — :func:`_record_dispatch`'s
    belt-and-suspenders fallback for a call whose :attr:`LlmResult.placement`
    somehow arrived unset.

    Not consulted for ``gated`` rows (a call that never ran stores NULL
    placement, gr516941); every other call site stamps ``placement`` before
    reaching ``_record_dispatch``, so this branch is not known to fire
    today. Mirrors :func:`_rung_is_cloud`'s transport-only classification
    (no ``Rung`` — with its possible operator ``placement`` label — is
    available at the recording chokepoint) so a future call site that
    forgets to stamp placement still logs a best-effort value instead of a
    silent NULL.
    """
    if transport in (
        Transport.CLAUDE_AGENT,
        Transport.CLAUDE_P,
        Transport.CODEX_EXEC,
    ):
        return "cloud"
    if transport is Transport.LOCAL:
        return "local"
    return "cloud" if os.environ.get("PRECIS_LLM_BASE_URL") else "local"


def _apply_cloud_throttle(chain: list[Rung]) -> list[Rung]:
    """Prune cloud rungs from ``chain`` when the operator has disabled cloud
    (``llm.cloud_enabled = false``) — a no-op while cloud is on (the default).

    Off: only local rungs survive. A tier with a local rung keeps flowing on
    it; a tier left with **no** rung prunes to **empty**, which
    :func:`route` turns into a ``paused`` result — the call queues and
    resumes when cloud is re-enabled, never silently degraded to a weaker
    local model.

    Which tiers survive depends on their chain, not their name: ``FRONTIER``
    is cloud-only by construction, so it always pauses. Under the default
    models with no operator chain, only ``SMALL`` has a standing local rung
    (:func:`select_transport`) — ``BIG``/``MEDIUM`` also pause under throttle
    until an operator chain gives them a ``placement: "local"`` rung; this
    function doesn't manufacture one a chain doesn't have.
    """
    from precis.utils.llm import live_config

    if live_config.cloud_enabled():
        return chain
    return [rung for rung in chain if not _rung_is_cloud(rung)]


def _summarizer_llama_swap_url() -> str:
    """The built-in llama-swap loopback endpoint for the ``summarizer``
    alias — the listeners ``deploy/playbooks/04-llamacpp.yml`` opens — used
    when neither a ``served_by`` slot endpoint nor a
    ``PRECIS_SUMMARIZE_LLM_URL`` override pins one (:func:`_dispatch_local`).
    """
    port = 11445 if sys.platform == "darwin" else 11444
    return f"http://127.0.0.1:{port}/v1"


#: TTL for the :func:`_summarizer_endpoint_live` verdict cache — long enough
#: to keep the probe off the per-call hot path, short enough that a llama-swap
#: (re)start is noticed within one window. Matches the served-endpoint health
#: mark's cooldown (``local_serving._ENDPOINT_DOWN_TTL_S``).
_SUMMARIZER_PROBE_TTL_S = 30.0

#: Connect timeout for the probe. A loopback refusal answers immediately; the
#: cap only bounds a pathological listener (full backlog, packet filter).
_SUMMARIZER_PROBE_TIMEOUT_S = 0.5

#: {url: (monotonic expiry, live)} — the probe's verdict cache.
_summarizer_probe_cache: dict[str, tuple[float, bool]] = {}
_summarizer_probe_lock = threading.Lock()
#: URLs with a probe in flight, guarded by the same lock as the cache.
_summarizer_probe_inflight: set[str] = set()


def _summarizer_endpoint_live() -> bool:
    """Whether the built-in llama-swap loopback remains eligible for routing.

    The ``summarizer`` exemption in :func:`_skip_unserved_local_rung` gates on
    this (gr836962): the built-in route assumes the playbook's llama-swap
    listens on this host, and on a host without one the kept rung dialed a
    refused loopback on the first call and again after every endpoint-down
    cooldown instead of skipping straight to the fallback. A loopback refusal
    is instant; the verdict is cached for :data:`_SUMMARIZER_PROBE_TTL_S`.

    The connect runs outside :data:`_summarizer_probe_lock`. While it is
    pending, overlapping callers keep the local rung eligible immediately.
    Pruning requires a current negative verdict.
    """
    url = _summarizer_llama_swap_url()
    with _summarizer_probe_lock:
        cached = _summarizer_probe_cache.get(url)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]
        if url in _summarizer_probe_inflight:
            return True
        _summarizer_probe_inflight.add(url)
    live = None
    try:
        parsed = urlparse(url)
        try:
            with socket.create_connection(
                (parsed.hostname or "127.0.0.1", parsed.port or 0),
                timeout=_SUMMARIZER_PROBE_TIMEOUT_S,
            ):
                live = True
        except OSError:
            live = False
        return live
    finally:
        with _summarizer_probe_lock:
            _summarizer_probe_inflight.remove(url)
            if live is not None:
                _summarizer_probe_cache[url] = (
                    time.monotonic() + _SUMMARIZER_PROBE_TTL_S,
                    live,
                )


def _skip_unserved_local_rung(
    chain: list[Rung], model: str, *, local_url: str | None = None
) -> list[Rung]:
    """Drop a leading loopback ``LOCAL`` rung with no live endpoint on this
    host, returning the tail so :func:`route` advances straight to the
    fallback instead of dispatching a guaranteed ``ECONNREFUSED``.

    An ordinary ``Transport.LOCAL`` rung 0 routes through ``_dispatch_local`` → the
    legacy default loopback URL *unless* a reserved
    ``served_by`` slot pins a real llama-swap endpoint. On a host that
    doesn't serve the model, no slot is reserved, so the call hits the dead
    default and fails over on every call. Detect that up front and prune.

    Left **unchanged** when any guard fails, so pruning only ever skips a
    rung certain to fail:
      * fewer than 2 rungs — a rung-0-only chain must surface its own error
        (a strict ``placement='local'`` pin down to one local rung must not
        silently escape to cloud);
      * rung 0 isn't ``Transport.LOCAL``;
      * the request pins a ``local_url`` endpoint;
      * ``PRECIS_SUMMARIZE_LLM_URL`` is set (points the loopback at a real
        endpoint);
      * the model *is* served on this host (its reserved slot pins a live
        endpoint, so the rung works);
      * the ``summarizer`` alias's built-in llama-swap loopback answers a
        connect probe or has one pending (:func:`_summarizer_endpoint_live`) —
        the route
        td834797 built for the playbook hosts. An unprobed exemption kept
        the rung on llama-swap-less hosts, which then dialed a refused
        loopback on the first call and after every cooldown (gr836962).
    """
    if len(chain) < 2:
        return chain
    rung0 = chain[0]
    if rung0.transport is not Transport.LOCAL:
        return chain
    if local_url is not None or os.environ.get("PRECIS_SUMMARIZE_LLM_URL"):
        return chain
    from precis.utils.llm import local_serving as _local

    served_model = rung0.model or model
    if _local.served_locally(served_model):
        return chain
    if served_model == "summarizer" and _summarizer_endpoint_live():
        return chain
    log.debug(
        "llm-failover: skipping unserved local rung 0 (model=%s) — not served on "
        "this host, no PRECIS_SUMMARIZE_LLM_URL override and no live built-in "
        "llama-swap endpoint, advancing to the fallback rung instead of "
        "dispatching into the dead loopback wire",
        served_model,
    )
    return chain[1:]


def _apply_placement(chain: list[Rung], placement: str | None) -> list[Rung]:
    """Strict local/cloud rung filter for :attr:`LlmRequest.placement` (the
    structured-selection UI's "run this here" pin) — classified by
    :func:`_rung_is_cloud`, same as the cloud throttle.

    ``None`` or any value other than ``"local"``/``"cloud"`` is a no-op.
    Unlike :func:`_apply_cloud_throttle`, an emptied chain is **not** handled
    here — it's the caller's job (:func:`route`/:func:`dispatch_async`) to
    turn that into an explicit error, since the caller asked for a rung the
    chain doesn't have.
    """
    if placement == "local":
        return [rung for rung in chain if not _rung_is_cloud(rung)]
    if placement == "cloud":
        return [rung for rung in chain if _rung_is_cloud(rung)]
    return chain


def _served_local_rung(req: LlmRequest) -> list[Rung]:
    """A one-rung local chain for a ``placement='local'`` request whose tier
    chain has no local rung, when ``req.model`` pins a model served on (or
    reachable from) this host — else ``[]`` (the strict placement error stands).

    This is how a caller reaches a ``served_by`` model without an operator
    chain rung for it (the budget ladder's local step,
    :mod:`precis.utils.llm.degrade`, gr479851). The rung pins no
    model, so the dispatch runs under the slot's server-side name once
    :func:`~precis.utils.llm.local_serving.acquire` reserves the endpoint.
    """
    if req.placement != "local" or not req.model:
        return []
    from precis.utils.llm import local_serving as _local

    if not _local.served_locally(req.model):
        return []
    transport = Transport.OPENAI_TOOLS if req.tools_needed else Transport.LOCAL
    return [Rung(transport, label="local")]


_LOCAL_FIRST_REFUSAL = (
    "placement_refusal: local-first requires a local transport op chain"
)


def _local_first_chain(req: LlmRequest) -> list[Rung] | None:
    """Dedicated local arm: ``None`` for other sources, empty on refusal.

    Shared by preflight and dispatch so a missing row cannot pass preview by
    inheriting a tier chain. A placement label alone cannot authorize a hosted
    wire: these arms require the local completion transport.
    """
    from precis.utils.llm import operations

    if (
        not req.source.endswith(":local")
        or req.source.removesuffix(":local") not in operations.LOCAL_FIRST_OPS
    ):
        return None
    chain = operations.resolve_op_chain(req.source, tools_needed=req.tools_needed)
    return [
        rung
        for rung in _apply_placement(chain or [], "local")
        if rung.transport is Transport.LOCAL
    ]


def placement_refusal(req: LlmRequest) -> str | None:
    """The error :func:`route` would return at ``req``'s placement gate,
    without dispatching — a caller's up-front fail-closed check
    (``survey_extract`` refuses the whole paper here rather than logging
    the same "no local rung" error once per chunk, gr502793).

    Dedicated local-first sources share :func:`_local_first_chain` with
    dispatch and never fall back to a tier chain. Other sources mirror the
    resolution prefix of :func:`route`: the op's
    tier remap and ``chain`` override for a registered ``req.source`` →
    the tier chain → :func:`_apply_placement` with the
    :func:`_served_local_rung` escape — so the reason it returns is the
    same sentence the per-call error result would carry. ``None`` when a
    rung survives (or ``req.placement`` is unset/unrecognised). A
    chain-resolution raise (a malformed ``PRECIS_LLM_CHAIN_*`` env var)
    returns its message — also a refusal reason.
    """
    from precis.utils.llm import operations as _operations

    op = _operations.resolve_op(req.source) if req.source else None
    local_chain = _local_first_chain(req)
    if local_chain is not None:
        return None if local_chain else _LOCAL_FIRST_REFUSAL
    if op is not None:
        req = _replace(req, tier=op[0])
    op_chain = (
        _operations.resolve_op_chain(req.source, tools_needed=req.tools_needed)
        if req.source
        else None
    )
    try:
        model = (op[1] if op is not None else req.model) or resolve_model(req.tier)
        ladder = op_chain or resolve_chain(
            req.tier, tools_needed=req.tools_needed, model=model
        )
    except Exception as exc:
        return str(exc)
    chain_name = f"llm.op.{req.source} chain" if op_chain else f"{req.tier.value} chain"
    placed = _apply_placement(ladder, req.placement) or (
        _served_local_rung(req) if ladder else []
    )
    if ladder and not placed:
        return (
            f"placement={req.placement!r} requested but the {chain_name} "
            f"has no {req.placement} rung"
        )
    return None


#: Transports that exec a local ``claude`` — the host needs the binary and a
#: resolvable credential, or the rung can never succeed here (gr500371).
_CLAUDE_TRANSPORTS: frozenset[Transport] = frozenset(
    {Transport.CLAUDE_P, Transport.CLAUDE_AGENT}
)

#: Transports that exec a first-party subscription CLI on this host —
#: ``claude -p``'s pair plus ``codex exec``. A rung dropped for a missing
#: binary/login on one of these is flagged ``cli_unavailable`` on the
#: emptied-chain degrade (the host can never run it), unlike an OSS wire
#: whose absence is endpoint config, not a host defect.
_CLI_TRANSPORTS: frozenset[Transport] = frozenset(
    {Transport.CLAUDE_P, Transport.CLAUDE_AGENT, Transport.CODEX_EXEC}
)


def _codex_rung_unavailable(rung: Rung) -> str | None:
    """Why a ``codex_exec`` rung can't run on THIS host, or ``None``.

    Two gates: the lane flag (ships dark —
    :func:`precis.utils.llm.live_config.codex_exec_enabled`; a dark rung is
    skipped like any other unusable rung, so config may carry it before the
    ruling lands), then the host probes the heartbeat's capability surface
    shares — the ``codex`` binary and a ChatGPT login
    (:func:`~precis.workers.capability_probe.codex_bin_present` /
    ``codex_login_present`)."""
    del rung
    from precis.utils.codex_exec import resolve_codex_binary
    from precis.utils.llm import live_config
    from precis.workers import capability_probe as _cap

    if not live_config.codex_exec_enabled():
        return (
            "codex_exec lane is dark — set llm.codex_exec in app_settings "
            "(or PRECIS_CODEX_EXEC per process) to light it"
        )
    if not _cap.codex_bin_present():
        return (
            f"codex binary {resolve_codex_binary()!r} not found on this host "
            "(PATH / PRECIS_CODEX_BIN)"
        )
    if not _cap.codex_login_present():
        return (
            "codex is not logged in on this host (`codex login status` — "
            "the lane needs a ChatGPT subscription login; run `codex login`)"
        )
    return None


def _claude_credential_absent(rung: Rung) -> str | None:
    """The credential half of a claude rung's host check — a reason string,
    or ``None`` when one resolves.

    ``bare`` opts the rung into ``--bare`` auth, which skips keychain AND
    the OAuth token, so ``ANTHROPIC_API_KEY`` is the only credential left —
    the same resolution ``claude_p._bare_auth_env`` (env → vault) performs
    before it raises. Non-bare reuses the heartbeat's ``claude_config_mount``
    probe (env token → vault → ``~/.claude`` login) plus the API key, which
    ``prefer_oauth_over_api_key`` falls back to when no token resolves.
    """
    from precis import secrets as _secrets
    from precis.utils.claude_oauth import API_KEY_VAR, ENV_VAR

    if rung.bare:
        if not _secrets.get_secret(API_KEY_VAR):
            return f"bare rung needs {API_KEY_VAR} (env or vault); none resolves"
        return None
    from precis.workers import capability_probe as _cap

    if _cap.claude_auth_present() or _secrets.get_secret(API_KEY_VAR):
        return None
    return (
        "no claude credential resolves on this host "
        f"({ENV_VAR} env/vault, {API_KEY_VAR}, or a ~/.claude login)"
    )


def _claude_rung_unavailable(rung: Rung) -> str | None:
    """Why a claude rung can't run on THIS host, or ``None`` when it can —
    the same probes the heartbeat's capability advertisement runs
    (:func:`~precis.workers.capability_probe.claude_bin_present` /
    ``claude_auth_present``), so a host that doesn't advertise ``claude_bin``
    skips the same transports at dispatch."""
    from precis.workers import capability_probe as _cap

    if not _cap.claude_bin_present():
        # claude_agent can still run inside the container executor — the
        # image carries its own claude and the capability probe verifies
        # runtime + image + auth for the resolved mode (dark unless the host
        # opted in via PRECIS_AGENT_CONTAINER).
        if rung.transport is Transport.CLAUDE_AGENT:
            from precis.workers.executors import agent_container as _cont

            if _cont.container_agent_enabled() and _cont.container_capability_ok():
                return _claude_credential_absent(rung)
        return (
            f"claude binary {resolve_binary()!r} not found on this host "
            "(PATH / PRECIS_CLAUDE_BIN)"
        )
    return _claude_credential_absent(rung)


def _hosted_oss_unavailable(rung: Rung, model: str) -> str | None:
    """Why an OpenAI-wire rung can't run on THIS host, or ``None``.

    Hosted mode needs ``PRECIS_LLM_BASE_URL`` — or a named rung profile,
    which carries its own ``base_url``; a listed provider host
    (:data:`_PROVIDER_KEY_BY_HOST`) additionally needs its vault key — an
    unlisted endpoint (self-hosted, possibly auth-less) can't be proven to
    need one, so only a listed host's missing key skips the rung. A
    profile's ``api_key_ref`` is checked the same way: set and unresolvable
    ⇒ skip. ``openai_tools`` can instead ride a local ``served_by`` slot
    (``local_url`` is stamped at slot-acquire), which needs no base url.
    """
    if rung.profile:
        profile = resolve_profile(rung.profile)
        if profile is None:
            return (
                f"llm profile {rung.profile!r} does not resolve "
                "(no llm.profiles entry, or malformed)"
            )
        if profile.gate and not _service_gate_lit(profile.gate):
            return (
                f"llm profile {profile.name!r} is dark — no live "
                f"service_config row lights {profile.gate!r} (prio > 0)"
            )
        refused = _profile_base_url_refusal(profile)
        if refused is not None:
            return refused
        if profile.api_key_ref:
            from precis.secrets import get_secret

            if not get_secret(profile.api_key_ref):
                return (
                    f"no API key resolves for llm profile {profile.name!r} "
                    f"({profile.api_key_ref} env or vault)"
                )
            return None
        host = urlparse(profile.base_url).hostname or ""
        if host in _PROVIDER_KEY_BY_HOST and not _provider_api_key(profile.base_url):
            return f"no API key resolves for {host} (env or vault)"
        return None
    base_url = os.environ.get("PRECIS_LLM_BASE_URL", "")
    if base_url:
        host = urlparse(base_url).hostname or ""
        if host in _PROVIDER_KEY_BY_HOST and not _provider_api_key(base_url):
            return f"no API key resolves for {host} (env or vault)"
        return None
    if rung.transport is Transport.OPENAI_TOOLS:
        from precis.utils.llm import local_serving as _local

        if _local.served_locally(rung.model or model):
            return None
    return f"{rung.transport.value} needs PRECIS_LLM_BASE_URL set on this host"


def _rung_unavailable(rung: Rung, model: str) -> str | None:
    """One-line reason ``rung`` can't run on THIS host, or ``None`` when it
    can — derived from the host (binary on PATH, resolvable credential,
    configured endpoint/serve), never from a hostname list.

    ``Transport.LOCAL`` is exempt by construction: its default loopback's
    liveness is only knowable by calling it (the failure already lands
    ``paused``), and ``_skip_unserved_local_rung`` prunes the rung-0
    dead-wire case.
    """
    if rung.transport in _CLAUDE_TRANSPORTS:
        return _claude_rung_unavailable(rung)
    if rung.transport is Transport.CODEX_EXEC:
        return _codex_rung_unavailable(rung)
    if rung.transport in (Transport.OPENAI_COMPAT, Transport.OPENAI_TOOLS):
        return _hosted_oss_unavailable(rung, model)
    return None


def _drop_unavailable_rungs(
    chain: list[Rung], model: str
) -> tuple[list[Rung], list[tuple[Rung, str]]]:
    """Split ``chain`` into ``(usable, dropped-with-reason)`` preserving order
    — see :func:`_rung_unavailable`. One warning per dropped rung so a chain
    pruned to empty still leaves each reason in the logs."""
    kept: list[Rung] = []
    dropped: list[tuple[Rung, str]] = []
    for rung in chain:
        reason = _rung_unavailable(rung, model)
        if reason is None:
            kept.append(rung)
        else:
            dropped.append((rung, reason))
            log.warning(
                "llm-router: %s rung (%s) unusable on this host — %s; "
                "advancing to the next rung",
                rung.transport.value,
                rung.label or "unlabeled",
                reason,
            )
    return kept, dropped


#: ``SMALL`` (categorizer) model ids that only mean something on the local
#: loopback (the ``summarizer`` alias and the ``rake-lemma`` name it resolves
#: to) — POSTing either to a hosted OSS backend 400s, since the hosted side
#: has never heard of them. See :func:`_hosted_small_remap`. Deliberately
#: scoped to ``SMALL``-only aliases: a served local model backing ``BIG`` is
#: NOT here — it always routes ``OPENAI_TOOLS`` on tool-using calls, so
#: remapping it would silently downgrade a big call to a small hosted model.
_LOCAL_ONLY_MODEL_ALIASES = frozenset({"summarizer", "rake-lemma"})


def _hosted_small_model() -> str:
    """The hosted small model a local-only alias remaps onto — resolved
    ``llm.model.small`` ``app_settings`` override →
    ``PRECIS_LOCAL_SMALL_HOSTED_MODEL`` → a compiled default. Mirrors
    :func:`resolve_model`'s override→env→default order but against a
    dedicated env var/default pair, since ``PRECIS_SUMMARIZE_MODEL``'s
    default (``"summarizer"``) is itself one of the aliases being remapped
    *away from*.
    """
    from precis.utils.llm import live_config

    override = live_config.model_override(Tier.SMALL)
    if override:
        return override
    return os.environ.get("PRECIS_LOCAL_SMALL_HOSTED_MODEL", "z-ai/glm-4.7-flash")


def _hosted_small_remap(
    model: str,
    transport: Transport,
    *,
    has_local_slot: bool,
    profile: str | None = None,
) -> str:
    """Transparently remap a local-only model alias onto a real hosted small
    model when the call is actually headed to a hosted OSS backend
    (``classify``/``summarize`` pin ``model="summarizer"``, which means
    nothing to OpenRouter).

    A no-op unless *all* of: the transport is hosted-OSS
    (:data:`Transport.OPENAI_COMPAT`/:data:`Transport.OPENAI_TOOLS`),
    a hosted endpoint is in play (``PRECIS_LLM_BASE_URL`` set or a
    resolvable rung ``profile``), the call isn't already pinned to a local
    ``served_by`` slot (``has_local_slot`` — that slot's own model name is
    already correct), and ``model`` is one of
    :data:`_LOCAL_ONLY_MODEL_ALIASES`.
    """
    if has_local_slot:
        return model
    if transport not in (Transport.OPENAI_COMPAT, Transport.OPENAI_TOOLS):
        return model
    if not os.environ.get("PRECIS_LLM_BASE_URL") and not (
        profile and resolve_profile(profile) is not None
    ):
        return model
    if model not in _LOCAL_ONLY_MODEL_ALIASES:
        return model
    return _hosted_small_model()


#: Transports the SMALL-lane in-process retry applies to: one-shot and
#: tool-less, so a repeat is cheap and idempotent. The agent transports
#: (``claude_agent`` / ``openai_tools``) run multi-turn tool loops that
#: cost real turns per attempt and have their own park-and-resume path.
_INPROCESS_RETRY_TRANSPORTS: frozenset[Transport] = frozenset(
    {
        Transport.LOCAL,
        Transport.OPENAI_COMPAT,
        Transport.CLAUDE_P,
        Transport.CODEX_EXEC,
    }
)

#: Base of the retry backoff (seconds): waits ``base·2ⁿ`` plus jitter.
_RETRY_BASE_S = 2.0
#: Cap on one wait and on the total wait across a call's retries.
_RETRY_MAX_WAIT_S = 30.0

# Seam for tests (and for a caller that must not block): the retry sleeps
# through this, never through ``time.sleep`` directly.
_retry_sleep: Callable[[float], None] = time.sleep


def _retry_attempts() -> int:
    """Attempts per SMALL-lane call, ``PRECIS_LLM_RETRY_ATTEMPTS`` (default 3;
    ``1`` turns the retry off)."""
    from precis.utils.env import env_int

    return env_int("PRECIS_LLM_RETRY_ATTEMPTS", 3, lo=1, hi=6)


def _server_retry_hint_s(result: LlmResult) -> float | None:
    """Seconds until ``result.retry_at`` when it is an upstream
    ``Retry-After`` (:func:`~precis.utils.llm.failure.classify` stamps one
    shorter than the class's fixed horizon), else ``None``."""
    if result.retry_at is None or result.reason_class is None:
        return None
    horizon = _failure.DEFAULT_HORIZON.get(result.reason_class)
    left = (result.retry_at - datetime.now(UTC)).total_seconds()
    if horizon is None or left >= horizon.total_seconds() - 5:
        return None
    return max(left, 0.0)


def _run_with_retry(
    provider: LlmProvider,
    req: LlmRequest,
    *,
    model: str,
    transport: Transport,
    rung_label: str | None = None,
) -> tuple[LlmResult, int]:
    """Run ``provider`` and, on the SMALL lane over a tool-less transport,
    retry a ``rate``/``transport``-class failure with bounded exponential
    backoff before surfacing it (item 3 of
    docs/backlog/llm-quota-failure-classification.md).

    The 2026-09-07 storm was 182 bare 429s on ``classify``/``llm_summarize``
    that nothing retried in-process — each became an errored row. A few
    seconds of backoff clears most of them. Bounds: :func:`_retry_attempts`
    tries, waits ``2s·2ⁿ`` with jitter, each capped and the total capped
    at :data:`_RETRY_MAX_WAIT_S`. A ``timed_out`` result is never retried
    (an identical prompt against the same stalled wire stalls again), nor
    is a ``quota``/``budget``/``content`` class (minutes-to-hours horizons
    or a verdict on the prompt itself). Other tiers and transports run once.

    Each superseded try writes its own ``llm_call_log`` row — same run,
    next attempt ordinal, same model — so "the pass retried the same local
    model instead of escalating" is finally countable (gr576133 was
    invisible precisely because only the last try left a row). A
    superseded row's duration is that try's own clock — a retried ladder
    walk's terminal rung charges its stamped ``attempt_ms``, never the
    walk's whole span, which its earlier rungs already logged.

    Returns ``(result, attempt_ms)``: the LAST attempt's own wall clock —
    the outcome row's duration is its attempt's, never the run's whole
    retry window.
    """
    attempts = (
        _retry_attempts()
        if req.tier is Tier.SMALL and transport in _INPROCESS_RETRY_TRANSPORTS
        else 1
    )
    with _join_run_scope():
        waited = 0.0
        started = time.monotonic()
        result = _classified(provider.run(req, model=model))
        if result.rung_label is None:
            result = _replace(result, rung_label=rung_label)
        for n in range(1, attempts):
            if (
                result.error is None
                or result.timed_out
                or result.local_endpoint_skipped
                or result.reason_class not in _failure.INPROCESS_RETRY_CLASSES
            ):
                break
            wait = min(_RETRY_BASE_S * (2 ** (n - 1)), _RETRY_MAX_WAIT_S)
            wait = min(
                wait * (0.75 + random.random() * 0.5), _RETRY_MAX_WAIT_S - waited
            )
            hint = _server_retry_hint_s(result)
            if hint is not None:
                # The upstream named its own Retry-After: never retry sooner,
                # and a wait beyond the in-process budget is left to
                # ``retry_at``.
                if hint > _RETRY_MAX_WAIT_S - waited:
                    break
                wait = max(wait, hint)
            if wait <= 0:
                break
            log.info(
                "route: %s failure on the SMALL lane (%s) — retry %d/%d in %.1fs: %s",
                result.reason_class,
                transport.value,
                n,
                attempts - 1,
                wait,
                result.error,
            )
            # The failed try about to be superseded — logged like a ladder
            # fall-through: the caller records only the returned (last) one.
            # A ladder's result already carries its terminal rung's own clock
            # (``attempt_ms``); the walked-past rungs wrote their own
            # superseded rows inside ``provider.run``, so charging this row
            # the whole ``started`` window would double-count them
            # (gr595543 review).
            _record_dispatch(
                req,
                result,
                transport=transport,
                duration_ms=_outcome_duration_ms(result, started),
                superseded=True,
            )
            _retry_sleep(wait)
            waited += wait
            started = time.monotonic()
            prev = result
            result = _classified(provider.run(req, model=model))
            if result.rung_label is None:
                result = _replace(result, rung_label=rung_label)
            if result.local_endpoint_skipped and not prev.local_endpoint_skipped:
                # The failed try just marked the endpoint down (gr622031);
                # the retried dial's generic skip adds only the mark's
                # retry horizon — surface the real wire failure, not
                # "endpoint is down" stamped over it.
                result = _replace(prev, retry_at=result.retry_at)
                break
        # The last attempt's own wall clock — ``started`` was reset ahead of
        # its run. The caller charges THIS, not the run's whole retry window
        # (tries + backoff sleeps), which would overstate the outcome row's
        # latency (gr595543 review): the superseded tries carry their own.
        # A ladder's result already carries its winning rung's clock
        # (``FailoverProvider`` stamps ``attempt_ms``) — that wins over this
        # window, which spans the whole failover walk.
        attempt_ms = (
            result.attempt_ms
            if result.attempt_ms is not None
            else int((time.monotonic() - started) * 1000)
        )
    return result, attempt_ms


def _subscription_quota_trusted() -> bool:
    """Whether a quota-worded claude refusal can be the subscription's own
    window: the OAuth token resolves on this host, so the run that produced
    it presented the subscription credential. ``False`` is the
    key-management failure shape (gr635459) — the spawn could not carry the
    token, so the CLI answered off fallback (keychain) credentials and any
    "quota" it reports belongs to another principal."""
    from precis.utils import claude_oauth as _oauth

    return _oauth.token_resolvable()


def _alert_auth_not_quota(store: Any, result: LlmResult) -> None:
    """Page the claude-auth condition for a quota-worded refusal that no
    OAuth token could have produced (gr635459): the page must name the
    key-management failure, never a phantom "[budget] … quota reached"
    window. Best-effort side channel — the refusal's own classification
    stands; never raises."""
    log.warning(
        "route: quota-worded refusal but no OAuth token resolves on this "
        "host — a key-management failure, not the subscription's window; "
        "alerting as auth (refusal=%s)",
        (result.error or "")[:200],
    )
    if store is None:
        return
    try:
        from precis.utils.claude_quota import raise_auth_alert
        from precis.utils.db_log_handler import _resolve_host_name

        raise_auth_alert(store, host=_resolve_host_name())
    except Exception:
        log.debug(
            "route: auth alert for a tokenless quota refusal failed", exc_info=True
        )


def _react_to_quota(result: LlmResult, *, transport: Transport, bare: bool) -> None:
    """Write a live ``quota``-class failure back to the claude quota
    snapshot (:func:`precis.budget.quota.stamp_exhausted`) so the gate
    pauses the next claude call on this store instead of every surface
    rediscovering exhaustion until the probe cadence catches up. Only the
    OAuth transports draw subscription quota (a ``bare`` rung spends
    dollars); dark when no store is bound. Never raises.

    gr635459: a quota-worded refusal from a run that could not present the
    OAuth token is NOT stamped — it is the key-management failure (the CLI
    answered off fallback credentials), and the stamp is what pages
    "[budget] claude subscription quota reached" on a phantom window. The
    auth alert fires instead.
    """
    if result.reason_class != "quota":
        return
    from precis.budget import meter as _meter
    from precis.budget import quota as _quota

    if transport.value not in _meter.OAUTH_TRANSPORTS or bare:
        return
    if not _subscription_quota_trusted():
        _alert_auth_not_quota(_meter.active_store(), result)
        return
    try:
        _quota.stamp_exhausted(
            _meter.active_store(), resets_at=result.retry_at, notice=result.error
        )
    except Exception:
        log.debug("route: reactive quota stamp failed", exc_info=True)


def _harvest_pool_signals(
    result: LlmResult, *, transport: Transport, bare: bool
) -> None:
    """Copy a claude OAuth rung's rate-limit evidence into the pool ledger:
    a utilisation report per window a ``claude_agent`` stream carries, and
    on a ``quota`` refusal a park of the window the refusal binds — the one
    the stream marks refused, or the one the notice wording names when
    there is no stream to read (:func:`_park_notice_pool`; ``claude_p``
    emits no ``rate_limit_event``, so its quota failures used to never
    reach the ledger, gr645188). Every write is gated on the OAuth token
    resolving on this host — tokenless, the run answered off fallback
    credentials, so both the stream's windows and a refusal's wording
    belong to another principal, not the subscription pool (gr635459).
    Writes the pool ledger only — never the
    claude quota snapshot, which :func:`_react_to_quota` alone stamps from
    the final result — so it runs per rung, each rung's evidence harvested
    once. Same OAuth / non-``bare`` guard as there (a ``bare`` rung spends
    dollars, not subscription quota); dark when no store is bound. Never
    raises."""
    from precis.budget import meter as _meter

    if transport.value not in _meter.OAUTH_TRANSPORTS or bare:
        return
    try:
        from precis.budget import quota as _quota
        from precis.utils.claude_quota import parse_rate_limits
        from precis.utils.llm.accounts import record_pool_failure, record_pool_report

        store = _meter.active_store()
        if store is None:
            return
        # gr635459: the ledger is the subscription pool's — guard before
        # either path writes. Tokenless, both a stream's reported windows
        # and a refusal's wording are a fallback credential's, so nothing
        # this run produced may update or park a claude-sub pool.
        if not _subscription_quota_trusted():
            return
        snapshot = (
            parse_rate_limits(result.raw_text)
            if transport is Transport.CLAUDE_AGENT and result.raw_text
            else None
        )
        if snapshot is None:
            # A stream-less quota refusal parks the pool its wording
            # names — the only window evidence a ``claude_p`` run emits.
            if result.reason_class == "quota":
                _park_notice_pool(store, result)
            return
        # Only a window the stream itself marks refused is parked: the parser
        # sets ``status`` solely on the window a ``rateLimitType`` names, and
        # the quota gate reads the same blocking set. A 5-hour refusal must
        # not park the 7-day pool (a park only ever extends, so it would hold
        # to the weekly reset). A refusal whose stream marks no window cannot
        # say which one is binding; park five_hour, the shorter, then.
        refused = {
            name
            for name, bucket in snapshot.windows.items()
            if str(bucket.get("status", "")).strip().lower()
            in _quota._BLOCKING_STATUSES
        }
        binding = refused or {"five_hour"}
        for window, key in (
            ("five_hour", "llm:claude-sub:5h"),
            ("seven_day", "llm:claude-sub:7d"),
        ):
            bucket = snapshot.windows.get(window, {})
            reset = bucket.get("resets_at")
            resets_at = datetime.fromisoformat(reset) if reset else None
            used = bucket.get("used_percentage")
            if used is not None:
                record_pool_report(
                    store,
                    key,
                    used=used,
                    remaining=100 - used,
                    limit=100,
                    source="provider",
                    reported_at=snapshot.ts,
                    resets_at=resets_at,
                )
            if (
                result.reason_class == "quota"
                and window in binding
                and resets_at is not None
            ):
                record_pool_failure(
                    store,
                    key,
                    reason_class="quota",
                    retry_at=resets_at,
                    notice="provider",
                )
    except Exception:
        log.debug("route: stream pool report failed", exc_info=True)


#: The claude-sub pool each quota-snapshot window maps to on a stream-less
#: refusal; an unnamed or unpoolable one (``overage`` — extra usage has no
#: pool row, and it only spends once the subscription windows are shut)
#: parks the shorter pool so the mark clears soonest.
_NOTICE_POOL = {
    "five_hour": "llm:claude-sub:5h",
    "seven_day": "llm:claude-sub:7d",
}


def _park_notice_pool(store: Any, result: LlmResult) -> None:
    """Park the claude-sub pool a stream-less ``quota`` refusal's wording
    names (:func:`~precis.budget.quota.window_for_notice`), so the pool
    reads exhausted until the reset instead of admissible on its last
    report (gr645188). The horizon is ``retry_at`` — the notice's parsed
    reset — else the quota class's two-hour fallback; a horizon already
    past also falls back, since a park to a past instant writes nothing
    (the ledger's ``GREATEST`` only ever extends) and would leave the pool
    admissible off a live refusal. ``notice='provider'`` only when the
    text carried a parseable reset instant. Never raises."""
    from precis.budget import quota as _quota
    from precis.utils.llm import accounts
    from precis.utils.llm.quota import (
        QUOTA_RESET_PATTERN,
        parse_api_usage_reset_at,
        parse_quota_reset_at,
    )

    text = result.error or ""
    now = datetime.now(UTC)
    match = QUOTA_RESET_PATTERN.search(text)
    parsed = (
        parse_quota_reset_at(match, now) if match is not None else None
    ) or parse_api_usage_reset_at(text)
    horizon = result.retry_at or parsed or now + _failure.DEFAULT_HORIZON["quota"]
    if horizon <= now:
        horizon = now + _failure.DEFAULT_HORIZON["quota"]
    key = _NOTICE_POOL.get(_quota.window_for_notice(text), "llm:claude-sub:5h")
    accounts.record_pool_failure(
        store,
        key,
        reason_class="quota",
        retry_at=horizon,
        notice="provider" if parsed is not None else None,
    )


def _trip_class(transport: Transport, *, bare: bool) -> _failure.FailureClass:
    """The class of a breaker trip for the rung that was gated: the
    claude-OAuth transports (not ``bare``) are gated on subscription quota,
    everything else on dollars — the same split :func:`~precis.budget.breaker.gate_tier`
    makes (:data:`~precis.budget.meter.OAUTH_TRANSPORTS`)."""
    from precis.budget import meter as _meter

    if transport.value in _meter.OAUTH_TRANSPORTS and not bare:
        return "quota"
    return "budget"


def _trip_retry_at(trip: str) -> datetime | None:
    """The ``retry_at`` a breaker trip carries — a pool-pacing refusal is a
    :class:`~precis.budget.breaker.GateRefusal` naming when its pool opens;
    a plain reason string carries none, and :func:`_classified` then falls
    back to the class's default horizon."""
    from precis.budget import breaker as _breaker

    return trip.retry_at if isinstance(trip, _breaker.GateRefusal) else None


def _rung_draws_quota(rung: Rung) -> bool:
    """True when a rung spends claude-subscription quota — an OAuth claude
    transport without ``bare`` (the same split :func:`_trip_class` and the
    breaker make). A quota-paused window cannot serve it; a ``bare`` rung
    bills dollars instead, so it survives the quota fallback's prune."""
    from precis.budget import meter as _meter

    return rung.transport.value in _meter.OAUTH_TRANSPORTS and not rung.bare


#: Fallback per-call estimate for a served-but-unpriced fallback row —
#: the compiled default ``llm.quota_fallback_unpriced_usd`` /
#: ``PRECIS_QUOTA_FALLBACK_UNPRICED_USD`` resolves against when unset.
_QUOTA_FALLBACK_UNPRICED_USD = 0.25


def _quota_fallback_spent_usd(source: str | None) -> float:
    """The op's recorded quota-fallback spend today (UTC), in dollars.

    Sums ``llm_call_log.cost_usd`` over this source's rows stamped
    ``features.quota_fallback`` — the calls the subscription-pause escape
    actually ran — excluding ``placement='local'`` (a local fallback's
    ``cost_usd`` is a *priced* figure, not money spent; the same exclusion
    the dollar caps apply) while a NULL placement still counts
    (fail-closed, like the caps). A served-but-unpriced row (``cost_usd``
    NULL, ``errored`` not true) counts a conservative per-call estimate —
    ``llm.quota_fallback_unpriced_usd`` ($0.25 default) — so an unmetered
    transport can't fly the fallback under the cap. Mirrors
    :func:`precis.utils.llm.local_first._spent_usd`: a UTC day, and missing
    accounting fails closed (``inf``) — an unmeasurable paid fallback is
    an uncapped one.
    """
    from precis import settings as _settings
    from precis.budget import meter as _meter

    store = _meter.active_store()
    if store is None:
        return math.inf
    unpriced = _settings.get_float("llm.quota_fallback_unpriced_usd")
    if unpriced is None or not math.isfinite(unpriced) or unpriced < 0:
        unpriced = _QUOTA_FALLBACK_UNPRICED_USD
    start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(sum("
                "CASE WHEN cost_usd IS NOT NULL THEN cost_usd "
                "WHEN errored IS NOT TRUE THEN %s "
                "ELSE 0 END), 0)::float FROM llm_call_log "
                "WHERE source = %s AND ts >= %s AND ts < %s "
                "AND features ? 'quota_fallback' "
                "AND placement IS DISTINCT FROM 'local'",
                (unpriced, source, start, start + timedelta(days=1)),
            ).fetchone()
        return float(row[0]) if row else 0.0
    except Exception:
        log.warning(
            "llm-router: quota-fallback accounting unavailable for %s",
            source,
            exc_info=True,
        )
        return math.inf


def _quota_fallback_capped(source: str | None) -> bool:
    """True once ``source``'s fallback lane has spent its UTC-day USD cap —
    the op stays quota-paused instead of running up unbounded paid
    fallback spend (the 2026-11-01 ruling's per-op daily cap, resolved
    through ``llm.quota_fallback_daily_usd`` →
    ``PRECIS_LLM_QUOTA_FALLBACK_DAILY_USD`` → $2). An unreadable cap fails
    closed like an unreadable spend: the paid fallback doesn't run on a
    knob the operator may have meant as ``0``."""
    from precis import settings as _settings

    cap = _settings.get_float("llm.quota_fallback_daily_usd")
    if cap is None or not math.isfinite(cap):
        return True
    return _quota_fallback_spent_usd(source) >= cap


def _quota_fallback_ladder(ladder: list[Rung], source: str | None) -> list[Rung] | None:
    """The ladder the subscription-quota fallback would dispatch — ``ladder``
    minus every rung that draws claude-subscription quota — when the escape
    is *armed* for ``source``: rung 0's gate is the quota gate, the op opted
    in (:func:`~precis.utils.llm.operations.wants_quota_fallback`), at least
    one non-subscription rung survives the prune, and the op's UTC-day
    fallback spend is still under its cap (:func:`_quota_fallback_capped`).
    ``None`` when the fallback cannot fire (today's paused behaviour — a
    capped op stays quota-paused). Everything but the trip itself is
    decidable before the gate runs, which is what lets the callers suppress
    the first gate's tally.
    """
    if _trip_class(ladder[0].transport, bare=ladder[0].bare) != "quota":
        return None
    from precis.utils.llm import operations as _operations

    if not _operations.wants_quota_fallback(source):
        return None
    kept = [rung for rung in ladder if not _rung_draws_quota(rung)]
    if not (0 < len(kept) < len(ladder)):
        return None
    if _quota_fallback_capped(source):
        return None
    return kept


def _tally_gate(req: LlmRequest, outcome: str) -> None:
    """The outcome row a ``tally=False`` :func:`gate_tier` skipped. The quota
    fallback must decide the first gate's tally before it knows whether the
    gate trips, so the omitted ``served``/``degraded`` row is written here
    once the outcome is known — same store and class resolution the gate
    applies."""
    from precis.budget import meter as _meter
    from precis.budget import outcomes as _outcomes
    from precis.budget.work_class import resolve as _resolve_class

    _outcomes.record(_meter.active_store(), _resolve_class(req.work_class), outcome)


def _provider_for_ladder(ladder: list[Rung]) -> LlmProvider:
    """The provider a resolved ladder dispatches through.

    :class:`FailoverProvider` only when there's genuinely a ladder to walk:
    the failover flag is on, the chain has >1 rung, or a single rung pins
    its own model (an operator override — ``resolve_chain`` always pins a
    rung model) or a named provider profile. A bare single primary rung
    routes straight to its provider, carrying the rung's auth opt-in — a
    path that silently drops ``bare`` would decide a billing question by
    omission.
    """
    if (
        _failover_enabled()
        or len(ladder) > 1
        or ladder[0].model is not None
        or ladder[0].profile is not None
    ):
        return FailoverProvider(ladder)
    return provider_for(ladder[0].transport, bare=ladder[0].bare)


def _dispatch_provider(ladder: list[Rung], req: LlmRequest) -> LlmProvider:
    """The provider a resolved ladder dispatches through, with the
    caller's hard gate threaded in when it has one: a gated call always
    walks a :class:`FailoverProvider` — even a single rung — so every
    attempt's verdict is evaluated, stamped, and on a rejection walked
    past to the next rung (gr595543)."""
    if req.accept is not None or req.admit_attempt is not None:
        return FailoverProvider(ladder, accept=req.accept)
    return _provider_for_ladder(ladder)


def _keyword_plan(
    rule: _keyword_route.KeywordRule, req: LlmRequest
) -> tuple[list[Rung], str, Tier] | str:
    """Resolve a matched keyword ``rule`` to its ``(ladder, model, tier)``
    plan, or a one-line reason it can't run — the caller falls back to the
    normal resolution on a reason string.

    The target reuses the ``llm.op.*`` override grammar:
    ``{"tier"}`` remaps onto that tier's chain, ``{"chain"}`` carries the
    full rung grammar, and ``{"model"}`` alone synthesizes a single rung
    (:func:`select_transport`). The candidate ladder runs the **same**
    filters the normal ladder faces — the placement pin, the cloud
    throttle, the host-availability drop, a non-tallying limiter probe and
    window admission — so a rule never bypasses a gate, and a target that
    can't take the call is a logged miss, not a dispatch.
    """
    target = rule.target
    tier = req.tier
    raw_tier = target.get("tier")
    if raw_tier:
        try:
            tier = Tier(str(raw_tier))
        except ValueError:
            return f"target tier {raw_tier!r} is not a capability tier"
    model = str(target["model"]) if target.get("model") else None
    default_model = None
    raw_chain = target.get("chain")
    if raw_chain is not None:
        rungs, bad = parse_chain_rungs(raw_chain)
        if bad is not None:
            reason, i, detail = bad
            return f"chain rung {i} {reason} ({detail!r})"
        if req.tools_needed:
            rungs = filter_tool_rungs(rungs, f"keyword rule {rule.rule_id}", warn=False)
            if not rungs:
                return "its chain has no tool-carrying rung for a tools-needed call"
        ladder = rungs
    elif model:
        ladder = [
            Rung(
                select_transport(tier, tools_needed=req.tools_needed, model=model),
                model=model,
                label="keyword",
            )
        ]
    else:
        default_model = resolve_model(tier)
        ladder = resolve_chain(tier, tools_needed=req.tools_needed, model=default_model)
    ladder = _apply_placement(ladder, req.placement)
    if not ladder:
        return f"no {req.placement} rung under the call's placement pin"
    ladder = _apply_cloud_throttle(ladder)
    if not ladder:
        return "cloud is disabled and its chain has no local rung"
    kw_model = model or ladder[0].model or default_model or resolve_model(tier)
    ladder = _skip_unserved_local_rung(ladder, kw_model, local_url=req.local_url)
    ladder, dropped = _drop_unavailable_rungs(ladder, kw_model)
    if not ladder:
        return "no usable rung on this host: " + "; ".join(
            reason for _, reason in dropped
        )
    from precis.budget import breaker as _breaker

    trip = _breaker.gate_tier(
        tier,
        transport=ladder[0].transport.value,
        local=not _rung_is_cloud(ladder[0]),
        bare=ladder[0].bare,
        work_class=req.work_class,
        tally=False,
        degraded=bool(req.degraded_from),
    )
    if trip is not None:
        return f"over its limiter: {trip}"
    from precis.utils.llm import admit as _admit

    refusal = _admit.check_dispatch(
        req, model=ladder[0].model or kw_model, transport=ladder[0].transport
    )
    if refusal is not None:
        return f"window admission refused: {refusal}"
    return ladder, kw_model, tier


def _gate_result(
    req: LlmRequest,
    result: LlmResult,
    *,
    entered: float,
    transport: Transport | None,
    routed: str | None = None,
    decision: dict[str, Any] | None = None,
    account: str | None = None,
) -> LlmResult:
    """Log + return a gate early-out — a breaker trip, an admission refusal,
    a saturated-slot pause, an emptied chain — so a call refused *before* the
    provider ran still leaves an ``llm_call_log`` row carrying its
    ``reason_class``/``error`` (gr516941: a paused attempt was otherwise
    invisible — no row, only a ``log.debug``).

    Same ``_record_dispatch`` gates (``req.log_call`` + a bound store), so a
    ``log_call=False`` batch pass stays unlogged; ``duration_ms`` covers the
    router's own gate work only — no provider call ran. ``transport`` is the
    rung the call was gated on (``None`` when resolution produced no rung at
    all); ``account`` is that rung's provider entry (:func:`rung_account`)
    so the refusal lands on the right login route's ledger, not a
    sibling's (gr595548). The row is written ``gated`` — lite,
    ``placement`` NULL, ``features.gated = true`` — so health readers can
    tell it apart from a call that ran."""
    if account is not None and result.account is None:
        result = _replace(result, account=account)
    return _replace(
        result,
        request_hash=_record_dispatch(
            req,
            result,
            transport=transport,
            duration_ms=int((time.monotonic() - entered) * 1000),
            routed=routed,
            gated=True,
            decision=decision,
        ),
    )


def route(req: LlmRequest) -> LlmResult:
    """Route ``req`` to its provider and return a normalized
    :class:`LlmResult`.

    Resolve the model, pick its transport, look up the
    provider, and delegate. Each provider wraps its existing helper and
    folds a caught :class:`~precis.utils._claude_subprocess.ClaudeProcessError`
    (or a local-transport ``RuntimeError``) into :attr:`LlmResult.error`
    rather than raising, so every path returns one shape. A programming
    error (an unwired local-tools path) still raises.

    Routing walks a per-tier chain (:func:`resolve_chain`, always-on): an
    operator ``llm.chain.<tier>`` override, else the default (a single
    primary rung, or — with ``PRECIS_LLM_FAILOVER`` on — the built-in
    OSS→claude auto-failover ladder). A multi-rung chain is wrapped in
    :class:`FailoverProvider`, falling through on error. The ladder also
    covers a *saturated local slot*: a ``paused`` local-serving result
    retries rung 0 against the hosted OSS endpoint before falling to the
    next rung.

    Every error result carries a :attr:`LlmResult.reason_class` and
    :attr:`LlmResult.retry_at` (:mod:`precis.utils.llm.failure`). On the
    ``SMALL`` lane over a tool-less transport a ``rate``/``transport``
    failure is retried in-process with bounded backoff
    (:func:`_run_with_retry`, ``PRECIS_LLM_RETRY_ATTEMPTS``) before it
    surfaces; a ``quota`` failure on a claude-OAuth rung stamps the quota
    snapshot (:func:`_react_to_quota`) so the next call pauses at the gate.

    A gate early-out (a breaker trip, an admission refusal, a saturated
    slot, an emptied chain) is still logged to the route-log —
    :func:`_gate_result` — so a paused call is visible in
    ``llm_call_log`` with its ``reason_class`` (gr516941).

    A tool-using call (``tools_needed``) is first warm-started by
    :mod:`precis.utils.llm.autoskill` — skills/memories similar past sessions
    used are appended to the end of the user prompt, and the finished call is
    recorded so the history builds itself. Autoskill never fails a call: any
    fault routes the request unchanged; ``PRECIS_AUTOSKILL=off`` disables it.
    """
    with _route_run_scope():
        if req.tools_needed and _autoskill.enabled():
            started = datetime.now(UTC)
            plan = _autoskill.prepare(req)
            if plan is not None:
                req = _autoskill.apply(plan, req)
                result = _route_inner(req)
                _autoskill.record(plan, req, result, started)
                return result
        return _route_inner(req)


def _decision_probe(
    req: LlmRequest,
    ladder: Sequence[Rung],
    model: str,
    unavailable: Sequence[tuple[Rung, str]],
) -> tuple[dict[str, Any] | None, Any, Any]:
    """The decision stamp plus the objects the apply path needs — the
    shadow :class:`~precis.utils.llm.decide.Decision` (its chosen
    offering) and the :class:`~precis.utils.llm.decide.Ledger` (its
    accounts) — or ``(None, None, None)``. Telemetry only; a failed
    probe can never prevent dispatch."""
    try:
        from precis.budget import meter
        from precis.utils.llm import decide, recipes

        demand = recipes.resolve(
            req.source, req.task_kind, req.consequence, req.privacy_class
        )
        mode = decide.mode_for(demand.task_kind)
        if mode == "legacy" or (
            not ladder and unavailable and mode != decide.EMBEDDING_MODE
        ):
            return None, None, None
        store = meter.active_store()
        if store is None:
            return None, None, None
        ledger = decide.ledger_from_store(store, now=datetime.now(UTC))
        if ledger is None:
            return None, None, None
        if unavailable:
            # Host checks are per profile: a dropped legacy rung rules
            # out only the offerings whose own wire/account fails the
            # same check, never the whole adapter — a bare claude rung
            # dropped for a missing API key says nothing about the OAuth
            # lane's offering. A surviving rung vouches for its adapter's
            # offerings; the rest are checked on the rung their dispatch
            # would build (decide.rung_for).
            dead = frozenset(r.transport.value for r, _ in unavailable)
            ledger = _replace(
                ledger,
                offerings=tuple(
                    offering
                    for offering in ledger.offerings
                    if (ladder and offering.adapter not in dead)
                    or (
                        (rung := decide.rung_for(offering, ledger.accounts)) is not None
                        and _rung_unavailable(rung, offering.model) is None
                    )
                ),
            )
        rung0 = ladder[0] if ladder else None
        # Dispatch remaps a local-only alias (summarizer et al.) onto the
        # hosted small model at call time; the shadow must judge the model
        # the wire will actually run, so the resolved model and a caller's
        # pin get the same remap here.
        if rung0 is not None:
            model = _hosted_small_remap(
                model,
                rung0.transport,
                has_local_slot=False,
                profile=rung0.profile,
            )
        ledger = _replace(
            ledger,
            legacy_adapter=rung0.transport.value if rung0 is not None else None,
            legacy_model=(rung0.model or model) if rung0 is not None else None,
        )
        effective = _replace(
            req,
            task_kind=demand.task_kind,
            consequence=demand.consequence,
            privacy_class=demand.privacy_class,
            model=(
                _hosted_small_remap(
                    req.model,
                    rung0.transport,
                    has_local_slot=False,
                    profile=rung0.profile,
                )
                if req.model is not None and rung0 is not None
                else req.model
            ),
        )
        shadow = decide.decide(effective, decide.requirement_for(req), ledger, mode)
        legacy = decide.legacy_decision(ladder, model, ledger)
        stamp = {
            **shadow.explain(),
            "legacy": {
                "chosen": decide.compact_offering(legacy.chosen)
                if legacy.chosen is not None
                else None,
                "keys": [r.offering.key for r in legacy.ranked],
            },
            **decide.compare(shadow, legacy),
            "executed": "legacy",
        }
        return stamp, shadow, ledger
    except Exception:
        log.debug("llm-router: shadow decision failed", exc_info=True)
        return None, None, None


def shadow_decision(
    req: LlmRequest,
    ladder: Sequence[Rung],
    model: str,
    unavailable: Sequence[tuple[Rung, str]],
) -> dict[str, Any] | None:
    """Compute telemetry only; a failed shadow can never prevent dispatch."""
    stamp, _, _ = _decision_probe(req, ladder, model, unavailable)
    return stamp


_shadow_decision = shadow_decision


def _fallback_stamp(stamp: dict[str, Any], kind: str, detail: str) -> dict[str, Any]:
    """The decision stamp for a call whose chosen attempt lost to the
    ladder: ``executed: legacy-fallback`` + ``<kind>: <detail ≤120>``."""
    return {
        **stamp,
        "executed": "legacy-fallback",
        "fallback_reason": f"{kind}: {detail[:120]}",
    }


def _gated_attempt(
    req: LlmRequest,
    *,
    model: str,
    error: str,
    transport: Transport | None,
    entered: float,
    routed: str | None,
    stamp: dict[str, Any],
    paused: bool = False,
    reason_class: _failure.FailureClass | None = None,
    retry_at: datetime | None = None,
    account: str | None = None,
) -> None:
    """The lite route-log row for a chosen attempt refused before
    dispatch — a breaker trip, an admission refusal, a busy/draining
    slot, an unresolvable offering. ``gated`` like the legacy
    early-outs, stamped ``executed: decision`` so the health guard and
    the watch query see the failed pick (td568209)."""
    _record_dispatch(
        req,
        LlmResult(
            text="",
            cost_usd=None,
            turns_used=None,
            model=model,
            tier=req.tier,
            error=error,
            paused=paused,
            reason_class=reason_class,
            retry_at=retry_at,
            account=account,
        ),
        transport=transport,
        duration_ms=int((time.monotonic() - entered) * 1000),
        routed=routed,
        gated=True,
        decision={**stamp, "executed": "decision"},
    )


def _run_chosen(
    req: LlmRequest,
    *,
    model: str,
    entered: float,
    stamp: dict[str, Any],
    offering: Any,
    ledger: Any,
) -> tuple[LlmResult | None, dict[str, Any] | None]:
    """Dispatch the chooser's pick once — the mode-``on`` apply leg.

    Returns ``(result, stamp)``: a non-None result surfaces to the
    caller (the chosen call's success, or its ``content``-class
    refusal — walking on would only re-buy the same verdict). ``None``
    plus a stamp means run the legacy ladder with that stamp —
    ``executed: decision`` when the pick is the rung the ladder runs
    anyway (``agree``), ``legacy-fallback`` with a ``fallback_reason``
    after a failed attempt. Every failed attempt writes its own row
    (``gated`` for a refusal, errored for a run failure) stamped
    ``executed: decision``: an unlogged failure would keep the chosen
    offering chosen forever.
    """
    from precis.budget import breaker as _breaker
    from precis.utils.llm import admit as _admit
    from precis.utils.llm import decide as _decide
    from precis.utils.llm import local_serving as _local

    rung = _decide.rung_for(offering, ledger.accounts if ledger is not None else {})
    if rung is None:
        detail = f"adapter {offering.adapter!r} is not a transport"
        # No rung to name the entry from — mirror rung_account's rule: an
        # account offering's entry is its profile name.
        acct = ledger.accounts.get(offering.account or "") if ledger else None
        _gated_attempt(
            req,
            model=offering.model,
            error=detail,
            transport=None,
            entered=entered,
            routed=None,
            stamp=stamp,
            account=(acct.profile if acct and acct.profile else offering.account),
        )
        return None, _fallback_stamp(stamp, "unresolved", detail)
    if (
        req.require_transport is not None
        and rung.transport is not req.require_transport
    ):
        return None, stamp
    # The ladder built in _route_inner already lost its cloud rungs
    # (_apply_cloud_throttle) and any rung off the req.placement pin
    # (_apply_placement) before the chooser ever saw it — the chosen
    # offering carries no such guarantee, since the chooser ranks the
    # full catalog. Re-check both here so a cloud-disabled op can't
    # dispatch the chosen cloud pick, and a placement pin can't dispatch
    # the chosen rung on the wrong side of it.
    if req.placement in ("local", "cloud") and (
        req.placement == "cloud"
    ) != _rung_is_cloud(rung):
        return None, stamp
    if _rung_is_cloud(rung):
        from precis.utils.llm import live_config

        if not live_config.cloud_enabled():
            return None, stamp
    if stamp.get("agree"):
        # The pick IS the ladder's rung 0 — a second attempt on it
        # would be an added retry, so the legacy path runs it once.
        return None, {**stamp, "executed": "decision"}
    serve_model = rung.model or model
    host_reason = _rung_unavailable(rung, serve_model)
    if host_reason is not None:
        _gated_attempt(
            req,
            model=serve_model,
            error=host_reason,
            transport=rung.transport,
            entered=entered,
            routed=_routed_placement(rung, None),
            stamp=stamp,
            account=request_account(req, rung),
        )
        return None, _fallback_stamp(stamp, "unresolved", host_reason)
    # The same pre-flight the legacy path runs, on the chosen rung —
    # the breaker probes with tally=False so the logical call counts
    # one outcome row whoever serves it.
    trip = _breaker.gate_tier(
        req.tier,
        transport=rung.transport.value,
        local=not _rung_is_cloud(rung),
        bare=rung.bare,
        work_class=req.work_class,
        tally=False,
        degraded=bool(req.degraded_from),
    )
    if trip is not None:
        _gated_attempt(
            req,
            model=serve_model,
            error=str(trip),
            transport=rung.transport,
            entered=entered,
            routed=_routed_placement(rung, None),
            stamp=stamp,
            paused=True,
            reason_class=_trip_class(rung.transport, bare=rung.bare),
            retry_at=_trip_retry_at(trip),
            account=request_account(req, rung),
        )
        return None, _fallback_stamp(stamp, "gate", str(trip))
    refusal = _admit.check_dispatch(req, model=serve_model, transport=rung.transport)
    if refusal is not None:
        _gated_attempt(
            req,
            model=serve_model,
            error=refusal,
            transport=rung.transport,
            entered=entered,
            routed=_routed_placement(rung, None),
            stamp=stamp,
            account=request_account(req, rung),
        )
        return None, _fallback_stamp(stamp, "gate", refusal)
    slot = _local.acquire(serve_model)
    routed = _routed_placement(rung, slot)
    if slot is not None and slot.paused:
        detail = (
            f"worker draining — no local slot for {serve_model}"
            if slot.draining
            else f"local serving endpoint for {serve_model} is down"
            if slot.down
            else f"all local serving slots for {serve_model} are busy"
        )
        _gated_attempt(
            req,
            model=serve_model,
            error=f"{detail}; backing off",
            transport=rung.transport,
            entered=entered,
            routed=routed,
            stamp=stamp,
            paused=True,
            reason_class="transport" if slot.down else "rate",
            retry_at=datetime.now(UTC) + _slot_pause_horizon(slot),
            account=request_account(req, rung),
        )
        return None, _fallback_stamp(stamp, "down" if slot.down else "no-slot", detail)
    call_req = req
    call_model = serve_model
    if slot is not None and slot.reserved and slot.endpoint:
        call_req = _replace(req, local_url=slot.endpoint)
        call_model = slot.served_model or call_model
    call_model = _hosted_small_remap(
        call_model,
        rung.transport,
        has_local_slot=call_req.local_url is not None,
        profile=rung.profile,
    )
    started = time.monotonic()
    try:
        # rung.model still carries offering.model (rung_for always sets
        # it) — clear it so FailoverProvider.run's `rung.model or model`
        # precedence lands on call_model, which already folds in the
        # reserved slot's served_model and the hosted-small remap; left
        # alone, the rung's unremapped model would win.
        result = FailoverProvider([_replace(rung, model=None)], accept=req.accept).run(
            call_req, model=call_model
        )
    finally:
        _local.release(slot)
    _react_to_quota(result, transport=rung.transport, bare=rung.bare)
    if result.placement is None:
        result = _replace(
            result,
            placement=(
                "local"
                if (slot is not None and slot.reserved and slot.endpoint)
                else _placement_of(rung)
            ),
        )
    if result.rung_label is None:
        result = _replace(result, rung_label=rung.label or rung.transport.value)
    request_hash = _record_dispatch(
        req,
        result,
        transport=rung.transport,
        duration_ms=int((time.monotonic() - started) * 1000),
        routed=routed,
        decision={**stamp, "executed": "decision"},
    )
    if result.error is None:
        if result.gate_verdict == "rejected":
            # The chosen offering's reply ran clean but lost the caller's
            # hard gate — the row above records the verdict; the legacy
            # ladder serves the call (escalation is its next attempt on
            # this run, not a silent same-model retry).
            return None, _fallback_stamp(
                stamp, "gate", result.gate_reason or "caller gate rejected"
            )
        _tally_gate(req, "served")
        if req.degraded_from:
            _tally_gate(req, "degraded")
        return _replace(result, request_hash=request_hash), None
    if result.reason_class == "content":
        return _replace(result, request_hash=request_hash), None
    kind = (
        "timeout"
        if result.timed_out
        else "rate"
        if result.reason_class == "rate"
        else "error"
    )
    return None, _fallback_stamp(stamp, kind, result.error or "unknown failure")


def _apply_chosen(
    req: LlmRequest,
    *,
    model: str,
    entered: float,
    stamp: dict[str, Any] | None,
    dec: Any,
    ledger: Any,
    local_first: bool,
) -> tuple[LlmResult | None, dict[str, Any] | None]:
    """Modes ``on`` and ``embedding``: the chooser's pick runs once before the
    legacy ladder, which serves the call on ANY failure.

    Returns ``(result, stamp)`` — a result surfaces; otherwise the
    legacy path runs with the returned stamp. Ineligible calls (a
    caller model pin, a local-first source, a committed keyword rule)
    keep ``executed: legacy`` with no reason; the decision path never
    raises into a call — a resolution or dispatch fault is an
    ``unresolved`` fallback, not an exception."""
    if (
        stamp is None
        or dec is None
        or stamp.get("mode") not in {"on", "embedding"}
        or dec.pinned
        or local_first
        or req.keyword_rule
    ):
        return None, stamp
    offering = dec.chosen
    if offering is None:
        return None, _fallback_stamp(stamp, "no-offering", str(dec.reason))
    try:
        return _run_chosen(
            req,
            model=model,
            entered=entered,
            stamp=stamp,
            offering=offering,
            ledger=ledger,
        )
    except Exception as exc:
        log.debug("llm-router: chosen dispatch fault — legacy ladder", exc_info=True)
        return None, _fallback_stamp(stamp, "unresolved", str(exc))


def _outcome_duration_ms(result: LlmResult, started: float) -> int:
    """The outcome row's ``duration_ms``: the producing rung attempt's own
    wall clock when the ladder stamped it (:attr:`LlmResult.attempt_ms` —
    a failover walk's earlier tries already carry their own superseded
    rows), else the caller's own window (a gate's work, a single-rung
    dispatch that stamps nothing)."""
    return (
        result.attempt_ms
        if result.attempt_ms is not None
        else int((time.monotonic() - started) * 1000)
    )


def _route_inner(req: LlmRequest) -> LlmResult:
    """The routing body behind :func:`route` (autoskill wraps it there)."""

    entered = time.monotonic()
    # Per-operation routing (the operation rung, `utils/llm/operations.py`):
    # a *registered* (allow-listed) source has its effective tier + model owned
    # by the registry default + any live `llm.op.<source>` override — the
    # operation rung between the tier default and a call-site `req.model` pin.
    # A non-registered source (functional pins like classify→"summarizer",
    # router-bypassers) returns None → today's path, so this ships dark.
    from precis.utils.llm import operations as _operations

    _op = _operations.resolve_op(req.source) if req.source else None
    local_chain = _local_first_chain(req)
    _local_first = local_chain is not None
    if _local_first:
        # A local-first source must never inherit a tier/keyword chain or buy
        # a hosted retry. A missing/malformed op row is a visible refusal.
        req = _replace(req, placement="local")
        if not local_chain:
            return _gate_result(
                req,
                LlmResult(
                    text="",
                    cost_usd=None,
                    turns_used=None,
                    model="",
                    tier=req.tier,
                    placement="local",
                    error=_LOCAL_FIRST_REFUSAL,
                ),
                entered=entered,
                transport=None,
                routed="local",
            )
    if _op is not None:
        _op_tier, _op_model = _op
        if _op_tier != req.tier:
            req = _replace(req, tier=_op_tier)
        model = _op_model or resolve_model(req.tier)
    else:
        model = req.model or resolve_model(req.tier)
    # Keyword routing (:mod:`precis.utils.llm.keyword_route`): a matched rule
    # retargets the call to its own (tier, model, ladder), outranking the
    # op override — committed only when _keyword_plan's probe-gates pass,
    # so an unavailable/over-limiter target keeps the normal resolution.
    # A call-site `req.model` pin is never routed (functional pins).
    _kw_ladder: list[Rung] | None = None
    _kw_rule = (
        _keyword_route.match_request(req)
        if req.model is None
        and not _local_first
        and req.source != "llm:requirement-judge"
        else None
    )
    if _kw_rule is not None:
        try:
            _kw_plan = _keyword_plan(_kw_rule, req)
        except Exception as exc:
            _kw_plan = f"plan fault: {exc}"
        if isinstance(_kw_plan, str):
            log.warning(
                "llm-keyword: rule %s matched but is unusable (%s) — normal routing",
                _kw_rule.rule_id,
                _kw_plan,
            )
        else:
            _kw_ladder, model, _kw_tier = _kw_plan
            if _kw_tier is not req.tier:
                req = _replace(req, tier=_kw_tier)
            req = _replace(req, keyword_rule=_kw_rule.rule_id)
    # Gen-param passthrough: resolve the tier's (thinking, temperature)
    # default (_tier_gen_defaults) unless the caller already pinned one.
    # Reassigning `req` here (vs. threading two extra locals) means every
    # downstream copy already carries the resolved values.
    # `thinking_explicit` records, once, whether `thinking` was
    # caller-pinned — after the fill a `False` is indistinguishable from
    # SMALL's default, and ClaudePProvider gates the wire on the stamp
    # (thinking-off is a per-job opt-in, not a tier property).
    _default_thinking, _default_temperature = _tier_gen_defaults(req.tier)
    req = _replace(
        req,
        thinking=req.thinking if req.thinking is not None else _default_thinking,
        thinking_explicit=(
            req.thinking_explicit
            if req.thinking_explicit is not None
            else req.thinking is not None
        ),
        temperature=(
            req.temperature if req.temperature is not None else _default_temperature
        ),
    )
    # Resolve the transport *before* the breaker, so the gate can key on the
    # resource actually spent: the claude-OAuth transports draw subscription
    # quota (gated on the snapshot), everything else paid spends real dollars.
    # resolve_chain honours an operator override regardless of
    # PRECIS_LLM_FAILOVER; with no override see _default_chain.
    # An allow-listed source's `llm.op.<source>` `chain` replaces the tier chain
    # for that source only (operations.resolve_op_chain; None ⇒ tier chain).
    _op_chain = (
        local_chain
        if _local_first
        else (
            _operations.resolve_op_chain(req.source, tools_needed=req.tools_needed)
            if req.source and _kw_ladder is None
            else None
        )
    )
    ladder = (
        _kw_ladder
        or _op_chain
        or resolve_chain(req.tier, tools_needed=req.tools_needed, model=model)
    )
    _chain_name = (
        f"keyword rule {_kw_rule.rule_id}"
        if _kw_ladder is not None and _kw_rule is not None
        else (f"llm.op.{req.source} chain" if _op_chain else f"{req.tier.value} chain")
    )
    # The classifier must never spend subscription quota, including when its
    # operator row is missing and MEDIUM resolves to Claude. Refuse the whole
    # invalid configuration before any provider can run.
    if req.source == "llm:requirement-judge" and any(
        rung.transport in _CLI_TRANSPORTS
        or (
            rung.profile is not None
            and (profile := resolve_profile(rung.profile)) is not None
            and profile.kind == "subscription"
        )
        for rung in ladder
    ):
        return _gate_result(
            req,
            LlmResult(
                text="",
                cost_usd=None,
                turns_used=None,
                model=model,
                tier=req.tier,
                error="requirement judge refuses subscription rungs; configure "
                "llm.op.llm:requirement-judge with local and metered cloud rungs",
                reason_class="subscription_op_refused",
            ),
            entered=entered,
            transport=None,
            routed=None,
        )
    # Structured placement filter (strict — unlike the cloud throttle below,
    # an emptied nonempty chain here is an *error* result, not a silent
    # paused/degrade: the caller asked for a rung the chain doesn't have).
    # No-op when req.placement is None or not a recognized value.
    _placed_ladder = _apply_placement(ladder, req.placement) or (
        _served_local_rung(req) if ladder else []
    )
    if ladder and not _placed_ladder:
        return _gate_result(
            req,
            LlmResult(
                text="",
                cost_usd=None,
                turns_used=None,
                model=model,
                tier=req.tier,
                error=(
                    f"placement={req.placement!r} requested but the {_chain_name} "
                    f"has no {req.placement} rung"
                ),
                paused=False,
            ),
            entered=entered,
            transport=ladder[0].transport,
            routed=_placement_of(ladder[0]),
            account=request_account(req, ladder[0]),
        )
    ladder = _placed_ladder
    # Fenced transport pin (td573740): a params.envelope-declared tick
    # must run under claude_agent — the named envelope's facets exist only
    # on that wire, so failing over to another transport would run it
    # unboxed. Strict, same stance as placement above: an emptied nonempty
    # chain is an error, not a degrade. ``routed_rung`` doesn't exist yet,
    # so the gate args capture ladder[0] before filtering.
    if req.require_transport is not None:
        _fenced_rung = ladder[0] if ladder else None
        ladder = [r for r in ladder if r.transport is req.require_transport]
        if _fenced_rung is not None and not ladder:
            return _gate_result(
                req,
                LlmResult(
                    text="",
                    cost_usd=None,
                    turns_used=None,
                    model=model,
                    tier=req.tier,
                    error=(
                        f"require_transport={req.require_transport} requested "
                        f"but the {_chain_name} has no "
                        f"{req.require_transport} rung"
                    ),
                    paused=False,
                ),
                entered=entered,
                transport=_fenced_rung.transport,
                routed=_placement_of(_fenced_rung),
                account=request_account(req, _fenced_rung),
            )
    # Cloud-throttle: with cloud disabled, prune the chain's
    # cloud rungs → local. A cloud-only tier (FRONTIER) prunes to empty and
    # pauses (skip-not-fail), never silently degrading to a local model. No-op
    # while cloud is on (the default) — byte-identical to above.
    _gate_rung = ladder[0] if ladder else None
    ladder = _apply_cloud_throttle(ladder)
    if not ladder:
        return _gate_result(
            req,
            LlmResult(
                text="",
                cost_usd=None,
                turns_used=None,
                model=model,
                tier=req.tier,
                error=(
                    "cloud is disabled and this tier has no local rung — "
                    "waiting for cloud to be re-enabled"
                ),
                paused=True,
                # An operator cap on cloud spend: the budget class, no horizon
                # beyond its default — the throttle clears when the operator says.
                reason_class="budget",
            ),
            entered=entered,
            transport=_gate_rung.transport if _gate_rung is not None else None,
            routed=_placement_of(_gate_rung) if _gate_rung is not None else None,
            account=request_account(req, _gate_rung)
            if _gate_rung is not None
            else None,
        )
    # The rung the operator's intent picked, before the mechanical fallbacks
    # below can replace it — `placement_routed` is classified off this.
    routed_rung = ladder[0]
    # Serving-aware prune: a loopback LOCAL rung 0 on a host that doesn't
    # serve the model would ECONNREFUSE on every call, then fail over
    # anyway — drop it up front (before the breaker/transport gates below,
    # so they see the rung that will actually run) and advance to the
    # fallback. A served host keeps its rung 0 (`acquire` pins a live
    # endpoint later); a real URL override or a rung-0-only chain is left
    # alone.
    ladder = _skip_unserved_local_rung(ladder, model, local_url=req.local_url)
    # Host-availability prune (gr500371): a rung whose transport's binary,
    # credential or endpoint is absent on THIS host can never succeed — drop
    # it up front (before the breaker/transport gates, so they see the rung
    # that will actually run — same discipline as the unserved-local skip
    # above) and advance to the next rung instead of dispatching a
    # guaranteed-fail call per item (a claude-less host's BIG chain resolved
    # to claude_p and failed every card_describe row in ~50 ms). An emptied
    # chain degrades to a paused result: a pinned pass skips rather than
    # failing each row, and cli_unavailable keeps the fail-fast readers
    # (quest tick's loop rest) able to tell "this host can't run claude"
    # from a transient pause.
    ladder, _unavail = _drop_unavailable_rungs(ladder, model)
    if not ladder:
        # A durably oversized call is refused on size before the
        # availability verdict: "max input" names the real problem,
        # where "no usable rung" would send the caller debugging the
        # host (td771804 routes a pinned non-Claude model to
        # openai_compat, which a base-url-less host always drops).
        from precis.utils.llm import admit as _admit

        refusal = _admit.check_dispatch(
            req, model=model, transport=_unavail[0][0].transport
        )
        if refusal is not None:
            return _gate_result(
                req,
                LlmResult(
                    text="",
                    cost_usd=None,
                    turns_used=None,
                    model=model,
                    tier=req.tier,
                    error=refusal,
                ),
                entered=entered,
                transport=_unavail[0][0].transport,
                routed=_routed_placement(routed_rung, None),
                account=request_account(req, _unavail[0][0]),
            )
    decision, _dec_obj, _dec_ledger = _decision_probe(req, ladder, model, _unavail)
    # Active modes try the chooser before falling back to the legacy
    # ladder. Embedding mode can do so even when host pruning emptied it.
    _applied, decision = _apply_chosen(
        req,
        model=model,
        entered=entered,
        stamp=decision,
        dec=_dec_obj,
        ledger=_dec_ledger,
        local_first=_local_first,
    )
    if _applied is not None:
        return _applied
    if not ladder:
        return _gate_result(
            req,
            LlmResult(
                text="",
                cost_usd=None,
                turns_used=None,
                model=model,
                tier=req.tier,
                error=(
                    f"no usable rung on this host ({_chain_name}): "
                    + "; ".join(reason for _, reason in _unavail)
                ),
                paused=True,
                cli_unavailable=any(
                    r.transport in _CLI_TRANSPORTS for r, _ in _unavail
                ),
                # The wire this rung would have needed doesn't exist here.
                reason_class="transport",
                retry_at=datetime.now(UTC) + _failure.DEFAULT_HORIZON["transport"],
            ),
            entered=entered,
            transport=_unavail[0][0].transport,
            routed=_routed_placement(routed_rung, None),
            decision=decision,
            account=request_account(req, _unavail[0][0]),
        )
    transport = ladder[0].transport
    provider: LlmProvider = _dispatch_provider(ladder, req)
    # Global circuit breaker: refuse a *new paid* call once its resource is
    # exhausted (only free local tiers pass; dark when no store is bound).
    # Folds into the normalized error result so callers degrade gracefully.
    from precis.budget import breaker as _breaker

    # Gate on the *resolved* rung, not the tier band: a paid-band tier (BIG /
    # MEDIUM) that failed over to a free local rung (served_by slot / local /
    # a placement:"local" chain rung) spends nothing, so a tripped $ cap must
    # not starve it. ``_rung_is_cloud`` is the authoritative local/cloud
    # classifier (same one the cloud-throttle uses).
    # ``bare`` moves the resource from OAuth quota to dollars — see gate_tier.
    # The quota fallback's conditions but the trip itself are decidable
    # before the gate runs. When it is armed the first gate must NOT tally:
    # its "paused" row beside the re-gate's row would count one logical call
    # twice in /budget's per-class outcomes (the degraded re-ask it was
    # modelled on is two calls, this is one). The skipped tally is written
    # below once the outcome is known.
    fallback_ladder = _quota_fallback_ladder(ladder, req.source)
    trip = _breaker.gate_tier(
        req.tier,
        transport=transport.value,
        local=not _rung_is_cloud(ladder[0]),
        bare=ladder[0].bare,
        work_class=req.work_class,
        tally=fallback_ladder is None,
        degraded=bool(req.degraded_from),
    )
    if fallback_ladder is not None and trip is None:
        # Armed but rung 0 admitted anyway — the gate's suppressed tally.
        _tally_gate(req, "served")
        if req.degraded_from:
            _tally_gate(req, "degraded")
    if trip is not None and fallback_ladder is not None:
        # The quota fallback (OpDefault.quota_fallback — the scheduled casts):
        # a paused subscription rung yields the same ladder minus every rung
        # that draws subscription quota (a quota-paused rung can only pause
        # again, so keeping it in the tail buys nothing), then the new rung 0
        # is re-gated on the resource IT spends — a hosted rung can still
        # dollar-cap out. ``routed_rung`` keeps the operator intent so the
        # row's placement_routed/placement split shows the degrade. The
        # refused rung wrote no outcome row — the re-gate's is the call's.
        paused_rung = ladder[0]
        ladder = fallback_ladder
        transport = ladder[0].transport
        provider = _dispatch_provider(ladder, req)
        # Which rung ran, recorded on the route-log row's features — the
        # cast's traceable record of composing off the subscription lane
        # (and the row the op's UTC-day fallback spend cap sums).
        req = _replace(
            req,
            features={
                **(req.features or {}),
                "quota_fallback": {
                    "paused_rung": paused_rung.transport.value,
                    "rung": ladder[0].label or ladder[0].transport.value,
                    "transport": ladder[0].transport.value,
                    "model": ladder[0].model or model,
                },
            },
        )
        log.warning(
            "llm-router: %s quota-paused rung 0 (%s) — falling back to "
            "the next non-subscription rung (%s, model=%s)",
            req.source,
            paused_rung.transport.value,
            ladder[0].transport.value,
            ladder[0].model or model,
        )
        trip = _breaker.gate_tier(
            req.tier,
            transport=transport.value,
            local=not _rung_is_cloud(ladder[0]),
            bare=ladder[0].bare,
            work_class=req.work_class,
            tally=True,
            degraded=bool(req.degraded_from),
        )
    if trip is not None:
        # A breaker trip is a window-scoped *pause*, not a failure — flag it so a
        # pinned pass skips (and re-runs when the window clears) rather than
        # spinning: record-failed → re-claim → re-trip every worker cycle.
        return _gate_result(
            req,
            _classified(
                LlmResult(
                    text="",
                    cost_usd=None,
                    turns_used=None,
                    model=model,
                    tier=req.tier,
                    error=trip,
                    paused=True,
                    retry_at=_trip_retry_at(trip),
                ),
                reason_class=_trip_class(transport, bare=ladder[0].bare),
            ),
            entered=entered,
            transport=transport,
            routed=_routed_placement(routed_rung, None),
            decision=decision,
            account=request_account(req, ladder[0]),
        )
    # Window admission (llm-catalog slice 2): refuse a doomed (context, model)
    # pairing loudly — with the numbers — after the budget gate, before spending
    # the call, folded into the same normalized-error shape (never raised, so a
    # pinned-model pass backs off instead of spinning). Ships dark: no store /
    # no card / no known window ⇒ None, i.e. byte-identical to today.
    from precis.utils.llm import admit as _admit

    refusal = _admit.check_dispatch(req, model=model, transport=transport)
    if refusal is not None:
        return _gate_result(
            req,
            LlmResult(
                text="",
                cost_usd=None,
                turns_used=None,
                model=model,
                tier=req.tier,
                error=refusal,
            ),
            entered=entered,
            transport=transport,
            routed=_routed_placement(routed_rung, None),
            decision=decision,
            account=request_account(req, ladder[0]),
        )
    # Local serving slot: if this host declares `served_by` for the model,
    # hold one of its local slots for the call's duration so concurrent local
    # calls can't exceed `max_parallel`. Dark: a model with no `served_by`
    # returns None and route is unaffected. A `paused` outcome (all slots
    # busy) folds into the same paused shape as the breaker.
    from precis.utils.llm import local_serving as _local

    # Acquire the slot under the model rung 0 will *actually* dispatch — the
    # chain rung's pinned served id, NOT the pre-chain tier/source model
    # (`summarizer`). `FailoverProvider` runs rung 0 as `rung.model or
    # model`, and `resource_slots`/`served_by` are keyed on the served id, so
    # acquiring under the tier alias always misses the slot. `ladder[0]` is
    # the effective rung 0 after the placement/throttle filters above; falls
    # back to `model` when the rung pins nothing.
    serve_model = ladder[0].model or model
    slot = _local.acquire(serve_model)
    routed = _routed_placement(routed_rung, slot)
    if slot is not None and slot.paused:
        # A drain refusal is not saturation: the worker is exiting and takes
        # no slot anywhere, so neither escape below applies (advancing the
        # ladder would bill a cloud rung the drain is trying to avoid; the
        # hosted re-point would rerun a call the caller should retry after
        # the new generation is up). Defer on the busy-gate shape instead.
        if slot.draining:
            return _gate_result(
                req,
                LlmResult(
                    text="",
                    cost_usd=None,
                    turns_used=None,
                    model=serve_model,
                    tier=req.tier,
                    error=f"worker draining — no local slot for {serve_model}; backing off",
                    paused=True,
                    reason_class="rate",
                    retry_at=datetime.now(UTC) + _failure.DEFAULT_HORIZON["rate"],
                ),
                entered=entered,
                transport=transport,
                routed=routed,
                decision=decision,
                account=request_account(req, ladder[0]),
            )
        # Local capacity is saturated, not down. Retrying `req` unmodified
        # (no `local_url` override) sends rung 0 to the *hosted* OSS endpoint
        # instead of the busy local slot, falling through to claude only if
        # that also fails too — but only when rung 0's transport is one of
        # the two that read `PRECIS_LLM_BASE_URL` when `local_url` is unset
        # (OPENAI_TOOLS/OPENAI_COMPAT); `Transport.LOCAL` has no hosted mode
        # and would just re-hit the same saturated wire, so that case returns
        # the paused result immediately. A strict `placement='local'` pin
        # forbids this escape entirely (the hosted retry IS a cloud endpoint).
        if (
            req.placement != "local"
            and isinstance(provider, FailoverProvider)
            and len(ladder) > 1
            and ladder[0].model is not None
        ):
            # A rung 0 that pins its own model names the *served* model: a
            # hosted re-point would send that bare id to the hosted endpoint
            # (FailoverProvider runs `rung.model or model`, so the hosted-small
            # remap can't apply). Walk the remaining rungs, each with its own
            # pinned model, instead. Stamping follows the rung that ran
            # (FailoverProvider stamps `_placement_of(rung)` per attempt), so a
            # cloud rung 1 lands as cloud while `routed` keeps the local intent.
            # Intended capacity overflow: a saturated LOCAL rung 0 with a next
            # rung spends on that rung instead of pausing (a LOCAL-first chain
            # author should expect rung 1 to bill). Rung 0 was gated as free
            # above, so gate the rung that will actually run — the breaker and
            # window admission. (The hosted re-point below has this same
            # pre-existing gap: it is gated as rung 0, not as the hosted wire.)
            log.debug(
                "llm-failover: local slot for %s is %s — advancing to the "
                "next chain rung (capacity backoff, not a transport error)",
                ladder[0].model,
                "down" if slot.down else "saturated",
            )
            nxt = ladder[1]
            esc_trip = _breaker.gate_tier(
                req.tier,
                transport=nxt.transport.value,
                local=not _rung_is_cloud(nxt),
                bare=nxt.bare,
                work_class=req.work_class,
                tally=True,
                degraded=bool(req.degraded_from),
            )
            if esc_trip is not None:
                return _gate_result(
                    req,
                    _classified(
                        LlmResult(
                            text="",
                            cost_usd=None,
                            turns_used=None,
                            model=model,
                            tier=req.tier,
                            error=esc_trip,
                            paused=True,
                            retry_at=_trip_retry_at(esc_trip),
                        ),
                        reason_class=_trip_class(nxt.transport, bare=nxt.bare),
                    ),
                    entered=entered,
                    transport=nxt.transport,
                    routed=routed,
                    decision=decision,
                    account=request_account(req, nxt),
                )
            esc_refusal = _admit.check_dispatch(
                req, model=nxt.model or model, transport=nxt.transport
            )
            if esc_refusal is not None:
                return _gate_result(
                    req,
                    LlmResult(
                        text="",
                        cost_usd=None,
                        turns_used=None,
                        model=model,
                        tier=req.tier,
                        error=esc_refusal,
                    ),
                    entered=entered,
                    transport=nxt.transport,
                    routed=routed,
                    decision=decision,
                    account=request_account(req, nxt),
                )
            started = time.monotonic()
            result = _classified(
                FailoverProvider(ladder[1:], accept=req.accept).run(req, model=model)
            )
            _react_to_quota(result, transport=nxt.transport, bare=nxt.bare)
            result = _replace(
                result,
                request_hash=_record_dispatch(
                    req,
                    result,
                    transport=ladder[1].transport,
                    duration_ms=_outcome_duration_ms(result, started),
                    routed=routed,
                    decision=decision,
                ),
            )
            return result
        if (
            req.placement != "local"
            and isinstance(provider, FailoverProvider)
            and transport
            in (
                Transport.OPENAI_TOOLS,
                Transport.OPENAI_COMPAT,
            )
        ):
            log.debug(
                "llm-failover: local slot for %s is %s — trying the "
                "hosted fallback rung instead of failing the call "
                "(capacity backoff, not a transport error)",
                serve_model,
                "down" if slot.down else "saturated",
            )
            # No local slot is in play by construction (that's why we're
            # escaping to the hosted rung), so a local-only alias
            # (`summarizer` et al.) still needs the hosted remap.
            saturated_model = _hosted_small_remap(
                model, transport, has_local_slot=False, profile=ladder[0].profile
            )
            # Rung 0 now runs at `PRECIS_LLM_BASE_URL`, whatever its chain
            # label says — an operator rung labelled `placement: "local"`
            # would otherwise stamp a hosted (billed) call as local and hide
            # it from the dollar caps. Relabel it by where it actually goes.
            escape = FailoverProvider(
                [
                    _replace(ladder[0], label=_fallback_placement(transport)),
                    *ladder[1:],
                ],
                accept=req.accept,
            )
            started = time.monotonic()
            result = _classified(escape.run(req, model=saturated_model))
            result = _replace(
                result,
                request_hash=_record_dispatch(
                    req,
                    result,
                    transport=transport,
                    duration_ms=_outcome_duration_ms(result, started),
                    routed=routed,
                    decision=decision,
                ),
            )
            return result
        return _gate_result(
            req,
            LlmResult(
                text="",
                cost_usd=None,
                turns_used=None,
                model=serve_model,
                tier=req.tier,
                # A ``down`` slot (gr622031) names the outage, not
                # saturation — the wording keeps ``connection refused``
                # so it still classifies ``transport`` for parked
                # callers, and retries at the mark's own expiry.
                error=(
                    f"local serving endpoint for {serve_model} is down "
                    "(connection refused or timed out) — backing off"
                    if slot.down
                    else f"all local serving slots for {serve_model} are busy — backing off"
                ),
                paused=True,
                reason_class="transport" if slot.down else "rate",
                retry_at=datetime.now(UTC) + _slot_pause_horizon(slot),
            ),
            entered=entered,
            transport=transport,
            routed=routed,
            decision=decision,
            account=request_account(req, ladder[0]),
        )
    # A reserved slot that declares a direct `endpoint` (llama-swap) routes
    # the local transport there instead of the default, using the
    # server-side model name. No endpoint ⇒ req + model unchanged. Both
    # local transports read `local_url`: LOCAL (`_dispatch_local`) and
    # OPENAI_TOOLS (a served local model backing `BIG`, `run_oss_tool_loop`).
    call_req = req
    call_model = model
    if slot is not None and slot.reserved and slot.endpoint:
        call_req = _replace(req, local_url=slot.endpoint)
        call_model = slot.served_model or model
    # Hosted-small remap only when this call is NOT pinned to a local
    # `served_by` slot (`call_req.local_url` unset means no slot — or a slot
    # with no direct endpoint — is in play).
    call_model = _hosted_small_remap(
        call_model,
        transport,
        has_local_slot=call_req.local_url is not None,
        profile=ladder[0].profile,
    )
    try:
        result, attempt_ms = _run_with_retry(
            provider,
            call_req,
            model=call_model,
            transport=transport,
            rung_label=ladder[0].label or transport.value,
        )
    finally:
        _local.release(slot)
    _react_to_quota(result, transport=transport, bare=ladder[0].bare)
    if not isinstance(provider, FailoverProvider):
        # A ladder's rungs were harvested one by one inside its run().
        _harvest_pool_signals(result, transport=transport, bare=ladder[0].bare)
    # The direct (non-FailoverProvider) path has exactly one rung, so nothing
    # stamped placement above. A reserved `served_by` slot is local by
    # definition regardless of how the rung classifies — that IS the local
    # hardware — so it wins over the rung's own label.
    if result.placement is None:
        result = _replace(
            result,
            placement=(
                "local"
                if (slot is not None and slot.reserved and slot.endpoint)
                else _placement_of(ladder[0])
            ),
        )
    if result.rung_label is None:
        result = _replace(result, rung_label=ladder[0].label or transport.value)
    if result.account is None:
        result = _replace(result, account=request_account(req, ladder[0]))
    return _replace(
        result,
        request_hash=_record_dispatch(
            req,
            result,
            transport=transport,
            duration_ms=attempt_ms,
            routed=routed,
            decision=decision,
        ),
    )


async def _dispatch_claude_agent_async(
    req: LlmRequest, model: str, *, bare: bool = False
) -> LlmResult:
    """Async analog of :class:`ClaudeAgentProvider`'s ``run`` — the streaming
    leg :func:`dispatch_async` calls when a caller sets ``on_event``. Same
    post-processing (result normalization + the post-hoc ``max_tokens``
    truncation) as the sync provider; only the underlying call
    (:func:`~precis.utils.claude_agent.call_claude_agent_async` vs. the sync
    ``call_claude_agent``) differs, so the two providers can't drift apart on
    anything but streaming.
    """
    try:
        res = await call_claude_agent_async(
            req.prompt,
            model=model,
            system_prompt=req.system_prompt,
            mcp_config=req.mcp_config,
            max_turns=req.max_turns,
            timeout_s=req.timeout_s,
            max_usd=req.max_usd,
            output_format=req.output_format,
            disallowed_tools=req.disallowed_tools,
            permission_mode=req.permission_mode or "bypassPermissions",
            allow_container=req.allow_agent_container,
            extra_args=req.extra_args,
            settings_extra=req.settings_extra,
            log_event=req.log_event,
            env_overlay=_overlay_with_source(req),
            cwd=req.cwd,
            on_event=req.on_event,
            bare=bare,
            on_process_group=req.on_process_group,
        )
    except ClaudeProcessError as exc:
        return _error_result(exc, model=model, tier=req.tier)
    result = result_from_agent(res, model=model, tier=req.tier)
    if req.max_tokens is not None and result.error is None:
        result = _replace(
            result, text=_truncate_to_max_tokens(result.text, req.max_tokens)
        )
    return result


async def dispatch_async(req: LlmRequest) -> LlmResult:
    """Async twin of :func:`route`, for a caller that needs the real-time
    ``on_event`` stream (asa_bot's Discord bridge). See the inner function
    for the full contract."""
    with _route_run_scope():
        return await _dispatch_async_inner(req)


async def _dispatch_async_inner(req: LlmRequest) -> LlmResult:
    """The body of :func:`dispatch_async` under its run scope.

    Mirrors :func:`route`'s gate sequence (transport
    resolution, budget breaker, window admission, local-serving slot) inline
    and synchronously — all fast in-memory/DB checks. When the resolved
    transport is :data:`Transport.CLAUDE_AGENT` **and** ``req.on_event`` is
    set, awaits :func:`_dispatch_claude_agent_async` instead of the sync
    :class:`ClaudeAgentProvider`; otherwise delegates straight to sync
    :func:`route` (safe to call from async here since ``route``'s I/O
    is either fast or itself calls the sync ``call_claude_agent``, no event
    loop to block).

    Logs via the same :func:`_record_dispatch` call as the sync path; the
    breaker-pause/admission-refusal/all-slots-busy early-outs log through
    :func:`_gate_result` (same as :func:`route`, gr516941).

    Checks only the primary rung's transport to decide whether to stream —
    does not wrap the streaming call in :class:`FailoverProvider`, so a
    streaming caller trades the multi-rung safety net for real-time
    progress on that one call. A no-op distinction today: a streaming
    caller normally sits on the cloud claude tiers. An explicit
    ``stream_rung`` replaces the resolved chain and keeps all refusals on
    the streaming path, including unavailable credentials.
    """
    entered = time.monotonic()
    from precis.utils.llm import operations

    # Keyword parity with route(): a matched rule delegates to the sync
    # path — the retargeted call gives up the on_event stream but keeps
    # every gate (and, on an unusable target, the normal resolution).
    original_request = req
    pin = req.stream_rung
    if pin is None:
        if req.model is None and _keyword_route.match_request(req) is not None:
            return route(req)
        if _local_first_chain(req) is not None:
            return route(req)
        op = operations.resolve_op(req.source) if req.source else None
        if op is not None:
            req = _replace(req, tier=op[0])
        model = (op[1] if op is not None else req.model) or resolve_model(req.tier)
        ladder = operations.resolve_op_chain(
            req.source, tools_needed=req.tools_needed
        ) or resolve_chain(req.tier, tools_needed=req.tools_needed, model=model)
    else:
        if (
            pin.transport is not Transport.CLAUDE_AGENT
            or req.on_event is None
            or req.require_transport not in (None, pin.transport)
        ):
            raise ValueError("stream_rung requires a streaming Claude Agent request")
        model = pin.model or req.model or resolve_model(req.tier)
        ladder = [pin]
    # Structured placement filter — strict parity with sync route(): an
    # emptied nonempty chain is an explicit error result, not a silent
    # paused/degrade. No-op when req.placement is None/unrecognized.
    _placed_ladder = _apply_placement(ladder, req.placement)
    if ladder and not _placed_ladder:
        return _gate_result(
            req,
            LlmResult(
                text="",
                cost_usd=None,
                turns_used=None,
                model=model,
                tier=req.tier,
                error=(
                    f"placement={req.placement!r} requested but the {req.tier.value} "
                    f"chain has no {req.placement} rung"
                ),
                paused=False,
            ),
            entered=entered,
            transport=ladder[0].transport,
            routed=_placement_of(ladder[0]),
            account=request_account(req, ladder[0]),
        )
    ladder = _placed_ladder
    # Fenced-transport parity with sync route() (td573740): filter, and on
    # an emptied chain delegate — ``route`` owns the refusal shape.
    if req.require_transport is not None:
        ladder = [r for r in ladder if r.transport is req.require_transport]
        if not ladder:
            return route(original_request)
    # Cloud-throttle parity with sync route(): prune cloud rungs when disabled.
    # An empty result (a cloud-only tier under throttle) is delegated to the
    # sync route() below, which returns the paused result — so the streaming
    # path never needs its own copy of that early-out.
    ladder = _apply_cloud_throttle(ladder)
    # Host-availability parity with sync route() (gr500371): an emptied chain
    # likewise delegates to route(), which re-prunes and returns the same
    # paused degrade result.
    ladder, _unavail = _drop_unavailable_rungs(ladder, model)
    transport = ladder[0].transport if ladder else None

    if pin is not None and not ladder:
        return _gate_result(
            req,
            LlmResult(
                text="",
                cost_usd=None,
                turns_used=None,
                model=model,
                tier=req.tier,
                error=_unavail[0][1] if _unavail else "cloud routing is paused",
                paused=not _unavail,
            ),
            entered=entered,
            transport=pin.transport,
            routed=_placement_of(pin),
            account=request_account(req, pin),
        )

    if transport is not Transport.CLAUDE_AGENT or req.on_event is None:
        return route(original_request)

    decision = _shadow_decision(req, ladder, model, _unavail)

    # Same budget-breaker / window-admission / local-serving-slot gate
    # route() runs, ahead of the (here: async) provider call.
    from precis.budget import breaker as _breaker

    # Reached only for CLAUDE_AGENT (always cloud/OAuth — the non-agent path
    # delegated to sync route() above), so ``local`` is False here; passed for
    # symmetry with the sync gate and to stay correct if the guard ever widens.
    # When the quota fallback is armed this gate skips its tally — the
    # delegation to route() below tallies the call's real outcome, so a row
    # here would double-count it (parity with the sync gate).
    fallback_ladder = (
        _quota_fallback_ladder(ladder, req.source) if pin is None else None
    )
    trip = _breaker.gate_tier(
        req.tier,
        transport=transport.value,
        local=not _rung_is_cloud(ladder[0]),
        bare=ladder[0].bare,
        work_class=req.work_class,
        tally=fallback_ladder is None,
        degraded=bool(req.degraded_from),
    )
    if fallback_ladder is not None and trip is None:
        _tally_gate(req, "served")
        if req.degraded_from:
            _tally_gate(req, "degraded")
    if trip is not None:
        # Quota-fallback parity with sync route(): an opted-in op whose chain
        # has a non-subscription rung left delegates to the sync path, which
        # owns the fallback walk (the call gives up its on_event stream —
        # the same trade a keyword retarget already makes).
        if fallback_ladder is not None:
            return route(original_request)
        return _gate_result(
            req,
            _classified(
                LlmResult(
                    text="",
                    cost_usd=None,
                    turns_used=None,
                    model=model,
                    tier=req.tier,
                    error=trip,
                    paused=True,
                    retry_at=_trip_retry_at(trip),
                ),
                reason_class=_trip_class(transport, bare=ladder[0].bare),
            ),
            entered=entered,
            transport=transport,
            routed=_routed_placement(ladder[0], None),
            decision=decision,
            account=request_account(req, ladder[0]),
        )

    from precis.utils.llm import admit as _admit

    model = ladder[0].model or model
    refusal = _admit.check_dispatch(req, model=model, transport=transport)
    if refusal is not None:
        return _gate_result(
            req,
            LlmResult(
                text="",
                cost_usd=None,
                turns_used=None,
                model=model,
                tier=req.tier,
                error=refusal,
            ),
            entered=entered,
            transport=transport,
            routed=_routed_placement(ladder[0], None),
            decision=decision,
            account=request_account(req, ladder[0]),
        )

    from precis.utils.llm import local_serving as _local

    # Parity with sync route(): acquire under the rung-0 served model, not the
    # pre-chain alias (see the comment there). Reached only for CLAUDE_AGENT
    # (always cloud), so this is a de-facto no-op today — kept identical so the
    # two paths can't drift if a local-served model ever streams.
    serve_model = ladder[0].model or model
    slot = _local.acquire(serve_model) if pin is None else None
    if slot is not None and slot.paused:
        # Same drain deferral as sync route() — the paused busy-gate, never
        # an escape (there is none here to skip, but the message stays
        # drain-aware so the two paths can't drift).
        return _gate_result(
            req,
            LlmResult(
                text="",
                cost_usd=None,
                turns_used=None,
                model=serve_model,
                tier=req.tier,
                error=(
                    f"worker draining — no local slot for {serve_model}; backing off"
                    if slot.draining
                    else f"local serving endpoint for {serve_model} is down "
                    "(connection refused or timed out) — backing off"
                    if slot.down
                    else f"all local serving slots for {serve_model} are busy — backing off"
                ),
                paused=True,
                reason_class="transport" if slot.down else "rate",
                retry_at=datetime.now(UTC) + _slot_pause_horizon(slot),
            ),
            entered=entered,
            transport=transport,
            routed=_routed_placement(ladder[0], slot),
            decision=decision,
            account=request_account(req, ladder[0]),
        )
    call_req = req
    call_model = model
    if slot is not None and slot.reserved and slot.endpoint:
        call_req = _replace(req, local_url=slot.endpoint)
        call_model = slot.served_model or model

    started = time.monotonic()
    try:
        result = _classified(
            await _dispatch_claude_agent_async(call_req, model=call_model, bare=True)
            if ladder[0].bare
            else await _dispatch_claude_agent_async(call_req, model=call_model)
        )
    finally:
        _local.release(slot)
    _react_to_quota(result, transport=transport, bare=ladder[0].bare)
    # Streaming dispatches straight to the one rung (no FailoverProvider), so
    # its stream is harvested here, once.
    _harvest_pool_signals(result, transport=transport, bare=ladder[0].bare)
    # The direct (non-FailoverProvider) path has exactly one rung, so nothing
    # stamped placement above. A reserved `served_by` slot is local by
    # definition regardless of how the rung classifies — that IS the local
    # hardware — so it wins over the rung's own label.
    if result.placement is None:
        result = _replace(
            result,
            placement=(
                "local"
                if (slot is not None and slot.reserved and slot.endpoint)
                else _placement_of(ladder[0])
            ),
        )
    if result.rung_label is None:
        result = _replace(result, rung_label=ladder[0].label or transport.value)
    if result.account is None:
        result = _replace(result, account=request_account(req, ladder[0]))
    # Parity with the sync ladder's gate: this path dispatches straight to
    # the one rung (no FailoverProvider), so the caller's hard gate is
    # judged here and stamped for the row below — a rejection has no rung
    # left to walk to and surfaces as the run's terminal verdict.
    if req.accept is not None and result.error is None:
        verdict = req.accept(result)
        result = _replace(
            result,
            gate_verdict="pass" if verdict is True else "rejected",
            gate_reason=verdict if isinstance(verdict, str) else None,
        )
    return _replace(
        result,
        request_hash=_record_dispatch(
            req,
            result,
            transport=transport,
            duration_ms=int((time.monotonic() - started) * 1000),
            routed=_routed_placement(ladder[0], slot),
            decision=decision,
        ),
    )


class DispatchError(RuntimeError):
    """Raised by :meth:`DispatchClient.complete` on a route error or a
    breaker/admission pause — a distinct subclass (not a bare ``RuntimeError``)
    so a caller's retry policy can tell "the router refused/failed this call"
    apart from an unrelated ``RuntimeError`` (e.g. a malformed-response parse
    failure).

    ``paused`` mirrors :attr:`LlmResult.paused`: ``True`` for a breaker trip
    or an all-local-slots-busy backoff (expected, self-clearing), ``False``
    for a genuine transport/provider failure — lets a caller skip the
    per-item ERROR traceback for the former without message-string sniffing.
    ``retry_at`` mirrors :attr:`LlmResult.retry_at`: the earliest sensible
    retry instant for a pause (``None`` when the window names none), so a
    job lane can park until it instead of guessing a horizon.
    ``cli_unavailable`` mirrors :attr:`LlmResult.cli_unavailable`: the pause
    is a host-config defect (no claude binary/credential here), not a
    window that rolls off — a batch pass names it in its defer log line.
    ``reason_class`` mirrors :attr:`LlmResult.reason_class`: the router's
    structural failure class — ``'unparseable'`` lets a caller retry a
    format flake with a nudge instead of sniffing the message text
    (card_describe's JSON-only retry, gr543828).
    ``reply``/``model`` mirror the failing rung's
    :attr:`LlmResult.text`/``.model`` when one exists — an
    ``unparseable`` failure still carries the model's answer, so a
    caller with a more tolerant parse than the rung's own gate can
    recover it without paying for a second dispatch (card_describe's
    rejected-reply salvage, gr545026).
    """

    def __init__(
        self,
        message: str,
        *,
        paused: bool = False,
        retry_at: datetime | None = None,
        cli_unavailable: bool = False,
        reason_class: str | None = None,
        reply: str | None = None,
        model: str | None = None,
    ) -> None:
        super().__init__(message)
        self.paused = paused
        self.retry_at = retry_at
        self.cli_unavailable = cli_unavailable
        self.reason_class = reason_class
        self.reply = reply
        self.model = model


@dataclass
class DispatchClient:
    """A ``.complete(messages)``-shaped adapter that routes a completion
    through :func:`route` instead of holding its own local ``LlmClient``.

    Drop-in for the summarize/classify/glossary passes' ``client=`` seam:
    the same ``complete(messages, *, extra_body=None) -> LlmResult`` contract
    (``.text`` + ``.total_tokens``), but every call gains the budget breaker
    gate, the ``served_by``/``claude_agent`` reroute, and the route-log.

    **Local tier** (default ``SMALL``): the ``summarizer`` alias reaches
    llama-swap when there is no slot endpoint or explicit URL override.

    **Cloud tiers** (``FRONTIER``/``BIG``): ``messages`` splits into a
    ``system_prompt`` (joined ``system``-role turns) and a ``prompt``
    (everything else) — the shape ``claude_agent``/``claude_p`` need (they
    read ``LlmRequest.prompt``/``.system_prompt``, not ``.messages``).
    ``tools_needed=True`` lands on ``claude_agent`` (free-text answer, system
    prompt honored, no tools advertised when ``mcp_config`` is ``None`` — the
    "text-only agent wrapper" idiom used by ``precis_web.ask.generate_answer``
    / ``figure.turn`` / ``mermaid.turn``); the tool-less default lands on
    ``claude_p``, which demands a parseable trailing JSON block and drops the
    system prompt — wrong for a free-text compose call.

    Raises :class:`DispatchError` on a route error/breaker-pause, exactly
    as the raw ``LlmClient.complete`` raised on a transport error. Local
    tiers are free (the breaker never trips them); the only pause is
    all-slots-busy.
    """

    tier: Tier = Tier.SMALL
    model: str | None = None
    max_tokens: int | None = None
    #: Gen-param passthrough (see :attr:`LlmRequest.thinking`/``.temperature``)
    #: — ``None`` leaves the tier's own default in force, so a bare
    #: ``DispatchClient`` (``tier=SMALL``) gets thinking-off/temperature-0.
    thinking: bool | None = None
    temperature: float | None = None
    source: str = ""
    #: Route to ``claude_agent`` (cloud tiers only — local tiers ignore this)
    #: instead of the tool-less ``claude_p`` judge shape. See the class
    #: docstring's "Cloud tiers" section for why a free-text compose call needs
    #: this set.
    tools_needed: bool = False
    #: Whether to write a route-log row (see :attr:`LlmRequest.log_call`).
    #: Default ``False`` — a bare ``DispatchClient`` stays silent (unchanged
    #: blast radius); a corpus batch pass opts *in* to a lite row below.
    log_call: bool = False
    #: Store the replay blobs too, or write a **lite** metadata-only row (see
    #: :attr:`LlmRequest.log_blobs`). A corpus-scale batch pass sets ``log_call=
    #: True, log_blobs=False`` so the mineable metadata (chars / cost / duration /
    #: ref_id) is kept without a per-call blob explosion.
    log_blobs: bool = True
    #: Per-call wall clock (see :attr:`LlmRequest.timeout_s`); ``None`` leaves
    #: the transport's own default in force.
    timeout_s: float | None = None
    #: Strict rung filter (see :attr:`LlmRequest.placement`): ``'local'``
    #: refuses a cloud fallback with an error result instead of billing it.
    #: ``None`` leaves the chain unfiltered.
    placement: str | None = None
    #: Taper work class (see :attr:`LlmRequest.work_class`).
    work_class: str | None = None
    #: Extra CLI flags forwarded to the ``claude_*`` transports (see
    #: :attr:`LlmRequest.extra_args`) — card_describe pins
    #: ``--max-turns 1`` through it so its ``claude -p`` rung stays
    #: one-shot (gr543828). Ignored by the other transports.
    extra_args: tuple[str, ...] = ()

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        extra_body: dict[str, Any] | None = None,
        accept: AcceptFn | None = None,
    ) -> LlmResult:
        # ``extra_body`` (OpenRouter booking) is a hosted-backend concern; the
        # local completion path these passes use never sets it, so it is ignored.
        # ``system_prompt``/``prompt`` are derived so a cloud-tier caller (which
        # reads these, not ``messages``) works too — harmless for the local/
        # openai-compat transports, which prefer ``messages`` when set.
        system_prompt = "\n\n".join(
            _content_text(m.get("content", ""))
            for m in messages
            if m.get("role") == "system"
        )
        prompt = "\n\n".join(
            _content_text(m.get("content", ""))
            for m in messages
            if m.get("role") != "system"
        )
        # Anthropic ``image`` content blocks ride ``LlmRequest.images``;
        # the claude transports attach them (Sonnet-class vision), the
        # OSS/local wires strip them via ``_text_only_messages``.
        images = tuple(
            img for m in messages for img in _content_images(m.get("content"))
        )
        res = route(
            LlmRequest(
                tier=self.tier,
                messages=messages,
                prompt=prompt,
                images=images,
                system_prompt=system_prompt or None,
                tools_needed=self.tools_needed,
                model=self.model,
                max_tokens=self.max_tokens,
                thinking=self.thinking,
                temperature=self.temperature,
                source=self.source,
                log_call=self.log_call,
                log_blobs=self.log_blobs,
                timeout_s=self.timeout_s,
                placement=self.placement,
                work_class=self.work_class,
                extra_args=self.extra_args,
                accept=accept,
            )
        )
        if res.error is not None:
            raise DispatchError(
                res.error,
                paused=res.paused,
                retry_at=res.retry_at,
                cli_unavailable=res.cli_unavailable,
                reason_class=res.reason_class,
                reply=res.text or None,
                model=res.model or None,
            )
        return res


#: Head of a JSON-contract-broken reply kept in ``features.reply_head``
#: on a parse-failure route-log row (gr543828) — enough to name the wrong
#: shape (prose, a cut object, an API refusal) straight off the row.
_REPLY_HEAD_CHARS = 300


def _route_features(req: LlmRequest, result: LlmResult | None = None) -> dict[str, Any]:
    """Cheap, deterministic code features for the route-log (the categorizer's
    first layer). No model call — just what's readable off the request, plus how
    the call *terminated* when a result is available.

    **Why termination belongs here.** A tool loop that answers and a tool loop
    that hits its turn ceiling both land in ``llm_call_log`` with
    ``errored = false`` — ``max_turns`` is a *resumable* exhaustion, not a
    failure, which is right for the executor but leaves the ledger unable to
    tell "did 60 turns of work" from "spun 60 times and produced nothing".

    ``exhausted`` is the derived flag worth querying: it folds the OSS loop's
    ``stop_reason`` and the claude lane's ``terminal_reason`` into one boolean
    so a watchdog doesn't need to know which transport ran.
    """
    from precis.budget.work_class import resolve as _resolve_work_class

    prompt_chars = len(req.prompt or "")
    if req.messages:
        prompt_chars += sum(
            len(_content_text(m.get("content", ""))) for m in req.messages
        )
    feats: dict[str, Any] = {
        **(req.features or {}),
        "prompt_chars": prompt_chars,
        "tier": req.tier.value,
        "tools_needed": req.tools_needed,
        "source": req.source or None,
        "work_class": _resolve_work_class(req.work_class).value,
        "has_system": bool(req.system_prompt),
        "has_mcp": bool(req.mcp_config),
        "max_tokens": req.max_tokens,
    }
    for key in ("task_kind", "consequence", "privacy_class"):
        value = getattr(req, key)
        if value is not None:
            feats.setdefault(key, value)
    if req.degraded_from:
        feats["degraded_from"] = req.degraded_from
    if req.keyword_rule:
        feats["keyword_rule"] = req.keyword_rule
    if req.profile:
        feats["profile"] = req.profile
    if result is not None:
        # The routing identity asked for vs the identity the wire reported
        # back — kept as two dicts so a reader never has to guess which
        # ``model`` is inferred (requested) and which is observed (S5).
        feats["requested"] = {
            "model": result.model,
            "effort": req.effort,
            "provider": (req.endpoint or {}).get("provider"),
            "quant": (req.endpoint or {}).get("quant"),
        }
        if result.observed:
            feats["observed"] = result.observed
        stop = result.stop_reason
        terminal = result.terminal_reason
        feats["stop_reason"] = stop
        feats["terminal_reason"] = terminal
        # Separate from turn exhaustion: a capped JSON reply may still
        # parse as a complete inner object, but is not a complete verdict.
        feats["truncated"] = stop in {"length", "max_tokens"}
        # A turn-ceiling stop on either lane. Deliberately a stored boolean, not
        # a query-time expression: the two lanes spell it differently and a
        # consumer that has to remember both spellings gets it wrong once.
        feats["exhausted"] = stop == "max_turns" or terminal == "max_turns"
        # Empty output on an exhausted run is the pathological shape — the run
        # burned the ceiling and recorded nothing. Cheap to stamp, and it is
        # what an alert should actually fire on.
        feats["empty_output"] = len((result.text or "").strip()) < 10
        # A paused row (gate early-out, provider unavailability) is
        # distinguishable from a genuine failure without reading `error` —
        # gr516941's "which calls never ran" question.
        feats["paused"] = result.paused
        # The failure class + horizon, so the ledger answers "how many
        # quota/rate/transport failures this month" without a regex over
        # `error` (docs/backlog/llm-quota-failure-classification.md).
        if result.reason_class is not None:
            feats["reason_class"] = result.reason_class
        if result.retry_at is not None:
            feats["retry_at"] = result.retry_at.isoformat()
        # The caller's hard-gate verdict on this attempt (``req.accept`` →
        # :class:`FailoverProvider`): ``pass`` on an approved reply,
        # ``rejected`` + ``gate_reason`` on a refused one — the attempts
        # ledger's per-attempt outcome (gr595543).
        if result.gate_verdict is not None:
            feats["gate_verdict"] = result.gate_verdict
            if result.gate_reason is not None:
                feats["gate_reason"] = result.gate_reason
        # A parse-failure row keeps a scrubbed head of the reply itself:
        # on a lite row (``log_blobs=False``) the response blob is never
        # stored, so this is the only place the model's answer survives —
        # the next "why did this not parse" needs no code read (gr543828).
        if (
            result.error is not None
            and "no parseable JSON block" in result.error
            and (result.text or "").strip()
        ):
            from precis.utils.secret_scan import mask_secrets

            feats["reply_head"] = mask_secrets(
                re.sub(r"\s+", " ", result.text).strip()[:_REPLY_HEAD_CHARS],
                warn=False,
            )
    return feats


def _serialize_request(req: LlmRequest) -> str:
    """The full logical request, JSON-serialized — everything we send, so a
    later slice can replay it on another model. ``system_prompt`` is resolved
    to its text (a ``Path`` is read)."""
    import json

    return json.dumps(
        {
            "source": req.source,
            "tier": req.tier.value,
            "model": req.model,
            "tools_needed": req.tools_needed,
            "system_prompt": _read_system_prompt(req.system_prompt),
            "prompt": req.prompt,
            "messages": req.messages,
            "mcp_config": str(req.mcp_config) if req.mcp_config else None,
            "max_turns": req.max_turns,
            "max_usd": req.max_usd,
            "max_tokens": req.max_tokens,
            "thinking": req.thinking,
            "thinking_explicit": req.thinking_explicit,
            "temperature": req.temperature,
            "output_format": req.output_format,
            "disallowed_tools": list(req.disallowed_tools),
            **(
                {"require_transport": req.require_transport.value}
                if req.require_transport is not None
                else {}
            ),
            **({"features": req.features} if req.features else {}),
        },
        ensure_ascii=False,
    )


def _record_dispatch(
    req: LlmRequest,
    result: LlmResult,
    *,
    transport: Transport | None,
    duration_ms: int,
    routed: str | None = None,
    gated: bool = False,
    superseded: bool = False,
    decision: dict[str, Any] | None = None,
) -> str | None:
    """Best-effort: record the full call to the route-log. Dark (no-op) unless a
    store is bound at boot; any failure is swallowed so it can't break dispatch.
    Returns the logged ``request_hash`` (``None`` when nothing was logged) for
    the caller to stamp onto :attr:`LlmResult.request_hash`.

    ``transport`` is the wire the call ran (or was gated) on — ``None`` when
    a gate early-out had no rung at all (an emptied chain, gr516941).
    ``routed`` is :func:`_routed_placement` — where the router meant the call
    to run, logged beside the landed ``result.placement``.

    ``gated`` marks a gate early-out — a call refused before any provider ran
    (breaker trip, admission refusal, saturated slot, emptied chain). A gated
    row is a **lite** row (``store_blobs=False``: nothing ran, the prompt has
    no replay value), stores ``placement`` NULL (no rung landed — the
    ``_fallback_placement`` guess would fabricate a landed class), and gets
    ``features.gated = true`` so health readers (the llm-degraded probe, the
    llm_catalog tote, ``_llm_spend``, ``placement_share``) can exclude rows
    that never ran from call-health stats.

    ``superseded`` marks a real attempt the run walked past — a rung the
    ladder fell through, an in-process retry — so a reader can pick the
    run's outcome row (the last attempt, unmarked) without ordering every
    sibling. The row still counts as an attempt that ran and failed.

    Every row carries the run's ``run_id`` + ``attempt`` ordinal
    (:func:`_run_attempt`, migration 0317): escalation is attempt N+1 on the
    same run on a bigger rung; ``features.rung`` names the provider entry
    that served the attempt when the ladder stamped one."""
    from precis import route_log

    if not req.log_call or not route_log.enabled():
        return None
    gated = gated or result.local_endpoint_skipped
    # A ladder stamps the rung that actually ran on its result; that wire
    # is the row's transport, whatever rung 0 the caller was gated on (the
    # walk may have fallen through to another transport — suitability reads
    # this column per provider entry, gr595543 review). An explicit
    # ``transport`` (a gate early-out's rung, a single-rung direct path)
    # stands when the result carries no stamp.
    if result.rung_transport is not None:
        transport = result.rung_transport
    run_id, attempt = _run_attempt()
    feats = _route_features(req, result)
    if result.rung_label is not None:
        feats["rung"] = result.rung_label
    if superseded:
        feats["superseded"] = True
    if result.account is not None:
        # The provider entry that ran (gr595548) — the attempts ledger
        # names the login route so its learned rate/quota/pass-rate state
        # keys per (provider, access method, account), not per provider.
        feats["account"] = result.account
    if decision is not None:
        # Never stamp req.features: those are part of the request hash.
        decision = dict(decision)
        if result.cost_usd is not None:
            decision["actual_usd"] = result.cost_usd
        tokens = (
            (result.input_tokens, result.output_tokens)
            if result.input_tokens is not None and result.output_tokens is not None
            else None
        )
        chosen = decision.get("chosen") or {}
        if (
            tokens is not None
            and chosen.get("price_in") is not None
            and chosen.get("price_out") is not None
        ):
            decision["projected_usd"] = (
                tokens[0] * chosen["price_in"] + tokens[1] * chosen["price_out"]
            ) / 1e6
        legacy = decision.get("legacy")
        if isinstance(legacy, dict):
            legacy_chosen = legacy.get("chosen") or {}
            if (
                tokens is not None
                and legacy_chosen.get("price_in") is not None
                and legacy_chosen.get("price_out") is not None
            ):
                decision["legacy"] = {
                    **legacy,
                    "projected_usd": (
                        tokens[0] * legacy_chosen["price_in"]
                        + tokens[1] * legacy_chosen["price_out"]
                    )
                    / 1e6,
                }
        feats["decision"] = decision
    if gated:
        feats["gated"] = True
    try:
        logged = route_log.record_call(
            route_log.LlmCallRecord(
                source=req.source or None,
                tier=req.tier.value,
                transport=transport.value if transport is not None else None,
                model=result.model,
                tools_needed=req.tools_needed,
                request_text=_serialize_request(req),
                response_text=result.text or "",
                cost_usd=result.cost_usd,
                # A gated row stores NULL — no rung landed. Every other caller
                # already stamps placement; the fallback is a chokepoint
                # safety net, not the primary path — see _fallback_placement.
                placement=(
                    None
                    if gated
                    else (
                        result.placement
                        if result.placement is not None
                        else (
                            _fallback_placement(transport)
                            if transport is not None
                            else None
                        )
                    )
                ),
                placement_routed=routed,
                turns_used=result.turns_used,
                duration_ms=duration_ms,
                errored=result.error is not None,
                error=result.error,
                data_parsed=result.data is not None,
                ref_id=req.ref_id,
                store_blobs=False if gated else req.log_blobs,
                features=feats,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                cache_read_tokens=result.cache_read_tokens,
                cache_creation_tokens=result.cache_creation_tokens,
                reason_class=result.reason_class,
                run_id=run_id,
                attempt=attempt,
            )
        )
        return logged if isinstance(logged, str) else None
    except Exception:
        log.debug("route_log: dispatch record failed", exc_info=True)
        return None


def record_dispatch(
    req: LlmRequest,
    result: LlmResult,
    *,
    transport: Transport,
    duration_ms: int,
    routed: str | None = None,
) -> str | None:
    """Public handle on :func:`_record_dispatch` for callers that dispatch a
    provider directly (the eval harness's pinned rung) yet still want the call
    in the route-log. Same best-effort, dark-until-bound behaviour; returns the
    logged ``request_hash`` (``None`` when nothing was logged)."""
    return _record_dispatch(
        req, result, transport=transport, duration_ms=duration_ms, routed=routed
    )


def _classified(
    result: LlmResult,
    *,
    exc: BaseException | None = None,
    reason_class: _failure.FailureClass | None = None,
) -> LlmResult:
    """Stamp :attr:`LlmResult.reason_class` / :attr:`LlmResult.retry_at`
    on an errored result that has none yet (:mod:`precis.utils.llm.failure`).

    ``exc`` is the caught transport exception when the caller has one
    (structural first — a ``urllib`` 429 reads as ``"HTTP Error 429"``);
    ``reason_class`` pins the class outright for a failure the router
    itself produced (a breaker trip is ``budget``/``quota`` by
    construction, not by wording). A success or an already-stamped result
    passes through unchanged.
    """
    if result.error is None or result.reason_class is not None:
        return result
    if reason_class is not None:
        horizon = _failure.DEFAULT_HORIZON.get(reason_class)
        retry_at = result.retry_at
        if retry_at is None and reason_class == "quota":
            retry_at = quota_retry_at(result.error)
        if retry_at is None and horizon is not None:
            retry_at = datetime.now(UTC) + horizon
        return _replace(result, reason_class=reason_class, retry_at=retry_at)
    found = _failure.classify(result.error, exc=exc, timed_out=result.timed_out)
    if found.reason_class is None:
        return result
    return _replace(result, reason_class=found.reason_class, retry_at=found.retry_at)


def _is_unavailability(exc: BaseException) -> bool:
    """Classify a caught transport exception: unavailability (skip-and-retry,
    :attr:`LlmResult.paused`) vs. a genuine semantic failure
    (:attr:`LlmResult.error` only) that will never succeed on retry — a todo
    that can't run right now waits and retries; it does not park.

    * **Unavailability → True**: a request timeout (``socket.timeout``/
      ``TimeoutError``), a connection failure (``urllib.error.URLError`` that
      is *not* an ``HTTPError``, ``ConnectionError``, any other ``OSError``),
      or an HTTP 5xx/429 rate-limit (``urllib.error.HTTPError``).
    * **Semantic → False**: an HTTP 4xx other than 429 — a malformed/
      unauthorized request that will fail identically on every retry.

    ``HTTPError`` is checked first since it subclasses ``URLError`` subclasses
    ``OSError`` — a bare ``isinstance(exc, OSError)`` would catch it before
    its status code is inspected. Anything else (e.g. a plain
    ``RuntimeError`` from a malformed response body) stays ``error`` — not a
    known transient signal.
    """
    if isinstance(exc, HTTPError):
        return exc.code == 429 or exc.code >= 500
    return isinstance(exc, OSError)


#: Local-transport timeout cap for a SMALL-tier judge call. A classify/
#: summarize/triage judge returns in ~1s against a healthy loopback wire;
#: capping far below the 120s ``LlmConfig`` default means a stuck/flapping
#: wire fails FAST so ``FailoverProvider`` falls over to the hosted rung,
#: instead of a batch blocking past the worker's watchdog with zero progress.
_SMALL_LOCAL_TIMEOUT_S = 30.0


def _slot_pause_horizon(slot: LocalSlot) -> timedelta:
    """The backoff a paused slot carries onto its gate result (gr622031):
    a ``down`` slot retries at its endpoint mark's remaining cooldown — a
    flapping wire is retried in seconds, not on the 15-minute capacity
    horizon — falling back to the transport default when the mark already
    expired (the next attempt re-probes anyway); a busy slot keeps the
    short ``rate`` horizon it always had."""
    if slot.down:
        from precis.utils.llm import local_serving as _local

        remaining = _local.endpoint_down(slot.endpoint)
        if remaining is not None:
            return timedelta(seconds=remaining)
        return _failure.DEFAULT_HORIZON["transport"]
    return _failure.DEFAULT_HORIZON["rate"]


def _wire_dead(result: LlmResult) -> bool:
    """Whether an errored served-endpoint call proved the wire dead, for
    :func:`_note_endpoint_result` (gr622031). Two shapes:

    * a ``transport``-classified failure that isn't a wall-clock timeout —
      a refused connection or a 5xx;
    * a ``timed_out`` result that returned nothing — ``text == ""`` and no
      tokens — a connect-phase timeout or a stream that died before its
      first delta.

    A ``timed_out`` result carrying partial output is a healthy endpoint
    running a long generation past its ceiling — ordinary slowness, not
    an outage — so marking it would idle every model on the endpoint for
    ``_ENDPOINT_DOWN_TTL_S`` on a call that was actually working."""
    if result.timed_out:
        return not result.text and not (result.total_tokens or result.output_tokens)
    return result.reason_class == "transport"


def _note_endpoint_result(endpoint: str | None, result: LlmResult) -> None:
    """Feed a ``local_url`` call's outcome into the endpoint's health mark
    (gr622031): a dead-wire failure (:func:`_wire_dead` — refused
    connection, 5xx, or a timeout that produced no output) marks the
    endpoint down so ``local_serving.acquire`` stops reserving slots on it
    for the cooldown; every other outcome — a success, an answered error,
    or a timeout that still streamed partial output — clears the mark.
    Never raises: health bookkeeping must not break a dispatch. ``None``
    endpoint → the call never dialed a served endpoint."""
    if endpoint is None:
        return
    try:
        from precis.utils.llm import local_serving as _local

        if result.error is not None and _wire_dead(result):
            _local.mark_endpoint_down(endpoint)
        else:
            _local.mark_endpoint_up(endpoint)
    except Exception:  # pragma: no cover — bookkeeping must never break dispatch
        log.debug("route: local endpoint outcome note failed", exc_info=True)


def _dispatch_local(req: LlmRequest, model: str) -> LlmResult:
    """Drive the loopback local ``LlmClient`` for a local tier.

    Imports the summarizer client lazily so this module stays out of the
    worker/DB import chain (and so DB-free callers/tests never trigger
    it). Reuses ``LlmConfig.from_env`` and overrides only the model +
    ``enabled`` flag so the resolved tier model wins.

    A slot-pinned ``local_url`` shares the served-endpoint health mark
    (gr622031) with ``served_by`` slot acquisition: a dead-wire failure
    marks that endpoint down so dispatch skips it for the cooldown and
    ``acquire`` stops reserving on it; after the cooldown one call checks
    recovery while concurrent calls skip. The built-in llama-swap route
    uses the same cooldown. An explicit environment URL retains the
    existing in-process retry behavior.
    """
    from dataclasses import replace

    from precis.workers.llm_summarize import LlmClient, LlmConfig

    cfg = replace(LlmConfig.from_env(), model=model, enabled=True)
    endpoint = req.local_url
    if (
        endpoint is None
        and model == "summarizer"
        and not os.environ.get("PRECIS_SUMMARIZE_LLM_URL")
    ):
        endpoint = _summarizer_llama_swap_url()
        model = "glm-4.7-flash"
    if endpoint:
        cfg = replace(cfg, url=endpoint, model=model)
    # A caller-pinned completion cap (paper_glossary=2000, …) wins over the
    # env default so a migrated direct-`LlmClient` pass keeps its budget.
    if req.max_tokens is not None:
        cfg = replace(cfg, max_tokens=req.max_tokens)
    # Unlike `max_tokens` above, `None` here is a meaningful *resolved* value
    # (the MEDIUM/BIG/FRONTIER-tier default: omit temperature, let the
    # provider pick) — `route` always resolves `req.temperature` before
    # calling this, so the override is unconditional.
    cfg = replace(cfg, temperature=req.temperature)
    # NOTE — no-thinking directive intentionally NOT applied here: disabling
    # a Qwen/GLM model's chain-of-thought over the OpenAI wire needs a
    # backend-specific key this repo has no confirmed answer for on the
    # deployed llama.cpp/llama-swap build. `req.thinking=False` (SMALL tier
    # default) is resolved but deliberately unused; only temperature=0.0
    # is applied.
    # Fail fast on a stuck/flapping loopback wire so the failover ladder can
    # fall over to the hosted rung. An explicit `req.timeout_s` wins; else a
    # SMALL-tier judge gets the tight cap (`_SMALL_LOCAL_TIMEOUT_S`).
    if req.timeout_s is not None:
        cfg = replace(cfg, timeout=req.timeout_s)
    elif req.tier is Tier.SMALL:
        cfg = replace(cfg, timeout=min(cfg.timeout, _SMALL_LOCAL_TIMEOUT_S))
    messages = _text_only_messages(req.messages) if req.messages else None
    messages = messages or [{"role": "user", "content": req.prompt}]
    from precis.utils.llm import local_serving as _local

    skip_for, _claimed = _local.endpoint_probe(endpoint)
    if skip_for > 0:
        return LlmResult(
            text="",
            cost_usd=None,
            turns_used=None,
            model=model,
            tier=req.tier,
            error="local endpoint is down — backing off",
            paused=True,
            local_endpoint_skipped=True,
            reason_class="transport",
            retry_at=datetime.now(UTC) + timedelta(seconds=skip_for),
        )
    try:
        client = LlmClient(cfg)
        if req.local_reasoning_effort is not None:
            res = client.complete(
                messages,
                extra_body={"reasoning_effort": req.local_reasoning_effort},
            )
        else:
            res = client.complete(messages)
    except (RuntimeError, OSError) as exc:
        # A transport-level timeout / connection failure / 5xx-or-429 is
        # unavailability, not a genuine failure — flag it `paused` so a pinned
        # pass backs off and retries instead of recording a dispatch failure
        # that can park the todo.
        out = _classified(
            LlmResult(
                text="",
                cost_usd=None,
                turns_used=None,
                model=model,
                tier=req.tier,
                error=str(exc),
                paused=_is_unavailability(exc),
            ),
            exc=exc,
        )
    else:
        out = result_from_openai(res, model=model, tier=req.tier)
    _note_endpoint_result(endpoint, out)
    return out


def openrouter_routing(
    endpoint: dict[str, Any] | None,
    *,
    effort: str | None = None,
    thinking: bool | None = None,
    thinking_required: bool = False,
) -> dict[str, Any]:
    """Translate a booked ``meta.endpoints`` variant → the OpenRouter
    request-body block that pins it, composed with the gen-param
    ``reasoning`` toggle.

    Emits ``provider:{order:[<slug>], quantizations:[<quant>],
    allow_fallbacks:false, require_parameters:true}`` so OpenRouter routes
    to *exactly* that provider×quant (no load-balancing). The provider slug
    comes from the endpoint's OpenRouter ``tag`` (``deepinfra/fp4`` →
    ``deepinfra``), falling back to a lower-cased ``provider`` name. A
    ``quant`` of ``unknown`` is omitted.

    ``reasoning`` is built from both ``effort`` and ``thinking``: ``effort``
    sets ``reasoning.effort``; ``thinking=False`` additionally (or solely)
    sets ``reasoning.enabled: false`` (OpenRouter's switch to turn reasoning
    off entirely) so a ``SMALL``-tier dispatch disables it without touching a
    booked ``effort``. ``thinking`` of ``True``/``None`` never clobbers a set
    ``effort``. ``thinking_required`` (a profile's
    :attr:`ProviderProfile.thinking_required` match — a model that rejects
    thinking-disabled requests) suppresses ``enabled: false``: nothing is
    sent and the model uses its own default.

    Returns ``{}`` when there is nothing to pin/toggle — the caller posts the
    bare slug with no ``reasoning`` block.
    """
    body: dict[str, Any] = {}
    provider: dict[str, Any] = {}
    if endpoint:
        tag = str(endpoint.get("tag") or "")
        slug = (
            tag.split("/")[0]
            if "/" in tag
            else str(endpoint.get("provider") or "").lower()
        )
        if slug:
            provider["order"] = [slug]
            provider["allow_fallbacks"] = False
        quant = endpoint.get("quant")
        if quant and quant != "unknown":
            provider["quantizations"] = [quant]
    if provider:
        provider["require_parameters"] = True
        body["provider"] = provider
    reasoning: dict[str, Any] = {}
    if effort:
        reasoning["effort"] = effort
    # Auto-off only guards the default (no-effort) shape: an explicit effort
    # means the caller wants reasoning, so it wins over a thinking=False.
    if thinking is False and not effort and not thinking_required:
        reasoning["enabled"] = False
    if reasoning:
        body["reasoning"] = reasoning
    return body


#: Vault secret name per OSS provider host, keyed by ``PRECIS_LLM_BASE_URL``'s
#: hostname — so switching provider is a single env edit instead of also
#: re-copying the matching key into ``PRECIS_LLM_API_KEY``. An unlisted host
#: (self-hosted vLLM, a proxy), or a listed host with no matching secret set,
#: falls back to the generic ``PRECIS_LLM_API_KEY``.
_PROVIDER_KEY_BY_HOST: dict[str, str] = {
    "openrouter.ai": "OPENROUTER_API_KEY",
    "deepinfra.com": "DEEPINFRA_API_KEY",
    "api.kimi.ai": "KIMI_CODE_API_KEY",
    "api.kimi.com": "KIMI_CODE_API_KEY",
}

#: The hosts a profile ``api_key_ref``'s secret may be Bearer'd to, keyed
#: by the vault secret name — a code constant because ``llm.profiles`` is
#: an agent-writable ``app_settings`` row: a write that keeps
#: ``api_key_ref`` while repointing ``base_url`` must never redirect a
#: provider key to a host the code does not name (gr586613). The kimi
#: adapter's key keeps its own canonical set
#: (:data:`precis.utils.llm.kimi.BASE_URL_HOSTS`), folded in by
#: :func:`_profile_key_hosts`; the ``llm_account`` door's stricter 1:1
#: map (:data:`precis.handlers.llm._ENDPOINT_KEY_HOSTS`) only ever writes
#: profiles that satisfy this bound. Widening is a reviewed land, never
#: a DB write.
_PROFILE_KEY_HOST_ALLOWLISTS: dict[str, frozenset[str]] = {
    "CEREBRAS_API_KEY": frozenset({"api.cerebras.ai"}),
    "DEEPINFRA_API_KEY": frozenset({"api.deepinfra.com"}),
    "GROQ_API_KEY": frozenset({"api.groq.com"}),
    "OPENAI_API_KEY": frozenset({"api.openai.com"}),
    "OPENROUTER_API_KEY": frozenset({"openrouter.ai", "eu.openrouter.ai"}),
}


def _profile_key_hosts(api_key_ref: str) -> frozenset[str] | None:
    """The hosts ``api_key_ref``'s secret may be sent to, or ``None``
    when the ref names no allowlisted provider key — the caller fails
    closed. The kimi adapter's set stays canonical on its own module
    (:data:`kimi.BASE_URL_HOSTS`); the rest live in
    :data:`_PROFILE_KEY_HOST_ALLOWLISTS`."""
    if api_key_ref in _PROFILE_KEY_HOST_ALLOWLISTS:
        return _PROFILE_KEY_HOST_ALLOWLISTS[api_key_ref]
    from precis.utils.llm import kimi as _kimi

    if api_key_ref == _kimi.API_KEY_REF:
        return _kimi.BASE_URL_HOSTS
    return None


def _profile_base_url_refusal(profile: ProviderProfile) -> str | None:
    """Why ``profile.base_url`` may not receive the profile's key, or ``None``.

    Enforced BEFORE the key resolves: ``llm.profiles`` is agent-writable,
    so a repointed ``base_url`` fails here, in code — a write can never
    send a provider key to a host the code does not name (gr586613). The
    check: https only, no userinfo, port absent or 443, and exact
    lower-cased hostname membership in the key's allowlist
    (:func:`_profile_key_hosts`). A profile without ``api_key_ref`` is
    unchecked — its key is the host-keyed default, which only resolves a
    provider secret on that provider's own host. The returned text names
    the profile, the parsed host, the failing property (scheme, userinfo,
    port, host) and the next step (widening is a reviewed land; no DB
    write widens it) — never the raw URL: a userinfo password would land
    in ``LlmResult.error``, logs and route_log rows (gr587231).
    """
    if not profile.api_key_ref:
        return None
    allowed = _profile_key_hosts(profile.api_key_ref)
    if allowed is None:
        return (
            f"llm profile {profile.name!r}: api_key_ref "
            f"{profile.api_key_ref!r} has no host allowlist in code — the "
            "key is never resolved or sent (fail closed). Onboarding a "
            "provider is a reviewed land on _PROFILE_KEY_HOST_ALLOWLISTS, "
            "not a llm.profiles write"
        )
    try:
        parsed = urlparse(profile.base_url)
        port = parsed.port  # a malformed port raises here
        host = (parsed.hostname or "").lower()
    except ValueError:
        why = "unparseable base_url"
    else:
        if parsed.scheme.lower() != "https":
            why = "scheme is not https"
        elif parsed.username is not None or parsed.password is not None:
            why = f"userinfo on host {host or '<none>'!r}"
        elif port not in (None, 443):
            why = f"port {port} on host {host or '<none>'!r}"
        elif host not in allowed:
            why = f"host {host or '<none>'!r} is not on the allowlist"
        else:
            return None
    return (
        f"llm profile {profile.name!r}: base_url refused — {why} "
        f"({profile.api_key_ref!r} sends only to {sorted(allowed)}; "
        "https only, no userinfo, port 443/default) — the key is never "
        "resolved or sent. Widening the allowlist is a reviewed land, "
        "never a llm.profiles write"
    )


def _service_gate_lit(name: str) -> bool:
    """Whether a profile's ``gate`` service is lit — delegates to
    :func:`precis.utils.llm.kimi.service_gate_lit`, which owns the
    service_config read shape (never raises; dark on any failure)."""
    from precis.utils.llm import kimi as _kimi

    return _kimi.service_gate_lit(name)


def _gate_refusal(
    profile: ProviderProfile, req: LlmRequest, *, model: str
) -> LlmResult | None:
    """A dispatch-time gate check for a pinned ``req.profile`` — the
    chain path already drops gated rungs in
    :func:`_hosted_oss_unavailable`; a direct dispatch (eval harness,
    pinned rung) reaches here without that pass and must still never
    send while dark."""
    if profile.gate and not _service_gate_lit(profile.gate):
        return LlmResult(
            text="",
            cost_usd=None,
            turns_used=None,
            model=model,
            tier=req.tier,
            error=(
                f"llm profile {profile.name!r} is dark — no live "
                f"service_config row lights {profile.gate!r} (prio > 0)"
            ),
        )
    return None


def _adapter_failure_adjust(
    profile: ProviderProfile | None,
    result: LlmResult,
    *,
    exc: BaseException | None = None,
) -> LlmResult:
    """A profile ``adapter``'s failure remap — today only the kimi wire
    (:func:`precis.utils.llm.kimi.adjust_failure`: 429/quota wording →
    ``quota``, paused)."""
    if profile is None or profile.adapter != "kimi":
        return result
    from precis.utils.llm import kimi as _kimi

    return _kimi.adjust_failure(result, exc=exc)


def _extra_body_for(
    profile: ProviderProfile | None,
    req: LlmRequest,
    model: str,
    *,
    thinking: bool | None,
) -> dict[str, Any]:
    """The wire's ``extra_body``: the kimi adapter's flat
    ``reasoning_effort`` shape (never a thinking-disable), else
    :func:`openrouter_routing` with the profile's
    ``thinking_required`` honored."""
    if profile is not None and profile.adapter == "kimi":
        from precis.utils.llm import kimi as _kimi

        return _kimi.wire_routing(model, effort=req.effort, thinking=thinking)
    return openrouter_routing(
        req.endpoint,
        effort=req.effort,
        thinking=thinking,
        thinking_required=bool(
            profile is not None
            and profile.thinking_required
            and model in profile.thinking_required
        ),
    )


def _provider_api_key(base_url: str) -> str:
    """Resolve the vault-backed API key for ``base_url``'s host.

    Looks up :data:`_PROVIDER_KEY_BY_HOST` by hostname (exact match or a
    subdomain of it) and resolves that secret; falls back to
    ``PRECIS_LLM_API_KEY`` when the host is unlisted, has no matching secret
    set, or ``base_url`` doesn't parse to a host at all.
    """
    from precis.secrets import get_secret

    host = urlparse(base_url).hostname or ""
    for provider_host, secret_name in _PROVIDER_KEY_BY_HOST.items():
        if host == provider_host or host.endswith(f".{provider_host}"):
            key = get_secret(secret_name)
            if key:
                return key
            break
    return get_secret("PRECIS_LLM_API_KEY") or ""


def _profile_api_key(profile: ProviderProfile) -> str:
    """Resolve a profile's key at call time: ``api_key_ref`` through the
    vault/env lookup (:func:`precis.secrets.get_secret`), else the
    host-keyed default on the profile's own ``base_url``. The value never
    enters the profile, a log row, or an exception — only the wire."""
    if profile.api_key_ref:
        from precis.secrets import get_secret

        return get_secret(profile.api_key_ref) or ""
    return _provider_api_key(profile.base_url)


def _req_base_url(req: LlmRequest, profile: ProviderProfile | None) -> str:
    """The hosted base url this call targets: ``profile`` — the single
    snapshot the dispatch already resolved for ``req.profile`` — else the
    process-wide ``PRECIS_LLM_BASE_URL``. A profile name that fails to
    resolve yields ``""`` so the caller's own missing-url guard names the
    fault — never a silent fall-back to a *different* provider than the
    chain pinned. A profile whose ``base_url`` fails its key's host
    allowlist (:func:`_profile_base_url_refusal`) yields ``""`` too: the
    call must never reach a wire — the dispatch path's own refusal check
    names why before this fallback ever fires.

    ``profile`` is a parameter, not a re-resolve: the live config can
    refresh between reads, and one version's unchecked ``base_url``
    combined with another version's key would bypass the allowlist."""
    if req.profile:
        if profile is None or _profile_base_url_refusal(profile) is not None:
            return ""
        return profile.base_url
    return os.environ.get("PRECIS_LLM_BASE_URL", "")


def _req_api_key(
    req: LlmRequest, profile: ProviderProfile | None, base_url: str
) -> str:
    """The key for the call's endpoint, resolved at call time: the
    snapshot ``profile``'s ``api_key_ref``, else the host-keyed default.
    Same one-snapshot rule as :func:`_req_base_url` — the credential is
    read from the exact profile version whose ``base_url`` passed the
    allowlist, never a post-refresh re-resolve."""
    if req.profile:
        return _profile_api_key(profile) if profile is not None else ""
    return _provider_api_key(base_url)


def _endpoint_label(req: LlmRequest) -> str:
    """Where the hosted endpoint comes from, for a config-error message —
    the rung's profile or the process env var."""
    return (
        f"llm profile {req.profile!r} base_url"
        if req.profile
        else "PRECIS_LLM_BASE_URL"
    )


#: Retry horizon for a shared-limiter refusal. The limiter already polled
#: for its whole ``limiter_wait_s`` (30 s) before refusing, so the host's
#: bucket has been saturated by *our own* concurrent demand for that long;
#: the SMALL lane's in-process retry (``_run_with_retry``, 30 s budget)
#: would only re-enter the same queue. Longer than that budget so the retry
#: is left to the caller's requeue (``_server_retry_hint_s`` reads it as an
#: upstream hint beyond budget), far shorter than the 15-min ``rate``
#: horizon a provider 429 gets — nothing upstream is wrong.
_LIMITER_REFUSAL_RETRY = timedelta(seconds=60)


def _limiter_refused(req: LlmRequest, model: str, exc: RateLimited) -> LlmResult:
    """The shared cross-host limiter refused this rung before any request
    went out (gr507343). A normalized ``paused`` + ``rate`` result, not a
    raise: it reaches the route-log (``errored``, ``reason_class='rate'``,
    the error text names the bucket) so refused demand is countable and
    the ``llm-degraded`` condition can see it, and a pinned pass gets the
    same ``DispatchError(paused=True)`` it already defers on."""
    return LlmResult(
        text="",
        cost_usd=None,
        turns_used=None,
        model=model,
        tier=req.tier,
        error=str(exc),
        paused=True,
        reason_class="rate",
        retry_at=datetime.now(UTC) + _LIMITER_REFUSAL_RETRY,
    )


def _openrouter_spend_tally(base_url: str, cost_usd: float | None) -> None:
    """Meter one hosted call's provider-reported dollar cost into
    ``llm:openrouter:credits`` (td572038).

    Counts only calls to an ``openrouter.ai`` host (or a subdomain) whose
    wire response carried a positive ``usage.cost`` — a price-table
    estimate is not spend and never feeds. The value reads as cumulative
    spend since the pool's seeding: no limit, no reset, pacing stays
    ``unknown`` by design (no management key, so no credit-balance read
    exists). Dark without a bound store; a failed write warns and never
    raises.
    """
    cost = cost_usd
    if isinstance(cost, bool) or not isinstance(cost, (int, float)) or cost <= 0:
        return
    host = urlparse(base_url).hostname or ""
    if host != "openrouter.ai" and not host.endswith(".openrouter.ai"):
        return
    from precis.budget import meter as _meter

    store = _meter.active_store()
    if store is None:
        return
    from precis.utils.llm.accounts import add_pool_usage

    try:
        add_pool_usage(store, "llm:openrouter:credits", cost, now=datetime.now(UTC))
    except Exception:
        log.warning("openrouter credits pool write failed", exc_info=True)


def _dispatch_openai_compat(req: LlmRequest, model: str) -> LlmResult:
    """Drive a hosted OpenAI-compatible OSS backend.

    Same OpenAI ``/v1/chat/completions`` client as :func:`_dispatch_local`,
    pointed at ``PRECIS_LLM_BASE_URL`` and authed with a vault-resolved key
    (:func:`_provider_api_key`). When the request carries a booked
    ``endpoint``, the OpenRouter ``provider:{}``/``reasoning:{}`` pin merges
    into the body so the call hits that exact provider×quant.

    A missing/malformed ``PRECIS_LLM_BASE_URL`` fails here with a named
    :attr:`LlmResult.error` (gr259631) rather than reaching
    :class:`~precis.workers.llm_summarize.LlmClient` and urlopen-ing a bare
    ``/chat/completions`` path.
    """
    from dataclasses import replace

    from precis.workers.llm_summarize import LlmClient, LlmConfig

    # ONE profile snapshot for the whole dispatch — the gate/refusal
    # checks below, the base_url and the credential all read this object.
    # A live-config refresh between re-resolves could pair one version's
    # unchecked base_url with another version's provider key, bypassing
    # the allowlist (gr586613's bound only holds per version).
    profile = resolve_profile(req.profile) if req.profile else None
    if profile is not None:
        # Gate + per-call lane guards: a pinned dispatch bypasses
        # FailoverProvider's rung-level _subscription_refusal, so both
        # apply here — no path to the wire may skip them.
        gated = _gate_refusal(profile, req, model=model) or _subscription_refusal(
            profile, req, model=model
        )
        if gated is not None:
            return gated
        # The key's host allowlist — BEFORE _req_api_key resolves it: no
        # llm.profiles write may Bearer a provider key to a host the code
        # does not name (gr586613).
        refused = _profile_base_url_refusal(profile)
        if refused is not None:
            return LlmResult(
                text="",
                cost_usd=None,
                turns_used=None,
                model=model,
                tier=req.tier,
                error=refused,
                paused=False,
            )
    base_url = _req_base_url(req, profile)
    parsed_base_url = urlparse(base_url)
    if not parsed_base_url.scheme or not parsed_base_url.netloc:
        # Refuse an invalid endpoint before constructing the completion URL.
        return LlmResult(
            text="",
            cost_usd=None,
            turns_used=None,
            model=model,
            tier=req.tier,
            error=(
                f"{_endpoint_label(req)} is unset or invalid ({base_url!r}) — the "
                "openai_compat transport needs a full http(s) base url"
            ),
            paused=False,
        )
    api_key = _req_api_key(req, profile, base_url)
    cfg = replace(
        LlmConfig.from_env(),
        url=base_url,
        api_key=api_key,
        model=model,
        enabled=True,
    )
    if req.max_tokens is not None:
        cfg = replace(cfg, max_tokens=req.max_tokens)
    # `None` is a meaningful resolved value here, not "unset" (see the
    # matching comment in _dispatch_local). Unlike the local path, the
    # hosted OpenRouter wire's no-thinking directive IS confirmed
    # (`reasoning.enabled`, see openrouter_routing), applied via extra_body.
    cfg = replace(cfg, temperature=req.temperature)
    messages = _text_only_messages(req.messages) if req.messages else None
    messages = messages or [{"role": "user", "content": req.prompt}]
    # SMALL-tier judges never want a reasoning trace — a reasoning-capable
    # model left thinking on spends its whole max_tokens on reasoning and
    # returns empty content. `thinking` (False by the SMALL tier default)
    # drives `reasoning.enabled: false` without clobbering a booked `effort`.
    # Resolved here too so a SMALL judge pins reasoning off self-contained,
    # even reaching this transport outside dispatch's top-level resolution.
    thinking = (
        req.thinking if req.thinking is not None else _tier_gen_defaults(req.tier)[0]
    )
    extra_body = _extra_body_for(profile, req, model, thinking=thinking)
    # The provider-entry limiter row (gr595548) exists only for a named
    # profile — the env-default lane keeps the shared host row and the
    # call keeps its ``LlmClient(cfg)`` shape.
    limiter_row = _limiter_row(profile)
    client = (
        LlmClient(cfg, limiter_row=limiter_row)
        if limiter_row is not None
        else LlmClient(cfg)
    )
    try:
        # Only pass extra_body when there is something to send, so the bare
        # path stays unchanged; the reasoning-off pin above makes it
        # non-empty for SMALL.
        res = (
            client.complete(messages, extra_body=extra_body)
            if extra_body
            else client.complete(messages)
        )
    except RateLimited as exc:
        return _limiter_refused(req, model, exc)
    except (RuntimeError, OSError) as exc:
        # Same unavailability-vs-semantic split as `_dispatch_local` above.
        return _adapter_failure_adjust(
            profile,
            _classified(
                LlmResult(
                    text="",
                    cost_usd=None,
                    turns_used=None,
                    model=model,
                    tier=req.tier,
                    error=str(exc),
                    paused=_is_unavailability(exc),
                ),
                exc=exc,
            ),
            exc=exc,
        )
    out = result_from_openai(res, model=model, tier=req.tier)
    _openrouter_spend_tally(base_url, getattr(res, "cost_usd", None))
    # An HTTP 200 with empty content, no tool calls and no refusal is a
    # failed call, not an answer (gr464672: ~1360 taproot:dedup replies were
    # logged errored=false and read downstream as a real "different").
    # tool_calls with empty content is a normal reply; finish_reason=length
    # with empty content is still nothing usable, so it errors too.
    if (
        not (out.text or "").strip()
        and not getattr(res, "has_tool_calls", False)
        and not getattr(res, "has_refusal", False)
    ):
        finish = getattr(res, "finish_reason", None)
        out = replace(out, error=f"empty completion (finish_reason={finish})")
    return out


def _read_system_prompt(sp: str | Path | None) -> str | None:
    """Resolve an ``LlmRequest.system_prompt`` to inline text for the OSS loop.

    ``claude_agent`` accepts both a file path (dream's soul file) and inline
    text (plan_tick's assembled prompt). A :class:`~pathlib.Path` is read;
    a ``str`` is treated as inline text (an unreadable path degrades to
    ``None`` rather than raising).
    """
    if sp is None:
        return None
    if isinstance(sp, Path):
        try:
            return sp.read_text(encoding="utf-8")
        except OSError:
            return None
    return sp


#: Default inter-chunk silence cap for a streamed (SSE) completion — the idle
#: timeout that detects a dead connection. Generous relative to real token
#: cadence (even a loaded backend emits *something* every few seconds once
#: generation starts; OpenRouter keeps the stream warm with comment pings) but
#: far below the old blind 600s blocking cap, so a hung wire fails in ~2min
#: instead of stalling the whole rung. Override via PRECIS_LLM_STREAM_IDLE_S.
_STREAM_IDLE_TIMEOUT_S = 120.0


def _stream_idle_timeout_s() -> float:
    raw = os.environ.get("PRECIS_LLM_STREAM_IDLE_S")
    if raw:
        try:
            v = float(raw)
            if v > 0:
                return v
        except ValueError:
            pass
    return _STREAM_IDLE_TIMEOUT_S


def run_oss_tool_loop(
    *,
    prompt: str,
    model: str,
    system_prompt: str | Path | None = None,
    max_turns: int = 20,
    timeout_s: float | None = None,
    tool_less: bool = False,
    tool_allowlist: frozenset[str] | None = None,
    local_url: str | None = None,
    temperature: float | None = None,
    thinking: bool | None = None,
    stream: bool = False,
    max_tokens: int | None = None,
    profile: ProviderProfile | None = None,
) -> AgentLoopResult:
    """Drive the in-process OSS ``tools=`` loop and return the RAW
    :class:`~precis.utils.llm.openai_tools.AgentLoopResult`.

    Extracted from :func:`_dispatch_openai_tools` so a caller that needs the
    loop's ``stop_reason`` verbatim (the planner tick, telling a clean answer
    from a resumable ``max_turns`` cutoff) reuses the exact client-build +
    verb-wiring instead of the collapsed :class:`LlmResult`. Builds the
    client from ``PRECIS_LLM_BASE_URL`` + the vault key
    (:func:`_provider_api_key`) — or from ``profile``'s ``base_url`` /
    ``api_key_ref`` when a rung names one — UNLESS ``local_url`` is given (a
    local-serving slot's pinned llama-swap endpoint), in which case it routes
    there directly with an authless dummy key. Runs the precis verbs
    in-process via ``runtime.dispatch`` unless ``tool_less``. May raise
    ``RuntimeError``/``OSError`` if the executor/tools can't be built; the
    loop itself folds a transport failure into
    ``AgentLoopResult.error``/``stop_reason='error'``.

    ``temperature``/``thinking`` are the gen-param passthrough
    (:attr:`LlmRequest.temperature`/``.thinking``, tier-resolved by
    :func:`route`). ``temperature=None`` (the ``MEDIUM``/``BIG``/
    ``FRONTIER`` default) omits the field from the wire. The no-thinking
    directive applies only for a genuinely *hosted* OSS call (``local_url``
    unset) via :func:`openrouter_routing`'s ``reasoning.enabled`` toggle; a
    direct local llama-swap endpoint gets none (unconfirmed key, see the
    matching NOTE in :func:`_dispatch_local`).

    ``max_tokens`` threads onto the client's per-turn wire payload — a real
    generation-time stop on this transport, unlike ``claude_agent``'s
    post-hoc truncation. ``None`` omits the field entirely.
    """
    from precis.liveness import drain_requested
    from precis.utils.llm.openai_tools import ToolChatClient, run_tool_loop
    from precis.utils.llm.precis_tools import precis_tool_specs, runtime_executor

    if local_url:
        base_url = local_url
        api_key = "dummy"
        # llama-server's prompt cache can serve corrupted KV state for a long
        # prompt (the model answers as if replaying a different
        # conversation). Bypass the cache per-request — a llama.cpp
        # extension, only ever sent to the pinned local endpoint.
        extra_body: dict[str, Any] | None = {"cache_prompt": False}
    else:
        if profile is not None:
            # Defense in depth behind _dispatch_openai_tools' own check:
            # a direct caller passing a profile whose base_url fails its
            # key's host allowlist must never resolve the secret or send
            # (gr586613). A raise, like the executor/tools build failures
            # this signature already allows.
            refused = _profile_base_url_refusal(profile)
            if refused is not None:
                raise RuntimeError(refused)
        base_url = (
            profile.base_url
            if profile is not None
            else os.environ.get("PRECIS_LLM_BASE_URL", "")
        )
        api_key = (
            _profile_api_key(profile)
            if profile is not None
            else _provider_api_key(base_url)
        )
        if profile is not None and profile.adapter == "kimi":
            from precis.utils.llm import kimi as _kimi

            extra_body = _kimi.wire_routing(model, thinking=thinking) or None
        else:
            extra_body = (
                openrouter_routing(
                    None,
                    thinking=thinking,
                    thinking_required=bool(
                        profile is not None
                        and profile.thinking_required
                        and model in profile.thinking_required
                    ),
                )
                or None
            )
    timeout = timeout_s if timeout_s is not None else 600.0
    client = ToolChatClient(
        url=base_url,
        api_key=api_key,
        model=model,
        timeout=timeout,
        # The provider-entry limiter row (gr595548): a profile-pinned call
        # parks/429s on ``llm:<profile>:rate``, not the host's shared row —
        # a sibling account on the same provider keeps its own state.
        limiter_row=_limiter_row(profile),
        temperature=temperature,
        max_tokens=max_tokens,
        extra_body=extra_body,
        stream=stream,
        idle_timeout=_stream_idle_timeout_s(),
        # Graceful drain (spine Layer 1, slice 2): a SIGTERM'd worker aborts
        # the in-flight stream between SSE chunks — partial salvaged via the
        # StreamTimeout path, job retries under the next generation.
        abort_check=drain_requested,
    )
    tools = [] if tool_less else precis_tool_specs()
    if tool_allowlist is not None:
        tools = [tool for tool in tools if tool.name in tool_allowlist]
    advertised = {tool.name for tool in tools}
    dispatch = runtime_executor()
    if advertised:
        from precis import agentlog
        from precis.budget import meter

        log_id = agentlog.current_from_env()
        store = meter.active_store()
        if log_id is not None and store is not None:
            agentlog.stamp_dispatched_model(store, log_id=log_id, model=model)

    def execute(name: str, args: dict[str, Any]) -> str:
        if name not in advertised:
            return f"[tool-error] {name!r} is not available for this request"
        return dispatch(name, args)

    return run_tool_loop(
        client,
        prompt=prompt,
        tools=tools,
        execute=execute,
        system_prompt=_read_system_prompt(system_prompt),
        max_turns=max_turns,
        abort_check=drain_requested,
    )


#: ``env_overlay`` keys that carry the run's runtime context — the same
#: back-doors the spawned-``claude`` tick's MCP server reads from its env.
#: On this in-process transport they bind a per-tick ContextVar instead
#: (:func:`_overlay_tick_context`), so the loop's ``runtime.dispatch``
#: calls attribute to the run (``tool_calls.agentlog_id``/``source``,
#: ``touched`` links) instead of resolving against the worker's own env —
#: the dormancy behind ``agentlog_id`` landing on ~0% of ledger rows.
_OVERLAY_CTX_KEYS = (
    "PRECIS_CURRENT_TODO",
    "PRECIS_CURRENT_MODEL",
    "PRECIS_WORKSPACE",
    "PRECIS_CURRENT_AGENTLOG",
    "PRECIS_KINDS_DISABLED",
    "PRECIS_CONV_READ_SCOPE",
    "PRECIS_CURRENT_SOURCE",
)

#: Literal twin of ``agentlog.SOURCE_ENV_VAR`` (this module stays off the
#: DB import chain) — the producing job, i.e. ``tool_calls.source``.
_SOURCE_ENV = "PRECIS_CURRENT_SOURCE"


def _overlay_with_source(req: LlmRequest) -> dict[str, str] | None:
    """``req.env_overlay`` plus ``PRECIS_CURRENT_SOURCE`` = ``req.source``.

    The producing job's name (``"dream"``, ``"plan_tick"``) rides every
    agent dispatch so the ledger's ``tool_calls.source`` names the job, not
    the model tier (gr537773). A caller-set ``PRECIS_CURRENT_SOURCE`` wins; an
    empty ``req.source`` adds nothing. Returns a NEW dict when it adds the key
    — the caller's overlay is never mutated."""
    overlay = req.env_overlay
    if not req.source or (overlay is not None and _SOURCE_ENV in overlay):
        return overlay
    return {**(overlay or {}), _SOURCE_ENV: req.source}


def _overlay_tick_context(overlay: Mapping[str, str] | None) -> TickContext | None:
    """Translate an ``env_overlay``'s run-context keys into a TickContext.

    Env-inheritance semantics: a recognized key overrides the ambient
    in-process context (an outer ``tick_context``, e.g. plan_tick's own
    binding — whose overlay carries the same values anyway); a key the
    overlay omits keeps the ambient value, mirroring how
    ``proc_env.update(overlay)`` leaves untouched vars visible to the
    spawned subprocess. ``None`` when the overlay carries no recognized
    key — nothing binds and the ambient context stands.
    """
    if overlay is None or not any(k in overlay for k in _OVERLAY_CTX_KEYS):
        return None
    from precis import kind_gate
    from precis.utils.inproc_context import TickContext, current

    base = current() or TickContext()

    def _sval(name: str, fallback: str | None) -> str | None:
        if name not in overlay:
            return fallback
        return str(overlay[name]).strip() or None

    def _ival(name: str, fallback: int | None) -> int | None:
        if name not in overlay:
            return fallback
        try:
            v = int(str(overlay[name]).strip())
        except (TypeError, ValueError):
            return None
        return v if v > 0 else None

    if "PRECIS_KINDS_DISABLED" in overlay:
        raw = overlay["PRECIS_KINDS_DISABLED"]
        reasons = kind_gate.parse_disabled_reasons(raw)
        disabled = tuple(
            (k, reasons.get(k, "disabled for this run"))
            for k in sorted(kind_gate.parse_disabled(raw))
        )
    else:
        disabled = base.disabled_kinds
    return TickContext(
        parent_todo=_ival("PRECIS_CURRENT_TODO", base.parent_todo),
        workspace=_sval("PRECIS_WORKSPACE", base.workspace),
        model=_sval("PRECIS_CURRENT_MODEL", base.model),
        agentlog_id=_ival("PRECIS_CURRENT_AGENTLOG", base.agentlog_id),
        source=_sval(_SOURCE_ENV, base.source),
        disabled_kinds=disabled,
        conv_read_scope=_sval("PRECIS_CONV_READ_SCOPE", base.conv_read_scope),
    )


def _dispatch_openai_tools(req: LlmRequest, model: str) -> LlmResult:
    """Drive the OSS ``tools=`` agent loop (the ``OPENAI_TOOLS`` transport).

    Thin wrapper over :func:`run_oss_tool_loop` that collapses the raw
    :class:`~precis.utils.llm.openai_tools.AgentLoopResult` into the normalized
    :class:`LlmResult`. The loop already folds transport errors into its
    result; the outer guard catches a failure to *build* the executor/tools.

    A *tool-less* agent call (``req.mcp_config is None`` — cad_propose/
    cad_discuss/structure_propose route here with ``tools_needed=True`` only
    for the agent wrapper's output shape) runs with an empty tools list, so it
    stays a plain completion loop and can't call precis verbs — matching the
    claude path, where ``mcp_config=None`` means no tools advertised.
    """
    from precis.utils.inproc_context import tick_context

    profile: ProviderProfile | None = None
    if req.profile:
        profile = resolve_profile(req.profile)
        if profile is None:
            # An unresolvable profile name must fail here, named — falling
            # back to PRECIS_LLM_BASE_URL would dispatch at a different
            # provider than the chain pinned.
            return _classified(
                LlmResult(
                    text="",
                    cost_usd=None,
                    turns_used=None,
                    model=model,
                    tier=req.tier,
                    error=(
                        f"llm profile {req.profile!r} does not resolve — "
                        "check the llm.profiles config"
                    ),
                    stop_reason="error",
                )
            )
        # Gate + per-call lane guards, same as _dispatch_openai_compat —
        # a pinned dispatch bypasses FailoverProvider's rung-level check.
        gated = _gate_refusal(profile, req, model=model) or _subscription_refusal(
            profile, req, model=model
        )
        if gated is not None:
            return gated
        # Same key host allowlist as _dispatch_openai_compat — before any
        # secret resolves (gr586613).
        refused = _profile_base_url_refusal(profile)
        if refused is not None:
            return _classified(
                LlmResult(
                    text="",
                    cost_usd=None,
                    turns_used=None,
                    model=model,
                    tier=req.tier,
                    error=refused,
                    stop_reason="error",
                )
            )
    if req.local_url:
        # The served endpoint is marked down (or already being probed) —
        # skip the wire entirely so the ladder advances instead of paying
        # a refused connection per call (gr622031). Same skipped shape as
        # `_dispatch_local`'s cooldown consult.
        from precis.utils.llm import local_serving as _local

        skip_for, _claimed = _local.endpoint_probe(req.local_url)
        if skip_for > 0:
            return _classified(
                LlmResult(
                    text="",
                    cost_usd=None,
                    turns_used=None,
                    model=model,
                    tier=req.tier,
                    error="local endpoint is down — backing off",
                    paused=True,
                    local_endpoint_skipped=True,
                    reason_class="transport",
                    retry_at=datetime.now(UTC) + timedelta(seconds=skip_for),
                    stop_reason="error",
                )
            )
    ctx = _overlay_tick_context(_overlay_with_source(req))
    try:
        with tick_context(ctx) if ctx is not None else contextlib.nullcontext():
            result = run_oss_tool_loop(
                prompt=req.prompt,
                model=model,
                system_prompt=req.system_prompt,
                max_turns=req.max_turns,
                timeout_s=req.timeout_s,
                tool_less=req.mcp_config is None,
                tool_allowlist=req.openai_tool_allowlist,
                local_url=req.local_url,
                temperature=req.temperature,
                thinking=req.thinking,
                stream=req.stream,
                max_tokens=req.max_tokens,
                profile=profile,
            )
    except RateLimited as exc:
        # A client-side limiter refusal never dialed the endpoint — it
        # teaches the health mark nothing, so it bypasses the outcome note
        # (a claimed probe's stamp self-heals on expiry).
        return _replace(_limiter_refused(req, model, exc), stop_reason="error")
    except (RuntimeError, OSError) as exc:
        out = _adapter_failure_adjust(
            profile,
            _classified(
                LlmResult(
                    text="",
                    cost_usd=None,
                    turns_used=None,
                    model=model,
                    tier=req.tier,
                    error=str(exc),
                    # Same unavailability-vs-semantic split as `_dispatch_local` —
                    # a failure to *build* the executor/tools shares its exceptions.
                    paused=_is_unavailability(exc),
                    stop_reason="error",
                ),
                exc=exc,
            ),
            exc=exc,
        )
    else:
        # Cost: prefer the loop's own summed usage.cost (OpenRouter); otherwise
        # price the accumulated token split via the catalog, as
        # `result_from_openai` does for openai_compat.
        cost = result.cost_usd
        if cost is None and result.total_tokens is not None:
            from precis.budget.pricing import cost_from_tokens

            # No prompt/completion split survives the loop's accumulation — price
            # the whole total at the pricier output rate, a conservative
            # (never-under) estimate for a breaker that must not miss real spend.
            cost = cost_from_tokens(
                model, prompt_tokens=None, completion_tokens=result.total_tokens
            )
        out = _adapter_failure_adjust(
            profile,
            _classified(
                LlmResult(
                    text=result.final_text,
                    cost_usd=cost,
                    turns_used=result.turns_used,
                    model=model,
                    tier=req.tier,
                    error=result.error,
                    paused=result.paused,
                    timed_out=result.timed_out,
                    total_tokens=result.total_tokens,
                    # `tool_calls_made` is the loop's own definitive count, needed so
                    # the review seam's empty-result assertion (which demands a real
                    # 0, not None) works on this backend too.
                    tool_calls=result.tool_calls_made,
                    stop_reason=result.stop_reason,
                    observed=_observed_from_response(
                        getattr(result, "response_model", None),
                        getattr(result, "response_provider", None),
                    ),
                )
            ),
        )
    # Whatever the wire learned feeds the served endpoint's health mark —
    # a transport-class failure marks it down (acquire stops reserving for
    # it), anything answered clears it. Settles the probe claim above too.
    _note_endpoint_result(req.local_url, out)
    return out


def _error_result(exc: ClaudeProcessError, *, model: str, tier: Tier) -> LlmResult:
    """Fold a transport failure into a normalized error result.

    Surfaces the partial stdout's *final text* — extracted via
    :func:`~precis.utils.claude_agent.stream_final_text`, which pulls the
    reply out of a stream-json transcript and never returns its raw
    event lines (gr552866: a failed agent run's stdout is the whole
    turn, tool blocks included, and was once posted verbatim). A
    non-stream stdout passes through, so a caller keeps a recoverable-
    exhaustion answer while still seeing the ``error`` — a
    :class:`ClaudePUnparseableError` instead surfaces the
    envelope-stripped reply plus the cost/usage the envelope carried, so
    a failed call's spend is never invisible (gr543828). A pre-flight
    refusal (MCP gate not ready, CLI missing) ran no model turn, so its
    stdout is control-plane traffic only (the gate's ``control_response``
    polls) and is never surfaced as ``text`` (gr490201).

    A signal-terminated child (returncode ≥ 128 = 128 + signum) is flagged
    ``interrupted``: the process was killed by a signal (worker bounce / jetsam),
    not by a genuine program failure, so callers skip it rather than recording a
    dispatch failure (see :attr:`LlmResult.interrupted`).
    """
    rc = getattr(exc, "returncode", None)
    preflight = (
        getattr(exc, "mcp_not_ready", False)
        or getattr(exc, "binary_missing", False)
        or getattr(exc, "argv_too_long", False)
    )
    raw_stdout = getattr(exc, "stdout", "") or ""
    # A failed agent run's stdout is the raw stream-json transcript —
    # tool_use inputs, tool_result payloads, task notices — not reply
    # text. Surface only its final text (gr552866); a non-stream stdout
    # (text output, a stub) passes through unchanged.
    text = stream_final_text(raw_stdout)
    cost_usd: float | None = None
    usage: dict[str, int | None] = {}
    env_is_error: bool | None = None
    if isinstance(exc, ClaudePUnparseableError) and not preflight:
        # The wrapper unwrapped the metering envelope BEFORE the JSON
        # extraction failed — the reply, spend and token telemetry ride
        # the exception so the failed call's cost stays visible
        # (gr543828). A bare-constructed error (tests) falls back to
        # re-unwrapping its stdout.
        reply = exc.reply
        cost_usd = exc.cost_usd
        usage = exc.usage or {}
        env_is_error = exc.is_error
        if reply is None or env_is_error is None:
            u_reply, u_cost, u_usage, u_is_error = unwrap_envelope(raw_stdout)
            if reply is None:
                reply = u_reply
            if cost_usd is None:
                cost_usd = u_cost
            if not usage:
                usage = u_usage
            if env_is_error is None:
                env_is_error = u_is_error
        # The logged ``text`` is the assistant's answer, not the
        # envelope — ``response_chars`` then measures the reply a caller
        # would have seen, and the quota check below reads the payload.
        text = reply
    result = LlmResult(
        text="" if preflight else text,
        cost_usd=cost_usd,
        turns_used=None,
        model=model,
        tier=tier,
        error=str(exc),
        interrupted=rc is not None and rc >= 128,
        # A wall-clock timeout is a transient unavailability → paused
        # (retry); so is an ``admission.hold`` host-capacity refusal —
        # the host's, not the task's (gr746113). Any other
        # ClaudeProcessError (non-zero exit, missing binary) stays a
        # semantic error.
        paused=getattr(exc, "timed_out", False)
        or getattr(exc, "host_at_capacity", False),
        # Kept unmerged with `paused` so a bounded-budget caller sees *why*
        # it paused.
        timed_out=getattr(exc, "timed_out", False),
        host_at_capacity=getattr(exc, "host_at_capacity", False),
        # gr335087: structural (never string-sniffed) signal that this
        # host's claude CLI itself is missing — see LlmResult.cli_unavailable.
        cli_unavailable=getattr(exc, "binary_missing", False),
        # gr463517: the MCP readiness gate refused to start the pass.
        mcp_not_ready=getattr(exc, "mcp_not_ready", False),
        # gr573328: the assembled argv exceeded the kernel exec limit —
        # no exec, no model turn, and no retry that can self-heal.
        argv_too_long=getattr(exc, "argv_too_long", False),
        input_tokens=usage.get("input_tokens"),
        output_tokens=usage.get("output_tokens"),
        cache_read_tokens=usage.get("cache_read_tokens"),
        cache_creation_tokens=usage.get("cache_creation_tokens"),
    )
    # A host-config defect (missing binary, MCP not ready, argv over the
    # exec limit) is neither the wire nor the model — leave it
    # unclassified so nothing retries it.
    if result.cli_unavailable or result.mcp_not_ready or result.argv_too_long:
        return result
    if getattr(exc, "host_at_capacity", False):
        # A footprint ``admission.hold`` refusal is a window-scoped pause:
        # the host advertised capacity but cannot fit this call right now.
        # Same ``rate`` class and 15-minute horizon as a busy local serving
        # slot (the router's own slot-busy arm) — re-run when running work
        # drains, never a whole-batch/task failure (gr746113).
        return _classified(result, reason_class="rate")
    if not isinstance(exc, ClaudePUnparseableError):
        return _classified(result)
    # A bare-constructed error carries no captured ``subtype`` — re-derive it
    # off stdout the same way the reply/cost/usage fallback above does, so
    # the ``error_max_budget_usd`` and subtype decoration behave identically.
    subtype = exc.subtype or _envelope_subtype(raw_stdout)
    if subtype:
        # The envelope names *how* the turn ended — keep it on the error
        # line (the shipped log record is the message, gr523669) so a
        # budget-cut or API-refusal reads differently from a clean
        # ``success`` turn that merely failed the JSON contract.
        result = _replace(result, error=f"{result.error} (envelope subtype={subtype})")
    # An unparseable reply can still BE the account-quota notice: claude
    # answers exhaustion as a plain text turn, so `claude -p`'s caller raises
    # ClaudePUnparseableError ("no parseable JSON block") over it and the
    # unclassified error spins the caller every poll (gr516941). Classify
    # only on quota *wording*: an explicit notice (`is_quota_notice_strict`)
    # anywhere, or — when the envelope self-flags ``is_error`` — the looser
    # whole-reply check. The flag alone never classifies: an exit-0
    # ``is_error`` envelope for "API Error: 529 Overloaded" is a transient,
    # not a quota window, and stamping quota would pause every claude call
    # for ~2h on a seconds-scale blip.
    reply = result.text
    if reply and (
        is_quota_notice_strict(reply)
        or (env_is_error and is_quota_exhaustion_text(reply))
    ):
        return _replace(
            result,
            paused=True,
            quota_exhausted=True,
            reason_class="quota",
            retry_at=quota_retry_at(reply),
            error=f"account quota exhausted: {reply.strip()}",
        )
    if subtype == "error_max_budget_usd":
        # The call was cut by its own ``--max-budget-usd`` cap — a spend
        # stop, grouped with the breaker's other dollar stops, not a
        # format flake the next rung would resample.
        return _replace(
            result,
            reason_class="budget",
            retry_at=datetime.now(UTC) + _failure.DEFAULT_HORIZON["budget"],
        )
    if env_is_error:
        # The CLI's own refusal returned as a result envelope (an
        # API/account-level error — no model answer ever existed to
        # parse): wire-side and transient, not the ``unparseable`` format
        # flake a clean ``success`` envelope is.
        return _replace(
            result,
            reason_class="transport",
            retry_at=datetime.now(UTC) + _failure.DEFAULT_HORIZON["transport"],
        )
    return _classified(result, reason_class="unparseable")


__all__ = [
    "AcceptFn",
    "AgentResult",
    "ClaudePResult",
    "DispatchClient",
    "DispatchError",
    "LlmProvider",
    "LlmRequest",
    "LlmResult",
    "Tier",
    "Transport",
    "dispatch_async",
    "is_claude_model",
    "openrouter_routing",
    "provider_for",
    "resolve_model",
    "result_from_agent",
    "result_from_claude_p",
    "result_from_codex_exec",
    "result_from_openai",
    "route",
    "run_oss_tool_loop",
    "run_scope",
    "select_transport",
    "transport_for_profile",
]
