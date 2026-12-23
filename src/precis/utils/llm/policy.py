"""Requirements and catalog filters for the active dispatch decision."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from precis.utils.llm.router import Tier

if TYPE_CHECKING:
    from precis.store import Store


@dataclass(frozen=True, slots=True)
class Requirement:
    """What a task needs of a model — the vector the LLM infers (slice 5) and
    this policy consumes. ``tier_floor`` is both the budget band and the
    degrade target; the rest narrow the choice."""

    tier_floor: Tier
    axis: str | None = None
    min_ordinal: int = 1
    max_input: int | None = None
    needs_tools: bool = False
    needs_structured: bool = False
    transport: str | None = None


def _tier_of(meta: dict[str, Any]) -> Tier | None:
    tf = meta.get("tier_floor")
    if not tf:
        return None
    try:
        return Tier(tf)
    except ValueError:
        return None


def _axis_ordinal(
    meta: dict[str, Any],
    axis: str | None,
    endpoint: dict[str, Any] | None = None,
) -> int:
    """The model's ordinal on ``axis``. When an ``endpoint`` is given, its
    variant-scoped capability wins (a fp8 SWE-bench number the fp4 variant must
    not inherit — gripe 162624); the card-level ordinal is the coarse fallback."""
    if not axis:
        return 0
    if endpoint is not None:
        ev = (endpoint.get("capability") or {}).get(axis)
        if ev is not None:
            score = ev.get("score") if isinstance(ev, dict) else ev
            if score is not None:
                return int(score)
    v = (meta.get("capability") or {}).get(axis)
    if v is None:
        return 0
    score = v.get("score") if isinstance(v, dict) else v
    return int(score) if score is not None else 0


# Require a serving heartbeat within ten minutes.
_LIVE_SERVED_MINUTES = 10


def _served_hosts(meta: dict[str, Any]) -> set[str]:
    """Every host named by the card's ``served_by`` declarations (card-level +
    offering-nested, §6)."""
    out: set[str] = set()
    entries = list(meta.get("served_by") or [])
    for o in meta.get("offerings") or []:
        if isinstance(o, dict):
            entries += o.get("served_by") or []
    for e in entries:
        if isinstance(e, dict) and e.get("host"):
            out.add(str(e["host"]))
    return out


def _live_served_hosts(store: Store, meta: dict[str, Any]) -> frozenset[str]:
    """Which of a card's ``served_by`` hosts are live right now — a
    ``host_heartbeat`` row fresh within :data:`_LIVE_SERVED_MINUTES`. Empty on
    any lookup failure: a liveness miss must never break selection, and the
    "dark host" answer is the correct one anyway (the caller falls back to the
    cloud offering)."""
    hosts = _served_hosts(meta)
    if not hosts:
        return frozenset()
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT host FROM host_heartbeat WHERE host = ANY(%s) "
                "AND ts > now() - (%s || ' minutes')::interval",
                (sorted(hosts), str(_LIVE_SERVED_MINUTES)),
            ).fetchall()
    except Exception:  # pragma: no cover — a lookup failure reads as "dark"
        return frozenset()
    return frozenset(str(r[0]) for r in rows)


def _is_local_offering(o: dict[str, Any]) -> bool:
    """Mirrors ``llm_catalog._is_local_offering`` (kept inline so policy stays
    free of the catalog import chain): ``local`` transport or its own
    ``served_by``."""
    return o.get("transport") == "local" or bool(o.get("served_by"))


def _offering_live(
    o: dict[str, Any], meta: dict[str, Any], live_hosts: frozenset[str]
) -> bool:
    """A local offering whose serving host is live. The offering's own nested
    ``served_by`` hosts win; a ``local`` transport with none falls back to the
    card-level declaration; a bare local operating point (no hosts anywhere)
    counts as live — there is no host to check."""
    if not _is_local_offering(o):
        return False
    entries = o.get("served_by") or meta.get("served_by") or []
    hosts = [e.get("host") for e in entries if isinstance(e, dict) and e.get("host")]
    return not hosts or any(h in live_hosts for h in hosts)


def _runnable(meta: dict[str, Any]) -> bool:
    """Availability proxy: we know how to run it (a curated offering, a reconciled
    endpoint, or the top-level reconciled facts). A bare card with none is
    skipped."""
    return bool(
        meta.get("offerings") or meta.get("endpoints") or meta.get("facts_openrouter")
    )
