"""Temporary precis.skills plugin registered through real package metadata."""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import pytest

PKG = "zzq_skillpack"

InstallPlugin = Callable[[Mapping[str, str]], Path]


def _write_plugin(site: Path, pkg: str, files: Mapping[str, str]) -> Path:
    root = site / pkg
    root.mkdir(parents=True)
    (root / "__init__.py").write_text("", encoding="utf-8")
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    dist = site / f"{pkg}-0.0.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {pkg.replace('_', '-')}\nVersion: 0.0.0\n",
        encoding="utf-8",
    )
    (dist / "entry_points.txt").write_text(
        f"[precis.skills]\n{pkg} = {pkg}\n", encoding="utf-8"
    )
    return root


@pytest.fixture
def skill_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[InstallPlugin]:
    from precis.handlers.skill import _load_skills_map_cache_clear

    def _install(files: Mapping[str, str]) -> Path:
        site = tmp_path / "site"
        root = _write_plugin(site, PKG, files)
        monkeypatch.syspath_prepend(str(site))  # also invalidates import caches
        sys.modules.pop(PKG, None)
        _load_skills_map_cache_clear()
        return root

    yield _install
    sys.modules.pop(PKG, None)
    _load_skills_map_cache_clear()
