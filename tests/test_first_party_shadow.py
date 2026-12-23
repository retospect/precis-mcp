"""Check first-party imports and the independent dispatch distribution."""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import tomllib
from pathlib import Path

import mcp_dispatch
import pytest

_REPO = Path(__file__).resolve().parent.parent
_SRC = (_REPO / "src").resolve()


def _under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _editable_install() -> bool:
    """precis-mcp installed editable — or not installed at all (a bare
    src checkout on ``sys.path`` is the same shape for shadow purposes)."""
    try:
        distribution = importlib.metadata.distribution("precis-mcp")
    except importlib.metadata.PackageNotFoundError:
        return True
    try:
        direct_url = json.loads(distribution.read_text("direct_url.json") or "{}")
    except (OSError, json.JSONDecodeError):
        return False
    return bool(direct_url.get("dir_info", {}).get("editable"))


def _declared_in_lock(name: str) -> bool:
    """``name`` is a resolved distribution in ``uv.lock`` — a real
    dependency, not a vendored ``src/`` package."""
    want = name.replace("_", "-").lower()
    try:
        data = tomllib.loads((_REPO / "uv.lock").read_text(encoding="utf-8"))
    except OSError:
        return False
    return any(
        str(pkg.get("name", "")).replace("_", "-").lower() == want
        for pkg in data.get("package", [])
    )


def _assert_no_shadow(name: str, origin: Path | None) -> None:
    assert origin is not None, f"{name} is not importable in this venv"
    if _under(origin, _SRC):
        return
    if _declared_in_lock(name) or not _editable_install():
        return  # a locked dep, or a wheel install: site-packages is home
    raise AssertionError(
        f"{name} resolves to {origin}, not under {_SRC / name} — a copied "
        "site-packages package shadows the tree's src/ copy (gr524633: a "
        "stale wheel rode a seeded .venv). Fix the venv: delete the copy "
        f"(rm -rf .venv/lib/python*/site-packages/{name}*) and `uv sync`, "
        "or rebuild it: rm -rf .venv && uv sync."
    )


def test_mcp_dispatch_resolves_from_installed_distribution() -> None:
    """``mcp_dispatch`` comes from its installed distribution, outside ``src/``."""
    distribution = importlib.metadata.distribution("mcp-dispatch")
    assert mcp_dispatch.__file__ is not None
    origin = Path(mcp_dispatch.__file__).resolve()
    located = Path(str(distribution.locate_file("mcp_dispatch/__init__.py")))
    assert origin == located.resolve()
    assert not _under(origin, _SRC)


def test_mcp_dispatch_is_not_first_party_source() -> None:
    """The first-party shadow guard no longer owns ``mcp_dispatch``."""
    assert not (_SRC / "mcp_dispatch").exists()


def test_no_first_party_package_is_shadowed() -> None:
    """Every first-party package in an editable install resolves under src/."""
    if not _editable_install():
        pytest.skip("non-editable install: site-packages is the home")
    names = sorted(p.name for p in _SRC.iterdir() if (p / "__init__.py").is_file())
    assert names
    for name in names:
        try:
            spec = importlib.util.find_spec(name)
        except (ImportError, ValueError):
            spec = None
        origin = Path(spec.origin).resolve() if spec and spec.origin else None
        _assert_no_shadow(name, origin)
