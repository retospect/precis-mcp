"""Shared doors for kinds stored through Content.

A kind's own operation opens _request(), calls _find() to select handles,
then _read() at the required level and processes the returned Records.
In-process callers use records, edges and find_records, sharing the doors'
request identity and selection without depending on their rendered answers.
The request owns one connection and transaction; nested operations share it.
Kinds declare their type, code, permitted data keys and default tags.
Optional comment types and terminal statuses enable append-only discussion and
open listings here, so later kinds share the same transaction and paging rules.
Release namespaces and statuses let tag changes drop leases in that transaction.
Rendering hooks consume one Record; the base composes batches and fisheyes.
Door signatures declare shared arguments; data_keys extends put/edit, and the
comment/list declarations enable put's id and the open listing's offset;
page_links enables offset for a single focus with view=links;
placeable enables put's parent_id (placement.py).
Search's _Query table owns its accepted names and types. The
typed tool inventory reads these same declarations, without legacy runtime
arguments. Finite choices below also drive validation.
Access is decided in gate.py: a door passes every record it uses or renders
through gate.check_read and every write through gate.check_write, and keeps
no check of its own. Text is masked on the way in for callers that reach a
door without the runtime's secret refusal.

A get defaults to one shared depth-1 fisheye. Each authorized focus has
its own full slot before any neighbor is selected. Hooks add only visible
pieces, after filtering their root and the caller's access. Retired legacy spellings
(extent, ring, eye-ladder view labels) are refused by the host and the runtime
door with the served call that replaces them, legacy-only arguments named as
cut; retired_call holds the one translation (gr8887968).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, replace
from datetime import datetime
from typing import Any, ClassVar, Protocol

import psycopg
from mcp_dispatch.registry import current_get
from mcp_dispatch_pg import Content, Link, Record
from mcp_dispatch_pg.content import Conflict as ContentConflict
from mcp_dispatch_pg.content import EmbedFailed
from psycopg import Connection

import precis.content as api
from precis.content import _comment_delete, _relations, _search, gate, placement
from precis.content.user_secret import refuse_tags, refuse_user_secret
from precis.derive.policy import GENERIC, DerivePolicy
from precis.errors import (
    BadInput,
    Conflict,
    Denied,
    Gone,
    NotFound,
    Unsupported,
    Upstream,
)
from precis.protocol import Handler, Response
from precis.utils.callform import EYE_LABELS, RECALL_SUFFIX
from precis.utils.search_merge import SearchHit

_log = logging.getLogger(__name__)
_WINDOW: ContextVar[tuple[Record, int | str | None, int | None] | None] = ContextVar(
    "content_window", default=None
)


def _failure(error: BaseException) -> str:
    """The outcome of a failed write: the error and, under it, its cause."""
    text = f"failed: {type(error).__name__}: {error}"
    cause = error.__cause__
    return text if cause is None else f"{text} (from {type(cause).__name__}: {cause})"


#: The retired legacy read spellings: extent's ladder rungs (and the same
#: labels on view) and ring. +recall and ring have no equivalent on core.
_RUNGS: dict[str, dict[str, Any]] = {
    "verbatim": {"view": "full"},
    "full": {"view": "full"},
    "summary": {"view": "summary"},
    "kwd": {"view": "keywords"},
    "keywords": {"view": "keywords"},
    "fisheye": {"view": "fisheye", "depth": 1},
    "fisheye+1hop": {"view": "fisheye", "depth": 1},
    "fisheye+2hop": {"view": "fisheye", "depth": 2},
    "fisheye+3hop": {"view": "fisheye", "depth": 3},
}
_RECALL = RECALL_SUFFIX


def _rung(value: Any) -> dict[str, Any]:
    """The served view (and depth) of one legacy ladder rung."""
    label = value.strip() if isinstance(value, str) else ""
    label = label.removesuffix(_RECALL)
    return dict(_RUNGS.get(label, {"view": "fisheye", "depth": 1}))


def _eye_label(value: Any, served: Sequence[str]) -> bool:
    """A legacy ladder label on view that this door does not serve as a view.

    The vocabulary is the translator's (callform.EYE_LABELS, the +recall
    suffix, fisheye+Nhop); labels that are also served views (summary,
    fisheye) stay valid.
    """
    if not isinstance(value, str):
        return False
    label = value.strip()
    legacy = (
        label in EYE_LABELS or label.startswith("fisheye+") or label.endswith(_RECALL)
    )
    return legacy and label not in served


class ConnectionSource(Protocol):
    """A pool that lends connections without exposing its storage implementation."""

    def connection(self) -> AbstractContextManager[Connection[Any]]: ...


@contextmanager
def _request_session(
    pool: ConnectionSource,
    *,
    actor: str | Callable[[], str],
    viewer: str | Callable[[], str | None] | None = None,
    groups: Sequence[int] | Callable[[], Sequence[int] | None] | None = None,
    system: bool = False,
) -> Iterator[tuple[Content, gate.Principal, Connection[Any]]]:
    """Bind Content within one borrowed connection's transaction and map errors."""
    try:
        # A reader resolver can borrow from this same pool to map an
        # account. Resolve first so a one-connection pool cannot deadlock.
        resolved_actor = actor() if callable(actor) else actor
        resolved_viewer = viewer() if callable(viewer) else viewer
        resolved_groups = groups() if callable(groups) else groups
        # Before a connection is borrowed: a scoped request that bound no
        # credential is refused here and reads nothing.
        who = gate.principal(viewer=resolved_viewer, system=system)
        with pool.connection() as connection, connection.transaction():
            content = api.bind(
                connection,
                actor=resolved_actor,
                viewer=resolved_viewer,
                groups=resolved_groups,
            )
            yield content, who, connection
    except ContentConflict as error:
        raise Conflict(
            "expect is stale; the record changed",
            next=f"get {error.current.handle} view=meta, merge and retry with its hash",
        ) from error
    except EmbedFailed as error:
        raise Upstream(
            "Embedding failed; nothing was stored",
            next="retry when the embedder answers",
        ) from error
    except PermissionError as error:
        raise Denied(
            str(error), next="choose a record readable by this viewer"
        ) from error
    except BadInput:
        raise
    except (
        psycopg.IntegrityError,
        psycopg.errors.InvalidParameterValue,
        psycopg.errors.RaiseException,
    ) as error:
        raise BadInput(
            error.diag.message_primary or "Invalid content arguments",
            next="correct the arguments and retry",
        ) from error
    except ValueError as error:
        raise BadInput(str(error), next="correct the arguments and retry") from error
    except (psycopg.Error, RuntimeError, OSError) as error:
        raise Upstream(
            "Content operation failed",
            next="retry after the content backend recovers",
        ) from error


def probe_record_type(
    pool: ConnectionSource,
    id: int | str,
    *,
    actor: str | Callable[[], str],
    viewer: str | Callable[[], str | None] | None = None,
    groups: Sequence[int] | Callable[[], Sequence[int] | None] | None = None,
) -> str | None:
    """Probe a bare id without a kind door, preserving piece-root checks.

    Used when a copied database has no enabled core kind handler to borrow.
    Reads the record without following replacements or marking attention,
    then asks ``gate.nameable`` with ``door=None`` and the open ``Content``
    so piece-root visibility is checked on the same connection.
    """
    with _request_session(pool, actor=actor, viewer=viewer, groups=groups) as (
        content,
        who,
        _,
    ):
        rows = content.get(id, view="keywords", follow=False, mark=None)
        if rows and gate.nameable(who, rows[0], door=None, content=content):
            return str(rows[0].type)
        return None


def derive_title(text: str, *, max_len: int = 80) -> str:
    """Use the first nonempty stripped line, truncating with an ellipsis."""
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return first[: max_len - 1].rstrip() + "…" if len(first) > max_len else first


def replace_passage(text: str, old: str, new: str) -> str:
    """Replace a nonempty, exact anchor with one possible starting position."""
    start = text.find(old)
    if not old or start < 0 or text.find(old, start + 1) >= 0:
        raise BadInput(
            "old must match exactly once (a nonempty, exact passage)",
            next="read the current text and choose a unique old passage",
        )
    return text[:start] + new + text[start + len(old) :]


def _json(value: Any) -> str:
    def encode(item: Any) -> str:
        if isinstance(item, bytes):
            return item.hex()
        if isinstance(item, datetime):
            return item.isoformat()
        raise TypeError(f"Cannot render {type(item).__name__}")

    return json.dumps(value, default=encode, ensure_ascii=False, indent=2)


class ContentHandler(Handler):
    """Request-scoped operations; subclasses supply declarations and render hooks."""

    type: ClassVar[str]
    derive_policy: ClassVar[DerivePolicy] = GENERIC
    code: ClassVar[str]
    data_keys: ClassVar[frozenset[str]] = frozenset()
    #: Help text per ``data_keys`` entry, with its ``e.g.``; the wrapper generator reads it.
    data_docs: ClassVar[Mapping[str, str]] = {}
    default_tags: ClassVar[tuple[str, ...]] = ()
    comment_type: ClassVar[str | None] = None
    #: The kind's workflow decides from its live comments, so retiring or
    #: restoring one is a write to that workflow: only the system writer
    #: may (_comment_delete). A caller corrects a comment with a new one.
    #: Every kind with a comment_type says so in its own class body.
    comments_are_evidence: ClassVar[bool] = False
    has_witnesses: ClassVar[bool] = False
    page_links: ClassVar[bool] = False
    log_puts: ClassVar[bool] = False
    terminal_statuses: ClassVar[tuple[str, ...]] = ()
    release_namespaces: ClassVar[tuple[str, ...]] = ()
    release_statuses: ClassVar[tuple[str, ...]] = ()
    # The kind's gates (precis.content.gate): an owned record is shown to its
    # owner only; guards on tag changes; what a run that may not write still
    # files here. Every kind refuses a user_secret tag until the new layout
    # enforces it (precis.content.user_secret, gr8888969); a kind that
    # declares its own tag_rules lists that rule too.
    owner_private: ClassVar[bool] = False
    tag_rules: ClassVar[tuple[gate.TagRule, ...]] = (refuse_user_secret,)
    #: Tag names (or ``"namespace:"``) only the system writer adds or removes.
    system_tags: ClassVar[tuple[str, ...]] = ()
    read_only_put: ClassVar[gate.ReadOnlyPut | None] = None
    #: put takes parent_id, a structural parent of this kind (placement.py).
    placeable: ClassVar[bool] = False
    comment_preview_chars: ClassVar[int] = 400
    window_size: ClassVar[int] = 5
    reverse_display: ClassVar[bool] = False
    get_views: ClassVar[tuple[str, ...]] = (
        "full",
        "summary",
        "keywords",
        "fisheye",
        "meta",
        "links",
        "history",
    )
    edit_modes: ClassVar[tuple[str, ...]] = ("replace", "find-replace")
    edit_id_list = "refuse"

    @classmethod
    def door_choices(cls, verb: str) -> dict[str, tuple[str, ...]]:
        """Finite public values, shared by validation and typed wrappers.

        Search mode spelling is case/whitespace insensitive; its canonical
        spellings are listed here. Data values remain unrestricted JSON.
        """
        if verb == "get":
            return {"view": cls.get_views, "mark": ("read",)}
        if verb == "search":
            return {"view": cls.search_views(), "mode": tuple(_search.MODES)}
        if verb == "edit":
            return {"mode": cls.edit_modes}
        return {}

    @classmethod
    def search_views(cls) -> tuple[str, ...]:
        """Views supported by the search renderer, including a kind's index."""
        views = ("summary", "keywords", "full")
        return (*views, "index") if cls.default_listing_view == "index" else views

    @classmethod
    def retired_call(
        cls, verb: str, arguments: dict[str, Any]
    ) -> tuple[str, dict[str, Any]] | None:
        """The served arguments replacing a retired legacy read spelling, or None.

        The port keeps one way to say each thing: the host refuses the old
        spelling and names this corrected call, never aliasing it. extent's
        rungs and eye-ladder view labels become view plus depth; ring and the
        +recall suffix have no equivalent here and are dropped (named as cut).
        A delete's ``comment=<number>`` becomes the call that applies to the
        kind; when that call is on another path, the arguments carry it as
        ``path`` (_comment_delete.number_correction).
        """
        if verb == "delete":
            found = _comment_delete.number_correction(cls, arguments)
            if found is None:
                return None
            message, path, fixed = found
            return message, {"path": path, **fixed}
        if verb != "get":
            return None
        old: list[str] = [key for key in ("extent", "ring") if key in arguments]
        if _eye_label(arguments.get("view"), cls.get_views):
            old.append("view")
        if not old:
            return None
        fixed = {
            key: value
            for key, value in arguments.items()
            if key not in ("extent", "ring", "view")
        }
        rung = arguments.get("extent", arguments.get("view"))
        if "extent" in arguments or "view" in old:
            fixed.update(_rung(rung))
        elif "view" in arguments:
            fixed["view"] = arguments["view"]
        # The retry must bind to the served door: arguments only the legacy
        # door took (q's group selector, ...) are dropped and named as cut.
        from precis.mcpd._inventory import argument_set

        served = argument_set(cls, verb)
        legacy_only = sorted(key for key in fixed if key not in served)
        for key in legacy_only:
            fixed.pop(key)
        cut = [
            name
            for name, gone in (
                ("ring", "ring" in arguments),
                ("+recall", isinstance(rung, str) and rung.strip().endswith(_RECALL)),
            )
            if gone
        ] + [f"`{key}`" for key in legacy_only]
        names = ", ".join(f"`{key}`" for key in old if key != "view")
        if "view" in old:
            label = arguments["view"]
            names = ", ".join(filter(None, (names, f"view={label!r}")))
        spelling = "is the legacy spelling" if len(old) == 1 else "are legacy spellings"
        message = (
            f"{names} {spelling}; this kind takes view, and depth 1-3 "
            'with view="fisheye" for the neighbourhood'
        )
        if cut:
            have, are = ("has", "is") if len(cut) == 1 else ("have", "are")
            message += f" ({' and '.join(cut)} {have} no equivalent here and {are} cut)"
        return message, fixed

    def __init__(
        self,
        pool: ConnectionSource,
        *,
        actor: str | Callable[[], str],
        viewer: str | Callable[[], str | None] | None = None,
        groups: Sequence[int] | Callable[[], Sequence[int] | None] | None = None,
    ) -> None:
        """Accept trusted identity resolvers, evaluated anew inside each request.

        The caller supplies the pool and acting user from its authenticated
        scope (including actor_for's stdio attribution). Identity is never a
        door argument. Viewer/groups retain Content's permission semantics.
        """
        self._pool = pool
        self._actor = actor
        self._viewer = viewer
        self._groups = groups
        self._system = False
        self._bound: ContextVar[Content | None] = ContextVar(
            "content_request", default=None
        )
        self._who: ContextVar[gate.Principal | None] = ContextVar(
            "content_principal", default=None
        )
        self._connection: ContextVar[Connection[Any] | None] = ContextVar(
            "content_connection", default=None
        )

    def _advisory_lock(self, key: str) -> None:
        """Hold a named lock until the open request's transaction ends."""
        connection = self._connection.get()
        if connection is not None:
            connection.execute(
                "SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(%s, 0))",
                (key,),
            )

    def _principal(self) -> gate.Principal:
        """The caller the gates judge: the open request's, resolved once."""
        who = self._who.get()
        if who is None:
            viewer = self._viewer() if callable(self._viewer) else self._viewer
            who = gate.principal(viewer=viewer, system=self._system)
        return who

    @contextmanager
    def _request(self, *, actor: str | None = None) -> Iterator[Content]:
        """Bind Content within one borrowed connection's transaction."""
        active = self._bound.get()
        if active is not None:
            yield active
            return
        with _request_session(
            self._pool,
            actor=self._actor if actor is None else actor,
            viewer=self._viewer,
            groups=self._groups,
            system=self._system,
        ) as (content, who, connection):
            token = self._bound.set(content)
            bound_who = self._who.set(who)
            bound_connection = self._connection.set(connection)
            try:
                yield content
            finally:
                self._connection.reset(bound_connection)
                self._who.reset(bound_who)
                self._bound.reset(token)

    def _content(self) -> Content:
        content = self._bound.get()
        if content is None:
            raise RuntimeError("Open _request() before reading content")
        return content

    def record_type(self, id: int | str) -> str | None:
        """Probe a bare id without following replacements or marking attention.

        A record whose type this caller may not learn answers as an absent one.
        """
        with self._request() as content:
            rows = content.get(id, view="keywords", follow=False, mark=None)
            if rows and gate.nameable(
                self._principal(), rows[0], door=self, content=content
            ):
                return str(rows[0].type)
            return None

    def records(
        self, ids: int | str | Sequence[int | str], *, mark: str | None = None
    ) -> list[Record]:
        """Read exact records in caller order, omitting absent or wrong-kind ids.

        As with get, follow replacements only within this kind and omit retired
        records without a live successor. Validate type before marking attention.
        """
        if mark not in ("read", None):
            raise BadInput(
                "mark must be read or null", next="use mark=null to skip attention"
            )
        handles = list(ids) if not isinstance(ids, int | str) else [ids]
        if not handles:
            return []
        handles = self._handles(handles)
        with self._request() as content:
            originals = content.get(handles, follow=False, mark=None)
            own_ids = [row.id for row in originals if row.type == self.type]
            if not own_ids:
                return []
            rows = [
                row
                for row in content.get(own_ids, mark=None)
                if row.type == self.type and row.retired_at is None
            ]
            # A row the caller named is asked; a successor the read followed
            # to was reached, and is judged as reached (the per-id credential).
            who, named = self._principal(), set(own_ids)
            asked = [row for row in rows if row.id in named]
            reached = [row for row in rows if row.id not in named]
            hidden = {
                row.id
                for batch, is_asked in ((asked, True), (reached, False))
                for row, mask in zip(
                    batch,
                    gate.check_read(who, batch, door=self, asked=is_asked),
                    strict=True,
                )
                if mask is not None
            }
            rows = [row for row in rows if row.id not in hidden]
            if mark is not None and rows:
                rows = content.get([row.id for row in rows], mark=mark)
            return rows

    def edges(
        self,
        ids: int | str | Sequence[int | str],
        *,
        incoming: bool = False,
        types: str | Sequence[str] | None = None,
    ) -> list[Link]:
        """Read oriented links of this kind's readable records without attention.

        Every destination (the far end, in either direction) is judged by
        gate.check_read as a reached record, in one batched read (constant
        statements however many links there are): keywords level, no bodies
        (``_relations.destinations``, the judgement view=links shares).
        As the fisheye renders it: a link to a replaced record already names
        its live successor, judged as itself; a retired destination with no
        live successor is omitted (its plain get is Gone); a live destination
        this caller may not read, and one the read did not return, keep
        their edge and lose its id, name and note, titled the placeholder.
        """
        with self._request() as content:
            rows = self.records(ids)
            if not rows:
                return []
            links = content.links(
                [row.id for row in rows], incoming=incoming, types=types
            )
            judged = _relations.destinations(self, content, links)
            return [
                link
                if link.dst is None or link.dst not in judged.masks
                else replace(
                    link,
                    dst=None,
                    dst_name=None,
                    title=judged.masks[link.dst],
                    note=None,
                )
                for link in links
                if link.dst not in judged.retired
            ]

    def find_records(self, **arguments: Any) -> tuple[list[Record], str]:
        """Return search's page projections and notice through the same selection.

        Pass view="full" when stored text is needed. Counts have no record page;
        use search for those. The notice is separate from rendered record text.
        """
        page = _search._select(self, arguments)
        if not isinstance(page.result, list):
            raise BadInput(
                "count cannot return records", next='use search {"count": true}'
            )
        return page.result, page.notice

    def _find(self, **filters: Any) -> list[Record]:
        """Find this type's records; callers then read their handles as needed."""
        if "types" in filters or filters.get("count"):
            raise BadInput(
                "_find selects this type's records, without types or count overrides",
                next="remove types and count",
            )
        rows = self._content().find(types=self.type, **filters)
        assert isinstance(rows, list)
        return rows

    def _read(
        self, handles: int | str | Sequence[int | str], *, view: str = "full", **kw: Any
    ) -> list[Record]:
        """Read package-resolved handles at the requested presentation level."""
        return self._content().get(handles, view=view, **kw)

    def render_full(self, record: Record) -> str:
        """Render the title and exact stored text."""
        return f"# {record.handle} — {record.title or ''}\n\n{record.text or ''}"

    def render_summary(self, record: Record) -> str:
        """Render the title and the package's stored summary or fallback excerpt."""
        return f"## {record.handle} — {record.title or ''}\n\n{record.summary or ''}"

    def render_keywords(self, record: Record) -> str:
        """Render the title and stored keyword terms."""
        return f"- {record.handle} — {record.title or ''}: {', '.join(record.keywords)}"

    def _render(self, rows: list[Record], *, view: str, counted: bool = True) -> str:
        if view == "meta":
            return _json(
                [
                    {
                        key: value
                        for key, value in asdict(row).items()
                        if key not in ("text", "bytes")
                    }
                    for row in rows
                ]
            )
        hooks = {
            "full": self.render_full,
            "summary": self.render_summary,
            "keywords": self.render_keywords,
        }
        if view != "fisheye":
            return "\n\n".join(hooks[view](row) for row in rows)
        focus = [row for row in rows if row.step == 0]
        parts = [
            self.render_full(row)
            + ("\n\n[working copy available]" if row.has_working else "")
            for row in focus
        ]
        reached = [
            row for row in rows if row.step != 0 and row.type != self.comment_type
        ]
        masks = gate.check_read(self._principal(), reached, door=self)
        groups: dict[tuple[int | None, str | None], list[str]] = {}
        for row, mask in zip(reached, masks, strict=True):
            blocks = groups.setdefault((row.step, row.via), [])
            if mask is None:
                text = hooks[row.level](row)
                if row.fanout is not None and self._principal().credential is None:
                    text += f"\n(+{row.fanout} links — not expanded)"
                blocks.append(text)
            elif mask == gate.HIDDEN and f"- {mask}" not in blocks:
                # One line for every record of a group this caller cannot
                # read. A record of a kind off this surface shows nothing.
                blocks.append(f"- {mask}")
        for (step, via), blocks in groups.items():
            if blocks:
                parts.append(f"### Step {step} via {via}\n\n" + "\n\n".join(blocks))
        parts.extend(
            f"Omitted: {row.omitted} one-step records"
            if counted
            else "Omitted: not counted"
            for row in focus
        )
        return "\n\n".join(parts)

    def _seen_walk(
        self, content: Content, rows: list[Record], *, limit: int
    ) -> tuple[list[Record], bool]:
        """A fisheye's rows with every branch ended at a record the caller
        may not see (gr8888386), and whether its omitted count may show.

        Content walks every record its own permission model admits; the gate
        hides more (a kind not served here, off this surface, outside the
        credential). A hidden record still shows as its placeholder at its
        step (a record of a kind off this surface shows nothing: _render),
        but nothing reached through it may show: no record, relation name or
        step heading.

        Step 1 holds the focus's direct neighbours and its ancestor chain; an
        ancestor above a hidden ancestor was reached through it and stays
        only when the focus links to it directly. From step 2 on, the walk's
        rows do not say which record each was reached from: where some row of
        the previous step was hidden or dropped, a row is kept only when a
        record the caller sees at that step reaches it by one of the hops
        Content's walk takes there (its parent, a child, a link either way),
        and it is labelled by that hop. A walk with nothing hidden costs no
        statement.

        Content counts the focus's one-step records it did not return, every
        ancestor among them, before the gate judges any, and a short walk does
        not prove it returned them all: each source's links are capped as raw
        rows before their destinations are deduplicated, and a walk bound to
        groups skips records it may not read. So a count shows only when it is
        zero, the walk stopped short of its limit, and nothing in it was
        hidden or cut; any other count reads "not counted".

        Residual until the gate's scope is inside Content's walk (gate step
        (a), mcp-dispatch-pg 0.3):
        - a hidden record still takes a slot of the limit, and a record's
          step is its distance in the unfiltered walk, so one reached first
          through a hidden record and later by a longer visible route is
          left out;
        - "Omitted: 0" against "not counted" is one bit a hidden record sets,
          including one of a kind off this surface, which shows no line, and
          one left out by the raw-link cap or by the groups a walk is bound to;
        - a group's placeholder line sits where its first hidden record falls
          in Content's order (_render).
        """
        reached = [row for row in rows if row.step]
        focus = [row for row in rows if not row.step]
        # A positive count may hold records the gate would hide: never shown.
        none_left = all(row.omitted == 0 for row in focus)
        if not reached:
            return rows, len(rows) < limit and none_left
        masks = gate.check_read(self._principal(), reached, door=self)
        hidden = {row.id for row, mask in zip(reached, masks, strict=True) if mask}
        first = [row for row in reached if row.step == 1]
        level = self._cut_chain(content, focus, first, hidden)
        counted = (
            len(rows) < limit and not hidden and len(level) == len(first) and none_left
        )
        kept = [*focus, *level]
        walked = {row.id for row in first}
        seen = [row for row in level if row.id not in hidden]
        for step in range(2, max(row.step or 0 for row in reached) + 1):
            level = [row for row in reached if row.step == step]
            if {row.id for row in seen} != walked:
                near = self._one_step(content, seen, level)
                level = [
                    replace(row, via=near[row.id]) for row in level if row.id in near
                ]
            kept.extend(level)
            walked = {row.id for row in reached if row.step == step}
            seen = [row for row in level if row.id not in hidden]
        return kept, counted

    def _cut_chain(
        self,
        content: Content,
        focus: list[Record],
        first: list[Record],
        hidden: set[int],
    ) -> list[Record]:
        """Step 1 without the ancestors reached through a hidden ancestor.

        Content lists the ancestor chain at step 1 by "parent", and a small
        limit can leave an ancestor out of it. The chain is traced from the
        focus over parent, then root, through the returned rows only; an
        ancestor the trace does not reach, whether it sits past a hidden
        ancestor or past one the limit left out, stays only when the focus
        links to it, and is then labelled by that link.
        """
        chain = {row.id: row for row in first if row.via == "parent"}
        if not focus or not chain:
            return first
        allowed: set[int] = set()
        at = focus[0]
        while True:
            up = at.parent if at.parent is not None else at.root
            if up is None or up not in chain or up in allowed:
                break
            allowed.add(up)
            if up in hidden:
                break
            at = chain[up]
        beyond = chain.keys() - allowed
        if not beyond:
            return first
        direct = self._linked(content, [focus[0].id])
        return [
            replace(row, via=direct[row.id]) if row.id in beyond else row
            for row in first
            if row.id not in beyond or row.id in direct
        ]

    def _one_step(
        self, content: Content, seen: list[Record], level: list[Record]
    ) -> dict[int, str | None]:
        """Each row of level one hop from seen, and the hop that reaches it.

        The hops Content's walk takes past step 1: a record's parent (else
        its root), its children, and its links either way. No siblings, no
        ancestor chain, no limit: this only judges rows the walk returned.
        """
        if not seen:
            return {}
        ids = {row.id for row in seen}
        by_id = {row.id: row for row in seen}
        near: dict[int, str | None] = {}
        for row in seen:
            up = row.parent if row.parent is not None else row.root
            if up is not None:
                near.setdefault(up, "parent")
        for row in level:
            if row.parent in ids or (
                row.parent is None and row.root in ids and by_id[row.root].root is None
            ):
                near.setdefault(row.id, "child")
        for other, via in self._linked(content, sorted(ids)).items():
            near.setdefault(other, via)
        return near

    def _linked(self, content: Content, ids: list[int]) -> dict[int, str | None]:
        """Records ids link to or are linked from, by the relation's name
        as seen from ids (an incoming link by its inverse, as the walk does)."""
        found: dict[int, str | None] = {}
        for link in content.links(ids):
            if link.dst is not None:
                found.setdefault(link.dst, link.type)
        inverse = {
            name: slug
            for slug, (name, _) in api.link_types(content).items()
            if name is not None
        }
        for link in content.links(ids, incoming=True):
            if link.dst is not None:
                found.setdefault(link.dst, inverse.get(link.type, link.type))
        return found

    def _refuse(self, arguments: dict[str, Any]) -> None:
        if arguments:
            names = ", ".join(sorted(arguments))
            raise BadInput(
                f"{names} not available for this kind yet",
                next=f"retry without {names}",
            )

    def _handles(self, id: Any) -> list[int | str]:
        handles = id if isinstance(id, list) else [id]
        if any(
            isinstance(handle, str) and (handle.startswith("/") or "~" in handle)
            for handle in handles
        ):
            self._refuse({"id": id})
        if not handles or any(
            isinstance(handle, bool)
            or not isinstance(handle, int | str)
            or (isinstance(handle, int) and handle <= 0)
            or (isinstance(handle, str) and not handle.strip())
            for handle in handles
        ):
            raise BadInput(
                "id requires a handle or a nonempty list", next="pass id=<handle>"
            )
        return handles

    @classmethod
    def kept_types(cls) -> tuple[str, ...]:
        """Every record type this kind keeps: a membership test, never a reverse map.

        The gate asks "does the kind that owns this root keep this type?"; it
        never reads a type here back to a kind, since piece types are shared
        between kinds (gate._claims).
        """
        return tuple(t for t in (cls.type, cls.comment_type) if t is not None)

    def _resolve(
        self, handle: int | str, *, comments: bool = False
    ) -> tuple[Record, str]:
        original = self._read(handle, follow=False)
        allowed = {self.type, self.comment_type} if comments else {self.type}
        if (
            not original
            or original[0].type not in allowed
            or not gate.readable(self._principal(), original[0], door=self, asked=True)
        ):
            raise NotFound(f"{handle} is absent", next="check the handle and try again")
        row = original[0]
        notice = ""
        if row.retired_at is not None and row.replaced_by is not None:
            successors = self._read(handle)
            # The successor was reached, not named: judged as reached.
            if (
                not successors
                or successors[0].type != row.type
                or not gate.readable(self._principal(), successors[0], door=self)
            ):
                raise NotFound(
                    f"{handle} has no readable successor of this kind",
                    next="read the successor through its owning kind",
                )
            row = successors[0]
            notice = f"{handle} was replaced by {row.handle}.\n\n"
        if row.retired_at is not None:
            raise Gone(f"{handle} is retired", next="choose a live handle")
        return row, notice

    def visible_window(
        self, piece_type: str, N: int, reverse_display: bool
    ) -> list[Record]:
        """Newest authorized pieces. A visible retired piece remains a valid cursor."""
        window = _WINDOW.get()
        if window is None:
            raise RuntimeError("Read a piece window inside fisheye_expand")
        record, before, limit = window
        size = limit or N
        if not 1 <= size <= 100:
            raise BadInput("Piece limit must be 1–100", next="pass limit=5")
        cursor: tuple[float, int] | None = None
        if before is not None:
            candidates = self._read(before, follow=False)
            if (
                not candidates
                or candidates[0].root != record.id
                or candidates[0].type != piece_type
                or candidates[0].parent is not None
                or candidates[0].pos is None
                or not gate.readable(self._principal(), candidates[0], door=self)
            ):
                raise NotFound(
                    "Cursor is not a visible piece here",
                    next="omit before and read the newest pieces",
                )
            cursor = candidates[0].pos, candidates[0].id
        result: list[Record] = []
        while len(result) <= size:
            rows = self._content().window(
                record.id, piece_type, before=cursor, limit=size + 1
            )
            verdicts = gate.check_read(self._principal(), rows, door=self)
            result.extend(
                r for r, mask in zip(rows, verdicts, strict=True) if mask is None
            )
            if len(rows) < size + 1:
                break
            if rows[-1].pos is None:
                raise Conflict(
                    "Unpositioned log piece",
                    next="ask the operator to finish log positioning",
                )
            cursor = rows[-1].pos, rows[-1].id
        selected = result[:size]
        return list(reversed(selected)) if reverse_display else selected

    def fisheye_expand(
        self, record: Record, viewer: gate.Principal
    ) -> list[Record | str]:
        """Extra rows and annotations for this focus, inside its read transaction.

        Structural links are projected in full by the shared graph walk.
        """
        if self.comment_type and record.type == self.type:
            return [
                *self.visible_window(
                    self.comment_type, self.window_size, self.reverse_display
                )
            ]
        return []

    def _expand(
        self,
        record: Record,
        before: int | str | None,
        limit: int | None,
        reserved: set[int],
        seen: set[str],
    ) -> str:
        token = _WINDOW.set((record, before, limit))
        try:
            extra = self.fisheye_expand(record, self._principal())
        finally:
            _WINDOW.reset(token)
        blocks = []
        for item in extra:
            if isinstance(item, str):
                blocks.append(item)
                continue
            if (
                item.id in reserved
                or item.handle in seen
                or not gate.readable(self._principal(), item, door=self)
            ):
                continue
            seen.add(item.handle)
            if item.type == self.comment_type:
                at = item.created_at.isoformat().replace("+00:00", "Z")
                setter = f" by {item.created_by}" if item.created_by else ""
                text = item.text or ""
                if len(text) > self.comment_preview_chars:
                    call = json.dumps(
                        {"path": f"{self.type}/get", "id": item.handle, "view": "full"}
                    )
                    text = text[: self.comment_preview_chars] + f"… [full: get {call}]"
                blocks.append(f"## {item.handle} — {at}{setter}\n\n{text}")
            else:
                blocks.append(self.render_full(item))
        return "\n\n" + "\n\n".join(blocks) if blocks else ""

    def get(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        view: str | None = None,
        depth: int | None = None,
        limit: int | None = None,
        mark: str | None = "read",
        max_fanout: int = 20,
        working: bool = False,
        before: str | int | None = None,
        **unsupported: Any,
    ) -> Response:
        """Read one or more handles with a shared depth-1 fisheye.

        Full shows only the focus. The default shows the newest visible log
        entries and unique neighbors. Use before to page through older entries.
        """
        if type(working) is not bool or type(max_fanout) is not int or max_fanout < 1:
            raise BadInput(
                "Use a positive fanout and a boolean working flag",
                next="pass max_fanout=20, working=false",
            )
        if working and view not in (None, "full", "fisheye"):
            raise BadInput("Working copies need full or fisheye", next="pass view=full")
        if before is not None and (
            not self.comment_type
            or view not in (None, "fisheye")
            or isinstance(id, list)
        ):
            raise BadInput(
                "before selects a single log window",
                next="pass one log id and view=fisheye",
            )
        if mark is not None and mark not in self.door_choices("get")["mark"]:
            raise BadInput(
                "mark must be read or null", next="use mark=null to skip attention"
            )
        if id == "/open" and self.terminal_statuses:
            offset = unsupported.pop("offset", 0)
            self._refuse(unsupported)
            self._refuse({"depth": depth} if depth is not None else {})
            return self.search(
                without=[f"STATUS:{status}" for status in self.terminal_statuses],
                limit=10 if limit is None else limit,
                offset=offset,
                view=view,
            )
        link_page = self.page_links and view == "links" and not isinstance(id, list)
        link_offset = unsupported.pop("offset", 0) if link_page else 0
        if type(link_offset) is not int or link_offset < 0:
            raise BadInput("offset must be a nonnegative integer", next="pass offset=0")
        self._refuse(unsupported)
        if view is None:
            view = "fisheye"
        views = self.door_choices("get")["view"]
        if view not in views:
            raise BadInput(
                f"view={view!r} not available for this kind yet",
                options=views,
                next="choose a listed view",
            )
        if view != "fisheye":
            self._refuse(
                {k: v for k, v in (("depth", depth), ("limit", limit)) if v is not None}
            )
        elif (
            depth is not None and (type(depth) is not int or not 1 <= depth <= 3)
        ) or (limit is not None and (type(limit) is not int or limit < 1)):
            raise BadInput(
                "depth must be 1–3 and limit positive", next="use depth=1, limit=60"
            )
        handles = self._handles(id)
        blocks, found = [], []
        with self._request() as content:
            resolved: list[tuple[Record, str] | str] = []
            for handle in handles:
                try:
                    resolved.append(self._resolve(handle, comments=True))
                except (NotFound, Gone) as error:
                    if not isinstance(id, list):
                        raise
                    resolved.append(f"[{type(error).__name__}] {error}")
            foci = [value[0] for value in resolved if not isinstance(value, str)]
            reserved = {r.id for r in foci}
            scope = current_get()
            visited = scope.visited if scope else set()
            grouped: dict[int, list[Record]] = {}
            if view == "fisheye" and foci:
                inline = [
                    name
                    for name in api.core_kinds()
                    if api.registry.handler_class(name).spec.inline_full
                ]
                projected = self._read(
                    [r.id for r in foci],
                    view=view,
                    depth=depth or 1,
                    limit=limit or 60,
                    mark=mark,
                    max_fanout=max_fanout,
                    inline_full=inline,
                    working=working,
                )
                for piece in projected:
                    if piece.near is not None:
                        grouped.setdefault(piece.near, []).append(piece)
                if scope and len(scope.foci) > 1:
                    named = self._read(list(scope.foci), view="keywords", mark=None)
                    reserved.update(
                        r.id
                        for r in named
                        if gate.readable(self._principal(), r, door=self)
                    )
            for value in resolved:
                if isinstance(value, str):
                    blocks.append(value)
                    continue
                row, notice = value
                if view == "fisheye":
                    if row.handle in visited:
                        continue
                    visited.add(row.handle)
                    rows, counted = self._seen_walk(
                        content, grouped.get(row.id, []), limit=limit or 60
                    )
                    if not any(r.step == 0 for r in rows):
                        raise NotFound(
                            "Focus no longer visible",
                            next="read the current handle again",
                        )
                    rows = [
                        r
                        for r in rows
                        if r.step == 0
                        or (r.handle not in visited and r.id not in reserved)
                    ]
                    visited.update(
                        r.handle
                        for r in rows
                        if not r.step or r.type != self.comment_type
                    )
                    body = self._render(rows, view=view, counted=counted)
                    body += self._expand(row, before, limit, reserved, visited)
                else:
                    level = view if view in ("summary", "keywords") else "full"
                    rows = self._read(row.id, view=level, mark=mark, working=working)
                    if view == "links":
                        if link_page:
                            return _relations.link_page(
                                self, content, row, notice, link_offset
                            )
                        body = _relations.render_links(self, content, row)
                    elif view == "history":
                        changes = [asdict(change) for change in content.history(row.id)]
                        if self.has_witnesses and row.type == self.type:
                            from precis.content.seals import history

                            pins = history(self, row)
                            for change in changes:
                                archived = change.get("record") or {}
                                digest = archived.get("hash")
                                if digest and digest.hex() in pins:
                                    change["seals"] = pins[digest.hex()]
                        body = _json(changes)
                    else:
                        body = self._render(rows, view=view)
                blocks.append(notice + body)
                found.append(row.id)
        return Response(
            body="\n\n".join(blocks),
            ref_id=found[0] if len(handles) == 1 and found else None,
            result_count=len(found),
            result_ids=found,
        )

    def eye(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        depth: int | None = None,
        limit: int | None = None,
        mark: str | None = "read",
        **unsupported: Any,
    ) -> Response:
        """Use the same fisheye composition as get."""
        self._refuse(unsupported)
        return self.get(id=id, view="fisheye", depth=depth, limit=limit, mark=mark)

    def _data(
        self,
        meta: dict[str, Any] | None,
        data: dict[str, Any] | None,
        fields: dict[str, Any],
    ) -> dict[str, Any]:
        if meta is not None and data is not None:
            raise BadInput("pass meta or data, not both", next="combine keys in meta")
        values = meta if meta is not None else data
        if values is not None and not isinstance(values, dict):
            raise BadInput("meta/data must be an object", next="pass meta={key: value}")
        result = dict(values or {})
        self._refuse(
            {key: value for key, value in fields.items() if key not in self.data_keys}
        )
        for key, value in fields.items():
            if key in result:
                raise BadInput(
                    f"{key} supplied twice", next=f"supply {key} only in meta"
                )
            result[key] = value
        for key in result:
            if not self._system and key not in self.data_keys:
                raise BadInput(
                    f"data key {key!r} not available for this kind yet",
                    next=f"remove {key} from meta/data",
                )
        return result

    def _put_tags(self, tags: list[str] | None) -> list[str]:
        if tags is not None and (
            not isinstance(tags, list)
            or any(not isinstance(tag, str) or not tag for tag in tags)
        ):
            raise BadInput(
                "tags must be a list of nonempty strings",
                next="pass tags=['axis:value']",
            )
        result = list(tags or [])
        for tag in () if self._system else self.default_tags:
            prefix = tag.partition(":")[0] + ":"
            if not any(value.startswith(prefix) for value in result):
                result.append(tag)
        return list(dict.fromkeys(result))

    def put(
        self,
        *,
        text: str | None = None,
        title: str | None = None,
        tags: list[str] | None = None,
        meta: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        link: str | int | None = None,
        rel: str | None = None,
        links: list[dict[str, Any]] | None = None,
        **fields: Any,
    ) -> Response:
        """Store prose or a comment, logging opted-in attempts before validation."""
        # check_write refuses it too, but after the payload log: refused here
        # first, a refused put logs nothing of the caller's prose (gr8888969).
        refuse_tags(tags, kind=self.type)
        payload: dict[str, Any] = {}
        actor = None
        supplied = {
            **fields,
            "text": text,
            "title": title,
            "tags": tags,
            "meta": meta,
            "data": data,
            "link": link,
            "rel": rel,
            "links": links,
        }
        try:
            if self.log_puts:
                payload = {
                    **fields,
                    "event": "put",
                    "kind": self.type,
                    "id": None,
                    "parent": fields.get("id"),
                    "actor": self._actor,
                    "title": title,
                    "tags": tags,
                    "text": text,
                }
                for key, value in (
                    ("link", link),
                    ("rel", rel),
                    ("meta", meta),
                    ("data", data),
                ):
                    if value is not None:
                        payload[key] = value
                try:
                    actor = self._actor() if callable(self._actor) else self._actor
                    payload["actor"] = actor
                finally:
                    _log.info(json.dumps(payload, ensure_ascii=False, default=str))
            commenting = self.comment_type is not None and "id" in fields
            subject = fields.pop("id") if commenting else None
            parent_handle = placement.take(self, fields, commenting=commenting)
            values = self._data(meta, data, fields)
            if not isinstance(text, str) or (
                title is not None and not isinstance(title, str)
            ):
                raise BadInput(
                    "text must be a string; title must be a string",
                    next="pass text=<body>",
                )
            if rel is not None and link is None:
                raise BadInput(
                    "rel requires link", next="pass link=<handle> with rel=<relation>"
                )
            if rel is not None and (not isinstance(rel, str) or not rel):
                raise BadInput("rel must be nonempty text", next="pass rel=<relation>")
            if commenting and title is not None:
                self._refuse({"title": title})
            new_tags = (
                _relations._tags(tags, "tags") if commenting else self._put_tags(tags)
            )
            subject_handle = (
                _relations._one(self, subject, "id") if commenting else None
            )
            # Callers that reach the door without the runtime's refusal cannot
            # rephrase: their record is kept with the credential removed.
            text, title, values = gate.masked((text, title, values))
            with self._request(actor=actor) as content:
                who = self._principal()
                parent = (
                    _relations._record(
                        self, content, subject_handle, argument="id", kind=self.type
                    )
                    if subject_handle is not None
                    else None
                )
                placed = (
                    placement.parent(self, content, parent_handle)
                    if parent_handle is not None
                    else None
                )
                edges = _relations.initial_links(self, content, link, rel, links)
                granted = gate.check_write(
                    who,
                    gate.Write(
                        "put",
                        subjects=[parent] if parent is not None else [],
                        add=new_tags,
                        text=text,
                        args=supplied,
                    ),
                    door=self,
                    content=content,
                )
                new_tags = granted.add
                record_type = self.comment_type if parent is not None else self.type
                assert record_type is not None
                if self.type == "todo" and parent is None:
                    from precis.content.daily import place

                    placed = place(content, placed, new_tags)
                row = content.put(
                    record_type,
                    title=derive_title(text) if title is None else title,
                    text=text,
                    tags=granted.piece if parent is not None else new_tags,
                    data=values or None,
                    under=parent.id if parent is not None else None,
                    parent=placed.id if placed is not None else None,
                )
                if self.has_witnesses and row.type == self.type:
                    from precis.content.seals import attribution

                    attribution(content, row)
                source = parent if parent is not None else row
                if parent is not None and new_tags:
                    content.tag(parent.id, add=new_tags)
                    if self.release_statuses:
                        _relations.release(
                            self,
                            content,
                            content.get([parent.id], follow=False),
                            new_tags,
                        )
                for relation, target in edges:
                    content.ensure_link(source.id, target.id, relation)
                if parent is not None and _relations.closing(self, new_tags):
                    # After the link: a referrer linked in this call hears it.
                    _relations.cascade(
                        self,
                        content,
                        content.get([parent.id], follow=False),
                        new_tags,
                    )
            if parent is not None:
                response = Response(
                    body=f"Created {row.handle} under {parent.handle} — {row.title}",
                    ref_id=parent.id,
                    result_ids=[row.id],
                    result_count=1,
                )
            else:
                response = Response(
                    body=f"Created {row.handle}{placement.under(placed)} — {row.title}",
                    ref_id=row.id,
                )
        except (BadInput, NotFound, Gone, Denied, Unsupported) as error:
            if self.log_puts:
                _log.info(
                    json.dumps(
                        {
                            "event": "put-outcome",
                            "kind": self.type,
                            "parent": payload["parent"],
                            "outcome": f"refused: {error}",
                        },
                        ensure_ascii=False,
                        default=str,
                    )
                )
            raise
        except Exception as error:
            if self.log_puts:
                _log.error(
                    json.dumps(
                        payload
                        | {
                            "event": "put-outcome",
                            "outcome": _failure(error),
                        },
                        ensure_ascii=False,
                        default=str,
                    )
                )
            raise
        else:
            if self.log_puts:
                _log.info(
                    json.dumps(
                        {
                            "event": "put-outcome",
                            "kind": self.type,
                            "parent": payload["parent"],
                            "outcome": row.id,
                        },
                        ensure_ascii=False,
                        default=str,
                    )
                )
            return response

    def put_system(
        self,
        text: str,
        *,
        title: str | None = None,
        tags: Sequence[str] = (),
        meta: dict[str, Any] | None = None,
    ) -> int:
        """Write trusted process metadata through put as the system actor.

        A separate handler keeps the actor and wider data permission local to
        this write, even if the caller already has an open request.
        """
        writer = type(self)(self._pool, actor="system")
        writer._system = True
        response = writer.put(text=text, title=title, tags=list(tags), meta=meta)
        assert response.ref_id is not None
        return response.ref_id

    def edit(
        self,
        *,
        id: str | int | None = None,
        mode: str = "replace",
        text: str | None = None,
        title: str | None = None,
        meta: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        old: str | None = None,
        new: str | None = None,
        find: str | None = None,
        expect: str | None = None,
        **fields: Any,
    ) -> Response:
        """Replace prose, retitle, merge permitted data or splice one exact anchor."""
        parent = fields.pop("parent", None) if self.type == "todo" else None
        values = self._data(meta, data, fields)
        if self.type in {"todo", "conv"} and expect is None:
            raise BadInput(
                "An action edit requires expect",
                next="read view=meta and pass its hash",
            )
        if mode not in self.door_choices("edit")["mode"]:
            self._refuse({"mode": mode})
        if mode == "find-replace":
            if old is not None or new is not None:
                raise BadInput(
                    "old/new cannot combine with find", next="pass find and text"
                )
            old, new, text = find, text, None
        elif find is not None:
            raise BadInput(
                "find requires mode=find-replace", next="pass mode='find-replace'"
            )
        anchored = old is not None or new is not None or mode == "find-replace"
        if anchored and (
            not isinstance(old, str) or not isinstance(new, str) or text is not None
        ):
            raise BadInput(
                "pass old and new without text",
                next="pass old=<passage>, new=<replacement>",
            )
        for key, value in (("text", text), ("title", title)):
            if value is not None and not isinstance(value, str):
                raise BadInput(f"{key} must be a string", next=f"pass {key}=<text>")
        expected = None
        if expect is not None:
            try:
                expected = bytes.fromhex(expect)
                if len(expected) != 32:
                    raise ValueError
            except (TypeError, ValueError):
                raise BadInput(
                    "expect must be a SHA-256 hex hash", next="read view=meta for hash"
                ) from None
        handles = self._handles(id)
        if isinstance(id, list):
            raise BadInput(
                "id requires one edit handle", next="edit one handle per call"
            )
        if (
            text is None
            and title is None
            and not values
            and not anchored
            and parent is None
        ):
            raise BadInput("edit requires a change", next="pass text, title or meta")
        text, title, new, values = gate.masked((text, title, new, values))
        with self._request() as content:
            current, notice = self._resolve(handles[0])
            gate.check_write(
                self._principal(),
                gate.Write("edit", subjects=[current]),
                door=self,
                content=content,
            )
            if expected is not None and expected != current.hash:
                raise Conflict(
                    "expect is stale; the record changed",
                    next=f"get {current.handle} view=meta, merge and retry with its hash",
                )
            changes: dict[str, Any] = {}
            if parent is not None:
                from precis.content.daily import placement_change

                changes["parent"] = placement_change(
                    self, content, current, _relations._one(self, parent, "parent")
                )
            if anchored:
                assert old is not None and new is not None
                text = replace_passage(current.text or "", old, new)
            if text is not None:
                changes["text"] = text
                if title is None and current.title == derive_title(current.text or ""):
                    title = derive_title(text)
            if title is not None:
                changes["title"] = title
            if values:
                changes["data"] = values
            row = content.edit(current.id, expect=expected or current.hash, **changes)
            if self.has_witnesses and current.hash != row.hash:
                from precis.content.seals import attribution

                attribution(content, row)
        return Response(
            body=f"{notice}Edited {row.handle} — {row.title}", ref_id=row.id
        )

    def _not_built(self, verb: str) -> Response:
        raise Unsupported(
            f"{self.type}/{verb} not built yet",
            next="use the available get, put and edit doors",
        )

    default_listing_view: ClassVar[str] = "summary"

    def render_listing(self, record: Record) -> str:
        """Use summary rendering unless the kind declares a compact listing."""
        return self.render_summary(record)

    def search(
        self,
        *,
        q: str | None = None,
        mode: str | None = "both",
        tags: list[str] | None = None,
        without: list[str] | None = None,
        since: str | datetime | None = None,
        until: str | datetime | None = None,
        under: str | int | None = None,
        parent: str | int | None = None,
        owner: str | None = None,
        where: dict[str, Any] | None = None,
        limit: int = 10,
        offset: int = 0,
        view: str | None = None,
        count: bool | str = False,
        **unsupported: Any,
    ) -> Response:
        """Find this type through Content, preserving its ranking and projections."""
        return _search.search(
            self,
            q=q,
            mode=mode,
            tags=tags,
            without=without,
            since=since,
            until=until,
            under=under,
            parent=parent,
            owner=owner,
            where=where,
            limit=limit,
            offset=offset,
            view=view,
            count=count,
            **unsupported,
        )

    def search_hits(self, **kw: Any) -> list[SearchHit]:
        """Return the same selection and package scores for cross-kind merging."""
        return _search.search_hits(self, **kw)

    def tag(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        add: list[str] | None = None,
        remove: list[str] | None = None,
        **unsupported: Any,
    ) -> Response:
        """Apply named tags and declared status releases to one record or an atomic batch."""
        return _relations.tag(self, id, add, remove, unsupported)

    def link(
        self,
        *,
        id: str | int | None = None,
        relation: str | None = None,
        target: str | int | None = None,
        note: str | None = None,
        remove: bool = False,
        rel: str | None = None,
        **unsupported: Any,
    ) -> Response:
        """Link existing records, accepting the legacy rel spelling."""
        self._refuse(unsupported)
        if relation is not None and rel is not None:
            raise BadInput(
                "pass relation or rel, not both", next="pass relation=<name>"
            )
        return _relations.link(
            self, id, relation if relation is not None else rel, target, note, remove
        )

    def delete(
        self,
        *,
        id: str | int | None = None,
        replaced_by: str | int | None = None,
        restore: bool = False,
        **unsupported: Any,
    ) -> Response:
        """Retire or restore a record, optionally naming a live successor.

        On a kind whose comments are part of its record (gripe, todo) a
        comment is not deleted: add a comment that corrects it.
        """
        # The bound id and restore go to the correction too, so the direct
        # door names the same call as the public host's retired-call hook.
        named = {"id": id} if id is not None else {}
        _comment_delete.refuse_number(
            self, {**named, **({"restore": True} if restore else {}), **unsupported}
        )
        self._refuse(unsupported)
        return _relations.delete(self, id, replaced_by, restore)
