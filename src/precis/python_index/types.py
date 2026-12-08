"""Dataclasses for the Python AST index.

A `RepoIndex` is a snapshot of every indexable `.py` file under one
configured root. It contains zero or more `ModuleIndex` rows (one per
file), each of which contains zero or more `Symbol` rows (one per
indexable definition: the module itself, classes, functions, methods,
async variants thereof, and nested classes).

Line numbers are **1-indexed and inclusive on both ends** to match the
unified addressing convention for file-rooted kinds. Python's `ast` module already returns
1-indexed `lineno` and `end_lineno` so no conversion is needed.

Qualnames are dotted paths — `precis.registry.Registry.get` for a
method, `precis.registry` for the module itself, `precis.registry.foo`
for a top-level function. The leading prefix matches the import path
the user would write, computed by walking up parents while
`__init__.py` exists.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

SymbolKind = Literal["module", "class", "function", "method"]

#: Drift directions a `ParamDoc` can carry (``None`` when signature and
#: docstring agree). ``"undocumented"``: a signature arg with no
#: docstring entry; ``"doc-only"``: a documented name absent from the
#: signature (stale doc).
ParamDrift = Literal["undocumented", "doc-only"]


@dataclass(frozen=True, slots=True)
class ParamDoc:
    """One callable parameter: AST signature merged with docstring docs.

    `name` is the bare arg name (no ``*``). `hint` is the type
    annotation from the signature, falling back to the docstring's
    declared type when unannotated. `default` is the unparsed default
    expression (docstring-declared default as fallback). `doc` is the
    param's full description, None when undocumented. `line` is the
    arg's 1-indexed source line in the signature; for ``doc-only``
    params it is the docstring line where the name's entry starts
    (best-effort). `drift` is a `ParamDrift` or None.
    """

    name: str
    hint: str | None = None
    default: str | None = None
    doc: str | None = None
    line: int | None = None
    drift: ParamDrift | None = None


@dataclass(frozen=True, slots=True)
class Symbol:
    """One indexable definition.

    `kind` distinguishes module / class / function / method so consumers
    can render and group accordingly. `parent` is the enclosing
    qualname; for a top-level function or class it is the module's
    qualname; for a method it is the class qualname; for the module
    symbol itself it is None.

    `signature` is None for the module symbol and for classes (use
    `kind` to discriminate). For functions and methods it is the
    `def name(args) -> return_annotation` line, recovered by
    `ast.unparse` from the original AST node — preserves type
    annotations and default-value expressions textually.

    `decorators` is the unparsed source of each decorator in the order
    they appear above the def (top-down), each *without* the leading
    `@`. So `@property\\n@cached_property` yields
    `('property', 'cached_property')`.

    `params` is the signature merged with the docstring's param docs
    (Google, Sphinx ``:param:`` and NumPy styles; see
    ``precis.python_index.docparams``). Populated for ``function`` and
    ``method`` symbols only — empty for modules and classes.
    """

    qualname: str
    kind: SymbolKind
    file: str
    start_line: int
    end_line: int
    parent: str | None
    signature: str | None
    docstring: str | None
    decorators: tuple[str, ...] = ()
    is_async: bool = False
    params: tuple[ParamDoc, ...] = ()

    @property
    def name(self) -> str:
        """Last segment of the qualname (`get` for `precis.registry.Registry.get`)."""
        return self.qualname.rsplit(".", 1)[-1]

    @property
    def line_count(self) -> int:
        """Number of lines spanned, inclusive of both endpoints."""
        return self.end_line - self.start_line + 1


@dataclass(frozen=True, slots=True)
class CallEdge:
    """One static call-graph edge: `caller` calls `callee` at `file:line`.

    `caller` is always a qualname for a function/method we indexed.
    `callee` is either a resolved qualname (within this repo or a
    known import) or `'ext:<name>'` for unresolved calls (stdlib,
    third-party, dynamic dispatch, calls on local variables whose
    types we don't track).

    Best-effort resolution per the spec § Indexing pipeline step 5:
    no type inference, no MRO walk, no duck typing. Just module-level
    names + imports + `self`/`cls` for class context.
    """

    caller: str
    callee: str
    file: str
    line: int


@dataclass(frozen=True, slots=True)
class ModuleIndex:
    """One indexed `.py` file.

    `qualname` is the dotted import path (e.g. `precis.registry`).
    `file` is the path relative to the repo root, using forward slashes.
    `sha256` is the hex digest of the source bytes — used by callers to
    decide whether to re-parse on reindex.

    `symbols` includes the module symbol itself (always at index 0)
    followed by every class / function / method discovered, in the
    order they appear in the source. `parse_error` is set if `ast.parse`
    failed; in that case `symbols` contains only the module-level row
    with degraded metadata (no docstring, line range = whole file).

    `imports` maps each name *bound at module scope by an import* to
    its resolved qualname (e.g. `{'NotFound': 'precis.errors.NotFound',
    'os': 'os'}`). Used by the call pass for static resolution; also
    surfaced via the `imports` view.

    `calls` contains every static call edge originating in this module:
    one entry per `ast.Call` site inside an indexed function/method.
    Calls inside lambdas are credited to the enclosing function (or the
    module / class for module- or class-scope lambdas); nested functions
    are their own symbols (`outer.inner`) with their own edges. Classes
    defined inside functions are not indexed. See `CallEdge`.
    """

    qualname: str
    file: str
    sha256: str
    symbols: tuple[Symbol, ...]
    parse_error: str | None = None
    imports: dict[str, str] = field(default_factory=dict)
    calls: tuple[CallEdge, ...] = ()
    # Function-local imports as (function qualname, bound name, resolved
    # qualname). They resolve calls inside that function and feed the
    # `importers` view; `imports` stays module-scope only.
    local_imports: tuple[tuple[str, str, str], ...] = ()
    # Exact disk bytes and decoded text captured together, unlike normalized sha256.
    bytes_sha256: str | None = None
    indexed_at: str | None = None
    source: str | None = field(default=None, repr=False)

    @property
    def module_symbol(self) -> Symbol:
        """The module-level Symbol (always present, always first)."""
        return self.symbols[0]

    def by_qualname(self, qualname: str) -> Symbol | None:
        """Look up a symbol within this module by its full qualname."""
        for s in self.symbols:
            if s.qualname == qualname:
                return s
        return None


@dataclass(frozen=True, slots=True)
class IndexObservation:
    """A non-atomic stat walk; reuse does not revalidate file content."""

    started_at: str
    finished_at: str
    reparsed: int
    reused: int
    issues: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RepoIndex:
    """All `.py` files under one configured root, indexed.

    `root` is the absolute path of the repo root. `modules` is keyed
    by qualname (e.g. `precis.registry`) — same key both for the
    module symbol and for the module index.

    Use `module(qualname)` to get a module by import path, or
    `file(rel_path)` to get one by file path (e.g.
    `src/precis/registry.py`). Both are O(1).
    """

    root: Path
    modules: dict[str, ModuleIndex] = field(default_factory=dict)
    _by_file: dict[str, ModuleIndex] = field(default_factory=dict, repr=False)

    observation: IndexObservation | None = None
    _hashes: dict[str, list[Symbol]] | None = field(
        default=None, repr=False, compare=False
    )

    def by_hash(self, digest: str) -> list[Symbol]:
        """Lazily build this snapshot's normalized-source hash index."""
        from precis.python_index.address import symbol_hash

        hashes = self._hashes
        if hashes is None:
            hashes = {}
            for mod in self.modules.values():
                for sym in mod.symbols:
                    hashes.setdefault(symbol_hash(sym, mod), []).append(sym)
            # Concurrent readers can duplicate a build, but must never see
            # an incomplete map and incorrectly conclude a reference is gone.
            object.__setattr__(self, "_hashes", hashes)
        return hashes.get(digest, [])

    @classmethod
    def build(cls, root: Path, modules: list[ModuleIndex]) -> RepoIndex:
        """Construct a `RepoIndex` from a list of pre-built modules."""
        by_qualname = {m.qualname: m for m in modules}
        by_file = {m.file: m for m in modules}
        return cls(root=root, modules=by_qualname, _by_file=by_file)

    def module(self, qualname: str) -> ModuleIndex | None:
        return self.modules.get(qualname)

    def file(self, relative_path: str) -> ModuleIndex | None:
        return self._by_file.get(relative_path)

    def symbol(self, qualname: str) -> Symbol | None:
        """Find a symbol by full qualname across every module.

        Tries the module index first (covers `module.thing`), then walks
        every parent prefix to find the enclosing module — handles
        nested classes (`pkg.mod.Outer.Inner.method`).

        `pkg.__init__` resolves to the package's `__init__.py` module
        symbol (indexed under the bare package qualname); `mod.__init__`
        on a plain `.py` module does not.
        """
        # Direct module-level hit.
        if (mod := self.modules.get(qualname)) is not None:
            return mod.module_symbol

        # Walk parent prefixes: 'a.b.c.D.method' -> try 'a.b.c.D',
        # 'a.b.c', 'a.b', 'a' as the module qualname.
        parts = qualname.split(".")
        for i in range(len(parts) - 1, 0, -1):
            mod_qn = ".".join(parts[:i])
            if (mod := self.modules.get(mod_qn)) is not None:
                if (sym := mod.by_qualname(qualname)) is not None:
                    return sym
                # 'pkg.__init__' is how callers name a package's
                # __init__.py; that file indexes under the bare package
                # qualname (gr635831). A 'mod.__init__' miss on a plain
                # .py module stays a miss — it meant a class method.
                if parts[i:] == ["__init__"] and mod.file.endswith("__init__.py"):
                    return mod.module_symbol
                # Module exists but symbol doesn't — keep walking only
                # if we still have a chance to find a parent module
                # (e.g. for nested-package qualnames). In practice once
                # we found *the* module the symbol must live there or
                # not at all, so we can break.
                return None
        return None

    def symbols_in(self, qualname_prefix: str) -> list[Symbol]:
        """All symbols whose qualname starts with `qualname_prefix.`
        (or equals it). Useful for "list everything under this module
        / class". Order: module by module, then source order."""
        out: list[Symbol] = []
        prefix_dot = qualname_prefix + "."
        for mod in self.modules.values():
            for s in mod.symbols:
                if s.qualname == qualname_prefix or s.qualname.startswith(prefix_dot):
                    out.append(s)
        return out

    @property
    def n_modules(self) -> int:
        return len(self.modules)

    @property
    def n_symbols(self) -> int:
        return sum(len(m.symbols) for m in self.modules.values())
