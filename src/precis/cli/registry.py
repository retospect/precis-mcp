"""Command registry — which module owns each ``precis`` subcommand.

The dispatcher in :mod:`precis.cli.main` reads this table instead of
importing every subcommand module up front. A subcommand's module is
imported only when that subcommand is invoked (or its ``--help`` is
asked for), so an optional dependency of one subcommand cannot take
down ``precis serve`` or any other command. That outage happened once:
``tenacity`` sat behind the ``[paper]`` extra, a host without it failed
importing an unrelated subcommand, ``serve`` exited 1 and every node's
embedder died.

Each :class:`Command` carries its one-line ``help`` as a string so the
top-level ``precis --help`` lists every command without importing any
of them. ``tests/test_cli_lazy.py`` asserts each string still equals the
``help=`` the owning module passes to ``add_parser``, so the two cannot
drift apart silently.

Core commands are read from :data:`COMMANDS` directly, never through
install metadata: a long-lived container with stale entry points must
still be able to run ``serve``. Other distributions add commands
through the ``precis.cli`` entry-point group; each entry point resolves
to a sequence of :class:`Command`. A core name always wins a collision.

Adding a core subcommand: one :class:`Command` row here, plus the
module's ``add_parser(sub)`` and ``run(args)``. The row's ``help`` string
must equal that module's ``help=`` BYTE-IDENTICALLY —
``tests/test_cli_lazy.py::test_registry_help_matches_owning_module``
diffs the two (gr514197: the failure only surfaces at the pytest gate).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from importlib.metadata import entry_points

log = logging.getLogger(__name__)

#: Entry-point group through which a plugin distribution adds subcommands.
CLI_PLUGIN_GROUP = "precis.cli"


@dataclass(frozen=True)
class Command:
    """One ``precis`` subcommand, resolvable without importing its module.

    ``register`` names the module function that adds the real subparser;
    a module whose registrar adds several commands (the ``jobs`` modules)
    is registered once however many of its commands are selected.
    ``run`` names the function the dispatcher calls with the parsed args.
    ``trust`` is the trust origin (migration 0214) the dispatcher runs a
    command under when it writes refs of a converted kind outside the verb
    path; ``None`` runs it without a trust context.
    """

    name: str
    module: str
    help: str | None
    register: str = "add_parser"
    run: str = "run"
    trust: str | None = None


def _c(name: str, module: str, help: str | None, **kw: str) -> Command:
    """One row; ``help`` must byte-match the owning module's ``help=``
    (test_registry_help_matches_owning_module)."""
    return Command(name, f"precis.cli.{module}", help, **kw)


#: The bootstrap parser in precis.cli.main owns the serve command.
COMMANDS: tuple[Command, ...] = (
    _c(
        "load",
        "load",
        "One view: vendor quota windows, local inference and host load.",
    ),
    _c(
        "status",
        "status",
        "Inspect this installation and its worker assignment offline.",
    ),
    _c("worker", "worker", "Run the worker services assigned to this machine."),
    _c("llm-task", "llm_task", "Submit a short prompt or inspect cluster inference."),
    _c(
        "service",
        "service",
        "Live worker run control (service_config): prio / model / clear.",
    ),
    _c(
        "serve-embeddings",
        "serve_embeddings",
        "Run the HTTP embedding service (server side of the remote embedder).",
    ),
    _c("derive", "derive", "Compute queued Content vectors, keywords and summaries."),
    _c(
        "doctor",
        "doctor",
        "Verify a precis install (read-only; non-zero exit on failure).",
    ),
    _c("migrate", "migrate", "Apply pending DB migrations."),
    _c("flow", "flow", "Start or resume a step chain on a todo."),
    _c("port", "port", "Copy the stopped 9.0 database into core."),
)

RESERVED = frozenset({"serve"})


def commands() -> tuple[Command, ...]:
    """Core commands, then every plugin's, in entry-point name order.

    A plugin entry point that fails to load, or does not resolve to a
    sequence of :class:`Command`, is skipped with a warning — one broken
    plugin must not take the CLI down.
    """
    out = list(COMMANDS)
    taken = {c.name for c in COMMANDS} | RESERVED
    for ep in sorted(entry_points(group=CLI_PLUGIN_GROUP), key=lambda e: e.name):
        try:
            loaded = ep.load()
        except Exception as exc:
            log.warning("precis.cli plugin %r failed to load: %s", ep.name, exc)
            continue
        if not isinstance(loaded, Sequence) or not all(
            isinstance(c, Command) for c in loaded
        ):
            log.warning(
                "precis.cli plugin %r is not a sequence of Command; skipped", ep.name
            )
            continue
        for cmd in loaded:
            if cmd.name in taken:
                log.warning(
                    "precis.cli plugin %r: command %r already taken; skipped",
                    ep.name,
                    cmd.name,
                )
                continue
            taken.add(cmd.name)
            out.append(cmd)
    return tuple(out)
