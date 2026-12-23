"""Where the runner's commands run: the seam between a step and the machine."""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

#: Seconds between two calls of a command's ``tick``.
TICK_S = 5.0
_REAP_S = 30.0


@dataclass(frozen=True, slots=True)
class Ran:
    """One finished command."""

    #: Exit code; ``None`` when the command was stopped.
    rc: int | None
    out: str
    err: str
    #: Why it was stopped: ``timeout``, ``tick`` or empty.
    stopped: str = ""

    @property
    def text(self) -> str:
        return self.out + self.err


class Host(Protocol):
    """The account and the confinement that sessions and checks run under."""

    #: Home of the account the sessions run as.
    home: Path

    def workdir(self, name: str) -> Path:
        """A fresh, empty directory that the sessions' account owns."""
        ...

    def remove(self, path: Path) -> None:
        """Delete a directory made by ``workdir``."""
        ...

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout_s: float,
        stdin: str | None = None,
    ) -> Ran:
        """A trusted command of the runner (git), as the sessions' account,
        not confined."""
        ...

    def confined(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        writable: bool,
        timeout_s: float,
        stdin: str | None = None,
        tick: Callable[[], bool] | None = None,
    ) -> Ran:
        """An untrusted command: a model session, or a check of code a model
        wrote. It sees ``cwd``, read-only unless ``writable``, the vendor
        logins and the network, and nothing else of the account. ``tick`` is
        called every few seconds; ``False`` stops the command."""
        ...


def _killpg(pgid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, sig)


def run_process(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_s: float,
    env: Mapping[str, str] | None = None,
    stdin: str | None = None,
    tick: Callable[[], bool] | None = None,
    kill: Callable[[int, int], None] = _killpg,
) -> Ran:
    """Run ``argv`` in its own session group until it ends, the time is up or
    ``tick`` answers ``False``; ``kill(pgid, signal)`` then stops the group.

    No admission call here: the child runs inside a claimed step row, and
    the claim reserved that row's ``footprint_req`` on this host.
    """
    proc = subprocess.Popen(
        [str(a) for a in argv],
        cwd=cwd,
        env=None if env is None else dict(env),
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    deadline = time.monotonic() + timeout_s
    feed = stdin
    while True:
        left = deadline - time.monotonic()
        try:
            out, err = proc.communicate(feed, timeout=max(0.0, min(TICK_S, left)))
            return Ran(proc.returncode, out, err)
        except subprocess.TimeoutExpired:
            feed = None
        stopped = ""
        if time.monotonic() >= deadline:
            stopped = "timeout"
        elif tick is not None and not tick():
            stopped = "tick"
        if stopped:
            kill(proc.pid, signal.SIGKILL)
            try:
                out, err = proc.communicate(timeout=_REAP_S)
            except subprocess.TimeoutExpired as late:
                out, err = str(late.stdout or ""), str(late.stderr or "")
            return Ran(None, out, err, stopped)


class LocalHost:
    """No second account and no confinement: for tests and a developer's
    own machine. Never the host of a worker."""

    def __init__(self, root: Path | None = None) -> None:
        self.home = Path.home()
        self._root = root

    def workdir(self, name: str) -> Path:
        return Path(tempfile.mkdtemp(prefix=f"{name}-", dir=self._root))

    def remove(self, path: Path) -> None:
        shutil.rmtree(path, ignore_errors=True)

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout_s: float,
        stdin: str | None = None,
    ) -> Ran:
        return run_process(argv, cwd=cwd, timeout_s=timeout_s, stdin=stdin)

    def confined(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        writable: bool,
        timeout_s: float,
        stdin: str | None = None,
        tick: Callable[[], bool] | None = None,
    ) -> Ran:
        del writable
        return run_process(argv, cwd=cwd, timeout_s=timeout_s, stdin=stdin, tick=tick)
