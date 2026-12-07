"""Fields of known records: kind, title, parent, priority, metadata, times.

Replaces the ``fields_of`` group of ``precis.todorows``: ``identity.kind_and_retired``
(and its duplicates ``parent_kind_and_retired``, ``parent_record_identity``),
``identity.priorities_of``, ``identity.live_title_of``, ``identity.live_quest_ids``,
``identity.live_todo_records``, ``identity.live_memory``, ``identity.title``,
``identity.parent_id``, ``identity.priority`` and ``tree.live_parent_identity``.

The old metadata column is split on core: object keys are ``Record.data``, and
the keys the copy moved to state (``port.state_keys()`` in the copy's SQL) are
``Record.state`` under a module prefix. ``meta`` joins them back under their old
names. Priority is a ``PRIO:<n>`` tag on core.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

from mcp_dispatch_pg import Content, Record
from psycopg import Connection

from precis import jobapi

#: Old metadata keys the copy moved to state, with their state key.
STATE_KEYS: dict[str, str] = {
    **{
        key: "paper." + key
        for key in (
            "bib_parse_version",
            "bib_retag_version",
            "si_fetch",
            "si_checked_at",
            "pdf_preview_refetch",
            "markup_refetch",
            "oa_requeued",
        )
    },
    **{key: "structure." + key for key in ("last_relax", "last_electronic", "last_tc")},
    "claim_review_required": "provenance.claim_review_required",
    **{
        key: "quest." + key
        for key in ("tick_count", "asked_count", "plan_tick_resume_streak")
    },
    **{
        key: "factory." + key
        for key in (
            "pipeline",
            "dispatch",
            "halt",
            "breaker",
            "llm_tier",
            "llm_band_claimed_at",
            "llm_band_failures",
            "last_parked_at",
            "unpark_attempts",
        )
    },
    **{
        key: "core." + key
        for key in ("auto_check", "conflict_search_claimed_at", "tagline_claimed_at")
    },
}

_PRIO = "PRIO:"


def on_core(kind: str) -> bool:
    """Whether reads of ``kind`` go to core: the runtime's kind switch."""
    from precis.content import core_kind_for

    return core_kind_for(kind) is not None


def reader(connection: Connection[Any]) -> Content:
    """Content on the caller's connection for factory reads: worker actor, no viewer."""
    from precis.content import bind

    return bind(connection, actor=jobapi.WORKER_ACTOR)


def records(content: Content, ids: Iterable[int]) -> dict[int, Record]:
    """Read records by id, retired ones included, without following replacements.

    Missing and unreadable ids are absent from the result.
    """
    asked = list(dict.fromkeys(ids))
    if not asked:
        return {}
    return {row.id: row for row in content.get(asked, follow=False)}


def live(
    content: Content, ids: Iterable[int], *, types: Sequence[str] | None = None
) -> dict[int, Record]:
    """Read the live records among ids, optionally of the given types only."""
    return {
        id: row
        for id, row in records(content, ids).items()
        if row.retired_at is None and (types is None or row.type in types)
    }


def priority(row: Record) -> int | None:
    """The record's priority from its ``PRIO:<n>`` tag, or None without one."""
    for tag in row.tags:
        if tag.startswith(_PRIO) and tag[len(_PRIO) :].lstrip("-").isdigit():
            return int(tag[len(_PRIO) :])
    return None


def meta(row: Record) -> dict[str, Any]:
    """The old metadata object: data keys plus state keys under their old names."""
    joined: dict[str, Any] = dict(row.data) if isinstance(row.data, dict) else {}
    for old, key in STATE_KEYS.items():
        if key in row.state:
            joined[old] = row.state[key]
    return joined


def updated_at(row: Record) -> datetime:
    """The old ``updated_at``: the latest of the copied clock and core edits."""
    times = [row.created_at]
    if row.edited_at is not None:
        times.append(row.edited_at)
    copied = row.state.get("core.updated_at")
    if isinstance(copied, str):
        times.append(datetime.fromisoformat(copied))
    return max(times)
