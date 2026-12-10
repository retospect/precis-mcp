"""Core gripe-repair run kit: one gripe-fix chain on core, one root, watched.

Database subcommands take ``--database-url``; nothing here reads a URL,
token or host from the environment or names one. The database must have
``precis.write_check = on`` (the disposable copy) unless ``--production``
is given. ``mint`` and ``tick`` also need ``PRECIS_CORE_KINDS`` to include
todo and gripe; ``tick`` and ``queue`` need ``PRECIS_JOB_RUN=1``.

Runbook (one root R, cap 1):

1. Before: ``counts --out before.json``, and on the database check
   ``SELECT module, version FROM core.migration WHERE module = 'job'``
   reaches the newest file in ``src/precis/jobrun/migrations/``
   (``precis migrate --dry-run`` lists pending ones without applying).
2. ``mint --gripe G`` prints ``td<R>``: ``mint_gripe_fix_direct`` plus the
   dispatch comment on the gripe, exactly as ``gripe_dispatch`` mints. It
   refuses while the gripe has an unlanded chain: close that one first.
   ``close --root OLD --reason TEXT [--dry-run]`` closes an old chain's open
   nodes, then its root, won't-do with one comment on the root, and lists
   live runs left on it; ``cancel --root OLD [--dry-run]`` cancels those.
3. ``queue --root R`` lists live job runs outside R's tree; it exits 1
   while any exist. Cancel or hold them first: the builder worker claims
   from the whole queue, not from R.
4. ``tick --root R`` runs ``plan_dispatch.run_pass(roots=[R])`` in this
   process every ``--every`` seconds (the ``plan_dispatch`` job does the
   same with ``params.roots``). Do not run the worker's ``plan_tick`` pass:
   it ticks every plan on the database. While the factory stop is on
   (``precis.workers.factory_stop``) the tick refuses unless
   ``--during-stop`` is passed: one plain ``refusing: ...`` line on stdout,
   exit 3 (``STOPPED_EXIT``). The stop turns automatic work off, and a
   tick then is an operator's explicit act, announced on its first line.
5. One builder host runs the claim side, from an image or checkout at the
   commit under test::

     precis worker --only job_ssh_node --only heartbeat --batch-size 1

   with the database URL, ``PRECIS_CORE_KINDS=memory,todo,gripe``,
   ``PRECIS_JOB_RUN=1`` and the slice env of the slices playbook
   (``PRECIS_SLICE_ROOT``, ``PRECIS_SLICE_REPOS``, the CLI binaries and the
   slice token dir). The wake runner starts as a thread of any long-running
   worker; ``--once`` runs it as a pass instead. The count cap is the
   shape: one root whose chain is serial (each node blocked by the one
   before), ``queue`` empty of anything else, and ``--batch-size 1``.
   ``claim.executor_cap.ssh_node`` (``app_state``, ``executors._common``)
   is the host cap if one is wanted; its reserved slots
   (``claim.reserve.ssh_node``) count inside it.
6. Scratch remote. The builder never pushes to GitHub: it pushes
   ``refs/factory/build/...`` to the local hub inside the slice root's git
   dir. The lander pushes to ``PRECIS_FACTORY_ORIGIN_URL``, which must be a
   ``https://github.com/...`` URL. Point it at a scratch name and add an
   ``url.<local bare repo>.insteadOf=<that name>`` rule to the builder
   user's git config, plus a rule that sends every other github.com URL
   nowhere; ``scripts/rehearsal/world.py`` does exactly this.
7. ``sha-in-prod`` passes only when the landed sha is ``head`` or in
   ``landed`` of the ``release.prod_head`` app setting (database only, no
   env), or GitHub's compare says it is an ancestor. Nothing deploys in a
   rehearsal, so the chain parks at that gate and validate never runs.
   That is the designed end; writing the setting by hand would test a
   stub, not the gate.
8. Spend: each build job is minted with ``params.budget_usd`` and the lane
   enforces it (``--max-budget-usd`` for claude, the watch for devin).
   ``PRECIS_DAILY_COST_CEILING`` and ``PRECIS_MAX_TODO_USD`` gate the
   planner only; no setting caps factory spend per day.
9. Stop rule: ``counts --out after.json`` then ``compare before.json
   after.json`` exits 1 when an old table moved; worker logs and ``tick``
   output piped to ``scan`` exit 1 on a stop line (``STOP_PATTERNS``);
   ``failed --root R`` exits 1 while a run on R's tree ended failed or
   timed out (the worker logs no line for a failed job).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import psycopg

from precis.content import core_kinds
from precis.todorows import diff
from precis.utils.db import with_tcp_keepalive

#: The old content tables the stop rule watches: frozen since the copy, so
#: any change means something still writes the old layout.
OLD_TABLES = ("refs", "chunks", "ref_tags", "links")

#: Log lines that stop the run. Each is (name, pattern); a line matching
#: any pattern is printed with its name.
STOP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("fix commit", re.compile(r"\bFIX\b")),
    ("revert", re.compile(r"\bREVERT\b")),
    ("land failure", re.compile(r"land_slice\b.*\b(failed|red|refused)\b", re.I)),
    ("unexpected difference", re.compile(r"\b[1-9][0-9]* unexpected\b")),
    (
        "core refusal",
        re.compile(r"\bERROR\b.*(refus|not on core yet|no core contract)", re.I),
    ),
    # Tick output: a failed build writes no worker log line, only its run
    # row and what the next pass prints. An ask holds the node until a
    # human answers; a free re-queue or hold is a failure the retry count
    # does not see.
    ("ask", re.compile(r"\basks=[1-9]")),
    ("free requeue", re.compile(r"re-queued after .*not an attempt")),
    ("free hold", re.compile(r"free failure x\d+")),
)

REQUIRED_CORE_KINDS = frozenset({"todo", "gripe"})

#: The executor the builder worker's ``job_ssh_node`` pass claims for; a
#: live run of it outside R's tree would run beside R.
CLAIMED_EXECUTOR = "ssh_node"


def _connect(url: str) -> psycopg.Connection[Any]:
    return psycopg.connect(
        with_tcp_keepalive(url), autocommit=False, connect_timeout=10
    )


def require_target(connection: psycopg.Connection[Any], *, production: bool) -> None:
    """Refuse a database that is neither the enabled disposable one nor
    explicitly named production."""
    if production:
        return
    row = connection.execute(
        "SELECT current_setting('precis.write_check', true)"
    ).fetchone()
    if row is None or row[0] != "on":
        raise SystemExit(
            "refusing: precis.write_check is not on. Rehearse only on the "
            "disposable database, or pass --production for the real run."
        )


def require_core() -> None:
    """The mint must write core todos and read the core gripe."""
    missing = REQUIRED_CORE_KINDS - core_kinds()
    if missing:
        raise SystemExit(
            "refusing: PRECIS_CORE_KINDS must include "
            f"{', '.join(sorted(missing))} (e.g. memory,todo,gripe)"
        )


def require_job_run() -> None:
    """The run is on ``job.run``: the tick mints there, the worker claims there."""
    from precis import jobapi

    if not jobapi.on_run():
        raise SystemExit("refusing: PRECIS_JOB_RUN must be 1")


def _store(url: str, *, production: bool) -> Any:
    from precis.store import Store
    from precis.store.pool import create_pool

    with _connect(url) as connection:
        require_target(connection, production=production)
        connection.rollback()
    return Store(create_pool(url, min_size=0, timeout=10.0), dsn=url)


def tree(store: Any, root: int) -> set[int]:
    """Every node id the scoped tick loads for ``root``."""
    from precis.workers.job_types import plan_dispatch

    return set(plan_dispatch._load(store, roots=[root]).nodes)


def strays(store: Any, root: int) -> list[str]:
    """Live ``ssh_node`` runs outside ``root``'s tree, one line each.

    A factory run names its node as ``parent``; ``record`` is the run's own
    job thing, NULL for a tick mint. The kit matches runs by ``parent``.
    """
    from precis import jobapi
    from precis.jobrun import LIVE, Where

    ids = tree(store, root)
    with store.pool.connection() as connection:
        live = jobapi.runs(
            connection, Where(executor=CLAIMED_EXECUTOR, states=LIVE), order="oldest"
        )
    return [
        f"run {r.id} {r.job_type} {r.state} parent {r.parent}"
        for r in live
        if r.parent not in ids
    ]


def failed(store: Any, root: int) -> list[str]:
    """Failed or timed-out runs on ``root``'s tree, one line each.

    The worker logs nothing when a job fails; the run row holds the error.
    """
    from precis import jobapi
    from precis.jobrun import Where

    ids = sorted(tree(store, root) | {root})
    with store.pool.connection() as connection:
        ended = jobapi.runs(
            connection,
            Where(parent=ids, states=("failed", "timed-out")),
            order="oldest",
        )
    return [
        f"run {r.id} {r.job_type} {r.state} parent {r.parent}: "
        f"{' '.join((r.error or '').split())[:200]}"
        for r in ended
    ]


def open_nodes(store: Any, root: int) -> list[tuple[int, str]]:
    """``(id, status)`` of every non-terminal todo under ``root``, root last.

    Refuses an id that is not a todo or has a parent: only a chain root is
    closed whole.
    """
    from precis.todo import TERMINAL_TODO_STATUSES
    from precis.todocore import plan as todocore_plan
    from precis.todocore import read as todocore_read
    from precis.todocore import status as todocore_status

    with store.pool.connection() as connection:
        content = todocore_read.reader(connection)
        head = todocore_read.one(content, root)
        if head is None or head.type != "todo" or head.parent is not None:
            raise SystemExit(f"refusing: td{root} is not a live todo root")
        rows = todocore_plan.subtree(content, root)
    found = [
        (int(row.id), todocore_status.status(row) or "open") for row, _depth in rows
    ]
    live = [(id, s) for id, s in found if s not in TERMINAL_TODO_STATUSES]
    return sorted(live, key=lambda node: node[0] == root)


def live_runs(store: Any, ids: Iterable[int]) -> list[Any]:
    """Live ``job.run`` rows whose parent is one of ``ids``."""
    from precis import jobapi
    from precis.jobrun import LIVE, Where

    wanted = sorted(set(ids))
    if not wanted:
        return []
    with store.pool.connection() as connection:
        return list(
            jobapi.runs(connection, Where(parent=wanted, states=LIVE), order="oldest")
        )


def close(store: Any, root: int, reason: str, *, dry_run: bool) -> list[str]:
    """Close every open node under ``root`` won't-do, then ``root``.

    One comment carrying ``reason`` goes on the root first. Each status is
    set under the record's lock through ``todocore.write.put_status``, as
    the tick closes nodes. Returns one line per node, then one per live run
    left on the chain's nodes (closing a todo does not stop its job).
    """
    from precis.todocore import read as todocore_read
    from precis.todocore import write as todocore_write

    nodes = open_nodes(store, root)
    lines = [f"td{id} {status} -> won't-do" for id, status in nodes]
    if not dry_run and nodes:
        with store.pool.connection() as connection:
            content = todocore_read.reader(connection)
            with connection.transaction():
                todocore_write.append_comment(
                    content, root, f"core-gripe-run close: {reason}"
                )
            for id, _status in nodes:
                with connection.transaction():
                    content.lock([id], wait=True)
                    todocore_write.put_status(
                        content, id, "won't-do", connection=connection
                    )
    # The whole tree, not only the nodes just closed: a land parented on a
    # build already done at the pre-land hold is still live.
    runs = tree_runs(store, root)
    lines += [f"live run {r.id} {r.job_type} {r.state} parent {r.parent}" for r in runs]
    return lines


def tree_runs(store: Any, root: int) -> list[Any]:
    """Live runs parented on any node of ``root``'s subtree, ``root``
    included, whatever the node's status."""
    from precis.todocore import plan as todocore_plan
    from precis.todocore import read as todocore_read

    with store.pool.connection() as connection:
        rows = todocore_plan.subtree(todocore_read.reader(connection), root)
    return live_runs(store, [int(row.id) for row, _ in rows] + [root])


def cancel(store: Any, root: int, *, dry_run: bool) -> list[str]:
    """Cancel every live run on ``root``'s tree, as the job door does.

    ``state_runs.cancel`` cancels unheld work outright and asks a running
    holder to stop; the returned state says which.
    """
    from precis.workers import state_runs

    runs = tree_runs(store, root)
    lines = []
    for r in runs:
        if dry_run:
            lines.append(f"run {r.id} {r.job_type} {r.state} parent {r.parent}")
            continue
        with store.pool.connection() as connection:
            state = state_runs.cancel(connection, r.id)
        lines.append(f"run {r.id} {r.job_type} {r.state} -> {state}")
    return lines


#: Exit code of a ``tick`` the factory stop refused (``queue`` and
#: ``failed`` use 1 for their findings).
STOPPED_EXIT = 3


class FactoryStopped(Exception):
    """The factory stop refused a tick without ``--during-stop``; the
    message is one plain line."""


def tick(store: Any, root: int, *, during_stop: bool = False) -> str:
    """One ``plan_dispatch`` pass scoped to ``root``, as the job runs it:
    the summary line, then its notes (holds, free re-queues), which
    ``scan`` reads.

    While the factory stop is on (:func:`precis.workers.factory_stop.state`)
    the tick is an operator's explicit act: it raises :class:`FactoryStopped`
    unless ``during_stop``, and with it the output's first line says the
    stop is on. Each pass reads the stop, so a stop set mid-loop halts an
    unflagged ``--every`` loop.
    """
    from precis.workers import factory_stop
    from precis.workers.job_types import plan_dispatch

    stop = factory_stop.state(store)
    if stop.on and not during_stop:
        line = (
            f"refusing: {stop.describe()}. The stop turns automatic work off; "
            f"ticking td{root} now is an explicit act: pass --during-stop."
        )
        raise FactoryStopped(" ".join(line.split()))
    res = plan_dispatch.run_pass(store, roots=[root])
    out = str(res.render())
    if stop.on:
        announce = f"{stop.describe()}; ticking td{root} anyway (--during-stop)"
        out = f"{' '.join(announce.split())}\n{out}"
    return out


def mint(url: str, gripe_id: int, *, production: bool) -> int:
    """Mint ``gripe-fix-direct`` for one gripe as ``gripe_dispatch`` does.

    The chain comment on the gripe follows, as the dispatch pass writes it.
    Returns the chain root id. Like the dispatch pass, it refuses a gripe
    that already has an unlanded chain (``open_build_roots``): the
    template itself mints a second chain beside it.
    """
    from precis.plans.templates import mint_gripe_fix_direct
    from precis.workers import gripe_dispatch

    require_core()
    store = _store(url, production=production)
    try:
        existing = gripe_dispatch.open_build_roots(store, [gripe_id]).get(gripe_id)
        if existing:
            roots = ", ".join(f"td{r}" for r in existing)
            raise SystemExit(
                f"refusing: gr{gripe_id} already has an unlanded chain ({roots}). "
                "Close its root and open nodes won't-do first."
            )
        chain = mint_gripe_fix_direct(store, gripe_id=gripe_id)
        gripe_dispatch._comment(store, gripe_id, chain.root_id)
    finally:
        store.pool.close()
    return int(chain.root_id)


def counts(url: str) -> dict[str, int]:
    """Row counts of the old content tables, read in one snapshot."""
    with _connect(url) as connection:
        connection.read_only = True
        row = diff.old_table_counts(connection)
        connection.rollback()
    assert row is not None
    return {table: int(n) for table, n in zip(OLD_TABLES, row, strict=True)}


def compare(before: dict[str, int], after: dict[str, int]) -> list[str]:
    """One line per old table whose count moved; empty when none did."""
    return [
        f"{table}: {before.get(table)} -> {after.get(table)}"
        for table in OLD_TABLES
        if before.get(table) != after.get(table)
    ]


def scan(lines: Iterable[str]) -> list[str]:
    """Every log line matching a stop pattern, prefixed with its name."""
    hits = []
    for line in lines:
        for name, pattern in STOP_PATTERNS:
            if pattern.search(line):
                hits.append(f"STOP {name}: {line.rstrip()}")
                break
    return hits


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="scripts/core-gripe-run", description=__doc__.split("\n", 1)[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def target(name: str, text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text)
        sub.add_argument("--database-url", required=True)
        sub.add_argument(
            "--production",
            action="store_true",
            help="allow a database without precis.write_check = on (the real run)",
        )
        return sub

    target("mint", "mint gripe-fix-direct for one gripe").add_argument(
        "--gripe", type=int, required=True
    )
    target("queue", "list live ssh_node runs outside the root's tree").add_argument(
        "--root", type=int, required=True
    )
    target("failed", "list failed runs on the root's tree").add_argument(
        "--root", type=int, required=True
    )
    t = target("tick", "run plan_dispatch passes scoped to one root")
    t.add_argument("--root", type=int, required=True)
    t.add_argument("--every", type=float, default=30.0)
    t.add_argument("--once", action="store_true")
    t.add_argument(
        "--during-stop",
        action="store_true",
        help="tick even while the factory stop is on (an explicit operator act)",
    )
    c = target("close", "close a chain root and its open nodes won't-do")
    c.add_argument("--root", type=int, required=True)
    c.add_argument("--reason", required=True)
    c.add_argument("--dry-run", action="store_true")
    x = target("cancel", "cancel the live job runs on a chain's nodes")
    x.add_argument("--root", type=int, required=True)
    x.add_argument("--dry-run", action="store_true")
    target("counts", "snapshot the old table counts as JSON").add_argument(
        "--out", type=Path, required=True
    )
    d = commands.add_parser("compare", help="compare two count snapshots")
    d.add_argument("before", type=Path)
    d.add_argument("after", type=Path)
    commands.add_parser("scan", help="print stop-rule lines from a log on stdin")
    return parser.parse_args(argv)


def _run_scoped(args: argparse.Namespace) -> int:
    require_core()
    require_job_run()
    store = _store(args.database_url, production=args.production)
    try:
        if args.command == "queue":
            lines = strays(store, args.root)
            print(
                "\n".join(lines) if lines else "no live ssh_node runs outside the tree"
            )
            return 1 if lines else 0
        if args.command == "failed":
            lines = failed(store, args.root)
            print("\n".join(lines) if lines else "no failed runs on the tree")
            return 1 if lines else 0
        if args.command in ("close", "cancel"):
            if args.command == "close":
                lines = close(store, args.root, args.reason, dry_run=args.dry_run)
            else:
                lines = cancel(store, args.root, dry_run=args.dry_run)
            prefix = "would: " if args.dry_run else ""
            print("\n".join(prefix + ln for ln in lines) if lines else "nothing to do")
            return 0
        while True:
            try:
                out = tick(store, args.root, during_stop=args.during_stop)
            except FactoryStopped as stopped:
                print(stopped, flush=True)
                return STOPPED_EXIT
            print(out, flush=True)
            if args.once:
                return 0
            time.sleep(args.every)
    finally:
        store.pool.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = _arguments(argv)
    if args.command == "mint":
        print(f"td{mint(args.database_url, args.gripe, production=args.production)}")
        return 0
    if args.command in ("queue", "failed", "tick", "close", "cancel"):
        return _run_scoped(args)
    if args.command == "counts":
        with _connect(args.database_url) as connection:
            require_target(connection, production=args.production)
            connection.rollback()
        snapshot = counts(args.database_url)
        args.out.write_text(
            json.dumps(snapshot, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(json.dumps(snapshot, sort_keys=True))
        return 0
    if args.command == "compare":
        moved = compare(
            json.loads(args.before.read_text(encoding="utf-8")),
            json.loads(args.after.read_text(encoding="utf-8")),
        )
        print("\n".join(moved) if moved else "old tables unchanged")
        return 1 if moved else 0
    hits = scan(sys.stdin)
    print("\n".join(hits) if hits else "no stop lines")
    return 1 if hits else 0
