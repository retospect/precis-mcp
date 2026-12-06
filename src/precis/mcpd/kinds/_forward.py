"""What every wrapper action ends with: hand the call to the host."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# the names an action's own frame holds that are not arguments
_FRAME = frozenset({"self", "call"})

#: a RENAMES target written ``args.<key>`` is a handler key that must travel
#: inside ``args``: its flat name would collide with a parameter of the verb
ARGS_PREFIX = "args."


def forward_content(call: Any, verb: str, kind: str, values: Mapping[str, Any]) -> str:
    """Forward Content names exactly, preserving explicit null (mark=null).

    The host records the bound names before Python fills defaults. Legacy
    wrappers keep their existing None omission and renames through forward.
    """
    supplied = call.supplied
    params = {
        name: value
        for name, value in values.items()
        if name not in _FRAME and (supplied is None or name in supplied)
    }
    return str(call.verb(verb, kind, **params))


def forward(
    call: Any,
    verb: str,
    kind: str,
    values: Mapping[str, Any],
    renames: Mapping[str, str] | None = None,
) -> str:
    """Run one verb of one kind through the host. ``values`` is the action's
    ``locals()`` taken as its first statement; unset (None) arguments are left
    out, a renamed argument goes under the handler's own key.

    ``renames`` maps a wrapper argument to the key the handler reads. A target
    written ``args.<key>`` goes into an explicit ``args`` dict handed to the
    host; every other key is flat, and where a flat key belongs (top level or
    ``args``) is the host's decision in ``call.verb``, never made here."""
    rename = renames or {}
    params: dict[str, Any] = {}
    nested: dict[str, Any] = {}
    for name, value in values.items():
        if name in _FRAME or value is None:
            continue
        target = rename.get(name, name)
        if target.startswith(ARGS_PREFIX):
            nested[target[len(ARGS_PREFIX) :]] = value
        else:
            params[target] = value
    if nested:
        params["args"] = nested
    return str(call.verb(verb, kind, **params))
