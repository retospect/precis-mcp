"""Ordered host migrations and explicit grants for their service roles.

Grants run after each copy or migrate, covering newly installed tables without
changing owner-specific defaults. Only schemas named in grants.sql participate.
Lazy module imports preserve fixture-specific subsets.
"""

from __future__ import annotations

from collections.abc import Collection
from importlib.metadata import entry_points
from importlib.resources import files
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Any

    from mcp_dispatch_pg import Module
    from psycopg import Connection


def grant_service_roles(connection: Connection[Any]) -> None:
    """Apply packaged service grants in the caller's connection and transaction."""
    connection.execute(
        files("precis").joinpath("grants.sql").read_text(encoding="utf-8")
    )


def host_modules(*, only: Collection[str] | None = None) -> list[Module]:
    """Return job then content; an explicit subset preserves fixture layouts.

    Core belongs to the package runner and is always installed by it.
    Passing an empty subset therefore requests core alone.
    """
    modules = []
    if only is None or "job" in only:
        from precis.jobrun import MODULE as job

        modules.append(job)
    if only is None or "precis_content" in only:
        from precis.content import MODULE as content

        modules.append(content)
    if only is not None and set(only) <= {"job", "precis_content"}:
        return modules
    from mcp_dispatch_pg import Module

    installed = {"job", "precis_content", "core"}
    for ep in sorted(
        entry_points(group="precis.pg_modules"), key=lambda item: item.name
    ):
        if only is not None and ep.name not in only:
            continue
        module = ep.load()
        if (
            not isinstance(module, Module)
            or module.name != ep.name
            or module.name in installed
        ):
            raise ValueError(f"Invalid or duplicate migration provider {ep.name}")
        installed.add(module.name)
        modules.append(module)
    return modules
