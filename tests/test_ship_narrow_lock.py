"""The repo-wide ship lock covers only the final merge section.

ship-gate-ci design note 4: lint, gates and the CI wait run UNLOCKED; the
lock is held for the seconds of fetch -> ancestor check -> [forward merge] ->
commit-tree -> CAS push -> local-main ff, then released explicitly.

These tests run the REAL ``scripts/ship`` (committed, with its libs, into a
throwaway repo) against REAL git: a bare ``origin.git``, a primary clone on
``main`` and linked worktrees on feature branches under
``<primary>/.claude/worktrees/``. The container gate is replaced through the
test-only ``PRECIS_SHIP_TEST_GATE_CMD`` seam by a fake lint that sleeps and
probes the lock dir; ``npx`` is a stub on PATH. Nothing reaches a real
remote: every clone's ``origin`` is the temp bare repo and no ``gh`` is
needed (no ``--remote``).
"""

from __future__ import annotations

import ast
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests._docker_probe import docker_hangs, ship_reaches_docker
from tests._timing import budget

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the shipped bash script is POSIX-only"
)

REPO = Path(__file__).resolve().parent.parent
_SHIP_SRC = REPO / "scripts" / "ship"
_BASH = "/bin/bash"  # macOS ships 3.2: the version scripts/ship must run on

_FAKE_LINT = r"""#!/usr/bin/env bash
# Fake lint/gate. PRECIS_FAKE_LINT_SLEEP seconds; marks start/finish in
# PRECIS_FAKE_LINT_DIR; with PRECIS_FAKE_LINT_PROBE=1 fails if the repo-wide
# ship lock dir exists at any probe. PRECIS_FAKE_LINT_NETFAIL=1 dies with
# uv's unreachable-index signature; PRECIS_FAKE_LINT_FAIL=1 is a plain red.
set -u
d="$PRECIS_FAKE_LINT_DIR"
name="$(basename "$PWD")"
common="$(cd "$(git rev-parse --git-common-dir)" && pwd)"
: > "$d/$name.started"
echo run >> "$d/$name.runs"
# PRECIS_FAKE_LINT_NETFAIL=1: die with uv's verbatim signature for a dead
# package-index route (gr496615) — ship must report a NETWORK failure, never
# "lint is RED". pypi.invalid is a reserved TLD, never a real host.
if [ "${PRECIS_FAKE_LINT_NETFAIL:-0}" = 1 ]; then
    echo 'error: Failed to build `precis-mcp @ file:///app`'
    echo '  cause: Failed to resolve requirements from `build-system.requires`'
    echo '  cause: Failed to fetch: https://pypi.invalid/simple/hatchling/'
    echo '  cause: error sending request for url (https://pypi.invalid/simple/hatchling/)'
    echo '  cause: client error (Connect)'
    echo '  cause: Connect timeout'
    exit 1
fi
# PRECIS_FAKE_LINT_FAIL=1: a plain red with no fetch signature — the control.
if [ "${PRECIS_FAKE_LINT_FAIL:-0}" = 1 ]; then
    echo "ruff: found 1 error"
    exit 1
fi
# PRECIS_FAKE_LINT_HOLD=1: run until the test creates $d/release (load-proof;
# the 300 s cap only bounds a hung test) instead of a fixed sleep.
end=$((SECONDS + ${PRECIS_FAKE_LINT_SLEEP:-4}))
if [ "${PRECIS_FAKE_LINT_HOLD:-0}" = 1 ]; then end=$((SECONDS + 300)); fi
while [ "$SECONDS" -lt "$end" ]; do
    if [ "${PRECIS_FAKE_LINT_HOLD:-0}" = 1 ] && { [ -e "$d/release" ] || [ -e "$d/$name.release" ]; }; then break; fi
    if [ "${PRECIS_FAKE_LINT_PROBE:-0}" = 1 ]; then
        if [ -d "$common/precis-ship.lock.d" ]; then
            echo present >> "$d/$name.lockseen"
            exit 1
        fi
        echo probe >> "$d/$name.probes"
    fi
    sleep 0.2
done
: > "$d/$name.finished"
"""


class Rig:
    """origin.git + primary + a racer clone, with worktrees added on demand."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path
        self.origin = tmp_path / "origin.git"
        self.primary = tmp_path / "primary"
        self.racer = tmp_path / "racer"
        self.lintdir = tmp_path / "lint"
        self.lintdir.mkdir()
        fakebin = tmp_path / "fakebin"
        fakebin.mkdir()
        # tailwind rebuild is best-effort: a failing npx is the WARN path.
        (fakebin / "npx").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        (fakebin / "npx").chmod(0o755)
        self.fake_lint = tmp_path / "fake_lint.sh"
        self.fake_lint.write_text(_FAKE_LINT, encoding="utf-8")
        gitcfg = tmp_path / "gitconfig"
        gitcfg.write_text(
            "[user]\n\tname = T\n\temail = t@example.invalid\n"
            "[commit]\n\tgpgsign = false\n[init]\n\tdefaultBranch = main\n"
            '[protocol "file"]\n\tallow = always\n',
            encoding="utf-8",
        )
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("PRECIS_")},
            "PATH": f"{fakebin}{os.pathsep}{os.environ['PATH']}",
            "GIT_CONFIG_GLOBAL": str(gitcfg),
            "GIT_CONFIG_NOSYSTEM": "1",
            "PRECIS_NO_AUTOREAP": "1",
            "PRECIS_SQUAWK": "0",
            # Ship is quiet by default (gr497896): the transcript goes to a
            # /tmp log and only the epilogue reaches captured stdout. These
            # tests assert on the transcript, so they run it verbose;
            # PRECIS_SHIP_VERBOSE=0 in a call re-enables the quiet path.
            "PRECIS_SHIP_VERBOSE": "1",
            "PRECIS_CO_AUTHOR": "Test <t@example.invalid>",
            "PRECIS_SHIP_TEST_GATE_CMD": f"{_BASH} {self.fake_lint}",
            "PRECIS_FAKE_LINT_DIR": str(self.lintdir),
        }
        self._git_env = {**os.environ, **self.env}
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", str(self.origin)],
            check=True,
            env=self._git_env,
        )
        subprocess.run(
            ["git", "clone", "-q", str(self.origin), str(self.primary)],
            check=True,
            capture_output=True,
            env=self._git_env,
        )
        self._stage_repo()
        self.g(self.primary, "add", "-A")
        self.g(self.primary, "commit", "-q", "-m", "base")
        self.g(self.primary, "push", "-q", "origin", "main")
        # A `gated` pointer already on origin, to prove a land leaves it alone.
        self.g(self.primary, "push", "-q", "origin", "main:refs/heads/gated")
        self.gated0 = self.origin_ref("gated")
        subprocess.run(
            ["git", "clone", "-q", str(self.origin), str(self.racer)],
            check=True,
            capture_output=True,
            env=self._git_env,
        )

    def g(self, cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=self._git_env,
        ).stdout.strip()

    def _stage_repo(self) -> None:
        scripts = self.primary / "scripts"
        (scripts / "lib").mkdir(parents=True)
        shutil.copy2(_SHIP_SRC, scripts / "ship")
        for lib in (REPO / "scripts" / "lib").iterdir():
            if lib.is_file() and lib.suffix in (".sh", ".py"):
                shutil.copy2(lib, scripts / "lib" / lib.name)
        shutil.copy2(REPO / "scripts" / "migration-check", scripts / "migration-check")
        # The land boundary list a session ship's autofix amend checks
        # against (gr8888659); without it the amend refuses (fails closed).
        data = self.primary / "src" / "precis" / "data"
        data.mkdir(parents=True)
        shutil.copy2(REPO / "src" / "precis" / "data" / "land-boundary.ere", data)
        # The land's ONE hardened git config list (gr8888659 7a-2): scrub-env
        # refuses to run a host helper without it (fails closed), as in any
        # real checkout of the repository
        shutil.copy2(REPO / "src" / "precis" / "data" / "land-git-config.txt", data)
        # Drift guard: "age unknown" never refuses (no gh in the rig).
        stub = scripts / "last-gated-main-sha"
        stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)
        # --checked computes its selection via scripts/impacted-tests. The
        # real selector needs the project env + python index, which the rig
        # repo does not carry — stub it: emit the file the test names
        # (``PRECIS_IMPACTED_STUB`` to :meth:`ship`) verbatim (the test drives
        # the full protocol: 'testmon=N' + targets, or 'FULL', or a missing
        # file for selector failure), else a minimal 'testmon=0' + one target.
        # The name rides a file the rig owns, not the env: ship runs the
        # selector under scrub-env, whose named allowlist (gr8888659 7a-2)
        # passes no PRECIS_* test seam to branch code.
        self.impacted_seam = self.root / "impacted-stub-path"
        stub = scripts / "impacted-tests"
        stub.write_text(
            "#!/bin/sh\n"
            # Drain stdin: ship pipes the changed list in, and a stub that exits
            # first makes printf die of SIGPIPE (pipefail => selector "failed").
            "cat >/dev/null\n"
            f'seam="$(cat "{self.impacted_seam}" 2>/dev/null)"\n'
            'if [ -n "$seam" ]; then cat "$seam";'
            ' else printf "testmon=0\\ntests/test_stub.py\\n"; fi\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        # remote_gate_wait's poll asks `scripts/ship-wait --once` for the
        # run's deciding-set verdict each tick once the scripts/ship half
        # lands: stage a shim that execs the real helper under this python
        # so a --remote ship exercises the real call (its `gh` queries hit
        # the test's stub, like every other). Unused while the gate still
        # polls whole-run status,conclusion.
        shim = scripts / "ship-wait"
        shim.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{REPO / "scripts" / "ship-wait"}" "$@"\n',
            encoding="utf-8",
        )
        shim.chmod(0o755)
        (self.primary / ".gitignore").write_text(
            ".claude/\n.ship-sha\ncoverage.xml\n", encoding="utf-8"
        )
        (self.primary / "src/precis/migrations").mkdir(parents=True)
        (self.primary / "src/precis/migrations/0001_init.sql").write_text(
            "select 1;\n", encoding="utf-8"
        )
        (self.primary / "src/precis/utils").mkdir(parents=True)
        (self.primary / "src/precis/utils/safe_fetch.py").write_text(
            "X = 0\n", encoding="utf-8"
        )

    def origin_ref(self, name: str) -> str:
        return self.g(self.origin, "rev-parse", f"refs/heads/{name}")

    def worktree(self, name: str, files: dict[str, str]) -> Path:
        wt = self.primary / ".claude" / "worktrees" / name
        self.g(self.primary, "worktree", "add", "-q", "-b", f"feat-{name}", str(wt))
        for rel, body in files.items():
            (wt / rel).parent.mkdir(parents=True, exist_ok=True)
            (wt / rel).write_text(body, encoding="utf-8")
        self.g(wt, "add", "-A")
        self.g(wt, "commit", "-q", "-m", f"work {name}")
        return wt

    def race(self, files: dict[str, str]) -> str:
        """A third party pushes to origin main; returns the new main sha."""
        self.g(self.racer, "pull", "-q", "--ff-only", "origin", "main")
        for rel, body in files.items():
            (self.racer / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.racer / rel).write_text(body, encoding="utf-8")
        self.g(self.racer, "add", "-A")
        self.g(self.racer, "commit", "-q", "-m", "racer")
        self.g(self.racer, "push", "-q", "origin", "HEAD:main")
        return self.origin_ref("main")

    def ship(
        self,
        wt: Path,
        *flags: str,
        sleep: float = 4,
        probe: bool = False,
        hold: bool = False,
        msg: str | None = None,
        **env: str,
    ) -> tuple[subprocess.Popen[str], Path]:
        """Start scripts/ship. ``hold=True`` makes the fake gate wait for
        ``release()`` rather than for ``sleep`` seconds; ``msg`` overrides
        the default ``-m`` squash subject."""
        if ship_reaches_docker(flags) and (why := docker_hangs()):
            # gr8888659: never leave a hung lander behind on a host whose
            # daemon does not answer (the bounded probe, tests/_docker_probe.py).
            pytest.skip(
                f"scripts/ship {' '.join(flags) or '(full gate)'} asks docker: {why}"
            )
        log = self.root / f"{wt.name}.log"
        if "PRECIS_IMPACTED_STUB" in env:
            self.impacted_seam.write_text(env["PRECIS_IMPACTED_STUB"], encoding="utf-8")
        else:
            self.impacted_seam.unlink(missing_ok=True)
        full_env = {
            **self.env,
            "PRECIS_FAKE_LINT_SLEEP": str(sleep),
            "PRECIS_FAKE_LINT_PROBE": "1" if probe else "0",
            "PRECIS_FAKE_LINT_HOLD": "1" if hold else "0",
            **env,
        }
        fh = log.open("w", encoding="utf-8")
        proc = subprocess.Popen(
            [
                _BASH,
                "scripts/ship",
                *flags,
                "-m",
                msg or f"chore(test): ship {wt.name}",
            ],
            cwd=wt,
            env=full_env,
            stdout=fh,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
        )
        return proc, log

    def wait_lint_started(self, wt: Path, timeout: float = 60) -> None:
        marker = self.lintdir / f"{wt.name}.started"
        end = time.monotonic() + timeout
        while not marker.exists():
            assert time.monotonic() < end, f"{wt.name}: lint never started"
            time.sleep(0.1)

    def release(self, wt: Path | None = None) -> None:
        """Let held fake gates (``wt``'s only, else all; later legs too) finish."""
        (self.lintdir / (f"{wt.name}.release" if wt else "release")).touch()

    def lockdir(self) -> Path:
        return self.primary / ".git" / "precis-ship.lock.d"


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[Rig]:
    r = Rig(tmp_path)
    yield r
    r.release()  # never leave a held fake gate running after a failed test


def _finish(proc: subprocess.Popen[str], log: Path, timeout: float = 120) -> str:
    rc = proc.wait(timeout=timeout)
    out = log.read_text(encoding="utf-8")
    assert rc == 0, f"ship exited {rc}:\n{out[-3000:]}"
    return out


def _tree_files(rig: Rig, ref: str = "origin/main") -> set[str]:
    return set(rig.g(rig.primary, "ls-tree", "-r", "--name-only", ref).splitlines())


def test_two_quick_ships_overlap_their_lint(rig: Rig) -> None:
    """Both land; both lints are in flight at once (lint is unlocked).

    Held gates make the overlap structural rather than a wall-time ratio: both
    lints have started before either is allowed to finish, which could not
    happen if one ship held the lock across its lint.
    """
    a = rig.worktree("a", {"a.txt": "a\n"})
    b = rig.worktree("b", {"b.txt": "b\n"})

    pa, la = rig.ship(a, "--quick", hold=True)
    pb, lb = rig.ship(b, "--quick", hold=True)
    rig.wait_lint_started(a)
    rig.wait_lint_started(b)
    assert not (rig.lintdir / "a.finished").exists()
    assert not (rig.lintdir / "b.finished").exists()
    # Staggered so the two final sections cannot meet: a lock wait in either
    # log could then only mean the lock was held across a lint.
    rig.release(a)
    out_a = _finish(pa, la)
    rig.release(b)
    out_b = _finish(pb, lb)

    assert {"a.txt", "b.txt"} <= _tree_files(rig)
    assert "waiting for the ship lock" not in out_a + out_b


def test_lock_dir_absent_while_lint_runs(rig: Rig) -> None:
    wt = rig.worktree("probe", {"p.txt": "p\n"})
    p, log = rig.ship(wt, "--quick", hold=True, probe=True)
    probes_file = rig.lintdir / "probe.probes"
    end = time.monotonic() + 60
    lockseen = rig.lintdir / "probe.lockseen"
    while not lockseen.exists() and not (
        probes_file.exists()
        and len(probes_file.read_text(encoding="utf-8").splitlines()) >= 5
    ):
        assert time.monotonic() < end, "the probe never ran (vacuous pass)"
        time.sleep(0.1)
    rig.release()
    out = _finish(p, log)
    probes = (rig.lintdir / "probe.probes").read_text(encoding="utf-8").splitlines()
    assert len(probes) >= 5, "the probe never ran (vacuous pass)"
    assert not (rig.lintdir / "probe.lockseen").exists(), out
    assert "p.txt" in _tree_files(rig)
    assert not rig.lockdir().exists()  # released after the ship, too


def test_await_follows_the_lock_holder_not_a_refused_sibling(rig: Rig) -> None:
    """gr564499: a second scripts/ship in the same worktree is refused by
    the per-worktree lock — it must not write the --await state record, or
    --await reports the refused run's error while the real ship runs."""
    wt = rig.worktree("await-own", {"ao.txt": "ao\n"})
    state = rig.root / "ship.state"
    pa, la = rig.ship(wt, "--quick", hold=True, PRECIS_SHIP_STATE_FILE=str(state))
    rig.wait_lint_started(wt)
    # The squatter: same worktree, refused at the per-worktree lock.
    pb, lb = rig.ship(wt, "--quick", sleep=1, PRECIS_SHIP_STATE_FILE=str(state))
    assert pb.wait(timeout=120) != 0
    # --await must still be waiting on the ACTIVE run: 124 = still running
    # at --timeout, not the refused sibling's done/error record.
    await_env = {**os.environ, "PRECIS_SHIP_STATE_FILE": str(state)}
    proc = subprocess.run(
        [_BASH, "scripts/ship", "--await", "--timeout", "8"],
        cwd=wt,
        env=await_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 124, proc.stdout + proc.stderr
    assert "status=running" in state.read_text(encoding="utf-8")
    rig.release()
    _finish(pa, la)
    # And once the real run lands, --await returns ITS verdict.
    proc = subprocess.run(
        [_BASH, "scripts/ship", "--await", "--timeout", "8"],
        cwd=wt,
        env=await_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SHIP_STATUS: shipped" in proc.stdout


@pytest.mark.parametrize("quiet", [False, True], ids=["verbose", "quiet-wrapper"])
def test_sigterm_mid_gate_never_awaits_as_shipped(rig: Rig, quiet: bool) -> None:
    """gr626879: SIGTERM to a ship waiting on its gate must not leave a
    ``done / exit=0 / shipped`` record. A signal-killed bash runs its EXIT
    trap with the last command's status (0), which the state writer took
    for success; --await then replayed ``SHIP_STATUS: shipped`` / exit 0
    with nothing merged. The run must read as interrupted (143), distinct
    from a landed ship, and origin/main must not move."""
    wt = rig.worktree("termed", {"tm.txt": "tm\n"})
    state = rig.root / "ship.state"
    main0 = rig.origin_ref("main")
    p, log = rig.ship(
        wt,
        "--quick",
        hold=True,
        PRECIS_SHIP_STATE_FILE=str(state),
        PRECIS_SHIP_VERBOSE="0" if quiet else "1",
    )
    rig.wait_lint_started(wt)
    p.terminate()
    p.wait(timeout=60)
    # The wrapper forwards TERM to the inner run, which dies asynchronously.
    end = time.monotonic() + 60
    while "status=done" not in (
        state.read_text(encoding="utf-8") if state.exists() else ""
    ):
        assert time.monotonic() < end, "no done record after SIGTERM"
        time.sleep(0.1)
    rig.release()  # let the orphaned fake gate finish; nothing to merge
    record = state.read_text(encoding="utf-8")
    assert "exit=0" not in record, record
    assert "SHIP_STATUS: shipped" not in record, record
    assert "exit=143" in record and "interrupted=1" in record, record
    proc = subprocess.run(
        [_BASH, "scripts/ship", "--await", "--timeout", "8"],
        cwd=wt,
        env={**os.environ, "PRECIS_SHIP_STATE_FILE": str(state)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 143, proc.stdout + proc.stderr
    assert "SHIP_STATUS: shipped" not in proc.stdout
    assert "SHIP_STATUS: error" in proc.stdout
    assert rig.origin_ref("main") == main0
    assert "tm.txt" not in _tree_files(rig)
    assert not rig.lockdir().exists()


def test_quick_lost_race_forward_merges_and_lands(rig: Rig) -> None:
    wt = rig.worktree("q", {"q.txt": "q\n"})
    p, log = rig.ship(wt, "--quick", hold=True)
    rig.wait_lint_started(wt)
    racer_sha = rig.race({"racer.txt": "r\n"})
    rig.release()
    out = _finish(p, log)
    assert "forward-merged over 1 commits (lint not re-run)" in out
    assert {"q.txt", "racer.txt"} <= _tree_files(rig)
    msg = rig.g(rig.origin, "log", "-1", "--format=%B", "refs/heads/main")
    assert re.search(
        r"^Gate: lint only; forward-merged over 1 commits; linted base [0-9a-f]{40}$",
        msg,
        re.M,
    ), msg
    assert rig.g(rig.origin, "rev-parse", "refs/heads/main^") == racer_sha
    assert not rig.lockdir().exists()


def test_checked_ship_runs_lint_and_selection(rig: Rig) -> None:
    """--checked = pre-qland lint + the impacted-tests selection in one extra
    gate leg (the fake gate counts two runs), then the --quick merge
    machinery and the PARTIALLY TESTED banner."""
    wt = rig.worktree("chk", {"chk.txt": "c\n"})
    p, log = rig.ship(wt, "--checked", sleep=1)
    out = _finish(p, log)
    runs = (rig.lintdir / "chk.runs").read_text(encoding="utf-8").count("run")
    assert runs == 2, out  # lint leg + selected-pytest leg
    assert "checked gate" in out and "PARTIALLY TESTED" in out
    assert "chk.txt" in _tree_files(rig)


def test_checked_lost_race_trailer_names_the_selection(rig: Rig) -> None:
    """A forward-merged --checked land must not read as 'lint only' in the
    squash trailer — git log is how a reader tells what actually gated."""
    wt = rig.worktree("qc", {"qc.txt": "q\n"})
    p, log = rig.ship(wt, "--checked", hold=True)
    rig.wait_lint_started(wt)
    rig.race({"racer.txt": "r\n"})
    rig.release()
    out = _finish(p, log)
    assert "forward-merged over 1 commits (lint not re-run)" in out
    msg = rig.g(rig.origin, "log", "-1", "--format=%B", "refs/heads/main")
    assert re.search(
        r"^Gate: lint \+ selected pytest; forward-merged over 1 commits; linted base [0-9a-f]{40}$",
        msg,
        re.M,
    ), msg


def _ship_no_m(rig: Rig, wt: Path, *flags: str) -> tuple[int, str]:
    """A --quick-family ship that resolves its message from the branch
    commit (rig.ship always passes -m)."""
    log = rig.root / f"{wt.name}.log"
    fh = log.open("w", encoding="utf-8")
    proc = subprocess.run(
        [_BASH, "scripts/ship", *flags],
        cwd=wt,
        env={**rig.env, "PRECIS_FAKE_LINT_SLEEP": "1"},
        stdout=fh,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    fh.close()
    return proc.returncode, log.read_text(encoding="utf-8")


def test_quick_ship_keeps_the_branch_commit_footer(rig: Rig) -> None:
    """gr517803: the squash used to drop a non-Claude builder's trailers and
    substitute a Claude footer (Codex's 98aee0098 landed as d3c1217f5 with
    "Co-Authored-By: Claude"). Kept trailers land verbatim."""
    wt = rig.worktree("trail", {"t.txt": "t\n"})
    rig.g(
        wt,
        "commit",
        "-q",
        "--amend",
        "-m",
        "fix(ship): keep the author footer\n\n"
        "Co-Authored-By: Devin SWE-2 <noreply@cognition.ai>\n"
        "Claude-Session: none (Devin builder, GRIPE_FIX fleet)",
    )
    rc, out = _ship_no_m(rig, wt, "--quick")
    assert rc == 0, out
    msg = rig.g(rig.origin, "log", "-1", "--format=%B", "refs/heads/main")
    assert "Co-Authored-By: Devin SWE-2 <noreply@cognition.ai>" in msg
    assert "Claude-Session: none (Devin builder, GRIPE_FIX fleet)" in msg
    # and no substitute footer was minted on top (rig sets PRECIS_CO_AUTHOR)
    assert "Co-Authored-By: Test <t@example.invalid>" not in msg


def test_quick_ship_mints_the_fallback_footer_only_when_absent(rig: Rig) -> None:
    """The control: a trailerless branch commit still gets the session
    footer (PRECIS_CO_AUTHOR in the rig is Test <t@example.invalid>)."""
    wt = rig.worktree("notrail", {"n.txt": "n\n"})
    rig.g(wt, "commit", "-q", "--amend", "-m", "fix(ship): no trailer at all")
    rc, out = _ship_no_m(rig, wt, "--quick")
    assert rc == 0, out
    msg = rig.g(rig.origin, "log", "-1", "--format=%B", "refs/heads/main")
    assert re.search(r"^Co-Authored-By: Test <t@example\.invalid>$", msg, re.M), msg


def test_quick_ship_m_keeps_the_branch_commit_trailers(rig: Rig) -> None:
    """gr538832: -m resolves the subject but must not drop the branch
    commits' attribution trailers — the squash used to mint only the
    generic Co-Authored-By and the real footer (Claude-Session included)
    never reached main."""
    wt = rig.worktree("mtrail", {"t.txt": "t\n"})
    rig.g(
        wt,
        "commit",
        "-q",
        "--amend",
        "-m",
        "fix(ship): keep the author footer\n\n"
        "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n"
        "Claude-Session: https://claude.ai/code/session_test123",
    )
    p, log = rig.ship(wt, "--quick", sleep=1)  # rig.ship always passes -m
    _finish(p, log)
    msg = rig.g(rig.origin, "log", "-1", "--format=%B", "refs/heads/main")
    assert "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>" in msg
    assert "Claude-Session: https://claude.ai/code/session_test123" in msg
    # and no substitute footer was minted on top (rig sets PRECIS_CO_AUTHOR)
    assert "Co-Authored-By: Test <t@example.invalid>" not in msg


def test_quick_ship_m_merges_attr_trailers_across_commits(rig: Rig) -> None:
    """gr538832 continued: every branch commit contributes its
    Co-Authored-By/Claude-Session, deduped in commit order — and the
    ship-minted WIP snapshot's generic footer is never attribution.
    A dirty .claude/ path is what ship still sweeps into that snapshot
    (non-.claude dirt is refused outright), and under -m the snapshot is
    named after -m, not wip(*) — only the pre-WIP tip bounds it."""
    wt = rig.worktree("m2t", {"t.txt": "t\n"})
    rig.g(
        wt,
        "commit",
        "-q",
        "--amend",
        "-m",
        "fix(ship): part one\n\nCo-Authored-By: Devin SWE-2 <noreply@cognition.ai>",
    )
    (wt / ".claude").mkdir(exist_ok=True)
    (wt / ".claude" / "state.txt").write_text("v1\n", encoding="utf-8")
    rig.g(wt, "add", "-f", ".claude/state.txt")  # .claude/ is gitignored
    rig.g(
        wt,
        "commit",
        "-q",
        "-m",
        "fix(ship): part two\n\n"
        "Co-Authored-By: Devin SWE-2 <noreply@cognition.ai>\n"
        "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>",
    )
    # Dirty tracked .claude/ path: ship sweeps it into the WIP commit.
    (wt / ".claude" / "state.txt").write_text("v2\n", encoding="utf-8")
    p, log = rig.ship(wt, "--quick", sleep=1)
    _finish(p, log)
    msg = rig.g(rig.origin, "log", "-1", "--format=%B", "refs/heads/main")
    assert msg.count("Co-Authored-By: Devin SWE-2 <noreply@cognition.ai>") == 1
    devin = msg.index("Co-Authored-By: Devin SWE-2 <noreply@cognition.ai>")
    claude = msg.index("Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>")
    assert devin < claude, msg
    # The WIP snapshot's footer (PRECIS_CO_AUTHOR) is not attribution.
    assert "Co-Authored-By: Test <t@example.invalid>" not in msg


def test_quick_ship_m_mints_the_fallback_when_branch_has_none(rig: Rig) -> None:
    """Fallback under -m: a branch with no Co-Authored-By anywhere still
    gets the session footer (rig's PRECIS_CO_AUTHOR)."""
    wt = rig.worktree("mnotrail", {"n.txt": "n\n"})
    rig.g(wt, "commit", "-q", "--amend", "-m", "fix(ship): no trailer at all")
    p, log = rig.ship(wt, "--quick", sleep=1)
    _finish(p, log)
    msg = rig.g(rig.origin, "log", "-1", "--format=%B", "refs/heads/main")
    assert re.search(r"^Co-Authored-By: Test <t@example\.invalid>$", msg, re.M), msg


def test_quiet_status_names_a_failed_local_main_sync(rig: Rig) -> None:
    """gr538832 tail: a dirty primary makes the best-effort local-main ff
    fail with "would be overwritten by merge", but the run exits 0 — the
    derived token read a clean ship. The log's own SHIP_STATUS line must
    name the degraded step (quiet_epilogue prefers it over deriving)."""
    wt = rig.worktree("desync", {"collide.txt": "landed\n"})
    (rig.primary / "collide.txt").write_text(
        "local\n", encoding="utf-8"
    )  # the ff into primary must fail on this untracked file
    p, log = rig.ship(wt, "--quick", sleep=1, PRECIS_SHIP_VERBOSE="0")
    rc = p.wait(timeout=120)
    out = log.read_text(encoding="utf-8")
    assert rc == 0, out
    assert "collide.txt" in _tree_files(rig)  # the land itself did happen
    assert "would be overwritten by merge" in out  # git's error, echoed by the epilogue
    inner_log = Path(out.splitlines()[0].removeprefix("log: "))
    assert "WARNING: primary main not fast-forwarded" in inner_log.read_text(
        encoding="utf-8"
    )
    # The token the desk sees names the degraded step, not a bare "shipped".
    assert re.search(
        r"SHIP_STATUS: shipped — local main not fast-forwarded "
        r"\(primary dirty or diverged\)",
        out,
    ), out


#: What the real renderer prints (stderr) on a stale mirror.
_HOOKS_STALE = (
    "echo 'stale .devin/hooks.v1.json — next=scripts/gen-devin-hooks render' >&2\n"
)


def _stage_hooks_mirror(wt: Path, stub_rc: int, say: str = "") -> None:
    """The .claude/.devin mirror pair as the real repo tracks it, with a
    stub gen-devin-hooks whose exit code is the verdict and ``say`` its
    output."""
    (wt / ".claude").mkdir(exist_ok=True)
    (wt / ".claude" / "settings.json").write_text('{"hooks": {}}\n', encoding="utf-8")
    (wt / ".devin").mkdir(exist_ok=True)
    (wt / ".devin" / "hooks.v1.json").write_text("{}\n", encoding="utf-8")
    stub = wt / "scripts" / "gen-devin-hooks"
    stub.write_text(f"#!/bin/sh\n{say}exit {stub_rc}\n", encoding="utf-8")
    stub.chmod(0o755)


def test_quick_ship_refuses_a_stale_devin_hooks_mirror(rig: Rig) -> None:
    """gr517403: render --check belongs to the --quick lint on EVERY diff
    class — .claude/settings.json is in the docs-only set, so the check runs
    before the docs/code lint split, or the mirror drift keeps slipping."""
    wt = rig.worktree("hook", {"h.txt": "h\n"})
    _stage_hooks_mirror(wt, 1, _HOOKS_STALE)
    rig.g(wt, "add", "-f", ".claude/settings.json")
    rig.g(wt, "add", ".devin/hooks.v1.json", "scripts/gen-devin-hooks")
    # amend, not a second commit: a 2-commit branch dies earlier at
    # message resolution ("different type(scope) prefixes") and never
    # reaches the lint step under test.
    rig.g(wt, "commit", "-q", "--amend", "-m", "chore(test): stale mirror")
    rc, out = _ship_no_m(rig, wt, "--quick")
    assert rc != 0, out
    assert "hooks.v1.json is stale" in out
    assert "next=scripts/gen-devin-hooks render" in out
    # died before any gate leg ran
    assert not (rig.lintdir / "hook.started").exists()


def test_quick_ship_names_a_hooks_renderer_that_could_not_run(rig: Rig) -> None:
    """gr551238: `uv run --frozen` failing (no rdkit wheel for the cp315 uv
    picked) exited non-zero and was reported as a stale mirror. Still a
    refusal, but it must name the launcher failure, not staleness."""
    wt = rig.worktree("hookuv", {"h.txt": "h\n"})
    _stage_hooks_mirror(
        wt, 1, "echo 'error: Distribution `rdkit` has no wheel for cp315' >&2\n"
    )
    rig.g(wt, "add", "-f", ".claude/settings.json")
    rig.g(wt, "add", ".devin/hooks.v1.json", "scripts/gen-devin-hooks")
    rig.g(wt, "commit", "-q", "--amend", "-m", "chore(test): uv fails")
    rc, out = _ship_no_m(rig, wt, "--quick")
    assert rc != 0, out
    assert "gen-devin-hooks could not run (not a staleness verdict)" in out, out
    assert "no wheel for cp315" in out, out
    assert "hooks.v1.json is stale" not in out, out
    assert not (rig.lintdir / "hookuv.started").exists()


def test_quick_ship_passes_a_fresh_devin_hooks_mirror(rig: Rig) -> None:
    """The control: an exit-0 check never blocks the lint."""
    wt = rig.worktree("hookok", {"h.txt": "h\n"})
    _stage_hooks_mirror(wt, 0)
    rig.g(wt, "add", "-f", ".claude/settings.json")
    rig.g(wt, "add", ".devin/hooks.v1.json", "scripts/gen-devin-hooks")
    rig.g(wt, "commit", "-q", "--amend", "-m", "chore(test): fresh mirror")
    rc, out = _ship_no_m(rig, wt, "--quick")
    assert rc == 0, out
    assert "h.txt" in _tree_files(rig)


@pytest.mark.parametrize(
    "flags",
    [["--checked", "--impacted"], ["--checked", "--remote"], ["--checked", "--full"]],
)
def test_checked_refuses_other_gates(rig: Rig, flags: list[str]) -> None:
    wt = rig.worktree("badcombo", {"b.txt": "b\n"})
    proc = subprocess.run(
        [_BASH, "scripts/ship", *flags, "-m", "chore(test): x"],
        cwd=wt,
        env=rig.env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 2
    assert "--checked" in proc.stdout + proc.stderr


def test_budget_exhausted_full_gate_lands_without_pin(rig: Rig) -> None:
    wt = rig.worktree("f", {"f.txt": "f\n"})
    p, log = rig.ship(wt, hold=True, PRECIS_SHIP_MAX_ATTEMPTS="1")
    rig.wait_lint_started(wt)
    racer_sha = rig.race({"racer.txt": "r\n"})
    rig.release()
    out = _finish(p, log)
    assert "not a deploy warrant" in out
    assert "merged forward over 1 commits" in out
    assert not (wt / ".ship-sha").exists()
    assert rig.origin_ref("gated") == rig.gated0, "origin/gated moved"
    assert {"f.txt", "racer.txt"} <= _tree_files(rig)
    msg = rig.g(rig.origin, "log", "-1", "--format=%B", "refs/heads/main")
    assert re.search(
        r"^Gate: forward-merged over 1 commits; tested base [0-9a-f]{40}$", msg, re.M
    ), msg
    assert rig.g(rig.origin, "rev-parse", "refs/heads/main^") == racer_sha
    assert not rig.lockdir().exists()


def test_no_tests_flag_is_rejected(rig: Rig) -> None:
    """--no-tests is gone: --quick IS the lint-only lane, --checked adds the
    impacted selection — an unknown flag must die at parse time."""
    wt = rig.worktree("nt", {"nt.py": "x = 1\n"})
    proc = subprocess.run(
        [_BASH, "scripts/ship", "--quick", "--no-tests", "-m", "chore(test): x"],
        cwd=wt,
        env=rig.env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 2
    assert "unknown flag --no-tests" in proc.stdout + proc.stderr


def test_checked_empty_selection_refuses(rig: Rig) -> None:
    """A selector that returns nothing on a non-empty diff is broken — the
    checked lane refuses rather than shipping an untested tree."""
    sel = rig.root / "sel.txt"
    sel.write_text("testmon=0\n", encoding="utf-8")
    wt = rig.worktree("emp", {"emp.py": "x = 1\n"})
    p, log = rig.ship(wt, "--checked", sleep=1, PRECIS_IMPACTED_STUB=str(sel))
    rc = p.wait(timeout=120)
    out = log.read_text(encoding="utf-8")
    assert rc != 0, out
    assert "selected nothing" in out
    assert not rig.lockdir().exists()


def test_checked_full_selection_refuses(rig: Rig) -> None:
    """A harness/schema diff has no honest subset: the selector answers
    FULL and --checked points at the heavier lanes."""
    sel = rig.root / "sel.txt"
    sel.write_text("FULL\n", encoding="utf-8")
    wt = rig.worktree("ful", {"ful.py": "x = 1\n"})
    p, log = rig.ship(wt, "--checked", sleep=1, PRECIS_IMPACTED_STUB=str(sel))
    rc = p.wait(timeout=120)
    out = log.read_text(encoding="utf-8")
    assert rc != 0, out
    assert "selector answers FULL" in out
    assert "--full" in out
    assert not rig.lockdir().exists()


def test_checked_selector_failure_refuses(rig: Rig) -> None:
    sel = rig.root / "missing.txt"  # the stub cats this; absent -> cat exits 1
    wt = rig.worktree("sf", {"sf.py": "x = 1\n"})
    p, log = rig.ship(wt, "--checked", sleep=1, PRECIS_IMPACTED_STUB=str(sel))
    rc = p.wait(timeout=120)
    out = log.read_text(encoding="utf-8")
    assert rc != 0, out
    assert "cannot compute the checked selection" in out
    assert not rig.lockdir().exists()


def test_gate_network_failure_is_not_a_lint_red(rig: Rig) -> None:
    """gr496615: a dead package-index route inside the gate is a NETWORK
    failure on a distinct exit path (rc 68, the unreachable host named) —
    never "pre-qland lint is RED"."""
    wt = rig.worktree("net", {"net.txt": "n\n"})
    p, log = rig.ship(wt, "--quick", sleep=1, PRECIS_FAKE_LINT_NETFAIL="1")
    rc = p.wait(timeout=120)
    out = log.read_text(encoding="utf-8")
    assert rc == 68, out
    assert "NETWORK failure" in out
    assert "pypi.invalid" in out
    assert "lint is RED" not in out
    assert not rig.lockdir().exists()


def test_gate_plain_failure_stays_a_lint_red(rig: Rig) -> None:
    """Control for the split: a red with no fetch signature keeps the
    ordinary die path — the network check must not blanket-relabel."""
    wt = rig.worktree("red", {"red.txt": "r\n"})
    p, log = rig.ship(wt, "--quick", sleep=1, PRECIS_FAKE_LINT_FAIL="1")
    rc = p.wait(timeout=120)
    out = log.read_text(encoding="utf-8")
    assert rc == 1, out
    assert "pre-qland lint is RED" in out
    assert "NETWORK failure" not in out


def test_exact_land_full_gate_pins_and_has_no_trailer(rig: Rig) -> None:
    """Control for the test above: with no race the pin IS written."""
    wt = rig.worktree("c", {"c.txt": "c\n"})
    p, log = rig.ship(wt, sleep=1, PRECIS_SHIP_MAX_ATTEMPTS="1")
    out = _finish(p, log)
    sha = rig.origin_ref("main")
    assert (wt / ".ship-sha").read_text(encoding="utf-8").strip() == sha
    assert rig.origin_ref("gated") == sha, out
    msg = rig.g(rig.origin, "log", "-1", "--format=%B", "refs/heads/main")
    assert "Gate:" not in msg
    assert "not a deploy warrant" not in out


def test_race_retry_prints_budget_and_elapsed(rig: Rig) -> None:
    """A full-gate loss with budget left re-gates (unlocked) and says what's left."""
    wt = rig.worktree("r", {"r.txt": "r\n"})
    p, log = rig.ship(wt, hold=True, PRECIS_SHIP_MAX_ATTEMPTS="2")
    rig.wait_lint_started(wt)
    rig.race({"racer.txt": "r\n"})
    rig.release()
    out = _finish(p, log)
    assert re.search(r"race budget: 1 of 2 attempts left; elapsed \d+m ?\d+s", out), out
    assert "not a deploy warrant" not in out  # the re-gate landed it exactly
    assert (wt / ".ship-sha").exists()


def test_migration_number_collision_with_merged_range_dies(rig: Rig) -> None:
    """The in-lock backstop with the auto-renumber off (PRECIS_SHIP_RENUMBER=0):
    the collision the merged-in range introduces still refuses, main unchanged."""
    wt = rig.worktree(
        "m", {"src/precis/migrations/0002_ours.sql": "select 2;\n", "m.txt": "m\n"}
    )
    p, log = rig.ship(
        wt, hold=True, PRECIS_SHIP_MAX_ATTEMPTS="1", PRECIS_SHIP_RENUMBER="0"
    )
    rig.wait_lint_started(wt)
    racer_sha = rig.race({"src/precis/migrations/0002_theirs.sql": "select 3;\n"})
    rig.release()
    rc = p.wait(timeout=120)
    out = log.read_text(encoding="utf-8")
    assert rc != 0, out
    assert "migration number collision" in out, out
    assert "0002_ours.sql" in out and "0002_theirs.sql" in out
    assert rig.origin_ref("main") == racer_sha, "main must be unchanged"
    assert not rig.lockdir().exists(), "the lock must be released after the die"


def test_migration_collision_in_the_lock_window_is_renumbered(rig: Rig) -> None:
    """gr627889: a sibling lands 0002 while our lint runs (after the sync-time
    check, so only the in-lock forward merge sees it). The add is renumbered to
    0003 against the tip being merged in, the stem rewritten, and the ship
    lands instead of dying and burning a retry."""
    wt = rig.worktree(
        "m",
        {
            "src/precis/migrations/0002_ours.sql": "-- 0002_ours.sql\nselect 2;\n",
            "m.txt": "m\n",
        },
    )
    p, log = rig.ship(wt, "--quick", hold=True)
    rig.wait_lint_started(wt)
    rig.race({"src/precis/migrations/0002_theirs.sql": "select 3;\n"})
    rig.release()
    out = _finish(p, log)
    assert "renumbered stale migration mint at land: 0002→0003" in out, out
    files = _tree_files(rig)
    assert "src/precis/migrations/0002_theirs.sql" in files
    assert "src/precis/migrations/0003_ours.sql" in files
    assert "src/precis/migrations/0002_ours.sql" not in files
    sql = rig.g(rig.primary, "show", "origin/main:src/precis/migrations/0003_ours.sql")
    assert sql == "-- 0003_ours.sql\nselect 2;"
    assert not rig.lockdir().exists()


def test_two_branches_minting_the_same_number_both_land(rig: Rig) -> None:
    """The factory shape: two builder slices mint 0002_x / 0002_y off the same
    main. The first lands as minted; the second is renumbered to 0003 and
    passes — no hand renumber, no merge commit."""
    a = rig.worktree("a", {"src/precis/migrations/0002_x.sql": "-- 0002_x.sql\n"})
    b = rig.worktree("b", {"src/precis/migrations/0002_y.sql": "-- 0002_y.sql\n"})
    pa, la = rig.ship(a, "--quick", sleep=1)
    _finish(pa, la)
    pb, lb = rig.ship(b, "--quick", sleep=1)
    out = _finish(pb, lb)
    assert "renumbered stale migration mint at land: 0002→0003" in out, out
    files = _tree_files(rig)
    assert "src/precis/migrations/0002_x.sql" in files
    assert "src/precis/migrations/0003_y.sql" in files
    assert "src/precis/migrations/0002_y.sql" not in files
    sql = rig.g(rig.primary, "show", "origin/main:src/precis/migrations/0003_y.sql")
    assert sql == "-- 0003_y.sql"


def test_migration_already_on_main_under_the_same_name_is_not_renumbered(
    rig: Rig,
) -> None:
    """A sibling lands a migration of the same number AND name while our lint
    runs (in the lock window; at sync time git's own add/add rebase conflict
    already refuses it). Renumbering ours would mint a duplicate of it, so the
    in-lock renumber refuses, nothing is pushed and the file is left alone."""
    wt = rig.worktree("m", {"src/precis/migrations/0002_same.sql": "select 2;\n"})
    p, log = rig.ship(wt, "--quick", hold=True)
    rig.wait_lint_started(wt)
    racer_sha = rig.race({"src/precis/migrations/0002_same.sql": "select 3;\n"})
    rig.release()
    rc = p.wait(timeout=120)
    out = log.read_text(encoding="utf-8")
    assert rc != 0, out
    assert "already on" in out and "0002_same.sql" in out, out
    assert rig.origin_ref("main") == racer_sha
    assert (wt / "src/precis/migrations/0002_same.sql").exists()
    assert not (wt / "src/precis/migrations/0003_same.sql").exists()
    assert not rig.lockdir().exists()


def test_branch_with_a_merge_commit_lands_under_the_squash_subject(rig: Rig) -> None:
    """gr627889: a builder resolves a collision with a merge commit whose
    subject is not type(scope). The land squashes the branch anyway, so the
    merge subject never reaches the lint: main gets one commit under the
    squash subject."""
    wt = rig.worktree("m", {"m.txt": "m\n"})
    rig.race({"racer.txt": "r\n"})
    rig.g(wt, "fetch", "-q", "origin", "main")
    rig.g(
        wt,
        "merge",
        "-q",
        "--no-ff",
        "-m",
        "Merge origin/main into slice/9",
        "origin/main",
    )
    assert rig.g(wt, "rev-list", "--merges", "--count", "origin/main..HEAD") != "0"
    p, log = rig.ship(wt, "--quick", sleep=1, msg="fix(ship): land past a merge")
    _finish(p, log)
    assert rig.g(rig.origin, "log", "-1", "--format=%s", "refs/heads/main") == (
        "fix(ship): land past a merge"
    )
    assert {"m.txt", "racer.txt"} <= _tree_files(rig)


def test_migrations_are_numbered_per_plugin_dir(rig: Rig) -> None:
    """0016 in precis_se vs 0016 in precis_chem is two ledgers, not a collision."""
    wt = rig.worktree("plug", {"src/precis_se/migrations/0016_a.sql": "select 1;\n"})
    p, log = rig.ship(wt, hold=True, PRECIS_SHIP_MAX_ATTEMPTS="1")
    rig.wait_lint_started(wt)
    rig.race({"src/precis_chem/migrations/0016_b.sql": "select 2;\n"})
    rig.release()
    out = _finish(p, log)
    assert "migration number collision" not in out
    assert {
        "src/precis_se/migrations/0016_a.sql",
        "src/precis_chem/migrations/0016_b.sql",
    } <= _tree_files(rig)


def test_stale_migration_mint_dies_naming_the_next_free_number(rig: Rig) -> None:
    """gr489414: the 0216 double-mint. The sibling's 0002 lands BEFORE our
    ship runs — by sync time the collision is inside our merge-base, outside
    the in-lock guard's window; with the auto-renumber off
    (PRECIS_SHIP_RENUMBER=0) the stale-mint check refuses and names
    origin/main's next free number."""
    wt = rig.worktree(
        "m", {"src/precis/migrations/0002_ours.sql": "select 2;\n", "m.txt": "m\n"}
    )
    racer_sha = rig.race({"src/precis/migrations/0002_theirs.sql": "select 3;\n"})
    p, log = rig.ship(wt, "--quick", sleep=1, PRECIS_SHIP_RENUMBER="0")
    rc = p.wait(timeout=120)
    out = log.read_text(encoding="utf-8")
    assert rc != 0, out
    assert "migration number collision" in out, out
    assert "0002_ours.sql" in out and "0002_theirs.sql" in out
    assert "0003" in out, "the refusal must print origin/main's next free number"
    assert rig.origin_ref("main") == racer_sha, "main must be unchanged"
    assert not rig.lockdir().exists()


def test_stale_migration_mint_is_renumbered_at_land(rig: Rig) -> None:
    """gr609593: the same double-mint, default settings. The sibling took 0002
    first; our added 0002_ours.sql is git-mv-ed to main's next free 0003, the
    file stem is rewritten wherever this branch names it (its own header, a
    docstring), a renumber commit is made, and the ship lands."""
    wt = rig.worktree(
        "m",
        {
            "src/precis/migrations/0002_ours.sql": "-- 0002_ours.sql\nselect 2;\n"
            "-- End of 0002_ours.sql\n",
            "src/precis/ops.py": '"""Migration ``0002_ours.sql`` adds it."""\n',
        },
    )
    rig.race({"src/precis/migrations/0002_theirs.sql": "select 3;\n"})
    p, log = rig.ship(wt, "--quick", sleep=1)
    out = _finish(p, log)
    assert "renumbered stale migration mint at land: 0002→0003" in out, out
    files = _tree_files(rig)
    assert "src/precis/migrations/0003_ours.sql" in files
    assert "src/precis/migrations/0002_ours.sql" not in files
    assert "src/precis/migrations/0002_theirs.sql" in files  # main's untouched
    sql = rig.g(rig.primary, "show", "origin/main:src/precis/migrations/0003_ours.sql")
    assert sql == "-- 0003_ours.sql\nselect 2;\n-- End of 0003_ours.sql"
    ops = rig.g(rig.primary, "show", "origin/main:src/precis/ops.py")
    assert "``0003_ours.sql``" in ops and "0002_ours" not in ops
    # the renumber commit itself is squashed into the landed commit


def test_two_stale_migration_mints_renumber_in_order(rig: Rig) -> None:
    """Both adds shift by one, ascending, with no chaining of the stem
    rewrite (0003_b -> 0004_b must not be hit by 0002_a -> 0003_a)."""
    wt = rig.worktree(
        "m",
        {
            "src/precis/migrations/0002_a.sql": "select 2;\n",
            "src/precis/migrations/0003_b.sql": "select 3;\n",
            "notes.txt": "0002_a then 0003_b\n",
        },
    )
    rig.race({"src/precis/migrations/0002_theirs.sql": "select 9;\n"})
    p, log = rig.ship(wt, "--quick", sleep=1)
    _finish(p, log)
    assert {
        "src/precis/migrations/0003_a.sql",
        "src/precis/migrations/0004_b.sql",
    } <= _tree_files(rig)
    notes = rig.g(rig.primary, "show", "origin/main:notes.txt")
    assert notes == "0003_a then 0004_b"


def test_migration_number_above_next_free_is_renumbered(rig: Rig) -> None:
    """A gap mint is the same stale-base tell: 0003 against main's 0001 means
    the branch minted off a tree that predates main's current tip — or typed
    a number by hand. It lands as 0002."""
    wt = rig.worktree("m", {"src/precis/migrations/0003_gap.sql": "select 2;\n"})
    p, log = rig.ship(wt, "--quick", sleep=1)
    _finish(p, log)
    files = _tree_files(rig)
    assert "src/precis/migrations/0002_gap.sql" in files
    assert "src/precis/migrations/0003_gap.sql" not in files


def test_gap_mint_with_a_sealed_migration_edit_still_refuses(rig: Rig) -> None:
    """Ambiguous: the branch also edits a migration already on main. That is
    not ours to renumber around — refuse exactly as before, nothing moved.
    The sealed-edit guard (gr632897) normally refuses first; the override
    env (deliberate ledger repair) reaches the mint guard's own check."""
    wt = rig.worktree(
        "m",
        {
            "src/precis/migrations/0003_gap.sql": "select 2;\n",
            "src/precis/migrations/0001_init.sql": "select 1; -- edited\n",
        },
    )
    p, log = rig.ship(
        wt, "--quick", sleep=1, PRECIS_SHIP_ALLOW_SEALED_MIGRATION_EDIT="1"
    )
    rc = p.wait(timeout=120)
    out = log.read_text(encoding="utf-8")
    assert rc != 0, out
    assert "next free number" in out and "0002" in out, out
    assert "not auto-renumbered" in out and "0001_init.sql" in out, out
    assert "0003_gap.sql" not in _tree_files(rig)  # never landed
    assert (wt / "src/precis/migrations/0003_gap.sql").exists()  # not moved


def test_stale_mint_with_duplicate_numbers_still_refuses(rig: Rig) -> None:
    """Ambiguous: two of our adds share a number — which is the 'real' one is
    the author's call. Refuse; the files stay where they are."""
    wt = rig.worktree(
        "m",
        {
            "src/precis/migrations/0003_a.sql": "select 2;\n",
            "src/precis/migrations/0003_b.sql": "select 3;\n",
        },
    )
    p, log = rig.ship(wt, "--quick", sleep=1)
    rc = p.wait(timeout=120)
    out = log.read_text(encoding="utf-8")
    assert rc != 0, out
    assert "next free number" in out, out
    assert "not auto-renumbered" not in out  # refused before the renumber path
    assert (wt / "src/precis/migrations/0003_a.sql").exists()
    assert (wt / "src/precis/migrations/0003_b.sql").exists()


def test_contiguous_migrations_at_next_free_land(rig: Rig) -> None:
    """Control: numbers that ARE main's next free (a two-migration branch
    minted off current main) must not trip the guard."""
    wt = rig.worktree(
        "m",
        {
            "src/precis/migrations/0002_a.sql": "select 2;\n",
            "src/precis/migrations/0003_b.sql": "select 3;\n",
        },
    )
    p, log = rig.ship(wt, "--quick", sleep=1)
    _finish(p, log)
    assert {
        "src/precis/migrations/0002_a.sql",
        "src/precis/migrations/0003_b.sql",
    } <= _tree_files(rig)


def test_new_plugin_ledger_mints_at_any_start(rig: Rig) -> None:
    """A migrations/ dir main has never seen has no number to fork — the
    branch's own mint starts the ledger (keeps the 0016-style plugin-dir
    convention of test_migrations_are_numbered_per_plugin_dir legal)."""
    wt = rig.worktree(
        "newplug", {"src/precis_new/migrations/0016_a.sql": "select 1;\n"}
    )
    p, log = rig.ship(wt, "--quick", sleep=1)
    _finish(p, log)
    assert "src/precis_new/migrations/0016_a.sql" in _tree_files(rig)


def test_shared_origin_main_ref_moved_after_the_in_lock_fetch_cannot_revert(
    rig: Rig,
) -> None:
    """A sibling's fetch moves the SHARED refs/remotes/origin/main right after
    our in-lock ancestor check. The section must stay keyed to the tip it
    fetched: landing on top of the sibling-fetched M2 (which HEAD lacks) would
    revert M2. (The shim fires after the first `merge-base --is-ancestor` under
    the lock; reading origin/main after that check reproduces the bug.)"""
    real_git = shutil.which("git")
    assert real_git
    shimdir = rig.root / "gitshim"
    shimdir.mkdir()
    mark = rig.root / "shim.fired"
    shim = shimdir / "git"
    shim.write_text(
        f"""#!/bin/bash
"{real_git}" "$@"
rc=$?
if [ "${{1:-}}" = merge-base ] && [ "${{2:-}}" = --is-ancestor ] && [ ! -e "{mark}" ] && [ -d "{rig.primary}/.git/precis-ship.lock.d" ]; then
    : > "{mark}"
    (
        cd "{rig.racer}" || exit 0
        unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE
        "{real_git}" fetch -q origin main && "{real_git}" reset -q --hard origin/main
        echo m2 > m2.txt
        "{real_git}" add -A && "{real_git}" commit -q -m "M2 (sibling push)" \\
            && "{real_git}" push -q origin HEAD:main
        # a sibling worktree's unlocked fetch: moves the shared tracking ref
        cd "{rig.primary}" && "{real_git}" fetch -q origin main
    )
fi
exit $rc
""",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    wt = rig.worktree("m2", {"m2_ours.txt": "o\n"})
    p, log = rig.ship(
        wt,
        "--quick",
        sleep=1,
        PATH=f"{shimdir}{os.pathsep}{rig.env['PATH']}",
    )
    out = _finish(p, log)
    assert mark.exists(), "the shim never fired (vacuous pass)"
    files = _tree_files(rig)
    assert {"m2_ours.txt", "m2.txt"} <= files, f"M2 was reverted: {sorted(files)}"
    assert "in-lock try 1/5" in out, out  # the stale lease lost, then it re-merged
    main = rig.origin_ref("main")
    assert rig.g(rig.origin, "log", "--format=%s", main).count("M2 (sibling push)") == 1


def test_non_cas_push_failure_dies_at_once(rig: Rig) -> None:
    wt = rig.worktree("hookfail", {"hf.txt": "h\n"})
    hook = rig.primary / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(
        "#!/bin/sh\nwhile read l ls r rs; do\n"
        '  [ "$r" = refs/heads/main ] && { echo "policy hook says no" >&2; exit 1; }\n'
        "done\nexit 0\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)
    p, log = rig.ship(wt, "--quick", sleep=1)
    rc = p.wait(timeout=120)
    out = log.read_text(encoding="utf-8")
    assert rc != 0, out
    assert "for a reason other than a lost race" in out, out
    assert "policy hook says no" in out
    assert "in-lock try" not in out, "a non-CAS failure must not be retried"
    assert "hf.txt" not in _tree_files(rig)
    assert not rig.lockdir().exists()


def test_safe_fetch_on_both_sides_refuses_the_forward_merge(rig: Rig) -> None:
    wt = rig.worktree("s", {"src/precis/utils/safe_fetch.py": "X = 1\n"})
    p, log = rig.ship(wt, "--quick", hold=True)
    rig.wait_lint_started(wt)
    racer_sha = rig.race({"src/precis/utils/safe_fetch.py": "X = 2\n"})
    rig.release()
    rc = p.wait(timeout=120)
    out = log.read_text(encoding="utf-8")
    assert rc != 0, out
    assert "safe_fetch.py changed on both sides" in out, out
    assert rig.origin_ref("main") == racer_sha
    assert not rig.lockdir().exists()


# ───────────── in-lock retry on a lost CAS + termination under arrivals ─────────────


def _install_racing_pre_push(rig: Rig, limit: int) -> Path:
    """A pre-push hook that makes the ship's push to main lose the CAS.

    Before each of the first ``limit`` pushes to ``refs/heads/main`` leaves the
    ship, the hook pushes a racer commit from the separate clone: "another
    host" landing inside the ship's lock. Returns the counter file.
    """
    counter = rig.root / "prepush.count"
    hook = rig.primary / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(
        f"""#!/bin/sh
hit=
while read lref lsha rref rsha; do
    [ "$rref" = refs/heads/main ] && hit=1
done
[ -n "$hit" ] || exit 0
n=$(cat "{counter}" 2>/dev/null || echo 0)
[ "$n" -ge {limit} ] && exit 0
n=$((n + 1))
echo "$n" > "{counter}"
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_PREFIX
cd "{rig.racer}" || exit 0
git fetch -q origin main && git reset -q --hard origin/main
echo "$n" > "hook_$n.txt"
git add -A && git commit -q -m "hook racer $n" && git push -q origin HEAD:main
exit 0
""",
        encoding="utf-8",
    )
    hook.chmod(0o755)
    return counter


def _runs(rig: Rig, wt: Path) -> int:
    f = rig.lintdir / f"{wt.name}.runs"
    return len(f.read_text(encoding="utf-8").splitlines()) if f.exists() else 0


def _landed_message(rig: Rig, subject: str) -> str:
    return rig.g(
        rig.origin, "log", "-1", "--format=%B", f"--grep=^{subject}$", "refs/heads/main"
    )


@contextmanager
def _arrivals(rig: Rig, interval: float) -> Iterator[list[int]]:
    """Push a new commit to origin main every ``interval`` s from the racer clone.

    The loop is "another host": it never takes the ship lock. Always stopped
    on exit. Yields the list of pushes that succeeded.
    """
    stop = threading.Event()
    pushed: list[int] = []

    def run(*args: str) -> bool:
        return (
            subprocess.run(
                ["git", *args],
                cwd=rig.racer,
                env=rig._git_env,
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )

    def loop() -> None:
        i = 0
        while not stop.is_set():
            i += 1
            if run("fetch", "-q", "origin", "main") and run(
                "reset", "-q", "--hard", "origin/main"
            ):
                (rig.racer / f"arrival_{i}.txt").write_text("x\n", encoding="utf-8")
                if (
                    run("add", "-A")
                    and run("commit", "-q", "-m", f"arrival {i}")
                    and run("push", "-q", "origin", "HEAD:main")
                ):
                    pushed.append(i)
            stop.wait(interval)

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    try:
        yield pushed
    finally:
        stop.set()
        t.join(timeout=30)


def test_lost_cas_in_lock_retries_merge_and_push_without_regating(rig: Rig) -> None:
    wt = rig.worktree("retry", {"retry.txt": "r\n"})
    base = rig.origin_ref("main")
    counter = _install_racing_pre_push(rig, limit=2)
    p, log = rig.ship(wt, sleep=1, PRECIS_SHIP_MAX_ATTEMPTS="1")
    out = _finish(p, log)
    assert counter.read_text(encoding="utf-8").strip() == "2"
    assert "in-lock try 1/5" in out and "in-lock try 2/5" in out, out
    assert "could not ship after" not in out
    assert _runs(rig, wt) == 1, "the gate must not re-run on an in-lock retry"
    assert {"retry.txt", "hook_1.txt", "hook_2.txt"} <= _tree_files(rig)
    msg = _landed_message(rig, "chore(test): ship retry")
    # try 1 pushed the exact tree and lost; tries 2 and 3 merged one commit each
    assert f"Gate: forward-merged over 2 commits; tested base {base}" in msg, msg
    assert not (wt / ".ship-sha").exists()
    assert rig.origin_ref("gated") == rig.gated0
    assert not rig.lockdir().exists()


def test_in_lock_retries_are_bounded_then_named_die(rig: Rig) -> None:
    wt = rig.worktree("bound", {"bound.txt": "b\n"})
    counter = _install_racing_pre_push(rig, limit=1000)
    p, log = rig.ship(wt, sleep=1, PRECIS_SHIP_MAX_ATTEMPTS="1")
    rc = p.wait(timeout=180)
    out = log.read_text(encoding="utf-8")
    assert rc != 0, out
    assert "CAS push rejected 5× inside the ship lock" in out, out
    assert counter.read_text(encoding="utf-8").strip() == "5"
    assert _runs(rig, wt) == 1
    assert "bound.txt" not in _tree_files(rig), "nothing may have landed"
    assert not (wt / ".ship-sha").exists()
    assert not rig.lockdir().exists(), "the die must release the lock"


def test_last_attempt_cas_loss_stays_in_lock_not_could_not_ship(rig: Rig) -> None:
    """Budget 2, CAS lost on attempt 1 (re-gate) then attempt 2 (last) is raced
    once more: in-lock retry, never "could not ship after N attempts"."""
    wt = rig.worktree("last", {"last.txt": "l\n"})
    _install_racing_pre_push(rig, limit=2)
    p, log = rig.ship(wt, sleep=1, PRECIS_SHIP_MAX_ATTEMPTS="2")
    out = _finish(p, log)
    assert "could not ship after" not in out
    assert "in-lock try 1/5" in out, out
    assert _runs(rig, wt) == 2
    assert "last.txt" in _tree_files(rig)


@pytest.mark.parametrize("mode", ["full", "quick"])
def test_termination_under_continuous_arrivals(rig: Rig, mode: str) -> None:
    """A push lands on main every ~1 s for the whole run (another host).

    The ship must land once the budget is spent, with the gate run once.
    """
    wt = rig.worktree(f"cont{mode}", {f"cont_{mode}.txt": "c\n"})
    with _arrivals(rig, 1.0) as pushed:
        time.sleep(1.5)  # arrivals are flowing before the ship starts
        if mode == "full":
            p, log = rig.ship(wt, sleep=4, PRECIS_SHIP_MAX_ATTEMPTS="1")
        else:
            p, log = rig.ship(wt, "--quick", sleep=4)
        out = _finish(p, log, timeout=240)
        n_pushed = len(pushed)
    tries = len(re.findall(r"in-lock try \d+/5", out))
    print(f"arrivals[{mode}]: {n_pushed} pushes; {tries} in-lock CAS losses")
    assert n_pushed >= 3, f"the arrivals loop barely ran ({n_pushed} pushes)"
    assert _runs(rig, wt) == 1, "budget 1 means at most one gate run"
    assert f"cont_{mode}.txt" in _tree_files(rig)
    msg = _landed_message(rig, f"chore(test): ship cont{mode}")
    if mode == "full":
        assert "not a deploy warrant" in out
        assert re.search(
            r"^Gate: forward-merged over \d+ commits; tested base [0-9a-f]{40}$",
            msg,
            re.M,
        ), msg
        assert not (wt / ".ship-sha").exists()
        assert rig.origin_ref("gated") == rig.gated0
    else:
        assert "forward-merged over" in out
        assert re.search(
            r"^Gate: lint only; forward-merged over \d+ commits", msg, re.M
        )
    assert not rig.lockdir().exists()


# ───────────────────────── steal threshold + timeout helper ─────────────────────────


def _acquire_fn() -> str:
    text = _SHIP_SRC.read_text(encoding="utf-8")
    m = re.search(r"^acquire_ship_lock\(\) \{\n.*?^\}\n", text, re.S | re.M)
    assert m, "acquire_ship_lock() not found in scripts/ship"
    return m.group(0)


def _age(path: Path, minutes: float) -> None:
    old = time.time() - minutes * 60
    os.utime(path, (old, old))


def _try_acquire(tmp_path: Path, age_min: float, env_min: str | None = None) -> str:
    """Run the REAL acquire_ship_lock against an other-host holder file.

    Prints STOLEN-AND-ACQUIRED, or WAITING if it would have slept.
    """
    lockdir = tmp_path / "precis-ship.lock.d"
    lockdir.mkdir()
    (lockdir / "holder").write_text(
        "/elsewhere pid=424242 host=some-other-host-x\n", encoding="utf-8"
    )
    _age(lockdir, age_min)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PRECIS_")}
    if env_min is not None:
        env["PRECIS_SHIP_LOCK_STEAL_MIN"] = env_min
    script = f"""
set -u
source "{REPO}/scripts/lib/lock-holder.sh"
say() {{ printf '%s\\n' "$*"; }}
sleep() {{ echo WAITING; exit 7; }}
LOCKDIR="{lockdir}"
{_acquire_fn()}
acquire_ship_lock
echo STOLEN-AND-ACQUIRED
"""
    proc = subprocess.run(
        [_BASH, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        env=env,
    )
    return proc.stdout


def test_other_host_holder_aged_six_minutes_is_stolen(tmp_path: Path) -> None:
    assert "STOLEN-AND-ACQUIRED" in _try_acquire(tmp_path, 6)


def test_other_host_holder_aged_four_minutes_is_waited_out(tmp_path: Path) -> None:
    out = _try_acquire(tmp_path, 4)
    assert "WAITING" in out and "STOLEN" not in out


def test_steal_threshold_is_configurable(tmp_path: Path) -> None:
    assert "STOLEN-AND-ACQUIRED" in _try_acquire(tmp_path, 2, env_min="1")


def test_locked_net_helper_bounds_a_hung_command() -> None:
    text = _SHIP_SRC.read_text(encoding="utf-8")
    m = re.search(r"^_locked_net\(\) \{\n.*?^\}\n", text, re.S | re.M)
    assert m
    script = f"LOCKED_NET_TIMEOUT=1\n{m.group(0)}\n_locked_net sleep 20; echo rc=$?\n"
    t0 = time.monotonic()
    proc = subprocess.run(
        [_BASH, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert "rc=142" in proc.stdout, proc.stdout + proc.stderr
    assert time.monotonic() - t0 < budget(10)


_CI_EXTRAS = "--all-extras --no-extra catalyst --no-extra catalyst-gpu"


def test_gate_env_sync_carries_the_ci_extras_set() -> None:
    """A bare `uv sync` is exact and extras-less: it pruned the web extra
    (fastapi) from every fresh tree and mypy reported import-not-found
    across the repo. Both sync legs must carry CI's extras flags, and those
    flags must be the ones check.yml and the Dockerfile use."""
    ship = _SHIP_SRC.read_text(encoding="utf-8")
    m = re.search(r"^GATE_SYNC_EXTRAS='([^']+)'", ship, re.MULTILINE)
    assert m, "scripts/ship lost GATE_SYNC_EXTRAS"
    flags = m.group(1)
    assert flags.startswith(_CI_EXTRAS)
    assert "--inexact" in flags.split()  # never prune what the image bakes
    assert 'gate_sh "uv sync --offline ${GATE_SYNC_EXTRAS}"' in ship
    assert 'gate_sh "uv sync ${GATE_SYNC_EXTRAS}"' in ship
    assert "gate_sh 'uv sync" not in ship  # no bare, extras-less sync
    check = (REPO / ".github/workflows/check.yml").read_text(encoding="utf-8")
    assert f"uv run {_CI_EXTRAS} mypy src tests" in check
    dockerfile = (REPO / "docker/Dockerfile").read_text(encoding="utf-8")
    assert f'ARG PRECIS_DEPS_EXTRAS="{_CI_EXTRAS}"' in dockerfile


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv not installed")
def test_gate_extras_keep_the_web_extra_in_the_locked_env() -> None:
    """The set the gate syncs resolves fastapi (the web extra) from uv.lock —
    the package the bare sync uninstalled."""
    r = subprocess.run(
        ["uv", "export", "--frozen", "--no-hashes", "--offline", *_CI_EXTRAS.split()],
        cwd=REPO,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert r.returncode == 0, r.stderr
    assert re.search(r"^fastapi==", r.stdout, re.MULTILINE)


def _quick_guard_command() -> str:
    commands = re.findall(
        r"^\s*QUICK_GUARDS='([^']+)'",
        _SHIP_SRC.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    assert len(commands) == 1, "quick guards must have one maintained command"
    return commands[0]


def _quick_guard_targets() -> list[str]:
    args = shlex.split(_quick_guard_command())
    return args[args.index("--") + 1 :]


def test_quick_lint_is_ruff_secret_scan_and_fast_guards() -> None:
    """Reto 2026-10-30: "Don't even bother with python checks, we'll do it
    all as a batch in the release branch". Plain --quick runs ruff + the
    secret-tree scan (the repo is public; a qland push publishes at once)
    + the fast DB-free hygiene guards (gr573555: r229-r231 each went red on
    a guard --quick had skipped). mypy, lint-imports and the rest of the
    hygiene batch are --checked/--release only, and the release gate
    (check.yml) runs them. Pin every direction."""
    ship = _SHIP_SRC.read_text(encoding="utf-8")
    cmds = re.findall(r'QLAND_CMD="([^"]+)"', ship)
    assert cmds, "scripts/ship lost its QLAND_CMD lint commands"
    # No literal command carries mypy / lint-imports / the full batch: they
    # reach the code-diff command only through ${QLAND_MYPY} / ${QLAND_TAIL}.
    assert not any("uv run mypy" in c for c in cmds), cmds
    assert not any("lint-imports" in c for c in cmds), cmds
    assert not any("CODE_HYGIENE" in c for c in cmds), cmds
    assert any("${QLAND_MYPY}" in c and "${QLAND_TAIL}" in c for c in cmds), cmds
    # plain --quick defaults: no mypy, tail = secret scan + the fast guards
    assert 'QLAND_MYPY=""' in ship
    assert 'QLAND_TAIL="$SECRET_SCAN && $QUICK_GUARDS"' in ship
    m = re.search(r"^\s*SECRET_SCAN='([^']+)'", ship, re.MULTILINE)
    assert m, "SECRET_SCAN definition missing"
    assert "tests/test_deploy_tree_no_secrets.py" in m.group(1)
    assert "lint-imports" not in m.group(1) and "mypy" not in m.group(1)
    # Docs-only quick lands pay the same guards as code lands (gr576324).
    assert 'QLAND_CMD="$SECRET_SCAN && $QUICK_GUARDS"' in ship
    # --checked / a hand --release keep mypy, import contracts and the full
    # batch. An --onto land (the factory's release fix) does not: a land is
    # refused only for a check the lane before it ran, and the lands that
    # made the release branch were --quick (Reto 2026-11-20, gr738762).
    assert re.search(
        r'FULL_LINT=0\s+if \[\[ "\$CHECKED" == 1 \|\| '
        r'\( "\$RELEASE" == 1 && -z "\$ONTO" \) \]\]; then\s+FULL_LINT=1',
        ship,
    )
    assert re.search(
        r'if \[\[ "\$FULL_LINT" == 1 \]\]; then\s+'
        r'QLAND_MYPY="uv run mypy src tests && "\s+'
        r'QLAND_TAIL="uv run lint-imports && \$HYGIENE \$CODE_HYGIENE"',
        ship,
    )
    # No lint branch reads $RELEASE on its own any more.
    lint = ship[ship.index("FULL_LINT=0") : ship.index("QLAND_LINT_RAN=1")]
    assert '"$RELEASE" == 1 ]]' not in lint and '"$RELEASE" != 1' not in lint
    # the release gate still type-checks and checks import contracts
    check = (REPO / ".github/workflows/check.yml").read_text(encoding="utf-8")
    assert "mypy src tests" in check
    assert "uv run lint-imports" in check


def test_quick_lint_runs_the_fast_guards() -> None:
    """The maintained list contains real, DB-free tests (gr576324)."""
    ship = _SHIP_SRC.read_text(encoding="utf-8")
    targets = _quick_guard_targets()
    assert targets and len(targets) == len(set(targets))
    assert "tests/test_skill_corpus.py::test_skills_use_seven_verb_surface" in targets
    assert "tests/test_skill_size.py::test_allowlist_is_shrink_only" in targets
    assert (
        "tests/test_old_call_form_ratchet.py::test_old_call_form_counts_only_shrink"
        in targets
    )
    # Each reddened main through a quick land on 2026-11-12 (gr576324).
    assert {
        "tests/test_plan_dispatch.py::test_every_factory_mint_site_calls_finish_mint",
        "tests/test_skill_prose.py",
        "tests/test_text_io_encoding.py",
        "tests/test_type_ignore_ratchet.py",
        "tests/precis_web/test_colour_ratchet.py",
        "tests/test_launch_admission_ratchet.py",
        "tests/test_bash_launch_admission.py",
        "tests/test_docs_docstring_lint.py",
        "tests/test_paper_text_gate.py",
    } <= set(targets)
    # The release-lane guard that refused ten r339 fix lands (gr738762):
    # main pays it at land time, so the release branch is not cut red on it.
    assert "tests/test_posix_only_guards.py" in targets
    assert "test_mode_spec_parity" not in ship
    db_fixtures = {"store", "hub", "full_hub", "runtime_with_store", "fresh_db"}
    for target in targets:
        path, _, test_name = target.partition("::")
        assert (REPO / path).is_file(), target
        tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
        functions = [
            n
            for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and (not test_name or n.name == test_name)
        ]
        assert functions, target
        for fn in functions:
            marks = {
                node.attr
                for decorator in fn.decorator_list
                for node in ast.walk(decorator)
                if isinstance(node, ast.Attribute)
            }
            assert not marks & {"db", "slow", "nightly"}, f"{path}::{fn.name}: {marks}"
            args = {a.arg for a in (*fn.args.args, *fn.args.kwonlyargs)}
            leaked = args & db_fixtures
            assert not leaked, f"{path}::{fn.name} takes {sorted(leaked)}"


@pytest.mark.parametrize("path", ["docs/notes.md", "src/precis/example.py"])
def test_quick_guard_selection_is_independent_of_changed_paths(
    rig: Rig, path: str
) -> None:
    wt = rig.worktree("guards", {path: "# guard selection probe\n"})
    out_file = rig.root / "guard-command"
    p, log = rig.ship(
        wt,
        "--quick",
        sleep=0,
        PRECIS_SHIP_QUICK_MYPY="0",
        PRECIS_SHIP_TEST_GATE_CMD=f'printf %s "$PRECIS_SHIP_TEST_GATE_ARG" > {out_file}',
    )
    _finish(p, log)
    cmd = out_file.read_text(encoding="utf-8")
    assert cmd.count(_quick_guard_command()) == 1, cmd


@pytest.mark.parametrize("exit_code", [0, 1])
def test_quick_guard_command_passes_every_target_and_propagates_failure(
    tmp_path: Path, exit_code: int
) -> None:
    uv = tmp_path / "uv"
    uv.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@"\nexit {exit_code}\n', encoding="utf-8"
    )
    uv.chmod(0o755)
    result = subprocess.run(
        [_BASH, "-c", _quick_guard_command()],
        cwd=REPO,
        env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == exit_code, result.stderr
    args = result.stdout.splitlines()
    assert args[:8] == [
        "run",
        "pytest",
        "-q",
        "-n0",
        "-p",
        "no:cacheprovider",
        "-rfE",
        "--",
    ]
    assert args[8:] == _quick_guard_targets()


def _expanded_sync_flags(machine: str, tmp_path: Path) -> list[str]:
    """GATE_SYNC_EXTRAS as the gate container's shell expands it, with `uname -m`
    faked to ``machine``."""
    ship = _SHIP_SRC.read_text(encoding="utf-8")
    m = re.search(r"^GATE_SYNC_EXTRAS='([^']+)'", ship, re.MULTILINE)
    assert m
    fake = tmp_path / "uname"
    fake.write_text(f"#!{_BASH}\necho {machine}\n", encoding="utf-8")
    fake.chmod(0o755)
    proc = subprocess.run(
        [_BASH, "-c", f'PATH="{tmp_path}:$PATH"; echo {m.group(1)}'],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    return proc.stdout.split()


@pytest.mark.parametrize("machine", ["aarch64", "arm64"])
def test_gate_sync_drops_no_wheel_extras_on_aarch64(
    machine: str, tmp_path: Path
) -> None:
    """struct-search -> agox -> dscribe has no aarch64 Linux wheel and the gate
    image has no compiler: the sync must not request it there."""
    flags = _expanded_sync_flags(machine, tmp_path)
    assert flags[:2] == ["--all-extras", "--no-extra"]
    assert "struct-search" in flags
    assert flags[flags.index("struct-search") - 1] == "--no-extra"
    assert "--inexact" in flags


def test_gate_sync_keeps_every_extra_on_x86(tmp_path: Path) -> None:
    flags = _expanded_sync_flags("x86_64", tmp_path)
    assert "struct-search" not in flags
    assert "--all-extras" in flags


def _net_host(log_text: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    text = _SHIP_SRC.read_text(encoding="utf-8")
    m = re.search(r"^gate_net_host\(\) \{\n.*?^\}\n", text, re.S | re.M)
    assert m
    log = tmp_path / "gate.log"
    log.write_text(log_text, encoding="utf-8")
    return subprocess.run(
        [_BASH, "-c", f'{m.group(0)}\ngate_net_host "{log}"'],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )


def test_source_build_failure_is_not_classified_as_network(tmp_path: Path) -> None:
    """uv words a missing-compiler sdist build "Failed to download and build";
    that must not map to the NETWORK rc 68 path."""
    r = _net_host(
        "error: Failed to download and build `dscribe==2.1.2`\n"
        "  Caused by: Failed to build `dscribe==2.1.2`\n"
        "  error: command 'g++' failed: No such file or directory\n",
        tmp_path,
    )
    assert r.returncode != 0 and not r.stdout.strip()


def test_real_fetch_failure_still_names_the_host(tmp_path: Path) -> None:
    r = _net_host(
        "error: Failed to fetch: `https://pypi.example.org/simple/fastapi/`\n",
        tmp_path,
    )
    assert r.returncode == 0 and r.stdout.strip() == "pypi.example.org"
