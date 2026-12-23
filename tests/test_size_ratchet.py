"""Size sweep ratchet: every renderer that lists fetchable rows shows
``size_cell`` (``<n>kB`` at ≥1 kB, ``""`` below).

Two pinned surfaces:

* ``_SIZED_SITES`` — ``file::enclosing function`` sites whose source must
  call ``size_cell(`` (or carry a ``"size"`` schema key — labelled
  variants like ``"size [kB] (default 1kB)"`` count, gr573411).
  Removing a size from a listed site fails.
* The universe of ``render_agent_table`` call sites whose schema names an
  id-ish column (a row you can ``get``). Any such site must either put
  a size column in the schema or appear in ``_EXEMPT`` with a reason —
  a new fetchable-row table without a size fails until it carries one
  or is deliberately exempted.

Sizes must come from stored lengths (a length column, text the row
already loaded, or a SQL ``octet_length``/``length`` in the existing
query) — never a body rendered just to measure it, never a per-row
query.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "precis"

#: Renderers that show sizes on their rows — pinned so a size never
#: silently drops out. ``file::enclosing function``.
_SIZED_SITES: frozenset[str] = frozenset(
    [
        "handlers/skill.py::_render_index",
        "handlers/skill.py::_render_toc",
        "handlers/skill.py::search",
        "utils/fisheye.py::_render_fidelity_span",
        "utils/search_merge.py::_render_hit",
        "utils/search_merge.py::_render_keywords_table",
        "utils/search_merge.py::_render_toon_table",
        "utils/toc.py::render",
        "utils/toc_db.py::_render_per_chunk",
        "utils/toc_db.py::render_from_store",
    ]
)

#: Schema keys that mark a table row as a fetchable thing.
_IDISH: frozenset[str] = frozenset({"id", "handle", "slug", "related to"})

# These renderers already have the content on hand, including the text
# needed for size labels. They must never query the old body table.
_NEVER_QUERY = frozenset(
    {
        "utils/fisheye.py::_render_fidelity_span",
        "utils/eye_render.py::_skill_ring_sections",
        "content/handler.py::_render",
    }
)

#: ``render_agent_table`` sites with an id-ish column that carry no
#: size column — each pinned with the reason a size can't be had cheaply
#: or doesn't apply. ``file::enclosing function -> reason``.
_EXEMPT: dict[str, str] = {
    "handlers/skill.py::_render_usage": "usage stats, not fetchable rows",
}


class _SiteVisitor(ast.NodeVisitor):
    def __init__(self, rel: str) -> None:
        self.rel = rel
        self.stack: list[str] = []
        self.sites: dict[str, set[str]] = {}
        self.sized_scopes: set[str] = set()
        self.counted_scopes: set[str] = set()

    def _scope(self, node: ast.AST, name: str) -> None:
        self.stack.append(name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scope(node, node.name)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._scope(node, node.name)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._scope(node, node.name)

    def _mark(self, out: set[str]) -> None:
        """Credit every enclosing scope — a marker in a nested helper
        still belongs to the renderer that wraps it."""
        for i in range(1, len(self.stack) + 1):
            out.add(f"{self.rel}::{'.'.join(self.stack[:i])}")

    def visit_Call(self, node: ast.Call) -> None:
        fn = node.func
        name = (
            fn.id
            if isinstance(fn, ast.Name)
            else fn.attr
            if isinstance(fn, ast.Attribute)
            else None
        )
        # A site counts as sized only when its subtree calls
        # ``size_cell`` itself or a named helper that does (``_*size_cell``
        # wraps it — ``_skill_size_cell``, ``_file_size_cell``,
        # ``_chunk_size_cell``). No loose name or kwarg heuristics.
        if name and name.endswith("size_cell"):
            self._mark(self.sized_scopes)
        if name == "body_byte_counts":
            self._mark(self.counted_scopes)
        if name in ("render_agent_table", "_render_toon_table"):
            for kw in node.keywords:
                if kw.arg == "schema":
                    self.sites.setdefault(
                        f"{self.rel}::{'.'.join(self.stack)}", set()
                    ).update(_schema_columns(kw.value))
        self.generic_visit(node)


def _schema_columns(node: ast.AST) -> set[str]:
    """Constant strings in a schema list/tuple literal (empty when the
    schema is a variable — treated as no column info)."""
    if isinstance(node, (ast.List, ast.Tuple)):
        return {
            elt.value
            for elt in node.elts
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
        }
    return set()


def _is_size_col(col: str) -> bool:
    """The size column — bare ``size`` or a labelled variant carrying the
    unit (``size [kB] (default 1kB)`` on the row listings, gr573411)."""
    return col == "size" or col.startswith("size ")


def _scan() -> tuple[dict[str, set[str]], set[str], set[str], set[str]]:
    """``(render_agent_table sites -> schema cols, sized scopes,
    sites whose schema carries a size column, body_byte_counts
    scopes)``."""
    sites: dict[str, set[str]] = {}
    sized: set[str] = set()
    sized_schemas: set[str] = set()
    counted: set[str] = set()
    for f in sorted(SRC.rglob("*.py")):
        rel = str(f.relative_to(SRC))
        v = _SiteVisitor(rel)
        tree = ast.parse(f.read_text(encoding="utf-8"))
        v.visit(tree)
        for site, cols in v.sites.items():
            sites.setdefault(site, set()).update(cols)
            if any(_is_size_col(c) for c in cols):
                sized_schemas.add(site)
        sized |= v.sized_scopes
        counted |= v.counted_scopes
    return sites, sized, sized_schemas, counted


def _covered(site: str, sized: set[str], sized_schemas: set[str]) -> bool:
    """A pin ``file::<name>`` holds when a sized scope in that file is
    ``<name>`` itself or a ``Class.<name>`` method — nested helpers are
    already credited to every enclosing scope by ``_mark`` — or when a
    ``render_agent_table`` site there carries a size column."""
    rel, _, name = site.partition("::")
    for k in sized | sized_schemas:
        krel, _, kname = k.partition("::")
        if krel != rel:
            continue
        if kname == name or kname.endswith("." + name):
            return True
    return False


def test_sized_renderers_still_carry_a_size() -> None:
    sites, sized, sized_schemas, _counted = _scan()
    missing = {s for s in _SIZED_SITES if not _covered(s, sized, sized_schemas)}
    assert not missing, (
        f"renderer(s) in the size contract lost their size_cell/size "
        f"column: {sorted(missing)} — restore the size or remove the "
        "pin (and say why in the commit body)"
    )


def _norm(site: str) -> str:
    """``file::Class.method`` → ``file::method`` — exemptions key on the
    leaf function, same as the pins."""
    rel, _, name = site.partition("::")
    return f"{rel}::{name.split('.')[-1]}"


def test_loaded_content_runs_no_bulk_size_query() -> None:
    for site in _NEVER_QUERY:
        rel, name = site.split("::")
        tree = ast.parse((SRC / rel).read_text(encoding="utf-8"))
        assert any(
            isinstance(n, ast.FunctionDef) and n.name == name for n in ast.walk(tree)
        ), site
    _sites, _sized, _schemas, counted = _scan()
    bad = {s for s in _NEVER_QUERY if _covered(s, counted, set())}
    assert not bad, (
        f"renderers with loaded content requested extra reads: {sorted(bad)}"
    )


def test_new_fetchable_tables_carry_size_or_are_exempt() -> None:
    sites, _sized, sized_schemas, _counted = _scan()
    bad: dict[str, set[str]] = {}
    stale = set(_EXEMPT)
    for site, cols in sites.items():
        if not cols & _IDISH:
            continue
        if site in sized_schemas or any(_is_size_col(c) for c in cols):
            continue
        norm = _norm(site)
        if norm in _EXEMPT:
            stale.discard(norm)
            continue
        bad[site] = cols
    assert not bad, (
        f"fetchable-row table(s) without a size column and without an "
        f"exemption: {bad} — add a ``size`` column (stored lengths only) "
        "or pin an exemption with a reason in _EXEMPT"
    )
    assert not stale, (
        f"_EXEMPT entries that no longer exist or now carry a size: "
        f"{sorted(stale)} — drop them"
    )
