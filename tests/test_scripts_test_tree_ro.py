"""scripts/test mounts the tree read-only under ``PRECIS_TREE_RO=1`` (gr8888659).

A land's test step runs the branch's tests in the container; with the tree
mounted read-write a test could rewrite ``/app/scripts/ship``, which the
lander then ran host-side. The land sets ``PRECIS_TREE_RO=1``: ``/app`` is
read-only, the preflight stamp moves to ``/tmp``, and an interactive run
without the knob keeps the read-write mount. Runs the REAL ``scripts/test``
against the synthetic ``docker`` of ``tests/test_scripts_test_passenv.py``.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests.test_scripts_test_passenv import _run, _run_argv, _stage

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="the shipped bash script + fake docker are POSIX-only",
)


def _mounts(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]


def test_land_knob_mounts_the_tree_read_only(tmp_path: Path) -> None:
    tree = _stage(tmp_path)
    proc, calls = _run(tmp_path, tree, extra_env={"PRECIS_TREE_RO": "1"})
    assert proc.returncode == 0, proc.stderr
    argv = _run_argv(calls)
    assert f"{tree}:/app:ro" in _mounts(argv)
    assert f"{tree}:/app" not in _mounts(argv)
    i = argv.index("PRECIS_PREFLIGHT_STAMP=/tmp/precis-preflight")
    assert argv[i - 1] == "-e"


@pytest.mark.parametrize("value", [None, "0"])
def test_without_the_knob_the_tree_stays_read_write(
    tmp_path: Path, value: str | None
) -> None:
    tree = _stage(tmp_path)
    extra = {} if value is None else {"PRECIS_TREE_RO": value}
    proc, calls = _run(tmp_path, tree, extra_env=extra)
    assert proc.returncode == 0, proc.stderr
    argv = _run_argv(calls)
    assert f"{tree}:/app" in _mounts(argv)
    assert not [m for m in _mounts(argv) if m.endswith(":/app:ro")]
    assert not [a for a in argv if a.startswith("PRECIS_PREFLIGHT_STAMP=")]
