"""Gripe declarations on the shared Content doors.

A gripe stores its body on the record and discussion in ordered comment pieces.
Status is a plain tag: terminal values hide the record from the open listing
without introducing a separate close workflow or changing its discussion.
Closing and the verify states need the discussion to end on a resolved: comment,
and a claim is a lease. A run that may not write can still file a gripe and
comment on one: text only, stamped with the run, a few per hour.
Adding a closing status through ``tag`` or a comment's tags runs the core
close cascade (``precis.todocore.gripe_close``) in the same transaction.
"""

from typing import ClassVar

from precis.content import gate
from precis.content.handler import ContentHandler
from precis.content.user_secret import refuse_user_secret
from precis.protocol import KindSpec
from precis.todocore import gripe_close

#: Openings of a line that the gripe workflow reads as its own words: the
#: closing gate and gripe_validate (resolved, fix-sha, validate, shipped in),
#: landing (landed), triage and dispatch (triage, recommend, needs-spec, spec,
#: moot, dispatch, seen again), asks and rulings (answer, ruling, a dated
#: owner ruling), and the generated wake notices (gr<N> closed, unparked).
#: Regular-expression fragments, matched without case at the start of a line.
WORKFLOW_OPENINGS = (
    r"resolved\s*:",
    r"fix-sha\s*:",
    r"validate:",
    r"shipped in\b",
    r"landed(?: \(partial\))?\s*:",
    r"triage:",
    r"recommend:",
    r"needs-spec\s*:",
    r"spec(?::| \()",
    r"moot:",
    r"dispatch:",
    r"seen again:",
    r"answer:",
    r"ruling\b",
    r"reto\s+\d{4}-\d{2}-\d{2}",
    r"gr\d+ closed\b",
    r"unparked:",
)


class GripeHandler(ContentHandler):
    """An open issue with append-only discussion and ordinary status tags."""

    type = "gripe"
    code = "gr"
    default_tags = ("STATUS:open",)
    comment_type = "gripe_comment"
    log_puts = True
    terminal_statuses = ("done", "wontfix")
    #: Statuses whose addition runs the close cascade (``_relations.cascade``).
    cascade_statuses: ClassVar[tuple[str, ...]] = gripe_close.CLOSE_STATUSES
    tag_rules = (
        refuse_user_secret,
        gate.ResolvedBeforeClosing(
            statuses=(*terminal_statuses, "verify", "auto_verify", "user_verify"),
            terminal=terminal_statuses,
        ),
        gate.ClaimIsALease(elsewhere="pick another gripe from the open list"),
    )
    # A report that starts "friction: " waits in the held lane for the triage
    # sweep to group it (utils.friction_reflect.RO_FRICTION_PREFIX).
    read_only_put = gate.ReadOnlyPut(
        tags=("source:agent_ro", "friction"),
        held_prefix="friction: ",
        reserved=WORKFLOW_OPENINGS,
    )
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
