"""STATUS of known records, alone or as a filter over live records.

Replaces the ``status_of`` group of ``precis.todorows``: ``status.statuses_of``
and ``status.status_pairs`` (``statuses``), ``status.status_value`` and
``status.first_status`` (``status``), ``status.title_and_status``,
``status.status_and_hidden_comments``, ``status.live_nonterminal_todo``,
``status.done_todo_parts_count``, ``status.paused_record_marker``,
``status.live_record_statuses``, ``status.gripe_awaiting_ruling``,
``queues.live_unresolved_records``, ``queues.nonterminal_todo_ids`` and
``queues.terminal_todo_ids`` (all through ``live_statuses``).

STATUS is a single namespace on core: a record has at most one ``STATUS:``
tag. The old tables allowed several, and their readers took any one. A
record without one is ``open``, as the old readers' default said. Core
returns unexpired taggings only.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from typing import Any

from mcp_dispatch_pg import Content, Record

from precis.todocore import read
from precis.todocore import tags as todocore_tags

_STATUS = "STATUS:"
OPEN = "open"


def status(row: Record) -> str | None:
    """The record's STATUS value, or None without one."""
    for name in row.tags:
        if name.startswith(_STATUS):
            return name[len(_STATUS) :]
    return None


def status_or_open(row: Record) -> str:
    """The record's STATUS value, ``open`` without one."""
    found = status(row)
    return OPEN if found is None else found


def statuses(content: Content, ids: Iterable[int]) -> dict[int, str]:
    """``{id: STATUS}`` for the readable records among ids that carry one."""
    return {
        id: found
        for id, row in read.records(content, ids).items()
        if (found := status(row)) is not None
    }


def live_statuses(
    content: Content,
    ids: Iterable[int],
    *,
    types: Sequence[str] | None = None,
    among: Collection[str] | None = None,
    outside: Collection[str] = (),
) -> dict[int, Record]:
    """The live records among ids whose STATUS (``open`` without one) passes.

    ``among`` keeps only those statuses; ``outside`` drops those statuses.
    """
    return {
        id: row
        for id, row in read.live(content, ids, types=types).items()
        if (among is None or status_or_open(row) in among)
        and status_or_open(row) not in outside
    }


def title_and_status(content: Content, id: int) -> tuple[str | None, str] | None:
    """``(title, STATUS or open)`` of the record, retired included, or None."""
    row = read.one(content, id)
    return None if row is None else (row.title, status_or_open(row))


def status_and_hidden_comments(
    content: Content, id: int
) -> tuple[str | None, Any] | None:
    """``(STATUS or None, metadata hidden_comments or [])`` of the record, or None."""
    row = read.one(content, id)
    if row is None:
        return None
    hidden = read.value(row, "hidden_comments")
    return status(row), [] if hidden is None else hidden


def awaiting_ruling(
    content: Content, id: int, ask_tag: str, settled: Collection[str]
) -> bool:
    """Whether a live gripe carries the OPEN ``ask_tag`` at a status not settled."""
    row = live_statuses(content, [id], types=["gripe"], outside=settled).get(id)
    return row is not None and ask_tag in todocore_tags.open_names(row)
