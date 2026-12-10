"""The factory stop: one answer to "is the factory stopped, since when, by
whom, for what" (gr8888530).

Two switches stop the factory. ``PRECIS_FACTORY=off`` in a process's env
(no date, no actor) and a ``service_config`` row for ``plan_dispatch`` with
``prio = 0`` on any host (``updated_at`` is the since; ``actor`` is
``"<who>: <why>"``, as the console and the coordinator write it).
:func:`state` reads both; nothing else reads ``service_config`` for the stop.

Scope: the stop turns AUTOMATIC work off. That is the whole-graph plan tick
(the ``plan_dispatch`` job and the worker's ``plan_tick`` pass, both via
``plan_dispatch.read_only_reason``) and every automatic pass that would
start or re-arm work: gripe and todo dispatch, factory rescue, ci_watch,
release_poll's asks, the sweeper's unpark (which stands down and reports
what it would have done). An operator's explicit per-root tick
(``scripts/core-gripe-run tick --root R``) stays available, but only with
``--during-stop``; without it the tick refuses. The executor claim gate is
deliberately NOT stopped: runs an explicit tick minted must still be
claimed during the stop.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from typing import Any

#: The ``service_config`` service whose ``prio = 0`` row is the stop.
SERVICE = "plan_dispatch"

#: The env switch; its value ``off`` stops the factory in that process.
ENV = "PRECIS_FACTORY"

#: What the stop covers, in one line (reported with the state).
SCOPE = (
    "automatic work: the whole-graph tick and every automatic pass that "
    "starts or re-arms work; an explicit per-root tick needs --during-stop"
)


@dataclass(frozen=True, slots=True)
class FactoryStop:
    """The factory stop as the system reports it."""

    on: bool
    #: Where the stop comes from: ``"PRECIS_FACTORY=off"`` or
    #: ``"service_config plan_dispatch prio 0 on host <h>"``; ``None`` off.
    source: str | None = None
    since: datetime | None = None
    by: str | None = None
    why: str | None = None
    scope: str = SCOPE

    def since_text(self) -> str:
        """``2026-12-04 12:59Z``, or ``"an unknown time"`` (the env switch)."""
        if self.since is None:
            return "an unknown time"
        return self.since.strftime("%Y-%m-%d %H:%MZ")

    def describe(self) -> str:
        """One line: ``factory stop since <date> by <who>: <why> (<source>)``."""
        if not self.on:
            return "factory stop off"
        text = f"factory stop since {self.since_text()}"
        if self.by:
            text += f" by {self.by}"
        if self.why:
            text += f": {self.why}"
        return f"{text} ({self.source})"

    def reason(self) -> str | None:
        """The read-only reason a stopped pass carries, ``None`` when off.

        The env switch keeps its bare name (callers and tests match it);
        the row adds since/by/why after its source.
        """
        if not self.on:
            return None
        if self.source == f"{ENV}=off":
            return self.source
        return f"{self.source} ({self.describe()})"

    def stood_down(self, would: int, what: str) -> str:
        """The summary of a pass that stood down: ``N would <what>; stood
        down: factory stop since <date>``."""
        return (
            f"{would} would {what}; stood down: factory stop since {self.since_text()}"
        )


def _split_actor(actor: str | None) -> tuple[str | None, str | None]:
    """``"who: why"`` → ``(who, why)``; no colon → ``(actor, None)``."""
    if not actor or not actor.strip():
        return None, None
    who, sep, why = actor.partition(": ")
    if not sep:
        return actor.strip(), None
    return who.strip() or None, why.strip() or None


def state(store: Any) -> FactoryStop:
    """Is the factory stopped, since when, by whom, for what.

    The env switch wins (it is local to this process and has no row); else
    the oldest ``plan_dispatch`` ``prio = 0`` row, the ``*`` row first.
    """
    if os.environ.get(ENV, "").strip().lower() == "off":
        return FactoryStop(on=True, source=f"{ENV}=off", by="env")
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT host, updated_at, actor FROM service_config "
            "WHERE service = %s AND prio = 0 "
            "ORDER BY host = '*' DESC, updated_at, host LIMIT 1",
            (SERVICE,),
        ).fetchone()
    if row is None:
        return FactoryStop(on=False)
    host, since, actor = row[0], row[1], row[2]
    by, why = _split_actor(actor)
    return FactoryStop(
        on=True,
        source=f"service_config {SERVICE} prio 0 on host {host}",
        since=since,
        by=by,
        why=why,
    )


__all__ = ["ENV", "SCOPE", "SERVICE", "FactoryStop", "state"]
