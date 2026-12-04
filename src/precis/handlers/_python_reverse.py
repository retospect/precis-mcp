"""Reverse lookups for `precis.handlers.python.PythonHandler`.

`view='callers'`, `view='importers'`, `view='imports'` and
`search(mode='pattern')` — all answered from the in-memory index
(`CallEdge`, `ModuleIndex.imports`, `Symbol.decorators` / `is_async`),
with no new stored field and no re-parse.

Resolution is exactly as good as the index: names bound at module scope,
imports, `self` / `cls`. No type inference, no MRO walk.
"""

from __future__ import annotations

import re

from precis.errors import BadInput
from precis.format import render_agent_table
from precis.mcpd.verbcall import render_verb
from precis.python_index import ModuleIndex, RepoIndex, Symbol
from precis.utils.next_block import render_next_section

_CAP = 50


def _import_target(value: str, idx: RepoIndex) -> str:
    """Resolve an `imports` value to the in-repo module it points into.

    `from pkg.mod import Name` binds `pkg.mod.Name`; the longest prefix
    that is an indexed module wins (`pkg.mod`). Values with no in-repo
    prefix (stdlib / third party) are returned unchanged.
    """
    parts = value.split(".")
    for i in range(len(parts), 0, -1):
        cand = ".".join(parts[:i])
        if cand in idx.modules:
            return cand
    return value


def render_callers(alias: str, sym: Symbol, idx: RepoIndex) -> str:
    """Call sites that reference `sym`, one row per `CallEdge`.

    Exact rows come from edges resolved to `sym.qualname` (or a member
    of it, for a class). A second, labelled section lists unresolved
    edges whose final name segment matches (`handler.search(...)` where
    the receiver's type is not tracked, or a bare `name(...)` whose
    binding the indexer could not see): a lexical lead, not a resolution.
    """
    prefix = sym.qualname + "."
    exact: list[tuple[str, str, int, str]] = []
    lexical: list[tuple[str, str, int, str]] = []
    for mod in idx.modules.values():
        for e in mod.calls:
            row = (e.caller, e.file, e.line, e.callee)
            if e.callee == sym.qualname or e.callee.startswith(prefix):
                if e.caller == sym.qualname or e.caller.startswith(prefix):
                    continue  # self-call inside the symbol
                exact.append(row)
            elif (
                sym.kind in ("function", "method")
                and e.callee.startswith("ext:")
                and e.callee.rsplit(".", 1)[-1].removeprefix("ext:") == sym.name
            ):
                lexical.append(row)
    exact.sort(key=lambda r: (r[1], r[2]))
    lexical.sort(key=lambda r: (r[1], r[2]))

    lines = [f"# callers of {sym.qualname}  ({len(exact)} resolved)\n"]
    if exact:
        lines.append(
            render_agent_table(
                [
                    {"caller": f"{alias}::{c}", "at": f"{f_}:{l}"}
                    for c, f_, l, _ in exact[:_CAP]
                ],
                schema=["caller", "at"],
            )
        )
        if len(exact) > _CAP:
            lines.append(f"  … ({len(exact) - _CAP} more)")
    else:
        lines.append("  (no resolved call sites)")
    if lexical:
        lines.append("")
        lines.append(
            f"Unresolved, same name `{sym.name}` "
            f"({len(lexical)}; receiver type unknown):"
        )
        lines.append(
            render_agent_table(
                [
                    {
                        "caller": f"{alias}::{c}",
                        "at": f"{f_}:{l}",
                        "callee": ce.removeprefix("ext:"),
                    }
                    for c, f_, l, ce in lexical[:_CAP]
                ],
                schema=["caller", "at", "callee"],
            )
        )
        if len(lexical) > _CAP:
            lines.append(f"  … ({len(lexical) - _CAP} more)")
    lines.append("")
    lines.append("Dynamic dispatch (getattr, registries) is invisible to this view.")
    body = "\n".join(lines)
    body += render_next_section(
        [
            (
                f"{render_verb('get', 'python', id=f'{alias}::{sym.qualname}', view='source')}",
                "source",
            )
        ]
    )
    return body + "\n"


def render_importers(alias: str, module: str, idx: RepoIndex) -> str:
    """Modules whose imports resolve into `module`.

    Module-scope imports are listed bare; imports inside a function body
    are labelled `(in <function>)`.
    """
    rows: list[tuple[str, str, str]] = []
    for mod in idx.modules.values():
        if mod.qualname == module:
            continue
        names = sorted(
            bound
            for bound, value in mod.imports.items()
            if _import_target(value, idx) == module
        )
        local = sorted(
            f"{bound} (in {fn.removeprefix(mod.qualname + '.')})"
            for fn, bound, value in mod.local_imports
            if _import_target(value, idx) == module
        )
        if names or local:
            rows.append((mod.qualname, mod.file, ", ".join([*names, *local])))
    rows.sort()
    lines = [f"# importers of {module}  ({len(rows)} modules)\n"]
    if not rows:
        lines.append("  (no module imports it)")
    else:
        lines.append(
            render_agent_table(
                [
                    {"module": f"{alias}::{qn}", "file": f_, "names": bound}
                    for qn, f_, bound in rows[:_CAP]
                ],
                schema=["module", "file", "names"],
            )
        )
    if len(rows) > _CAP:
        lines.append(f"  … ({len(rows) - _CAP} more)")
    lines.append("")
    lines.append(
        "Imports inside function bodies (nested functions included) are listed with\n"
        "`(in <function>)`; imports inside classes defined in functions, `exec`, and\n"
        "`importlib.import_module` are not indexed."
    )
    lines.append("")
    body = "\n".join(lines)
    body += render_next_section(
        [
            (
                f"{render_verb('get', 'python', id=f'{alias}::{module}', view='imports')}",
                "its imports",
            )
        ]
    )
    return body + "\n"


def render_imports(alias: str, mod: ModuleIndex, idx: RepoIndex) -> str:
    """What `mod` imports, split into in-repo and external targets."""
    internal: dict[str, list[str]] = {}
    external: list[str] = []
    for bound, value in sorted(mod.imports.items()):
        target = _import_target(value, idx)
        if target in idx.modules:
            if target != mod.qualname:
                internal.setdefault(target, []).append(bound)
        else:
            external.append(value)
    lines = [
        f"# imports of {mod.qualname}  "
        f"({len(internal)} in-repo modules, {len(external)} external names)\n"
    ]
    if internal:
        lines.append("In-repo:")
        lines.append(
            render_agent_table(
                [
                    {"module": f"{alias}::{t}", "names": ", ".join(n)}
                    for t, n in sorted(internal.items())
                ],
                schema=["module", "names"],
            )
        )
        lines.append("")
    if external:
        lines.append("External:")
        lines.extend(f"  {value}" for value in external)
        lines.append("")
    if not internal and not external:
        lines.append("  (no module-scope imports)")
        lines.append("")
    body = "\n".join(lines)
    body += render_next_section(
        [
            (
                f"{render_verb('get', 'python', id=f'{alias}::{mod.qualname}', view='importers')}",
                "who imports it",
            )
        ]
    )
    return body + "\n"


# ---------------------------------------------------------------------------
# search(mode='pattern')
# ---------------------------------------------------------------------------


def compile_pattern(q: str) -> list[tuple[str, re.Pattern[str] | None]]:
    """Parse a `mode='pattern'` query into AND-ed predicates.

    Whitespace-separated terms: `async` (async defs only), `@regex`
    (some decorator matches), anything else is a regex searched in the
    qualname or signature. Raises `BadInput` on a bad regex.
    """
    preds: list[tuple[str, re.Pattern[str] | None]] = []
    for term in q.split():
        try:
            if term == "async":
                preds.append(("async", None))
            elif term.startswith("@") and len(term) > 1:
                preds.append(("decorator", re.compile(term[1:])))
            else:
                preds.append(("text", re.compile(term)))
        except re.error as exc:
            raise BadInput(
                f"bad regex {term!r}: {exc}",
                next='search {"t": "python", "mode": "pattern", "q": "async @router\\\\.get"}',
            ) from exc
    return preds


def matches_pattern(
    sym: Symbol, preds: list[tuple[str, re.Pattern[str] | None]]
) -> bool:
    """Whether `sym` satisfies every predicate from `compile_pattern`."""
    for kind, rx in preds:
        if kind == "async":
            if not sym.is_async:
                return False
        elif rx is None:
            return False
        elif kind == "decorator":
            if not any(rx.search(d) for d in sym.decorators):
                return False
        elif not (
            rx.search(sym.qualname) or (sym.signature and rx.search(sym.signature))
        ):
            return False
    return True
