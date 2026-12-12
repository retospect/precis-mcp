"""scripts/test output filter — gr514615, gr514718, gr513886.

gr514615: every run printed pysbd ``SyntaxWarning: invalid escape
sequence`` lines (the image sets PYTHONDONTWRITEBYTECODE=1, so nothing is
ever cached — controller and each xdist worker recompile it) plus xdist's
``bringing up nodes...`` status, all above the result. The fix pre-compiles
pysbd's .pyc in the same ``uv run`` env (``prewarm-pycache.py``) and drops
the xdist status line in run_pytest's output filter.

gr514718: ``scripts/test tests/x.py -q`` stacked the caller's -q on the
script's own → -qq → pytest drops the ``N passed`` line entirely: bare
dots, nothing confirming the tests ran. A caller-supplied -q/-v now
replaces the script's -q instead of compounding.

Same staging harness as test_scripts_test_env.py: the real ``scripts/test``
+ its sourced libs in a throwaway git repo, a synthetic ``docker`` on PATH
that logs the ``compose run`` arg vector and can emit canned container
stdout. The real daemon is never contacted.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="the shipped bash script + fake docker are POSIX-only",
)

REPO = Path(__file__).resolve().parent.parent
_LIBS = (
    "compose-project.sh",
    "docker-disk.sh",
    "gate-slot.sh",
    "lock-holder.sh",
    "prewarm-pycache.py",
)

_FAKE_DOCKER = r"""#!/usr/bin/env bash
# Synthetic docker -- logs compose invocations; never touches a daemon.
#   FAKE_DOCKER_LOG   appended: up|<proj> / run|<proj>|<all args> /
#                     env|COMPOSE_PROGRESS=<v> (per run) / down|<proj>
#   FAKE_PS_SERVICES  newline-separated service names `docker ps` reports
#   FAKE_RUN_STDOUT   file whose contents `compose run` prints to stdout
#   FAKE_RUN_STDERR   file whose contents `compose run` prints to stderr
#   FAKE_RUN_RC       exit status of `compose run` (default 0)
#   FAKE_RUN_RC_FILE  file of exit statuses, one per line — each `compose
#                     run` pops the first; overrides FAKE_RUN_RC
#   FAKE_RUN_SLEEP    seconds `compose run` sleeps before answering —
#                     keeps a run in-flight so a test can signal it
#   FAKE_DOWN_SLEEP   seconds `compose down` sleeps — holds agent-*
#                     teardown open so receipt ordering is observable
#   FAKE_UP_STDOUT    file whose contents `compose up` prints to stdout
#   FAKE_UP_RC        exit status of `compose up` (default 0)
# A plain `docker run ... df` is the free-disk preflight probe: it answers
# with 100 GB free so the preflight passes and never reaches the log.
set -u
args=("$@")
case "${args[0]:-}" in
  run)
    printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n'
    printf 'overlay 209715200 1048576 104857600 1%% /\n'
    exit 0
    ;;
  ps)
    printf '%s\n' "${FAKE_PS_SERVICES:-}"
    exit 0
    ;;
  compose)
    proj=""
    verb=""
    for i in "${!args[@]}"; do
        a="${args[$i]}"
        [ "$a" = "-p" ] && proj="${args[$((i+1))]}"
        if [ -z "$verb" ]; then
            case "$a" in up|run|down) verb="$a" ;; esac
        fi
    done
    case "$verb" in
      up)
        echo "up|$proj" >> "$FAKE_DOCKER_LOG"
        [ -n "${FAKE_UP_STDOUT:-}" ] && cat "$FAKE_UP_STDOUT"
        exit "${FAKE_UP_RC:-0}"
        ;;
      run)
        echo "run|$proj|${args[*]}" >> "$FAKE_DOCKER_LOG"
        echo "env|COMPOSE_PROGRESS=${COMPOSE_PROGRESS:-}" >> "$FAKE_DOCKER_LOG"
        [ -n "${FAKE_RUN_SLEEP:-}" ] && sleep "$FAKE_RUN_SLEEP"
        [ -n "${FAKE_RUN_STDOUT:-}" ] && cat "$FAKE_RUN_STDOUT"
        [ -n "${FAKE_RUN_STDERR:-}" ] && cat "$FAKE_RUN_STDERR" >&2
        if [ -n "${FAKE_RUN_RC_FILE:-}" ] && [ -s "$FAKE_RUN_RC_FILE" ]; then
          rc="$(head -n1 "$FAKE_RUN_RC_FILE")"
          tail -n +2 "$FAKE_RUN_RC_FILE" > "$FAKE_RUN_RC_FILE.tmp"
          mv "$FAKE_RUN_RC_FILE.tmp" "$FAKE_RUN_RC_FILE"
          exit "$rc"
        fi
        exit "${FAKE_RUN_RC:-0}"
        ;;
      down)
        echo "down|$proj" >> "$FAKE_DOCKER_LOG"
        [ -n "${FAKE_DOWN_SLEEP:-}" ] && sleep "$FAKE_DOWN_SLEEP"
        ;;
    esac
    exit 0
    ;;
esac
exit 0
"""

_SCRUB_PREFIXES = (
    "NANO_",
    "ESP32C3_",
    "PRECIS_PCB_",
    "PRECIS_TEST_",
    "PRECIS_COMPOSE",
    "PRECIS_STRICT_LOCK_CHECK",
    "PRECIS_GATE_",
    "UV_WITH",
    "FAKE_",
)


def _stage(tmp_path: Path, name: str = "outtest", *, linked: bool = False) -> Path:
    """A throwaway repo directory holding the real script.

    By default the tree is its own repository (the shape of a factory
    clone: ``<tree>/.git`` is a directory). ``linked=True`` makes it a
    linked worktree of a sibling repository, so ``.git`` is a file and the
    git dir lives elsewhere.
    """
    tree = tmp_path / name
    if linked:
        main = tmp_path / f"{name}-main"
        main.mkdir()
        _git_init(main)
        subprocess.run(
            ["git", "-C", str(main), "worktree", "add", "-q", str(tree), "-b", "wt"],
            check=True,
        )
    (tree / "scripts" / "lib").mkdir(parents=True)
    (tree / "docker" / "dev").mkdir(parents=True)
    shutil.copy2(REPO / "scripts" / "test", tree / "scripts" / "test")
    for lib in _LIBS:
        shutil.copy2(REPO / "scripts" / "lib" / lib, tree / "scripts" / "lib" / lib)
    (tree / "docker" / "dev" / "compose.yaml").write_text(
        "services: {}\n", encoding="utf-8"
    )
    # scripts/test refuses a positional path that does not exist (gr514948).
    (tree / "tests").mkdir()
    (tree / "tests" / "x.py").write_text("", encoding="utf-8")
    if not linked:
        subprocess.run(["git", "init", "-q", str(tree)], check=True)
    return tree


def _git_init(path: Path) -> None:
    """A repository with one commit (``git worktree add`` needs a HEAD)."""
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "root",
        ],
        check=True,
    )


def _setup(
    tmp_path: Path,
    extra_env: dict[str, str] | None = None,
    name: str = "outtest",
    *,
    linked: bool = False,
) -> tuple[Path, dict[str, str], Path]:
    """Stage tree + fake docker; return (tree, env, docker log path)."""
    tree = _stage(tmp_path, name, linked=linked)
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir(exist_ok=True)
    docker = fakebin / "docker"
    docker.write_text(_FAKE_DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    log = tmp_path / "docker.log"
    log.write_text("", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(_SCRUB_PREFIXES)}
    env["PATH"] = f"{fakebin}{os.pathsep}{os.environ['PATH']}"
    env["FAKE_DOCKER_LOG"] = str(log)
    env["TMPDIR"] = str(tmp_path)
    env.pop("FAKE_RUN_RC_FILE", None)
    env.update(extra_env or {})
    return tree, env, log


def _run(
    tmp_path: Path,
    *,
    args: tuple[str, ...] = ("-n0", "tests/x.py"),
    extra_env: dict[str, str] | None = None,
    linked: bool = False,
) -> tuple[int, str, list[str], str]:
    """Run staged scripts/test; return (rc, stdout, docker log, stderr)."""
    tree, env, log = _setup(tmp_path, extra_env, linked=linked)
    proc = subprocess.run(
        ["bash", str(tree / "scripts" / "test"), *args],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    return (
        proc.returncode,
        proc.stdout,
        log.read_text(encoding="utf-8").splitlines(),
        proc.stderr,
    )


def _run_line(log: list[str]) -> str:
    runs = [line for line in log if line.startswith("run|")]
    assert len(runs) == 1, f"expected exactly one compose run, got {log}"
    return runs[0]


def _pytest_args(run_line: str) -> str:
    """The arg vector tail after bash -lc's ``_`` — what pytest sees."""
    return run_line.rsplit(" _ ", 1)[1]


# --- gr514615: pysbd prewarm + xdist status filter ----------------------


def test_prewarm_is_chained_before_pytest(tmp_path: Path) -> None:
    """The pyc prewarm runs inside the same `uv run` env, first in the
    chain — check-core-deps.py's own `import pysbd` would otherwise emit
    the warnings before pytest ever started."""
    inner = (REPO / "scripts" / "lib" / "pytest-inner.sh").read_text(encoding="utf-8")
    assert inner.index("prewarm-pycache.py pysbd") < inner.index("check-core-deps.py")
    assert "scripts/lib/pytest-inner.sh" in (REPO / "scripts" / "test").read_text(
        encoding="utf-8"
    )


def test_xdist_status_line_is_filtered(tmp_path: Path) -> None:
    """The gripe verbatim: 'bringing up nodes...' never reaches the caller,
    while the real result output does."""
    noise = tmp_path / "noise.txt"
    noise.write_text(
        "bringing up nodes...\nbringing up nodes...\n..  [100%]\n2 passed in 1.00s\n",
        encoding="utf-8",
    )
    rc, out, log, stderr = _run(tmp_path, extra_env={"FAKE_RUN_STDOUT": str(noise)})
    assert rc == 0, stderr
    assert "bringing up nodes" not in out
    assert "2 passed in 1.00s" in out


def test_filter_preserves_nonzero_run_rc(tmp_path: Path) -> None:
    """The sed filter must not mask a red run (grep -v would also exit 1 on
    an all-filtered stream — sed exits 0, so the code stays compose's)."""
    noise = tmp_path / "noise.txt"
    noise.write_text("bringing up nodes...\n1 failed\n", encoding="utf-8")
    rc, out, _, _ = _run(
        tmp_path,
        extra_env={"FAKE_RUN_STDOUT": str(noise), "FAKE_RUN_RC": "5"},
    )
    assert rc == 5
    assert "bringing up nodes" not in out


def test_prewarm_silences_pysbd_import() -> None:
    """End-to-end in the dev env: after the prewarm, importing pysbd emits
    no SyntaxWarning — the .pyc it wrote is what the import reads."""
    if not importlib.util.find_spec("pysbd"):
        pytest.skip("pysbd not installed in this environment")
    prewarm = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "lib" / "prewarm-pycache.py"), "pysbd"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert prewarm.returncode == 0, prewarm.stderr
    assert "SyntaxWarning" not in prewarm.stderr
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import importlib.util, pathlib, pysbd; "
            "assert pysbd.__file__ and pathlib.Path("
            "importlib.util.cache_from_source(pysbd.__file__)).exists()",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    assert "SyntaxWarning" not in probe.stderr


def test_prewarm_missing_package_is_quiet_and_nonfatal() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO / "scripts" / "lib" / "prewarm-pycache.py"),
            "definitely-not-a-real-pkg-xyz",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stderr == ""


# --- gr514718: caller verbosity replaces, never compounds, script -q ----


def test_default_run_gets_one_q(tmp_path: Path) -> None:
    rc, _, log, stderr = _run(tmp_path)
    assert rc == 0, stderr
    assert _pytest_args(_run_line(log)).split().count("-q") == 1


def test_caller_q_does_not_compound(tmp_path: Path) -> None:
    """The gripe verbatim: `scripts/test x.py -q` used to pass -q twice →
    -qq → pytest drops the "N passed" summary (bare dots only)."""
    rc, _, log, stderr = _run(tmp_path, args=("-n0", "-q", "tests/x.py"))
    assert rc == 0, stderr
    assert _pytest_args(_run_line(log)).split().count("-q") == 1


def test_caller_verbose_replaces_q(tmp_path: Path) -> None:
    rc, _, log, stderr = _run(tmp_path, args=("-n0", "-v", "tests/x.py"))
    assert rc == 0, stderr
    tail = _pytest_args(_run_line(log)).split()
    assert "-v" in tail
    assert "-q" not in tail


def test_caller_qq_is_respected(tmp_path: Path) -> None:
    """An explicit -qq is the caller's own choice — passed through as-is,
    not silently clamped back to -q."""
    rc, _, log, stderr = _run(tmp_path, args=("-n0", "-qq", "tests/x.py"))
    assert rc == 0, stderr
    tail = _pytest_args(_run_line(log)).split()
    assert tail.count("-qq") == 1
    assert "-q" not in tail


# --- gr515155 / gr515188 / gr515811: compose quiet, git mount, OOM retry --


def test_compose_run_uses_quiet_progress(tmp_path: Path) -> None:
    """gr515155 + gr549329: compose's "Container … Creating/Started"
    lifecycle chatter is switched off at the source, not by another output
    filter — via COMPOSE_PROGRESS=quiet in docker's env. The --progress
    flag form is rejected by docker 29.x's compose (unknown flag), so no
    compose call may carry it."""
    rc, _, log, stderr = _run(tmp_path)
    assert rc == 0, stderr
    assert "--progress" not in _run_line(log)
    envs = [line for line in log if line.startswith("env|")]
    assert envs == ["env|COMPOSE_PROGRESS=quiet"], envs


def _git_out(tree: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=tree,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()


def test_git_common_dir_is_mounted(tmp_path: Path) -> None:
    """gr515188: a linked worktree's .git file points at the host
    git-common dir, which /app doesn't cover — it must be mounted at its
    own absolute path so repo-git tests run in-container. Read-only
    (gr684320): an in-container git must not be able to leave an index.lock
    behind in the host's git dir."""
    rc, _, log, stderr = _run(tmp_path, linked=True)
    assert rc == 0, stderr
    tree = tmp_path / "outtest"
    assert (tree / ".git").is_file()
    common = _git_out(tree, "rev-parse", "--path-format=absolute", "--git-common-dir")
    assert Path(common) != tree / ".git"
    line = _run_line(log)
    assert f"-v {common}:{common}:ro " in line
    # Nothing is mounted over the /app/.git FILE: it must keep resolving.
    assert ":/app/.git" not in line


def test_clone_git_dir_is_mounted_read_only_over_app(tmp_path: Path) -> None:
    """A standalone clone's git dir is <tree>/.git, inside the tree /app
    mounts read-write: the read-only protection (gr684320) must be a mount
    at /app/.git, because a mount at the host path protects nothing the
    container reads."""
    rc, _, log, stderr = _run(tmp_path)
    assert rc == 0, stderr
    tree = tmp_path / "outtest"
    assert (tree / ".git").is_dir()
    line = _run_line(log)
    assert f"-v {tree}/.git:/app/.git:ro " in line
    # The /app mount stays read-write, and no second mount of the host path.
    assert f"-v {tree}:/app " in line
    assert f"{tree}/.git:{tree}/.git" not in line


def test_typecheck_mounts_the_clone_git_dir_read_only_too(tmp_path: Path) -> None:
    """--typecheck builds its own compose run line: same protection."""
    rc, _, log, stderr = _run(tmp_path, args=("--typecheck",))
    assert rc == 0, stderr
    assert f"-v {tmp_path / 'outtest'}/.git:/app/.git:ro " in _run_line(log)


def test_typecheck_retries_once_on_oom_137(tmp_path: Path) -> None:
    """gr515811: the first --typecheck run OOM-killed (137) under sibling
    pressure — retry once in-call rather than making the caller re-run."""
    rc_file = tmp_path / "rcs"
    rc_file.write_text("137\n0\n", encoding="utf-8")
    rc, _, log, stderr = _run(
        tmp_path,
        args=("--typecheck",),
        extra_env={"FAKE_RUN_RC_FILE": str(rc_file)},
    )
    assert rc == 0
    runs = [line for line in log if line.startswith("run|")]
    assert len(runs) == 2, f"expected the one retry, got {runs}"
    assert "mypy" in runs[0]
    assert "retrying --typecheck once" in stderr


def test_typecheck_no_retry_on_plain_failure(tmp_path: Path) -> None:
    """Only 137 retries — a real mypy red must not double its run."""
    rc_file = tmp_path / "rcs"
    rc_file.write_text("1\n0\n", encoding="utf-8")
    rc, _, log, _ = _run(
        tmp_path,
        args=("--typecheck",),
        extra_env={"FAKE_RUN_RC_FILE": str(rc_file)},
    )
    assert rc == 1
    runs = [line for line in log if line.startswith("run|")]
    assert len(runs) == 1


# --- gr513886 review: verdict last, log lifecycle, fifo stderr drain ----


def test_pass_verdict_is_last_and_deletes_run_log(tmp_path: Path) -> None:
    """A green run's transcript has no reader: cleanup deletes the log
    (one piled up in TMPDIR per run otherwise) and the verdict — still
    the last line — drops the ``| log <path>`` tail."""
    noise = tmp_path / "noise.txt"
    noise.write_text("2 passed in 1.00s\n", encoding="utf-8")
    rc, out, _, stderr = _run(tmp_path, extra_env={"FAKE_RUN_STDOUT": str(noise)})
    assert rc == 0, stderr
    last = out.strip().splitlines()[-1]
    assert last.startswith("scripts/test: PASS"), last
    assert "2 passed" in last
    assert "| log" not in last
    assert not list(tmp_path.glob("precis-test-run.*"))


def test_fail_verdict_keeps_and_names_run_log(tmp_path: Path) -> None:
    """A red run keeps the transcript and the verdict names it — the file
    holds everything the filters diverted plus the tee'd pytest stream."""
    noise = tmp_path / "noise.txt"
    noise.write_text("1 failed in 1.00s\n", encoding="utf-8")
    rc, out, _, _ = _run(
        tmp_path,
        extra_env={"FAKE_RUN_STDOUT": str(noise), "FAKE_RUN_RC": "5"},
    )
    assert rc == 5
    last = out.strip().splitlines()[-1]
    assert last.startswith("scripts/test: FAIL (rc 5)"), last
    assert "| log " in last
    log_path = Path(last.rsplit("log ", 1)[1])
    assert log_path.exists()
    assert "1 failed" in log_path.read_text(encoding="utf-8")


def test_fail_verdict_prunes_day_old_run_logs(tmp_path: Path) -> None:
    """Kept logs are bounded: a red verdict prunes precis-test-run.*
    older than a day (the fresh own log is untouched)."""
    stale = tmp_path / "precis-test-run.stale"
    stale.write_text("old transcript\n", encoding="utf-8")
    old = 1_000_000_000  # 2001 — safely past -mtime +1
    os.utime(stale, (old, old))
    noise = tmp_path / "noise.txt"
    noise.write_text("1 failed in 1.00s\n", encoding="utf-8")
    rc, out, _, _ = _run(
        tmp_path,
        extra_env={"FAKE_RUN_STDOUT": str(noise), "FAKE_RUN_RC": "5"},
    )
    assert rc == 5
    assert not stale.exists()
    kept = list(tmp_path.glob("precis-test-run.*"))
    assert len(kept) == 1 and kept[0].name != "precis-test-run.stale"


def test_run_stderr_passes_through_fifo_filter(tmp_path: Path) -> None:
    """The fifo-drained _err_filter (replacing the unwaitable process
    substitution): real stderr still reaches the terminal — a blocked
    drain would hang the run on `wait`, a dropped line would eat crash
    tracebacks."""
    err_noise = tmp_path / "err.txt"
    err_noise.write_text("LATESTDERR-MARKER\n", encoding="utf-8")
    rc, _, _, stderr = _run(tmp_path, extra_env={"FAKE_RUN_STDERR": str(err_noise)})
    assert rc == 0, stderr
    assert "LATESTDERR-MARKER" in stderr


def test_err_filter_glyph_alternation_under_c_locale(tmp_path: Path) -> None:
    """The bracket ``[✔✓…]`` was a BYTE set under LC_ALL=C: any stderr
    line starting with 0xE2 (—, →, …) got diverted to the log. The
    alternation matches the named glyphs only — a — line must pass."""
    err_noise = tmp_path / "err.txt"
    err_noise.write_text("✔ network ready\n— em-dash stderr line\n", encoding="utf-8")
    rc, _, _, stderr = _run(
        tmp_path,
        extra_env={"FAKE_RUN_STDERR": str(err_noise), "LC_ALL": "C"},
    )
    assert rc == 0, stderr
    assert "em-dash stderr line" in stderr
    assert "network ready" not in stderr


def test_db_up_failure_tails_the_run_log(tmp_path: Path) -> None:
    """Non-subnet db-up failures were diagnosable only by opening the log;
    the script now tails it (subnet keeps its own hint, not the tail)."""
    up_out = tmp_path / "up.txt"
    up_out.write_text(
        "early1\nearly2\nlate3\nlate4\nlate5\nlate6\nlate7\n",
        encoding="utf-8",
    )
    rc, _, _, stderr = _run(
        tmp_path,
        extra_env={"FAKE_UP_STDOUT": str(up_out), "FAKE_UP_RC": "1"},
    )
    assert rc == 0, stderr
    assert "precis-test-db didn't start" in stderr
    assert "late7" in stderr and "late3" in stderr
    assert "early1" not in stderr and "early2" not in stderr
    assert "in the run log" in stderr


# --- gr567623: honest failure — never PASS without pytest ------------------


def _wait_for_file_text(path: Path, needle: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if needle in path.read_text(encoding="utf-8", errors="replace"):
                return True
        except OSError:
            pass
        time.sleep(0.2)
    return False


def _popen_run(
    tree: Path,
    env: dict[str, str],
    args: tuple[str, ...],
    err_path: Path,
) -> subprocess.Popen:
    return subprocess.Popen(
        ["bash", str(tree / "scripts" / "test"), *args],
        cwd=tree,
        env=env,
        stdout=subprocess.PIPE,
        stderr=err_path.open("w", encoding="utf-8"),
        text=True,
        encoding="utf-8",
    )


@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: -1)() == 0,
    reason="root ignores mode bits — chmod 0555 denies nothing (gr569771)",
)
def test_gate_queue_denial_fails_fast_not_pass(tmp_path: Path) -> None:
    """gr567623 verbatim: a sandbox denying writes to the shared git dir
    left gate-slot spinning at 'position 1 of 0, all slots free' for 752s
    and the footer still said PASS. Registration failure must refuse in
    seconds naming the path, the operation and the permission needed."""
    tree, env, _ = _setup(tmp_path)
    gitdir = tree / ".git"
    gitdir.chmod(0o555)
    try:
        proc = subprocess.run(
            ["bash", str(tree / "scripts" / "test"), "-n0", "tests/x.py"],
            cwd=tree,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
    finally:
        gitdir.chmod(0o755)
    assert proc.returncode != 0
    assert "precis-gate-queue.d" in proc.stderr
    assert "cannot create the gate-queue dir" in proc.stderr
    assert "write access" in proc.stderr
    assert "PASS" not in proc.stdout
    assert "FAIL" in proc.stdout


def test_sigterm_in_gate_queue_reports_interrupted(tmp_path: Path) -> None:
    """Terminated while queued for a gate slot — before pytest ever ran —
    must say INTERRUPTED, not PASS (the incident's false footer)."""
    tree, env, _ = _setup(tmp_path, {"PRECIS_GATE_SLOTS": "1"})
    holder = subprocess.Popen(["sleep", "60"])
    try:
        slot = tree / ".git" / "precis-gate" / "precis-gate-slot-0.lock.d"
        slot.mkdir(parents=True)
        (slot / "holder").write_text(
            f"{tree} pid={holder.pid} host=localhost\n", encoding="utf-8"
        )
        err_path = tmp_path / "run.err"
        proc = _popen_run(tree, env, ("-n0", "tests/x.py"), err_path)
        try:
            assert _wait_for_file_text(err_path, "gate slot", timeout=30), (
                f"run never reached the gate queue: "
                f"{err_path.read_text(encoding='utf-8', errors='replace')}"
            )
            proc.send_signal(signal.SIGTERM)
            out, _ = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
    finally:
        holder.terminate()
        holder.wait(timeout=10)
    assert proc.returncode == 143, out
    assert "INTERRUPTED (SIGTERM)" in out
    assert "PASS" not in out


def test_sigterm_during_pytest_reports_interrupted(tmp_path: Path) -> None:
    """Terminated mid-pytest: the trapped signal interrupts the wait at
    once — INTERRUPTED, no PASS, and the run does not sit out the
    container's remaining sleep first."""
    tree, env, docker_log = _setup(tmp_path, {"FAKE_RUN_SLEEP": "30"})
    err_path = tmp_path / "run.err"
    proc = _popen_run(tree, env, ("-n0", "tests/x.py"), err_path)
    try:
        assert _wait_for_file_text(docker_log, "run|", timeout=30), (
            "compose run never started"
        )
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
    assert proc.returncode == 143, out
    assert "INTERRUPTED (SIGTERM)" in out
    assert "PASS" not in out


def _bg_roundtrip(
    tmp_path: Path, extra_env: dict[str, str], name: str = "outtest"
) -> tuple[Path, Path, dict[str, str]]:
    """Start ``--bg``; return (run-artifact base path, tree, env).

    The .pid file is the last artifact the supervisor writes before the
    run starts, so waiting on it means the run is genuinely in-flight.
    """
    tree, env, _ = _setup(tmp_path, extra_env, name)
    proc = subprocess.run(
        ["bash", str(tree / "scripts" / "test"), "--bg", "-n0", "tests/x.py"],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    runs = tmp_path / "precis-test-runs"
    deadline = time.monotonic() + 15
    pidfs: list[Path] = []
    while time.monotonic() < deadline and not pidfs:
        pidfs = list(runs.glob("*.pid"))
        if not pidfs:
            time.sleep(0.2)
    assert len(pidfs) == 1, f"expected one detached run, got {pidfs}"
    return pidfs[0].with_suffix(""), tree, env


def _await(tree: Path, env: dict[str, str], run_id: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(tree / "scripts" / "test"), "--await", run_id],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )


def test_bg_await_roundtrip(tmp_path: Path) -> None:
    """A detached run still receipts normally: .exit lands and --await
    returns the run's real code."""
    base, tree, env = _bg_roundtrip(tmp_path, {})
    run_id = base.name
    ap = _await(tree, env, run_id)
    assert ap.returncode == 0, ap.stdout + ap.stderr
    assert "finished — exit 0" in ap.stdout


def test_bg_sigkilled_supervisor_child_still_receipts(tmp_path: Path) -> None:
    """gr567623: SIGKILL the supervisor mid-run — the run itself writes
    .exit in cleanup, so --await still gets the real exit code instead of
    polling a corpse until its budget."""
    base, tree, env = _bg_roundtrip(tmp_path, {"FAKE_RUN_SLEEP": "5"})
    run_id = base.name
    pidf = base.with_suffix(".pid")
    assert _wait_for_file_text(pidf, " ", timeout=15), "no .pid receipt"
    _run_pid, sup_pid = pidf.read_text(encoding="utf-8").split()[:2]
    os.kill(int(sup_pid), signal.SIGKILL)
    exitf = base.with_suffix(".exit")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not exitf.exists():
        time.sleep(0.2)
    assert exitf.exists(), "run died without an exit receipt"
    assert exitf.read_text(encoding="utf-8").strip() == "0"
    ap = _await(tree, env, run_id)
    assert ap.returncode == 0, ap.stdout + ap.stderr


def test_bg_sigtermed_supervisor_forwards_and_receipts(tmp_path: Path) -> None:
    """SIGTERM the supervisor: it forwards to the run, the run's own
    cleanup writes the INTERRUPTED receipt (143), and --await returns it."""
    base, tree, env = _bg_roundtrip(tmp_path, {"FAKE_RUN_SLEEP": "30"})
    run_id = base.name
    pidf = base.with_suffix(".pid")
    assert _wait_for_file_text(pidf, " ", timeout=15), "no .pid receipt"
    _run_pid, sup_pid = pidf.read_text(encoding="utf-8").split()[:2]
    os.kill(int(sup_pid), signal.SIGTERM)
    exitf = base.with_suffix(".exit")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not exitf.exists():
        time.sleep(0.2)
    assert exitf.exists(), "no exit receipt after supervisor SIGTERM"
    assert exitf.read_text(encoding="utf-8").strip() == "143"
    ap = _await(tree, env, run_id)
    assert ap.returncode == 143, ap.stdout + ap.stderr
    assert "finished — exit 143" in ap.stdout


_VERDICT_PREFIXES = (
    "scripts/test: PASS",
    "scripts/test: FAIL",
    "scripts/test: INTERRUPTED",
    "scripts/test: INCOMPLETE",
    "scripts/test: NO-TESTS",
)


def _last_log_line_is_verdict(log: Path) -> bool:
    """The verdict footer is the run log's last line — nothing prints
    after it (gr513886), so at .exit's first sight it must be there."""
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()
    except OSError:
        return False
    return bool(lines) and lines[-1].startswith(_VERDICT_PREFIXES)


def test_bg_exit_receipt_written_after_the_footer(tmp_path: Path) -> None:
    """gr569771: --await polls .exit every 5 s and tails the log on sight,
    so the receipt may exist only once the verdict footer, the log writes
    and the compose-down teardown have all run — written earlier it let
    --await return while teardown still ran and a chained run raced the
    test-db ``down``. An agent-* tree's teardown runs ``compose down``;
    FAKE_DOWN_SLEEP holds it open so the ordering is observable: at the
    first sight of .exit the footer must already be the log's last line."""
    base, tree, env = _bg_roundtrip(
        tmp_path, {"FAKE_DOWN_SLEEP": "8"}, name="agent-receipt"
    )
    run_id = base.name
    log = base.with_suffix(".log")
    exitf = base.with_suffix(".exit")
    deadline = time.monotonic() + 90
    footer_seen = False
    while time.monotonic() < deadline:
        if exitf.exists():
            footer_seen = _last_log_line_is_verdict(log)
            break
        time.sleep(0.1)
    assert exitf.exists(), "the detached run never wrote .exit"
    assert footer_seen, ".exit existed before the verdict footer reached the run log"
    ap = _await(tree, env, run_id)
    assert ap.returncode == 0, ap.stdout + ap.stderr
    assert "finished — exit 0" in ap.stdout
