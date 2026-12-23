"""Thin CLI over the same gated job writer and result view as MCP."""

from __future__ import annotations

import argparse
import json
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from precis.store import Store


def add_parser(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser(
        "llm-task", help="Submit a short prompt or inspect cluster inference."
    )
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser(
        "workers", help="List worker heartbeats and current model offers."
    )
    submit = actions.add_parser("submit", help="Read one prompt from standard input.")
    submit.add_argument("todo", help="Parent todo handle, e.g. td123.")
    submit.add_argument("--host", help="Restrict this run to one offering worker.")
    submit.add_argument("--max-tokens", type=int, help="Output budget, at most 1024.")
    submit.add_argument("--key", help="Reuse an outstanding request with this key.")
    get = actions.add_parser("get", help="Read a job and its result.")
    get.add_argument("job", help="Job handle, e.g. jo456.")


def _workers(store: Store) -> list[dict[str, Any]]:
    from dataclasses import asdict

    from precis.workers.fleet import snapshot

    with store.pool.connection() as conn:
        return [
            {**asdict(w), "status": w.status, "offered": w.offered}
            for w in snapshot(conn)
        ]


def run(args: argparse.Namespace) -> None:
    from precis import jobapi
    from precis.runtime import build_runtime
    from precis.workers.llm_task import MAX_PROMPT

    if not jobapi.on_run():
        raise SystemExit("llm-task needs PRECIS_JOB_RUN=1 on a copied database")
    runtime = build_runtime(boot_writes=False)
    if runtime.store is None:
        raise SystemExit("llm-task needs PRECIS_DATABASE_URL")
    try:
        if args.action == "get":
            verb = "get"
            request = dict(kind="job", id=args.job, view="result")
        else:
            workers = _workers(runtime.store)
            if args.action == "workers":
                print(json.dumps(workers, indent=2))
                return
            if not any(
                w["offered"] and (not args.host or w["host"] == args.host)
                for w in workers
            ):
                raise SystemExit("No eligible worker. Check precis llm-task workers.")
            params: dict[str, Any] = {"prompt": sys.stdin.read(MAX_PROMPT + 1)}
            if args.host:
                params["target_node"] = args.host
            if args.max_tokens is not None:
                params["max_tokens"] = args.max_tokens
            verb = "put"
            request = dict(
                kind="job",
                job_type="llm_task",
                parent_id=args.todo.removeprefix("td"),
                params=params,
            )
            if args.key:
                request["idem_key"] = (
                    f"llm_task:{args.todo.removeprefix('td')}:{args.key}"
                )
        body, failed = runtime.dispatch_with_status(verb, request)
        if failed:
            raise SystemExit(body)
        print(body)
    finally:
        runtime.store.close()
