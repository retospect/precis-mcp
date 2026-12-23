"""Check lane capability and available capacity before ranking.

The unlocked snapshot can only defer work. Every grant still needs fresh
checks and capacity under the normal transaction locks in claim_gates.
"""

from __future__ import annotations

import copy
import functools
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from precis.jobrun import Run
from precis.workers import claim_budget, claim_holds, footprint_admission, services
from precis.workers.executors._common import (
    _advertised_by_host,
    effective_requires,
    job_type_requires,
)
from precis_jobrun.slots import valid_debit

log = logging.getLogger(__name__)
FORECAST_WINDOW = 250
type Predictor = Callable[[str, str | None, str | None, int], float | None]


def metadata(run: Run) -> dict[str, Any]:
    """Project only helper inputs, with typed run fields taking precedence."""
    data = run.data or {}
    params = run.params if isinstance(run.params, dict) else {}
    return {
        **{
            key: data[key]
            for key in ("adapter", "size", "footprint_req")
            if key in data
        },
        "job_type": run.job_type,
        "executor": run.executor,
        "requires": run.requires,
        "params": {**params, "target_node": run.target_host},
    }


@functools.lru_cache(maxsize=256)
def _warn_capability(number: int, name: str, reason: str) -> None:
    """Log the offending run once without including parameters or credentials."""
    log.warning(
        "claim: holding job %s (%s), capability check failed (%s)", number, name, reason
    )


def check_node(executor: str, meta: dict[str, Any]) -> bool:
    """A selected provider can require local tools even with no slot budget."""
    return executor in {"job_inproc", "ssh_node"} and (
        isinstance(meta.get("footprint_req"), Mapping)
        or services.selected() is not None
    )


def _node_handler(run: Run, executor: str) -> bool:
    """Check the installed executor contract separately from host offerings."""
    from precis.workers.executors import EXECUTOR_PROVIDES
    from precis.workers.job_types import get_job_type

    spec = get_job_type(run.job_type)
    if (
        spec is None
        or spec.name != run.job_type
        or run.executor != executor
        or executor not in spec.compatible_executors
        or not spec.requires <= EXECUTOR_PROVIDES[executor]
    ):
        return False
    if executor == "ssh_node" and spec.submit is not None:
        from precis.utils.container_limits import mem_limit_preexec

        # Do not consume a structured job on a host that cannot launch its
        # child. Existing submissions must remain eligible for reconciliation.
        request = (run.data or {}).get("footprint_req")
        if not run.launch_outstanding and isinstance(request, Mapping):
            mb = request.get("mem_mb")
            if (
                type(mb) is not int
                or mb <= 0
                or mem_limit_preexec(mb, strict=True) is None
            ):
                return False
        return callable(spec.submit) and callable(spec.poll)
    return callable(spec.dispatch)


def node_capable(
    run: Run, executor: str, meta: dict[str, Any], offered: set[str]
) -> bool:
    """Check the installed handler and this run's program without reserving it."""
    try:
        if not _node_handler(run, executor):
            _warn_capability(run.id, run.job_type, "no compatible handler")
            return False
        if not isinstance(run.params, dict):
            _warn_capability(run.id, run.job_type, "invalid parameters")
            return False
        # The placement projection pins target_node. Plugins validate the
        # original wire parameters, including any caller-owned target_node.
        inputs = {**meta, "params": copy.deepcopy(run.params)}
        required = job_type_requires(inputs, conditional_only=True)
    except Exception as error:
        # A bad plugin declaration must not prevent the rest of the pass.
        reason = type(error).__name__
        _warn_capability(run.id, run.job_type, reason)
        # Keep the location for diagnosis without copying plugin input into logs.
        log.debug(
            "claim: job %s capability lookup failed",
            run.id,
            exc_info=(RuntimeError, RuntimeError(reason), error.__traceback__),
        )
        return False
    if not required <= offered:
        return False
    if executor == "job_inproc" and required:
        from precis.workers.executors.job_inproc import process_capabilities

        return required.isdisjoint(process_capabilities().missing)
    return True


@dataclass(frozen=True, slots=True)
class _Balances:
    units: dict[str, dict[str, int]]
    pressured: set[str]

    def fits(
        self, host: str, demand: dict[str, int], credit: Mapping[str, int]
    ) -> bool:
        here = self.units.get(host, {})
        return host not in self.pressured and all(
            key not in here or count <= here[key] + credit.get(key, 0)
            for key, count in demand.items()
        )


def _available_units(connection: Any, hosts: set[str]) -> _Balances:
    """Read the free balance only. An outstanding debit belongs to its owner."""
    result: dict[str, dict[str, int]] = {}
    pressured: set[str] = set()
    rows = connection.execute(
        "SELECT host,resource,free,capacity,kind FROM resource_slots WHERE host=ANY(%s)",
        (sorted(hosts),),
    )
    for name, key, free, capacity, kind in rows:
        if kind == "soft" and key == "mem" and free <= 0:
            pressured.add(name)
        result.setdefault(name, {})[key] = min(capacity, free) if kind == "hard" else 0
    return _Balances(result, pressured)


def _own_debit(run: Run, name: str) -> Mapping[str, int]:
    receipt = run.reserved
    if not isinstance(receipt, Mapping) or receipt.get("host") != name:
        return {}
    units = receipt.get("slots")
    return units if isinstance(units, Mapping) and valid_debit(name, units) else {}


@dataclass(slots=True)
class Forecast:
    """Track only offers refused for lack of free units in this pass."""

    predicted_rss: Predictor
    track_refunds: bool
    deferred: dict[int, tuple[str, dict[str, int]]] = field(
        default_factory=dict, init=False
    )

    def reconsider(self, connection: Any) -> set[int]:
        """Reopen deferred offers only after a refund and a new balance read."""
        if not self.deferred:
            return set()
        current = _available_units(connection, {n for n, _ in self.deferred.values()})
        return {
            number
            for number, (name, needed) in self.deferred.items()
            if current.fits(name, needed, {})
        }


@dataclass
class _Snapshot:
    connection: Any
    executor: str
    host: str
    candidates: Sequence[Run]
    forecast: Forecast | None
    samples: dict[tuple[Any, ...], Any] = field(default_factory=dict, init=False)
    live: dict[tuple[Any, ...], Any] = field(default_factory=dict, init=False)
    observations: dict[str, dict[str, int]] = field(default_factory=dict, init=False)

    @functools.cached_property
    def advertised(self) -> dict[str, set[str]]:
        return _advertised_by_host(self.connection)

    @functools.cached_property
    def balances(self) -> _Balances:
        hosts = {self.host, *(r.target_host or self.host for r in self.candidates)}
        return _available_units(self.connection, hosts)

    def _demand(
        self, run: Run, meta: dict[str, Any], name: str
    ) -> dict[str, int] | None:
        declared = claim_budget.declared(meta)
        if declared is None:
            return None
        needed = claim_budget.maximum(
            effective_requires(meta), declared, run.requires or {}
        )
        # Count distinct cache entries, not rows. Later keys still receive the
        # complete locked check even if the advisory sample budget is spent.
        if self.forecast is None or len(self.samples) >= FORECAST_WINDOW:
            return needed
        if not (
            self.executor == "ssh_node"
            or "size" in meta
            or isinstance(meta.get("footprint_req"), Mapping)
            or "gpu" in needed
        ):
            return needed
        extra = footprint_admission.admission_units(
            self.connection,
            executor=self.executor,
            meta=meta,
            res_host=name,
            requires=needed,
            advertised_here=self.advertised.get(name, set()),
            cache=self.samples,
            predicted_rss=self.forecast.predicted_rss,
            full_demand=True,
        )
        return claim_budget.maximum(needed, extra)

    def _live_fits(self, name: str, needed: dict[str, int]) -> bool:
        if self.forecast is None or not {"mem_mb", "vram_mb"}.intersection(needed):
            return True
        if name not in self.observations:
            self.observations[name] = footprint_admission.observed_limits(
                self.connection, name, self.live
            )
        return all(
            needed.get(key, 0) <= limit
            for key, limit in self.observations[name].items()
        )

    def _capable(self, run: Run, meta: dict[str, Any], needed: dict[str, int]) -> bool:
        if not check_node(self.executor, meta):
            return True
        offered = self.advertised.get(self.host, set())
        return node_capable(
            run, self.executor, meta, offered
        ) and claim_budget.available(meta, needed, offered)

    def accepts(self, run: Run) -> bool:
        if not claim_holds.readable(run):
            _warn_capability(run.id, run.job_type, "unreadable reservation")
            return False
        if not claim_budget.valid_inputs(run):
            _warn_capability(run.id, run.job_type, "malformed inputs")
            return False
        meta = metadata(run)
        name = run.target_host or self.host
        needed = self._demand(run, meta, name)
        if needed is None or not self._capable(run, meta, needed):
            return False
        if not needed:
            return True
        if not self._live_fits(name, needed):
            return False
        if self.balances.fits(name, needed, _own_debit(run, name)):
            return True
        if (
            self.forecast is not None
            and self.forecast.track_refunds
            and run.reserved is None
        ):
            self.forecast.deferred[run.id] = (name, needed)
        return False


def unavailable_programs(
    connection: Any,
    executor: str,
    host: str,
    candidates: Sequence[Run],
    forecast: Forecast | None = None,
) -> tuple[int, ...]:
    """Filter inactive offers before limiting each origin's candidate window."""
    view = _Snapshot(connection, executor, host, candidates, forecast)
    return tuple(r.id for r in candidates if not view.accepts(r))
