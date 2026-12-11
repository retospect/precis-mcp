"""Top-level CLI entry point and dispatcher.

Hosts :func:`main` (the ``precis`` console script entry point) and
:func:`_build_parser` (the argparse tree). Each subcommand's parser
registration and implementation live in a sibling module, named by a
row in :mod:`precis.cli.registry`. Only the invoked subcommand's module
is imported; the rest appear in ``--help`` from their registry rows, so
one subcommand's missing optional dependency cannot break another.
``serve`` and the ``jobs`` group are built here.
"""

from __future__ import annotations

import argparse
import importlib
import logging
import os
import sys
from types import ModuleType
from typing import cast

from precis.cli.registry import JOB_COMMANDS, Command, commands
from precis.utils.log_scrub import install_log_scrub
from precis.utils.utc_logging import force_utc_timestamps

log = logging.getLogger(__name__)


def main() -> None:
    """``precis`` console-script entry point.

    Parses argv, configures root logging, and dispatches to the
    owning subcommand module. ``serve`` is special-cased inline
    because it's the only subcommand with no arguments of its own
    and no database touch.
    """
    argv = sys.argv[1:]
    args = _build_parser(_command_path(argv)).parse_args(argv)

    force_utc_timestamps()
    install_log_scrub()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    if args.cmd == "serve":
        if args.profile is not None:
            # precis.server registers its tools when it is imported
            os.environ["PRECIS_MCP_PROFILE"] = args.profile
        from precis.server import main as serve

        serve(
            transport=args.transport,
            host=args.host,
            port=args.port,
            token=args.token,
            fd=args.fd,
            migrate=args.migrate,
            uds=args.uds,
            read_only=args.read_only,
        )
        return

    if args.cmd == "jobs":
        _call(_select(JOB_COMMANDS, args.job), args)
        return

    declare_operator_source(args.cmd)
    _call(_select(commands(), args.cmd), args)


#: The commands a person at the host runs to act on the store by hand.
OPERATOR_COMMANDS = frozenset({"tools", "eval", "repl"})


def declare_operator_source(command: str) -> None:
    """Declare the command line as this process's source for an operator
    command (gr8888386).

    Owner authority is a positive match on a declared source
    (``precis.principal.holds_owner_authority``); nothing is the owner by
    leaving it unset. A source already declared (a worker's, fleet-wave's,
    prod-precis's job) is kept.
    """
    if command in OPERATOR_COMMANDS:
        os.environ.setdefault("PRECIS_SOURCE", "cli")


# ---------------------------------------------------------------------------
# Argparse construction
# ---------------------------------------------------------------------------


def _build_parser(path: tuple[str, ...] | None = None) -> argparse.ArgumentParser:
    """Build the top-level argparse tree.

    ``path`` is the command (and, under ``jobs``, the job) being invoked,
    from :func:`_command_path`: only its module is imported and given its
    real subparser; every other command is a help-only stub. ``()``
    imports nothing, which is what bare ``precis --help`` needs. ``None``
    builds every real subparser — tests use it to parse any command line.
    """
    parser = argparse.ArgumentParser(
        prog="precis",
        description="precis-mcp v2 - paper, document, state, and tool access.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve_parser = sub.add_parser(
        "serve", help="Run the MCP server (stdio by default)."
    )
    serve_parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default="stdio",
        help="stdio (default, every existing caller) | sse | streamable-http "
        "(network transports need --token or PRECIS_MCP_TOKEN unless "
        "PRECIS_MCP_CREDENTIAL_CLASSES leaves out `install` — used by "
        "the sandbox_run precis_access:read per-run callback).",
    )
    serve_parser.add_argument(
        "--host", default="127.0.0.1", help="Bind host for a network transport."
    )
    serve_parser.add_argument(
        "--port", type=int, default=8765, help="Bind port for a network transport."
    )
    serve_parser.add_argument(
        "--token",
        default=None,
        help="Install bearer token for a network transport (or set "
        "PRECIS_MCP_TOKEN); required unless PRECIS_MCP_CREDENTIAL_CLASSES "
        "leaves out `install`. Ignored on stdio.",
    )
    serve_parser.add_argument(
        "--fd",
        type=int,
        default=None,
        help="Serve a network transport on this already-listening inherited "
        "socket instead of binding --host/--port (set by precis.mcp_supervisor).",
    )
    serve_parser.add_argument(
        "--uds",
        default=None,
        help="Serve a network transport on this unix socket path instead of "
        "--host/--port (the sandbox_run read MCP's bind-mounted socket).",
    )
    serve_parser.add_argument(
        "--read-only",
        action="store_true",
        help="Serve only the read verbs (get/search/more); every write verb "
        "is removed before the transport starts.",
    )
    serve_parser.add_argument(
        "--profile",
        choices=("typed", "command", "dispatch"),
        default=None,
        help="Tool surface to serve (sets PRECIS_MCP_PROFILE): typed = the "
        "seven verbs, command = one precis tool, dispatch = get/search/"
        "create/destroy with <kind>/<action> paths. Default: the "
        "environment's value, else dispatch.",
    )
    serve_parser.add_argument(
        "--migrate",
        action="store_true",
        help="Apply pending DB migrations at startup instead of refusing "
        "when the schema is behind (same as PRECIS_AUTO_MIGRATE=1).",
    )
    _add_commands(sub, commands(), path[0] if path else None, full=path is None)

    if path is None or path[:1] == ("jobs",):
        jobs = sub.add_parser("jobs", help=_JOBS_HELP)
        jobs_sub = jobs.add_subparsers(dest="job", required=True)
        selected = path[1] if path is not None and len(path) > 1 else None
        _add_commands(jobs_sub, JOB_COMMANDS, selected, full=path is None)
    else:
        sub.add_parser("jobs", help=_JOBS_HELP, add_help=False)

    return parser


_JOBS_HELP = "Run a one-shot maintenance job."


def _command_path(argv: list[str]) -> tuple[str, ...]:
    """The subcommand names in ``argv`` that pick which modules to import.

    Neither the top-level parser nor ``jobs`` takes an option of its own
    besides ``-h``, so the first positional token is the command and,
    under ``jobs``, the second is the job.
    """
    words = [a for a in argv if not a.startswith("-")]
    return tuple(words[:2]) if words[:1] == ["jobs"] else tuple(words[:1])


def _add_commands(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
    cmds: tuple[Command, ...],
    selected: str | None,
    *,
    full: bool,
) -> None:
    """Register ``cmds`` on ``sub``: real parsers for the selected module, stubs for the rest.

    A stub carries the name and one-line help only, which is all
    ``--help`` one level up renders, so listing a command never imports
    it. Every command of the selected command's module gets its real
    parser, since one registrar can add several (``jobs ingest``).
    """
    real = {c.module for c in cmds if full or c.name == selected}
    registered: set[tuple[str, str]] = set()
    for c in cmds:
        if c.module not in real:
            if c.help is None:
                sub.add_parser(c.name, add_help=False)
            else:
                sub.add_parser(c.name, help=c.help, add_help=False)
            continue
        if (c.module, c.register) not in registered:
            registered.add((c.module, c.register))
            getattr(_load(c), c.register)(sub)


def _load(cmd: Command) -> ModuleType:
    """Import ``cmd``'s module, or exit naming the dependency it lacks."""
    try:
        return importlib.import_module(cmd.module)
    except ImportError as exc:
        missing = getattr(exc, "name", None)
        why = f"missing dependency {missing!r}" if missing else str(exc)
        print(
            f"precis {cmd.name}: unavailable — importing {cmd.module} failed: {why}",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc


def _select(cmds: tuple[Command, ...], name: str) -> Command:
    for c in cmds:
        if c.name == name:
            return c
    print(f"precis: unknown subcommand {name!r}", file=sys.stderr)
    raise SystemExit(2)


def _call(cmd: Command, args: argparse.Namespace) -> None:
    """Run ``cmd``; its module is already imported by the parser build.
    A command with a ``trust`` origin runs as that converted producer."""
    run = getattr(_load(cmd), cmd.run)
    try:
        if cmd.trust is None:
            run(args)
            return
        from precis.store.revision_context import (
            TRUST_ORIGINS,
            TrustOrigin,
            trust_producer,
        )

        if cmd.trust not in TRUST_ORIGINS:
            raise ValueError(f"precis {cmd.name}: unknown trust origin {cmd.trust!r}")
        origin = cast(TrustOrigin, cmd.trust)
        with trust_producer(origin, actor_type="operator", actor=f"cli:{cmd.name}"):
            run(args)
    except ImportError as exc:
        _missing_extra_refusal(cmd, exc)


#: Import name -> the ``[project.optional-dependencies]`` extra that ships
#: it. Consulted when a subcommand's ``run()`` dies on a deferred-import
#: ``ModuleNotFoundError`` — the parser-load ``ImportError`` path
#: (:func:`_load`) already refuses by name, but a paper command's lazy
#: ``from precis.ingest.* import …`` inside ``run()`` used to surface a raw
#: traceback in a tree synced without ``[paper]`` (gr503047). Only
#: unambiguous mappings are listed — a dep shared by two extras, or one not
#: in the table (a core dep means a broken venv, and a precis.* name means a
#: code bug), keeps its traceback.
_EXTRA_FOR_MODULE: dict[str, str] = {
    "marker": "paper",
    "fitz": "paper",
    "pymupdf": "paper",
    "rapidfuzz": "paper",
    "fonttools": "paper",
    "sentence_transformers": "embed",
    "fastapi": "web",
    "uvicorn": "web",
    "jinja2": "web",
    "multipart": "web",
    "markdown_it": "web",
    "discord": "asa",
    "slack_bolt": "asa-slack",
    "slack_sdk": "asa-slack",
    "kokoro_onnx": "tts",
    "soundfile": "tts",
    "mace": "dft-ml",
    "torch_dftd": "dft-ml",
    "autocatpath": "catalyst",
    "agox": "struct-search",
    "OCP": "cad-step",
    "PIL": "guide",
    "mendeleev": "estimate",
    "tblite": "estimate",
    "RNA": "chain",
    "mp_api": "pourbaix",
}


def _missing_extra_refusal(cmd: Command, exc: ImportError) -> None:
    """Refuse a command whose deferred import named a known optional extra.

    Re-raises ``exc`` unchanged when the missing module maps to no extra —
    a ``precis.*`` or stdlib name is a code bug that deserves its
    traceback, not an install hint.
    """
    missing = getattr(exc, "name", None) or ""
    extra = _EXTRA_FOR_MODULE.get(missing.split(".")[0])
    if extra is None:
        raise exc
    print(
        f"precis {cmd.name}: unavailable — missing dependency {missing!r} "
        f"(the [{extra}] extra). Next: uv sync --extra {extra}",
        file=sys.stderr,
    )
    raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
