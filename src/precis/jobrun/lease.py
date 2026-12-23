"""Application compatibility for the existing record lease call."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from psycopg import Connection

from precis_jobrun import lease as _lease
from precis_jobrun.lease import Kind as Kind
from precis_jobrun.lease import Lease as Lease
from precis_jobrun.lease import Taken as Taken
from precis_jobrun.lease import drop as drop
from precis_jobrun.lease import live as live


def take(
    connection: Connection[Any],
    record: int,
    kind: Kind,
    holder: str,
    actor: str,
    *,
    run: int | None = None,
    until: datetime | None = None,
    why: str | None = None,
    force: bool = False,
) -> Taken:
    """Take or renew the record's lease, refusing another holder's live lease.

    A run lease names its run and no end time; a session or person lease names
    a future end time and no run. On a refusal ``lease`` is the live holder's.
    """
    request = _lease.LeaseRequest(
        kind=kind,
        holder=holder,
        actor=actor,
        run=run,
        until=until,
        why=why,
        force=force,
    )
    return _lease.take(connection, record, request)
