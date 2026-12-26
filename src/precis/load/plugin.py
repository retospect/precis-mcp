"""Native mcp-dispatch plugin for model availability, local inference and host load.

Registered as built-in standard furniture under ``load``:

    get {"path": "load/get"}
    get {"path": "load/get", "group": "plan", "exclude_vendor": "openai"}
    search {"t": "load", "q": "need longterm planner"}
    search {"t": "load", "q": "need coder"}
    search {"t": "load", "q": "need reasoning magic"}

The actions and their query language are :class:`precis_load.actions.LoadActions`.
This module binds them to the host: the caller's ``Store`` read through
``PgLoadSource`` (cached pool ledger, ``config:model-availability`` display
overlay, local inference gauges and host heartbeats, plus live local CLI
probes when ``live=true``). Read-only: never writes to the database.
"""

from __future__ import annotations

import logging
from typing import Any

from precis_load.actions import LoadActions, _interpret_query, _row_matches

from precis.load.view import PgLoadSource

log = logging.getLogger(__name__)


def _resolve_store(call: Any) -> Any | None:
    """Return the active Store, or ``None`` when no database is configured.

    A call that carries a ``store`` is answered from that store only, even
    when it is ``None``; the process runtime is the fallback for a call that
    carries none.
    """
    if call is not None and hasattr(call, "store"):
        return call.store
    from precis.tools import core

    if core._runtime is not None:
        return core._runtime.store
    try:
        return core._get_runtime().store
    except Exception as exc:  # noqa: BLE001 - no runtime reads as no database
        log.warning("load: no runtime store (%s)", type(exc).__name__)
        return None


class Load(LoadActions):
    """Model availability, quota headroom, local inference and cluster host load."""

    def _source(self, call: Any, *, live: bool) -> PgLoadSource:
        return PgLoadSource(_resolve_store(call), live=live)


__all__ = ["Load", "_interpret_query", "_row_matches"]
