"""Memory's declarations on the shared Content doors; registration is opt-in.

Copied record data can contain historical metadata. New writes accept only
the existing user-editable fields, leaving other copied keys intact on edit.
Stored summaries and keyword terms use the base renderers at every distance.
"""

from typing import ClassVar

from mcp_dispatch_pg import Record

from precis.content.handler import ContentHandler
from precis.derive.policy import DerivePolicy
from precis.protocol import KindSpec


class MemoryHandler(ContentHandler):
    """A memory is prose in one default SPACE, with a small editable data surface."""

    type = "memory"
    derive_policy = DerivePolicy()
    code = "me"
    default_listing_view = "index"
    owns_under = True
    default_tags = ("SPACE:research",)
    data_keys: ClassVar[frozenset[str]] = frozenset(
        {"hook", "type", "expires", "order", "rule", "warrant"}
    )
    spec = KindSpec(
        kind="memory",
        uses_legacy_content=False,
        title="Memory",
        description="Stored prose and its graph neighbourhood.",
        supports_get=True,
        supports_put=True,
        supports_edit=True,
        supports_search=True,
        supports_search_hits=True,
        supports_tag=True,
        supports_link=True,
        supports_delete=True,
        # get's views; search also declares its index via default_listing_view.
        views=ContentHandler.get_views,
        edit_modes=ContentHandler.edit_modes,
        note_like=True,
        is_numeric=True,
        supports_chunk_selectors=False,
    )

    def render_listing(self, record: Record) -> str:
        """Keep the index bullet on one line, with its space and type tags."""
        tags = [
            tag
            for tag in record.tags
            if tag.partition(":")[0] in {"SPACE", "section", "STATUS", "project"}
        ]
        data = record.data if isinstance(record.data, dict) else {}
        hook = str(data.get("hook") or "")
        line = f"- {record.title or ''} ({record.handle})"
        if tags:
            line += " [" + ", ".join(tags) + "]"
        if hook:
            line += f" — {hook}"
        return " ".join(line.split())
