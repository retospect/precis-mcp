"""One gate pipeline for the doors of the kinds stored through Content.

The doors hold no check of their own. The runtime and every door (``Door``)
ask this module, in this order:

    route             which dispatcher owns the call
    read_only_refusal what a run that may not write still writes
    prose             the caller's text, for the secret scan
    check_read        every record a door uses or renders
    check_write       every write, inside the door's transaction

route runs before any layout branch. A private kind named anywhere in a call
(its kind, one name of a kind list, one id of an id list) owns the whole call,
so the private dispatcher refuses the mixed shape and no Content door reads
the other ids under the private credential.

check_read answers one question for a record a door reached but was not asked
for (a neighbour, a link target, a successor, a search scope): would this
caller be given that record by its own get? The record's kind must be served
on this layout and on this surface, the request's credential must admit that
kind, and a kind that declares owner_private shows a record to its owner
only. The verdict uses the rows the read already returned: no query per
record. A piece (a record of a type kinds share, such as a paragraph) has no
kind of its own: its authority is its root's, and the roots of a batch are
read in one statement; a piece whose root is missing or of no served kind
fails closed (_judge_pieces). A record that fails renders as a placeholder
that names nothing, or answers as absent where the door needs it.

The request's credential is bound once, where every request entry passes
(the server's request guard, through tools.core.request_credential), not per
entry. Unbound is not "no credential": a scoped request that reaches a door
with nothing bound is refused, so an entry that skips the binding fails
closed. An in-process caller with no scoped identity binds nothing and reads.

A kind declares its gates on its handler class, beside its other
declarations: owner_private, tag_rules, read_only_put, system_tags. The kinds
selected on this layout are read from the kind registry
(precis.content.registry) in _declared.

Content's own permission model (viewer and groups, core._readable) is not
used here: the pipeline sits beside it. That model filters rows by owner and
group in SQL, which is the right home for owner_private once owners are
written consistently. It cannot express the other gates: which kinds a
credential, a surface or a layout serves is a property of the request, not of
a row. Binding real groups today would also hide the owned key memories from
agents, which read them on both layouts by product decision.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from importlib import import_module
from types import SimpleNamespace
from typing import Any, NamedTuple, Protocol, runtime_checkable

from mcp_dispatch import DispatchError
from mcp_dispatch_pg import Content, Record

from precis.content.user_secret import refuse_tags
from precis.errors import BadInput, Denied, PrecisError
from precis.mcpd.verbcall import render_verb

#: May the request's credential read this record by its own get?
Credential = Callable[[str, int], bool]

#: No request entry has bound a verdict. A bound None is a different answer:
#: the entry judged the request and it carries no scoped credential.
_UNBOUND: Any = object()

_CREDENTIAL: ContextVar[Any] = ContextVar("content_gate_credential", default=_UNBOUND)

#: What a reached record renders as when this caller may not read it.
HIDDEN = "a record this door cannot show you"


@contextmanager
def credential(judge: Credential | None) -> Iterator[None]:
    """Bind the request's credential verdict for the doors it reaches.

    The transport binds it once, where every request entry passes
    (tools.core.request_credential). None says the request carries no scoped
    credential. A request that carries one and reaches a door with nothing
    bound is refused: see _bound_credential.
    """
    token = _CREDENTIAL.set(judge)
    try:
        yield
    finally:
        _CREDENTIAL.reset(token)


def _bound_credential() -> Credential | None:
    """The bound verdict, refusing a scoped request that bound none.

    An in-process caller (a worker, the command line) binds nothing and has
    no scoped credential: it reads as before. A request under a personal
    principal, a capability or a scoped grant must have gone through the one
    binding; an entry that skipped it fails closed here instead of reading
    with no verdict at all.
    """
    bound: Credential | None = _CREDENTIAL.get()
    if bound is not _UNBOUND:
        return bound
    from precis import mcp_identity, user_context
    from precis.runtime.dispatch import _KIND_GATE

    if (
        user_context.current_principal() is not None
        or _KIND_GATE.get() is not None
        or mcp_identity.request_is_scoped()
    ):
        raise Denied(
            "this request's permissions were not bound for content reads",
            next="retry the call; if it is refused again, report the request "
            "you made to the operator",
        )
    return None


@dataclass(frozen=True)
class Principal:
    """Who a door is working for, as far as the gates need to know."""

    #: The reading identity records are owned by.
    viewer: str | None = None
    #: Owner authority over workflow tags, from the request's credential
    #: (principal.holds_owner_authority).
    owner: bool = True
    #: This run may not write, except what a kind declares in read_only_put.
    read_only: bool = False
    #: The trusted system writer (put_system); no request can be one.
    system: bool = False
    #: Kinds gated off this surface for this call.
    disabled: frozenset[str] = frozenset()
    credential: Credential | None = None

    def admits(self, kind: str, id: int) -> bool:
        """Whether the request's credential would be given this record."""
        return self.credential is None or self.credential(kind, id)


def principal(*, viewer: str | None = None, system: bool = False) -> Principal:
    """Read the caller from the request's ambient context."""
    from precis import principal as write_principal
    from precis.runtime.scope import current_scope
    from precis.utils.surface_scope import surface_disabled_kinds

    return Principal(
        viewer=viewer,
        owner=write_principal.holds_owner_authority(),
        read_only=current_scope() == "read",
        system=system,
        disabled=surface_disabled_kinds(),
        credential=None if system else _bound_credential(),
    )


def route(args: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """The private kind or the core kind that owns a call; at most one is set."""
    import precis.content as api
    from precis.private_kinds import private_kind_of

    private = private_kind_of(args)
    if private is not None:
        return private, None
    return None, api.core_kind_for(args.get("kind"), args.get("id"))


@runtime_checkable
class DoorKind(Protocol):
    """Read-only kind declarations read off a door class or door instance.

    Declared as read-only properties so concrete ``ContentHandler`` subclasses
    that narrow ``comment_type`` (``str``), ``read_only_put``
    (``ReadOnlyPut``), or ``tag_rules`` (a concrete tuple) satisfy the
    protocol covariantly, both as class objects and as instances.
    """

    @property
    def type(self) -> str: ...

    @property
    def comment_type(self) -> str | None: ...

    @property
    def owner_private(self) -> bool: ...

    @property
    def tag_rules(self) -> tuple[TagRule, ...]: ...

    @property
    def system_tags(self) -> tuple[str, ...]: ...

    @property
    def read_only_put(self) -> ReadOnlyPut | None: ...

    def kept_types(self) -> tuple[str, ...]: ...


@runtime_checkable
class Door(DoorKind, Protocol):
    """Structural contract for any door passed into the content gate.

    Every attribute and method the gate reads off a door (instance or class),
    derived from the call sites in this module:

    * ``type`` — ``_own_types``, ``_judge_pieces``, ``_judge_comments``,
      ``check_read``, ``nameable``, ``read_only_put_of``, ``_read_only_grant``,
      ``ResolvedBeforeClosing``, ``ClaimIsALease``.
    * ``comment_type`` — ``_own_types``, ``_comment_types``, ``check_read``,
      ``_read_only_grant``, ``ResolvedBeforeClosing._newest_resolves``.
    * ``owner_private`` — ``_judge_pieces``, ``_judge_comments``,
      ``check_read``, ``nameable``.
    * ``tag_rules`` — ``check_write``.
    * ``system_tags`` — ``check_write``.
    * ``read_only_put`` — ``read_only_put_of``, ``_read_only_grant``.
    * ``kept_types()`` — ``_claims``, ``_judge_pieces``, ``nameable``.
    * ``_content()`` — ``check_read``, ``nameable``.
    * ``_advisory_lock()`` — ``_read_only_grant``.
    """

    def _content(self) -> Content: ...

    def _advisory_lock(self, key: str) -> None: ...


def _own_types(cls: DoorKind) -> tuple[str, ...]:
    """The record types only this kind keeps: its own type and its comment type."""
    return tuple(t for t in (cls.type, cls.comment_type) if t is not None)


def _claims() -> tuple[dict[str, DoorKind], frozenset[str]]:
    """The exclusive types served on this layout, and the types no one owns alone.

    Exclusive: a kind's own type and its comment type. A piece type (a type a
    kind keeps beyond those two, kept_types) is shared between kinds by
    schema, a paragraph under a paper and under a draft, so it never names a
    kind: a piece is judged by its root (_judge_pieces). A type two served
    kinds claim, or one claims and another keeps as a piece, is ambiguous and
    names no kind either: its records fail closed instead of following
    whichever kind sorted last.

    With no kind selected, every registered kind is served here. This is the
    one known place where Python admits what core/0026 refuses: the Scope SQL
    judges a row against the selected kinds, and an empty selection admits
    no row, while here a record (a comment's root included) of any
    registered kind is admitted. It is main's authority default, kept on
    purpose in gr8888940. Gate step 0 removes it and closes the gap.
    """
    import precis.content as api
    from precis.content import registry

    owners: dict[str, set[DoorKind]] = {}
    pieces: set[str] = set()
    for kind in sorted(api.core_kinds() or registry.entries()):
        cls = registry.handler_class(kind)
        for kept in _own_types(cls):
            owners.setdefault(kept, set()).add(cls)
        pieces.update(t for t in cls.kept_types() if t not in _own_types(cls))
    ambiguous = frozenset(
        {t for t, classes in owners.items() if len(classes) > 1}
        | (pieces & set(owners))
    )
    exclusive = {
        t: next(iter(classes)) for t, classes in owners.items() if t not in ambiguous
    }
    return exclusive, ambiguous


def _declared() -> dict[str, DoorKind]:
    """Each exclusive record type served on this layout, and the kind that serves it.

    Without a selection every declared kind counts: no door runs on a
    deployment that selected none. Piece types are never keys: see _claims.
    """
    return _claims()[0]


def _comment_types(door: Door | None) -> frozenset[str]:
    """Every registered kind's comment type, whatever this layout selected.

    A comment is judged by its root (core/0026), and the root's kind need not
    be the kind that declares the comment type, so a comment is recognised
    even when its declaring kind is not selected here, or was refused by the
    registry for a clash (a refused kind's comment type is still judged by
    root, never by its own row). The door's own is added for a door the
    registry does not list. Read from the registry's scan: no kind module is
    imported.
    """
    from precis.content import registry

    found = set(registry.comment_types())
    if door is not None and door.comment_type is not None:
        found.add(door.comment_type)
    return frozenset(found)


def _served(door: Door | None) -> dict[str, DoorKind]:
    """The exclusive types, with the door's own when they are not ambiguous."""
    served, ambiguous = _claims()
    if door is not None:
        for kept in _own_types(door):
            if kept not in ambiguous:
                served.setdefault(kept, door)
    return served


def _mine(who: Principal, record: Any, private: bool) -> bool:
    return (
        not private
        or who.system
        or getattr(record, "owner", None) in (None, who.viewer)
    )


def _roots(content: Content | None, rows: Sequence[Any]) -> dict[int, Record]:
    """The roots of rows, read in one statement; none when no row has one."""
    wanted = sorted({row.root for row in rows if getattr(row, "root", None)})
    if not wanted or content is None:
        return {}
    return {
        root.id: root
        for root in content.get(wanted, view="keywords", follow=False, mark=None)
    }


def _judge_pieces(
    who: Principal,
    rows: Sequence[Any],
    served: Mapping[str, DoorKind],
    content: Content | None,
    *,
    only: DoorKind | None = None,
) -> list[str | None]:
    """A piece's verdict is its root's: one read of every root, failing closed.

    A row whose type no kind owns alone reads as a piece of the kind that owns
    its root. That root must be a live-or-retired top-level record of a kind
    served here (only: of exactly that kind), and that kind must keep the
    row's type as a piece; the kind's surface, the credential (for the root)
    and owner_private (for root and row) are judged as for the root itself.
    No root, a root no served kind owns, or a type the kind does not keep is
    hidden: never judged under another kind's rules.
    """
    roots = _roots(content, rows)
    verdicts: list[str | None] = []
    for row in rows:
        root = roots.get(row.root) if getattr(row, "root", None) else None
        kind = served.get(root.type) if root is not None else None
        if (
            root is None
            or kind is None
            or kind.type != root.type
            or root.root is not None
            or (only is not None and kind is not only and kind.type != only.type)
            or row.type in _own_types(kind)
            or row.type not in kind.kept_types()
        ):
            verdicts.append(HIDDEN)
        elif kind.type in who.disabled:
            verdicts.append(f"{kind.type} (not available on this surface)")
        elif (
            not who.admits(kind.type, root.id)
            or not _mine(who, root, kind.owner_private)
            or not _mine(who, row, kind.owner_private)
        ):
            verdicts.append(HIDDEN)
        else:
            verdicts.append(None)
    return verdicts


def _judge_comments(
    who: Principal,
    rows: Sequence[Any],
    served: Mapping[str, DoorKind],
    content: Content | None,
) -> list[str | None]:
    """A comment's verdict is its thing's, the record it hangs under, of any kind.

    The design's Scope rule (core/0026: every row judged by COALESCE(root,
    id)): the root must be a top-level record of a kind served here, and that
    kind's surface and the credential (for the root) decide. A comment with
    no root is its own thing, of no served kind: hidden. An owner_private root
    shows its comments to its named owner only, so an ownerless one fails
    closed as in the Scope SQL; that owner reads every comment under it,
    whoever wrote it. Every root is read in one statement (gr8888940).
    """
    roots = _roots(content, rows)
    verdicts: list[str | None] = []
    for row in rows:
        root = roots.get(row.root) if getattr(row, "root", None) else None
        kind = served.get(root.type) if root is not None else None
        if (
            root is None
            or kind is None
            or kind.type != root.type
            or root.root is not None
        ):
            verdicts.append(HIDDEN)
        elif kind.type in who.disabled:
            verdicts.append(f"{kind.type} (not available on this surface)")
        elif (
            not who.admits(kind.type, root.id)
            or (kind.owner_private and not who.system and root.owner is None)
            or not _mine(who, root, kind.owner_private)
        ):
            verdicts.append(HIDDEN)
        else:
            verdicts.append(None)
    return verdicts


def check_read(
    who: Principal,
    records: Sequence[Record],
    *,
    door: Door,
    asked: bool = False,
) -> list[str | None]:
    """For each record, None when the caller may read it, else its placeholder.

    asked marks records the call named itself: the transport judged that
    call's credential, so only the door's kind, its surface and the owner are
    judged again. Every other record is one the door reached.

    A record of an exclusive type is judged from its own row, except a
    comment (of any registered kind's comment type, whether or not that kind
    is selected here), reached or named: it is judged in full by its root,
    its thing, credential included (_judge_comments); when asked it must also
    be the door's own comment type. Door typing is a host rule the 0026 SQL does
    not model (the SQL has no doors); it is strictly narrower than the SQL
    and must stay. Any other record is a piece: it is judged by its root
    (_judge_pieces). Roots are read in one statement per judge, and only when
    the batch holds such a record. When asked, a piece must belong to the
    door's own kind.
    """
    served = _served(door)
    commented = _comment_types(door)
    verdicts: list[str | None] = [None] * len(records)
    pieces: list[int] = []
    comments: list[int] = []
    gone = f"{door.type} (not available on this surface)"
    for index, row in enumerate(records):
        kind = served.get(row.type)
        if row.type == "skill" and kind is None and row.root is None:
            if "skill" in who.disabled or not who.admits("skill", row.id) or asked:
                verdicts[index] = HIDDEN
        elif row.type in commented:
            if asked and row.type != door.comment_type:
                verdicts[index] = HIDDEN
            else:
                comments.append(index)
        elif kind is None:
            pieces.append(index)
        elif asked:
            verdicts[index] = (
                HIDDEN
                if row.type not in _own_types(door)
                or not _mine(who, row, door.owner_private)
                else gone
                if door.type in who.disabled
                else None
            )
        elif kind.type in who.disabled:
            verdicts[index] = f"{kind.type} (not available on this surface)"
        elif not who.admits(kind.type, row.id) or not _mine(
            who, row, kind.owner_private
        ):
            verdicts[index] = HIDDEN
    if pieces:
        judged = _judge_pieces(
            who,
            [records[index] for index in pieces],
            served,
            door._content(),
            only=door if asked else None,
        )
        for index, verdict in zip(pieces, judged, strict=True):
            verdicts[index] = verdict
    if comments:
        judged = _judge_comments(
            who, [records[index] for index in comments], served, door._content()
        )
        for index, verdict in zip(comments, judged, strict=True):
            verdicts[index] = verdict
    witnesses = [r.id for r in records if r.type == "seal"]
    if witnesses:
        from precis.content.seals import visible

        allowed = visible(door._content(), who, witnesses)
        for index, row in enumerate(records):
            if row.type == "seal" and row.id not in allowed:
                verdicts[index] = HIDDEN
    return verdicts


def readable(
    who: Principal, record: Record, *, door: Door, asked: bool = False
) -> bool:
    """Whether one record may be used and named; see check_read."""
    return check_read(who, [record], door=door, asked=asked)[0] is None


def citable(who: Principal, piece: Record, *, door: Door) -> bool:
    """Authorize a memory citation without exposing a plugin body in generic views.

    Optional readers own their own grant, injection and conversation policy.
    Check them on this same connection, once at citation and again when a
    verifier needs to read a passage, including after the verification call.
    """
    if piece.type not in {"corpus_passage", "conv_turn"} or door.type not in {
        "memory",
        "seal",
    }:
        return readable(who, piece, door=door)
    surface = "doc" if piece.type == "corpus_passage" else "conv"
    if (
        not piece.root
        or piece.retired_at
        or {surface, piece.type} & who.disabled
        or not who.admits(surface, piece.root)
        or not who.admits(surface, piece.id)
    ):
        return False
    content = door._content()
    actor = who.viewer or content._actor
    if not actor:
        return False
    conn = content._connection
    try:
        if surface == "doc":
            corpus = import_module("precis_corpus.read")
            call = SimpleNamespace(actor=actor, groups=content._groups)
            row = corpus.resolve(conn, call, piece.handle)
            return bool(
                row
                and row["id"] == piece.id
                and row["head"] == piece.root
                and row["type"] == piece.type
                and row["kind"] not in who.disabled
            )
        policy = import_module("precis_chat.policy").Policy.load()
        if actor != policy.owner or piece.owner != policy.owner:
            return False
        chat = import_module("precis_chat.store")
        return bool(chat.target(conn, policy, f"cv{piece.root}")["id"] == piece.root)
    except (ImportError, AttributeError, KeyError, ValueError, OSError, DispatchError):
        return False


def nameable(
    who: Principal,
    record: Any,
    *,
    door: Door | None = None,
    content: Content | None = None,
) -> bool:
    """Whether a bare-id probe may say what type a record is.

    A kind that is not served here keeps its typed refusal for a caller whose
    credential covers that kind. Anyone else learns nothing about the record.
    A record of a type some served kind (or the probing door) keeps as a
    piece, or of an ambiguous type, is judged by its root, read through
    ``content`` or the door's open request; it answers nothing when no served
    kind owns it. A comment, of any registered kind's comment type, is judged
    by its root as check_read judges it (using the same open Content), before
    the fallback to the row's own type.
    """
    served = _served(door)
    kind = served.get(record.type)

    def _open_content() -> Content | None:
        return (
            content
            if content is not None
            else (door._content() if door is not None else None)
        )

    if record.type == "seal":
        from precis.content.seals import visible

        active = _open_content()
        if active is None or record.id not in visible(active, who, [record.id]):
            return False
    if record.type in _comment_types(door):
        return _judge_comments(who, [record], served, _open_content())[0] is None
    keepers: tuple[DoorKind, ...] = (
        *served.values(),
        *([door] if door is not None else []),
    )
    if kind is None and (
        record.type in _claims()[1]
        or any(record.type in cls.kept_types() for cls in keepers)
    ):
        return _judge_pieces(who, [record], served, _open_content())[0] is None
    name = kind.type if kind is not None else record.type
    return (
        name not in who.disabled
        and who.admits(name, getattr(record, "id", 0))
        and _mine(who, record, kind.owner_private if kind is not None else True)
    )


# ── the caller's text ────────────────────────────────────────────────────────

#: Arguments of the Content doors that carry no prose: handles, relation and
#: tag names, choices, a hash, and the passage an edit looks for.
NOT_PROSE = frozenset(
    {
        "kind",
        "id",
        "tags",
        "add",
        "remove",
        "without",
        "link",
        "rel",
        "relation",
        "target",
        "replaced_by",
        "parent_id",
        "mode",
        "view",
        "expect",
        "old",
        "find",
        "mark",
    }
)

_EXTRAS = "__extras__"


def flat(args: Mapping[str, Any]) -> dict[str, Any]:
    """A call's arguments as the door receives them, the envelope unpacked."""
    extras = args.get(_EXTRAS)
    merged = dict(extras) if isinstance(extras, dict) else {}
    merged.update({key: value for key, value in args.items() if key != _EXTRAS})
    return merged


def prose(args: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Every text leaf a write door would store, labelled by its argument.

    Derived from the call, not from a list of names: an argument a door grows
    later is scanned unless it is declared in NOT_PROSE.
    """
    found: list[tuple[str, str]] = []

    def leaves(label: str, value: Any) -> None:
        if isinstance(value, str):
            found.append((label, value))
        elif isinstance(value, dict):
            for key, item in value.items():
                leaves(f"{label}[{key}]", item)
        elif isinstance(value, list | tuple):
            for index, item in enumerate(value):
                leaves(f"{label}[{index}]", item)

    for name, value in flat(args).items():
        if name not in NOT_PROSE:
            leaves(name, value)
    return found


def masked(value: Any) -> Any:
    """A value with credential-shaped text replaced, for callers that cannot rephrase."""
    from precis.utils.secret_scan import mask_secrets_deep

    return mask_secrets_deep(value)


# ── writes a run that may not write still makes ──────────────────────────────


@dataclass(frozen=True)
class ReadOnlyPut:
    """A kind's filing channel for a run that may not write.

    The run may put text, as a new record or as a comment on one. A new record
    gets exactly these tags, a status and a stamp naming the run; a comment
    gets the stamp. Both are capped in size and count against one hourly cap
    per run. Text that starts with held_prefix files into the held status
    instead of the open one.

    reserved lists the openings of a line that the kind's workflow reads as its
    own words (a resolution, a landing, a ruling), as regular-expression
    fragments matched without case. No line of the run's text may start with
    one: a run that may not write does not speak for the workflow.
    """

    tags: tuple[str, ...]
    status: str = "STATUS:open"
    held_prefix: str | None = None
    held_status: str = "STATUS:held"
    max_chars: int = 4000
    per_hour: int = 3
    reserved: tuple[str, ...] = ()

    def reserved_opening(self, text: str) -> str | None:
        """The reserved opening some line of text starts with, if any."""
        if not self.reserved:
            return None
        found = re.search(
            r"^\s*(" + "|".join(self.reserved) + ")",
            text,
            flags=re.IGNORECASE | re.MULTILINE,
        )
        return found.group(1) if found else None


_LABEL = re.compile(r"[a-z0-9_.-]{1,48}")

#: This process's label when no run id is set: one spawned server is one run.
_PROCESS_RUN = f"agent-{uuid.uuid4().hex[:8]}"

_DENIED_NEXT = (
    "this run is read-only or scoped; report the change you would make "
    "instead of making it"
)


def _run_label() -> str:
    from precis import agentlog
    from precis.utils import inproc_context

    tick = inproc_context.current()
    run = (
        str(tick.agentlog_id)
        if tick is not None and tick.agentlog_id is not None
        else os.environ.get(agentlog.ENV_VAR, "").strip()
    )
    label = f"run-{run}" if run else ""
    return label if _LABEL.fullmatch(label) else _PROCESS_RUN


def read_only_put_of(kind: str) -> ReadOnlyPut | None:
    """The filing channel a served kind declares, if any."""
    cls = _declared().get(kind)
    return cls.read_only_put if cls is not None and cls.type == kind else None


def read_only_refusal(
    verb: str, kind: str, channel: ReadOnlyPut | None, args: Mapping[str, Any]
) -> PrecisError | None:
    """Decide the one write a run that may not write can make.

    None admits the call: a put of text alone on a kind that declares a
    channel, with an id when it is a comment. Everything else is the returned
    refusal, which names the next step.
    """
    if verb != "put" or channel is None:
        return Denied(
            f"{verb} is denied by this run's permission envelope", next=_DENIED_NEXT
        )
    again = render_verb("put", kind, text="<what happened>")
    given = {key for key, value in flat(args).items() if value is not None}
    if kind == "todo":
        again = render_verb("put", kind, tags=["gripe"], text="<what happened>")
        if flat(args).get("tags") != ["gripe"] or "id" in given:
            return Denied(
                "Read-only runs may only file new gripes",
                next=again,
            )
        given.discard("tags")
    extra = sorted(given - {"kind", "id", "text"})
    if extra:
        return Denied(
            f"a read-only run's {kind} takes text only: {', '.join(extra)} refused",
            next=again
            if kind == "todo"
            else f"{again}, or with id=<handle> to comment on one",
        )
    text = flat(args).get("text")
    if not isinstance(text, str) or not text.strip():
        return BadInput(f"a read-only run's {kind} needs text", next=again)
    if len(text) > channel.max_chars:
        return BadInput(
            f"a read-only run's {kind} is capped at {channel.max_chars} "
            f"characters; this one has {len(text)}",
            next=f"shorten it and retry {again}",
        )
    opening = channel.reserved_opening(text)
    if opening is not None:
        return Denied(
            f"a read-only run's {kind} text cannot start a line with "
            f"{opening!r}: the {kind} workflow reads that as its own word",
            next="report what you found in plain words; the owner closes, "
            "lands and rules",
        )
    return None


class Granted(NamedTuple):
    """What a write the gates let through stores."""

    #: Tags the write adds: on the new record, or on the subject of a comment.
    add: list[str]
    #: Tags on the comment piece itself.
    piece: tuple[str, ...] = ()


def _read_only_grant(write: Write, door: Door, content: Content) -> Granted:
    refusal = read_only_refusal(write.verb, door.type, door.read_only_put, write.args)
    if refusal is not None:
        raise refusal
    channel = door.read_only_put
    assert channel is not None
    stamp = f"agent:{_run_label()}"
    # Count and write as one step per run: two filings of one run cannot both
    # read the count below the cap.
    door._advisory_lock(f"read-only {door.type} {stamp}")
    recent = content.find(
        types=[kind for kind in (door.type, door.comment_type) if kind is not None],
        tags=[stamp],
        since=datetime.now(UTC) - timedelta(hours=1),
        count=True,
    )
    if isinstance(recent, int) and recent >= channel.per_hour:
        raise Denied(
            f"this run already wrote {recent} {door.type} records and comments "
            f"in the last hour; a read-only run may write {channel.per_hour}",
            next="put what is left in your final report instead of filing it",
        )
    if write.subjects:
        return Granted([], (stamp,))
    held = channel.held_prefix is not None and (write.text or "").startswith(
        channel.held_prefix
    )
    status = channel.held_status if held else channel.status
    return Granted([status, *channel.tags, stamp])


# ── tags the system owns ─────────────────────────────────────────────────────

SYSTEM_NAMESPACES = frozenset({"STALE", "SRC", "CACHE", "DENSITY", "AUDIT"})
SYSTEM_NAMES = frozenset(
    {
        "DREAM:consolidated",
        "DREAM:acquire",
        "consolidated",
        "acquire",
        "retracted-premise",
    }
)


def refuse_system_tags(names: Sequence[str], owned: Sequence[str] = ()) -> None:
    """Refuse tag names a detector, provenance writer or the factory maintains.

    ``owned`` is a kind's own ``system_tags``: a name, or a namespace written
    with its colon (``"plan:"``).
    """
    for name in names:
        if not isinstance(name, str):
            continue
        prefix, colon, _ = name.partition(":")
        if (
            (colon and prefix in SYSTEM_NAMESPACES)
            or name in SYSTEM_NAMES
            or name in owned
            or (colon and f"{prefix}:" in owned)
        ):
            raise BadInput(
                f"{name} is system-owned and not available through tag yet",
                next="let the owning detector or provenance writer maintain this tag",
            )


# ── writes ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Write:
    """What a door is about to write, as the gates need to see it."""

    verb: str
    #: The existing records the write changes; empty when it creates one.
    #: For a write to a piece, the root it is judged under.
    subjects: Sequence[Record] = ()
    #: The existing pieces (comments) the write changes under its subjects.
    pieces: Sequence[Record] = ()
    add: Sequence[str] = ()
    remove: Sequence[str] = ()
    #: Prose this same call stores: a new body or a new comment.
    text: str | None = None
    #: The why a tag call gives (its reason=, stored as a comment beside it).
    reason: str | None = None
    #: The caller's own arguments, for the read-only channel.
    args: Mapping[str, Any] = field(default_factory=dict)


#: A kind's guard on a tag change; it raises to refuse.
TagRule = Callable[[Principal, Content, Write, Door], None]


def check_write(
    who: Principal, write: Write, *, door: Door, content: Content
) -> Granted:
    """Refuse a write, or return the tags it stores.

    Runs inside the door's transaction, before anything is stored. A put from
    a run that may not write keeps only its kind's declared tags and its
    stamp. A run that may not write changes no existing piece: the filing
    channel only adds.

    A ``user_secret:`` addition is refused first, for the system writer too:
    every door's tag additions pass here, and the system return below skips
    the kind's tag rules (gr8888969).
    """
    refuse_tags(write.add, kind=door.type)
    if who.system:
        if door.type == "todo":
            from precis.content.daily import claim_rule

            claim_rule(who, content, write, door)
        return Granted(list(write.add))
    if who.read_only and write.pieces:
        refusal = read_only_refusal(write.verb, door.type, None, write.args)
        assert refusal is not None
        raise refusal
    granted = Granted(list(write.add))
    if who.read_only and write.verb == "put":
        granted = _read_only_grant(write, door, content)
    refuse_system_tags([*granted.add, *write.remove], door.system_tags)
    judged = replace(write, add=granted.add)
    for rule in door.tag_rules:
        rule(who, content, judged, door)
    return granted


#: Generated notices that may sit on top of a ``resolved:`` comment: the
#: close-cascade note and the parked wake line (handlers/gripe.py
#: ``_SYSTEM_WAKE_RE``, the same two shapes).
_SYSTEM_NOTICE = re.compile(
    r"^\s*(?:"
    r"gr\d+ closed \(.*\) — next: (?:unblocked|re-evaluate)\s*$"
    r"|unparked: (?:ref_done|sha_in_prod|spec_landed|date|text|until) "
    r".* met \(.+\)\s*$"
    r")"
)
_NOTICE_KEYS = ("close_notice", "unpark_notice")


@dataclass(frozen=True)
class ResolvedBeforeClosing:
    """A closing status needs the discussion to end on a ``resolved:`` comment.

    A comment put in the same call counts, so it must start with the prefix
    itself. A new record cannot be born with a terminal status.
    """

    statuses: tuple[str, ...]
    terminal: tuple[str, ...]
    prefix: str = "resolved:"

    def _newest_resolves(self, content: Content, door: Door, subject: Record) -> bool:
        rows = content.find(
            types=door.comment_type, under=subject.id, order="created", limit=5
        )
        for row in rows if isinstance(rows, list) else ():
            data = row.data if isinstance(row.data, dict) else {}
            text = row.text or ""
            if any(data.get(key) for key in _NOTICE_KEYS) or _SYSTEM_NOTICE.match(text):
                continue
            return text.lstrip().startswith(self.prefix)
        return False

    def __call__(
        self, who: Principal, content: Content, write: Write, door: Door
    ) -> None:
        closing = [
            name
            for name in write.add
            if name in {f"STATUS:{status}" for status in self.statuses}
        ]
        if not closing:
            return
        example = f"{self.prefix} <sha or reason> — <how verified>"
        if write.verb == "put" and not write.subjects:
            born = [
                name
                for name in closing
                if name in {f"STATUS:{status}" for status in self.terminal}
            ]
            if born:
                raise BadInput(
                    f"a new {door.type} cannot be filed already closed",
                    next="file it, then "
                    + render_verb(
                        "put", door.type, id="<new id>", text=example, tags=born
                    ),
                )
            return
        changing = [
            subject
            for subject in write.subjects
            if any(name not in subject.tags for name in closing)
        ]
        if write.verb == "put":
            if (write.text or "").lstrip().startswith(self.prefix):
                return
            open_ended = changing
        else:
            open_ended = [
                subject
                for subject in changing
                if not self._newest_resolves(content, door, subject)
            ]
        if open_ended:
            subject = open_ended[0]
            raise BadInput(
                f"closing {subject.handle} needs its newest comment to start "
                f"with {self.prefix!r} (a comment put in the same call counts, "
                "so it must start with it too)",
                next=render_verb(
                    "put", door.type, id=subject.handle, text=example, tags=closing
                ),
            )


@dataclass(frozen=True)
class ClaimIsALease:
    """A claim is a compare-and-set: a worker cannot take a live claim another holds.

    Live means present and unexpired: a lease that expires, and a claim the
    tag door wrote, which carries no expiry and holds until it is removed
    (gr8888386).
    """

    namespace: str = "claimed-by"
    elsewhere: str = "pick another one"
    ttl_hours: int = 4

    def __call__(
        self, who: Principal, content: Content, write: Write, door: Door
    ) -> None:
        prefix = f"{self.namespace}:"
        claims = list(dict.fromkeys(n for n in write.add if n.startswith(prefix)))
        if not claims:
            return
        if len(claims) > 1:
            raise BadInput(
                f"pass at most one {prefix} tag per call",
                next="add only your own claim",
            )
        if who.owner or not write.subjects:
            return
        ids = [subject.id for subject in write.subjects]
        # content.tags returns unexpired taggings only.
        for tagging in content.tags(ids, namespaces=self.namespace):
            if tagging.name != claims[0]:
                holder = tagging.name[len(prefix) :]
                lasts = (
                    f"retry later: a claim lease expires {self.ttl_hours}h "
                    "after it was last asserted"
                    if tagging.expires_at is not None
                    else "this claim holds until its holder removes it"
                )
                raise BadInput(
                    f"{door.type} id={tagging.record} is already claimed by "
                    f"{holder!r} (live claim)",
                    next=f"{self.elsewhere}, or {lasts}; the owner may take "
                    "over by claiming again",
                )


@dataclass(frozen=True)
class OwnerLifts:
    """Anyone may set this marker; only the owner removes it."""

    name: str = "halt"

    def __call__(
        self, who: Principal, content: Content, write: Write, door: Door
    ) -> None:
        if who.owner:
            return
        for name in write.remove:
            if name == self.name or name.startswith(f"{self.name}:"):
                raise BadInput(
                    f"removing {name!r} is owner-only; workers may add "
                    f"{self.name} but not clear it",
                    next="report why it can be lifted; the owner (the install "
                    "bearer or the command line on the host) removes it",
                )
