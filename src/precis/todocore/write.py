"""The factory's writes on core content, each under the lock of its record.

A read-modify-write moves here together with its read: the record is locked
with ``Content.lock(wait=True)`` in the caller's transaction, read with
``get``, and written. The old write stays as the caller's else branch while
the kind is off core.
"""

from __future__ import annotations

from typing import Any

from psycopg import Connection

from precis.todocore import read


def burn_attempt(connection: Connection[Any], id: int) -> int:
    """Count one more burned run attempt on the todo; return the new count.

    Locks the todo for the transaction ``connection`` is in, or for a short
    one of its own when ``connection`` is idle.
    """
    with connection.transaction():
        content = read.reader(connection)
        content.lock([id], wait=True)
        row = read.one(content, id)
        attempt = (0 if row is None else read.attempt(row) or 0) + 1
        content.state(id, read.ATTEMPT_KEY, attempt)
    return attempt
