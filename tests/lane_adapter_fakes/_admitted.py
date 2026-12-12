"""The launcher this repo's tests hand the lane adapter kit.

The kit starts no process itself (``precis.lane_adapters.testing``); every
session it drives, the fake program included, runs here, inside an
admission hold (``precis.workers.admission.hold``), as every launch in this
repo does. The underscore keeps the fake registry from reading it as an
adapter.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from precis.workers import admission

#: A fake session: one short Python process.
FOOTPRINT_CPU_MILLI = 100
FOOTPRINT_MEM_MB = 64


def admitted_run(
    argv: Sequence[str],
    env: Mapping[str, str],
    cwd: Path,
    timeout: float,
    *,
    stdin: bytes | None = None,
) -> tuple[int, bytes, bytes]:
    """Run ``argv`` admitted and bounded; raises on timeout."""
    footprint = admission.Footprint(
        cpu_milli=FOOTPRINT_CPU_MILLI, mem_mb=FOOTPRINT_MEM_MB, wall_s=timeout
    )
    holder = f"lane-kit:{os.getpid()}"
    # No store: the tests run unheld, as admission does for a store-less caller.
    with admission.hold(None, admission.local_host(), footprint, holder):
        proc = subprocess.run(
            list(argv),
            cwd=cwd,
            env=dict(env),
            input=stdin,
            stdin=None if stdin is not None else subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    return proc.returncode, proc.stdout, proc.stderr
