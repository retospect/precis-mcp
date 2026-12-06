"""``precis port check|run|status`` — stopped-service record copy."""

from __future__ import annotations

import argparse

from precis.cli._common import resolve_dsn
from precis.port.runner import PortError, Runner


def add_parser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Register the copy command without opening a database."""
    parser = sub.add_parser("port", help="Copy the stopped 9.0 database into core.")
    commands = parser.add_subparsers(dest="port_command", required=True)
    for name in ("check", "run", "status"):
        command = commands.add_parser(name)
        command.add_argument(
            "--database-url", default=None, help="Override PRECIS_DATABASE_URL."
        )
        if name in ("check", "run"):
            command.add_argument(
                "--ignore-role",
                action="append",
                default=[],
                metavar="ROLE",
                help="Do not count sessions of this database role as another "
                "session (a read-only monitor). Repeatable.",
            )
        if name == "run":
            command.add_argument(
                "--step",
                type=int,
                help="Run only this numbered step after its prerequisites.",
            )
    return parser


def run(args: argparse.Namespace) -> None:
    """Print copy progress or refuse with an operator next step."""
    address = resolve_dsn(args.database_url)
    try:
        runner = Runner(ignore_roles=getattr(args, "ignore_role", ()))
        if args.port_command == "check":
            runner.check(address)
            print("port: preconditions passed; nothing changed")
        elif args.port_command == "run":
            applied = runner.run(address, step=args.step)
            for status in applied:
                print(
                    f"port: finished {status.step:02d} {status.name}; rows written {status.rows_written}"
                )
            if not applied:
                print("port: nothing to apply")
        else:
            for status in runner.status(address):
                state = (
                    f"finished {status.finished.isoformat()}"
                    if status.finished
                    else "pending"
                )
                print(
                    f"{status.step:02d} {status.name}: {state}; rows={status.rows_written}; sha256={status.checksum}"
                )
    except PortError as error:
        raise SystemExit(f"port: {error}") from error
