"""Check a todocore helper against the old todorows function on copied data.

``scripts/todorows-diff`` runs this module. In one database that holds both the
frozen old tables and core, it calls each named old function and its new form
on the same inputs and compares the answers. The run uses one connection and a
fresh read-only REPEATABLE READ snapshot every ``--functions-per-snapshot``
functions (default one), replaced between calls once older than
``--snapshot-seconds`` (default 60), so no snapshot holds back vacuum for long;
each is rolled back, and every statement has a time limit. It writes its report to a
file, with only the differing elements of each example, and exits non-zero when
any difference is unexplained or any call fails.

Inputs are sampled from core through ``Content.find``: the open todos, the
gripes that are not closed, fixed-seed samples of terminal todos and closed
gripes, the quests, a memory sample, and two ids that exist nowhere. An expected
difference has a named reason (``Check.expected``), is counted, and is shown;
everything else is unexpected.
"""

from __future__ import annotations

import argparse
import math
import random
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import psycopg
from mcp_dispatch_pg import Content, Record
from psycopg import Connection, sql

from precis import jobapi
from precis.errors import PrecisError
from precis.todocore import claim as core_claim
from precis.todocore import comments, links, plan, read, tags
from precis.todocore import score as core_score
from precis.todocore import slices as core_slices
from precis.todocore import status as core_status
from precis.todocore import tick as core_tick
from precis.todorows import (
    activity,
    body,
    data,
    diff,
    identity,
    queues,
    schedule_candidates,
    status,
    tree,
)
from precis.todorows import tags as old_tags
from precis.utils import dispatch_score
from precis.utils.db import with_tcp_keepalive
from precis.workers.job_types import plan_dispatch as plan_tick

TODO_TERMINAL = ("STATUS:done", "STATUS:won't-do", "STATUS:auto-timeout")
GRIPE_TERMINAL = ("STATUS:done", "STATUS:wontfix")
MISSING_IDS = (0, 2**62)
BATCH = 200
EXAMPLES = 5
#: What a compared call may raise and still be reported, not raised: the
#: database, the product's own errors and Python's ordinary failures.
CALL_ERRORS: tuple[type[BaseException], ...] = (
    psycopg.Error,
    PrecisError,
    ArithmeticError,
    LookupError,
    ValueError,
    TypeError,
    AttributeError,
    RuntimeError,
    AssertionError,
)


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
    claims: dict[int, list[str]] = field(default_factory=dict)
    plan_ids: list[int] = field(default_factory=list)
    plan_members: list[int] = field(default_factory=list)
    largest_plan_subtree: int = 0
    load_candidates: list[int] = field(default_factory=list)
    load_old_candidates: list[int] = field(default_factory=list)
    load_core_candidates: list[int] = field(default_factory=list)
    jobs: list[int] = field(default_factory=list)
    review_builds: list[tuple[str, str]] = field(default_factory=list)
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
                + self.plan_ids
                + self.plan_members
                + list(MISSING_IDS)
            )
        )

    def batches(self) -> list[list[int]]:
        ids = self.every()
        return [ids[i : i + BATCH] for i in range(0, len(ids), BATCH)]


Call = dict[str, Any]


def _never(
    inputs: Inputs,
    call: Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> None:
    return None


#: A known reason for a difference, or None: given the inputs, the call, both
#: answers, core and the connection to the old tables.
Reason = Callable[[Inputs, Call, Any, Any, Content, Connection[Any]], str | None]


def _equal(old: Any, new: Any) -> bool:
    return bool(old == new)


@dataclass(frozen=True)
class Check:
    """One old function, its new form, the calls to compare and the known reasons."""

    name: str
    calls: Callable[[Inputs], list[Call]]
    old: Callable[[Connection[Any], Call], Any]
    new: Callable[[Content, Call], Any]
    expected: Reason = _never
    equal: Callable[[Any, Any], bool] = _equal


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
    largest_subtree: int = 0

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


def sample(
    content: Content,
    *,
    copied_at: datetime,
    seed: int,
    conn: Connection[Any] | None = None,
    limit: int = 500,
) -> Inputs:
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
    for ids in inputs.batches():
        for t in content.tags(ids, namespaces=tags.CLAIM_NAMESPACE):
            inputs.claims.setdefault(t.record, []).append(t.name)
    inputs.plan_ids = plan.live_roots(content)
    inputs.review_builds = sorted(
        {
            (build, sha)
            for row in read.records(
                content, inputs.open_gripes + inputs.closed_gripes
            ).values()
            if (build := read.text(row, "review_build")) is not None
            and (sha := read.text(row, "landed_sha")) is not None
        }
    )
    if conn is not None:
        inputs.jobs = [run.id for run in jobapi.runs(conn, jobapi.Where(), limit=100)]
        with patch.object(read, "on_core", return_value=False):
            old_candidates = plan_tick._candidate_roots(conn)
        with patch.object(read, "on_core", return_value=True):
            core_candidates = plan_tick._candidate_roots(conn, content=content)
        candidates = sorted(set(old_candidates) | set(core_candidates))
        inputs.load_candidates = sorted(
            rng.sample(candidates, min(limit, len(candidates)))
        )
        inputs.load_old_candidates = sorted(
            set(inputs.load_candidates) & set(old_candidates)
        )
        inputs.load_core_candidates = sorted(
            set(inputs.load_candidates) & set(core_candidates)
        )
    for root in inputs.plan_ids:
        # Count the complete walk, before nested roots are cut.
        def observe(size: int) -> None:
            inputs.largest_plan_subtree = max(inputs.largest_plan_subtree, size)

        try:
            rows = plan.members(content, root, observe=observe)
        except ValueError as error:
            inputs.notes.append(f"plan subtree not sampled: {error}")
            continue
        if rows:
            inputs.plan_members.extend(
                r.id for r in rng.sample(rows, min(5, len(rows)))
            )
    return inputs


# ── comparison ────────────────────────────────────────────────────────────


def _normal(value: Any) -> Any:
    if isinstance(value, tuple | list):
        return tuple(_normal(v) for v in value)
    if isinstance(value, dict):
        return {k: _normal(v) for k, v in sorted(value.items())}
    return value


def _brief(call: Call) -> str:
    """The call's arguments, with long id lists as a count."""
    parts = [
        f"{k}=<{len(v)} ids>"
        if isinstance(v, list) and len(v) > EXAMPLES
        else f"{k}={v!r}"
        for k, v in call.items()
        if k != "refs_visibility_sql" and not k.startswith("_")
    ]
    return "(" + ", ".join(parts) + ")"


def _keyed(value: Any) -> dict[Any, Any] | None:
    """Rows keyed by their first element, when value is a list of distinct rows."""
    if not isinstance(value, tuple) or not all(
        isinstance(r, tuple) and r for r in value
    ):
        return None
    keyed = {r[0]: r for r in value}
    return keyed if len(keyed) == len(value) else None


def difference(old: Any, new: Any) -> str:
    """Only what differs: rows by key for row lists, positions for one row."""
    if isinstance(old, dict) and isinstance(new, dict):
        return "; ".join(
            f"{k!r}: {difference(old[k], new[k])}"
            if k in old and k in new
            else f"only {'old' if k in old else 'new'} {k!r}={(old if k in old else new)[k]!r}"
            for k in sorted(old.keys() | new.keys())
            if k not in old or k not in new or old[k] != new[k]
        )
    old_rows, new_rows = _keyed(old), _keyed(new)
    if old_rows is not None and new_rows is not None:
        parts = [f"only old {old_rows[k]!r}" for k in old_rows if k not in new_rows]
        parts += [f"only new {new_rows[k]!r}" for k in new_rows if k not in old_rows]
        parts += [
            f"{k!r}: {difference(old_rows[k], new_rows[k])}"
            for k in old_rows
            if k in new_rows and old_rows[k] != new_rows[k]
        ]
        return "; ".join(parts)
    if isinstance(old, tuple) and isinstance(new, tuple) and len(old) == len(new):
        return ", ".join(
            f"[{i}] old={o!r} new={n!r}"
            for i, (o, n) in enumerate(zip(old, new, strict=True))
            if o != n
        )
    return f"old={old!r} new={new!r}"


def compare(
    check: Check,
    conn: Connection[Any],
    content: Content,
    inputs: Inputs,
    *,
    renew: Callable[[], None] | None = None,
    snapshot_seconds: float | None = None,
) -> Outcome:
    """Run every call of one check, each inside its own savepoint.

    With ``renew`` and ``snapshot_seconds``, a snapshot older than the limit
    is replaced between calls, so one slow check never holds production's
    vacuum horizon for long. The copied data does not change, so the
    snapshots compare the same rows.
    """
    outcome = Outcome(check.name)
    opened = time.monotonic()
    for call in check.calls(inputs):
        if (
            renew is not None
            and snapshot_seconds is not None
            and time.monotonic() - opened > snapshot_seconds
        ):
            renew()
            opened = time.monotonic()
        outcome.calls += 1
        try:
            with conn.transaction():
                old = _normal(check.old(conn, call))
                with plan.measure_subtrees() as sizes:
                    new = _normal(check.new(content, call))
                if check.name == "plan_dispatch.load":
                    # The todo walk measures before pruning other kinds;
                    # count attached runs as well in the final tick model.
                    sizes.extend(len(group["nodes"]) for group in new.values())
                outcome.largest_subtree = max(
                    outcome.largest_subtree, max(sizes, default=0)
                )
        except CALL_ERRORS as error:  # a failed call is reported, not raised
            outcome.errors += 1
            if len(outcome.error_examples) < EXAMPLES:
                outcome.error_examples.append(
                    f"{_brief(call)}: {type(error).__name__}: {error}"
                )
            continue
        if check.equal(old, new):
            outcome.equal += 1
            continue
        reason = check.expected(inputs, call, old, new, content, conn)
        line = f"{_brief(call)}: {difference(old, new)}"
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


def report(
    outcomes: Sequence[Outcome], inputs: Inputs, seed: int, per_snapshot: int = 1
) -> str:
    """The run's report as Markdown."""
    lines = [
        "# todorows-diff",
        "",
        f"Copy taken at {inputs.copied_at.isoformat()}; sample seed {seed}; "
        f"{per_snapshot} function(s) per snapshot.",
        f"Sample: {len(inputs.open_todos)} open todos, {len(inputs.terminal_todos)} "
        f"terminal todos, {len(inputs.open_gripes)} open gripes, "
        f"{len(inputs.closed_gripes)} closed gripes, {len(inputs.quests)} quests, "
        f"{len(inputs.memories)} memories, {len(MISSING_IDS)} missing ids.",
        f"Plans: {len(inputs.plan_ids)} live roots; largest walked subtree "
        f"{inputs.largest_plan_subtree} records (before nested-root cuts; "
        "tree refuses more than 10,000).",
        f"Tick loader: {len(inputs.load_candidates)} sampled candidate roots "
        f"({len(inputs.load_old_candidates)} old, {len(inputs.load_core_candidates)} core).",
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
        if o.largest_subtree:
            lines.append(
                f"Largest subtree walked by `{o.name}`: {o.largest_subtree} records "
                "before nested-root cuts (limit 10,000)."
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


def connect(url: str) -> Connection[Any]:
    """One connection whose transactions are read-only REPEATABLE READ."""
    conn = psycopg.connect(
        with_tcp_keepalive(url), autocommit=False, connect_timeout=10
    )
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    conn.read_only = True
    return conn


def begin(conn: Connection[Any], *, timeout_seconds: int) -> None:
    """Open a fresh read-only snapshot with a statement time limit.

    The settings are transaction-local, so a transaction-pooling proxy keeps
    them on this transaction only. A server that does not report the
    transaction as read-only is refused.
    """
    conn.rollback()
    conn.execute("SET LOCAL default_transaction_read_only = on")
    conn.execute(
        sql.SQL("SET LOCAL statement_timeout = {}").format(
            sql.Literal(f"{timeout_seconds}s")
        )
    )
    row = conn.execute("SHOW transaction_read_only").fetchone()
    if row is None or row[0] != "on":
        conn.rollback()
        raise RuntimeError("Refusing to run: the transaction is not read-only")


# ── the checks: phase 1, fields_of ────────────────────────────────────────


def _ids(inputs: Inputs) -> list[Call]:
    return [{"ref_id": id} for id in inputs.every()]


def _batches(inputs: Inputs) -> list[Call]:
    return [{"ref_ids": ids, "refs_visibility_sql": "TRUE"} for ids in inputs.batches()]


def _one(rows: dict[int, Record], id: int) -> Record | None:
    return rows.get(id)


def _changed_on_core(
    inputs: Inputs,
    call: Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    """A memory or gripe changed on core after the copy (both are live there)."""
    ids = call.get("ref_ids") or [call.get("ref_id") or call.get("parent_id")]
    rows = read.records(content, [i for i in ids if i is not None])
    for row in rows.values():
        if row.type != "memory":
            continue
        times = [row.created_at, row.edited_at, row.retired_at]
        if any(t is not None and t > inputs.copied_at for t in times):
            return "a memory changed on core after the copy"
    if _gripes_changed(content, list(rows.values()), inputs.copied_at):
        return GRIPE_CHANGED
    return None


GRIPE_CHANGED = "a gripe changed on core after the copy"


def _gripes_changed(
    content: Content, rows: Sequence[Record], copied_at: datetime
) -> bool:
    """Whether any gripe among rows changed on core after the copy.

    Gripes are written on core since the copy: a status change is a new
    STATUS tagging and a comment a new piece, neither of which moves the
    gripe's own edit time. So test its times, its taggings' set times and
    its comment pieces' creation times.
    """
    gripes = [r.id for r in rows if r.type == "gripe"]
    if not gripes:
        return False
    if any(
        t is not None and t > copied_at
        for r in rows
        if r.type == "gripe"
        for t in (r.created_at, r.edited_at, r.retired_at)
    ):
        return True
    if any(t.set_at > copied_at for t in content.tags(gripes)):
        return True
    for gripe in gripes:
        pieces = content.find(
            types="gripe_comment", under=gripe, since=copied_at, retired=True, limit=1
        )
        if pieces:
            return True
    return False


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


# ── the checks: phase 1, data_of ──────────────────────────────────────────

#: Literal arguments of the data_of callers (pinned against them in tests).
ROTATION_ROOT_KEY = "rotation_root"
WORKER_MINTABLE_KEY = "worker_mintable"
DECOMPOSE_ATTEMPTED_KEY = "plan_tick_decompose_attempted"
ZERO_LLM_EXECUTORS = ("devin_api", "job_inproc", "ssh_node")


def _plain_batches(inputs: Inputs) -> list[Call]:
    return [{"ref_ids": ids} for ids in inputs.batches()]


def _fields(*getters: Callable[[Record], Any]) -> Callable[[Content, Call], Any]:
    def new(content: Content, call: Call) -> tuple[Any, ...] | None:
        row = _one(read.records(content, [call["ref_id"]]), call["ref_id"])
        return None if row is None else tuple(get(row) for get in getters)

    return new


def _old(function: Callable[..., Any]) -> Callable[[Connection[Any], Call], Any]:
    return lambda conn, call: function(conn, **call)


def _sorted_old(function: Callable[..., Any]) -> Callable[[Connection[Any], Call], Any]:
    return lambda conn, call: sorted(function(conn, **call))


def _either(*reasons: Reason) -> Reason:
    def expected(
        inputs: Inputs,
        call: Call,
        old: Any,
        new: Any,
        content: Content,
        conn: Connection[Any],
    ) -> str | None:
        for reason in reasons:
            found = reason(inputs, call, old, new, content, conn)
            if found is not None:
                return found
        return None

    return expected


def _same_number(
    inputs: Inputs,
    call: Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    """Numeric text that differs only in scale (1.50 on the old side, 1.5 on core)."""
    try:
        if old is not None and new is not None and float(old[0]) == float(new[0]):
            return "numeric text differs only in scale"
    except (TypeError, ValueError):
        return None
    return None


def _split(agg: str | None) -> tuple[str, ...] | None:
    return None if agg is None else tuple(sorted(agg.split(", ")))


def _old_parked(conn: Connection[Any], call: Call) -> list[tuple[Any, ...]]:
    return [
        (r[0], r[1], _split(r[2]), _split(r[3]))
        for r in data.parked_and_hold_tags(conn, **call)
    ]


def _new_parked(content: Content, call: Call) -> list[tuple[Any, ...]]:
    return [
        (id, parked, _split(statuses), _split(holds))
        for id, parked, statuses, holds in read.parked_and_holds(
            content, call["ref_ids"]
        )
    ]


def _child_failed_cut(
    inputs: Inputs,
    call: Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    """The copy cut OPEN child-failed:<run> tags; the run is found through job.run."""

    def without(rows: Any) -> Any:
        return [
            (
                r[0],
                r[1],
                r[2],
                tuple(v for v in r[3] if not v.startswith("child-failed:")) or None
                if r[3]
                else None,
            )
            for r in rows
        ]

    return (
        "the copy cut child-failed:<run> tags" if without(old) == without(new) else None
    )


def _old_metadata(conn: Connection[Any], call: Call) -> tuple[Any, ...] | None:
    row = data.metadata(conn, **call)
    return None if row is None else (row[0] or {},)


def _scheduled_children(content: Content, call: Call) -> list[tuple[Any, ...]]:
    return sorted((id,) for id in read.with_scheduled_parent(content, call["ref_ids"]))


def _without_llm_tier(content: Content, call: Call) -> list[tuple[Any, ...]]:
    found = read.executor_without_llm_tier(content, call["ref_ids"], call["executors"])
    return sorted((id,) for id in found)


DATA_OF = (
    Check(
        "data.authority_facets",
        lambda inputs: [
            {
                "rotation_root_key": ROTATION_ROOT_KEY,
                "worker_mintable_key": WORKER_MINTABLE_KEY,
                **call,
            }
            for call in _ids(inputs)
        ],
        _old(data.authority_facets),
        lambda content, call: _fields(
            lambda r: read.flag(r, call["rotation_root_key"], False),
            lambda r: read.flag(r, call["worker_mintable_key"], True),
        )(content, {"ref_id": call["ref_id"]}),
        _changed_on_core,
    ),
    Check(
        "data.builtin_of",
        _ids,
        _old(data.builtin_of),
        _fields(lambda r: read.text(r, "builtin")),
        _changed_on_core,
    ),
    Check(
        "data.fix_of",
        _ids,
        _old(data.fix_of),
        _fields(lambda r: read.value(r, "fix")),
        _changed_on_core,
    ),
    Check(
        "data.hidden_comments",
        _ids,
        _old(data.hidden_comments),
        _fields(lambda r: read.meta(r).get("hidden_comments", [])),
        _changed_on_core,
    ),
    Check(
        "data.parked_and_hold_tags",
        _plain_batches,
        _old_parked,
        _new_parked,
        _either(_child_failed_cut, _changed_on_core),
    ),
    Check(
        "data.workspace",
        _ids,
        _old(data.workspace),
        _fields(lambda r: read.value(r, "workspace")),
        _changed_on_core,
    ),
    Check("data.metadata", _ids, _old_metadata, _fields(read.meta), _changed_on_core),
    Check(
        "data.anchor",
        _ids,
        _old(data.anchor),
        _fields(lambda r: read.text(r, "anchor")),
        _changed_on_core,
    ),
    Check(
        "data.working_set",
        _ids,
        _old(data.working_set),
        _fields(lambda r: read.value(r, "working_set")),
        _changed_on_core,
    ),
    Check(
        "data.tick_count",
        _ids,
        _old(data.tick_count),
        _fields(lambda r: read.integer(r, "tick_count")),
        _changed_on_core,
    ),
    Check(
        "data.budget_usd",
        _ids,
        _old(data.budget_usd),
        _fields(lambda r: read.text(r, "budget_usd")),
        _either(_same_number, _changed_on_core),
    ),
    Check(
        "data.review_and_anchor",
        _ids,
        _old(data.review_and_anchor),
        _fields(lambda r: read.text(r, "review"), lambda r: read.text(r, "anchor")),
        _changed_on_core,
    ),
    Check(
        "data.plan_tick_resume_streak",
        _ids,
        _old(data.plan_tick_resume_streak),
        _fields(lambda r: read.integer(r, "plan_tick_resume_streak") or 0),
        _changed_on_core,
    ),
    Check(
        "data.boolean_meta_value",
        lambda inputs: [
            {"key": DECOMPOSE_ATTEMPTED_KEY, **call} for call in _ids(inputs)
        ],
        _old(data.boolean_meta_value),
        lambda content, call: _fields(lambda r: read.flag(r, call["key"], False))(
            content, {"ref_id": call["ref_id"]}
        ),
        _changed_on_core,
    ),
    Check(
        "data.children_of_scheduled_records",
        _plain_batches,
        _sorted_old(data.children_of_scheduled_records),
        _scheduled_children,
        _changed_on_core,
    ),
    Check(
        "data.executor_records_without_llm_tier",
        lambda inputs: [
            {"executors": list(ZERO_LLM_EXECUTORS), **call}
            for call in _plain_batches(inputs)
        ],
        _sorted_old(data.executor_records_without_llm_tier),
        _without_llm_tier,
        _changed_on_core,
    ),
    Check(
        "data.park_timestamp_and_attempts",
        _ids,
        _old(data.park_timestamp_and_attempts),
        _fields(
            lambda r: read.moment(r, "last_parked_at"),
            lambda r: read.integer(r, "unpark_attempts") or 0,
        ),
        _changed_on_core,
    ),
)

CHECKS.update((c.name, c) for c in DATA_OF)


# ── the checks: phase 1, tags_of ──────────────────────────────────────────

#: Literal arguments of the tags_of callers (pinned against them in tests).
ROUTE_BUILDER_TAG = "route:builder"
NOBODY = "claimed-by:nobody"

#: OPEN prefixes the copy cut (port/sql/01_registries.sql, port.tag_cut).
CUT_PREFIXES = (
    "attempt:",
    "child-failed:",
    "plan:",
    "topic:",
    "interest:",
    "quest:",
    "release-main:",
    "rescue-sig:",
    "release-review-wait:",
    "discovered-via:cite:",
)
#: The marker the plan step tagged on plan roots after the copy.
PLAN_ROOT = "plan-root"


def _old_tag_rows(
    conn: Connection[Any], ids: list[int]
) -> list[tuple[int, str, str, bool]]:
    """``(id, namespace, value, expired)`` of the OPEN and FLAG taggings."""
    rows = diff.open_and_flag_taggings(conn, ref_ids=ids)
    return [(int(r[0]), str(r[1]), str(r[2]), bool(r[3])) for r in rows]


def _closed_gripes(conn: Connection[Any], ids: list[int]) -> set[int]:
    """The gripes among ids whose old STATUS is done or wontfix."""
    return {int(r[0]) for r in diff.closed_gripes(conn, ref_ids=ids)}


def _why_only_old(
    id: int, value: str, rows: list[tuple[int, str, str, bool]], closed_gripes: set[int]
) -> str | None:
    opens = [r for r in rows if r[0] == id and r[1] == "OPEN" and r[2] == value]
    if opens and all(r[3] for r in opens):
        return "an expired tagging, which core does not return"
    if value.startswith("cluster:") and id in closed_gripes:
        return "a cluster tag on a done or wontfix gripe, left on the old tables"
    if value.startswith(CUT_PREFIXES):
        return "a tag the copy cut"
    if tags.closed(value):
        return "an OPEN value spelled like a closed axis"
    return None


UNNAMED = "an empty-valued OPEN tag '<ns>:' read as '<ns>:unnamed'"


def _unnamed(
    only_old: set[tuple[int, str]], only_new: set[tuple[int, str]]
) -> set[tuple[int, str]]:
    """Old ``<ns>:`` tags that core carries as ``<ns>:unnamed``, the copy's rename."""
    return {
        (id, v)
        for id, v in only_old
        if len(v) > 1 and v.endswith(":") and (id, v + "unnamed") in only_new
    }


def _why_only_new(
    id: int, name: str, rows: list[tuple[int, str, str, bool]]
) -> str | None:
    if any(r[0] == id and r[1] == "FLAG" and r[2] == name for r in rows):
        return "a FLAG tag, which core names like an OPEN one"
    if name == PLAN_ROOT:
        return "the plan-root marker, added after the copy"
    return None


def _explain_tags(
    conn: Connection[Any],
    content: Content,
    ids: list[int],
    match: Callable[[str], bool],
) -> str | None:
    """Why the OPEN tags matching ``match`` differ between the two sides, or None.

    None also when they do not differ: then the tags do not explain the answer.
    """
    ids = [id for id in ids if id is not None]
    rows = _old_tag_rows(conn, ids)
    old = {(r[0], r[2]) for r in rows if r[1] == "OPEN" and match(r[2])}
    new = {
        (id, name)
        for id, names in tags.open_tags(content, ids).items()
        for name in names
        if match(name)
    }
    if old == new:
        return None
    renamed = _unnamed(old - new, new - old)
    found: list[str | None] = [UNNAMED] if renamed else []
    only_old = old - new - renamed
    only_new = new - old - {(id, v + "unnamed") for id, v in renamed}
    closed_gripes = _closed_gripes(conn, [id for id, v in only_old])
    found += [_why_only_old(id, v, rows, closed_gripes) for id, v in only_old]
    found += [_why_only_new(id, name, rows) for id, name in only_new]
    if None in found:
        return None
    return "; ".join(sorted({f for f in found if f is not None}))


def _call_ids(call: Call) -> list[int]:
    if "ref_ids" in call:
        return list(call["ref_ids"])
    return [int(call["ref_id"] if "ref_id" in call else call["todo_id"])]


def _tags_differ(match: Callable[[str], bool]) -> Reason:
    def expected(
        inputs: Inputs,
        call: Call,
        old: Any,
        new: Any,
        content: Content,
        conn: Connection[Any],
    ) -> str | None:
        return _explain_tags(conn, content, _call_ids(call), match)

    return expected


def _any(value: str) -> bool:
    return True


def _claim(value: str) -> bool:
    return value.startswith(tags.CLAIM_NAMESPACE + ":")


def _open_batches(inputs: Inputs) -> list[Call]:
    return [
        {"ref_ids": ids, "rt_ref_id_visibility_sql": "TRUE"} for ids in inputs.batches()
    ]


def _old_open_tags(
    function: Callable[..., Any],
) -> Callable[[Connection[Any], Call], Any]:
    def old(conn: Connection[Any], call: Call) -> list[tuple[Any, ...]]:
        grouped: dict[int, list[str]] = {}
        for id, value in function(conn, **call):
            grouped.setdefault(int(id), []).append(str(value))
        return sorted((id, tuple(sorted(v))) for id, v in grouped.items())

    return old


def _new_open_tags(content: Content, call: Call) -> list[tuple[Any, ...]]:
    found = tags.open_tags(content, call["ref_ids"])
    return sorted((id, tuple(names)) for id, names in found.items())


def _claim_calls(inputs: Inputs) -> list[Call]:
    calls = [{"ref_id": id, "holder": NOBODY} for id in inputs.every()]
    calls += [
        {"ref_id": id, "holder": holder}
        for id, held in sorted(inputs.claims.items())
        for holder in held
    ]
    return calls


def _other_claim(content: Content, call: Call) -> tuple[Any, ...] | None:
    found = tags.other_claim(content, call["ref_id"], call["holder"])
    return None if found is None else (found,)


def _several_claims(
    inputs: Inputs,
    call: Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    """Several other live claims: the old read took any one, core the lowest."""
    if old is None or new is None:
        return None
    others = {
        t.name
        for t in content.tags([call["ref_id"]], namespaces=tags.CLAIM_NAMESPACE)
        if t.expires_at is not None and t.name != call["holder"]
    }
    return "several other live claims" if {old[0], new[0]} <= others else None


def _latest_claim_calls(inputs: Inputs) -> list[Call]:
    now = datetime.now(UTC)
    return [{"ref_id": id, "now": now} for id in inputs.every()]


def _latest_claim(content: Content, call: Call) -> tuple[Any, ...] | None:
    found = tags.latest_claim(content, call["ref_id"], call["now"])
    return None if found is None else (found,)


def _has_open(content: Content, call: Call) -> tuple[Any, ...] | None:
    return (1,) if tags.has_open(content, call["ref_id"], call["value"]) else None


def _next_attempt(content: Content, call: Call) -> tuple[Any, ...]:
    row = read.one(content, call["todo_id"])
    return (1 if row is None else tags.next_attempt(row),)


def _old_clusters(conn: Connection[Any], call: Call) -> list[str]:
    return [str(r[0]) for r in old_tags.live_gripe_clusters(conn)]


def _new_clusters(content: Content, call: Call) -> list[str]:
    return [f"cluster:{slug}" for slug in tags.clusters(content)]


def _clusters_left_behind(
    inputs: Inputs,
    call: Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    """Clusters held only by done or wontfix gripes, or only by expired taggings."""
    if set(new) - set(old):
        return None
    rows = diff.open_values_only_closed_or_expired(
        conn, values=sorted(set(old) - set(new))
    )
    if rows and all(r[1] for r in rows):
        return "clusters held only by done or wontfix gripes or expired taggings"
    return None


TAGS_OF = (
    Check(
        "tags.open_tags_of",
        _open_batches,
        _old_open_tags(old_tags.open_tags_of),
        _new_open_tags,
        _either(_tags_differ(_any), _changed_on_core),
    ),
    Check(
        "tags.open_tags_with_visibility",
        _open_batches,
        _old_open_tags(old_tags.open_tags_with_visibility),
        _new_open_tags,
        _either(_tags_differ(_any), _changed_on_core),
    ),
    Check(
        "tags.live_claims_of",
        lambda inputs: [
            {"fence_sql": "TRUE", "ref_ids": ids} for ids in inputs.batches()
        ],
        _sorted_old(old_tags.live_claims_of),
        lambda content, call: sorted(
            (id,) for id in tags.claimed(content, call["ref_ids"])
        ),
        _tags_differ(_claim),
    ),
    Check(
        "tags.other_live_claim",
        _claim_calls,
        _old(old_tags.other_live_claim),
        _other_claim,
        _either(_several_claims, _tags_differ(_claim)),
    ),
    Check(
        "tags.latest_unexpired_claim",
        _latest_claim_calls,
        _old(old_tags.latest_unexpired_claim),
        _latest_claim,
        _tags_differ(_claim),
    ),
    Check(
        "tags.open_value_marker",
        lambda inputs: [
            {"ref_id": id, "value": ROUTE_BUILDER_TAG} for id in inputs.every()
        ],
        _old(old_tags.open_value_marker),
        _has_open,
        _tags_differ(lambda v: v == ROUTE_BUILDER_TAG),
    ),
    Check(
        "tags.next_attempt",
        lambda inputs: [{"todo_id": id} for id in inputs.every()],
        _old(old_tags.next_attempt),
        _next_attempt,
        _tags_differ(lambda v: v.startswith("attempt:")),
    ),
    Check(
        "tags.live_gripe_clusters",
        lambda inputs: [{}],
        _old_clusters,
        _new_clusters,
        _clusters_left_behind,
    ),
)

CHECKS.update((c.name, c) for c in TAGS_OF)


# ── the checks: phase 1, status_of ────────────────────────────────────────

#: Literal arguments of the status_of callers (pinned against them in tests).
TODO_TERMINAL_STATUSES = ("auto-timeout", "done", "won't-do")
BLOCKER_TERMINAL_STATUSES = ("abandoned", "auto-timeout", "done", "won't-do", "wontfix")
BLOCKER_TERMINAL_SQL = "('abandoned', 'auto-timeout', 'done', 'won''t-do', 'wontfix')"
GRIPE_SETTLED_STATUSES = ("auto_verify", "done", "verify", "wontfix")
RULING_ASK_TAG = "reto:ask"


def _several_statuses(
    inputs: Inputs,
    call: Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    """A record with several old STATUS tags: core keeps one of them."""
    ids = _call_ids_any(call)
    held: dict[int, set[str]] = {}
    for id, value in status.status_pairs(conn, ref_ids=ids):
        held.setdefault(int(id), set()).add(str(value))
    kept = core_status.statuses(content, ids)
    several = [id for id, values in held.items() if len(values) > 1]
    if several and all(kept.get(id) in held[id] for id in several):
        return "several STATUS tags on one old record; core keeps one"
    return None


def _resolved_not_terminal(
    inputs: Inputs,
    call: Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    """Old resolved_at set on a record whose STATUS is not terminal (the uniform rule)."""
    ids = _call_ids_any(call)
    resolved = {int(r[0]) for r in diff.resolved_records(conn, ref_ids=ids)}
    only_old = {r[0] for r in old or ()} - {r[0] for r in new or ()}
    only_new = {r[0] for r in new or ()} - {r[0] for r in old or ()}
    if only_new and not only_old and only_new <= resolved:
        return "resolved_at set on a record whose STATUS is not terminal"
    return None


def _call_ids_any(call: Call) -> list[int]:
    for key in ("ref_ids", "parts"):
        if key in call:
            return list(call[key])
    return [int(call["ref_id"])]


def _singles(inputs: Inputs) -> list[Call]:
    return [{"ref_ids": [id]} for id in inputs.every()]


def _status_rows(content: Content, call: Call) -> list[tuple[Any, ...]]:
    return sorted(core_status.statuses(content, call["ref_ids"]).items())


def _one_status(content: Content, call: Call) -> tuple[Any, ...] | None:
    found = core_status.statuses(content, [call["ref_id"]]).get(call["ref_id"])
    return None if found is None else (found,)


def _live_ids(**kwargs: Any) -> Callable[[Content, Call], list[tuple[Any, ...]]]:
    def new(content: Content, call: Call) -> list[tuple[Any, ...]]:
        found = core_status.live_statuses(content, call["ref_ids"], **kwargs)
        return sorted((id,) for id in found)

    return new


def _marker(
    rows: Callable[[Content, Call], list[tuple[Any, ...]]],
) -> Callable[[Content, Call], tuple[Any, ...] | None]:
    return lambda content, call: (1,) if rows(content, call) else None


def _parts_done(content: Content, call: Call) -> tuple[Any, ...]:
    found = core_status.live_statuses(
        content, call["parts"], types=["todo"], among={"done"}
    )
    return (len(found),)


def _live_record_statuses(content: Content, call: Call) -> list[tuple[Any, ...]]:
    found = core_status.live_statuses(content, call["ref_ids"])
    return sorted((id, core_status.status_or_open(row)) for id, row in found.items())


def _unresolved(content: Content, call: Call) -> list[tuple[Any, ...]]:
    found = core_status.live_statuses(
        content, call["ref_ids"], outside=BLOCKER_TERMINAL_STATUSES
    )
    return sorted((id, row.type) for id, row in found.items())


def _terminal_batches(inputs: Inputs) -> list[Call]:
    return [
        {"ref_ids": ids, "terminal_statuses": list(TODO_TERMINAL_STATUSES)}
        for ids in inputs.batches()
    ]


_STATUS_REASONS = _either(_several_statuses, _changed_on_core)

STATUS_OF = (
    Check(
        "status.statuses_of",
        _open_batches,
        _sorted_old(status.statuses_of),
        _status_rows,
        _STATUS_REASONS,
    ),
    Check(
        "status.status_pairs",
        _plain_batches,
        _sorted_old(status.status_pairs),
        _status_rows,
        _STATUS_REASONS,
    ),
    Check(
        "status.status_value",
        _ids,
        _old(status.status_value),
        _one_status,
        _STATUS_REASONS,
    ),
    Check(
        "status.first_status",
        _ids,
        _old(status.first_status),
        _one_status,
        _STATUS_REASONS,
    ),
    Check(
        "status.title_and_status",
        _ids,
        _old(status.title_and_status),
        lambda content, call: core_status.title_and_status(content, call["ref_id"]),
        _STATUS_REASONS,
    ),
    Check(
        "status.status_and_hidden_comments",
        _ids,
        _old(status.status_and_hidden_comments),
        lambda content, call: core_status.status_and_hidden_comments(
            content, call["ref_id"]
        ),
        _STATUS_REASONS,
    ),
    Check(
        "status.live_nonterminal_todo",
        lambda inputs: [
            {**call, "terminal_statuses": list(TODO_TERMINAL_STATUSES)}
            for call in _singles(inputs)
        ],
        _old(status.live_nonterminal_todo),
        _marker(_live_ids(types=["todo"], outside=TODO_TERMINAL_STATUSES)),
        _STATUS_REASONS,
    ),
    Check(
        "status.done_todo_parts_count",
        lambda inputs: (
            [{"parts": ids} for ids in inputs.batches()]
            + [{"parts": [id]} for id in inputs.every()]
        ),
        _old(status.done_todo_parts_count),
        _parts_done,
        _STATUS_REASONS,
    ),
    Check(
        "status.paused_record_marker",
        _singles,
        _old(status.paused_record_marker),
        _marker(_live_ids(among={"paused"})),
        _STATUS_REASONS,
    ),
    Check(
        "status.live_record_statuses",
        _plain_batches,
        _sorted_old(status.live_record_statuses),
        _live_record_statuses,
        _STATUS_REASONS,
    ),
    Check(
        "status.gripe_awaiting_ruling",
        lambda inputs: [
            {"ref_id": id, "settled_statuses": list(GRIPE_SETTLED_STATUSES)}
            for id in inputs.every()
        ],
        _old(status.gripe_awaiting_ruling),
        lambda content, call: (
            (1,)
            if core_status.awaiting_ruling(
                content, call["ref_id"], RULING_ASK_TAG, call["settled_statuses"]
            )
            else None
        ),
        _either(
            _several_statuses,
            _tags_differ(lambda v: v == RULING_ASK_TAG),
            _changed_on_core,
        ),
    ),
    Check(
        "queues.live_unresolved_records",
        lambda inputs: [
            {
                "r_visibility_sql": "TRUE",
                "blocker_terminal_sql": BLOCKER_TERMINAL_SQL,
                "ref_ids": ids,
            }
            for ids in inputs.batches()
        ],
        _sorted_old(queues.live_unresolved_records),
        _unresolved,
        _either(_several_statuses, _resolved_not_terminal, _changed_on_core),
    ),
    Check(
        "queues.nonterminal_todo_ids",
        _terminal_batches,
        _old(queues.nonterminal_todo_ids),
        _live_ids(types=["todo"], outside=TODO_TERMINAL_STATUSES),
        _STATUS_REASONS,
    ),
    Check(
        "queues.terminal_todo_ids",
        _terminal_batches,
        _old(queues.terminal_todo_ids),
        _live_ids(types=["todo"], among=TODO_TERMINAL_STATUSES),
        _STATUS_REASONS,
    ),
)

CHECKS.update((c.name, c) for c in STATUS_OF)


# ── the checks: phase 1, blockers_of and dependents_of ────────────────────

#: How far before the copy ``first_ask_blocker_created_since`` looks, so the
#: check meets real asks; the frozen tables gain none after the copy.
ASK_WINDOW = timedelta(days=30)

#: The blocked board callers pass this exact predicate, rather than a reader.
OPEN_BLOCKER_SQL = status.open_blocker_sql(blocker_terminal_sql=BLOCKER_TERMINAL_SQL)


def _blocker_calls(inputs: Inputs, **arguments: Any) -> list[Call]:
    return [{**call, **arguments} for call in _plain_batches(inputs)]


def _blocker_singles(inputs: Inputs, **arguments: Any) -> list[Call]:
    return [{**call, **arguments} for call in _ids(inputs)]


def _blocker_records(
    content: Content, call: Call, **filters: Any
) -> list[tuple[int, Record]]:
    return [
        (edge.src, row)
        for edge, row in links.blockers(content, _call_ids(call), **filters)
        if row is not None
    ]


def _blocker_ids(content: Content, call: Call, **filters: Any) -> list[tuple[int]]:
    return [(row.id,) for _, row in _blocker_records(content, call, **filters)]


def _ask_blocker_ids(content: Content, call: Call) -> list[tuple[int]]:
    return _blocker_ids(content, call, ask=True, outside=call["terminal_statuses"])


def _blocker_asks(
    content: Content, call: Call, *, land: bool = False
) -> list[tuple[Any, ...]]:
    return links.blocker_asks(content, _call_ids(call), land=land)


def _blocker_land(content: Content, call: Call) -> list[tuple[Any, ...]]:
    rows = _blocker_records(content, call)
    held = links.pending_land(content, [row for _, row in rows])
    return [(row.id, core_status.status(row), held[row.id]) for _, row in rows]


def _dependents_counts(content: Content, call: Call) -> list[tuple[int, int]]:
    grouped: dict[int, set[int]] = {}
    for edge, row in links.dependents(
        content, call["ref_ids"], outside=BLOCKER_TERMINAL_STATUSES
    ):
        if row is not None:
            grouped.setdefault(edge.src, set()).add(row.id)
    return sorted((id, len(ids)) for id, ids in grouped.items())


def _resolved_dependents(
    inputs: Inputs,
    call: Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    """Explain exactly the counts contributed by resolved, nonterminal sources."""
    edges = links.dependents(
        content, call["ref_ids"], outside=BLOCKER_TERMINAL_STATUSES
    )
    ids = {row.id for _, row in edges if row is not None}
    resolved = {int(r[0]) for r in diff.resolved_records(conn, ref_ids=sorted(ids))}
    grouped: dict[int, set[int]] = {}
    for edge, row in edges:
        if row is not None and row.id not in resolved:
            grouped.setdefault(edge.src, set()).add(row.id)
    without_resolved = sorted((id, len(ids)) for id, ids in grouped.items())
    all_grouped: dict[int, set[int]] = {}
    for edge, row in edges:
        if row is not None:
            all_grouped.setdefault(edge.src, set()).add(row.id)
    with_resolved = sorted((id, len(ids)) for id, ids in all_grouped.items())
    if (
        resolved
        and _normal(old) == _normal(without_resolved)
        and _normal(new) == _normal(with_resolved)
    ):
        return "resolved_at set on a dependent whose STATUS is not terminal"
    return None


def _linked_reasons(*, incoming: bool = False, recursive: bool = False) -> Reason:
    def expected(
        inputs: Inputs,
        call: Call,
        old: Any,
        new: Any,
        content: Content,
        conn: Connection[Any],
    ) -> str | None:
        edges = diff.blocker_edges(
            conn, ref_ids=_call_ids(call), incoming=incoming, recursive=recursive
        )
        ids = sorted({int(id) for e in edges for id in e[1:3]} | set(_call_ids(call)))
        # STATUS and ask tags belong to neighbors, not merely the queried ids.
        neighbor_call = {"ref_ids": ids}
        reason = _either(
            _several_statuses,
            _tags_differ(
                lambda name: name == "ask-user" or name.startswith("ask-user:")
            ),
            _changed_on_core,
        )(inputs, neighbor_call, old, new, content, conn)
        if reason:
            return reason
        rows = read.records(content, ids)
        if any(
            moment is not None and moment > inputs.copied_at
            for row in rows.values()
            for moment in (row.created_at, row.edited_at, row.retired_at)
        ):
            return "a linked record changed on core after the copy"
        if any(e[3] and (e[1] not in rows or e[2] not in rows) for e in edges):
            return "a blocked-by edge lost an endpoint in the copy"
        if any(row.replaced_by is not None for row in rows.values()):
            return "Content.links follows a replaced link endpoint"
        pairs = Counter((e[1], e[2]) for e in edges if e[3])
        if any(count > 1 for count in pairs.values()):
            return "the copy collapsed duplicate blocked-by edges"
        if any(not e[3] and (e[1], e[2]) not in pairs for e in edges):
            return INVERSE_SPELLED
        return None

    return expected


_BLOCKER_REASONS = _linked_reasons()
_DEPENDENT_REASONS = _linked_reasons(incoming=True)

BLOCKERS_OF = (
    Check(
        "tree.open_blocker_targets",
        lambda i: _blocker_calls(
            i, open_blocker_sql=OPEN_BLOCKER_SQL, link_visibility_sql="TRUE"
        ),
        _old(tree.open_blocker_targets),
        lambda c, a: [
            (src, r.type, r.id)
            for src, r in _blocker_records(c, a, outside=BLOCKER_TERMINAL_STATUSES)
        ],
        _BLOCKER_REASONS,
    ),
    Check(
        "tree.sources_with_open_blockers",
        lambda i: _blocker_calls(i, open_blocker_sql=OPEN_BLOCKER_SQL),
        _sorted_old(tree.sources_with_open_blockers),
        lambda c, a: sorted(
            {
                (src,)
                for src, _ in _blocker_records(c, a, outside=BLOCKER_TERMINAL_STATUSES)
            }
        ),
        _BLOCKER_REASONS,
    ),
    Check(
        "tree.sources_with_undone_blockers",
        _plain_batches,
        _sorted_old(tree.sources_with_undone_blockers),
        lambda c, a: sorted((id,) for id in links.undone_sources(c, a["ref_ids"])),
        _BLOCKER_REASONS,
    ),
    Check(
        "tree.live_blocker_count",
        lambda i: _blocker_singles(i, terminal_sql=BLOCKER_TERMINAL_SQL),
        _old(tree.live_blocker_count),
        lambda c, a: (len(_blocker_records(c, a, outside=BLOCKER_TERMINAL_STATUSES)),),
        _BLOCKER_REASONS,
    ),
    Check(
        "tree.live_gripe_blockers",
        lambda i: _blocker_calls(i, fence_sql="TRUE"),
        _sorted_old(tree.live_gripe_blockers),
        lambda c, a: sorted(
            (src, r.id)
            for src, r in _blocker_records(
                c, a, types=["gripe"], outside=["done", "wontfix"]
            )
        ),
        _BLOCKER_REASONS,
    ),
    Check(
        "tree.blockers_with_status_and_pending_land",
        _ids,
        _old(tree.blockers_with_status_and_pending_land),
        _blocker_land,
        _BLOCKER_REASONS,
    ),
    Check(
        "tree.blocked_by_targets",
        _plain_batches,
        _sorted_old(tree.blocked_by_targets),
        lambda c, a: sorted(
            (e.dst,) for e, _ in links.blockers(c, a["ref_ids"], live=False)
        ),
        _BLOCKER_REASONS,
    ),
    Check(
        "tree.approval_blocker_ids",
        _ids,
        _old(tree.approval_blocker_ids),
        lambda c, a: [
            (r.id,)
            for _, r in _blocker_records(c, a)
            if isinstance(ask := read.value(r, "ask"), dict)
            and ask.get("kind") == "approval"
        ],
        _BLOCKER_REASONS,
    ),
    Check(
        "tree.nonterminal_blocker_marker",
        lambda i: _blocker_calls(i, terminal_statuses=list(BLOCKER_TERMINAL_STATUSES)),
        _old(tree.nonterminal_blocker_marker),
        _marker(lambda c, a: _blocker_ids(c, a, outside=a["terminal_statuses"])),
        _BLOCKER_REASONS,
    ),
    Check(
        "tree.nonterminal_ask_blocker_marker",
        lambda i: _blocker_singles(
            i, terminal_statuses=list(BLOCKER_TERMINAL_STATUSES)
        ),
        _old(tree.nonterminal_ask_blocker_marker),
        _marker(_ask_blocker_ids),
        _BLOCKER_REASONS,
    ),
    Check(
        "tree.blockers_with_ask_and_status",
        _plain_batches,
        _sorted_old(tree.blockers_with_ask_and_status),
        _blocker_asks,
        _BLOCKER_REASONS,
    ),
    Check(
        "tree.first_ask_blocker_created_since",
        lambda i: _blocker_singles(i, since=i.copied_at - ASK_WINDOW),
        _old(tree.first_ask_blocker_created_since),
        lambda c, a: next(iter(_blocker_ids(c, a, ask=True, since=a["since"])), None),
        _BLOCKER_REASONS,
    ),
    Check(
        "tree.nonterminal_ask_blockers_with_class",
        lambda i: _blocker_singles(
            i, terminal_statuses=list(BLOCKER_TERMINAL_STATUSES)
        ),
        _old(tree.nonterminal_ask_blockers_with_class),
        lambda c, a: [
            (r.id, r.title, read.text(r, "rescue_cls"))
            for _, r in _blocker_records(c, a, ask=True, outside=a["terminal_statuses"])
        ],
        _BLOCKER_REASONS,
    ),
    Check(
        "tree.nonterminal_ask_blocker_ids",
        lambda i: _blocker_singles(
            i, terminal_statuses=list(BLOCKER_TERMINAL_STATUSES)
        ),
        _old(tree.nonterminal_ask_blocker_ids),
        _ask_blocker_ids,
        _BLOCKER_REASONS,
    ),
    Check(
        "tree.blockers_with_ask_status_and_pending_land",
        _plain_batches,
        _sorted_old(tree.blockers_with_ask_status_and_pending_land),
        lambda c, a: _blocker_asks(c, a, land=True),
        _BLOCKER_REASONS,
    ),
    Check(
        "tree.live_ci_digest_blockers",
        lambda i: [{"todo_id": id} for id in i.every()],
        _old(tree.live_ci_digest_blockers),
        lambda c, a: [
            (r.id,)
            for _, r in _blocker_records(c, a, types=["todo"])
            if read.text(r, "op") == "ci_red_digest"
            or (
                isinstance(op := read.value(r, "op"), dict)
                and op.get("type") == "ci_red_digest"
            )
        ],
        _BLOCKER_REASONS,
    ),
    Check(
        "tree.open_dependents_counts",
        lambda i: _blocker_calls(
            i, link_visibility_sql="TRUE", blocker_terminal_sql=BLOCKER_TERMINAL_SQL
        ),
        _sorted_old(tree.open_dependents_counts),
        _dependents_counts,
        _either(_resolved_dependents, _DEPENDENT_REASONS),
    ),
    Check(
        "tree.blocked_by_sources",
        _ids,
        _old(tree.blocked_by_sources),
        lambda c, a: [
            (e.dst,) for e, _ in links.dependents(c, [a["ref_id"]], live=False)
        ],
        _DEPENDENT_REASONS,
    ),
    Check(
        "tree.nonterminal_sibling_dependents",
        lambda i: _blocker_singles(i, terminal_statuses=list(TODO_TERMINAL_STATUSES)),
        _old(tree.nonterminal_sibling_dependents),
        lambda c, a: [
            (r.id,)
            for r in links.sibling_dependents(
                c, [a["ref_id"]], outside=a["terminal_statuses"]
            )[a["ref_id"]]
        ],
        _linked_reasons(incoming=True, recursive=True),
    ),
)

CHECKS.update((c.name, c) for c in BLOCKERS_OF)


# ── PLAN: phase 2 roots; phase 3 plan_members and ancestors ───────────────

#: Literal arguments of the factory callers, pinned in test_todorows_diff.
PLAN_BUILD_OPS = ("run_slice", "land_slice")
PLAN_BUILD_TASK_CLASS = "code"
PLAN_SOURCE_TODO_KEY = "source_todo"
PLAN_TERMINAL_STATUSES = ("done", "won't-do")
PLAN_MAX_DEPTH = 20
PRELAND_REVIEW_KEY = "preland_review"


def _open_metadata_candidates(conn: Connection[Any]) -> list[tuple[Any, ...]]:
    """The old candidates its caller keeps: those whose old STATUS is not terminal."""
    rows = queues.plan_metadata_candidates(conn)
    open_ids = {
        int(r[0])
        for r in queues.nonterminal_todo_ids(
            conn,
            ref_ids=[int(r[0]) for r in rows],
            terminal_statuses=list(TODO_TERMINAL_STATUSES),
        )
    }
    return [r for r in rows if int(r[0]) in open_ids]


def _plan_batches(inputs: Inputs) -> list[Call]:
    ids = list(
        dict.fromkeys(
            inputs.plan_ids
            + inputs.open_todos[:5]
            + inputs.terminal_todos[:5]
            + list(MISSING_IDS)
        )
    )
    return [{"root_ids": ids[i : i + BATCH]} for i in range(0, len(ids), BATCH)]


def _plan_tags(inputs: Inputs, *, ask: bool = False) -> list[Call]:
    return [
        {
            "plan_tag": f"plan:{id}",
            **({"terminal_statuses": list(TODO_TERMINAL_STATUSES)} if ask else {}),
        }
        for id in dict.fromkeys(inputs.plan_ids + list(MISSING_IDS))
    ]


def _plan_answer(
    name: str,
    content: Content,
    call: Call,
    legacy: dict[int, list[str]] | None = None,
) -> Any:
    """The core adapter, also replayable with old membership as a counterfactual.

    The replay changes membership only: row fields, statuses and links still
    come from core. Equality with the actual old result prevents a membership
    reason from hiding an unrelated field or predicate difference.
    """

    def members(root: int) -> list[Record]:
        if legacy is None:
            return plan.members(content, root)
        return list(
            read.live(
                content,
                [id for id, values in legacy.items() if f"plan:{root}" in values],
                types=["todo"],
            ).values()
        )

    if name == "queues.live_plan_tag_values":
        if legacy is not None:
            return sorted({(t,) for values in legacy.values() for t in values})
        return sorted((f"plan:{id}",) for id in plan.live_roots(content))
    if name == "queues.plan_metadata_candidates":
        return plan.metadata_candidates(content, outside=TODO_TERMINAL_STATUSES)
    if name == "queues.plan_root_candidates":
        candidates = plan.root_candidates(content)
        if legacy is not None:
            return sorted(
                (id, meta, status, f"plan:{id}" in legacy.get(id, []))
                for id, meta, status, _ in candidates
                if f"plan:{id}" in legacy.get(id, [])
                or any(key in meta for key in plan.METADATA_KEYS)
            )
        return sorted(candidates)
    if name == "tree.todo_descendants_with_root_status":
        return plan.descendants_with_root_status(content, call["root_ids"])
    if name == "tree.live_plan_nodes":
        return sorted((root, r.id) for root in call["root_ids"] for r in members(root))
    if name in ("tree.live_plan_ask", "tree.live_todos_with_plan_tag"):
        root = int(call["plan_tag"][len("plan:") :])
        rows = members(root)
        if name == "tree.live_plan_ask":
            return (1,) if plan.ask(rows, call["terminal_statuses"]) else None
        return sorted((r.id, read.meta(r), core_status.status(r)) for r in rows)
    if name == "tree.live_plan_targets_and_builds":
        membership = (
            None
            if legacy is None
            else {
                id: members(id)
                for id, values in legacy.items()
                if f"plan:{id}" in values
            }
        )
        return plan.targets_and_builds(content, **call, membership=membership)
    if name == "queues.pending_sha_gates":
        root = int(call["plan_tag"][5:])
        if legacy is None:
            return core_slices.pending_sha_gates(
                content,
                root=root,
                todo_id=call["todo_id"],
                pending_sha=call["pending_sha"],
            )
        rows = members(root)
        gates = [
            row.id
            for row in rows
            if isinstance((gate := read.value(row, "gate")), dict)
            and gate.get("kind") == "sha-in-prod"
            and isinstance(gate.get("args"), dict)
            and gate["args"].get("sha") == call["pending_sha"]
        ]
        mine = (
            {
                edge.src
                for edge in content.links(gates, types="blocked-by")
                if edge.dst == call["todo_id"]
            }
            if gates
            else set()
        )
        return [(id, id in mine) for id in sorted(gates)]
    if name == "tree.nearest_plan_tag":
        if legacy is not None:
            chain = plan.ancestors(content, [call["ref_id"]], depth=call["max_depth"])
            return next(
                ((legacy[r.id][0],) for r in chain[call["ref_id"]] if legacy.get(r.id)),
                None,
            )
        nearest = plan.plan_root(content, call["ref_id"])
        return None if nearest is None else (f"plan:{nearest}",)
    if name == "tree.todo_ancestors_with_plan_markers":
        markers = plan.ancestor_markers(content, call["ref_id"])
        if legacy is not None:
            return [
                (id, meta, status, f"plan:{id}" in legacy.get(id, []))
                for id, meta, status, _ in markers
            ]
        return markers
    if name == "tree.nearest_ancestor_repo_tags":
        return plan.repo_tags(content, call["ref_ids"])
    if name == "tree.todos_under_rescue":
        return plan.under_rescue(content, call["ref_ids"], call["preland_review_key"])
    if name == "tree.ancestor_ids_of":
        return sorted(
            {
                (r.id,)
                for chain in core_claim.ancestors(content, call["ref_ids"]).values()
                for r in chain
            }
        )
    raise ValueError(f"No plan adapter for {name}")


def _plan_change_reasons(
    legacy: dict[int, list[str]],
    chains: dict[int, list[Record]],
) -> set[str]:
    reasons = set()
    for id, chain in chains.items():
        if not chain or chain[0].type != "todo":
            continue
        roots = [r.id for r in chain if plan.is_root(r)]
        nearest = roots[0] if roots else None
        values = legacy.get(id, [])
        for value in values:
            suffix = value[len("plan:") :]
            target = (
                int(suffix)
                if suffix.isdecimal() and str(int(suffix)) == suffix
                else None
            )
            if target not in roots:
                reasons.add(
                    "old plan tag names no ancestor core plan root (verdict, non-root or non-ancestor)"
                )
            elif target != nearest:
                reasons.add("a nearer nested plan root now owns the todo")
        if nearest is not None and not values:
            reasons.add("a todo without an old plan tag now belongs by tree position")
    return reasons


RELATED_FROM_TARGET = (
    "a related-to link stored from the target's end, which the old reader "
    "did not follow; core's related-to has no direction"
)


def _related_from_target(conn: Connection[Any], old: Any, new: Any) -> str | None:
    """Explain targets only core returns by old links stored target -> root.

    The old reader joined ``links.src_ref_id = root``. related-to is
    symmetrical, so the copy stored each edge with its ends sorted by id and
    Content.links reads it from either end. Expected only when removing those
    targets (and rows left without one) turns the core answer into the old.
    """

    def pairs(result: Any) -> set[tuple[int, int]]:
        return {
            (int(root), int(t))
            for root, gripes, todos, _ in result
            for t in (*gripes, *todos)
        }

    extra = pairs(new) - pairs(old)
    if not extra or pairs(old) - pairs(new):
        return None
    stored = {
        (int(s), int(d))
        for s, d in diff.related_edges(conn, ref_ids=sorted({r for r, _ in extra}))
    }
    if not all((t, r) in stored and (r, t) not in stored for r, t in extra):
        return None
    trimmed = []
    for root, gripes, todos, builds in new:
        kept_g = [g for g in gripes if (int(root), int(g)) not in extra]
        kept_t = [t for t in todos if (int(root), int(t)) not in extra]
        if kept_g or kept_t:
            trimmed.append((root, kept_g, kept_t, builds))
    return RELATED_FROM_TARGET if _normal(trimmed) == _normal(old) else None


def _plan_reasons(name: str) -> Reason:
    def expected(
        inputs: Inputs,
        call: Call,
        old: Any,
        new: Any,
        content: Content,
        conn: Connection[Any],
    ) -> str | None:
        legacy: dict[int, list[str]] = {}
        for id, value in diff.plan_taggings(conn):
            values = legacy.setdefault(int(id), [])
            if value is not None:
                values.append(str(value))
        # Scope reasons to this call, never to an unrelated changed plan.
        ids = set(call.get("ref_ids", []))
        if "ref_id" in call:
            ids.add(call["ref_id"])
        if "todo_id" in call:
            ids.add(call["todo_id"])
        roots = set(call.get("root_ids", []))
        if "plan_tag" in call:
            roots.add(int(call["plan_tag"][len("plan:") :]))
        if name == "tree.live_plan_targets_and_builds":
            roots.update(plan.live_roots(content))
            roots.update(id for id, values in legacy.items() if f"plan:{id}" in values)
            ids.update(
                e.dst
                for e in content.links(sorted(roots), types="related-to")
                if e.dst is not None
            )
            for result in (old, new):
                for root, gripes, todos, builds in result:
                    ids.add(root)
                    ids.update(gripes)
                    ids.update(todos)
                    ids.update(builds or [])
        for root in roots:
            ids.add(root)
            ids.update(id for id, values in legacy.items() if f"plan:{root}" in values)
            ids.update(r.id for r in plan.members(content, root))
        if name == "queues.live_plan_tag_values":
            ids.update(legacy)
            ids.update(plan.live_roots(content))
        if name in ("queues.plan_metadata_candidates", "queues.plan_root_candidates"):
            ids.update(int(row[0]) for result in (old, new) for row in result)
        chains: dict[int, list[Record]] = {}
        ordered = sorted(ids)
        for start in range(0, len(ordered), BATCH):
            chains.update(plan.ancestors(content, ordered[start : start + BATCH]))
        rows = {r.id: r for chain in chains.values() for r in chain}
        rows.update(read.records(content, sorted(ids)))
        if any(
            moment is not None and moment > inputs.copied_at
            for r in rows.values()
            for moment in (r.created_at, r.edited_at, r.retired_at)
        ):
            return "a plan, member, target or ancestor changed on core after the copy"
        if name == "tree.live_plan_targets_and_builds":
            reason = _related_from_target(conn, old, new)
            if reason:
                return reason
        replay = _normal(_plan_answer(name, content, call, legacy))
        if replay == _normal(old):
            reasons = _plan_change_reasons(legacy, chains)
            if reasons:
                return "; ".join(sorted(reasons))
        neighbor_call = {"ref_ids": sorted(rows)}
        reason = _several_statuses(inputs, neighbor_call, old, new, content, conn)
        if reason:
            return reason
        # Old plain CTEs crossed retired records; core.tree stops at them.
        old_anc = {int(r[0]) for r in tree.ancestor_ids_of(conn, ref_ids=sorted(ids))}
        ends = read.records(content, sorted(old_anc | ids))
        if any(
            id not in ends
            or (name != "tree.ancestor_ids_of" and ends[id].retired_at is not None)
            for id in old_anc | (ids & legacy.keys())
        ):
            return "a retired or missing record stops the core tree walk"
        if name == "tree.live_plan_ask":
            return _tags_differ(lambda t: t.startswith("ask-user"))(
                inputs, neighbor_call, old, new, content, conn
            )
        if name in ("tree.nearest_ancestor_repo_tags", "tree.todos_under_rescue"):
            return _tags_differ(
                lambda t: t.startswith(("repo:", "rescue:", "child-failed:"))
            )(inputs, neighbor_call, old, new, content, conn)
        return None

    return expected


def _plan_check(
    name: str, calls: Callable[[Inputs], list[Call]], old: Callable[..., Any]
) -> Check:
    return Check(
        name,
        calls,
        (
            _old_plan_targets
            if name == "tree.live_plan_targets_and_builds"
            else _sorted_old(old)
        )
        if name
        not in (
            "tree.nearest_plan_tag",
            "tree.live_plan_ask",
            "tree.todo_ancestors_with_plan_markers",
        )
        else _old(old),
        lambda c, a: _plan_answer(name, c, a),
        _plan_reasons(name),
    )


def _old_plan_targets(conn: Connection[Any], call: Call) -> list[tuple[Any, ...]]:
    # DISTINCT array_agg has no ORDER BY; compare the sets in stable order.
    return [
        (id, sorted(gripes), sorted(todos), builds)
        for id, gripes, todos, builds in tree.live_plan_targets_and_builds(conn, **call)
    ]


PLAN = (
    _plan_check(
        "queues.plan_root_candidates", lambda i: [{}], queues.plan_root_candidates
    ),
    _plan_check(
        "tree.todo_descendants_with_root_status",
        _plan_batches,
        tree.todo_descendants_with_root_status,
    ),
    _plan_check("tree.live_plan_nodes", _plan_batches, tree.live_plan_nodes),
    _plan_check(
        "tree.live_plan_targets_and_builds",
        lambda i: [
            {
                "build_ops": list(PLAN_BUILD_OPS),
                "build_task_class": PLAN_BUILD_TASK_CLASS,
                "terminal_todo_statuses": list(TODO_TERMINAL_STATUSES),
                "source_todo_key": PLAN_SOURCE_TODO_KEY,
                "terminal_statuses": list(PLAN_TERMINAL_STATUSES),
            }
        ],
        tree.live_plan_targets_and_builds,
    ),
    _plan_check(
        "tree.live_plan_ask", lambda i: _plan_tags(i, ask=True), tree.live_plan_ask
    ),
    _plan_check(
        "tree.live_todos_with_plan_tag", _plan_tags, tree.live_todos_with_plan_tag
    ),
    _plan_check(
        "queues.live_plan_tag_values", lambda i: [{}], queues.live_plan_tag_values
    ),
    _plan_check(
        "queues.plan_metadata_candidates",
        lambda i: [{}],
        _open_metadata_candidates,
    ),
    _plan_check(
        "tree.nearest_plan_tag",
        lambda i: [{**a, "max_depth": PLAN_MAX_DEPTH} for a in _ids(i)],
        tree.nearest_plan_tag,
    ),
    _plan_check(
        "tree.todo_ancestors_with_plan_markers",
        _ids,
        tree.todo_ancestors_with_plan_markers,
    ),
    _plan_check(
        "tree.nearest_ancestor_repo_tags",
        _plain_batches,
        tree.nearest_ancestor_repo_tags,
    ),
    _plan_check(
        "tree.todos_under_rescue",
        lambda i: [
            {**a, "preland_review_key": PRELAND_REVIEW_KEY} for a in _plain_batches(i)
        ],
        tree.todos_under_rescue,
    ),
    _plan_check("tree.ancestor_ids_of", _plain_batches, tree.ancestor_ids_of),
    _plan_check(
        "queues.pending_sha_gates",
        lambda inputs: [
            {"todo_id": todo, "plan_tag": f"plan:{root}", "pending_sha": "0000000"}
            for root in dict.fromkeys(inputs.plan_ids + list(MISSING_IDS))
            for todo in list(
                dict.fromkeys(
                    inputs.plan_members + inputs.open_todos + list(MISSING_IDS)
                )
            )[:20]
        ],
        queues.pending_sha_gates,
    ),
)

CHECKS.update((c.name, c) for c in PLAN)


# ── the checks: phase 1, dispatch score ──────────────────────────────────


def _score_calls(inputs: Inputs) -> list[Call]:
    ids = dict.fromkeys(
        inputs.open_gripes
        + inputs.closed_gripes
        + inputs.open_todos
        + inputs.terminal_todos
        + list(MISSING_IDS)
    )
    return [{"ref_id": id} for id in ids]


def _old_score(conn: Connection[Any], call: Call) -> Any:
    # now() is the snapshot transaction's clock, not the savepoint's start.
    # Advance that same clock by the measured pair runtime on the new side,
    # avoiding workstation/server clock skew in the age-only explanation.
    clock = conn.execute("SELECT now()").fetchone()
    assert clock is not None
    call["_score_now"] = clock[0]
    call["_score_started"] = time.monotonic()
    return data.record_score(
        conn, score_sql=dispatch_score.score_sql(), ref_id=call["ref_id"]
    )


def _new_score(content: Content, call: Call) -> tuple[float] | None:
    elapsed = time.monotonic() - call["_score_started"]
    call["_score_read_at"] = call["_score_now"] + timedelta(seconds=elapsed)
    value = core_score.score(content, call["ref_id"], call["_score_read_at"])
    call["_score_elapsed"] = time.monotonic() - call["_score_started"]
    return None if value is None else (value,)


def _score_equal(old: Any, new: Any) -> bool:
    if old is None or new is None:
        return old is new
    return math.isclose(float(old[0]), float(new[0]), rel_tol=1e-9, abs_tol=0.0)


def _score_age_moved(
    inputs: Inputs,
    call: Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    if old is None or new is None:
        return None
    start = call["_score_now"]
    end = call["_score_read_at"]
    if not 0 <= (end - start).total_seconds() <= call["_score_elapsed"]:
        return None
    at_start = core_score.score(content, call["ref_id"], start)
    at_end = core_score.score(content, call["ref_id"], end)
    if (
        at_start is not None
        and at_end is not None
        and _score_equal(old, (at_start,))
        and _score_equal(new, (at_end,))
        and not _score_equal((at_start,), (at_end,))
    ):
        return "age moved between the two reads"
    return None


SUPERSEDES_INVERSE = (
    "a supersedes edge stored in its inverse spelling, which the old score "
    "did not count; core counts the edge whichever way it was spelled"
)
SUPERSEDES_OMITTED = "a supersedes edge whose other end the copy left out"
SUPERSEDES_COLLAPSED = "the copy collapsed duplicate supersedes edges"


def _score_cluster_left(
    inputs: Inputs,
    call: Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    """A closed gripe's factory cluster tag stayed on the old tables.

    Cluster tags were re-added on open items only, so a done or wontfix
    gripe loses the factory multiplier on core. Expected when the score
    differs by exactly that multiplier and the old tag explains it.
    """
    if old is None or new is None or old[0] is None or new[0] is None:
        return None
    id = call["ref_id"]
    if not math.isclose(
        float(old[0]), float(new[0]) * dispatch_score.FACTORY_MULT, rel_tol=1e-9
    ):
        return None
    row = read.records(content, [id]).get(id)
    if row is None or any(t in row.tags for t in dispatch_score.FACTORY_TAGS):
        return None
    rows = _old_tag_rows(conn, [id])
    closed = _closed_gripes(conn, [id])
    for tag in dispatch_score.FACTORY_TAGS:
        if any(r[1] == "OPEN" and r[2] == tag and not r[3] for r in rows):
            return _why_only_old(id, tag, rows, closed)
    return None


def _score_supersedes(
    inputs: Inputs,
    call: Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    """Explain a score whose only difference is the duplicates factor.

    The old score counted links with relation supersedes stored from the
    record. The copy canonicalized supersedes and its inverse into one
    stored type, kept one edge per pair and omitted edges to records it left
    out; core counts the record's supersedes edges however they were stored.
    """
    if old is None or new is None or old[0] in (None, 0) or new[0] is None:
        return None
    id = call["ref_id"]
    edges = diff.supersedes_edges(conn, ref_id=id)
    direct = [
        int(dst) for relation, src, dst, inverse in edges if not inverse and src == id
    ]
    reverse = [
        int(src) for relation, src, dst, inverse in edges if inverse and dst == id
    ]
    core = {e.dst for e in content.links(id, types="supersedes") if e.dst is not None}
    # The duplicates factor alone must account for the change.
    if not math.isclose(
        float(new[0]) * (1 + len(direct)), float(old[0]) * (1 + len(core)), rel_tol=1e-9
    ):
        return None
    present = set(read.records(content, sorted(set(direct) | set(reverse))))
    expected = {d for d in direct if d in present} | {
        s for s in reverse if s in present
    }
    if expected != core:
        return None
    reasons = []
    if any(s in present for s in reverse):
        reasons.append(SUPERSEDES_INVERSE)
    if any(d not in present for d in direct) or any(s not in present for s in reverse):
        reasons.append(SUPERSEDES_OMITTED)
    if len(direct) != len(set(direct)):
        reasons.append(SUPERSEDES_COLLAPSED)
    return "; ".join(reasons) or None


CHECKS["data.record_score"] = Check(
    "data.record_score",
    _score_calls,
    _old_score,
    _new_score,
    _either(_score_age_moved, _changed_on_core, _score_supersedes, _score_cluster_left),
    _score_equal,
)

# ── plan tick loader ──────────────────────────────────────────────────────


def normalize_plan(loaded: Any) -> dict[int, Any]:
    """Compare a tick model by root and node id, retaining metadata presence.

    Only job metadata the tick consumes is contractual; todo metadata is
    compared in full. Tag clocks are compared to the second, in UTC.
    """
    result: dict[int, Any] = {
        root: {"nodes": {}, "blockers": {}} for root in sorted(loaded.roots)
    }
    for id, node in sorted(loaded.nodes.items()):
        group = result.setdefault(node.root, {"nodes": {}, "blockers": {}})
        group["nodes"][id] = {
            "kind": node.kind,
            "parent": node.parent_id,
            "title": node.title,
            "status": node.status,
            "prio": node.prio,
            "depth": node.depth,
            "root": node.root,
            "created_at": node.created_at,
            "open_tags": {
                name: at.astimezone(UTC).replace(microsecond=0)
                for name, at in sorted(node.open_tags.items())
            },
            "children": sorted(node.children),
            "meta": {
                key: value
                for key, value in sorted(node.meta.items())
                if node.kind == "todo" or key in plan_tick.PLAN_JOB_META_KEYS
            },
        }
        if id in loaded.blockers:
            group["blockers"][id] = sorted(
                (b.id, b.status, b.is_ask, b.created_at, b.pending_land)
                for b in loaded.blockers[id]
            )
    return result


def _load_calls(inputs: Inputs) -> list[Call]:
    # One combined call retains the loader's nested-root containment rule.
    return [
        {
            "roots": inputs.load_candidates,
            "old_candidates": inputs.load_old_candidates,
            "core_candidates": inputs.load_core_candidates,
        }
    ]


def _load_store(conn: Connection[Any]) -> Any:
    """Reuse the comparison's read-only snapshot for every pool checkout."""
    return SimpleNamespace(pool=SimpleNamespace(connection=lambda: nullcontext(conn)))


def _load_old(conn: Connection[Any], call: Call) -> dict[int, Any]:
    with patch.object(read, "on_core", return_value=False):
        loaded = plan_tick._load(_load_store(conn), roots=call["old_candidates"])
    # The loader being compared still reads legacy job refs directly. Replace
    # those fields with the selected jobapi source on BOTH sides: frozen todo
    # placement remains old, but job.run need not have an old refs row.
    old_jobs = {id: n for id, n in loaded.nodes.items() if n.kind == "job"}
    loaded.nodes = {id: n for id, n in loaded.nodes.items() if n.kind == "todo"}
    parents = {**loaded.nodes, **old_jobs}
    ids = sorted(id for id, n in parents.items() if n.depth < 10)
    native_runs = jobapi.on_run()
    job_records: dict[int, list[int]] = {}
    for start in range(0, len(ids), BATCH):
        for run in jobapi.runs(
            conn, jobapi.Where(parent=ids[start : start + BATCH]), order="oldest"
        ):
            assert run.parent is not None
            parent = parents[run.parent]
            # Keep this projection independent of the loader's adapter: a
            # missing column-backed key there must remain a real difference.
            meta = jobapi.run_meta(run)
            for key, value in (
                (
                    "lane",
                    (run.data or {}).get("lane") if native_runs else run.share_key,
                ),
                ("error", run.error),
            ):
                if value is not None:
                    meta[key] = value
            if run.finished_at is not None:
                meta["finished_at"] = run.finished_at.isoformat()
            node = plan_tick._Node(
                run.id,
                "job",
                run.parent,
                "",
                meta,
                run.state,
                run.created_at,
                run.prio,
                parent.depth + 1,
                parent.root,
            )
            old_node = old_jobs.get(run.id)
            if old_node is not None and not native_runs:
                # With jobrows selected, preserve actual old metadata key
                # presence, including a missing finished_at or explicit null.
                node.meta = old_node.meta
                node.open_tags = old_node.open_tags
            elif run.record is not None:
                job_records.setdefault(run.record, []).append(run.id)
            loaded.nodes[run.id] = node
    if job_records:
        for tagging in read.reader(conn).tags(sorted(job_records)):
            if not tags.closed(tagging.name):
                for id in job_records[tagging.record]:
                    loaded.nodes[id].open_tags[tagging.name] = tagging.set_at
    for node in loaded.nodes.values():
        node.children = []
    for node in loaded.nodes.values():
        if node.parent_id in loaded.nodes:
            loaded.nodes[node.parent_id].children.append(node.id)
    return normalize_plan(loaded)


def _load_new(content: Content, call: Call) -> dict[int, Any]:
    # Content is already bound to this check's connection. Do not bind a
    # second reader or acquire a different snapshot inside the pool adapter.
    with (
        patch.object(read, "on_core", return_value=True),
        patch.object(read, "reader", return_value=content),
    ):
        return normalize_plan(
            plan_tick._load(
                _load_store(content._connection), roots=call["core_candidates"]
            )
        )


JOB_LEFT_OUT = "a job ref the copy left out of core, with its open tags"
ATTEMPT_STATE = "the attempt count moved to the factory.attempt state key"
CHILD_FAILED_PLAIN = "child-failed is a plain tag on core; the run is not kept"


def _load_reasons(
    inputs: Inputs,
    call: Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    """Account for every differing field; a known tag cannot hide a job red."""
    reasons: set[str] = set()
    old_nodes = {id: n for group in old.values() for id, n in group["nodes"].items()}
    new_nodes = {id: n for group in new.values() for id, n in group["nodes"].items()}
    ids = sorted(old_nodes.keys() | new_nodes.keys() | set(call["roots"]))
    rows = read.records(content, ids)
    changed = {
        id
        for id, row in rows.items()
        if any(
            t is not None and t > inputs.copied_at
            for t in (row.created_at, row.edited_at, row.retired_at)
        )
    }
    old_tags = _old_tag_rows(conn, ids)
    closed_gripes = _closed_gripes(conn, ids)
    differing_candidates = set(call["old_candidates"]) ^ set(call["core_candidates"])
    legacy_roots = {
        int(value[5:])
        for (value,) in queues.live_plan_tag_values(conn)
        if str(value).startswith("plan:") and str(value)[5:].isdigit()
    }
    for root in differing_candidates:
        if root in changed:
            reasons.add(
                "a plan, member, target or ancestor changed on core after the copy"
            )
        elif (
            root in call["old_candidates"]
            and root in legacy_roots
            and (root not in rows or not plan.is_root(rows[root]))
        ):
            reasons.add(
                "old plan tag names no ancestor core plan root (verdict, non-root or non-ancestor)"
            )
        elif (
            root in call["core_candidates"]
            and root in rows
            and plan.is_root(rows[root])
        ):
            reasons.add("the plan-root marker, added after the copy")
        else:
            return None
    absent: set[int] = set()
    for id in old_nodes.keys() ^ new_nodes.keys():
        present = old_nodes.get(id, new_nodes.get(id))
        assert present is not None
        if id in changed or present["root"] in differing_candidates:
            absent.add(id)
            continue
        if id in old_nodes:
            parent_id = present["parent"]
            seen: set[int] = set()
            while parent_id in old_nodes and parent_id not in seen:
                seen.add(parent_id)
                parent = old_nodes[parent_id]
                if parent["kind"] == "job":
                    reasons.add("the old mixed subtree traversed a job parent")
                    absent.add(id)
                    break
                parent_id = parent["parent"]
            if present["kind"] == "todo" and (
                id not in rows or rows[id].retired_at is not None
            ):
                reasons.add("a retired or missing record stops the core tree walk")
                absent.add(id)
    for id in old_nodes.keys() | new_nodes.keys():
        before, after = old_nodes.get(id), new_nodes.get(id)
        if before == after:
            continue
        if id in changed:
            reasons.add(
                "a plan, member, target or ancestor changed on core after the copy"
            )
            continue
        if before is None or after is None:
            if id in absent:
                continue
            return None
        for key in before.keys() | after.keys():
            if before.get(key) == after.get(key):
                continue
            if key == "open_tags":
                renamed = {
                    name
                    for _, name in _unnamed(
                        {(id, t) for t in before[key].keys() - after[key].keys()},
                        {(id, t) for t in after[key].keys() - before[key].keys()},
                    )
                    if before[key][name] == after[key][name + "unnamed"]
                }
                if before["kind"] == "job" and id not in rows:
                    # Old job refs were left out of core: their tags with them.
                    reasons.add(JOB_LEFT_OUT)
                    continue
                for tag in before[key].keys() | after[key].keys():
                    if before[key].get(tag) == after[key].get(tag):
                        continue
                    if tag in renamed or tag in {t + "unnamed" for t in renamed}:
                        reasons.add(UNNAMED)
                        continue
                    attempts = [t for t in after[key] if t.startswith("attempt:")]
                    if tag.startswith("attempt:") and tag in before[key]:
                        if tag in after[key]:
                            # Same count; the time is the state's, not the tag's.
                            reasons.add(ATTEMPT_STATE)
                            continue
                        if attempts:
                            return None
                    if tag.startswith("child-failed:") and (
                        (tag == plan_tick.CORE_CHILD_FAILED and tag not in before[key])
                        or (
                            tag not in after[key]
                            and plan_tick.CORE_CHILD_FAILED in after[key]
                        )
                    ):
                        if any(t.startswith("child-failed:") for t in before[key]):
                            reasons.add(CHILD_FAILED_PLAIN)
                            continue
                        return None
                    reason = (
                        _why_only_old(id, tag, old_tags, closed_gripes)
                        if tag not in after[key]
                        else _why_only_new(id, tag, old_tags)
                        if tag not in before[key]
                        else None
                    )
                    if reason is None:
                        return None
                    reasons.add(reason)
            elif key == "children" and (set(before[key]) ^ set(after[key])) <= absent:
                continue
            elif key == "status":
                reason = _several_statuses(
                    inputs, {"ref_ids": [id]}, before[key], after[key], content, conn
                )
                if reason is None:
                    return None
                reasons.add(reason)
            elif key in ("children", "root", "depth") and differing_candidates:
                if (
                    before["root"] not in differing_candidates
                    and after["root"] not in differing_candidates
                ):
                    return None
            else:
                return None
    # Blockers are independent of node metadata and must not be hidden by a
    # known OPEN-tag change. Their existing check knows expiry and state moves.
    for root in old.keys() & new.keys():
        if old[root]["blockers"] != new[root]["blockers"]:
            blocker_ids = sorted(
                old[root]["blockers"].keys() | new[root]["blockers"].keys()
            )
            reason = _BLOCKER_REASONS(
                inputs, {"ref_ids": blocker_ids}, old, new, content, conn
            )
            if reason is None:
                return None
            reasons.add(reason)
    return "; ".join(sorted(reasons)) or None


CHECKS["plan_dispatch.load"] = Check(
    "plan_dispatch.load", _load_calls, _load_old, _load_new, _load_reasons
)


def _tick_read_reasons(name: str) -> Reason:
    """Explain tick projections using the same copy reasons as other reads."""

    def expected(
        inputs: Inputs,
        call: Call,
        old: Any,
        new: Any,
        content: Content,
        conn: Connection[Any],
    ) -> str | None:
        ids = set(call.get("ref_ids", []))
        if "root_id" in call:
            ids.add(call["root_id"])
        if name == "data.live_todo_judging_job":
            ids.update(_judges(content).get(int(call["job_id"]), []))
        elif name == "data.release_test_ownership":
            ids.update(row.id for row in plan._find(content, tags=["release-pass"]))
        elif name == "tree.first_related_live_gripe":
            ids.update(int(result[0]) for result in (old, new) if result is not None)
        else:
            ids.update(int(row[0]) for result in (old, new) for row in result)
        scoped = {"ref_ids": sorted(ids)}
        reason = _changed_on_core(inputs, scoped, old, new, content, conn)
        if reason:
            return reason
        if name == "tree.first_related_live_gripe" and new is not None:
            # The old reader followed links.src_ref_id = root only.
            root, gripe = int(call["root_id"]), int(new[0])
            stored = {
                (int(s), int(d)) for s, d in diff.related_edges(conn, ref_ids=[root])
            }
            if (gripe, root) in stored and (root, gripe) not in stored:
                return RELATED_FROM_TARGET
        rows = read.records(content, sorted(ids))
        if any(
            stamp is not None and stamp > inputs.copied_at
            for row in rows.values()
            for stamp in (row.created_at, row.edited_at, row.retired_at)
        ):
            return "a todo changed on core after the copy"
        if name == "tree.tagged_todo_descendants_created_since":
            return _tags_differ(lambda value: value == call["tag_value"])(
                inputs, scoped, old, new, content, conn
            )
        if name == "activity.nightly_test_gripe_report_times":
            return _tags_differ(lambda value: value == "hold:no-autoclose")(
                inputs, scoped, old, new, content, conn
            )
        if name == "data.release_test_ownership":
            return _either(
                _several_statuses, _tags_differ(lambda t: t == "release-pass")
            )(inputs, scoped, old, new, content, conn)
        if name != "body.records_with_target_files_and_pieces":
            return None
        missing_jobs = {
            id
            for id in ids - rows.keys()
            if (identity.kind_and_retired(conn, ref_id=id) or (None,))[0] == "job"
        }
        if missing_jobs and _normal(
            [row for row in old if row[0] not in missing_jobs]
        ) == _normal(new):
            return JOB_LEFT_OUT
        old_tags = _old_tag_rows(conn, sorted(ids))
        closed = _closed_gripes(conn, sorted(ids))
        reasons = set()
        adapted = []
        for row in old:
            id, target, retry, files, pos, kind, text = row
            kept = []
            for value in retry:
                why = _why_only_old(id, value, old_tags, closed)
                if why and value.startswith("attempt:"):
                    reasons.add(why)
                else:
                    kept.append(value)
            current = rows.get(id)
            attempt = None if current is None else read.attempt(current)
            if attempt is not None:
                kept.append(f"attempt:{attempt}")
            adapted.append((id, target, kept, files, pos, kind, text))
        if reasons and _normal(adapted) == _normal(new):
            return "; ".join(sorted(reasons))

        def without_position(result: Any) -> Any:
            return _normal([tuple(row[:4]) + tuple(row[5:]) for row in result])

        if without_position(adapted) == without_position(new):
            return "the copy assigned todo pieces document positions"
        for id in ids:
            if any(
                stamp is not None and stamp > inputs.copied_at
                for piece in comments.pieces(content, id, "todo_comment", retired=True)
                for stamp in (piece.created_at, piece.edited_at, piece.retired_at)
            ):
                return "a todo comment changed on core after the copy"
        return None

    return expected


_JUDGES: dict[int, tuple[Content, dict[int, list[int]]]] = {}


def _judges(content: Content) -> dict[int, list[int]]:
    """``{job: live todos judging it}``, scanned once per Content.

    The core read scans every todo; per call that held one snapshot for
    most of an hour on production. The copied todos do not change during
    a run, so one scan serves every call and its reasons.
    """
    cached = _JUDGES.get(id(content))
    if cached is None or cached[0] is not content:
        _JUDGES.clear()
        cached = _JUDGES[id(content)] = (content, core_tick.judges_by_job(content))
    return cached[1]


#: Calls per check whose old side scans a whole table each call.
SCAN_CALLS = 120

RELEASE_TESTS_KEY = "release_test_failures"
RELEASE_TESTS_CARRIED_KEY = "release_tests_carried"
NIGHTLY_TEST_GRIPE_SQL = """
    r.meta->'filed_by'->>'principal' = 'worker:ci_watch'
    AND r.meta->'ci'->>'wf' = 'nightly'
    AND starts_with(r.meta->'ci'->>'sig', 'ci:check.yml:tests/')
    AND strpos(r.meta->'ci'->>'sig', '::') > 0
"""


TICK_READS = (
    Check(
        "tree.first_related_live_gripe",
        lambda i: [{"root_id": id} for id in dict.fromkeys(i.plan_ids + i.every())],
        _old(tree.first_related_live_gripe),
        lambda c, a: plan.first_related_live_gripe(c, a["root_id"]),
        _tick_read_reasons("tree.first_related_live_gripe"),
    ),
    Check(
        "data.open_breaker_asks",
        lambda i: [{"terminal_statuses": list(TODO_TERMINAL_STATUSES)}],
        _sorted_old(data.open_breaker_asks),
        lambda c, a: sorted(core_tick.breaker_asks(c, set(a["terminal_statuses"]))),
        _tick_read_reasons("data.open_breaker_asks"),
    ),
    Check(
        "data.release_test_ownership",
        lambda i: [
            {
                "tests_key": RELEASE_TESTS_KEY,
                "carried_key": RELEASE_TESTS_CARRIED_KEY,
            }
        ],
        _old(data.release_test_ownership),
        lambda c, a: plan.release_test_ownership(c, a["tests_key"], a["carried_key"]),
        _tick_read_reasons("data.release_test_ownership"),
    ),
    Check(
        "activity.nightly_test_gripe_report_times",
        lambda i: [
            {"root": root, "test_gripe_sql": NIGHTLY_TEST_GRIPE_SQL}
            for root in [None, *i.plan_ids[:5], *MISSING_IDS]
        ],
        _sorted_old(activity.nightly_test_gripe_report_times),
        lambda c, a: sorted(plan.nightly_test_gripe_report_times(c, a["root"])),
        _tick_read_reasons("activity.nightly_test_gripe_report_times"),
    ),
    Check(
        "body.records_with_target_files_and_pieces",
        lambda i: [
            {
                **call,
                "target_key": plan_tick._release.LAND_TARGET_KEY,
                "branch_files_key": plan_tick._templates.BRANCH_FILES_KEY,
                "body_kind": plan_tick.TODO_BODY_KIND,
                "comment_kind": plan_tick._COMMENT_KIND,
            }
            for call in _plain_batches(i)
        ],
        _old(body.records_with_target_files_and_pieces),
        lambda c, a: core_tick.overlap_inputs(
            c, a["ref_ids"], **{k: v for k, v in a.items() if k != "ref_ids"}
        ),
        _tick_read_reasons("body.records_with_target_files_and_pieces"),
    ),
    Check(
        "tree.tagged_todo_descendants_created_since",
        lambda i: [
            {
                "root_id": id,
                "since": i.copied_at,
                "tag_value": plan_tick.MINT_HOLD_TAG,
            }
            for id in dict.fromkeys(i.plan_ids + i.open_todos[:5] + list(MISSING_IDS))
        ],
        _old(tree.tagged_todo_descendants_created_since),
        lambda c, a: core_tick.tagged_descendants_created_since(
            c, a["root_id"], a["since"], a["tag_value"]
        ),
        _tick_read_reasons("tree.tagged_todo_descendants_created_since"),
    ),
    Check(
        "data.live_todo_judging_job",
        lambda i: [
            {"job_id": id}
            for id in list(dict.fromkeys(i.jobs + i.every()))[:SCAN_CALLS]
        ],
        _old(data.live_todo_judging_job),
        lambda c, a: (1,) if int(a["job_id"]) in _judges(c) else None,
        _tick_read_reasons("data.live_todo_judging_job"),
    ),
)
CHECKS.update((c.name, c) for c in TICK_READS)


BLOCKER_ADDED = "a blocked-by link added on core after the copy"
INVERSE_SPELLED = "the copy includes an inverse-spelled blocked-by edge"
TODO_CHANGED = "a todo changed on core after the copy"


def _claim_reasons(
    inputs: Inputs,
    call: Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    """Explain each differing claim row by its own neighbourhood.

    A row names an origin; its neighbourhood is the origin's ancestors, the
    gripes they are related to, the row's own ids and every blocker of
    those. A neighbour changed on core after the copy (a gripe retired or
    re-statused, a todo edited) or a blocked-by link core has and the old
    tables do not explains the row; an only-new source row whose old link
    ran from the gripe's end is the related-to direction. Anything else
    keeps the call unexpected.
    """
    old_rows = {tuple(row) for row in old or []}
    new_rows = {tuple(row) for row in new or []}
    reasons: set[str] = set()
    for row in old_rows ^ new_rows:
        origin = int(row[0])
        chain = [r.id for r in core_claim.ancestors(content, [origin]).get(origin, [])]
        chain = chain or [origin]
        related = {
            e.dst for e in content.links(chain, types="related-to") if e.dst is not None
        }
        named = {
            int(v) for v in row[1:] if isinstance(v, int) and not isinstance(v, bool)
        }
        near = set(chain) | related | named
        core_blocks = {
            (e.src, e.dst)
            for e in content.links(sorted(near), types="blocked-by")
            if e.dst is not None
        }
        near |= {dst for _, dst in core_blocks}
        scoped = {"ref_ids": sorted(near)}
        if _changed_on_core(inputs, scoped, old, new, content, conn):
            reasons.add(GRIPE_CHANGED)
            continue
        if any(
            stamp is not None and stamp > inputs.copied_at
            for r in read.records(content, sorted(near)).values()
            for stamp in (r.created_at, r.edited_at, r.retired_at)
        ):
            reasons.add(TODO_CHANGED)
            continue
        old_edges = diff.blocker_edges(conn, ref_ids=sorted(near))
        old_blocks = {(int(e[1]), int(e[2])) for e in old_edges}
        if core_blocks - old_blocks:
            reasons.add(BLOCKER_ADDED)
            continue
        spelled = {(int(e[1]), int(e[2])) for e in old_edges if e[3]}
        if core_blocks - spelled:
            # Stored as ``blocks`` on the old tables, which the old reader
            # (relation = 'blocked-by' only) never followed.
            reasons.add(INVERSE_SPELLED)
            continue
        if row in new_rows and len(row) > 1 and isinstance(row[1], int):
            stored = {
                (int(s), int(d)) for s, d in diff.related_edges(conn, ref_ids=chain)
            }
            source = int(row[1])
            if not any((c, source) in stored for c in chain) and any(
                (source, c) in stored for c in chain
            ):
                reasons.add(RELATED_FROM_TARGET)
                continue
        return None
    return "; ".join(sorted(reasons)) or None


SLICE_READS = (
    # locks.metadata has precisely data.metadata's projection and predicates.
    # Compare that read here without FOR UPDATE in the read-only snapshot;
    # this check covers its value, not writer lock behavior.
    Check("locks.metadata", _ids, _old_metadata, _fields(read.meta), _changed_on_core),
    Check(
        "data.generated_preland_reviewers",
        lambda inputs: [
            {"source_handle": f"td{id}", "preland_review_key": PRELAND_REVIEW_KEY}
            for id in [
                *list(dict.fromkeys(inputs.open_todos + inputs.terminal_todos))[
                    :SCAN_CALLS
                ],
                *MISSING_IDS,
            ]
        ],
        _sorted_old(data.generated_preland_reviewers),
        lambda content, call: core_slices.generated_preland_reviewers(content, **call),
        _tick_read_reasons("data.generated_preland_reviewers"),
    ),
    Check(
        "data.review_findings_for_build",
        lambda inputs: [
            {"review_build": build, "landed_sha": sha}
            for build, sha in [*inputs.review_builds[:SCAN_CALLS], ("0", "0" * 40)]
        ],
        lambda conn, call: sorted(
            data.review_findings_for_build(conn, **call), key=repr
        ),
        lambda content, call: sorted(
            core_slices.review_findings_for_build(content, **call), key=repr
        ),
    ),
)
CHECKS.update((check.name, check) for check in SLICE_READS)


def _claim_tree_calls(inputs: Inputs) -> list[Call]:
    return [
        {**call, "blocker_terminal_sql": BLOCKER_TERMINAL_SQL}
        for call in _plain_batches(inputs)
    ]


CLAIM_READS = (
    Check(
        "tree.origins_with_nonterminal_ancestor_blockers",
        _claim_tree_calls,
        _sorted_old(tree.origins_with_nonterminal_ancestor_blockers),
        lambda c, a: core_claim.blocked_origins(
            c, a["ref_ids"], terminal=BLOCKER_TERMINAL_STATUSES
        ),
        _claim_reasons,
    ),
    Check(
        "tree.ancestor_source_gripe_blockers",
        _claim_tree_calls,
        _old(tree.ancestor_source_gripe_blockers),
        lambda c, a: core_claim.source_gripes(
            c, a["ref_ids"], terminal=BLOCKER_TERMINAL_STATUSES
        ),
        _claim_reasons,
    ),
    Check(
        "tree.ancestor_source_todo_holds",
        lambda i: [
            {
                **call,
                "build_tag": "factory:build",
                "hold_tags": ["hold:no-dispatch", "needs-spec", "factory:skip"],
                "terminal_statuses": list(PLAN_TERMINAL_STATUSES),
                "source_todo_key": PLAN_SOURCE_TODO_KEY,
                "split_part_key": "todo_split_part",
            }
            for call in _claim_tree_calls(i)
        ],
        _old(tree.ancestor_source_todo_holds),
        lambda c, a: core_claim.source_todos(
            c,
            a["ref_ids"],
            terminal=BLOCKER_TERMINAL_STATUSES,
            **{
                k: v
                for k, v in a.items()
                if k not in {"ref_ids", "blocker_terminal_sql"}
            },
        ),
    ),
)
CHECKS.update((c.name, c) for c in CLAIM_READS)


# ── the checks: the gripe dispatch pass's candidate read ──────────────────

#: Which candidate list to read: the supported gripes, those naming another
#: repository's project, and the two release-waiver splits.
_GRIPE_QUEUE_VARIANTS: tuple[tuple[bool, bool | None], ...] = (
    (True, None),
    (False, None),
    (True, True),
    (True, False),
)


def _gripe_queue_calls(inputs: Inputs) -> list[Call]:
    return [
        {"supported": supported, "waiver": waiver}
        for supported, waiver in _GRIPE_QUEUE_VARIANTS
    ]


def _gripe_queue_rules() -> Any:
    """Rules with no release reservation and every filer trusted: the copied
    database says nothing about either, and both sides read the same."""
    from types import SimpleNamespace

    from precis.todocore import gripe_rules

    return gripe_rules.queue_rules(
        SimpleNamespace(pending_all=False, pending=set()), trust_all=True
    )


def _old_dispatchable(conn: Connection[Any], call: Call) -> list[tuple[Any, ...]]:
    from types import SimpleNamespace

    from precis.todocore import gripe_rules

    # One clock for both sides: the old SQL reads the transaction's now(),
    # and the core read is handed the same instant (the harness runs the old
    # side first).
    row = conn.execute("SELECT now()").fetchone()
    assert row is not None
    call["now"] = row[0]
    rows = gripe_rules.old_dispatchable_rows(
        conn,
        SimpleNamespace(pending_all=False, pending=set()),
        trust_all=True,
        limit=1_000_000,
        supported_projects=call["supported"],
        waiver=call["waiver"],
    )
    return [(int(r[0]), str(r[1] or ""), float(r[2]), bool(r[3])) for r in rows]


def _new_dispatchable(content: Content, call: Call) -> list[tuple[Any, ...]]:
    from precis.todocore import gripe_queue

    return [
        (p.id, p.title, p.score, p.waiver)
        for p in gripe_queue.dispatchable(
            content,
            _gripe_queue_rules(),
            limit=1_000_000,
            supported_projects=call["supported"],
            waiver=call["waiver"],
            now=call.get("now"),
        )
    ]


def _close_score(left: float, right: float) -> bool:
    return (
        math.isfinite(left)
        and math.isfinite(right)
        and (abs(left - right) <= 1e-6 * max(1.0, abs(left), abs(right)))
    )


def _same_pick(old_row: tuple[Any, ...], new_row: tuple[Any, ...]) -> bool:
    """One pick row matches: exact id, title and waiver; score within drift."""
    return (
        old_row[0] == new_row[0]
        and old_row[1] == new_row[1]
        and old_row[3] == new_row[3]
        and _close_score(float(old_row[2]), float(new_row[2]))
    )


def _same_picks(old: Any, new: Any) -> bool:
    """The same gripes in the same order, every field equal (scores within drift)."""
    return len(old) == len(new) and all(_same_pick(a, b) for a, b in zip(old, new))


def _dispatchable_reasons(
    inputs: Inputs,
    call: Call,
    old: Any,
    new: Any,
    content: Content,
    conn: Connection[Any],
) -> str | None:
    """The differences the copy explains.

    * related-to has no direction on core: a gripe the old read picked is
      held on core by a live todo reached through the gripe's own end of a
      related-to edge (the old read followed only the todo's end). The
      surviving rows must still match (or differ only by a tie reorder).
    * equal scores: the same gripes with matching fields, reordered only
      within ties.

    Any other difference (the age clock included: the copy kept each
    tagging's set time, but a copy rule that moved one is not known here)
    is unexpected and stays visible.
    """
    from precis.todocore import gripe_queue

    rules = _gripe_queue_rules()
    old_ids = {r[0] for r in old}
    new_ids = {r[0] for r in new}
    only_old = old_ids - new_ids
    only_new = new_ids - old_ids
    if only_new:
        return None
    if only_old:
        held = gripe_queue.holders(
            content,
            only_old,
            terminal_todo=rules.terminal_todo,
            factory_build_tag=rules.factory_build_tag,
            outgoing_only=True,
        )
        if set(held) != only_old:
            return None
        surviving = [r for r in old if r[0] not in only_old]
        if _same_picks(surviving, new):
            return (
                "related-to has no direction on core: "
                "a todo holds the gripe from its own end"
            )
        if _same_ids_other_order(surviving, new):
            return (
                "related-to has no direction on core: "
                "a todo holds the gripe from its own end (and ties reordered)"
            )
        return None
    if _same_ids_other_order(old, new):
        return "equal scores: order differs only among ties"
    return None


def _same_ids_other_order(old: Any, new: Any) -> bool:
    """The same gripes with matching fields, reordered only within a tie."""
    if len(old) != len(new):
        return False
    old_by_id = {r[0]: r for r in old}
    new_by_id = {r[0]: r for r in new}
    if len(old_by_id) != len(old) or len(new_by_id) != len(new):
        return False
    if old_by_id.keys() != new_by_id.keys():
        return False
    if [r[0] for r in old] == [r[0] for r in new]:
        return False
    if not all(_same_pick(old_by_id[gid], new_by_id[gid]) for gid in old_by_id):
        return False
    return all(
        a[3] == b[3] and _close_score(float(a[2]), float(b[2]))
        for a, b in zip(old, new)
        if a[0] != b[0]
    )


def _moot_calls(inputs: Inputs) -> list[Call]:
    return [{}]


def _old_moot(conn: Connection[Any], call: Call) -> list[tuple[Any, ...]]:
    from precis.todocore import gripe_rules

    row = conn.execute("SELECT now()").fetchone()
    assert row is not None
    call["now"] = row[0]
    rows = gripe_rules.old_moot_rows(conn, limit=1_000_000)
    return [(int(r[0]), str(r[1] or "")) for r in rows]


def _new_moot(content: Content, call: Call) -> list[tuple[Any, ...]]:
    from precis.todocore import gripe_queue, gripe_rules

    return list(
        gripe_queue.moot_candidates(
            content,
            _gripe_queue_rules(),
            recheck_key=gripe_rules.MOOT_RECHECK_META,
            limit=1_000_000,
            now=call.get("now"),
        )
    )


GRIPE_QUEUE = (
    Check(
        "queues.dispatchable_gripes",
        _gripe_queue_calls,
        _old_dispatchable,
        _new_dispatchable,
        _dispatchable_reasons,
        _same_picks,
    ),
    Check("queues.moot_gripes_for_recheck", _moot_calls, _old_moot, _new_moot),
)
CHECKS.update((c.name, c) for c in GRIPE_QUEUE)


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
    parser.add_argument(
        "--sample",
        type=int,
        default=500,
        help="maximum candidate roots for plan_dispatch.load",
    )
    parser.add_argument(
        "--functions-per-snapshot",
        type=int,
        default=1,
        help="open a fresh snapshot every N functions (default 1)",
    )
    parser.add_argument(
        "--snapshot-seconds",
        type=float,
        default=60.0,
        help="replace a snapshot older than this between calls (default 60)",
    )
    parser.epilog = "scripts/todorows-diff --list prints the registered checks."
    args = parser.parse_args(argv)
    if args.copied_at.utcoffset() is None:
        parser.error("Pass --copied-at with a time zone offset")
    unknown = [name for name in args.functions if name not in CHECKS]
    if unknown:
        parser.error(f"No check for {', '.join(unknown)}; --list shows them")
    if not args.functions:
        parser.error("Name the functions to check")
    if args.snapshot_seconds <= 0:
        parser.error("Pass --snapshot-seconds above 0")
    if args.functions_per_snapshot < 1:
        parser.error("Pass --functions-per-snapshot of 1 or more")
    if args.sample < 1:
        parser.error("Pass --sample of 1 or more")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    given = list(sys.argv[1:] if argv is None else argv)
    if given == ["--list"]:
        print("\n".join(CHECKS))
        return 0
    args = _arguments(given)
    conn = connect(args.database_url)
    step = args.functions_per_snapshot
    outcomes: list[Outcome] = []
    try:
        # The old tables are frozen and core's copied rows do not change, so
        # separate snapshots compare the same data; each stays short.
        begin(conn, timeout_seconds=args.timeout)
        content = Content(conn, actor=jobapi.WORKER_ACTOR)
        inputs = sample(
            content,
            copied_at=args.copied_at,
            seed=args.seed,
            conn=conn if "plan_dispatch.load" in args.functions else None,
            limit=args.sample,
        )
        for start in range(0, len(args.functions), step):
            begin(conn, timeout_seconds=args.timeout)
            for name in args.functions[start : start + step]:
                outcomes.append(
                    compare(
                        CHECKS[name],
                        conn,
                        content,
                        inputs,
                        renew=lambda: begin(conn, timeout_seconds=args.timeout),
                        snapshot_seconds=args.snapshot_seconds,
                    )
                )
    finally:
        conn.rollback()
        conn.close()
    args.report.write_text(report(outcomes, inputs, args.seed, step), encoding="utf-8")
    for o in outcomes:
        print(
            f"{o.name}: {o.calls} calls, {o.equal} equal, "
            f"{sum(o.expected.values())} expected, {o.unexpected} unexpected, {o.errors} errors"
        )
    print(f"report: {args.report}")
    return 0 if all(o.clean for o in outcomes) else 1


# ── the schedule pass (todocore.schedule) ─────────────────────────────────


def _schedule_calls(inputs: Inputs) -> list[Call]:
    return [{"limit": 1000}]


def _core_schedule() -> Any:
    from precis.todocore import schedule

    return schedule


def _old_recurring(conn: Connection[Any], call: Call) -> list[int]:
    return [
        int(row[0])
        for row in schedule_candidates.eligible_recurring_ids(conn, limit=call["limit"])
    ]


def _new_recurring(content: Content, call: Call) -> list[int]:
    rows = _core_schedule().eligible_ids(
        content,
        content._connection,
        excluded_builtin=schedule_candidates.WATCHES_BUILTIN,
        one_shot_ineligible=schedule_candidates.ONE_SHOT_INELIGIBLE_STATUSES,
        cron_ineligible=schedule_candidates.CRON_INELIGIBLE_STATUSES,
    )
    return [int(row.id) for row in rows][: call["limit"]]


def _meta_text(item: Any) -> str | None:
    """The old ``meta->>key`` of a value already read."""
    return item if item is None or isinstance(item, str) else read._jsonb_text(item)


def _old_claimed(conn: Connection[Any], call: Call) -> dict[int, tuple[Any, ...]]:
    """What ``locks.eligible_recurring_todo`` reads per eligible recurring.

    Without its row lock: the comparison snapshot is read-only. The last tick
    is the newest ``schedule:spawn`` event's time.
    """
    out: dict[int, tuple[Any, ...]] = {}
    for id in _old_recurring(conn, call):
        title = identity.title(conn, ref_id=id)
        found = data.metadata(conn, ref_id=id)
        meta = dict((found[0] if found else None) or {})
        spawned = activity.newest_event_time(
            conn, ref_id=id, source="schedule", event="spawn"
        )
        out[id] = (
            title[0] if title else None,
            meta.get("schedule"),
            _meta_text(meta.get("executor")),
            _meta_text(meta.get("job_type")),
            meta.get("params"),
            meta.get("deliver"),
            spawned,
        )
    return out


def _new_claimed(content: Content, call: Call) -> dict[int, tuple[Any, ...]]:
    """The same fields per eligible recurring, as ``schedule.claim`` reads them.

    The last tick is the ``schedule.last_fired`` watermark content migration
    0005 seeded from the old spawn events, or a core mint moved since.
    """
    out: dict[int, tuple[Any, ...]] = {}
    rows = read.records(content, _new_recurring(content, call))
    for id, row in sorted(rows.items()):
        out[id] = (
            row.title,
            read.value(row, "schedule"),
            read.text(row, "executor"),
            read.text(row, "job_type"),
            read.value(row, "params"),
            read.value(row, "deliver"),
            _core_schedule().last_fired(content, id),
        )
    return out


SCHEDULE_READS = (
    Check(
        "queues.eligible_recurring_todo_ids",
        _schedule_calls,
        _old_recurring,
        _new_recurring,
    ),
    # The last tick is compared as a time, not as the tick it leads to: two
    # monthly histories a week-bounded next tick cannot tell apart still differ.
    Check(
        "locks.eligible_recurring_todo",
        _schedule_calls,
        _old_claimed,
        _new_claimed,
    ),
)
CHECKS.update((c.name, c) for c in SCHEDULE_READS)


# ── the minter's class and hold reads (p18b-todo-minter) ──────────────────
#
# The core minter classifies a todo from ``read.meta`` (data joined with the
# state keys the copy moved, ``llm_tier`` among them) and its tag names, and
# holds it on the hold names. This compares that answer with the same rule
# applied to the old metadata column and OPEN tag values.


def _minter_calls(inputs: Inputs) -> list[Call]:
    """Sampled todo ids only: the class is a todo's."""
    ids = dict.fromkeys(inputs.open_todos + inputs.terminal_todos)
    return [{"ref_id": id} for id in ids]


def _minter_old(conn: Connection[Any], call: Call) -> tuple[Any, ...] | None:
    from precis.todocore import minter as core_minter

    row = data.metadata(conn, ref_id=call["ref_id"])
    if row is None:
        return None
    meta = dict(row[0]) if isinstance(row[0], dict) else {}
    names = [
        str(value)
        for _, value in old_tags.open_tags_of(
            conn, rt_ref_id_visibility_sql="TRUE", ref_ids=[call["ref_id"]]
        )
    ]
    return (
        core_minter.class_of(meta, names, ZERO_LLM_EXECUTORS),
        core_minter.held_by(names),
    )


def _minter_new(content: Content, call: Call) -> tuple[Any, ...] | None:
    from precis.todocore import minter as core_minter

    row = read.one(content, call["ref_id"])
    if row is None or row.type != "todo":
        return None
    return (
        core_minter.parent_class(row, ZERO_LLM_EXECUTORS),
        core_minter.held(row),
    )


CHECKS["minter.class_and_hold"] = Check(
    "minter.class_and_hold", _minter_calls, _minter_old, _minter_new, _changed_on_core
)
