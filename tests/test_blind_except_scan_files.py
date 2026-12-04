"""Filesystem regressions for the blind-except ratchet's pruned walk."""

import errno
import subprocess
from collections.abc import Callable
from pathlib import Path
from unittest.mock import ANY, Mock

import pytest

from tests import test_blind_except_ratchet as ratchet
from tests._policy_scan import ScanIncomplete


def test_walk_preserves_python_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ratchet, "ROOT", tmp_path)
    tree = tmp_path / "src"
    tree.mkdir()
    dot_py = tree / ".py"
    dot_py.write_text("pass\n", encoding="utf-8")
    script = tree / "run"
    script.write_text("#!/usr/bin/env python3\npass\n", encoding="utf-8")
    (tree / "plain").write_text("pass\n", encoding="utf-8")
    skipped = tree / ".venv"
    skipped.mkdir()
    # A probe inside the skipped directory would fail with ELOOP.
    (skipped / "loop.py").symlink_to("loop.py")

    assert ratchet._files("src") == [dot_py, script]


def test_walk_reports_candidate_stat_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ratchet, "ROOT", tmp_path)
    (tmp_path / "loop.py").symlink_to("loop.py")

    with pytest.raises(ScanIncomplete, match="ELOOP"):
        ratchet._files(".")


def test_walk_reports_root_stat_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ratchet, "ROOT", tmp_path)
    root = tmp_path / "src"
    stat_path = Path.stat

    def denied(path: Path, *, follow_symlinks: bool = True) -> object:
        if path == root:
            raise PermissionError(errno.EACCES, "permission denied", path)
        return stat_path(path, follow_symlinks=follow_symlinks)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", denied)
        with pytest.raises(ScanIncomplete, match="probing .*EACCES"):
            ratchet._files("src")


@pytest.mark.parametrize("entrypoint", [ratchet.scan, ratchet.inventory])
def test_full_scan_reports_child_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entrypoint: Callable[[], object]
) -> None:
    child = tmp_path / "scanner.py"
    child.write_text(
        "import os, signal, sys\n"
        "print('scanning src/example.py', file=sys.stderr, flush=True)\n"
        "os.kill(os.getpid(), signal.SIGKILL)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ratchet, "__file__", str(child))
    ratchet._scans.cache_clear()

    with pytest.raises(RuntimeError, match=r"killed by signal 9[\s\S]*src/example\.py"):
        entrypoint()


@pytest.mark.parametrize("entrypoint", [ratchet.scan, ratchet.inventory])
def test_full_scan_reports_child_timeout(
    monkeypatch: pytest.MonkeyPatch, entrypoint: Callable[[], object]
) -> None:
    deadline = ratchet._SCAN_TIMEOUT
    progress = "scanning src/example.py\n"
    run = Mock(
        side_effect=subprocess.TimeoutExpired(
            cmd="scanner", timeout=deadline, stderr=progress.encode("utf-8")
        )
    )
    monkeypatch.setattr(ratchet.subprocess, "run", run)
    ratchet._scans.cache_clear()

    with pytest.raises(RuntimeError) as error:
        entrypoint()

    run.assert_called_once_with(ANY, capture_output=True, timeout=deadline, check=False)
    assert str(error.value) == (
        f"blind-except scan exceeded {deadline}s; {ratchet.NOT_A_VERDICT}\n{progress}"
    )
