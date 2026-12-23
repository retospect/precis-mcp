"""An explicit service list for one installed cluster worker.

A host chooses jobs by registered name. Their executor passes are derived,
so selecting one job never implicitly enables its neighbours. An explicit
empty list is an idle worker that advertises only its heartbeat.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from psycopg import Connection

_SETTING = "PRECIS_WORKER_SERVICES"
_PASSES = frozenset(
    {
        "derive",
        "maintenance",
        "heartbeat",
        "quota_check",
        "quota_probe",
        "sweeper",
        "wake_runner",
    }
)
_EXECUTORS = {
    "job_inproc": "job_inproc",
    "ssh_node": "job_ssh_node",
    "coordinator": "job_coordinator",
}


@dataclass(frozen=True, slots=True)
class Selection:
    """The upper bound on this process even when a shared service is enabled."""

    passes: frozenset[str]
    jobs: frozenset[str]
    embedder: bool

    def jobs_for(self, executor: str) -> set[str]:
        """Limit each executor to the assigned providers that it can run."""
        lane = _EXECUTORS.get(executor)
        return {name for name in self.jobs if _executor(name) == lane}

    def describe(self) -> dict[str, list[str]]:
        """Report installation and local switches without touching the queue."""
        from precis.workers.executors import included_job_types, suspended_job_types

        suspended = suspended_job_types()
        return {
            "passes": sorted(self.passes),
            "jobs": sorted(self.jobs),
            "suspended": sorted(self.jobs & suspended),
            "included": sorted(set(included_job_types() or ()) - suspended),
            "local": ["embedder"] if self.embedder else [],
        }


def validate(selected: frozenset[str], assignment: Selection | None) -> None:
    """Apply the same local checks at worker boot and during offline inspection."""
    from precis.utils.hostname import host_name

    if selected & {
        "job_inproc",
        "job_coordinator",
        "job_ssh_node",
        "maintenance",
        "sweeper",
        "wake_runner",
    }:
        from precis import jobapi

        if not jobapi.on_run():
            raise ValueError(
                "selected jobs and queue maintenance require PRECIS_JOB_RUN=1"
            )
        if (
            assignment
            and assignment.jobs
            and os.environ.get("PRECIS_NODE") != host_name()
        ):
            raise ValueError(
                "selected jobs require PRECIS_NODE to match the heartbeat host (PRECIS_HOST_NAME)"
            )
    if assignment and assignment.jobs:
        from precis.workers.capability_probe import resources_for
        from precis.workers.llm_task import endpoint

        if "llm_task" in resources_for(assignment.jobs):
            endpoint()
    if assignment and assignment.embedder:
        from precis.workers.local_services import check_embedder_config

        check_embedder_config()


def selected() -> Selection | None:
    """Read the deployment setting. Ordinary operator commands can leave it unset."""
    raw = os.environ.get(_SETTING)
    return None if raw is None else _resolve(raw)


@lru_cache(maxsize=1)
def _resolve(raw: str) -> Selection:
    names = {s.strip() for s in raw.split(",")} if raw.strip() else set()
    passes = {"heartbeat"} | (names & _PASSES)
    jobs = names - _PASSES - {"embedder"}
    for name in sorted(jobs):
        passes.add(_executor(name))
    return Selection(frozenset(passes), frozenset(jobs), "embedder" in names)


def _executor(name: str) -> str:
    from precis.workers import job_types
    from precis.workers.executors import EXECUTOR_PROVIDES

    if (
        not name
        or not name.isidentifier()
        or name == "factory_land"
        or name in _EXECUTORS
        or name in _EXECUTORS.values()
    ):
        raise ValueError(
            f"{_SETTING}: choose an installed job or service, got {name!r}"
        )
    spec = job_types.get_job_type(name)
    if spec is None or spec.name != name:
        raise ValueError(f"{_SETTING}: unknown job or service {name!r}")
    lanes = spec.compatible_executors
    if len(lanes) != 1 or not lanes.issubset(_EXECUTORS):
        raise ValueError(
            f"{_SETTING}: {name!r} needs a supported, unambiguous executor"
        )
    lane = next(iter(lanes))
    # Match the fixed requirements checked at submission. Parameter-specific
    # tools are evaluated when the worker actually considers a run.
    missing = spec.requires - EXECUTOR_PROVIDES[lane]
    if missing:
        raise ValueError(
            f"{_SETTING}: {lane} cannot provide {sorted(missing)} for {name!r}"
        )
    return _EXECUTORS[lane]


def watched_jobs(executor: str) -> list[str] | None:
    """Drain assigned jobs even when fresh claims are suspended."""
    from precis.workers.executors._common import installed_job_types

    assignment = selected()
    if assignment is None:
        return installed_job_types()
    return sorted(assignment.jobs_for(executor))


def enabled_jobs(
    conn: Connection[Any], host: str, executor: str, eligible: set[str]
) -> set[str]:
    """Intersect the selected jobs with the live switches in this claim transaction."""
    assignment = selected()
    if assignment is None:
        return eligible
    lane = _EXECUTORS.get(executor)
    if lane is None or lane not in assignment.passes:
        return set()
    jobs = eligible & assignment.jobs_for(executor)
    if not jobs:
        return set()
    # Read priority from the claim connection. An exact host overrides '*'.
    rows = conn.execute(
        "SELECT DISTINCT ON (service) service,prio FROM service_config "
        "WHERE host IN (%s,'*') AND service=ANY(%s) "
        "ORDER BY service,(host=%s) DESC",
        (host, sorted(jobs | {lane}), host),
    )
    off = {name for name, prio in rows if prio == 0}
    return set() if lane in off else jobs - off
