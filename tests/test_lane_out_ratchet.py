"""Only :mod:`precis.utils.llm.lane_out` reads a park column (gr8888343).

"A lane is out until T" lived in two columns no reader joined: the slice
pickers read ``llm_account.parked_reason``, the router read
``external_rate_limits.parked_until``, and a quota-parked codex pool kept
receiving reviews. ``lane_out`` now owns the fact; this scan (``ast`` over
``src/**/*.py``, every package) fails on any attribute read ``x.parked_until`` /
``x.parked_reason`` or ``getattr(x, "parked_…")`` elsewhere.

:data:`ALLOWED` names the files that read the same column name for a
different fact, each with its reason. A new reader asks ``lane_out``
(``lane_out``, ``lane_out_until``, ``account_out``, ``pool_out_until``,
``health_reason``) instead of joining this list.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COLUMNS = frozenset({"parked_until", "parked_reason"})
OWNER = "src/precis/utils/llm/lane_out.py"

#: Files that read a park column of another fact, with the reason.
ALLOWED: dict[str, str] = {
    # ``host:`` outbound rows of ``external_rate_limits`` (outbound_policy
    # D1): the per-netloc HTTP park gate, not an LLM lane or pool.
    "src/precis/utils/outbound_policy.py": "host: outbound row park gate",
}


def _reads(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    lines: list[int] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr in COLUMNS
            and isinstance(node.ctx, ast.Load)
        ) or (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"getattr", "hasattr"}
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in COLUMNS
        ):
            lines.append(node.lineno)
    return sorted(lines)


def scan(root: Path = ROOT) -> dict[str, list[int]]:
    """``{repo-relative file: [line, …]}`` of park-column reads."""
    out: dict[str, list[int]] = {}
    for path in sorted((root / "src").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "parked_until" not in text and "parked_reason" not in text:
            continue
        found = _reads(path)
        if found:
            out[path.relative_to(root).as_posix()] = found
    return out


def test_scan_sees_attribute_and_getattr_reads(tmp_path: Path) -> None:
    pkg = tmp_path / "src" / "precis"
    pkg.mkdir(parents=True)
    (pkg / "a.py").write_text(
        "def f(p):\n    return p.parked_until\n", encoding="utf-8"
    )
    (pkg / "b.py").write_text(
        "def f(a):\n    return getattr(a, 'parked_reason', None)\n", encoding="utf-8"
    )
    (pkg / "c.py").write_text(
        "# p.parked_until in a comment\n"
        "def f(lane, replace):\n"
        "    '''docstring: x.parked_reason'''\n"
        "    return replace(lane, parked_reason='auth:x')\n",
        encoding="utf-8",
    )
    assert scan(tmp_path) == {"src/precis/a.py": [2], "src/precis/b.py": [2]}


def test_only_lane_out_reads_a_park_column() -> None:
    found = scan()
    assert OWNER in found, "the owner must still read the columns"
    stray = {
        path: lines for path, lines in found.items() if path not in {OWNER, *ALLOWED}
    }
    assert not stray, (
        "read the lane/pool park through precis.utils.llm.lane_out "
        f"(gr8888343), not the column: {stray}"
    )


def test_allowlist_has_no_stale_entries() -> None:
    found = scan()
    stale = sorted(path for path in ALLOWED if path not in found)
    assert not stale, f"drop these from ALLOWED, they no longer read a column: {stale}"
