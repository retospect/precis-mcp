"""Memory's declarations on the shared Content doors; registration is opt-in.

Copied record data can contain historical metadata. New writes accept only
the existing user-editable fields, leaving other copied keys intact on edit.
Stored summaries and keyword terms use the base renderers at every distance.
"""

from typing import ClassVar

from precis.content.handler import ContentHandler
from precis.protocol import KindSpec


class MemoryHandler(ContentHandler):
    """A memory is prose in one default SPACE, with a small editable data surface."""

    type = "memory"
    code = "me"
    default_tags = ("SPACE:research",)
    data_keys: ClassVar[frozenset[str]] = frozenset(
        {"hook", "type", "expires", "order", "rule", "warrant"}
    )
    spec = KindSpec(
        kind="memory",
        title="Memory",
        description="Stored prose and its graph neighbourhood.",
        supports_get=True,
        supports_put=True,
        supports_edit=True,
        is_numeric=True,
        supports_chunk_selectors=False,
    )
