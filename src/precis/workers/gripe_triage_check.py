"""The todorows-diff checks for gripe triage: candidates and claimed reports.

Registers ``queues.open_gripes_for_claim``, ``queues.gripes_missing_dispatch_inputs``
and ``body.gripe_reports_with_asks`` into ``precis.todocore.check.CHECKS``
against their ``todocore.gripe_claim`` forms. They read the worker's own
patterns and constants, so they live above the todocore fence: todocore never
imports the worker. ``scripts/todorows-diff`` imports this module before
``check.main`` so the checks are listed and run.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from mcp_dispatch_pg import Content
from psycopg import Connection

from precis.todo import TERMINAL_TODO_STATUSES
from precis.todocore import check, gripe_claim, read
from precis.todorows import body, queues
from precis.workers import gripe_triage as gt

TRIAGE_CUT_TAG = "an OPEN tag the copy cut (retry and cluster marks)"
#: The OPEN prefixes ``port.tag_cut`` removes (docs/reference/port-copy.md).
_TRIAGE_CUT_PREFIXES = (
    "attempt:",
    "child-failed:",
    "plan:",
    "topic:",
    "interest:",
    "cluster:",
    "quest:",
    "release-main:",
    "rescue-sig:",
    "release-review-wait:",
    "discovered-via:cite:",
)


def _triage_params() -> dict[str, Any]:
    return {
        "miss_pattern": gt._MISS_RE.pattern,
        "miss_limit": gt._MISS_LIMIT,
        # Every candidate, not one batch: the whole selection is compared.
        "limit": 100_000,
    }


def _triage_open_calls(inputs: check.Inputs) -> list[check.Call]:
    return [
        {
            **_triage_params(),
            "reopened_tag": gt._REOPENED_TAG,
            "flood_tag": gt._FLOOD_TAG,
            "claim_minutes": gt._CLAIM_MINUTES,
        }
    ]


def _triage_backfill_calls(inputs: check.Inputs) -> list[check.Call]:
    return [
        {
            **_triage_params(),
            "statuses": list(gt._BACKFILL_STATUSES),
            "claim_minutes": gt._CLAIM_MINUTES,
        }
    ]


def _without_lease_window(call: check.Call) -> check.Call:
    """The old lease window has no core input: the copied stamp is ignored."""
    return {k: v for k, v in call.items() if k != "claim_minutes"}


def _triage_candidate_reasons(
    inputs: check.Inputs,
    call: check.Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    """Each differing candidate is a gripe changed on core, and the rest agree.

    A candidate only one side selects, or whose row differs (the reopened
    flag), is excused only when that gripe itself changed on core after the
    copy. The excused ids are then dropped from both answers and the rest
    must match row for row, in order: one changed gripe never excuses a
    vanished, mis-flagged or reordered unchanged one.
    """
    old_rows = [tuple(row) for row in old or []]
    new_rows = [tuple(row) for row in new or []]
    old_by = {int(row[0]): row for row in old_rows}
    new_by = {int(row[0]): row for row in new_rows}
    differing = {
        id for id in old_by.keys() | new_by.keys() if old_by.get(id) != new_by.get(id)
    }
    if not differing:
        return None
    rows = read.records(content, differing)
    for id in differing:
        row = rows.get(id)
        if row is None or not check._gripes_changed(content, [row], inputs.copied_at):
            return None
    if [r for r in old_rows if int(r[0]) not in differing] != [
        r for r in new_rows if int(r[0]) not in differing
    ]:
        return None
    return check.GRIPE_CHANGED


def _triage_report_calls(inputs: check.Inputs) -> list[check.Call]:
    ids = inputs.open_gripes + list(check.MISSING_IDS)
    return [
        {"ref_ids": ids[i : i + check.BATCH]} for i in range(0, len(ids), check.BATCH)
    ]


def _triage_tags(names: Any) -> tuple[str, ...]:
    """OPEN and FLAG are one namespace on core."""
    return tuple(
        sorted(
            {"OPEN:" + str(n).split(":", 1)[1] for n in names or () if ":" in str(n)}
        )
    )


def _triage_report_row(row: Sequence[Any]) -> tuple[Any, ...]:
    """The old row as triage reads it: owner-filed is ``set_by == 'user'``."""
    return (
        int(row[0]),
        row[1],
        row[2],
        row[3],
        row[4] == "user",
        row[5],
        _triage_tags(row[6]),
        int(row[7]),
        *row[8:15],
    )


def _old_triage_reports(conn: Connection[Any], call: check.Call) -> Any:
    rows = body.gripe_reports_with_asks(
        conn,
        answered_ask_from_sql=gt._answered_ask_from("r.ref_id"),
        recommend_before_sql=gt._recommend_text_sql("r.ref_id", "<="),
        recommend_after_sql=gt._recommend_text_sql("r.ref_id", ">"),
        ruling_chunk_kinds=list(gt._RULING_CHUNK_KINDS),
        ruling_pattern=gt._RULING_SQL,
        comment_kind=gt._COMMENT_KIND,
        spec_prefix=f"{gt._NEEDS_SPEC_PREFIX}%",
        digest=gt._DIGEST_META,
        terminal_statuses=sorted(TERMINAL_TODO_STATUSES),
        answer_pattern=gt._ANSWER_BODY_RE,
        recommend_prefix=f"{gt._RECOMMEND_PREFIX}%",
        ref_ids=call["ref_ids"],
    )
    return sorted(_triage_report_row(row) for row in rows)


def _new_triage_reports(content: Content, call: check.Call) -> Any:
    rows = gripe_claim.reports(
        content,
        call["ref_ids"],
        ruling_pattern=gt._RULING_SQL,
        comment_kind=gt._COMMENT_KIND,
        spec_prefix=gt._NEEDS_SPEC_PREFIX,
        digest=gt._DIGEST_META,
        terminal_statuses=sorted(TERMINAL_TODO_STATUSES),
        answer_pattern=gt._ANSWER_BODY_RE,
        recommend_prefix=gt._RECOMMEND_PREFIX,
        priority_nudge_prefix=gt._PRIORITY_NUDGE_PREFIX,
    )
    return sorted(
        (
            r.id,
            r.title,
            r.created_at,
            r.meta,
            gt.core_set_by(r.created_by) == "user",
            r.body,
            _triage_tags(r.tags),
            r.dup_count,
            r.ruled_at,
            r.spec_asked_at,
            r.ask_todo_at,
            r.ask_tag_at,
            r.answered_at,
            r.rec_before,
            r.rec_after,
        )
        for r in rows
    )


def _triage_report_reasons(
    inputs: check.Inputs,
    call: check.Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    """Per differing gripe: changed on core, or only cut tags are missing."""
    old_rows = {row[0]: row for row in old or []}
    new_rows = {row[0]: row for row in new or []}
    reasons: set[str] = set()
    for id in old_rows.keys() | new_rows.keys():
        before, after = old_rows.get(id), new_rows.get(id)
        if before == after:
            continue
        found = read.records(content, [id])
        if found and check._gripes_changed(
            content, list(found.values()), inputs.copied_at
        ):
            reasons.add(check.GRIPE_CHANGED)
            continue
        if before is not None and after is not None:
            same_else = before[:6] + before[7:] == after[:6] + after[7:]
            cut = set(before[6]) - set(after[6])
            if (
                same_else
                and set(after[6]) <= set(before[6])
                and all(t[len("OPEN:") :].startswith(_TRIAGE_CUT_PREFIXES) for t in cut)
            ):
                reasons.add(TRIAGE_CUT_TAG)
                continue
        return None
    return "; ".join(sorted(reasons)) or None


TRIAGE_READS = (
    check.Check(
        "queues.open_gripes_for_claim",
        _triage_open_calls,
        check._old(queues.open_gripes_for_claim),
        lambda content, call: gripe_claim.open_candidates(
            content, now=datetime.now(UTC), **_without_lease_window(call)
        ),
        _triage_candidate_reasons,
        lambda old, new: [tuple(r) for r in old] == [tuple(r) for r in new],
    ),
    check.Check(
        "queues.gripes_missing_dispatch_inputs",
        _triage_backfill_calls,
        check._old(queues.gripes_missing_dispatch_inputs),
        lambda content, call: gripe_claim.backfill_candidates(
            content, **_without_lease_window(call)
        ),
        _triage_candidate_reasons,
        lambda old, new: [tuple(r) for r in old] == [tuple(r) for r in new],
    ),
    check.Check(
        "body.gripe_reports_with_asks",
        _triage_report_calls,
        _old_triage_reports,
        _new_triage_reports,
        _triage_report_reasons,
    ),
)
check.CHECKS.update((c.name, c) for c in TRIAGE_READS)
