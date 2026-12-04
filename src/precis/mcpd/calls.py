"""The one call renderer (C4) and its inverses.

A call is written ``<tool> <json>``: the tool name, one space, one JSON
object. ``path`` comes first when given (``search`` has none), then the
arguments in the order given::

    get {"path": "memory/get", "id": "me1"}
    search {"q": "ligand", "t": "paper"}

``render`` builds that text (it lives in :mod:`precis.utils.callform`, which
the geom wheel ships, and is re-exported here), ``parse`` reads one call back,
``extract`` finds calls inside a longer text (a hint footer, a markdown line).
Pure: the standard library only.
"""

from __future__ import annotations

import json
import re
from typing import Any

from precis.utils.callform import render as render

#: The tools of the call form; ``extract`` looks for these unless told otherwise.
TOOLS = ("get", "search", "create", "destroy")

_TOOL = r"[a-z][a-z0-9_-]*"
_CALL = re.compile(rf"^\s*({_TOOL}) (\{{.*\}})\s*$", re.DOTALL)
#: A tool name directly followed by one space and ``{``, not the tail of a
#: longer word or path (``forget {``, ``memory/get {``).
_START = re.compile(rf"(?<![\w./-])({_TOOL}) (?=\{{)")
_DECODER = json.JSONDecoder()


def _split(obj: Any) -> tuple[str | None, dict[str, Any]]:
    if not isinstance(obj, dict):
        raise ValueError("a call's arguments are a JSON object")
    params = dict(obj)
    path = params.pop("path", None)
    if path is not None and not isinstance(path, str):
        raise ValueError('a call\'s "path" is a string')
    return path, params


def parse(text: str) -> tuple[str, str | None, dict[str, Any]]:
    """The inverse of :func:`render`: ``(tool, path, params)``.

    ``path`` is ``None`` when the call has none. Raises ``ValueError`` when
    ``text`` is not exactly one call.
    """
    found = _CALL.match(text)
    if found is None:
        raise ValueError(f"not a call: {text[:60]!r}")
    try:
        obj = json.loads(found.group(2))
    except ValueError as exc:
        raise ValueError(f"the arguments are not JSON: {exc}") from exc
    path, params = _split(obj)
    return found.group(1), path, params


def extract(
    text: str, tools: tuple[str, ...] | None = TOOLS
) -> list[tuple[tuple[int, int], str, str | None, dict[str, Any]]]:
    """Every call inside ``text``: ``((start, end), tool, path, params)``.

    ``text[start:end]`` is the call as written (tool name through the closing
    brace). Only ``tools`` are looked for; ``None`` accepts any lower-case
    name. A candidate whose JSON does not parse is skipped, as is text inside
    a call already found.
    """
    found: list[tuple[tuple[int, int], str, str | None, dict[str, Any]]] = []
    pos = 0
    while True:
        start = _START.search(text, pos)
        if start is None:
            return found
        tool = start.group(1)
        brace = start.end()
        pos = brace
        if tools is not None and tool not in tools:
            continue
        try:
            obj, end = _DECODER.raw_decode(text, brace)
            path, params = _split(obj)
        except ValueError:
            continue
        found.append(((start.start(), end), tool, path, params))
        pos = end
