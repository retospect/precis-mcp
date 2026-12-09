"""One core gripe close: every writer that closes a gripe calls ``cascade``.

The old handler ran its referrer cascade inside its own ``tag`` verb, so
every writer that went around that verb (the deploy verifier, the fix
writeback) lost it or had to call it a second time. On core nothing ran
it at all (gr8887631). The class is "gripe state is moved by several
writers with different rules"; the fix is one core gripe module that every
writer calls. This slice holds the close; filing, commenting, resolving
and unparking join it as further functions here, each taking the
connection of the caller's transaction (gr8887901).

``cascade`` runs in the closing transaction, after every write of the
closing operation (status, comment, links), with the status the gripe
actually has. For each live referrer (an incoming ``blocked-by``,
``related-to``, ``supersedes`` or ``fixes`` edge, or an OPEN
``waiting-for:gr<id>`` tag) it appends ``gr<id> closed (<status>) —
next: <step>`` as a comment, and a todo whose last open blocker cleared
moves from ``STATUS:blocked`` to ``STATUS:open``. It skips, as the old
cascade did: a referrer at a terminal STATUS, a referrer that already has
any comment (retired ones included) starting ``gr<id> closed``, and one
whose newest live comment is its own ``resolved:`` (a note on top would
fail that referrer's close gate, gr673558).

Three rules the old Store cascade got for free:

- Authoritative reads. The cascade reads and writes through the worker
  reader on the caller's connection, not the caller's viewer-scoped
  Content: a blocker hidden from the caller still keeps a todo blocked.
- No copied text. The old note carried 120 characters of the gripe's
  newest comment. A referrer can be readable by people who cannot read
  the gripe, so the note names only the gripe and its status.
- Serialized unblocks. The gripe and then its todo referrers, in id
  order, are locked before anything is read: two closes clearing a todo's
  last two blockers serialize, and the second one sees the first one's
  committed status and unblocks the todo. Gripe referrers are not locked,
  so two gripes that refer to each other and close at once cannot
  deadlock; their notes are per closing gripe and cannot collide.

Hidden comments are retired comment records on core, so "newest visible"
is the newest live piece.
"""

from __future__ import annotations

from typing import Any

from mcp_dispatch_pg import Content
from psycopg import Connection

from precis.todocore import comments, links, read, status
from precis.todocore.check import BLOCKER_TERMINAL_STATUSES

#: Gripe statuses that close it and run the cascade.
CLOSE_STATUSES = ("done", "wontfix")
#: Incoming relations the close cascades to (gr520237 ask 2).
CASCADE_RELATIONS = ("blocked-by", "related-to", "supersedes", "fixes")
#: Comment type per referrer type; other types are unblocked without a note.
COMMENT_TYPES = {"todo": "todo_comment", "gripe": "gripe_comment"}
#: Data key on the note naming the gripe that closed (the old chunk meta).
CLOSE_NOTICE = "close_notice"
RESOLVED_PREFIX = "resolved:"


def note_prefix(gripe_id: int) -> str:
    """The text every close note on a referrer starts with."""
    return f"gr{gripe_id} closed"


def referrers(content: Content, gripe_id: int) -> dict[int, str]:
    """``{live referrer id: relation}``; a ``blocked-by`` edge wins a tie.

    Relations missing from the link registry are skipped, not refused.
    """
    registered = {row.slug for row in content.link_types()}
    relations = [name for name in CASCADE_RELATIONS if name in registered]
    edges = content.links(gripe_id, types=relations, incoming=True) if relations else []
    found: dict[int, str] = {}
    for edge in edges:
        if edge.dst is not None and found.get(edge.dst) != links.BLOCKED_BY:
            found[edge.dst] = edge.type
    offset = 0
    while True:
        rows = content.find(
            tags=[f"waiting-for:gr{gripe_id}"], limit=1000, offset=offset, mark=None
        )
        assert isinstance(rows, list)
        for row in rows:
            found.setdefault(row.id, "waiting-for")
        if len(rows) < 1000:
            break
        offset += len(rows)
    found.pop(gripe_id, None)
    live = read.live(content, found)
    return {id: relation for id, relation in found.items() if id in live}


def cascade(connection: Connection[Any], gripe_id: int, status_value: str) -> list[int]:
    """Note the close on each referrer and reopen unblocked todos.

    Call it on the connection of the transaction that set
    ``STATUS:<status_value>`` on the gripe, after that operation's other
    writes. Returns the referrer ids that got a note, in id order.
    """
    with connection.transaction():
        content = read.reader(connection)
        content.lock([gripe_id], wait=True)
        found = referrers(content, gripe_id)
        if not found:
            return []
        todos = sorted(
            id for id, row in read.live(content, found).items() if row.type == "todo"
        )
        if todos:
            content.lock(todos, wait=True)
        # Re-read under the locks: a concurrent close has committed by now.
        rows = read.live(content, found)
        close_note = f"{note_prefix(gripe_id)} ({status_value})"
        noted: list[int] = []
        for id in sorted(rows):
            row = rows[id]
            referrer_status = status.status(row)
            if referrer_status in BLOCKER_TERMINAL_STATUSES:
                continue
            unblocked = found[id] == links.BLOCKED_BY and not links.blockers(
                content, [id], outside=BLOCKER_TERMINAL_STATUSES
            )
            comment_type = COMMENT_TYPES.get(row.type)
            if comment_type is not None:
                pieces = comments.pieces(content, id, comment_type, retired=True)
                already = any(
                    str(p.text or "").startswith(note_prefix(gripe_id)) for p in pieces
                )
                visible = [p for p in pieces if p.retired_at is None]
                settled = bool(visible) and str(
                    visible[-1].text or ""
                ).lstrip().startswith(RESOLVED_PREFIX)
                if not already and not settled:
                    step = "unblocked" if unblocked else "re-evaluate"
                    content.put(
                        comment_type,
                        under=id,
                        text=f"{close_note} — next: {step}",
                        data={CLOSE_NOTICE: gripe_id},
                    )
                    noted.append(id)
            if unblocked and row.type == "todo" and referrer_status == "blocked":
                content.tag(id, add=["STATUS:open"])
        return noted
