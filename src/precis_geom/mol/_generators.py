"""The seam between ``mol`` and the se generator registry.

``mol.generate`` / ``mol.lib`` / ``mol.cap`` run the closed-form generators
(``cnt``, ``fullerene``, ``cyclodextrin``, ``hexfold_scene``) and hexfold's
open-edge terminator. Those live in the se package (``precis-se``), which is
not a dependency of this package and is never imported here: ``precis-se``
calls :func:`register` once, when its generator package is imported, and the
three entry points below read what it registered.

When nothing is registered yet, the first lookup loads the handler class the
``precis.handlers`` entry point named ``se`` points at (importing that class
imports the se package, which registers). A process without the se package
gets a plain :class:`~precis.errors.BadInput` naming it. Stdlib plus
``precis.errors`` only, like the rest of ``precis_geom``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from precis.errors import BadInput

_GENERATORS: dict[str, Callable[[dict[str, Any]], Any]] = {}
_ERROR: type[Exception] | None = None
_TERMINATE: Callable[..., Any] | None = None

#: The ``precis.handlers`` entry-point name whose import registers the
#: generators.
_PROVIDER = "se"


def register(
    generators: dict[str, Callable[[dict[str, Any]], Any]],
    generator_error: type[Exception],
    terminate_open_edges: Callable[..., Any],
) -> None:
    """Called by the se package at import: its ``GENERATORS`` table, its
    ``GeneratorError`` and ``hexfold_spec.terminate_open_edges``."""
    global _ERROR, _TERMINATE
    _GENERATORS.clear()
    _GENERATORS.update(generators)
    _ERROR = generator_error
    _TERMINATE = terminate_open_edges


def _ensure() -> None:
    if _GENERATORS and _ERROR is not None and _TERMINATE is not None:
        return
    try:
        from importlib.metadata import entry_points

        for ep in entry_points(group="precis.handlers"):
            if ep.name == _PROVIDER:
                ep.load()
                break
    except (
        ImportError,
        AttributeError,
        LookupError,
        TypeError,
        ValueError,
        RuntimeError,
        OSError,
    ):  # a broken install reads as "not available" below
        pass
    if not (_GENERATORS and _ERROR is not None and _TERMINATE is not None):
        raise BadInput(
            "mol: the structure generators come with the precis-se package, "
            "which is not installed here",
            next="install precis-se beside precis-mcp, or build the atoms "
            "another way (hexfold, an imported structure)",
        )


def generators() -> dict[str, Callable[[dict[str, Any]], Any]]:
    """The registered ``GENERATORS`` table (name → builder)."""
    _ensure()
    return _GENERATORS


def generator_error() -> type[Exception]:
    """The registered ``GeneratorError`` class."""
    _ensure()
    assert _ERROR is not None
    return _ERROR


def terminate_open_edges(*args: Any, **kwargs: Any) -> Any:
    """The registered ``hexfold_spec.terminate_open_edges``."""
    _ensure()
    assert _TERMINATE is not None
    return _TERMINATE(*args, **kwargs)
