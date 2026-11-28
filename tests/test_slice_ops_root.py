"""``run_slice.ops_root`` when two service accounts share one temp dir (gr807715)."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from precis.workers.job_types import run_slice


@pytest.fixture
def shared_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("PRECIS_SLICE_OPS_DIR", raising=False)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    return tmp_path


def test_default_root_is_used_when_this_user_can_write_it(shared_tmp: Path) -> None:
    root = run_slice.ops_root()

    assert root == shared_tmp / "precis-slice-ops"
    assert root.is_dir()
    assert run_slice.run_dir(7) == root / "td7"


def test_unwritable_default_root_falls_back_to_a_per_user_dir(
    shared_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other account made the default dir first: this worker must still
    get a dir it can write. ``os.access`` is faked because a root-run gate
    can write a 0o555 dir."""
    taken = shared_tmp / "precis-slice-ops"
    taken.mkdir()
    real_access = os.access

    def access(path: str | os.PathLike[str], mode: int) -> bool:
        if Path(path) == taken:
            return False
        return real_access(path, mode)

    monkeypatch.setattr(run_slice.os, "access", access)

    root = run_slice.ops_root()

    assert root == shared_tmp / f"precis-slice-ops-{os.getuid()}"
    assert root.is_dir()
    assert run_slice.run_dir(7) == root / "td7"
    assert run_slice.uv_cache_dir() == root / "uv-cache"
    assert list(taken.iterdir()) == []


def test_env_override_is_never_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_SLICE_OPS_DIR", str(tmp_path / "ops"))
    monkeypatch.setattr(run_slice.os, "access", lambda *a, **k: False)

    assert run_slice.ops_root() == tmp_path / "ops"
