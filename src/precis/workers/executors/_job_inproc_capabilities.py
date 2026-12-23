"""Process capability inventory behind the ``job_inproc`` claim gate.

The executor caches each process’s capabilities and provides the registry.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from precis.workers.job_types import JobTypeSpec

# Same logger as the executor, so record names and log routing are unchanged.
log = logging.getLogger("precis.workers.executors.job_inproc")


def probe_missing() -> frozenset[str]:
    """A sibling worker can have a different PATH on the same host."""
    from precis.workers import capability_probe

    probes = {
        "git": capability_probe._probe_git,
        "uv_bin": capability_probe._probe_uv_bin,
    }
    return frozenset(token for token, probe in probes.items() if probe() == 0)


def excluded_job_types(
    missing: frozenset[str],
    names: Iterable[str],
    lookup: Callable[[str], JobTypeSpec | None],
) -> frozenset[str]:
    """Return the job types whose fixed requirements include a missing one.

    Only static requirements count here. Hooks that
    depend on parameters are evaluated per run at admission. A declaration
    that raises excludes its type and logs only the error class.
    """
    out: set[str] = set()
    for name in names:
        try:
            spec = lookup(name)
            if spec is None:
                continue
            needs = set(spec.requires)
        except Exception as error:
            log.warning(
                "job_inproc: invalid capability declaration for %r",
                name,
                exc_info=(
                    RuntimeError,
                    RuntimeError(type(error).__name__),
                    error.__traceback__,
                ),
            )
            out.add(name)
            continue
        if needs & missing:
            out.add(name)
    if out:
        log.info(
            "job_inproc: no %s on this process; leaving %s queued for a capable one",
            sorted(missing),
            sorted(out),
        )
    return frozenset(out)
