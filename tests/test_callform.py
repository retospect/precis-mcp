"""``precis.utils.callform``: the stdlib-only core the store and the geom wheel render with.

The core must load with nothing else from ``precis`` (the wheel has no
``precis.mcpd``), and where it has no resolvers it must write the same text as
``precis.mcpd.verbcall.render_verb`` for every call the store and the wheel
modules make. Holds old-shape ``verb, kind`` arguments on purpose.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from codemod_calls.shipped import CORE_MODULE, render_module

from precis.mcpd import verbcall
from precis.utils import callform

_ROOT = Path(__file__).resolve().parents[1]
_CORE = _ROOT / "src" / "precis" / "utils" / "callform.py"


def _plain(verb: str, kind: Any, /, **params: Any) -> str:
    items = [(k, v, False) for k, v in params.items()]
    plan = callform.plan_call(verb, kind, items, resolvers=callform.NO_RESOLVERS)
    return plan.text()


# --- stdlib only ---------------------------------------------------------------


def test_the_core_imports_nothing_from_precis() -> None:
    tree = ast.parse(_CORE.read_text(encoding="utf-8"))
    modules = [
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names
    ] + [(n.module or "") for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    assert all(m.split(".")[0] in sys.stdlib_module_names for m in modules), modules
    assert not [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom) and n.level  # no relative import either
    ]


def test_the_core_loads_and_renders_alone() -> None:
    """Run it by file path with no ``precis`` on the path, as in the wheel."""
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('callform', {str(_CORE)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules['callform'] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "assert not [m for m in sys.modules if m.split('.')[0] == 'precis']\n"
        "print(mod.render_verb('get', 'paper', id='pa1', view='toc'))\n"
        "print(mod.render_verb('get', None, id='pa1'))\n"
        "print(mod.render('search', None, q='x'))\n"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=60,
    )
    assert done.stdout.splitlines() == [
        'get {"path": "paper/get", "id": "pa1", "view": "toc"}',
        'get {"path": "<kind>/get", "id": "pa1"}',  # no table: the placeholder
        'search {"q": "x"}',
    ]


# --- one renderer, two doors ---------------------------------------------------

VERBS = ("get", "search", "put", "edit", "tag", "link", "delete")
KINDS = ("paper", "pcb", "finding", "structure", "draft", "<kind>", "todo", "se")
PARAMS: list[dict[str, Any]] = [
    {},
    {"id": "pa12"},
    {"id": "pa12", "view": "toc"},
    {"id": 7, "view": "fisheye"},
    {"id": "<slug>", "mode": "trust", "args": {"stamp": {"x": "<bool>"}}},
    {"q": "ligand", "k": 5, "offset": 0},
    {"id": "me1", "args": {"reason": "<why>", "retire": False}},
    {"id": "x", "args": {"merge_into": "pa2", "reason": "<why>"}, "dry_run": True},
    {"op": "plane_net", "layer": "L1", "net": {1, 2}},
    {"id": "pa1", "from": "a", "args": {"title": "t"}},
]


def test_without_resolvers_a_named_kind_renders_as_the_full_renderer_does() -> None:
    n = 0
    for verb in VERBS:
        for kind in KINDS:
            for params in PARAMS:
                assert _plain(verb, kind, **params) == verbcall.render_verb(
                    verb, kind, **params
                ), (verb, kind, params)
                n += 1
    assert n == len(VERBS) * len(KINDS) * len(PARAMS)


def test_a_search_never_needs_the_resolvers() -> None:
    for kind in (None, "paper", "*", "paper,todo", ["paper", "todo"]):
        for params in PARAMS:
            assert _plain("search", kind, **params) == verbcall.render_verb(
                "search", kind, **params
            )


def test_what_only_the_resolvers_decide() -> None:
    """The three decisions with no table in the core, and what they fall back to."""
    # a kind from the handle prefix
    assert verbcall.render_verb("get", None, id="pa12") == (
        'get {"path": "paper/get", "id": "pa12"}'
    )
    assert _plain("get", None, id="pa12") == 'get {"path": "<kind>/get", "id": "pa12"}'
    # a ``kind:id`` head
    assert verbcall.render_verb("get", None, id="paper:x1") == (
        'get {"path": "paper/get", "id": "x1"}'
    )
    assert _plain("get", None, id="paper:x1") == (
        'get {"path": "<kind>/get", "id": "paper:x1"}'
    )
    # a time text that names a span
    assert verbcall.render_verb("get", "time", id="2020-01-01..2020-02-01") == (
        'get {"path": "time/window", "q": "2020-01-01..2020-02-01"}'
    )
    assert _plain("get", "time", id="2020-01-01..2020-02-01") == (
        'get {"path": "time/at", "q": "2020-01-01..2020-02-01"}'
    )


def test_importing_verbcall_installs_the_real_resolvers_for_the_core() -> None:
    assert callform.installed_resolvers() is verbcall.RESOLVERS
    for verb in ("get", "put", "edit"):
        for kind in (None, "paper", "time"):
            for params in PARAMS:
                assert callform.render_verb(verb, kind, **params) == (
                    verbcall.render_verb(verb, kind, **params)
                ), (verb, kind, params)


def test_verbcall_does_not_depend_on_what_is_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(callform._INSTALLED, "resolvers", callform.NO_RESOLVERS)
    assert verbcall.render_verb("get", None, id="pa12") == (
        'get {"path": "paper/get", "id": "pa12"}'
    )
    assert callform.render_verb("get", None, id="pa12") == (
        'get {"path": "<kind>/get", "id": "pa12"}'
    )


def test_the_old_names_still_resolve_to_the_core() -> None:
    from precis.mcpd import calls, renames

    assert calls.render is callform.render
    assert renames.RENAMES is callform.RENAMES
    assert renames.RESERVED_KEYS is callform.RESERVED_KEYS
    assert renames.to_wrapper is callform.to_wrapper
    assert verbcall.Untranslatable is callform.Untranslatable
    assert verbcall.Plan is callform.Plan
    assert verbcall.TOOL is callform.TOOL


# --- the call sites that take the core -----------------------------------------

#: Variable kinds in files that import the core, each read once: the kind is a
#: stored ref kind (a non-empty str, never ``time``), so the resolvers are not
#: consulted. ``search`` calls never consult them whatever the kind.
REVIEWED_VARIABLE_KINDS = {
    (
        "src/precis/errors.py",
        "kind",
    ),  # the caller's kind: handle ids resolve via the install
    ("src/precis/store/_grounding_ops.py", "kind"),
    ("src/precis/store/_identifiers_ops.py", "this_kind"),
    ("src/precis/store/_refs_ops.py", "kind"),
    ("src/precis/store/_refs_ops.py", "holder_kind"),
    ("src/precis/store/paper_rekey.py", "kinds[0]"),
}


def _core_files() -> list[Path]:
    return [
        p
        for p in sorted((_ROOT / "src").rglob("*.py"))
        if render_module(p.relative_to(_ROOT)) == CORE_MODULE and p != _CORE
    ]


def test_every_core_call_site_is_resolver_independent_or_reviewed() -> None:
    seen: set[tuple[str, str]] = set()
    for path in _core_files():
        rel = path.relative_to(_ROOT).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "render_verb"
                and len(node.args) >= 2
            ):
                continue
            verb, kind = node.args[0], node.args[1]
            if isinstance(verb, ast.Constant) and verb.value == "search":
                continue
            if isinstance(kind, ast.Constant) and isinstance(kind.value, str):
                assert kind.value not in {"time", ""}, (rel, node.lineno)
                continue
            seen.add((rel, ast.unparse(kind)))
    assert seen <= REVIEWED_VARIABLE_KINDS, sorted(seen - REVIEWED_VARIABLE_KINDS)
