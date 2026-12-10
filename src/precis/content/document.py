"""A core kind whose body is ordered pieces under one thing.

A paper's paragraphs, a conversation's turns, a cached page's blocks: the
thing is one record of the kind's ``type``; its body is records of the
declared ``piece_types`` placed under it (``root`` = the thing) in sibling
order. Kinds stay declarations; this class owns the doors.

Declarations. ``piece_types`` lists the types allowed under the thing, the
first being the default for a piece that names none. ``piece_search`` says
whether the kind's search looks inside pieces. ``body_page`` and
``contents_page`` are the window sizes of a plain read and of the contents
view; ``max_read`` caps any window. ``max_pieces``, ``max_piece_chars`` and
``max_body_chars`` bound one write. ``inline_piece_vectors`` chooses whether a
piece is embedded during the write (off by default: the derive drain does it).

Writing. ``put(pieces=[{type?, title?, text}, ...])`` creates the thing and
its pieces in order, in one transaction. ``put(id=<thing>, pieces=[...])``
appends at the end without reading the body (the conversation turn, the
logbook entry); ``tags`` there tag the new pieces, as on a comment put, so
the session's default tags merged into a note-like put never retag the
thing. ``edit(id=<thing>, pieces=[...])`` replaces the body keeping
what did not change; it takes only ``mode="replace"`` and refuses
``expect``, because the thing's hash does not cover its body (replacements of
one body run one at a time under the thing's lock; the last one wins). A
single piece is edited by its own handle with ``edit(id=<piece>, text=...)``,
under the same character limit and embedding choice as a body write.

Invariants owned by the protected writers, so a door and an in-process caller
(the lookup cache) get the same guarantees: every piece list is validated by
one function (``_pieces``, for dicts and ``Piece`` alike); every body write
starts at ``_hold_thing``, which locks the root and re-reads it as a live
top-level record of this kind (another kind's record is refused); the body's
structure is read by one function, ``_tree``, which walks every live record
under the thing of any type; and every piece is created by one path
(``_put_piece``) that places it under the thing and gives it the thing's
owner, as the copy does for copied pieces.

Keep-equal replacement (``_replace_pieces``), for an old live body of N
pieces and a new one of M:

1. Lock the thing (concurrent body writes serialise) and read its live
   tree in order, every type, 1000 per statement (``_tree``). The body is
   the top-level pieces. A record of any type under a piece (a copied
   paragraph under its heading, a caption under a figure), or a piece below
   the top level, is refused before any write: retiring or moving its
   parent would cut it off the thing, and keeping order there needs moves
   between parents. Records of other types at the top level (comments)
   are left as they are.
2. Pair each new piece with the first unused old piece of equal
   ``(type, title, text)``. A paired piece is kept: same id, handle, links,
   tags, vectors, keywords and summary; no write touches it, so its hash and
   derived artifacts stay and ``core.work`` gets nothing for it.
3. Among the kept pieces, the longest run already in the new order (a
   longest increasing subsequence of their old positions) stays where it
   is; every other kept piece is moved with ``Content.edit(after=)``. A move
   does not change the hash, so it queues no work either.
4. Walking the new order, each new piece is put directly after its
   predecessor (``Content.put(under=, after=)``); a run of pieces before the
   first staying piece is put after it, and that piece is then moved behind
   the run (the one extra move: Content places only "after a sibling" or
   "last").
5. Old pieces left unpaired are retired. The new pieces that took their
   place between the same two staying neighbours are their successor: the
   removed pieces of a gap are retired with ``replaced_by`` = the first new
   piece of that gap, so a link or a handle that named an edited paragraph
   follows to its new wording. A removed piece whose gap got no new piece
   is retired without a successor: its links stay recorded (Content keeps
   edges of retired records), reading its handle answers Gone, and it comes
   back only through history. Retiring the thing later retires the live
   pieces with it, and restoring the thing restores exactly those (Content
   restores records retired in the same statement), not the ones a body
   edit retired.

Cost for k changed pieces: one lock, ``ceil(T/1000)`` reads (T records in
the tree), one put per new
piece, one edit per moved piece, one retire per gap with a successor plus one
for the rest. An edit that changes k pieces in place writes O(k) records and
leaves the other N-k untouched.

Reading. A plain get of a thing renders it and a window of its body:
``offset`` (0-based, counting live pieces) and ``limit`` (``body_page`` by
default), followed by the exact call for the next window. ``view="contents"``
lists piece handles with their type and first line, windowed the same way
(``contents_page`` by default). A piece is read by its own handle and names
its thing. The old selectors are refused with the exact new call:
``X~N`` -> ``{"id": X, "offset": N, "limit": 1}``; ``X~A..B`` ->
``{"id": X, "offset": A, "limit": B-A+1}``; ``X/toc`` ->
``{"id": X, "view": "contents"}``; ``X~A..B/toc`` -> contents with that
window. Old positions were renumbered by the copy, so the window counts
live pieces, not old positions. A range wider than ``max_read`` gets its
first window and says where the rest starts.

Search. The base normalisation runs first (a blank or ``*`` query lists).
With ``q`` and ``piece_search``, one ranked read (``_ranking``): ``find`` over
the thing type and the piece types, offset 0, ``search_horizon`` records
(1000, one find page). Its roots are checked once with ``find(among=...)``:
only live things of this kind passing the thing filters (tags, without,
where, owner, since, until) count, so another kind's roots sharing a piece
type take no slot. Hits fold to their thing in rank order (a thing ranks
where its best hit ranks, showing up to three piece hits), and a page is a
slice of that list: ``limit`` and ``offset`` count things. The ranked read
never depends on the page asked for (Content fuses word and meaning ranks
over a pool that grows with ``limit + offset``, so reading the ranking per
page could repeat a thing on page two and drop another), so the pages of one
query are disjoint and cover every eligible thing the horizon reached; when
the ranking may go on past it, the last page says so. Without ``q`` a search
lists things as the base does. ``search(under=<thing>)`` is
find-in-document over the piece types under that thing: with ``q`` the same
one ranked read sliced by piece, without it body order; rendered in the
requested view (a one-line listing with each piece's first line by default);
``limit`` counts pieces. Cross-kind fan-out (``search_hits``) still lists
things only.

Vectors. A piece put runs on a Content without an embedder unless the kind
sets ``inline_piece_vectors``: a 133-piece paper would otherwise make 133
embedding calls inside the write. The record's ``vector`` work stays queued
(``core.type.derive``) and ``precis derive run`` fills it. The thing itself
is embedded inline as any record.

Gates. A piece is judged by its root (gate.check_read): it reads as this
kind only under a thing of this kind the caller may read. Every override
here asks the gate as the base doors do: ``_resolve``, ``pieces`` and both
searches judge what they read; a body write (append, create, replace) passes
``gate.check_write`` (system tags, the kind's tag rules, a run that may not
write) and stores masked text (``_body_write``). tests/test_content_gate_sweep.py
fails a door that reaches storage without a gate call.

Typed arguments reach the wrapper through these door signatures: ``pieces``
on put and edit, ``id`` on put, ``offset`` on get, and the ``contents`` view.
``ContentHandler.declared_arguments`` (lane s1-names-slugs) had not landed;
nothing here depends on it.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_left
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, ClassVar

from mcp_dispatch_pg import Content, Record

from precis.content import _relations, _search, gate
from precis.content.handler import ContentHandler, derive_title
from precis.errors import BadInput, Gone, NotFound, Unsupported
from precis.protocol import Response
from precis.utils.next_block import render_next_section

#: The most records one Content.find returns.
_FIND_PAGE = 1000

_OLD_SELECTOR = re.compile(
    r"^(?P<base>[^~/]+)(?:~(?P<lo>\d+)(?:\.\.(?P<hi>\d+))?)?(?P<toc>/toc)?$"
)


@dataclass(frozen=True)
class Piece:
    """One validated piece of a body write."""

    type: str
    title: str | None
    text: str

    @property
    def key(self) -> tuple[str, str | None, str]:
        return (self.type, self.title, self.text)


@dataclass(frozen=True)
class _Tree:
    """A thing's body as read under its lock (``DocumentHandler._tree``)."""

    thing: Record
    #: The top-level pieces, in body order.
    pieces: list[Record]
    #: Live records under a piece, or pieces below the top level.
    held: list[Record]


@dataclass(frozen=True)
class BodyChange:
    """What a body replacement did, in records."""

    kept: int
    added: int
    retired: int
    moved: int

    def line(self) -> str:
        return (
            f"kept {self.kept}, added {self.added}, "
            f"retired {self.retired}, moved {self.moved}"
        )


def _key(record: Record) -> tuple[str, str | None, str]:
    return (record.type, record.title, record.text or "")


def _staying(sequence: Sequence[int]) -> set[int]:
    """Indexes into ``sequence`` of one longest strictly increasing run."""
    tails: list[int] = []
    tail_at: list[int] = []
    before: list[int] = [-1] * len(sequence)
    for index, value in enumerate(sequence):
        slot = bisect_left(tails, value)
        if slot == len(tails):
            tails.append(value)
            tail_at.append(index)
        else:
            tails[slot] = value
            tail_at[slot] = index
        before[index] = tail_at[slot - 1] if slot else -1
    result: set[int] = set()
    index = tail_at[-1] if tail_at else -1
    while index >= 0:
        result.add(index)
        index = before[index]
    return result


def _call(verb: str, arguments: dict[str, Any]) -> str:
    return f"{verb} {json.dumps(arguments, ensure_ascii=False)}"


class DocumentHandler(ContentHandler):
    """A thing with a body of ordered pieces; subclasses declare piece types."""

    piece_types: ClassVar[tuple[str, ...]] = ()
    piece_search: ClassVar[bool] = True
    inline_piece_vectors: ClassVar[bool] = False
    body_page: ClassVar[int] = 20
    contents_page: ClassVar[int] = 100
    max_read: ClassVar[int] = 200
    max_pieces: ClassVar[int] = 1000
    max_piece_chars: ClassVar[int] = 100_000
    max_body_chars: ClassVar[int] = 4_000_000
    piece_hits_shown: ClassVar[int] = 3
    #: Ranked records one search reads (at most one find page, 1000).
    search_horizon: ClassVar[int] = _FIND_PAGE
    get_views: ClassVar[tuple[str, ...]] = (*ContentHandler.get_views, "contents")

    @classmethod
    def kept_types(cls) -> tuple[str, ...]:
        """The thing, its comments and every piece type (a membership test only)."""
        return (*super().kept_types(), *cls.piece_types)

    # ---- declarations and validation -------------------------------------

    def _pieces(self, value: Any, *, argument: str = "pieces") -> list[Piece]:
        """Validate a body write before any connection is borrowed."""
        if not self.piece_types:
            raise Unsupported(
                f"{self.type} declares no piece types", next="declare piece_types"
            )
        example = '[{"text": "<paragraph>"}]'
        if not isinstance(value, list):
            raise BadInput(
                f"{argument} must be a list of pieces",
                next=f"pass {argument}={example}",
            )
        if len(value) > self.max_pieces:
            raise BadInput(
                f"{argument} takes at most {self.max_pieces} pieces per call",
                next=f'write the first {self.max_pieces}, then append the rest with put {{"id": <thing>, "pieces": [...]}}',
            )
        result, total = [], 0
        for index, item in enumerate(value):
            where = f"{argument}[{index}]"
            if isinstance(item, Piece):
                # An in-process caller's typed piece takes the same checks.
                item = {"type": item.type, "title": item.title, "text": item.text}
            if not isinstance(item, dict):
                raise BadInput(
                    f"{where} must be an object", next=f"pass {argument}={example}"
                )
            extra = sorted(set(item) - {"type", "title", "text"})
            if extra:
                raise BadInput(
                    f"{where}: {', '.join(extra)} not available for a piece",
                    next="pass only type, title and text",
                )
            kind = item.get("type", self.piece_types[0])
            if kind not in self.piece_types:
                raise BadInput(
                    f"{where}: type {kind!r} is not a piece of {self.type}",
                    options=self.piece_types,
                    next="choose a listed piece type",
                )
            title, text = item.get("title"), item.get("text", "")
            if title is not None and not isinstance(title, str):
                raise BadInput(f"{where}: title must be text", next="pass title=<text>")
            if not isinstance(text, str) or not (text.strip() or (title or "").strip()):
                raise BadInput(
                    f"{where}: a piece needs text or a title", next="pass text=<text>"
                )
            if len(text) > self.max_piece_chars:
                raise BadInput(
                    f"{where}: text exceeds {self.max_piece_chars} characters",
                    next="split it into several pieces",
                )
            total += len(text) + len(title or "")
            result.append(Piece(kind, title, text))
        if total > self.max_body_chars:
            raise BadInput(
                f"{argument} exceeds {self.max_body_chars} characters in one call",
                next="write part of the body, then append the rest",
            )
        return result

    def _window(self, offset: Any, limit: Any, default: int) -> tuple[int, int]:
        offset = 0 if offset is None else offset
        limit = default if limit is None else limit
        if type(offset) is not int or offset < 0:
            raise BadInput("offset must be a nonnegative integer", next="pass offset=0")
        if type(limit) is not int or not 1 <= limit <= self.max_read:
            raise BadInput(
                f"limit must be 1–{self.max_read}", next=f"pass limit={default}"
            )
        return offset, limit

    def _old_selector(self, id: Any) -> None:
        """Refuse an old body selector with the exact call that replaced it."""
        for handle in id if isinstance(id, list) else [id]:
            if not isinstance(handle, str) or not ("~" in handle or "/" in handle):
                continue
            if handle == "/open":
                continue
            match = _OLD_SELECTOR.match(handle)
            if match is None or not (match["lo"] or match["toc"]):
                return  # the base refusal names the argument
            arguments: dict[str, Any] = {
                "path": f"{self.type}/get",
                "id": match["base"],
            }
            if match["toc"]:
                arguments["view"] = "contents"
            lo = hi = size = 0
            if match["lo"]:
                lo = int(match["lo"])
                hi = int(match["hi"]) if match["hi"] else lo
                if hi < lo:
                    raise BadInput(
                        f"{handle}: the range ends before it starts",
                        next="pass offset and limit",
                    )
                size = hi - lo + 1
                arguments.update(offset=lo, limit=min(size, self.max_read))
            rest = ""
            if size > self.max_read:
                rest = (
                    f"; a window holds at most {self.max_read} pieces, so read "
                    f"the rest from offset {lo + self.max_read} up to {hi}"
                )
            raise BadInput(
                f"{handle} is an old selector; a body is read by window "
                f"(offset counts live pieces from 0){rest}",
                next=_call("get", arguments),
            )

    # ---- protected writers (usable inside a caller's transaction) --------

    def _piece_writer(self, content: Content) -> Content:
        """The Content that writes pieces: without an embedder unless declared."""
        if self.inline_piece_vectors or content._embed is None:
            return content
        return Content(
            content._connection,
            actor=content._actor,
            viewer=content._viewer,
            groups=content._groups,
        )

    def _hold_thing(self, content: Content, thing: Record | int) -> Record:
        """Lock ``thing`` and return it read under the lock, if it is ours.

        Every body writer starts here, so a door and an in-process caller get
        the same guarantee: the root is a live top-level record of this kind,
        read after the lock (its owner is current), and body writes on it run
        one at a time.
        """
        ident = thing.id if isinstance(thing, Record) else thing
        content.lock([ident], wait=True)
        rows = content.get(ident, view="keywords", follow=False)
        if not rows or rows[0].type != self.type or rows[0].root is not None:
            raise BadInput(
                f"{getattr(thing, 'handle', thing)} is not a {self.type}; "
                f"a {self.type} body is written under a {self.type}",
                next=f"pass a {self.type} handle",
            )
        if rows[0].retired_at is not None:
            raise Gone(
                f"{rows[0].handle} is retired",
                next=f'restore it first: delete {{"id": "{rows[0].handle}", "restore": true}}',
            )
        return rows[0]

    def _tree(self, content: Content, thing: Record | int) -> _Tree:
        """The one reader of a body's structure, under the thing's lock.

        Reads every live record under the thing, of any type, in tree order
        (a record follows its ancestors). The body is the top-level records
        of the piece types; a record held below a piece, or a piece that is
        not at the top level, is ``held``: retiring or moving its parent
        would cut it off the thing, so a whole-body replacement refuses.
        """
        root = self._hold_thing(content, thing)
        pieces: list[Record] = []
        held: list[Record] = []
        top: Record | None = None
        read = 0
        while True:
            page = content.find(under=root.id, limit=_FIND_PAGE, offset=read)
            assert isinstance(page, list)
            read += len(page)
            for row in page:
                if row.parent is None:
                    top = row
                    if row.type in self.piece_types:
                        pieces.append(row)
                elif row.type in self.piece_types or (
                    top is not None and top.type in self.piece_types
                ):
                    held.append(row)
            if len(page) < _FIND_PAGE:
                return _Tree(root, pieces, held)

    def _append_pieces(
        self,
        content: Content,
        thing: Record | int,
        pieces: Sequence[Piece | dict[str, Any]],
        *,
        tags: Sequence[str] = (),
    ) -> list[Record]:
        """Put pieces at the end of the body, in order, without reading it."""
        body = self._pieces(list(pieces))
        root = self._hold_thing(content, thing)
        writer = self._piece_writer(content)
        created: list[Record] = []
        after: int | None = None
        for piece in body:
            created.append(self._put_piece(writer, root, piece, after, tags=tags))
            after = created[-1].id
        return created

    @staticmethod
    def _put_piece(
        writer: Content,
        thing: Record,
        piece: Piece,
        after: int | None,
        *,
        tags: Sequence[str] = (),
    ) -> Record:
        """The one piece-creation path: placement under the thing, its owner.

        A piece carries its thing's owner, as the copy gives copied pieces,
        so a replaced piece and its successor can be paired (Content
        replaces only records of one owner).
        """
        return writer.put(
            piece.type,
            title=piece.title,
            text=piece.text,
            tags=list(tags),
            under=thing.id,
            after=after,
            owner=thing.owner,
        )

    def _put_document(
        self,
        content: Content,
        *,
        title: str | None,
        text: str | None,
        data: Any = None,
        tags: Sequence[str] = (),
        names: Sequence[tuple[str, str]] = (),
        pieces: Sequence[Piece | dict[str, Any]] = (),
    ) -> Record:
        """Create the thing, its names and its body in the caller's transaction."""
        body = self._pieces(list(pieces))
        thing = content.put(
            self.type, title=title, text=text, data=data, tags=tags, names=names
        )
        self._append_pieces(content, thing, body)
        return thing

    def _replace_pieces(
        self,
        content: Content,
        thing: Record | int,
        pieces: Sequence[Piece | dict[str, Any]],
    ) -> BodyChange:
        """Make the live body equal ``pieces``, keeping equal pieces untouched.

        The algorithm and its cost are in the module docstring.
        """
        wanted = self._pieces(list(pieces))
        tree = self._tree(content, thing)
        root, old = tree.thing, tree.pieces
        if tree.held:
            # A copied body can keep records under pieces (a paragraph under
            # its heading, a caption under a figure). Retiring or moving their
            # parent needs moves between parents, which this class does not
            # make: refuse before writing.
            held = [row.handle for row in tree.held]
            raise Unsupported(
                f"{root.handle} has nested pieces ({', '.join(held[:3])}"
                f"{', …' if len(held) > 3 else ''}); whole-body replacement "
                "covers flat bodies only",
                next=f'edit one piece by its handle, e.g. edit {{"id": "{held[0]}", "text": "..."}}',
            )
        position = {row.id: index for index, row in enumerate(old)}
        unused: dict[tuple[str, str | None, str], deque[Record]] = {}
        for row in old:
            unused.setdefault(_key(row), deque()).append(row)
        # plan[i] is the kept old record for the i-th new piece, or None.
        plan: list[Record | None] = []
        for piece in wanted:
            match = unused.get(piece.key)
            plan.append(match.popleft() if match else None)
        kept = [(index, row) for index, row in enumerate(plan) if row is not None]
        runs = _staying([position[row.id] for _, row in kept])
        stays = {kept[i][0] for i in runs}
        writer = self._piece_writer(content)
        ids: list[int] = []
        moved = 0

        def place(index: int, after: int | None) -> int:
            nonlocal moved
            row = plan[index]
            if row is not None:
                writer.edit(row.id, after=after)
                moved += 1
                return row.id
            return self._put_piece(writer, root, wanted[index], after).id

        previous: int | None = None
        first = min(stays) if stays else 0
        if first > 0:
            # Content places "after a sibling" or "last": a leading run goes
            # after the first staying piece, which then moves behind the run.
            leader = plan[first]
            assert leader is not None
            anchor = leader.id
            for index in range(first):
                anchor = place(index, anchor)
                ids.append(anchor)
            writer.edit(leader.id, after=anchor)
            moved += 1
        for index in range(first, len(plan)):
            staying = plan[index]
            if index in stays:
                assert staying is not None
                ids.append(staying.id)
            else:
                ids.append(place(index, previous))
            previous = ids[-1]

        # Successors: the first new piece between the same two staying pieces.
        kept_ids = {record.id for _, record in kept}
        stay_old = sorted(position[ids[index]] for index in stays)
        first_new: dict[int, int] = {}
        gap = 0
        for index, item in enumerate(plan):
            if index in stays:
                gap += 1
            elif item is None:
                first_new.setdefault(gap, ids[index])
        owners = (
            {row.id: row.owner for row in content.get(list(first_new.values()))}
            if first_new
            else {}
        )
        by_successor: dict[int, list[int]] = {}
        plain: list[int] = []
        for row in old:
            if row.id in kept_ids:
                continue
            successor = first_new.get(bisect_left(stay_old, position[row.id]))
            if successor is not None and owners.get(successor) == row.owner:
                by_successor.setdefault(successor, []).append(row.id)
            else:
                plain.append(row.id)
        for successor, olds in by_successor.items():
            content.retire(olds, replaced_by=successor)
        if plain:
            content.retire(plain)
        return BodyChange(
            kept=len(kept),
            added=len(plan) - len(kept),
            retired=len(old) - len(kept),
            moved=moved,
        )

    # ---- in-process reader -------------------------------------------------

    def pieces(
        self,
        thing: int | str,
        *,
        offset: int = 0,
        limit: int = 100,
        retired: bool = False,
    ) -> list[Record]:
        """Read a window of a thing's body in order, for callers outside the doors.

        With retired, a retired thing and its retired pieces are read too.
        """
        with self._request() as content:
            who = self._principal()
            rows = content.get(thing, view="keywords", follow=False)
            if (
                not rows
                or rows[0].type != self.type
                or not gate.readable(who, rows[0], door=self, asked=True)
            ):
                raise NotFound(f"{thing} is absent", next="check the handle")
            if rows[0].retired_at is not None and not retired:
                raise Gone(f"{thing} is retired", next="pass retired=True")
            page = content.find(
                types=self.piece_types,
                under=rows[0].id,
                offset=offset,
                limit=limit,
                retired=retired,
            )
            assert isinstance(page, list)
            # The page was produced by a query: its pieces are reached rows.
            shown = gate.check_read(who, page, door=self)
            return [row for row, mask in zip(page, shown, strict=True) if mask is None]

    # ---- rendering -----------------------------------------------------------

    def render_piece(self, record: Record) -> str:
        """Render one piece in a body window."""
        title = f" — {record.title}" if record.title else ""
        return f"### {record.handle} · {record.type}{title}\n\n{record.text or ''}"

    def _first_line(self, record: Record) -> str:
        return record.title or derive_title(record.text or "")

    def _body(
        self,
        content: Content,
        thing: Record,
        offset: int,
        limit: int,
        *,
        contents: bool,
    ) -> str:
        total = content.find(types=self.piece_types, under=thing.id, count=True)
        assert isinstance(total, int)
        rows = content.find(
            types=self.piece_types, under=thing.id, offset=offset, limit=limit
        )
        assert isinstance(rows, list)
        if not rows:
            what = "no pieces" if total == 0 else f"no pieces at offset {offset}"
            return f"Body: {what} ({total} in all)."
        last = offset + len(rows)
        head = f"Body: pieces {offset + 1}–{last} of {total}"
        if contents:
            lines = [
                f"{offset + n + 1}. {row.handle} · {row.type} — {self._first_line(row)}"
                for n, row in enumerate(rows)
            ]
            parts = [f"## Contents — {thing.handle}. {head}", "\n".join(lines)]
        else:
            parts = [f"## {head}", *(self.render_piece(row) for row in rows)]
        more: list[tuple[str, str]] = []
        if last < total:
            arguments: dict[str, Any] = {"path": f"{self.type}/get", "id": thing.handle}
            if contents:
                arguments["view"] = "contents"
            arguments.update(offset=last, limit=limit)
            more.append((_call("get", arguments), f"read pieces {last + 1} onward"))
        if not contents:
            parts.append(
                "Contents: "
                + _call(
                    "get",
                    {
                        "path": f"{self.type}/get",
                        "id": thing.handle,
                        "view": "contents",
                    },
                )
            )
        return "\n\n".join(parts) + render_next_section(more)

    # ---- doors -----------------------------------------------------------------

    def _resolve(
        self, handle: int | str, *, comments: bool = False
    ) -> tuple[Record, str]:
        """Accept this kind's pieces by handle, following a piece's successor.

        A piece is judged by the gate as the call's own record: its root must
        be a thing of this kind the caller may read (gate.check_read), both
        for the piece named and for the successor it follows to.
        """
        original = self._read(handle, follow=False)
        if not original or original[0].type not in self.piece_types:
            return super()._resolve(handle, comments=comments)
        who = self._principal()
        absent = NotFound(f"{handle} is absent", next="check the handle and try again")
        if not gate.readable(who, original[0], door=self, asked=True):
            raise absent
        row, notice = original[0], ""
        if row.retired_at is not None and row.replaced_by is not None:
            successors = self._read(handle)
            if (
                successors
                and successors[0].type in self.piece_types
                # Reached by following, not named: judged as reached.
                and gate.readable(who, successors[0], door=self)
            ):
                row = successors[0]
                notice = f"{handle} was replaced by {row.handle}.\n\n"
        if row.retired_at is not None:
            raise Gone(f"{handle} is retired", next="read the thing's contents")
        self._thing_of(row)
        return row, notice

    def _body_write(
        self,
        content: Content,
        verb: str,
        body: list[Piece],
        *,
        subjects: Sequence[Record] = (),
        tags: Sequence[str] = (),
        args: dict[str, Any],
    ) -> tuple[list[Piece], list[str]]:
        """Pass a body write through the gates; return the masked body and its tags.

        The same checks as the base doors: system tags refused, the kind's tag
        rules, a run that may not write refused (pieces are never its filing
        channel), and credential-shaped text masked for a caller that cannot
        rephrase.
        """
        additions = _relations._tags(list(tags), "tags") if tags else []
        granted = gate.check_write(
            self._principal(),
            gate.Write(
                verb,
                subjects=list(subjects),
                add=additions,
                text="\n\n".join(piece.text for piece in body),
                args=args,
            ),
            door=self,
            content=content,
        )
        masked = [
            replace(piece, title=gate.masked(piece.title), text=gate.masked(piece.text))
            for piece in body
        ]
        return masked, list(granted.add)

    def _thing_of(self, piece: Record) -> Record:
        """The thing of this kind that holds ``piece``."""
        things = (
            self._read(piece.root, view="keywords", follow=False)
            if piece.root is not None
            else []
        )
        if not things or things[0].type != self.type:
            raise NotFound(
                f"{piece.handle} is absent", next="check the handle and try again"
            )
        return things[0]

    def get(
        self,
        *,
        id: str | int | list[str | int] | None = None,
        view: str | None = None,
        depth: int | None = None,
        limit: int | None = None,
        offset: int | None = None,
        mark: str | None = "read",
        **unsupported: Any,
    ) -> Response:
        """Read a thing with a window of its body, its contents, or one piece."""
        self._old_selector(id)
        if id == "/open" or view not in (None, "full", "contents"):
            if offset is not None:
                unsupported["offset"] = offset
            return super().get(
                id=id, view=view, depth=depth, limit=limit, mark=mark, **unsupported
            )
        self._refuse(unsupported)
        if depth is not None:
            self._refuse({"depth": depth})
        if mark is not None and mark not in self.door_choices("get")["mark"]:
            raise BadInput(
                "mark must be read or null", next="use mark=null to skip attention"
            )
        contents = view == "contents"
        window = (offset, limit)
        start, size = self._window(
            offset, limit, self.contents_page if contents else self.body_page
        )
        handles = self._handles(id)
        blocks: list[str] = []
        found: list[int] = []
        with self._request() as content:
            for handle in handles:
                try:
                    row, notice = self._resolve(handle, comments=True)
                except (NotFound, Gone) as error:
                    if not isinstance(id, list):
                        raise
                    blocks.append(f"[{type(error).__name__}] {error}")
                    continue
                if row.type == self.type:
                    shown = self._read(row.id, mark=mark if not contents else None)
                    body = self._body(content, row, start, size, contents=contents)
                    if not contents:
                        body = (
                            self._render(shown, view="full")
                            + self._comments(row)
                            + "\n\n"
                            + body
                        )
                elif row.type in self.piece_types:
                    thing = self._thing_of(row)
                    if contents or window != (None, None):
                        raise BadInput(
                            "offset, limit and contents read a thing's body",
                            next=_call(
                                "get",
                                {"path": f"{self.type}/get", "id": thing.handle},
                            ),
                        )
                    shown = self._read(row.id, mark=mark)
                    body = (
                        self.render_piece(shown[0])
                        + f"\n\nIn {thing.handle} — {thing.title or ''}"
                    )
                else:
                    if contents or window != (None, None):
                        raise BadInput(
                            "offset, limit and contents read a thing's body",
                            next="pass the thing's handle",
                        )
                    body = self._render(self._read(row.id, mark=mark), view="full")
                blocks.append(notice + body)
                found.append(row.id)
        return Response(
            body="\n\n".join(blocks),
            ref_id=found[0] if len(handles) == 1 and found else None,
            result_count=len(found),
            result_ids=found,
        )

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
        id: str | int | None = None,
        pieces: list[dict[str, Any]] | None = None,
        **fields: Any,
    ) -> Response:
        """Create a thing with its body, or append pieces to a thing's body."""
        if pieces is None:
            if id is not None:
                fields["id"] = id
            return super().put(
                text=text,
                title=title,
                tags=tags,
                meta=meta,
                data=data,
                link=link,
                rel=rel,
                **fields,
            )
        body = self._pieces(pieces)
        if id is not None:
            # tags on an append tag the new pieces, as tags on a comment put
            # tag the comment: the session's PRECIS_DEFAULT_TAGS, merged into
            # every note-like put at dispatch, land there and never retag the
            # thing.
            given = {
                key: value
                for key, value in (
                    ("text", text),
                    ("title", title),
                    ("meta", meta),
                    ("data", data),
                    ("link", link),
                    ("rel", rel),
                    *fields.items(),
                )
                if value is not None
            }
            if given:
                names = ", ".join(sorted(given))
                raise BadInput(
                    f"{names} cannot combine with an append",
                    next=f'append with id, pieces and tags (for the new pieces) only; change the thing with edit {{"id": {json.dumps(id)}}}',
                )
            handle = self._handles(id)
            if len(handle) != 1 or isinstance(id, list):
                raise BadInput("id requires one thing", next="pass id=<handle>")
            with self._request() as content:
                thing, _ = self._resolve(handle[0])
                if thing.type != self.type:
                    raise BadInput(
                        f"append to a {self.type}, not a piece",
                        next="pass the thing's handle as id",
                    )
                body, piece_tags = self._body_write(
                    content,
                    "put",
                    body,
                    subjects=[thing],
                    tags=tags or (),
                    args={"id": id, "pieces": pieces, "tags": tags},
                )
                created = self._append_pieces(content, thing, body, tags=piece_tags)
            span = (
                f"{created[0].handle}–{created[-1].handle}"
                if len(created) > 1
                else (created[0].handle if created else "nothing")
            )
            return Response(
                body=f"Appended {len(created)} pieces to {thing.handle}: {span}",
                ref_id=thing.id,
                result_ids=[row.id for row in created],
                result_count=len(created),
            )
        if text is None:
            text = ""
            if title is None:
                title = self._first_title(body)
        with self._request() as content:
            # The body is judged before the thing is written: a run that may
            # not write is refused here, not after its thing went in.
            body, _ = self._body_write(
                content,
                "put",
                body,
                args={
                    **fields,
                    "text": text,
                    "title": title,
                    "tags": tags,
                    "meta": meta,
                    "data": data,
                    "link": link,
                    "rel": rel,
                    "pieces": pieces,
                },
            )
            created_thing = super().put(
                text=text,
                title=title,
                tags=tags,
                meta=meta,
                data=data,
                link=link,
                rel=rel,
                **fields,
            )
            assert created_thing.ref_id is not None
            thing = content.get(created_thing.ref_id, follow=False)[0]
            rows = self._append_pieces(content, thing, body)
        return Response(
            body=f"{created_thing.body} — {len(rows)} pieces",
            ref_id=thing.id,
            result_ids=[row.id for row in rows],
            result_count=len(rows),
        )

    @staticmethod
    def _first_title(body: Sequence[Piece]) -> str:
        for piece in body:
            title = piece.title or derive_title(piece.text)
            if title:
                return title
        return ""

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
        pieces: list[dict[str, Any]] | None = None,
        **fields: Any,
    ) -> Response:
        """Edit the thing or one piece; pieces replaces the body keeping equal pieces."""
        arguments: dict[str, Any] = {
            "id": id,
            "mode": mode,
            "text": text,
            "title": title,
            "meta": meta,
            "data": data,
            "old": old,
            "new": new,
            "find": find,
            "expect": expect,
            **fields,
        }
        if pieces is None:
            return self._edit_one(arguments)
        if mode != "replace":
            raise BadInput(
                f"mode={mode!r} cannot combine with pieces: pieces replaces the whole body",
                next="omit mode, or edit the thing's text in a separate call",
            )
        if expect is not None:
            # A body edit leaves the thing's hash as it was, so the hash
            # cannot guard the body: two editors holding one hash would both
            # pass. Refuse rather than promise a check that does not hold.
            raise BadInput(
                "expect cannot combine with pieces: the thing's hash does not "
                "cover its body",
                next="omit expect; replacements of one body run one at a time "
                "under the thing's lock, the last one wins",
            )
        body = self._pieces(pieces)
        handles = self._handles(id)
        if isinstance(id, list):
            raise BadInput(
                "id requires one edit handle", next="edit one handle per call"
            )
        own_change = any(
            value is not None
            for key, value in arguments.items()
            if key not in ("id", "mode", "expect")
        )
        with self._request() as content:
            thing, notice = self._resolve(handles[0])
            if thing.type != self.type:
                raise BadInput(
                    "pieces replaces a thing's body, not a piece",
                    next="pass the thing's handle as id",
                )
            body, _ = self._body_write(
                content,
                "edit",
                body,
                subjects=[thing],
                args={**arguments, "pieces": pieces},
            )
            if own_change:
                super().edit(**arguments)
            change = self._replace_pieces(content, thing, body)
        return Response(
            body=f"{notice}Edited {thing.handle} — body: {change.line()}",
            ref_id=thing.id,
        )

    def _edit_one(self, arguments: dict[str, Any]) -> Response:
        """Edit the thing, or one piece with the limits and writer of a body write."""
        handles = self._handles(arguments["id"])
        if isinstance(arguments["id"], list):
            return super().edit(**arguments)
        with self._request() as content:
            original = self._read(handles[0], follow=False)
            if (
                not original
                or original[0].type not in self.piece_types
                or not gate.readable(
                    self._principal(), original[0], door=self, asked=True
                )
            ):
                # The base door resolves (and refuses) it through _resolve.
                return super().edit(**arguments)
            # The base door writes through the bound Content: bind the piece
            # writer for this one call so the piece embeds as a body write does.
            token = self._bound.set(self._piece_writer(content))
            try:
                response = super().edit(**arguments)
            finally:
                self._bound.reset(token)
            assert response.ref_id is not None
            edited = content.get(response.ref_id, follow=False)[0]
            text = edited.text or ""
            # Raising here rolls the edit back with the request's transaction.
            if len(text) > self.max_piece_chars:
                raise BadInput(
                    f"a piece's text may not exceed {self.max_piece_chars} characters",
                    next="split it: replace the thing's body with pieces",
                )
            if not (text.strip() or (edited.title or "").strip()):
                raise BadInput(
                    "a piece needs text or a title",
                    next="pass text=<text>, or drop the piece from the body",
                )
            return response

    # ---- search -------------------------------------------------------------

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
        """Find things, folding piece hits under them; under= searches one body."""
        arguments: dict[str, Any] = {
            "q": q,
            "mode": mode,
            "tags": tags,
            "without": without,
            "since": since,
            "until": until,
            "under": under,
            "parent": parent,
            "owner": owner,
            "where": where,
            "limit": limit,
            "offset": offset,
            "view": view,
            "count": count,
            **unsupported,
        }
        # The base normalisation first: a blank or * query is a listing.
        query, mode, view = self._query(arguments)
        if under is not None and self.piece_types:
            return self._search_body(query, mode, view)
        if query.q is None or count or not self.piece_search or not self.piece_types:
            return super().search(**arguments)
        return self._search_folded(query, mode, view)

    def _query(self, arguments: dict[str, Any]) -> tuple[_search._Query, str, str]:
        known = {name for name in _search._Query.__dataclass_fields__}
        self._refuse({k: v for k, v in arguments.items() if k not in known})
        query = _search._Query(**arguments)
        mode, view = query.validate(self)
        return query, mode, view

    @staticmethod
    def _mode(content: Content, query: _search._Query, mode: str) -> tuple[str, str]:
        if query.q is not None and content._embed is None:
            if mode == "meaning":
                raise Unsupported(
                    "mode='meaning' (semantic) is unavailable without an embedder",
                    next="configure PrecisConfig's embedder and register its model in core.embedder",
                )
            if mode == "both":
                return "words", _search._OFF
        return mode, ""

    def _ranking(self, content: Content, **arguments: Any) -> tuple[list[Record], bool]:
        """The one ranked read of a query: its first ``search_horizon`` records.

        Pages are sliced from this list, never asked of the ranking with an
        offset: Content fuses word and meaning ranks over a candidate pool
        that grows with ``limit + offset``, so a ranking read per page could
        order the same records differently on page two and repeat or drop
        one. The read is the same for every page of one query, so pages are
        disjoint and cover what the horizon reached. The flag says whether
        the ranking may continue past the horizon.
        """
        hits = content.find(
            view="keywords", limit=self.search_horizon, offset=0, **arguments
        )
        assert isinstance(hits, list)
        return hits, len(hits) >= self.search_horizon

    def _first_lines(self, content: Content, rows: Sequence[Record]) -> dict[int, str]:
        """The first line of each piece, reading full text only where needed.

        A ranked or projected row carries no text, so an untitled piece's
        first line comes from one read of the shown rows.
        """
        lines = {row.id: row.title for row in rows if row.title}
        missing = [row.id for row in rows if row.id not in lines]
        if missing:
            for row in content.get(missing, follow=False, mark=None):
                lines[row.id] = self._first_line(row)
        return {row.id: lines.get(row.id, "") for row in rows}

    def _horizon_notice(self) -> str:
        return (
            f"Searched the first {self.search_horizon} ranked matches; things "
            "ranked lower are not reached. Narrow q or add filters."
        )

    def _search_body(self, query: _search._Query, mode: str, view: str) -> Response:
        since = _search._bound(query.since, "since")
        until = _search._bound(query.until, "until")
        explicit = query.view is not None and view != "index"
        with self._request() as content:
            mode, notice = self._mode(content, query, mode)
            under = _search._handle(self, content, query.under, "under")
            assert under is not None
            who = self._principal()
            rows = content.get(under, view="keywords", follow=False)
            if (
                not rows
                or rows[0].type != self.type
                or not gate.readable(who, rows[0], door=self, asked=True)
            ):
                raise BadInput(
                    f"under takes a {self.type} handle to search its body",
                    next=f'search {{"t": "{self.type}", "under": "<{self.type} handle>", "q": "..."}}',
                )
            filters: dict[str, Any] = {
                "types": self.piece_types,
                "tags": query.tags or (),
                "without": query.without or (),
                "since": since,
                "until": until,
                "under": under,
                "parent": _search._handle(self, content, query.parent, "parent"),
                "owner": query.owner,
                "where": query.where,
            }
            if query.count:
                counted = content.find(count=query.count, **filters)
                return Response(
                    body=json.dumps(counted, ensure_ascii=False, sort_keys=True),
                    result_count=counted if isinstance(counted, int) else None,
                )
            beyond = False
            if query.q is None:
                found = content.find(
                    view="keywords",
                    limit=query.limit + 1,
                    offset=query.offset,
                    **filters,
                )
                assert isinstance(found, list)
                more = len(found) > query.limit
            else:
                ranked, beyond = self._ranking(content, q=query.q, by=mode, **filters)
                found = ranked[query.offset : query.offset + query.limit + 1]
                more = len(found) > query.limit
            found = found[: query.limit]
            masks = gate.check_read(who, found, door=self)
            found = [
                row for row, mask in zip(found, masks, strict=True) if mask is None
            ]
            snippets = {row.id: row.snippet for row in found}
            if explicit:
                shown = (
                    content.get(
                        [row.id for row in found], view=view, follow=False, mark=None
                    )
                    if found
                    else []
                )
                lines = {}
            else:
                shown, lines = found, self._first_lines(content, found)
        blocks = [notice] if notice else []
        for row in shown:
            if explicit:
                hooks = {
                    "full": self.render_piece,
                    "summary": self.render_summary,
                    "keywords": self.render_keywords,
                }
                text = hooks[view](row)
            else:
                text = f"- {row.handle} · {row.type} — {lines[row.id]}"
            snippet = snippets.get(row.id)
            blocks.append(f"{text}\n  {snippet}" if snippet else text)
        if not shown:
            blocks.append("No matches.")
        if more:
            blocks.append(query.next_call(self.type))
        elif beyond:
            blocks.append(self._horizon_notice())
        return Response(
            body="\n\n".join(blocks),
            result_count=len(shown),
            result_ids=[row.id for row in shown],
        )

    def _search_folded(self, query: _search._Query, mode: str, view: str) -> Response:
        """Rank things and pieces together once, fold by thing, then page.

        One ranked read (``_ranking``) over the thing type and the piece
        types; one ``find(among=)`` over its roots keeps the live things of
        this kind that pass the thing filters, so another kind's roots
        sharing a piece type take no slot. The eligible things in order of
        their best hit are the list every page of the query slices, so
        ``limit`` and ``offset`` count things and pages are stable.
        """
        since = _search._bound(query.since, "since")
        until = _search._bound(query.until, "until")
        wanted = query.offset + query.limit
        order: list[int] = []
        own: dict[int, Record] = {}
        inside: dict[int, list[Record]] = {}
        with self._request() as content:
            mode, notice = self._mode(content, query, mode)
            parent = _search._handle(self, content, query.parent, "parent")
            hits, beyond = self._ranking(
                content, types=[self.type, *self.piece_types], q=query.q, by=mode
            )
            roots = sorted(
                {
                    root
                    for root in (
                        hit.id if hit.type == self.type else hit.root for hit in hits
                    )
                    if root is not None
                }
            )
            eligible: set[int] = set()
            if roots:
                allowed = content.find(
                    types=self.type,
                    among=roots,
                    view="keywords",
                    limit=len(roots),
                    tags=query.tags or (),
                    without=query.without or (),
                    since=since,
                    until=until,
                    parent=parent,
                    owner=query.owner,
                    where=query.where,
                )
                assert isinstance(allowed, list)
                # Things the ranking produced, judged as reached rows: the
                # per-id credential, surface and owner_private (no statement:
                # own type).
                masks = gate.check_read(self._principal(), allowed, door=self)
                eligible = {
                    row.id
                    for row, mask in zip(allowed, masks, strict=True)
                    if mask is None
                }
            for hit in hits:
                thing = hit.id if hit.type == self.type else hit.root
                if thing is None or thing not in eligible:
                    continue
                if thing not in inside:
                    order.append(thing)
                    inside[thing] = []
                if hit.type == self.type:
                    own[thing] = hit
                elif len(inside[thing]) < self.piece_hits_shown:
                    inside[thing].append(hit)
            page = order[query.offset : wanted]
            # A piece shown under its thing is judged too (one read of roots).
            shown_pieces = [piece for thing in page for piece in inside[thing]]
            hidden = {
                piece.id
                for piece, mask in zip(
                    shown_pieces,
                    gate.check_read(self._principal(), shown_pieces, door=self),
                    strict=True,
                )
                if mask is not None
            }
            for thing in page:
                inside[thing] = [p for p in inside[thing] if p.id not in hidden]
            level = "keywords" if view == "index" else view
            rows = content.get(page, view=level, mark=None) if page else []
            things = {row.id: row for row in rows}
            quiet = [
                piece for thing in page for piece in inside[thing] if not piece.snippet
            ]
            lines = self._first_lines(content, quiet)
        blocks = [notice] if notice else []
        shown: list[int] = []
        for thing in page:
            row = things.get(thing)
            if row is None or row.type != self.type:
                continue
            best = own.get(thing)
            if best is not None and best.snippet:
                row = replace(row, snippet=best.snippet)
            parts = [_search._render(self, row, view)]
            for piece in inside[thing]:
                parts.append(
                    f"  in {piece.handle}: {piece.snippet or lines.get(piece.id, '')}"
                )
            blocks.append("\n".join(parts))
            shown.append(thing)
        if not shown:
            blocks.append("No matches.")
        if len(order) > wanted:
            blocks.append(query.next_call(self.type))
        elif beyond:
            blocks.append(self._horizon_notice())
        return Response(
            body="\n\n".join(blocks), result_count=len(shown), result_ids=shown
        )
