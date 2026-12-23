"""Optional resource limits for spawned job children (containers + bare
subprocesses).

CPU pinning and weighting are advisory (`container_limit_flags`), so is the
container user (`container_user_flags`) — read env at call time so
``monkeypatch.setenv`` works in tests. On the scheduler side of a dispatch
the values are rendered by ansible out of ``worker_limits``/``precis_lane_memory``
(``deploy/roles/hardening/``) and land in the worker unit's ``EnvironmentFile``.
Operators pick the values by host shape — same policy knob the cgroup slices
or cgroup-only lane modes set.

The memory half (gr595537) is the per-task hard cap: a spawned job that
eats the box used to sit under only the unit-level ``MemoryMax``, which
kills the whole worker. Now every ``docker``/``podman run`` argv built here
can carry ``--memory <m> --memory-swap <m>`` (equal — no swap on top of the
cap; swap is exactly the host-wedging path this fence exists to close), and
a bare ``subprocess.Popen`` child gets the same cap as an rlimit through
:func:`mem_limit_preexec` (wired into ``run_slice._launch`` and
``child_compute._child_main``).

The cap resolves per call from two layers — strictly opt-in, so a host
with no knob set spawns byte-identical argv to before (no-env-no-flag):

* the footprint estimate the caller passes as ``mem_mb`` (predicted peak +
  margin — ``meta.footprint_req``). The memory-kill requeue policy
  gr595538 records a larger estimate using the prior cap and available
  footprint measurements;
* ``PRECIS_JOB_MEM_LIMIT`` — the host-level operator ceiling, a docker size
  string (``"8g"``, ``"40960m"``, bytes). It *clamps* an estimate down and
  supplies the cap when none exists; ``0``/``none``/``off`` disables
  capping outright (the escape hatch — nothing overrides an explicit
  disable, including a job knob below, and an operator ceiling can never
  be raised by an estimate).

A job-type-specific ceiling (``PRECIS_DFT_MEM_LIMIT``,
``PRECIS_FOLD_MEM_LIMIT`` — gr489395) enters as ``job_limit`` and resolves
*with* the shared layers, never after them: one effective cap, the minimum
of every ceiling present — a job knob can tighten, never raise, the
operator ceiling.

A capped container dies by SIGKILL from the cgroup OOM-killer — exit 137 /
``-9`` / ``.State.OOMKilled`` — which :func:`memory_cap_killed` turns into
the recognisable :data:`KILLED_FOR_MEMORY` outcome the requeue policy reads
(gr595538).
"""

from __future__ import annotations

import logging
import math
import os
import sys
from collections.abc import Callable, Mapping
from types import ModuleType
from typing import Any

log = logging.getLogger(__name__)

_MIB = 1024 * 1024

#: Host-level memory cap for spawned job children, a docker size string —
#: the same family of operator knob as ``PRECIS_JOB_CPUSET`` below.
_MEM_LIMIT_ENV = "PRECIS_JOB_MEM_LIMIT"

#: Spellings that mean "explicitly uncapped" for the env knob — an operator
#: disable wins over every other source, including a footprint estimate.
_DISABLE_VALUES = frozenset({"0", "none", "off", "unlimited"})

#: The outcome a memory-cap kill stamps on the job's ``meta.outcome`` —
#: the recognisable flag the requeue policy reads (gr595538).
KILLED_FOR_MEMORY = "killed-for-memory"

#: Exit codes a SIGKILL surfaces as: 137 = 128+9 (shell/docker encoding),
#: -9 = ``subprocess``'s raw signal encoding.
MEMORY_KILL_RETURNCODES = frozenset({137, -9})

#: Docker size-string suffixes → MiB multiplier, longest first so ``"8mb"``
#: doesn't parse as ``"8m" + "b"``. Docker's own convention: single letters
#: are powers of two, the ``*b`` spellings powers of ten, a bare number is
#: bytes.
_SIZE_UNITS: tuple[tuple[str, float], ...] = (
    ("kb", 1e3 / _MIB),
    ("mb", 1e6 / _MIB),
    ("gb", 1e9 / _MIB),
    ("tb", 1e12 / _MIB),
    ("b", 1.0 / _MIB),
    ("k", 1024.0 / _MIB),
    ("m", 1.0),
    ("g", 1024.0),
    ("t", 1024.0 * 1024.0),
)


def container_size_mb(raw: str) -> float | None:
    """A docker size string → MiB (``"40g"`` → 40960, ``"512m"`` → 512).
    A bare number is bytes (docker's convention). ``None`` when
    unparseable."""
    s = raw.strip().lower()
    num, mult = s, 1.0 / _MIB  # bare number = bytes
    for suffix, unit_mult in _SIZE_UNITS:
        if s.endswith(suffix):
            num, mult = s[: -len(suffix)], unit_mult
            break
    try:
        return float(num) * mult
    except ValueError:
        return None


def container_cap_mb(argv: list[str]) -> float | None:
    """Return the memory cap emitted by the container argv builder."""
    if "--memory" not in argv:
        return None
    return container_size_mb(argv[argv.index("--memory") + 1])


def _mem_limit_disabled() -> bool:
    """Whether ``PRECIS_JOB_MEM_LIMIT`` spells an explicit disable — the
    strongest signal in the resolution: it uncaps even a job knob."""
    return os.environ.get(_MEM_LIMIT_ENV, "").strip().lower() in _DISABLE_VALUES


def job_estimate_mb(meta: Mapping[str, Any] | None) -> float | None:
    """The bumped footprint estimate stamped by the memory-kill requeue
    policy (gr595538), or ``None`` when the job carries none.

    Reads the memory field of a structured request, or the numeric MiB
    estimate that an older requeue writes after
    a ``KILLED_FOR_MEMORY`` kill. Spawn paths pass it as ``mem_mb`` so
    the retry can use the larger cap within the operator ceiling.
    Missing or non-numeric values read as ``None``.
    """
    if not meta:
        return None
    raw = meta.get("footprint_req")
    if isinstance(raw, Mapping):
        raw = raw.get("mem_mb")
        if type(raw) is not int or raw > 2**31 - 1:
            return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw) if raw > 0 and math.isfinite(raw) else None


def job_mem_limit_mb(mem_mb: float | None = None) -> float | None:
    """The effective per-task memory cap in MiB, or ``None`` (uncapped).

    ``mem_mb`` is the footprint estimate (predicted peak + margin) — the
    per-task source. ``PRECIS_JOB_MEM_LIMIT`` is the host ceiling: it
    clamps the estimate down, supplies the cap when no estimate exists,
    and a disable spelling wins over both. An unreadable env value falls
    back to the estimate rather than silently uncapping. ``None`` with no
    source — a host with no knob set runs uncapped, as before.
    """
    base = float(mem_mb) if mem_mb is not None and mem_mb > 0 else None
    raw = os.environ.get(_MEM_LIMIT_ENV, "").strip()
    if not raw:
        return base
    if raw.lower() in _DISABLE_VALUES:
        return None
    ceiling = container_size_mb(raw)
    if ceiling is None or ceiling <= 0:
        log.warning(
            "%s=%r unreadable — falling back to the estimate",
            _MEM_LIMIT_ENV,
            raw,
        )
        return base
    return min(ceiling, base) if base is not None else ceiling


def container_memory_flags(
    mem_mb: float | None = None, *, job_limit: str | None = None
) -> list[str]:
    """``--memory <m> --memory-swap <m>`` for ONE effective cap (gr595537).

    ``--memory-swap`` equal to ``--memory`` means no swap on top of the
    cap — a runaway child hits its own ceiling instead of pushing the host
    into swap (docker sizes ``--memory-swap`` as memory+swap combined, so
    equal values give zero swap).

    ``job_limit`` is a job-type-specific operator ceiling as a docker size
    string (``PRECIS_DFT_MEM_LIMIT`` / ``PRECIS_FOLD_MEM_LIMIT``). It
    resolves *against* the shared cap, never after it — the emitted pair
    is the minimum of every ceiling present, so a job knob can tighten but
    never raise the fleet-wide ``PRECIS_JOB_MEM_LIMIT`` ceiling (a second
    ``--memory`` appended later would override the earlier one — the
    override hole this merge exists to close). A winning or unparseable
    ``job_limit`` is emitted verbatim — the argv stays byte-identical on
    a host without the fleet knob, and docker still fails loudly on a
    mis-set value. Empty list when no cap resolves (no-env-no-flag), and
    an explicit ``PRECIS_JOB_MEM_LIMIT`` disable empties it even with
    ``job_limit`` — nothing overrides a disable.
    """
    if _mem_limit_disabled():
        return []
    job_mb = container_size_mb(job_limit) if job_limit else None
    if job_limit and job_mb is None:
        log.warning(
            "job memory limit %r unreadable — passing it through raw", job_limit
        )
        return ["--memory", job_limit, "--memory-swap", job_limit]
    shared = job_mem_limit_mb(mem_mb)
    if (
        job_limit is not None
        and job_mb is not None
        and (shared is None or job_mb <= shared)
    ):
        # The job knob is the effective cap — emit its spelling verbatim
        # so a host without the fleet knob gets byte-identical argv.
        raw = job_limit.strip()
        return ["--memory", raw, "--memory-swap", raw]
    if shared is None:
        return []
    size = f"{math.ceil(shared)}m"
    return ["--memory", size, "--memory-swap", size]


def container_limit_flags(
    *,
    mem_mb: float | None = None,
    job_limit: str | None = None,
) -> list[str]:
    """CPU + memory ``run`` flags for a spawned job container.

    CPU side as before: ``PRECIS_JOB_CPUSET`` (empty/unset ⇒ no flag) is a
    docker/podman ``--cpuset-cpus`` spec like ``"0-7"`` pinning the
    container's cpus; ``PRECIS_JOB_CPU_SHARES`` (empty/unset ⇒ no flag) is
    a cgroup v1 ``--cpu-shares`` weight (default 1024) — relative priority
    among siblings, meaningful only under contention. Both are operator
    knobs, rendered per host.

    Memory side: ``mem_mb`` is the footprint estimate and ``job_limit`` a
    job-type-specific ceiling; both feed :func:`container_memory_flags`
    and default to nothing so a bare call is byte-identical to before
    (CPU-only flags, no ``--memory``).
    """
    flags: list[str] = []
    cpuset = os.environ.get("PRECIS_JOB_CPUSET", "").strip()
    if cpuset:
        flags += ["--cpuset-cpus", cpuset]
    shares = os.environ.get("PRECIS_JOB_CPU_SHARES", "").strip()
    if shares:
        flags += ["--cpu-shares", shares]
    flags += container_memory_flags(mem_mb, job_limit=job_limit)
    return flags


def _lower_rlimit(resource: ModuleType, what: int, cap: int, strict: bool) -> bool:
    """Lower one rlimit to ``cap`` after fork. Strict mode also lowers the hard
    limit under any tighter inherited soft limit and returns False when the
    kernel reports a different pair. Lets ``ValueError`` and ``OSError`` rise."""
    inherited, hard = resource.getrlimit(what)
    soft = cap if hard == resource.RLIM_INFINITY else min(cap, hard)
    if strict:
        if inherited != resource.RLIM_INFINITY:
            soft = min(soft, inherited)
        hard = soft
    resource.setrlimit(what, (soft, hard))
    return not strict or resource.getrlimit(what) == (soft, hard)


def mem_limit_preexec(
    mem_mb: float | None = None,
    *,
    address_space: bool = False,
    strict: bool = False,
) -> Callable[[], bool] | None:
    """A ``preexec_fn`` capping a bare subprocess's memory (gr595537).

    Resolves the same cap as the container flags (estimate →
    ``PRECIS_JOB_MEM_LIMIT``) and applies it as
    ``RLIMIT_DATA`` — on Linux ≥ 4.7 it counts a task's writable private
    mappings plus brk, which is the footprint that wedges a host.
    ``RLIMIT_AS`` is opt-in (``address_space=True``): CUDA/torch reserve
    hundreds of GiB of *virtual* space never resident, so an address-space
    cap would kill GPU jobs outright —
    :func:`precis_pathway.runner._apply_memory_cap` made the same call.
    For a structured launch, strict mode requires Linux RLIMIT_DATA.
    It lowers both limits, respects any tighter inherited limit and verifies
    the kernel's answer. The launcher must abort if the callback returns
    false. A process data limit does not bound the combined memory of a tree.

    In legacy mode the soft limit clamps under an inherited hard one — a child never
    *raises* its ceiling. A kernel refusal (possible on Darwin, gr700449)
    leaves that limit unchanged. The callback returns whether all requested
    limits were applied. Popen ignores the result, so a child can run without
    the requested cap. The spawn-started compute child logs a refusal.

    Over the cap, allocations fail: Python raises ``MemoryError`` (which a
    child like pathway's maps to its classified "memory limit exceeded"
    failure); a child that can't handle it dies to SIGKILL, the exit the
    requeue policy reads (:func:`memory_cap_killed`, exit 137).

    ``None`` when no cap resolves or the platform lacks POSIX rlimits —
    pass the return straight to ``subprocess.Popen(preexec_fn=...)``;
    ``child_compute._child_main`` calls it in-process for the same cap on
    a spawn-started child (multiprocessing has no ``preexec_fn``).
    """
    mb = job_mem_limit_mb(mem_mb)
    if mb is None or os.name != "posix":
        return None
    import resource

    if strict and (sys.platform != "linux" or not hasattr(resource, "RLIMIT_DATA")):
        return None
    cap = math.ceil(mb * _MIB)
    limits: list[int] = []
    if hasattr(resource, "RLIMIT_DATA"):
        limits.append(resource.RLIMIT_DATA)
    if address_space and hasattr(resource, "RLIMIT_AS"):
        limits.append(resource.RLIMIT_AS)
    if not limits:
        return None

    def _apply() -> bool:
        applied = True
        for what in limits:
            try:
                if not _lower_rlimit(resource, what, cap, strict):
                    return False
            except (ValueError, OSError):
                # Popen runs this after fork, when logging locks may be held.
                applied = False
        return applied

    return _apply


def container_user_flags() -> list[str]:
    """``--user <uid:gid>`` for a spawned job container — the sandbox's
    container user so bind-mount writes don't land root-owned.
    ``PRECIS_CONTAINER_USER`` (empty/unset ⇒ no flag), e.g. ``"1000:1000"``.
    Operator knob, rendered per host into the worker's env file; on
    rootless podman the mapping also shifts which host uid owns writes.
    """
    spec = os.environ.get("PRECIS_CONTAINER_USER", "").strip()
    return ["--user", spec] if spec else []


def memory_cap_killed(
    returncode: int | None, *, oom_killed: bool | None = None
) -> bool:
    """Whether a spawned child's exit reads as the memory cap's kill.

    ``oom_killed`` is the runtime's ``.State.OOMKilled`` when the caller
    inspected the container — authoritative: the cgroup OOM-killer fired.
    Absent that, exit 137 / signal -9 under a cap is the signature
    (docker/podman OOM-kill delivers SIGKILL to the container's leader).
    It is ambiguous with an external SIGKILL — a deploy bounce, ``docker
    kill``, the executor's own escalate — so the caller weighs context; a
    job's own kill path stamps its reason itself. A bare child that caught
    its failed allocation reports a classified failure instead (pathway's
    "memory limit exceeded" envelope); its launcher folds that into
    :data:`KILLED_FOR_MEMORY` itself.
    """
    if oom_killed is not None:
        return oom_killed
    return returncode in MEMORY_KILL_RETURNCODES


__all__ = [
    "KILLED_FOR_MEMORY",
    "MEMORY_KILL_RETURNCODES",
    "container_cap_mb",
    "container_limit_flags",
    "container_memory_flags",
    "container_size_mb",
    "container_user_flags",
    "job_estimate_mb",
    "job_mem_limit_mb",
    "mem_limit_preexec",
    "memory_cap_killed",
]
