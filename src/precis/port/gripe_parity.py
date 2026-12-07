"""Read-only comparisons of frozen gripe tables with their copied core records.

One REPEATABLE READ snapshot covers the sample and comparisons. Content supplies
the live core records and ordered comment pieces; only this port module reads
the frozen source tables. Shared checker functions own connection safeguards,
comparison counts and the known tag-copy differences.
Live source pieces exclude superseded chunks, matching the copy's body folding
and piece selection even when an old chunk has no retirement timestamp.
"""

from __future__ import annotations

import argparse
import random
import sys
from collections.abc import Iterator, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp_dispatch_pg import Content, Record
from psycopg import Connection

from precis import jobapi
from precis.todocore import check, read, tags
from precis.todocore.status import status

connect = check.connect
begin = check.begin
CLOSED_SAMPLE = 200


def _pages(content: Content, **filters: Any) -> Iterator[Record]:
    offset = 0
    while True:
        rows = content.find(limit=1000, offset=offset, **filters)
        assert isinstance(rows, list)
        yield from rows
        if len(rows) < 1000:
            return
        offset += len(rows)


def sample(content: Content, *, copied_at: datetime, seed: int) -> check.Inputs:
    """All nonterminal gripes, a seeded reservoir of both closed statuses, missing ids."""
    inputs = check.Inputs(copied_at=copied_at)
    inputs.open_gripes = [
        row.id
        for row in _pages(
            content, types="gripe", without=check.GRIPE_TERMINAL, view="keywords"
        )
    ]
    rng = random.Random(seed)
    seen = 0
    for terminal in check.GRIPE_TERMINAL:
        for row in _pages(content, types="gripe", tags=[terminal], view="keywords"):
            seen += 1
            if len(inputs.closed_gripes) < CLOSED_SAMPLE:
                inputs.closed_gripes.append(row.id)
            elif (picked := rng.randrange(seen)) < CLOSED_SAMPLE:
                inputs.closed_gripes[picked] = row.id
    return inputs


def _old_body(conn: Connection[Any], call: check.Call) -> Any:
    row = conn.execute(
        "SELECT (SELECT string_agg(c.text, E'\\n\\n' ORDER BY c.ord, c.chunk_id)"
        " FROM public.chunks c WHERE c.ref_id = r.ref_id"
        " AND c.chunk_kind = 'gripe_body' AND c.retired_at IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM public.chunk_supersede s"
        " WHERE s.old_chunk_id = c.chunk_id))"
        " FROM public.refs r WHERE r.ref_id = %s AND r.kind = 'gripe'"
        " AND r.retired_at IS NULL",
        (call["ref_id"],),
    ).fetchone()
    return row


def _old_comments(
    conn: Connection[Any], call: check.Call
) -> list[tuple[int, str | None]]:
    rows = conn.execute(
        "SELECT c.text FROM public.chunks c JOIN public.refs r USING(ref_id)"
        " WHERE r.ref_id = %s AND r.kind = 'gripe' AND r.retired_at IS NULL"
        " AND c.chunk_kind = 'gripe_comment' AND c.retired_at IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM public.chunk_supersede s"
        " WHERE s.old_chunk_id = c.chunk_id)"
        " ORDER BY c.ord, c.chunk_id",
        (call["ref_id"],),
    ).fetchall()
    return list(enumerate(row[0] for row in rows))


def _old_tags(conn: Connection[Any], call: check.Call) -> list[tuple[str]]:
    return sorted(
        (row[0],)
        for row in conn.execute(
            "SELECT DISTINCT t.value FROM public.ref_tags rt"
            " JOIN public.tags t USING(tag_id) JOIN public.refs r USING(ref_id)"
            " WHERE r.ref_id = %s AND r.kind = 'gripe' AND r.retired_at IS NULL"
            " AND t.namespace = 'OPEN' ORDER BY t.value",
            (call["ref_id"],),
        ).fetchall()
    )


def _old_status(conn: Connection[Any], call: check.Call) -> list[tuple[str]]:
    return sorted(
        ("STATUS:" + row[0],)
        for row in conn.execute(
            "SELECT DISTINCT t.value FROM public.ref_tags rt"
            " JOIN public.tags t USING(tag_id) JOIN public.refs r USING(ref_id)"
            " WHERE r.ref_id = %s AND r.kind = 'gripe' AND r.retired_at IS NULL"
            " AND t.namespace = 'STATUS' ORDER BY t.value",
            (call["ref_id"],),
        ).fetchall()
    )


def _gripe(content: Content, call: check.Call) -> Record | None:
    return read.live(content, [call["ref_id"]], types=["gripe"]).get(call["ref_id"])


def _comments(content: Content, call: check.Call) -> list[Record]:
    return list(
        _pages(
            content,
            types="gripe_comment",
            under=call["ref_id"],
            order="pos",
            view="full",
        )
    )


def _new_body(content: Content, call: check.Call) -> tuple[str | None] | None:
    row = _gripe(content, call)
    return None if row is None else (row.text,)


def _new_tags(content: Content, call: check.Call) -> list[tuple[str]]:
    row = _gripe(content, call)
    return [] if row is None else [(name,) for name in tags.open_names(row)]


def _new_status(content: Content, call: check.Call) -> list[tuple[str]]:
    row = _gripe(content, call)
    value = None if row is None else status(row)
    return [] if value is None else [("STATUS:" + value,)]


def _changed(
    inputs: check.Inputs,
    call: check.Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    row = _gripe(content, call)
    if row is None:
        return None
    if row.created_at > inputs.copied_at:
        return "a gripe created on core after the copy"
    if row.edited_at is not None and row.edited_at > inputs.copied_at:
        return "a gripe edited on core after the copy"
    for piece in _comments(content, call):
        if piece.created_at > inputs.copied_at or (
            piece.edited_at is not None and piece.edited_at > inputs.copied_at
        ):
            return "a gripe commented on core after the copy"
    return None


CHECKS = (
    check.Check("body", check._ids, _old_body, _new_body, _changed),
    check.Check(
        "comments",
        check._ids,
        _old_comments,
        lambda content, call: list(
            enumerate(row.text for row in _comments(content, call))
        ),
        _changed,
    ),
    check.Check(
        "open tags",
        check._ids,
        _old_tags,
        _new_tags,
        check._either(_changed, check._tags_differ(check._any)),
    ),
    check.Check(
        "STATUS",
        check._ids,
        _old_status,
        _new_status,
        check._either(_changed, check._several_statuses),
    ),
)


def report(outcomes: Sequence[check.Outcome], inputs: check.Inputs, seed: int) -> str:
    """Counts first, followed by at most five examples of each difference or error."""
    shared = check.report(outcomes, inputs, seed)
    details = shared[shared.index("| Function |") :]
    return (
        "# gripe-parity\n\n"
        f"Copy taken at {inputs.copied_at.isoformat()}; sample seed {seed}.\n"
        f"Sample: {len(inputs.open_gripes)} open gripes, "
        f"{len(inputs.closed_gripes)} closed gripes, "
        f"{len(check.MISSING_IDS)} missing ids.\n\n" + details
    )


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="scripts/gripe-parity",
        description="Compare frozen gripes with core, in a read-only snapshot.",
    )
    parser.add_argument("--database-url", required=True, help="no default")
    parser.add_argument("--report", required=True, type=Path, help="report file")
    parser.add_argument(
        "--copied-at",
        required=True,
        type=datetime.fromisoformat,
        help="when the copy was taken (ISO 8601 with offset)",
    )
    parser.add_argument("--timeout", type=int, default=60, help="seconds per statement")
    parser.add_argument("--seed", type=int, default=20261207)
    args = parser.parse_args(argv)
    if args.copied_at.utcoffset() is None:
        parser.error("Pass --copied-at with a time zone offset")
    if args.timeout < 1:
        parser.error("Pass --timeout of 1 or more")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = _arguments(sys.argv[1:] if argv is None else argv)
    inputs = check.Inputs(copied_at=args.copied_at)
    outcomes: list[check.Outcome] = []
    conn = None
    try:
        conn = connect(args.database_url)
        begin(conn, timeout_seconds=args.timeout)
        content = Content(conn, actor=jobapi.WORKER_ACTOR)
        inputs = sample(content, copied_at=args.copied_at, seed=args.seed)
        for item in CHECKS:
            outcomes.append(check.compare(item, conn, content, inputs))
    except check.CALL_ERRORS as error:
        outcome = check.Outcome("failed call", calls=1, errors=1)
        outcome.error_examples.append(f"{type(error).__name__}: {error}")
        outcomes.append(outcome)
    finally:
        if conn is not None:
            conn.rollback()
            conn.close()
    args.report.write_text(report(outcomes, inputs, args.seed), encoding="utf-8")
    for outcome in outcomes:
        print(
            f"{outcome.name}: {outcome.calls} calls, {outcome.equal} equal, "
            f"{sum(outcome.expected.values())} expected, "
            f"{outcome.unexpected} unexpected, {outcome.errors} errors"
        )
    print(f"report: {args.report}")
    return 0 if all(outcome.clean for outcome in outcomes) else 1
