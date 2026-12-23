"""Report the installed host and its local configuration without opening a store."""

from __future__ import annotations

import argparse
import json


def add_parser(sub: argparse._SubParsersAction) -> None:
    """Register the read-only installation summary."""
    sub.add_parser(
        "status",
        help="Inspect this installation and its worker assignment offline.",
        description="Show local configuration as JSON. Use doctor for live checks.",
    )


def run(args: argparse.Namespace) -> None:
    """Describe the configured process, never implying that it is running."""
    from precis import __version__, jobapi
    from precis.content import core_kinds
    from precis.utils.hostname import host_name
    from precis.workers import services

    try:
        assignment = services.selected()
        if assignment is not None:
            services.validate(assignment.passes, assignment)
        status = {
            "host": host_name(),
            "version": __version__,
            "content": sorted(core_kinds()),
            "job_run": jobapi.on_run(),
            "worker": assignment.describe() if assignment is not None else None,
        }
    except ValueError as exc:
        import sys

        print(f"status: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    print(json.dumps(status, sort_keys=True))
