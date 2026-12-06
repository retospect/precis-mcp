"""Read record and parent pauses for a claim pass in its borrowed transaction."""

from collections.abc import Sequence
from typing import Any

from precis.jobrows import pause
from precis.jobrun import Run
from precis.store._todo_sql import SERVES_PARENT_WAIT_KEY, _doable_exclusion_clause
from precis.todo import TERMINAL_TODO_STATUSES


def paused_records(connection: Any, runs: Sequence[Run]) -> set[int]:
    """Return run ids whose live record carries any exclusion tag or live lease.

    A terminal STATUS and a served wait never exempt the run's own record.
    """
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


def paused_parents(connection: Any, runs: Sequence[Run]) -> set[int]:
    """Return run ids gated by a parent's pause, except the wait each run serves.

    Finished parents and retired parents gate nothing. Every other exclusion
    tag or live lease still gates a run that declares a served wait.
    """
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
        and any(
            not (
                tag.startswith("waiting-for:")
                and tag == (run.data or {}).get(SERVES_PARENT_WAIT_KEY)
            )
            for tag in tags.get(run.parent, ())
        )
    }
