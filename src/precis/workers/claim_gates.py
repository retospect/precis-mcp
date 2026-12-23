"""Per-pass admission policy for locked runs in the caller's transaction.

Admission retains resources but leaves run writes to the claim pass. Model
affinity and footprint segments start only for successfully taken runs.
Measured RSS comes from the caller so admission never queries
legacy job rows except through footprint admission's pending-reservation API.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from precis.jobrun import Run
from precis.utils import job_footprint
from precis.workers import claim_budget, claim_holds, claim_offers
from precis.workers.claim_runs import Admission
from precis.workers.executors._common import (
    LLM_AFFINITY_GRACE_MIN,
    _advertised_by_host,
    _coordinator_capability_ok,
    _footprint_admission,
    _host_recently_dark,
    _mem_pressured_hosts,
    _placement_ok,
    _service_pin_hosts_for,
    _service_pinned_hosts,
    effective_requires,
    placement_requires,
)
from precis_jobrun.slots import SlotLocks
from precis_worker import reserve as shared
from precis_worker.reserve import Demand, Probes, Site

log = logging.getLogger(__name__)


def serialize(connection: Any, name: str, *, wait: bool = False) -> bool:
    """Take a named transaction lock, trying without waiting by default."""
    if wait:
        connection.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)", (name,)
        )
        return True
    row = connection.execute(
        "SELECT pg_try_advisory_xact_lock(hashtext(%s)::bigint)", (name,)
    ).fetchone()
    return bool(row and row[0])


class Gates:
    """One host's admission snapshots and accounting for one claim pass.

    ``predicted_rss(job_type, size_name, size_value, min_samples)`` supplies
    the measured p95, or None below the sample floor, in place of the footprint
    helper's own read of job rows.
    """

    def __init__(
        self,
        connection: Any,
        *,
        executor: str,
        host: str,
        check_requires: bool,
        predicted_rss: Callable[[str, str | None, str | None, int], float | None],
        now: datetime,
    ) -> None:
        self.connection = connection
        self._slots = SlotLocks(connection)
        self.executor = executor
        self.host = host
        self.check_requires = check_requires
        self.now = now
        self._predicted_rss = predicted_rss
        self._service_pinned = _service_pinned_hosts(connection)
        self._advertised = _advertised_by_host(connection)
        self._pressured = _mem_pressured_hosts(connection)
        self._fp_cache: dict[tuple[Any, ...], Any] = {}

    def admit(self, run: Run, reclaimed: bool) -> Admission | None:
        """Apply the ordered refusal gates and retain an accepted reservation."""
        if not claim_budget.valid_inputs(run):
            return None
        meta = claim_offers.metadata(run)
        if not self._eligible(run, meta):
            return None
        demand = Demand(meta=meta, implicit=effective_requires(meta))
        site = self._site(run)
        probes = self._probes(run, meta, site)
        hold = shared.reserve_floor(self._slots, demand, site, probes)
        if hold is None:
            return None
        return shared.admission(hold, demand.structured)

    def _eligible(self, run: Run, meta: dict[str, Any]) -> bool:
        """Check the installed program, service pin and placement."""
        if not self._capable(run, meta):
            return False
        pin_hosts = _service_pin_hosts_for(meta, self._service_pinned)
        if pin_hosts is not None and self.host not in pin_hosts:
            log.debug(
                "claim: skip job %s on %s — service_pin=%s pins to %s",
                run.id,
                self.host,
                run.job_type,
                sorted(pin_hosts),
            )
            return False
        if not _placement_ok(meta, self._advertised, self.host):
            log.debug(
                "claim: skip job %s on %s — placement %s not advertised",
                run.id,
                self.host,
                sorted(placement_requires(meta)),
            )
            return False
        return True

    def _capable(self, run: Run, meta: dict[str, Any]) -> bool:
        """Node lanes check the program. Others may check declared tokens."""
        if claim_offers.check_node(self.executor, meta):
            # Runs with no slots can complete admission here without a debit.
            # Use a fresh offer under the run lock for these providers.
            inventory = (
                self._advertised
                if isinstance(meta.get("footprint_req"), Mapping)
                else _advertised_by_host(self.connection)
            )
            offered = inventory.get(self.host, set())
            return claim_offers.node_capable(run, self.executor, meta, offered)
        return not self.check_requires or _coordinator_capability_ok(
            meta, self._advertised, self.host
        )

    def _site(self, run: Run) -> Site:
        """Observe the reservation host from this pass's snapshots."""
        name = run.target_host or self.host
        return Site(
            name=name,
            offered=self._advertised.get(name, set()),
            local=name == self.host,
            pressured=name in self._pressured,
        )

    def _probes(self, run: Run, meta: dict[str, Any], site: Site) -> Probes:
        """Bind the application's reads to this run and reservation host."""
        return Probes(
            predict=functools.partial(self._predict, meta, site),
            affinity=functools.partial(self._affinity, run, site.name),
            dark=functools.partial(self._dark, run, site.name),
            live=functools.partial(self._live, run, site.name),
            confirm=(
                functools.partial(self._still_offered, run, meta)
                if claim_offers.check_node(self.executor, meta)
                else None
            ),
        )

    def _predict(
        self, meta: dict[str, Any], site: Site, floor: dict[str, int]
    ) -> dict[str, int]:
        return _footprint_admission.admission_units(
            self.connection,
            executor=self.executor,
            meta=meta,
            res_host=site.name,
            requires=floor,
            advertised_here=site.offered,
            cache=self._fp_cache,
            predicted_rss=self._predicted_rss,
            full_demand=True,
        )

    def _affinity(self, run: Run, host: str, unserved: list[str]) -> bool:
        """Wait through the grace period, then claim with the model routed."""
        age_min = (self.now - run.created_at).total_seconds() / 60.0
        if age_min <= LLM_AFFINITY_GRACE_MIN:
            log.debug(
                "claim: skip job %s on %s — required served model(s) %s "
                "not advertised there (queued %.1fmin, awaiting the "
                "serving host, grace %dmin)",
                run.id,
                host,
                unserved,
                age_min,
                LLM_AFFINITY_GRACE_MIN,
            )
            return False
        log.info(
            "claim: llm-affinity fallback — job %s queued %.0fmin, "
            "model(s) %s not served on %s; claiming host-agnostic "
            "(model reachable via router)",
            run.id,
            age_min,
            unserved,
            host,
        )
        return True

    def _dark(self, run: Run, host: str, dropped: list[str]) -> bool:
        if not _host_recently_dark(self.connection, host):
            return False
        log.info(
            "claim: defer job %s — reservation host %s heartbeat dark, "
            "would drop requires %s",
            run.id,
            host,
            dropped,
        )
        return True

    def _live(
        self, run: Run, host: str, units: dict[str, int]
    ) -> tuple[str | None, int | None]:
        blocked, card = _footprint_admission.admission_block(
            self.connection, host=host, units=units, cache=self._fp_cache
        )
        if blocked is not None:
            log.debug(
                "claim: skip job %s on %s — footprint admission blocked (%s, units %s)",
                run.id,
                host,
                blocked,
                units,
            )
        return blocked, card

    def _still_offered(
        self, run: Run, meta: dict[str, Any], needed: dict[str, int]
    ) -> bool:
        """Re-read check-only offers after the last slot wait in this transaction.

        The pass snapshot stays as a pre-filter. A structured run is admitted
        only on its own host, so every fact is read for that host.
        """
        conn = self.connection
        advertised = _advertised_by_host(conn)
        here = advertised.get(self.host, set())
        pins = _service_pin_hosts_for(meta, _service_pinned_hosts(conn))
        return (
            claim_offers.node_capable(run, self.executor, meta, here)
            and (pins is None or self.host in pins)
            and _placement_ok(meta, advertised, self.host)
            and claim_budget.available(meta, needed, here)
            and self.host not in _mem_pressured_hosts(conn)
        )

    def ready(self, run: Run) -> bool:
        """Check the order on the original host before removing an old debit."""
        if not claim_holds.readable(run):
            return False
        reserved = run.reserved
        if not isinstance(reserved, Mapping):
            return True
        host, units = reserved.get("host"), reserved.get("slots")
        if not host or not isinstance(units, Mapping):
            return True
        return self._slots.prepare(str(host), units, debit=False)

    def refund(self, run: Run, reserved: Any) -> None:
        """Return only a supplied reservation's slots, without reading the run."""
        claim_holds.refund(self.connection, run.id, reserved, absent=self._slots.absent)

    def serialize(self, name: str) -> bool:
        """Try the named transaction-scoped lock without waiting."""
        return serialize(self.connection, name)

    def claimed(self, runs: Sequence[Run]) -> None:
        """Note model locality and open footprint segments for successful takes."""
        for run in runs:
            _footprint_admission.note_model_use(
                self.connection,
                meta=claim_offers.metadata(run),
                res_host=run.target_host or self.host,
            )
            job_footprint.begin(run.id)
