"""An editable, versioned action with an append-only discussion.

Only the action is placeable. A comment's root always points to the same
action. The PG append path serializes allocation on that root and uses the
allocated id as its position, including comments produced by tag reasons.
"""

from typing import ClassVar

from precis.content.handler import ContentHandler


class ActionHub(ContentHandler):
    """Common policy for todo and conversation logs."""

    comments_are_evidence = True
    window_size: ClassVar[int] = 5
    reverse_display: ClassVar[bool] = False
