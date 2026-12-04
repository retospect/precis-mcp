"""Freeze the corpus of Stage D, and check the committed file against git.

``tests/test_mcpd_equivalence.py`` reads the old-form calls it compares from a
committed file, ``tests/data/mcpd_equivalence_corpus.json``, so it runs with or
without git. This module is the part that needs git: it reads the skill files
of one commit from the repository and writes that file, and its one test
freezes the recorded base commit again and compares.

``uv run --frozen python -m tests.test_mcpd_equivalence_freeze --write [--ref REF]``
freezes the corpus again. Once the cutover has removed the old form from the
skills there is nothing left to freeze: keep the file as it is.

The module imports nothing from ``tests.test_mcpd_equivalence``: that module
builds its cases from the corpus file as it is imported, and the first write
runs with no file to read.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Sequence
from typing import Any

import pytest

from precis.mcpd.translate import find_old_calls
from precis.skill_audit import call_tail, negative_tail
from tests._repo_git import needs_repo_git
from tests._skill_roots import ROOT, skill_roots

#: every git call here reads this checkout's repository
pytestmark = needs_repo_git

#: the frozen old-form calls of the base commit's skill files
CORPUS_FILE = ROOT / "tests" / "data" / "mcpd_equivalence_corpus.json"
#: the ref ``--write`` freezes when none is given: where the branch left it
UPSTREAM_REF = "origin/main"


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout


def freeze(ref: str, roots: Sequence[str] | None = None) -> dict[str, Any]:
    """The corpus file's content for ``ref``: its commit, the skill roots, and
    one row per old-form call of its skill files, in path then text order.

    A row is kept whether or not the translator takes the call, and whether or
    not the file is still in the checkout: both are decided as the equivalence
    test runs."""
    base = _git("rev-parse", "--verify", f"{ref}^{{commit}}").strip()
    roots = list(roots or (r.relative_to(ROOT).as_posix() for r in skill_roots()))
    listed = _git("ls-tree", "-r", "--name-only", base, "--", *roots).split("\n")
    calls: list[dict[str, Any]] = []
    for path in sorted(p for p in listed if p.endswith(".md")):
        if path.rsplit("/", 1)[-1].startswith("__"):
            continue  # skill_files() leaves these out
        text = _git("show", f"{base}:{path}")
        for span in find_old_calls(text):
            calls.append(
                {
                    "path": path,
                    "line": text.count("\n", 0, span.start) + 1,
                    "verb": span.verb,
                    "text": text[span.start : span.end],
                    "rejected": negative_tail(call_tail(text, span.end)),
                }
            )
    return {"base": base, "roots": roots, "calls": calls}


def _dump(frozen: dict[str, Any]) -> str:
    """One call per line, so a change to the file reads as a diff."""
    rows = ",\n".join(
        "    " + json.dumps(row, ensure_ascii=False) for row in frozen["calls"]
    )
    return (
        "{\n"
        f'  "base": {json.dumps(frozen["base"])},\n'
        f'  "roots": {json.dumps(frozen["roots"])},\n'
        f'  "calls": [\n{rows}\n  ]\n'
        "}\n"
    )


def _write(argv: Sequence[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m tests.test_mcpd_equivalence_freeze",
        description=(
            f"Freeze the old-form calls of a ref's skill files into {CORPUS_FILE.name}. "
            "Needs git: it reads the ref's skill files from the repository."
        ),
    )
    parser.add_argument("--write", action="store_true", required=True)
    parser.add_argument(
        "--ref",
        help=(
            f"the commit to freeze (default: where this branch left {UPSTREAM_REF}, "
            f"`git merge-base {UPSTREAM_REF} HEAD`)"
        ),
    )
    args = parser.parse_args(argv)
    ref = args.ref or _git("merge-base", UPSTREAM_REF, "HEAD").strip()
    frozen = freeze(ref)
    CORPUS_FILE.write_text(_dump(frozen), encoding="utf-8")
    print(f"froze {len(frozen['calls'])} calls of {frozen['base']}")


def test_committed_corpus_is_what_its_base_commit_gives() -> None:
    recorded = json.loads(CORPUS_FILE.read_text(encoding="utf-8"))
    base = recorded["base"]
    have = subprocess.run(
        ["git", "cat-file", "-e", f"{base}^{{commit}}"],
        cwd=ROOT,
        capture_output=True,
        check=False,
    )
    if have.returncode != 0:
        pytest.skip(
            f"base commit {base[:12]} is not in this repository (shallow clone)"
        )
    fresh = freeze(base, recorded["roots"])
    if fresh == recorded:
        return
    old, new = recorded["calls"], fresh["calls"]
    first = next(
        (i for i, (a, b) in enumerate(zip(old, new, strict=False)) if a != b),
        min(len(old), len(new)),
    )
    pytest.fail(
        f"{CORPUS_FILE.name} is not what {base[:12]} gives: {len(old)} rows "
        f"recorded, {len(new)} found, first difference at row {first}. Freeze "
        f"it again with `uv run --frozen python -m tests.test_mcpd_equivalence_freeze "
        f"--write --ref {base}`"
    )


if __name__ == "__main__":
    _write(sys.argv[1:])
