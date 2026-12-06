"""The crash-loop guard of job.run: which reclaims count against a run.

``take`` counts every reclaim of a run and records its reason. A reclaim
after which the run's compute was found alive is a re-adoption and does not
count: ``readopt`` records it, ``churn`` gives both numbers, ``poisoned``
says when to give up.

``counted`` (reclaims less re-adoptions) is the one cap. There is no second
cap on a list of reclaims, because ``take`` counts every reclaim, and no
separate count of attempts, because ``counted`` is that count.

Failing the run, its infra tag and the bubble to the parent are the
caller's, in the caller's transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from precis import jobrun
from precis.jobrun import Run
from precis.workers.executors._common import MAX_ATTEMPTS


@dataclass(frozen=True)
class Churn:
    """All reclaims and the subset that counts against the run."""

    reclaims: int
    counted: int


def churn(run: Run) -> Churn:
    """Read reclaim counts without a database, tolerating malformed counters."""
    data = run.data if isinstance(run.data, dict) else {}
    readopted = data.get("readopted")
    if not isinstance(readopted, int) or isinstance(readopted, bool) or readopted < 0:
        readopted = 0
    return Churn(run.reclaims, run.reclaims - min(readopted, run.reclaims))


def readopt(connection: Connection[Any], run: int, *, actor: str, found: str) -> bool:
    """Refund the newest reclaim once, locking and writing without committing.

    Three deploys in a row each restarted the workers, every restart reclaimed
    a long job whose compute was alive and healthy, and the guard then failed
    the job and killed that compute; a re-adoption must not count as a crash.
    """
    held = jobrun.hold(connection, run)
    if held is None or held.state != "running" or held.reclaims == 0:
        return False
    data = held.data if isinstance(held.data, dict) else {}
    if data.get("readopted_reclaim") == held.reclaims:
        return False
    counts = churn(held)
    jobrun.data_put(
        connection,
        run,
        {
            "readopted": min(counts.reclaims - counts.counted + 1, held.reclaims),
            "readopted_reclaim": held.reclaims,
        },
    )
    jobrun.event(
        connection,
        run,
        "job.readopted",
        actor,
        {"reclaim": held.reclaims, "found": found},
    )
    return True


def poisoned(
    connection: Connection[Any], run: Run, *, cap: int | None = None
) -> str | None:
    """Return a failure reason at the counted reclaim cap, without writing."""
    cap = MAX_ATTEMPTS if cap is None else cap
    if churn(run).counted < cap:
        return None
    events = jobrun.history(connection, [run.id], names=("job.reclaimed",), newest=1)
    payload = events[0].payload if events else None
    why = payload.get("why") if isinstance(payload, dict) else None
    cause = (
        "worker restart"
        if why == "holder-restarted"
        else "lease expiry"
        if why == "lease-expired"
        else "unknown"
    )
    return (
        f"runner: reached {cap} run attempts (crash-loop guard; "
        f"last reclaim: {cause}) — failing"
    )
