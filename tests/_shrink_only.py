"""Shrink-only text baselines for the module-split coupling ratchets.

Five tests freeze a coupling each before precis is split into modules
(``test_web_raw_sql_ratchet``, ``test_gripe_insert_ratchet``,
``test_cli_import_ratchet``, ``test_papers_sql_ratchet``,
``test_store_outward_import_ratchet``). Each one scans the tree into
``{key: count}`` and compares it with a ``tests/data/*_baseline.txt`` file:

* a key that is not on the list, or a count above the listed one, fails:
  the coupling grew;
* a listed key that no longer offends, or offends less, fails until the
  list is lowered: every cleanup shows as the list getting shorter.

File format: ``#`` comment lines, then one ``<key>`` or ``<key> <count>``
per line, sorted. A missing count reads as 1 (presence lists).

Each test file is also its own regenerator: ``uv run python -m
tests.<test module> --write`` lowers the baseline and refuses to add or raise
an entry; with no flag it prints the current scan.
"""

from __future__ import annotations

import ast
import sys
import warnings
from collections.abc import Callable
from pathlib import Path

from tests._policy_scan import read_text


def parse(source: str) -> ast.Module:
    """``ast.parse`` without the scanned file's own ``SyntaxWarning``\\s (an
    invalid escape in product code is not this scan's finding)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(source)


def imported_modules(path: Path, src_root: Path) -> set[str]:
    """Absolute dotted names ``path`` imports, anywhere in the file.

    Module-scope, function-local and ``TYPE_CHECKING`` imports all count.
    ``from a.b import c`` yields both ``a.b`` and ``a.b.c`` (``c`` may be a
    submodule); relative imports resolve against ``path``'s package under
    ``src_root``.
    """
    package = list(path.relative_to(src_root).parts[:-1])
    out: set[str] = set()
    for node in ast.walk(parse(read_text(path))):
        if isinstance(node, ast.Import):
            out.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - (node.level - 1)]
                module = ".".join(base + ([node.module] if node.module else []))
            else:
                module = node.module or ""
            out.add(module)
            out.update(f"{module}.{alias.name}" for alias in node.names)
    return out


def load(path: Path) -> dict[str, int]:
    """Parse a baseline file into ``{key: count}``."""
    out: dict[str, int] = {}
    for raw in read_text(path).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        head, _, tail = line.rpartition(" ")
        if head and tail.isdigit():
            out[head.strip()] = int(tail)
        else:
            out[line] = 1
    return out


def render(header: str, entries: dict[str, int], *, counts: bool) -> str:
    """The baseline file text: ``header`` comment block plus sorted entries."""
    lines = [f"# {line}".rstrip() for line in header.strip().splitlines()]
    for key in sorted(entries):
        lines.append(f"{key} {entries[key]}" if counts else key)
    return "\n".join(lines) + "\n"


def problems(now: dict[str, int], base: dict[str, int]) -> tuple[list[str], list[str]]:
    """``(grown, stale)`` messages; both empty means the baseline is exact."""
    grown: list[str] = []
    stale: list[str] = []
    for key in sorted(now):
        have, allowed = now[key], base.get(key)
        if allowed is None:
            grown.append(f"{key}: new ({have})")
        elif have > allowed:
            grown.append(f"{key}: rose {allowed} -> {have}")
    for key in sorted(base):
        have = now.get(key, 0)
        if have == 0:
            stale.append(f"{key}: no longer offends, remove the line")
        elif have < base[key]:
            stale.append(f"{key}: fell {base[key]} -> {have}, lower the count")
    return grown, stale


def assert_shrink_only(
    now: dict[str, int], base: dict[str, int], *, what: str, fix: str, test_file: str
) -> None:
    """Fail when ``now`` grew past ``base`` or ``base`` holds stale entries."""
    grown, stale = problems(now, base)
    stem = test_file.removesuffix(".py")
    parts: list[str] = []
    if grown:
        parts.append(
            f"{what} grew. {fix} The baseline only shrinks; do not add to it.\n  "
            + "\n  ".join(grown)
        )
    if stale:
        parts.append(
            f"{what} shrank. Lower it: uv run python -m tests.{stem} --write\n  "
            + "\n  ".join(stale)
        )
    assert not parts, "\n".join(parts)


def main(
    argv: list[str],
    *,
    scan: Callable[[], dict[str, int]],
    baseline: Path,
    header: str,
    counts: bool,
) -> None:
    """``--write`` lowers ``baseline`` (never adds or raises); else print."""
    now = scan()
    if "--write" not in argv:
        sys.stdout.write(render(header, now, counts=counts))
        return
    if baseline.exists():
        grown, _ = problems(now, load(baseline))
        if grown:
            sys.exit("refusing to add or raise entries:\n  " + "\n  ".join(grown))
    baseline.write_text(render(header, now, counts=counts), encoding="utf-8")
    print(f"{baseline.name}: {len(now)} entries, {sum(now.values())} sites")
