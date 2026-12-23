"""Parity checks used when copying stored todo and gripe records."""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psycopg
from mcp_dispatch_pg import Content
from psycopg import Connection, sql

from precis.errors import PrecisError
from precis.todocore import plan, tags
from precis.todocore import status as core_status
from precis.todorows import (
    diff,
    status,
)
from precis.utils.db import with_tcp_keepalive

GRIPE_TERMINAL = ("STATUS:done", "STATUS:wontfix")
MISSING_IDS = (0, 2**62)
BATCH = 200
EXAMPLES = 5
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


def _ids(inputs: Inputs) -> list[Call]:
    return [{"ref_id": id} for id in inputs.every()]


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


BLOCKER_TERMINAL_STATUSES = ("abandoned", "auto-timeout", "done", "won't-do", "wontfix")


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


def _call_ids_any(call: Call) -> list[int]:
    for key in ("ref_ids", "parts"):
        if key in call:
            return list(call[key])
    return [int(call["ref_id"])]
