#!/usr/bin/env -S uv run python
"""``scripts/ship --quick`` checks changed files and direct importers in src/tests.

A changed source signature can type-check on its own and break an unchanged
caller. Ruff's static import graph supplies the reverse edges that mypy
doesn't follow. Use the same target set for mypy and its diagnostic filter
so errors in unrelated dependencies can still wait for the release gate.

Usage: ``python scripts/lib/mypy_changed.py FILE...`` (run from the repo
root, as the gate does). Exit 0: no error in the selected files. Exit 1: at
least one (printed, with its ``note:`` / source-context lines). Exit 2: mypy
or import discovery failed.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable

#: ``path:line: error: ...`` / ``path:line:col: note: ...``.
_DIAG = re.compile(r"^(?P<path>[^\s:][^:]*):\d+(?::\d+)?: (?P<sev>error|note|warning):")


#: Hard cap on the mypy subprocess; a timeout is exit 2, never a verdict.
_MYPY_TIMEOUT_S = 600


def _norm(path: str) -> str:
    return os.path.normpath(path)


def _direct_importers(sources: list[str]) -> set[str]:
    proc = subprocess.run(
        [
            "ruff",
            "analyze",
            "graph",
            "--direction",
            "dependents",
            "--type-checking-imports",
            "src",
            "tests",
        ],
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=60,
    )
    graph: dict[str, list[str]] = json.loads(proc.stdout)
    return {
        caller
        for source in sources
        for caller in graph[source]
        if caller.endswith((".py", ".pyi"))
    }


def filter_diagnostics(output: str, targets: Iterable[str]) -> list[str]:
    """The mypy output lines that belong to the selected targets.

    Keep each matching diagnostic with its indented continuation lines.
    Return them only when at least one target has an error.
    """
    want = {_norm(p) for p in targets}
    kept: list[str] = []
    errors = 0
    keeping = False
    for line in output.splitlines():
        m = _DIAG.match(line)
        if m is None:
            if keeping and line.startswith((" ", "\t")):
                kept.append(line)
            continue
        keeping = _norm(m.group("path")) in want
        if keeping:
            kept.append(line)
            errors += m.group("sev") == "error"
    return kept if errors else []


def main(argv: list[str]) -> int:
    files = [_norm(path) for path in argv[1:]]
    if not files:
        print("mypy_changed: no files given -- nothing to check")
        return 0
    sources = [path for path in files if path.startswith("src/")]
    importers: set[str] = set()
    if sources:
        try:
            importers = _direct_importers(sources).difference(files)
        except subprocess.CalledProcessError as exc:
            print(f"mypy_changed: Ruff import graph failed: {exc.stderr}")
            return 2
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            print(f"mypy_changed: could not read Ruff import graph: {exc}")
            return 2
    targets = [*files, *sorted(importers)]
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "mypy", *targets],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=_MYPY_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        print(f"mypy_changed: mypy timed out after {_MYPY_TIMEOUT_S}s")
        return 2
    out = proc.stdout + proc.stderr
    if proc.returncode not in (0, 1):
        sys.stdout.write(out)
        print(f"mypy_changed: mypy itself failed (exit {proc.returncode})")
        return 2
    mine = filter_diagnostics(out, targets)
    if mine:
        print("\n".join(mine))
        print(
            "mypy_changed: type errors in selected files -- reproduce: "
            f"uv run mypy {' '.join(targets)}"
        )
        return 1
    others = sum(1 for ln in out.splitlines() if ": error:" in ln)
    note = f"; {others} error(s) in unchanged imported files ignored" if others else ""
    print(
        f"mypy_changed: {len(files)} changed file(s), {len(importers)} importer(s) clean{note}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
