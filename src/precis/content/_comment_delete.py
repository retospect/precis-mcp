"""Retire and restore one comment through the delete door of the kind that owns it.

A comment is a piece: a record of the kind's ``comment_type`` hanging under a
top-level record of the kind itself (its root). Rule: a piece is written only
through the kind that owns it. The gripe door retires or restores a
``gripe_comment`` under a gripe, the todo door a ``todo_comment`` under a
todo; a piece of another type, or under a root of another kind, answers as
absent exactly as a missing handle does, so the door says nothing about it.

The piece is judged as its own get would judge it, by its root
(``gate.readable`` with ``asked=True``); the root is judged as named through
this door. The write is judged under the root, as a comment put is
(``gate.check_write`` with the root as subject and the piece as the piece it
changes), so a run that may not write is refused there. Nothing is read or
written before those verdicts but the rows they judge.

A kind whose workflow decides from its live comments declares
``comments_are_evidence`` (gripe, todo): there retiring or restoring a comment
is a write to that workflow, so only the system writer may, and an ordinary
caller, its own comment included, is told to add a comment that corrects it.

The write itself is decided under the storage lock: the piece and its root are
locked in core's ascending-id order (a root's id is below its pieces'), read
again and judged again, so a root retired meanwhile is seen and no answer
claims a hide that did not happen.

A comment is addressed by its own handle, which a plain get of its root
prints. The legacy ``comment=<number>`` spelling is refused with the call that
applies to the kind (``number_correction``; the host's retired-call hook and
the door give the same answer); a comment has no successor (``replaced_by`` is
refused for one).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from mcp_dispatch_pg import Content, Record

from precis.content import gate
from precis.errors import BadInput, Denied, Gone, NotFound
from precis.mcpd.verbcall import render_verb
from precis.protocol import Response

if TYPE_CHECKING:
    from precis.content.handler import ContentHandler


def evidence(kind: str) -> str:
    """The refusal of a comment retire or restore on an evidence kind."""
    return (
        f"comments on a {kind} are part of its record; add a comment that corrects it"
    )


def _correct_call(kind: str, id: Any) -> tuple[str, dict[str, Any]]:
    """The put that adds a correcting comment to record ``id``."""
    return f"{kind}/put", {"id": id, "text": "<correction>"}


def number_correction(
    cls: type[ContentHandler], arguments: dict[str, Any]
) -> tuple[str, str, dict[str, Any]] | None:
    """``(message, path, arguments)`` of the call replacing ``comment=<number>``.

    Without it the generic refusal would say "retry without comment", which
    retires the whole record. On an evidence kind the call adds a correcting
    comment; elsewhere it names the comment by its handle.
    """
    if cls.comment_type is None or "comment" not in arguments:
        return None
    message = "comment=<number> is not taken"
    if cls.comments_are_evidence:
        path, fixed = _correct_call(cls.type, arguments.get("id", f"<{cls.type} id>"))
        return f"{message}: {evidence(cls.type)}", path, fixed
    fixed = {"id": "<comment handle>"}
    if arguments.get("restore"):
        fixed["restore"] = True
    return (
        f"{message}: a comment is deleted by its own handle, which a plain"
        f" get of the {cls.type} prints on each comment's heading",
        f"{cls.type}/delete",
        fixed,
    )


def refuse_number(handler: ContentHandler, unsupported: dict[str, Any]) -> None:
    """Refuse ``comment=<number>`` reaching the door with the call that applies."""
    found = number_correction(type(handler), unsupported)
    if found is None:
        return
    message, path, fixed = found
    kind, verb = path.split("/", 1)
    raise BadInput(message, next=render_verb(verb, kind, **fixed))


def comment(
    handler: ContentHandler, content: Content, handle: int | str
) -> Record | None:
    """The row ``handle`` names when it is of this door's comment type.

    Only the type is looked at here; ``delete`` judges the row. Anything else
    goes on to the record path, which answers a foreign type as absent.
    """
    if handler.comment_type is None:
        return None
    rows = content.get(handle, follow=False)
    return rows[0] if rows and rows[0].type == handler.comment_type else None


def _absent(handle: int | str) -> NotFound:
    # Word for word the record path's answer (_relations._record).
    return NotFound(
        f"id {handle} is absent",
        next="choose an existing readable id; nothing is created",
    )


def _root(
    handler: ContentHandler, content: Content, handle: int | str, piece: Record
) -> Record:
    """The piece's root, when the caller may read both through this door.

    Anything else answers exactly as a missing handle.
    """
    who = handler._principal()
    if not gate.readable(who, piece, door=handler, asked=True) or piece.root is None:
        raise _absent(handle)
    roots = content.get(piece.root, follow=False)
    root = roots[0] if roots else None
    if (
        root is None
        or root.type != handler.type
        or root.root is not None
        or not gate.readable(who, root, door=handler, asked=True)
    ):
        raise _absent(handle)
    return root


def _refuse_evidence(handler: ContentHandler, root: Record) -> None:
    """An ordinary caller changes no comment the kind's workflow reads."""
    if not type(handler).comments_are_evidence or handler._principal().system:
        return
    path, fixed = _correct_call(handler.type, root.handle)
    raise Denied(
        evidence(handler.type),
        next=render_verb(path.split("/", 1)[1], handler.type, **fixed),
    )


def delete(
    handler: ContentHandler,
    content: Content,
    handle: int | str,
    piece: Record,
    *,
    replaced_by: int | str | None,
    restore: bool,
) -> Response:
    """Retire (hide) or restore one comment, judged under its root and lock."""
    first = _root(handler, content, handle, piece)
    _refuse_evidence(handler, first)
    # One fixed order with every core writer (ascending id: root, then
    # piece); then read both again and judge again under the lock.
    content.lock(sorted({first.id, piece.id}), wait=True)
    rows = content.get(piece.id, follow=False)
    if not rows or rows[0].type != handler.comment_type:
        raise _absent(handle)
    piece = rows[0]
    root = _root(handler, content, handle, piece)
    if root.id != first.id:
        raise _absent(handle)
    _refuse_evidence(handler, root)
    gate.check_write(
        handler._principal(),
        gate.Write("delete", subjects=[root], pieces=[piece]),
        door=handler,
        content=content,
    )
    if replaced_by is not None:
        raise BadInput(
            "replaced_by is for records; a comment has no successor",
            next=render_verb("delete", handler.type, id=piece.handle),
        )
    if root.retired_at is not None:
        raise Gone(
            f"id {piece.handle} is under retired {root.handle}",
            next="restore the "
            + handler.type
            + " first: "
            + render_verb("delete", handler.type, id=root.handle, restore=True),
        )
    named = f"comment {piece.handle} of {root.handle}"
    if restore:
        if piece.retired_at is None:
            body = f"Not retired; unchanged: {named}"
        else:
            content.restore(piece.id)
            body = f"Restored {named}"
    else:
        if piece.retired_at is not None:
            raise Gone(
                f"id {piece.handle} is retired",
                next=render_verb("delete", handler.type, id=piece.handle, restore=True),
            )
        content.retire(piece.id)
        body = (
            f"Retired {named}. Restore (restore=True): "
            + render_verb("delete", handler.type, id=piece.handle, restore=True)
            + "."
        )
    return Response(body=body, ref_id=root.id, result_ids=[piece.id], result_count=1)
