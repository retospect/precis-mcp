"""Which module a file takes ``render_verb`` from.

``precis.mcpd.verbcall`` is the full renderer, but ``precis.mcpd`` is not
importable from every file: ``precis.store`` may import only ``precis.store``,
``precis.errors`` and ``precis.utils`` (``tests/test_store_outward_import_ratchet.py``),
and the precis-geom wheel ships a partial ``precis`` without ``precis/mcpd``
(``packaging/geom/pyproject.toml``). Those files take ``render_verb`` from
``precis.utils.callform``, the stdlib-only core both renderers share; every other
file keeps ``precis.mcpd.verbcall``.

The wheel's file set is read from the pyproject's ``force-include`` map and
``exclude`` list, the way ``tests/workspaces/test_geom_wheel_imports.py`` reads
them, so a file added to the wheel is picked up without a change here.
"""

from __future__ import annotations

import tomllib
from functools import cache
from pathlib import Path, PurePosixPath

#: the full renderer
FULL_MODULE = "precis.mcpd.verbcall"
#: the stdlib-only core, importable from the store and the wheel
CORE_MODULE = "precis.utils.callform"

_ROOT = Path(__file__).resolve().parents[2]
_GEOM = PurePosixPath("packaging/geom")
STORE_DIR = PurePosixPath("src/precis/store")


@cache
def _wheel_rules() -> tuple[
    tuple[tuple[PurePosixPath, PurePosixPath], ...], tuple[PurePosixPath, ...]
]:
    """``((source, wheel path), ...)`` and the wheel paths the build excludes."""
    text = (_ROOT / _GEOM / "pyproject.toml").read_text(encoding="utf-8")
    wheel = tomllib.loads(text)["tool"]["hatch"]["build"]["targets"]["wheel"]
    includes = []
    for key, dest in wheel["force-include"].items():
        parts: list[str] = []
        for part in (_GEOM / key).parts:  # keys climb out of packaging/geom
            if part == "..":
                parts.pop()
            else:
                parts.append(part)
        includes.append((PurePosixPath(*parts), PurePosixPath(dest)))
    return tuple(includes), tuple(PurePosixPath(e) for e in wheel.get("exclude", ()))


def in_wheel(path: Path) -> bool:
    """Whether the geom wheel ships the worktree-relative ``path``."""
    includes, excluded = _wheel_rules()
    posix = PurePosixPath(path.as_posix())
    for source, dest in includes:
        if posix == source or source in posix.parents:
            installed = dest / posix.relative_to(source)
            return not any(e == installed or e in installed.parents for e in excluded)
    return False


def in_store(path: Path) -> bool:
    posix = PurePosixPath(path.as_posix())
    return STORE_DIR in posix.parents


def render_module(path: Path) -> str:
    """The module ``path`` (worktree-relative) imports ``render_verb`` from."""
    return CORE_MODULE if in_store(path) or in_wheel(path) else FULL_MODULE
