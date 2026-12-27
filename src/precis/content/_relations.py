"""Tag, edge and retirement compositions on one borrowed Content transaction.

Subjects are resolved without replacement following: a mutation must name the
record it changes. Targets must already exist and be records the caller's own
get would be given, including named cross-kind targets; any other target
answers as absent. The package owns namespace replacement and canonical edge
storage. Tag changes pass the kind's declared rules in the same transaction
(gate.check_write); a reason= comment beside them is judged as a put under
each subject, before either is stored (_reason). Delete hands one of the
kind's own comments to _comment_delete before the record path.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from mcp_dispatch_pg import Content, Link, Record

import precis.content as api
from precis.content import _comment_delete, _reason, gate
from precis.errors import BadInput, Gone, NotFound, ResultBudgetExceeded
from precis.mcpd.verbcall import render_verb
from precis.protocol import Response
from precis.utils import handle_registry

if TYPE_CHECKING:
    from precis.content.handler import ContentHandler


def _one(handler: ContentHandler, value: object, argument: str) -> int | str:
    if isinstance(value, list):
        raise BadInput(
            f"{argument} requires one handle", next=f"pass {argument}=<handle>"
        )
    try:
        return handler._handles(value)[0]
    except BadInput as error:
        raise BadInput(
            f"{argument} requires one record handle",
            next=f"pass {argument}=<number, coded handle or scheme:value>",
        ) from error


def _record(
    handler: ContentHandler,
    content: Content,
    handle: int | str,
    *,
    argument: str,
    kind: str | None = None,
    retired: bool = False,
    citation: bool = False,
) -> Record:
    """Read one record a door names, answering absent when it may not be read.

    With kind the record is the call's own subject; without, one the door
    reached (a target, a successor), judged as that record's own get would be.
    """
    rows = content.get(handle, follow=False)
    if (
        not rows
        or (kind is not None and rows[0].type != kind)
        or not (
            gate.citable(handler._principal(), rows[0], door=handler)
            if citation and kind is None
            else gate.readable(
                handler._principal(), rows[0], door=handler, asked=kind is not None
            )
        )
    ):
        rows = []
    if not rows:
        parsed = handle_registry.parse(handle) if isinstance(handle, str) else None
        if (
            argument == "target"
            and not rows
            and parsed is not None
            and api.core_kinds()
            and api.core_kind_for(parsed[0]) is None
        ):
            raise BadInput(
                f"target kind {parsed[0]!r} has not moved to core yet; no link written",
                next='link {"id": "<core handle>", "target": "<core handle>", "relation": "cites"}',
            )
        raise NotFound(
            f"{argument} {handle} is absent",
            next=f"choose an existing readable {argument}; nothing is created",
        )
    row = rows[0]
    if not retired and row.retired_at is not None:
        raise Gone(
            f"{argument} {row.handle} is retired", next=f"choose a live {argument}"
        )
    return row


def _tags(values: list[str] | None, argument: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise BadInput(
            f"{argument} requires a list of tag names",
            next=f"pass {argument}=['topic:value']",
        )
    for name in values:
        if (
            not isinstance(name, str)
            or not name
            or len(name) > 200
            or any(c.isspace() for c in name)
            or name.count(":") > 1
            or (":" in name and not all(name.split(":")))
        ):
            raise BadInput(
                f"{argument} contains an invalid tag name: {name!r}",
                next="use bare words or namespace:value, without whitespace, up to 200 characters",
            )
    gate.refuse_system_tags(values)
    return list(dict.fromkeys(values))


def release(
    handler: ContentHandler,
    content: Content,
    rows: Iterable[Record],
    additions: Sequence[str],
) -> dict[int, list[str]]:
    """Drop the kind's release namespaces when a release status was just added.

    ``rows`` are the records as they stand after the addition; returns the
    names removed per record id. A kind without release statuses does nothing.
    """
    if not any(f"STATUS:{status}" in additions for status in handler.release_statuses):
        return {}
    released: dict[int, list[str]] = {}
    for row in rows:
        names = [
            name
            for name in row.tags
            if any(
                name.startswith(f"{namespace}:")
                for namespace in handler.release_namespaces
            )
        ]
        if names:
            content.tag(row.id, remove=names)
            released[row.id] = names
    return released


def closing(handler: ContentHandler, additions: Sequence[str]) -> bool:
    """Whether the kind has a close cascade and a STATUS tag is being added."""
    return bool(getattr(handler, "cascade_statuses", ())) and any(
        name.startswith("STATUS:") for name in additions
    )


def cascade(
    handler: ContentHandler,
    content: Content,
    rows: Iterable[Record],
    additions: Sequence[str],
) -> None:
    """Run the core gripe close cascade on each record a STATUS add closed.

    ``rows`` are the records as they stand after every write of the
    operation: the trigger is the stored status, not the requested one
    (``add=["STATUS:done", "STATUS:open"]`` leaves a gripe open). The kind
    declares ``cascade_statuses`` (only gripe does); every other kind does
    nothing. The cascade reads authoritatively on the door's connection
    (``precis.todocore.gripe_close``), inside the door's transaction.
    """
    if not closing(handler, additions):
        return
    statuses = getattr(handler, "cascade_statuses", ())
    from precis.todocore import gripe_close
    from precis.todocore import status as todocore_status

    for row in rows:
        current = todocore_status.status(row)
        if current is not None and current in statuses:
            # Content keeps its connection private; the cascade must share
            # this transaction, so it borrows the same one.
            gripe_close.cascade(content._connection, row.id, current)


def tag(
    handler: ContentHandler,
    id: str | int | list[str | int] | None,
    add: list[str] | None,
    remove: list[str] | None,
    arguments: dict[str, Any],
) -> Response:
    """Tag one record or an atomic batch; with reason=, comment why on each.

    ``arguments`` is the door's catch-all: reason= is taken from it on a
    comment kind (``_reason``) and anything else is refused. The tag and every
    reason comment are judged before either is stored, in one transaction.
    """
    reason = _reason.take(handler, arguments)
    additions, removals = _tags(add, "add"), _tags(remove, "remove")
    if not additions and not removals:
        raise BadInput(
            "tag requires add or remove",
            next="pass add=['topic:value'] or remove=['topic:value']",
        )
    handles = handler._handles(id)
    blocks = []
    with handler._request() as content:
        who = handler._principal()
        if who.read_only and not who.system:
            # The envelope refuses tag for such a run; a caller that reaches
            # the door directly is refused the same way, reason= or not.
            refusal = gate.read_only_refusal("tag", handler.type, None, {})
            assert refusal is not None
            raise refusal
        subjects = {
            row.id: row
            for handle in handles
            for row in [
                _record(handler, content, handle, argument="id", kind=handler.type)
            ]
        }
        additions = gate.check_write(
            who,
            gate.Write(
                "tag",
                subjects=list(subjects.values()),
                add=additions,
                remove=removals,
                reason=reason,
            ),
            door=handler,
            content=content,
        ).add
        comments: dict[int, Record] = {}
        if reason is not None:
            comment = _reason.text(reason, additions, removals)
            pieces = _reason.judge(handler, content, list(subjects.values()), comment)
            comments = _reason.write(
                handler, content, list(subjects.values()), comment, pieces
            )
        content.tag(list(subjects), add=additions, remove=removals)
        after = {row.id: row for row in content.get(list(subjects), follow=False)}
        released = release(handler, content, after.values(), additions)
        if released:
            after = {row.id: row for row in content.get(list(subjects), follow=False)}
        cascade(handler, content, after.values(), additions)
        for key, before in subjects.items():
            current = after[key]
            lines = [f"Tagged {current.handle}"]
            for name in removals:
                lines.append(
                    f"Removed {name}"
                    if name in before.tags
                    else f"{name}: not present; unchanged"
                )
            leases = released.get(key, [])
            displaced = (
                set(before.tags) - set(current.tags) - set(removals) - set(leases)
            )
            if displaced:
                lines.append("Replaced " + ", ".join(sorted(displaced)))
            if additions:
                lines.append("Added " + ", ".join(additions))
            if leases:
                lines.append("Released " + ", ".join(sorted(leases)))
            if key in comments:
                lines.append(f"Reason {comments[key].handle}")
            lines.append("Tags: " + (", ".join(sorted(current.tags)) or "(none)"))
            blocks.append("\n".join(lines))
    ids = list(subjects)
    return Response(
        body="\n\n".join(blocks),
        ref_id=ids[0] if len(ids) == 1 else None,
        result_ids=ids,
        result_count=len(ids),
    )


def _reverse(relation: str, registry: dict[str, tuple[str | None, bool]]) -> str:
    inverse, symmetrical = registry[relation]
    if symmetrical:
        return relation
    if inverse is not None:
        return inverse
    return next(
        (name for name, (stored, _) in registry.items() if stored == relation),
        f"incoming {relation}",
    )


def _line(
    source: Record, relation: str, target: str, title: str | None, note: object
) -> str:
    suffix = f"; note: {' '.join(str(note).splitlines())}" if note is not None else ""
    label = " ".join((title or "").splitlines())
    return f"{source.handle} {relation} {target} — {label}{suffix}"


@dataclass(frozen=True)
class Destinations:
    """The one judgement of a set of link destinations (the far ends).

    ``records`` holds the readable live destinations by id; ``masks`` the
    placeholder for each one this caller may not see (including one the read
    did not return, fail closed); ``retired`` the destinations that are
    retired with no live successor, which every door omits.
    """

    records: dict[int, Record]
    masks: dict[int, str]
    retired: frozenset[int]


def destinations(
    handler: ContentHandler, content: Content, links: Iterable[Link]
) -> Destinations:
    """Judge every destination of ``links`` in one batched keywords-level read.

    Each far end is judged by gate.check_read as a reached record (not asked),
    as the fisheye judges its neighbours: no body is loaded and the number of
    statements does not grow with the links. A link to a replaced record
    already names its successor (content.links follows replacement), so the
    successor is judged as itself; a destination still retired has no live
    successor and its plain get answers Gone.
    """
    others = sorted({link.dst for link in links if link.dst is not None})
    found = (
        content.get(others, view="keywords", follow=False, mark=None) if others else []
    )
    verdicts = gate.check_read(handler._principal(), found, door=handler)
    retired = frozenset(row.id for row in found if row.retired_at is not None)
    masks: dict[int, str] = {dst: gate.HIDDEN for dst in others}
    records: dict[int, Record] = {}
    for row, mask in zip(found, verdicts, strict=True):
        if mask is None:
            masks.pop(row.id, None)
            records[row.id] = row
        else:
            masks[row.id] = mask
    return Destinations(records=records, masks=masks, retired=retired)


def render_links(handler: ContentHandler, content: Content, row: Record) -> str:
    return "\n".join(_link_lines(handler, content, row)) or f"{row.handle}: no links"


def _link_lines(handler: ContentHandler, content: Content, row: Record) -> list[str]:
    """Orient each stored edge once, naming the readable opposite endpoint.

    The far ends are judged once, as edges() and the fisheye judge them
    (destinations): a retired one with no live successor is omitted, one this
    caller may not read keeps its edge and loses its name, title and note.
    """
    registry = api.link_types(content)
    outgoing = content.links(row.id)
    incoming = content.links(row.id, incoming=True)
    judged = destinations(handler, content, [*outgoing, *incoming])
    lines: list[str] = []
    seen: set[int] = set()
    for reverse, edges in ((False, outgoing), (True, incoming)):
        for edge in edges:
            if edge.id in seen:
                continue
            seen.add(edge.id)
            if edge.dst is not None and edge.dst in judged.retired:
                continue
            relation = _reverse(edge.type, registry) if reverse else edge.type
            if edge.dst is not None and edge.dst in judged.masks:
                line = f"{row.handle} {relation} {judged.masks[edge.dst]}"
                if line not in lines:
                    lines.append(line)
                continue
            other = judged.records.get(edge.dst) if edge.dst is not None else None
            if other is None and edge.dst_name is None:
                continue
            lines.append(
                _line(
                    row,
                    relation,
                    other.handle if other else edge.dst_name or "",
                    other.title if other else edge.title,
                    edge.note,
                )
            )
    return lines


def link_page(
    handler: ContentHandler, content: Content, row: Record, notice: str, offset: int
) -> Response:
    """Count only visible rows, after masking and deduplication in link order."""
    lines = _link_lines(handler, content, row)[offset:]
    empty = f"{row.handle}: no links" + (f" at offset {offset}" if offset else "")
    body = notice + ("\n".join(lines) or empty)

    def fit(cap: int) -> str:
        # Runtime has reserved its own suffix. Keep the redirect notice and
        # the next call inside the remaining budget without another read.
        if len(body.encode()) <= cap:
            return body
        used = len(notice.encode())
        tail = ""
        count = 0
        for i, line in enumerate(lines, start=1):
            used += len(line.encode()) + (i > 1)
            call = {
                "path": f"{handler.type}/get",
                "id": row.handle,
                "view": "links",
                "mark": None,
                "offset": offset + i,
            }
            trailer = "\nnext: get " + json.dumps(call)
            if used + len(trailer.encode()) > cap:
                break
            count, tail = i, trailer
        if not count:
            raise ResultBudgetExceeded(
                f"{row.handle}: no complete link page fits in {cap} bytes",
                next=f"raise the result byte budget and retry offset {offset}",
            )
        return notice + "\n".join(lines[:count]) + tail

    return Response(
        body=body, budget_fit=fit, ref_id=row.id, result_ids=[row.id], result_count=1
    )


def _writable_relation(relation: str) -> None:
    if relation == "seals":
        raise BadInput(
            "Only seal/put creates a sealed reference",
            next="use seal/put with the current memory hash",
        )


def initial_links(
    handler: ContentHandler,
    content: Content,
    link: str | int | None,
    rel: str | None,
    links: list[dict[str, Any]] | None,
) -> list[tuple[str, Record]]:
    """Validate the entire set of edges before storing any of them."""
    if links is not None and not isinstance(links, list):
        raise BadInput("links requires a list", next="pass links=[{target, rel}]")
    edges = [
        *([{"target": link, "rel": rel or "related-to"}] if link is not None else []),
        *(links or []),
    ]
    registry = api.link_types(content) if edges else {}
    result = []
    for edge in edges:
        if not isinstance(edge, dict) or set(edge) != {"target", "rel"}:
            raise BadInput(
                "Each link takes target and rel", next="pass links=[{target, rel}]"
            )
        relation = edge["rel"]
        _writable_relation(relation)
        if not isinstance(relation, str) or relation not in registry:
            raise BadInput(
                "Unknown initial relation", next="choose a registered relation"
            )
        record = _record(
            handler,
            content,
            _one(handler, edge["target"], "link"),
            argument="link",
            citation=relation == "cites",
        )
        result.append((relation, record))
    return result


def link(
    handler: ContentHandler,
    id: str | int | None,
    relation: str | None,
    target: str | int | None,
    note: str | None,
    remove: bool,
) -> Response:
    source_handle = _one(handler, id, "id")
    target_handle = _one(handler, target, "target")
    if type(remove) is not bool:
        raise BadInput("remove must be boolean", next="pass remove=true or false")
    if note is not None and not isinstance(note, str):
        raise BadInput("note must be text", next="pass note=<text> or null")
    note = gate.masked(note)
    with handler._request() as content:
        registry = api.link_types(content)
        moving = relation == "parent" and handler.type == "todo"
        if not isinstance(relation, str) or (not moving and relation not in registry):
            raise BadInput(
                f"unknown relation {relation!r}",
                options=sorted(registry),
                next="choose a registered relation",
            )
        _writable_relation(relation)
        source = _record(
            handler, content, source_handle, argument="id", kind=handler.type
        )
        destination = _record(
            handler,
            content,
            target_handle,
            argument="target",
            citation=relation == "cites",
        )
        gate.check_write(
            handler._principal(),
            gate.Write("link", subjects=[source]),
            door=handler,
            content=content,
        )
        if moving:
            from precis.content.daily import move

            if note:
                raise BadInput("Placement takes no note", next="omit note")
            return move(handler, content, source, target_handle, remove=remove)
        existing = [
            edge
            for edge in content.links(source.id, types=relation)
            if edge.dst == destination.id
        ]
        content.link(source.id, relation, destination.id, note=note, remove=remove)
        status = (
            "Removed"
            if remove and existing
            else "Not present; unchanged"
            if remove
            else "Linked"
        )
        stored = (
            existing
            if remove
            else [
                edge
                for edge in content.links(source.id, types=relation)
                if edge.dst == destination.id
            ]
        )
        stored_note = stored[0].note if stored else note
        body = (
            status
            + ":\n"
            + _line(
                source, relation, destination.handle, destination.title, stored_note
            )
        )
        body += "\n" + _line(
            destination,
            _reverse(relation, registry),
            source.handle,
            source.title,
            stored_note,
        )
    return Response(body=body, ref_id=source.id)


def delete(
    handler: ContentHandler,
    id: str | int | None,
    replaced_by: str | int | None,
    restore: bool,
) -> Response:
    handle = _one(handler, id, "id")
    if type(restore) is not bool:
        raise BadInput("restore must be boolean", next="pass restore=true or false")
    if restore and replaced_by is not None:
        raise BadInput(
            "replaced_by cannot combine with restore",
            next="restore without replaced_by",
        )
    successor_handle = (
        _one(handler, replaced_by, "replaced_by") if replaced_by is not None else None
    )
    with handler._request() as content:
        piece = _comment_delete.comment(handler, content, handle)
        if piece is not None:
            return _comment_delete.delete(
                handler,
                content,
                handle,
                piece,
                replaced_by=successor_handle,
                restore=restore,
            )
        row = _record(
            handler, content, handle, argument="id", kind=handler.type, retired=restore
        )
        gate.check_write(
            handler._principal(),
            gate.Write("delete", subjects=[row]),
            door=handler,
            content=content,
        )
        successor = None
        if successor_handle is not None:
            successor = _record(
                handler, content, successor_handle, argument="replaced_by"
            )
            if successor.type != handler.type:
                raise BadInput(
                    "replaced_by must name a successor of this kind",
                    next="choose a live successor readable through this kind's get door",
                )
            if successor.id == row.id:
                raise BadInput(
                    "replaced_by cannot name id itself",
                    next="choose a different live successor",
                )
        if restore:
            content.restore(row.id)
            body = f"Restored {row.handle}"
        else:
            content.retire(row.id, replaced_by=successor.id if successor else None)
            body = f"Retired {row.handle}"
            if successor:
                body += f"; replaced by {successor.handle}"
            body += (
                ". Restore (restore=True): "
                + render_verb("delete", handler.type, id=row.handle, restore=True)
                + "."
            )
    return Response(body=body, ref_id=row.id)
