"""Todo placement, eligibility and inherited skills.

Moving a todo changes one parent. Quarantine follows the entire parent
chain, including retired ancestors, so removing a tag or temporarily
retiring an ancestor cannot route untriaged work into the factory.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from importlib import import_module
from importlib.resources import files
from typing import TYPE_CHECKING, Any

from mcp_dispatch import DispatchError
from mcp_dispatch_pg import Content, Record
from psycopg import Connection

from precis.content import gate, placement
from precis.docstore.core import doable_ids as doable_ids
from precis.docstore.core import quarantine_root as quarantine_root
from precis.docstore.core import triage_candidates as triage_candidates
from precis.errors import BadInput, Conflict, Denied, NotFound, Upstream
from precis.protocol import Response
from precis.todo import TERMINAL_TODO_STATUSES
from precis.todocore import links, plan, read, status, write

if TYPE_CHECKING:
    from precis.content.handler import ContentHandler


ROOT = "todo-root:gripes"
TRIAGE = "sk:gripe-triage"
_LOCK = "precis.todo.placement"


def _lock(conn: Connection[Any]) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (_LOCK,))


def require_dispatchable(conn: Connection[Any], todo_id: int) -> None:
    """Hold placement stable until the dispatch or claim commits."""
    _lock(conn)
    if quarantine_root(conn, todo_id) is not None:
        raise Denied(
            "Untriaged gripes cannot be dispatched or claimed",
            next="triage the issue and move it to a project first",
        )


def _reserved(tags: Sequence[str]) -> bool:
    return any(
        t in {"plan-root", "factory:build"} or t.startswith("claimed-by:") for t in tags
    )


def claim_rule(
    who: gate.Principal, content: Content, write: gate.Write, door: gate.Door
) -> None:
    if _reserved(write.add):
        for subject in write.subjects:
            require_dispatchable(content._connection, subject.id)
    if write.verb == "delete" and any(
        quarantine_root(content._connection, row.id) == row.id for row in write.subjects
    ):
        raise Denied(
            "The Gripes root is permanent", next="close an individual issue instead"
        )


def _root(content: Content) -> Record:
    _lock(content._connection)
    rows = content.get(ROOT, follow=False)
    if rows:
        root = rows[0]
        if root.type != "todo" or root.parent or root.root or root.retired_at:
            raise BadInput(
                "Invalid Gripes root", next="repair the todo-root:gripes alias"
            )
    else:
        root = content.put(
            "todo",
            title="Gripes",
            text="Incoming issues for triage.",
            tags=["STATUS:open"],
            names=[("todo-root", "gripes")],
        )
    skills = content.get(TRIAGE, follow=False)
    if not skills:
        text = (
            files("precis.flow.roles")
            .joinpath("gripe-triage.md")
            .read_text(encoding="utf-8")
        )
        skill = content.put(
            "skill", title="gripe-triage", text=text, names=[("sk", "gripe-triage")]
        )
    else:
        skill = skills[0]
    if skill.type != "skill" or skill.retired_at:
        raise BadInput("Invalid triage skill", next="repair the sk:gripe-triage alias")
    content.ensure_link(root.id, skill.id, "uses-skill")
    return root


def place(content: Content, placed: Record | None, tags: list[str]) -> Record | None:
    if "gripe" in tags:
        if placed:
            raise BadInput("Gripes are placed automatically", next="omit parent_id")
        placed = _root(content)
    if placed and _reserved(tags):
        require_dispatchable(content._connection, placed.id)
    return placed


def placement_change(
    handler: ContentHandler,
    content: Content,
    source: Record,
    target: str | int,
    *,
    remove: bool = False,
) -> int | None:
    """A placement is structural, never a 'parent' graph edge."""
    _lock(content._connection)
    content.lock([source.id], wait=True)
    source = content.get(source.id, follow=False)[0]
    if (
        source.retired_at
        or quarantine_root(content._connection, source.id) == source.id
    ):
        raise Denied("Cannot move this root", next="move a live child todo")
    if plan.plan_root(content, source.id) and not handler._principal().system:
        raise Denied(
            "Only the factory may move plan work", next="link the existing todo instead"
        )
    destination = placement.parent(handler, content, target)
    if source.id in {r.id for r in plan.chain(content, destination.id)}:
        raise BadInput("A todo cannot contain itself", next="choose a different parent")
    if remove:
        if source.parent != destination.id:
            raise BadInput(
                "Not the current parent",
                next="read the current parent before detaching",
            )
        parent = None
    else:
        require_dispatchable(content._connection, destination.id)
        parent = destination.id
    return parent


def move(
    handler: ContentHandler,
    content: Content,
    source: Record,
    target: str | int,
    *,
    remove: bool,
) -> Response:
    parent = placement_change(handler, content, source, target, remove=remove)
    row = content.edit(source.id, parent=parent, expect=source.hash)
    return Response(
        body=f"Moved {row.handle} "
        + (f"under td{parent}" if parent else "to top level"),
        ref_id=row.id,
    )


def expand(
    handler: ContentHandler, record: Record, viewer: gate.Principal
) -> list[Record | str]:
    content = handler._content()
    result: list[Record | str] = []
    ancestors = plan.chain(content, record.id)
    inherited = [r.id for r in ancestors[1:] if gate.readable(viewer, r, door=handler)]
    if inherited:
        ids = sorted(
            {e.dst for e in content.links(inherited, types="uses-skill") if e.dst}
        )
        if ids:
            result.extend(r for r in content.get(ids, mark=None) if not r.retired_at)
    active: list[str] = []
    done = 0
    offset = 0
    while True:
        rows = content.find(
            types="todo", parent=record.id, view="keywords", offset=offset, limit=100
        )
        assert isinstance(rows, list)
        visible = [
            r
            for r, mask in zip(
                rows, gate.check_read(viewer, rows, door=handler), strict=True
            )
            if not mask
        ]
        blocked = {
            e.src
            for e, _ in links.blockers(
                content, [r.id for r in visible], outside=TERMINAL_TODO_STATUSES
            )
        }
        for row in visible:
            state = status.status_or_open(row)
            if state in TERMINAL_TODO_STATUSES:
                done += 1
            elif len(active) < 20:
                state = "blocked" if row.id in blocked else state
                active.append(
                    f"[{state}] {row.handle} {' '.join((row.title or '').splitlines())}"
                )
        if len(rows) < 100:
            break
        offset += len(rows)
    if done:
        active.append(f"({done} done)")
    if active:
        result.append("\n".join(active))
    return result


def triage_snapshot(conn: Connection[Any], td: int) -> dict[str, Any]:
    """Capture the exact proposed subject before starting a read-only review."""
    row = read.one(read.reader(conn), td)
    if row is None or row.retired_at is not None or row.type != "todo":
        raise NotFound(f"td{td} is absent", next="choose a live todo")
    return {
        "expect": row.hash.hex(),
        "parent": row.parent,
        "status": status.status_or_open(row),
    }


def _python_source(address: str) -> None:
    """Check a standalone Python address without mistaking a gone stub for code."""
    try:
        nav = import_module("precis_codenav.python")
    except ImportError as exc:
        raise Upstream(
            "Python code reader unavailable",
            next="install the codenav plugin before triage",
        ) from exc
    try:
        parsed = nav._parse_id(nav.roots.unprefixed("python", address))
        if not parsed.file and not parsed.qualname:
            raise ValueError("A repository listing is not a definition")
        repo = nav.roots.resolve(nav.roots.configured(), parsed.alias)
        checkout = nav.Checkout(nav.RepoCache(), repo)
        hit, param = nav.identity.resolve(checkout, parsed, None)
        if isinstance(hit, str) or param or hit[0].parse_error:
            raise ValueError("Expected one current definition")
        if not nav._plain(parsed, hit, None, "source").strip():
            raise ValueError("Empty source")
    except (ValueError, OSError, DispatchError) as exc:
        raise NotFound(
            "The proposed code anchor did not resolve",
            next="read the current source for one Python definition",
        ) from exc


def _anchor(content: Content, address: Any) -> int | str:
    if (
        not isinstance(address, str)
        or not re.fullmatch(r"py[1-9][0-9]{0,17}|python:\S+", address)
        or len(address) > 1024
        or gate.masked(address) != address
    ):
        raise BadInput(
            "Triage needs a readable code anchor",
            next="choose one py id or python: source address",
        )
    records = content.get(address, follow=False, mark=None)
    if records:
        row = records[0]
        if row.retired_at or row.type not in {"python", "python_anchor", "code_anchor"}:
            raise NotFound(
                "The code anchor is unavailable", next="choose a live code record"
            )
        return row.id
    if address.startswith("python:"):
        _python_source(address)
        return address
    raise NotFound("The code anchor is unavailable", next="choose a live code record")


def complete_triage(
    conn: Connection[Any], td: int, outcome: str, summary: str, receipt: dict[str, Any]
) -> None:
    """Commit a reviewed filing once. Already moved or closed subjects stay untouched.

    Check the source checkout before acquiring placement locks. Recheck all
    database facts under the locks, including the version seen before review.
    A named edge can preserve a DB-free Python address.
    """
    if outcome not in ("OK", "NOISE") or not summary.strip():
        raise BadInput(
            "Invalid triage outcome", next="supply OK or NOISE with a summary"
        )
    content = read.reader(conn)
    with conn.transaction():
        if quarantine_root(conn, td) in (None, td):
            return
        before = read.one(content, td)
        if (
            not before
            or before.retired_at
            or status.status_or_open(before) in TERMINAL_TODO_STATUSES
        ):
            return
        anchor = None
        target = None
        keys = [td]
        if outcome == "OK":
            handle = receipt.get("target_plan")
            if not isinstance(handle, str) or not re.fullmatch(
                "td[1-9][0-9]{0,17}", handle
            ):
                raise BadInput(
                    "Triage needs a project parent", next="choose one live td handle"
                )
            target = int(handle[2:])
            destination = read.one(content, target)
            if not destination or destination.type != "todo" or destination.retired_at:
                raise NotFound(
                    "The destination is unavailable", next="choose a live todo"
                )
            keys.append(target)
            anchor = _anchor(content, receipt.get("code_anchor"))
            if isinstance(anchor, int):
                keys.append(anchor)
        _lock(conn)
        content.lock(sorted(set(keys)), wait=True)
        if quarantine_root(conn, td) in (None, td):
            return
        row = read.one(content, td)
        if (
            row is None
            or row.retired_at
            or status.status_or_open(row) in TERMINAL_TODO_STATUSES
        ):
            return
        snapshot = receipt.get("triage_snapshot")
        if (
            row.type != "todo"
            or not isinstance(snapshot, dict)
            or snapshot.get("parent") != row.parent
            or snapshot.get("status") != status.status_or_open(row)
            or snapshot.get("expect") != row.hash.hex()
        ):
            raise Conflict(
                "The filing changed after review",
                next="read the current todo and repeat triage",
            )
        if target is not None:
            require_dispatchable(conn, target)
            chain = plan.chain(content, target)
            if (
                not chain
                or len(chain) >= placement.MAX_DEPTH
                or any(
                    r.type != "todo"
                    or r.retired_at
                    or r.id == td
                    or status.status_or_open(r) in TERMINAL_TODO_STATUSES
                    for r in chain
                )
            ):
                raise BadInput(
                    "The proposed parent is not an active project",
                    next="choose an open todo outside quarantine",
                )
            if isinstance(anchor, int):
                if _anchor(content, receipt.get("code_anchor")) != anchor:
                    raise Conflict(
                        "The code anchor changed",
                        next="read the new definition and repeat triage",
                    )
                content.ensure_link(td, anchor, "see-also")
            else:
                assert isinstance(anchor, str)
                content.link(td, "see-also", anchor)
            content.edit(td, parent=target, expect=row.hash)
        else:
            content.tag(td, add=["STATUS:won't-do"])
        write.append_comment(
            content,
            td,
            gate.masked(f"Triage {outcome}. {summary.strip()}"),
            meta={"triage": outcome},
        )
