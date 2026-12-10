"""No process may grow a new old-layout content write that ignores the copy.

After the copy (:func:`precis.content.is_copied`) the old content tables
(``refs``, ``chunks``, ``ref_tags``, ``tags``, ``links``) are frozen: the
service roles keep SELECT only, so a write there is refused by the database
(gr8888550: the heartbeat's llm-card advertise failed once a minute for days).

This sweep reads every Python module of every process under ``src/``
(workers, web, MCP server, CLI, bots and plugins) and finds each call of an
old Store content writer (:data:`WRITERS`). A call is *copy-aware* when the
function holding it, or a function enclosing that one, names a copy gate
(:data:`GATES`): it asks whether the database was copied, or whether the
kind is served on core, before choosing the old door. Detection is lexical
(names in the function's AST, no data flow), so it proves the question was
asked, not that the answer was honoured; the tests of each ported path
(the core test pattern, ``tests/test_gripe_validate_core.py``) prove that.

Allowed without a gate:

* :data:`EXEMPT` paths: the Store itself (it defines the doors), the copy
  runner, migrations and test kits.
* Legacy MCP kind handlers (``src/precis/handlers/``, ``src/precis/mcpd/``):
  on a copied database the kind gate never constructs a handler whose kind is
  not served on core (``tests/test_copied_database_gate.py``), so their
  writers are unreachable there.
* The residual baseline (``tests/data/old_layout_writer_baseline.json``):
  ungated call sites per file as of 9 Dec 2026. It may only shrink: a new
  ungated writer, or one more in a listed file, fails; a file that drops
  below its count fails until the baseline is lowered with
  ``uv run python -m tests.test_old_layout_writer_sweep --write``.
"""

from __future__ import annotations

import ast
import json
import sys
import warnings
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
BASELINE = ROOT / "tests/data/old_layout_writer_baseline.json"
REGENERATE = "uv run python -m tests.test_old_layout_writer_sweep --write"

#: Store doors that write the old content tables.
WRITERS = frozenset(
    {
        "insert_ref",
        "update_ref",
        "patch_ref_meta",
        "stamp_ref_meta",
        "stamp_ref_meta_entries",
        "retire_ref",
        "delete_ref",
        "remove_ref",
        "set_ref_title",
        "set_ref_owner",
        "replace_ref_text",
        "add_tag",
        "remove_tag",
        "add_link",
        "remove_link",
        "unlink_ref",
        "delete_links",
        "insert_chunks",
        "add_chunks",
        "retire_chunk",
        "patch_chunk_meta",
        "replace_body_chunk",
        "delete_body_chunk",
        "upsert_card_combined",
    }
)
#: Names whose use marks a function as asking about the copy.
GATES = frozenset(
    {
        "is_copied",
        "stood_down",
        "stood_down_on",
        "core_kind_for",
        "core_kinds",
        "on_core",
        "require_layout",
        "OldLayoutFrozen",
        "_OldTables",
        "copied",
    }
)
#: Paths (prefixes, relative to the repo) never swept.
EXEMPT = (
    "src/precis/store/",
    "src/precis/port/",
    "src/precis/migrations/",
    "src/precis/testing/",
    "src/precis/docstore/",
)
#: Legacy kind handlers: unreachable on a copied database unless served on core.
KIND_GATED = ("src/precis/handlers/", "src/precis/mcpd/")


def _names(node: ast.AST) -> set[str]:
    out: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            out.add(sub.id)
        elif isinstance(sub, ast.Attribute):
            out.add(sub.attr)
        elif isinstance(sub, ast.alias):
            out.add((sub.asname or sub.name).rsplit(".", 1)[-1])
    return out


class _Sweep(ast.NodeVisitor):
    def __init__(self) -> None:
        self.gated: list[bool] = []
        self.ungated = 0

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.gated.append(bool(_names(node) & GATES))
        self.generic_visit(node)
        self.gated.pop()

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in WRITERS
            and not any(self.gated)
        ):
            self.ungated += 1
        self.generic_visit(node)


def ungated_writer_calls(source: str) -> int:
    """How many old-layout writer calls in ``source`` ask no copy gate."""
    sweep = _Sweep()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)  # a module's own escapes
        tree = ast.parse(source)
    sweep.visit(tree)
    return sweep.ungated


def sweep_tree() -> dict[str, int]:
    """Ungated writer calls per swept file (files with none are left out)."""
    counts: Counter[str] = Counter()
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(EXEMPT) or rel.startswith(KIND_GATED):
            continue
        found = ungated_writer_calls(path.read_text(encoding="utf-8"))
        if found:
            counts[rel] = found
    return dict(sorted(counts.items()))


def _baseline() -> dict[str, int]:
    data = json.loads(BASELINE.read_text(encoding="utf-8"))
    return {str(k): int(v) for k, v in data.items()}


def test_no_new_ungated_old_layout_writer() -> None:
    tree, baseline = sweep_tree(), _baseline()
    grown = {
        path: (baseline.get(path, 0), count)
        for path, count in tree.items()
        if count > baseline.get(path, 0)
    }
    assert not grown, (
        "old-layout content writer called with no copy gate in the function "
        "(baseline, now): "
        f"{grown}. On a copied database the old tables are frozen; route the "
        "write through core (mcp_dispatch_pg Content) or ask "
        "precis.content.is_copied first."
    )


def test_baseline_matches_the_tree() -> None:
    tree, baseline = sweep_tree(), _baseline()
    shrunk = {
        path: (count, tree.get(path, 0))
        for path, count in baseline.items()
        if tree.get(path, 0) < count
    }
    assert not shrunk, f"lower the baseline ({REGENERATE}): {shrunk}"


def test_the_sweep_sees_gated_and_ungated_calls() -> None:
    assert ungated_writer_calls("def f(store):\n    store.update_ref(1)\n") == 1
    gated = (
        "def f(store):\n"
        "    if content.is_copied(store):\n"
        "        return\n"
        "    store.update_ref(1)\n"
    )
    assert ungated_writer_calls(gated) == 0
    nested = (
        "def f(store):\n"
        "    if stood_down(store):\n"
        "        return\n"
        "    def g():\n"
        "        store.insert_ref(kind='x')\n"
        "    g()\n"
    )
    assert ungated_writer_calls(nested) == 0
    assert ungated_writer_calls("content.edit(1, data={})\n") == 0


def test_the_llm_advertise_path_is_copy_aware() -> None:
    """gr8888550's path: the heartbeat's llm-card advertise asks the copy."""
    path = SRC / "precis/workers/llm_serving.py"
    assert ungated_writer_calls(path.read_text(encoding="utf-8")) == 0


if __name__ == "__main__":
    if sys.argv[1:] != ["--write"]:
        raise SystemExit(f"usage: {REGENERATE}")
    tree = sweep_tree()
    old = _baseline() if BASELINE.exists() else None
    if old is not None:
        grown = [p for p, c in tree.items() if c > old.get(p, 0)]
        if grown:
            raise SystemExit(f"refusing to raise the baseline: {grown}")
    BASELINE.write_text(json.dumps(tree, indent=2) + "\n", encoding="utf-8")
    print(f"{len(tree)} files, {sum(tree.values())} ungated calls")
