"""Owner dashboard projections. Never return raw run parameters or event payloads."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from mcp_dispatch_pg.read import body

from precis import jobrun
from precis.content import bind, core_kinds, gate
from precis.content.reader import open_reader
from precis.handlers.job import _JobDoor
from precis.workers import task_log
from precis.workers.fleet import Worker, snapshot

if TYPE_CHECKING:
    from mcp_dispatch_pg import Record
    from psycopg import Connection

    from precis.content.reader import _Reader
    from precis.store import Store


@dataclass(frozen=True)
class Job:
    handle: str
    kind: str
    status: str
    host: str
    todo: str
    title: str
    created: datetime
    started: datetime | None
    finished: datetime | None
    attempt: int
    answer: str = ""


@dataclass(frozen=True)
class Attempt:
    at: datetime
    actor: str
    action: str
    job: str
    model: str = ""
    prompt: str = ""
    answer: str = ""
    exchanges: tuple[task_log.Exchange, ...] = ()
    link: bool = True


def _principal(viewer: str) -> gate.Principal:
    who = gate.principal(viewer=viewer)
    if "job" in who.disabled or who.credential is not None:
        raise LookupError
    return who


def _visible(
    reader: _Reader, door: _JobDoor, who: gate.Principal, ids: set[int]
) -> dict[int, Record]:
    if not ids:
        return {}
    rows = door._content().get(sorted(ids), view="keywords", follow=False, mark=None)
    allowed = [
        r
        for r, verdict in zip(rows, gate.check_read(who, rows, door=door), strict=True)
        if verdict is None and r.retired_at is None and r.root is None
    ]
    return {r.id: r for r in reader._owners(door, allowed)}


def _field(data: object, key: str) -> str:
    value = data.get(key) if isinstance(data, dict) else None
    return task_log.mask(value) if isinstance(value, str) else ""


def _outputs(
    reader: _Reader,
    conn: Connection,
    door: _JobDoor,
    who: gate.Principal,
    runs: list[jobrun.Run],
) -> dict[int, tuple[str, str]]:
    """Read the answer pieces together and match each retry's claim window."""
    roots = sorted(
        {
            r.record
            for r in runs
            if r.job_type == "llm_task"
            and r.state == "succeeded"
            and r.record is not None
        }
    )
    if not roots:
        return {}
    pieces = body(
        conn,
        roots=roots,
        types=["job_result"],
        viewer=reader.viewer,
        groups=reader.groups,
    )
    if not pieces:
        return {}
    rows = door._content().get([p.record.id for p in pieces], follow=False, mark=None)
    verdicts = gate.check_read(who, rows, door=door)
    allowed = reader._owners(
        door, [r for r, v in zip(rows, verdicts, strict=True) if v is None]
    )
    visible = {r.id for r in allowed}
    outputs = {}
    for run in runs:
        if (
            run.record not in roots
            or run.job_type != "llm_task"
            or run.state != "succeeded"
            or run.claimed_at is None
            or run.finished_at is None
        ):
            continue
        found = [
            r
            for r in rows
            if r.root == run.record
            and run.claimed_at <= r.created_at <= run.finished_at
        ]
        if len(found) != 1:
            continue
        result = found[0]
        if (
            result.id not in visible
            or result.retired_at
            or result.edited_at
            or result.title != "Model answer"
        ):
            continue
        host = run.claimed_by.host if run.claimed_by else run.served_host
        if host and _field(result.data, "host") not in ("", host):
            continue
        outputs[run.id] = _field(result.data, "model"), task_log.mask(result.text or "")
    return outputs


def _exchanges(
    reader: _Reader, door: _JobDoor, who: gate.Principal, runs: list[jobrun.Run]
) -> dict[int, tuple[task_log.Exchange, ...]]:
    """Batch all referenced records before allowing a tool result into the page."""
    requested: set[str] = set()

    def collect(handle: str) -> bool:
        requested.add(handle)
        return True

    captures = {run.id: task_log.read(run, permitted=collect) for run in runs}
    if not requested:
        return captures
    records = _visible(reader, door, who, {int(handle[2:]) for handle in requested})
    enabled = core_kinds() - who.disabled
    allowed = {
        r.handle
        for r in records.values()
        if r.type in enabled and r.handle in requested
    }
    if allowed != requested:
        return {r.id: task_log.read(r, permitted=allowed.__contains__) for r in runs}
    return captures


def _permitted(
    reader: _Reader, door: _JobDoor, who: gate.Principal, runs: list[jobrun.Run]
) -> list[jobrun.Run]:
    records = _visible(
        reader, door, who, {r.record for r in runs if r.record is not None}
    )
    # These background steps deliberately have no job record. As on the
    # job door only an unscoped reader can see them. Never use a missing
    # or inaccessible record as permission to show a regular job.
    steps = {"run_slice", "land_slice", "llm_ro", "llm_code"}
    return [
        r
        for r in runs
        if r.parent is not None
        and (
            (r.record is None and r.job_type in steps and who.credential is None)
            or (
                r.record is not None
                and r.record in records
                and records[r.record].type == "job"
            )
        )
    ]


def recent_parents(reader: _Reader, conn: Connection) -> set[int]:
    """Include activity on older tasks even when the worker didn't edit them."""
    try:
        who = _principal(reader.viewer)
    except LookupError:
        return set()
    door = _JobDoor(
        bind(conn, actor=reader.viewer, viewer=reader.viewer, groups=reader.groups)
    )
    runs = jobrun.runs(
        conn, jobrun.Where(job_type=("llm_task", "llm_ro", "llm_code")), limit=30
    )
    return {
        r.parent for r in _permitted(reader, door, who, runs) if r.parent is not None
    }


def attempts(
    reader: _Reader, conn: Connection, parents: list[int], *, detail: bool
) -> list[tuple[int, Attempt]]:
    """Activity under already authorized roots, with model text only on one focus."""
    if not parents:
        return []
    try:
        who = _principal(reader.viewer)
    except LookupError:
        return []
    focused = detail and len(parents) == 1

    runs = jobrun.runs(conn, jobrun.Where(parent=parents), limit=30 if focused else 100)
    door = _JobDoor(
        bind(conn, actor=reader.viewer, viewer=reader.viewer, groups=reader.groups)
    )
    runs = _permitted(reader, door, who, runs)
    outputs = _outputs(reader, conn, door, who, runs) if focused else {}
    captures = _exchanges(reader, door, who, runs) if focused else {}
    result: list[tuple[int, Attempt]] = []
    for run in runs:
        if run.parent is None or run.parent not in parents:
            continue
        holder = run.claimed_by
        actor = f"{holder.host}/{holder.process}" if holder else run.created_by
        prompt = model = answer = ""
        exchanges = captures.get(run.id, ())
        if focused and run.job_type == "llm_task":
            model, answer = outputs.get(run.id, ("", ""))
            # A saved copy must never bypass the result's own visibility.
            if run.state == "succeeded" and not answer:
                exchanges = ()
            if not exchanges:
                prompt = _field(run.params, "prompt")
            else:
                model = answer = ""
        entry = Attempt(
            run.finished_at or run.started_at or run.created_at,
            task_log.mask(actor),
            task_log.mask(f"{run.job_type} · attempt {run.attempt} · {run.state}"),
            f"jo{run.id}",
            model,
            prompt,
            answer,
            exchanges,
            run.record is not None,
        )
        result.append((run.parent, entry))
    return result


def read_workers(store: Store, login: str) -> tuple[Worker, ...]:
    """The portal admits only the primary account before this lookup."""
    with open_reader(store, login) as (reader, conn):
        _principal(reader.viewer)
        return snapshot(conn)


def read_jobs(
    store: Store, login: str, *, todo: str = "", handle: str = "", state: str = ""
) -> tuple[Job, ...]:
    """A bounded queue page. Judge jobs, parents and any result independently."""
    if (todo and not re.fullmatch(r"td[1-9][0-9]{0,17}", todo)) or (
        handle and not re.fullmatch(r"jo[1-9][0-9]{0,17}", handle)
    ):
        raise LookupError
    states = {
        "": None,
        "active": jobrun.LIVE,
        "failed": ("failed", "timed-out"),
        "succeeded": ("succeeded",),
    }
    if state not in states:
        raise ValueError
    with open_reader(store, login) as (reader, conn):
        who = _principal(reader.viewer)
        content = bind(
            conn, actor=reader.viewer, viewer=reader.viewer, groups=reader.groups
        )
        door = _JobDoor(content)
        parent = int(todo[2:]) if todo else None
        runs = jobrun.runs(
            conn,
            jobrun.Where(
                parent=parent,
                ids=[int(handle[2:])] if handle else None,
                # A bookmarked attempt can finish after the active list was rendered.
                states=None if handle else states[state],
            ),
            limit=100,
        )
        ids = {n for run in runs for n in (run.record, run.parent) if n is not None}
        if parent:
            ids.add(parent)
        # An authorized job does not confer access to its todo or vice versa.
        visible = _visible(reader, door, who, ids)
        todos = {
            n: r
            for n, r in visible.items()
            if r.type == "todo" and "todo" in core_kinds()
        }
        if parent and parent not in todos:
            raise LookupError
        jobs = []
        for run in runs:
            if (
                run.record is None
                or run.record not in visible
                or visible[run.record].type != "job"
            ):
                continue
            task = todos.get(run.parent) if run.parent else None
            answer = ""
            if handle:
                _, answer = _outputs(reader, conn, door, who, [run]).get(
                    run.id, ("", "")
                )
            jobs.append(
                Job(
                    f"jo{run.id}",
                    run.job_type,
                    run.state,
                    run.claimed_by.host
                    if run.claimed_by
                    else run.served_host or run.target_host or "",
                    task.handle if task else "",
                    (task.title or "") if task else "",
                    run.created_at,
                    run.started_at,
                    run.finished_at,
                    run.attempt,
                    answer,
                )
            )
            if len(jobs) == 30:
                break
        if handle and not jobs:
            raise LookupError
        return tuple(jobs)
