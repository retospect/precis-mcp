"""Rollback comparisons of factory writers on an enabled disposable database.

The coordinator sets the database setting ``precis.write_check = on`` only on
the disposable copy. The command checks it before sampling and again inside
every writer transaction. One borrowed connection backs every Store checkout;
even post-mint comments and nested transactions stay below an outer transaction
with ``force_rollback=True``. Content has no embedder, so comparison cannot call
an embedding service. Sequence allocations, as with any PostgreSQL rollback,
are consumed; records, tags, links, state and comments never persist.

Reports use sample ordinals and differing fields, never copied report prose or
database credentials. Normalized values remain in memory. Quest annotation is
outside these standalone, parentless gripe cases and is suppressed on the old
side; no quest is attached by either writer.
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import psycopg
from mcp_dispatch_pg import Content
from psycopg import Connection, sql

from precis import jobapi
from precis.plans import templates
from precis.store import Store
from precis.store.pool import PrecisPool
from precis.todocore import read
from precis.todocore import score as core_score
from precis.todocore.check import EXAMPLES, Outcome
from precis.todorows import diff

CASES = ("mint_gripe_fix_direct", "gripe_dispatch._append_comment")
EXPECTED = (
    "plan:<root> on old nodes vs plan-root on the core root (tree membership)",
    "metadata split into data and state (joined under the old metadata keys)",
    "body chunk vs record text; comment chunks vs comment pieces",
    "set times and creators (including filed_by and comment attribution)",
)
_ATTRIBUTION = frozenset({"filed_by", "authored_by", "principal", "set_by"})
_COMMENT_TEXT = "dispatch: write-check append"
_ONCE_TEXT = "dispatch: write-check once"


class _BorrowedPool(PrecisPool):
    """Store-compatible pool that cannot open or commit another connection."""

    def __init__(self, connection: Connection[Any]) -> None:
        # Deliberately do not initialize pool workers or any network factory.
        self._borrowed = connection

    @contextmanager
    def connection(self, timeout: float | None = None) -> Iterator[Connection[Any]]:
        yield self._borrowed


def require_enabled(connection: Connection[Any]) -> None:
    """Refuse unless the coordinator enabled this disposable database."""
    row = connection.execute(
        "SELECT current_setting('precis.write_check', true)"
    ).fetchone()
    if row is None or row[0] != "on":
        raise RuntimeError(
            "Refusing to run: precis.write_check must be on. The coordinator "
            "must set precis.write_check = on on the disposable database only."
        )


def _records(content: Content, **filters: Any) -> list[Any]:
    rows: list[Any] = []
    while True:
        page = content.find(limit=1000, offset=len(rows), **filters)
        assert isinstance(page, list)
        rows.extend(page)
        if len(page) < 1000:
            return rows


def _replace(value: Any, keys: dict[int, str], field: str = "") -> Any:
    """Replace typed minted handles and identity fields, preserving other numbers."""
    if isinstance(value, dict):
        return {key: _replace(item, keys, key) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_replace(item, keys, field) for item in value]
    if isinstance(value, int) and not isinstance(value, bool):
        if field.endswith("_id") or field in {"source_todo", "root", "parent"}:
            return keys.get(value, value)
        return value
    if isinstance(value, str):
        value = re.sub(
            r"\b(td|todo:)([0-9]+)\b",
            lambda match: (
                f"todo:{keys[int(match[2])]}" if int(match[2]) in keys else match[0]
            ),
            value,
        )
        return re.sub(
            r'(\bslice/|"id"\s*:\s*"?)([0-9]+)\b',
            lambda match: (
                match[1] + keys[int(match[2])] if int(match[2]) in keys else match[0]
            ),
            value,
        )
    return value


def normalize(
    nodes: Sequence[dict[str, Any]],
    ids: dict[str, int],
    *,
    core: bool,
) -> dict[str, Any]:
    """Join layouts and key nodes, containment and links by template node keys.

    Each input node carries id, type, title, parent, data, state, tags, text,
    comments and links. Old metadata uses data with an empty state. Timestamp
    and creator columns are deliberately outside the semantic projection.
    Plan membership is checked on every node, not merely discarded as a tag.
    """
    keys = {id: key for key, id in ids.items()}
    raw = {node["id"]: node for node in nodes}
    out: dict[str, Any] = {}
    for key, id in ids.items():
        if id not in raw:
            out[key] = {"missing": True}
            continue
        node = raw[id]
        tags = set(node["tags"])
        meta = dict(node.get("data") or {})
        for old, state_key in read.STATE_KEYS.items():
            if state_key in node.get("state", {}):
                meta[old] = node["state"][state_key]
        meta = {name: item for name, item in meta.items() if name not in _ATTRIBUTION}
        unmapped_state = {
            name: item
            for name, item in node.get("state", {}).items()
            if name not in read.STATE_KEYS.values()
        }
        if core:
            # Only the nearest root counts; a misplaced root tag on a child
            # changes its membership and is an unexplained difference.
            cursor: int | None = id
            visited: set[int] = set()
            membership = None
            while cursor is not None and cursor in raw and cursor not in visited:
                visited.add(cursor)
                if "plan-root" in raw[cursor]["tags"]:
                    membership = keys.get(cursor)
                    break
                cursor = raw[cursor]["parent"]
            tags.discard("plan-root")
        else:
            plans = sorted(tag for tag in tags if tag.startswith("plan:"))
            membership = (
                keys.get(int(plans[0][5:]))
                if len(plans) == 1 and plans[0][5:].isdigit()
                else None
            )
            tags.difference_update(plans)
        out[key] = {
            "type": node["type"],
            "title": _replace(node["title"], keys),
            "parent": keys.get(node["parent"], node["parent"]),
            "meta": _replace(meta, keys),
            "state": unmapped_state,
            "tags": sorted(tags),
            "plan": membership,
            "text": _replace(node.get("text") or "", keys),
            "comments": [_replace(text, keys) for text in node.get("comments", [])],
            "links": sorted(
                (relation, str(keys.get(target, f"external:{target}")))
                for relation, target in node.get("links", [])
            ),
        }
    return out


def old_mint(connection: Connection[Any], mint: templates.PlanMint) -> dict[str, Any]:
    """Read an old mint back through comparison-only SQL."""
    ids = list(mint.ids.values())
    nodes = {
        id: {
            "id": id,
            "type": kind,
            "title": title,
            "parent": parent,
            "data": meta,
            "tags": [],
            "links": [],
            "comments": [],
            "text": "",
        }
        for id, kind, title, parent, meta in diff.written_refs(connection, ref_ids=ids)
    }
    for id, namespace, value in diff.written_tags(connection, ref_ids=ids):
        nodes[id]["tags"].append(
            value if namespace == "OPEN" else f"{namespace}:{value}"
        )
    for src, relation, dst in diff.written_links(connection, ref_ids=ids):
        nodes[src]["links"].append((relation, dst))
    for _, id, kind, text, _ in diff.written_pieces(connection, ref_ids=ids):
        if kind == "todo_body":
            nodes[id]["text"] += text or ""
        elif kind == "todo_comment":
            nodes[id]["comments"].append(text or "")
    return normalize(list(nodes.values()), mint.ids, core=False)


def core_mint(content: Content, mint: templates.PlanMint) -> dict[str, Any]:
    """Read records, tags, state, edges and pieces through Content."""
    nodes: list[dict[str, Any]] = []
    for row in read.records(content, mint.ids.values()).values():
        comments = _records(content, types="todo_comment", under=row.id)
        comments.sort(key=lambda piece: (piece.pos or 0, piece.id))
        nodes.append(
            {
                "id": row.id,
                "type": row.type,
                "title": row.title,
                "parent": row.parent,
                "data": row.data,
                "state": row.state,
                "tags": row.tags,
                "text": row.text,
                "comments": [piece.text or "" for piece in comments],
                "links": [(edge.type, edge.dst) for edge in content.links(row.id)],
            }
        )
    return normalize(nodes, mint.ids, core=True)


@dataclass(frozen=True)
class Snapshot:
    value: dict[str, Any]
    clock: datetime


def run_side(
    connection: Connection[Any],
    case: str,
    gripe: int,
    *,
    core: bool,
    timeout: int,
    score_at: datetime | None = None,
) -> Snapshot:
    """One writer and its readback, always rolled back even on an exception."""
    from precis.workers.gripe_dispatch import _append_comment

    with connection.transaction(force_rollback=True):
        require_enabled(connection)
        row = connection.execute("SELECT now()").fetchone()
        assert row is not None and isinstance(row[0], datetime)
        clock = row[0]
        connection.execute("SET LOCAL TIME ZONE 'UTC'")
        connection.execute(
            sql.SQL("SET LOCAL statement_timeout = {}").format(
                sql.Literal(f"{timeout}s")
            )
        )
        store = Store(_BorrowedPool(connection))
        content = Content(connection, actor=jobapi.WORKER_ACTOR)
        scorer = core_score.score
        # Any second connection would bypass the rolled-back transaction and
        # could reach whatever database the environment names: refuse it.
        refuse = RuntimeError("write-check: a writer tried to open another connection")
        with (
            patch.object(psycopg, "connect", side_effect=refuse),
            patch.object(psycopg.Connection, "connect", side_effect=refuse),
            patch.object(read, "on_core", return_value=core),
            patch.object(read, "reader", side_effect=lambda conn: content),
            patch.object(templates, "log_plan_event", return_value=None),
            patch.object(
                core_score,
                "score",
                side_effect=lambda content, id, now: scorer(
                    content, id, score_at or now
                ),
            ),
        ):
            if case == "mint_gripe_fix_direct":
                mint = templates.mint_gripe_fix_direct(store, gripe_id=gripe)
                value = core_mint(content, mint) if core else old_mint(connection, mint)
            elif case == "gripe_dispatch._append_comment":
                before = (
                    {
                        piece.id
                        for piece in _records(
                            content, types="gripe_comment", under=gripe
                        )
                    }
                    if core
                    else {
                        row[0]
                        for row in diff.written_pieces(connection, ref_ids=[gripe])
                    }
                )
                _append_comment(store, gripe, _COMMENT_TEXT)
                for _ in range(2):
                    _append_comment(store, gripe, _ONCE_TEXT, once_prefix=_ONCE_TEXT)
                if core:
                    added = [
                        piece
                        for piece in _records(
                            content, types="gripe_comment", under=gripe
                        )
                        if piece.id not in before
                    ]
                    added.sort(key=lambda piece: (piece.pos or 0, piece.id))
                    comments = [piece.text for piece in added]
                else:
                    comments = [
                        text
                        for id, _, kind, text, _ in diff.written_pieces(
                            connection, ref_ids=[gripe]
                        )
                        if id not in before and kind == "gripe_comment"
                    ]
                value = {"gripe": {"comments": comments}}
            else:
                raise ValueError(f"Unknown write check {case}")
        return Snapshot(value, clock)


def _equal(left: Any, right: Any) -> bool:
    """SQL/Python float calculations agree to the reader check's tolerance."""
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _equal(left[k], right[k]) for k in left
        )
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            _equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, float) or isinstance(right, float):
        return (
            isinstance(left, (int, float))
            and isinstance(right, (int, float))
            and math.isclose(left, right, rel_tol=1e-9)
        )
    return bool(left == right)


def differing_fields(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Show differing field names without copying source titles or report prose."""
    fields: list[str] = []
    for key in sorted(old.keys() | new.keys()):
        if key not in old or key not in new:
            fields.append(key)
            continue
        for name in sorted(old[key].keys() | new[key].keys()):
            if not _equal(old[key].get(name), new[key].get(name)):
                fields.append(f"{key}.{name}")
    return fields


def compare(
    case: str,
    gripes: Sequence[int],
    run: Callable[[int, bool], Snapshot],
) -> Outcome:
    """Run both sides for each sample; a failed side does not skip the other."""
    outcome = Outcome(case)
    if not gripes:
        outcome.errors = 1
        outcome.error_examples.append("No eligible samples; no writer ran")
    for ordinal, gripe in enumerate(gripes, 1):
        outcome.calls += 1
        sides: list[Snapshot] = []
        errors: list[str] = []
        for core in (False, True):
            try:
                sides.append(run(gripe, core))
            except Exception as error:
                # Exceptions can contain copied titles, handles or credentials.
                errors.append(f"{'core' if core else 'old'}: {type(error).__name__}")
        label = f"sample {ordinal}"
        if errors:
            outcome.errors += 1
            if len(outcome.error_examples) < EXAMPLES:
                outcome.error_examples.append(f"{label}: {', '.join(errors)}")
        elif _equal(sides[0].value, sides[1].value):
            outcome.equal += 1
        else:
            outcome.unexpected += 1
            if len(outcome.unexpected_examples) < EXAMPLES:
                fields = differing_fields(sides[0].value, sides[1].value)
                outcome.unexpected_examples.append(f"{label}: {', '.join(fields)}")
    return outcome


def report(outcomes: Sequence[Outcome], *, seed: int, sample: int) -> str:
    """Markdown report of coverage, normalized differences and failures."""
    lines = [
        "# todorows-write-diff",
        "",
        f"Sample seed {seed}; at most {sample} gripes per case.",
        "Each old/core writer transaction was rolled back.",
        "Score age uses the old transaction clock on both sides; float relative tolerance 1e-9.",
        "",
        "Expected differences normalized for comparison:",
        "",
        *(f"- {reason}." for reason in EXPECTED),
        "",
        "| Case | Calls | Equal | Expected | Unexpected | Errors |",
        "|---|---|---|---|---|---|",
    ]
    for outcome in outcomes:
        lines.append(
            f"| `{outcome.name}` | {outcome.calls} | {outcome.equal} | "
            f"{sum(outcome.expected.values())} | {outcome.unexpected} | {outcome.errors} |"
        )
    for outcome in outcomes:
        if outcome.clean and not outcome.expected:
            continue
        lines += ["", f"## {outcome.name}"]
        for reason, count in outcome.expected.items():
            lines += ["", f"Expected, {reason}: {count}", ""]
            lines += [f"- {line}" for line in outcome.expected_examples[reason]]
        for label, count, examples in (
            ("Unexpected", outcome.unexpected, outcome.unexpected_examples),
            ("Errors", outcome.errors, outcome.error_examples),
        ):
            if count:
                lines += [
                    "",
                    f"{label}: {count}",
                    "",
                    *(f"- {line}" for line in examples),
                ]
    return "\n".join(lines) + "\n"


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="scripts/todorows-write-diff",
        description=(
            "Compare writers on a disposable database, with every transaction rolled back. "
            "The coordinator must set precis.write_check = on on that database only."
        ),
    )
    parser.add_argument(
        "cases", nargs="*", help="case names (default: all; --list lists them)"
    )
    parser.add_argument(
        "--database-url", required=True, help="disposable database; no default"
    )
    parser.add_argument("--report", required=True, type=Path, help="report file")
    parser.add_argument(
        "--sample", type=int, default=20, help="gripes per case (default 20)"
    )
    parser.add_argument("--seed", type=int, default=20261207)
    parser.add_argument("--timeout", type=int, default=60, help="seconds per statement")
    args = parser.parse_args(argv)
    if args.sample < 1 or args.timeout < 1:
        parser.error("Pass --sample and --timeout of 1 or more")
    unknown = set(args.cases) - set(CASES)
    if unknown:
        parser.error(f"No check for {', '.join(sorted(unknown))}; --list shows them")
    args.cases = args.cases or list(CASES)
    return args


def main(argv: Sequence[str] | None = None) -> int:
    given = list(sys.argv[1:] if argv is None else argv)
    if given == ["--list"]:
        print("\n".join(CASES))
        return 0
    args = _arguments(given)
    connection = psycopg.connect(
        args.database_url, autocommit=False, connect_timeout=10
    )
    connection.read_only = False
    outcomes: list[Outcome] = []
    try:
        require_enabled(connection)
        samples = {
            case: [
                int(row[0])
                for row in diff.write_sample_gripes(
                    connection,
                    limit=args.sample,
                    seed=args.seed,
                    fixes=case == "mint_gripe_fix_direct",
                )
            ]
            for case in args.cases
        }
        connection.rollback()
        clocks: dict[int, datetime] = {}
        for case in args.cases:

            def run(gripe: int, core: bool, *, name: str = case) -> Snapshot:
                snapshot = run_side(
                    connection,
                    name,
                    gripe,
                    core=core,
                    timeout=args.timeout,
                    score_at=clocks.get(gripe) if core else None,
                )
                if not core:
                    clocks[gripe] = snapshot.clock
                return snapshot

            outcomes.append(compare(case, samples[case], run))
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 1
    finally:
        connection.rollback()
        connection.close()
    args.report.write_text(
        report(outcomes, seed=args.seed, sample=args.sample), encoding="utf-8"
    )
    for outcome in outcomes:
        print(
            f"{outcome.name}: {outcome.calls} calls, {outcome.equal} equal, "
            f"{sum(outcome.expected.values())} expected, {outcome.unexpected} unexpected, "
            f"{outcome.errors} errors"
        )
    print(f"report: {args.report}")
    return 0 if all(outcome.clean for outcome in outcomes) else 1
