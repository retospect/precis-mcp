"""Gripe rows inserted outside the gripe handler may only shrink.

A gripe is the gripe handler's kind: ``src/precis/handlers/gripe.py`` owns
its defaults, dedup, filing origin and tags. Workers and other packages
that file one by calling ``insert_ref(kind="gripe", ...)`` themselves each
re-implement a slice of that, and after the module split they would write
another module's rows. This pins the files that do so today.

The scan is ``ast``: a call to a function or method named ``insert_ref``
with the literal keyword ``kind="gripe"``, in ``src/**/*.py``. A ``kind``
passed as a variable is not seen. The baseline is
``tests/data/gripe_insert_baseline.txt``, keyed ``file count``:

* a new file or a raised count fails: file the gripe through the gripe
  handler's own entry point instead;
* a dropped count or a file leaving the list fails until the baseline is
  lowered: ``uv run python -m tests.test_gripe_insert_ratchet --write``
  (it refuses to add or raise an entry).
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

from tests import _shrink_only
from tests._policy_scan import read_text, walk_files

ROOT = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).resolve().parent / "data" / "gripe_insert_baseline.txt"
#: The allowed home of gripe inserts; never listed.
OWNER = "src/precis/handlers/gripe.py"

HEADER = """\
Files that insert gripe rows themselves: `insert_ref(kind="gripe", ...)`
calls outside src/precis/handlers/gripe.py, per file under src/.
Shrink-only ratchet: tests/test_gripe_insert_ratchet.py. A new file or a
higher count fails; a lower count fails until this list is lowered.
Format: <path> <count>. Regenerate (lowers only):
  uv run python -m tests.test_gripe_insert_ratchet --write
paper-text-gate: allow — generated list of code paths, not paper text
"""


def count_gripe_inserts(source: str) -> int:
    """``insert_ref(..., kind="gripe", ...)`` calls in ``source``."""
    if "insert_ref" not in source:
        return 0
    n = 0
    for node in ast.walk(_shrink_only.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name != "insert_ref":
            continue
        n += sum(
            1
            for kw in node.keywords
            if kw.arg == "kind"
            and isinstance(kw.value, ast.Constant)
            and kw.value.value == "gripe"
        )
    return n


def scan(root: Path = ROOT) -> dict[str, int]:
    """``{repo-relative file: gripe insert count}`` under ``src``."""
    out: dict[str, int] = {}
    for path in walk_files(root / "src", "*.py"):
        rel = path.relative_to(root).as_posix()
        if rel == OWNER:
            continue
        n = count_gripe_inserts(read_text(path))
        if n:
            out[rel] = n
    return out


def test_count_sees_literal_gripe_kind_only() -> None:
    source = (
        "store.insert_ref(kind='gripe', title=t)\n"
        'insert_ref(\n    title=t,\n    kind="gripe",\n)\n'
        "store.insert_ref(kind='todo', title=t)\n"
        "store.insert_ref(kind=kind, title=t)\n"
        "# insert_ref(kind='gripe')\n"
    )
    assert count_gripe_inserts(source) == 2


def test_scan_skips_the_gripe_handler(tmp_path: Path) -> None:
    handlers = tmp_path / "src" / "precis" / "handlers"
    workers = tmp_path / "src" / "precis" / "workers"
    handlers.mkdir(parents=True)
    workers.mkdir(parents=True)
    call = "store.insert_ref(kind='gripe', title='x')\n"
    (handlers / "gripe.py").write_text(call, encoding="utf-8")
    (workers / "filer.py").write_text(call, encoding="utf-8")
    assert scan(tmp_path) == {"src/precis/workers/filer.py": 1}


def test_gripe_inserts_outside_the_handler_only_shrink() -> None:
    assert (ROOT / OWNER).is_file(), f"{OWNER} moved: repoint OWNER"
    _shrink_only.assert_shrink_only(
        scan(),
        _shrink_only.load(BASELINE),
        what="Gripe inserts outside the gripe handler",
        fix="File the gripe through the gripe handler, not insert_ref.",
        test_file=Path(__file__).name,
    )


if __name__ == "__main__":
    _shrink_only.main(
        sys.argv, scan=scan, baseline=BASELINE, header=HEADER, counts=True
    )
