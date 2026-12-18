"""Read and seed the display overlay at its fixed name ``config:model-availability``.

The overlay body is the ``text`` of one ``memory`` record in core content,
found by its ``core.alias`` name (no hardcoded record id). Reads follow
``replaced_by``, so retiring the record in favour of a successor keeps the
name working. :func:`read_overlay` never raises: a missing schema, name or
broken body comes back as an empty :class:`~precis.load.overlay.DisplayOverlay`
with ``error`` set, so callers render raw pools plus a banner.

Both functions take a :class:`~precis.store.Store` (one pooled connection
and transaction) or a raw psycopg connection (work runs in a savepoint).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from precis.load.overlay import (
    OVERLAY_ALIAS,
    OVERLAY_ALIAS_SCHEME,
    OVERLAY_ALIAS_VALUE,
    DisplayOverlay,
    default_overlay_payload,
    empty_overlay,
    load_overlay_safe,
    parse_overlay_json,
)

log = logging.getLogger(__name__)

OVERLAY_TITLE = "Model availability display overlay"
_TYPE = "memory"


@contextmanager
def _connection(store_or_conn: Any) -> Iterator[Any]:
    """One transaction on a Store's pool, or a savepoint on a given connection."""
    pool = getattr(store_or_conn, "pool", None)
    if pool is not None:
        with pool.connection() as connection, connection.transaction():
            yield connection
    else:
        with store_or_conn.transaction():
            yield store_or_conn


def _holder(content: Any, *, follow: bool) -> Any:
    rows = content.get([OVERLAY_ALIAS], follow=follow)
    return rows[0] if rows else None


def read_overlay(store_or_conn: Any) -> DisplayOverlay:
    """The overlay at ``config:model-availability``, failing closed."""
    try:
        from mcp_dispatch_pg import Content

        with _connection(store_or_conn) as connection:
            row = _holder(Content(connection, actor="system"), follow=True)
    except Exception as error:  # noqa: BLE001 - fail closed by contract
        log.warning(
            "model-availability overlay unreadable (%s)",
            type(error).__name__,
            exc_info=True,
        )
        return empty_overlay(OVERLAY_ALIAS, f"overlay unreadable ({OVERLAY_ALIAS})")
    if row is None or row.retired_at is not None:
        return load_overlay_safe(None)
    if row.type != _TYPE:
        return empty_overlay(
            OVERLAY_ALIAS, f"overlay invalid ({OVERLAY_ALIAS}): not a memory"
        )
    return load_overlay_safe(row.text, source=f"{OVERLAY_ALIAS} ({row.handle})")


def seed_overlay(
    conn_or_store: Any,
    payload: Mapping[str, Any] | None = None,
    *,
    actor: str = "agent",
) -> int:
    """Write the overlay body (validated first); return the holding record's id.

    A live memory holding the name is edited in place. Otherwise a new
    memory is created and given the name; a retired holder with no live
    successor gives the name up first.
    """
    from mcp_dispatch_pg import Content

    body = json.dumps(
        dict(payload) if payload is not None else default_overlay_payload(),
        indent=2,
        ensure_ascii=False,
    )
    parse_overlay_json(body)
    with _connection(conn_or_store) as connection:
        content = Content(connection, actor=actor)
        current = _holder(content, follow=True)
        if current is not None and current.retired_at is None:
            if current.type != _TYPE:
                raise ValueError(
                    f"{OVERLAY_ALIAS} names a {current.type}, not a memory"
                )
            if current.text != body:
                content.edit(current.id, text=body)
            return int(current.id)
        stale = _holder(content, follow=False)
        if stale is not None:
            content.name(
                stale.id, OVERLAY_ALIAS_SCHEME, OVERLAY_ALIAS_VALUE, remove=True
            )
        row = content.put(
            _TYPE,
            title=OVERLAY_TITLE,
            text=body,
            names=((OVERLAY_ALIAS_SCHEME, OVERLAY_ALIAS_VALUE),),
        )
        return int(row.id)
