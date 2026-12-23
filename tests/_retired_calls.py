"""Read examples and check retired spellings against the installed core handlers."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from precis.mcpd.calls import extract
from precis.utils.callform import TOOL

if TYPE_CHECKING:
    from mcp_dispatch import DispatchError


@dataclass(frozen=True)
class Example:
    """One call as written: its tool, its JSON object, where it sits in the
    text it was read from, and the comment after it."""

    tool: str
    arguments: dict[str, Any]
    span: tuple[int, int]
    line: int


def read_examples(text: str) -> Iterator[Example]:
    """Read the same call spans the host uses, including each explicit path."""
    for span, tool, _, _ in extract(text):
        start, end = span
        arguments = json.loads(text[start + len(tool) : end])
        yield Example(tool, arguments, span, text.count("\n", 0, start) + 1)


def retired_core_member(
    call: Mapping[str, Any], kinds: Iterable[str] | None = None
) -> dict[str, Any] | None:
    """One call's arguments with a retired spelling on a kind served from core
    replaced by the served spelling (``path`` kept first), or ``None``.

    ``call`` is one call's object: ``{"path": ..., ...}``, or the
    ``verb``/``kind``/``args`` entry the skill-eval judge uses, read as
    ``{"path": "<kind>/<verb>", **args}``. ``kinds`` defaults to
    :func:`precis.content.copied_layout_kinds`. The translation is the core
    handler's own ``retired_call``, the one the host's refusal names.
    """
    from precis.content import copied_layout_kinds, registry
    from precis.mcpd.wire import path_parts

    parts = path_parts(call.get("path"))
    served = set(copied_layout_kinds() if kinds is None else kinds)
    if parts is None or parts[0] not in served or parts[0] not in registry.entries():
        return None
    cls = registry.handler_class(parts[0])
    rest = {k: v for k, v in call.items() if k != "path"}
    found = cls.retired_call(parts[1], rest)
    return None if found is None else {"path": call["path"], **found[1]}


def _served_tool(path: Any, default: str) -> str:
    """The tool a call on ``path`` goes through: its legacy verb's tool, or
    ``default`` for an action that is no legacy verb (``calc/eval``) or a
    member without a path."""
    from precis.mcpd.wire import path_parts

    parts = path_parts(path)
    return default if parts is None else TOOL.get(parts[1], default)


def retired_core_calls(
    text: str, kinds: Iterable[str] | None = None
) -> Iterator[tuple[Example, str | DispatchError | None]]:
    """Calls on a kind served from core that use a retired spelling (``extent``,
    ``ring``, an eye-ladder ``view``), each with the served call replacing it.

    The served call goes through the tool its corrected path names (a delete's
    ``comment=<number>`` on an evidence kind becomes a put, so ``create``). A
    batch is judged member by member and keeps every other member as the host
    reads it; its tool is the one every corrected member goes through. When no
    single tool serves them all (a real delete beside a correcting put) the
    call is yielded with ``None``: it needs separate calls, written by hand.

    A batch's ``calls`` is read by the public host's own parser
    (``registry.batch``): a list sent as JSON text, or members sent as JSON
    text, are judged as the host would run them, and a rewrite writes every
    member as an object, so no member keeps a retired spelling inside text. A
    batch the host refuses to read is yielded with the host's
    ``DispatchError``: nothing can be said of its members. Unreadable
    candidates are skipped here; the example checks report them.
    """
    from mcp_dispatch import DispatchError

    from precis.mcpd.calls import render
    from precis.mcpd.host import get_host

    for item in read_examples(text):
        if "calls" in item.arguments:
            try:
                batch = get_host().registry.batch(item.arguments, item.tool)
            except DispatchError as refused:
                yield item, refused
                continue
            # ``calls`` stands alone, so the batch is the whole call
            members = [dict(m) for m in batch.calls] if batch is not None else []
            fixed = [retired_core_member(m, kinds) for m in members]
            if any(f is not None for f in fixed):
                calls = [
                    f if f is not None else m
                    for f, m in zip(fixed, members, strict=True)
                ]
                tools = {_served_tool(c.get("path"), item.tool) for c in calls}
                if len(tools) != 1:
                    yield item, None
                    continue
                yield item, render(tools.pop(), None, calls=calls)
            continue
        one = retired_core_member(item.arguments, kinds)
        if one is not None:
            path = one.pop("path")
            yield item, render(_served_tool(path, item.tool), path, **one)
