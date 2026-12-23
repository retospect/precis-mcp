"""Read-only, typed content pages for authenticated in-process callers.

The transport authenticates the login and admits the operation. Resolve its
live account, group grants and content gates again in one database snapshot.
Only projected prose, permitted one-hop links and occurrence times leave this
module. A full read never exposes hidden link counts or working copies.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC
from typing import TYPE_CHECKING

import psycopg

from precis import alerts, user_context
from precis.acting_user import actor_for
from precis.content import (
    _relations,
    archive,
    core_kinds,
    gate,
    link_types,
    registry,
    seals,
)
from precis.docstore.core import viewer_groups
from precis.errors import Denied, NotFound
from precis.users import normalize_login
from precis.utils.search_merge import SearchHit, ranked_page

if TYPE_CHECKING:
    from mcp_dispatch_pg import Record
    from psycopg import Connection

    from precis.content.handler import ContentHandler
    from precis.store import Store

_SOURCES = frozenset({"alert", "memory", "todo"})


@dataclass(frozen=True, slots=True)
class Link:
    kind: str
    handle: str
    title: str
    relation: str


@dataclass(frozen=True, slots=True)
class Item:
    handle: str
    title: str
    text: str
    links: tuple[Link, ...] = ()
    first_occurred: str = ""
    last_occurred: str = ""


@dataclass(frozen=True, slots=True)
class Page:
    items: tuple[Item, ...]
    detail: str = ""
    notice: str = ""
    seals: tuple[str, ...] = ()


def _alert_item(row: Record) -> Item:
    first, last = alerts.occurrence_times(row)
    return Item(
        row.handle,
        row.title or "",
        row.text or "",
        first_occurred=first.astimezone(UTC).isoformat(),
        last_occurred=last.astimezone(UTC).isoformat(),
    )


@dataclass(frozen=True)
class _Reader:
    store: Store
    login: str
    viewer: str
    groups: list[int] | None

    def _visible(self, door: ContentHandler, rows: list[Record]) -> list[Record]:
        # A caller naming a record here did not pass through MCP's transport
        # gate. Judge even that record as reached, including its credential.
        who = door._principal()
        # Older issues have a gr handle and no active write door. The plain
        # archive read owns their permissions. Only its top-level gripes
        # belong on the Todos surface, never other archived kinds or pieces.
        retained = (
            [
                row
                for row in rows
                if row.type == "gripe" and row.root is None and archive.admits(who, row)
            ]
            if door.type == "todo"
            else []
        )
        rows = [r for r in rows if r.type != "gripe"]
        masks = gate.check_read(who, rows, door=door)
        allowed = [r for r, mask in zip(rows, masks, strict=True) if not mask]
        return self._owners(door, allowed + retained)

    def _owners(self, door: gate.Door, allowed: list[Record]) -> list[Record]:
        if self.groups is not None:
            # Content already applied core._readable, including root ownership.
            return allowed

        # On pre-group installations SQL has no owner filter. Keep shared
        # records and this account's own records. A piece inherits its root.
        owners = {None, self.viewer, self.login}
        roots = sorted({r.root for r in allowed if r.root is not None})
        visible_roots = {
            r.id
            for r in (
                door._content().get(roots, view="keywords", follow=False, mark=None)
                if roots
                else []
            )
            if r.owner in owners and not r.retired_at and r.type == door.type
        }
        return [
            r
            for r in allowed
            if r.owner in owners and (r.root is None or r.root in visible_roots)
        ]

    def _witnesses(self, door: ContentHandler, row: Record) -> tuple[str, ...]:
        if row.type != "memory" or "seal" not in core_kinds():
            return ()
        # expand gates each witness and checks the exact pinned hash. Its
        # history-count strings precede our owner check, so discard them.
        current = [
            w
            for w in seals.expand(door, row, door._principal())
            if not isinstance(w, str)
        ]
        return tuple(
            f"{w.handle} — {w.title or ''}" for w in self._owners(door, current)
        )

    def _comments(self, door: ContentHandler, row: Record) -> list[Record]:
        """As in the fisheye, fill the window with the newest visible replies."""
        if row.type != "todo" or not door.comment_type:
            return []
        found: list[Record] = []
        cursor = None
        while len(found) < door.window_size:
            batch = door._content().window(
                row.id, door.comment_type, limit=20, before=cursor
            )
            found.extend(self._visible(door, batch))
            if len(batch) < 20 or batch[-1].pos is None:
                break
            cursor = batch[-1].pos, batch[-1].id
        return found[: door.window_size]

    def _links(
        self, door: ContentHandler, rows: list[Record], *, detail: bool = False
    ) -> dict[int, tuple[Link, ...]]:
        """One hop from the visible page. Resolve titles together, after gating."""
        if not rows or door.type != "todo":
            return {}
        content = door._content()
        refs: dict[int, dict[int, str]] = {row.id: {} for row in rows}
        ids = list(refs)
        for row in rows:
            if parent := row.parent or row.root:
                refs[row.id][parent] = "parent"
                # tree returns starts at depth zero even if another start is their parent.
                if row.parent and parent in refs:
                    refs[parent][row.id] = "child"
        previews = {}
        if detail:
            for comment in self._comments(door, rows[0]):
                refs[rows[0].id][comment.id] = "comment"
                previews[comment.id] = " ".join((comment.text or "")[:100].split())
        relations = link_types(content)
        for incoming in (False, True):
            for edge in content.links(ids, incoming=incoming):
                if edge.dst and edge.dst != edge.src:
                    name = (
                        _relations._reverse(edge.type, relations)
                        if incoming
                        else edge.type
                    )
                    refs[edge.src].setdefault(edge.dst, name)
        try:
            children = content.tree(ids, down=True, depth=1)
        except ValueError as error:
            if not str(error).startswith("Narrow the tree walk"):
                raise
            children = []
        for hop in children:
            if hop.source is not None:
                refs[hop.source].setdefault(hop.id, "child")
        targets = sorted({key for edges in refs.values() for key in edges})
        if not targets:
            return {}
        enabled = (core_kinds() & _SOURCES) | {"gripe"}
        found = content.get(targets, view="keywords", follow=False, mark=None)
        visible = {}
        for target in self._visible(door, found):
            kind = "todo" if target.type == door.comment_type else target.type
            if kind in enabled and not target.retired_at:
                title = target.title or previews.get(target.id, "")
                visible[target.id] = (kind, target.handle, title)
        return {
            src: tuple(
                Link(*visible[dst], relation)
                for dst, relation in edges.items()
                if dst in visible
            )[:20]
            for src, edges in refs.items()
        }

    def _detail(self, door: ContentHandler, handle: str, *, gripe: bool) -> Page:
        match = re.fullmatch(r"[a-z]{2,3}([1-9][0-9]{0,17})", handle)
        if not match:
            raise LookupError
        rows = door._content().get(int(match[1]), follow=False, mark=None)
        if not rows:
            raise LookupError
        row = rows[0]
        retained = gripe and row.type == "gripe"
        if (
            row.handle != handle
            or (not retained and row.type not in (door.type, door.comment_type))
            or row.retired_at
            or (gripe and not retained and "gripe" not in row.tags)
            or not self._visible(door, rows)
        ):
            raise LookupError
        item = (
            _alert_item(row)
            if row.type == "alert"
            else Item(
                handle,
                row.title or "",
                row.text or "",
                self._links(door, rows, detail=True).get(row.id, ()),
            )
        )
        return Page(
            (item,), detail=door.render_full(row), seals=self._witnesses(door, row)
        )

    def _alerts(self, door: ContentHandler, q: str, limit: int) -> Page:
        by_id: dict[int, Record] = {}

        def shown(records: list[Record]) -> list[Record]:
            visible = self._visible(door, records)
            by_id.update((row.id, row) for row in visible)
            return visible

        rows = alerts.open_core(door._content(), shown=shown)
        items = []
        for row in rows:
            title, text = row["title"] or "", row["detail"]
            if q.casefold() in f"{title}\n{text}".casefold():
                items.append(_alert_item(by_id[row["ref_id"]]))
                if len(items) == limit:
                    break
        return Page(tuple(items))

    def _list(
        self, door: ContentHandler, q: str, *, gripe: bool, limit: int
    ) -> tuple[list[Record], str]:
        hits: list[Record] = []
        # Refill in whole batches when pre-group owner checks hide rows.
        for offset in range(0, 500, 100):
            rows, notice = door.find_records(
                q=q or None,
                tags=["gripe"] if gripe else None,
                view="summary",
                limit=100,
                offset=offset,
            )
            # find_records already applies gate.check_read as reached.
            hits.extend(self._owners(door, rows))
            if len(hits) >= limit or len(rows) < 100:
                break
        if gripe:
            old = self._retained(door, q, limit=limit)
            if old:
                hits.extend(old)
                if q:
                    hits.sort(key=lambda r: r.rank or 0, reverse=True)
                else:
                    hits.sort(key=lambda r: (r.created_at, r.id), reverse=True)
        return hits[:limit], notice

    def _retained(self, door: ContentHandler, q: str, *, limit: int) -> list[Record]:
        """Some installations still have their issues under gr handles."""
        hits: list[Record] = []
        for offset in range(0, 500, 100):
            try:
                records = door._content().find(
                    types="gripe",
                    q=q or None,
                    by="words",
                    view="summary",
                    limit=100,
                    offset=offset,
                    mark=None,
                )
            except psycopg.errors.RaiseException as exc:
                # Fresh databases never registered the retired record type.
                if not (exc.diag.message_primary or "").startswith(
                    "Register every requested type "
                ):
                    raise
                return []
            assert isinstance(records, list)
            hits.extend(self._visible(door, records))
            if len(hits) >= limit or len(records) < 100:
                break
        return hits[:limit]

    def read(self, kind: str, q: str, handle: str, limit: int) -> Page:
        active = core_kinds() - gate.principal(viewer=self.viewer).disabled
        wanted = _SOURCES if kind == "search" else {"todo" if kind == "gripe" else kind}
        if kind == "search" and handle:
            # Comment codes vary on copied databases. The todo door verifies
            # both the canonical handle and the exact type in _detail.
            wanted = {
                name
                for name in wanted
                if name in active and handle.startswith(registry.entries()[name].code)
            } or {"todo"}
        sources = sorted(active & wanted)
        if not sources:
            raise LookupError
        streams, notices = [], []
        for source in sources:
            door = registry.handler_class(source)(
                self.store.pool,
                actor=self.viewer,
                viewer=self.viewer,
                groups=self.groups,
            )
            with door._request():
                if handle:
                    return self._detail(door, handle, gripe=kind == "gripe")
                if kind == "alert":
                    return self._alerts(door, q, limit)
                rows, notice = self._list(door, q, gripe=kind == "gripe", limit=limit)
                if kind != "search":
                    links = self._links(door, rows)
                    return Page(
                        tuple(
                            Item(
                                row.handle,
                                row.title or "",
                                row.summary or row.snippet or "",
                                links.get(row.id, ()),
                            )
                            for row in rows
                        ),
                        notice=notice,
                    )
                streams.append(
                    [
                        SearchHit(
                            score=row.rank or 0.0,
                            kind=door.type,
                            title=row.title or "",
                            preview=row.summary or row.snippet or "",
                            uhandle=row.handle,
                            dedupe_key=row.handle,
                        )
                        for row in rows
                    ]
                )
                if notice and notice not in notices:
                    notices.append(notice)
        result, _ = ranked_page(streams, offset=0, limit=limit)
        return Page(
            tuple(Item(hit.uhandle or "", hit.title, hit.preview) for hit in result),
            notice="\n".join(notices),
        )


def read_page(
    store: Store,
    login: str,
    kind: str,
    *,
    q: str = "",
    handle: str = "",
    limit: int = 30,
) -> Page:
    """Read one bounded page for a verified login. Unavailable reads look absent."""
    if not isinstance(kind, str) or kind not in _SOURCES | {"gripe", "search"}:
        raise LookupError
    if not isinstance(login, str) or not login.strip() or not isinstance(handle, str):
        raise LookupError
    if (
        type(limit) is not int
        or not 1 <= limit <= 100
        or not isinstance(q, str)
        or len(q) > 512
        or "\0" in q
    ):
        raise ValueError("Invalid content query")
    with open_reader(store, login) as (reader, _):
        return reader.read(kind, q.strip(), handle, limit)


@contextmanager
def open_reader(store: Store, login: str) -> Iterator[tuple[_Reader, Connection]]:
    """Bind the authorized browser identity to one consistent read snapshot."""
    if not isinstance(login, str) or not login.strip():
        raise LookupError
    try:
        with store.atomic() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            account = store.get_web_user(login)
            principal = user_context.current_principal()
            if (
                account is None
                or not account.enabled
                or not account.abbrev.strip()
                or account.login != normalize_login(login)
                or (principal is not None and principal.user_id != account.id)
            ):
                raise LookupError
            viewer = actor_for(account.abbrev)
            reader = _Reader(store, account.login, viewer, viewer_groups(conn, viewer))
            yield reader, conn
    except (Denied, NotFound):
        raise LookupError from None
