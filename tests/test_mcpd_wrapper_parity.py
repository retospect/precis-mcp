"""The MCP wrappers stay in step with the handlers (no database).

Every handler kind has a wrapper in ``src/precis/mcpd/kinds/``, every verb a
kind supports is an action of it, and every argument a handler takes (its
parameters, its ``ARGS`` keys, ``extent`` on get) is a documented parameter of
that action or sits in the module's ``EXCLUDED`` with a reason. A failure
prints the stub to paste. Select one kind with ``-k <kind>``.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import keyword
import re
import typing
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import Any, Literal, get_args, get_origin

import pytest
from mcp_dispatch import Plugin
from mcp_dispatch.registry import Action, Package, Registry

from precis.mcpd.kinds._forward import ARGS_PREFIX
from tests._mcpd_drycall import (
    KINDS_DIR,
    ROOT,
    inventory,
    parameter_stub,
    relative,
    wrapper_kinds,
)

#: A wrapper that still holds generator text (``TODO(mcpd)``) fails: an
#: assistant reads that text as help. False only while a batch of new
#: skeletons is being written, never on main.
ENFORCE_NO_SKELETON_TEXT = True

SKELETON_MARK = "TODO(mcpd)"
EXCLUSIONS_FILE = ROOT / "tests" / "data" / "mcpd_wrapper_exclusions.txt"
MIN_REASON = 20
FORBIDDEN_IMPORTS = (
    "precis.handlers",
    "precis.store",
    "precis.runtime",
    "precis.dispatch",
)
#: names that cannot be a parameter of an action, so a RENAMES entry is due
RESERVED_NAMES = frozenset({"path", "calls", "call", "self", "t", "kind"})

KINDS, KINDS_COMPLETE = wrapper_kinds()
HANDLERS = inventory.handler_kinds()


def _verbs(kind: str) -> tuple[str, ...]:
    return tuple(inventory.supported_verbs(HANDLERS[kind]))


KIND_VERBS = [(kind, verb) for kind in sorted(KINDS) for verb in _verbs(kind)]
KIND_VERB_IDS = [f"{kind}-{verb}" for kind, verb in KIND_VERBS]


@cache
def _package(kind: str) -> Package:
    """The wrapper as the library reflects it: its actions and its search."""
    registry = Registry(builtin_skills=False)
    return registry.register(kind, KINDS[kind])


def _action(kind: str, verb: str) -> Action | None:
    package = _package(kind)
    return package.search if verb == "search" else package.actions.get(verb)


def _module(kind: str) -> Any:
    return importlib.import_module(KINDS[kind].__module__)


def _table(kind: str, name: str) -> dict[str, dict[str, str]]:
    module = _module(kind)
    assert hasattr(module, name), (
        f"{module.__name__} has no {name}: every wrapper module defines KIND, "
        "RENAMES and EXCLUDED (see src/precis/mcpd/kinds/machine.py)"
    )
    table = getattr(module, name)
    assert isinstance(table, dict), f"{module.__name__}.{name} must be a dict"
    return table


def _out_of_step(kind: str, verb: str, name: str, detail: str, fix: str) -> str:
    cls = KINDS[kind]
    where = relative(_source(cls) or cls.__module__)
    return (
        f"MCP wrapper out of step: kind {kind!r}, verb {verb!r}: {detail}\n"
        f"Fix, in {where}, class {cls.__name__}, action {verb}:\n{fix}\n"
        "If it must NOT be reachable by an assistant, add it to EXCLUDED in that "
        f"file with a\nreason AND add the line `{kind} {verb} {name} <reason>` to "
        "tests/data/mcpd_wrapper_exclusions.txt; a reviewer reads that diff.\n"
        "New verb or kind (no wrapper, or a verb with no action): run\n"
        "`uv run python scripts/gen_mcpd_wrappers.py --kind <kind>` for a skeleton.\n"
        "Then: scripts/test tests/test_mcpd_wrapper_parity.py "
        f"tests/test_mcpd_check.py -k {kind}"
    )


def _source(cls: type) -> str | None:
    return inspect.getsourcefile(cls)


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


def _hint(action: Action, name: str) -> Any:
    return typing.get_type_hints(action.fn, include_extras=True)[name]


# ── 1 and 2: kinds and verbs ──────────────────────────────────────────────────


def test_every_handler_kind_has_a_wrapper() -> None:
    if not KINDS_COMPLETE:
        pytest.skip("precis.mcpd.kinds.KINDS is not generated yet (slice S2.2)")
    expected = set(inventory.wrapper_handlers())
    missing = sorted(expected - set(KINDS))
    stale = sorted(set(KINDS) - expected)
    assert not missing and not stale, (
        f"MCP wrappers out of step with the handlers. Kinds with a handler and "
        f"no wrapper in KINDS: {missing}. Wrappers for a kind that has no "
        f"handler or is served by precis-static: {stale}. New kind: "
        "`uv run python scripts/gen_mcpd_wrappers.py --kind <kind>`."
    )


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_wrapper_verbs_are_the_handlers_verbs(kind: str) -> None:
    package = _package(kind)
    # actions a precis-static base class brings (random/slug, chem/mol) are not
    # the handler's verbs; the wrapper's own are defined in its module
    own = KINDS[kind].__module__
    have = {n for n, a in package.actions.items() if a.fn.__module__ == own}
    have |= {"search"} if package.search else set()
    want = set(_verbs(kind))
    assert have == want, (
        f"MCP wrapper out of step: kind {kind!r}: the handler supports "
        f"{sorted(want)} and the wrapper has actions {sorted(have)}. Missing: "
        f"{sorted(want - have)}; extra: {sorted(have - want)}. Add or remove "
        f"the action (the search method is named `search` and carries "
        f"@searches); a new verb: `uv run python scripts/gen_mcpd_wrappers.py "
        f"--kind {kind}`."
    )


# ── 3: every handler argument is exposed or excluded ──────────────────────────


_MISSING = re.compile(r": missing (\S+) \(")


@pytest.mark.parametrize(("kind", "verb"), KIND_VERBS, ids=KIND_VERB_IDS)
def test_every_handler_argument_is_exposed_or_excluded(kind: str, verb: str) -> None:
    action = _action(kind, verb)
    assert action is not None, f"kind {kind!r} has no action for verb {verb!r}"
    needed = inventory.argument_set(HANDLERS[kind], verb)
    table = _table(kind, "RENAMES").get(verb, {})
    # a target `args.<key>` names the handler's ARGS key `<key>` where the
    # verb has a core parameter of the same name; the inventory lists it
    # under the qualified target, beside the core parameter
    renames = dict(table)
    for name, target in table.items():
        if target.startswith(ARGS_PREFIX):
            key = target.removeprefix(ARGS_PREFIX)
            assert target in needed and needed[target].source == "args", (
                f"{kind}/{verb}: RENAMES sends {name!r} to {target!r}, but "
                f"`{key}` is not a key of the handler's ARGS that collides with "
                "a core parameter of this verb; `args.<key>` is only for those"
            )
    excluded = _table(kind, "EXCLUDED").get(verb, {})
    found = inventory.argument_differences(
        HANDLERS[kind],
        verb,
        [p.name for p in action.params],
        list(action.doc.args),
        renames,
        excluded,
    )
    if not found:
        return
    inverse = {key: name for name, key in renames.items()}
    parts = []
    for line in found:
        match = _MISSING.search(line)
        if match is None:
            parts.append(
                f"MCP wrapper out of step: {line}. Fix the parameters, `Args:` "
                "entries, RENAMES (wrapper name -> the key the handler reads) "
                "or EXCLUDED of this wrapper."
            )
            continue
        key = match.group(1)
        name = inverse.get(key, key)
        stub = f"{name}: {parameter_stub(needed[key].annotation)} = None"
        steps = [
            f"  1. add the keyword-only parameter `{stub}` (the handler's type)",
            "  2. add its `Args:` entry in the same position, with a description "
            'and `e.g. "<value>"`',
            "  Stub to paste:",
            f'      {name}: {SKELETON_MARK} what it does, e.g. "<value>".',
            "  Nothing else: forward() passes it on.",
        ]
        if name in RESERVED_NAMES or keyword.iskeyword(name):
            steps.append(
                f"  `{name}` cannot be a parameter name: give it a name in "
                "RENAMES (src/precis/mcpd/renames.py), e.g. a trailing underscore."
            )
        parts.append(
            _out_of_step(
                kind,
                verb,
                key,
                f"the handler takes `{key}` ({relative(needed[key].location)}) and "
                "the wrapper does not expose it.",
                "\n".join(steps),
            )
        )
    pytest.fail("\n\n".join(parts), pytrace=False)


# ── 4: the exclusions are reviewed ────────────────────────────────────────────


def _snapshot() -> set[tuple[str, str, str, str]]:
    found = set()
    for line in EXCLUSIONS_FILE.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split(None, 3)
        assert len(parts) == 4, (
            f"{relative(EXCLUSIONS_FILE)}: a line is `kind verb argument reason`; "
            f"got {line!r}"
        )
        found.add((parts[0], parts[1], parts[2], parts[3].strip()))
    return found


def _declared() -> Iterator[tuple[str, str, str, str]]:
    for kind in sorted(KINDS):
        for verb, entries in _table(kind, "EXCLUDED").items():
            for argument, reason in entries.items():
                yield kind, verb, argument, reason


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_exclusions_name_real_arguments_with_a_reason(kind: str) -> None:
    module = _module(kind)
    assert getattr(module, "KIND", None) == kind, (
        f"{module.__name__}.KIND must be {kind!r}"
    )
    _table(kind, "RENAMES")
    for verb, entries in _table(kind, "EXCLUDED").items():
        needed = inventory.argument_set(HANDLERS[kind], verb)
        for argument, reason in entries.items():
            assert argument in needed, (
                f"{kind}/{verb}: EXCLUDED names {argument!r}, which the handler "
                f"does not take (it takes {sorted(needed)})"
            )
            assert len(reason.strip()) >= MIN_REASON, (
                f"{kind}/{verb}: the exclusion of {argument!r} needs a reason of "
                f"at least {MIN_REASON} characters"
            )


def test_exclusions_match_the_reviewed_snapshot() -> None:
    declared = set(_declared())
    snapshot = _snapshot()
    added = sorted(declared - snapshot)
    stale = sorted(snapshot - declared)
    assert not added and not stale, (
        "EXCLUDED in the wrapper modules and "
        f"{relative(EXCLUSIONS_FILE)} differ. In a module but not in the file "
        f"(add a line `kind verb argument reason`): {added}. In the file but "
        f"not in a module (stale, delete it): {stale}."
    )


# ── 5: Literal types cover what the handler accepts ───────────────────────────


@pytest.mark.parametrize(("kind", "verb"), KIND_VERBS, ids=KIND_VERB_IDS)
def test_mode_and_view_literals_cover_the_spec(kind: str, verb: str) -> None:
    action = _action(kind, verb)
    assert action is not None
    names = {p.name for p in action.params}
    facts = inventory.kind_spec_facts(HANDLERS[kind])

    if "mode" in names and verb in ("put", "edit"):
        spec_modes = set(facts.modes if verb == "put" else facts.edit_modes)
        literal = _literal_values(_hint(action, "mode"))
        if spec_modes:
            assert literal is not None and spec_modes <= literal, (
                f"{kind}/{verb}: `mode` must be a Literal covering the handler's "
                f"modes {sorted(spec_modes)}; the dispatcher enforces them. "
                f"Got {sorted(literal) if literal else 'no Literal'}."
            )
        else:
            assert literal is None, (
                f"{kind}/{verb}: the handler declares no modes, so the dispatcher "
                "enforces none; `mode` is a plain `str | None` here, not a Literal."
            )

    if "view" in names:
        literal = _literal_values(_hint(action, "view"))
        if literal is None:
            return
        known = set(facts.views) | set(facts.accepted_views)
        if verb == "get":
            assert known <= literal, (
                f"{kind}/get: `view` is a Literal that lacks {sorted(known - literal)}, "
                "which the handler accepts. Add them, or make `view` `str | None`."
            )
        else:
            assert not known or literal <= known, (
                f"{kind}/{verb}: `view` has values {sorted(literal - known)} that "
                f"the handler's views {sorted(known)} do not include."
            )
        taught = _skill_views(kind, verb)
        assert taught <= literal, (
            f"{kind}/{verb}: the skills call this verb with view "
            f"{sorted(taught - literal)}, which the Literal on `view` would refuse. "
            "Add them, or make `view` `str | None`."
        )


def _skill_views(kind: str, verb: str) -> set[str]:
    """View values the skills use for this kind and verb, without the eye-ladder
    labels (those are `extent`, and the translator rewrites them)."""
    import json

    from precis.handlers._eye import is_eye_view

    path = ROOT / "scripts" / "data" / "mcpd_skill_views.json"
    if not path.exists():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    values = data.get(kind, {}).get(verb, [])
    return {v for v in values if not is_eye_view(v)}


# ── 6 and 7: wrapper text ─────────────────────────────────────────────────────


def _wrapper_files() -> list[Path]:
    return sorted(p for p in KINDS_DIR.glob("*.py") if p.name != "__init__.py")


@pytest.mark.parametrize("path", _wrapper_files(), ids=lambda p: p.stem)
def test_wrappers_do_not_import_the_handlers(path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    bad = []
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
    assert not bad, (
        f"{relative(path)} imports {bad}. A wrapper imports nothing from the "
        "handlers, the store or the runtime: it only forwards the call."
    )


@pytest.mark.parametrize("path", _wrapper_files(), ids=lambda p: p.stem)
def test_no_skeleton_text_is_left(path: Path) -> None:
    left = [
        n
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if SKELETON_MARK in line
    ]
    if not left:
        return
    if not ENFORCE_NO_SKELETON_TEXT:
        pytest.skip(f"{path.name} is still a skeleton (allowed while it is written)")
    pytest.fail(
        f"{relative(path)} still has {SKELETON_MARK} on lines {left}: write the "
        "text an assistant will read, with an `e.g.` value in every Args entry.",
        pytrace=False,
    )


def test_wrappers_are_plugins() -> None:
    for kind, cls in KINDS.items():
        assert issubclass(cls, Plugin), f"{kind}: {cls!r} is not a Plugin"


# ── the public check a plugin's own tests call ────────────────────────────────


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_public_wrapper_check_agrees_with_this_file(kind: str) -> None:
    """``precis.testing.mcpd_wrapper`` is what a kind package (precis-pcb,
    precis-se) runs against its own wrapper; it finds nothing here either."""
    from precis.testing.mcpd_wrapper import wrapper_parity_problems

    problems = wrapper_parity_problems(
        kind, KINDS[kind], HANDLERS[kind], exclusions_file=EXCLUSIONS_FILE
    )
    assert problems == []
