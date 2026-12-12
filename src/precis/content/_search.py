"""One Content.find path for text answers and cross-kind search hits.

The host validates its public vocabulary and renders records; Content owns
filtering, projections and ranking. Counts with q refuse because the package's
count operation ignores q. There is no public embedder-capability accessor in
0.1.0a3: the one private check below prevents undisclosed lexical fallback.
A meaning search the library refuses because an embedding partition is over
its unindexed limit falls back to words here, with a notice: the refusal is
the library's (mcp-dispatch-pg), the fallback the host door's (gr8887968).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import psycopg
from mcp_dispatch_pg import Content, Record

from precis.content import gate
from precis.errors import BadInput, Unsupported
from precis.protocol import Response
from precis.utils.next_block import render_next_section
from precis.utils.search_merge import SearchHit

if TYPE_CHECKING:
    from precis.content.handler import ContentHandler


MODES = {
    "words": "words",
    "lexical": "words",
    "meaning": "meaning",
    "semantic": "meaning",
    "both": "both",
    "hybrid": "both",
}
_OFF = "Meaning search is off; searched by words only."
_UNINDEXED = (
    "Meaning search cannot run yet: this kind's embeddings have no index "
    "(core.index is not built); searched by words only."
)


def _bound(value: str | datetime | None, name: str) -> datetime | None:
    if value is None:
        return None
    try:
        at = datetime.fromisoformat(value) if isinstance(value, str) else value
        if not isinstance(at, datetime):
            raise ValueError(name)
        return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    except ValueError as error:
        raise BadInput(
            f"{name} requires an ISO timestamp",
            next=f"pass {name}=2026-01-01T00:00:00Z",
        ) from error


def _handle(
    handler: ContentHandler, content: Content, value: str | int | None, name: str
) -> int | None:
    """Resolve a scope handle or id; one this caller may not read answers as absent.

    An id is resolved and judged like a handle (gr8888384): a scope the
    caller may not read, and one that does not exist, get the same refusal.
    The record the caller named is read and judged before anything is
    followed (gr8889749): a retired scope the caller may not read is never
    answered through the successor that replaced it. A readable one resolves
    to its successor, which is judged on its own.
    """
    if value is None:
        return None
    # A bare id is judged as a handle is: a scope the caller may not read
    # answers as absent, never as a filter over records it could not name.
    if (type(value) is int and value > 0) or (isinstance(value, str) and value.strip()):
        who = handler._principal()
        rows = content.get(value, view="keywords", follow=False, mark=None)
        if rows and gate.readable(who, rows[0], door=handler):
            named = rows[0]
            if named.retired_at is None or named.replaced_by is None:
                return named.id
            rows = content.get(named.id, view="keywords", mark=None)
            if rows and gate.readable(who, rows[0], door=handler):
                return rows[0].id
    raise BadInput(
        f"{name} requires a readable handle or positive id",
        next=f"pass {name}=<handle>",
    )


@dataclass
class _Query:
    q: str | None = None
    mode: str | None = "both"
    tags: list[str] | None = None
    without: list[str] | None = None
    since: str | datetime | None = None
    until: str | datetime | None = None
    under: str | int | None = None
    parent: str | int | None = None
    owner: str | None = None
    where: dict[str, Any] | None = None
    limit: int = 10
    offset: int = 0
    view: str | None = None
    count: bool | str = False

    def validate(
        self, handler: ContentHandler, *, max_limit: int = 100
    ) -> tuple[str, str]:
        spelling = self.mode.strip().lower() if isinstance(self.mode, str) else None
        if (
            self.mode is not None
            and spelling not in handler.door_choices("search")["mode"]
        ):
            raise BadInput(
                f"mode={self.mode!r} is not available",
                options=handler.door_choices("search")["mode"],
                next="choose mode=words, meaning or both",
            )
        if self.q is not None and not isinstance(self.q, str):
            raise BadInput("q requires text", next="pass q=<text> or omit q")
        if self.q is not None:
            self.q = self.q.strip()
            if self.q in ("", "*"):
                self.q = None
        if type(self.limit) is not int or not 1 <= self.limit <= max_limit:
            raise BadInput(f"limit must be 1–{max_limit}", next="pass limit=10")
        if type(self.offset) is not int or self.offset < 0:
            raise BadInput("offset must be nonnegative", next="pass offset=0")
        for name in ("tags", "without"):
            values = getattr(self, name)
            if values is not None and (
                not isinstance(values, list)
                or any(not isinstance(tag, str) or not tag for tag in values)
            ):
                raise BadInput(
                    f"{name} requires a list of tag names",
                    next=f"pass {name}=['namespace:value']",
                )
        if not isinstance(self.count, bool | str) or self.count == "":
            raise BadInput(
                "count requires true, false or a namespace", next="pass count=true"
            )
        if self.count and self.q is not None:
            raise BadInput(
                "q with count is not available: Content counts ignore q",
                next="omit q to count the filtered records",
            )
        view = self.view or (
            handler.default_listing_view if self.q is None else "summary"
        )
        views = handler.door_choices("search")["view"]
        if self.view == "" or view not in views:
            raise BadInput(
                f"view={self.view!r} is not available",
                options=views,
                next="choose a listed view",
            )
        return MODES[spelling or "both"], view

    def next_call(self, kind: str) -> str:
        arguments = {
            key: value for key, value in asdict(self).items() if value is not None
        }
        arguments.update(t=kind, offset=self.offset + self.limit)
        arguments.pop("count")
        call = "search " + json.dumps(
            arguments,
            ensure_ascii=False,
            default=lambda at: at.isoformat(),
        )
        # The shared section applies the read-scope filter and repeat suppression.
        return render_next_section([(call, "next page")]).lstrip("\n")


@dataclass
class _Page:
    query: _Query
    view: str
    result: list[Record] | int | dict[str, int]
    notice: str = ""


def _select(
    handler: ContentHandler,
    arguments: dict[str, Any],
    *,
    among: list[int] | None = None,
    extra: int = 0,
    internal: bool = False,
) -> _Page:
    known = {field.name for field in fields(_Query)}
    handler._refuse(
        {key: value for key, value in arguments.items() if key not in known}
    )
    query = _Query(**arguments)
    mode, view = query.validate(handler, max_limit=1000 if internal else 100)
    since, until = _bound(query.since, "since"), _bound(query.until, "until")
    notice = ""
    with handler._request() as content:
        if query.q is not None and content._embed is None:
            if mode == "meaning":
                raise Unsupported(
                    "mode='meaning' (semantic) is unavailable without an embedder",
                    next="configure PrecisConfig's embedder and register its model in core.embedder",
                )
            if mode == "both":
                mode, notice = "words", _OFF
        under = _handle(handler, content, query.under, "under")
        parent = _handle(handler, content, query.parent, "parent")

        def find(by: str) -> list[Record] | int | dict[str, int]:
            return content.find(
                types=handler.type,
                q=query.q,
                by=by,
                view="keywords" if view == "index" else view,
                tags=query.tags or (),
                without=query.without or (),
                since=since,
                until=until,
                under=under,
                parent=parent,
                owner=query.owner,
                where=query.where,
                among=among,
                limit=min(1000, query.limit + extra),
                offset=query.offset,
                count=query.count,
            )

        try:
            result = find(mode)
        except psycopg.errors.RaiseException as error:
            # The library refuses an exact vector scan of a large partition
            # that has no index yet. Content.find runs in its own savepoint,
            # so the request's transaction is intact and words can answer.
            if mode == "words" or not _unindexed(error):
                raise
            result, notice = find("words"), _UNINDEXED
        if isinstance(result, list):
            # Rows the query produced, not records the caller named: judged
            # as reached (asked=False), so a credential's per-id verdict,
            # the surface and owner_private apply to each listed record.
            shown = gate.check_read(handler._principal(), result, door=handler)
            result = [row for row, mask in zip(result, shown, strict=True) if not mask]
    return _Page(query, view, result, notice)


def _unindexed(error: psycopg.errors.RaiseException) -> bool:
    message = error.diag.message_primary or ""
    return message.startswith("Embedding partition ") and "exceeded" in message


def _render(handler: ContentHandler, record: Record, view: str) -> str:
    hooks = {
        "summary": handler.render_summary,
        "keywords": handler.render_keywords,
        "full": handler.render_full,
        "index": handler.render_listing,
    }
    body = hooks[view](record)
    return f"{body}\n\n{record.snippet}" if record.snippet else body


def search(handler: ContentHandler, **arguments: Any) -> Response:
    """Compose projections without changing Content's selection or score."""
    page = _select(handler, arguments)
    if not isinstance(page.result, list):
        return Response(
            body=json.dumps(page.result, ensure_ascii=False, sort_keys=True),
            result_count=page.result if isinstance(page.result, int) else None,
        )
    blocks = [page.notice] if page.notice else []
    blocks.extend(_render(handler, row, page.view) for row in page.result)
    if not page.result:
        blocks.append("No matches.")
    if len(page.result) == page.query.limit:
        blocks.append(page.query.next_call(handler.type))
    return Response(
        body="\n\n".join(blocks),
        result_count=len(page.result),
        result_ids=[row.id for row in page.result],
    )


# What the runtime's fan-out passes beyond the public search arguments:
# page_size becomes limit, the two id sets are applied here, a ready query
# vector and the legacy slug exclusion have no meaning on core.
FAN_OUT_ONLY = frozenset(
    {"page_size", "include_ref_ids", "exclude_ref_ids", "query_vec", "exclude"}
)


def search_hits(handler: ContentHandler, **arguments: Any) -> list[SearchHit]:
    """Adapt the runtime's fan-out vocabulary, never the public search door.

    Content embeds its query itself: query_vec cannot save that extra call.
    The fan-out's own names (FAN_OUT_ONLY) are mapped or dropped here; any
    other unknown name is refused, so a filter never degrades to no filter.
    Selection and link/tag projections stay on the same borrowed connection.
    """
    if arguments.get("count"):
        raise BadInput(
            "count cannot return search_hits", next='use search {"count": true}'
        )
    clean = {key: value for key, value in arguments.items() if key not in FAN_OUT_ONLY}
    if (size := arguments.get("page_size")) is not None:
        clean["limit"] = size
    elif clean.get("limit") is None:
        clean["limit"] = 10
    include = arguments.get("include_ref_ids")
    exclude = set(arguments.get("exclude_ref_ids") or ())
    with handler._request() as content:
        page = _select(
            handler,
            clean,
            among=sorted(include) if include is not None else None,
            extra=len(exclude),
            internal=True,
        )
        assert isinstance(page.result, list)
        rows = [row for row in page.result if row.id not in exclude][: page.query.limit]
        # A package page is capped at 1000 even when the exclusion set is larger.
        offset = page.query.offset + len(page.result)
        while len(rows) < page.query.limit and len(page.result) == 1000:
            page = _select(
                handler,
                {**clean, "offset": offset},
                among=sorted(include) if include is not None else None,
                extra=len(exclude),
                internal=True,
            )
            assert isinstance(page.result, list)
            rows.extend(row for row in page.result if row.id not in exclude)
            rows = rows[: page.query.limit]
            offset += len(page.result)
        links: dict[int, dict[tuple[str, str], int]] = {row.id: {} for row in rows}
        if rows:
            for incoming, direction in ((False, "out"), (True, "in")):
                for edge in content.links(list(links), incoming=incoming):
                    counts = links[edge.src]
                    key = (direction, edge.type)
                    counts[key] = counts.get(key, 0) + 1
    return [
        SearchHit(
            score=row.rank if row.rank is not None else 0.0,
            kind=handler.type,
            title=row.title or "",
            preview="\n".join(
                part for part in (_render(handler, row, page.view), page.notice) if part
            ),
            ref_id=row.id,
            uhandle=row.handle,
            dedupe_key=row.handle,
            summary=row.summary,
            keywords=tuple(row.keywords),
            tags=" ".join(row.tags),
            record_tags=tuple(row.tags),
            link_counts=links[row.id],
        )
        for row in rows
    ]
