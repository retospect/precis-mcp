"""Plans are todo subtrees, owned by the nearest ``plan-root`` at or above.

``members`` replaces ``tree.live_plan_nodes`` and ``live_todos_with_plan_tag``;
``ask`` replaces ``tree.live_plan_ask``; ``targets_and_builds`` replaces
``tree.live_plan_targets_and_builds``. ``live_roots`` replaces
``queues.live_plan_tag_values``: callers should take root ids, not tag values.
``metadata_candidates`` replaces ``queues.plan_metadata_candidates``.
``plan_root`` replaces ``tree.nearest_plan_tag``. ``ancestor_markers``,
``repo_tags``, ``under_rescue`` and ``ancestors`` replace respectively
``tree.todo_ancestors_with_plan_markers``, ``nearest_ancestor_repo_tags``,
``todos_under_rescue`` and ``ancestor_ids_of``.

Tree returns ids, not records, and deduplicates overlapping starts. Rebuild
each chain from Record.parent after one batched walk and get. Continue walks
in 64-hop windows rather than silently truncating unbounded old SQL. Core
stops at retired/unreadable/version records; old plain walks crossed them.
Each tree call refuses more than 10,000 records. Continued walks retain that
limit across windows and expose their size to the comparison report.

``subtree`` serves the plan tick rather than plan membership: todo-only
descent, a ten-edge limit matching the old mixed todo/job SQL, and no cut
at nested roots. The tick attaches runs separately through jobapi. Other
child kinds stop this walk; ``members`` deliberately has different rules.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Any

from mcp_dispatch_pg import Content, Record

from precis.todocore import comments, read, status, tags

ROOT_TAG = "plan-root"
METADATA_KEYS = ("gate", "loop", "generate", "auto_close")
_SUBTREE_SIZES: ContextVar[list[int] | None] = ContextVar(
    "plan_subtree_sizes", default=None
)


@contextmanager
def measure_subtrees() -> Iterator[list[int]]:
    """Collect complete pre-cut subtree sizes during one comparison call."""
    sizes: list[int] = []
    token = _SUBTREE_SIZES.set(sizes)
    try:
        yield sizes
    finally:
        _SUBTREE_SIZES.reset(token)


def _find(content: Content, **filters: Any) -> Iterator[Record]:
    offset = 0
    while True:
        rows = content.find(types="todo", limit=1000, offset=offset, **filters)
        assert isinstance(rows, list)
        yield from rows
        if len(rows) < 1000:
            return
        offset += 1000


def _walk(
    content: Content,
    ids: Sequence[int],
    *,
    down: bool = False,
    depth: int | None = None,
    through: str | None = None,
) -> dict[int, Record]:
    if not ids:
        return {}
    rows: dict[int, Record] = {}
    frontier = list(ids)
    remaining = depth
    while frontier:
        window = 64 if remaining is None else min(64, max(1, remaining))
        if through is not None:
            # A kind barrier must bind each frontier, not merely the final
            # results; otherwise unrelated descendants can exhaust the cap.
            window = 1
        hops = content.tree(frontier, down=down, depth=window)
        fresh = read.records(content, [h.id for h in hops])
        if through is not None:
            fresh = {id: row for id, row in fresh.items() if row.type == through}
        rows.update(fresh)
        if len(rows) > 10_000:
            raise ValueError("Tree exceeds 10,000 records; narrow the tree walk")
        if remaining is not None:
            remaining -= window
            if remaining <= 0:
                break
        boundary = [
            h.id
            for h in hops
            if h.depth == window and (through is None or h.id in fresh)
        ]
        if down:
            # Include boundary starts again to discover their children.
            frontier = boundary
        else:
            frontier = list(
                dict.fromkeys(
                    parent
                    for id in boundary
                    if id in fresh
                    and (parent := fresh[id].parent) is not None
                    and parent not in rows
                )
            )
        if not boundary:
            break
    return rows


def ancestors(
    content: Content, ids: Iterable[int], *, depth: int | None = None
) -> dict[int, list[Record]]:
    """Self then ancestors per start; no cap unless supplied, batched by window."""
    asked = list(dict.fromkeys(ids))
    rows = _walk(content, asked, depth=depth)
    result: dict[int, list[Record]] = {}
    for id in asked:
        chain: list[Record] = []
        seen: set[int] = set()
        current: int | None = id
        while current in rows and current not in seen:
            row = rows[current]
            seen.add(current)
            chain.append(row)
            if depth is not None and len(chain) > depth:
                break
            current = row.parent
        result[id] = chain
    return result


def is_root(row: Record) -> bool:
    return row.type == "todo" and ROOT_TAG in row.tags and row.retired_at is None


def plan_roots(content: Content, ids: Iterable[int]) -> dict[int, int | None]:
    """Nearest root per id, one upward tree call for all starts per 64-hop window."""
    return {
        id: next((r.id for r in chain if is_root(r)), None)
        for id, chain in ancestors(content, ids).items()
    }


def plan_root(content: Content, id: int) -> int | None:
    return plan_roots(content, [id])[id]


def members(
    content: Content, root: int, *, observe: Callable[[int], None] | None = None
) -> list[Record]:
    """Live todos of root, including itself, excluding every nested root's subtree.

    Observe the full walked subtree size, before cutting nested plans. Old
    membership SQL had no depth cap and excluded retired result rows.
    """
    start = read.one(content, root)
    if start is None or not is_root(start):
        return []
    rows = _walk(content, [root], down=True)
    measured = _SUBTREE_SIZES.get()
    if measured is not None:
        measured.append(len(rows))
    if observe is not None:
        observe(len(rows))
    if root not in rows or not is_root(rows[root]):
        return []
    owned = {root}
    pending = set(rows) - {root}
    while pending:
        ready = {id for id in pending if rows[id].parent not in pending}
        if not ready:
            break
        for id in ready:
            if rows[id].parent in owned and not is_root(rows[id]):
                owned.add(id)
        pending -= ready
    return [rows[id] for id in sorted(owned) if rows[id].type == "todo"]


def live_roots(content: Content) -> list[int]:
    """Live root ids, paged; replaces plan tag values, callers should take ids."""
    return sorted(r.id for r in _find(content, tags=[ROOT_TAG]))


def root_candidates(content: Content) -> list[tuple[Any, ...]]:
    """Live root markers and plan metadata, including terminal roots."""
    return [
        (row.id, read.meta(row), status.status_or_open(row), is_root(row))
        for row in _find(content)
        if is_root(row) or any(key in read.meta(row) for key in METADATA_KEYS)
    ]


def release_test_ownership(
    content: Content, tests_key: str, carried_key: str
) -> list[tuple[Any, ...]]:
    """Release pass reservations and receipts, including closed passes."""
    return [
        (
            read.value(row, "release"),
            read.value(row, tests_key),
            read.value(row, carried_key),
            status.status(row),
        )
        for row in sorted(_find(content, tags=["release-pass"]), key=lambda row: row.id)
        if isinstance(read.value(row, "release"), dict)
        and read.value(row, "release").get("rN") is not None
    ]


def nightly_test_gripe_report_times(
    content: Content, root: int | None
) -> list[tuple[int, str, datetime]]:
    """Nightly test reports, scoped to a plan's sole live gripe/todo source."""
    source: int | None = None
    if root is not None:
        targets = [
            edge.dst
            for edge in content.links([root], types="related-to")
            if edge.dst is not None
        ]
        live = [
            row
            for row in read.records(content, targets).values()
            if row.retired_at is None and row.type in {"todo", "gripe"}
        ]
        if len(live) != 1 or live[0].type != "gripe":
            return []
        source = live[0].id
    rows = []
    offset = 0
    while True:
        page = content.find(types="gripe", limit=1000, offset=offset)
        assert isinstance(page, list)
        rows.extend(page)
        if len(page) < 1000:
            break
        offset += 1000
    found: list[tuple[int, str, datetime]] = []
    for row in rows:
        if source is not None and row.id != source:
            continue
        ci = read.value(row, "ci")
        filed_by = read.value(row, "filed_by")
        if not isinstance(ci, dict) or not isinstance(filed_by, dict):
            continue
        sig = ci.get("sig")
        if (
            filed_by.get("principal") != "worker:ci_watch"
            or ci.get("wf") != "nightly"
            or not isinstance(sig, str)
            or not sig.startswith("ci:check.yml:tests/")
            or "::" not in sig
            or "hold:no-autoclose" in row.tags
        ):
            continue
        seen = [
            piece.created_at
            for piece in comments.pieces(content, row.id, "gripe_comment")
            if (piece.text or "").startswith("seen again:")
        ]
        found.append((row.id, sig, max([row.created_at, *seen])))
    return found


def first_related_live_gripe(content: Content, root: int) -> tuple[int] | None:
    """The lowest live gripe id related from this plan root."""
    targets = [
        edge.dst
        for edge in content.links([root], types="related-to")
        if edge.dst is not None
    ]
    id = min(
        (
            row.id
            for row in read.records(content, targets).values()
            if row.type == "gripe" and row.retired_at is None
        ),
        default=None,
    )
    return (id,) if id is not None else None


def descendants_with_root_status(
    content: Content, root_ids: Iterable[int]
) -> list[tuple[int, int, str]]:
    """Todo descendants per root, including nested roots, through 25 edges."""
    found: list[tuple[int, int, str]] = []
    for root in root_ids:
        rows = _walk(content, [root], down=True, depth=25, through="todo")
        found.extend(
            (row.id, root, status.status_or_open(row))
            for row in rows.values()
            if row.id != root and row.type == "todo"
        )
    return sorted(found, key=lambda item: item[0])


def subtree(content: Content, root: int) -> list[tuple[Record, int]]:
    """The tick's todo subtree, including nested roots, through ten edges.

    The port brief drops the old viewer ``secret_fence``: the reader is
    worker-bound without a viewer. Content still enforces readable/live
    tree records. Filter paths, not just results, so a gripe stops descent.
    """
    start = read.one(content, root)
    if start is None or start.type != "todo" or start.retired_at is not None:
        return []
    rows = _walk(content, [root], down=True, depth=10, through="todo")
    measured = _SUBTREE_SIZES.get()
    if measured is not None:
        measured.append(len(rows))
    children: dict[int | None, list[Record]] = {}
    for row in rows.values():
        children.setdefault(row.parent, []).append(row)
    start = rows.get(root)
    if start is None or start.type != "todo":
        return []
    found: dict[int, tuple[Record, int]] = {root: (start, 0)}
    frontier = [start]
    for depth in range(1, 11):
        following = []
        for parent in frontier:
            for child in children.get(parent.id, []):
                if child.type == "todo" and child.id not in found:
                    found[child.id] = (child, depth)
                    following.append(child)
        frontier = following
        if not frontier:
            break
    return sorted(found.values(), key=lambda item: (item[1], item[0].id))


def metadata_candidates(
    content: Content, *, outside: Collection[str]
) -> list[tuple[int, dict[str, Any]]]:
    """Live todos outside ``outside`` statuses with any plan metadata key.

    The old reader listed every live todo with such a key; its caller, the
    tick's root candidates, keeps only the nonterminal ones, so this reads the
    open set (todos without a terminal STATUS, a few pages) instead of every
    todo. A key counts even with a JSON null value. None of these keys moved
    to state (read.STATE_KEYS); core's ``where`` tests declared values by
    containment, not key presence, so the keys are tested here.
    """
    without = [f"STATUS:{s}" for s in sorted(outside)]
    return sorted(
        (r.id, read.meta(r))
        for r in _find(content, without=without)
        if any(k in read.meta(r) for k in METADATA_KEYS)
    )


def ask(rows: Iterable[Record], terminal: Collection[str]) -> bool:
    """Object ask or OPEN ask-user% (including ask-userfoo), nonterminal."""
    return any(
        status.status_or_open(r) not in terminal
        and (
            isinstance(read.value(r, "ask"), dict)
            or any(t.startswith("ask-user") for t in tags.open_names(r))
        )
        for r in rows
    )


def targets_and_builds(
    content: Content,
    *,
    build_ops: Sequence[str],
    build_task_class: str,
    terminal_todo_statuses: Collection[str],
    source_todo_key: str,
    terminal_statuses: Collection[str],
    membership: Mapping[int, Sequence[Record]] | None = None,
) -> list[tuple[Any, ...]]:
    """Root, related gripe/todo arrays, nullable sorted build array.

    Target liveness is deliberately unfiltered, as in the old JOIN. Content
    hides missing link ends and follows replacements. membership supplies
    old membership only for the diff's counterfactual comparison.
    """
    roots = live_roots(content) if membership is None else sorted(membership)
    root_rows = read.live(content, roots, types=["todo"])
    edges = content.links(roots, types="related-to") if roots else []
    targets = read.records(content, [e.dst for e in edges if e.dst is not None])
    out: list[tuple[Any, ...]] = []
    for id, root in sorted(root_rows.items()):
        if status.status_or_open(root) in terminal_statuses:
            continue
        found = [targets[e.dst] for e in edges if e.src == id and e.dst in targets]
        gripes = sorted({r.id for r in found if r.type == "gripe"})
        todos = sorted(
            {
                r.id
                for r in found
                if r.type == "todo" and read.text(root, source_todo_key) == str(r.id)
            }
        )
        if not gripes and not todos:
            continue
        rows = members(content, id) if membership is None else membership[id]
        builds = []
        for row in rows:
            op = read.value(row, "op")
            kind = op.get("type") if isinstance(op, dict) else None
            if kind is None:
                kind = read.text(row, "op")
            task = read.text(row, "task_class")
            if (
                kind in build_ops
                and (build_task_class if task is None else task) == build_task_class
                and status.status_or_open(row) not in terminal_todo_statuses
            ):
                builds.append(row.id)
        out.append((id, gripes, todos, sorted(builds) or None))
    return out


def ancestor_markers(content: Content, id: int) -> list[tuple[Any, ...]]:
    """Todo-only live chain, capped at 25 edges, farthest first as old SQL."""
    chain = []
    for row in ancestors(content, [id], depth=25)[id]:
        if row.type != "todo":
            break
        chain.append((row.id, read.meta(row), status.status(row), is_root(row)))
    return list(reversed(chain))


def chain(content: Content, id: int) -> list[Record]:
    """``id`` then every structural ancestor, retired records included.

    Unlike :func:`ancestors` and :func:`ancestor_markers` (the tick's live
    walk: Content's tree stops at a retired record), this reads the whole
    parent chain one record at a time, whatever its liveness or kind, until
    a record with no parent, a missing one or a cycle. Retiring a record
    leaves its children in place and restoring it reconnects them, so a
    decision about where a record may be placed must see past it. Readers:
    the todo door's placement (content.placement: the plan refusal through
    :func:`chain_markers` and the depth guard); the tick reads
    :func:`ancestor_markers`.
    """
    rows: list[Record] = []
    seen: set[int] = set()
    current: int | None = id
    while current is not None and current not in seen:
        row = read.one(content, current)
        if row is None:
            break
        rows.append(row)
        seen.add(current)
        if len(rows) > 10_000:
            raise ValueError("Ancestor chain exceeds 10,000 records")
        current = row.parent
    return rows


def chain_markers(rows: Sequence[Record]) -> list[tuple[Any, ...]]:
    """:func:`ancestor_markers` rows for a :func:`chain`, farthest first.

    Every todo on the chain, retired or not, reports its markers: the
    ``plan-root`` tag counts whatever the record's liveness, because a
    retired root can be restored.
    """
    return [
        (row.id, read.meta(row), status.status(row), ROOT_TAG in row.tags)
        for row in reversed(rows)
        if row.type == "todo"
    ]


def repo_tags(content: Content, ids: Iterable[int]) -> list[tuple[int, str]]:
    """Nearest live todo's repo tags; other kinds traversed, 25-edge old cap."""
    out: list[tuple[int, str]] = []
    for id, chain in ancestors(content, ids, depth=25).items():
        for row in chain:
            names = [t for t in tags.open_names(row) if t.startswith("repo:")]
            if row.type == "todo" and names:
                out.extend((id, t) for t in names)
                break
    return sorted(out)


def _rescued(row: Record) -> bool:
    return row.type == "todo" and any(
        t.startswith(("rescue:", "child-failed:")) or t == "child-failed"
        for t in tags.open_names(row)
    )


def _rescued_todos(content: Content) -> list[Record]:
    """Live todos carrying a rescue tag, found by tag name, not by scanning.

    On core an old ``rescue:<x>`` value is the name ``rescue:<x>`` in
    namespace ``rescue``; the copy cut ``child-failed:<run>``, and core writes
    the plain ``child-failed``. The names in use come from one count per
    namespace.
    """
    names: set[str] = set()
    for namespace in ("rescue", "child-failed"):
        counted = content.find(types="todo", count=namespace)
        assert isinstance(counted, dict)
        # A namespace count is keyed by the part after the colon.
        names.update(f"{namespace}:{value}" for value in counted)
    names.add("child-failed")
    found: dict[int, Record] = {}
    for name in sorted(names):
        for row in _find(content, tags=[name]):
            found[row.id] = row
    return [found[id] for id in sorted(found) if _rescued(found[id])]


def under_rescue(content: Content, ids: Iterable[int], key: str) -> list[tuple[int]]:
    """Self/ancestor rescue (25 edges), or live preland reviewer of self/parent."""
    asked = list(dict.fromkeys(ids))
    chains = ancestors(content, asked, depth=25)
    held = {id for id, chain in chains.items() if any(_rescued(r) for r in chain)}
    reviewers = [r for r in _rescued_todos(content) if read.value(r, key) is True]
    origins = read.records(content, asked)
    for id, row in origins.items():
        sources = {f"td{id}"}
        if row.parent is not None:
            sources.add(f"td{row.parent}")
        if any(
            isinstance(g := read.value(rv, "generate"), dict)
            and g.get("role") == "reviewer"
            and g.get("from") in sources
            for rv in reviewers
        ):
            held.add(id)
    return [(id,) for id in sorted(held)]
