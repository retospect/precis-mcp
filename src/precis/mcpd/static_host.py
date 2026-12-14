"""Register the precis-static plugins that precis serves whole: ``calc`` and ``time``.

precis serves both as precis-static ships them: its ``Calc`` and ``Time``
classes, registered by name with no wrapper and no limits of precis's own.

``random`` and ``chem`` are not here: their packages mix precis handlers with
actions inherited from precis-static, so their wrappers subclass the
precis-static classes named in ``STATIC_BASES``. ``words`` is not registered.
"""

from __future__ import annotations

import mcp_dispatch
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
    """Register the Oracle source reader and the static plugins, except one the operator
    switched off with ``PRECIS_KINDS_DISABLED``.

    These packages never reach the runtime, whose gate reads that list for
    every other kind, so the list is read here: a package that is switched
    off is not registered, and a call to it is answered as an unknown path.
    """
    off = parse_disabled(load_config().kinds_disabled)
    for name, plugin in STATIC_PLUGINS.items():
        if name not in off:
            registry.register(name, plugin)
    if {"oracle", "package-file"} & off:
        return
    if not hasattr(registry, "files") or not hasattr(
        mcp_dispatch, "package_file_plugin"
    ):
        return
    # The request gate authorizes whole-directory reads as Oracle reads.
    # Do not expose a second owner under that grant.
    names = registry.files.names()
    if names and all(name.startswith("oracle/") for name in names):
        registry.register(
            "package-file", mcp_dispatch.package_file_plugin(registry.read_tool)
        )
