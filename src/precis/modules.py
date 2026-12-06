"""Ordered host migrations, with lazy imports for fixture-specific subsets."""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mcp_dispatch_pg import Module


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
    return modules
