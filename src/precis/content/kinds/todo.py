"""Todo declarations on the shared Content doors.

Todos keep prose on the record and discussion in ordered comment pieces.
The handler owns under so tree scopes reach Content without legacy expansion,
and put places a new todo under a todo the caller may write (parent_id,
precis.content.placement).
Execution and plan metadata are excluded here: accepting those keys
would bypass their domain validation. The plan markers are system tags: only
the factory makes a tree a plan or takes it out of one. Closing by done or won't-do releases
claims; auto-timeout hides a todo from open listings without releasing them.
A worker cannot claim over a live lease another holds, and only the owner
lifts halt.
"""

from mcp_dispatch_pg import Record

from precis.content import daily, gate
from precis.content.action_hub import ActionHub
from precis.content.handler import ContentHandler
from precis.content.user_secret import refuse_user_secret
from precis.derive.policy import ACTION
from precis.protocol import KindSpec
from precis.todo import TERMINAL_TODO_STATUSES
from precis.todocore.plan import ROOT_TAG
from precis.todocore.tags import CLAIM_NAMESPACE


class TodoHandler(ActionHub):
    """A task with append-only discussion, tree scope and claim release."""

    type = "todo"
    derive_policy = ACTION
    code = "td"
    default_tags = ("STATUS:open",)
    comment_type = "todo_comment"
    # Workflow code decides from live comments (_comment_delete).
    comments_are_evidence = True
    terminal_statuses = tuple(sorted(TERMINAL_TODO_STATUSES))
    log_puts = False
    owns_under = True
    placeable = True
    release_namespaces = (CLAIM_NAMESPACE,)
    release_statuses = ("done", "won't-do")
    tag_rules = (
        refuse_user_secret,
        daily.claim_rule,
        gate.ClaimIsALease(
            namespace=CLAIM_NAMESPACE,
            elsewhere='pick another leaf from search {"t":"todo","doable":true}',
        ),
        gate.OwnerLifts("halt"),
    )
    #: The plan markers the factory alone writes: ``plan-root`` makes a tree a
    #: plan the tick dispatches under factory authority; ``plan:<root>`` is
    #: the old membership tag (cut by the copy, never read on core).
    #: ``verdict:moot`` is written only by the tick and the run worker
    #: (plan_dispatch._step_moot, run_slice.close_todo); it makes the tick
    #: close the plan. ``release-pass`` marks the release plan the tick's
    #: ``_open_release_pass`` trusts (oldest open one wins); only
    #: ``plans.templates.mint_release_pass`` writes it, on raw Content.
    system_tags = (ROOT_TAG, "plan:", "verdict:moot", "release-pass")
    read_only_put = gate.ReadOnlyPut(tags=("gripe",))

    def fisheye_expand(
        self, record: Record, viewer: gate.Principal
    ) -> list[Record | str]:
        return [
            *super().fisheye_expand(record, viewer),
            *daily.expand(self, record, viewer),
        ]

    spec = KindSpec(
        kind=type,
        uses_legacy_content=False,
        title="Todo",
        description=(
            "A task with a prose body, tags, graph links and ordered comments. "
            "New tasks start open; done, won't-do and auto-timeout leave the "
            "open listing. Adding done or won't-do releases claim leases."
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
