"""precis.mcp_supervisor: the port stays bound while server children come and go (gr459481)."""

from __future__ import annotations

import ast
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any

import pytest

if sys.platform == "win32":
    pytest.skip(
        "POSIX-only: process groups and POSIX signals "
        "(precis.mcp_supervisor reads signal.SIGHUP at import)",
        allow_module_level=True,
    )

from precis import mcp_supervisor
from tests._timing import budget

SUPERVISOR = Path(mcp_supervisor.__file__)

# A stand-in server child: "boots" for BOOT_S, answers one connection with
# its generation marker, then exits with EXIT_CODE — the shape of a precis
# serve child that the checkout watchdog stops after a HEAD move.
CHILD = textwrap.dedent(
    """
    import os, socket, sys, time
    fd, boot_s, exit_code, marker = int(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
    time.sleep(boot_s)
    sock = socket.socket(fileno=fd)
    conn, _ = sock.accept()
    conn.sendall(f"{marker} {os.getpid()}\\n".encode())
    conn.close()
    sock.detach()
    if exit_code < 0:  # die of a signal, the way uvicorn re-raises SIGTERM
        os.kill(os.getpid(), -exit_code)
    sys.exit(exit_code)
    """
)

# A stand-in for a child that never comes up — the boot-failure crash loop
# behind gr814722: every generation exits 3 at once, so the port's only
# answers are the supervisor's backoff-window 503s.
CRASH_CHILD = textwrap.dedent(
    """
    import sys
    sys.exit(3)
    """
)

# A stand-in for a child with the drain handler: SIGHUP finishes the "call in
# flight" (writes the marker file), then exits 0.
DRAIN_CHILD = textwrap.dedent(
    """
    import signal, sys, time
    marker = sys.argv[2]
    def drain(signum, frame):
        time.sleep(0.3)
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write(f"drained on {signum}")
        sys.exit(0)
    signal.signal(signal.SIGHUP, drain)
    time.sleep(60)
    """
)

# A stand-in for a supervised serve child with the cutover handler: SIGUSR1
# finishes the "call in flight" (appends to the marker) and exits 0, the way
# precis.install_watchdog.install_cutover_signal drains on a deploy bounce;
# meanwhile it serves up to N connections with its generation marker.
CUT_CHILD = textwrap.dedent(
    """
    import os, signal, socket, sys, time
    fd, serves, marker = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
    sock = socket.socket(fileno=fd)
    def cutover(signum, frame):
        with open(marker, "a", encoding="utf-8") as fh:
            fh.write(f"cutover {os.getpid()}\\n")
        sys.exit(0)
    signal.signal(signal.SIGUSR1, cutover)
    for _ in range(serves):
        conn, _ = sock.accept()
        conn.sendall(f"gen {os.getpid()}\\n".encode())
        conn.close()
    sock.detach()
    time.sleep(60)
    """
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start(
    tmp_path: Path,
    port: int,
    *child_args: str,
    prepare: str | None = None,
    child_source: str = CHILD,
) -> subprocess.Popen[str]:
    child = tmp_path / "child.py"
    child.write_text(child_source, encoding="utf-8")
    # Run it the way the container does: the two files alone in a directory.
    # From src/precis directly, that directory heads sys.path and precis's own
    # modules (secrets.py, ...) shadow the standard library.
    run_dir = tmp_path / "supervisor"
    run_dir.mkdir(exist_ok=True)
    shutil.copy(SUPERVISOR, run_dir / "mcp_supervisor.py")
    shutil.copy(SUPERVISOR.with_name("mcp_liveness.py"), run_dir / "mcp_liveness.py")
    cmd = [
        sys.executable,
        str(run_dir / "mcp_supervisor.py"),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--no-liveness",
    ]
    if prepare:
        cmd += ["--prepare", prepare]
    cmd += ["--", sys.executable, str(child), "{fd}", *child_args]
    env = {k: v for k, v in os.environ.items() if k != "PRECIS_MCP_TOKEN"}
    # Own session, so _stop can kill the supervisor with every generation it
    # left behind (they inherit the process group).
    return subprocess.Popen(
        cmd,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
        start_new_session=True,
    )


def _connect_and_read(port: int, timeout: float = 10.0) -> str:
    deadline = time.monotonic() + timeout
    while True:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=timeout) as c:
                return c.makefile(encoding="utf-8").readline().strip()
        except ConnectionRefusedError:
            # Only acceptable before the supervisor has bound the port at all.
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)


def _wait_bound(port: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return True
        except ConnectionRefusedError:
            time.sleep(0.05)
    return False


def _stop(proc: subprocess.Popen[str]) -> str:
    """SIGTERM the supervisor and collect stderr; never blocks forever.

    A generation the supervisor failed to stop holds the stderr pipe open,
    so killing only the supervisor left communicate() waiting for an EOF
    that never came (gr462133: a 13-minute gate hang). On timeout, kill the
    whole process group and fail with what stderr said.
    """
    proc.send_signal(signal.SIGTERM)
    try:
        _, err = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        _, err = proc.communicate(timeout=10)
        pytest.fail(f"supervisor did not stop within 10 s of SIGTERM; stderr:\n{err}")
    return err


def test_connections_between_generations_queue_instead_of_being_refused(
    tmp_path: Path,
) -> None:
    """The gr459481 property: after the first bind, no connect is ever refused.

    Each child boots for 0.5 s, serves one connection and exits 0, so every
    connect after the first lands while the previous child is gone and the
    next one is still booting — the window that used to be dark.
    """
    port = _free_port()
    proc = _start(tmp_path, port, "0.5", "0", "gen")
    try:
        first = _connect_and_read(port)  # may retry until the bind happens
        pids = {first.split()[1]}
        for _ in range(3):
            # No retry loop here: a refusal now is the bug.
            with socket.create_connection(("127.0.0.1", port), timeout=10) as c:
                line = c.makefile(encoding="utf-8").readline().strip()
            assert line.startswith("gen ")
            pids.add(line.split()[1])
        assert len(pids) == 4, "each connection should be served by a fresh generation"
    finally:
        err = _stop(proc)
    assert "generation 4 started" in err


def test_prepare_runs_before_every_generation(tmp_path: Path) -> None:
    port = _free_port()
    marks = tmp_path / "prepared"
    proc = _start(tmp_path, port, "0", "0", "gen", prepare=f"echo x >> {marks}")
    try:
        for _ in range(2):
            _connect_and_read(port)
        _connect_and_read(port)
    finally:
        _stop(proc)
    # three generations served, a fourth may have started; prepare ran once per start
    assert len(marks.read_text(encoding="utf-8").splitlines()) >= 3


def test_sigterm_is_forwarded_and_the_supervisor_exits(tmp_path: Path) -> None:
    port = _free_port()
    proc = _start(tmp_path, port, "60", "0", "gen")  # child sleeps, never accepts
    # Wait for the bind (the backlog accepts even though no child does): the
    # handlers are installed right after it, while the imports before it are slow.
    assert _wait_bound(port)
    time.sleep(0.5)
    start = time.monotonic()
    err = _stop(proc)
    assert time.monotonic() - start < budget(5)
    assert "stopped by signal 15" in err
    # This child has no drain handler, so the forwarded SIGHUP kills it.
    assert proc.returncode == 128 + signal.SIGHUP


def test_sigterm_reaches_the_child_as_a_drain_request(tmp_path: Path) -> None:
    """gr460711: `docker stop` must let in-flight calls finish. Forwarded as
    SIGTERM, uvicorn's shutdown cancels them; as SIGHUP the child drains."""
    port = _free_port()
    marker = tmp_path / "drained"
    proc = _start(tmp_path, port, str(marker), child_source=DRAIN_CHILD)
    assert _wait_bound(port)
    time.sleep(0.5)
    err = _stop(proc)
    assert marker.read_text(encoding="utf-8") == f"drained on {int(signal.SIGHUP)}"
    assert "stopped by signal 15" in err
    assert proc.returncode == 0


def test_sighup_bounces_the_generation_and_the_supervisor_stays_up(
    tmp_path: Path,
) -> None:
    """gr660009: the launchd deploy bounce turns the generation over — the
    old child drains (marker), a fresh generation serves afterwards, and the
    supervisor (which holds the listen socket) is still there at the end."""
    port = _free_port()
    marker = tmp_path / "cutovers"
    proc = _start(tmp_path, port, "8", str(marker), child_source=CUT_CHILD)
    try:
        first = _connect_and_read(port)
        proc.send_signal(signal.SIGHUP)
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists(), "the child never received the cutover signal"
        # The supervisor holds the port through the turnover, so this connect
        # must not be refused; the drained child can no longer accept it.
        second = _connect_and_read(port)
        assert second != first, "the old generation served after its cutover"
        assert proc.poll() is None, "a bounce must not stop the supervisor"
    finally:
        err = _stop(proc)
    assert "generation 2 started" in err


def test_a_bounce_is_ignored_while_stopping() -> None:
    sup = mcp_supervisor.Supervisor(socket.socket(), ["x"], None)
    sup.stopping = signal.SIGTERM
    sup._on_bounce(signal.SIGHUP, None)
    assert not sup._bounce_pending


def test_a_child_killed_by_sigterm_is_a_restart_not_a_crash(tmp_path: Path) -> None:
    """uvicorn re-raises SIGTERM after its shutdown, so a child someone
    SIGTERMed dies of the signal. That was asked for: no crash backoff."""
    port = _free_port()
    proc = _start(tmp_path, port, "0", str(-signal.SIGTERM), "gen")
    try:
        _connect_and_read(port)
        _connect_and_read(port)
    finally:
        err = _stop(proc)
    assert "was killed by signal 15" in err
    assert "crashed" not in err


def test_a_stop_during_the_prepare_step_starts_no_new_generation(
    tmp_path: Path,
) -> None:
    """gr462133: a SIGTERM while the next generation's prepare ran used to be
    swallowed — the generation started anyway, nobody signalled it, and the
    supervisor waited on it forever (in a container: `docker stop` never
    drained, and the SIGKILL at its timeout took the in-flight calls)."""
    port = _free_port()
    marks = tmp_path / "prepared"
    proc = _start(
        tmp_path, port, "0", "0", "gen", prepare=f"echo x >> {marks}; sleep 2"
    )
    try:
        _connect_and_read(port)  # generation 1 serves this, then exits 0
        deadline = time.monotonic() + 10
        while (
            not marks.exists()
            or len(marks.read_text(encoding="utf-8").splitlines()) < 2
        ):
            assert time.monotonic() < deadline, "generation 2's prepare never started"
            time.sleep(0.02)
    finally:
        err = _stop(proc)  # lands inside the 2 s prepare
    assert "stopped by signal 15 before generation 2" in err
    assert "generation 2 started" not in err
    assert proc.returncode == 0


def test_a_stop_that_lands_during_the_spawn_reaches_the_new_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The handler can run while Popen is mid-spawn, when ``self.child`` is
    still the reaped generation: the stop must still reach the new child."""
    sock = socket.socket()
    sup = mcp_supervisor.Supervisor(
        sock, [sys.executable, "-c", "import time; time.sleep(60)", "{fd}"], None
    )
    real_popen = subprocess.Popen

    def popen_then_signal(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        child = real_popen(*args, **kwargs)
        sup._on_signal(signal.SIGTERM, None)  # before run() assigns self.child
        return child

    monkeypatch.setattr(mcp_supervisor.subprocess, "Popen", popen_then_signal)
    monkeypatch.setattr(mcp_supervisor.signal, "signal", lambda *_: None)
    result: list[int] = []
    runner = threading.Thread(target=lambda: result.append(sup.run()), daemon=True)
    runner.start()
    runner.join(timeout=10)
    try:
        assert not runner.is_alive(), "the new child never got the stop"
        # This child has no drain handler, so the forwarded SIGHUP kills it.
        assert result == [128 + signal.SIGHUP]
    finally:
        if sup.child is not None and sup.child.returncode is None:
            sup.child.kill()
        sock.close()


def test_a_crashing_child_is_restarted_after_a_backoff(tmp_path: Path) -> None:
    """The crash backoff is a down window (gr814722): the supervisor itself
    answers the queue with a named 503, and after it a *distinct* generation
    must serve — a 503 alone would also pass a supervisor that never
    respawned."""
    port = _free_port()
    proc = _start(tmp_path, port, "0", "3", "gen")
    try:
        first_pid = _connect_and_read(port).split()[1]
        deadline = time.monotonic() + 30
        saw_503 = False
        second_pid = ""
        while time.monotonic() < deadline and not (saw_503 and second_pid):
            try:
                # No request bytes: the stand-in child answers without
                # reading, so a request would RST its reply; the drain
                # still sends its 503 after the read deadline.
                with socket.create_connection(("127.0.0.1", port), timeout=5) as c:
                    c.settimeout(4)
                    raw = c.makefile("rb").read().decode("utf-8", "replace")
            except OSError:
                time.sleep(0.05)  # a spawn-gap connect still just queues
                continue
            if raw.startswith("HTTP/1.1 503"):
                saw_503 = True
            elif raw.startswith("gen "):
                second_pid = raw.split()[1]
        assert saw_503, "the crash backoff never answered the backlog with a 503"
        assert second_pid and second_pid != first_pid, (
            "no replacement generation served after the backoff"
        )
    finally:
        err = _stop(proc)
    assert "crashed (exit 3)" in err
    assert "respawning in 1s" in err


def test_a_boot_failure_answers_the_backlog_with_a_named_503(
    tmp_path: Path,
) -> None:
    """gr814722: a child that keeps failing to boot darkens the port — the
    kernel backlog parks connections and the connector waits out its own
    timeout to report "unreachable" with no cause. During the restart
    backoff the supervisor drains the queue itself with a 503 that names
    the crash."""
    port = _free_port()
    proc = _start(tmp_path, port, child_source=CRASH_CHILD)
    try:
        deadline = time.monotonic() + 30
        response = ""
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=5) as c:
                    payload = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
                    c.sendall(
                        b"POST /mcp HTTP/1.1\r\nHost: x\r\n"
                        + f"Content-Length: {len(payload)}\r\n\r\n".encode()
                    )
                    readable, _, _ = select.select([c], [], [], 0.1)
                    assert not readable, "the supervisor answered before the POST body"
                    c.sendall(payload)
                    with c.makefile("rb") as stream:
                        raw = stream.read()
            except OSError:
                time.sleep(0.05)  # a spawn-gap connect still just queues
                continue
            response = raw.decode("utf-8", errors="replace")
            if "503" in response:
                break
            time.sleep(0.05)
        status, _, rest = response.partition("\r\n")
        assert "503" in status
        assert "Retry-After:" in rest
        body = json.loads(rest.split("\r\n\r\n", 1)[1])
        assert body["error"] == "backend unavailable"
        assert "crashed" in body["detail"]
    finally:
        err = _stop(proc)
    assert "crashed (exit 3)" in err


@pytest.mark.parametrize(
    ("crashes", "delay"),
    [(0, 0.0), (1, 1.0), (2, 2.0), (3, 4.0), (5, 16.0), (6, 30.0), (40, 30.0)],
)
def test_crash_backoff_doubles_up_to_the_cap(crashes: int, delay: float) -> None:
    assert mcp_supervisor.crash_backoff_s(crashes) == delay


def test_child_argv_substitutes_the_fd() -> None:
    assert mcp_supervisor.child_argv(["precis", "serve", "--fd", "{fd}"], 3) == [
        "precis",
        "serve",
        "--fd",
        "3",
    ]


def test_supervisor_command_relaunches_serve_on_the_fd() -> None:
    """gr660009: a launchd-bound serve execs into the module with itself as
    the --fd child; the supervisor binds, the child never touches --host/--port."""
    cmd = mcp_supervisor.supervisor_command(
        python="/venv/bin/python",
        transport="streamable-http",
        host="127.0.0.1",
        port=8766,
        token=None,
        migrate=False,
        read_only=False,
    )
    sep = cmd.index("--")
    sup, child = cmd[:sep], cmd[sep + 1 :]
    assert sup[0] == "/venv/bin/python"
    assert "precis.mcp_supervisor" in sup
    # gr814722: the public daemon gets the auth-free probe — a 401 still
    # counts as an answer, so a credential rotation can never read as a
    # wedge and SIGKILL a healthy generation (the gr660009 hazard).
    assert sup[sup.index("--probe") + 1] == "any"
    assert "--no-liveness" not in sup
    assert "--host" in sup and "127.0.0.1" in sup
    assert "--port" in sup and "8766" in sup
    assert child[0] == "/venv/bin/python"
    assert "precis.cli" in child
    fd_at = child.index("--fd") + 1
    assert child[fd_at] == "{fd}"
    assert "--host" not in child and "--port" not in child


def test_supervisor_command_forwards_the_serve_flags() -> None:
    cmd = mcp_supervisor.supervisor_command(
        python="py",
        transport="sse",
        host="0.0.0.0",
        port=9,
        token="tok",
        migrate=True,
        read_only=True,
    )
    child = cmd[cmd.index("--") + 1 :]
    for flag in ("--token", "tok", "--migrate", "--read-only"):
        assert flag in child


def test_wants_self_supervision_only_for_launchd_network_serves() -> None:
    want: dict[str, Any] = {
        "transport": "streamable-http",
        "fd": None,
        "uds": None,
        "platform": "darwin",
        "ppid": 1,
        "environ": {},
    }
    assert mcp_supervisor.wants_self_supervision(**want)
    for override in (
        {"fd": 7},  # already a supervisor's child
        {"uds": "/tmp/callback.sock"},  # per-run unix callback
        {"transport": "stdio"},  # per-session serve
        {"platform": "linux"},  # the container's fallback direct serve
        {"ppid": 42},  # terminal or test runner
        {"environ": {"PRECIS_SERVE_SUPERVISOR": "0"}},  # explicit opt-out
    ):
        assert not mcp_supervisor.wants_self_supervision(**{**want, **override})


def test_the_child_command_must_carry_the_fd_placeholder() -> None:
    with pytest.raises(SystemExit):
        mcp_supervisor.main(["--", "precis", "serve"])


def test_a_wedge_verdict_sigkills_the_child_and_leaves_a_breadcrumb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    detector = mcp_liveness_module().WedgeDetector()
    detector.failures = ["timeout", "timeout", "timeout"]
    sup = mcp_supervisor.Supervisor(socket.socket(), ["x"], None, detector)
    sup.child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        sup.on_wedge()
        assert sup.child.wait(timeout=5) == -signal.SIGKILL
    finally:
        if sup.child.returncode is None:
            sup.child.kill()
    assert sup.wedge_killed
    crumb = tmp_path / "precis" / "server-state" / "last-exit.json"
    assert '"reason": "wedged"' in crumb.read_text(encoding="utf-8")


def test_a_wedge_verdict_on_an_already_exited_child_does_nothing() -> None:
    sup = mcp_supervisor.Supervisor(
        socket.socket(), ["x"], None, mcp_liveness_module().WedgeDetector()
    )
    sup.child = subprocess.Popen([sys.executable, "-c", "pass"])
    sup.child.wait()
    sup.on_wedge()
    assert not sup.wedge_killed


def mcp_liveness_module() -> Any:  # the module the supervisor bound
    return mcp_supervisor.mcp_liveness


def _top_level(name: str | None) -> str:
    return (name or "").split(".")[0]


def test_the_supervisor_imports_nothing_from_precis_outside_the_test_fallback() -> None:
    """It outlives /app re-copies: stdlib + the mcp_liveness sibling only, at module
    top; the package import is allowed solely as the ModuleNotFoundError fallback."""
    tree = ast.parse(SUPERVISOR.read_text(encoding="utf-8"))
    fallback = {
        id(n)
        for t in ast.walk(tree)
        if isinstance(t, ast.Try)
        for h in t.handlers
        for n in ast.walk(h)
    } | {
        id(n)
        for t in ast.walk(tree)
        if isinstance(t, ast.If)
        and isinstance(t.test, ast.Name)
        and t.test.id == "TYPE_CHECKING"
        for b in t.body
        for n in ast.walk(b)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            names = (
                [node.module]
                if isinstance(node, ast.ImportFrom)
                else [a.name for a in node.names]
            )
            for name in names:
                top = _top_level(name)
                if top == "precis":
                    assert id(node) in fallback, (
                        "precis import outside the test fallback"
                    )
                    continue
                assert (
                    top in {"__future__", "mcp_liveness"}
                    or top in sys.stdlib_module_names
                ), name
    nested = [
        n
        for f in ast.walk(tree)
        if isinstance(f, ast.FunctionDef)
        for n in ast.walk(f)
        if isinstance(n, ast.Import | ast.ImportFrom)
    ]
    assert not nested, "no imports inside functions"
