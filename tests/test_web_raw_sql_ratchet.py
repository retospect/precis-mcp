"""Raw SQL in the web package may only shrink (module-split preparation).

``src/precis_web`` is a surface: after the split it reaches data through the
owning module's interface, not through its own cursor. Until then this pins
the textual ``.execute(`` call sites per file so the count cannot grow.

The scan is plain text (``.execute(`` occurrences in ``*.py``), so a mention
in a comment or docstring counts too; that keeps it line-shift proof and
fast. The baseline is ``tests/data/web_raw_sql_baseline.txt``, keyed
``file count``:

* a new file or a raised count fails: put the query behind a store or
  module function and call that from the route;
* a dropped count or a file leaving the list fails until the baseline is
  lowered: ``uv run python -m tests.test_web_raw_sql_ratchet --write``
  (it refuses to add or raise an entry).
"""

from __future__ import annotations

import sys
from pathlib import Path

from tests import _shrink_only
from tests._policy_scan import read_text, walk_files

ROOT = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).resolve().parent / "data" / "web_raw_sql_baseline.txt"
NEEDLE = ".execute("

HEADER = """\
Raw SQL call sites (textual `.execute(`) per file under src/precis_web.
Shrink-only ratchet: tests/test_web_raw_sql_ratchet.py. A new file or a
higher count fails; a lower count fails until this list is lowered.
Format: <path> <count>. Regenerate (lowers only):
  uv run python -m tests.test_web_raw_sql_ratchet --write
paper-text-gate: allow — generated list of code paths, not paper text
"""


def scan(root: Path = ROOT) -> dict[str, int]:
    """``{repo-relative file: `.execute(` count}`` under ``src/precis_web``."""
    out: dict[str, int] = {}
    for path in walk_files(root / "src" / "precis_web", "*.py"):
        n = read_text(path).count(NEEDLE)
        if n:
            out[path.relative_to(root).as_posix()] = n
    return out


def test_scan_counts_execute_sites_per_file(tmp_path: Path) -> None:
    web = tmp_path / "src" / "precis_web" / "routes"
    web.mkdir(parents=True)
    (web / "a.py").write_text(
        "cur.execute('SELECT 1')\nconn.execute(q)\n", encoding="utf-8"
    )
    (web / "b.py").write_text("cur.executemany(q, rows)\n", encoding="utf-8")
    other = tmp_path / "src" / "precis"
    other.mkdir()
    (other / "c.py").write_text("cur.execute('SELECT 1')\n", encoding="utf-8")
    assert scan(tmp_path) == {"src/precis_web/routes/a.py": 2}


def test_web_raw_sql_only_shrinks() -> None:
    assert (ROOT / "src" / "precis_web").is_dir(), "src/precis_web moved: repoint"
    _shrink_only.assert_shrink_only(
        scan(),
        _shrink_only.load(BASELINE),
        what="Raw SQL in src/precis_web",
        fix="Put the query behind a store or module function and call that.",
        test_file=Path(__file__).name,
    )


if __name__ == "__main__":
    _shrink_only.main(
        sys.argv, scan=scan, baseline=BASELINE, header=HEADER, counts=True
    )
