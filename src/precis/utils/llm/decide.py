"""Deterministic, read-only offering decisions for shadow routing.

Only ``ledger_from_store`` performs I/O. Decisions never reserve capacity or
change the legacy dispatch chain; their explanation is call-log telemetry.
"""

from __future__ import annotations

import logging
import math
import os
import re
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from precis.budget.work_class import resolve as resolve_work_class
from precis.load import availability
from precis.load.overlay import DisplayOverlay, OfferingOverlay

# ``router`` stays a module reference (call-time ``resolve_model`` lookup):
# ``decide`` is first imported inside a ``route()`` call, so a from-import
# bound while a test monkeypatches the name would keep the fake (policy.py).
from precis.utils.llm import (
    accounts,
    admit,
    lane_out,
    local_serving,
    policy,
    recipes,
    router,
)
from precis.utils.llm.accounts import Pacing, Pool
from precis.utils.llm.policy import Requirement
from precis.utils.llm.router import LlmRequest, Rung, Tier, Transport

if TYPE_CHECKING:
    from precis.store import Store

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Offering:
    key: str
    model: str
    provider: str = ""
    account: str | None = None
    adapter: str = ""
    variant: str | None = None
    billing: str = "metered"
    capacity_class: str = "metered"
    price_in: float | None = None
    price_out: float | None = None
    locality: str = "unknown"
    window: int | None = None
    tools: bool | None = None
    structured: bool | None = None
    live: bool | None = None
    pool_keys: tuple[str, ...] = ()
    lane: str | None = None
    capability: Mapping[str, int] = field(default_factory=dict)
    enabled: bool = True
    #: The card's ``tier_floor`` (``policy._tier_of``), as the tier value
    #: string — the smallest demand the offering can serve. ``None`` = the
    #: card doesn't say; the capability filter then rejects any demand
    #: above SMALL (the offering can't prove it can serve it), passing
    #: only SMALL demands.
    tier_floor: str | None = None


@dataclass(frozen=True)
class SliceRequest:
    """A lane-dispatch decision input (td572552 S4b): the ``run_slice``
    pick's constraints mapped onto this surface — ``task_kind`` the task
    class, ``needs_mcp`` a ``lane_capability``/generator write-MCP
    requirement, ``code_only`` a class the code gate must run under,
    ``exclude_vendor`` the review rule's builder-vendor exclusion (one
    name or several), ``model`` a ``params.model`` pin the free ranking
    still runs beside, ``work_class`` the class the pool-ahead gate reads
    (unattended factory slices are ``background`` — a lane whose quota
    window is over-burned reads as a real disagreement with the pick,
    which never sees pacing)."""

    task_kind: str
    needs_mcp: bool = False
    code_only: bool = False
    exclude_vendor: str | Sequence[str] | None = None
    #: A ``params.lane_capability`` the offering's capability map must
    #: carry — one of ``run_slice._LANE_CAPABILITIES``
    #: (``mcp``/``read_mcp``/``budget_capable``/``budget_watch``). The
    #: pick re-derives it per lane; the shadow rejects the lanes it
    #: never saw.
    required_capability: str | None = None
    consequence: str = "medium"
    privacy_class: str = "default"
    model: str | None = None
    work_class: str | None = None


@dataclass(frozen=True)
class Ledger:
    offerings: tuple[Offering, ...]
    accounts: Mapping[str, accounts.Account]
    pools: Mapping[str, Pacing]
    unavailable_transports: frozenset[str]
    now: datetime
    legacy_adapter: str | None = None
    #: The model the legacy ladder's rung 0 resolved to — a rank tie-break
    #: (:func:`decide`), so an otherwise-equal offering matching the lane the
    #: legacy path actually ran wins and ``compare`` agrees. ``None`` leaves
    #: the ranked order unchanged.
    legacy_model: str | None = None
    #: ``(model, adapter, entry) -> (calls, ok)`` over
    #: :data:`HEALTH_WINDOW_MIN` minutes of ``llm_call_log`` — the
    #: offering-level failure signal the rank demotion reads (td568209).
    #: ``entry`` is the provider entry (``features->>'account'`` —
    #: gr595548), so a sibling login route's failures can't pool into
    #: this offering's demotion; rows predating the stamp derive the
    #: same default :func:`_entry_default` uses. ``budget``-class rows
    #: are excluded (a spend-cap pause is not the offering's fault);
    #: gated rows count. Refreshed with the 15-second ledger entry,
    #: never per call.
    health: Mapping[tuple[str, str, str], tuple[int, int]] = field(default_factory=dict)
    #: ``model -> (capacity, free)`` summed over the ``resource_slots``
    #: ``llm:<model>`` rows this host's dispatch can acquire — its own
    #: row plus LAN-routable ``served_by`` candidates, so a remote
    #: loopback-only pool's spare capacity can't mask saturation of the
    #: reachable pool (td598045). Refreshed with the 15-second ledger
    #: entry, never per call.
    slots: Mapping[str, tuple[int, int]] = field(default_factory=dict)
    #: ``(task_kind, served-model | None) -> offered concurrency`` in
    #: slot-equivalents over :data:`RATE_WINDOW_MIN` minutes of
    #: ``llm_call_log`` — arrivals × mean served duration / window
    #: (Little's law). A ``model`` key reads the kind's own durations on
    #: that local pool's lane; the ``None`` key is the kind-level
    #: estimate (its local-lane mean, else every ungated row's mean), so
    #: fast cloud calls can't understate the demand a slower local
    #: offering would absorb (td598045). A kind whose demand meets a
    #: local offering's ceiling can't be absorbed there, so the offering
    #: sorts after the next rung *before* the call, not after a refusal
    #: (gr576274).
    rates: Mapping[tuple[str, str | None], float] = field(default_factory=dict)
    #: ``pool key -> Pool`` — the raw ``external_rate_limits`` rows behind
    #: :attr:`pools` (reset rule, source, ``reported_at``, ``stale`` kept),
    #: so :func:`precis.load.availability.evaluate_pools` can judge
    #: freshness and urgency (me8892398). Empty = no urgency: ranking is
    #: what it was before the availability evaluator existed.
    raw_pools: Mapping[str, Pool] = field(default_factory=dict)
    #: The display overlay (``config:model-availability``): per-offering
    #: pool wiring (:func:`resolve_pool_keys`) and the actual model vendor
    #: (:func:`actual_vendor`). ``None`` when missing or failed closed.
    overlay: DisplayOverlay | None = None


@dataclass(frozen=True)
class Ranked:
    offering: Offering
    band: str
    capacity_class: str
    pool_state: str
    reason: str
    #: The binding pool window's availability telemetry
    #: (:func:`availability_telemetry`); ``None`` without raw pools.
    availability: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class Rejected:
    offering_key: str
    filter: str
    reason: str


#: Capability rank by tier value — SMALL < MEDIUM < BIG < FRONTIER — for the
#: tier-floor capability filter in :func:`_rejection`. A tier string absent
#: here (a Requirement field type can't produce one, but a hand-built one
#: could) reads as no demand floor: nothing is rejected on it.
_TIER_ORDER = {
    tier.value: rank
    for rank, tier in enumerate((Tier.SMALL, Tier.MEDIUM, Tier.BIG, Tier.FRONTIER))
}

_TIER_UNSET = "tier floor unset"
_TIER_BELOW = "offering tier below demanded tier floor"
#: The tier-floor rejection reasons: an offering rejected for one of these
#: is outside the demanded tier, not a candidate that lost (the ``/preview``
#: view counts these instead of listing them).
TIER_REJECTIONS = frozenset({_TIER_UNSET, _TIER_BELOW})

#: The health guard's window and sample floor (td568209): an offering
#: whose ``llm_call_log`` rows over the window show at least this many
#: calls and zero successes sorts after every healthy one.
HEALTH_WINDOW_MIN = 30
HEALTH_MIN_CALLS = 20

#: The kind-rate window (gr576274): long enough to estimate a mean served
#: duration from, short enough that a rate flip shows within a couple of
#: ledger rebuilds. Rides the same 15 s cache entry, never per call.
RATE_WINDOW_MIN = 15


#: The provider-entry name an adapter's rows fall back to when the row
#: or offering names none — the same mapping
#: :func:`~precis.utils.llm.router.rung_account` applies to a rung with
#: no ``bare``/``profile`` qualifier, so a pre-stamp ``llm_call_log``
#: row and a no-account offering read the same bucket (gr595548). A
#: bare-``claude`` rung is the one entry this can't recover: before the
#: stamp its rows were indistinguishable from the OAuth lane's, and
#: they keep pooling there for the window they survive in.
_ENTRY_DEFAULTS = {
    Transport.CLAUDE_P.value: "claude-sub",
    Transport.CLAUDE_AGENT.value: "claude-sub",
    Transport.CODEX_EXEC.value: "codex",
    Transport.LOCAL.value: "local",
}


def _entry_default(adapter: str) -> str:
    """The provider entry an adapter defaults to — the ``metered`` lane
    for hosted transports, its own login route otherwise (gr595548)."""
    return _ENTRY_DEFAULTS.get(adapter, "metered")


def _unhealthy_calls(o: Offering, ledger: Ledger) -> int:
    """Calls behind an all-failing offering's demotion, ``0`` when it
    ranks normally — below the sample floor, or one success seen. The
    health key is the offering's provider entry, not the whole adapter:
    failures on a sibling login route (``anthropic-api`` vs
    ``claude-sub``) don't demote this one (gr595548). The entry is
    what the dispatch would stamp — :func:`rung_account` over the rung
    :func:`rung_for` builds from this offering (a ``claude`` account
    named ``anthropic-api`` rides ``--bare``; an ``openai_compat``
    account's entry is its ``profile`` name)."""
    from precis.utils.llm.router import rung_account

    rung = rung_for(o, ledger.accounts)
    entry = rung_account(rung) if rung is not None else _entry_default(o.adapter)
    calls, ok = ledger.health.get((o.model, o.adapter, entry), (0, 0))
    return calls if calls >= HEALTH_MIN_CALLS and ok == 0 else 0


def _local_overload(o: Offering, ledger: Ledger, kind: str | None) -> str | None:
    """The demotion reason for a saturated local rung, ``None`` when it
    ranks normally (gr576274). Two signals, both scoped to what this
    host can reach (td598045): the acquirable pool's live ``free``
    count is spent — the pool is saturated *now* — or the deciding
    kind's offered load meets or exceeds the pool's ceiling, so its
    calls would queue past the slot wait and the next rung should win
    *before* the call, not after a refusal. The load's holding time
    reads the kind's durations on this pool's own lane, falling back to
    the kind-level estimate when the pool has no observed rows. A local
    operating point with no ``llm:<model>`` pool row has no ceiling to
    read and keeps its rank."""
    if o.billing != "local":
        return None
    capacity, free = ledger.slots.get(o.model, (0, 0))
    if capacity <= 0:
        return None
    if free <= 0:
        return f"saturated: 0 of {capacity} local slots free"
    key = kind or ""
    load = ledger.rates.get((key, o.model), ledger.rates.get((key, None), 0.0))
    if load >= capacity:
        return f"over-ceiling: {kind} at {load:.1f} of {capacity} local slots"
    return None


#: Fields a logged decision keeps per offering — identity, lane and price.
#: The full dataclass (capability map, pool keys, window) made one
#: /decisions row ~6.7 KB; this subset covers every consumer.
_OFFERING_LOG_FIELDS = (
    "key",
    "model",
    "adapter",
    "account",
    "lane",
    "billing",
    "price_in",
    "price_out",
)


def compact_offering(o: Offering) -> dict[str, Any]:
    """The log form of an offering (:data:`_OFFERING_LOG_FIELDS` only)."""
    return {k: getattr(o, k) for k in _OFFERING_LOG_FIELDS}


def _json(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, Mapping):
        return {str(k): _json(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


@dataclass(frozen=True)
class Decision:
    mode: str
    chosen: Offering | None
    pinned: bool
    ranked: tuple[Ranked, ...]
    rejected: tuple[Rejected, ...]
    rejected_counts: Mapping[str, int]
    pools: Mapping[str, str]
    recipe: Any
    requirement: Requirement
    classifier: str = "none"
    fallback_model: str | None = None
    reason: str = "ranked"

    def explain(self) -> dict[str, Any]:
        """Bounded JSON-safe evidence; totals retain every rejection."""
        result = asdict(self)
        result["chosen"] = (
            compact_offering(self.chosen) if self.chosen is not None else None
        )
        result["ranked"] = [
            {
                **compact_offering(r.offering),
                "band": r.band,
                "capacity_class": r.capacity_class,
                "pool_state": r.pool_state,
                "reason": r.reason,
                **({"availability": r.availability} if r.availability else {}),
            }
            for r in self.ranked[:5]
        ]
        result["rejected"] = [asdict(r) for r in self.rejected[:10]]
        chosen = next(
            (
                r.availability
                for r in self.ranked
                if self.chosen is not None
                and r.offering.key == self.chosen.key
                and r.availability
            ),
            None,
        )
        if chosen is not None:
            result["availability"] = chosen
        return dict(_json(result))


def requirement_for(req: LlmRequest) -> Requirement:
    """Derive demand from request text and declared recipe, without a judge."""
    from precis.utils.llm.router import _content_text

    recipe = recipes.lookup(req.source)
    declared = recipe.requirement if recipe else {}
    chars = len(req.prompt or "") + sum(
        len(_content_text(m.get("content", ""))) for m in req.messages or []
    )
    return Requirement(
        tier_floor=req.tier,
        axis=declared.get("axis"),
        min_ordinal=int(declared.get("min_ordinal", 1)),
        max_input=admit.estimate_tokens(chars),
        needs_tools=req.tools_needed,
        needs_structured=False,
        transport="local" if req.placement == "local" else None,
    )


def overlay_entry(
    o: Offering, overlay: DisplayOverlay | None
) -> OfferingOverlay | None:
    """The overlay row for ``o``: its exact offering key, else the one row
    naming the same model on the same account (a catalog key may carry a
    variant the overlay leaves out, or the reverse)."""
    if overlay is None or overlay.error:
        return None
    for entry in overlay.offerings:
        if entry.key == o.key:
            return entry
    account = o.account or "none"
    same = [
        e
        for e in overlay.offerings
        if e.model == o.model
        and o.model
        and e.key.split("@", 1)[1].split("/")[1:2] == [account]
    ]
    return same[0] if len(same) == 1 else None


def resolve_pool_keys(o: Offering, overlay: DisplayOverlay | None) -> tuple[str, ...]:
    """The pool keys ``o`` draws on.

    An overlay row naming pools wins for the ``llm:`` keys — an AGY
    account's Gemini models draw on ``llm:agy:gemini5h``/``geminiweekly``
    and its Claude models on ``llm:agy:3p5h``/``3pweekly``, never on the
    whole account's four buckets. Synthetic non-``llm:`` keys the caller
    attached (``lane:<name>:cap``) always stay. No row: ``o.pool_keys``.
    Idempotent, so a caller may resolve before handing offerings over."""
    entry = overlay_entry(o, overlay)
    if entry is None or not entry.pools:
        return o.pool_keys
    synthetic = tuple(k for k in o.pool_keys if not k.startswith("llm:"))
    return tuple(entry.pools) + synthetic


#: Vendor names as the lane table and the overlay's ``vendor_class`` spell
#: them, folded to one actual-vendor name (me8891702).
_VENDOR_ALIASES = {"claude": "anthropic", "gemini": "google"}
#: Model-name prefixes that name the actual vendor whatever program runs it.
_MODEL_VENDORS = (
    ("claude-", "anthropic"),
    ("gemini-", "google"),
    ("gpt-", "openai"),
)


def _canon_vendor(name: str) -> str:
    name = name.strip().lower()
    return _VENDOR_ALIASES.get(name, name)


def actual_vendor(o: Offering, overlay: DisplayOverlay | None = None) -> str:
    """The model vendor behind ``o``, independent of the program that
    invokes it (me8891702): an AGY lane running Claude is ``anthropic``.
    The overlay's ``vendor_class`` wins, then the model-name prefix, then
    the lane/offering ``provider``."""
    entry = overlay_entry(o, overlay)
    if entry is not None and entry.vendor_class:
        return _canon_vendor(entry.vendor_class)
    model = o.model.lower()
    for prefix, vendor in _MODEL_VENDORS:
        if model.startswith(prefix):
            return vendor
    return _canon_vendor(o.provider)


def _availability(o: Offering, ledger: Ledger) -> availability.PoolsAvailability | None:
    """The offering's ``llm:`` windows judged by the shared evaluator;
    ``None`` without raw pools for them (or on a malformed row — the
    pacing gate still holds)."""
    if not ledger.raw_pools:
        return None
    keys = [k for k in resolve_pool_keys(o, ledger.overlay) if k.startswith("llm:")]
    if not any(k in ledger.raw_pools for k in keys):
        return None
    try:
        return availability.evaluate_pools(keys, ledger.raw_pools, ledger.now)
    except Exception:
        log.debug("decide: availability of %s unreadable", o.key, exc_info=True)
        return None


def availability_telemetry(
    bound: availability.PoolsAvailability | None,
) -> dict[str, Any] | None:
    """The binding window's telemetry an explanation carries."""
    if bound is None:
        return None
    b = bound.binding
    return {
        "admission": bound.admission,
        "advice": bound.advice,
        "binding_pool": b.pool_key if b else None,
        "binding_urgency": round(b.urgency, 4)
        if b is not None and b.urgency is not None
        else None,
        "binding_freshness": b.freshness if b else "unknown",
        "binding_credits_pct": b.credits_remaining_pct if b else None,
        "binding_time_pct": b.time_remaining_pct if b else None,
        "missing_pools": list(bound.missing),
    }


def _urgency(bound: availability.PoolsAvailability | None) -> float:
    """The rank tie-break: the binding window's urgency when the offering
    is open and that window fresh, else ``0.0`` — a stale, idle, reset or
    unknown figure never outranks a fresh "use quickly" one."""
    if bound is None or bound.admission != "open" or bound.binding is None:
        return 0.0
    b = bound.binding
    if b.freshness != "fresh" or b.urgency is None or (bound.missing and b.urgency > 0):
        return 0.0
    return b.urgency


_STATE_ORDER = {"unknown": 0, "behind": 1, "on-pace": 2, "ahead": 3, "exhausted": 4}


def _pool_state(o: Offering, ledger: Ledger) -> tuple[str, float]:
    keys = resolve_pool_keys(o, ledger.overlay)
    pools = [ledger.pools[k] for k in keys if k in ledger.pools]
    states = [p.state for p in pools]
    bound = _availability(o, ledger)
    if bound is not None and bound.admission != "open":
        # The evaluator's gate reads the same pacing; it adds the nested
        # window rule (a short window dry inside a longer one: throttled).
        states.append("ahead" if bound.admission == "held-bg" else "exhausted")
    state = max(states, key=lambda s: _STATE_ORDER.get(s, 0), default="unknown")
    deficit = min(
        (1 - p.fraction for p in pools if p.fraction is not None), default=0.0
    )
    return state, deficit


def _rejection(
    o: Offering, req: LlmRequest | SliceRequest, r: Requirement, ledger: Ledger
) -> tuple[str, str] | None:
    account = ledger.accounts.get(o.account or "")
    if not o.enabled or (account is not None and not account.enabled):
        return "entitlement", "offering or account disabled"
    if o.billing == "subscription" and account is None:
        return "entitlement", "subscription account missing"
    if account is not None:
        model = account.entitlement.get("models", {}).get(o.model, {})
        if isinstance(model, dict) and model.get("allowed") is False:
            return "entitlement", "model not allowed by account"
    if isinstance(req, SliceRequest):
        # The lane pick's own constraints (td572552 S4b) — the review
        # rule's vendor exclusion, the task-class fit, a write-MCP
        # requirement, a code-gate class — reject the offerings the pick
        # never saw, so ``rejected`` records why each lane was out.
        excluded = req.exclude_vendor
        if isinstance(excluded, str):
            excluded = (excluded,) if excluded else ()
        # The actual model vendor, not the program (me8891702): excluding
        # ``anthropic`` drops Claude on claude-sub and on AGY alike.
        vendor = actual_vendor(o, ledger.overlay)
        hit = next((v for v in excluded or () if _canon_vendor(v) == vendor), None)
        if hit is not None:
            return "capability", f"vendor {hit} excluded by request"
        kind = req.task_kind or ""
        if kind and not (
            o.capability.get("task:*") or o.capability.get(f"task:{kind}")
        ):
            return "capability", f"lane takes no {kind} work"
        if req.needs_mcp and not o.capability.get("mcp"):
            return "capability", "lane offers no write MCP"
        if req.required_capability and not o.capability.get(req.required_capability):
            return "capability", f"lane offers no {req.required_capability}"
        if req.code_only and not (
            o.capability.get("task:*") or o.capability.get("task:code")
        ):
            return "capability", "lane runs no code gate"
    # ``live`` is the heartbeat view of the ``served_by`` host label — an
    # accounting key the heartbeat probe need not cover (the label may name
    # no heartbeat-writing machine). The acquirable ``llm:<model>`` pool in
    # ``ledger.slots`` — the same reachability ``local_serving.acquire``
    # reserves on — is the dispatcher's own liveness proof; a heartbeat
    # miss alone cannot retire it (gr622036: a live local lane read "not
    # live" on every shadow call — 0% agreement over 6,797 claim.verify
    # calls — while dispatch reserved it fine).
    if (
        o.billing == "local"
        and o.live is not True
        and ledger.slots.get(o.model, (0, 0))[0] <= 0
    ):
        return "entitlement", "local slot is not live"
    if req.privacy_class == "local-only" and o.locality != "local":
        return "privacy", "local-only demand requires local offering"
    if (
        account is not None
        and req.privacy_class != "default"
        and account.privacy.get("training_use") != "no"
    ):
        return "privacy", "account may train on prompts or has no stance recorded"
    if r.transport == "local" and o.locality != "local":
        return "privacy", "local placement requires local offering"
    if (
        r.max_input is not None
        and o.window is not None
        and not admit.admit(r.max_input, o.window).fits
    ):
        return "capability", "input exceeds offering window"
    if r.needs_tools and o.tools is False:
        return "capability", "tools unsupported"
    if r.needs_structured and o.structured is False:
        return "capability", "structured output unsupported"
    demand = _TIER_ORDER.get(r.tier_floor, 0)
    if o.tier_floor is None:
        if demand > 0:
            return "capability", _TIER_UNSET
    elif (_TIER_ORDER.get(o.tier_floor) or 0) < demand:
        return "capability", _TIER_BELOW
    ordinal = o.capability.get(r.axis, 0) if r.axis else 0
    if ordinal and ordinal < r.min_ordinal - 1:
        return "capability", "axis ordinal below marginal"
    if ordinal == r.min_ordinal - 1 and ordinal and req.consequence != "low":
        return "capability", "marginal requires low consequence"
    if o.adapter in ledger.unavailable_transports:
        return "availability", "transport unavailable"
    # gr8888343: the one "lane out until T" fact. A live pool park reads
    # ``exhausted`` through ``accounts.pacing`` below; the account's lane
    # (health) park, which no pool carries, is read here.
    parked = lane_out.health_reason(account) if account is not None else None
    if parked is not None:
        return "availability", f"account lane parked ({parked})"
    state, _ = _pool_state(o, ledger)
    if state == "exhausted":
        bound = _availability(o, ledger)
        if bound is not None and bound.admission == "throttled" and bound.binding:
            return "availability", f"pool throttled ({bound.binding.pool_key})"
        return "availability", "pool exhausted"
    if (
        state == "ahead"
        and resolve_work_class(getattr(req, "work_class", None)).value == "background"
    ):
        return "availability", "pool ahead for background work"
    return None


def decide(
    request: LlmRequest | SliceRequest,
    requirement: Requirement,
    ledger: Ledger,
    mode: str,
) -> Decision:
    """Filter and rank offerings, retaining the free ranking beside a pin."""
    kind = getattr(request, "task_kind", None)
    ranked: list[Ranked] = []
    rejected: list[Rejected] = []
    for o in ledger.offerings:
        try:
            failure = _rejection(o, request, requirement, ledger)
            ordinal = o.capability.get(requirement.axis, 0) if requirement.axis else 0
            if not isinstance(ordinal, int):
                raise ValueError("capability ordinal must be an integer")
            if o.price_in is not None and not isinstance(o.price_in, (float, int)):
                raise ValueError("price must be numeric")
        except Exception:
            log.debug(
                "decide: malformed offering %s skipped",
                getattr(o, "key", "unknown"),
                exc_info=True,
            )
            continue
        if failure:
            rejected.append(Rejected(o.key, *failure))
            continue
        band = (
            "unknown"
            if not ordinal
            else "strong"
            if ordinal >= requirement.min_ordinal + 2
            else "adequate"
            if ordinal >= requirement.min_ordinal
            else "marginal"
        )
        state, _ = _pool_state(o, ledger)
        sick = _unhealthy_calls(o, ledger)
        overload = _local_overload(o, ledger, kind)
        bound = _availability(o, ledger)
        ranked.append(
            Ranked(
                o,
                band,
                o.capacity_class,
                state,
                f"{band}; {o.billing}; {state}"
                + (f"; {bound.advice}" if bound is not None and bound.advice else "")
                + (
                    f"; unhealthy: 0 of {sick} calls ok in {HEALTH_WINDOW_MIN} min"
                    if sick
                    else ""
                )
                + (f"; {overload}" if overload else ""),
                availability_telemetry(bound),
            )
        )
    if any(r.band in {"strong", "adequate"} for r in ranked):
        for r in ranked:
            if r.band == "marginal":
                rejected.append(
                    Rejected(
                        r.offering.key, "capability", "adequate alternative survives"
                    )
                )
        ranked = [r for r in ranked if r.band != "marginal"]

    def rank(r: Ranked) -> tuple[int, int, int, float, float, float, int, str]:
        o = r.offering
        state, deficit = _pool_state(o, ledger)
        capacity = (
            0
            if o.billing == "free" and state == "behind"
            else 1
            if o.billing == "local"
            else 2
            if o.billing == "subscription" and state != "ahead"
            else 3
            if o.billing == "subscription"
            else 4
        )
        # A dead-even pick (band, capacity class, deficit, price) lands on
        # the lane the legacy ladder actually ran — shadow telemetry then
        # measures real disagreement, not an alphabetical coin flip.
        legacy_match = (
            0
            if (
                ledger.legacy_model is not None
                and ledger.legacy_adapter is not None
                and o.model == ledger.legacy_model
                and _ADAPTER_FAMILY.get(o.adapter, o.adapter)
                == _ADAPTER_FAMILY.get(ledger.legacy_adapter, ledger.legacy_adapter)
            )
            else 1
        )
        return (
            1
            if _unhealthy_calls(o, ledger)
            or _local_overload(o, ledger, kind) is not None
            else 0,
            {"strong": 0, "adequate": 1, "unknown": 2, "marginal": 3}[r.band],
            capacity,
            # Urgency only breaks ties inside one band and capacity class,
            # after every gate (me8892398): higher fresh urgency first.
            -_urgency(_availability(o, ledger)),
            -deficit if capacity in {0, 2} else 0,
            o.price_in if o.price_in is not None else math.inf,
            legacy_match,
            o.key,
        )

    ranked.sort(key=rank)
    pin = getattr(request, "model", None)
    chosen = ranked[0].offering if ranked else None
    if pin:
        candidates = [o for o in ledger.offerings if o.model == pin]
        candidates.sort(key=lambda o: (o.adapter != ledger.legacy_adapter, o.key))
        chosen = (
            candidates[0]
            if candidates
            else Offering(f"{pin}@pinned/none", pin, adapter="pinned")
        )
    return Decision(
        mode,
        chosen,
        bool(pin),
        tuple(ranked),
        tuple(rejected),
        dict(Counter(r.filter for r in rejected)),
        {k: p.state for k, p in ledger.pools.items()},
        getattr(request, "task_kind", None),
        requirement,
        fallback_model=router.resolve_model(requirement.tier_floor)
        if chosen is None
        else None,
        reason="pinned"
        if pin
        else "ranked"
        if chosen
        else "no offering survives; using tier floor",
    )


def offering_key(
    model: str, adapter: str, account: str | None, variant: str | None = None
) -> str:
    """The one offering identity — ``model@adapter/account-or-none[/variant]``
    — shared by the catalog builder and the legacy rung synthesis so a key
    means the same operating point on both sides of a comparison."""
    return f"{model}@{adapter}/{account or 'none'}" + (f"/{variant}" if variant else "")


def rung_key(rung: Rung, model: str) -> str:
    """Stable offering identity for a legacy rung — the account half is
    :func:`~precis.utils.llm.router.rung_account`, the one provider-entry
    map the dispatch path also stamps on its route-log rows (gr595548)."""
    from precis.utils.llm.router import rung_account

    return offering_key(rung.model or model, rung.transport.value, rung_account(rung))


def rung_for(offering: Offering, accts: Mapping[str, accounts.Account]) -> Rung | None:
    """The dispatch rung for a chosen offering — the apply path's inverse
    of :func:`rung_key` (td568209).

    ``None`` when the offering's adapter names no :class:`Transport` —
    the caller falls back ``unresolved``. The ``anthropic-api`` account
    rides ``--bare`` (per-token billing, mirror of :func:`rung_key`); an
    ``openai_compat`` account offering carries its account's ``profile``;
    the label mirrors ``locality`` so
    :func:`~precis.utils.llm.router._rung_is_cloud` classifies the lane
    the offering described."""
    try:
        transport = Transport(offering.adapter)
    except ValueError:
        return None
    account = accts.get(offering.account or "")
    return Rung(
        transport,
        model=offering.model,
        label="local" if offering.locality == "local" else "cloud",
        bare=offering.account == "anthropic-api",
        profile=(
            account.profile
            if account is not None and account.adapter == "openai_compat"
            else None
        ),
    )


def legacy_decision(ladder: Sequence[Rung], model: str, ledger: Ledger) -> Decision:
    from precis.utils.llm.router import _rung_is_cloud

    ranked: list[Ranked] = []
    for rung in ladder:
        key = rung_key(rung, model)
        account = key.rsplit("/", 1)[1]
        rung_model = rung.model or model
        # The catalog key carries account-or-none and often a variant the rung
        # can't know — bind by (model, adapter), preferring the rung's own
        # account, so the legacy lane inherits the catalog price and flags.
        candidates = [
            o
            for o in ledger.offerings
            if o.model == rung_model and o.adapter == rung.transport.value
        ]
        o = next((c for c in candidates if c.account == account), None)
        if o is None and candidates:
            o = candidates[0]
        if o is None:
            local = not _rung_is_cloud(rung)
            pools = (
                ledger.accounts[account].pools
                if account in ledger.accounts
                else accounts.CLAUDE_SUB_POOLS
                if account == "claude-sub"
                else ()
            )
            o = Offering(
                key,
                rung_model,
                account=account,
                adapter=rung.transport.value,
                billing="local"
                if local
                else "subscription"
                if account in {"claude-sub", "codex"}
                else "metered",
                price_in=0.0 if local else None,
                price_out=0.0 if local else None,
                locality="local" if local else "cloud",
                pool_keys=pools,
            )
        ranked.append(
            Ranked(
                o, "unknown", o.capacity_class, _pool_state(o, ledger)[0], "legacy rung"
            )
        )
    return Decision(
        "legacy",
        ranked[0].offering if ranked else None,
        False,
        tuple(ranked),
        (),
        {},
        {k: p.state for k, p in ledger.pools.items()},
        None,
        Requirement(Tier.SMALL),
    )


#: Adapters that serve the same lane — a legacy claude_p rung and a shadow
#: claude_agent pick on the same model agree; the openai wires likewise.
_ADAPTER_FAMILY = {
    "claude_p": "claude",
    "claude_agent": "claude",
    "openai_compat": "openai",
    "openai_tools": "openai",
}


def compare(shadow: Decision, legacy: Decision) -> dict[str, Any]:
    def claude(d: Decision) -> bool:
        return bool(
            d.chosen
            and any(k.startswith("llm:claude-sub:") for k in d.chosen.pool_keys)
        )

    def lane(d: Decision) -> tuple[str, str, str | None] | None:
        # Account (and thus bare/profile, both derived from it in
        # rung_for) must match too — same model/adapter family on a
        # different account is a different thing to execute (e.g. the
        # legacy-sub account vs the chosen metered one), not a lane the
        # ladder already covers.
        if d.chosen is None:
            return None
        return (
            d.chosen.model,
            _ADAPTER_FAMILY.get(d.chosen.adapter, d.chosen.adapter),
            d.chosen.account,
        )

    return {
        "agree": bool(shadow.chosen and legacy.chosen and lane(shadow) == lane(legacy)),
        "claude_window": {"legacy": claude(legacy), "shadow": claude(shadow)},
    }


CLAIM_DEDUP_KIND = "claim.dedup"
EMBEDDING_MODE = "embedding"


def valid_mode(mode: str, *, exact_kind: str | None = None) -> bool:
    """Whether a mode is supported at the given configuration layer."""
    return mode in {"legacy", "shadow", "on"} or (
        mode == EMBEDDING_MODE and exact_kind == CLAIM_DEDUP_KIND
    )


_bad_modes: set[str] = set()

#: ``task kind -> (expiry_monotonic, mode)``. The memo stores the final
#: validated mode, so the default legacy hot path is one dict lookup —
#: no ``app_settings`` read per route() (gr572666; settings misses are
#: never cached, so ``precis.settings.get_str`` would query every call).
_mode_memo: dict[str, tuple[float, str]] = {}
_MODE_MEMO_TTL_S = 15.0


def reset_mode_cache() -> None:
    """Drop the per-kind mode memo (tests, and the decide-mode CLI write)."""
    _mode_memo.clear()


def mode_for(task_kind: str | None) -> str:
    """The decide mode for one task kind.

    Layered switches, first set value wins: the exact-kind row
    ``llm.decide.kind.<task_kind>``. Without an exact override,
    ``claim.dedup`` defaults to ``embedding``. Other kinds read the prefix row
    ``llm.decide.<prefix>`` (the segment before the first ``.``/``:``),
    then the global ``llm.decide.mode``, then ``PRECIS_LLM_DECIDE``, else
    ``legacy``. An invalid value at the winning layer fails safe to
    legacy — it does not fall through to the next layer."""
    from precis.utils.llm import live_config

    kind = task_kind or "unknown"
    stamp = time.monotonic()
    hit = _mode_memo.get(kind)
    if hit is not None and hit[0] > stamp:
        return hit[1]
    mode = live_config.decide_kind_override(kind)
    exact_kind = kind if mode is not None else None
    if mode is None and kind == CLAIM_DEDUP_KIND:
        mode = EMBEDDING_MODE
        exact_kind = kind
    if mode is None:
        prefix = re.split(r"[.:]", kind, maxsplit=1)[0]
        mode = live_config.decide_override(prefix)
    if mode is None:
        mode = live_config.decide_default()
    if mode is None:
        mode = (os.environ.get("PRECIS_LLM_DECIDE") or "").strip() or None
    if mode is None:
        mode = "legacy"
    if not valid_mode(mode, exact_kind=exact_kind):
        if mode not in _bad_modes:
            _bad_modes.add(mode)
            log.warning("invalid llm.decide mode %r; using legacy", mode)
        mode = "legacy"
    _mode_memo[kind] = (stamp + _MODE_MEMO_TTL_S, mode)
    return mode


#: ``id(store) -> (stamp, accounts, pools, offerings, health, slots, rates)``.
#: Offerings, the llm_call_log health/rate windows and the resource_slots
#: pool read ride the same 15 s entry as the account/pool snapshot — a
#: rebuild is the only time the catalog is walked, a heartbeat is probed
#: or a table is grouped; per call stays a dict lookup plus a pure
#: :func:`accounts.pacing` per pool.
_ledger_cache: dict[
    int,
    tuple[
        float,
        list[accounts.Account],
        list[accounts.Pool],
        tuple[Offering, ...],
        dict[tuple[str, str, str], tuple[int, int]],
        dict[str, tuple[int, int]],
        dict[tuple[str, str | None], float],
        DisplayOverlay | None,
    ],
] = {}
_loader_error_at = -math.inf

#: Transports that ride a subscription credential — an offering on one of
#: these with no explicit ``billing`` is a subscription operating point,
#: never the metered default (prod cards carry no billing key, td568207).
_SUBSCRIPTION_ADAPTERS = frozenset({"claude_p", "claude_agent", "codex_exec"})

#: Adapter a subscription offering's account lookup uses when it differs
#: from the wire adapter — claude_agent runs on the claude_p credential.
_ACCOUNT_ADAPTER = {"claude_agent": "claude_p"}


def _account_offerings(
    accts: list[accounts.Account], catalog: Mapping[str, dict[str, Any]]
) -> tuple[Offering, ...]:
    """One offering per model on each enabled ``openai_compat`` account
    that names a profile — the metered/free side of the owner door
    (td573668).

    Price: the account's ``entitlement.models.<id>`` price wins; absent an
    entry, the card's ``facts_openrouter`` price — ``0``/``0`` reads
    ``free`` under the same rule the catalog loop uses, while an unknown
    price stays ``metered`` and unpriced (a ``free`` plan never implies
    free). Window, tier floor and capability come from the model's card
    when one exists, expressed exactly as the catalog loop does.
    """
    offerings: list[Offering] = []
    for acct in accts:
        if not acct.enabled or acct.adapter != "openai_compat" or not acct.profile:
            continue
        ent_models = (acct.entitlement or {}).get("models") or {}
        for model in acct.models:
            try:
                entry = ent_models.get(model)
                if isinstance(entry, dict) and entry.get("allowed") is False:
                    continue
                price_in = price_out = None
                meta = catalog.get(model) or {}
                if (
                    isinstance(entry, dict)
                    and entry.get("price_in") is not None
                    and entry.get("price_out") is not None
                ):
                    price_in = float(entry["price_in"])
                    price_out = float(entry["price_out"])
                elif meta:
                    facts = meta.get("facts_openrouter") or {}
                    if (
                        facts.get("price_in") is not None
                        and facts.get("price_out") is not None
                    ):
                        price_in = float(facts["price_in"])
                        price_out = float(facts["price_out"])
                billing = "free" if price_in == 0 and price_out == 0 else "metered"
                floor_tier = policy._tier_of(meta)
                offerings.append(
                    Offering(
                        offering_key(model, "openai_compat", acct.name),
                        model,
                        acct.vendor,
                        acct.name,
                        "openai_compat",
                        None,
                        billing,
                        billing,
                        price_in,
                        price_out,
                        "cloud",
                        admit.window_for(meta, "openai_compat") if meta else None,
                        None,
                        None,
                        None,
                        acct.pools,
                        capability={
                            axis: policy._axis_ordinal(meta, axis)
                            for axis in set(meta.get("capability") or {})
                        },
                        tier_floor=floor_tier.value if floor_tier else None,
                    )
                )
            except Exception:
                log.debug(
                    "decide: malformed account offering %s/%s skipped",
                    acct.name,
                    model,
                    exc_info=True,
                )
    return tuple(offerings)


def _build_offerings(
    store: Store, accts: list[accounts.Account]
) -> tuple[Offering, ...]:
    """Catalog cards → offerings; host heartbeats only for a card that
    carries a local operating point. Enabled ``openai_compat`` accounts
    append one offering per model (:func:`_account_offerings`)."""
    offerings: list[Offering] = []
    catalog = admit._catalog(store)
    for model, meta in catalog.items():
        try:
            if not policy._runnable(meta):
                continue
            curated = meta.get("offerings") or []
            endpoints = meta.get("endpoints") or []
            entries = curated or endpoints or [meta.get("facts_openrouter") or {}]
            live_hosts = (
                policy._live_served_hosts(store, meta)
                if any(
                    isinstance(e, dict) and policy._is_local_offering(e)
                    for e in entries
                )
                else frozenset()
            )
            floor_tier = policy._tier_of(meta)
            for entry in entries:
                adapter = str(entry.get("transport") or "openai_compat")
                local = policy._is_local_offering(entry)
                billing = (
                    "local"
                    if local
                    else str(entry["billing"])
                    if entry.get("billing") is not None
                    else "subscription"
                    if adapter in _SUBSCRIPTION_ADAPTERS
                    else "metered"
                )
                account = None
                if billing == "subscription":
                    account_adapter = _ACCOUNT_ADAPTER.get(adapter, adapter)
                    account = (
                        next(
                            (
                                a
                                for a in accts
                                if a.enabled and a.adapter == account_adapter
                            ),
                            None,
                        )
                        or next((a for a in accts if model in a.models), None)
                        or next(
                            (a for a in accts if a.adapter == account_adapter),
                            None,
                        )
                    )
                price_in = (
                    float(entry["price_in"])
                    if entry.get("price_in") is not None
                    else None
                )
                price_out = (
                    float(entry["price_out"])
                    if entry.get("price_out") is not None
                    else None
                )
                # A local operating point spends no dollars: absent a card
                # price it books at 0 so projected cost and the metered sort
                # both see the real number. Subscription stays unpriced.
                if billing == "local":
                    if price_in is None:
                        price_in = 0.0
                    if price_out is None:
                        price_out = 0.0
                if billing == "metered" and price_in == 0 and price_out == 0:
                    billing = "free"
                variant = (
                    str(entry.get("effort") or "")
                    or (
                        "/".join(
                            str(entry[k]) for k in ("provider", "quant") if entry.get(k)
                        )
                        if not curated
                        else ""
                    )
                    or None
                )
                account_name = account.name if account else "local" if local else None
                key = offering_key(model, adapter, account_name, variant)
                params = entry.get("supported_parameters")
                tools_params = params
                if tools_params is None and entry.get("tools") is None:
                    tools_params = (meta.get("facts_openrouter") or {}).get(
                        "supported_parameters"
                    )
                capabilities = {
                    axis: policy._axis_ordinal(meta, axis, entry)
                    for axis in set(meta.get("capability") or {})
                    | set(entry.get("capability") or {})
                }
                offerings.append(
                    Offering(
                        key,
                        model,
                        str(entry.get("provider") or entry.get("endpoint") or ""),
                        account_name,
                        adapter,
                        variant,
                        billing,
                        billing,
                        price_in,
                        price_out,
                        "local" if local else "cloud",
                        int(entry["max_input"])
                        if entry.get("max_input")
                        else admit.window_for(meta, adapter),
                        entry.get("tools")
                        if tools_params is None
                        else "tools" in tools_params,
                        entry.get("structured")
                        if params is None
                        else bool(
                            {"structured_outputs", "response_format"} & set(params)
                        ),
                        policy._offering_live(entry, meta, live_hosts)
                        if local
                        else None,
                        account.pools if account else (),
                        capability=capabilities,
                        tier_floor=floor_tier.value if floor_tier else None,
                    )
                )
        except Exception:
            log.debug("decide: malformed catalog card %s skipped", model, exc_info=True)
    return tuple(offerings) + _account_offerings(accts, catalog)


def _health_from_store(store: Store) -> dict[tuple[str, str, str], tuple[int, int]]:
    """``(model, transport, entry) -> (calls, ok)`` over
    :data:`HEALTH_WINDOW_MIN` minutes of ``llm_call_log`` — the
    offering-level failure signal the rank demotion reads (td568209;
    the router keeps no in-memory signal, and the window query rides
    the 15 s ledger entry so it never runs per call). ``entry`` is the
    stamped provider entry (``features->>'account'``, gr595548);
    pre-stamp rows fall back to :func:`_entry_default`'s mapping so the
    window's mixed old/new rows still bucket consistently.
    ``budget``-class rows are excluded — a spend-cap pause is not
    an offering fault; gated rows count (a refused rung IS the observed
    fault). A failed read yields an empty mapping, never an exception."""
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT model, transport, "
                "COALESCE("
                "features->>'account', "
                "CASE transport "
                "WHEN 'claude_p' THEN 'claude-sub' "
                "WHEN 'claude_agent' THEN 'claude-sub' "
                "WHEN 'codex_exec' THEN 'codex' "
                "WHEN 'local' THEN 'local' "
                "ELSE 'metered' END), "
                "count(*), "
                "count(*) FILTER (WHERE NOT errored) FROM llm_call_log "
                f"WHERE ts > now() - interval '{HEALTH_WINDOW_MIN} minutes' "
                "AND reason_class IS DISTINCT FROM 'budget' GROUP BY 1, 2, 3"
            ).fetchall()
    except Exception:
        log.debug("decide: health read failed", exc_info=True)
        return {}
    return {
        (str(model), str(transport), str(entry)): (int(calls), int(ok))
        for model, transport, entry, calls, ok in rows
        if model is not None and transport is not None
    }


def _slots_from_store(store: Store) -> dict[str, tuple[int, int]]:
    """``model -> (capacity, free)`` summed over the acquirable
    ``llm:<model>`` ``resource_slots`` rows — the serving pool's live
    ceiling and headroom the rank demotion reads (gr576274). The sum is
    restricted to hosts dispatch can actually reserve on — this host's
    own row plus the LAN-routable ``served_by`` candidates
    :func:`~precis.utils.llm.local_serving.acquire` tries
    (:func:`~precis.utils.llm.local_serving._remote_served`): a remote
    row behind a loopback-only or absent endpoint is unreachable from
    here, so its spare capacity must not mask saturation of the
    reachable pool (td598045). Rides the 15 s ledger entry, never per
    call; a failed read yields an empty map — no ceiling is read, the
    pre-fix behaviour — never an exception."""
    try:
        local = local_serving._local_host()
        reachable = {
            resource: {host for host, _served in candidates}
            for resource, candidates in local_serving._remote_served(store).items()
        }
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT resource, host, capacity, free FROM resource_slots "
                "WHERE resource LIKE 'llm:%'"
            ).fetchall()
    except Exception:
        log.debug("decide: slot read failed", exc_info=True)
        return {}
    totals: dict[str, list[int]] = {}
    for resource, host, capacity, free in rows:
        if resource is None or host is None or capacity is None:
            continue
        if str(host) != local and str(host) not in reachable.get(str(resource), ()):
            continue
        pair = totals.setdefault(str(resource), [0, 0])
        pair[0] += int(capacity)
        pair[1] += int(free or 0)
    return {
        resource[4:]: (capacity, free) for resource, (capacity, free) in totals.items()
    }


def _rates_from_store(store: Store) -> dict[tuple[str, str | None], float]:
    """``(task_kind, served-model | None) -> offered concurrency``
    (slot-equivalents) over :data:`RATE_WINDOW_MIN` minutes of
    ``llm_call_log``: the kind's window arrivals × mean *served*
    duration / window — Little's law, the demand a local pool must
    absorb for that kind (gr576274). Holding time is per local pool: a
    ``model`` key averages the kind's ungated rows that landed on that
    model's local lane (``placement`` or ``transport`` ``'local'``), so
    fast cloud calls can't understate what a slot costs there and keep
    an over-capacity kind local (td598045). The ``None`` key is the
    kind-level fallback: the local-lane mean when the kind has any
    local rows, else every ungated row's mean — a floor on the real
    local hold when the pool has never served the kind. A gated row
    counts as an arrival but not toward a duration mean — its duration
    is slot wait, not serving. A kind whose rows all lack a measured
    duration proves no holding time and gets no row (the live ``free``
    signal still covers a pool it fills). A failed read yields an empty
    map, never an exception."""
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT features->>'task_kind', transport, model, placement, "
                "count(*), count(duration_ms) FILTER (WHERE "
                "features->>'gated' IS DISTINCT FROM 'true'), "
                "sum(duration_ms) FILTER (WHERE "
                "features->>'gated' IS DISTINCT FROM 'true') "
                "FROM llm_call_log "
                f"WHERE ts > now() - interval '{RATE_WINDOW_MIN} minutes' "
                "AND features->>'task_kind' IS NOT NULL GROUP BY 1, 2, 3, 4"
            ).fetchall()
    except Exception:
        log.debug("decide: rate read failed", exc_info=True)
        return {}
    arrivals: dict[str, int] = {}
    #: ``kind -> [ms, n]`` ungated durations — all lanes, then local lanes.
    any_served: dict[str, list[float]] = {}
    local_served: dict[str, list[float]] = {}
    #: ``(kind, served model) -> [ms, n]`` — a pool's own holding time.
    pool_served: dict[tuple[str, str], list[float]] = {}
    for kind, transport, model, placement, calls, served_n, served_ms in rows:
        if kind is None:
            continue
        k = str(kind)
        arrivals[k] = arrivals.get(k, 0) + int(calls)
        n = int(served_n or 0)
        if n <= 0 or served_ms is None:
            continue
        ms = float(served_ms)
        pair = any_served.setdefault(k, [0.0, 0.0])
        pair[0] += ms
        pair[1] += n
        if transport == "local" or placement == "local":
            pair = local_served.setdefault(k, [0.0, 0.0])
            pair[0] += ms
            pair[1] += n
            if model is not None:
                pair = pool_served.setdefault((k, str(model)), [0.0, 0.0])
                pair[0] += ms
                pair[1] += n
    window_ms = RATE_WINDOW_MIN * 60_000
    rates: dict[tuple[str, str | None], float] = {}
    for (kind, model), (ms_total, n_served) in pool_served.items():
        rates[(kind, model)] = arrivals[kind] * (ms_total / n_served) / window_ms
    for kind, calls in arrivals.items():
        served = local_served.get(kind) or any_served.get(kind)
        if served is not None:
            rates[(kind, None)] = calls * (served[0] / served[1]) / window_ms
    return rates


def _overlay_from_store(store: Store) -> DisplayOverlay | None:
    """The display overlay, ``None`` when missing, invalid or unreadable —
    routing then reads each offering's own pool keys (fail open)."""
    try:
        from precis.load.overlay_store import read_overlay

        overlay = read_overlay(store)
    except Exception:
        log.debug("decide: overlay read failed", exc_info=True)
        return None
    return None if overlay.error else overlay


def ledger_from_store(
    store: Store, *, now: datetime, unavailable_transports: frozenset[str] = frozenset()
) -> Ledger | None:
    """Load catalog operating points and a 15-second account/pool snapshot."""
    global _loader_error_at
    try:
        stamp = time.monotonic()
        cached = _ledger_cache.get(id(store))
        if cached is None or stamp - cached[0] >= 15:
            accts = accounts.list_accounts(store)
            pools = accounts.list_pools(store)
            cached = (
                stamp,
                accts,
                pools,
                _build_offerings(store, accts),
                _health_from_store(store),
                _slots_from_store(store),
                _rates_from_store(store),
                _overlay_from_store(store),
            )
            _ledger_cache[id(store)] = cached
        account_map = {a.name: a for a in cached[1]}
        pool_map = {p.provider: accounts.pacing(p, now) for p in cached[2]}
        return Ledger(
            cached[3],
            account_map,
            pool_map,
            unavailable_transports,
            now,
            health=cached[4],
            slots=cached[5],
            rates=cached[6],
            raw_pools={p.provider: p for p in cached[2]},
            overlay=cached[7],
        )
    except Exception:
        stamp = time.monotonic()
        if stamp - _loader_error_at >= 60:
            _loader_error_at = stamp
            log.debug("decide: ledger unavailable", exc_info=True)
        return None
