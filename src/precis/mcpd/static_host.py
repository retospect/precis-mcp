"""Register the precis-static plugins that precis serves whole: ``calc`` and ``time``.

precis serves both as precis-static ships them: its ``Calc`` and ``Time``
classes, registered by name with no wrapper and no limits of precis's own.

``random`` and ``chem`` are not here: their packages mix precis handlers with
actions inherited from precis-static, so their wrappers subclass the
precis-static classes named in ``STATIC_BASES``. ``words`` is not registered.
"""

from __future__ import annotations

from mcp_dispatch import Plugin, Registry
from precis_static.calc import Calc
from precis_static.time import Time

from precis.config import load_config
from precis.kind_gate import parse_disabled
from precis.mcpd._inventory import STATIC_BASES

#: Packages precis registers as they are, by name.
STATIC_PLUGINS: dict[str, type[Plugin]] = {"calc": Calc, "time": Time}

__all__ = ["STATIC_BASES", "STATIC_PLUGINS", "register_static"]


def register_static(registry: Registry) -> None:
    """Register ``calc`` and ``time`` on a registry, except one the operator
    switched off with ``PRECIS_KINDS_DISABLED``.

    These packages never reach the runtime, whose gate reads that list for
    every other kind, so the list is read here: a package that is switched
    off is not registered, and a call to it is answered as an unknown path.
    """
    off = parse_disabled(load_config().kinds_disabled)
    for name, plugin in STATIC_PLUGINS.items():
        if name not in off:
            registry.register(name, plugin)
