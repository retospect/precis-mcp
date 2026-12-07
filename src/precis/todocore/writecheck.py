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
outside the standalone, parentless gripe cases and is suppressed on the old
side. Tick cases load sampled plan subtrees through each layout, then compare
completion, metadata, tags, comments and ask minting without writing job rows.
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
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
from precis.todocore import status as core_status
from precis.todocore.check import (
    CALL_ERRORS,
    EXAMPLES,
    TODO_TERMINAL_STATUSES,
    Outcome,
)
from precis.todorows import diff
from precis.utils.db import with_tcp_keepalive

CASES = (
    "mint_gripe_fix_direct",
    "gripe_dispatch._append_comment",
    "plan_dispatch._Writer.set_status",
    "plan_dispatch._Writer.mutations",
    "plan_dispatch._mint_ask",
    "run_slice.outcome",
    "land_slice.resolution",
)
EXPECTED = (
    "plan:<root> on old nodes vs plan-root on the core root (tree membership)",
    "metadata split into data and state (joined under the old metadata keys)",
    "body chunk vs record text; comment chunks vs comment pieces",
    "set times and creators (including filed_by and comment attribution)",
    "core content audit events; the tick's status:done event is compared separately",
    "attempt:<n> tags vs factory.attempt state (compared as a burned attempt count)",
    "null metadata stamps remove core keys (compared as absent keys)",
)
_ATTRIBUTION = frozenset({"filed_by", "authored_by", "principal", "set_by"})
_COMMENT_TEXT = "dispatch: write-check append"
_ONCE_TEXT = "dispatch: write-check once"
_ADD_TAG = "write-check:added"
_REMOVE_TAG = "write-check:removed"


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
        if kind == f"{nodes[id]['type']}_body":
            nodes[id]["text"] += text or ""
        elif kind == f"{nodes[id]['type']}_comment":
            nodes[id]["comments"].append(text or "")
    return normalize(list(nodes.values()), mint.ids, core=False)


def core_mint(content: Content, mint: templates.PlanMint) -> dict[str, Any]:
    """Read records, tags, state, edges and pieces through Content."""
    nodes: list[dict[str, Any]] = []
    for row in read.records(content, mint.ids.values()).values():
        comments = _records(content, types=f"{row.type}_comment", under=row.id)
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


def tick_delta(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Project changed fields so copied history cannot mask a tick write.

    Metadata changes retain their old names after the state join. Tags report
    additions and removals separately; a missing removal stays observable.
    """
    old, new = before["todo"], after["todo"]
    return {
        "todo": {
            "added_tags": sorted(set(new["tags"]) - set(old["tags"])),
            "removed_tags": sorted(set(old["tags"]) - set(new["tags"])),
            "meta": {
                key: value
                for key, value in new["meta"].items()
                if key not in old["meta"] or not _equal(old["meta"][key], value)
            },
            "removed_meta": sorted(old["meta"].keys() - new["meta"].keys()),
            "state": {
                key: value
                for key, value in new["state"].items()
                if key not in old["state"] or not _equal(old["state"][key], value)
            },
            "comments": new["comments"][len(old["comments"]) :],
        }
    }


def _tick_comments(
    connection: Connection[Any], content: Content, todo: int, *, core: bool
) -> dict[int, dict[str, Any]]:
    """Comment piece shape, excluding the separately named attribution change."""
    pieces = (
        [
            (piece.id, piece.type, piece.text, piece.data)
            for piece in _records(content, types="todo_comment", under=todo)
        ]
        if core
        else [
            (id, kind, text, meta)
            for id, _, kind, text, meta in diff.written_pieces(
                connection, ref_ids=[todo]
            )
            if kind == "todo_comment"
        ]
    )
    return {
        id: {
            "type": kind,
            "text": text,
            "data": {
                key: value
                for key, value in (meta or {}).items()
                if key != "chunk_kind" and key not in _ATTRIBUTION
            },
        }
        for id, kind, text, meta in pieces
    }


def _tick_case(
    connection: Connection[Any],
    store: Store,
    content: Content,
    case: str,
    todo: int,
    root: int,
    *,
    core: bool,
    clock: datetime,
) -> dict[str, Any]:
    """Run the tick's actual loader and writer against one sampled plan."""
    from precis.workers.job_types import plan_dispatch as tick

    plan = tick._load(store, roots=[root])
    node = plan.nodes[todo]
    if node.kind != "todo":
        raise RuntimeError("write-check: the sampled record is not a todo")
    if case == "plan_dispatch._mint_ask":
        # A failed run in the loaded model supplies ask wording. Its log tail
        # is deliberately empty: this case compares content minting, not jobs.
        job = replace(
            node,
            id=-1,
            kind="job",
            parent_id=node.id,
            status="failed",
            created_at=max([clock, *(job.created_at for job in plan.jobs(node))])
            + timedelta(microseconds=1),
            meta={},
            open_tags={},
            children=[],
        )
        plan.nodes[job.id] = job
        node.children.append(job.id)
        with patch.object(tick, "_failure_tail", return_value=""):
            ask = tick._mint_ask(store, plan, node, 2, 2)
        # Include the parent chain to verify tree membership, then report only
        # the freshly minted role. Ask samples are roots, so parent is todo.
        mint = templates.PlanMint(root, {"todo": todo, "ask": ask})
        value = core_mint(content, mint) if core else old_mint(connection, mint)
        value["ask"]["blocking_links"] = [
            ("todo", relation, target)
            for relation, target in value["todo"]["links"]
            if target == "ask"
        ]
        return {"ask": value["ask"]}
    writer = tick._Writer(store, dry_run=False)
    mint = templates.PlanMint(root, {"todo": todo})

    def snapshot() -> dict[str, Any]:
        return core_mint(content, mint) if core else old_mint(connection, mint)

    if case == "plan_dispatch._Writer.mutations":
        writer.add_tag(node, _REMOVE_TAG, clock)
    before = snapshot()
    comments = _tick_comments(connection, content, todo, core=core)
    events = {
        row[0] for row in diff.written_events(connection, ref_ids=[todo], core=core)
    }
    if case == "plan_dispatch._Writer.set_status":
        writer.set_status(node, "done", settled=True)
    else:
        writer.stamp_meta(
            node, {"write_check": {"value": True}, "dispatch": {"write_check": True}}
        )
        writer.add_tag(node, _ADD_TAG, clock)
        writer.remove_tags(node, [_REMOVE_TAG])
        writer.comment(node, _COMMENT_TEXT)
    value = tick_delta(before, snapshot())
    value["todo"]["comment_pieces"] = [
        piece
        for id, piece in _tick_comments(connection, content, todo, core=core).items()
        if id not in comments
    ]
    value["todo"]["events"] = [
        (name, payload)
        for id, _, name, payload in diff.written_events(
            connection, ref_ids=[todo], core=core
        )
        if id not in events and name == "status:done"
    ]
    return value


@dataclass(frozen=True)
class Snapshot:
    value: dict[str, Any]
    clock: datetime


def slice_delta(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Compare slice effects, naming attempt and null-removal layout changes.

    Every other tag, state key and metadata value remains in the projection.
    """

    def project(node: dict[str, Any]) -> tuple[dict[str, Any], int]:
        value = {**node, "state": dict(node["state"])}
        attempts = [
            int(tag[8:]) for tag in node["tags"] if re.fullmatch(r"attempt:[0-9]+", tag)
        ]
        attempt = value["state"].pop(read.ATTEMPT_KEY, max(attempts, default=0))
        value["tags"] = [
            tag for tag in node["tags"] if not re.fullmatch(r"attempt:[0-9]+", tag)
        ]
        value["meta"] = {
            key: item for key, item in node["meta"].items() if item is not None
        }
        return value, attempt

    out = {}
    for role in before:
        old, old_attempt = project(before[role])
        new, new_attempt = project(after[role])
        changes = tick_delta({"todo": old}, {"todo": new})["todo"]
        changes["attempt"] = (old_attempt, new_attempt)
        out[role] = changes
    return out


def _unchanged_gripe_fixes(
    connection: Connection[Any], limit: int, seed: int
) -> list[tuple[Any, ...]]:
    """Gripe/fix pairs the resolution writer acts on, alike on both sides.

    A gripe written on core since the copy can carry another status there
    than on the frozen old tables; such a pair would start the two writers
    from different states, so only pairs whose core gripe status matches
    the old one are kept. Over-sample, then cut to ``limit``.
    """
    from precis.workers.job_types import land_slice

    rows = diff.write_sample_gripe_fixes(
        connection,
        limit=limit * 4,
        seed=seed,
        gripe_settled=sorted(land_slice._GRIPE_SETTLED),
        todo_terminal=list(TODO_TERMINAL_STATUSES),
    )
    content = Content(connection, actor=jobapi.WORKER_ACTOR)
    core = read.records(content, sorted({int(row[0]) for row in rows}))
    kept = [
        row
        for row in rows
        if int(row[0]) in core and core_status.status(core[int(row[0])]) == row[2]
    ]
    return kept[:limit]


def _slice_case(
    connection: Connection[Any],
    store: Store,
    content: Content,
    case: str,
    todo: int,
    *,
    core: bool,
    gripe: int | None,
) -> dict[str, Any]:
    """Exercise the runner's outcome helpers and the lander's resolution helpers."""
    from precis.plans.templates import BUILD_FLOOR_KEY, BUILD_REF_KEY, PENDING_LAND_KEY
    from precis.workers.job_types import land_slice, run_slice

    ids = {"todo": todo, **({"gripe": gripe} if gripe is not None else {})}
    mint = templates.PlanMint(todo, ids)

    def snapshot() -> dict[str, Any]:
        return core_mint(content, mint) if core else old_mint(connection, mint)

    # Seed transient state through the same writer so the check verifies clear
    # semantics even when the sampled todo has never held a pre-land review.
    sha = "a" * 40
    run_slice._stamp_todo(store, todo, {PENDING_LAND_KEY: {"head": sha}})
    before = snapshot()
    if case == "run_slice.outcome":
        run_slice._stamp_todo(
            store,
            todo,
            {
                BUILD_REF_KEY: {"head": sha, "status": "failed"},
                "dispatch": {"write_check": True},
            },
        )
        run_slice.release_todo(store, todo, None)
        run_slice._append_comment(store, todo, "handoff: write-check outcome")
    else:
        assert gripe is not None
        run_slice._stamp_todo(store, todo, {BUILD_FLOOR_KEY: 1})
        land_slice._record_land(store, todo, sha, "write-check land")
        land_slice._resolve_gripe(
            store, gripe, sha, "write-check repair", status="verify"
        )
    return slice_delta(before, snapshot())


def run_side(
    connection: Connection[Any],
    case: str,
    gripe: int,
    *,
    core: bool,
    timeout: int,
    score_at: datetime | None = None,
    todo_root: int | None = None,
    fix_todo: int | None = None,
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
            if case in ("run_slice.outcome", "land_slice.resolution"):
                value = _slice_case(
                    connection,
                    store,
                    content,
                    case,
                    fix_todo if fix_todo is not None else gripe,
                    core=core,
                    gripe=gripe if case == "land_slice.resolution" else None,
                )
            elif case.startswith("plan_dispatch."):
                if todo_root is None:
                    raise ValueError("Tick write checks require the sampled plan root")
                value = _tick_case(
                    connection,
                    store,
                    content,
                    case,
                    gripe,
                    todo_root,
                    core=core,
                    clock=clock,
                )
            elif case == "mint_gripe_fix_direct":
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
            except CALL_ERRORS as error:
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
        f"Sample seed {seed}; at most {sample} records per case.",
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
        "--sample", type=int, default=20, help="eligible records per case (default 20)"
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
        with_tcp_keepalive(args.database_url), autocommit=False, connect_timeout=10
    )
    connection.read_only = False
    outcomes: list[Outcome] = []
    try:
        require_enabled(connection)
        samples: dict[str, list[int]] = {}
        roots: dict[int, int] = {}
        fixes: dict[int, int] = {}
        tick_samples = (
            diff.write_sample_todos(connection, limit=args.sample * 2, seed=args.seed)
            if any(case.startswith("plan_dispatch.") for case in args.cases)
            else []
        )
        for case in args.cases:
            if case == "run_slice.outcome":
                samples[case] = [
                    int(row[0])
                    for row in diff.write_sample_slice_todos(
                        connection, limit=args.sample, seed=args.seed
                    )
                ]
            elif case == "land_slice.resolution":
                rows = _unchanged_gripe_fixes(connection, args.sample, args.seed)
                fixes.update({int(row[0]): int(row[1]) for row in rows})
                samples[case] = list(dict.fromkeys(int(row[0]) for row in rows))
            elif case.startswith("plan_dispatch."):
                if case == "plan_dispatch._mint_ask":
                    rows = diff.write_sample_todos(
                        connection,
                        limit=args.sample,
                        seed=args.seed,
                        roots_only=True,
                    )
                else:
                    # Completion and mutation run on different sampled todos.
                    start = int(case.endswith("mutations"))
                    rows = tick_samples[start::2]
                samples[case] = [int(row[0]) for row in rows]
                roots.update({int(row[0]): int(row[1]) for row in rows})
            else:
                samples[case] = [
                    int(row[0])
                    for row in diff.write_sample_gripes(
                        connection,
                        limit=args.sample,
                        seed=args.seed,
                        fixes=case == "mint_gripe_fix_direct",
                    )
                ]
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
                    todo_root=roots.get(gripe)
                    if name.startswith("plan_dispatch.")
                    else None,
                    fix_todo=fixes.get(gripe)
                    if name == "land_slice.resolution"
                    else None,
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
