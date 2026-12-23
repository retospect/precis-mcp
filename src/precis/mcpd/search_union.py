"""One page across core content and opted-in plugin search families.

Producers own authorization, selection and native ranking. They return only
visible hits, identified by stable handles. Fuse those streams once and apply
the requested page to the union. A tool-level batch remains independent.
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from typing import Any

from mcp_dispatch import BAD_INPUT, SEARCH, Bound, DispatchError
from mcp_dispatch.registry import Registry

from precis.content import _search, gate
from precis.content.handler import ContentHandler
from precis.errors import PrecisError
from precis.mcpd.call import PrecisCall
from precis.tools import core
from precis.utils.next_block import render_next_section
from precis.utils.search_merge import SearchHit, merge_and_render, ranked_page

_WILDCARDS = {"*", "all", "any"}
_EXPLICIT = {"conv", "conv_turn", "seal"}
_HINT = 'search {"path":"search?"}'


@dataclass(frozen=True)
class _Source:
    name: str
    select: Callable[..., list[SearchHit]]
    params: dict[str, Any]

    def stream(self, need: int) -> list[SearchHit]:
        # A family may have a lower page cap than the union offset. Always
        # start from rank one. Applying the shared offset per family skips hits.
        hits: list[SearchHit] = []
        seen: set[str] = set()
        offset = 0
        while len(hits) < need:
            size = min(100, need - len(hits))
            rows = self.select(**self.params, limit=size, offset=offset)
            prior = len(hits)
            for hit in rows:
                key = hit.dedupe_key or hit.uhandle
                if key is not None:
                    if key in seen:
                        continue
                    seen.add(key)
                hits.append(hit)
            if len(rows) < size or prior == len(hits):
                break
            offset += len(rows)
        return hits


def _plugin(
    registry: Registry,
    name: str,
    values: dict[str, Any],
    ctx: Any,
) -> _Source | None:
    plugin = registry.package(name).plugin
    select = getattr(plugin, "search_hits", None)
    search = plugin.search
    if not callable(select) or not callable(search):
        return None
    signature = inspect.signature(search)
    # Presentation is per producer. Never widen a filter a family cannot apply.
    unsupported = values.keys() - signature.parameters.keys()
    if unsupported - {"view", "mode", "sort"}:
        return None
    params = {k: v for k, v in values.items() if k not in unsupported}
    if name == "doc" and "mode" in params:
        mode = params["mode"]
        if isinstance(mode, str):
            params["mode"] = {"words": "lexical", "both": "hybrid"}.get(mode, mode)
    bound = registry.resolve(SEARCH, {"t": name, **params})
    if not isinstance(bound, Bound):
        raise DispatchError(BAD_INPUT, "Expected a searchable package", hint=_HINT)
    call = PrecisCall(ctx, SEARCH, supplied=bound.supplied)
    checked = {k: v for k, v in bound.params.items() if k not in {"limit", "offset"}}
    return _Source(name, lambda **kw: select(call, **kw), checked)


def _content(name: str, door: ContentHandler, values: dict[str, Any]) -> _Source | None:
    if values.keys() - {field.name for field in fields(_search._Query)}:
        return None
    if ("sealed" in values and name != "memory") or (
        values.get("doable") and name != "todo"
    ):
        return None
    if values.get("root") is not None:
        root = str(values["root"])
        if not door.comment_type or root.startswith(("cv", "chat_conv:", "discord:")):
            return None
    since = values.get("since")
    if isinstance(since, str) and re.fullmatch(r"[0-9]{1,5}[dhm]", since):
        seconds = int(since[:-1]) * {"d": 86400, "h": 3600, "m": 60}[since[-1]]
        values = {**values, "since": datetime.now(UTC) - timedelta(seconds=seconds)}
    return _Source(name, door.search_hits, values)


def _sources(
    registry: Registry,
    items: Sequence[Mapping[str, Any]],
    ctx: Any,
) -> list[_Source] | None:
    runtime = core._runtime
    active = set(runtime.copied_cross_kind_kinds()) if runtime is not None else set()
    disabled = gate.principal().disabled
    sources: dict[str, _Source] = {}
    for item in items:
        values = {
            k: v
            for k, v in item.items()
            if k not in {"t", "offset", "limit", "args", "count"}
        }
        selector = str(item.get("t") or "*")
        if selector in {"doc", "conv"} and selector in registry.names():
            if selector in disabled:
                continue
            if not isinstance(values.get("q"), str) or not values["q"].strip():
                continue
            source = _plugin(registry, selector, values, ctx)
            if source:
                sources[selector] = source
            continue
        selected = {k.strip() for k in selector.split(",")}
        if selected & _WILDCARDS:
            selected = (selected - _WILDCARDS) | (active - _EXPLICIT)
        if selected - active:
            return None
        for name in sorted(selected - disabled):
            assert runtime is not None
            door = runtime.hub.handler_for(name)
            if not isinstance(door, ContentHandler):
                return None
            source = _content(name, door, values)
            if source:
                sources[name] = source
    return [sources[k] for k in sorted(sources)]


def page(
    registry: Registry,
    original: Mapping[str, Any],
    items: Sequence[Mapping[str, Any]],
    ctx: Any,
) -> str | None:
    """Rank the visible union of the exact selectors checked by the gates."""
    if len(items) < 2 or original.get("count"):
        return None
    nested = original.get("args", {})
    if (
        not isinstance(nested, dict)
        or set(nested) - {"offset"}
        or ("offset" in original and "offset" in nested)
    ):
        raise DispatchError(BAD_INPUT, "Pass a single search offset", hint=_HINT)
    offset = original.get("offset", nested.get("offset", 0))
    limit = original.get("limit", 10)
    if (
        type(offset) is not int
        or offset < 0
        or type(limit) is not int
        or not 1 <= limit <= 100
    ):
        raise DispatchError(
            BAD_INPUT, "Use a nonnegative offset and limit 1–100", hint=_HINT
        )
    try:
        sources = _sources(registry, items, ctx)
        if sources is None:
            return None
        if not sources:
            raise DispatchError(
                BAD_INPUT, "No selected family supports these filters", hint=_HINT
            )
        streams = [s.stream(offset + limit + 1) for s in sources]
    except PrecisError as exc:
        raise DispatchError(
            type(exc).__name__,
            exc.cause,
            hint=exc.next if isinstance(exc.next, str) else _HINT,
        ) from exc
    hits, more = ranked_page(streams, offset=offset, limit=limit)
    answer = merge_and_render([hits], page_size=limit, query=original.get("q")).body
    if more:
        params = {k: v for k, v in original.items() if k != "args"}
        call = "search " + json.dumps(
            {**params, "offset": offset + limit}, ensure_ascii=False
        )
        answer += render_next_section([(call, "next page")])
    return answer
