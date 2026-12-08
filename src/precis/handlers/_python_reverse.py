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
from precis.python_index.address import reference, symbol_id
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


def _indexes(
    alias: str, idx: RepoIndex, others: dict[str, RepoIndex] | None
) -> dict[str, RepoIndex]:
    """The selected repo takes precedence over duplicate enabled aliases."""
    return {alias: idx, **{a: i for a, i in (others or {}).items() if a != alias}}


def _target(
    value: str, origin: str, indexes: dict[str, RepoIndex]
) -> tuple[str, ModuleIndex] | None:
    """Longest module prefix, preferring the importing repo on a tie.

    Import strings and static call edges already carry dotted package names,
    so resolution can consult enabled indexes without reparsing their sources.
    """
    ordered = [origin, *(a for a in indexes if a != origin)]
    parts = value.split(".")
    for i in range(len(parts), 0, -1):
        candidate = ".".join(parts[:i])
        for alias in ordered:
            if (mod := indexes[alias].module(candidate)) is not None:
                return alias, mod
    return None


def _caller_id(alias: str, caller: str, mod: ModuleIndex) -> str:
    sym = mod.by_qualname(caller) or mod.module_symbol
    return symbol_id(alias, sym, mod)


def _caller_reference(alias: str, caller: str, mod: ModuleIndex) -> str:
    sym = mod.by_qualname(caller) or mod.module_symbol
    return reference(alias, sym, mod)


def _points_here(
    value: str,
    origin: str,
    indexes: dict[str, RepoIndex],
    alias: str,
    module: str,
) -> bool:
    resolved = _target(value, origin, indexes)
    return resolved is not None and (
        resolved[0] == alias and resolved[1].qualname == module
    )


def render_callers(
    alias: str,
    sym: Symbol,
    idx: RepoIndex,
    *,
    others: dict[str, RepoIndex] | None = None,
) -> str:
    """Call sites that reference `sym`, one row per `CallEdge`.

    Exact rows come from edges resolved to `sym.qualname` (or a member
    of it, for a class). A second, labelled section lists unresolved
    edges whose final name segment matches (`handler.search(...)` where
    the receiver's type is not tracked, or a bare `name(...)` whose
    binding the indexer could not see): a lexical lead, not a resolution.
    """
    prefix = sym.qualname + "."
    indexes = _indexes(alias, idx, others)
    exact: list[tuple[str, str, int, str, str]] = []
    lexical: list[tuple[str, str, int, str, str]] = []
    for source_alias, source_idx in indexes.items():
        for mod in source_idx.modules.values():
            for e in mod.calls:
                if e.callee == sym.qualname or e.callee.startswith(prefix):
                    target = _target(e.callee, source_alias, indexes)
                    if target is None or target[0] != alias:
                        continue
                    if source_alias == alias and (
                        e.caller == sym.qualname or e.caller.startswith(prefix)
                    ):
                        continue  # self-call inside the symbol
                    exact.append(
                        (
                            _caller_id(source_alias, e.caller, mod),
                            e.file,
                            e.line,
                            e.callee,
                            _caller_reference(source_alias, e.caller, mod),
                        )
                    )
                elif (
                    sym.kind in ("function", "method")
                    and e.callee.startswith("ext:")
                    and e.callee.rsplit(".", 1)[-1].removeprefix("ext:") == sym.name
                ):
                    lexical.append(
                        (
                            _caller_id(source_alias, e.caller, mod),
                            e.file,
                            e.line,
                            e.callee,
                            _caller_reference(source_alias, e.caller, mod),
                        )
                    )
    exact.sort(key=lambda r: (r[1], r[2]))
    lexical.sort(key=lambda r: (r[1], r[2]))

    owner = idx.file(sym.file)
    assert owner is not None
    target_id = symbol_id(alias, sym, owner)
    lines = [
        f"# callers of {target_id}  ({len(exact)} resolved)\n",
        f"reference: {reference(alias, sym, owner)}\n",
    ]
    if exact:
        lines.append(
            render_agent_table(
                [
                    {"caller": c, "at": f"{f_}:{l}", "reference": ref}
                    for c, f_, l, _, ref in exact[:_CAP]
                ],
                schema=["caller", "at", "reference"],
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
                        "caller": c,
                        "at": f"{f_}:{l}",
                        "callee": ce.removeprefix("ext:"),
                        "reference": ref,
                    }
                    for c, f_, l, ce, ref in lexical[:_CAP]
                ],
                schema=["caller", "at", "callee", "reference"],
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
                f"{render_verb('get', 'python', id=target_id, view='source')}",
                "source",
            )
        ]
    )
    return body + "\n"


def render_importers(
    alias: str,
    module: str,
    idx: RepoIndex,
    *,
    others: dict[str, RepoIndex] | None = None,
) -> str:
    """Modules whose imports resolve into `module`.

    Module-scope imports are listed bare; imports inside a function body
    are labelled `(in <function>)`.
    """
    indexes = _indexes(alias, idx, others)
    rows: list[tuple[str, str, str, str]] = []
    target_mod = idx.module(module)
    assert target_mod is not None
    target_id = symbol_id(alias, target_mod.module_symbol, target_mod)
    for source_alias, source_idx in indexes.items():
        for mod in source_idx.modules.values():
            if source_alias == alias and mod.qualname == module:
                continue

            names = sorted(
                bound
                for bound, value in mod.imports.items()
                if _points_here(value, source_alias, indexes, alias, module)
            )
            local = sorted(
                f"{bound} (in {fn.removeprefix(mod.qualname + '.')})"
                for fn, bound, value in mod.local_imports
                if _points_here(value, source_alias, indexes, alias, module)
            )
            if names or local:
                rows.append(
                    (
                        symbol_id(source_alias, mod.module_symbol, mod),
                        mod.file,
                        ", ".join([*names, *local]),
                        reference(source_alias, mod.module_symbol, mod),
                    )
                )
    rows.sort()
    lines = [
        f"# importers of {target_id}  ({len(rows)} modules)\n",
        f"reference: {reference(alias, target_mod.module_symbol, target_mod)}\n",
    ]
    if not rows:
        lines.append("  (no module imports it)")
    else:
        lines.append(
            render_agent_table(
                [
                    {"module": qn, "file": f_, "names": bound, "reference": ref}
                    for qn, f_, bound, ref in rows[:_CAP]
                ],
                schema=["module", "file", "names", "reference"],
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
                f"{render_verb('get', 'python', id=target_id, view='imports')}",
                "its imports",
            )
        ]
    )
    return body + "\n"


def render_imports(
    alias: str,
    mod: ModuleIndex,
    idx: RepoIndex,
    *,
    others: dict[str, RepoIndex] | None = None,
) -> str:
    """What `mod` imports, split into in-repo and external targets."""
    indexes = _indexes(alias, idx, others)
    internal: dict[str, list[str]] = {}
    references: dict[str, str] = {}
    external: list[str] = []
    for bound, value in sorted(mod.imports.items()):
        target = _target(value, alias, indexes)
        if target is not None:
            target_alias, target_mod = target
            if target_alias != alias or target_mod.qualname != mod.qualname:
                target_id = symbol_id(
                    target_alias, target_mod.module_symbol, target_mod
                )
                internal.setdefault(target_id, []).append(bound)
                references[target_id] = reference(
                    target_alias, target_mod.module_symbol, target_mod
                )
        else:
            external.append(value)
    lines = [
        f"# imports of {symbol_id(alias, mod.module_symbol, mod)}  "
        f"({len(internal)} in-repo modules, {len(external)} external names)\n",
        f"reference: {reference(alias, mod.module_symbol, mod)}\n",
    ]
    if internal:
        lines.append("In-repo:")
        lines.append(
            render_agent_table(
                [
                    {"module": t, "names": ", ".join(n), "reference": references[t]}
                    for t, n in sorted(internal.items())
                ],
                schema=["module", "names", "reference"],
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
                f"{render_verb('get', 'python', id=symbol_id(alias, mod.module_symbol, mod), view='importers')}",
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
