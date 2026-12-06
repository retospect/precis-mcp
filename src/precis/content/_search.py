"""One Content.find path for text answers and cross-kind search hits.

The host validates its public vocabulary and renders records; Content owns
filtering, projections and ranking. Counts with q refuse because the package's
count operation ignores q. There is no public embedder-capability accessor in
0.1.0a3: the one private check below prevents undisclosed lexical fallback.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from mcp_dispatch_pg import Content, Record

from precis.errors import BadInput, Unsupported
from precis.protocol import Response
from precis.utils.next_block import render_next_section
from precis.utils.search_merge import SearchHit

if TYPE_CHECKING:
    from precis.content.handler import ContentHandler


_MODES = {
    "words": "words",
    "lexical": "words",
    "meaning": "meaning",
    "semantic": "meaning",
    "both": "both",
    "hybrid": "both",
}
_OFF = "Meaning search is off; searched by words only."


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


def _handle(content: Content, value: str | int | None, name: str) -> int | None:
    if value is None:
        return None
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.strip():
        rows = content.get(value, view="keywords", mark=None)
        if rows:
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

    def validate(self, handler: ContentHandler) -> tuple[str, str]:
        spelling = self.mode.strip().lower() if isinstance(self.mode, str) else None
        if self.mode is not None and spelling not in _MODES:
            raise BadInput(
                f"mode={self.mode!r} is not available",
                options=tuple(_MODES),
                next="choose mode=words, meaning or both",
            )
        if self.q is not None and not isinstance(self.q, str):
            raise BadInput("q requires text", next="pass q=<text> or omit q")
        if self.q is not None:
            self.q = self.q.strip()
            if self.q in ("", "*"):
                self.q = None
        if type(self.limit) is not int or not 1 <= self.limit <= 100:
            raise BadInput("limit must be 1–100", next="pass limit=10")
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
        views: tuple[str, ...] = ("summary", "keywords", "full")
        if handler.default_listing_view == "index":
            views += ("index",)
        if self.view == "" or view not in views:
            raise BadInput(
                f"view={self.view!r} is not available",
                options=views,
                next="choose a listed view",
            )
        return _MODES[spelling or "both"], view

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


def _select(handler: ContentHandler, arguments: dict[str, Any]) -> _Page:
    known = {field.name for field in fields(_Query)}
    handler._refuse(
        {key: value for key, value in arguments.items() if key not in known}
    )
    query = _Query(**arguments)
    mode, view = query.validate(handler)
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
        result = content.find(
            types=handler.type,
            q=query.q,
            by=mode,
            view="keywords" if view == "index" else view,
            tags=query.tags or (),
            without=query.without or (),
            since=since,
            until=until,
            under=_handle(content, query.under, "under"),
            parent=_handle(content, query.parent, "parent"),
            owner=query.owner,
            where=query.where,
            limit=query.limit,
            offset=query.offset,
            count=query.count,
        )
    return _Page(query, view, result, notice)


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


def search_hits(handler: ContentHandler, **arguments: Any) -> list[SearchHit]:
    """Keep package rank values and order for the existing merge primitive."""
    if arguments.get("count"):
        raise BadInput(
            "count cannot return search_hits", next='use search {"count": true}'
        )
    page = _select(handler, arguments)
    assert isinstance(page.result, list)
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
        )
        for row in page.result
    ]
