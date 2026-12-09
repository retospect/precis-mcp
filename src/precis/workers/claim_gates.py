"""Per-pass admission policy for locked runs in the caller's transaction.

Admission retains resources but leaves run writes to the claim pass. Model
affinity and footprint segments start only for successfully taken runs.
Build holds and measured RSS come from the caller so admission never queries
legacy job rows except through footprint admission's pending-reservation API.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from precis.jobrun import Run
from precis.workers.claim_runs import Admission
from precis.workers.executors._common import (
    LLM_AFFINITY_GRACE_MIN,
    _advertised_by_host,
    _coordinator_capability_ok,
    _footprint_admission,
    _host_recently_dark,
    _log_launch_refusal,
    _mem_pressured_hosts,
    _placement_ok,
    _service_pin_hosts_for,
    _service_pinned_hosts,
    effective_placement,
    effective_requires,
    job_footprint,
    lane_adapter_map,
    release_resource_slots,
    reserve_resource_slots,
)

log = logging.getLogger(__name__)

_HOLD_LOG_INTERVAL_S = 600.0
_HOLD_LOGGED: dict[int, float] = {}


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


def _meta(run: Run) -> dict[str, Any]:
    """Project only helper inputs, with typed run fields taking precedence."""
    data = run.data or {}
    return {
        **{
            key: data[key]
            for key in ("adapter", "size", "footprint_req")
            if key in data
        },
        "job_type": run.job_type,
        "executor": run.executor,
        "requires": run.requires,
        "params": {**(run.params or {}), "target_node": run.target_host},
    }


class Gates:
    """One host's admission snapshots and accounting for one claim pass.

    ``predicted_rss(job_type, size_name, size_value, min_samples)`` supplies
    the measured p95, or None below the sample floor, in place of the footprint
    helper's own read of job rows. ``build_holds`` maps each held parent to its
    overlap holder, or None for a parent held only by sequencing or source rules.
    """

    def __init__(
        self,
        connection: Any,
        *,
        executor: str,
        host: str,
        check_requires: bool,
        build_holds: Callable[[], Mapping[int, int | None]],
        predicted_rss: Callable[[str, str | None, str | None, int], float | None],
        now: datetime,
    ) -> None:
        self.connection = connection
        self.executor = executor
        self.host = host
        self.check_requires = check_requires
        self.now = now
        self._build_holds = build_holds
        self._predicted_rss = predicted_rss
        self._holds: Mapping[int, int | None] | None = None
        self._service_pinned = _service_pinned_hosts(connection)
        self._advertised = _advertised_by_host(connection)
        self._pressured = _mem_pressured_hosts(connection)
        self._fp_cache: dict[tuple[Any, ...], Any] = {}
        self._lane_adapters: dict[str, str] | None = None
        self._fresh_builds = 0

    def _lane_adapters_for(self, meta: dict[str, Any]) -> dict[str, str] | None:
        if meta.get("job_type") != "run_slice" or meta.get("adapter"):
            return None
        if not (meta.get("params") or {}).get("lane"):
            return None
        if self._lane_adapters is None:
            try:
                self._lane_adapters = lane_adapter_map(self.connection)
            except Exception:
                log.warning("claim: lane→adapter map read failed", exc_info=True)
                self._lane_adapters = {}
        return self._lane_adapters

    def _log_overlap_hold(self, run: Run, holder: int) -> None:
        """One INFO line per refused candidate, at most once per interval.

        Stale entries are purged on every call instead of evicting by count
        at a fixed cap: a recurring scan of more candidates than the cap
        would evict each live entry before its revisit and re-log every
        candidate on every pass. The map holds only candidates logged
        within the last interval, which bounds its size by the scan rate.
        """
        now = time.monotonic()
        for key, logged in list(_HOLD_LOGGED.items()):
            if now - logged >= _HOLD_LOG_INTERVAL_S:
                del _HOLD_LOGGED[key]
        last = _HOLD_LOGGED.get(run.id)
        if last is not None and now - last < _HOLD_LOG_INTERVAL_S:
            return
        _HOLD_LOGGED[run.id] = now
        log.info(
            "claim: job %s held by build overlap: parent %s, holder %s",
            run.id,
            run.parent,
            holder,
        )

    def admit(self, run: Run, reclaimed: bool) -> Admission | None:
        """Apply the ordered refusal gates and retain an accepted reservation."""
        conn = self.connection
        meta = _meta(run)
        fresh_build = run.job_type == "run_slice" and not reclaimed
        if fresh_build:
            from precis.workers import slice_host_health

            if slice_host_health.blocked(conn, self.host):
                return None
        pin_hosts = _service_pin_hosts_for(meta, self._service_pinned)
        if pin_hosts is not None and self.host not in pin_hosts:
            log.debug(
                "claim: skip job %s on %s — service_pin=%s pins to %s",
                run.id,
                self.host,
                run.job_type,
                sorted(pin_hosts),
            )
            return None
        if self.check_requires and not _coordinator_capability_ok(
            meta, self._advertised, self.host
        ):
            return None
        adapters = self._lane_adapters_for(meta)
        if not _placement_ok(meta, self._advertised, self.host, adapters):
            log.debug(
                "claim: skip job %s on %s — placement %s not advertised",
                run.id,
                self.host,
                sorted(effective_placement(meta, self._advertised, adapters)),
            )
            return None
        if fresh_build:
            if self._fresh_builds:
                return None
            if not self.serialize("factory:build-overlap"):
                return None
            if self._holds is None:
                self._holds = self._build_holds()
            if run.parent and run.parent in self._holds:
                holder = self._holds[run.parent]
                if holder is not None:
                    self._log_overlap_hold(run, holder)
                return None

            from precis.workers.admission import launch_fits
            from precis.workers.job_types.run_slice import work_footprint

            slice_fp = work_footprint(conn, "slice")
            if not launch_fits(conn, self.host, slice_fp):
                _log_launch_refusal(conn, run.id, self.host, "slice", slice_fp)
                return None

        requires = effective_requires(meta)
        res_host = run.target_host or self.host
        advertised_here = self._advertised.get(res_host, set())
        footprint = _footprint_admission.admission_units(
            conn,
            executor=self.executor,
            meta=meta,
            res_host=res_host,
            requires=requires,
            advertised_here=advertised_here,
            cache=self._fp_cache,
            predicted_rss=self._predicted_rss,
        )
        if not requires and not footprint:
            if fresh_build:
                self._fresh_builds += 1
            return Admission()
        if res_host in self._pressured:
            return None
        unserved_llm = sorted(
            res
            for res in requires
            if res.startswith("llm:") and res not in advertised_here
        )
        if unserved_llm:
            age_min = (self.now - run.created_at).total_seconds() / 60.0
            if age_min <= LLM_AFFINITY_GRACE_MIN:
                log.debug(
                    "claim: skip job %s on %s — required served model(s) %s "
                    "not advertised there (queued %.1fmin, awaiting the "
                    "serving host, grace %dmin)",
                    run.id,
                    res_host,
                    unserved_llm,
                    age_min,
                    LLM_AFFINITY_GRACE_MIN,
                )
                return None
            log.info(
                "claim: llm-affinity fallback — job %s queued %.0fmin, "
                "model(s) %s not served on %s; claiming host-agnostic "
                "(model reachable via router)",
                run.id,
                age_min,
                unserved_llm,
                res_host,
            )
        reservable = {
            res: units for res, units in requires.items() if res in advertised_here
        }
        dropped = sorted(
            res
            for res in requires
            if not res.startswith("llm:") and res not in advertised_here
        )
        if dropped and _host_recently_dark(conn, res_host):
            log.info(
                "claim: defer job %s — reservation host %s heartbeat dark, "
                "would drop requires %s",
                run.id,
                res_host,
                dropped,
            )
            return None
        to_reserve = {**reservable, **footprint}
        if to_reserve and not reserve_resource_slots(conn, res_host, to_reserve):
            return None
        gpu_card: int | None = None
        if footprint:
            blocked, gpu_card = _footprint_admission.admission_block(
                conn, host=res_host, units=footprint, cache=self._fp_cache
            )
            if blocked is not None:
                release_resource_slots(conn, res_host, to_reserve)
                log.debug(
                    "claim: skip job %s on %s — footprint admission "
                    "blocked (%s, units %s)",
                    run.id,
                    res_host,
                    blocked,
                    footprint,
                )
                return None
        reserved: dict[str, Any] | None = None
        patch: dict[str, Any] = {}
        if to_reserve:
            reserved = {"host": res_host, "slots": to_reserve}
            if gpu_card is not None:
                reserved["gpu_card"] = gpu_card
            patch["requires_dropped"] = None
        if dropped:
            patch["requires_dropped"] = dropped
        if fresh_build:
            self._fresh_builds += 1
        return Admission(reserved=reserved, data=patch or None)

    def refund(self, run: Run, reserved: Any) -> None:
        """Return only a supplied reservation's slots, without reading the run."""
        if not isinstance(reserved, Mapping):
            return
        host = reserved.get("host")
        slots = reserved.get("slots")
        if host and isinstance(slots, Mapping) and slots:
            release_resource_slots(self.connection, str(host), dict(slots))

    def serialize(self, name: str) -> bool:
        """Try the named transaction-scoped lock without waiting."""
        return serialize(self.connection, name)

    def claimed(self, runs: Sequence[Run]) -> None:
        """Note model locality and open footprint segments for successful takes."""
        for run in runs:
            _footprint_admission.note_model_use(
                self.connection, meta=_meta(run), res_host=run.target_host or self.host
            )
            job_footprint.begin(run.id)
