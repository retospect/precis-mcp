"""The two side channels a ported write still needs: event lines and run attribution.

Code that already writes through Content sometimes also appends an event
line to a record or credits the record to the agent run that made it. The
old store did both against the old tables (``store.append_event`` and
``agentlog.touch_from_env``), which a copied database has frozen. These
two functions are the one place each side channel is written on core, so
a ported caller has a single seam instead of a raw table write.

:func:`event` appends one line through ``mcp_dispatch_pg``'s ``event_put``
in the caller's transaction. :func:`attribute_run` credits records to the
current agent run; where the agent log lives on core is not decided yet, so
on a copied database it is a named no-op (:data:`ATTRIBUTION_UNDECIDED`).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from mcp_dispatch_pg import Content
from mcp_dispatch_pg.event import event_put
from mcp_dispatch_pg.record import Data
from psycopg import Connection

log = logging.getLogger(__name__)

#: Why :func:`attribute_run` writes nothing on a copied database: the agent
#: log kind was not copied and its storage on core is still being designed.
ATTRIBUTION_UNDECIDED = "agentlog has no storage on core yet"


def event(
    connection_or_content: Connection[Any] | Content,
    record: int | None,
    event: str,
    payload: Data = None,
    *,
    actor: str,
) -> int:
    """Append one event line about ``record`` in the caller's transaction.

    ``actor`` must be a registered core actor. Returns the line's id.
    """
    connection = (
        connection_or_content._connection
        if isinstance(connection_or_content, Content)
        else connection_or_content
    )
    return event_put(
        connection, record=record, actor=actor, event=event, payload=payload
    )


def attribute_run(
    store: Any,
    *,
    records: Iterable[int] = (),
    chunk_ids: Iterable[int] = (),
) -> bool:
    """Credit what this call wrote to the agent run named in the environment.

    Best effort, as attribution never fails a write. Without a current run
    nothing happens. On a copied database nothing is written either
    (:data:`ATTRIBUTION_UNDECIDED`); ``records`` names the core records that
    would be credited once the agent log has a home there. Otherwise the old
    chunk attribution runs for ``chunk_ids``. Returns whether anything was
    handed to a writer.
    """
    from precis import agentlog
    from precis.content import is_copied

    run = agentlog.current_from_env()
    if run is None:
        return False
    try:
        copied = is_copied(store)
    except Exception:
        log.warning(
            "attribute_run: copy ledger unreadable; run %d not credited",
            run,
            exc_info=True,
        )
        return False
    if copied:
        log.debug(
            "attribute_run: run %d, records %s not credited: %s",
            run,
            list(records),
            ATTRIBUTION_UNDECIDED,
        )
        return False
    agentlog.touch_from_env(store, chunk_ids=chunk_ids)
    return True
