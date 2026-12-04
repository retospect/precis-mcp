"""The one call renderer (C4) and its inverses.

A call is written ``<tool> <json>``: the tool name, one space, one JSON
object. ``path`` comes first when given (``search`` has none), then the
arguments in the order given::

    get {"path": "memory/get", "id": "me1"}
    search {"q": "ligand", "t": "paper"}

``render`` builds that text (it lives in :mod:`precis.utils.callform`, which
the geom wheel ships, and is re-exported here), ``parse`` reads one call back,
``extract`` finds calls inside a longer text (a hint footer, a markdown line).
The reading is :mod:`mcp_dispatch.calltext`'s; this module splits ``path`` off
the arguments, as precis's callers want it, and refuses a ``path`` that is not
a string.
"""

from __future__ import annotations

from typing import Any

from mcp_dispatch import calltext

from precis.utils.callform import render as render

#: The tools of the call form; ``extract`` looks for these unless told otherwise.
TOOLS = ("get", "search", "create", "destroy")


def _split(arguments: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    params = dict(arguments)
    path = params.pop("path", None)
    if path is not None and not isinstance(path, str):
        raise ValueError('a call\'s "path" is a string')
    return path, params


def parse(text: str) -> tuple[str, str | None, dict[str, Any]]:
    """The inverse of :func:`render`: ``(tool, path, params)``.

    ``path`` is ``None`` when the call has none. Any lower-case tool name is
    read. Raises ``ValueError`` when ``text`` is not exactly one call.
    """
    tool, arguments = calltext.parse(text, tools=None)
    path, params = _split(arguments)
    return tool, path, params


def extract(
    text: str, tools: tuple[str, ...] | None = TOOLS
) -> list[tuple[tuple[int, int], str, str | None, dict[str, Any]]]:
    """Every call inside ``text``: ``((start, end), tool, path, params)``.

    ``text[start:end]`` is the call as written (tool name through the closing
    brace). Only ``tools`` are looked for; ``None`` accepts any lower-case
    name. A candidate whose JSON does not parse (``NaN`` and ``Infinity``
    included) or whose ``path`` is not a string is skipped, and the text inside
    a skipped candidate is searched again; text inside a call already found is
    not.
    """
    found: list[tuple[tuple[int, int], str, str | None, dict[str, Any]]] = []
    _collect(text, tools, 0, found)
    return found


def _collect(
    text: str,
    tools: tuple[str, ...] | None,
    offset: int,
    found: list[tuple[tuple[int, int], str, str | None, dict[str, Any]]],
) -> None:
    for call in calltext.find(text, tools, skip_broken=True):
        try:
            path, params = _split(call.arguments)
        except ValueError:
            brace = call.start + len(call.tool) + 1
            _collect(text[brace : call.end], tools, offset + brace, found)
            continue
        span = (offset + call.start, offset + call.end)
        found.append((span, call.tool, path, params))
