"""Activity for an authenticated reader of Todos and Gripes, including retained issues."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from mcp_dispatch_pg.read import history

from precis import tool_ledger
from precis.content import core_kinds, gate, registry
from precis.content.job_reader import Attempt, attempts, recent_parents
from precis.content.reader import _Reader, open_reader
from precis.workers.task_log import mask

if TYPE_CHECKING:
    from precis.content.handler import ContentHandler
    from precis.content.types import Record
    from precis.store import Store

_ACTIONS = {
    "put": "Created",
    "edit": "Edited",
    "link": "Added a link",
    "unlink": "Removed a link",
    "tag": "Changed tags",
    "restore": "Restored",
    "flow:attempt": "Workflow attempt",
}


@dataclass(frozen=True, slots=True)
class Entry:
    at: datetime
    handle: str
    title: str
    actor: str
    action: str
    attempt: Attempt | None = None


@dataclass(frozen=True, slots=True)
class Log:
    title: str
    entries: tuple[Entry, ...]


def _subjects(
    reader: _Reader, door: ContentHandler, handle: str, parents: set[int]
) -> list[Record]:
    content = door._content()
    if handle:
        match = re.fullmatch(r"(td|gr)([1-9][0-9]{0,17})", handle)
        if not match:
            raise LookupError
        candidates = content.get(
            int(match[2]), view="keywords", follow=False, mark=None
        )
    else:
        recent = content.find(types="todo", view="keywords", order="edited", limit=60)
        assert isinstance(recent, list)
        candidates = [*recent, *reader._retained(door, "", limit=40)]
        missing = parents - {row.id for row in candidates}
        if missing:
            candidates.extend(
                content.get(sorted(missing), view="keywords", follow=False, mark=None)
            )
    rows = [
        r
        for r in candidates
        if r.type in ("todo", "gripe")
        and r.root is None
        and not r.retired_at
        and (not handle or r.handle == handle)
    ]
    subjects = reader._visible(door, rows)
    if handle and not subjects:
        raise LookupError
    return subjects


def read_log(store: Store, login: str, *, handle: str = "") -> Log:
    """Judge each subject before retrieving events. Never expose raw payloads."""
    with open_reader(store, login) as (reader, conn):
        who = gate.principal(viewer=reader.viewer)
        if "todo" not in core_kinds() - who.disabled or who.credential is not None:
            raise LookupError
        door = registry.handler_class("todo")(
            store.pool, actor=reader.viewer, viewer=reader.viewer, groups=reader.groups
        )
        with door._request() as content:
            records = _subjects(
                reader, door, handle, set() if handle else recent_parents(reader, conn)
            )
            if not records:
                return Log("", ())
            by_id = {r.id: r for r in records}
            entries = []

            def add(
                subject: int,
                at: datetime,
                actor: str,
                action: str,
                attempt: Attempt | None = None,
            ) -> None:
                row = by_id[subject]
                entries.append(
                    Entry(
                        at,
                        row.handle,
                        mask(row.title or ""),
                        mask(actor),
                        mask(action),
                        attempt,
                    )
                )

            # Read events only. Content.history also fetches past record bodies.
            ids = list(by_id)
            events = history(
                conn, ids=ids, viewer=reader.viewer, groups=reader.groups, n=100
            )
            for event in events:
                if event.record is not None and event.record in by_id:
                    add(
                        event.record,
                        event.at,
                        event.actor,
                        _ACTIONS.get(event.event, event.event),
                    )
            if handle:
                root = records[0]
                if not any(e.event == "put" for e in events):
                    add(root.id, root.created_at, root.created_by, "Created")
                for comment in reader._comments(door, root):
                    add(
                        root.id,
                        comment.created_at,
                        comment.created_by,
                        f"Commented · {comment.handle}",
                    )
                for tag in content.tags(ids, namespaces="STATUS"):
                    add(tag.record, tag.set_at, tag.set_by, "Set " + tag.name)
            for subject, at, actor, action in tool_ledger.record_calls(
                conn, {r.id: r.type for r in records}
            ):
                add(subject, at, actor, action)
            for subject, job in attempts(reader, conn, ids, detail=bool(handle)):
                add(subject, job.at, job.actor, job.action, job)
            entries.sort(key=lambda e: e.at, reverse=True)
            return Log(
                mask(records[0].title or handle) if handle else "",
                tuple(entries if handle else entries[:100]),
            )
