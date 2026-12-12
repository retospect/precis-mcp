"""reason= on the shared tag door: the why of a tag change, kept as a comment.

``tag(id, add, remove, reason="<why>")`` stores one ``reason:`` comment piece
under each subject, in the tag's own transaction (U16 todo/tag, U14 gripe/tag
of the surface-on-core scope). The binding rules:

- two writes, both judged before either is stored: the tag as a tag (by
  ``_relations.tag``) and each comment as a put of its text under its root
  (``gate.check_write``), so every rule a ``put {id, text}`` meets, this
  comment meets too;
- a refusal of either raises inside the door's transaction: neither lands;
- a run that may not write is refused outright, with or without reason=
  (``_relations.tag``). Its read-only channel files a put; a tag is not one,
  so a tag call carries no comment for it;
- only kinds with a comment type take reason= (todo, gripe). Every other kind
  (alert, memory, concept, message) keeps refusing it as an argument it does
  not take; the inventory declares it for comment kinds alone
  (``mcpd._inventory.argument_set``).

The comment is the reason, prefixed ``reason:``, and a line naming the change
it explains. It never opens with ``resolved:``, so a reason does not count as
the resolution a closing status needs (``gate.ResolvedBeforeClosing``): the
tag is judged as a tag, against the comments already there.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from mcp_dispatch_pg import Content, Record

from precis.content import gate
from precis.errors import BadInput, Denied

if TYPE_CHECKING:
    from precis.content.handler import ContentHandler

#: The opening of every reason comment.
PREFIX = "reason:"

#: A reason is a why, not a report: longer text goes in a put comment.
MAX_CHARS = 4000


def take(handler: ContentHandler, arguments: dict[str, Any]) -> str | None:
    """Pop reason= from the tag door's catch-all, then refuse what is left.

    A kind without a comment type leaves reason= in the catch-all, so it is
    refused like any argument the kind does not take, an explicit null too.
    """
    taken = handler.comment_type is not None and "reason" in arguments
    value = arguments.pop("reason") if taken else None
    handler._refuse(arguments)
    if value is None:
        return None
    reason = unprefixed(value) if isinstance(value, str) else ""
    if not reason:
        raise BadInput(
            "reason must be nonempty text",
            next="pass reason='<why, by whom, review by YYYY-MM-DD>'",
        )
    if len(reason) > MAX_CHARS:
        raise BadInput(
            f"reason is capped at {MAX_CHARS} characters; this one has {len(reason)}",
            next="shorten it, or put the long account as a comment: put {id, text}",
        )
    # Callers that reach the door without the runtime's refusal cannot
    # rephrase: the reason is kept with the credential removed.
    masked: str = gate.masked(reason)
    return masked


def unprefixed(value: str) -> str:
    """The why itself: stripped, without any leading ``reason:`` label.

    Every leading label goes, in any case and however often repeated, so the
    result has none left and a second call changes nothing. ``take`` applies
    it once at intake; the door then judges and stores that same text, and
    ``kinds.gripe.HoldNeedsReason`` applies it to a comment put's text. A
    label therefore never counts as the why.
    """
    body = value.strip()
    while body[: len(PREFIX)].lower() == PREFIX:
        body = body[len(PREFIX) :].strip()
    return body


def text(reason: str, add: Sequence[str], remove: Sequence[str]) -> str:
    """The stored comment: the reason as ``take`` returned it, then the change.

    The tag names are copied in masked: the secret scan reads prose, not tag
    names, so a credential pasted into a tag is never repeated in a comment.
    """
    change = ", ".join(
        [*(f"+{name}" for name in add), *(f"-{name}" for name in remove)]
    )
    stored: str = gate.masked(f"{PREFIX} {reason}\n\ntag: {change}")
    return stored


def judge(
    handler: ContentHandler,
    content: Content,
    subjects: Sequence[Record],
    comment: str,
) -> list[tuple[str, ...]]:
    """Judge each comment as a put under its root; return the piece tags.

    Runs inside the door's transaction, before anything is stored. A run that
    may not write never gets here: ``_relations.tag`` refuses it first, so its
    read-only channel (which admits a put comment) is never asked.
    """
    who = handler._principal()
    pieces: list[tuple[str, ...]] = []
    for subject in subjects:
        granted = gate.check_write(
            who,
            gate.Write(
                "put",
                subjects=[subject],
                text=comment,
                args={"id": subject.handle, "text": comment},
            ),
            door=handler,
            content=content,
        )
        if granted.add:
            # A comment put adds no tags to its root here; the tag call does.
            raise Denied(
                f"reason= on {subject.handle} would add tags beside the tag call",
                next="tag and comment in two calls",
            )
        pieces.append(granted.piece)
    return pieces


def write(
    handler: ContentHandler,
    content: Content,
    subjects: Sequence[Record],
    comment: str,
    pieces: Sequence[tuple[str, ...]],
) -> dict[int, Record]:
    """Store the judged comment under each subject; return them by subject id."""
    from precis.content.handler import derive_title

    record_type = handler.comment_type
    assert record_type is not None
    return {
        subject.id: content.put(
            record_type,
            title=derive_title(comment),
            text=comment,
            tags=list(piece),
            under=subject.id,
        )
        for subject, piece in zip(subjects, pieces, strict=True)
    }
