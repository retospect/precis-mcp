"""precis.handlers.schema.SchemaHandler"""

from __future__ import annotations

from typing import Any

from mcp_dispatch import GET, Plugin, action

from precis.mcpd.kinds._common import Ids
from precis.mcpd.kinds._forward import forward
from precis.mcpd.renames import for_kind

KIND = "schema"
RENAMES = for_kind(KIND)
EXCLUDED: dict[str, dict[str, str]] = {}


class Schema(Plugin):
    """Database schema."""

    @action(GET, kinds=[KIND])
    def get(
        self,
        call: Any,
        *,
        id: Ids | None = None,
        # views: spec=[] accepted=[] skills=['jsonb', 'profile']
        view: str | None = None,
        column: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
        ring: dict[str, Any] | None = None,
        extent: str | None = None,
    ) -> str:
        """Inspect live public PostgreSQL relations, definitions, statistics, or JSONB keys.

        Omit id for the relation list. Without view, id gives the relation's definition.
        view needs id; jsonb also needs column and only works on an ordinary table.

        Args:
            id: Name of one visible public table, view, materialized view, or
                partitioned table, e.g. "refs". Omit it to list relations.
            view: "profile" gives size, scan, column and index statistics; "jsonb"
                counts top-level keys on one JSONB column. Needs id, e.g. "profile".
            column: JSONB column to inventory; only valid with view="jsonb",
                e.g. "meta".
            page: Which page, counting from 1; only for the relation list and view
                "jsonb", e.g. 2.
            page_size: Rows per page, 1 to 100 (default 25); only for the relation list
                and view "jsonb", e.g. 50.
            ring: With extent, which rings to show, as an object of filters, e.g. {"space": "scratch"}.
            extent: Refused: a relation is not a corpus node; omit it, e.g. "fisheye".

        Returns:
            The paged public relation list, a relation definition with columns,
            constraints, indexes and both foreign-key directions, aggregate
            statistics, or exact per-key row counts. Rows name relation ids.

        Example:
            get {"path": "schema/get", "id": "refs", "view": "profile"}
        """
        return forward(call, "get", KIND, locals(), RENAMES.get("get"))
