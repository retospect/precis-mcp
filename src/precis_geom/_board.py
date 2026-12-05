"""The one place ``precis_geom`` meets the PCB workspace builder's ``Board``.

``Board`` lives in ``precis_geom.pcb``, which ships with the ``precis-pcb``
package, not with this one (the pcb kind left precis-mcp). Everything here
that used to ``from precis_geom import pcb`` goes through these helpers so a
server or sandbox without the module still imports and runs: a value can only
be a ``Board`` when its module has been imported, so a ``sys.modules`` look-up
answers :func:`is_board` without importing anything, and only
:func:`board_class` (decoding a stored board) imports the module by name.
``precis_geom/__init__.py`` extends its package path so a separate
distribution can contribute ``precis_geom/pcb.py``.

Stdlib only, like the rest of ``precis_geom``.
"""

from __future__ import annotations

import importlib
import sys
from typing import Any

#: The module that defines ``Board`` (contributed by ``precis-pcb``).
BOARD_MODULE = "precis_geom.pcb"


def board_type() -> type | None:
    """The ``Board`` class if its module is already imported, else ``None``."""
    mod = sys.modules.get(BOARD_MODULE)
    cls = getattr(mod, "Board", None) if mod is not None else None
    return cls if isinstance(cls, type) else None


def is_board(obj: Any) -> bool:
    """True when ``obj`` is a pcb ``Board``. Never imports the module."""
    cls = board_type()
    return cls is not None and isinstance(obj, cls)


def board_class() -> Any:
    """The ``Board`` class, importing its module when needed. Raises
    :class:`ValueError` naming the missing package when there is none."""
    cls = board_type()
    if cls is not None:
        return cls
    try:
        importlib.import_module(BOARD_MODULE)
    except ImportError as exc:
        raise ValueError(
            "pcb boards need the precis-pcb package, which is not installed "
            f"here ({exc})"
        ) from exc
    cls = board_type()
    if cls is None:
        raise ValueError(f"{BOARD_MODULE} defines no Board class")
    return cls
