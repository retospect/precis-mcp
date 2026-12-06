"""The wrapper parity checks, for a kind package's own tests.

A kind that ships as its own package (``precis-pcb``, ``precis-se``) hands
the server a wrapper class through the ``precis.mcpd_kinds`` entry-point
group. precis-mcp's own ``tests/test_mcpd_wrapper_parity.py`` walks only the
wrappers it ships, so a plugin's wrapper needs the same checks from its own
test suite. This module is that, as one public function::

    from precis.testing.mcpd_wrapper import assert_wrapper_parity

    def test_wrapper_matches_handler():
        assert_wrapper_parity("se", SeWrapper, SeHandler,
                              exclusions_file=HERE / "data" / "exclusions.txt")

What it checks, for one ``kind``, its ``wrapper`` (an ``mcp_dispatch`` plugin)
and its ``handler`` class:

* the wrapper is a ``Plugin`` whose module defines ``KIND``, ``RENAMES`` and
  ``EXCLUDED``, and every verb the handler supports is an action of it (and
  no other);
* every argument a handler verb takes is a documented parameter of the
  action, or sits in ``EXCLUDED`` with a reason of at least
  :data:`MIN_REASON` characters; ``RENAMES`` and the ``Args:`` entries agree;
* ``mode`` and ``view`` are ``Literal`` types only where the handler's spec
  declares those values, and cover them;
* the wrapper module imports nothing from ``precis.handlers``,
  ``precis.store``, ``precis.runtime`` or ``precis.dispatch`` and holds no
  ``TODO(mcpd)`` skeleton text;
* with ``exclusions_file``: its lines for this kind (``kind verb argument
  reason``, ``#`` comments) equal the module's ``EXCLUDED`` entries, so a
  reviewer reads every exclusion as a diff.

Both are public, and stable: :func:`wrapper_parity_problems` returns the
problems as strings, :func:`assert_wrapper_parity` fails with them.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import keyword
import types
import typing
from pathlib import Path
from typing import Any, Literal, get_args, get_origin

__all__ = [
    "ARGS_PREFIX",
    "FORBIDDEN_IMPORTS",
    "MIN_REASON",
    "assert_wrapper_parity",
    "wrapper_parity_problems",
]

#: A parameter named ``args.<key>`` in ``RENAMES`` reaches the handler's ARGS key.
ARGS_PREFIX = "args."
#: Text a generated skeleton leaves behind; an assistant would read it as help.
SKELETON_MARK = "TODO(mcpd)"
#: The shortest reason an ``EXCLUDED`` entry may carry.
MIN_REASON = 20
#: A wrapper only forwards the call; it imports none of these.
FORBIDDEN_IMPORTS = (
    "precis.handlers",
    "precis.store",
    "precis.runtime",
    "precis.dispatch",
)
#: Names that cannot be a parameter of an action, so a RENAMES entry is due.
RESERVED_NAMES = frozenset({"path", "calls", "call", "self", "t", "kind"})


def _type_text(hint: Any) -> str:
    origin = get_origin(hint)
    args = get_args(hint)
    if origin in (types.UnionType, typing.Union):
        return " | ".join(dict.fromkeys(_type_text(item) for item in args))
    if origin is Literal:
        return "Literal[" + ", ".join(repr(item) for item in args) + "]"
    if origin in (dict, list):
        return f"{origin.__name__}[{', '.join(_type_text(item) for item in args)}]"
    if hint is Any:
        return "Any"
    if hint is type(None):
        return "None"
    if hint in (str, bool, int, float, list, dict):
        return str(hint.__name__)
    return "str"


def _parameter_stub(hint: Any) -> str:
    text = _type_text(hint)
    return text if text.endswith("None") else f"{text} | None"


def _literal_values(hint: Any) -> set[Any] | None:
    """The values of a ``Literal`` hint (also inside ``| None``), else None."""
    if get_origin(hint) is Literal:
        return set(get_args(hint))
    found: set[Any] = set()
    for member in get_args(hint):
        values = _literal_values(member)
        if values is not None:
            found |= values
    return found or None


def _table(module: Any, name: str) -> dict[str, dict[str, str]]:
    table = getattr(module, name, None)
    return table if isinstance(table, dict) else {}


def _snapshot_lines(path: Path, kind: str) -> set[tuple[str, str, str, str]]:
    found: set[tuple[str, str, str, str]] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split(None, 3)
        if len(parts) != 4:
            raise AssertionError(
                f"{path}: a line is `kind verb argument reason`; got {line!r}"
            )
        if parts[0] == kind:
            found.add((parts[0], parts[1], parts[2], parts[3].strip()))
    return found


def wrapper_parity_problems(
    kind: str,
    wrapper: type,
    handler: type | None = None,
    *,
    exclusions_file: str | Path | None = None,
) -> list[str]:
    """Every way ``wrapper`` is out of step with ``handler``; ``[]`` when none.

    ``handler`` defaults to the installed handler class of ``kind``.
    """
    import re

    from mcp_dispatch import Plugin
    from mcp_dispatch.registry import Registry

    from precis.content.handler import ContentHandler
    from precis.mcpd import _inventory as inventory

    problems: list[str] = []
    if handler is None:
        handler = inventory.handler_kinds()[kind]
    if not (isinstance(wrapper, type) and issubclass(wrapper, Plugin)):
        return [f"{kind}: {wrapper!r} is not a Plugin"]
    module = importlib.import_module(wrapper.__module__)
    if getattr(module, "KIND", None) != kind:
        problems.append(f"{module.__name__}.KIND must be {kind!r}")
    for table_name in ("RENAMES", "EXCLUDED"):
        if not isinstance(getattr(module, table_name, None), dict):
            problems.append(f"{module.__name__}.{table_name} must be a dict")
    renames_all = _table(module, "RENAMES")
    excluded_all = _table(module, "EXCLUDED")

    package = Registry(builtin_skills=False).register(kind, wrapper)
    want = set(inventory.supported_verbs(handler))
    have = {
        n for n, a in package.actions.items() if a.fn.__module__ == wrapper.__module__
    }
    have |= {"search"} if package.search else set()
    if have != want:
        problems.append(
            f"{kind}: the handler supports {sorted(want)} and the wrapper has "
            f"actions {sorted(have)}. Missing: {sorted(want - have)}; extra: "
            f"{sorted(have - want)}"
        )

    missing_re = re.compile(r": missing (\S+) \(")
    for verb in sorted(want & have):
        action = package.search if verb == "search" else package.actions.get(verb)
        if action is None:
            continue
        needed = inventory.argument_set(handler, verb)
        renames = dict(renames_all.get(verb, {}))
        for name, target in renames.items():
            if target.startswith(ARGS_PREFIX) and not (
                target in needed and needed[target].source == "args"
            ):
                problems.append(
                    f"{kind}/{verb}: RENAMES sends {name!r} to {target!r}, but "
                    f"`{target.removeprefix(ARGS_PREFIX)}` is not a key of the "
                    "handler's ARGS that collides with a core parameter of this verb"
                )
        excluded = excluded_all.get(verb, {})
        for argument, reason in excluded.items():
            if argument not in needed:
                problems.append(
                    f"{kind}/{verb}: EXCLUDED names {argument!r}, which the "
                    f"handler does not take (it takes {sorted(needed)})"
                )
            if len(reason.strip()) < MIN_REASON:
                problems.append(
                    f"{kind}/{verb}: the exclusion of {argument!r} needs a "
                    f"reason of at least {MIN_REASON} characters"
                )
        inverse = {key: name for name, key in renames.items()}
        for line in inventory.argument_differences(
            handler,
            verb,
            [p.name for p in action.params],
            list(action.doc.args),
            renames,
            excluded,
        ):
            match = missing_re.search(line)
            if match is None:
                problems.append(
                    f"{line}. Fix the parameters, `Args:` entries, RENAMES or EXCLUDED"
                )
                continue
            key = match.group(1)
            name = inverse.get(key, key)
            stub = f"{name}: {_parameter_stub(needed[key].annotation)} = None"
            note = ""
            if name in RESERVED_NAMES or keyword.iskeyword(name):
                note = f"; `{name}` cannot be a parameter name: give it one in RENAMES"
            problems.append(
                f"{kind}/{verb}: the handler takes `{key}` and the wrapper does "
                f"not expose it; add the keyword-only parameter `{stub}` and its "
                f"`Args:` entry (or an EXCLUDED entry with a reason){note}"
            )

        names = {p.name for p in action.params}
        facts = inventory.kind_spec_facts(handler)
        hints = typing.get_type_hints(action.fn, include_extras=True)
        if issubclass(handler, ContentHandler):
            for name, choices in handler.door_choices(verb).items():
                # Search normalizes whitespace and case, so a Literal would
                # incorrectly reject accepted spellings such as " WORDS ".
                literal = _literal_values(hints[name])
                if verb == "search" and name == "mode":
                    if literal is not None:
                        problems.append(
                            f"{kind}/search: mode must allow normalized spellings"
                        )
                elif literal != set(choices):
                    problems.append(
                        f"{kind}/{verb}: {name} must cover exactly {choices}"
                    )
            continue
        if "mode" in names and verb in ("put", "edit"):
            spec_modes = set(facts.modes if verb == "put" else facts.edit_modes)
            literal = _literal_values(hints["mode"])
            if spec_modes and not (literal is not None and spec_modes <= literal):
                problems.append(
                    f"{kind}/{verb}: `mode` must be a Literal covering the "
                    f"handler's modes {sorted(spec_modes)}"
                )
            if not spec_modes and literal is not None:
                problems.append(
                    f"{kind}/{verb}: the handler declares no modes, so `mode` "
                    "is a plain `str | None` here, not a Literal"
                )
        if "view" in names:
            literal = _literal_values(hints["view"])
            if literal is not None:
                known = set(facts.views) | set(facts.accepted_views)
                if verb == "get" and not known <= literal:
                    problems.append(
                        f"{kind}/get: `view` is a Literal that lacks "
                        f"{sorted(known - literal)}, which the handler accepts"
                    )
                if verb != "get" and known and not literal <= known:
                    problems.append(
                        f"{kind}/{verb}: `view` has values "
                        f"{sorted(literal - known)} the handler's views do not include"
                    )

    source_file = inspect.getsourcefile(wrapper)
    if source_file is not None:
        text = Path(source_file).read_text(encoding="utf-8")
        tree = ast.parse(text, filename=source_file)
        bad: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                modules = [node.module or ""]
            else:
                continue
            bad += [
                m
                for m in modules
                if any(m == f or m.startswith(f + ".") for f in FORBIDDEN_IMPORTS)
            ]
        if bad:
            problems.append(
                f"{source_file} imports {bad}: a wrapper only forwards the call"
            )
        left = [
            n for n, line in enumerate(text.splitlines(), 1) if SKELETON_MARK in line
        ]
        if left:
            problems.append(f"{source_file} still has {SKELETON_MARK} on lines {left}")

    if exclusions_file is not None:
        declared = {
            (kind, verb, argument, reason.strip())
            for verb, entries in excluded_all.items()
            for argument, reason in entries.items()
        }
        snapshot = _snapshot_lines(Path(exclusions_file), kind)
        if declared != snapshot:
            problems.append(
                f"EXCLUDED of {module.__name__} and {exclusions_file} differ. In "
                f"the module only (add a line): {sorted(declared - snapshot)}. In "
                f"the file only (stale): {sorted(snapshot - declared)}"
            )
    return problems


def assert_wrapper_parity(
    kind: str,
    wrapper: type,
    handler: type | None = None,
    *,
    exclusions_file: str | Path | None = None,
) -> None:
    """Fail, listing every problem :func:`wrapper_parity_problems` found."""
    problems = wrapper_parity_problems(
        kind, wrapper, handler, exclusions_file=exclusions_file
    )
    if problems:
        raise AssertionError(
            f"MCP wrapper for kind {kind!r} out of step with its handler:\n- "
            + "\n- ".join(problems)
        )
