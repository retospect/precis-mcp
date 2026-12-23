"""``precis flow``: start or resume a step chain on a todo.

``start`` queues the first step of a template for a todo, from a base
commit. ``resume`` reads the chain's state from the todo's last blocked
comment and queues the step owed, or the step named with ``--step``; the
first step starts over from the base commit and keeps only the todo.
A todo has one live step at a time; a second start is refused.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from typing import Any


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "flow",
        help="Start or resume a step chain on a todo.",
        description=(
            "Queue one step of a template for a todo. start needs --base; "
            "resume reads the state from the todo's last blocked comment."
        ),
    )
    p.add_argument("action", choices=("start", "resume"))
    p.add_argument("todo", help="The todo, as td<number> or the number.")
    p.add_argument("--base", help="Base commit for coding or standalone review.")
    p.add_argument("--candidate", help="Exact commit for standalone review.")
    p.add_argument(
        "--producer-vendor", help="Vendor family to exclude from standalone review."
    )
    p.add_argument(
        "--test-path", dest="test_paths", action="append", help="Review test path."
    )
    p.add_argument("--paper", help="An extracted paper handle for paper_read.")
    p.add_argument("--simulation", help="Installed simulation for sim.")
    p.add_argument("--step", help="resume: queue this step, not the one owed.")
    p.add_argument("--flow", default="coding", help="The template (default coding).")
    p.add_argument("--database-url", default=None, help="Override PRECIS_DATABASE_URL.")


def _state(conn: Any, td: int) -> dict[str, Any]:
    """The state of the todo's last blocked comment."""
    from precis.flow import rules
    from precis.todocore import comments
    from precis.todocore import read as todo_read

    pieces = comments.pieces(todo_read.reader(conn), td, "todo_comment")
    for piece in reversed(pieces):
        try:
            return rules.read_state(piece.text or "")
        except ValueError:
            continue
    raise ValueError(f"td{td} has no blocked comment with a chain state")


def _queue(conn: Any, args: argparse.Namespace, td: int) -> tuple[int, str]:
    from precis.flow import engine, rules
    from precis.flow.coding import TEMPLATES
    from precis.todocore import read as todo_read
    from precis.todocore import write as todo_write

    now = datetime.now(UTC).isoformat()
    if args.action == "start":
        from precis.flow import workflow
        from precis.flow.execution import _commit

        options = {
            k: v
            for k, v in vars(args).items()
            if k
            in {
                "base",
                "producer_vendor",
                "candidate",
                "test_paths",
                "paper",
                "simulation",
            }
            and v
        }
        if args.flow in {"coding", "code_review"}:
            _commit(args.base)
        if args.flow == "code_review":
            _commit(args.candidate)
        if args.flow == "memory_garden":
            from precis.flow import garden

            options["notes"] = garden.candidates(conn)
            if not options["notes"]:
                raise ValueError("No garden candidates")
        return workflow.start(conn, td, args.flow, **options), "100"
    else:
        state = _state(conn, td)
        steps = TEMPLATES[state["flow"]]
        label = args.step or state["step"]
        chain = rules.Chain.from_state(td, state, now)
        if label == next(iter(steps)):
            chain = rules.start(td, state["flow"], state["base"], now)
        todo_write.put_status(todo_read.reader(conn), td, "open", connection=conn)
    if label not in steps:
        raise ValueError(f"the template has no step {label}")
    return engine.start(conn, chain, label, steps[label].runner.job_type), label


def run(args: argparse.Namespace) -> None:
    from precis.config import load_config
    from precis.store import Store

    td = int(str(args.todo).removeprefix("td"))
    dsn = args.database_url or load_config().database_url
    if not dsn:
        print("precis flow: no database URL is configured", file=sys.stderr)
        raise SystemExit(2)
    store = Store.connect(dsn)
    try:
        with store.tx() as conn:
            run_id, label = _queue(conn, args, td)
    except (ValueError, KeyError) as exc:
        print(f"precis flow: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    print(f"run {run_id}: step {label} on td{td}")
