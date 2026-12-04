"""Prove that a rewritten Python file differs from the original only in call text.

Both versions are compiled to ASTs and walked in step. Everything outside a
string expression must be identical (docstrings included). A string expression
that differs is evaluated before and after with the same stand-in values for its
f-string fields, and the two results must give the same text once every old-form
call in them is translated: ``norm(eval(old)) == norm(eval(new))``. The new code
calls the real ``render_verb``: ``precis.mcpd.verbcall``'s, or, in a file that
imports it from ``precis.utils.callform`` (the store, the geom wheel), the
core's with nothing installed, which is what such a file gets where
``precis.mcpd`` is absent.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from precis.mcpd.translate import (
    DETECTOR,
    find_end,
    find_old_calls,
    translate_prefix,
    translate_text,
)
from precis.mcpd.verbcall import render_verb
from precis.utils import callform

from .fragment import flatten_text
from .shipped import CORE_MODULE, FULL_MODULE, render_module

#: the modules a file may import ``render_verb`` from
RENDER_MODULES = (FULL_MODULE, CORE_MODULE)
_SAFE_BUILTINS = {
    "str": str,
    "repr": repr,
    "int": int,
    "float": float,
    "bool": bool,
    "len": len,
    "list": list,
    "tuple": tuple,
}
_NAME_BEFORE = re.compile(r"([A-Za-z_]\w*)['\"]?\s*[:=]\s*['\"]?\s*$")


class _Str(str):
    """A stand-in string: formats as itself whatever the format spec."""

    __slots__ = ()

    def __format__(self, spec: str) -> str:
        return str.__str__(self)


class _Int(int):
    """A stand-in number: formats as its decimal text whatever the spec."""

    __slots__ = ()

    def __format__(self, spec: str) -> str:
        return int.__repr__(self)


@contextmanager
def quiet() -> Iterator[None]:
    """Silence SyntaxWarnings: old escape sequences in the code being read."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        yield


def parse_quiet(source: str) -> ast.Module:
    """``ast.parse`` without the SyntaxWarnings of old escape sequences in the source."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(source)


def parse_eval(source: str) -> ast.expr:
    """The one expression that is all of ``source``, positions kept."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(source, mode="eval").body


def parse_expression(source: str) -> ast.expr:
    """The expression ``source`` (it may span lines), warnings silenced."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse("(" + source + "\n)", mode="eval").body


@dataclass
class Problem:
    line: int
    message: str


def _is_str_expr(node: object) -> bool:
    return isinstance(node, ast.JoinedStr) or (
        isinstance(node, ast.Constant) and isinstance(node.value, str)
    )


@dataclass
class _Role:
    """How the old text uses one f-string expression."""

    whole: set[str]  # keyword names whose entire value is the field
    inside: set[str]  # keyword names whose longer quoted value holds the field
    bare: bool = False  # in a value position without quotes (``id={x}``)


_WHOLE = re.compile(r"([A-Za-z_]\w*)['\"]?\s*[:=]\s*(['\"]?)$")
_INSIDE = re.compile(r"([A-Za-z_]\w*)\s*=\s*['\"][^'\"]*$")


def _roles(old: ast.AST) -> tuple[dict[str, _Role], bool]:
    """Every top-level field's roles, over all of its occurrences. A bare field
    makes the translator read a number, a ``kind`` or ``id`` field wants a kind or
    a handle, so the stand-in values depend on how the text uses the field."""
    roles: dict[str, _Role] = {}
    if not isinstance(old, ast.JoinedStr):
        return roles, False
    seen = ""
    for v in old.values:
        if isinstance(v, ast.Constant):
            seen += str(v.value)
            continue
        if not isinstance(v, ast.FormattedValue):
            continue
        conv = "" if v.conversion == -1 else chr(v.conversion)
        role = roles.setdefault(ast.unparse(v.value), _Role(set(), set()))
        seen += "\0"
        if not _in_call(seen[:-1]):
            continue  # prose around a call says nothing about the field
        before = seen[:-1]
        whole = _WHOLE.search(before)
        inside = _INSIDE.search(before)
        if whole:
            role.whole.add(whole[1])
            role.bare |= conv != "r" and not whole[2]
        elif inside:
            role.inside.add(inside[1])
        elif conv != "r" and before.rstrip()[-1:] in tuple("=,([{:"):
            role.bare = True
    has_kind = any("kind" in role.whole for role in roles.values()) or any(
        re.search(r"\bkind\s*=", seen[span.start : span.end])
        for span in find_old_calls(seen)
    )
    return roles, has_kind


def _in_call(text: str) -> bool:
    """Whether ``text`` ends inside an old-form call that is still open."""
    return any(find_end(text, m.end() - 1) is None for m in DETECTOR.finditer(text))


class _Probes(ast.NodeTransformer):
    def __init__(self, known: set[str]) -> None:
        self.known = known

    def visit(self, node: ast.AST) -> Any:
        if isinstance(node, ast.expr):
            key = ast.unparse(node)
            if key in self.known:
                call = ast.Call(
                    ast.Name("__p", ast.Load()), [ast.Constant(key)], keywords=[]
                )
                return ast.copy_location(call, node)
        return super().visit(node)


def plain_render_verb(verb: str, kind: Any, /, **params: Any) -> str:
    """The core's ``render_verb`` with no resolvers: handle ids and time windows
    are not looked up, as in a process without ``precis.mcpd``."""
    items = [(k, v, False) for k, v in params.items()]
    plan = callform.plan_call(verb, kind, items, resolvers=callform.NO_RESOLVERS)
    return plan.text()


def _evaluate(
    node: ast.expr, probe: Callable[[str], object], plain: bool = False
) -> object:
    tree = ast.fix_missing_locations(ast.Expression(node))
    scope = {
        "__builtins__": _SAFE_BUILTINS,
        "__p": probe,
        "render_verb": plain_render_verb if plain else render_verb,
        "json": json,
    }
    return eval(compile(tree, "<verify>", "eval"), scope)


def _norm(text: str) -> str:
    """The text with its old-form calls translated and its ``args={...}`` fragments
    flat."""
    out = flatten_text(translate_text(text, ctx="pystr").text)
    for span in find_old_calls(out):
        if not span.balanced:
            prefix = translate_prefix(out[span.start :])
            if prefix is not None:
                out = out[: span.start] + prefix
            break
    return out


def _probe_sets(roles: dict[str, _Role], has_kind: bool) -> list[dict[str, object]]:
    sets: list[dict[str, object]] = []
    for as_text in (True, False):
        values: dict[str, object] = {}
        for n, (key, role) in enumerate(roles.items(), start=1):
            if role.bare:
                values[key] = _Int(n)
            elif "kind" in role.whole:
                values[key] = _Str("paper")
            elif "id" in role.inside:
                values[key] = _Int(n)  # text such as ``pa{x}`` needs digits
            elif "id" in role.whole:
                # without a kind the id must be a handle; otherwise try a number too
                values[key] = _Str(f"pa{n}") if as_text or not has_kind else _Int(n)
            else:
                values[key] = _Str(f"v{n}") if as_text else _Int(n)
        sets.append(values)
    return sets


def check_pair(old: ast.expr, new: ast.expr, *, plain: bool = False) -> str | None:
    """None if the two string expressions give the same text, else why not.

    ``plain`` evaluates the new text with :func:`plain_render_verb`.
    """
    roles, has_kind = _roles(old)
    for known_values in _probe_sets(roles, has_kind):
        known = set(known_values)

        def probe(key: str, values: dict[str, object] = known_values) -> object:
            return values[key]

        results = []
        for side, node in (("old", old), ("new", new)):
            copy = parse_expression(ast.unparse(node))
            replaced = _Probes(known).visit(copy)
            try:
                results.append(_evaluate(replaced, probe, plain and side == "new"))
            except (NameError, KeyError, TypeError, ValueError, SyntaxError) as exc:
                return f"cannot evaluate the {side} text: {exc!r}"
        before, after = results
        if not isinstance(before, str) or not isinstance(after, str):
            return "a string expression did not evaluate to a string"
        if _norm(before) != _norm(after):
            return f"old {_norm(before)!r} but new {_norm(after)!r}"
    return None


def check_expression(
    old_source: str, new_source: str, *, plain: bool = False
) -> str | None:
    """:func:`check_pair` for two pieces of source (each one string expression)."""
    try:
        old = parse_expression(old_source)
        new = parse_expression(new_source)
    except SyntaxError as exc:
        return f"does not parse: {exc.msg}"
    return check_pair(old, new, plain=plain)


def _same_shape(old: ast.JoinedStr, new: ast.JoinedStr) -> bool:
    if len(old.values) != len(new.values):
        return False
    for a, b in zip(old.values, new.values):
        if isinstance(a, ast.Constant) and isinstance(b, ast.Constant):
            if a.value != b.value:
                return False
        elif isinstance(a, ast.FormattedValue) and isinstance(b, ast.FormattedValue):
            if a.conversion != b.conversion:
                return False
            spec_a = ast.dump(a.format_spec) if a.format_spec else None
            spec_b = ast.dump(b.format_spec) if b.format_spec else None
            if spec_a != spec_b:
                return False
        else:
            return False
    return True


def _is_import(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.ImportFrom)
        and stmt.module in RENDER_MODULES
        and [(a.name, a.asname) for a in stmt.names] == [("render_verb", None)]
    )


def _is_json_import(stmt: ast.stmt) -> bool:
    return isinstance(stmt, ast.Import) and [
        (a.name, a.asname) for a in stmt.names
    ] == [("json", None)]


def _imports_core(tree: ast.Module) -> bool:
    return any(
        isinstance(s, ast.ImportFrom) and s.module == CORE_MODULE and _is_import(s)
        for s in tree.body
    )


def _uses_name(tree: ast.AST, name: str) -> bool:
    return any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(tree))


def binds_name(tree: ast.AST, name: str, *, module: bool = False) -> bool:
    """Whether the code binds ``name`` anywhere. With ``module``, ``import name``
    (the module itself, not aliased) does not count."""
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if n.name == name:
                return True
        elif isinstance(n, ast.arg) and n.arg == name:
            return True
        elif isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            if n.id == name:
                return True
        elif isinstance(n, ast.alias):
            bound = n.asname or n.name.split(".")[0]
            if bound == name and not (module and n.name == name and not n.asname):
                return True
        elif isinstance(n, ast.ExceptHandler) and n.name == name:
            return True
    return False


@dataclass
class Report:
    problems: list[Problem]
    strings: int = 0


def compare_modules(
    old: ast.Module, new: ast.Module, path: Path | None = None
) -> Report:
    """Walk both modules in step; every difference outside call text is a problem.

    ``path`` (worktree-relative) lets the check refuse a file that must not
    import ``precis.mcpd`` (the store, the geom wheel) but does.
    """
    report = Report([])
    new_imported = any(_is_import(s) for s in new.body)
    plain = _imports_core(new)
    if path is not None and new_imported and render_module(path) == CORE_MODULE:
        if not plain:
            report.problems.append(
                Problem(1, f"{FULL_MODULE} is not importable here; use {CORE_MODULE}")
            )
    old.body = [s for s in old.body if not (_is_import(s) or _is_json_import(s))]
    new.body = [s for s in new.body if not (_is_import(s) or _is_json_import(s))]
    if _uses_name(new, "render_verb") and not (
        new_imported or binds_name(new, "render_verb")
    ):
        report.problems.append(Problem(1, "render_verb is used but not imported"))
    stack: list[tuple[ast.AST, ast.AST]] = [(old, new)]
    while stack:
        a, b = stack.pop()
        line = getattr(a, "lineno", 0)
        if (
            isinstance(a, ast.Expr)
            and isinstance(a.value, ast.Constant)
            and isinstance(a.value.value, str)
        ):
            if ast.dump(a) != ast.dump(b):
                report.problems.append(Problem(line, "a docstring changed"))
            continue
        if _is_str_expr(a) or _is_str_expr(b):
            if not (_is_str_expr(a) and _is_str_expr(b)):
                report.problems.append(Problem(line, "a string became another node"))
            elif ast.dump(a) == ast.dump(b):
                pass
            elif (
                isinstance(a, ast.JoinedStr)
                and isinstance(b, ast.JoinedStr)
                and _same_shape(a, b)
            ):
                # the text is unchanged; a string inside a field may have changed
                for x, y in zip(a.values, b.values):
                    if isinstance(x, ast.FormattedValue) and isinstance(
                        y, ast.FormattedValue
                    ):
                        stack.append((x.value, y.value))
            else:
                report.strings += 1
                assert isinstance(a, ast.expr) and isinstance(b, ast.expr)
                why = check_pair(a, b, plain=plain)
                if why is not None:
                    report.problems.append(Problem(line, why))
            continue
        if type(a) is not type(b):
            report.problems.append(
                Problem(line, f"{type(a).__name__} became {type(b).__name__}")
            )
            continue
        for field in a._fields:
            va, vb = getattr(a, field, None), getattr(b, field, None)
            if isinstance(va, list):
                if not isinstance(vb, list) or len(va) != len(vb):
                    report.problems.append(Problem(line, f"{field} changed length"))
                    continue
                for x, y in zip(va, vb):
                    if isinstance(x, ast.AST) and isinstance(y, ast.AST):
                        stack.append((x, y))
                    elif x != y:
                        report.problems.append(Problem(line, f"{field} changed"))
            elif isinstance(va, ast.AST):
                if isinstance(vb, ast.AST):
                    stack.append((va, vb))
                else:
                    report.problems.append(Problem(line, f"{field} changed"))
            elif va != vb or type(va) is not type(vb):
                report.problems.append(Problem(line, f"{field} changed"))
    report.problems.sort(key=lambda p: p.line)
    return report


def verify_texts(old_source: str, new_source: str, path: Path | None = None) -> Report:
    try:
        old = parse_quiet(old_source)
        new = parse_quiet(new_source)
    except SyntaxError as exc:
        return Report([Problem(exc.lineno or 0, f"does not parse: {exc.msg}")])
    with quiet():
        return compare_modules(old, new, path)


# --- the command ----------------------------------------------------------------


def base_text(path: Path, base: Path | None, rev: str, root: Path) -> str | None:
    """The original source of ``path`` (worktree-relative), or None if it has none."""
    if base is not None:
        original = base / path
        return original.read_bytes().decode("utf-8") if original.is_file() else None
    done = subprocess.run(
        ["git", "-C", str(root), "show", f"{rev}:{path.as_posix()}"],
        capture_output=True,
        check=False,
        timeout=60,
    )
    return done.stdout.decode("utf-8") if done.returncode == 0 else None


def verify_files(
    root: Path, paths: list[Path], base: Path | None, rev: str
) -> tuple[list[str], dict[str, int]]:
    """Diagnostic lines and counts for every changed file in ``paths``."""
    lines: list[str] = []
    counts = {"files": 0, "changed": 0, "strings": 0, "mismatches": 0, "missing": 0}
    for path in paths:
        counts["files"] += 1
        new_text = (root / path).read_bytes().decode("utf-8")
        old_text = base_text(path, base, rev, root)
        if old_text is None:
            counts["missing"] += 1
            continue
        if old_text == new_text:
            continue
        counts["changed"] += 1
        report = verify_texts(old_text, new_text, path)
        counts["strings"] += report.strings
        for problem in report.problems:
            counts["mismatches"] += 1
            lines.append(f"{path}:{problem.line}: mismatch: {problem.message}")
    return lines, counts
