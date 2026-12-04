"""Support for the MCP wrapper tests: ``DryCall``, the wrapper registry, the inventory.

``DryCall`` stands in for the host's call (``call.verb``) so that every
wrapper can be checked, and every ``Example:`` run, without the host and
without a database. It refuses what the handler would refuse (a key the kind's
verb does not take) and applies the host's routing rule for flat keys, so a
wrong rename, a wrong key in an ``Example:`` or a parameter the handler does
not know shows up here, in the batch's own gate.

The inventory (which kinds and arguments the handlers have) is
``precis.mcpd._inventory``, which the generator uses too.
"""

from __future__ import annotations

import importlib
import types
import typing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, get_args, get_origin
from unittest import mock

from mcp_dispatch import Plugin, Tool
from mcp_dispatch.tags import standard_tools

from precis.mcpd import _inventory as inventory
from precis.runtime.dispatch import _handler_accepted_kwargs

ROOT = Path(__file__).resolve().parents[1]
KINDS_DIR = ROOT / "src" / "precis" / "mcpd" / "kinds"

#: the host's four tools; ``search`` is the library's own and is always there.
#: Test-local until the host (track T1) defines the real list.
PRECIS_TOOLS: tuple[Tool, ...] = tuple(t for t in standard_tools() if t.name != "share")


# ── the wrappers under test ───────────────────────────────────────────────────


def wrapper_kinds() -> tuple[dict[str, type[Plugin]], bool]:
    """The wrappers by kind, and whether that is the host's full list.

    ``precis.mcpd.kinds.KINDS`` once the skeleton slice has generated it;
    before that only the exemplar, and the second value is False so that the
    tests which compare against every handler kind skip themselves."""
    package = importlib.import_module("precis.mcpd.kinds")
    kinds = getattr(package, "KINDS", None)
    if kinds is not None:
        return dict(kinds), True
    machine = importlib.import_module("precis.mcpd.kinds.machine")
    return {"machine": machine.Machine}, False


# ── DryCall ───────────────────────────────────────────────────────────────────


def route(cls: Any, verb: str, flat: dict[str, Any]) -> tuple[dict, dict]:
    """Split flat keys into top-level parameters and ``args`` entries, as the
    host does: by T1's ``mcp_slim.fold_call``, the one place the rule lives.

    ``fold_call`` asks the live hub which parameters a kind's handler declares;
    here that answer is the dispatcher's accepted kwargs of the handler class,
    so no runtime is needed. A key given inside an explicit ``args`` dict stays
    there."""
    from precis.tools import mcp_slim

    accepted = frozenset(_handler_accepted_kwargs(cls, verb))
    with mock.patch.object(mcp_slim, "_handler_top_level", lambda v, k: accepted):
        folded = mcp_slim.fold_call(verb, cls.spec.kind, flat, refuse=False)
    call = dict(folded.call)
    call.pop("kind", None)
    args = dict(call.pop("args", None) or {})
    return call, args


@dataclass
class Routed:
    verb: str
    kind: str
    top: dict[str, Any]
    args: dict[str, Any]


@dataclass
class DryCall:
    """What ``integrity(..., call=...)`` hands to every action: it records the
    routed call and answers "ok", or raises when the handler would refuse a key.

    ``verb`` is positional-only for ``verb`` and ``kind``, as the host's is, so
    that a flat key may itself be called ``kind``."""

    calls: list[Routed] = field(default_factory=list)

    def verb(self, verb: str, kind: str, /, **flat: Any) -> str:
        cls = inventory.handler_kinds()[kind]
        if kind in inventory.STATIC_BASES and verb not in inventory.VERBS:
            # an action of the precis-static base (random/slug, chem/mol): the
            # package's own tests cover it
            return "ok"
        needed = inventory.argument_set(cls, verb)
        # an explicit `args` dict (a RENAMES target `args.<key>`) carries
        # handler keys of its own, which must be real arguments too
        explicit = dict(flat.get("args") or {})
        keys = (set(flat) - {"args"}) | set(explicit)
        unknown = sorted(keys - set(needed))
        if unknown:
            raise AssertionError(
                f"{kind}/{verb}: the handler takes no argument {unknown}; "
                f"it takes {sorted(needed)}. A wrapper that sends one of these "
                "names is wrong, or its RENAMES entry is."
            )
        top, args = route(cls, verb, dict(flat))
        # what the dispatcher then accepts: a top-level key is a parameter the
        # handler declares (or a key the runtime consumes: `extent`, the
        # inventory's RUNTIME_KEYS, read at either level); an `args` key is an
        # ARGS key, a declared parameter or a runtime key
        accepted = set(_handler_accepted_kwargs(cls, verb))
        runtime = set(inventory.VERB_LEVEL.get(verb, ())) | set(
            inventory.runtime_keys(cls, verb)
        )
        declared = set(cls.ARGS_KEYS.get(verb, ())) | accepted | runtime
        stray = sorted(k for k in top if k not in accepted and k not in runtime)
        if stray:
            raise AssertionError(
                f"{kind}/{verb}: {stray} would go top-level, but the handler reads "
                "it from `args`. The wrapper parameter's flat name collides with a "
                "parameter of the verb: give it a RENAMES entry with the target "
                "`args.<key>`."
            )
        lost = sorted(k for k in args if k not in declared)
        if lost:
            raise AssertionError(
                f"{kind}/{verb}: {lost} would go into `args`, which the handler "
                f"does not read there (it reads {sorted(declared)})."
            )
        self.calls.append(Routed(verb, kind, top, args))
        return "ok"


# ── text of a handler type, for the stub the parity test prints ───────────────


def type_text(hint: Any) -> str:
    """A handler annotation spelled as a wrapper parameter would write it."""
    origin = get_origin(hint)
    args = get_args(hint)
    if origin in (types.UnionType, typing.Union):
        return " | ".join(dict.fromkeys(type_text(item) for item in args))
    if origin is Literal:
        return "Literal[" + ", ".join(repr(item) for item in args) + "]"
    if origin in (dict, list):
        return f"{origin.__name__}[{', '.join(type_text(item) for item in args)}]"
    if hint is Any:
        return "Any"
    if hint is type(None):
        return "None"
    if hint in (str, bool, int, float, list, dict):
        return str(hint.__name__)
    return "str"


def parameter_stub(hint: Any) -> str:
    """``str | None``: the type of a wrapper parameter for a handler type."""
    text = type_text(hint)
    return text if text.endswith("None") else f"{text} | None"


def relative(path: str | Path) -> str:
    """A path in the repository, as the failure messages print it."""
    text = str(path)
    file_part, sep, line = text.partition(":")
    try:
        shown = str(Path(file_part).resolve().relative_to(ROOT))
    except ValueError:
        shown = file_part
    return shown + sep + line
