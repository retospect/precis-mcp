"""Gripe declarations on the shared Content doors.

A gripe stores its body on the record and discussion in ordered comment pieces.
Status is a plain tag: terminal values hide the record from the open listing
without introducing a separate close workflow or changing its discussion.
"""

from precis.content.handler import ContentHandler
from precis.protocol import KindSpec


class GripeHandler(ContentHandler):
    """An open issue with append-only discussion and ordinary status tags."""

    type = "gripe"
    code = "gr"
    default_tags = ("STATUS:open",)
    comment_type = "gripe_comment"
    log_puts = True
    terminal_statuses = ("done", "wontfix")
    spec = KindSpec(
        kind=type,
        uses_legacy_content=False,
        title="Gripe",
        description=(
            "An issue with a prose body, tags, graph links and ordered comments. "
            "New issues start open; done and wontfix leave the open listing."
        ),
        supports_get=True,
        supports_put=True,
        supports_edit=True,
        supports_search=True,
        supports_search_hits=True,
        supports_tag=True,
        supports_link=True,
        supports_delete=True,
        views=ContentHandler.get_views,
        edit_modes=ContentHandler.edit_modes,
        note_like=True,
        is_numeric=True,
        supports_chunk_selectors=False,
    )
