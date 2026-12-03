"""Imports of the command-line package from outside it may only shrink.

``precis.cli`` is a composition root: it wires handlers, workers and the
store into commands. A handler or worker that imports from it has the
dependency backwards, and after the module split would pull every module
the command line knows into its own import closure. This pins the files
outside ``src/precis/cli/`` that import ``precis.cli`` today.

The scan is ``ast`` over ``src/**/*.py``: any ``import precis.cli...`` or
``from precis.cli... import`` (module-scope, function-local or under
``TYPE_CHECKING``; relative forms resolved). The baseline is
``tests/data/cli_import_baseline.txt``, one file per line:

* a new file fails: move the shared function out of ``precis.cli`` into
  the package that owns the logic and import it from there;
* a listed file that stopped importing ``precis.cli`` fails until the
  baseline is lowered: ``uv run python -m tests.test_cli_import_ratchet
  --write`` (it refuses to add an entry).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from tests import _shrink_only
from tests._policy_scan import read_text, walk_files

ROOT = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).resolve().parent / "data" / "cli_import_baseline.txt"
PACKAGE = "precis.cli"
PACKAGE_DIR = "src/precis/cli/"
_MENTIONS_CLI = re.compile(r"\bcli\b")

HEADER = """\
Files outside src/precis/cli/ that import from precis.cli, under src/.
Shrink-only ratchet: tests/test_cli_import_ratchet.py. A new file fails;
a file that stopped importing precis.cli fails until it is removed here.
Format: <path>. Regenerate (lowers only):
  uv run python -m tests.test_cli_import_ratchet --write
paper-text-gate: allow — generated list of code paths, not paper text
"""


def scan(root: Path = ROOT) -> dict[str, int]:
    """``{repo-relative file: 1}`` for files importing ``precis.cli``."""
    src = root / "src"
    out: dict[str, int] = {}
    for path in walk_files(src, "*.py"):
        rel = path.relative_to(root).as_posix()
        # Every import form names ``cli``; skip the parse for files that don't.
        if rel.startswith(PACKAGE_DIR) or not _MENTIONS_CLI.search(read_text(path)):
            continue
        if any(
            name == PACKAGE or name.startswith(PACKAGE + ".")
            for name in _shrink_only.imported_modules(path, src)
        ):
            out[rel] = 1
    return out


def test_scan_sees_every_import_form(tmp_path: Path) -> None:
    pkg = tmp_path / "src" / "precis"
    (pkg / "cli").mkdir(parents=True)
    (pkg / "workers").mkdir()
    sources = {
        "cli/main.py": "from precis.cli import paper\n",
        "a.py": "import precis.cli.paper\n",
        "b.py": "def f():\n    from precis.cli.paper import run\n",
        "c.py": "from . import cli\n",
        "workers/d.py": "from ..cli.paper import run\n",
        "workers/e.py": "from precis import store\nimport precis.client\n",
        "f.py": "# from precis.cli import paper\n",
    }
    for name, text in sources.items():
        (pkg / name).write_text(text, encoding="utf-8")
    assert sorted(scan(tmp_path)) == [
        "src/precis/a.py",
        "src/precis/b.py",
        "src/precis/c.py",
        "src/precis/workers/d.py",
    ]


def test_cli_imports_from_outside_only_shrink() -> None:
    assert (ROOT / PACKAGE_DIR).is_dir(), f"{PACKAGE_DIR} moved: repoint this test"
    _shrink_only.assert_shrink_only(
        scan(),
        _shrink_only.load(BASELINE),
        what="Imports of precis.cli from outside src/precis/cli/",
        fix="Move the shared function into the package that owns the logic.",
        test_file=Path(__file__).name,
    )


if __name__ == "__main__":
    _shrink_only.main(
        sys.argv, scan=scan, baseline=BASELINE, header=HEADER, counts=False
    )
