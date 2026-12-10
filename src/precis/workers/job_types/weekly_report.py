"""Deterministic weekly report job; no model invocation or prose rewrite."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from precis.content import is_copied
from precis.reports.weekly import (
    NoDraftHeading,
    bound,
    collect,
    decided,
    render_markdown,
    window,
    write_tables,
)
from precis.workers.job_types import JobTypeSpec

_log = logging.getLogger(__name__)


def _fail(ctx: Any, exc: Exception, *, params: bool) -> None:
    if params:
        ctx.record_failure(f"weekly_report: {exc}; next: check params and retry")
        return
    # A ledger, database or configuration failure is not a parameter error:
    # keep its own message and class it as infrastructure. Adopt
    # precis.port.layout (copied, not copied, unknown) here once it is on main.
    ctx.record_failure(
        f"weekly_report: {exc}; next: retry; if it fails again, check the "
        "database, the copy ledger and the job-store switch",
        failure_class="infra",
    )


def _dispatch(ctx: Any, spec: JobTypeSpec) -> None:
    del spec
    params = ctx.meta.get("params") or {}
    until = params.get("until") or datetime.now(UTC).isoformat()
    # Only the parameters (dates, the draft/section pair, a draft heading)
    # get the params hint; every other failure is infra with its own message.
    try:
        since = params.get("since") or (bound(until) - timedelta(days=7)).isoformat()
        if bool(params.get("draft")) != bool(params.get("section")):
            raise ValueError("draft and section must be supplied together")
        window(since, until)
    except (ValueError, OverflowError) as exc:
        # OverflowError: a bound at the calendar's edge (until=0001-01-01).
        _fail(ctx, exc, params=True)
        return
    try:
        # The layout is read once; inside the scope collect and write_tables
        # answer from it, and an unreadable ledger raises here (infra).
        copied = is_copied(ctx.store)
        with decided(ctx.store, copied):
            data = collect(ctx.store, since, until)
            draft_write = "not requested"
            if params.get("draft") and copied:
                # The draft kind is not on core; its old tables are frozen there.
                draft_write = (
                    "skipped: this database was copied to the new layout and "
                    "the draft tables are frozen"
                )
                _log.info("weekly_report: draft write skipped on core")
                data["Draft write"] = [{"note": draft_write}]
            elif params.get("draft"):
                try:
                    write_tables(ctx.store, params["draft"], params["section"], data)
                except NoDraftHeading as exc:
                    _fail(ctx, exc, params=True)
                    return
                draft_write = "written"
        ctx.append_chunk("job_summary", render_markdown(data))
        ctx.set_meta(
            weekly_report={
                "since": since,
                "until": until,
                "tables": len(data),
                "layout": "copied" if copied else "not copied",
                "draft_write": draft_write,
            }
        )
    except Exception as exc:
        _fail(ctx, exc, params=False)


SPEC = JobTypeSpec(
    name="weekly_report",
    params_schema={
        "type": "object",
        "properties": {
            key: {"type": "string"} for key in ("since", "until", "draft", "section")
        },
        "additionalProperties": False,
        "dependentRequired": {"draft": ["section"], "section": ["draft"]},
    },
    compatible_executors=frozenset({"job_inproc"}),
    requires=frozenset(),
    description="Collect weekly factory tables, with optional draft output on legacy databases.",
    dispatch=_dispatch,
)
