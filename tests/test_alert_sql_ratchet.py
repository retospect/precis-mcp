"""SQL that selects alert rows outside the alert module may only shrink.

Alert rows are read through ``precis.alerts`` (``list_open_alerts``,
``open_alert_sources``, ...), which answers from the layout that took the
raise: old rows, the stood-down ledger, or the core kind. A query of its own
reads one backend while the writer used another (gr8888068). Only
``src/precis/alerts.py`` and ``src/precis/handlers/alert.py`` may name the
alert rows; elsewhere a SQL string literal that selects ``kind = 'alert'``
rows or reads ``alert_source`` counts against :data:`BASELINE`, the sites
that exist today. A file may not gain a site and the table may not list a
file that no longer has one, so the count can only go down: lower the number
(or delete the line) in the commit that removes a site.

Docstrings and comments are not SQL and are ignored.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
OWNERS = frozenset({"src/precis/alerts.py", "src/precis/handlers/alert.py"})

#: Per-file count of alert-selecting SQL literals outside the owners.
BASELINE: dict[str, int] = {
    "src/precis/cli/schema_doc.py": 1,
    "src/precis/handlers/job.py": 3,
    "src/precis/jobrows/live/planning.py": 1,
    "src/precis/jobrows/live/queue.py": 1,
    "src/precis/quest/loop.py": 1,
    "src/precis/store/_cache_ops.py": 1,
    "src/precis/store/_mappers.py": 2,
    "src/precis/todorows/data.py": 3,
    "src/precis/todorows/queues.py": 2,
    "src/precis/workers/doctor_report.py": 1,
    # The alert_backlog_rot check (age and rule id of open alerts).
    "src/precis/workers/health_digest.py": 1,
    "src/precis_web/nav.py": 1,
    "src/precis_web/routes/alerts.py": 1,
}

_ALERT_ROWS = re.compile(r"kind\s*=\s*'alert'|\balert_source\b", re.I)
_SQL = re.compile(r"\b(select|from|join|where|update|insert)\b", re.I)


def _docstrings(tree: ast.AST) -> set[int]:
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
            ):
                found.add(id(body[0].value))
    return found


def _literals(tree: ast.AST) -> list[str]:
    """Each string expression once: an f-string's parts are one literal."""
    skip = _docstrings(tree)
    out: list[str] = []
    inside: set[int] = set()
    for node in ast.walk(tree):
        if id(node) in inside or id(node) in skip:
            continue
        if isinstance(node, ast.JoinedStr):
            inside.update(id(part) for part in ast.walk(node) if part is not node)
            out.append(
                "".join(
                    part.value
                    if isinstance(part, ast.Constant) and isinstance(part.value, str)
                    else "?"
                    for part in node.values
                )
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.append(node.value)
    return out


def alert_sql_sites() -> dict[str, int]:
    sites: dict[str, int] = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel in OWNERS:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        count = sum(
            1
            for text in _literals(tree)
            if _ALERT_ROWS.search(text) and _SQL.search(text)
        )
        if count:
            sites[rel] = count
    return sites


def test_no_new_alert_sql_outside_the_alert_module() -> None:
    found = alert_sql_sites()
    grown = {
        rel: (BASELINE.get(rel, 0), n)
        for rel, n in found.items()
        if n > BASELINE.get(rel, 0)
    }
    assert not grown, (
        "alert rows are read through precis.alerts (list_open_alerts, "
        "open_alert_sources ...), not by SQL of your own; new or grown sites "
        f"(baseline, found): {grown}"
    )


def test_the_baseline_lists_only_what_remains() -> None:
    found = alert_sql_sites()
    stale = {
        rel: (n, found.get(rel, 0))
        for rel, n in BASELINE.items()
        if found.get(rel, 0) < n
    }
    assert not stale, (
        "alert SQL sites were removed: lower BASELINE in "
        f"tests/test_alert_sql_ratchet.py (baseline, found): {stale}"
    )
