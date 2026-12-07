"""Check a todocore helper against the old todorows function on copied data.

``scripts/todorows-diff`` runs this module. In one database that holds both the
frozen old tables and core, it calls each named old function and its new form
on the same inputs and compares the answers. The run uses one connection and one
read-only REPEATABLE READ transaction, which is rolled back at the end; every
statement has a time limit. It writes its report to a file and exits non-zero
when any difference is unexplained or any call fails.

Inputs are sampled from core through ``Content.find``: the open todos, the
gripes that are not closed, fixed-seed samples of terminal todos and closed
gripes, the quests, a memory sample, and two ids that exist nowhere. An expected
difference has a named reason (``Check.expected``), is counted, and is shown;
everything else is unexpected.
"""

from __future__ import annotations

import argparse
import random
import sys
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
from mcp_dispatch_pg import Content, Record
from psycopg import Connection, sql

from precis import jobapi
from precis.todocore import read
from precis.todorows import identity, tree

TODO_TERMINAL = ("STATUS:done", "STATUS:won't-do", "STATUS:auto-timeout")
GRIPE_TERMINAL = ("STATUS:done", "STATUS:wontfix")
MISSING_IDS = (0, 2**62)
BATCH = 200
EXAMPLES = 5


@dataclass
class Inputs:
    """Sampled record ids by role, and the time the copy was taken."""

    copied_at: datetime
    open_todos: list[int] = field(default_factory=list)
    terminal_todos: list[int] = field(default_factory=list)
    open_gripes: list[int] = field(default_factory=list)
    closed_gripes: list[int] = field(default_factory=list)
    quests: list[int] = field(default_factory=list)
    memories: list[int] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def every(self) -> list[int]:
        """Every sampled id once, plus the missing ids."""
        return list(
            dict.fromkeys(
                self.open_todos
                + self.terminal_todos
                + self.open_gripes
                + self.closed_gripes
                + self.quests
                + self.memories
                + list(MISSING_IDS)
            )
        )

    def batches(self) -> list[list[int]]:
        ids = self.every()
        return [ids[i : i + BATCH] for i in range(0, len(ids), BATCH)]


Call = dict[str, Any]


def _never(inputs: Inputs, call: Call, old: Any, new: Any, content: Content) -> None:
    return None


@dataclass(frozen=True)
class Check:
    """One old function, its new form, the calls to compare and the known reasons."""

    name: str
    calls: Callable[[Inputs], list[Call]]
    old: Callable[[Connection[Any], Call], Any]
    new: Callable[[Content, Call], Any]
    expected: Callable[[Inputs, Call, Any, Any, Content], str | None] = _never


@dataclass
class Outcome:
    name: str
    calls: int = 0
    equal: int = 0
    expected: Counter[str] = field(default_factory=Counter)
    expected_examples: dict[str, list[str]] = field(default_factory=dict)
    unexpected: int = 0
    unexpected_examples: list[str] = field(default_factory=list)
    errors: int = 0
    error_examples: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return self.unexpected == 0 and self.errors == 0


# ── the sample ────────────────────────────────────────────────────────────


def _pages(content: Content, **filters: Any) -> Iterator[int]:
    offset = 0
    while True:
        rows = content.find(view="keywords", limit=1000, offset=offset, **filters)
        assert isinstance(rows, list)
        yield from (row.id for row in rows)
        if len(rows) < 1000:
            return
        offset += 1000


def _sample(content: Content, n: int, rng: random.Random, **filters: Any) -> list[int]:
    total = content.find(count=True, **filters)
    assert isinstance(total, int)
    if total <= n:
        return list(_pages(content, **filters))
    picked: list[int] = []
    for offset in sorted(rng.sample(range(total), n)):
        rows = content.find(view="keywords", limit=1, offset=offset, **filters)
        assert isinstance(rows, list)
        picked.extend(row.id for row in rows)
    return picked


def sample(content: Content, *, copied_at: datetime, seed: int) -> Inputs:
    """Sample the inputs from core; a type core does not register is noted."""
    rng = random.Random(seed)
    inputs = Inputs(copied_at=copied_at)
    plans: list[tuple[str, Callable[[], list[int]]]] = [
        (
            "open_todos",
            lambda: list(_pages(content, types="todo", without=TODO_TERMINAL)),
        ),
        (
            "terminal_todos",
            lambda: _sample(content, 500, rng, types="todo", tags=["STATUS:done"]),
        ),
        (
            "open_gripes",
            lambda: list(_pages(content, types="gripe", without=GRIPE_TERMINAL)),
        ),
        (
            "closed_gripes",
            lambda: _sample(content, 200, rng, types="gripe", tags=["STATUS:done"]),
        ),
        ("quests", lambda: list(_pages(content, types="quest"))),
        ("memories", lambda: _sample(content, 300, rng, types="memory")),
    ]
    for role, take in plans:
        try:
            setattr(inputs, role, take())
        except ValueError as error:
            inputs.notes.append(f"{role}: not sampled ({error})")
    return inputs


# ── comparison ────────────────────────────────────────────────────────────


def _normal(value: Any) -> Any:
    if isinstance(value, tuple | list):
        return tuple(_normal(v) for v in value)
    if isinstance(value, dict):
        return {k: _normal(v) for k, v in sorted(value.items())}
    return value


def compare(
    check: Check, conn: Connection[Any], content: Content, inputs: Inputs
) -> Outcome:
    """Run every call of one check, each inside its own savepoint."""
    outcome = Outcome(check.name)
    for call in check.calls(inputs):
        outcome.calls += 1
        try:
            with conn.transaction():
                old = _normal(check.old(conn, call))
                new = _normal(check.new(content, call))
        except Exception as error:  # a failed call is reported, not raised
            outcome.errors += 1
            if len(outcome.error_examples) < EXAMPLES:
                outcome.error_examples.append(
                    f"{call}: {type(error).__name__}: {error}"
                )
            continue
        if old == new:
            outcome.equal += 1
            continue
        reason = check.expected(inputs, call, old, new, content)
        line = f"{call}: old={old!r} new={new!r}"
        if reason is None:
            outcome.unexpected += 1
            if len(outcome.unexpected_examples) < EXAMPLES:
                outcome.unexpected_examples.append(line)
        else:
            outcome.expected[reason] += 1
            shown = outcome.expected_examples.setdefault(reason, [])
            if len(shown) < EXAMPLES:
                shown.append(line)
    return outcome


def report(outcomes: Sequence[Outcome], inputs: Inputs, seed: int) -> str:
    """The run's report as Markdown."""
    lines = [
        "# todorows-diff",
        "",
        f"Copy taken at {inputs.copied_at.isoformat()}; sample seed {seed}.",
        f"Sample: {len(inputs.open_todos)} open todos, {len(inputs.terminal_todos)} "
        f"terminal todos, {len(inputs.open_gripes)} open gripes, "
        f"{len(inputs.closed_gripes)} closed gripes, {len(inputs.quests)} quests, "
        f"{len(inputs.memories)} memories, {len(MISSING_IDS)} missing ids.",
    ]
    lines += [f"Note: {note}" for note in inputs.notes]
    lines += [
        "",
        "| Function | Calls | Equal | Expected | Unexpected | Errors |",
        "|---|---|---|---|---|---|",
    ]
    for o in outcomes:
        lines.append(
            f"| `{o.name}` | {o.calls} | {o.equal} | {sum(o.expected.values())} "
            f"| {o.unexpected} | {o.errors} |"
        )
    for o in outcomes:
        if o.clean and not o.expected:
            continue
        lines += ["", f"## {o.name}"]
        for reason, n in o.expected.most_common():
            lines += ["", f"Expected, {reason}: {n}"]
            lines += [f"- {e}" for e in o.expected_examples[reason]]
        if o.unexpected:
            lines += ["", f"Unexpected: {o.unexpected}"]
            lines += [f"- {e}" for e in o.unexpected_examples]
        if o.errors:
            lines += ["", f"Errors: {o.errors}"]
            lines += [f"- {e}" for e in o.error_examples]
    return "\n".join(lines) + "\n"


# ── the connection ────────────────────────────────────────────────────────


def connect(url: str, *, timeout_seconds: int) -> Connection[Any]:
    """One connection whose only transaction is read-only REPEATABLE READ.

    The settings are transaction-local, so a transaction-pooling proxy keeps
    them on this transaction only. A server that does not report the
    transaction as read-only is refused.
    """
    conn = psycopg.connect(url, autocommit=False, connect_timeout=10)
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    conn.read_only = True
    conn.execute("SET LOCAL default_transaction_read_only = on")
    conn.execute(
        sql.SQL("SET LOCAL statement_timeout = {}").format(
            sql.Literal(f"{timeout_seconds}s")
        )
    )
    row = conn.execute("SHOW transaction_read_only").fetchone()
    if row is None or row[0] != "on":
        conn.close()
        raise RuntimeError("Refusing to run: the transaction is not read-only")
    return conn


# ── the checks: phase 1, fields_of ────────────────────────────────────────


def _ids(inputs: Inputs) -> list[Call]:
    return [{"ref_id": id} for id in inputs.every()]


def _batches(inputs: Inputs) -> list[Call]:
    return [{"ref_ids": ids, "refs_visibility_sql": "TRUE"} for ids in inputs.batches()]


def _one(rows: dict[int, Record], id: int) -> Record | None:
    return rows.get(id)


def _changed_on_core(
    inputs: Inputs, call: Call, old: Any, new: Any, content: Content
) -> str | None:
    """A memory created, edited or retired on core after the copy."""
    ids = call.get("ref_ids") or [call.get("ref_id") or call.get("parent_id")]
    for row in read.records(content, [i for i in ids if i is not None]).values():
        if row.type != "memory":
            continue
        times = [row.created_at, row.edited_at, row.retired_at]
        if any(t is not None and t > inputs.copied_at for t in times):
            return "a memory changed on core after the copy"
    return None


def _kind_and_retired(content: Content, call: Call) -> tuple[Any, ...] | None:
    row = _one(read.records(content, [call["ref_id"]]), call["ref_id"])
    return None if row is None else (row.type, row.retired_at)


def _priorities_of(content: Content, call: Call) -> list[tuple[Any, ...]]:
    rows = read.records(content, call["ref_ids"])
    return sorted((id, read.priority(row)) for id, row in rows.items())


def _live_title_of(content: Content, call: Call) -> tuple[Any, ...] | None:
    if call["parent_id"] is None:
        return None
    row = _one(read.live(content, [call["parent_id"]]), call["parent_id"])
    return None if row is None else (row.id, row.title)


def _live_quest_ids(content: Content, call: Call) -> list[tuple[Any, ...]]:
    return sorted((id,) for id in read.live(content, call["ref_ids"], types=["quest"]))


def _live_todo_records(content: Content, call: Call) -> list[tuple[Any, ...]]:
    rows = read.live(content, call["ref_ids"], types=["todo"])
    return sorted(
        (
            id,
            row.parent,
            row.type,
            row.title,
            read.meta(row),
            row.created_at,
            read.updated_at(row),
        )
        for id, row in rows.items()
    )


def _old_live_todo_records(conn: Connection[Any], call: Call) -> list[tuple[Any, ...]]:
    rows = identity.live_todo_records(conn, **call)
    return sorted((r[0], r[1], r[2], r[3], r[4] or {}, r[5], r[6]) for r in rows)


def _live_memory(content: Content, call: Call) -> tuple[Any, ...] | None:
    return (1,) if read.live(content, [call["ref_id"]], types=["memory"]) else None


def _field(name: str) -> Callable[[Content, Call], tuple[Any, ...] | None]:
    def new(content: Content, call: Call) -> tuple[Any, ...] | None:
        row = _one(read.records(content, [call["ref_id"]]), call["ref_id"])
        if row is None:
            return None
        value = {
            "title": row.title,
            "parent": row.parent,
            "priority": read.priority(row),
        }
        return (value[name],)

    return new


def _live_parent_identity(content: Content, call: Call) -> tuple[Any, ...] | None:
    child = _one(read.records(content, [call["ref_id"]]), call["ref_id"])
    if child is None or child.parent is None:
        return None
    parent = _one(read.live(content, [child.parent]), child.parent)
    return None if parent is None else (parent.id, parent.title)


CHECKS: dict[str, Check] = {
    c.name: c
    for c in (
        Check(
            "identity.kind_and_retired",
            _ids,
            lambda conn, call: identity.kind_and_retired(conn, **call),
            _kind_and_retired,
            _changed_on_core,
        ),
        Check(
            "identity.priorities_of",
            _batches,
            lambda conn, call: sorted(identity.priorities_of(conn, **call)),
            _priorities_of,
            _changed_on_core,
        ),
        Check(
            "identity.live_title_of",
            lambda inputs: [
                {"parent_id": id, "refs_visibility_sql": "TRUE"}
                for id in [None, *inputs.every()]
            ],
            lambda conn, call: identity.live_title_of(conn, **call),
            _live_title_of,
            _changed_on_core,
        ),
        Check(
            "identity.live_quest_ids",
            _batches,
            lambda conn, call: sorted(identity.live_quest_ids(conn, **call)),
            _live_quest_ids,
        ),
        Check(
            "identity.live_todo_records",
            _batches,
            _old_live_todo_records,
            _live_todo_records,
        ),
        Check(
            "identity.live_memory",
            _ids,
            lambda conn, call: identity.live_memory(conn, **call),
            _live_memory,
            _changed_on_core,
        ),
        Check(
            "identity.title",
            _ids,
            lambda conn, call: identity.title(conn, **call),
            _field("title"),
            _changed_on_core,
        ),
        Check(
            "identity.parent_id",
            _ids,
            lambda conn, call: identity.parent_id(conn, **call),
            _field("parent"),
            _changed_on_core,
        ),
        Check(
            "identity.priority",
            _ids,
            lambda conn, call: identity.priority(conn, **call),
            _field("priority"),
            _changed_on_core,
        ),
        Check(
            "tree.live_parent_identity",
            _ids,
            lambda conn, call: tree.live_parent_identity(conn, **call),
            _live_parent_identity,
            _changed_on_core,
        ),
    )
}


# ── the command ───────────────────────────────────────────────────────────


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="scripts/todorows-diff",
        description="Compare todorows functions with their todocore forms, read-only.",
    )
    parser.add_argument("functions", nargs="*", help="module.function names to check")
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
    parser.epilog = "scripts/todorows-diff --list prints the registered checks."
    args = parser.parse_args(argv)
    if args.copied_at.utcoffset() is None:
        parser.error("Pass --copied-at with a time zone offset")
    unknown = [name for name in args.functions if name not in CHECKS]
    if unknown:
        parser.error(f"No check for {', '.join(unknown)}; --list shows them")
    if not args.functions:
        parser.error("Name the functions to check")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    given = list(sys.argv[1:] if argv is None else argv)
    if given == ["--list"]:
        print("\n".join(CHECKS))
        return 0
    args = _arguments(given)
    conn = connect(args.database_url, timeout_seconds=args.timeout)
    try:
        content = Content(conn, actor=jobapi.WORKER_ACTOR)
        inputs = sample(content, copied_at=args.copied_at, seed=args.seed)
        outcomes = [
            compare(CHECKS[name], conn, content, inputs) for name in args.functions
        ]
    finally:
        conn.rollback()
        conn.close()
    args.report.write_text(report(outcomes, inputs, args.seed), encoding="utf-8")
    for o in outcomes:
        print(
            f"{o.name}: {o.calls} calls, {o.equal} equal, "
            f"{sum(o.expected.values())} expected, {o.unexpected} unexpected, {o.errors} errors"
        )
    print(f"report: {args.report}")
    return 0 if all(o.clean for o in outcomes) else 1
