"""Reserve one run's complete hard floor on one host.

Service state, capacity, eligibility and live load arrive from the caller.
The step borrows the caller's transaction and the pass's slot lock order.
A refusal leaves no debit made by this call. An exception leaves any debit
for the caller's rollback.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from precis_jobrun import slots as ledger

from . import budget
from .claims import Admission

__all__ = ["NOTHING", "Demand", "Hold", "Probes", "Site", "admission", "reserve_floor"]

Units = dict[str, int]
Verdict = tuple[str | None, int | None]
_LIVE = frozenset({"mem_mb", "vram_mb"})


@dataclass(frozen=True, slots=True, kw_only=True)
class Demand:
    """Original declared metadata and the caller's effective resource counts."""

    meta: dict[str, Any]
    implicit: Units

    @property
    def structured(self) -> bool:
        """Return whether the run declares individual resource dimensions."""
        return isinstance(self.meta.get("footprint_req"), Mapping)


@dataclass(frozen=True, slots=True, kw_only=True)
class Site:
    """The reservation host as the caller observed it for this pass."""

    name: str
    offered: set[str]
    local: bool
    pressured: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class Probes:
    """Application callbacks, each called only where the original read ran."""

    predict: Callable[[Units], Units]
    affinity: Callable[[list[str]], bool]
    dark: Callable[[list[str]], bool]
    live: Callable[[Units], Verdict]
    confirm: Callable[[Units], bool] | None = None


@dataclass(frozen=True, slots=True)
class Hold:
    """An accepted admission and the receipt of any debit it made."""

    reserved: dict[str, Any] | None
    dropped: tuple[str, ...]
    needed: bool


NOTHING = Hold(None, (), False)


def admission(hold: Hold, structured: bool) -> Admission:
    """Express the shared receipt as the claim pass's take request."""
    if structured and hold.reserved is None:
        raise ValueError("A structured grant requires a reservation")
    if not hold.needed:
        return Admission()
    patch: dict[str, Any] = {}
    if hold.reserved is not None:
        patch["requires_dropped"] = None
    if hold.dropped:
        patch["requires_dropped"] = list(hold.dropped)
    return Admission(reserved=hold.reserved, data=patch or None, renewable=structured)


def reserve_floor(
    slots: ledger.SlotLocks, demand: Demand, site: Site, probes: Probes
) -> Hold | None:
    """Check support, then debit every reservable dimension or refuse."""
    declared = budget.declared(demand.meta)
    if declared is None:
        return None
    explicit = demand.meta.get("requires") or {}
    floor = budget.maximum(demand.implicit, declared, explicit)
    predicted = probes.predict(dict(floor))
    needed = budget.maximum(floor, predicted)
    if not _supported(demand, site, needed):
        return None
    if not needed:
        return NOTHING
    if site.pressured or not _served(floor, site.offered, probes.affinity):
        return None
    dropped = _dropped(floor, site.offered)
    if dropped and probes.dark(list(dropped)):
        return None
    units = budget.maximum(_reservable(floor, site.offered), predicted)
    if not units:
        return Hold(None, dropped, True)
    reserved = _debit(slots, site.name, units, probes)
    return None if reserved is None else Hold(reserved, dropped, True)


def _supported(demand: Demand, site: Site, needed: Units) -> bool:
    """A structured run reserves only on the claiming host and drops nothing."""
    if demand.structured and not site.local:
        return False
    return budget.available(demand.meta, needed, site.offered)


def _served(
    floor: Units, offered: set[str], affinity: Callable[[list[str]], bool]
) -> bool:
    unserved = sorted(r for r in floor if r.startswith("llm:") and r not in offered)
    return not unserved or affinity(unserved)


def _dropped(floor: Units, offered: set[str]) -> tuple[str, ...]:
    return tuple(
        sorted(r for r in floor if not r.startswith("llm:") and r not in offered)
    )


def _reservable(floor: Units, offered: set[str]) -> Units:
    return {r: n for r, n in floor.items() if r in offered}


def _debit(
    slots: ledger.SlotLocks, host: str, units: Units, probes: Probes
) -> dict[str, Any] | None:
    """Debit all units in pass order and keep them only if live load agrees."""
    connection = slots.connection
    if not slots.prepare(host, units, debit=True):
        return None
    if not ledger.reserve_resource_slots(connection, host, units):
        return None
    card: int | None = None
    footprint = {k: n for k, n in units.items() if k in _LIVE}
    if footprint:
        blocked, card = probes.live(footprint)
        if blocked is not None:
            ledger.release_resource_slots(connection, host, units)
            return None
    if probes.confirm is not None and not probes.confirm(dict(units)):
        ledger.release_resource_slots(connection, host, units)
        return None
    reserved: dict[str, Any] = {"host": host, "slots": units}
    if card is not None:
        reserved["gpu_card"] = card
    return reserved
