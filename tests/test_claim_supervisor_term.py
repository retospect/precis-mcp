"""A detached launch's wrapper must outlive TERM while its child still runs.

A stop sends TERM to the launch's process group. A later pass re-reads the
group leader's identity before it may send KILL. The leader is the wrapper
started by admission.spawn. A wrapper that dies on TERM while its child is
still running is reaped in production, and a reaped leader has no identity
left to verify.

Linux only, real processes, no database. Each test starts one private session
through admission.spawn with its claim check stubbed. Signals go only to
that session's own process group, and only while this process holds the
unreaped wrapper, which keeps the group id from being reused. The one Python
child ends itself within eight seconds whatever the test does.
"""

from __future__ import annotations

import os
import select
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from precis.workers import admission, claim_launch
from precis.workers.executors import ssh_node

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not Path("/proc/self/stat").is_file(),
    reason="needs Linux /proc and POSIX process groups",
)

CHILD_ALARM_S = 8  # kernel-enforced end of the child
CHILD_LOOP_S = 7.0  # the child's own run limit
LINGER_S = 4.0  # how long the stubborn child keeps running after its ack
READY_S = 2.0
ACK_S = 1.0
HOLD_S = 1.0  # stands in for the grace before a later pass sends KILL
EXIT_S = 1.5
TICK_S = 0.02

# Every wait below ends before the child could leave on its own.
assert READY_S + ACK_S + HOLD_S + EXIT_S < CHILD_LOOP_S < CHILD_ALARM_S
assert HOLD_S + EXIT_S < LINGER_S

# The normal mode installs no TERM handler on purpose. It then shows whatever
# disposition the wrapper hands down, including an inherited ignore.
CHILD = """
import os, signal, sys, time

mode, linger, limit, alarm = sys.argv[1], float(sys.argv[2]), float(sys.argv[3]), int(sys.argv[4])
signal.signal(signal.SIGALRM, signal.SIG_DFL)
signal.alarm(alarm)
leave = []
if mode == "stubborn":
    def on_term(signum, frame):
        if not leave:
            leave.append(time.monotonic() + linger)
            os.write(1, b"ack\\n")
    signal.signal(signal.SIGTERM, on_term)
os.write(1, b"ready\\n")
end = time.monotonic() + limit
while time.monotonic() < end and not (leave and time.monotonic() >= leave[0]):
    time.sleep(0.05)
"""


def _text(log: Path) -> str:
    try:
        return log.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def _logged(log: Path, word: str, timeout: float) -> bool:
    limit = time.monotonic() + timeout
    while True:
        if word in _text(log).split():
            return True
        if time.monotonic() >= limit:
            return False
        time.sleep(TICK_S)


def _all_exited(fd: int, timeout: float) -> bool:
    """EOF means every process that inherited the write end has exited."""
    ready, _, _ = select.select([fd], [], [], max(0.0, timeout))
    return bool(ready) and os.read(fd, 1) == b""


def _wrapper_exit(pid: int):
    """Report the wrapper's exit without reaping it, so its pid stays pinned."""
    return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)


@pytest.fixture
def launch(tmp_path, monkeypatch):
    monkeypatch.setattr(claim_launch, "begin", lambda *_: True)
    monkeypatch.delenv("PRECIS_JOB_MEM_LIMIT", raising=False)
    private = tmp_path / "group"
    private.mkdir(mode=0o700)
    assert stat.S_IMODE(private.stat().st_mode) & 0o077 == 0
    assert signal.getsignal(signal.SIGTERM) != signal.SIG_IGN, (
        "the test runner ignores TERM, so every child would inherit that"
    )
    procs: list[subprocess.Popen] = []
    fds: list[int] = []

    def popen(argv, **kwargs):
        assert kwargs["start_new_session"] is True
        proc = subprocess.Popen(argv, **kwargs)
        procs.append(proc)
        # Keep the original child unreaped until teardown. In production the
        # wait thread would reap it, losing the original process identity.
        return SimpleNamespace(pid=proc.pid, wait=lambda: None)

    def start(mode: str) -> SimpleNamespace:
        read_end, write_end = os.pipe()
        fds.append(read_end)
        log = private / "child.log"
        try:
            pgid = admission.spawn(
                SimpleNamespace(pool=None),
                "isolated-node",
                admission.Footprint(cpu_milli=1000, mem_mb=256),
                "isolated-node:term-test",
                [
                    sys.executable,
                    "-I",
                    "-c",
                    CHILD,
                    mode,
                    str(LINGER_S),
                    str(CHILD_LOOP_S),
                    str(CHILD_ALARM_S),
                ],
                job_id=1,
                dispatch_meta={},
                cwd=private,
                env={},
                log_path=log,
                exit_file=private / "child.exit",
                pass_fds=(write_end,),
                popen=popen,
            )
        finally:
            os.close(write_end)
        assert len(procs) == 1 and pgid == procs[0].pid
        # A new session of its own. No process that existed before is in it.
        assert os.getpgid(pgid) == pgid and os.getsid(pgid) == pgid
        assert pgid not in (os.getpgrp(), os.getsid(0))
        assert _logged(log, "ready", READY_S), f"child not ready, log={_text(log)!r}"
        handle: dict[str, object] = {"pid": pgid, "pgid": pgid}
        ssh_node._stamp_handle_identity(handle)
        assert handle.get("boot_id") and handle.get("start_time") is not None
        assert _wrapper_exit(pgid) is None
        assert ssh_node._detached_identity_reason(handle) is None
        return SimpleNamespace(pgid=pgid, handle=handle, log=log, liveness=read_end)

    yield start

    # Runs after a failed assertion too. Every wait here has a limit.
    leaked = []
    limit = time.monotonic() + CHILD_ALARM_S + 2
    for proc in procs:
        if proc.returncode is None:  # unreaped, so the pid and group id are ours
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=max(0.0, limit - time.monotonic()))
            except subprocess.TimeoutExpired:
                leaked.append(f"wrapper {proc.pid} was not reaped")
    for fd in fds:
        if not _all_exited(fd, limit - time.monotonic()):
            leaked.append("a group member outlived the teardown")
        os.close(fd)
    assert not leaked, leaked


def test_wrapper_keeps_its_identity_while_a_child_delays_after_term(launch):
    """The wrapper stays verifiable until KILL when the child outlives TERM."""
    group = launch("stubborn")
    os.killpg(group.pgid, signal.SIGTERM)
    assert _logged(group.log, "ack", ACK_S), "the child never acknowledged TERM"
    limit = time.monotonic() + HOLD_S
    while time.monotonic() < limit:
        assert not _all_exited(group.liveness, 0), "the child left before its delay"
        gone = _wrapper_exit(group.pgid)
        assert gone is None, (
            f"the wrapper died on TERM (si_code={gone.si_code}, "
            f"si_status={gone.si_status}) while its child was still running. "
            "Production reaps it, the leader's identity is then unreadable "
            "and no pass may send KILL."
        )
        assert ssh_node._detached_identity_reason(group.handle) is None
        time.sleep(TICK_S)
    # The same proof a later pass needs. The wrapper is still unreaped here.
    os.killpg(group.pgid, signal.SIGKILL)
    assert _all_exited(group.liveness, EXIT_S), "the group survived KILL"


def test_child_with_default_term_handling_stops_on_group_term(launch):
    """All group members exit within 1.5 seconds of TERM under the default handler."""
    group = launch("normal")
    os.killpg(group.pgid, signal.SIGTERM)
    assert _all_exited(group.liveness, EXIT_S), (
        "a child that installs no handler did not stop on TERM. "
        "A wrapper that ignores TERM passes that ignore to its child."
    )
