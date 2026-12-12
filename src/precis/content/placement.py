"""Structural placement on put: ``parent_id`` names the new record's parent.

A kind that declares ``placeable`` takes ``parent_id`` on its put door. The
new record is stored with Content's structural ``parent`` (not a graph
edge), which is what plan traversal reads (``todocore`` plan walks) and
the door's ``search parent=`` lists. ``search under=`` does not reach it:
Content's ``under`` selects body pieces by root (gr8889040).

The parent is judged as a comment's root is judged (a write under a record
the caller names):

- the caller must be allowed to write it: the record passes the read gate
  as a reached record (gate.check_read, credential included, because the
  transport judged only the call's own ``id``) and the write gate
  (gate.check_write, verb ``place``, with the parent as its subject);
- it is of the door's own kind;
- it is live, not retired;
- it is not, and is not under, a plan root, live, closed or retired
  (plans.nodes.plan_root over todocore.plan.chain, the whole structural
  chain): only the system writer places inside a plan, because the tick
  counts a child toward completion and may dispatch it as work, a closed
  plan can be reopened and a retired one restored. The refusal comes after admission and the write judgment,
  names the plan root to a caller who may read it and gives the working
  form (put outside, link to the node);

- the new record stays within MAX_DEPTH: a parent already MAX_DEPTH - 1
  records of the door's kind deep (counting the unbroken chain of
  same-kind ancestors above it, as the legacy todo guard check_depth_under
  did) takes no child. The library's own placement check has no depth.

A caller who may not read the parent, or names one of another kind, or
whose write the gate denies, gets exactly the absent answer, spelled as
the caller spelled it: nothing leaks its existence or kind. A caller who
may read a retired parent gets Gone, as the comment path answers. A parent
the caller may write under that breaks an invariant (the depth, or a
BadInput from a kind's rule) is answered as itself, with its next step.

Order (coordinator rule me8889419): read without a lock and judge only
admission (credential, surface, kind, owner); a parent that fails it answers
as absent and is never locked, so a hidden or foreign row another
transaction holds cannot make the call wait. Then lock the admitted parent
(Content.lock, wait), read it again under the lock and judge the write in
full on that read; the put runs after, all in the door's transaction. A
parent retired while the put waited is read as retired and answered Gone,
never a raw database refusal from the insert. A run that may not write is
refused before the parent is read. The door-lock-then-read lane's general
helper should absorb this one.

Moving an existing record (``rel="parent"`` on link) is not here: it waits
for the placement hook (S3b).
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import TYPE_CHECKING, Any

from mcp_dispatch_pg import Content, Record

from precis.content import _relations, gate
from precis.errors import BadInput, Denied, Gone, NotFound
from precis.plans.nodes import plan_root
from precis.todocore import plan as todocore_plan
from precis.todocore import read as todocore_read

if TYPE_CHECKING:
    from precis.content.handler import ContentHandler

#: The put argument that places a new record under a parent of its kind.
ARGUMENT = "parent_id"

#: The deepest chain of same-kind records placement builds: a root is at
#: depth 0, so a parent at MAX_DEPTH - 1 takes no child (legacy todo
#: guards.MAX_DEPTH; plan walks read ten levels).
MAX_DEPTH = 10


def take(
    handler: ContentHandler, fields: MutableMapping[str, Any], *, commenting: bool
) -> int | str | None:
    """Remove ``parent_id`` from a put's arguments and return its one handle.

    A kind that is not placeable leaves the argument where it is, so the
    door's existing refusal of an undeclared key answers it. A comment
    (``id=``) has no parent of its own: it hangs under ``id``.
    """
    if not handler.placeable or ARGUMENT not in fields:
        return None
    value = fields.pop(ARGUMENT)
    if value is None:
        return None
    if commenting:
        raise BadInput(
            f"{ARGUMENT} places a new {handler.type}; a comment (id=) hangs "
            "under id and takes no parent",
            next=f"drop {ARGUMENT} to comment, or drop id to create a child",
        )
    return _relations._one(handler, value, ARGUMENT)


def _absent(value: int | str) -> NotFound:
    return NotFound(
        f"{ARGUMENT} {value} is absent",
        next=f"choose an existing readable {ARGUMENT}; nothing is created",
    )


def parent(handler: ContentHandler, content: Content, handle: int | str) -> Record:
    """The live record of the door's kind that the caller may write under.

    Runs inside the door's transaction, before the new record is stored.
    Admission first, without a lock; then the lock; then the full judgment
    on a read taken under it.
    """
    who = handler._principal()
    if who.read_only and not who.system:
        # A run that may not write places nothing: refused as the put itself
        # would refuse it, before the parent is read or locked.
        refusal = gate.read_only_refusal(
            "put", handler.type, handler.read_only_put, {ARGUMENT: handle}
        )
        if refusal is not None:
            raise refusal
    found = content.get(handle, follow=False)
    if not found or not _admitted(handler, who, found[0]):
        # Never locked: a hidden or foreign row another transaction holds
        # answers at once, as an absent id does.
        raise _absent(handle)
    try:
        content.lock([found[0].id], wait=True)
    except PermissionError:
        raise _absent(handle) from None
    # Read again under the lock and judge the write on that read: a change
    # that committed while this call waited is seen here, not by the insert.
    rows = content.get(found[0].id, follow=False)
    row = rows[0] if rows else None
    if row is None or not _admitted(handler, who, row):
        raise _absent(handle)
    if row.retired_at is not None:
        raise Gone(
            f"{ARGUMENT} {row.handle} is retired", next=f"choose a live {ARGUMENT}"
        )
    try:
        # Granted tags are unused: a placement adds none to its parent.
        gate.check_write(
            who, gate.Write("place", subjects=[row]), door=handler, content=content
        )
    except Denied:
        # No cause: a failure renderer prints causes, and this one names why.
        raise _absent(handle) from None
    connection = handler._connection.get()
    assert connection is not None, "placement runs inside the door's request"
    # The whole structural chain, retired records included, read as the
    # tick reads: the plan refusal and the depth guard judge the same rows.
    tick = todocore_read.reader(connection)
    ancestry = todocore_plan.chain(tick, row.id)
    if not who.system:
        _outside_plans(handler, who, row, ancestry)
    depth = _depth(row, ancestry)
    if depth >= MAX_DEPTH - 1:
        raise BadInput(
            f"depth limit hit ({ARGUMENT} {row.handle} is at depth {depth}, "
            f"max is {MAX_DEPTH})",
            next="either do the work, or attach a waiting-for:<x> tag or a "
            "rel='blocks' link to record the dependency without splitting further",
        )
    return row


def _outside_plans(
    handler: ContentHandler, who: gate.Principal, row: Record, ancestry: list[Record]
) -> None:
    """Refuse a parent that is or is under a plan root (coordinator rulings on S3a).

    The plan tick counts a child toward its parent's completion and can
    dispatch it as work under the factory's authority, so only the system
    writer places inside a plan. Every session acts for the owner, so there
    is no owner exemption. The decision reads the structural chain and the
    plan markers and nothing else: no status (a closed plan can be
    reopened) and no liveness (a retired root or intermediate keeps its
    children and can be restored), so no sequence of reopen, retire and
    restore brings in a child an ordinary caller placed. (The markers
    become system-owned in their own lane.) The marker rule is the tick's
    own (plans.nodes.plan_root, under live_plan_root); the chain is
    todocore.plan.chain, read as the tick reads on this door's connection.
    It runs after admission and the write judgment: a caller who may not
    see the parent never reaches it. The root is named only to a caller who
    may read it: being allowed the parent proves nothing about the root.
    """
    root = plan_root(todocore_plan.chain_markers(ancestry))
    if root is None:
        return
    found = next((record for record in ancestry if record.id == root), None)
    plan = (
        f"plan {found.handle}"
        if found is not None and gate.readable(who, found, door=handler)
        else "a plan"
    )
    raise Denied(
        f"{ARGUMENT} {row.handle} belongs to {plan}; only the plan places todos "
        "inside it",
        next=(
            f"put the todo without {ARGUMENT} and link it to {row.handle}: "
            f'link="{row.handle}", rel="related-to"; when it must hold '
            f"{row.handle}, link {row.handle} blocked-by the new todo"
        ),
    )


def _depth(row: Record, ancestry: list[Record]) -> int:
    """How many same-kind records sit above ``row`` without a break, on
    the chain ``ancestry`` (``row`` first). Retired ancestors count, as
    they did in the legacy guard."""
    depth = 0
    for record in ancestry[1:]:
        if record.type != row.type:
            break
        depth += 1
    return depth


def _admitted(handler: ContentHandler, who: gate.Principal, row: Record) -> bool:
    """Admission: the door's own kind, readable by this caller as reached."""
    return row.type == handler.type and gate.readable(who, row, door=handler)


def under(placed: Record | None) -> str:
    """The create reply's words for where the new record was placed."""
    return "" if placed is None else f" under {placed.handle}"
