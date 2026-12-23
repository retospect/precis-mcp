"""Read record and parent pauses for a claim pass in its borrowed transaction.

A run snapshot shares one batch read between record and parent gates.
After acquiring run locks a nested snapshot reads fresh tags. Parallel
claimers never share connection-bound records. Raced-in ids read a new batch.
"""

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from precis import jobapi
from precis.jobrows import pause
from precis.jobrun import Run
from precis.store._todo_sql import (
    _DOABLE_EXCLUSION_TAGS,
    SERVES_PARENT_WAIT_KEY,
    _doable_exclusion_clause,
)
from precis.todo import TERMINAL_TODO_STATUSES

_snapshot: ContextVar[tuple[Any, dict[int, set[str]], set[int]] | None] = ContextVar(
    "claim_pause_snapshot", default=None
)


def _run_tags(
    connection: Any, runs: Sequence[Run], *, fresh: bool = False
) -> tuple[dict[int, set[str]], set[int]]:
    from mcp_dispatch_pg.read import tags_of

    from precis.content import bind

    ids = sorted(
        {id for run in runs for id in (run.record, run.parent) if id is not None}
    )
    cached = None if fresh else _snapshot.get()
    if cached is not None and cached[0] is connection and set(ids) <= cached[1].keys():
        return cached[1], cached[2]
    tags: dict[int, set[str]] = {id: set() for id in ids}
    terminal: set[int] = set()
    if not ids:
        return tags, terminal
    records = bind(connection, actor=jobapi.WORKER_ACTOR).get(
        ids, follow=False, mark=None
    )
    live = {r.id for r in records if r.retired_at is None}
    terminal = {
        r.id
        for r in records
        if any(f"STATUS:{status}" in r.tags for status in TERMINAL_TODO_STATUSES)
    }
    for tag in tags_of(connection, ids=ids):
        if tag.record not in live:
            continue
        value = tag.value
        if (
            value == "child-failed"
            or any(
                value.startswith(pattern) if pattern.endswith(":") else value == pattern
                for pattern in _DOABLE_EXCLUSION_TAGS
            )
            or (value.startswith("claimed-by:") and tag.expires_at is not None)
        ):
            tags[tag.record].add(value)
    return tags, terminal


@contextmanager
def run_snapshot(
    connection: Any, runs: Sequence[Run], *, fresh: bool = False
) -> Iterator[None]:
    """Share a batch of current core tags between the two pause predicates."""
    tags, terminal = _run_tags(connection, runs, fresh=fresh)
    token = _snapshot.set((connection, tags, terminal))
    try:
        yield
    finally:
        _snapshot.reset(token)


def paused_records(connection: Any, runs: Sequence[Run]) -> set[int]:
    """Return run ids whose live record carries any exclusion tag or live lease.

    A terminal STATUS and a served wait never exempt the run's own record.
    """
    if jobapi.on_run():
        tags, _terminal = _run_tags(connection, runs)
        return {
            run.id for run in runs if run.record is not None and tags.get(run.record)
        }
    ids = sorted({run.record for run in runs if run.record is not None})
    if not ids:
        return set()
    rows = pause.pause_tags(
        connection,
        ids=ids,
        doable_exclusion_sql=_doable_exclusion_clause("t", "rt"),
        terminal_todo_statuses=sorted(TERMINAL_TODO_STATUSES),
    )
    paused = {int(ref_id) for ref_id, _tag, _terminal in rows}
    return {run.id for run in runs if run.record in paused}


def _serves(run: Run, tag: str) -> bool:
    """Only an intact declaration can exempt a run from its parent's wait."""
    return (
        tag.startswith("waiting-for:")
        and isinstance(run.data, Mapping)
        and tag == run.data.get(SERVES_PARENT_WAIT_KEY)
    )


def paused_parents(connection: Any, runs: Sequence[Run]) -> set[int]:
    """Return run ids gated by a parent's pause, except the wait each run serves.

    Finished parents and retired parents gate nothing. Every other exclusion
    tag or live lease still gates a run that declares a served wait.
    """
    if jobapi.on_run():
        core_tags, terminal = _run_tags(connection, runs)
        return {
            run.id
            for run in runs
            if run.parent is not None
            and run.parent not in terminal
            and any(not _serves(run, tag) for tag in core_tags.get(run.parent, ()))
        }
    ids = sorted({run.parent for run in runs if run.parent is not None})
    if not ids:
        return set()
    rows = pause.pause_tags(
        connection,
        ids=ids,
        doable_exclusion_sql=_doable_exclusion_clause("t", "rt"),
        terminal_todo_statuses=sorted(TERMINAL_TODO_STATUSES),
    )
    tags: dict[int, set[str]] = {}
    for ref_id, tag, terminal in rows:
        if not terminal:
            tags.setdefault(int(ref_id), set()).add(str(tag))
    return {
        run.id
        for run in runs
        if run.parent is not None
        and any(not _serves(run, tag) for tag in tags.get(run.parent, ()))
    }
