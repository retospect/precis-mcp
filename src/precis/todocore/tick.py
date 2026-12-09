"""Core read projections for the plan tick's late dispatch decisions."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from mcp_dispatch_pg import Content
from psycopg import Connection

from precis import jobapi
from precis.todocore import comments, plan, read, status, tags

#: How long a hand session's pre-land stamp holds overlapping work without
#: any run history behind it. ``mint_hand_land`` stamps ``pending_land``
#: (and ``hand_land``) without a ``run_slice`` job by design, so the
#: orphan-stamp rule would release the branch while its review judges it.
#: The stamp is counted from the stamped todo's creation; a review stalled
#: past the factory's review stage deadline is the rescue pass's item, and
#: its ``rescue:`` tag drops the hold anyway.
HAND_LAND_HOLD_MAX_AGE = timedelta(hours=24)


def overlap_inputs(
    content: Content,
    ids: list[int],
    *,
    target_key: str,
    branch_files_key: str,
    body_kind: str,
    comment_kind: str,
) -> list[tuple[Any, ...]]:
    """Land target, retry marker, stamped files, and ordered todo pieces."""
    out: list[tuple[Any, ...]] = []
    for id, row in sorted(read.records(content, ids).items()):
        attempts = [t for t in tags.open_names(row) if t.startswith("attempt:")]
        if (attempt := read.attempt(row)) is not None:
            attempts.append(f"attempt:{attempt}")
        prefix = (
            id,
            read.value(row, target_key),
            attempts,
            read.value(row, branch_files_key),
        )
        # The old reader selected body_kind chunks only: another kind's
        # record (a gripe's gripe_body) had no pieces there.
        pieces: list[tuple[float, str, str | None]] = (
            [(0, body_kind, row.text)]
            if row.text is not None and body_kind == f"{row.type}_body"
            else []
        )
        pieces.extend(
            (piece.pos or 0, comment_kind, piece.text)
            for piece in comments.pieces(content, id, "todo_comment", retired=True)
        )
        out.extend((*prefix, *piece) for piece in sorted(pieces, key=lambda p: p[0]))
        if not pieces:
            out.append((*prefix, None, None, None))
    return out


def tagged_descendants_created_since(
    content: Content, root: int, since: datetime, tag: str
) -> list[tuple[int]]:
    """Live todo descendants, including the root, within the old 25-edge cap."""
    found = read.live(content, [root])
    frontier = [root]
    for _ in range(25):
        children = [
            row
            for parent in frontier
            for row in plan._find(content, parent=parent)
            if row.type == "todo"
        ]
        found.update((row.id, row) for row in children)
        frontier = [row.id for row in children]
        if not frontier:
            break
    return [
        (id,)
        for id, row in sorted(found.items())
        if row.created_at >= since and tag in tags.open_names(row)
    ]


def judges_by_job(content: Content) -> dict[int, list[int]]:
    """``{job: live todos judging it}`` (``judges.job``), in one scan."""
    found: dict[int, list[int]] = {}
    for row in plan._find(content):
        value = read.value(row, "judges")
        if isinstance(value, dict) and value.get("job") is not None:
            target = value["job"]
            job = int(target if isinstance(target, str) else read._jsonb_text(target))
            found.setdefault(job, []).append(row.id)
    return found


def judging_job(content: Content, job: int) -> tuple[int] | None:
    """A live todo judging the requested job, without filtering its STATUS."""
    return (1,) if job in judges_by_job(content) else None


def breaker_asks(
    content: Content, terminal: set[str]
) -> list[tuple[int, dict[str, Any]]]:
    """Live breaker-object todos whose STATUS is not terminal."""
    return [
        (row.id, breaker)
        for row in plan._find(content)
        if isinstance(breaker := read.value(row, "breaker"), dict)
        and status.status(row) not in terminal
    ]


def started_slices(
    content: Content,
    connection: Connection[Any],
    *,
    branch_files_key: str,
    branch_head_key: str,
    attempt_free_key: str,
    ruling_statuses: set[str],
    now: datetime | None = None,
) -> list[tuple[Any, ...]]:
    """The started-build hold projection, with jobs read through jobapi."""

    def head(value: Any) -> str | None:
        item = value.get("head") if isinstance(value, dict) else None
        if item is None:
            return None
        return item if isinstance(item, str) else read._jsonb_text(item)

    now = now if now is not None else datetime.now(UTC)

    jobs = jobapi.runs(connection, jobapi.Where(job_type=["run_slice", "land_slice"]))
    by_parent: dict[int, list[jobapi.Run]] = {}
    for job in jobs:
        if job.parent is not None:
            by_parent.setdefault(job.parent, []).append(job)
    out: list[tuple[Any, ...]] = []
    for row in plan._find(content):
        meta = read.meta(row)
        if "generate" in meta or status.status(row) in ruling_statuses:
            continue
        children = by_parent.get(row.id, [])
        live = [
            job
            for job in children
            if job.state not in jobapi.TERMINAL
            and (job.job_type == "land_slice" or job.state == "running")
        ]
        pending = read.value(row, "pending_land")
        pending_head = head(pending)
        land_jobs = [job for job in children if job.job_type == "land_slice"]
        latest_land = max(land_jobs, key=lambda job: job.id, default=None)
        dead = (
            latest_land is not None
            and latest_land.state in set(jobapi.TERMINAL) - {"succeeded"}
            and head(latest_land.params) == pending_head
        )
        # pending_land is stamped by a finishing run_slice: one with no run_slice
        # child at all predates the job history and nothing can ever clear it —
        # except a hand session's pre-land review (meta.hand_land), which stamps
        # pending_land with no run_slice job by design; that hold lapses once the
        # stamp is older than HAND_LAND_HOLD_MAX_AGE.
        orphan = not any(job.job_type == "run_slice" for job in children)
        if orphan:
            orphan = not (
                read.value(row, "hand_land") is True
                and now - row.created_at < HAND_LAND_HOLD_MAX_AGE
            )
        if not live and (not isinstance(pending, dict) or dead or orphan):
            continue
        landing = any(job.job_type == "land_slice" for job in live)
        heads = (
            list(
                dict.fromkeys(
                    head(job.params) for job in live if job.job_type == "land_slice"
                )
            )
            if landing
            else [pending_head]
        )
        runs = sum(
            job.job_type == "run_slice"
            and job.state in set(jobapi.TERMINAL) - {"cancelled"}
            and not any(
                key in jobapi.run_meta(job)
                for key in (attempt_free_key, "host_refusal", "host_fault")
            )
            for job in children
        )
        out.append(
            (
                row.id,
                landing,
                isinstance(pending, dict) and not dead,
                read.value(row, branch_files_key),
                read.text(row, branch_head_key),
                heads,
                runs,
            )
        )
    return out
