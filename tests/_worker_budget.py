"""Memory budget for xdist workers (gr788515).

The gate container carries a 24 GiB ``mem_limit``; ``scripts/ship`` fans out
``-n 6`` and a worker was seen at 5.0-5.4 GB anon-rss, so six of them OOM the
container's cgroup and xdist reports ``worker 'gwN' crashed`` on unrelated
tests. :func:`max_workers` turns the cgroup limit into a worker ceiling that
``tests/conftest.py`` applies through xdist's ``--maxprocesses``;
:func:`rss_mb` and :func:`rss_alarm` name the test whose teardown first
sees a worker over the line so the hog can be hunted down — the
allocating test under Linux's live-RSS statm read; off Linux the reading
is a peak (``ru_maxrss``), so the name is the first observer past the
line, which can differ from the test that allocated (gr829790).

Known wording and coverage follow-ups for this module are tracked in gr835526.
"""

from __future__ import annotations

import logging
import os
import resource
import sys
from pathlib import Path

log = logging.getLogger(__name__)

#: Per-worker budget the ceiling divides the cgroup limit by (MiB). Sized for
#: the largest observed worker (~5.4 GB); ``PRECIS_GATE_WORKER_MB`` overrides.
WORKER_BUDGET_ENV = "PRECIS_GATE_WORKER_MB"
DEFAULT_WORKER_MB = 5120
#: Report line (MiB): a worker whose RSS passes it is logged at the
#: teardown that first observes the crossing — the allocating test under
#: Linux's live-RSS read, the first past-the-line observer off it.
#: ``PRECIS_TEST_RSS_ALARM_MB`` overrides, 0 disables.
RSS_ALARM_ENV = "PRECIS_TEST_RSS_ALARM_MB"
DEFAULT_RSS_ALARM_MB = 3072
#: Lower line for the hosted macOS legs (gr829790): a ~7 GB runner shares
#: three xdist workers, so all three can sit under 3 GiB while the runner
#: is already exhausted — the Linux default would never alarm there.
DARWIN_RSS_ALARM_MB = 1536

_CGROUP_LIMIT_FILES = (
    Path("/sys/fs/cgroup/memory.max"),  # cgroup v2
    Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"),  # cgroup v1
)
#: cgroup v1 reports "no limit" as a huge page-rounded number, not "max".
_UNLIMITED_BYTES = 1 << 60
_PROC_STATM = Path("/proc/self/statm")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, ""))
    except ValueError:
        return default


def cgroup_limit_bytes() -> int | None:
    """The memory limit of this container, or None when unlimited/unknown."""
    for path in _CGROUP_LIMIT_FILES:
        try:
            raw = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not raw.isdigit():
            return None  # "max"
        limit = int(raw)
        return limit if limit < _UNLIMITED_BYTES else None
    return None


def max_workers(
    limit_bytes: int | None, per_worker_mb: int | None = None
) -> int | None:
    """Workers that fit ``limit_bytes`` (min 1); None when there is no limit."""
    if not limit_bytes:
        return None
    budget = per_worker_mb or _env_int(WORKER_BUDGET_ENV, DEFAULT_WORKER_MB)
    return max(1, limit_bytes // (max(budget, 1) * 1024 * 1024))


def rss_mb() -> float | None:
    """This process's resident set in MiB, else None.

    Called from ``pytest_runtest_teardown`` while the calling test's
    monkeypatches are still live, so it reads through ``Path.read_text``
    (``io.open`` — a patched ``builtins.open`` can't intercept it) and
    ``resource.getpagesize`` (a patched ``os.sysconf`` can't bend it).
    Anything still faked degrades to a skipped reading, never a raise: a
    teardown error poisons the run and cascades "previous item was not
    torn down properly" into every later item.

    The ``statm`` read is Linux-only, where its failure means "no
    reading": anything that can break the probes there is a monkeypatch,
    and a faked probe degrades to None rather than a peak that was never
    asked for. Off Linux there is no ``/proc`` at all, so the alarm reads
    ``ru_maxrss`` — the resident high-water mark: bytes on darwin, KiB on
    the other BSDs — a peak, not a snapshot, so an alarm crossing there
    names the first test found past the line rather than the exact one
    that allocated. Without that fallback the alarm could never fire on
    the hosted macOS legs — the very place jetsam kills the workers it
    is meant to attribute (gr829790). ``getpagesize`` is still probed
    first on the fallback path too: ``getrusage`` lives in the same
    ``resource`` module, so a faked probe distrusts every reading from
    it.
    """
    try:
        pages = int(_PROC_STATM.read_text(encoding="ascii").split()[1])
        return pages * resource.getpagesize() / (1024 * 1024)
    except Exception:
        if sys.platform.startswith("linux"):
            return None
    try:
        resource.getpagesize()
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    except Exception:
        # A faked probe raises whatever its fake raises; logged at debug so
        # the catch-all stays visible without adding a blind except.
        log.debug("rss_mb: getrusage fallback unreadable", exc_info=True)
        return None
    if sys.platform == "darwin":
        return peak / (1024 * 1024)
    return peak / 1024


def rss_alarm(last_alarm_mb: float | None) -> float | None:
    """The RSS to report now, or None.

    The first report fires at the alarm line. Later reports require at least
    1 GiB of growth since the last report.
    """
    default = DARWIN_RSS_ALARM_MB if sys.platform == "darwin" else DEFAULT_RSS_ALARM_MB
    line = _env_int(RSS_ALARM_ENV, default)
    if line <= 0:
        return None
    now = rss_mb()
    if now is None or now < line:
        return None
    if last_alarm_mb is not None and now < last_alarm_mb + 1024:
        return None
    return now
