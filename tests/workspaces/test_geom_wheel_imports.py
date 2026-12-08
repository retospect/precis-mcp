"""The ``precis-geom`` wheel imports nothing outside its allow-list.

``packaging/geom/pyproject.toml`` force-includes a *partial* ``precis``
package — only what the shipped modules use. Anything beyond the
allow-list below (``precis.store``, ``precis.utils.http``,
``precis.handlers`` …) would drag the DB stack into a ``--network none``
container. The pcb Board and the se structure generators are not in this
wheel: they ship with the precis-pcb and precis-se packages. The atomic
builder comes from the hexfold dependency. Walks the shipped sources with
``ast`` — no wheel build, no imports — resolving relative imports too.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent.parent
_SRC = _ROOT / "src"
_GEOM_TOML = _ROOT / "packaging" / "geom" / "pyproject.toml"

#: ``[tool.hatch.build.targets.wheel]`` straight from the pyproject —
#: the one place that decides what the wheel contains, so the checks
#: derived from it can't drift from the build.
_WHEEL = tomllib.loads(_GEOM_TOML.read_text(encoding="utf-8"))["tool"]["hatch"][
    "build"
]["targets"]["wheel"]

#: Top-level packages the wheel installs — the first segment of every
#: force-include target. Derived, not hand-kept: a hand-kept tuple here
#: missed ``precis_se`` and ``precis_surface``, so a first-party import
#: the scan wasn't even looking at passed silently (gr514168).
_WHEEL_TOPS = {dest.split("/")[0] for dest in _WHEEL["force-include"].values()}

#: Repo source path → wheel destination, from the force-include map —
#: keys resolve against ``packaging/geom``.
_SRC_TO_WHEEL = {
    (_GEOM_TOML.parent / k).resolve(): dest
    for k, dest in _WHEEL["force-include"].items()
}

#: Directories shipped in the wheel → their import roots.
_SHIPPED_DIRS = [
    _SRC / "precis_diag",
    _SRC / "precis_geom",
    _SRC / "precis_ws",
    _SRC / "precis_chain",
    _SRC / "precis_flow",
    _SRC / "precis_surface",
    _SRC / "precis" / "cad",
    _SRC / "precis" / "structsolve",
    _SRC / "precis" / "structure",
    _SRC / "precis" / "format",
]

_SHIPPED_FILES = [
    _SRC / "precis" / "__init__.py",
    _SRC / "precis" / "errors.py",
    _SRC / "precis" / "component_series.py",
    _SRC / "precis" / "finding_id.py",
    _SRC / "precis" / "fit_classes.py",
    _SRC / "precis" / "utils" / "__init__.py",
    _SRC / "precis" / "utils" / "units.py",
    _SRC / "precis" / "utils" / "text.py",
    _SRC / "precis" / "utils" / "coerce.py",
    _SRC / "precis" / "utils" / "callform.py",
]

#: Excluded inside a shipped dir (fetch paths, dead under --network none).
#: ``precis/format/table_lens.py`` is server-side paging (builds a
#: ``precis.response.Response``); nothing in the wheel imports it. The two
#: ``products.py`` modules are server-side stores (job runs and records) used
#: by the workers and the web routes, never by wheel code. These must be the
#: same set as ``packaging/geom/pyproject.toml``'s exclude list.
_EXCLUDED = {
    _SRC / "precis" / "structure" / "importers",
    _SRC / "precis" / "format" / "table_lens.py",
    _SRC / "precis" / "cad" / "products.py",
    _SRC / "precis" / "structure" / "products.py",
}

#: What wheel code may import (the wheel itself + its declared deps).
_ALLOW = (
    "precis.cad",
    "precis.structsolve",
    "precis.structure",
    "precis.format",
    "precis.errors",
    "precis.finding_id",
    "precis.utils.units",
    "precis.utils.text",
    "precis.utils.coerce",
    "precis.utils.callform",
    "precis.component_series",
    "precis.fit_classes",
    "precis_chain",
    "precis_flow",
    "precis_diag",
    "precis_geom",
    "precis_ws",
    "precis_surface",
)

#: Wheel packages that are precis.* — a `precis.` import not under _ALLOW
#: is a leak (precis.store, precis.utils.*, precis.handlers, …).
_FORBIDDEN_PREFIX = "precis."


def _iter_files() -> list[Path]:
    files: list[Path] = list(_SHIPPED_FILES)
    for d in _SHIPPED_DIRS:
        for f in sorted(d.rglob("*.py")):
            if any(ex == f or ex in f.parents for ex in _EXCLUDED):
                continue
            files.append(f)
    return files


def _wheel_path(path: Path) -> Path | None:
    """The path ``path`` installs at inside the wheel, per the
    force-include map — or ``None`` when nothing ships it."""
    for src, dest in _SRC_TO_WHEEL.items():
        if path == src or src in path.parents:
            return Path(dest) / path.relative_to(src)
    return None


def _resolve(path: Path, node: ast.ImportFrom) -> str:
    """The absolute module a ``from … import`` names (relative-aware).

    Relative imports resolve against the file's location *inside the
    wheel*, not its repo path — a shipped source outside ``src/`` (the
    force-include entry mapped to another name) would otherwise crash on
    ``relative_to(_SRC)`` (gr514169)."""
    if node.level == 0:
        return node.module or ""
    wheel = _wheel_path(path)
    if wheel is None:
        raise AssertionError(
            f"{path}: shipped source with no force-include entry — "
            "test_pyproject_lists_the_shipped_set should have caught this"
        )
    base = list(wheel.parent.parts)
    for _ in range(node.level - 1):
        base.pop()
    return ".".join(base + ([node.module] if node.module else []))


def _is_allowed(mod: str) -> bool:
    return any(mod == a or mod.startswith(a + ".") for a in _ALLOW)


def _module_source(mod: str) -> Path | None:
    """The repo file a wheel-visible module name resolves to, else
    ``None`` for symbols and nonexistent modules."""
    parts = mod.split(".")
    for cand in (
        _SRC.joinpath(*parts).with_suffix(".py"),
        _SRC.joinpath(*parts, "__init__.py"),
    ):
        if cand.is_file():
            return cand
    return None


def _is_shipped(path: Path) -> bool:
    """Whether ``path`` is one of the files the wheel ships."""
    if path in _SHIPPED_FILES:
        return True
    if any(ex == path or ex in path.parents for ex in _EXCLUDED):
        return False
    return any(d == path or d in path.parents for d in _SHIPPED_DIRS)


def test_pyproject_lists_the_shipped_set() -> None:
    """The force-include map must name exactly the shipped dirs/files —
    a drift between it and this test silently widens the wheel.

    Keys are relative to ``packaging/geom`` (``../../…``). Asserting the
    keys as map keys, not substrings — a uniform ``../../`` prefix leaves
    the project dir and re-enters it (gr514167)."""
    includes = _WHEEL["force-include"]
    for p in [*_SHIPPED_DIRS, *_SHIPPED_FILES]:
        key = os.path.relpath(p, _GEOM_TOML.parent)
        assert key in includes, p
    for ex in _EXCLUDED:
        assert str(ex.relative_to(_SRC)) in _WHEEL["exclude"], ex


def test_optimize_is_shipped_and_scanned() -> None:
    for name in ("__init__.py", "anneal.py"):
        path = _SRC / "precis_geom" / "optimize" / name
        assert path in _iter_files()
        assert _is_shipped(path)
        assert _wheel_path(path) == Path("precis_geom/optimize") / name


def test_wheel_import_graph() -> None:
    offenders: list[str] = []
    for path in _iter_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            mods: list[str] = []
            names: list[str] = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [_resolve(path, node)]
                names = [a.name for a in node.names]
            for m in mods:
                top = m.split(".")[0]
                if top not in _WHEEL_TOPS:
                    continue
                # ``from precis import component_series`` names the leaf
                # module — check the imported names before flagging.
                leaf_allowed = names and any(_is_allowed(f"{m}.{n}") for n in names)
                if not _is_allowed(m) and not leaf_allowed:
                    offenders.append(f"{path.relative_to(_ROOT)}: {m}")
                    continue
                # The allow-list is a prefix gate; the wheel must also
                # *contain* the module. A lazy in-function import of an
                # allowed-but-unshipped file (gr514166) still raises
                # ModuleNotFoundError at call time — the same hole a
                # static scan misses when it only reads module-level
                # imports.
                src = _module_source(m)
                if src is None or not _is_shipped(src):
                    state = "not shipped" if src else "does not resolve"
                    offenders.append(f"{path.relative_to(_ROOT)}: {m} {state}")
                    continue
                for n in names:
                    leaf = _module_source(f"{m}.{n}")
                    if leaf is not None and not _is_shipped(leaf):
                        offenders.append(
                            f"{path.relative_to(_ROOT)}: {m}.{n} not shipped"
                        )
    assert not offenders, (
        "precis-geom wheel code must stay inside its allow-list "
        f"(no precis.store / utils.http / handlers): {offenders}"
    )


def test_site_enumeration_ships_and_stays_db_free() -> None:
    """molecular-workspace-code slice 2: the pure site enumeration lives in
    ``precis.structure.sites``, is inside the wheel's ``precis/structure``
    tree, and imports only numpy/scipy and the carved ``precis.structure``."""
    sites = _SRC / "precis" / "structure" / "sites.py"
    assert sites in _iter_files() and _is_shipped(sites)
    assert _module_source("precis.structure.sites") == sites
    tree = ast.parse(sites.read_text(encoding="utf-8"), filename=str(sites))
    seen: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            seen.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            seen.add(_resolve(sites, node))
    first_party = {m for m in seen if m.split(".")[0] in _WHEEL_TOPS}
    assert first_party == {"precis.structure"}, first_party
    assert all(_is_allowed(m) for m in first_party)


def test_wheel_is_dependency_light() -> None:
    """Module-level third-party imports stay inside the declared deps —
    everything heavier (torch/OCP/tblite/httpx) must stay lazy."""
    deps = {"hexfold", "numpy", "numba", "ase", "rdkit", "pint", "manifold3d", "scipy"}
    import sys

    stdlib = sys.stdlib_module_names
    first_party = _WHEEL_TOPS
    bad: list[str] = []
    for path in _iter_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:  # module top level only
            mods: list[str] = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                mods = [node.module or ""]
            elif isinstance(node, ast.ImportFrom):
                mods = [_resolve(path, node)]
            for m in mods:
                top = m.split(".")[0]
                if top not in stdlib and top not in deps and top not in first_party:
                    bad.append(f"{path.relative_to(_ROOT)}: {m}")
    assert not bad, f"undeclared top-level dep in wheel code: {bad}"


def test_resolve_relative_import_against_wheel_location() -> None:
    """gr514169: a relative import resolves against where the file installs
    in the wheel (the force-include map), not against its repo path."""
    node = ast.parse("from . import cad").body[0]
    assert isinstance(node, ast.ImportFrom)
    path = _SRC / "precis" / "structure" / "sites.py"
    assert _resolve(path, node) == "precis.structure"


def test_imports_must_resolve_into_the_shipped_set() -> None:
    """gr514166: the allow-list is a prefix gate, not a contents check —
    an allowed-but-unshipped import (imported lazily but unconditionally, so
    a wheel without the file still raises ``ModuleNotFoundError`` at call
    time) must flag."""
    shipped = _module_source("precis.structure.sites")
    assert shipped is not None and _is_shipped(shipped)
    # Allow-listed by the ``precis.structure`` prefix but excluded from
    # the wheel — the gap the coverage check closes.
    excluded = _module_source("precis.structure.importers")
    assert excluded is not None and not _is_shipped(excluded)
    # Exists in src, absent from the wheel.
    unshipped = _module_source("precis.store")
    assert unshipped is not None and not _is_shipped(unshipped)
    # A nonexistent module doesn't resolve at all.
    assert _module_source("precis.cad.does_not_exist") is None


def test_the_wheel_carries_neither_kind_package() -> None:
    """The pcb and se kinds ship as precis-pcb and precis-se; their
    modules are in none of the force-include targets."""
    assert "precis_se" not in _WHEEL_TOPS and "precis_pcb" not in _WHEEL_TOPS
    assert not any(d.endswith("precis/pcb") for d in _WHEEL["force-include"].values())
    assert not (_ROOT / "packaging" / "geom" / "precis_se").exists()


# Whether ruff is reachable from the test process (same probe as
# test_python_handler_writes).
_RUFF_AVAILABLE = (
    shutil.which("ruff") is not None or (Path(sys.executable).parent / "ruff").is_file()
)


@pytest.mark.skipif(not _RUFF_AVAILABLE, reason="ruff binary not on PATH")
def test_precis_geom_ruff_clean() -> None:
    """The shipped builder package passes ``ruff check`` with no noqa —
    the alias fix must not lean on suppression."""
    ruff = shutil.which("ruff") or str(Path(sys.executable).parent / "ruff")
    result = subprocess.run(
        [ruff, "check", "src/precis_geom"],
        cwd=_ROOT,
        capture_output=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stdout + result.stderr
