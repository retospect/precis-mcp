"""gr8888659 round 7, rule (i): a non-release factory land does not refuse
itself — the drift preflight's helper copy is lander state, written
OUTSIDE the land tree, so the pristine check that follows it (the harness
gate's) still finds nothing in the tree. Round 6 wrote it to
``scratch/lib/`` and every non-release land to main refused itself."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from precis.workers.job_types import land_slice

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX git")

_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t.invalid",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, **_ENV},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    """A land tree cloned from an origin whose main carries the helper,
    with ``scratch/`` ignored as in the real repository."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "--initial-branch=main")
    lib = origin / "scripts" / "lib"
    lib.mkdir(parents=True)
    (lib / "last_gated_main_sha.py").write_text("print('helper')\n", encoding="utf-8")
    (origin / ".gitignore").write_text("scratch/*\n", encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "main")
    tree = tmp_path / "slice-td1-land-j1"
    _git(tmp_path, "clone", "-q", str(origin), str(tree))
    return tree


def test_a_non_release_land_does_not_refuse_itself_after_the_drift_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_SLICE_OPS_DIR", str(tmp_path / "ops"))
    tree = _repo(tmp_path)
    assert land_slice._unclean_paths(tree) == []
    helper = land_slice._preflight_helper(tree)
    assert helper is not None
    assert not helper.resolve().is_relative_to(tree.resolve()), (
        "the drift helper was written into the land tree"
    )
    assert helper.resolve().is_relative_to((tmp_path / "ops").resolve())
    assert helper.read_text(encoding="utf-8") == "print('helper')\n"
    # the harness gate's pristine check right after it: nothing in the tree
    assert land_slice._unclean_paths(tree) == []
    assert not (tree / "scratch").exists()
