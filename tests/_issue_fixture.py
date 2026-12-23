"""A test-only issue plugin exercising tag and scope rules after gripe retirement.

Installed only by tests that explicitly import the fixture. The application
exposes no write surface for retained gr records.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import ClassVar

import pytest
from mcp_dispatch_pg import Content

from precis.content import _reason, gate, registry
from precis.content.handler import ContentHandler
from precis.content.user_secret import refuse_user_secret
from precis.errors import BadInput
from precis.mcpd.verbcall import render_verb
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


#: The dispatch hold; it needs its why and a review date.
HOLD_TAG = "hold:no-dispatch"

_HOLD_EXAMPLE = "<why held, by whom, review by YYYY-MM-DD>"


def _is_hold(name: str) -> bool:
    """``hold:no-dispatch`` in any case, with or without the ``OPEN:`` sentinel."""
    return name.strip().removeprefix("OPEN:").lower() == HOLD_TAG


@dataclass(frozen=True)
class HoldNeedsReason:
    """Adding ``hold:no-dispatch`` needs its why and a review date.

    The old layout's rule (``handlers/gripe.py::IssueFixture.tag``, td765975):
    a bare hold outlives its cause. A tag call carries them in reason=, which
    the tag door stores as a ``reason:`` comment beside the hold (``_reason``):
    that comment is the hold's evidence. A comment put carries them in its
    text, judged exactly as it is stored, so a leading ``reason:`` label there
    is refused rather than stripped. A new gripe cannot be filed held: file it,
    then hold it with a reason. The date is when the hold comes back up for
    review; lifting it stays a tag remove. The hold is spelled exactly
    ``hold:no-dispatch``: dispatch (``todocore.gripe_queue``) matches that
    spelling only, so a variant spelling is refused rather than stored.
    """

    def __call__(
        self,
        who: gate.Principal,
        content: Content,
        write: gate.Write,
        door: gate.Door,
    ) -> None:
        holds = [name for name in write.add if _is_hold(name)]
        if not holds:
            return
        from precis.todo.work_gripes import hold_reason_has_why, hold_review_date

        subject = write.subjects[0].handle if write.subjects else "<new id>"
        again = render_verb(
            "tag", door.type, id=subject, add=[HOLD_TAG], reason=_HOLD_EXAMPLE
        )
        spelled = [name for name in holds if name != HOLD_TAG]
        if spelled:
            # Dispatch and every other reader match the hold exactly: a
            # variant spelling would be stored and then ignored.
            raise BadInput(
                f"{spelled[0]!r} is not the hold's spelling: write {HOLD_TAG} "
                "exactly (dispatch reads that spelling only)",
                next=again,
            )
        if write.verb == "put" and not write.subjects:
            raise BadInput(
                f"a new {door.type} cannot be filed held: {HOLD_TAG} needs "
                "a reason (a bare hold outlives its cause)",
                next=f"file it, then {again}",
            )
        if write.verb == "put" and write.text is not None:
            # A put stores its text as given and a rule cannot rewrite it, so
            # a labelled why is refused rather than judged without its label:
            # the text judged here is the text stored.
            if _reason.unprefixed(write.text) != write.text.strip():
                raise BadInput(
                    f"a comment that holds the {door.type} is its own reason: "
                    "drop the leading 'reason:' label from the text",
                    next=render_verb(
                        "put",
                        door.type,
                        id=subject,
                        text=_HOLD_EXAMPLE,
                        tags=[HOLD_TAG],
                    ),
                )
        # A tag's reason= arrives normalized by _reason.take (the text the tag
        # door stores); a comment put's text is judged exactly as stored.
        why = ((write.text if write.verb == "put" else write.reason) or "").strip()
        where = "the comment text" if write.verb == "put" else "reason="
        if not why:
            raise BadInput(
                f"{HOLD_TAG} needs a reason: who holds the {door.type}, why, "
                "and until when (a bare hold outlives its cause)",
                next=again,
            )
        if hold_review_date(why) is None:
            raise BadInput(
                f"{HOLD_TAG} needs a review date (YYYY-MM-DD, e.g. 'review by "
                f"2026-12-15') in {where}: the date is when the hold comes "
                "back up for review; lifting it stays a tag remove",
                next=again,
            )
        if not hold_reason_has_why(why):
            raise BadInput(
                f"{HOLD_TAG} needs the why as well as the until-when: {where} "
                f"naming only a review date never says why the {door.type} is held",
                next=again,
            )


class IssueFixture(ContentHandler):
    """An open issue with append-only discussion and ordinary status tags."""

    type = "gripe"
    code = "gr"
    default_tags = ("STATUS:open",)
    comment_type = "gripe_comment"
    # Workflow code decides from live comments (_comment_delete).
    comments_are_evidence = True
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
        HoldNeedsReason(),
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


@pytest.fixture(autouse=True)
def issue_registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Exercise plugin policies against the same sample records."""
    register = registry._plugin_entries
    entry = registry.KindEntry(
        "gripe", "gr", "core", (__name__, "IssueFixture"), "gripe_comment"
    )
    monkeypatch.setattr(registry, "_plugin_entries", lambda: [*register(), entry])
    registry.clear()
    try:
        yield
    finally:
        registry.clear()
