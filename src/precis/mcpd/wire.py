"""The wire adapter: a call in the mcp-dispatch form, as the legacy verb call.

precis's scope checks (personal and OAuth tokens, capability tokens, slice
grants) are written in terms of the seven legacy verbs and their payload:
``(verb, {"kind": ..., "id": ..., "args": {...}})``. The new interface has
four tools (``get search create destroy``); a call is one JSON object whose
``path`` is ``<kind>/<verb>`` and whose other keys are flat arguments.

``to_legacy`` turns one new-form call into the legacy ``(verb, payload)`` the
gates already judge, using the same fold that executes the call
(:func:`precis.tools.mcp_slim.fold_call`), so a gate judges what runs.
``to_wire`` is the inverse for in-repo clients. Both fail closed: anything
that cannot be judged is a :class:`Refusal`, which the gates see as the verb
``""`` and refuse.

Pure: no ``mcp_dispatch`` and no ``precis.server`` import.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from precis.tools.mcp_slim import fold_call

LEGACY_VERBS = ("get", "search", "put", "edit", "delete", "tag", "link")

#: The legacy verbs each tool stands for.
TOOL_VERBS: dict[str, tuple[str, ...]] = {
    "get": ("get",),
    "search": ("search",),
    "create": ("put", "edit", "tag", "link"),
    "destroy": ("delete",),
}

#: The verb an action that is not a legacy verb name (``calc/eval``) is
#: judged as, per tool.
TOOL_DEFAULT_VERB: dict[str, str] = {
    "get": "get",
    "search": "search",
    "create": "put",
    "destroy": "delete",
}

#: A package or action name: no whitespace, no ``?``, ``*``, ``,`` or ``/``.
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


#: A call split into its legacy ``(verb, kind, flat arguments)``, before the
#: arguments are folded into the full verb's keyword form.
Routed = tuple[str, str | None, dict[str, Any]]


@dataclass(frozen=True)
class Refusal:
    """A call the adapter cannot judge; every gate refuses it."""

    reason: str


def path_parts(path: object) -> tuple[str, str] | None:
    """``"pkg/action"`` strictly as ``(pkg, action)``, else ``None``."""
    if not isinstance(path, str):
        return None
    parts = path.split("/")
    if len(parts) != 2 or not all(_NAME.fullmatch(p) for p in parts):
        return None
    return parts[0], parts[1]


def _help(path: str) -> Routed | Refusal:
    """A help path (the caller stripped the trailing ``?``): judged as a read.

    ``<pkg>/?``, ``<pkg>/<action>?`` and ``<pkg>?`` read ``{"kind": pkg}``;
    ``?`` and ``search?`` read nothing in particular.
    """
    if path in ("", "search"):
        return "get", None, {}
    pkg, sep, action = path.partition("/")
    if not _NAME.fullmatch(pkg) or (sep and action and not _NAME.fullmatch(action)):
        return Refusal(f"help for {path + '?'!r} is not a package or action")
    return "get", pkg, {}


def legacy_payload(kind: str | None, call: Mapping[str, Any]) -> dict[str, Any]:
    """The legacy payload for ``kind`` and a folded ``call``: ``kind`` first,
    then the folded keys. Pure.

    :func:`to_legacy` folds with :func:`precis.tools.mcp_slim.fold_call`
    (``refuse=False``), whose handler lookup boots the runtime when none is
    up. A CLI that must bind its store first folds itself and builds the
    payload with this.
    """
    payload: dict[str, Any] = {} if kind is None else {"kind": kind}
    payload.update(call)
    return payload


def to_legacy(
    tool: str, arguments: Mapping[str, Any]
) -> tuple[str, dict[str, Any]] | Refusal:
    """One new-form call as the legacy ``(verb, payload)``.

    The payload has no ``path`` key and no defaults added (the whole-payload
    comparisons of ``whoami``, ``key_memory`` and the personal gate need the
    call as written). Never raises on malformed input.
    """
    routed = route_call(tool, arguments)
    if isinstance(routed, Refusal):
        return routed
    verb, kind, rest = routed
    return verb, legacy_payload(kind, fold_call(verb, kind, rest, refuse=False).call)


def route_call(tool: str, arguments: Mapping[str, Any]) -> Routed | Refusal:
    """One new-form call as ``(verb, kind, flat arguments)``, unfolded.

    The routing half of :func:`to_legacy`, with the same refusals. It does not
    fold the arguments, so it never looks a handler up: a reader of call text
    (``utils.skill_scope``, which runs in the CLI too) uses it to learn the
    verb, the kind and the argument names without booting the runtime.
    """
    if not isinstance(tool, str) or tool not in TOOL_VERBS:
        return Refusal(f"unknown tool {tool!r}")
    if not isinstance(arguments, Mapping):
        return Refusal("a call is a JSON object")
    if "calls" in arguments:
        return Refusal('"calls" is not a call: parse the batch first')
    rest = dict(arguments)
    if any(not isinstance(k, str) for k in rest):
        return Refusal("argument names are strings")
    if not isinstance(rest.get("args", {}), Mapping | None):
        return Refusal('"args" is an object')
    path = rest.pop("path", None)
    if tool == "search":
        return _search(path, rest)
    if not isinstance(path, str) or not path.strip():
        return Refusal('a call needs a "path": "<package>/<action>"')
    path = path.strip()
    if path.endswith("?"):
        return _help(path[:-1])
    parts = path_parts(path)
    if parts is None:
        return Refusal(f'a path is "<package>/<action>", not {path!r}')
    kind, action = parts
    if action in TOOL_VERBS[tool]:
        verb = action
    elif action in LEGACY_VERBS:
        return Refusal(f"{path} does not go through the `{tool}` tool")
    else:
        verb = TOOL_DEFAULT_VERB[tool]
    return verb, kind, rest


def _search(path: Any, rest: dict[str, Any]) -> Routed | Refusal:
    if path is not None:
        if isinstance(path, str) and path.strip().endswith("?"):
            return _help(path.strip()[:-1])
        return Refusal("the search tool takes no path")
    kind = rest.pop("t", None)
    if kind is not None:
        if not isinstance(kind, str) or not kind.strip():
            return Refusal('"t" is a kind name')
        kind = kind.strip()
    return "search", kind, rest


def to_wire(
    verb: str, kwargs: Mapping[str, Any]
) -> tuple[str, dict[str, Any]] | Refusal:
    """The inverse of :func:`to_legacy`, for in-repo clients.

    ``put edit tag link`` go to ``create`` with ``path="<kind>/<verb>"``,
    ``delete`` to ``destroy``, ``get`` to ``get``, and ``search`` with a kind to
    ``search`` with ``t``. ``args`` entries become flat keys; ``None`` values
    are dropped. Refuses (``Refusal``) where it would have to guess: a verb
    that is not one of the seven, a missing or unusable ``kind``, a lifted key
    named ``path``, ``calls``, ``kind`` (or ``t`` on search), or a key given
    both flat and inside ``args``. Renames are the translator's, not this
    function's.
    """
    if not isinstance(verb, str) or verb not in LEGACY_VERBS:
        return Refusal(f"unknown verb {verb!r}")
    if not isinstance(kwargs, Mapping):
        return Refusal("a call is a mapping")
    extra = kwargs.get("args")
    if extra is not None and not isinstance(extra, Mapping):
        return Refusal('"args" is an object')
    flat = {
        k: v for k, v in kwargs.items() if k not in ("kind", "args") and v is not None
    }
    lifted = {k: v for k, v in (extra or {}).items() if v is not None}
    reserved = {"path", "calls", "kind"} | ({"t"} if verb == "search" else set())
    bad = sorted((set(flat) | set(lifted)) & reserved)
    if bad:
        return Refusal(f"{bad[0]!r} is reserved in the call form")
    both = sorted(set(flat) & set(lifted))
    if both:
        return Refusal(f"{both[0]!r} is given both flat and inside args")
    kind = kwargs.get("kind")
    body = {**flat, **lifted}
    if verb == "search":
        if kind is None:
            return "search", body
        if not isinstance(kind, str) or not kind.strip():
            return Refusal("kind is a kind name")
        return "search", {"t": kind.strip(), **body}
    if not isinstance(kind, str) or path_parts(f"{kind}/{verb}") is None:
        return Refusal(f"{verb} needs one kind, got {kind!r}")
    tool = next(t for t, verbs in TOOL_VERBS.items() if verb in verbs)
    return tool, {"path": f"{kind}/{verb}", **body}
