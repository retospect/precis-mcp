"""Message declarations on the shared Content doors.

An outbound message: the text is the body and the target says where it goes.
The delivery stamp and the notice to the bridge are not written here.
"""

from collections.abc import Mapping
from typing import ClassVar

from precis.content.handler import ContentHandler
from precis.protocol import KindSpec


class MessageHandler(ContentHandler):
    """A queued outbound message with its target and attribution."""

    type = "message"
    code = "ms"
    data_keys: ClassVar[frozenset[str]] = frozenset(
        {"target", "reason", "author", "attachments"}
    )
    data_docs: ClassVar[Mapping[str, str]] = {
        "target": 'Where the message is delivered, e.g. "discord/<g>/<c>/<t>".',
        "reason": 'Short trace of why it was sent, e.g. "cron:42 fired".',
        "author": 'Who is speaking, e.g. "asa".',
        "attachments": (
            "Attachment specs for the delivery layer, "
            'e.g. [{"filename": "a.pdf", "content_type": "application/pdf", '
            '"archive_path": "reports/a.pdf"}].'
        ),
    }
    spec = KindSpec(
        kind=type,
        uses_legacy_content=False,
        title="Message",
        description=(
            "An outbound message: the text is the body and target says where "
            "it is delivered. Every message is searchable history."
        ),
        supports_get=True,
        supports_put=True,
        supports_search=True,
        supports_search_hits=True,
        supports_tag=True,
        supports_link=True,
        supports_delete=True,
        views=ContentHandler.get_views,
        note_like=True,
        is_numeric=True,
        supports_chunk_selectors=False,
    )
