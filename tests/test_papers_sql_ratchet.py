"""SQL on the papers tables from outside the papers code may only shrink.

The papers module owns the tables in ``PAPERS_TABLES``. A query on one of
them written in another module (the store's DAO files, a web route, a
worker of another module) is a dependency on the papers schema that no
import shows; after the module split it would cross a schema boundary.
This pins the files that carry such a query today.

The scan is plain text over ``src/**/*.py``: ``FROM`` or ``JOIN`` followed
by a papers table (optionally ``public.``-qualified), case-insensitive,
skipping ``DELETE FROM``. It measures reads as text only: generated SQL
and method calls escape it, and prose that says "from pdfs" matches. A
file is papers code when its path starts with an entry of
``tests/data/papers_owned_paths.txt``; that list and ``PAPERS_TABLES``
change when a file or a table is assigned to or away from papers.

The baseline is ``tests/data/papers_sql_baseline.txt``, keyed
``file count``:

* a new file or a raised count fails: ask the papers code for the data
  (a function in a papers-owned file) instead of querying its tables;
* a dropped count or a file leaving the list fails until the baseline is
  lowered: ``uv run python -m tests.test_papers_sql_ratchet --write``
  (it refuses to add or raise an entry).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from tests import _shrink_only
from tests._policy_scan import read_text, walk_files

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(__file__).resolve().parent / "data"
BASELINE = DATA / "papers_sql_baseline.txt"
OWNED_PATHS = DATA / "papers_owned_paths.txt"

#: Tables the papers module owns (the 46 of the module-split review).
PAPERS_TABLES = (
    "anki_highlight_context",
    "anki_known_undo",
    "chase_coverage",
    "chunk_citations",
    "chunk_corrections",
    "chunk_events",
    "chunk_review",
    "claim_embeddings",
    "cluster_assignments",
    "cluster_cells",
    "cluster_runs",
    "considerations",
    "edgar_watch_downloads",
    "edgar_watches",
    "evidence_anchors",
    "inbound_ground_backfilled",
    "inbound_ground_budget",
    "inbound_grounded",
    "learning_activity",
    "learning_events",
    "learning_settings",
    "nanopub_artifacts",
    "nanopub_mirror",
    "nanopub_mirror_edges",
    "nanopub_ots_batches",
    "nanopub_ots_leaves",
    "nanopub_ots_proofs",
    "nanopub_publish",
    "nanopub_supersessions",
    "nanopub_trust_allowlist",
    "news_sources",
    "openalex_cite_edges",
    "openalex_snapshot_files",
    "paper_authors",
    "paper_bib_entries",
    "patent_watches",
    "pdf_locations",
    "pdfs",
    "provenance_rw_cache",
    "provenance_rw_sync",
    "ref_embeddings",
    "retraction_notice_sources",
    "retraction_notices",
    "retraction_use_verdicts",
    "s2_neighbors",
    "venue_metrics",
)

_QUERY = re.compile(
    r"\b(?:FROM|JOIN)\s+(?:public\.)?(" + "|".join(PAPERS_TABLES) + r")\b",
    re.IGNORECASE,
)
_DELETE_BEFORE = re.compile(r"delete\s+$", re.IGNORECASE)

HEADER = """\
Files outside the papers code with SQL on a papers table: textual FROM or
JOIN (not DELETE FROM) on a table in PAPERS_TABLES, per file under src/.
Papers code is every path under tests/data/papers_owned_paths.txt.
Shrink-only ratchet: tests/test_papers_sql_ratchet.py. A new file or a
higher count fails; a lower count fails until this list is lowered.
Format: <path> <count>. Regenerate (lowers only):
  uv run python -m tests.test_papers_sql_ratchet --write
paper-text-gate: allow — generated list of code paths, not paper text
"""


def count_papers_queries(text: str) -> int:
    """``FROM``/``JOIN`` sites on a papers table in ``text``."""
    return sum(
        1
        for match in _QUERY.finditer(text)
        if not _DELETE_BEFORE.search(text, max(0, match.start() - 15), match.start())
    )


def owned_paths() -> tuple[str, ...]:
    """Repo-relative path prefixes of the papers code."""
    return tuple(_shrink_only.load(OWNED_PATHS))


def scan(root: Path = ROOT, owned: tuple[str, ...] | None = None) -> dict[str, int]:
    """``{repo-relative non-papers file: papers query count}`` under ``src``."""
    prefixes = owned_paths() if owned is None else owned
    out: dict[str, int] = {}
    for path in walk_files(root / "src", "*.py"):
        rel = path.relative_to(root).as_posix()
        if rel.startswith(prefixes):
            continue
        n = count_papers_queries(read_text(path))
        if n:
            out[rel] = n
    return out


def test_count_matches_reads_not_deletes() -> None:
    text = (
        "SELECT sha FROM pdfs WHERE x\n"
        "select 1 from public.pdf_locations l\n"
        "LEFT JOIN\n    paper_authors pa ON true\n"
        "DELETE FROM pdfs WHERE x\n"
        "SELECT 1 FROM pdfs_archive\n"
        "SELECT 1 FROM refs\n"
    )
    assert count_papers_queries(text) == 3


def test_scan_skips_papers_owned_paths(tmp_path: Path) -> None:
    pkg = tmp_path / "src" / "precis"
    (pkg / "nanopub").mkdir(parents=True)
    (pkg / "store").mkdir()
    query = 'Q = "SELECT sha FROM pdfs"\n'
    for name in ("nanopub/state.py", "store/_pdf_ops.py", "paper_dump.py"):
        (pkg / name).write_text(query, encoding="utf-8")
    owned = ("src/precis/nanopub/", "src/precis/paper_dump.py")
    assert scan(tmp_path, owned) == {"src/precis/store/_pdf_ops.py": 1}


def test_papers_owned_paths_are_repo_relative_src_paths() -> None:
    owned = owned_paths()
    assert owned, f"{OWNED_PATHS.name} is empty: every file would count as outside"
    bad = [p for p in owned if not p.startswith("src/") or not p.endswith((".py", "/"))]
    assert not bad, f"not a src/ file or directory prefix: {bad}"


def test_papers_sql_outside_papers_only_shrinks() -> None:
    _shrink_only.assert_shrink_only(
        scan(),
        _shrink_only.load(BASELINE),
        what="SQL on papers tables outside the papers code",
        fix="Ask a papers-owned function for the data instead.",
        test_file=Path(__file__).name,
    )


if __name__ == "__main__":
    _shrink_only.main(
        sys.argv, scan=scan, baseline=BASELINE, header=HEADER, counts=True
    )
